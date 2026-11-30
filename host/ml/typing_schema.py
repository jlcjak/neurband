"""Vocabulary, paths, and prompt bank for neurband EMG+IMU handwriting / typing (CTC)."""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List

from .schema import DATA_DIR

TYPING_SESSIONS_DIR = DATA_DIR / "typing_sessions"
TYPING_MODELS_DIR = DATA_DIR / "typing_models"

# 37-class CTC alphabet: index 0 is ALWAYS <blank> for PyTorch nn.CTCLoss
BLANK_IDX = 0
TYPING_TOKENS: List[str] = (
    ["<blank>"]
    + [chr(ord("a") + i) for i in range(26)]
    + [" ", "\b", ".", ",", "!"]
    + ["←", "→", "↑", "↓"]
    + ["\n"]
)
NUM_TYPING_CLASSES = len(TYPING_TOKENS)  # 37
TOKEN_TO_IDX: Dict[str, int] = {t: i for i, t in enumerate(TYPING_TOKENS)}

# Friendly display labels & hints for the capture prompt screen
TOKEN_META: List[dict] = [
    {"token": chr(ord("a") + i), "label": chr(ord("a") + i), "name": chr(ord("A") + i), "hint": "scribble lowercase"}
    for i in range(26)
] + [
    {"token": " ", "label": "SPACE", "name": "SPACE", "hint": "quick right swipe / dash"},
    {"token": "\b", "label": "BKSP", "name": "BACKSPACE", "hint": "quick left flick"},
    {"token": ".", "label": ".", "name": "PERIOD", "hint": "short tap / dot"},
    {"token": ",", "label": ",", "name": "COMMA", "hint": "short down-left hook"},
    {"token": "!", "label": "!", "name": "EXCLAMATION", "hint": "down stroke + dot"},
    {"token": "←", "label": "← SCROLL LEFT", "name": "SCROLL LEFT", "hint": "thumb on index side: slide left"},
    {"token": "→", "label": "→ SCROLL RIGHT", "name": "SCROLL RIGHT", "hint": "thumb on index side: slide right"},
    {"token": "↑", "label": "↑ SCROLL UP", "name": "SCROLL UP", "hint": "thumb on index side: slide up"},
    {"token": "↓", "label": "↓ SCROLL DOWN", "name": "SCROLL DOWN", "hint": "thumb on index side: slide down"},
    {"token": "\n", "label": "Double tap - Enter", "name": "Double tap - Enter", "hint": "quick double tap"},
]
CAPTURE_TOKENS: List[str] = [m["token"] for m in TOKEN_META]  # 36 non-blank tokens

# Short English words & pangram phrases for Continuous Word Capture (covers all 26 letters + punctuation)
WORD_PROMPTS: List[str] = [
    "the", "and", "for", "you", "with", "that", "this", "from", "have", "hello",
    "quick", "brown", "fox", "jumps", "over", "lazy", "dog", "jazz", "vexed", "glyph",
    "pack", "my", "box", "five", "dozen", "liquor", "jugs", "sphinx", "quartz", "vow",
    "typing", "wrist", "band", "signal", "neural", "model", "train", "clean", "fast", "good",
    "work", "time", "just", "know", "take", "make", "like", "back", "next", "done",
    "hi, there!", "yes, ok.", "good job!", "try again.", "nice work!", "all set.",
]


def ensure_typing_dirs() -> None:
    TYPING_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    TYPING_MODELS_DIR.mkdir(parents=True, exist_ok=True)


def text_to_ids(text: str) -> List[int]:
    """Convert target text (e.g. 'hello', ' ', '\\b', 'hi, ok.') into CTC class IDs (1..30)."""
    out: List[int] = []
    for ch in str(text).lower():
        if ch in TOKEN_TO_IDX and TOKEN_TO_IDX[ch] != BLANK_IDX:
            out.append(TOKEN_TO_IDX[ch])
    return out


def ids_to_text(ids: List[int]) -> str:
    """Convert CTC class IDs (already collapsed / non-blank) into raw token string."""
    return "".join(TYPING_TOKENS[i] for i in ids if 0 < i < NUM_TYPING_CLASSES)


def token_display(tok: str) -> str:
    if tok == " ":
        return "SPACE"
    if tok == "\b":
        return "⌫ BKSP"
    if tok == "\n":
        return "Double tap - Enter"
    if tok == "←":
        return "← SCROLL LEFT"
    if tok == "→":
        return "→ SCROLL RIGHT"
    if tok == "↑":
        return "↑ SCROLL UP"
    if tok == "↓":
        return "↓ SCROLL DOWN"
    if tok == "<blank>":
        return "·"
    return tok
