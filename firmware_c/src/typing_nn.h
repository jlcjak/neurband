/* On-band 50 Hz EMG+IMU feature extractor + incremental int8 StreamingTypingCTC + Peak-Commit decoder. */
#pragma once
#include <stdbool.h>
#include <stdint.h>

void typing_nn_reset(void);

/* Push one 2 kSPS 24-bit raw ADS1298 sample (in raw ADS channel order 0..7).
 * Returns emitted token index (1..36) when Peak-Commit commits a character/arrow/Enter, else 0. */
uint8_t typing_nn_push_emg_i32(const int32_t raw_ads_ch[8], uint8_t gain);

/* Push one 208 Hz raw LSM6DSL sample (gyro xyz, accel xyz in int16 register order). */
void typing_nn_push_imu(const int16_t g_raw[3], const int16_t a_raw[3]);

/* Step the NN directly with a precomputed 56-dim feature vector (for host verification tests). */
uint8_t typing_nn_step_feat(const float feat[56], float *out_probs);
