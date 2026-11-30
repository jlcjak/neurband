"""50 Hz EMG + IMU feature extraction (matched bit-for-bit between offline training & live streaming)
plus automatic onset/offset trimming for keybind-bracketed training spans.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from .schema import DEFAULT_EMG_FS, FEATURE_DIM, HOP_S, WIN_S

ZC_THRESH_UV = 4.0   # deadzone for zero-crossings & slope sign changes (sensitive to soft 20 uV holds)
EMG_CLIP_UV = 500.0  # soft-clip ceiling to neutralize brief pod-shear spikes (e.g. >5000 uV during fast wrist roll)


def _make_emg_filters(fs: float, mains_hz: float = 50.0, band_dsp: bool = False) -> List[np.ndarray]:
    nyq = 0.5 * fs
    hi = min(450.0, nyq * 0.9)
    if band_dsp:
        # Matches firmware_c/src/typing_nn.c + export_band_c.py bit-for-bit:
        # 2nd-order 20-450 Hz Butterworth BP (2 SOS) + 50 Hz mains notch (1 SOS) = 3 SOS
        sos_list = [signal.butter(2, [20.0 / nyq, hi / nyq], btype="bandpass", output="sos")]
        if mains_hz in (50.0, 60.0) and mains_hz < nyq * 0.95:
            b, a = signal.iirnotch(mains_hz / nyq, 30.0)
            sos_list.append(signal.tf2sos(b, a))
        return sos_list
    sos_list = [signal.butter(4, [20.0 / nyq, hi / nyq], btype="bandpass", output="sos")]
    if mains_hz in (50.0, 60.0):
        for harm in (1, 2):
            f0 = mains_hz * harm
            if f0 < nyq * 0.95:
                b, a = signal.iirnotch(f0 / nyq, 30.0)
                sos_list.append(signal.tf2sos(b, a))
    return sos_list


def _fast_tanh_np(x: np.ndarray) -> np.ndarray:
    xc = np.clip(x, -3.0, 3.0)
    x2 = xc * xc
    return xc * (27.0 + x2) / (27.0 + 9.0 * x2)


def compute_emg_window_features(win_uv: np.ndarray) -> np.ndarray:
    """win_uv: [W, 8] float32/float64 filtered EMG in uV -> [40] float32 feature vector.

    Features (all artifact-clipped at +-500 uV):
      0..7  : log1p(RMS)                          — absolute per-pod activation level
      8..15 : log1p(RMS) - mean(log1p(RMS))       — force-invariant 8-pod spatial fingerprint
      16..23: log1p(WL/W) - log1p(RMS)            — force-invariant spectral/firing-rate proxy
      24..31: ZC_rate (4 uV deadzone)             — zero-crossing rate
      32..39: SSC_rate (4 uV deadzone)            — slope-sign-change rate
    """
    raw = win_uv.astype(np.float32, copy=False)
    # Soft-clip extreme electrode-shear motion artifacts without distorting physiological 5..250 uV EMG
    w = (EMG_CLIP_UV * np.tanh(raw / EMG_CLIP_UV)).astype(np.float32)
    rms = np.sqrt(np.mean(w * w, axis=0) + 1e-6)
    log_rms = np.log1p(rms)
    rel_log_rms = log_rms - float(np.mean(log_rms))

    dw = np.diff(w, axis=0)
    wl = np.mean(np.abs(dw), axis=0)  # normalized waveform length
    freq_ratio = np.log1p(wl) - log_rms

    # Zero crossings with deadzone
    s0, s1 = w[:-1], w[1:]
    zc = np.mean(((s0 * s1) < 0.0) & (np.abs(s1 - s0) >= ZC_THRESH_UV), axis=0)

    # Slope sign changes with deadzone
    d0, d1 = dw[:-1], dw[1:]
    ssc = np.mean(((d0 * d1) < 0.0) & ((np.abs(d0) >= ZC_THRESH_UV) | (np.abs(d1) >= ZC_THRESH_UV)), axis=0)

    return np.concatenate([
        log_rms,
        rel_log_rms,
        freq_ratio,
        zc.astype(np.float32),
        ssc.astype(np.float32),
    ]).astype(np.float32)


def compute_imu_window_features(
    imu_win: np.ndarray,
    emg_log_rms: Optional[np.ndarray] = None,
    signed_imu: bool = False,
) -> np.ndarray:
    """imu_win: [M, 6] float32 [ax, ay, az (g), gx, gy, gz (dps)] -> [16] orientation-invariant features.

    Deliberately excludes raw static gravity (mean_a) so wrist tilt / rotation never leaks into classification!
    When signed_imu=True (handwriting/typing), keeps signed gyro & signed accel slope so stroke direction
    (left vs right, CW vs CCW, b vs d) is preserved.
    """
    if emg_log_rms is not None and len(emg_log_rms) == 8:
        emg_mean = float(np.mean(emg_log_rms))
        emg_max = float(np.max(emg_log_rms))
        emg_std = float(np.std(emg_log_rms))
    else:
        emg_mean = emg_max = emg_std = 0.0

    if imu_win is None or len(imu_win) == 0:
        return np.array([0.0, 0.0, 0.0, emg_mean, emg_max, emg_std] + [0.0] * 10, dtype=np.float32)

    a = imu_win[:, :3].astype(np.float32, copy=False)
    g = imu_win[:, 3:6].astype(np.float32, copy=False)

    mean_a = np.mean(a, axis=0)
    std_a = np.std(a, axis=0)
    # High-pass impact proxy: deviation from local mean (orientation & scale-offset invariant!)
    da = a - mean_a[None, :]
    da_mag = np.linalg.norm(da, axis=1)
    impact_peak = float(np.max(da_mag))
    impact_rms = float(np.sqrt(np.mean(da_mag * da_mag) + 1e-8))

    if len(a) >= 2:
        jerk = float(np.max(np.linalg.norm(np.diff(a, axis=0), axis=1)))
    else:
        jerk = 0.0

    if signed_imu:
        gs = g * 0.01
        mean_g = np.mean(gs, axis=0)
        peak_idx = np.argmax(np.abs(gs), axis=0)
        peak_g = gs[peak_idx, np.arange(3)]
        mag_g = float(np.mean(np.linalg.norm(gs, axis=1)))
        a_dir = (a[-1] - a[0]) if len(a) >= 2 else std_a
        return np.array([
            impact_peak, impact_rms, jerk,
            emg_mean, emg_max, emg_std,
            a_dir[0], a_dir[1], a_dir[2],
            mean_g[0], mean_g[1], mean_g[2],
            peak_g[0], peak_g[1], peak_g[2],
            mag_g,
        ], dtype=np.float32)

    # Normalize gyro to ~O(1) by dividing by 100 dps; use unsigned magnitudes so CW & CCW roll are symmetric
    gn = np.abs(g * 0.01)
    mean_g = np.mean(gn, axis=0)
    peak_g = np.max(gn, axis=0)
    mag_g = float(np.mean(np.linalg.norm(gn, axis=1)))

    return np.array([
        impact_peak, impact_rms, jerk,
        emg_mean, emg_max, emg_std,
        std_a[0], std_a[1], std_a[2],
        mean_g[0], mean_g[1], mean_g[2],
        peak_g[0], peak_g[1], peak_g[2],
        mag_g,
    ], dtype=np.float32)


class FeatureExtractor:
    """Stateful real-time 50 Hz feature extractor for streaming EMG (2 kSPS) + IMU (208 Hz / 104 Hz)."""

    def __init__(self, emg_fs: float = DEFAULT_EMG_FS, mains_hz: float = 50.0,
                 win_s: float = WIN_S, hop_s: float = HOP_S, signed_imu: bool = False,
                 band_dsp: bool = False):
        self.emg_fs = float(emg_fs)
        self.mains_hz = float(mains_hz)
        self.win_n = max(16, int(round(win_s * self.emg_fs)))
        self.hop_n = max(8, int(round(hop_s * self.emg_fs)))
        self.signed_imu = bool(signed_imu)
        self.band_dsp = bool(band_dsp)
        self.sos_list = _make_emg_filters(self.emg_fs, self.mains_hz, band_dsp=self.band_dsp)
        self._b_dc = np.array([0.998, -0.998], dtype=np.float64)
        self._a_dc = np.array([1.0, -0.998], dtype=np.float64)
        self.reset()

    def set_band_dsp(self, band_dsp: bool) -> None:
        if bool(band_dsp) != self.band_dsp:
            self.band_dsp = bool(band_dsp)
            self.sos_list = _make_emg_filters(self.emg_fs, self.mains_hz, band_dsp=self.band_dsp)
            self.reset()

    def reset(self) -> None:
        self.zi_dc = np.zeros((1, 8), dtype=np.float64)
        self.zi = [np.zeros((s.shape[0], 2, 8), dtype=np.float64) for s in self.sos_list]
        self.seeded = False
        self.emg_ring = np.zeros((self.win_n, 8), dtype=np.float32)
        self.emg_filled = 0
        self.hop_accum = 0
        self.last_sample_idx = 0
        # Keep recent ~150 ms of IMU rows with sample index timestamps
        self.imu_buf: List[Tuple[int, np.ndarray]] = []
        self._imu_decim_phase = 0
        self.last_rms_uv = np.zeros(8, dtype=np.float32)

    def _filter_emg(self, volts: np.ndarray) -> np.ndarray:
        x = np.asarray(volts, dtype=np.float64) * 1e6  # uV
        if len(x) == 0:
            return np.zeros((0, 8), dtype=np.float32)
        if not self.seeded:
            if self.band_dsp:
                self.zi_dc = signal.lfilter_zi(self._b_dc, self._a_dc)[:, None] * x[0:1, :]
                for i, sos in enumerate(self.sos_list):
                    self.zi[i] = np.zeros((sos.shape[0], 2, 8), dtype=np.float64)
            else:
                for i, sos in enumerate(self.sos_list):
                    zi1 = signal.sosfilt_zi(sos)
                    self.zi[i] = zi1[:, :, None] * x[0:1, :]
            self.seeded = True
        y = x
        if self.band_dsp:
            y, self.zi_dc = signal.lfilter(self._b_dc, self._a_dc, y, axis=0, zi=self.zi_dc)
        for i, sos in enumerate(self.sos_list):
            y, self.zi[i] = signal.sosfilt(sos, y, axis=0, zi=self.zi[i])
        return y.astype(np.float32)

    def push_imu(self, imu_rows: np.ndarray, imu_samples: np.ndarray) -> None:
        if imu_rows is None or len(imu_rows) == 0:
            return
        for s_idx, row in zip(imu_samples, imu_rows):
            if self.band_dsp:
                # Decimate 208 Hz -> 104 Hz to match on-band imu.c slow_hid=true 1:1
                self._imu_decim_phase ^= 1
                if self._imu_decim_phase == 0:
                    continue
            self.imu_buf.append((int(s_idx), np.asarray(row, dtype=np.float32)))
        if len(self.imu_buf) > 80:
            self.imu_buf = self.imu_buf[-80:]

    def push_emg(self, volts: np.ndarray, start_sample_idx: int) -> List[Tuple[int, np.ndarray, np.ndarray]]:
        """Push [N, 8] Volts starting at hardware start_sample_idx.

        Returns list of (end_sample_idx, feat[56], rms_uv[8]) for every completed 20 ms hop.
        """
        uv = self._filter_emg(volts)
        out: List[Tuple[int, np.ndarray, np.ndarray]] = []
        n = len(uv)
        pos = 0
        while pos < n:
            need = self.hop_n - self.hop_accum
            take = min(need, n - pos)
            chunk = uv[pos:pos + take]
            # Roll emg_ring left by take
            if take >= self.win_n:
                self.emg_ring[:] = chunk[-self.win_n:]
                self.emg_filled = self.win_n
            else:
                self.emg_ring[:-take] = self.emg_ring[take:]
                self.emg_ring[-take:] = chunk
                self.emg_filled = min(self.win_n, self.emg_filled + take)
            pos += take
            self.hop_accum += take
            cur_end = int(start_sample_idx) + pos
            self.last_sample_idx = cur_end

            if self.hop_accum >= self.hop_n:
                self.hop_accum = 0
                if self.emg_filled >= self.win_n:
                    emg_f = compute_emg_window_features(self.emg_ring)
                    rms_uv = np.sqrt(np.mean(self.emg_ring * self.emg_ring, axis=0) + 1e-6).astype(np.float32)
                    self.last_rms_uv = rms_uv
                    w0 = cur_end - self.win_n
                    imu_rows = [r for s, r in self.imu_buf if w0 <= s <= cur_end]
                    if not imu_rows and self.imu_buf:
                        imu_rows = [self.imu_buf[-1][1]]
                    imu_arr = np.stack(imu_rows, axis=0) if imu_rows else np.zeros((0, 6), dtype=np.float32)
                    imu_f = compute_imu_window_features(imu_arr, emg_log_rms=emg_f[:8], signed_imu=self.signed_imu)
                    feat = np.concatenate([emg_f, imu_f], axis=0)
                    out.append((cur_end, feat, rms_uv))
                    # Prune very old IMU samples
                    cutoff = cur_end - 3 * self.win_n
                    if self.imu_buf and self.imu_buf[0][0] < cutoff:
                        self.imu_buf = [(s, r) for s, r in self.imu_buf if s >= cutoff]
        return out


def extract_session_features(
    emg_volts: np.ndarray,
    sample_index: np.ndarray,
    imu: Optional[np.ndarray],
    imu_sample: Optional[np.ndarray],
    emg_fs: float = DEFAULT_EMG_FS,
    mains_hz: float = 50.0,
    signed_imu: bool = False,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Offline vectorized/matched feature extraction over a recorded session.

    Returns:
        frame_samples: [T] int64 hardware sample index at the end of each 20 ms frame
        features:      [T, 56] float32 feature matrix
        rms_env:       [T, 8] float32 per-pod RMS in uV (useful for auto-trimming & pressure)
    """
    sos_list = _make_emg_filters(emg_fs, mains_hz)
    x = np.asarray(emg_volts, dtype=np.float64) * 1e6
    y = x
    for sos in sos_list:
        zi1 = signal.sosfilt_zi(sos)
        zi = zi1[:, :, None] * y[0:1, :]
        y, _ = signal.sosfilt(sos, y, axis=0, zi=zi)
    uv = y.astype(np.float32)

    win_n = max(16, int(round(WIN_S * emg_fs)))
    hop_n = max(8, int(round(HOP_S * emg_fs)))
    n = len(uv)
    if n < win_n:
        return np.zeros(0, np.int64), np.zeros((0, FEATURE_DIM), np.float32), np.zeros((0, 8), np.float32)

    ends = np.arange(win_n, n + 1, hop_n, dtype=np.int64)
    t_len = len(ends)
    feats = np.zeros((t_len, FEATURE_DIM), dtype=np.float32)
    rms_env = np.zeros((t_len, 8), dtype=np.float32)
    frame_samples = sample_index[ends - 1].astype(np.int64)

    has_imu = imu is not None and imu_sample is not None and len(imu) > 0
    if has_imu:
        imu_arr = np.asarray(imu, dtype=np.float32)
        imu_idx = np.asarray(imu_sample, dtype=np.int64)
        # Ensure sorted for fast searchsorted
        order = np.argsort(imu_idx)
        imu_idx = imu_idx[order]
        imu_arr = imu_arr[order]

    for i, e in enumerate(ends):
        w = uv[e - win_n:e]
        emg_f = compute_emg_window_features(w)
        rms_env[i] = np.sqrt(np.mean(w * w, axis=0) + 1e-6)
        if has_imu:
            s0 = int(sample_index[e - win_n])
            s1 = int(sample_index[e - 1])
            lo = int(np.searchsorted(imu_idx, s0, side="left"))
            hi = int(np.searchsorted(imu_idx, s1, side="right"))
            if hi > lo:
                imu_f = compute_imu_window_features(imu_arr[lo:hi], emg_log_rms=emg_f[:8], signed_imu=signed_imu)
            elif lo > 0:
                imu_f = compute_imu_window_features(imu_arr[lo - 1:lo], emg_log_rms=emg_f[:8], signed_imu=signed_imu)
            else:
                imu_f = compute_imu_window_features(None, emg_log_rms=emg_f[:8], signed_imu=signed_imu)
        else:
            imu_f = compute_imu_window_features(None, emg_log_rms=emg_f[:8], signed_imu=signed_imu)
        feats[i, :40] = emg_f
        feats[i, 40:] = imu_f

    return frame_samples, feats, rms_env


def extract_band_session_features(
    emg_volts: np.ndarray,
    sample_index: np.ndarray,
    imu: Optional[np.ndarray],
    imu_sample: Optional[np.ndarray],
    emg_fs: float = DEFAULT_EMG_FS,
    mains_hz: float = 50.0,
    signed_imu: bool = True,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Gap-repaired, bit-exact nRF52832 Band DSP feature extractor for offline training.

    1. Reconstructs the uniform hardware sample timeline across any BLE packet drops so filters run at
       the true 2000 Hz rate with zero time-compression or DC-step ringing, while computing RMS/WL/ZC/SSC
       strictly on actually received samples in each 100 ms window.
    2. Matches firmware_c/src/typing_nn.c 1-to-1: 1st-order DC blocker (alpha=0.002) + 3-SOS (2nd-order
       20-450 Hz BP + 50 Hz notch) + fast_tanh +-500 uV soft-clip + 104 Hz IMU decimation.

    Returns: (frame_samples[T], feats[T, 56], valid_frac[T])
    """
    raw_uv = np.asarray(emg_volts, dtype=np.float64) * 1e6
    sidx = np.asarray(sample_index, dtype=np.int64)
    win_n = max(16, int(round(WIN_S * emg_fs)))
    hop_n = max(8, int(round(HOP_S * emg_fs)))
    if len(sidx) < win_n:
        return np.zeros(0, np.int64), np.zeros((0, FEATURE_DIM), np.float32), np.zeros(0, np.float32)

    t0, t1 = int(sidx[0]), int(sidx[-1])
    span = t1 - t0 + 1
    if span < win_n or span > int(emg_fs * 3600):
        return np.zeros(0, np.int64), np.zeros((0, FEATURE_DIM), np.float32), np.zeros(0, np.float32)

    rel = sidx - t0
    finite_rows = np.all(np.isfinite(raw_uv), axis=1)
    rel_v = rel[finite_rows]
    uv_v = raw_uv[finite_rows]
    if len(rel_v) < win_n:
        return np.zeros(0, np.int64), np.zeros((0, FEATURE_DIM), np.float32), np.zeros(0, np.float32)

    valid = np.zeros(span, dtype=bool)
    valid[rel_v] = True
    grid = np.empty((span, 8), dtype=np.float64)
    if len(rel_v) == span:
        grid[:] = uv_v
    else:
        t_all = np.arange(span, dtype=np.float64)
        t_rec = rel_v.astype(np.float64)
        for c in range(8):
            grid[:, c] = np.interp(t_all, t_rec, uv_v[:, c])

    b_dc = np.array([0.998, -0.998], dtype=np.float64)
    a_dc = np.array([1.0, -0.998], dtype=np.float64)
    zi_dc = signal.lfilter_zi(b_dc, a_dc)[:, None] * grid[0:1, :]
    v, _ = signal.lfilter(b_dc, a_dc, grid, axis=0, zi=zi_dc)

    for sos in _make_emg_filters(emg_fs, mains_hz, band_dsp=True):
        v = signal.sosfilt(sos, v, axis=0)
    w = (EMG_CLIP_UV * _fast_tanh_np(v.astype(np.float32) * (1.0 / EMG_CLIP_UV))).astype(np.float32)

    valid_f = valid.astype(np.float32)
    pair_valid = (valid[:-1] & valid[1:]).astype(np.float32)
    trip_valid = (valid[:-2] & valid[1:-1] & valid[2:]).astype(np.float32)

    w2 = (w * w) * valid_f[:, None]
    dw = np.diff(w, axis=0)
    abs_dw = np.abs(dw) * pair_valid[:, None]
    zc_arr = (((w[:-1] * w[1:]) < 0.0) & (np.abs(dw) >= ZC_THRESH_UV)).astype(np.float32) * pair_valid[:, None]
    ssc_arr = (
        ((dw[:-1] * dw[1:]) < 0.0) & ((np.abs(dw[:-1]) >= ZC_THRESH_UV) | (np.abs(dw[1:]) >= ZC_THRESH_UV))
    ).astype(np.float32) * trip_valid[:, None]

    cs_v = np.concatenate([[0.0], np.cumsum(valid_f)])
    cs_pv = np.concatenate([[0.0], np.cumsum(pair_valid)])
    cs_tv = np.concatenate([[0.0], np.cumsum(trip_valid)])
    cs_w2 = np.vstack([np.zeros((1, 8), np.float32), np.cumsum(w2, axis=0)])
    cs_dw = np.vstack([np.zeros((1, 8), np.float32), np.cumsum(abs_dw, axis=0)])
    cs_zc = np.vstack([np.zeros((1, 8), np.float32), np.cumsum(zc_arr, axis=0)])
    cs_ssc = np.vstack([np.zeros((1, 8), np.float32), np.cumsum(ssc_arr, axis=0)])

    starts = np.arange(0, span - win_n + 1, hop_n, dtype=np.int64)
    ends = starts + win_n
    t_len = len(starts)
    frame_samples = (t0 + ends - 1).astype(np.int64)

    cnt_v = np.maximum(1.0, cs_v[ends] - cs_v[starts])
    cnt_pv = np.maximum(1.0, cs_pv[ends - 1] - cs_pv[starts])
    cnt_tv = np.maximum(1.0, cs_tv[ends - 2] - cs_tv[starts])
    valid_frac = ((cs_v[ends] - cs_v[starts]) / float(win_n)).astype(np.float32)

    rms = np.sqrt((cs_w2[ends] - cs_w2[starts]) / cnt_v[:, None] + 1e-6)
    lr = np.log1p(rms)
    mu = lr.mean(axis=1, keepdims=True)
    wl = (cs_dw[ends - 1] - cs_dw[starts]) / cnt_pv[:, None]
    zc = (cs_zc[ends - 1] - cs_zc[starts]) / cnt_pv[:, None]
    ssc = (cs_ssc[ends - 2] - cs_ssc[starts]) / cnt_tv[:, None]

    feats = np.zeros((t_len, FEATURE_DIM), dtype=np.float32)
    feats[:, 0:8] = lr
    feats[:, 8:16] = lr - mu
    feats[:, 16:24] = np.log1p(wl) - lr
    feats[:, 24:32] = zc
    feats[:, 32:40] = ssc
    feats[:, 43] = mu[:, 0]
    feats[:, 44] = lr.max(axis=1)
    feats[:, 45] = lr.std(axis=1)

    if imu is not None and imu_sample is not None and len(imu) > 2:
        order = np.argsort(imu_sample)
        imu_arr = np.asarray(imu, dtype=np.float32)[order][::2]  # 208 Hz -> 104 Hz matching imu.c slow_hid
        imu_idx = np.asarray(imu_sample, dtype=np.int64)[order][::2]
        for fi in range(t_len):
            e_s = int(frame_samples[fi])
            w0_s = e_s - win_n
            lo = int(np.searchsorted(imu_idx, w0_s, side="left"))
            hi = int(np.searchsorted(imu_idx, e_s, side="right"))
            if hi <= lo and lo > 0:
                lo, hi = lo - 1, lo
            if hi > lo:
                feats[fi, 40:] = compute_imu_window_features(
                    imu_arr[lo:hi], emg_log_rms=feats[fi, :8], signed_imu=signed_imu
                )

    bad_fr = valid_frac < 0.20
    if np.any(bad_fr) and not np.all(bad_fr):
        good_idx = np.where(~bad_fr)[0]
        bad_idx = np.where(bad_fr)[0]
        nearest = good_idx[np.clip(np.searchsorted(good_idx, bad_idx), 0, len(good_idx) - 1)]
        feats[bad_idx, :40] = feats[nearest, :40]
        feats[bad_idx, 43:46] = feats[nearest, 43:46]

    return frame_samples, feats, valid_frac


def auto_trim_span(
    frame_samples: np.ndarray,
    feats: np.ndarray,
    rms_env: np.ndarray,
    start_sample: int,
    end_sample: int,
    kind: str,
    emg_fs: float = DEFAULT_EMG_FS,
) -> List[Tuple[int, int]]:
    """Snap a loose keybind-bracketed span [start_sample, end_sample] to true muscle/IMU onset & offset.

    Returns a list of (trim_start_sample, trim_end_sample) sub-spans:
      - For 'held': 1 trimmed core steady-state span (removes ~150-250 ms keypress ramp-in/out).
      - For 'timeframe': 1 or more tight burst spans (e.g., if user did a double-tap inside one key hold,
        returns both individual tap bursts so the 50 Hz atomic detector gets crisp positive windows!).
    """
    if len(frame_samples) == 0 or end_sample <= start_sample:
        return [(start_sample, end_sample)]

    lo = int(np.searchsorted(frame_samples, start_sample, side="left"))
    hi = int(np.searchsorted(frame_samples, end_sample, side="right"))
    if hi - lo < 3:
        return [(start_sample, end_sample)]

    # Combined normalized activity score: mean log-RMS EMG + IMU impact peak
    emg_act = np.mean(np.log1p(rms_env[lo:hi]), axis=1)
    # Estimate local baseline from 25th percentile of outside context (+-1 s) or within bracket
    ctx_lo = max(0, lo - 50)
    ctx_hi = min(len(frame_samples), hi + 50)
    base_emg = float(np.percentile(np.mean(np.log1p(rms_env[ctx_lo:ctx_hi]), axis=1), 20))
    emg_above = np.maximum(0.0, emg_act - base_emg)

    if kind == "held":
        # Trim reaction lead-in / release lag: keep core where activity >= 35% of 85th-percentile peak
        peak = float(np.percentile(emg_above, 85)) if len(emg_above) else 0.0
        if peak < 0.15:
            # Fallback: trim 15% from each end (capped at 200 ms)
            pad = min(int(0.20 * emg_fs), int(0.15 * (end_sample - start_sample)))
            return [(start_sample + pad, max(start_sample + pad + 1, end_sample - pad))]
        active = np.where(emg_above >= 0.35 * peak)[0]
        if len(active) < 2:
            pad = min(int(0.18 * emg_fs), int(0.15 * (end_sample - start_sample)))
            return [(start_sample + pad, max(start_sample + pad + 1, end_sample - pad))]
        # Shrink inward by 1 frame (20 ms) on each side to stay cleanly inside steady-state hold
        a0 = int(active[0]) + (1 if active[-1] - active[0] >= 4 else 0)
        a1 = int(active[-1]) - (1 if active[-1] - active[0] >= 4 else 0)
        return [(int(frame_samples[lo + a0]), int(frame_samples[lo + a1]))]

    # Timeframe / tap gestures: combine EMG burst + IMU impact spike (feature index 40 = impact_peak)
    imu_imp = feats[lo:hi, 40]
    emg_norm = emg_above / (float(np.max(emg_above)) + 1e-5)
    imu_norm = imu_imp / (float(np.max(imu_imp)) + 1e-5) if float(np.max(imu_imp)) > 0.08 else np.zeros_like(imu_imp)
    score = 0.55 * emg_norm + 0.45 * imu_norm

    # Detect distinct peaks separated by >= 140 ms (7 frames @ 50 Hz)
    peaks, _ = signal.find_peaks(score, height=0.42, distance=7, prominence=0.22)
    if len(peaks) == 0:
        peaks = np.array([int(np.argmax(score))])

    # Bracket each tap burst tightly: [-20 ms .. +60 ms] around peak (1 frame before, 3 frames after)
    bursts: List[Tuple[int, int]] = []
    for pk in peaks:
        b0 = max(0, int(pk) - 1)
        b1 = min(hi - lo - 1, int(pk) + 3)
        bursts.append((int(frame_samples[lo + b0]), int(frame_samples[lo + b1])))
    return bursts
