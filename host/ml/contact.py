"""Real-time per-pod skin-electrode contact quality estimator (works with leadoff ON or OFF).

Combines three physical indicators on each of the 8 pods:
  1. Passive 50/60 Hz mains-hum pickup (Goertzel / Hann-windowed DFT on RAW unfiltered EMG before
     any notch filter): high skin-electrode impedance (> 1 MOhm / lifting pad) acts like an antenna
     and causes the 50 Hz spectral line to spike sharply relative to adjacent frequencies (35 / 65 Hz).
  2. DC electrode offset (from T_DIAG or raw 24-bit mean) + ADS1298 rail/clip flags.
  3. ADS1298 hardware 6 nA DC lead-off bits (when leadoff is enabled).
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional

import numpy as np

from .schema import DEFAULT_EMG_FS


def _goertzel_rms(x: np.ndarray, fs: float, freq_hz: float) -> np.ndarray:
    """Hann-windowed single-frequency RMS amplitude [8] in same units as x ([N, 8])."""
    n = x.shape[0]
    if n < 32:
        return np.zeros(x.shape[1], dtype=np.float32)
    win = np.hanning(n).astype(np.float64)
    w_sum = np.sum(win)
    t = np.arange(n, dtype=np.float64)
    ang = 2.0 * math.pi * freq_hz * t / fs
    c = np.cos(ang) * win
    s = np.sin(ang) * win
    xc = x.astype(np.float64) - np.mean(x, axis=0, keepdims=True)
    re = c @ xc
    im = s @ xc
    # Peak amplitude = 2 * mag / sum(win); RMS = peak / sqrt(2)
    mag = np.sqrt(re * re + im * im)
    return ((math.sqrt(2.0) / max(1e-9, w_sum)) * mag).astype(np.float32)


class ContactQualityMonitor:
    """Maintains a rolling 0.5 s raw-EMG ring buffer and scores each pod's skin contact (0..100)."""

    def __init__(self, emg_fs: float = DEFAULT_EMG_FS, mains_hz: float = 50.0, window_s: float = 0.5):
        self.emg_fs = float(emg_fs)
        self.mains_hz = float(mains_hz if mains_hz in (50.0, 60.0) else 50.0)
        self.win_n = max(128, int(round(window_s * self.emg_fs)))
        self.reset()

    def reset(self) -> None:
        self.ring = np.zeros((self.win_n, 8), dtype=np.float32)
        self.pos = 0
        self.filled = 0
        self.last_diag: Optional[dict] = None
        self._last_report: Optional[dict] = None

    def configure(self, emg_fs: Optional[float] = None, mains_hz: Optional[float] = None) -> None:
        changed = False
        if emg_fs is not None and float(emg_fs) != self.emg_fs:
            self.emg_fs = float(emg_fs)
            self.win_n = max(128, int(round(0.5 * self.emg_fs)))
            changed = True
        if mains_hz is not None and float(mains_hz) in (50.0, 60.0) and float(mains_hz) != self.mains_hz:
            self.mains_hz = float(mains_hz)
        if changed:
            self.reset()

    def push_raw_emg(self, volts: np.ndarray) -> None:
        """Push raw [N, 8] EMG in Volts (before notch/bandpass filtering)."""
        if volts is None or len(volts) == 0:
            return
        arr = np.asarray(volts, dtype=np.float32)
        n = len(arr)
        if n >= self.win_n:
            self.ring[:] = arr[-self.win_n:]
            self.pos = 0
            self.filled = self.win_n
            return
        end = self.pos + n
        if end <= self.win_n:
            self.ring[self.pos:end] = arr
        else:
            first = self.win_n - self.pos
            self.ring[self.pos:] = arr[:first]
            self.ring[:n - first] = arr[first:]
        self.pos = end % self.win_n
        self.filled = min(self.win_n, self.filled + n)

    def push_diag(self, diag: dict) -> None:
        self.last_diag = dict(diag)

    def evaluate(self) -> dict:
        """Compute current per-pod contact quality report (safe to call at 2-4 Hz)."""
        if self.filled < 128:
            pods = [
                {"pod": c + 1, "status": "unknown", "score": 0, "hum_uv": 0.0, "hum_ratio": 0.0,
                 "dc_mv": 0.0, "reason": "waiting for signal"}
                for c in range(8)
            ]
            return {"overall": "unknown", "good_count": 0, "mains_hz": self.mains_hz, "pods": pods}

        if self.filled == self.win_n:
            seg = np.vstack([self.ring[self.pos:], self.ring[:self.pos]]) if self.pos else self.ring
        else:
            seg = self.ring[:self.filled]

        uv = seg * 1e6
        hum_uv = _goertzel_rms(uv, self.emg_fs, self.mains_hz)
        ref_lo = _goertzel_rms(uv, self.emg_fs, self.mains_hz - 15.0)
        ref_hi = _goertzel_rms(uv, self.emg_fs, self.mains_hz + 15.0)
        ref_uv = 0.5 * (ref_lo + ref_hi)
        hum_ratio = hum_uv / (ref_uv + 1.5)

        # Raw DC in mV (prefer T_DIAG if present, else raw window mean)
        diag = self.last_diag or {}
        if "dc_mv" in diag and len(diag["dc_mv"]) == 8:
            dc_mv = np.asarray(diag["dc_mv"], dtype=np.float32)
        else:
            dc_mv = (np.mean(seg, axis=0) * 1e3).astype(np.float32)

        loff_p = int(diag.get("loff_p", 0))
        loff_n = int(diag.get("loff_n", 0))
        rail = int(diag.get("rail", 0))
        clip = int(diag.get("clip", 0))

        pods: List[dict] = []
        good_count = 0
        worst_rank = 0  # 0=good, 1=fair, 2=poor, 3=open

        for c in range(8):
            h = float(hum_uv[c])
            hr = float(hum_ratio[c])
            dc = float(dc_mv[c])
            adc = abs(dc)
            is_lo = bool(((loff_p >> c) & 1) or ((loff_n >> c) & 1))
            is_rail = bool((rail >> c) & 1)
            is_clip = bool((clip >> c) & 1)

            reasons = []
            if is_lo:
                reasons.append("lead-off")
            if is_rail:
                reasons.append("railed")
            elif is_clip:
                reasons.append("clipping")
            if adc > 250.0:
                reasons.append(f"DC {dc:+.0f}mV")
            elif adc > 140.0:
                reasons.append(f"high DC {dc:+.0f}mV")
            if h > 600.0:
                reasons.append(f"{int(self.mains_hz)}Hz {h:.0f}µV")
            elif h > 180.0:
                reasons.append(f"hum {h:.0f}µV")

            # Score & tier
            if is_lo or is_rail or adc > 280.0 or h > 800.0:
                status = "open"
                score = 0
                rank = 3
            elif is_clip or adc > 160.0 or h > 220.0 or (hr > 14.0 and h > 90.0):
                status = "poor"
                score = int(np.clip(45.0 - (h - 90.0) * 0.05 - max(0.0, adc - 140.0) * 0.2, 10, 45))
                rank = 2
            elif adc > 90.0 or h > 75.0 or (hr > 7.5 and h > 35.0):
                status = "fair"
                score = int(np.clip(78.0 - (h - 35.0) * 0.15 - max(0.0, adc - 70.0) * 0.2, 50, 78))
                rank = 1
            else:
                status = "good"
                score = int(np.clip(100.0 - h * 0.2 - adc * 0.15, 80, 100))
                rank = 0
                good_count += 1

            worst_rank = max(worst_rank, rank)
            pods.append({
                "pod": c + 1,
                "status": status,
                "score": score,
                "hum_uv": round(h, 1),
                "hum_ratio": round(hr, 1),
                "dc_mv": round(dc, 1),
                "reason": ", ".join(reasons) if reasons else "clean contact",
            })

        overall = ("good", "fair", "poor", "open")[worst_rank]
        self._last_report = {
            "overall": overall,
            "good_count": good_count,
            "mains_hz": self.mains_hz,
            "pods": pods,
        }
        return self._last_report
