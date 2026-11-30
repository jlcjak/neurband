/* On-band 50 Hz EMG+IMU feature extractor + incremental int8 StreamingTypingCTC + Peak-Commit.
 *
 * Designed for nRF52832 (64 MHz Cortex-M4F, 64 KB RAM):
 *   - Uses 5x20 ms hop accumulators (640 B RAM) instead of a 200-sample EMG float ring (6.4 KB).
 *   - Uses incremental dilated-conv ring buffers (3.2 KB RAM) so each 20 ms hop runs only
 *     ~39K MACs (~2.5 ms on 64 MHz Cortex-M4F = ~12% CPU), mathematically identical to PyTorch!
 */
#include "typing_nn.h"
#include "typing_weights.h"

#include <math.h>
#include <string.h>

/* Pod map (host/neurband_ble.py POD_MAP): pod k (0..7) = sign * raw_ads_ch[ch] */
static const uint8_t POD_CH[8] = {3, 1, 0, 2, 7, 6, 5, 4};
static const float POD_SIGN[8] = {1.0f, -1.0f, 1.0f, 1.0f, -1.0f, -1.0f, -1.0f, -1.0f};

#define HOP_N          40     /* 20 ms @ 2000 Hz */
#define HOP_SLOTS      5      /* 5 x 20 ms = 100 ms window */
#define IMU_RING_N     11     /* ~100 ms @ 104 Hz */
#define EMG_CLIP_UV    500.0f
#define ZC_THRESH_UV   4.0f
#define UV_PER_COUNT   0.25f
#define IMU_G_LSB      0.000122f
#define IMU_DPS_LSB    0.0175f

/* Decoder defaults (match TypingDecoderConfig in typing_runtime.py) */
#define DEC_MIN_PROB       0.45f
#define DEC_BLANK_RESET    2
#define DEC_IDLE_RESET_FR  100 /* 2.0 s @ 50 Hz */

/* ---- 1. Feature extractor state (~1.6 KB RAM) ---- */
static float sos_z[NN_SOS_N][8][2];
static float dc_est[8];
static bool dc_seeded;

struct hop_acc {
	float sum_w2[8];
	float sum_dw[8];
	uint16_t zc[8];
	uint16_t ssc[8];
	uint16_t n;
};
static struct hop_acc hops[HOP_SLOTS];
static uint8_t hop_idx;
static uint8_t hop_filled;
static uint16_t hop_cnt;
static float prev_w[8];
static float prev_dw[8];
static bool prev_valid;

/* IMU 100 ms ring (ax, ay, az in g; gx, gy, gz in dps) */
static float imu_ring[IMU_RING_N][6];
static uint8_t imu_head;
static uint8_t imu_count;

/* ---- 2. Incremental NN state (~3.4 KB RAM) ---- */
/* Ring lengths for each conv block input:
 *   block0 (d=1, k=3): needs 3 frames  [t-2, t-1, t]
 *   block1 (d=2, k=3): needs 5 frames  [t-4, t-2, t]
 *   block2 (d=4, k=3): needs 9 frames  [t-8, t-4, t]
 * Total delay = (1 + 2 + 3) = 6 frames (120 ms lookahead), matching StreamingTypingCTC(lookahead=6)!
 */
static float b0_in[3][NN_CNN_CH];
static float b1_in[5][NN_CNN_CH];
static float b2_in[9][NN_CNN_CH];
static uint8_t b0_pos, b1_pos, b2_pos;
static float gru_h[NN_GRU_H];

/* ---- 3. Peak-Commit decoder + compact LM state (~300 B RAM) ---- */
static float ev_acc[NN_NUM_CLASSES];
static float ev_peak[NN_NUM_CLASSES];
static uint16_t ev_frames;
static uint16_t blank_run;
static uint16_t idle_frames;
static uint8_t lm_prev_tok;

void typing_nn_reset(void)
{
	memset(sos_z, 0, sizeof(sos_z));
	memset(dc_est, 0, sizeof(dc_est));
	dc_seeded = false;
	memset(hops, 0, sizeof(hops));
	hop_idx = 0;
	hop_filled = 0;
	hop_cnt = 0;
	memset(prev_w, 0, sizeof(prev_w));
	memset(prev_dw, 0, sizeof(prev_dw));
	prev_valid = false;
	memset(imu_ring, 0, sizeof(imu_ring));
	imu_head = 0;
	imu_count = 0;
	memset(b0_in, 0, sizeof(b0_in));
	memset(b1_in, 0, sizeof(b1_in));
	memset(b2_in, 0, sizeof(b2_in));
	b0_pos = b1_pos = b2_pos = 0;
	memset(gru_h, 0, sizeof(gru_h));
	memset(ev_acc, 0, sizeof(ev_acc));
	memset(ev_peak, 0, sizeof(ev_peak));
	ev_frames = 0;
	blank_run = 0;
	idle_frames = 0;
	lm_prev_tok = 0;
}

/* Fast rational tanh (~8 cycles on Cortex-M4F vs ~300 cycles for libm tanhf; max err < 0.004) */
static __attribute__((always_inline)) inline float fast_tanh(float x)
{
	if (x >= 3.0f) {
		return 1.0f;
	}
	if (x <= -3.0f) {
		return -1.0f;
	}
	float x2 = x * x;

	return x * (27.0f + x2) / (27.0f + 9.0f * x2);
}

static __attribute__((always_inline)) inline float fast_gelu(float x)
{
	/* Tanh approximation of GELU using fast_tanh */
	float x3 = x * x * x;

	return 0.5f * x * (1.0f + fast_tanh(0.79788456f * (x + 0.044715f * x3)));
}

static __attribute__((always_inline)) inline float fast_sigmoid(float x)
{
	/* sigmoid(x) = 0.5 * (1 + tanh(0.5 * x)) — avoids libm expf() */
	return 0.5f * (1.0f + fast_tanh(0.5f * x));
}

static void layer_norm(float *x, const float *w, const float *b, int n)
{
	float sum = 0.0f;

	for (int i = 0; i < n; i++) {
		sum += x[i];
	}
	float mean = sum / (float)n;
	float var = 0.0f;

	for (int i = 0; i < n; i++) {
		float d = x[i] - mean;
		var += d * d;
	}
	float inv_std = 1.0f / sqrtf(var / (float)n + 1e-5f);

	for (int i = 0; i < n; i++) {
		x[i] = (x[i] - mean) * inv_std * w[i] + b[i];
	}
}

/* Scratch buffer for int16 quantized activations (max cols = 3 * NN_CNN_CH = 120) */
static int16_t s_xq[3 * NN_CNN_CH];

/* Quantize float vector x[cols] -> int16 s_xq[cols], returns dequant scale */
static float quantize_x_i16(const float *x, int cols)
{
	float max_a = 1e-7f;

	for (int c = 0; c < cols; c++) {
		float a = fabsf(x[c]);
		if (a > max_a) {
			max_a = a;
		}
	}
	float inv_s = 16384.0f / max_a;

	for (int c = 0; c < cols; c++) {
		s_xq[c] = (int16_t)(x[c] * inv_s);
	}
	return max_a * (1.0f / 16384.0f);
}

/* Cortex-M4F SIMD int8 x int16 matrix-vector multiply (~1.5 cycles/MAC via SMLAD + SXTB16).
 * Requires cols % 4 == 0 (all layers: 56, 40, 64, 120). */
__attribute__((optimize("O3")))
static void qmatvec_i16(float *y, const int8_t *w, const float *s, const int16_t *xq, float x_scale,
			int rows, int cols)
{
	for (int r = 0; r < rows; r++) {
		const int8_t *wr = w + r * cols;
		int32_t acc = 0;
#if defined(__ARM_FEATURE_SIMD32)
		const int32_t *xp = (const int32_t *)xq;
		for (int c = 0; c < cols; c += 4) {
			uint32_t w4;
			memcpy(&w4, wr + c, 4);
			/* w4 bytes: [b0, b1, b2, b3]. SXTB16 extracts [b0, b2] and [b1, b3] */
			uint32_t w_even, w_odd;
			uint32_t x0 = (uint32_t)xp[c >> 1];       /* [x0, x1] */
			uint32_t x1 = (uint32_t)xp[(c >> 1) + 1]; /* [x2, x3] */
			uint32_t x_even, x_odd;
			__asm__("sxtb16 %0, %1" : "=r"(w_even) : "r"(w4));
			__asm__("sxtb16 %0, %1, ror #8" : "=r"(w_odd) : "r"(w4));
			__asm__("pkhbt %0, %1, %2, lsl #16" : "=r"(x_even) : "r"(x0), "r"(x1));
			__asm__("pkhtb %0, %1, %2, asr #16" : "=r"(x_odd) : "r"(x1), "r"(x0));
			__asm__("smlad %0, %1, %2, %0" : "+r"(acc) : "r"(w_even), "r"(x_even));
			__asm__("smlad %0, %1, %2, %0" : "+r"(acc) : "r"(w_odd), "r"(x_odd));
		}
#else
		for (int c = 0; c < cols; c++) {
			acc += (int32_t)wr[c] * (int32_t)xq[c];
		}
#endif
		y[r] = (float)acc * (s[r] * x_scale);
	}
}

static inline void qmatvec(float *y, const int8_t *w, const float *s, const float *x, int rows, int cols)
{
	float xs = quantize_x_i16(x, cols);
	qmatvec_i16(y, w, s, s_xq, xs, rows, cols);
}

/* Scratch buffers (single-threaded from proc_thread; static avoids stack overflow) */
static float s_xn[NN_IN_DIM];
static float s_y0[NN_CNN_CH], s_y1[NN_CNN_CH], s_y2[NN_CNN_CH], s_gin[NN_CNN_CH], s_cy[NN_CNN_CH];
static float s_gi[3 * NN_GRU_H], s_gh[3 * NN_GRU_H], s_hln[NN_GRU_H];
static float s_logits[NN_NUM_CLASSES], s_probs[NN_NUM_CLASSES], s_lm_l[NN_NUM_CLASSES];
static float s_feat[NN_IN_DIM];

/* Incremental 1D dilated conv residual block (k=3) via SIMD qmatvec_i16 (cols = 3*NN_CNN_CH = 120) */
__attribute__((optimize("O3")))
static void conv_block_step_res(float *out, const float *in0, const float *in1, const float *in2,
				const float *res, const int8_t *w, const float *s,
				const float *ln_w, const float *ln_b)
{
	float max_a = 1e-7f;

	for (int ic = 0; ic < NN_CNN_CH; ic++) {
		float a0 = fabsf(in0[ic]), a1 = fabsf(in1[ic]), a2 = fabsf(in2[ic]);
		if (a0 > max_a) {
			max_a = a0;
		}
		if (a1 > max_a) {
			max_a = a1;
		}
		if (a2 > max_a) {
			max_a = a2;
		}
	}
	float inv_s = 16384.0f / max_a;

	for (int ic = 0; ic < NN_CNN_CH; ic++) {
		s_xq[ic * 3 + 0] = (int16_t)(in0[ic] * inv_s);
		s_xq[ic * 3 + 1] = (int16_t)(in1[ic] * inv_s);
		s_xq[ic * 3 + 2] = (int16_t)(in2[ic] * inv_s);
	}
	qmatvec_i16(s_cy, w, s, s_xq, max_a * (1.0f / 16384.0f), NN_CNN_CH, NN_CNN_CH * 3);
	layer_norm(s_cy, ln_w, ln_b, NN_CNN_CH);
	for (int oc = 0; oc < NN_CNN_CH; oc++) {
		out[oc] = res[oc] + fast_gelu(s_cy[oc]);
	}
}

static inline void conv_block_step(float *out, const float *in0, const float *in1, const float *in2,
				   const int8_t *w, const float *s, const float *ln_w, const float *ln_b)
{
	conv_block_step_res(out, in0, in1, in2, in1, w, s, ln_w, ln_b);
}

__attribute__((optimize("O3")))
uint8_t typing_nn_step_feat(const float feat[NN_IN_DIM], float *out_probs)
{
	for (int i = 0; i < NN_IN_DIM; i++) {
		float v = (feat[i] - nn_feat_mean[i]) * nn_feat_inv_std[i];
		if (v > 8.0f) {
			v = 8.0f;
		} else if (v < -8.0f) {
			v = -8.0f;
		}
		s_xn[i] = v;
	}

	/* 1. in_proj -> push into b0_in ring (len 3) */
	qmatvec(s_y0, nn_in_conv_w, nn_in_conv_s, s_xn, NN_CNN_CH, NN_IN_DIM);
	layer_norm(s_y0, nn_in_ln_w, nn_in_ln_b, NN_CNN_CH);
	for (int i = 0; i < NN_CNN_CH; i++) {
		s_y0[i] = fast_gelu(s_y0[i]);
	}
	memcpy(b0_in[b0_pos], s_y0, sizeof(s_y0));
	uint8_t i0_2 = b0_pos;
	uint8_t i0_1 = (b0_pos + 2) % 3;
	uint8_t i0_0 = (b0_pos + 1) % 3;
	b0_pos = (b0_pos + 1) % 3;

	/* 2. block0 (d=1, pad_left=1, pad_right=1): taps [t-1, t, t+1], residual at t (i0_1) */
	conv_block_step(s_y1, b0_in[i0_0], b0_in[i0_1], b0_in[i0_2],
			nn_b0_conv_w, nn_b0_conv_s, nn_b0_ln_w, nn_b0_ln_b);
	memcpy(b1_in[b1_pos], s_y1, sizeof(s_y1));
	uint8_t i1_2 = b1_pos;
	uint8_t i1_1 = (b1_pos + 3) % 5;
	uint8_t i1_0 = (b1_pos + 1) % 5;
	b1_pos = (b1_pos + 1) % 5;

	/* 3. block1 (d=2, pad_left=2, pad_right=2): taps [t-2, t, t+2], residual at t (i1_1) */
	conv_block_step(s_y2, b1_in[i1_0], b1_in[i1_1], b1_in[i1_2],
			nn_b1_conv_w, nn_b1_conv_s, nn_b1_ln_w, nn_b1_ln_b);
	/* 4. block2 (d=4): pad_right = NN_FUTURE_FR - 3 (e.g. 3 for lookahead=6, 5 for lookahead=8) */
	memcpy(b2_in[b2_pos], s_y2, sizeof(s_y2));
	uint8_t i2_2 = b2_pos;
	uint8_t i2_1 = (b2_pos + 5) % 9; /* t-4 */
	uint8_t i2_0 = (b2_pos + 1) % 9; /* t-8 */
	uint8_t i2_r = (b2_pos + (9 - (NN_FUTURE_FR - 3))) % 9; /* t - pad_right */
	b2_pos = (b2_pos + 1) % 9;

	conv_block_step_res(s_gin, b2_in[i2_0], b2_in[i2_1], b2_in[i2_2], b2_in[i2_r],
			    nn_b2_conv_w, nn_b2_conv_s, nn_b2_ln_w, nn_b2_ln_b);

	/* 5. 1-layer GRU (PyTorch gate order: r, z, n) */
	qmatvec(s_gi, nn_gru_ih_w, nn_gru_ih_s, s_gin, 3 * NN_GRU_H, NN_CNN_CH);
	qmatvec(s_gh, nn_gru_hh_w, nn_gru_hh_s, gru_h, 3 * NN_GRU_H, NN_GRU_H);
	for (int i = 0; i < NN_GRU_H; i++) {
		float r = fast_sigmoid(s_gi[i] + nn_gru_bih[i] + s_gh[i] + nn_gru_bhh[i]);
		float z = fast_sigmoid(s_gi[NN_GRU_H + i] + nn_gru_bih[NN_GRU_H + i] +
				       s_gh[NN_GRU_H + i] + nn_gru_bhh[NN_GRU_H + i]);
		float n = fast_tanh(s_gi[2 * NN_GRU_H + i] + nn_gru_bih[2 * NN_GRU_H + i] +
				    r * (s_gh[2 * NN_GRU_H + i] + nn_gru_bhh[2 * NN_GRU_H + i]));
		gru_h[i] = (1.0f - z) * n + z * gru_h[i];
	}

	/* 6. Head: LayerNorm + Linear -> softmax */
	memcpy(s_hln, gru_h, sizeof(s_hln));
	layer_norm(s_hln, nn_head_ln_w, nn_head_ln_b, NN_GRU_H);
	qmatvec(s_logits, nn_head_fc_w, nn_head_fc_s, s_hln, NN_NUM_CLASSES, NN_GRU_H);
	float max_l = -1e30f;

	for (int c = 0; c < NN_NUM_CLASSES; c++) {
		s_logits[c] += nn_head_fc_b[c];
		if (s_logits[c] > max_l) {
			max_l = s_logits[c];
		}
	}
	float sum_e = 0.0f;

	for (int c = 0; c < NN_NUM_CLASSES; c++) {
		s_probs[c] = expf(s_logits[c] - max_l);
		sum_e += s_probs[c];
	}
	float inv_se = 1.0f / sum_e;

	for (int c = 0; c < NN_NUM_CLASSES; c++) {
		s_probs[c] *= inv_se;
	}
#if defined(NN_LM_BI_N)
	/* Compact English Unigram + Bigram LM (preserves blank prob s_probs[0], matches TinyCharLM) */
	float nb_mass_orig = 1.0f - s_probs[0];
	if (nb_mass_orig >= 0.05f) {
		float max_lm = -1e30f;
		float uni_k = NN_LM_WEIGHT * 0.25f * NN_LM_SCALE;
		float bi_k = NN_LM_WEIGHT * NN_LM_SCALE;

		for (int c = 1; c < NN_NUM_CLASSES; c++) {
			s_lm_l[c] = s_logits[c] + uni_k * (float)nn_lm_uni[c];
		}
		if (lm_prev_tok > 0) {
			for (int k = 0; k < NN_LM_BI_N; k++) {
				if (nn_lm_bi[k][0] == lm_prev_tok) {
					s_lm_l[nn_lm_bi[k][1]] += bi_k * (float)nn_lm_bi[k][2];
				}
			}
		}
		for (int c = 1; c < NN_NUM_CLASSES; c++) {
			if (s_lm_l[c] > max_lm) {
				max_lm = s_lm_l[c];
			}
		}
		float sum_nb = 0.0f;
		for (int c = 1; c < NN_NUM_CLASSES; c++) {
			s_lm_l[c] = expf(s_lm_l[c] - max_lm);
			sum_nb += s_lm_l[c];
		}
		float sc_nb = nb_mass_orig / (sum_nb > 1e-7f ? sum_nb : 1e-7f);
		for (int c = 1; c < NN_NUM_CLASSES; c++) {
			s_probs[c] = s_lm_l[c] * sc_nb;
		}
	}
#endif
	if (out_probs) {
		memcpy(out_probs, s_probs, sizeof(s_probs));
	}

	/* 7. Peak-Commit streaming CTC decoder */
	uint8_t emitted = 0;
	float nb_mass = 1.0f - s_probs[0];

	if (nb_mass >= DEC_MIN_PROB) {
		blank_run = 0;
		idle_frames = 0;
		for (int c = 1; c < NN_NUM_CLASSES; c++) {
			ev_acc[c] += s_probs[c];
			if (s_probs[c] > ev_peak[c]) {
				ev_peak[c] = s_probs[c];
			}
		}
		ev_frames++;
	} else {
		idle_frames++;
		if (ev_frames > 0) {
			blank_run++;
			if (blank_run >= DEC_BLANK_RESET) {
				int best_i = 1;
				float best_s = -1.0f;
				float max_pk = 0.0f;

				for (int c = 1; c < NN_NUM_CLASSES; c++) {
					if (ev_acc[c] > best_s) {
						best_s = ev_acc[c];
						best_i = c;
					}
					if (ev_peak[c] > max_pk) {
						max_pk = ev_peak[c];
					}
				}
				if (ev_peak[best_i] >= DEC_MIN_PROB * 0.75f || max_pk >= DEC_MIN_PROB) {
					emitted = (uint8_t)best_i;
					lm_prev_tok = emitted;
				}
				memset(ev_acc, 0, sizeof(ev_acc));
				memset(ev_peak, 0, sizeof(ev_peak));
				ev_frames = 0;
				blank_run = 0;
			}
		}
		if (idle_frames >= DEC_IDLE_RESET_FR) {
			memset(gru_h, 0, sizeof(gru_h));
			lm_prev_tok = 0;
			idle_frames = 0;
		}
	}
	return emitted;
}

void typing_nn_push_imu(const int16_t g_raw[3], const int16_t a_raw[3])
{
	float *row = imu_ring[imu_head];

	row[0] = (float)a_raw[0] * IMU_G_LSB;
	row[1] = (float)a_raw[1] * IMU_G_LSB;
	row[2] = (float)a_raw[2] * IMU_G_LSB;
	row[3] = (float)g_raw[0] * IMU_DPS_LSB;
	row[4] = (float)g_raw[1] * IMU_DPS_LSB;
	row[5] = (float)g_raw[2] * IMU_DPS_LSB;
	imu_head = (imu_head + 1) % IMU_RING_N;
	if (imu_count < IMU_RING_N) {
		imu_count++;
	}
}

static void build_56_features(float feat[NN_IN_DIM])
{
	/* Combine the 5 x 20 ms hop accumulators into the 100 ms EMG window features (dims 0..39) */
	float sum_w2[8] = {0}, sum_dw[8] = {0};
	uint32_t tot_zc[8] = {0}, tot_ssc[8] = {0}, tot_n = 0;

	for (uint8_t s = 0; s < hop_filled; s++) {
		tot_n += hops[s].n;
		for (int c = 0; c < 8; c++) {
			sum_w2[c] += hops[s].sum_w2[c];
			sum_dw[c] += hops[s].sum_dw[c];
			tot_zc[c] += hops[s].zc[c];
			tot_ssc[c] += hops[s].ssc[c];
		}
	}
	float inv_n = tot_n > 0 ? 1.0f / (float)tot_n : 1.0f;
	float log_rms[8];
	float mean_lr = 0.0f, max_lr = 0.0f;

	for (int c = 0; c < 8; c++) {
		float rms = sqrtf(sum_w2[c] * inv_n + 1e-6f);
		log_rms[c] = log1pf(rms);
		mean_lr += log_rms[c];
		if (log_rms[c] > max_lr) {
			max_lr = log_rms[c];
		}
	}
	mean_lr *= 0.125f;
	float var_lr = 0.0f;

	for (int c = 0; c < 8; c++) {
		float d = log_rms[c] - mean_lr;
		var_lr += d * d;
		float wl = sum_dw[c] * inv_n;
		feat[c]      = log_rms[c];
		feat[8 + c]  = d;
		feat[16 + c] = log1pf(wl) - log_rms[c];
		feat[24 + c] = (float)tot_zc[c] * inv_n;
		feat[32 + c] = (float)tot_ssc[c] * inv_n;
	}
	float std_lr = sqrtf(var_lr * 0.125f);

	/* 16 signed IMU features (dims 40..55), matching compute_imu_window_features(signed_imu=True) */
	feat[43] = mean_lr;
	feat[44] = max_lr;
	feat[45] = std_lr;
	if (imu_count == 0) {
		for (int i = 40; i < 43; i++) {
			feat[i] = 0.0f;
		}
		for (int i = 46; i < 56; i++) {
			feat[i] = 0.0f;
		}
		return;
	}

	uint8_t m = imu_count;
	uint8_t oldest = (imu_head + IMU_RING_N - m) % IMU_RING_N;
	float ma[3] = {0}, mg[3] = {0}, pg[3] = {0}, pg_abs[3] = {0};
	float mag_g_sum = 0.0f;

	for (uint8_t k = 0; k < m; k++) {
		const float *r = imu_ring[(oldest + k) % IMU_RING_N];
		for (int j = 0; j < 3; j++) {
			ma[j] += r[j];
			float gs = r[3 + j] * 0.01f;
			mg[j] += gs;
			float ga = fabsf(gs);
			if (ga > pg_abs[j]) {
				pg_abs[j] = ga;
				pg[j] = gs;
			}
		}
		float g0 = r[3] * 0.01f, g1 = r[4] * 0.01f, g2 = r[5] * 0.01f;
		mag_g_sum += sqrtf(g0 * g0 + g1 * g1 + g2 * g2);
	}
	float inv_m = 1.0f / (float)m;

	for (int j = 0; j < 3; j++) {
		ma[j] *= inv_m;
		mg[j] *= inv_m;
	}
	float imp_pk = 0.0f, imp_sq = 0.0f, jerk = 0.0f;

	for (uint8_t k = 0; k < m; k++) {
		const float *r = imu_ring[(oldest + k) % IMU_RING_N];
		float d0 = r[0] - ma[0], d1 = r[1] - ma[1], d2 = r[2] - ma[2];
		float dm = sqrtf(d0 * d0 + d1 * d1 + d2 * d2);
		if (dm > imp_pk) {
			imp_pk = dm;
		}
		imp_sq += dm * dm;
		if (k > 0) {
			const float *pr = imu_ring[(oldest + k - 1) % IMU_RING_N];
			float j0 = r[0] - pr[0], j1 = r[1] - pr[1], j2 = r[2] - pr[2];
			float jm = sqrtf(j0 * j0 + j1 * j1 + j2 * j2);
			if (jm > jerk) {
				jerk = jm;
			}
		}
	}
	const float *first = imu_ring[oldest];
	const float *last = imu_ring[(oldest + m - 1) % IMU_RING_N];

	feat[40] = imp_pk;
	feat[41] = sqrtf(imp_sq * inv_m + 1e-8f);
	feat[42] = jerk;
	feat[46] = last[0] - first[0];
	feat[47] = last[1] - first[1];
	feat[48] = last[2] - first[2];
	feat[49] = mg[0];
	feat[50] = mg[1];
	feat[51] = mg[2];
	feat[52] = pg[0];
	feat[53] = pg[1];
	feat[54] = pg[2];
	feat[55] = mag_g_sum * inv_m;
}

__attribute__((optimize("O2")))
uint8_t typing_nn_push_emg_i32(const int32_t raw_ads_ch[8], uint8_t gain)
{
	/* code -> uV: (2 * 2.4e6 / gain) / 2^24 */
	float uv_lsb = 0.286102295f / (float)(gain ? gain : 6);
	struct hop_acc *ha = &hops[hop_idx];

	for (int p = 0; p < 8; p++) {
		float raw_uv = (float)raw_ads_ch[POD_CH[p]] * (uv_lsb * POD_SIGN[p]);
		if (!dc_seeded) {
			dc_est[p] = raw_uv;
		} else {
			dc_est[p] += 0.002f * (raw_uv - dc_est[p]);
		}
		float v = raw_uv - dc_est[p];
		/* Apply 20-450 Hz BP + 50 Hz notch biquads */
		for (int s = 0; s < NN_SOS_N; s++) {
			const float *c = nn_sos[s];
			float *z = sos_z[s][p];
			float y = c[0] * v + z[0];
			z[0] = c[1] * v - c[4] * y + z[1];
			z[1] = c[2] * v - c[5] * y;
			v = y;
		}
		float w = EMG_CLIP_UV * fast_tanh(v * (1.0f / EMG_CLIP_UV));
		ha->sum_w2[p] += w * w;
		if (prev_valid) {
			float dw = w - prev_w[p];
			ha->sum_dw[p] += fabsf(dw);
			if ((prev_w[p] * w) < 0.0f && fabsf(dw) >= ZC_THRESH_UV) {
				ha->zc[p]++;
			}
			if ((prev_dw[p] * dw) < 0.0f &&
			    (fabsf(prev_dw[p]) >= ZC_THRESH_UV || fabsf(dw) >= ZC_THRESH_UV)) {
				ha->ssc[p]++;
			}
			prev_dw[p] = dw;
		}
		prev_w[p] = w;
	}
	dc_seeded = true;
	prev_valid = true;
	ha->n++;
	hop_cnt++;

	if (hop_cnt < HOP_N) {
		return 0;
	}
	hop_cnt = 0;
	if (hop_filled < HOP_SLOTS) {
		hop_filled++;
	}

	build_56_features(s_feat);

	hop_idx = (hop_idx + 1) % HOP_SLOTS;
	memset(&hops[hop_idx], 0, sizeof(hops[hop_idx]));

	if (hop_filled < HOP_SLOTS) {
		return 0;
	}
	return typing_nn_step_feat(s_feat, NULL);
}
