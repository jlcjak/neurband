"""RTX 3090 PyTorch training & evaluation pipeline for neurband EMG+IMU gesture models.

Features:
  - Loads one or more recorded sessions from data/sessions/<session_id>/{stream.npz, labels.json}.
  - Auto-trims loose keybind spans (or honors user-edited trim bounds) and labels unlabeled time as REST.
  - Evaluates honestly: leave-one-donning-out split when >=2 donnings exist, else block-stratified split
    with a 1.0 s purge gap so overlapping windows NEVER leak across train/val.
  - Computes per-class F1, confusion matrix, and real-world false-positives-per-minute on pure REST background.
  - Trains Causal 1D-TCN or FrameMLP in ~10-20 s on CUDA with EMG gain-jitter & sensor-noise augmentation.
"""
from __future__ import annotations

import datetime
import json
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn
from sklearn.metrics import confusion_matrix, f1_score
from torch.utils.data import DataLoader, Dataset

from .features import auto_trim_span, extract_session_features
from .models import build_model, count_params, export_int8_summary, save_checkpoint
from .schema import (
    CLASS_BY_NAME,
    CLASS_INDEX,
    CLASS_NAMES,
    DEFAULT_EMG_FS,
    FEATURE_DIM,
    MODELS_DIR,
    SESSIONS_DIR,
    TCN_SEQ_LEN,
    ensure_data_dirs,
)


class SequenceWindowDataset(Dataset):
    """Causal sliding windows of length seq_len over per-session [T, F] normalized features.

    Includes physics-grounded training augmentations directly targeting real wearable failure modes:
      - Global muscle-force scaling on held gestures (fixes light-force / fatigue dropouts)
      - Synthetic transition splicing: pen_hover -> pen_draw, pen_draw -> pen_hover,
        index_tap -> index_press, and fast double-tap (index_tap -> 100..240 ms -> index_tap)
      - Long steady-state hold prefixing (prevents TCN from memorizing 1.8 s hold duration)
      - Single-pod shear/contact dropout (keeps 3-pinch locked even if 1 pod spikes during wrist roll)
    """

    def __init__(
        self,
        sessions_X: List[np.ndarray],
        indices: List[Tuple[int, int]],
        labels: np.ndarray,
        seq_len: int = TCN_SEQ_LEN,
        augment: bool = False,
    ):
        self.sessions_X = sessions_X
        self.indices = indices
        self.labels = labels.astype(np.int64)
        self.seq_len = seq_len
        self.augment = augment
        # Build per-class pools of frame indices for fast synthetic transition splicing
        self.class_pools: Dict[int, List[Tuple[int, int]]] = {}
        if augment:
            for idx_pair, lbl in zip(indices, self.labels):
                self.class_pools.setdefault(int(lbl), []).append(idx_pair)

    def __len__(self) -> int:
        return len(self.indices)

    def _get_win(self, s_idx: int, t_end: int) -> np.ndarray:
        X = self.sessions_X[s_idx]
        t0 = t_end - self.seq_len + 1
        if t0 >= 0:
            return X[t0:t_end + 1].copy()
        pad = np.repeat(X[0:1], -t0, axis=0)
        return np.vstack([pad, X[0:t_end + 1]])

    def _sample_class_win(self, cid: int) -> Optional[np.ndarray]:
        pool = self.class_pools.get(cid)
        if not pool:
            return None
        si, te = pool[np.random.randint(0, len(pool))]
        return self._get_win(si, te)

    def __getitem__(self, i: int):
        s_idx, t_end = self.indices[i]
        lbl = int(self.labels[i])
        win = self._get_win(s_idx, t_end)

        if self.augment:
            c_idx_tap = CLASS_INDEX["index_tap"]
            c_idx_prs = CLASS_INDEX["index_press"]
            c_3pinch = CLASS_INDEX["three_pinch"]
            c_hover = CLASS_INDEX["pen_hover"]
            c_draw = CLASS_INDEX["pen_draw"]
            held_ids = {c_idx_prs, c_3pinch, CLASS_INDEX["all_press"], c_hover, c_draw}

            # 1) Synthetic transition splicing (teaches transitions never recorded back-to-back!)
            if lbl == c_draw and np.random.rand() < 0.45:
                pref = self._sample_class_win(c_hover)
                if pref is not None:
                    k = np.random.randint(3, self.seq_len - 2)
                    win[:k] = pref[-k:]
            elif lbl == c_hover and np.random.rand() < 0.30:
                pref = self._sample_class_win(c_draw)
                if pref is not None:
                    k = np.random.randint(3, self.seq_len - 2)
                    win[:k] = pref[-k:]
            elif lbl == c_idx_prs and np.random.rand() < 0.35:
                pref = self._sample_class_win(c_idx_tap)
                if pref is not None:
                    k = np.random.randint(3, min(10, self.seq_len - 3))
                    win[:k] = pref[-k:]
            elif lbl == c_idx_tap and np.random.rand() < 0.40:
                # Simulate 2nd tap of a FAST double-tap (1st tap 100..240 ms earlier in history)
                pref = self._sample_class_win(c_idx_tap)
                if pref is not None:
                    gap_f = np.random.randint(5, min(13, self.seq_len - 4))
                    burst_len = min(4, self.seq_len - gap_f)
                    start_pos = max(0, self.seq_len - gap_f - burst_len)
                    win[start_pos:start_pos + burst_len] = pref[-burst_len:]
            elif lbl in held_ids and np.random.rand() < 0.25:
                # Steady-state long-hold synthesis: fill entire 400 ms window with steady interior frames
                pref = self._sample_class_win(lbl)
                if pref is not None:
                    k = np.random.randint(6, self.seq_len - 1)
                    win[:k] = pref[-k:]

            # 2) Global muscle-force scaling on held gestures (biologically models light force & hold fatigue!)
            # Features 0..7 = log1p(RMS), 43..44 = emg_mean / emg_max; features 8..15 (rel_log_rms) stay invariant!
            if lbl in held_ids and np.random.rand() < 0.65:
                force_shift = float(np.clip(np.random.normal(-0.28, 0.45), -1.35, 0.90))
                win[:, 0:8] += force_shift
                win[:, 43:45] += force_shift
            else:
                # Mild global gain jitter for rest/taps
                g_shift = float(np.random.normal(0.0, 0.12))
                win[:, 0:8] += g_shift
                win[:, 43:45] += g_shift

            # 3) Mild per-channel impedance drift
            ch_shift = np.random.normal(0.0, 0.12, size=(1, 8)).astype(np.float32)
            win[:, 0:8] += ch_shift
            win[:, 8:16] += (ch_shift - float(np.mean(ch_shift)))

            # 4) Single-pod shear artifact / brief lift augmentation (robustness during fast wrist rotation)
            if np.random.rand() < 0.25:
                bad_ch = np.random.randint(0, 8)
                if np.random.rand() < 0.5:
                    win[:, bad_ch] *= 0.2
                    win[:, 8 + bad_ch] *= 0.2
                else:
                    win[:, bad_ch] += np.random.uniform(0.5, 1.8)
                    win[:, 8 + bad_ch] += np.random.uniform(0.3, 1.2)

            # 5) Small Gaussian sensor noise + occasional 1-frame BLE jitter
            win += np.random.normal(0.0, 0.06, size=win.shape).astype(np.float32)
            if np.random.rand() < 0.15 and self.seq_len >= 4:
                drop_t = np.random.randint(0, self.seq_len - 1)
                win[drop_t] = win[max(0, drop_t - 1)]

        # Return [F, T] for Conv1d
        return torch.from_numpy(win.T), lbl


def load_session_arrays(session_dir: Path, exclude_classes: Tuple[str, ...] = ()) -> dict:
    """Load stream.npz + labels.json and compute 50 Hz features + frame-level labels."""
    npz_path = session_dir / "stream.npz"
    lbl_path = session_dir / "labels.json"
    if not npz_path.exists():
        raise FileNotFoundError(f"Missing {npz_path}")
    d = np.load(npz_path, allow_pickle=True)
    meta = json.loads(str(d["meta"])) if "meta" in d else {}
    emg = d["emg"]
    fs = float(meta.get("rate", DEFAULT_EMG_FS))
    sample_index = d["sample_index"] if "sample_index" in d else np.arange(len(emg), dtype=np.int64)
    imu = d["imu"] if "imu" in d else None
    imu_sample = d["imu_sample"] if "imu_sample" in d else None

    labels_doc = json.loads(lbl_path.read_text()) if lbl_path.exists() else {"spans": []}
    frame_samples, feats, rms_env = extract_session_features(
        emg, sample_index, imu, imu_sample, emg_fs=fs, mains_hz=float(meta.get("mains", 50.0))
    )

    y = np.zeros(len(frame_samples), dtype=np.int64)  # 0 = rest
    ignore_mask = np.zeros(len(frame_samples), dtype=bool)  # transition buffers, BLE gaps & invalidated regions
    excluded = set(exclude_classes or ())
    span_ranges: List[Tuple[int, int, int]] = []  # (class_id, lo_frame, hi_frame) for stratified splitting

    # 1) Mask BLE packet/sample discontinuities so TCN sliding windows NEVER straddle a missing-data jump
    hop_n = max(8, int(round(0.020 * fs)))
    if len(frame_samples) > 1:
        jumps = np.where(np.diff(frame_samples) > int(1.6 * hop_n))[0]
        for j in jumps:
            ignore_mask[j + 1 : min(len(frame_samples), j + 1 + TCN_SEQ_LEN)] = True

    # 2) Label gesture spans (marking outer loose keybind pads as ignore so ramps don't pollute REST)
    for sp in labels_doc.get("spans", []):
        if sp.get("discarded"):
            continue
        cname = sp.get("label", "rest")
        if cname not in CLASS_INDEX or cname == "rest":
            continue
        s0 = int(sp["start_sample"])
        s1 = int(sp["end_sample"])

        lo_all = int(np.searchsorted(frame_samples, s0 - int(0.08 * fs), side="left"))
        hi_all = int(np.searchsorted(frame_samples, s1 + int(0.08 * fs), side="right"))
        ignore_mask[lo_all:hi_all] = True

        # Excluded class (e.g. deprecated two_finger_tap): stay masked out so it neither trains nor pollutes REST
        if cname in excluded:
            hi_guard = min(len(frame_samples), hi_all + TCN_SEQ_LEN)
            ignore_mask[lo_all:hi_guard] = True
            continue

        cid = CLASS_INDEX[cname]
        kind = sp.get("kind") or CLASS_BY_NAME[cname].kind

        # Use explicit trimmed bounds if saved, else run smart auto-trimmer
        if sp.get("trim_spans"):
            sub_spans = [(int(a), int(b)) for a, b in sp["trim_spans"]]
        elif sp.get("trim_start_sample") is not None and sp.get("trim_end_sample") is not None:
            sub_spans = [(int(sp["trim_start_sample"]), int(sp["trim_end_sample"]))]
        else:
            sub_spans = auto_trim_span(frame_samples, feats, rms_env, s0, s1, kind, emg_fs=fs)

        lo_min, hi_max = len(frame_samples), 0
        for ta, tb in sub_spans:
            lo = int(np.searchsorted(frame_samples, ta, side="left"))
            hi = int(np.searchsorted(frame_samples, tb, side="right"))
            if hi <= lo and lo < len(frame_samples):
                hi = lo + 1
            y[lo:hi] = cid
            ignore_mask[lo:hi] = False
            lo_min = min(lo_min, lo)
            hi_max = max(hi_max, hi)
        if hi_max > lo_min:
            span_ranges.append((cid, lo_min, hi_max))

    # 3) Apply explicit invalidated regions ('invalid_spans', e.g. last-10s mistake keybind) LAST so they
    #    override everything AND guard TCN_SEQ_LEN frames after each cut (zero discontinuity leakage!)
    invalid_count = 0
    for inv in labels_doc.get("invalid_spans", []):
        a = int(inv["start_sample"])
        b = int(inv["end_sample"])
        if b <= a:
            continue
        lo = int(np.searchsorted(frame_samples, a, side="left"))
        hi = int(np.searchsorted(frame_samples, b, side="right"))
        hi_guard = min(len(frame_samples), hi + TCN_SEQ_LEN)
        ignore_mask[lo:hi_guard] = True
        y[lo:hi] = 0
        invalid_count += 1

    return {
        "session_id": session_dir.name,
        "donning_id": labels_doc.get("donning_id") or session_dir.name,
        "fs": fs,
        "frame_samples": frame_samples,
        "feats": feats,
        "rms_env": rms_env,
        "y": y,
        "ignore_mask": ignore_mask,
        "span_ranges": span_ranges,
        "n_spans": sum(1 for sp in labels_doc.get("spans", []) if not sp.get("discarded") and sp.get("label") not in excluded),
        "n_invalid_spans": invalid_count,
    }


def _split_train_val(sessions: List[dict], val_ratio: float = 0.2) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]], str]:
    """Leave-one-donning-out if >=2 distinct donnings exist; else stratified per-class span split with 1.0 s purge."""
    donnings = sorted({s["donning_id"] for s in sessions})
    train_idx: List[Tuple[int, int]] = []
    val_idx: List[Tuple[int, int]] = []

    if len(donnings) >= 2:
        val_don = donnings[-1]
        for si, s in enumerate(sessions):
            valid_t = np.where(~s["ignore_mask"])[0]
            target = val_idx if s["donning_id"] == val_don else train_idx
            for t in valid_t:
                target.append((si, int(t)))
        val_pos = sum(1 for si, t in val_idx if sessions[si]["y"][t] > 0)
        if val_pos >= 10 and len(train_idx) >= 50:
            return train_idx, val_idx, f"leave-one-donning-out ({val_don})"
        train_idx.clear()
        val_idx.clear()

    # Stratified per-class span holdout (holds out the last ~20% of spans of EVERY class + tail REST block)
    # with a 1.0 s (50-frame) purge buffer around every validation interval so zero window overlap leaks!
    purge = 50
    for si, s in enumerate(sessions):
        n = len(s["y"])
        if n < 20:
            continue
        is_val = np.zeros(n, dtype=bool)
        is_purge = np.zeros(n, dtype=bool)

        by_cls: Dict[int, List[Tuple[int, int]]] = {}
        for cid, lo, hi in s.get("span_ranges", []):
            by_cls.setdefault(cid, []).append((lo, hi))

        for cid, ranges in by_cls.items():
            ranges = sorted(ranges)
            k_val = max(1, int(round(len(ranges) * val_ratio))) if len(ranges) >= 3 else 0
            for lo, hi in ranges[-k_val:] if k_val > 0 else []:
                is_val[lo:hi] = True
                is_purge[max(0, lo - purge):min(n, hi + purge)] = True

        # Hold out the final 20% of REST frames (away from training spans) for honest null_fp_per_min
        rest_split = int(n * (1.0 - val_ratio))
        rest_only = (s["y"] == 0) & (~s["ignore_mask"])
        tail_rest = np.zeros(n, dtype=bool)
        tail_rest[min(n, rest_split + purge):] = True
        is_val |= (tail_rest & rest_only)
        is_purge[max(0, rest_split - purge):min(n, rest_split + purge)] = True

        for t in range(n):
            if s["ignore_mask"][t]:
                continue
            if is_val[t]:
                val_idx.append((si, t))
            elif not is_purge[t]:
                train_idx.append((si, t))

    return train_idx, val_idx, "stratified-span-block (80/20, 1s purge)"


def _subsample_rest(indices: List[Tuple[int, int]], sessions: List[dict], max_rest_ratio: float = 4.0) -> List[Tuple[int, int]]:
    """Keep ALL gesture frames + up to max_rest_ratio * n_pos evenly/randomly sampled REST frames."""
    pos = [idx for idx in indices if sessions[idx[0]]["y"][idx[1]] > 0]
    neg = [idx for idx in indices if sessions[idx[0]]["y"][idx[1]] == 0]
    if not pos:
        return indices
    max_neg = int(max(len(pos) * max_rest_ratio, 400))
    if len(neg) > max_neg:
        pick = np.random.choice(len(neg), size=max_neg, replace=False)
        neg = [neg[i] for i in sorted(pick)]
    return pos + neg


def train_model(
    session_ids: List[str],
    arch: str = "tcn",
    epochs: int = 35,
    batch_size: int = 128,
    lr: float = 2.0e-3,
    model_name: Optional[str] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    exclude_classes: Tuple[str, ...] = ("two_finger_tap",),
) -> dict:
    """Train CausalTCN or FrameMLP on selected sessions and save a versioned model checkpoint."""
    ensure_data_dirs()
    t_start = time.monotonic()

    sessions = [load_session_arrays(SESSIONS_DIR / sid, exclude_classes=exclude_classes) for sid in session_ids]
    sessions = [s for s in sessions if len(s["feats"]) > 0]
    if not sessions:
        raise ValueError("No valid feature frames found in selected sessions.")

    train_all, val_idx, split_desc = _split_train_val(sessions)
    if not train_all:
        raise ValueError("Not enough labeled data to build a training split.")

    # Compute normalization mean/std strictly on training frames
    tr_feats = np.stack([sessions[si]["feats"][t] for si, t in train_all], axis=0)
    mean = np.mean(tr_feats, axis=0).astype(np.float32)
    std = np.std(tr_feats, axis=0).astype(np.float32)
    std = np.where(std < 1e-4, 1.0, std).astype(np.float32)

    norm_X = [((s["feats"] - mean) / std).astype(np.float32) for s in sessions]

    train_idx = _subsample_rest(train_all, sessions, max_rest_ratio=4.5)
    y_train = np.array([sessions[si]["y"][t] for si, t in train_idx], dtype=np.int64)
    y_val = np.array([sessions[si]["y"][t] for si, t in val_idx], dtype=np.int64) if val_idx else np.zeros(0, np.int64)

    # Inverse-sqrt class weights so rare sharp taps get strong gradient without exploding false positives
    counts = np.bincount(y_train, minlength=len(CLASS_NAMES)).astype(np.float32)
    present_classes = [i for i, c in enumerate(counts) if c > 0]
    weights = np.ones(len(CLASS_NAMES), dtype=np.float32)
    max_c = float(np.max(counts)) if len(counts) else 1.0
    for c in range(len(CLASS_NAMES)):
        if counts[c] > 0:
            weights[c] = float(np.clip(np.sqrt(max_c / counts[c]), 1.0, 7.0))
        else:
            weights[c] = 0.0
    weights[0] = 1.15  # balanced precision penalty on REST false positives

    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = build_model(arch, in_dim=FEATURE_DIM, num_classes=len(CLASS_NAMES)).to(device)
    criterion = nn.CrossEntropyLoss(weight=torch.from_numpy(weights).to(device), label_smoothing=0.04)
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=5e-3)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=max(1, epochs))

    ds_train = SequenceWindowDataset(norm_X, train_idx, y_train, seq_len=TCN_SEQ_LEN, augment=True)
    dl_train = DataLoader(ds_train, batch_size=batch_size, shuffle=True, drop_last=False)

    dl_val = None
    if len(val_idx) > 0:
        ds_val = SequenceWindowDataset(norm_X, val_idx, y_val, seq_len=TCN_SEQ_LEN, augment=False)
        dl_val = DataLoader(ds_val, batch_size=256, shuffle=False)

    best_score = -1.0
    best_state = None
    history = []

    for ep in range(1, epochs + 1):
        model.train()
        loss_sum, n_sum = 0.0, 0
        for xb, yb in dl_train:
            xb = xb.to(device, non_blocking=True)
            yb = yb.to(device, non_blocking=True)
            optimizer.zero_grad(set_to_none=True)
            logits = model(xb)
            loss = criterion(logits, yb)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            optimizer.step()
            loss_sum += float(loss.item()) * len(yb)
            n_sum += len(yb)
        scheduler.step()
        tr_loss = loss_sum / max(1, n_sum)

        val_f1, val_acc = 0.0, 0.0
        if dl_val is not None:
            model.eval()
            preds = []
            with torch.no_grad():
                for xb, _ in dl_val:
                    preds.append(model(xb.to(device)).argmax(dim=1).cpu().numpy())
            y_pred = np.concatenate(preds) if preds else np.zeros(0, np.int64)
            eval_labels = sorted(set(y_val.tolist()))
            val_f1 = float(f1_score(y_val, y_pred, labels=eval_labels, average="macro", zero_division=0))
            val_acc = float(np.mean(y_pred == y_val))
            score = val_f1
        else:
            score = -tr_loss

        if score >= best_score:
            best_score = score
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}

        row = {"epoch": ep, "epochs": epochs, "train_loss": round(tr_loss, 4),
               "val_macro_f1": round(val_f1, 4), "val_acc": round(val_acc, 4),
               "elapsed_s": round(time.monotonic() - t_start, 2)}
        history.append(row)
        if progress_cb:
            progress_cb(row)

    if best_state is not None:
        model.load_state_dict(best_state)
    model.eval()

    # Final validation evaluation + confusion matrix + false positives/min on REST background
    cm = np.zeros((len(CLASS_NAMES), len(CLASS_NAMES)), dtype=int)
    per_class_f1: Dict[str, float] = {}
    val_macro_f1 = 0.0
    val_acc = 0.0
    null_fp_per_min = 0.0
    if dl_val is not None and len(y_val) > 0:
        preds = []
        with torch.no_grad():
            for xb, _ in dl_val:
                preds.append(model(xb.to(device)).argmax(dim=1).cpu().numpy())
        y_pred = np.concatenate(preds)
        cm = confusion_matrix(y_val, y_pred, labels=list(range(len(CLASS_NAMES))))
        f1s = f1_score(y_val, y_pred, labels=list(range(len(CLASS_NAMES))), average=None, zero_division=0)
        for i, cname in enumerate(CLASS_NAMES):
            if np.any(y_val == i):
                per_class_f1[cname] = round(float(f1s[i]), 4)
        val_macro_f1 = round(float(np.mean(list(per_class_f1.values()))) if per_class_f1 else 0.0, 4)
        val_acc = round(float(np.mean(y_pred == y_val)), 4)

        # Count distinct false-positive events (rising edges from REST into non-REST lasting >=3 frames)
        rest_mask = y_val == 0
        rest_minutes = float(np.sum(rest_mask)) * 0.020 / 60.0
        if rest_minutes > 1e-4:
            fp_seq = (y_pred[rest_mask] > 0).astype(np.int32)
            # Count runs of >= 3 consecutive non-rest frames
            run, fp_events = 0, 0
            for v in fp_seq:
                if v:
                    run += 1
                    if run == 3:
                        fp_events += 1
                else:
                    run = 0
            null_fp_per_min = round(fp_events / rest_minutes, 2)

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    mid = model_name or f"{arch}_{ts}"
    out_dir = MODELS_DIR / mid
    out_dir.mkdir(parents=True, exist_ok=True)

    n_params = count_params(model)
    metrics = {
        "model_id": mid,
        "arch": arch,
        "device": device,
        "gpu_name": torch.cuda.get_device_name(0) if device == "cuda" else "CPU",
        "created": datetime.datetime.now().isoformat(),
        "train_seconds": round(time.monotonic() - t_start, 2),
        "n_params": n_params,
        "split": split_desc,
        "sessions": list(session_ids),
        "train_frames": int(len(y_train)),
        "val_frames": int(len(y_val)),
        "class_counts_train": {CLASS_NAMES[i]: int(counts[i]) for i in range(len(CLASS_NAMES))},
        "present_classes": [CLASS_NAMES[i] for i in present_classes],
        "val_macro_f1": val_macro_f1,
        "val_acc": val_acc,
        "per_class_f1": per_class_f1,
        "null_fp_per_min": null_fp_per_min,
        "confusion_matrix": cm.tolist(),
        "class_names": list(CLASS_NAMES),
        "history": history,
    }

    save_checkpoint(out_dir / "model.pt", model, arch, mean, std, CLASS_NAMES, TCN_SEQ_LEN, metrics)
    int8_info = export_int8_summary(model, mean, std, out_dir / "weights_int8_summary.json")
    metrics["est_int8_flash_bytes"] = int8_info["est_int8_flash_bytes"]
    (out_dir / "meta.json").write_text(json.dumps(metrics, indent=2))
    return metrics
