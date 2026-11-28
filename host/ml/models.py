"""Compact neural gesture classifiers designed for fast RTX 3090 training AND future nRF52832 int8 port.

Architectures:
  1. CausalTCN (~13k params): strictly causal dilated depthwise-separable 1D-CNN over T=20 frames
     (400 ms context at 50 Hz, 20 ms latency). Quantizes cleanly to ~14 KB Flash / ~4 KB RAM (CMSIS-NN).
  2. FrameMLP (~20k params): fast 5-frame stacked MLP baseline (100 ms local context) for instant comparison.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from .schema import CLASS_NAMES, FEATURE_DIM, TCN_SEQ_LEN


class CausalDWBlock(nn.Module):
    """Strictly causal depthwise-separable dilated Conv1d residual block."""

    def __init__(self, channels: int, kernel_size: int = 3, dilation: int = 1, dropout: float = 0.15):
        super().__init__()
        self.pad = (kernel_size - 1) * dilation
        self.dw = nn.Conv1d(channels, channels, kernel_size, dilation=dilation, groups=channels, bias=False)
        self.bn1 = nn.BatchNorm1d(channels)
        self.pw = nn.Conv1d(channels, channels, kernel_size=1, bias=False)
        self.bn2 = nn.BatchNorm1d(channels)
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = F.pad(x, (self.pad, 0))
        h = F.relu(self.bn1(self.dw(h)))
        h = self.drop(F.relu(self.bn2(self.pw(h))))
        return x + h


class CausalTCN(nn.Module):
    """Multi-scale causal 1D-TCN operating on [B, F=56, T=20] -> logits [B, num_classes].

    Combines an instantaneous newest-frame branch with dilated causal context (d=1, 2, 4) so
    both sharp 60 ms taps AND arbitrary-duration steady-state holds classify cleanly without
    memorizing hold lengths.
    """

    def __init__(self, in_dim: int = FEATURE_DIM, num_classes: int = len(CLASS_NAMES),
                 hidden: int = 48, dropout: float = 0.25):
        super().__init__()
        self.in_dim = in_dim
        self.num_classes = num_classes
        self.hidden = hidden
        self.stem_pad = 2
        self.stem = nn.Conv1d(in_dim, hidden, kernel_size=3, bias=False)
        self.stem_bn = nn.BatchNorm1d(hidden)
        self.b0 = CausalDWBlock(hidden, kernel_size=3, dilation=1, dropout=dropout)
        self.b1 = CausalDWBlock(hidden, kernel_size=3, dilation=2, dropout=dropout)
        self.b2 = CausalDWBlock(hidden, kernel_size=3, dilation=4, dropout=dropout)
        self.head_drop = nn.Dropout(dropout * 0.6)
        self.head = nn.Linear(hidden * 2, num_classes)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: [B, F, T]
        h = F.pad(x, (self.stem_pad, 0))
        h = F.relu(self.stem_bn(self.stem(h)))
        h = self.b0(h)
        h = self.b1(h)
        h = self.b2(h)
        # Dual readout: sharp newest frame + 80 ms smoothed tail
        last = h[:, :, -1]
        short_avg = h[:, :, -4:].mean(dim=2)
        return self.head(self.head_drop(torch.cat([last, short_avg], dim=1)))


class FrameMLP(nn.Module):
    """Compact stacked-frame MLP baseline operating on the newest stack_len frames of [B, F, T]."""

    def __init__(self, in_dim: int = FEATURE_DIM, num_classes: int = len(CLASS_NAMES),
                 stack_len: int = 5, dropout: float = 0.2):
        super().__init__()
        self.in_dim = in_dim
        self.num_classes = num_classes
        self.stack_len = stack_len
        self.net = nn.Sequential(
            nn.Linear(in_dim * stack_len, 64),
            nn.BatchNorm1d(64),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(64, 32),
            nn.BatchNorm1d(32),
            nn.ReLU(),
            nn.Dropout(dropout * 0.5),
            nn.Linear(32, num_classes),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: [B, F, T] -> take newest stack_len frames
        s = x[:, :, -self.stack_len:].reshape(x.shape[0], -1)
        return self.net(s)


def build_model(arch: str, in_dim: int = FEATURE_DIM, num_classes: int = len(CLASS_NAMES),
                hidden: int = 48) -> nn.Module:
    if arch == "tcn":
        return CausalTCN(in_dim=in_dim, num_classes=num_classes, hidden=hidden)
    if arch == "mlp":
        return FrameMLP(in_dim=in_dim, num_classes=num_classes)
    raise ValueError(f"Unknown architecture: {arch!r} (expected 'tcn' or 'mlp')")


def count_params(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters())


def save_checkpoint(
    path: Path,
    model: nn.Module,
    arch: str,
    mean: np.ndarray,
    std: np.ndarray,
    class_names: list[str],
    seq_len: int = TCN_SEQ_LEN,
    metrics: dict | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "arch": arch,
        "hidden": int(getattr(model, "hidden", 48)),
        "feature_version": 2,
        "in_dim": int(mean.shape[0]),
        "num_classes": len(class_names),
        "class_names": list(class_names),
        "seq_len": int(seq_len),
        "mean": mean.astype(np.float32),
        "std": std.astype(np.float32),
        "state_dict": {k: v.detach().cpu() for k, v in model.state_dict().items()},
        "metrics": metrics or {},
    }
    torch.save(payload, path)


def load_checkpoint(path: Path, device: str = "cpu") -> Tuple[nn.Module, dict]:
    ckpt = torch.load(path, map_location=device, weights_only=False)
    if int(ckpt.get("feature_version", 1)) < 2:
        raise ValueError(f"Checkpoint {path.parent.name} uses legacy v1 features — pick a v2 model or retrain.")
    hidden = int(ckpt.get("hidden", 48))
    model = build_model(ckpt["arch"], in_dim=int(ckpt["in_dim"]), num_classes=int(ckpt["num_classes"]), hidden=hidden)
    model.load_state_dict(ckpt["state_dict"])
    model.to(device)
    model.eval()
    return model, ckpt


def export_int8_summary(model: nn.Module, mean: np.ndarray, std: np.ndarray, out_path: Path) -> dict:
    """Export quantization-ready metadata & parameter footprint estimate for future nRF52832 CMSIS-NN port."""
    layers = []
    total_int8_bytes = 0
    for name, p in model.named_parameters():
        arr = p.detach().cpu().numpy()
        scale = float(np.max(np.abs(arr)) / 127.0) if arr.size else 1.0
        total_int8_bytes += int(arr.size)
        layers.append({"name": name, "shape": list(arr.shape), "numel": int(arr.size), "scale": scale})
    summary = {
        "n_params": count_params(model),
        "est_int8_flash_bytes": total_int8_bytes + int(mean.size * 8),
        "layers": layers,
    }
    out_path.write_text(json.dumps(summary, indent=2))
    return summary
