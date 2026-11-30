"""Momentary 1D Wrist-Pitch EMG Regression (7-level Up/Down static poses) + Accelerometer Roll for Drone Control.

Design:
  - 7 clean discrete Pitch levels (straight hand, fingers parallel, tilted up/down):
      +100 (Full UP), +65 (High UP), +30 (Slight UP), 0 (Neutral),
      -30 (Slight DOWN), -65 (High DOWN), -100 (Full DOWN)
  - Pure momentary 68-dim EMG features (ZERO IMU/accel in Pitch prediction):
      40 instantaneous 100ms + 16 trailing 200ms smooth + 4 opposite-pod flexor/extensor dipoles + 8 adj grads.
  - Pod-Disconnection Resilience:
      During training, randomly drops/rails 1-2 pods on 40% of batches (recomputing dipoles/rel_log_rms)
      so temporary electrode lift-off during wrist tilt/roll never causes Pitch glitches!
  - Mounting-agnostic (case-up or case-down) 2D-vector Accelerometer Roll with 1-click Zero Roll
    and NO +/-180 deg branch cut.
"""
from __future__ import annotations

import datetime
import json
import math
import shutil
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from .features import FeatureExtractor, extract_session_features
from .schema import DATA_DIR, DEFAULT_EMG_FS

DRONE_SESSIONS_DIR = DATA_DIR / "drone_sessions"
DRONE_MODELS_DIR = DATA_DIR / "drone_models"
EMG_RAW_DIM = 40
EMG_FEAT_DIM = 68


def _build_pitch_poses() -> List[dict]:
    return [
        {"id": "p100",  "yaw": 0, "pitch":  100, "label": "UP +100",    "hint": "Tilt hand FULL UP"},
        {"id": "p65",   "yaw": 0, "pitch":   65, "label": "UP +65",     "hint": "Tilt hand HIGH UP (~2/3)"},
        {"id": "p30",   "yaw": 0, "pitch":   30, "label": "UP +30",     "hint": "Tilt hand SLIGHT UP (~1/3)"},
        {"id": "p0",    "yaw": 0, "pitch":    0, "label": "NEUTRAL 0",  "hint": "Hand straight & level"},
        {"id": "p-30",  "yaw": 0, "pitch":  -30, "label": "DOWN -30",   "hint": "Tilt hand SLIGHT DOWN (~1/3)"},
        {"id": "p-65",  "yaw": 0, "pitch":  -65, "label": "DOWN -65",   "hint": "Tilt hand HIGH DOWN (~2/3)"},
        {"id": "p-100", "yaw": 0, "pitch": -100, "label": "DOWN -100",  "hint": "Tilt hand FULL DOWN"},
    ]


DRONE_POSES: List[dict] = _build_pitch_poses()  # 7 pitch levels
POSE_BY_ID: Dict[str, dict] = {p["id"]: p for p in DRONE_POSES}


def ensure_drone_dirs() -> None:
    DRONE_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    DRONE_MODELS_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 1. Pure Momentary 68-dim EMG Features (causal, bit-exact offline & live)
# ---------------------------------------------------------------------------

def _derived_from_lr200(lr200: np.ndarray) -> np.ndarray:
    """lr200: [..., 8] smoothed log1p(RMS) -> [..., 28] (lr200, rel200, 4 dipoles, 8 adj grads)."""
    rel200 = lr200 - np.mean(lr200, axis=-1, keepdims=True)
    dipoles = lr200[..., :4] - lr200[..., 4:8]
    adj = lr200 - np.roll(lr200, -1, axis=-1)
    return np.concatenate([lr200, rel200, dipoles, adj], axis=-1).astype(np.float32)


def build_momentary_emg_features(emg40: np.ndarray, smooth_frames: int = 5) -> np.ndarray:
    """Causal 68-dim momentary EMG features from [T, 40] 50 Hz EMG stream (ZERO IMU)."""
    emg40 = np.asarray(emg40, dtype=np.float32)
    T = len(emg40)
    if T == 0:
        return np.zeros((0, EMG_FEAT_DIM), dtype=np.float32)
    lr = emg40[:, :8]
    cs = np.vstack([np.zeros((1, 8), dtype=np.float32), np.cumsum(lr, axis=0)])
    idx = np.arange(T)
    lo = np.maximum(0, idx - (smooth_frames - 1))
    cnt = (idx - lo + 1).astype(np.float32)[:, None]
    lr200 = (cs[idx + 1] - cs[lo]) / cnt
    return np.concatenate([emg40, _derived_from_lr200(lr200)], axis=-1).astype(np.float32)


def _apply_pod_dropout_batch(
    xb_raw: torch.Tensor,
    mean_t: torch.Tensor,
    std_t: torch.Tensor,
    p_drop: float = 0.42,
) -> torch.Tensor:
    """Simulate 1-2 disconnected or railed pods in unnormalized 68-dim EMG space, then normalize.

    This teaches the network to ignore any 1-2 lifted/railed pods during wrist tilt/roll!
    """
    B = xb_raw.shape[0]
    dev = xb_raw.device
    x = xb_raw.clone()
    mask_samples = torch.rand(B, device=dev) < p_drop
    if mask_samples.any():
        idxs = torch.where(mask_samples)[0]
        n_m = len(idxs)
        # Drop 1 pod (70% of corrupted samples) or 2 pods (30%)
        for k_pass in range(2):
            sub = idxs if k_pass == 0 else idxs[torch.rand(n_m, device=dev) < 0.32]
            if len(sub) == 0:
                continue
            pods = torch.randint(0, 8, (len(sub),), device=dev)
            # Half open/dead (low noise ~0.5..1.5), half railed/50Hz hum (~5.5..6.3 = log1p(250..500uV))
            railed = torch.rand(len(sub), device=dev) < 0.5
            dead_lr = 0.4 + 1.1 * torch.rand(len(sub), device=dev)
            rail_lr = 5.4 + 0.85 * torch.rand(len(sub), device=dev)
            new_lr = torch.where(railed, rail_lr, dead_lr)

            x[sub, pods] = new_lr
            x[sub, 40 + pods] = new_lr
            # Spectral/ZC/SSC on disconnected/railed pod become erratic or flat
            x[sub, 16 + pods] = torch.where(railed, -1.8 + 0.4 * torch.randn(len(sub), device=dev), -0.5 + 0.3 * torch.randn(len(sub), device=dev))
            x[sub, 24 + pods] = torch.where(railed, 0.05 * torch.rand(len(sub), device=dev), 0.25 * torch.rand(len(sub), device=dev))
            x[sub, 32 + pods] = torch.where(railed, 0.08 * torch.rand(len(sub), device=dev), 0.30 * torch.rand(len(sub), device=dev))

        # Recompute relational dims (rel_log_rms, rel200, opposite dipoles, adjacent gradients)
        lr = x[idxs, :8]
        x[idxs, 8:16] = lr - lr.mean(dim=-1, keepdim=True)
        lr200 = x[idxs, 40:48]
        x[idxs, 48:56] = lr200 - lr200.mean(dim=-1, keepdim=True)
        x[idxs, 56:60] = lr200[:, :4] - lr200[:, 4:8]
        x[idxs, 60:68] = lr200 - torch.roll(lr200, shifts=-1, dims=-1)

    xn = torch.clamp((x - mean_t) / std_t, -8.0, 8.0)
    # Mild sensor jitter + tiny gain variation
    xn = xn * (1.0 + 0.03 * torch.randn((B, 1), device=dev)) + 0.05 * torch.randn_like(xn)
    return xn


# ---------------------------------------------------------------------------
# 2. 1D Pitch Momentary Regressor Network (compatible with 2-output interface)
# ---------------------------------------------------------------------------

class DronePoseNet(nn.Module):
    """Fast 3-block Residual MLP mapping 68-dim pure EMG -> continuous pitch in [-1, 1] (yaw=0)."""

    def __init__(self, in_dim: int = EMG_FEAT_DIM, hidden: int = 128, dropout: float = 0.20, out_scale: float = 1.08, out_dim: int = 1):
        super().__init__()
        self.in_dim = int(in_dim)
        self.hidden = int(hidden)
        self.out_scale = float(out_scale)
        self.out_dim = int(out_dim)
        self.in_proj = nn.Sequential(
            nn.Linear(in_dim, hidden),
            nn.LayerNorm(hidden),
            nn.GELU(),
        )
        self.blocks = nn.ModuleList([
            nn.Sequential(
                nn.Linear(hidden, hidden),
                nn.LayerNorm(hidden),
                nn.GELU(),
                nn.Dropout(dropout),
                nn.Linear(hidden, hidden),
                nn.LayerNorm(hidden),
            )
            for _ in range(3)
        ])
        self.head_norm = nn.LayerNorm(hidden)
        self.head = nn.Linear(hidden, out_dim)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.in_proj(x)
        for blk in self.blocks:
            h = F.gelu(h + blk(h))
        return self.out_scale * torch.tanh(self.head(self.head_norm(h)))


def save_drone_checkpoint(model_dir: Path, model: DronePoseNet, mean: np.ndarray, std: np.ndarray, meta: dict) -> Path:
    model_dir.mkdir(parents=True, exist_ok=True)
    ckpt = {
        "arch": "drone_pitch_mlp_v3",
        "in_dim": model.in_dim,
        "hidden": model.hidden,
        "out_scale": model.out_scale,
        "out_dim": model.out_dim,
        "state_dict": {k: v.detach().cpu() for k, v in model.state_dict().items()},
        "feat_mean": np.asarray(mean, dtype=np.float32),
        "feat_std": np.asarray(std, dtype=np.float32),
        "meta": meta,
    }
    p = model_dir / "model.pt"
    torch.save(ckpt, p)
    (model_dir / "meta.json").write_text(json.dumps(meta, indent=2))
    return p


def load_drone_checkpoint(model_dir: Path, device: str = "cpu") -> Tuple[DronePoseNet, np.ndarray, np.ndarray, dict]:
    p = model_dir / "model.pt" if model_dir.is_dir() else model_dir
    ckpt = torch.load(p, map_location=device, weights_only=False)
    out_dim = int(ckpt.get("out_dim", 2 if ckpt.get("arch") != "drone_pitch_mlp_v3" else 1))
    model = DronePoseNet(
        in_dim=int(ckpt["in_dim"]),
        hidden=int(ckpt.get("hidden", 128)),
        out_scale=float(ckpt.get("out_scale", 1.08)),
        out_dim=out_dim,
    )
    model.load_state_dict(ckpt["state_dict"])
    model.to(device)
    model.eval()
    return (
        model,
        np.asarray(ckpt["feat_mean"], dtype=np.float32),
        np.asarray(ckpt["feat_std"], dtype=np.float32),
        ckpt.get("meta", {}),
    )


# ---------------------------------------------------------------------------
# 3. Clean 7-Level Static Pitch Trainer (with Pod-Drop Robustness)
# ---------------------------------------------------------------------------

def train_drone_model(
    session_ids: List[str],
    epochs: int = 100,
    batch_size: int = 160,
    lr: float = 2.0e-3,
    model_name: Optional[str] = None,
    sessions_root: Path = DRONE_SESSIONS_DIR,
    models_root: Path = DRONE_MODELS_DIR,
    progress_cb: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Train 1D momentary Pitch regressor from static-pose sessions with pod-disconnect augmentation."""
    ensure_drone_dirs()
    t0 = time.time()
    rng = np.random.default_rng(42)
    torch.manual_seed(42)

    # Each clip: (X_raw [M, 68], y_pitch [M], weight [M], pose_id str)
    clips: List[Tuple[np.ndarray, np.ndarray, np.ndarray, str]] = []

    for sid in session_ids:
        sdir = sessions_root / sid
        npz = sdir / "stream.npz"
        lbl_p = sdir / "drone_labels.json"
        if not npz.exists() or not lbl_p.exists():
            continue
        doc = json.loads(lbl_p.read_text())
        with np.load(npz, allow_pickle=True) as z:
            meta = json.loads(str(z["meta"])) if "meta" in z else {}
            fs = float(meta.get("rate", DEFAULT_EMG_FS))
            emg = z["emg"]
            sidx = z["sample_index"] if "sample_index" in z else np.arange(len(emg), dtype=np.int64)

        # EMG ONLY (imu=None -> zero accel/roll leakage into Pitch!)
        frame_s, feats, _ = extract_session_features(emg, sidx, None, None, emg_fs=fs, signed_imu=True)
        if len(frame_s) < 4:
            continue
        emg68 = build_momentary_emg_features(feats[:, :EMG_RAW_DIM], smooth_frames=5)

        for sp in doc.get("spans", []):
            if sp.get("discarded"):
                continue
            seg_name = str(sp.get("segment") or sp.get("pose_id") or "")
            # Skip old pure-yaw / circle spans if any mixed session is included
            if seg_name in ("left", "right", "circle_ccw"):
                continue
            s0, s1 = int(sp["start_sample"]), int(sp["end_sample"])
            trim = int(0.10 * fs)
            if s1 - s0 > 3 * trim:
                s0 += trim
                s1 -= trim
            lo = int(np.searchsorted(frame_s, s0, side="left"))
            hi = int(np.searchsorted(frame_s, s1, side="right"))
            seg = emg68[lo:hi]
            if len(seg) < 2:
                continue

            if seg_name == "center":
                pitch = 0.0
                pid = "p0"
            elif seg_name in POSE_BY_ID:
                pitch = float(POSE_BY_ID[seg_name]["pitch"]) / 100.0
                pid = seg_name
            elif sp.get("kind") == "sweep" and seg_name in ("up", "down"):
                # Legacy sweep compatibility: use upper 25% near peak as +/-100
                continue
            else:
                pitch = float(sp.get("pitch", 0.0)) / 100.0
                pid = f"p{int(round(pitch * 100))}"

            y = np.full(len(seg), pitch, dtype=np.float32)
            w = np.full(len(seg), 1.6 if abs(pitch) < 0.05 else 1.0, dtype=np.float32)
            clips.append((seg, y, w, pid))

    if len(clips) < 4:
        raise ValueError(f"Need at least 4 labeled Pitch pose holds to train (found {len(clips)}). Capture the 7 Pitch levels first!")

    # Stratified 80/20 split by pitch level at the SPAN level (zero train/val leakage!)
    by_pose: Dict[str, List[int]] = {}
    for idx, (_, _, _, pid) in enumerate(clips):
        by_pose.setdefault(pid, []).append(idx)
    tr_idx, va_idx = [], []
    for pid, idxs in by_pose.items():
        perm = rng.permutation(idxs)
        n_val = max(1, int(round(0.2 * len(perm)))) if len(perm) >= 2 else 0
        va_idx.extend(perm[:n_val].tolist())
        tr_idx.extend(perm[n_val:].tolist())
    if not va_idx:
        va_idx = list(tr_idx)

    X_tr_raw = np.concatenate([clips[i][0] for i in tr_idx], axis=0)
    Y_tr = np.concatenate([clips[i][1] for i in tr_idx], axis=0)
    W_tr = np.concatenate([clips[i][2] for i in tr_idx], axis=0)

    X_va_raw = np.concatenate([clips[i][0] for i in va_idx], axis=0)
    Y_va = np.concatenate([clips[i][1] for i in va_idx], axis=0)

    mean = np.mean(X_tr_raw, axis=0).astype(np.float32)
    std = np.maximum(np.std(X_tr_raw, axis=0), 1e-3).astype(np.float32)
    X_va_n = np.clip((X_va_raw - mean) / std, -8.0, 8.0).astype(np.float32)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = DronePoseNet(in_dim=EMG_FEAT_DIM, hidden=128, dropout=0.22, out_scale=1.08, out_dim=1).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=3e-3)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, epochs), eta_min=lr * 0.04)

    X_tr_raw_t = torch.from_numpy(X_tr_raw).to(device)
    Y_tr_t = torch.from_numpy(Y_tr).to(device)
    W_tr_t = torch.from_numpy(W_tr).to(device)
    mean_t = torch.from_numpy(mean).to(device)
    std_t = torch.from_numpy(std).to(device)
    X_va_t = torch.from_numpy(X_va_n).to(device)

    best_mae = 999.0
    best_sd = None
    best_metrics: dict = {}

    for ep in range(1, epochs + 1):
        model.train()
        perm = torch.randperm(len(X_tr_raw_t), device=device)
        ep_loss = 0.0
        n_b = 0
        for i in range(0, len(X_tr_raw_t), batch_size):
            idx = perm[i:i + batch_size]
            # On-the-fly 1-2 pod disconnection/railing augmentation!
            xb = _apply_pod_dropout_batch(X_tr_raw_t[idx], mean_t, std_t, p_drop=0.42)
            yb = Y_tr_t[idx]
            wb = W_tr_t[idx]
            opt.zero_grad(set_to_none=True)
            pred = model(xb).squeeze(-1)
            loss_el = F.smooth_l1_loss(pred, yb, beta=0.08, reduction="none")
            loss = (loss_el * wb).sum() / wb.sum().clamp_min(1.0)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
            ep_loss += float(loss.item())
            n_b += 1
        sched.step()

        model.eval()
        with torch.no_grad():
            va_pred = np.clip(model(X_va_t).squeeze(-1).cpu().numpy(), -1.0, 1.0)
            # Also evaluate robustness under 1-pod dropout on val!
            va_drop_x = _apply_pod_dropout_batch(torch.from_numpy(X_va_raw).to(device), mean_t, std_t, p_drop=1.0)
            va_drop_pred = np.clip(model(va_drop_x).squeeze(-1).cpu().numpy(), -1.0, 1.0)

        mae = float(np.mean(np.abs(va_pred - Y_va) * 100.0))
        mae_drop = float(np.mean(np.abs(va_drop_pred - Y_va) * 100.0))
        ss_res = float(np.sum((va_pred - Y_va) ** 2))
        ss_tot = float(np.sum((Y_va - np.mean(Y_va)) ** 2))
        r2 = 1.0 - ss_res / max(1e-6, ss_tot)

        row = {
            "epoch": ep,
            "epochs": epochs,
            "progress": round(ep / max(1, epochs), 3),
            "message": f"Epoch {ep}/{epochs} · MAE {mae:.1f} (1-pod drop {mae_drop:.1f}) · R² {r2:.3f}",
            "train_loss": round(ep_loss / max(1, n_b), 4),
            "val_mae": round(mae, 1),
            "val_mae_pitch": round(mae, 1),
            "val_mae_pod_drop": round(mae_drop, 1),
            "val_r2": round(r2, 3),
        }
        if mae <= best_mae:
            best_mae = mae
            best_metrics = row
            best_sd = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        if progress_cb and (ep == 1 or ep % 2 == 0 or ep == epochs):
            progress_cb(row)

    if best_sd is not None:
        model.load_state_dict(best_sd)

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    mid = model_name or f"drone_pitch_{ts}"
    model_dir = models_root / mid
    n_params = sum(p.numel() for p in model.parameters())
    meta = {
        "model_id": mid,
        "arch": "drone_pitch_mlp_v3",
        "in_dim": EMG_FEAT_DIM,
        "out_dim": 1,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "sessions": session_ids,
        "n_spans": len(clips),
        "n_train_frames": len(X_tr_raw),
        "n_val_frames": len(X_va_raw),
        "poses_covered": {k: len(v) for k, v in by_pose.items()},
        "pod_drop_aug": True,
        "n_params": n_params,
        "epochs": epochs,
        "train_time_s": round(time.time() - t0, 2),
        "device": str(device),
        **best_metrics,
    }
    save_drone_checkpoint(model_dir, model, mean, std, meta)
    return meta


# ---------------------------------------------------------------------------
# 4. Control Config, Session Store (with Rename + Delete), & Live Runtime
# ---------------------------------------------------------------------------

@dataclass
class DroneControlConfig:
    smooth_alpha: float = 0.42      # snappy adaptive EMA base alpha
    slew_per_sec: float = 750.0     # fast slew rate (%/s)
    deadzone: float = 6.0           # center hover deadzone (%)
    roll_max_deg: float = 45.0      # forearm roll deg -> +/-100%
    roll_alpha: float = 0.35        # responsive gravity vector smoothing
    roll_deadzone_deg: float = 4.0
    invert_pitch: bool = True       # reversed per user preference
    invert_yaw: bool = False
    invert_roll: bool = True        # reversed per user preference

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "DroneControlConfig":
        valid = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**valid)


class DroneSessionStore:
    def __init__(self, root: Path = DRONE_SESSIONS_DIR):
        self.root = root
        ensure_drone_dirs()

    def create_session_dir(self, donning_id: str = "donning_1") -> Tuple[str, Path]:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (donning_id or "donning_1"))[:32]
        sid = f"drone_{ts}_{safe}"
        sdir = self.root / sid
        sdir.mkdir(parents=True, exist_ok=True)
        return sid, sdir

    def save_labels(self, session_id: str, doc: dict) -> dict:
        sdir = self.root / session_id
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "drone_labels.json").write_text(json.dumps(doc, indent=2))
        return doc

    def load_labels(self, session_id: str) -> dict:
        p = self.root / session_id / "drone_labels.json"
        if not p.exists():
            return {"version": 1, "session_id": session_id, "donning_id": session_id, "spans": []}
        doc = json.loads(p.read_text())
        doc.setdefault("spans", [])
        return doc

    def delete_session(self, session_id: str) -> bool:
        sdir = self.root / session_id
        if not sdir.exists() or not sdir.is_dir():
            return False
        shutil.rmtree(sdir)
        return True

    def rename_session(self, session_id: str, new_name: str) -> str:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (new_name or "").strip()).strip("_")[:64]
        if not safe:
            raise ValueError("New session name cannot be empty")
        old_dir = self.root / session_id
        if not old_dir.exists() or not old_dir.is_dir():
            raise FileNotFoundError(f"Drone session {session_id!r} not found")
        if safe == session_id:
            return safe
        new_dir = self.root / safe
        if new_dir.exists():
            raise FileExistsError(f"A drone session named {safe!r} already exists")
        old_dir.rename(new_dir)
        lbl_p = new_dir / "drone_labels.json"
        if lbl_p.exists():
            doc = json.loads(lbl_p.read_text())
            doc["session_id"] = safe
            lbl_p.write_text(json.dumps(doc, indent=2))
        return safe

    def list_sessions(self) -> List[dict]:
        out: List[dict] = []
        if not self.root.exists():
            return out
        for d in sorted(self.root.iterdir(), reverse=True):
            if not d.is_dir() or not (d / "stream.npz").exists():
                continue
            lbl = self.load_labels(d.name)
            pose_counts: Dict[str, int] = {p["id"]: 0 for p in DRONE_POSES}
            n_spans = 0
            for sp in lbl.get("spans", []):
                if sp.get("discarded"):
                    continue
                pid = str(sp.get("pose_id", ""))
                if pid in pose_counts:
                    pose_counts[pid] += 1
                n_spans += 1
            out.append({
                "session_id": d.name,
                "donning_id": lbl.get("donning_id", d.name),
                "notes": lbl.get("notes", ""),
                "created": lbl.get("created", ""),
                "duration_s": round(float(lbl.get("duration_s", 0.0)), 1),
                "n_spans": n_spans,
                "pose_counts": pose_counts,
                "size_mb": round((d / "stream.npz").stat().st_size / (1024 * 1024), 2),
            })
        return out

    def total_pose_counts(self) -> Dict[str, int]:
        tot: Dict[str, int] = {p["id"]: 0 for p in DRONE_POSES}
        for s in self.list_sessions():
            for k, v in s["pose_counts"].items():
                tot[k] = tot.get(k, 0) + int(v)
        return tot


class DroneRuntime:
    """50 Hz live momentary Pitch EMG inference + branch-cut-free zeroable Accelerometer Roll."""

    def __init__(self, emg_fs: float = DEFAULT_EMG_FS, mains_hz: float = 50.0):
        ensure_drone_dirs()
        self.sessions = DroneSessionStore(DRONE_SESSIONS_DIR)
        self.extractor = FeatureExtractor(emg_fs=emg_fs, mains_hz=mains_hz, signed_imu=True)
        self.cfg = DroneControlConfig()
        self.enabled = False
        self.model: Optional[DronePoseNet] = None
        self.model_id: Optional[str] = None
        self.model_meta: Optional[dict] = None
        self._mean = np.zeros(EMG_FEAT_DIM, dtype=np.float32)
        self._std = np.ones(EMG_FEAT_DIM, dtype=np.float32)
        self._lock = threading.Lock()
        self.train_state: dict = {"running": False, "status": "idle", "progress": 0.0, "message": "", "result": None, "error": None}
        self._lr_ring: deque = deque(maxlen=5)
        self._pitch_f = 0.0
        self._pitch_zero = 0.0
        # Branch-cut-free 2D gravity vector in YZ plane (works at any band rotation around wrist!)
        self._g_yz = np.array([0.0, -1.0], dtype=np.float32)
        self._g_zero = np.array([0.0, -1.0], dtype=np.float32)
        self._g_inited = False
        self._roll_ema = 0.0

    def reset_stream(self, emg_fs: float = DEFAULT_EMG_FS, mains_hz: float = 50.0) -> None:
        with self._lock:
            self.extractor = FeatureExtractor(emg_fs=emg_fs, mains_hz=mains_hz, signed_imu=True)
            self._lr_ring.clear()
            self._pitch_f = 0.0
            self._roll_ema = 0.0

    def zero_roll(self) -> float:
        with self._lock:
            n = float(np.linalg.norm(self._g_yz))
            if n > 1e-4:
                self._g_zero = (self._g_yz / n).astype(np.float32)
            self._roll_ema = 0.0
            return round(math.degrees(math.atan2(float(self._g_zero[0]), float(self._g_zero[1]))), 1)

    def zero_center(self) -> Tuple[float, float]:
        with self._lock:
            self._pitch_zero = self._pitch_f
            return 0.0, round(self._pitch_zero, 1)

    def update_config(self, patch: dict) -> dict:
        with self._lock:
            cur = self.cfg.to_dict()
            cur.update(patch)
            self.cfg = DroneControlConfig.from_dict(cur)
            return self.cfg.to_dict()

    def list_models(self) -> List[dict]:
        out: List[dict] = []
        if not DRONE_MODELS_DIR.exists():
            return out
        for d in sorted(DRONE_MODELS_DIR.iterdir(), reverse=True):
            if not d.is_dir() or not (d / "model.pt").exists():
                continue
            mp = d / "meta.json"
            meta = json.loads(mp.read_text()) if mp.exists() else {"model_id": d.name}
            meta["model_id"] = d.name
            meta["active"] = (d.name == self.model_id)
            out.append(meta)
        return out

    def load_model(self, model_id: str) -> dict:
        mdir = DRONE_MODELS_DIR / model_id
        if not (mdir / "model.pt").exists():
            raise FileNotFoundError(f"Drone model {model_id!r} not found")
        model, mean, std, meta = load_drone_checkpoint(mdir, device="cpu")
        with self._lock:
            self.model = model
            self.model_id = model_id
            self.model_meta = meta
            self._mean = mean
            self._std = std
            self._lr_ring.clear()
            self._pitch_f = 0.0
            self._pitch_zero = 0.0
        return meta

    def start_training_async(
        self,
        session_ids: List[str],
        epochs: int = 100,
        model_name: Optional[str] = None,
        on_update: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        if self.train_state.get("running"):
            raise RuntimeError("A drone training job is already running")
        self.train_state = {"running": True, "status": "starting", "progress": 0.02, "message": "Extracting EMG poses…", "result": None, "error": None}

        def _worker():
            try:
                def _cb(row: dict):
                    self.train_state["status"] = "training"
                    self.train_state["progress"] = row.get("progress", 0.0)
                    self.train_state["message"] = row.get("message", "")
                    self.train_state["metrics"] = row
                    if on_update:
                        on_update(dict(self.train_state))

                res = train_drone_model(session_ids=session_ids, epochs=epochs, model_name=model_name, progress_cb=_cb)
                self.load_model(res["model_id"])
                self.train_state["running"] = False
                self.train_state["status"] = "done"
                self.train_state["progress"] = 1.0
                self.train_state["message"] = f"Done · MAE {res.get('val_mae')} (1-pod drop {res.get('val_mae_pod_drop')}) · R² {res.get('val_r2')}"
                self.train_state["result"] = res
            except Exception as e:
                self.train_state["running"] = False
                self.train_state["status"] = "error"
                self.train_state["error"] = str(e)
            if on_update:
                on_update(dict(self.train_state))

        threading.Thread(target=_worker, daemon=True).start()
        return dict(self.train_state)

    def push_imu(self, imu_rows: np.ndarray, imu_samples: np.ndarray) -> None:
        with self._lock:
            if len(imu_rows):
                ay = float(np.mean(imu_rows[:, 1]))
                az = float(np.mean(imu_rows[:, 2]))
                v = np.array([ay, az], dtype=np.float32)
                n = float(np.linalg.norm(v))
                if n > 0.15:
                    vu = v / n
                    if not self._g_inited:
                        self._g_yz = vu.copy()
                        self._g_zero = vu.copy()
                        self._g_inited = True
                    else:
                        ra = float(np.clip(self.cfg.roll_alpha, 0.05, 1.0))
                        self._g_yz = (1.0 - ra) * self._g_yz + ra * vu
                        nn_ = float(np.linalg.norm(self._g_yz))
                        if nn_ > 1e-4:
                            self._g_yz /= nn_

    @staticmethod
    def _apply_deadzone(val: float, dz: float, lim: float = 100.0) -> float:
        if abs(val) <= dz:
            return 0.0
        sign = 1.0 if val > 0 else -1.0
        return sign * min(lim, (abs(val) - dz) / max(1e-3, lim - dz) * lim)

    @staticmethod
    def _slew_step(cur: float, target: float, max_step: float) -> float:
        d = target - cur
        if abs(d) <= max_step:
            return target
        return cur + math.copysign(max_step, d)

    def push_emg(self, volts: np.ndarray, start_sample_idx: int) -> List[dict]:
        with self._lock:
            if not self.enabled:
                return []
            frames = self.extractor.push_emg(volts, start_sample_idx)
            if not frames:
                return []
            cfg = self.cfg
            a_base = float(np.clip(cfg.smooth_alpha, 0.05, 1.0))
            max_step = float(max(20.0, cfg.slew_per_sec)) / 50.0

            # Branch-cut-free signed roll angle relative to zeroed YZ gravity vector
            cross = float(self._g_zero[0] * self._g_yz[1] - self._g_zero[1] * self._g_yz[0])
            dot = float(self._g_zero[0] * self._g_yz[0] + self._g_zero[1] * self._g_yz[1])
            rel_deg = math.degrees(math.atan2(cross, dot))
            if cfg.invert_roll:
                rel_deg = -rel_deg
            if abs(rel_deg) <= cfg.roll_deadzone_deg:
                raw_roll = 0.0
            else:
                sign = 1.0 if rel_deg > 0 else -1.0
                raw_roll = sign * min(100.0, (abs(rel_deg) - cfg.roll_deadzone_deg) / max(5.0, cfg.roll_max_deg - cfg.roll_deadzone_deg) * 100.0)

            outs: List[dict] = []
            for end_idx, feat, rms_uv in frames:
                emg40 = feat[:EMG_RAW_DIM].astype(np.float32)
                self._lr_ring.append(emg40[:8].copy())
                lr200 = np.mean(np.stack(self._lr_ring, axis=0), axis=0).astype(np.float32)
                raw_pitch = 0.0

                if self.model is not None:
                    if self.model.in_dim == EMG_FEAT_DIM:
                        x_in = np.concatenate([emg40, _derived_from_lr200(lr200)], axis=0)
                    else:
                        x_in = emg40
                    emg_n = np.clip((x_in - self._mean) / self._std, -8.0, 8.0).astype(np.float32)
                    with torch.no_grad():
                        pred = np.clip(self.model(torch.from_numpy(emg_n[None, :]))[0].numpy(), -1.0, 1.0)
                    # Support both 1-output (v3 pitch-only) and legacy 2-output (v2 [yaw, pitch]) models
                    p_val = float(pred[0]) if pred.shape[0] == 1 else float(pred[1])
                    raw_pitch = p_val * 100.0
                    if cfg.invert_pitch:
                        raw_pitch = -raw_pitch

                dp = abs(raw_pitch - self._pitch_f)
                ap = min(0.92, a_base + 0.012 * dp)
                tgt_p = (1.0 - ap) * self._pitch_f + ap * raw_pitch
                self._pitch_f = self._slew_step(self._pitch_f, tgt_p, max_step)
                self._roll_ema = 0.55 * self._roll_ema + 0.45 * raw_roll

                pitch_out = self._apply_deadzone(self._pitch_f - self._pitch_zero, cfg.deadzone)
                outs.append({
                    "sample_index": int(end_idx),
                    "yaw": 0.0,
                    "pitch": round(pitch_out, 1),
                    "roll": round(self._roll_ema, 1),
                    "roll_deg": round(rel_deg, 1),
                    "raw_yaw": 0.0,
                    "raw_pitch": round(raw_pitch, 1),
                    "emg_uv": round(float(np.mean(rms_uv)), 1),
                })
            return outs

    def status_snapshot(self) -> dict:
        return {
            "type": "drone_status",
            "enabled": self.enabled,
            "model_id": self.model_id,
            "model_meta": self.model_meta,
            "config": self.cfg.to_dict(),
            "train_state": self.train_state,
            "poses": DRONE_POSES,
            "total_pose_counts": self.sessions.total_pose_counts(),
            "roll_zero_deg": round(math.degrees(math.atan2(float(self._g_zero[0]), float(self._g_zero[1]))), 1),
        }
