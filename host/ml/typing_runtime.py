"""Live streaming CTC typing runtime, session store, and lightweight English character LM."""
from __future__ import annotations

import datetime
import re
import json
import math
import shutil
import threading
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import torch

from .features import FeatureExtractor
from .schema import DEFAULT_EMG_FS, FEATURE_DIM
from .typing_model import StreamingTypingCTC, load_typing_checkpoint
from .typing_schema import (
    BLANK_IDX,
    CAPTURE_TOKENS,
    NUM_TYPING_CLASSES,
    TOKEN_META,
    TOKEN_TO_IDX,
    TYPING_MODELS_DIR,
    TYPING_SESSIONS_DIR,
    TYPING_TOKENS,
    WORD_PROMPTS,
    ensure_typing_dirs,
)


# Compact English character bigram table (top natural transitions + letter priors) for zero-download LM boost
_COMMON_BIGRAMS = (
    "th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng se ha as ou io le ve co me de hi ri ro ic ne ea ra ce "
    "li ch ll be ma si om ur ca el ta la ns di fo ho pe ec pr no ct us ac ot il tr ly nc et ut ss so rs un lo wa ge ie wh ee wi em ad "
    "ol rt po we na ul ni ts mo ow pa im mi ai sh ir su id os iv ia am fi ci vi pl ig tu ev ld ry mp fe bl ab gh ty op wo sa ay ex mu "
    "qu ck gh ng sh ch th wh ph wr kn "
)


class TinyCharLM:
    """Lightweight (~5 KB) English character unigram + bigram log-prob scorer."""

    def __init__(self):
        # Unigram frequency weights (normalized)
        freq = {
            "e": 12.7, "t": 9.1, "a": 8.2, "o": 7.5, "i": 7.0, "n": 6.7, "s": 6.3, "h": 6.1, "r": 6.0,
            "d": 4.3, "l": 4.0, "c": 2.8, "u": 2.8, "m": 2.4, "w": 2.4, "f": 2.2, "g": 2.0, "y": 2.0,
            "p": 1.9, "b": 1.5, "v": 1.0, "k": 0.8, "j": 0.15, "x": 0.15, "q": 0.10, "z": 0.08,
            " ": 14.0, "\b": 1.2, ".": 1.2, ",": 1.0, "!": 0.8,
            "←": 1.0, "→": 1.0, "↑": 1.0, "↓": 1.0,
            "\n": 1.2,
        }
        self.uni = np.full(NUM_TYPING_CLASSES, -4.0, dtype=np.float32)
        tot = sum(freq.values())
        for ch, w in freq.items():
            idx = TOKEN_TO_IDX.get(ch)
            if idx:
                self.uni[idx] = math.log(w / tot)

        # Bigram bonus matrix [prev_idx, next_idx]
        self.bi = np.zeros((NUM_TYPING_CLASSES, NUM_TYPING_CLASSES), dtype=np.float32)
        for pair in _COMMON_BIGRAMS.split():
            if len(pair) == 2 and pair[0] in TOKEN_TO_IDX and pair[1] in TOKEN_TO_IDX:
                self.bi[TOKEN_TO_IDX[pair[0]], TOKEN_TO_IDX[pair[1]]] = 0.85
        # Strong 'q' -> 'u' prior, and space after '.' / ',' / '!'
        self.bi[TOKEN_TO_IDX["q"], TOKEN_TO_IDX["u"]] = 2.0
        self.bi[TOKEN_TO_IDX["."], TOKEN_TO_IDX[" "]] = 1.1
        self.bi[TOKEN_TO_IDX["."], TOKEN_TO_IDX["\n"]] = 0.7
        self.bi[TOKEN_TO_IDX[","], TOKEN_TO_IDX[" "]] = 1.1
        self.bi[TOKEN_TO_IDX["!"], TOKEN_TO_IDX[" "]] = 1.1
        self.bi[TOKEN_TO_IDX["!"], TOKEN_TO_IDX["\n"]] = 0.7

    def score_probs(self, probs: np.ndarray, prev_idx: int, weight: float) -> np.ndarray:
        """Return LM-adjusted probabilities over non-blank tokens (blank prob stays untouched)."""
        if weight <= 0.0:
            return probs
        n = len(probs)
        p_idx = prev_idx if 0 <= prev_idx < len(self.bi) else 0
        out = probs.copy()
        nb = np.maximum(out[1:], 1e-7)
        log_p = np.log(nb) + weight * (0.25 * self.uni[1:n] + self.bi[p_idx, 1:n])
        log_p -= np.max(log_p)
        adj = np.exp(log_p)
        adj *= float(np.sum(out[1:])) / max(1e-7, float(np.sum(adj)))
        out[1:] = adj
        return out


@dataclass
class TypingDecoderConfig:
    min_prob: float = 0.45            # minimum character probability to emit
    min_peak_frames: int = 1          # consecutive non-blank frames required (instant mode)
    blank_reset_frames: int = 2       # consecutive <blank> frames to commit peak / arm next char
    lm_weight: float = 0.20           # 0.0 = raw CTC, 0.20 = gentle English bigram LM boost
    peak_commit: bool = True          # True = wait for stroke burst to end & commit peak argmax (prevents a->d misfires)
    push_to_type: bool = False        # False = hands-free continuous CTC; True = only decode while holding key
    idle_reset_s: float = 2.0         # reset GRU hidden state after N seconds of pure <blank>

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TypingDecoderConfig":
        valid = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**valid)


class _TrainCancelled(Exception):
    """Raised from the progress callback to stop a training job."""


class TypingSessionStore:
    """Manages handwriting/typing capture sessions in data/typing_sessions/<session_id>/."""

    def __init__(self, root: Path = TYPING_SESSIONS_DIR):
        self.root = root
        ensure_typing_dirs()

    def next_index(self, kind: str) -> int:
        """1 + the highest N of the existing <kind>_<N>_<timestamp> sessions."""
        n = 0
        if self.root.exists():
            for d in self.root.iterdir():
                parts = d.name.split("_")
                if d.is_dir() and len(parts) >= 2 and parts[0] == kind and parts[1].isdigit():
                    n = max(n, int(parts[1]))
        return n + 1

    def create_session_dir(self, donning_id: str = "donning_1", kind: str = "characters") -> Tuple[str, Path]:
        """New session folder named <kind>_<N>_<YYYYmmdd_HHMMSS>, kind 'characters' or 'words'
        (the donning tag is kept in typing_labels.json)."""
        kind = "words" if kind in ("words", "word") else "characters"
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        sid = f"{kind}_{self.next_index(kind)}_{ts}"
        sdir = self.root / sid
        sdir.mkdir(parents=True, exist_ok=True)
        return sid, sdir

    def save_labels(self, session_id: str, doc: dict) -> dict:
        sdir = self.root / session_id
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "typing_labels.json").write_text(json.dumps(doc, indent=2))
        return doc

    def load_labels(self, session_id: str) -> dict:
        p = self.root / session_id / "typing_labels.json"
        if not p.exists():
            return {"version": 1, "session_id": session_id, "donning_id": session_id,
                    "spans": [], "invalid_spans": []}
        doc = json.loads(p.read_text())
        doc.setdefault("spans", [])
        doc.setdefault("invalid_spans", [])
        return doc

    def list_sessions(self) -> List[dict]:
        out: List[dict] = []
        if not self.root.exists():
            return out
        def _stamp(p: Path) -> str:      # newest first, by the YYYYmmdd_HHMMSS in the name
            m = re.search(r"\d{8}_\d{6}", p.name)
            return m.group(0) if m else p.name
        for d in sorted(self.root.iterdir(), key=_stamp, reverse=True):
            if not d.is_dir() or not (d / "stream.npz").exists():
                continue
            lbl = self.load_labels(d.name)
            char_counts: Dict[str, int] = {t: 0 for t in CAPTURE_TOKENS}
            n_chars = 0
            n_words = 0
            for sp in lbl.get("spans", []):
                if sp.get("discarded"):
                    continue
                txt = str(sp.get("text", ""))
                if sp.get("kind") == "word" or len(txt) > 1:
                    n_words += 1
                elif txt in char_counts:
                    char_counts[txt] += 1
                    n_chars += 1
            out.append({
                "session_id": d.name,
                "donning_id": lbl.get("donning_id", d.name),
                "notes": lbl.get("notes", ""),
                "created": lbl.get("created", ""),
                "duration_s": round(float(lbl.get("duration_s", 0.0)), 1),
                "n_chars": n_chars,
                "n_words": n_words,
                "n_spans": n_chars + n_words,
                "char_counts": char_counts,
                "size_mb": round((d / "stream.npz").stat().st_size / (1024 * 1024), 2),
            })
        return out

    def total_char_counts(self) -> Dict[str, int]:
        tot: Dict[str, int] = {t: 0 for t in CAPTURE_TOKENS}
        for s in self.list_sessions():
            for k, v in s["char_counts"].items():
                tot[k] = tot.get(k, 0) + int(v)
        return tot

    def rename_session(self, old_id: str, new_name: str, donning_id: Optional[str] = None) -> dict:
        """Rename a typing session directory and update typing_labels.json. Preserves _YYYYmmdd_HHMMSS suffix."""
        old_dir = self.root / old_id
        if not old_dir.is_dir():
            raise FileNotFoundError(f"Typing session {old_id!r} not found")
        clean = re.sub(r"[^A-Za-z0-9_-]+", "_", (new_name or "").strip()).strip("_")[:48]
        if not clean:
            raise ValueError("New session name cannot be empty")
        m_old = re.search(r"_(\d{8}_\d{6})$", old_id)
        m_new = re.search(r"_(\d{8}_\d{6})$", clean)
        new_id = clean if (m_new or not m_old) else f"{clean}_{m_old.group(1)}"
        new_dir = self.root / new_id
        if new_id != old_id:
            if new_dir.exists():
                raise FileExistsError(f"Session {new_id!r} already exists")
            old_dir.rename(new_dir)
        lbl = self.load_labels(new_id)
        lbl["session_id"] = new_id
        if donning_id is not None and str(donning_id).strip():
            lbl["donning_id"] = str(donning_id).strip()[:32]
        self.save_labels(new_id, lbl)
        return {"old_id": old_id, "session_id": new_id, "donning_id": lbl.get("donning_id", new_id)}

    def delete_session(self, sid: str) -> bool:
        """Delete a typing session directory permanently."""
        d = (self.root / sid).resolve()
        if d.parent != self.root.resolve() or not d.is_dir():
            return False
        shutil.rmtree(d)
        return True


class TypingRuntime:
    """Streaming 50 Hz CTC typing inference + model management + async RTX 3090 training."""

    def __init__(self, emg_fs: float = DEFAULT_EMG_FS, mains_hz: float = 50.0):
        ensure_typing_dirs()
        self.sessions = TypingSessionStore(TYPING_SESSIONS_DIR)
        self.extractor = FeatureExtractor(emg_fs=emg_fs, mains_hz=mains_hz, signed_imu=True)
        self.lm = TinyCharLM()
        self.cfg = TypingDecoderConfig()
        self.enabled = False
        self.model: Optional[StreamingTypingCTC] = None
        self.model_id: Optional[str] = None
        self.model_meta: Optional[dict] = None
        self._mean = np.zeros(FEATURE_DIM, dtype=np.float32)
        self._std = np.ones(FEATURE_DIM, dtype=np.float32)
        self._device = "cpu"  # 1-frame GRU step is <0.3 ms on CPU with zero CUDA launch overhead
        self._lock = threading.Lock()
        self.train_state: dict = {
            "running": False, "status": "idle", "progress": None, "result": None, "error": None,
        }
        self._train_thread: Optional[threading.Thread] = None
        self._reset_decoder_state()

    def _reset_decoder_state(self) -> None:
        rf = self.model.receptive_field if self.model is not None else 15
        self._feat_ring = np.zeros((rf, FEATURE_DIM), dtype=np.float32)
        self._feat_count = 0
        self._gru_h: Optional[torch.Tensor] = None
        # CTC emission state
        self._cur_tok = BLANK_IDX
        self._cur_run = 0
        self._emitted_tok = BLANK_IDX
        self._blank_run = 0
        self._prev_emitted = TOKEN_TO_IDX[" "]
        self._idle_frames = 0
        # Peak-Commit event accumulator state
        n_cls = self.model.num_classes if self.model is not None else NUM_TYPING_CLASSES
        self._ev_acc = np.zeros(n_cls, dtype=np.float32)
        self._ev_peak = np.zeros(n_cls, dtype=np.float32)
        self._ev_frames = 0
        # Push-to-type gate (when cfg.push_to_type is True)
        self._gate_open = False
        self._gate_probs: List[np.ndarray] = []

    def reset_stream(self, emg_fs: float = DEFAULT_EMG_FS, mains_hz: float = 50.0) -> None:
        with self._lock:
            self.extractor = FeatureExtractor(emg_fs=emg_fs, mains_hz=mains_hz, signed_imu=True)
            self._reset_decoder_state()

    def set_gate(self, down: bool) -> Optional[dict]:
        """For optional Push-to-Type mode: open gate on keydown, emit best char on keyup."""
        with self._lock:
            if down:
                self._gate_open = True
                self._gate_probs = []
                return None
            self._gate_open = False
            if not self._gate_probs:
                return None
            arr = np.stack(self._gate_probs, axis=0)  # [T, 31]
            self._gate_probs = []
            # Pick highest peak non-blank char across the held window
            peak = arr[:, 1:].max(axis=0)
            p_full = np.concatenate([[0.0], peak])
            p_adj = self.lm.score_probs(p_full, self._prev_emitted, self.cfg.lm_weight)
            best_i = int(np.argmax(p_adj[1:])) + 1
            best_p = float(p_adj[best_i])
            if best_p >= self.cfg.min_prob * 0.65:
                self._prev_emitted = best_i
                return {"token": TYPING_TOKENS[best_i], "prob": round(best_p, 3), "source": "push"}
            return None

    def update_config(self, patch: dict) -> dict:
        with self._lock:
            cur = self.cfg.to_dict()
            cur.update(patch)
            self.cfg = TypingDecoderConfig.from_dict(cur)
            return self.cfg.to_dict()

    def list_models(self) -> List[dict]:
        out: List[dict] = []
        if not TYPING_MODELS_DIR.exists():
            return out
        for d in sorted(TYPING_MODELS_DIR.iterdir(), reverse=True):
            if not d.is_dir() or not (d / "model.pt").exists():
                continue
            mp = d / "meta.json"
            meta = json.loads(mp.read_text()) if mp.exists() else {"model_id": d.name}
            meta["model_id"] = d.name
            meta["active"] = (d.name == self.model_id)
            out.append(meta)
        return out

    def load_model(self, model_id: str) -> dict:
        mdir = TYPING_MODELS_DIR / model_id
        if not (mdir / "model.pt").exists():
            raise FileNotFoundError(f"Typing model {model_id!r} not found")
        model, mean, std, meta = load_typing_checkpoint(mdir, device=self._device)
        with self._lock:
            self.model = model
            self.model_id = model_id
            self.model_meta = meta
            self._mean = mean
            self._std = std
            self.extractor.set_band_dsp(meta.get("dsp") == "band_v2")
            self._reset_decoder_state()
        return meta

    def cancel_training(self) -> bool:
        """Ask the running job to stop at the end of its current epoch; nothing is saved."""
        ev = getattr(self, "_train_cancel", None)
        if not self.train_state.get("running") or ev is None:
            return False
        ev.set()
        self.train_state["status"] = "cancelling"
        return True

    def start_training_async(
        self,
        session_ids: List[str],
        epochs: int = 80,
        model_name: Optional[str] = None,
        target: str = "band",
        on_update: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        from .typing_trainer import train_typing_model

        if self.train_state.get("running"):
            raise RuntimeError("A typing training job is already running")
        target = target if target in ("both", "pc", "band") else "band"
        presets = ["pc", "band"] if target == "both" else [target]
        self._train_cancel = threading.Event()
        cancel = self._train_cancel
        self.train_state = {
            "running": True, "status": "starting", "progress": None, "result": None, "error": None,
        }

        def _worker():
            from concurrent.futures import ThreadPoolExecutor
            try:
                n_gpus = torch.cuda.device_count() if torch.cuda.is_available() else 0
                run_parallel = len(presets) == 2 and n_gpus >= 2
                ts_base = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                base_id = model_name or f"typing_ctc_{ts_base}"
                stage_names = [
                    (f"{base_id}_band" if (pr == "band" and len(presets) > 1) else (model_name or (f"typing_band_{ts_base}" if pr == "band" else base_id)))
                    for pr in presets
                ]
                prog_lock = threading.Lock()
                stage_prog: Dict[str, dict] = {}

                def _run_one(idx: int, pr: str, dev: Optional[str]) -> dict:
                    if cancel.is_set():
                        raise _TrainCancelled()
                    def _cb(row: dict):
                        if cancel.is_set():
                            raise _TrainCancelled()
                        row = dict(row)
                        row["preset"] = pr
                        row["stage"] = idx + 1
                        row["stages"] = len(presets)
                        row["parallel"] = run_parallel
                        with prog_lock:
                            stage_prog[pr] = row
                            if run_parallel:
                                avg_ep = int(round(sum(r["epoch"] for r in stage_prog.values()) / len(presets)))
                                p_row = dict(stage_prog.get("pc", row))
                                p_row["epoch"] = avg_ep
                                p_row["parallel"] = True
                                p_row["band_cer"] = stage_prog["band"]["val_cer"] if "band" in stage_prog else None
                                self.train_state["status"] = "training"
                                self.train_state["progress"] = p_row
                            else:
                                self.train_state["status"] = "training"
                                self.train_state["progress"] = row
                            snap = dict(self.train_state)
                        if on_update:
                            on_update(snap)

                    return train_typing_model(
                        session_ids=session_ids,
                        epochs=epochs,
                        model_name=stage_names[idx],
                        preset=pr,
                        device_str=dev,
                        progress_cb=_cb,
                    )

                if run_parallel:
                    with ThreadPoolExecutor(max_workers=2) as gpool:
                        f_pc = gpool.submit(_run_one, 0, "pc", "cuda:0")
                        f_bd = gpool.submit(_run_one, 1, "band", "cuda:1")
                        results = [f_pc.result(), f_bd.result()]
                else:
                    results = [_run_one(i, pr, None) for i, pr in enumerate(presets)]

                primary = results[0]
                if len(results) > 1:
                    primary = dict(primary)
                    primary["band_result"] = results[1]
                self.load_model(results[0]["model_id"])
                self.train_state["running"] = False
                self.train_state["status"] = "done"
                self.train_state["result"] = primary
            except _TrainCancelled:
                self.train_state["running"] = False
                self.train_state["status"] = "cancelled"
                self.train_state["error"] = None
            except Exception as e:
                self.train_state["running"] = False
                self.train_state["status"] = "error"
                self.train_state["error"] = str(e)
            if on_update:
                on_update(dict(self.train_state))

        self._train_thread = threading.Thread(target=_worker, daemon=True)
        self._train_thread.start()
        return dict(self.train_state)

    def push_imu(self, imu_rows: np.ndarray, imu_samples: np.ndarray) -> None:
        with self._lock:
            if self.enabled:
                self.extractor.push_imu(imu_rows, imu_samples)

    def push_emg(self, volts: np.ndarray, start_sample_idx: int) -> List[dict]:
        """Push live EMG packet; returns 50 Hz typing inference frames when enabled."""
        with self._lock:
            if not self.enabled:
                return []
            frames = self.extractor.push_emg(volts, start_sample_idx)
            if not frames or self.model is None:
                return []
            outs: List[dict] = []
            cfg = self.cfg
            for end_idx, feat, rms_uv in frames:
                norm_f = np.clip((feat - self._mean) / self._std, -8.0, 8.0).astype(np.float32)
                self._feat_ring[:-1] = self._feat_ring[1:]
                self._feat_ring[-1] = norm_f
                self._feat_count += 1

                x = torch.from_numpy(self._feat_ring.T[None, :, :])  # [1, 56, RF]
                raw_probs, self._gru_h = self.model.step_streaming(x, self._gru_h)
                probs = self.lm.score_probs(raw_probs, self._prev_emitted, cfg.lm_weight)
                blank_p = float(probs[BLANK_IDX])
                nb_idx = int(np.argmax(probs[1:])) + 1
                nb_p = float(probs[nb_idx])

                emitted: Optional[str] = None
                if cfg.push_to_type:
                    if self._gate_open:
                        self._gate_probs.append(raw_probs)
                elif cfg.peak_commit:
                    # Event-Peak-Commit CTC decoder: accumulate probability mass across the active
                    # stroke burst and commit the winning token once <blank> returns (eliminates
                    # mid-letter prefix misfires like 'a' firing halfway through writing 'd').
                    nb_mass = 1.0 - float(raw_probs[BLANK_IDX])
                    if nb_mass >= cfg.min_prob:
                        self._blank_run = 0
                        self._idle_frames = 0
                        if len(self._ev_acc) != len(raw_probs):
                            self._ev_acc = np.zeros(len(raw_probs), dtype=np.float32)
                            self._ev_peak = np.zeros(len(raw_probs), dtype=np.float32)
                        self._ev_acc += raw_probs
                        np.maximum(self._ev_peak, raw_probs, out=self._ev_peak)
                        self._ev_frames += 1
                    else:
                        self._idle_frames += 1
                        if self._ev_frames > 0:
                            self._blank_run += 1
                            if self._blank_run >= cfg.blank_reset_frames:
                                p_pseudo = self._ev_acc.copy()
                                p_pseudo[0] = 0.0
                                s = float(p_pseudo[1:].sum())
                                if s > 1e-6:
                                    p_pseudo[1:] /= s
                                    p_adj = self.lm.score_probs(p_pseudo, self._prev_emitted, cfg.lm_weight)
                                    best_i = int(np.argmax(p_adj[1:])) + 1
                                    if float(self._ev_peak[best_i]) >= cfg.min_prob * 0.75 or float(self._ev_peak[1:].max()) >= cfg.min_prob:
                                        emitted = TYPING_TOKENS[best_i]
                                        self._prev_emitted = best_i
                                self._ev_acc.fill(0.0)
                                self._ev_peak.fill(0.0)
                                self._ev_frames = 0
                                self._blank_run = 0
                        if self._idle_frames >= int(round(cfg.idle_reset_s * 50.0)):
                            self._gru_h = None
                            self._idle_frames = 0
                else:
                    # Classic instant hands-free CTC emission
                    if nb_p >= cfg.min_prob and nb_p >= blank_p:
                        self._blank_run = 0
                        self._idle_frames = 0
                        if nb_idx == self._cur_tok:
                            self._cur_run += 1
                        else:
                            self._cur_tok = nb_idx
                            self._cur_run = 1
                        if self._cur_run >= cfg.min_peak_frames and nb_idx != self._emitted_tok:
                            emitted = TYPING_TOKENS[nb_idx]
                            self._emitted_tok = nb_idx
                            self._prev_emitted = nb_idx
                    else:
                        self._cur_tok = BLANK_IDX
                        self._cur_run = 0
                        self._blank_run += 1
                        self._idle_frames += 1
                        if self._blank_run >= cfg.blank_reset_frames:
                            self._emitted_tok = BLANK_IDX
                        if self._idle_frames >= int(round(cfg.idle_reset_s * 50.0)):
                            self._gru_h = None
                            self._idle_frames = 0

                # Top-5 non-blank candidates for live UI probability bars
                top5_idx = (np.argsort(probs[1:])[::-1][:5] + 1).tolist()
                top5 = [[TYPING_TOKENS[i], round(float(probs[i]), 3)] for i in top5_idx]
                outs.append({
                    "sample_index": int(end_idx),
                    "blank_prob": round(blank_p, 3),
                    "top5": top5,
                    "emitted": emitted,
                    "emg_uv": round(float(np.mean(rms_uv)), 1),
                })
            return outs

    def status_snapshot(self) -> dict:
        return {
            "type": "typing_status",
            "enabled": self.enabled,
            "model_id": self.model_id,
            "model_meta": self.model_meta,
            "decoder_config": self.cfg.to_dict(),
            "decoder_defaults": TypingDecoderConfig().to_dict(),
            "train_state": self.train_state,
            "tokens": TOKEN_META,
            "word_prompts": WORD_PROMPTS,
            "total_char_counts": self.sessions.total_char_counts(),
        }
