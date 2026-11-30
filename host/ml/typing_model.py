"""Streaming 1D-CNN (per-frame LayerNorm + asymmetric lookahead) + Causal GRU CTC model.

Designed for both:
  1. Fast GPU batch training with PyTorch nn.CTCLoss (variable-length character, spliced-word & real-word sequences).
  2. Exact stateful 50 Hz streaming inference (per-frame LayerNorm + asymmetric conv lookahead eliminates
     GroupNorm streaming mismatch and mid-letter prefix misfires like 'a' firing halfway through 'd').
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from .schema import FEATURE_DIM
from .typing_schema import NUM_TYPING_CLASSES

# Model architecture presets:
#   "pc"   : ~147K params (~0.59 MB fp32, 120 ms lookahead) — highest accuracy on host CPU
#   "band" : ~39.8K params (~38.8 KB int8, ~10 KB RAM, 120 ms lookahead) — fits nRF52832 (512 KB Flash / 64 KB RAM)
TYPING_PRESETS = {
    "band": {
        "cnn_ch": 40, "gru_hidden": 64, "gru_layers": 1, "dropout": 0.15,
        "lookahead": 8, "norm_type": "layer", "wd": 1e-3, "lr": 2.5e-3,
        "label": "Band nRF52832 (39KB · 160ms)",
    },
    "pc": {
        "cnn_ch": 64, "gru_hidden": 96, "gru_layers": 2, "dropout": 0.28,
        "lookahead": 8, "norm_type": "layer", "wd": 3e-3, "lr": 2.2e-3,
        "label": "PC Legacy (147K)",
    },
}


class _FrameLayerNorm(nn.Module):
    """Per-frame LayerNorm over channels C for [B, C, T] tensors.
    Strictly independent of sequence length T -> bit-for-bit parity between offline forward() and 50 Hz streaming!
    """

    def __init__(self, ch: int):
        super().__init__()
        self.ln = nn.LayerNorm(ch)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.ln(x.transpose(1, 2)).transpose(1, 2)


def _make_norm(ch: int, norm_type: str) -> nn.Module:
    if norm_type == "group":
        return nn.GroupNorm(8, ch)
    return _FrameLayerNorm(ch)


class _CausalDilatedBlock(nn.Module):
    """Dilated 1D conv residual block with exact (pad_left, pad_right) and per-frame LayerNorm."""

    def __init__(
        self,
        ch: int,
        kernel_size: int = 3,
        dilation: int = 1,
        pad_right: int = 0,
        norm_type: str = "layer",
        dropout: float = 0.2,
    ):
        super().__init__()
        total_pad = (kernel_size - 1) * dilation
        self.pad_right = int(min(max(0, pad_right), total_pad))
        self.pad_left = int(total_pad - self.pad_right)
        self.pad = self.pad_left  # backwards-compat attribute
        self.conv = nn.Conv1d(ch, ch, kernel_size, dilation=dilation, bias=False)
        self.norm = _make_norm(ch, norm_type)
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: [B, C, T]
        y = F.pad(x, (self.pad_left, self.pad_right))
        y = self.drop(F.gelu(self.norm(self.conv(y))))
        return x + y


class StreamingTypingCTC(nn.Module):
    """Multi-scale 1D-CNN stem (with optional small lookahead) + Causal GRU -> CTC logits."""

    def __init__(
        self,
        in_dim: int = FEATURE_DIM,
        num_classes: int = NUM_TYPING_CLASSES,
        cnn_ch: int = 64,
        gru_hidden: int = 96,
        gru_layers: int = 2,
        dropout: float = 0.28,
        lookahead: int = 6,
        norm_type: str = "layer",
    ):
        super().__init__()
        self.in_dim = int(in_dim)
        self.num_classes = int(num_classes)
        self.cnn_ch = int(cnn_ch)
        self.gru_hidden = int(gru_hidden)
        self.gru_layers = int(gru_layers)
        self.lookahead = int(max(0, min(14, lookahead)))
        self.norm_type = str(norm_type)

        # Distribute lookahead across dilations (1, 2, 4) with k=3 (total pad = 2 + 4 + 8 = 14 -> RF = 15 frames)
        # Example: lookahead=6 -> right=(1,2,3), past=8 (160 ms), future=6 (120 ms), RF=15 (300 ms @ 50 Hz)
        r1 = min(1, self.lookahead)
        r2 = min(2, max(0, self.lookahead - r1))
        r3 = min(8, max(0, self.lookahead - r1 - r2))
        self.future_frames = r1 + r2 + r3
        self.past_frames = 14 - self.future_frames
        self.receptive_field = 15

        self.in_proj = nn.Sequential(
            nn.Conv1d(in_dim, cnn_ch, kernel_size=1, bias=False),
            _make_norm(cnn_ch, self.norm_type),
            nn.GELU(),
        )
        self.blocks = nn.ModuleList([
            _CausalDilatedBlock(cnn_ch, kernel_size=3, dilation=1, pad_right=r1, norm_type=self.norm_type, dropout=dropout),
            _CausalDilatedBlock(cnn_ch, kernel_size=3, dilation=2, pad_right=r2, norm_type=self.norm_type, dropout=dropout),
            _CausalDilatedBlock(cnn_ch, kernel_size=3, dilation=4, pad_right=r3, norm_type=self.norm_type, dropout=dropout),
        ])
        self.gru = nn.GRU(
            input_size=cnn_ch,
            hidden_size=gru_hidden,
            num_layers=gru_layers,
            batch_first=False,  # [T, B, C] matches nn.CTCLoss directly
            dropout=dropout if gru_layers > 1 else 0.0,
            bidirectional=False,
        )
        self.head = nn.Sequential(
            nn.LayerNorm(gru_hidden),
            nn.Dropout(dropout * 0.5),
            nn.Linear(gru_hidden, num_classes),
        )
        # Prevent early CTC <blank> collapse on small datasets
        with torch.no_grad():
            self.head[-1].bias.zero_()
            self.head[-1].bias[0] = -1.5

    def forward(
        self,
        x: torch.Tensor,
        h0: Optional[torch.Tensor] = None,
    ) -> Tuple[torch.Tensor, torch.Tensor]:
        """Forward pass.
        Args:
            x: [B, F, T] normalized feature sequence
            h0: optional [L, B, H] GRU hidden state
        Returns:
            log_probs: [T, B, num_classes] (ready for nn.CTCLoss)
            hn: [L, B, H] final GRU hidden state
        """
        y = self.in_proj(x)
        for blk in self.blocks:
            y = blk(y)
        # [B, C, T] -> [T, B, C]
        y_seq = y.permute(2, 0, 1).contiguous()
        out, hn = self.gru(y_seq, h0)
        logits = self.head(out)
        log_probs = F.log_softmax(logits, dim=-1)
        return log_probs, hn

    @torch.no_grad()
    def step_streaming(
        self,
        feat_ring_ft: torch.Tensor,
        h: Optional[torch.Tensor],
    ) -> Tuple[np.ndarray, torch.Tensor]:
        """Run 1 exact streaming step using the last `receptive_field` frames [1, F, RF] + GRU state h.
        Evaluates frame at index `past_frames` (i.e. `future_frames` behind newest input -> exact RF!).
        """
        y = self.in_proj(feat_ring_ft)
        for blk in self.blocks:
            y = blk(y)
        idx = self.past_frames
        y_cur = y[:, :, idx:idx + 1].permute(2, 0, 1).contiguous()
        out, hn = self.gru(y_cur, h)
        logits = self.head(out[0, 0])
        probs = F.softmax(logits, dim=-1).cpu().numpy().astype(np.float32)
        return probs, hn


def quantize_weights_int8_copy(model: StreamingTypingCTC) -> StreamingTypingCTC:
    """Return a copy of `model` with all weight tensors fake-quantized to symmetric int8 (per-channel on dim 0).
    Accurately simulates CMSIS-NN int8 deployment on Cortex-M4F (nRF52832).
    """
    q = StreamingTypingCTC(
        in_dim=model.in_dim,
        num_classes=model.num_classes,
        cnn_ch=model.cnn_ch,
        gru_hidden=model.gru_hidden,
        gru_layers=model.gru_layers,
        dropout=0.0,
        lookahead=model.lookahead,
        norm_type=model.norm_type,
    )
    sd = {}
    with torch.no_grad():
        for k, v in model.state_dict().items():
            t = v.detach().cpu().float().clone()
            if "weight" in k and t.ndim >= 2:
                flat = t.reshape(t.shape[0], -1)
                scale = flat.abs().amax(dim=1, keepdim=True).clamp(min=1e-7) / 127.0
                q_flat = torch.round(flat / scale).clamp(-127, 127) * scale
                t = q_flat.reshape(t.shape)
            sd[k] = t
    q.load_state_dict(sd)
    q.eval()
    return q


def save_typing_checkpoint(
    model_dir: Path,
    model: StreamingTypingCTC,
    mean: np.ndarray,
    std: np.ndarray,
    meta: dict,
) -> Path:
    model_dir.mkdir(parents=True, exist_ok=True)
    ckpt = {
        "arch": "typing_ctc",
        "in_dim": model.in_dim,
        "num_classes": model.num_classes,
        "cnn_ch": model.cnn_ch,
        "gru_hidden": model.gru_hidden,
        "gru_layers": model.gru_layers,
        "lookahead": model.lookahead,
        "norm_type": model.norm_type,
        "state_dict": {k: v.detach().cpu() for k, v in model.state_dict().items()},
        "feat_mean": np.asarray(mean, dtype=np.float32),
        "feat_std": np.asarray(std, dtype=np.float32),
        "meta": meta,
    }
    p = model_dir / "model.pt"
    torch.save(ckpt, p)
    (model_dir / "meta.json").write_text(json.dumps(meta, indent=2))
    return p


def load_typing_checkpoint(
    model_dir: Path,
    device: str = "cpu",
) -> Tuple[StreamingTypingCTC, np.ndarray, np.ndarray, dict]:
    p = model_dir / "model.pt" if model_dir.is_dir() else model_dir
    ckpt = torch.load(p, map_location=device, weights_only=False)
    model = StreamingTypingCTC(
        in_dim=int(ckpt["in_dim"]),
        num_classes=int(ckpt["num_classes"]),
        cnn_ch=int(ckpt.get("cnn_ch", 96)),
        gru_hidden=int(ckpt.get("gru_hidden", 128)),
        gru_layers=int(ckpt.get("gru_layers", 2)),
        lookahead=int(ckpt.get("lookahead", 0)),
        norm_type=str(ckpt.get("norm_type", "group")),
    )
    model.load_state_dict(ckpt["state_dict"])
    model.to(device)
    model.eval()
    mean = np.asarray(ckpt["feat_mean"], dtype=np.float32)
    std = np.asarray(ckpt["feat_std"], dtype=np.float32)
    meta = ckpt.get("meta", {})
    return model, mean, std, meta
