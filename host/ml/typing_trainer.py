"""GPU CTC trainer for EMG+IMU handwriting / typing with synthetic word splicing & donning augmentations.

Trains StreamingTypingCTC on a mix of:
  1. Isolated character clips (hold-key captures, padded with realistic rest lead/trail).
  2. Synthetically spliced multi-character words (2..6 random character clips joined by real rest/transition
     segments from the same donning so the streaming CTC model learns crisp <blank> separation!).
  3. Any real continuous word/phrase captures (kind="word").
"""
from __future__ import annotations

import datetime
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from .features import extract_session_features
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

# Natural English words (rich in h/s/d/a/n/k/v transitions) used for realistic synthetic word splicing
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
    target: List[int]       # non-empty list of class IDs (1..30)
    text: str               # e.g. "a" or "hello"
    kind: str               # "char" or "word"
    donning_id: str
    session_id: str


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


def _augment_seq(x: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Donning-robust EMG+IMU feature augmentation (time-stretch, force scale, circular pod bleed, jitter)."""
    y = x.copy()
    if rng.random() < 0.70:
        y = _time_stretch(y, float(rng.uniform(0.84, 1.18)))
    # EMG channels live in 0..39 (8 pods x 5 features: [rel_log_rms, log1p_rms, freq_ratio, zc, ssc])
    if rng.random() < 0.65:
        # Force scaling shifts log1p_rms (offset +1 per pod) slightly
        shift = float(rng.uniform(-0.22, 0.22))
        for p in range(8):
            y[:, p * 5 + 1] += shift
    if rng.random() < 0.45:
        # Circular adjacent-pod bleed (simulates 2-3 mm rotational shift on forearm!)
        alpha = float(rng.uniform(0.05, 0.20))
        direction = 1 if rng.random() < 0.5 else -1
        emg = y[:, :40].reshape(-1, 8, 5)
        shifted = np.roll(emg, shift=direction, axis=1)
        y[:, :40] = ((1.0 - alpha) * emg + alpha * shifted).reshape(-1, 40)
    if rng.random() < 0.75:
        y += rng.normal(0.0, 0.06, size=y.shape).astype(np.float32)
    # Light SpecAugment (1-2 frame time-masking) & single-pod gain jitter for donning invariance
    if len(y) > 10 and rng.random() < 0.35:
        w = int(rng.integers(1, 3))
        t0 = int(rng.integers(0, len(y) - w))
        y[t0:t0 + w] = 0.0
    if rng.random() < 0.35:
        pod = int(rng.integers(0, 8))
        y[:, pod * 5:(pod + 1) * 5] *= float(rng.uniform(0.55, 1.35))
    return y


def load_typing_sessions(
    session_ids: List[str],
    sessions_root: Path = TYPING_SESSIONS_DIR,
) -> Tuple[List[Clip], List[np.ndarray]]:
    """Load all active typing clips and real idle/rest gap snippets from the selected sessions."""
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
        with np.load(npz, allow_pickle=True) as z:
            meta = json.loads(str(z["meta"])) if "meta" in z else {}
            fs = float(meta.get("rate", DEFAULT_EMG_FS))
            emg = z["emg"]
            sidx = z["sample_index"] if "sample_index" in z else np.arange(len(emg), dtype=np.int64)
            imu = z["imu"] if "imu" in z else None
            imu_s = z["imu_sample"] if "imu_sample" in z else None

        frame_s, feats, _ = extract_session_features(emg, sidx, imu, imu_s, emg_fs=fs, signed_imu=True)
        if len(frame_s) < 8:
            continue

        # Mark occupied frames so we can harvest clean rest/transition gaps between spans
        occupied = np.zeros(len(frame_s), dtype=bool)
        guard = int(0.15 * fs)
        for iv in doc.get("invalid_spans", []):
            m = (frame_s >= int(iv["start_sample"]) - guard) & (frame_s <= int(iv["end_sample"]) + guard)
            occupied |= m

        for sp in doc.get("spans", []):
            if sp.get("discarded"):
                s0, s1 = int(sp["start_sample"]), int(sp["end_sample"])
                occupied |= (frame_s >= s0 - guard) & (frame_s <= s1 + guard)
                continue
            s0 = int(sp["start_sample"])
            s1 = int(sp["end_sample"])
            text = str(sp.get("text", ""))
            ids = text_to_ids(text)
            if not ids:
                continue
            # Slight context padding (60 ms lead/trail) so onset/offset transients stay inside the clip
            pad = int(0.06 * fs)
            lo = int(np.searchsorted(frame_s, s0 - pad, side="left"))
            hi = int(np.searchsorted(frame_s, s1 + pad, side="right"))
            lo = max(0, min(lo, len(feats) - 1))
            hi = max(lo + 4, min(hi, len(feats)))
            seg = feats[lo:hi].astype(np.float32)
            if len(seg) < max(4, len(ids) * 2):
                continue
            occupied[max(0, lo - 4):min(len(occupied), hi + 4)] = True
            clips.append(Clip(
                feats=seg,
                target=ids,
                text=text,
                kind=str(sp.get("kind", "char" if len(ids) == 1 else "word")),
                donning_id=donning_id,
                session_id=sid,
            ))

        # Harvest real idle/rest segments (0.2s .. 1.0s) for realistic synthetic word splicing
        idle_idx = np.where(~occupied)[0]
        if len(idle_idx) >= 12:
            splits = np.where(np.diff(idle_idx) > 1)[0] + 1
            for run in np.split(idle_idx, splits):
                if len(run) >= 10:
                    # Slice into ~0.4s chunks (20 frames)
                    for k in range(0, len(run) - 8, 20):
                        chunk = feats[run[k:k + 25]].astype(np.float32)
                        if len(chunk) >= 8:
                            rest_snips.append(chunk)

    return clips, rest_snips


def _sample_gap(rest_snips: List[np.ndarray], n_frames: int, rng: np.random.Generator, feat_dim: int) -> np.ndarray:
    if rest_snips:
        sn = rest_snips[int(rng.integers(0, len(rest_snips)))]
        if len(sn) >= n_frames:
            st = int(rng.integers(0, len(sn) - n_frames + 1))
            return sn[st:st + n_frames].copy()
        # Tile if shorter
        reps = (n_frames + len(sn) - 1) // len(sn)
        return np.tile(sn, (reps, 1))[:n_frames].copy()
    return rng.normal(0.0, 0.05, size=(n_frames, feat_dim)).astype(np.float32)


def _make_batch(
    pool: List[Clip],
    rest_snips: List[np.ndarray],
    mean: np.ndarray,
    std: np.ndarray,
    batch_size: int,
    rng: np.random.Generator,
    augment: bool,
    splice_prob: float,
    real_word_prob: float = 0.0,
    char_by_tok: Optional[Dict[int, List[Clip]]] = None,
) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
    """Build one padded CTC batch (mixing isolated padded clips, real words, and synthetically spliced words)."""
    char_pool = [c for c in pool if c.kind == "char"]
    word_pool = [c for c in pool if c.kind != "char"]
    tok_keys = list(char_by_tok.keys()) if char_by_tok else []
    seqs: List[np.ndarray] = []
    targets: List[int] = []
    in_lens: List[int] = []
    tgt_lens: List[int] = []

    def _pick_tok(tid: int) -> Optional[Clip]:
        if not char_by_tok:
            return None
        arr = char_by_tok.get(tid)
        if not arr:
            return None
        return arr[int(rng.integers(0, len(arr)))]

    def _pick_char() -> Clip:
        if tok_keys and rng.random() < 0.55:
            tid = tok_keys[int(rng.integers(0, len(tok_keys)))]
            arr = char_by_tok[tid]  # type: ignore[index]
            return arr[int(rng.integers(0, len(arr)))]
        return char_pool[int(rng.integers(0, len(char_pool)))]

    inv_std = 1.0 / std
    for _ in range(batch_size):
        r = float(rng.random())
        if augment and len(char_pool) >= 2 and r < splice_prob:
            # Synthesize a continuous word with realistic rest/transition gaps:
            # 60% natural English words (builds real h/s/d/a/n co-articulation), 40% random 2..5 char strings
            parts: List[np.ndarray] = []
            tgt: List[int] = []
            lead = int(rng.integers(3, 12))
            parts.append(_sample_gap(rest_snips, lead, rng, FEATURE_DIM))
            if char_by_tok and rng.random() < 0.60:
                w = SPLICE_WORDS[int(rng.integers(0, len(SPLICE_WORDS)))]
                w_clips = []
                for ch in w:
                    tid = TOKEN_TO_IDX.get(ch)
                    c = _pick_tok(tid) if tid else None
                    if c is not None:
                        w_clips.append(c)
                if len(w_clips) >= 2:
                    for k, c in enumerate(w_clips):
                        parts.append(_augment_seq(c.feats, rng))
                        tgt.extend(c.target)
                        gap = int(rng.integers(2, 12)) if k < len(w_clips) - 1 else int(rng.integers(3, 12))
                        parts.append(_sample_gap(rest_snips, gap, rng, FEATURE_DIM))
            if not tgt:
                n_ch = int(rng.integers(2, 6))
                for k in range(n_ch):
                    c = _pick_char()
                    parts.append(_augment_seq(c.feats, rng))
                    tgt.extend(c.target)
                    gap = int(rng.integers(3, 15)) if k < n_ch - 1 else int(rng.integers(3, 12))
                    parts.append(_sample_gap(rest_snips, gap, rng, FEATURE_DIM))
            seq = np.concatenate(parts, axis=0)
        elif word_pool and r < splice_prob + real_word_prob:
            c = word_pool[int(rng.integers(0, len(word_pool)))]
            body = _augment_seq(c.feats, rng) if augment else c.feats
            if augment:
                lead = int(rng.integers(2, 10))
                trail = int(rng.integers(2, 10))
                seq = np.concatenate([
                    _sample_gap(rest_snips, lead, rng, FEATURE_DIM),
                    body,
                    _sample_gap(rest_snips, trail, rng, FEATURE_DIM),
                ], axis=0)
            else:
                seq = body
            tgt = list(c.target)
        else:
            c = _pick_char() if char_pool else pool[int(rng.integers(0, len(pool)))]
            body = _augment_seq(c.feats, rng) if augment else c.feats
            if augment:
                lead = int(rng.integers(2, 10))
                trail = int(rng.integers(2, 10))
                seq = np.concatenate([
                    _sample_gap(rest_snips, lead, rng, FEATURE_DIM),
                    body,
                    _sample_gap(rest_snips, trail, rng, FEATURE_DIM),
                ], axis=0)
            else:
                seq = body
            tgt = list(c.target)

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

    # Batched GPU forward pass (10x faster than batch_size=1 Python loop)
    inv_std = 1.0 / std
    lens = [len(c.feats) for c in val_clips]
    max_t = max(lens)
    x_np = np.zeros((len(val_clips), FEATURE_DIM, max_t), dtype=np.float32)
    for i, c in enumerate(val_clips):
        x_np[i, :, :len(c.feats)] = np.clip((c.feats - mean) * inv_std, -8.0, 8.0).T
    log_probs, _ = model(torch.from_numpy(x_np).to(device))  # [T, B, C]
    probs_all = torch.exp(log_probs).cpu().numpy()

    for i, c in enumerate(val_clips):
        probs = probs_all[:lens[i], i, :]  # [T_i, C]
        pred_ids = greedy_ctc_collapse(np.argmax(probs, axis=1).tolist())
        tot_edits += _levenshtein(pred_ids, c.target)
        tot_chars += len(c.target)

        if len(c.target) == 1:
            iso_total += 1
            gt = c.target[0]
            tok = TYPING_TOKENS[gt]
            per_tok_n[tok] = per_tok_n.get(tok, 0) + 1
            if pred_ids == [gt]:
                iso_correct_1 += 1
                per_tok_ok[tok] = per_tok_ok.get(tok, 0) + 1
            # Top-3 by peak non-blank probability over the clip
            peak_p = probs[:, 1:].max(axis=0)
            top3 = (np.argsort(peak_p)[::-1][:3] + 1).tolist()
            if gt in top3:
                iso_correct_3 += 1

    cer = float(tot_edits) / max(1, tot_chars)
    top1 = float(iso_correct_1) / max(1, iso_total) if iso_total else (1.0 - cer)
    top3 = float(iso_correct_3) / max(1, iso_total) if iso_total else top1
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
    epochs: int = 75,
    batch_size: int = 32,
    lr: Optional[float] = None,
    model_name: Optional[str] = None,
    preset: str = "pc",
    device_str: Optional[str] = None,
    sessions_root: Path = TYPING_SESSIONS_DIR,
    models_root: Path = TYPING_MODELS_DIR,
    progress_cb: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Train a StreamingTypingCTC model on the selected typing sessions and save checkpoint."""
    ensure_typing_dirs()
    preset = preset if preset in TYPING_PRESETS else "pc"
    pcfg = TYPING_PRESETS[preset]
    lr_eff = float(lr if lr is not None else pcfg.get("lr", 2.2e-3))
    wd_eff = float(pcfg.get("wd", 1e-3))
    t0 = time.time()
    rng = np.random.default_rng(42)
    torch.manual_seed(42)
    random.seed(42)

    clips, rest_snips = load_typing_sessions(session_ids, sessions_root=sessions_root)
    if len(clips) < 6:
        raise ValueError(f"Need at least 6 labeled typing clips to train (found {len(clips)}).")

    # Split: leave-one-donning-out if >=2 donnings and enough clips, else stratified 80/20 by text
    donnings = sorted({c.donning_id for c in clips})
    if len(donnings) >= 2 and len(clips) >= 40:
        # Prefer a validation donning that doesn't hold the sole copies of any token class
        tok_donnings: Dict[int, set] = {}
        for c in clips:
            for tid in c.target:
                tok_donnings.setdefault(tid, set()).add(c.donning_id)
        val_don = donnings[-1]
        for cand in reversed(donnings):
            orphans = [tid for tid, ds in tok_donnings.items() if ds == {cand}]
            if not orphans:
                val_don = cand
                break
        train_clips = [c for c in clips if c.donning_id != val_don]
        val_clips = [c for c in clips if c.donning_id == val_don]
        # Safety net: if any class ended up only in val_clips, move 80% of its clips into train_clips
        train_tids = {tid for c in train_clips for tid in c.target}
        orphaned = [c for c in val_clips if any(tid not in train_tids for tid in c.target)]
        if orphaned:
            by_lbl: Dict[str, List[Clip]] = {}
            for c in orphaned:
                by_lbl.setdefault(c.text, []).append(c)
            move_ids = set()
            for lbl, arr in by_lbl.items():
                n_keep_val = max(1, int(round(0.2 * len(arr)))) if len(arr) >= 2 else 0
                for c in arr[n_keep_val:]:
                    move_ids.add(id(c))
            if move_ids:
                train_clips.extend([c for c in val_clips if id(c) in move_ids])
                val_clips = [c for c in val_clips if id(c) not in move_ids]
        split_desc = f"leave-one-donning-out ({val_don})"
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

    # Compute normalization stats strictly from train clips + rest snippets
    all_tr = np.concatenate([c.feats for c in train_clips] + rest_snips[:200], axis=0)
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
        lookahead=int(pcfg.get("lookahead", 6)),
        norm_type=str(pcfg.get("norm_type", "layer")),
    ).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=lr_eff, weight_decay=wd_eff)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, epochs), eta_min=lr_eff * 0.05)
    ctc_loss = nn.CTCLoss(blank=BLANK_IDX, zero_infinity=True)

    # CTC curriculum: warm up on isolated single-token clips first so the model breaks off the
    # <blank> plateau in a few epochs, then ramp in smart English spliced words + real word sessions.
    train_chars = [c for c in train_clips if c.kind == "char"]
    train_words = [c for c in train_clips if c.kind != "char"]
    char_by_tok: Dict[int, List[Clip]] = {}
    for c in train_chars:
        if len(c.target) == 1:
            char_by_tok.setdefault(c.target[0], []).append(c)
    use_curriculum = len(train_chars) >= 8 and epochs >= 10
    warmup_ep = max(4, min(10, int(round(epochs * 0.18)))) if use_curriculum else 0

    steps_per_epoch = max(16, min(140, int(np.ceil(len(train_clips) * 1.5 / batch_size))))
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
            else:
                ep_pool = train_clips
                ramp = min(1.0, (ep - warmup_ep) / 5.0) if use_curriculum else 1.0
                ep_splice = 0.25 + 0.30 * ramp if train_chars else 0.0
                ep_word_p = (0.12 + 0.13 * ramp) if train_words else 0.0

            bs_eff = min(batch_size, max(4, len(ep_pool)))
            futs = [
                batch_pool.submit(
                    _make_batch, ep_pool, rest_snips, mean, std,
                    bs_eff, np.random.default_rng(int(rng.integers(0, 2**31))),
                    True, ep_splice, ep_word_p, char_by_tok,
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
                loss = ctc_loss(log_probs, targets, in_lens, tgt_lens)
                if torch.isfinite(loss):
                    loss.backward()
                    nn.utils.clip_grad_norm_(model.parameters(), 3.0)
                    opt.step()
                    ep_loss += float(loss.item())
            sched.step()
            avg_loss = ep_loss / max(1, steps_per_epoch)

            ev = _evaluate(model, val_clips, mean, std, device)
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
                best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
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
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "sessions": session_ids,
        "donnings": donnings,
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
