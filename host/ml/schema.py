"""Canonical gesture schema, keybinds (right-wrist band -> left-hand keys), and dataset format.

Shared contract between the ML backend (host/ml/) and the web UI (host/neurband_live.py / HTML).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
SESSIONS_DIR = DATA_DIR / "sessions"
MODELS_DIR = DATA_DIR / "models"

# Streaming feature frame geometry
DEFAULT_EMG_FS = 2000.0
DEFAULT_IMU_FS = 208.0
WIN_S = 0.050          # 50 ms feature window (100 EMG samples @ 2 kSPS)
HOP_S = 0.020          # 20 ms hop (50 Hz classifier & FSM tick)
EMG_FEAT_PER_CH = 5    # log1p(RMS), log1p(MAV), log1p(WL), ZC_rate, SSC_rate
IMU_FEAT_DIM = 16      # impact peak/rms, mean accel(3), std accel(3), mean gyro(3), peak abs gyro(3), gyro mag, jerk
FEATURE_DIM = 8 * EMG_FEAT_PER_CH + IMU_FEAT_DIM  # 56 features per 20 ms frame
TCN_SEQ_LEN = 20       # 20 frames = 400 ms causal context


@dataclass(frozen=True)
class GestureClass:
    id: int
    name: str
    label: str
    kind: str           # "null" | "timeframe" | "held"
    default_key: str    # KeyboardEvent.code on left hand (band worn on right wrist)
    key_hint: str       # Short display badge
    color: str          # Hex color for timeline & HUD
    target_reps: int    # Suggested reps per donning/dataset
    description: str    # Clear prompt shown during capture


# Atomic classes predicted at 50 Hz by the classifier.
# Compound drawing actions (double-tap tool/color/undo, 2x index tap + press & table-slide brush size,
# wrist-roll zoom, table-slide pan/hover/draw) are driven deterministically by GestureFSM + TableSlideTracker
# on top of these atomic probabilities.
CLASSES: List[GestureClass] = [
    GestureClass(
        id=0, name="rest", label="Rest / Null", kind="null",
        default_key="", key_hint="—", color="#64748b", target_reps=0,
        description="Relaxed hand on table, typing, reaching, everyday background motion (unlabeled default).",
    ),
    GestureClass(
        id=1, name="index_tap", label="Index Tap", kind="timeframe",
        default_key="KeyQ", key_hint="Q", color="#38bdf8", target_reps=35,
        description="Tap index finger sharply on the table (2x tap + lift cycles Tool; 2x tap + hold press enters Brush Size).",
    ),
    GestureClass(
        id=2, name="thumb_tap", label="Thumb Tap", kind="timeframe",
        default_key="KeyW", key_hint="W", color="#fbbf24", target_reps=35,
        description="Tap thumb sharply on the table (single or double tap; 2x tap cycles Color).",
    ),
    GestureClass(
        id=3, name="two_finger_tap", label="2-Finger Tap (Undo)", kind="timeframe",
        default_key="KeyE", key_hint="E", color="#f87171", target_reps=35,
        description="Tap index + middle fingers together on the table (2x tap triggers Undo).",
    ),
    GestureClass(
        id=4, name="index_press", label="Index Press (Size)", kind="held",
        default_key="KeyA", key_hint="A", color="#a78bfa", target_reps=25,
        description="Press index fingertip onto the table and slide forward/back (after 2x index tap, adjusts Brush Size until released).",
    ),
    GestureClass(
        id=5, name="three_pinch", label="3-Pinch (Zoom)", kind="held",
        default_key="KeyS", key_hint="S", color="#2dd4bf", target_reps=25,
        description="Pinch tips of index + middle fingers against thumb (rotate wrist to Zoom in/out).",
    ),
    GestureClass(
        id=6, name="all_press", label="All Press (Pan)", kind="held",
        default_key="KeyD", key_hint="D", color="#fb923c", target_reps=25,
        description="Press all fingers firmly onto the table and slide hand around to Pan canvas.",
    ),
    GestureClass(
        id=7, name="pen_hover", label="Pen Hover", kind="held",
        default_key="KeyF", key_hint="F", color="#34d399", target_reps=30,
        description="Pinch middle of straight index with thumb (off table) and slide hand to move cursor.",
    ),
    GestureClass(
        id=8, name="pen_draw", label="Pen Draw", kind="held",
        default_key="KeyG", key_hint="G", color="#e879f9", target_reps=30,
        description="Keep thumb-index pinch + press index tip onto table and slide to Draw.",
    ),
]

CLASS_NAMES: List[str] = [c.name for c in CLASSES]
CLASS_INDEX: Dict[str, int] = {c.name: c.id for c in CLASSES}
CLASS_BY_NAME: Dict[str, GestureClass] = {c.name: c for c in CLASSES}

GESTURE_SPEC: List[dict] = [
    {
        "id": c.id,
        "name": c.name,
        "label": c.label,
        "kind": c.kind,
        "default_key": c.default_key,
        "key_hint": c.key_hint,
        "color": c.color,
        "target_reps": c.target_reps,
        "description": c.description,
    }
    for c in CLASSES
]


def ensure_data_dirs() -> None:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
