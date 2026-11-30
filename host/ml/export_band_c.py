#!/usr/bin/env python3
"""Export a trained Band StreamingTypingCTC checkpoint to a compact int8 C header for nRF52832.

Per-output-channel symmetric int8 quantization (matches quantize_weights_int8_copy() 1-to-1).
Also exports exact 50 Hz EMG+IMU normalization stats and 2 kSPS bandpass/notch SOS filter coefficients.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import torch
from scipy import signal

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from ml.typing_model import load_typing_checkpoint
from ml.typing_schema import TYPING_TOKENS


def _fmt_i8(arr: np.ndarray, cols: int = 24) -> str:
    flat = arr.reshape(-1).astype(np.int8)
    lines = []
    for i in range(0, len(flat), cols):
        lines.append("    " + ", ".join(str(int(x)) for x in flat[i:i + cols]) + ",")
    return "\n".join(lines)


def _fstr(x: float) -> str:
    s = f"{float(x):.6g}"
    if "." not in s and "e" not in s and "E" not in s:
        s += ".0"
    return s + "f"


def _fmt_f32(arr: np.ndarray, cols: int = 8) -> str:
    flat = arr.reshape(-1).astype(np.float32)
    lines = []
    for i in range(0, len(flat), cols):
        lines.append("    " + ", ".join(_fstr(x) for x in flat[i:i + cols]) + ",")
    return "\n".join(lines)


def _quant_per_row(t: torch.Tensor):
    w = t.detach().cpu().float().numpy()
    orig_shape = w.shape
    flat = w.reshape(orig_shape[0], -1)
    scale = np.maximum(np.max(np.abs(flat), axis=1), 1e-7) / 127.0
    q = np.clip(np.round(flat / scale[:, None]), -127, 127).astype(np.int8).reshape(orig_shape)
    return q, scale.astype(np.float32)


def export_model(model_dir: Path, out_h: Path, mains_hz: float = 50.0) -> None:
    model, mean, std, meta = load_typing_checkpoint(model_dir, device="cpu")
    sd = model.state_dict()
    inv_std = (1.0 / np.maximum(std, 1e-3)).astype(np.float32)

    # Compact 2 kSPS filters matching features.py on top of dsp.c's 20 Hz HP + 2x decimator:
    # 2nd-order 20-450 Hz bandpass (2 SOS) + 50 Hz mains notch (1 SOS) = 3 SOS (2x faster on nRF52832!)
    nyq = 1000.0
    sos_bp = signal.butter(2, [20.0 / nyq, 450.0 / nyq], btype="bandpass", output="sos")
    b1, a1 = signal.iirnotch(mains_hz / nyq, 30.0)
    sos_all = np.vstack([sos_bp, signal.tf2sos(b1, a1)]).astype(np.float32)  # [3, 6]

    out: list[str] = []
    out.append(f"/* Auto-generated from {model_dir.name} — DO NOT EDIT BY HAND. */")
    out.append("#pragma once")
    out.append("#include <stdint.h>")
    out.append("")
    out.append(f"#define NN_IN_DIM       {model.in_dim}")
    out.append(f"#define NN_CNN_CH       {model.cnn_ch}")
    out.append(f"#define NN_GRU_H        {model.gru_hidden}")
    out.append(f"#define NN_NUM_CLASSES  {model.num_classes}")
    out.append(f"#define NN_LOOKAHEAD    {model.lookahead}")
    out.append(f"#define NN_PAST_FRAMES  {model.past_frames}")
    out.append(f"#define NN_FUTURE_FR    {model.future_frames}")
    out.append(f"#define NN_RF           {model.receptive_field}")
    out.append(f"#define NN_SOS_N        {len(sos_all)}")
    out.append("")

    # Feature normalization & SOS filter coefficients
    out.append(f"static const float nn_sos[{len(sos_all)}][6] = {{")
    for row in sos_all:
        out.append("    { " + ", ".join(_fstr(v) for v in row) + " },")
    out.append("};")
    out.append(f"static const float nn_feat_mean[{model.in_dim}] = {{\n{_fmt_f32(mean)}\n}};")
    out.append(f"static const float nn_feat_inv_std[{model.in_dim}] = {{\n{_fmt_f32(inv_std)}\n}};")
    out.append("")

    total_bytes = 0

    def emit_q(cname: str, key: str):
        nonlocal total_bytes
        q, sc = _quant_per_row(sd[key])
        total_bytes += q.size + sc.size * 4
        out.append(f"static const int8_t {cname}_w[{q.size}] = {{\n{_fmt_i8(q)}\n}};")
        out.append(f"static const float {cname}_s[{sc.size}] = {{\n{_fmt_f32(sc)}\n}};")

    def emit_f(cname: str, key: str):
        nonlocal total_bytes
        arr = sd[key].detach().cpu().float().numpy()
        total_bytes += arr.size * 4
        out.append(f"static const float {cname}[{arr.size}] = {{\n{_fmt_f32(arr)}\n}};")

    # 1. in_proj: Conv1d(in_dim -> cnn_ch, k=1) + FrameLayerNorm(cnn_ch)
    emit_q("nn_in_conv", "in_proj.0.weight")
    emit_f("nn_in_ln_w", "in_proj.1.ln.weight")
    emit_f("nn_in_ln_b", "in_proj.1.ln.bias")

    # 2. 3 dilated conv blocks (d=1, 2, 4; k=3)
    for bi in range(3):
        emit_q(f"nn_b{bi}_conv", f"blocks.{bi}.conv.weight")
        emit_f(f"nn_b{bi}_ln_w", f"blocks.{bi}.norm.ln.weight")
        emit_f(f"nn_b{bi}_ln_b", f"blocks.{bi}.norm.ln.bias")

    # 3. 1-layer GRU (in=cnn_ch, hidden=gru_hidden)
    emit_q("nn_gru_ih", "gru.weight_ih_l0")
    emit_q("nn_gru_hh", "gru.weight_hh_l0")
    emit_f("nn_gru_bih", "gru.bias_ih_l0")
    emit_f("nn_gru_bhh", "gru.bias_hh_l0")

    # 4. Head: LayerNorm(gru_hidden) + Linear(gru_hidden -> num_classes)
    emit_f("nn_head_ln_w", "head.0.weight")
    emit_f("nn_head_ln_b", "head.0.bias")
    emit_q("nn_head_fc", "head.2.weight")
    emit_f("nn_head_fc_b", "head.2.bias")

    # 5. Compact English Unigram + Sparse Bigram LM (~500 B Flash, matches TinyCharLM @ lm_weight=0.20)
    from ml.typing_runtime import TinyCharLM
    lm = TinyCharLM()
    uni_q = np.clip(np.round(lm.uni[:model.num_classes] * 25.0), -127, 127).astype(np.int8)
    bi_rows = []
    for p in range(1, min(model.num_classes, lm.bi.shape[0])):
        for n in range(1, min(model.num_classes, lm.bi.shape[1])):
            w = float(lm.bi[p, n])
            if w > 0.01:
                bi_rows.append((p, n, int(min(255, round(w * 25.0)))))
    total_bytes += uni_q.size + len(bi_rows) * 3
    out.append(f"#define NN_LM_SCALE     0.04f")
    out.append(f"#define NN_LM_WEIGHT    0.20f")
    out.append(f"#define NN_LM_BI_N      {len(bi_rows)}")
    out.append(f"static const int8_t nn_lm_uni[{model.num_classes}] = {{\n{_fmt_i8(uni_q)}\n}};")
    bi_lines = ["    " + ", ".join(f"{{{p},{n},{q}}}" for (p, n, q) in bi_rows[i:i + 8]) + "," for i in range(0, len(bi_rows), 8)]
    out.append(f"static const uint8_t nn_lm_bi[{len(bi_rows)}][3] = {{\n" + "\n".join(bi_lines) + "\n};")

    out_h.parent.mkdir(parents=True, exist_ok=True)
    out_h.write_text("\n".join(out) + "\n")
    print(f"Exported {model_dir.name} -> {out_h} ({total_bytes / 1024.0:.1f} KB total const Flash)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("model_dir", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("firmware_c/src/typing_weights.h"))
    args = ap.parse_args()
    export_model(args.model_dir, args.out)
