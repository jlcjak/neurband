"""GPU CTC trainer for nRF52832 On-Band EMG+IMU handwriting/typing.

Key optimizations (validated on multi-posture, bit-exact on-band int8 + Peak-Commit benchmarks):
  1. Bit-exact Band DSP parity: gap-repaired uniform 2000 Hz timeline + 1st-order DC blocker
     + 3-SOS (20-450 Hz BP + 50 Hz notch) + 104 Hz IMU decimation (matches firmware_c/src/typing_nn.c 1:1).
  2. Automatic signal hygiene: skips broken <0.14s Space slips & >55% BLE-dropped dead clips.
  3. Posture-transfer augmentation: per-pod static tonic posture offsets, 3D IMU forearm/gravity
     rotation (+-35 deg) & gain jitter, fixed feature-major circular pod bleed, and curriculum-ramped
     1-2 pod bad-contact/disconnection hardening (dead, open/railed hum, wideband, weak/dry).
  4. Posture-balanced + token-balanced sampling (cnt^0.38) with same-posture rest gaps so minority
     new postures (standing, jeans, chair) transfer cleanly without being drowned out by desk data.
  5. Soft Huber/Winsorized per-sample CTC loss damping after warmup so mistypes/outliers never hijack
     decision boundaries, plus EMA weight averaging over the second half of training.
"""
from __future__ import annotations

import copy
import datetime
import json
import math
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn

from .features import extract_band_session_features, extract_session_features
from .schema import DEFAULT_EMG_FS, FEATURE_DIM
from .typing_model import (
    TYPING_PRESETS,
    StreamingTypingCTC,
    quantize_weights_int8_copy,
    save_typing_checkpoint,
)
from .typing_schema import (
    BLANK_IDX,
    NUM_TYPING_CLASSES,
    TOKEN_TO_IDX,
    TYPING_MODELS_DIR,
    TYPING_SESSIONS_DIR,
    TYPING_TOKENS,
    WORD_PROMPTS,
    ensure_typing_dirs,
    text_to_ids,
)

# Natural English words used for realistic synthetic word splicing
SPLICE_WORDS: List[str] = list(dict.fromkeys(WORD_PROMPTS + [
    "she", "had", "has", "hand", "head", "said", "shed", "dash", "dish", "hard",
    "hold", "here", "help", "high", "home", "hope", "hour", "half", "hate", "heat",
    "send", "side", "some", "same", "soon", "such", "sure", "show", "shut", "sand",
    "done", "dark", "data", "date", "dead", "deal", "dear", "deep", "desk", "does",
    "used", "need", "read", "lead", "kind", "find", "mind", "wind", "land", "band",
    "when", "what", "where", "which", "while", "whose", "there", "these", "those",
    "should", "could", "would", "think", "thank", "thing", "first", "stand", "start",
    "shake", "shape", "share", "sharp", "shift", "shirt", "short", "shout", "shown",
    "add", "bad", "dad", "sad", "mad", "pad", "day", "did", "dog", "dot",
]))


@dataclass
class Clip:
    feats: np.ndarray       # [T, F] unnormalized 50 Hz features
    target: List[int]       # non-empty list of class IDs (1..36)
    text: str               # e.g. "a" or "hello"
    kind: str               # "char" or "word"
    donning_id: str
    session_id: str
    posture_id: str = "desk"


def infer_posture_id(session_id: str, donning_id: str = "") -> str:
    """Infer coarse posture/context bucket from session name or donning_id for balanced training."""
    s = f"{session_id} {donning_id}".lower()
    if "jeans_chair" in s or "chair_jeans" in s:
        return "jeans_chair"
    if "jeans_stand" in s or "stand_jeans" in s:
        return "jeans_stand"
    if "stand_desk" in s or "desk_stand" in s:
        return "stand_desk"
    if "stand" in s:
        return "stand"
    if "couch" in s or "sofa" in s or "bed" in s:
        return "couch"
    if "lap" in s or "jeans" in s or "leg" in s:
        return "lap"
    # Default seated desk (also merges single-token drill sessions like characters_enters_1 into desk)
    return "desk"


def _levenshtein(a: List[int], b: List[int]) -> int:
    n, m = len(a), len(b)
    if n == 0:
        return m
    if m == 0:
        return n
    dp = list(range(m + 1))
    for i in range(1, n + 1):
        prev = dp[0]
        dp[0] = i
        ai = a[i - 1]
        for j in range(1, m + 1):
            cur = dp[j]
            cost = 0 if ai == b[j - 1] else 1
            dp[j] = min(dp[j] + 1, dp[j - 1] + 1, prev + cost)
            prev = cur
    return dp[m]


def greedy_ctc_collapse(ids: List[int]) -> List[int]:
    out: List[int] = []
    prev = BLANK_IDX
    for c in ids:
        if c != BLANK_IDX and c != prev:
            out.append(int(c))
        prev = c
    return out


def _time_stretch(x: np.ndarray, factor: float) -> np.ndarray:
    t = len(x)
    new_t = max(4, int(round(t * factor)))
    if new_t == t:
        return x
    idx = np.linspace(0, t - 1, new_t, dtype=np.float32)
    lo = np.floor(idx).astype(np.int64)
    hi = np.minimum(lo + 1, t - 1)
    w = (idx - lo)[:, None]
    return ((1.0 - w) * x[lo] + w * x[hi]).astype(np.float32)


def _recompute_emg_globals(y: np.ndarray) -> None:
    """Keep cross-pod derived features strictly consistent with features.py & typing_nn.c:
      0..7  : log_rms[0..7]
      8..15 : rel_log_rms = log_rms - mean(log_rms)
      43..45: emg_mean, emg_max, emg_std
    """
    lr = y[:, 0:8]
    mu = lr.mean(axis=1, keepdims=True)
    y[:, 8:16] = lr - mu
    y[:, 43] = mu[:, 0]
    y[:, 44] = lr.max(axis=1)
    y[:, 45] = lr.std(axis=1)


def _rot3_matrix(rng: np.random.Generator, max_deg: float = 35.0) -> np.ndarray:
    """Random 3D rotation matrix (up to max_deg) simulating arm/wrist angle shift across postures."""
    axis = rng.normal(0.0, 1.0, size=3)
    axis /= (np.linalg.norm(axis) + 1e-8)
    ang = math.radians(float(rng.uniform(-max_deg, max_deg)))
    c, s = math.cos(ang), math.sin(ang)
    x, y, z = axis
    K = np.array([[0.0, -z, y], [z, 0.0, -x], [-y, x, 0.0]], dtype=np.float32)
    return (c * np.eye(3, dtype=np.float32) + s * K + (1.0 - c) * np.outer(axis, axis)).astype(np.float32)


def _augment_seq(x: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Per-clip EMG+IMU augmentation (speed stretch, contraction force scale, noise, SpecAugment)."""
    y = x.copy()
    if rng.random() < 0.72:
        y = _time_stretch(y, float(rng.uniform(0.78, 1.24)))
    if rng.random() < 0.60:
        y[:, 0:8] = np.clip(y[:, 0:8] + float(rng.uniform(-0.26, 0.26)), 0.0, 6.25)
    if rng.random() < 0.65:
        y += rng.normal(0.0, 0.05, size=y.shape).astype(np.float32)
    if len(y) > 10 and rng.random() < 0.30:
        w = int(rng.integers(1, 3))
        t0 = int(rng.integers(0, len(y) - w))
        y[t0:t0 + w] = 0.0
    _recompute_emg_globals(y)
    return y


def _augment_contact_seq(seq: np.ndarray, rng: np.random.Generator, contact_drop_prob: float = 0.42) -> np.ndarray:
    """Whole-sequence donning, posture-transfer, and bad-contact hardening across strokes + rest gaps.

    1. Circular adjacent-pod bleed (2-3 mm rotational shift on forearm, feature-major [T, 5, 8]).
    2. Per-pod static tonic anti-gravity posture offsets (transfers desk <-> stand_desk <-> jeans).
    3. 3D IMU forearm/gravity rotation (+-35 deg) + scale jitter + occasional gravity-leak damping.
    4. Realistic 1-2 pod bad-contact / disconnection failures (dead, open/railed hum, wideband, weak/dry).
    """
    y = seq.copy()
    T = len(y)
    emg_changed = False

    if rng.random() < 0.40:
        alpha = float(rng.uniform(0.05, 0.20))
        direction = 1 if rng.random() < 0.5 else -1
        emg = y[:, :40].reshape(T, 5, 8)
        shifted = np.roll(emg, shift=direction, axis=2)
        y[:, :40] = ((1.0 - alpha) * emg + alpha * shifted).reshape(T, 40)
        emg_changed = True

    if rng.random() < 0.65:
        # Per-pod static anti-gravity forearm posture offset
        offsets = rng.normal(0.0, 0.22, size=(1, 8)).astype(np.float32)
        y[:, 0:8] = np.clip(y[:, 0:8] + offsets, 0.0, 6.25)
        emg_changed = True

    if rng.random() < 0.65:
        # 3D IMU frame rotation + gyro/accel amplitude jitter (transfers desk strokes to tilted/vertical arms)
        R = _rot3_matrix(rng, max_deg=35.0)
        g_scale = float(rng.uniform(0.60, 1.75))
        a_scale = float(rng.uniform(0.65, 1.55))
        y[:, 40:43] *= a_scale
        y[:, 46:49] = (y[:, 46:49] @ R.T) * a_scale
        y[:, 49:52] = (y[:, 49:52] @ R.T) * g_scale
        y[:, 52:55] = (y[:, 52:55] @ R.T) * g_scale
        y[:, 55] *= g_scale

    # Occasional a_dir gravity-leak damping or IMU dropout so model never over-relies on desk-only gravity leak
    if rng.random() < 0.14:
        y[:, 46:49] *= float(rng.uniform(0.0, 0.30))
    elif rng.random() < 0.08:
        y[:, 40:43] = 0.0
        y[:, 46:56] = 0.0

    if contact_drop_prob > 0.0 and rng.random() < contact_drop_prob:
        n_drop = 1 if rng.random() < 0.72 else 2
        pods = rng.choice(8, size=n_drop, replace=False)
        for pod in pods:
            if T > 12 and rng.random() < 0.20:
                a = int(rng.integers(0, T // 2))
                b = int(rng.integers(max(a + 4, T // 2), T + 1))
                sl, m = slice(a, b), b - a
            else:
                sl, m = slice(0, T), T

            mode_r = float(rng.random())
            if mode_r < 0.26:
                lvl = float(rng.uniform(0.0, 1.15))
                y[sl, pod] = np.clip(lvl + rng.normal(0.0, 0.06, size=m), 0.0, 6.25)
                y[sl, 16 + pod] = float(rng.uniform(-0.55, 0.05)) + rng.normal(0.0, 0.04, size=m)
                y[sl, 24 + pod] = np.clip(rng.normal(0.005, 0.01, size=m), 0.0, 0.05)
                y[sl, 32 + pod] = np.clip(rng.normal(0.005, 0.01, size=m), 0.0, 0.06)
            elif mode_r < 0.56:
                lvl = float(rng.uniform(5.20, 6.22))
                y[sl, pod] = np.clip(lvl + rng.normal(0.0, 0.08, size=m), 0.0, 6.25)
                y[sl, 16 + pod] = float(rng.uniform(-1.35, -0.30)) + rng.normal(0.0, 0.12, size=m)
                y[sl, 24 + pod] = np.clip(float(rng.uniform(0.06, 0.28)) + rng.normal(0.0, 0.03, size=m), 0.0, 0.6)
                y[sl, 32 + pod] = np.clip(float(rng.uniform(0.10, 0.36)) + rng.normal(0.0, 0.03, size=m), 0.0, 0.8)
            elif mode_r < 0.80:
                lvl = float(rng.uniform(4.35, 6.05))
                y[sl, pod] = np.clip(lvl + rng.normal(0.0, 0.16, size=m), 0.0, 6.25)
                y[sl, 16 + pod] = float(rng.uniform(-0.65, 0.05)) + rng.normal(0.0, 0.09, size=m)
                y[sl, 24 + pod] = np.clip(float(rng.uniform(0.20, 0.40)) + rng.normal(0.0, 0.035, size=m), 0.0, 0.6)
                y[sl, 32 + pod] = np.clip(float(rng.uniform(0.28, 0.50)) + rng.normal(0.0, 0.035, size=m), 0.0, 0.8)
            else:
                floor = float(rng.uniform(2.5, 4.3))
                blend = float(rng.uniform(0.20, 0.50))
                y[sl, pod] = np.clip(blend * y[sl, pod] + (1.0 - blend) * floor + rng.normal(0.0, 0.14, size=m), 0.0, 6.25)
                y[sl, 16 + pod] = float(rng.uniform(-0.85, -0.25)) + rng.normal(0.0, 0.10, size=m)
                y[sl, 24 + pod] = np.clip(float(rng.uniform(0.15, 0.34)) + rng.normal(0.0, 0.035, size=m), 0.0, 0.6)
                y[sl, 32 + pod] = np.clip(float(rng.uniform(0.20, 0.44)) + rng.normal(0.0, 0.035, size=m), 0.0, 0.8)
        emg_changed = True

    if emg_changed:
        _recompute_emg_globals(y)
    return y


def load_typing_sessions(
    session_ids: List[str],
    sessions_root: Path = TYPING_SESSIONS_DIR,
    band_dsp: bool = True,
) -> Tuple[List[Clip], List[np.ndarray]]:
    """Load all active typing clips and clean idle/rest snippets from the selected sessions.

    When band_dsp=True (default), uses gap-repaired uniform-2000Hz nRF52832 Band DSP and skips
    broken <0.14s Space slips or >55% BLE-dropped dead clips.
    """
    clips: List[Clip] = []
    rest_snips: List[np.ndarray] = []

    for sid in session_ids:
        sdir = sessions_root / sid
        npz = sdir / "stream.npz"
        lbl_p = sdir / "typing_labels.json"
        if not npz.exists() or not lbl_p.exists():
            continue
        doc = json.loads(lbl_p.read_text())
        donning_id = str(doc.get("donning_id", sid))
        posture_id = infer_posture_id(sid, donning_id)
        with np.load(npz, allow_pickle=True) as z:
            meta = json.loads(str(z["meta"])) if "meta" in z else {}
            fs = float(meta.get("rate", DEFAULT_EMG_FS))
            emg = z["emg"]
            sidx = z["sample_index"] if "sample_index" in z else np.arange(len(emg), dtype=np.int64)
            imu = z["imu"] if "imu" in z else None
            imu_s = z["imu_sample"] if "imu_sample" in z else None

        if band_dsp:
            frame_s, feats, vfrac = extract_band_session_features(
                emg, sidx, imu, imu_s, emg_fs=fs, signed_imu=True
            )
        else:
            frame_s, feats, _ = extract_session_features(
                emg, sidx, imu, imu_s, emg_fs=fs, signed_imu=True
            )
            vfrac = np.ones(len(frame_s), dtype=np.float32)

        if len(frame_s) < 8:
            continue

        occupied = np.zeros(len(frame_s), dtype=bool)
        guard = int(0.15 * fs)
        for iv in doc.get("invalid_spans", []):
            m = (frame_s >= int(iv["start_sample"]) - guard) & (frame_s <= int(iv["end_sample"]) + guard)
            occupied |= m

        for sp in doc.get("spans", []):
            s0 = int(sp["start_sample"])
            s1 = int(sp["end_sample"])
            if sp.get("discarded"):
                occupied |= (frame_s >= s0 - guard) & (frame_s <= s1 + guard)
                continue
            text = str(sp.get("text", ""))
            ids = text_to_ids(text)
            if not ids:
                continue
            dur = (s1 - s0) / max(1.0, fs)
            pad = int(0.06 * fs)
            lo = int(np.searchsorted(frame_s, s0 - pad, side="left"))
            hi = int(np.searchsorted(frame_s, s1 + pad, side="right"))
            lo = max(0, min(lo, len(feats) - 1))
            hi = max(lo + 4, min(hi, len(feats)))
            seg = feats[lo:hi].astype(np.float32)
            occupied[max(0, lo - 4):min(len(occupied), hi + 4)] = True
            if len(seg) < max(4, len(ids) * 2):
                continue
            if band_dsp and (dur < 0.14 or float(np.mean(vfrac[lo:hi])) < 0.45):
                continue
            clips.append(Clip(
                feats=seg,
                target=ids,
                text=text,
                kind=str(sp.get("kind", "char" if len(ids) == 1 else "word")),
                donning_id=donning_id,
                session_id=sid,
                posture_id=posture_id,
            ))

        # Harvest clean idle/rest segments (0.2s .. 1.0s) for realistic synthetic word splicing
        idle_idx = np.where((~occupied) & (vfrac >= 0.70))[0]
        if len(idle_idx) >= 12:
            splits = np.where(np.diff(idle_idx) > 1)[0] + 1
            for run in np.split(idle_idx, splits):
                if len(run) >= 10:
                    for k in range(0, len(run) - 8, 20):
                        chunk = feats[run[k:k + 25]].astype(np.float32)
                        if len(chunk) >= 8:
                            rest_snips.append((posture_id, chunk))  # type: ignore[arg-type]

    return clips, rest_snips


def _sample_gap(
    rest_by_pos: Dict[str, List[np.ndarray]],
    all_rest: List[np.ndarray],
    posture_id: str,
    n_frames: int,
    rng: np.random.Generator,
    feat_dim: int,
) -> np.ndarray:
    arr = rest_by_pos.get(posture_id) or all_rest
    if arr:
        sn = arr[int(rng.integers(0, len(arr)))]
        if len(sn) >= n_frames:
            st = int(rng.integers(0, len(sn) - n_frames + 1))
            return sn[st:st + n_frames].copy()
        reps = (n_frames + len(sn) - 1) // len(sn)
        return np.tile(sn, (reps, 1))[:n_frames].copy()
    return rng.normal(0.0, 0.05, size=(n_frames, feat_dim)).astype(np.float32)


def _make_batch(
    pool: List[Clip],
    rest_snips: List,
    mean: np.ndarray,
    std: np.ndarray,
    batch_size: int,
    rng: np.random.Generator,
    augment: bool,
    splice_prob: float,
    real_word_prob: float = 0.0,
    char_by_tok: Optional[Dict[int, List[Clip]]] = None,
    contact_drop_prob: float = 0.42,
    chars_by_pos_tok: Optional[Dict[str, Dict[int, List[Clip]]]] = None,
    words_by_pos: Optional[Dict[str, List[Clip]]] = None,
    pos_weights: Optional[Dict[str, float]] = None,
    rest_by_pos: Optional[Dict[str, List[np.ndarray]]] = None,
) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
    """Build one padded CTC batch with posture-balanced & token-balanced sampling."""
    char_pool = [c for c in pool if c.kind == "char"]
    word_pool = [c for c in pool if c.kind != "char"]
    tok_keys = list(char_by_tok.keys()) if char_by_tok else []

    if rest_by_pos is None:
        rest_by_pos = {}
        all_rest: List[np.ndarray] = []
        for item in rest_snips:
            if isinstance(item, tuple) and len(item) == 2:
                rest_by_pos.setdefault(item[0], []).append(item[1])
                all_rest.append(item[1])
            else:
                all_rest.append(item)
    else:
        all_rest = [r for arr in rest_by_pos.values() for r in arr]

    positions = list(pos_weights.keys()) if pos_weights else []
    p_probs = None
    if len(positions) > 1 and pos_weights is not None:
        arr_w = np.array([pos_weights[p] for p in positions], dtype=np.float64)
        p_probs = arr_w / max(1e-8, float(arr_w.sum()))

    def _pick_pos() -> str:
        if p_probs is not None:
            return positions[int(rng.choice(len(positions), p=p_probs))]
        return positions[0] if positions else "desk"

    def _pick_char_for(pos: str, tid: Optional[int] = None) -> Clip:
        if chars_by_pos_tok:
            pmap = chars_by_pos_tok.get(pos, {})
            if tid is not None and tid in pmap:
                arr = pmap[tid]
                return arr[int(rng.integers(0, len(arr)))]
            if tid is None and pmap:
                ks = list(pmap.keys())
                arr = pmap[ks[int(rng.integers(0, len(ks)))]]
                return arr[int(rng.integers(0, len(arr)))]
        if tid is not None and char_by_tok and tid in char_by_tok:
            arr = char_by_tok[tid]
            return arr[int(rng.integers(0, len(arr)))]
        if tok_keys and char_by_tok and rng.random() < 0.70:
            arr = char_by_tok[tok_keys[int(rng.integers(0, len(tok_keys)))]]
            return arr[int(rng.integers(0, len(arr)))]
        if char_pool:
            return char_pool[int(rng.integers(0, len(char_pool)))]
        return pool[int(rng.integers(0, len(pool)))]

    seqs: List[np.ndarray] = []
    targets: List[int] = []
    in_lens: List[int] = []
    tgt_lens: List[int] = []
    inv_std = 1.0 / std

    for _ in range(batch_size):
        pos = _pick_pos()
        r = float(rng.random())
        if augment and len(char_pool) >= 2 and r < splice_prob:
            parts: List[np.ndarray] = []
            tgt: List[int] = []
            parts.append(_sample_gap(rest_by_pos, all_rest, pos, int(rng.integers(3, 12)), rng, FEATURE_DIM))
            if char_by_tok and rng.random() < 0.60:
                w = SPLICE_WORDS[int(rng.integers(0, len(SPLICE_WORDS)))]
                w_clips = []
                for ch in w:
                    tid = TOKEN_TO_IDX.get(ch)
                    if tid and tid in char_by_tok:
                        w_clips.append(_pick_char_for(pos, tid))
                if len(w_clips) >= 2:
                    for k, c in enumerate(w_clips):
                        parts.append(_augment_seq(c.feats, rng))
                        tgt.extend(c.target)
                        gap = int(rng.integers(2, 12)) if k < len(w_clips) - 1 else int(rng.integers(3, 12))
                        parts.append(_sample_gap(rest_by_pos, all_rest, c.posture_id, gap, rng, FEATURE_DIM))
            if not tgt:
                n_ch = int(rng.integers(2, 6))
                for k in range(n_ch):
                    c = _pick_char_for(pos, None)
                    parts.append(_augment_seq(c.feats, rng))
                    tgt.extend(c.target)
                    gap = int(rng.integers(3, 15)) if k < n_ch - 1 else int(rng.integers(3, 12))
                    parts.append(_sample_gap(rest_by_pos, all_rest, c.posture_id, gap, rng, FEATURE_DIM))
            seq = np.concatenate(parts, axis=0)
        elif word_pool and r < splice_prob + real_word_prob:
            w_arr = (words_by_pos.get(pos) if (words_by_pos and words_by_pos.get(pos)) else word_pool)
            c = w_arr[int(rng.integers(0, len(w_arr)))]
            body = _augment_seq(c.feats, rng) if augment else c.feats
            if augment:
                seq = np.concatenate([
                    _sample_gap(rest_by_pos, all_rest, c.posture_id, int(rng.integers(2, 10)), rng, FEATURE_DIM),
                    body,
                    _sample_gap(rest_by_pos, all_rest, c.posture_id, int(rng.integers(2, 10)), rng, FEATURE_DIM),
                ], axis=0)
            else:
                seq = body
            tgt = list(c.target)
        else:
            c = _pick_char_for(pos, None)
            body = _augment_seq(c.feats, rng) if augment else c.feats
            if augment:
                seq = np.concatenate([
                    _sample_gap(rest_by_pos, all_rest, c.posture_id, int(rng.integers(2, 10)), rng, FEATURE_DIM),
                    body,
                    _sample_gap(rest_by_pos, all_rest, c.posture_id, int(rng.integers(2, 10)), rng, FEATURE_DIM),
                ], axis=0)
            else:
                seq = body
            tgt = list(c.target)

        if augment:
            seq = _augment_contact_seq(seq, rng, contact_drop_prob=contact_drop_prob)
        norm_seq = np.clip((seq - mean) * inv_std, -8.0, 8.0).astype(np.float32)
        seqs.append(norm_seq)
        in_lens.append(len(norm_seq))
        targets.extend(tgt)
        tgt_lens.append(len(tgt))

    max_t = max(in_lens)
    x = np.zeros((batch_size, FEATURE_DIM, max_t), dtype=np.float32)
    for i, s in enumerate(seqs):
        x[i, :, :len(s)] = s.T
    return (
        torch.from_numpy(x),
        torch.tensor(targets, dtype=torch.long),
        torch.tensor(in_lens, dtype=torch.long),
        torch.tensor(tgt_lens, dtype=torch.long),
    )


@torch.no_grad()
def _evaluate(
    model: StreamingTypingCTC,
    val_clips: List[Clip],
    mean: np.ndarray,
    std: np.ndarray,
    device: torch.device,
) -> dict:
    model.eval()
    tot_edits = 0
    tot_chars = 0
    iso_correct_1 = 0
    iso_correct_3 = 0
    iso_total = 0
    per_tok_ok: Dict[str, int] = {}
    per_tok_n: Dict[str, int] = {}

    if not val_clips:
        return {"val_cer": 0.0, "val_top1": 1.0, "val_top3": 1.0, "val_clips": 0, "per_char_acc": {}}

    inv_std = 1.0 / std
    lens = [len(c.feats) for c in val_clips]
    max_t = max(lens)
    x_np = np.zeros((len(val_clips), FEATURE_DIM, max_t), dtype=np.float32)
    for i, c in enumerate(val_clips):
        x_np[i, :, :len(c.feats)] = np.clip((c.feats - mean) * inv_std, -8.0, 8.0).T
    log_probs, _ = model(torch.from_numpy(x_np).to(device))
    probs_all = torch.exp(log_probs).cpu().numpy()

    for i, c in enumerate(val_clips):
        probs = probs_all[:lens[i], i, :]
        pred_ids = greedy_ctc_collapse(np.argmax(probs, axis=1).tolist())
        tot_edits += _levenshtein(pred_ids, c.target)
        tot_chars += len(c.target)

        if len(c.target) == 1:
            gt = c.target[0]
            tok = TYPING_TOKENS[gt]
            per_tok_n[tok] = per_tok_n.get(tok, 0) + 1
            iso_total += 1
            nb_scores = probs[:, 1:].max(axis=0)
            top3 = (np.argsort(nb_scores)[::-1][:3] + 1).tolist()
            if pred_ids == [gt] or (len(pred_ids) == 0 and top3[0] == gt):
                iso_correct_1 += 1
                per_tok_ok[tok] = per_tok_ok.get(tok, 0) + 1
            if gt in top3:
                iso_correct_3 += 1

    cer = tot_edits / max(1, tot_chars)
    top1 = (iso_correct_1 / iso_total) if iso_total else max(0.0, 1.0 - cer)
    top3 = (iso_correct_3 / iso_total) if iso_total else top1
    per_char = {t: round(per_tok_ok.get(t, 0) / n, 3) for t, n in sorted(per_tok_n.items())}
    return {
        "val_cer": round(cer, 4),
        "val_top1": round(top1, 4),
        "val_top3": round(top3, 4),
        "val_clips": len(val_clips),
        "per_char_acc": per_char,
    }


def train_typing_model(
    session_ids: List[str],
    epochs: int = 80,
    batch_size: int = 32,
    lr: Optional[float] = None,
    model_name: Optional[str] = None,
    preset: str = "band",
    device_str: Optional[str] = None,
    sessions_root: Path = TYPING_SESSIONS_DIR,
    models_root: Path = TYPING_MODELS_DIR,
    progress_cb: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Train a StreamingTypingCTC model (default: Band nRF52832 39KB int8) and save checkpoint."""
    ensure_typing_dirs()
    preset = preset if preset in TYPING_PRESETS else "band"
    pcfg = TYPING_PRESETS[preset]
    lr_eff = float(lr if lr is not None else pcfg.get("lr", 2.5e-3))
    wd_eff = float(pcfg.get("wd", 1e-3))
    use_band_dsp = (preset == "band")
    t0 = time.time()
    rng = np.random.default_rng(42)
    torch.manual_seed(42)
    random.seed(42)

    clips, rest_snips = load_typing_sessions(session_ids, sessions_root=sessions_root, band_dsp=use_band_dsp)
    if len(clips) < 6:
        raise ValueError(f"Need at least 6 labeled typing clips to train (found {len(clips)}).")

    # Multi-posture aware validation split (~12-15% held out across ALL postures + tokens!)
    donnings = sorted({c.donning_id for c in clips})
    postures = sorted({c.posture_id for c in clips})
    if len(clips) >= 60:
        train_clips: List[Clip] = []
        val_clips: List[Clip] = []
        # Always hold out word_donning_1 if present + a stratified ~12% slice across postures & tokens
        by_group: Dict[Tuple[str, str], List[Clip]] = {}
        for c in clips:
            if c.donning_id == "word_donning_1" and len(donnings) >= 2:
                val_clips.append(c)
            else:
                key = (c.posture_id, c.text if c.kind == "char" else "__word__")
                by_group.setdefault(key, []).append(c)
        for (pos, lbl), arr in sorted(by_group.items()):
            perm = rng.permutation(len(arr))
            if lbl == "__word__":
                n_val = max(1, int(round(0.20 * len(arr)))) if len(arr) >= 4 else 0
            else:
                n_val = max(1, int(round(0.12 * len(arr)))) if len(arr) >= 5 else 0
            for j, k in enumerate(perm):
                (val_clips if j < n_val else train_clips).append(arr[k])
        if not val_clips:
            val_clips = list(train_clips[:max(1, len(train_clips) // 5)])
        split_desc = f"multi-posture stratified ({len(postures)} postures, {len(val_clips)} val clips)"
    else:
        by_lbl: Dict[str, List[Clip]] = {}
        for c in clips:
            by_lbl.setdefault(c.text, []).append(c)
        train_clips, val_clips = [], []
        for lbl, arr in by_lbl.items():
            idx = rng.permutation(len(arr))
            n_val = max(1, int(round(0.2 * len(arr)))) if len(arr) >= 2 else 0
            for j, k in enumerate(idx):
                (val_clips if j < n_val else train_clips).append(arr[k])
        if not val_clips:
            val_clips = list(train_clips)
        split_desc = "stratified 80/20"

    rest_by_pos: Dict[str, List[np.ndarray]] = {}
    all_rest_arrs: List[np.ndarray] = []
    for item in rest_snips:
        if isinstance(item, tuple) and len(item) == 2:
            rest_by_pos.setdefault(item[0], []).append(item[1])
            all_rest_arrs.append(item[1])
        else:
            all_rest_arrs.append(item)

    # Compute normalization stats strictly from train clips + rest snippets
    all_tr = np.concatenate([c.feats for c in train_clips] + all_rest_arrs[:200], axis=0)
    mean = np.mean(all_tr, axis=0).astype(np.float32)
    std = np.maximum(np.std(all_tr, axis=0), 1e-3).astype(np.float32)

    if device_str:
        device = torch.device(device_str)
    else:
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    model = StreamingTypingCTC(
        in_dim=FEATURE_DIM,
        num_classes=NUM_TYPING_CLASSES,
        cnn_ch=int(pcfg["cnn_ch"]),
        gru_hidden=int(pcfg["gru_hidden"]),
        gru_layers=int(pcfg["gru_layers"]),
        dropout=float(pcfg["dropout"]),
        lookahead=int(pcfg.get("lookahead", 8)),
        norm_type=str(pcfg.get("norm_type", "layer")),
    ).to(device)
    ema_model = copy.deepcopy(model)
    opt = torch.optim.AdamW(model.parameters(), lr=lr_eff, weight_decay=wd_eff)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, epochs), eta_min=lr_eff * 0.04)
    ctc_mean = nn.CTCLoss(blank=BLANK_IDX, zero_infinity=True)
    ctc_none = nn.CTCLoss(blank=BLANK_IDX, reduction="none", zero_infinity=True)

    train_chars = [c for c in train_clips if c.kind == "char"]
    train_words = [c for c in train_clips if c.kind != "char"]
    char_by_tok: Dict[int, List[Clip]] = {}
    chars_by_pos_tok: Dict[str, Dict[int, List[Clip]]] = {}
    words_by_pos: Dict[str, List[Clip]] = {}
    pos_counts: Dict[str, int] = {}
    for c in train_clips:
        pos_counts[c.posture_id] = pos_counts.get(c.posture_id, 0) + 1
    for c in train_chars:
        if len(c.target) == 1:
            char_by_tok.setdefault(c.target[0], []).append(c)
            chars_by_pos_tok.setdefault(c.posture_id, {}).setdefault(c.target[0], []).append(c)
    for c in train_words:
        words_by_pos.setdefault(c.posture_id, []).append(c)

    # Balanced posture weighting (cnt^0.38): boosts minority new postures without starving seated desk
    pos_weights = {p: float(cnt ** 0.38) for p, cnt in pos_counts.items()}

    use_curriculum = len(train_chars) >= 8 and epochs >= 10
    warmup_ep = max(4, min(10, int(round(epochs * 0.14)))) if use_curriculum else 0
    ema_start = max(warmup_ep + 4, int(epochs * 0.45))

    steps_per_epoch = max(16, min(140, int(np.ceil(len(train_clips) * 1.6 / batch_size))))
    best_cer = 999.0
    best_state = None
    best_eval: dict = {}
    history: List[dict] = []

    with ThreadPoolExecutor(max_workers=2) as batch_pool:
        for ep in range(1, epochs + 1):
            model.train()
            ep_loss = 0.0
            if use_curriculum and ep <= warmup_ep:
                ep_pool = train_chars
                ep_splice = 0.0
                ep_word_p = 0.0
                ep_contact_drop = 0.0
            else:
                ep_pool = train_clips
                ramp = min(1.0, (ep - warmup_ep) / 6.0) if use_curriculum else 1.0
                ep_splice = 0.25 + 0.28 * ramp if train_chars else 0.0
                ep_word_p = (0.14 + 0.16 * ramp) if train_words else 0.0
                drop_ramp = min(1.0, (ep - warmup_ep) / 8.0) if use_curriculum else 1.0
                ep_contact_drop = 0.42 * drop_ramp

            bs_eff = min(batch_size, max(4, len(ep_pool)))
            futs = [
                batch_pool.submit(
                    _make_batch, ep_pool, rest_snips, mean, std,
                    bs_eff, np.random.default_rng(int(rng.integers(0, 2**31))),
                    True, ep_splice, ep_word_p, char_by_tok, ep_contact_drop,
                    chars_by_pos_tok, words_by_pos, pos_weights, rest_by_pos,
                )
                for _ in range(steps_per_epoch)
            ]
            for fut in futs:
                x, targets, in_lens, tgt_lens = fut.result()
                x = x.to(device, non_blocking=True)
                targets = targets.to(device, non_blocking=True)
                in_lens = in_lens.to(device, non_blocking=True)
                tgt_lens = tgt_lens.to(device, non_blocking=True)

                opt.zero_grad(set_to_none=True)
                log_probs, _ = model(x)
                if ep > warmup_ep + 6:
                    # Huber/Winsorized per-sample CTC loss: dampens mistypes/outliers without discarding hard letters
                    per_s = ctc_none(log_probs, targets, in_lens, tgt_lens) / tgt_lens.float().clamp(min=1.0)
                    valid = torch.isfinite(per_s)
                    if not valid.any():
                        continue
                    per_s = per_s[valid]
                    med = per_s.detach().median().clamp(min=0.35)
                    cap = 3.5 * med
                    loss = torch.where(
                        per_s <= cap, per_s, cap + torch.sqrt((per_s - cap).clamp(min=0.0) + 1e-6)
                    ).mean()
                else:
                    loss = ctc_mean(log_probs, targets, in_lens, tgt_lens)

                if torch.isfinite(loss):
                    loss.backward()
                    nn.utils.clip_grad_norm_(model.parameters(), 3.0)
                    opt.step()
                    ep_loss += float(loss.item())
                    if ep >= ema_start:
                        with torch.no_grad():
                            d = 0.992
                            for ep_p, p in zip(ema_model.parameters(), model.parameters()):
                                ep_p.data.mul_(d).add_(p.data, alpha=1.0 - d)
            if ep < ema_start:
                ema_model.load_state_dict(model.state_dict())
            sched.step()
            avg_loss = ep_loss / max(1, steps_per_epoch)

            eval_m = ema_model if ep >= ema_start else model
            ev = _evaluate(eval_m, val_clips, mean, std, device)
            row = {
                "epoch": ep,
                "epochs": epochs,
                "train_loss": round(avg_loss, 4),
                "val_cer": ev["val_cer"],
                "val_top1": ev["val_top1"],
                "val_top3": ev["val_top3"],
            }
            history.append(row)
            if ev["val_cer"] <= best_cer:
                best_cer = ev["val_cer"]
                best_eval = ev
                best_state = {k: v.detach().cpu().clone() for k, v in eval_m.state_dict().items()}
            if progress_cb:
                progress_cb(row)

    if best_state is not None:
        model.load_state_dict(best_state)

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    default_mid = f"typing_band_{ts}" if preset == "band" else f"typing_ctc_{ts}"
    mid = model_name or default_mid
    model_dir = models_root / mid
    n_params = sum(p.numel() for p in model.parameters())
    int8_eval: dict = {}
    if preset == "band":
        q_model = quantize_weights_int8_copy(model).to(device)
        q_ev = _evaluate(q_model, val_clips, mean, std, device)
        int8_eval = {
            "val_cer_int8": q_ev["val_cer"],
            "val_top1_int8": q_ev["val_top1"],
            "int8_kb": round(n_params / 1024.0, 1),
        }
    meta = {
        "model_id": mid,
        "arch": "typing_ctc",
        "preset": preset,
        "preset_label": pcfg["label"],
        "dsp": "band_v2" if use_band_dsp else "legacy_6sos",
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "sessions": session_ids,
        "donnings": donnings,
        "postures": postures,
        "split": split_desc,
        "n_clips": len(clips),
        "n_train": len(train_clips),
        "n_val": len(val_clips),
        "n_params": n_params,
        "epochs": epochs,
        "train_time_s": round(time.time() - t0, 2),
        "device": str(device),
        "tokens": TYPING_TOKENS,
        **best_eval,
        **int8_eval,
    }
    save_typing_checkpoint(model_dir, model, mean, std, meta)
    (model_dir / "metrics.json").write_text(json.dumps({"meta": meta, "history": history}, indent=2))
    return meta
