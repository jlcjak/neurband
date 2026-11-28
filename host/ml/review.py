"""Sandbox Review Recording & GPU Whisper Transcription + Signal/FSM Alignment.

Each review session lives in data/reviews/<review_id>/ and contains:
  - stream.npz           : raw 2 kSPS 8-ch EMG + 208 Hz 6-axis IMU (exact hardware sample indices)
  - fsm_trace.jsonl      : 50 Hz classifier probs, FSM mode/events, IMU deltas, contact summary (with t_s & sample_index)
  - board_state.json     : drawboard tool/color/size/zoom/force/stroke timeline & browser clock offsets
  - board_av.webm        : synchronized drawboard canvas video (with burned-in t_s HUD) + microphone audio
  - mic.wav              : 16 kHz mono WAV extracted from board_av.webm
  - transcript.json      : Whisper large-v3-turbo GPU transcript with segment & word timestamps
  - transcript.txt       : human-readable timestamped transcript
  - aligned_summary.md   : every spoken segment aligned side-by-side with FSM modes, events, top classes & IMU stats
  - meta.json            : model, tracker/FSM config, BLE status, recording metadata
"""
from __future__ import annotations

import datetime
import json
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np

from .schema import CLASS_NAMES, DATA_DIR

REVIEWS_DIR = DATA_DIR / "reviews"

_WHISPER_LOCK = threading.Lock()
_WHISPER_MODEL = None
_WHISPER_MODEL_NAME = None


def ensure_reviews_dir() -> None:
    REVIEWS_DIR.mkdir(parents=True, exist_ok=True)


def create_review_dir(tag: str = "review") -> tuple[str, Path]:
    ensure_reviews_dir()
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (tag or "review").strip())[:24] or "review"
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    rid = f"{ts}_{safe}"
    rdir = REVIEWS_DIR / rid
    rdir.mkdir(parents=True, exist_ok=True)
    return rid, rdir


def list_reviews() -> List[dict]:
    if not REVIEWS_DIR.exists():
        return []
    out: List[dict] = []
    for d in sorted(REVIEWS_DIR.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        meta_p = d / "meta.json"
        meta = {}
        if meta_p.exists():
            try:
                meta = json.loads(meta_p.read_text())
            except Exception:
                pass
        tr_p = d / "transcript.json"
        tr_segs = None
        if tr_p.exists():
            try:
                tr_segs = len(json.loads(tr_p.read_text()).get("segments", []))
            except Exception:
                pass
        out.append({
            "review_id": d.name,
            "created": meta.get("started"),
            "duration_s": meta.get("duration_s"),
            "model_id": meta.get("model_id"),
            "has_stream": (d / "stream.npz").exists(),
            "has_trace": (d / "fsm_trace.jsonl").exists(),
            "has_media": (d / "board_av.webm").exists() or (d / "mic.wav").exists(),
            "has_transcript": tr_p.exists(),
            "transcript_segments": tr_segs,
            "has_summary": (d / "aligned_summary.md").exists(),
        })
    return out[:30]


def _get_whisper_model(model_name: str = "turbo"):
    global _WHISPER_MODEL, _WHISPER_MODEL_NAME
    import torch
    import whisper

    device = "cuda" if torch.cuda.is_available() else "cpu"
    if _WHISPER_MODEL is None or _WHISPER_MODEL_NAME != model_name:
        _WHISPER_MODEL = whisper.load_model(model_name, device=device)
        _WHISPER_MODEL_NAME = model_name
    return _WHISPER_MODEL, device


def _extract_wav_16k(src: Path, dst: Path) -> None:
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(src),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(dst),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not dst.exists() or dst.stat().st_size < 100:
        raise RuntimeError(f"ffmpeg audio extract failed: {res.stderr.strip() or 'empty output'}")


def _fmt_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    s = sec - m * 60
    return f"{m:02d}:{s:04.1f}"


def build_aligned_summary(rdir: Path) -> Path:
    """Fuse timestamped transcript + 50 Hz FSM trace + drawboard events into aligned_summary.md."""
    meta = json.loads((rdir / "meta.json").read_text()) if (rdir / "meta.json").exists() else {}
    tr = json.loads((rdir / "transcript.json").read_text()) if (rdir / "transcript.json").exists() else {}
    board = json.loads((rdir / "board_state.json").read_text()) if (rdir / "board_state.json").exists() else {}

    frames: List[dict] = []
    trace_p = rdir / "fsm_trace.jsonl"
    if trace_p.exists():
        for line in trace_p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                frames.append(json.loads(line))
            except Exception:
                pass

    # Compute browser-to-server clock offset if recorded
    # t_media_offset_s = (browser_media_start_epoch_ms - server_start_epoch_ms) / 1000.0
    offset_s = float(board.get("media_offset_s", 0.0) or 0.0)
    board_evts = board.get("events", []) or []

    lines: List[str] = [
        f"# Sandbox Review: `{rdir.name}`",
        "",
        f"- **Model:** `{meta.get('model_id') or 'none'}`",
        f"- **Duration:** `{meta.get('duration_s', 0):.1f} s` | **EMG samples:** `{meta.get('emg_samples', 0):,}` | **FSM frames:** `{len(frames):,}`",
        f"- **Media offset (browser - server):** `{offset_s:+.3f} s`",
        f"- **Tracker config:** `{json.dumps(meta.get('tracker_config', {}))}`",
        f"- **FSM config:** `{json.dumps(meta.get('fsm_config', {}))}`",
        "",
    ]

    # Global mode & event breakdown
    if frames:
        mode_counts = Counter(f.get("mode", "idle") for f in frames)
        total_f = max(1, len(frames))
        mode_str = ", ".join(f"`{m}` {100 * c / total_f:.1f}% ({c * 0.02:.1f}s)" for m, c in mode_counts.most_common())
        ev_counts = Counter(ev for f in frames for ev in (f.get("events") or []))
        ev_str = ", ".join(f"`{e}` ×{c}" for e, c in ev_counts.most_common()) or "none"
        lines.append(f"- **Overall FSM modes:** {mode_str}")
        lines.append(f"- **Overall FSM events:** {ev_str}")
        lines.append("")

    lines.append("## Timestamped Commentary vs. Live Band / FSM Behavior")
    lines.append("")

    segs = tr.get("segments", [])
    if not segs:
        lines.append("_No speech segments detected in transcript._")
    else:
        for seg in segs:
            t0_med = float(seg.get("start", 0.0))
            t1_med = float(seg.get("end", t0_med))
            # Convert audio timestamp -> server recording t_s
            t0 = t0_med + offset_s
            t1 = t1_med + offset_s
            # Include 1.0 s lookback because users often comment right after noticing a glitch
            w0 = max(0.0, t0 - 1.0)
            w1 = t1 + 0.3

            text = (seg.get("text") or "").strip()
            lines.append(f"### `[{_fmt_ts(t0_med)} – {_fmt_ts(t1_med)}]` (band `t={t0:.1f}..{t1:.1f}s`)")
            lines.append(f"> {text}")
            lines.append("")

            win_f = [f for f in frames if w0 <= float(f.get("t_s", -1.0)) <= w1]
            if win_f:
                # Mode run-length timeline
                runs: List[str] = []
                cur_m, cur_n = win_f[0].get("mode", "idle"), 0
                for f in win_f:
                    m = f.get("mode", "idle")
                    if m == cur_m:
                        cur_n += 1
                    else:
                        runs.append(f"{cur_m} ({cur_n * 0.02:.2f}s)")
                        cur_m, cur_n = m, 1
                runs.append(f"{cur_m} ({cur_n * 0.02:.2f}s)")

                # Mean probabilities & top classes
                probs_mat = np.array([f["probs"] for f in win_f if f.get("probs")], dtype=np.float32)
                top_str = "—"
                if len(probs_mat):
                    mp = probs_mat.mean(axis=0)
                    order = np.argsort(mp)[::-1][:3]
                    top_str = ", ".join(
                        f"`{CLASS_NAMES[i]}` {mp[i] * 100:.0f}%"
                        for i in order if i < len(CLASS_NAMES) and mp[i] >= 0.04
                    )

                # Events in window
                evts = [
                    f"`{ev}`@{float(f.get('t_s', 0)):.1f}s"
                    for f in win_f for ev in (f.get("events") or [])
                ]

                # Kinematics summary
                max_vel = max((float(f.get("vel_mps", 0.0)) for f in win_f), default=0.0)
                max_roll = max((abs(float((f.get("raw_imu_delta") or {}).get("roll_deg", 0.0))) * 50.0 for f in win_f), default=0.0)
                max_imp = max((float((f.get("raw_imu_delta") or {}).get("impact_g", 0.0)) for f in win_f), default=0.0)
                s_idx0 = win_f[0].get("sample_index")
                s_idx1 = win_f[-1].get("sample_index")

                lines.append(f"- **FSM timeline (`t-1s..t`):** {' → '.join(runs[:12])}" + (" …" if len(runs) > 12 else ""))
                lines.append(f"- **Mean probs:** {top_str} | **Events:** {', '.join(evts) if evts else 'none'}")
                lines.append(f"- **IMU peak:** vel `{max_vel * 100:.1f} cm/s`, roll `{max_roll:.0f} °/s`, impact `{max_imp:.2f} g` | **Samples:** `{s_idx0}..{s_idx1}`")
            else:
                lines.append("- _No FSM frames in this window (inference off or before stream)._")

            win_b = [e for e in board_evts if w0 <= float(e.get("t_s", -1.0)) <= w1]
            if win_b:
                b_txt = ", ".join(f"{e.get('kind')}({e.get('detail', '')})@{float(e.get('t_s', 0)):.1f}s" for e in win_b[:8])
                lines.append(f"- **Board actions:** {b_txt}")
            lines.append("")

    out_p = rdir / "aligned_summary.md"
    out_p.write_text("\n".join(lines), encoding="utf-8")
    return out_p


def transcribe_review_dir(
    rdir: Path,
    model_name: str = "turbo",
    language: str = "en",
    on_progress: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Extract 16 kHz mono WAV and transcribe with Whisper large-v3-turbo on GPU + word timestamps."""
    t_start = time.monotonic()

    def _emit(stage: str, **extra):
        if on_progress:
            on_progress({"review_id": rdir.name, "stage": stage, **extra})

    media_src = None
    for cand in ("board_av.webm", "mic.webm", "mic.ogg", "mic.wav"):
        p = rdir / cand
        if p.exists() and p.stat().st_size > 100:
            media_src = p
            break
    if media_src is None:
        raise FileNotFoundError(f"No audio/video file found in {rdir}")

    wav_path = rdir / "mic.wav"
    if media_src != wav_path:
        _emit("extracting_audio")
        _extract_wav_16k(media_src, wav_path)

    _emit("transcribing", model=model_name)
    with _WHISPER_LOCK:
        model, device = _get_whisper_model(model_name)
        result = model.transcribe(
            str(wav_path),
            language=language or None,
            task="transcribe",
            fp16=(device == "cuda"),
            word_timestamps=True,
            condition_on_previous_text=True,
            verbose=False,
        )

    segments = []
    txt_lines = []
    for seg in result.get("segments", []):
        s0 = round(float(seg.get("start", 0.0)), 3)
        s1 = round(float(seg.get("end", s0)), 3)
        txt = (seg.get("text") or "").strip()
        words = []
        for w in seg.get("words") or []:
            words.append({
                "start": round(float(w.get("start", s0)), 3),
                "end": round(float(w.get("end", s1)), 3),
                "word": str(w.get("word", "")),
                "prob": round(float(w.get("probability", 1.0)), 3),
            })
        segments.append({"id": int(seg.get("id", len(segments))), "start": s0, "end": s1, "text": txt, "words": words})
        txt_lines.append(f"[{_fmt_ts(s0)} - {_fmt_ts(s1)}] {txt}")

    tr_doc = {
        "review_id": rdir.name,
        "model": f"whisper-{model_name}",
        "device": device,
        "language": result.get("language", language),
        "transcribe_seconds": round(time.monotonic() - t_start, 2),
        "text": (result.get("text") or "").strip(),
        "segments": segments,
    }
    (rdir / "transcript.json").write_text(json.dumps(tr_doc, indent=2), encoding="utf-8")
    (rdir / "transcript.txt").write_text("\n".join(txt_lines) + ("\n" if txt_lines else ""), encoding="utf-8")

    _emit("aligning")
    summary_path = build_aligned_summary(rdir)

    out = {
        "review_id": rdir.name,
        "segments": len(segments),
        "transcribe_seconds": tr_doc["transcribe_seconds"],
        "device": device,
        "summary_path": str(summary_path),
        "text_preview": tr_doc["text"][:200],
    }
    _emit("done", **out)
    return out
