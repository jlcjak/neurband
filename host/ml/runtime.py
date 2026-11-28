"""High-level MLRuntime & SessionStore facade consumed by host/neurband_live.py.

Clean contract between our ML/DSP/IMU/FSM backend and the web UI:
  - Session storage & clip review (data/sessions/<session_id>/{stream.npz, labels.json})
  - Auto-trimming of keybind spans + waveform snippet preview for 1-click clip curation
  - Background GPU training job with live epoch progress + model management
  - Real-time 50 Hz streaming inference + Mahony AHRS table-slide tracker + GestureFSM
"""
from __future__ import annotations

import datetime
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import torch

from .contact import ContactQualityMonitor
from .features import FeatureExtractor, auto_trim_span, extract_session_features
from .fsm import FSMConfig, GestureFSM
from .imu_tracker import TableSlideTracker, TrackerConfig
from .models import load_checkpoint
from .schema import (
    CLASS_BY_NAME,
    CLASS_NAMES,
    DEFAULT_EMG_FS,
    FEATURE_DIM,
    GESTURE_SPEC,
    MODELS_DIR,
    SESSIONS_DIR,
    TCN_SEQ_LEN,
    ensure_data_dirs,
)
from .trainer import train_model


class SessionStore:
    """Manages recorded capture sessions in data/sessions/<session_id>/."""

    def __init__(self, root: Path = SESSIONS_DIR):
        self.root = root
        ensure_data_dirs()

    def create_session_dir(self, donning_id: str = "donning_1") -> Tuple[str, Path]:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_don = "".join(c if c.isalnum() or c in "-_" else "_" for c in (donning_id or "donning_1"))[:32]
        sid = f"{ts}_{safe_don}"
        sdir = self.root / sid
        sdir.mkdir(parents=True, exist_ok=True)
        return sid, sdir

    def save_labels(self, session_id: str, labels_doc: dict) -> dict:
        sdir = self.root / session_id
        sdir.mkdir(parents=True, exist_ok=True)
        p = sdir / "labels.json"
        p.write_text(json.dumps(labels_doc, indent=2))
        return labels_doc

    def load_labels(self, session_id: str) -> dict:
        p = self.root / session_id / "labels.json"
        if not p.exists():
            return {"version": 1, "session_id": session_id, "donning_id": session_id, "hand": "right",
                    "spans": [], "invalid_spans": []}
        doc = json.loads(p.read_text())
        doc.setdefault("spans", [])
        doc.setdefault("invalid_spans", [])
        return doc

    @staticmethod
    def invalidate_recent(
        labels_doc: dict,
        now_sample: int,
        window_s: float = 10.0,
        rate_hz: float = DEFAULT_EMG_FS,
        first_sample: int = 0,
        reason: str = "keybind_invalidate_10s",
    ) -> dict:
        """Invalidate the last `window_s` seconds ending at `now_sample`.

        If the 10-second cutoff lands inside an existing gesture span, rounds `start_sample`
        BACK to that gesture span's `start_sample` so no partial gesture is ever left behind.
        Marks any overlapping spans as `discarded=True` and appends an explicit discontinuity
        entry to `labels_doc['invalid_spans']` so the trainer masks it + a 400 ms TCN guard!
        """
        raw_start = max(int(first_sample), int(now_sample) - int(round(window_s * rate_hz)))
        inv_start = raw_start
        inv_end = int(now_sample)
        spans = labels_doc.setdefault("spans", [])
        invalids = labels_doc.setdefault("invalid_spans", [])

        # Round back to the start of any span straddling raw_start (iterate in case nested/adjacent)
        changed = True
        while changed:
            changed = False
            for sp in spans:
                if sp.get("discarded"):
                    continue
                s0 = int(sp["start_sample"])
                s1 = int(sp.get("end_sample", inv_end))
                if s0 < inv_start < s1:
                    inv_start = s0
                    changed = True

        discarded_ids = []
        for sp in spans:
            if sp.get("discarded"):
                continue
            s0 = int(sp["start_sample"])
            s1 = int(sp.get("end_sample", inv_end))
            if s1 > inv_start and s0 <= inv_end:
                sp["discarded"] = True
                sp["discard_reason"] = reason
                discarded_ids.append(sp.get("id"))

        inv_entry = {
            "id": f"inv_{len(invalids) + 1:04d}",
            "start_sample": inv_start,
            "end_sample": inv_end,
            "duration_s": round((inv_end - inv_start) / max(1.0, float(rate_hz)), 2),
            "reason": reason,
            "discarded_spans": discarded_ids,
            "created": datetime.datetime.now().isoformat(),
        }
        invalids.append(inv_entry)
        return inv_entry

    def list_sessions(self) -> List[dict]:
        out = []
        if not self.root.exists():
            return out
        for d in sorted(self.root.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            npz = d / "stream.npz"
            if not npz.exists():
                continue
            lbl = self.load_labels(d.name)
            counts: Dict[str, int] = {c: 0 for c in CLASS_NAMES if c != "rest"}
            active_spans = 0
            for sp in lbl.get("spans", []):
                if not sp.get("discarded"):
                    active_spans += 1
                    nm = sp.get("label")
                    if nm in counts:
                        counts[nm] += 1
            dur_s = float(lbl.get("duration_s", 0.0))
            if dur_s <= 0.0:
                try:
                    with np.load(npz, allow_pickle=True) as z:
                        m = json.loads(str(z["meta"])) if "meta" in z else {}
                        dur_s = float(m.get("n_samples", len(z["emg"]))) / float(m.get("rate", DEFAULT_EMG_FS))
                except Exception:
                    dur_s = 0.0
            out.append({
                "session_id": d.name,
                "donning_id": lbl.get("donning_id", d.name),
                "hand": lbl.get("hand", "right"),
                "notes": lbl.get("notes", ""),
                "created": lbl.get("created", ""),
                "duration_s": round(dur_s, 1),
                "n_spans": active_spans,
                "n_invalid_spans": len(lbl.get("invalid_spans", [])),
                "invalid_s": round(sum(float(x.get("duration_s", 0.0)) for x in lbl.get("invalid_spans", [])), 1),
                "class_counts": counts,
                "size_mb": round(npz.stat().st_size / (1024 * 1024), 2),
            })
        return out

    def auto_trim_session(self, session_id: str) -> dict:
        """Compute and persist smart onset/offset trim bounds for every span in a session."""
        sdir = self.root / session_id
        npz = sdir / "stream.npz"
        lbl = self.load_labels(session_id)
        with np.load(npz, allow_pickle=True) as z:
            meta = json.loads(str(z["meta"])) if "meta" in z else {}
            fs = float(meta.get("rate", DEFAULT_EMG_FS))
            emg = z["emg"]
            sidx = z["sample_index"] if "sample_index" in z else np.arange(len(emg), dtype=np.int64)
            imu = z["imu"] if "imu" in z else None
            imu_s = z["imu_sample"] if "imu_sample" in z else None

        frame_s, feats, rms_env = extract_session_features(emg, sidx, imu, imu_s, emg_fs=fs)
        for sp in lbl.get("spans", []):
            if sp.get("discarded"):
                continue
            cname = sp.get("label", "rest")
            kind = sp.get("kind") or (CLASS_BY_NAME[cname].kind if cname in CLASS_BY_NAME else "held")
            subs = auto_trim_span(frame_s, feats, rms_env, int(sp["start_sample"]), int(sp["end_sample"]), kind, emg_fs=fs)
            sp["trim_spans"] = [[int(a), int(b)] for a, b in subs]
            sp["trim_start_sample"] = int(subs[0][0])
            sp["trim_end_sample"] = int(subs[-1][1])
        self.save_labels(session_id, lbl)
        return lbl

    def set_span_discarded(self, session_id: str, span_id: str, discarded: bool = True) -> dict:
        lbl = self.load_labels(session_id)
        for sp in lbl.get("spans", []):
            if sp.get("id") == span_id:
                sp["discarded"] = bool(discarded)
                break
        self.save_labels(session_id, lbl)
        return lbl

    def get_span_preview(self, session_id: str, span_id: str, pad_s: float = 0.25) -> dict:
        """Return lightweight downsampled EMG RMS envelope + IMU impact trace around a labeled span for UI review."""
        sdir = self.root / session_id
        lbl = self.load_labels(session_id)
        sp = next((x for x in lbl.get("spans", []) if x.get("id") == span_id), None)
        if sp is None:
            raise KeyError(f"Span {span_id!r} not found in {session_id}")
        with np.load(sdir / "stream.npz", allow_pickle=True) as z:
            meta = json.loads(str(z["meta"])) if "meta" in z else {}
            fs = float(meta.get("rate", DEFAULT_EMG_FS))
            emg = z["emg"]
            sidx = z["sample_index"] if "sample_index" in z else np.arange(len(emg), dtype=np.int64)
            imu = z["imu"] if "imu" in z else None
            imu_s = z["imu_sample"] if "imu_sample" in z else None
        s0 = int(sp["start_sample"]) - int(pad_s * fs)
        s1 = int(sp["end_sample"]) + int(pad_s * fs)
        lo = int(np.searchsorted(sidx, s0, side="left"))
        hi = int(np.searchsorted(sidx, s1, side="right"))
        lo = max(0, min(lo, len(emg) - 1))
        hi = max(lo + 1, min(hi, len(emg)))
        sub_emg = emg[lo:hi]
        sub_idx = sidx[lo:hi]
        frame_s, feats, rms_env = extract_session_features(sub_emg, sub_idx, imu, imu_s, emg_fs=fs)
        t_rel = ((frame_s - int(sp["start_sample"])) / fs).tolist() if len(frame_s) else []
        return {
            "span": sp,
            "t_s": [round(v, 3) for v in t_rel],
            "emg_rms_mean_uv": [round(float(v), 2) for v in np.mean(rms_env, axis=1)] if len(rms_env) else [],
            "imu_impact_g": [round(float(v), 3) for v in feats[:, 40]] if len(feats) else [],
            "span_dur_s": round((int(sp["end_sample"]) - int(sp["start_sample"])) / fs, 3),
        }


class MLRuntime:
    """Single runtime entry point for neurband_live.py: sessions, GPU training, and live 50 Hz inference."""

    def __init__(self, emg_fs: float = DEFAULT_EMG_FS, mains_hz: float = 50.0):
        ensure_data_dirs()
        self.sessions = SessionStore(SESSIONS_DIR)
        self.extractor = FeatureExtractor(emg_fs=emg_fs, mains_hz=mains_hz)
        self.tracker = TableSlideTracker()
        self.contact = ContactQualityMonitor(emg_fs=emg_fs, mains_hz=mains_hz)
        self.fsm = GestureFSM()
        self.inference_enabled = False
        self.model = None
        self.model_id: Optional[str] = None
        self.model_meta: Dict[str, Any] = {}
        self._mean = np.zeros(FEATURE_DIM, dtype=np.float32)
        self._std = np.ones(FEATURE_DIM, dtype=np.float32)
        self._seq_len = TCN_SEQ_LEN
        self._feat_ring = np.zeros((TCN_SEQ_LEN, FEATURE_DIM), dtype=np.float32)
        self._feat_count = 0
        self._lock = threading.Lock()
        # Training job state
        self.train_state: Dict[str, Any] = {"running": False, "status": "idle", "progress": None, "result": None, "error": None}
        self._train_thread: Optional[threading.Thread] = None

    def reset_stream(self, emg_fs: Optional[float] = None, mains_hz: Optional[float] = None) -> None:
        with self._lock:
            if emg_fs is not None or mains_hz is not None:
                self.extractor = FeatureExtractor(
                    emg_fs=emg_fs or self.extractor.emg_fs,
                    mains_hz=self.extractor.mains_hz if mains_hz is None else mains_hz,
                )
            else:
                self.extractor.reset()
            self.contact.configure(emg_fs=emg_fs, mains_hz=mains_hz)
            self.contact.reset()
            self.tracker.reset()
            self.fsm.reset()
            self._feat_ring.fill(0.0)
            self._feat_count = 0

    def list_models(self) -> List[dict]:
        out = []
        if not MODELS_DIR.exists():
            return out
        for d in sorted(MODELS_DIR.iterdir(), reverse=True):
            mp = d / "meta.json"
            if d.is_dir() and mp.exists():
                try:
                    m = json.loads(mp.read_text())
                    m["loaded"] = (d.name == self.model_id)
                    out.append(m)
                except Exception:
                    pass
        return out

    def load_model(self, model_id: str) -> dict:
        ckpt_path = MODELS_DIR / model_id / "model.pt"
        if not ckpt_path.exists():
            raise FileNotFoundError(f"Model checkpoint not found: {ckpt_path}")
        # Inference is ~0.2 ms on CPU (avoids CUDA transfer overhead for batch=1 @ 50 Hz!)
        model, ckpt = load_checkpoint(ckpt_path, device="cpu")
        with self._lock:
            self.model = model
            self.model_id = model_id
            self.model_meta = ckpt.get("metrics", {})
            self._mean = np.asarray(ckpt["mean"], dtype=np.float32)
            self._std = np.asarray(ckpt["std"], dtype=np.float32)
            self._seq_len = int(ckpt.get("seq_len", TCN_SEQ_LEN))
            self._feat_ring = np.zeros((self._seq_len, FEATURE_DIM), dtype=np.float32)
            self._feat_count = 0
            self.fsm.reset()
        return self.model_meta

    def start_training_async(
        self,
        session_ids: List[str],
        arch: str = "tcn",
        epochs: int = 35,
        model_name: Optional[str] = None,
        on_update: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        if self.train_state.get("running"):
            return dict(self.train_state)

        self.train_state = {
            "running": True,
            "status": "starting",
            "arch": arch,
            "sessions": list(session_ids),
            "progress": {"epoch": 0, "epochs": epochs},
            "result": None,
            "error": None,
        }

        def _worker():
            try:
                def _cb(row: dict):
                    self.train_state["status"] = "training"
                    self.train_state["progress"] = row
                    if on_update:
                        on_update(dict(self.train_state))

                res = train_model(
                    session_ids=session_ids,
                    arch=arch,
                    epochs=epochs,
                    model_name=model_name,
                    progress_cb=_cb,
                )
                self.load_model(res["model_id"])
                self.train_state["running"] = False
                self.train_state["status"] = "done"
                self.train_state["result"] = res
            except Exception as e:
                self.train_state["running"] = False
                self.train_state["status"] = "error"
                self.train_state["error"] = str(e)
            if on_update:
                on_update(dict(self.train_state))

        self._train_thread = threading.Thread(target=_worker, daemon=True)
        self._train_thread.start()
        return dict(self.train_state)

    def push_diag(self, diag: dict) -> None:
        with self._lock:
            self.contact.push_diag(diag)

    def contact_snapshot(self) -> dict:
        with self._lock:
            return self.contact.evaluate()

    def push_imu(self, imu_rows: np.ndarray, imu_samples: np.ndarray) -> None:
        with self._lock:
            self.tracker.push_samples(imu_rows, imu_samples=imu_samples, emg_fs=self.extractor.emg_fs)
            self.extractor.push_imu(imu_rows, imu_samples)

    def push_emg(self, volts: np.ndarray, start_sample_idx: int) -> List[dict]:
        """Push live EMG packet; returns list of 50 Hz inference+FSM frames when inference_enabled."""
        with self._lock:
            self.contact.push_raw_emg(volts)
            frames = self.extractor.push_emg(volts, start_sample_idx)
            if not frames:
                return []
            outputs: List[dict] = []
            for end_idx, feat, rms_uv in frames:
                norm_f = (feat - self._mean) / self._std
                self._feat_ring[:-1] = self._feat_ring[1:]
                self._feat_ring[-1] = norm_f
                self._feat_count += 1

                if not self.inference_enabled:
                    continue

                imu_delta = self.tracker.drain_delta()
                if self.model is not None and self._feat_count >= 3:
                    with torch.no_grad():
                        x = torch.from_numpy(self._feat_ring.T[None, :, :])  # [1, 56, T]
                        logits = self.model(x)
                        probs = torch.softmax(logits, dim=1)[0].numpy()
                else:
                    # Even without a trained model, emit live IMU table-slide & roll deltas so user can test tracker!
                    probs = np.zeros(len(CLASS_NAMES), dtype=np.float32)
                    probs[0] = 1.0

                out = self.fsm.step(probs, imu_delta, rms_uv=rms_uv, dt_s=0.020)
                if out["mode_changed"] and out["mode"] in ("pen_hover", "pen_draw", "pan", "brush_size"):
                    self.tracker.lock_heading()
                out["sample_index"] = int(end_idx)
                out["raw_imu_delta"] = {
                    "dx_m": round(imu_delta["dx_m"], 5),
                    "dy_m": round(imu_delta["dy_m"], 5),
                    "dx_px": round(imu_delta["dx_px"], 2),
                    "dy_px": round(imu_delta["dy_px"], 2),
                    "roll_deg": round(imu_delta["roll_deg"], 2),
                    "impact_g": round(imu_delta["impact_g"], 3),
                    "vx_mps": round(imu_delta["vx_mps"], 4),
                    "vy_mps": round(imu_delta["vy_mps"], 4),
                    "atx_g": round(imu_delta["atx_g"], 4),
                    "aty_g": round(imu_delta["aty_g"], 4),
                    "wz_dps": round(imu_delta["wz_dps"], 1),
                    "roll_dps": round(imu_delta["roll_dps"], 1),
                    "tilt_dps": round(imu_delta["tilt_dps"], 1),
                    "earth_roll_deg": round(imu_delta["earth_roll_deg"], 1),
                    "earth_pitch_deg": round(imu_delta["earth_pitch_deg"], 1),
                    "earth_yaw_deg": round(imu_delta["earth_yaw_deg"], 1),
                    "tilt_deg": round(imu_delta["tilt_deg"], 1),
                    "heading_deg": round(imu_delta["heading_deg"], 1),
                    "shoe_score": round(imu_delta["shoe_score"], 2),
                    "stationary": bool(imu_delta["stationary"]),
                    "tilting": bool(imu_delta["tilting"]),
                    "bias_ready": bool(imu_delta["bias_ready"]),
                    "gyro_bias_dps": imu_delta["gyro_bias_dps"],
                }
                outputs.append(out)
            return outputs

    def status_snapshot(self) -> dict:
        return {
            "gesture_spec": GESTURE_SPEC,
            "inference_enabled": self.inference_enabled,
            "model_id": self.model_id,
            "model_meta": self.model_meta,
            "tracker_config": self.tracker.cfg.to_dict(),
            "fsm_config": self.fsm.cfg.to_dict(),
            "contact": self.contact_snapshot(),
            "train_state": self.train_state,
            "cuda_available": bool(torch.cuda.is_available()),
            "gpu_name": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU",
        }
