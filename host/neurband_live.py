#!/usr/bin/env python3
"""neurband rev C live web app: 8-channel EMG + IMU oscilloscope, gesture capture & training, drawing sandbox.

Run:
  ~/zephyr-work/.venv/bin/python3 host/neurband_live.py                  # real band over BLE (stays asleep until Wake)
  ~/zephyr-work/.venv/bin/python3 host/neurband_live.py --sim            # synthetic band (no hardware needed)
  ~/zephyr-work/.venv/bin/python3 host/neurband_live.py --replay rec.npz # loop an existing recording

Open http://127.0.0.1:8765. Three views share one header (BLE state, battery, RSSI, firmware, Wake/Connect/Sleep):
  1. Live Stream       — filtered 8-pod EMG strips, wrist activity ring, spectrum, 6-axis IMU
  2. Capture & Train   — hold-to-label keybind capture sessions, guided drills, clip review, GPU training
  3. Drawing Sandbox   — live inference + flat-table IMU cursor driving a drawing canvas

Firmware c0.5 boots and connects in st=sleep (~50 uA); "wake"/"start" power the AFE, "sleep" powers it down.

WebSocket /ws binary frames (little endian, 12-byte header, then float32 payload):
  [u8 type][u8 flags][u16 n][u16 rate][u16 epoch][u32 first_sample]
  type 1 = EMG  [n, 8] uV, filtered; NaN rows mark missing samples so index = first_sample + row
  type 2 = IMU  [n, 6] ax ay az (g), gx gy gz (dps); first_sample is the IMU row's EMG sample index
  epoch changes whenever the client must drop its traces (reconnect, restart, filter change, replay).
"""
import argparse
import asyncio
import collections
import copy
import datetime
import json
import math
import os
import re
import struct
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

import numpy as np
from aiohttp import WSMsgType, web
from scipy import signal

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from neurband_ble import (  # noqa: E402
    CTRL_UUID,
    DATA_UUID,
    F_MARKER,
    IMU_DPS_PER_LSB,
    IMU_G_PER_LSB,
    NAME,
    NUM_CH,
    STATUS_UUID,
    SVC_UUID,
    T_DIAG,
    T_I16,
    T_I24,
    T_IMU,
    MarkerClock,
    Recorder,
    _POD_CH,
    _POD_SIGN,
    build_packet,
    lsb_volts,
    parse_packet,
    parse_status,
    to_pods,
)
from ml.fsm import FSMConfig  # noqa: E402
from ml.imu_tracker import TrackerConfig  # noqa: E402
from ml.review import REVIEWS_DIR, create_review_dir, list_reviews, transcribe_review_dir  # noqa: E402
from ml.runtime import MLRuntime, SessionStore  # noqa: E402
from ml.schema import CLASS_BY_NAME, MODELS_DIR, SESSIONS_DIR  # noqa: E402
from ml.typing_runtime import TypingDecoderConfig, TypingRuntime  # noqa: E402
from ml.typing_schema import CAPTURE_TOKENS, TYPING_MODELS_DIR, TYPING_SESSIONS_DIR  # noqa: E402
from ml.drone_ml import DRONE_MODELS_DIR, DRONE_POSES, DRONE_SESSIONS_DIR, DroneControlConfig, DroneRuntime  # noqa: E402

HTML_PATH = HERE / "neurband_live.html"
STATIC_DIR = HERE / "static"
RECORDINGS_DIR = HERE.parent / "recordings"

FRAME_HDR = struct.Struct("<BBHHHI")  # type, flags, n, rate, epoch, first_sample (12 B: keeps float32 aligned)
FRAME_EMG, FRAME_IMU = 1, 2
MAX_GAP_FILL = 4000        # fill gaps up to 2 s with NaN rows; longer gaps restart the client traces
IMU_FS = 208.0
CKPT_INTERVAL_S = 300.0    # stream.npz checkpoint period during a capture session
INVALIDATE_WINDOW_S = 10.0 # "Invalidate last 10 s" keybind window
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
SETTINGS_ALLOWED = {
    "fmt": {16, 24},
    "rate": {2000, 4000},
    "gain": {1, 2, 3, 4, 6, 8, 12},
    "mode": {"normal", "short", "test"},
    "leadoff": {"on", "off"},
    "rld": {"0x00", "0x0f", "0xff", "0x03"},
    "filter": {"emg", "hp20", "ac", "raw"},
    "notch": {0, 50, 60},
}
HW_KEYS = ("fmt", "rate", "gain", "mode", "leadoff", "rld")


def _json_default(o):
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, Path):
        return str(o)
    raise TypeError(f"not JSON serializable: {type(o).__name__}")


def dumps(obj) -> str:
    return json.dumps(obj, default=_json_default, allow_nan=False)


def now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


class RealtimeDSP:
    """Stateful multi-channel SOS bandpass + notch filter (zero block-edge glitches)."""

    def __init__(self, fs=2000.0):
        self.fs = float(fs)
        self.filter_mode = "emg"  # emg (20-450), hp20, ac (1 Hz HP), raw
        self.notch_hz = 50.0      # 0, 50, 60
        self._build()

    def configure(self, fs=None, filter_mode=None, notch_hz=None) -> bool:
        """Update parameters; rebuilds (and resets) the filters only when something changed."""
        changed = False
        if fs is not None and float(fs) != self.fs:
            self.fs, changed = float(fs), True
        if filter_mode is not None and filter_mode != self.filter_mode:
            self.filter_mode, changed = filter_mode, True
        if notch_hz is not None and float(notch_hz) != self.notch_hz:
            self.notch_hz, changed = float(notch_hz), True
        if changed:
            self._build()
        return changed

    def reset(self):
        """Forget filter state (next block re-seeds steady state at its first sample)."""
        self.zi = [np.zeros((sos.shape[0], 2, NUM_CH), dtype=np.float64) for sos in self.sos_list]
        self.initialized = False

    def _build(self):
        nyq = 0.5 * self.fs
        self.sos_list = []
        if self.filter_mode == "emg":
            hi = min(450.0, nyq * 0.9)
            self.sos_list.append(signal.butter(4, [20.0 / nyq, hi / nyq], btype="bandpass", output="sos"))
        elif self.filter_mode == "hp20":
            self.sos_list.append(signal.butter(4, 20.0 / nyq, btype="highpass", output="sos"))
        elif self.filter_mode == "ac":
            self.sos_list.append(signal.butter(2, 1.0 / nyq, btype="highpass", output="sos"))
        if self.notch_hz in (50.0, 60.0) and self.filter_mode != "raw":
            for harm in (1, 2):
                f0 = self.notch_hz * harm
                if f0 < nyq * 0.95:
                    b, a = signal.iirnotch(f0 / nyq, 30.0)
                    self.sos_list.append(signal.tf2sos(b, a))
        self.reset()

    def process(self, volts):
        """volts: [N, 8] float -> filtered [N, 8] float32 in microvolts (uV)."""
        x = np.asarray(volts, dtype=np.float64) * 1e6
        if len(x) == 0 or not self.sos_list:
            return x.astype(np.float32)
        if not self.initialized:
            for idx, sos in enumerate(self.sos_list):
                self.zi[idx] = signal.sosfilt_zi(sos)[:, :, None] * x[0:1, :]
            self.initialized = True
        y = x
        for idx, sos in enumerate(self.sos_list):
            y, self.zi[idx] = signal.sosfilt(sos, y, axis=0, zi=self.zi[idx])
        return y.astype(np.float32)


def snapshot_recorder(rec: Recorder) -> Recorder:
    """Shallow copy of a live Recorder whose lists no longer grow (safe to save from a worker thread)."""
    snap = copy.copy(rec)
    snap.volts, snap.samples, snap.gains = list(rec.volts), list(rec.samples), list(rec.gains)
    snap.pk = collections.defaultdict(list, {k: list(v) for k, v in rec.pk.items()})
    snap.diag = collections.defaultdict(list, {k: list(v) for k, v in rec.diag.items()})
    snap.imu, snap.imu_sample, snap.markers = list(rec.imu), list(rec.imu_sample), list(rec.markers)
    snap.seqs = copy.copy(rec.seqs)
    return snap


def save_stream_atomic(rec: Recorder, out_path: Path, meta: dict) -> bool:
    """Recorder.save to a temporary .npz, then atomically replace out_path. False if nothing was recorded."""
    import contextlib, io
    tmp = out_path.with_name(out_path.stem + ".partial.npz")
    if tmp.exists():
        tmp.unlink()
    with contextlib.redirect_stdout(io.StringIO()):
        rec.save(str(tmp), meta)
    if not tmp.exists():
        return False
    os.replace(tmp, out_path)
    return True


class CaptureSession:
    """One labelled capture session: continuous Recorder + hold-to-label spans in labels.json."""

    def __init__(self, hub, sid, sdir: Path, donning_id, notes):
        self.hub = hub
        self.sid, self.sdir = sid, sdir
        mains = float(hub.settings["notch"] or 50.0)
        self.recorder = Recorder(mains=mains)
        self.meta = {
            "transport": "sim" if hub.args.sim else "ble",
            "session_id": sid, "donning_id": donning_id, "hand": "right", "notes": notes,
            "mains": mains, "mode": hub.settings["mode"], "fmt": hub.settings["fmt"],
            "started": now_iso(), "started_host": time.time(), "status_start": dict(hub.status),
            "app": "neurband_live capture",
        }
        self.doc = {
            "version": 1, "session_id": sid, "donning_id": donning_id, "hand": "right", "notes": notes,
            "created": now_iso(), "rate_hz": int(hub.rate), "duration_s": 0.0, "spans": [], "markers": [],
            "invalid_spans": [],
        }
        self.active = None
        self.seq = 0
        self.last_ckpt = time.monotonic()
        self.ckpt_future = None
        self.save_error = None

    # --- clocks & stats
    def duration_s(self) -> float:
        r = self.recorder
        return r.n / r.rate if r.rate else 0.0

    def sample_now(self):
        t = time.monotonic()
        s = self.recorder.clock.sample_at(t)
        return s if s is not None else self.hub.clock.sample_at(t)

    def counts(self) -> dict:
        c = {k: 0 for k in CLASS_BY_NAME if k != "rest"}
        for sp in self.doc["spans"]:
            if not sp.get("discarded") and sp["label"] in c:
                c[sp["label"]] += 1
        return c

    def rest_s(self) -> float:
        rate = float(self.recorder.rate or self.hub.rate)
        lab = sum((sp["end_sample"] - sp["start_sample"]) / rate for sp in self.doc["spans"] if not sp.get("discarded"))
        lab += self.invalid_s()
        if self.active:
            s = self.sample_now()
            if s is not None:
                lab += max(0, s - self.active["start_sample"]) / rate
        return max(0.0, self.duration_s() - lab)

    def invalid_s(self) -> float:
        rate = float(self.recorder.rate or self.hub.rate)
        return sum((iv["end_sample"] - iv["start_sample"]) / rate for iv in self.doc["invalid_spans"])

    def stats(self) -> dict:
        return {"session_id": self.sid, "duration_s": round(self.duration_s(), 2), "rest_s": round(self.rest_s(), 2),
                "invalid_s": round(self.invalid_s(), 2), "n_invalid": len(self.doc["invalid_spans"]),
                "counts": self.counts(), "n_spans": sum(1 for s in self.doc["spans"] if not s.get("discarded")),
                "open": self.active, "rec_samples": self.recorder.n,
                "missed_samples": self.recorder.missed_samples, "lost_packets": self.recorder.seqs.lost}

    def snapshot(self) -> dict:
        return {"type": "capture", "active": True, "donning_id": self.doc["donning_id"], "notes": self.doc["notes"],
                "created": self.doc["created"], "rate_hz": self.doc["rate_hz"], "spans": self.doc["spans"],
                "markers": self.doc["markers"], "invalid_spans": self.doc["invalid_spans"], **self.stats()}

    # --- persistence
    def save_labels(self) -> bool:
        self.doc["duration_s"] = round(self.duration_s(), 3)
        if self.recorder.rate:
            self.doc["rate_hz"] = int(self.recorder.rate)
        try:
            self.hub.runtime.sessions.save_labels(self.sid, self.doc)
            self.save_error = None
            return True
        except OSError as e:
            if self.save_error != str(e):
                self.save_error = str(e)
                self.hub.toast("err", f"Could not write labels.json ({e}) — labels are kept in memory, free disk space!")
            return False

    # --- labelling
    def open_span(self, label, source):
        s = self.sample_now()
        if s is None:
            return None
        if self.active:
            self.close_span(None)
        self.seq += 1
        self.active = {"id": f"sp_{self.seq:04d}", "label": label, "kind": CLASS_BY_NAME[label].kind,
                       "start_sample": int(s), "end_sample": None, "source": source, "discarded": False}
        return self.active

    def close_span(self, label, discard=False):
        sp = self.active
        if sp is None or (label is not None and sp["label"] != label):
            return None
        s = self.sample_now()
        rate = self.recorder.rate or self.hub.rate
        min_len = int(0.03 * rate)
        sp["end_sample"] = int(max(s if s is not None else sp["start_sample"], sp["start_sample"] + min_len))
        sp["discarded"] = bool(discard)
        sp["created"] = now_iso()
        self.active = None
        self.doc["spans"].append(sp)
        self.save_labels()
        return sp

    def undo(self):
        if self.active:
            return self.close_span(None, discard=True)
        for sp in reversed(self.doc["spans"]):
            if not sp.get("discarded"):
                sp["discarded"] = True
                self.save_labels()
                return sp
        return None

    def set_discarded(self, span_id, discarded):
        for sp in self.doc["spans"]:
            if sp["id"] == span_id:
                sp["discarded"] = bool(discarded)
                self.save_labels()
                return sp
        return None

    def invalidate_recent(self, window_s=INVALIDATE_WINDOW_S):
        """Close any held span (so it is included), then invalidate the last window_s seconds.
        Returns (invalid entry, spans whose discarded flag changed) or (None, [])."""
        if self.active:
            self.close_span(None)
        now = self.sample_now()
        if now is None:
            return None, []
        rec = self.recorder
        first = int(rec.samples[0][0]) if rec.samples else int(now)
        rate = float(rec.rate or self.hub.rate)
        before = {sp["id"]: bool(sp.get("discarded")) for sp in self.doc["spans"]}
        inv = SessionStore.invalidate_recent(self.doc, int(now), window_s=window_s, rate_hz=rate, first_sample=first)
        changed = [sp for sp in self.doc["spans"] if bool(sp.get("discarded")) != before.get(sp["id"], False)]
        self.save_labels()
        return inv, changed

    def marker(self):
        s = self.sample_now()
        if s is None:
            return None
        self.recorder.software_marker("space")
        self.doc["markers"].append(int(s))
        self.save_labels()
        return int(s)


class TypingCaptureSession:
    """Labeled EMG+IMU handwriting/typing capture session (isolated chars or continuous words)."""

    def __init__(self, hub, sid: str, sdir: Path, donning_id: str, notes: str = ""):
        self.hub = hub
        self.sid, self.sdir = sid, sdir
        self.stream_path = sdir / "stream.npz"
        mains = float(hub.settings["notch"] or 50.0)
        self.recorder = Recorder(mains=mains)
        self.meta = {
            "session_id": sid, "donning_id": donning_id, "notes": notes,
            "transport": "sim" if hub.args.sim else ("replay" if hub.ble_state == "replay" else "ble"),
            "hand": "right", "mains": mains, "app": "neurband_live typing_capture",
        }
        self.doc = {
            "version": 1, "session_id": sid, "donning_id": donning_id, "notes": notes,
            "created": now_iso(), "rate_hz": int(hub.rate), "duration_s": 0.0,
            "spans": [], "invalid_spans": [],
        }
        self.active = None
        self.seq = 0

    def duration_s(self) -> float:
        r = self.recorder
        return r.n / r.rate if r.rate else 0.0

    def sample_now(self):
        t = time.monotonic()
        s = self.recorder.clock.sample_at(t)
        return s if s is not None else self.hub.clock.sample_at(t)

    def char_counts(self) -> dict:
        c = {t: 0 for t in CAPTURE_TOKENS}
        for sp in self.doc["spans"]:
            if not sp.get("discarded") and sp.get("kind") == "char" and sp.get("text") in c:
                c[sp["text"]] += 1
        return c

    def stats(self) -> dict:
        act = [s for s in self.doc["spans"] if not s.get("discarded")]
        return {
            "session_id": self.sid, "donning_id": self.doc["donning_id"],
            "duration_s": round(self.duration_s(), 2),
            "n_spans": len(act),
            "n_chars": sum(1 for s in act if s.get("kind") == "char"),
            "n_words": sum(1 for s in act if s.get("kind") == "word"),
            "char_counts": self.char_counts(),
            "open": self.active,
            "rec_samples": self.recorder.n,
        }

    def snapshot(self) -> dict:
        return {"type": "typing_capture", "active": True, "spans": self.doc["spans"][-40:], **self.stats()}

    def save_labels(self) -> bool:
        self.doc["duration_s"] = round(self.duration_s(), 3)
        if self.recorder.rate:
            self.doc["rate_hz"] = int(self.recorder.rate)
        try:
            self.hub.typing_runtime.sessions.save_labels(self.sid, self.doc)
            return True
        except OSError as e:
            self.hub.toast("err", f"Could not write typing_labels.json: {e}")
            return False

    def open_span(self, text: str, kind: str = "char"):
        s = self.sample_now()
        if s is None or not text:
            return None
        if self.active:
            self.close_span(discard=True)
        self.seq += 1
        self.active = {
            "id": f"tsp_{self.seq:04d}", "text": str(text), "kind": kind,
            "start_sample": int(s), "end_sample": None, "discarded": False,
        }
        return self.active

    def close_span(self, discard: bool = False):
        sp = self.active
        if sp is None:
            return None
        s = self.sample_now()
        rate = self.recorder.rate or self.hub.rate
        min_len = int(0.05 * rate)
        sp["end_sample"] = int(max(s if s is not None else sp["start_sample"], sp["start_sample"] + min_len))
        sp["discarded"] = bool(discard)
        sp["created"] = now_iso()
        self.active = None
        self.doc["spans"].append(sp)
        self.save_labels()
        return sp

    def undo(self):
        if self.active:
            return self.close_span(discard=True)
        for sp in reversed(self.doc["spans"]):
            if not sp.get("discarded"):
                sp["discarded"] = True
                self.save_labels()
                return sp
        return None


class DroneCaptureSession:
    """Labeled static-pose EMG capture session for Drone Control (2D yaw/pitch grid)."""

    def __init__(self, hub, sid: str, sdir: Path, donning_id: str, notes: str = ""):
        self.hub = hub
        self.sid, self.sdir = sid, sdir
        mains = float(hub.settings["notch"] or 50.0)
        self.recorder = Recorder(mains=mains)
        self.meta = {
            "session_id": sid, "donning_id": donning_id, "notes": notes,
            "transport": "sim" if hub.args.sim else "ble",
            "hand": "right", "mains": mains, "app": "neurband_live drone_capture",
        }
        self.doc = {
            "version": 1, "session_id": sid, "donning_id": donning_id, "notes": notes,
            "created": now_iso(), "rate_hz": int(hub.rate), "duration_s": 0.0,
            "spans": [],
        }
        self.active = None
        self.next_id = 1
        self.started_mono = time.monotonic()

    @property
    def stream_path(self) -> Path:
        return self.sdir / "stream.npz"

    def sample_now(self):
        t = time.monotonic()
        s = self.recorder.clock.sample_at(t)
        return s if s is not None else self.hub.clock.sample_at(t)

    def stats(self):
        pose_counts = {p["id"]: 0 for p in DRONE_POSES}
        seg_counts = {k: 0 for k in ("center", "up", "down", "left", "right", "circle_ccw")}
        n_spans = 0
        for sp in self.doc["spans"]:
            if sp.get("discarded"):
                continue
            pid = str(sp.get("pose_id", ""))
            if pid in pose_counts:
                pose_counts[pid] += 1
            seg = str(sp.get("segment", ""))
            if seg in seg_counts:
                seg_counts[seg] += 1
            n_spans += 1
        dur = self.recorder.n / (self.recorder.rate or self.hub.rate)
        self.doc["duration_s"] = round(dur, 3)
        return {
            "session_id": self.sid, "donning_id": self.doc["donning_id"],
            "duration_s": round(dur, 1), "n_spans": n_spans,
            "pose_counts": pose_counts, "seg_counts": seg_counts, "active_span": self.active,
        }

    def snapshot(self):
        return {"type": "drone_capture", "active": True, "spans": self.doc["spans"][-40:], **self.stats()}

    def save_labels(self):
        try:
            self.hub.drone_runtime.sessions.save_labels(self.sid, self.doc)
            return True
        except OSError as e:
            self.hub.toast("err", f"Failed to write drone_labels.json: {e}")
            return False

    def open_span(self, pose_id: str, yaw: int, pitch: int, kind: str = "sweep", segment: str = ""):
        if self.active is not None:
            self.close_span(discard=True)
        s = self.sample_now()
        if s is None:
            return None
        sp = {
            "id": f"dsp_{self.next_id:04d}", "kind": str(kind or "sweep"),
            "segment": str(segment or pose_id), "pose_id": str(pose_id),
            "yaw": int(yaw), "pitch": int(pitch),
            "start_sample": int(s), "end_sample": int(s), "discarded": False,
        }
        self.next_id += 1
        self.active = sp
        return sp

    def close_span(self, discard: bool = False, laps: float = 1.0):
        sp = self.active
        if sp is None:
            return None
        s = self.sample_now()
        rate = self.recorder.rate or self.hub.rate
        min_len = int(0.15 * rate)
        sp["end_sample"] = int(max(s if s is not None else sp["start_sample"], sp["start_sample"] + min_len))
        sp["duration_s"] = round((sp["end_sample"] - sp["start_sample"]) / max(rate, 1.0), 3)
        if sp.get("segment") == "circle_ccw":
            sp["laps"] = round(float(laps), 3)
        sp["discarded"] = bool(discard)
        sp["created"] = now_iso()
        self.active = None
        self.doc["spans"].append(sp)
        self.save_labels()
        return sp

    def undo(self):
        if self.active:
            return self.close_span(discard=True)
        for sp in reversed(self.doc["spans"]):
            if not sp.get("discarded"):
                sp["discarded"] = True
                self.save_labels()
                return sp
        return None


class ReviewSession:
    """Synchronized Sandbox review session: raw EMG/IMU + 50 Hz FSM trace + drawboard video + mic audio."""

    def __init__(self, hub, rid: str, rdir: Path):
        self.hub = hub
        self.rid, self.rdir = rid, rdir
        mains = float(hub.settings["notch"] or 50.0)
        self.recorder = Recorder(mains=mains)
        self.t0_mono = time.monotonic()
        self.t0_epoch_ms = int(time.time() * 1000)
        self.trace_path = rdir / "fsm_trace.jsonl"
        self.trace_fp = open(self.trace_path, "w", encoding="utf-8", buffering=1)
        self.n_frames = 0
        self.meta = {
            "review_id": rid,
            "transport": "sim" if hub.args.sim else ("replay" if hub.ble_state == "replay" else "ble"),
            "hand": "right",
            "mains": mains,
            "mode": hub.settings["mode"],
            "fmt": hub.settings["fmt"],
            "rate": int(hub.rate),
            "started": now_iso(),
            "started_epoch_ms": self.t0_epoch_ms,
            "status_start": dict(hub.status),
            "model_id": hub.runtime.model_id,
            "model_meta": hub.runtime.model_meta,
            "tracker_config": hub.runtime.tracker.cfg.to_dict(),
            "fsm_config": hub.runtime.fsm.cfg.to_dict(),
            "app": "neurband_live sandbox_review",
        }

    def duration_s(self) -> float:
        return max(0.0, time.monotonic() - self.t0_mono)

    def append_fsm_frames(self, outs: list, contact_overall: str = "unknown") -> None:
        if self.trace_fp is None or self.trace_fp.closed:
            return
        t_s = round(time.monotonic() - self.t0_mono, 4)
        for o in outs:
            row = dict(o)
            row["t_s"] = t_s
            row["contact"] = contact_overall
            self.trace_fp.write(dumps(row) + "\n")
            self.n_frames += 1

    def close_trace(self) -> None:
        if self.trace_fp is not None and not self.trace_fp.closed:
            try:
                self.trace_fp.flush()
                self.trace_fp.close()
            except Exception:
                pass


class SimBand:
    """Synthetic firmware c0.5 band (bleak-client lookalike) for testing the app without hardware (--sim).

    Emits real packets through neurband_ble.build_packet: 24-bit EMG in ADS channel order (so POD_MAP is exercised),
    LSM6DSL-format IMU at 208 Hz and DIAG once per second; obeys wake / sleep / start / stop / settings commands."""

    TEMPLATES = {
        "index_tap": [25, 45, 10, 8, 6, 12, 18, 10], "thumb_tap": [50, 15, 8, 6, 8, 10, 12, 42],
        "two_finger_tap": [20, 40, 38, 15, 8, 12, 22, 10], "index_press": [10, 8, 45, 55, 40, 12, 8, 15],
        "three_pinch": [35, 42, 12, 10, 12, 35, 48, 30], "all_press": [45, 48, 15, 14, 42, 50, 52, 46],
        "pen_hover": [38, 22, 12, 10, 10, 14, 18, 32], "pen_draw": [42, 52, 22, 18, 14, 18, 30, 36],
    }

    def __init__(self, disconnected_callback=None):
        self.address = "SIM:00:NE:UR:BA:ND"
        self.is_connected = False
        self._disc_cb = disconnected_callback
        self._data_cb = None
        self.awake = False
        self.streaming = False
        self.cfg = {"fmt": 24, "rate": 2000, "gain": 6, "mux": "normal", "leadoff": 0, "rld": 0x0F}
        self.last = "ok:boot"
        self.vbat = 3960
        self.sample = 0
        self.seq = 0
        self.rng = np.random.default_rng(7)
        self._task = None
        self._burst = None      # (class, start_sample, end_sample)
        self._next_burst = 4000

    async def connect(self):
        await asyncio.sleep(0.25)
        self.is_connected = True

    async def disconnect(self):
        self._halt()
        was = self.is_connected
        self.is_connected = False
        if was and self._disc_cb:
            self._disc_cb(self)

    def drop(self):
        """Simulate an unexpected link loss."""
        self._halt()
        self.is_connected = False
        if self._disc_cb:
            self._disc_cb(self)

    async def start_notify(self, uuid, cb):
        if uuid == DATA_UUID:
            self._data_cb = cb

    async def write_gatt_char(self, uuid, data, response=True):
        if not self.is_connected:
            raise ConnectionError("sim band not connected")
        line = bytes(data).decode().strip()
        cmd, _, arg = line.partition(" ")
        ok = True
        if cmd == "wake":
            self.awake = True
        elif cmd in ("sleep", "off"):
            self._halt()
            self.awake = False
        elif cmd == "start":
            self.awake = True
            if not self.streaming:
                self.streaming = True
                self.sample = 0
                self._next_burst = 3000
                self._task = asyncio.get_running_loop().create_task(self._run())
        elif cmd == "stop":
            self._halt()
        elif cmd in ("fmt", "rate", "gain") and arg.isdigit():
            self.cfg[cmd] = int(arg)
        elif cmd in ("test", "short") and arg in ("on", "off"):
            self.cfg["mux"] = "normal" if arg == "off" else cmd
        elif cmd == "leadoff" and arg in ("on", "off"):
            self.cfg["leadoff"] = int(arg == "on")
        elif cmd == "rld" and arg:
            self.cfg["rld"] = int(arg, 0)
        elif cmd not in ("status", "marker"):
            ok = False
        self.last = f"{'ok' if ok else 'err'}:{line[:19]}"

    async def read_gatt_char(self, uuid):
        st = "stream" if self.streaming else ("ready" if self.awake else "sleep")
        rate = self.cfg["rate"] if self.cfg["fmt"] == 24 else 2000
        s = (f"fw=c0.5-sim st={st} chg=0 vbat={self.vbat} low=0 ads=0x92 verr=0 fmt={self.cfg['fmt']} "
             f"rate={rate} out={rate} gain={self.cfg['gain']} hp=0 mux={self.cfg['mux']} loff={self.cfg['leadoff']} "
             f"rld=0x{self.cfg['rld']:02x}/0x{self.cfg['rld']:02x} imu=1 mtu=247 phy=2M dle=251 ci=7.50 "
             f"ovr=0 drop=0 serr=0 last={self.last}")
        return s.encode()

    def _halt(self):
        self.streaming = False
        if self._task:
            self._task.cancel()
            self._task = None

    def _emit(self, pkt: bytes):
        if self._data_cb:
            self._data_cb(None, bytearray(pkt))

    async def _run(self):
        rate = self.cfg["rate"] if self.cfg["fmt"] == 24 else 2000
        gain = self.cfg["gain"]
        lsb = lsb_volts(gain)
        names = list(self.TEMPLATES)
        t0 = time.monotonic()
        imu_acc = 0.0
        last_diag = 0
        per_pkt = 9
        try:
            while self.streaming:
                await asyncio.sleep(0.01)
                due = int((time.monotonic() - t0) * rate) - self.sample
                if due <= 0:
                    continue
                n = min(due, rate)  # never more than 1 s per tick
                s0 = self.sample
                t = (s0 + np.arange(n)) / rate
                pod = self.rng.normal(0.0, 2.5e-6, size=(n, NUM_CH))
                hum = np.full(NUM_CH, 6e-6)
                if (s0 // rate) % 60 >= 40:  # pod 6 "lifts" for 20 s every minute: exercises contact warnings
                    hum[5] = 320e-6
                pod += np.sin(2 * np.pi * 50.0 * t)[:, None] * hum
                pod += 40e-6 * np.sin(2 * np.pi * 0.07 * t)[:, None]  # slow electrode DC drift
                imu_need = imu_acc + n * IMU_FS / rate
                k = int(imu_need)
                imu_acc = imu_need - k
                imu_dt = np.linspace(0, n - 1, k).astype(np.int64) if k else np.zeros(0, np.int64)
                acc = np.zeros((k, 3)) + [0.0, 0.0, 1.0] + self.rng.normal(0, 0.004, size=(k, 3))
                gyr = self.rng.normal(0, 0.35, size=(k, 3)) + [0.4, -0.3, 0.2]
                # Scheduled gesture bursts so the traces, ring and timeline have something to show
                if self._burst is None and s0 >= self._next_burst:
                    cls = names[int(self.rng.integers(len(names)))]
                    dur = 0.12 if CLASS_BY_NAME[cls].kind == "timeframe" else 1.3
                    self._burst = (cls, s0, s0 + int(dur * rate))
                if self._burst:
                    cls, b0, b1 = self._burst
                    m = (s0 + np.arange(n) >= b0) & (s0 + np.arange(n) < b1)
                    amp = np.array(self.TEMPLATES[cls]) * 1e-6
                    pod[m] += self.rng.normal(0.0, 1.0, size=(int(m.sum()), NUM_CH)) * amp
                    if k:
                        im = (s0 + imu_dt >= b0) & (s0 + imu_dt < b1)
                        ph = 2 * np.pi * (s0 + imu_dt[im] - b0) / max(1, b1 - b0)
                        if cls == "three_pinch":
                            gyr[im, 0] -= 70.0 * np.sin(ph)
                        elif cls == "index_press":
                            acc[im, 0] -= 0.15 * np.sin(ph)
                        elif cls in ("all_press", "pen_draw", "pen_hover"):
                            acc[im, 1] += 0.12 * np.sin(ph)
                            acc[im, 0] -= 0.06 * np.sin(2 * ph)
                        else:
                            acc[im, 2] += 0.5 * (ph < 0.6)
                    if s0 + n >= b1:
                        self._burst = None
                        self._next_burst = s0 + n + int(self.rng.uniform(1.5, 3.5) * rate)
                ads = np.zeros_like(pod)
                ads[:, _POD_CH] = pod * _POD_SIGN
                codes = np.clip(np.round(ads / lsb), -(1 << 23), (1 << 23) - 1).astype(np.int64)
                for a in range(0, n, per_pkt):
                    self.seq += 1
                    blk = codes[a:a + per_pkt]
                    if self.cfg["fmt"] == 24:
                        self._emit(build_packet(self.seq, s0 + a, T_I24, blk, gain=gain, rate4k=rate == 4000))
                    else:
                        cnt = np.clip(np.round(ads[a:a + per_pkt] / 0.25e-6), -32768, 32767).astype(np.int16)
                        self._emit(build_packet(self.seq, s0 + a, T_I16, cnt, gain=gain, hp=20))
                if k:
                    rows = np.column_stack([
                        imu_dt, np.clip(gyr / IMU_DPS_PER_LSB, -32768, 32767), np.clip(acc / IMU_G_PER_LSB, -32768, 32767)])
                    for a in range(0, k, 8):
                        self.seq += 1
                        blk = rows[a:a + 8].copy()
                        base = s0 + int(blk[0, 0])
                        blk[:, 0] -= blk[0, 0]
                        self._emit(build_packet(self.seq, base, T_IMU, np.round(blk).astype(np.int64)))
                self.sample = s0 + n
                if self.sample - last_diag >= rate:
                    last_diag = self.sample
                    self.seq += 1
                    dc = (np.array([12, -8, 30, 5, -20, 14, 3, -11]) * 1e-3 / lsb).astype(np.int64)
                    self._emit(build_packet(self.seq, self.sample, T_DIAG, gain=gain,
                                            diag={"dc": dc, "vbat_mv": self.vbat, "rld_cfg": self.cfg["rld"],
                                                  "rld_active": self.cfg["rld"]}))
        except asyncio.CancelledError:
            pass


class LiveHub:
    def __init__(self, args):
        self.args = args
        self.loop = None
        self._loop_tid = None
        self._tasks = set()
        self.clients = set()
        self.ble_client = None
        self.ble_addr = args.address
        self.ble_rssi = None
        self.ble_state = "disconnected"  # disconnected | scanning | connecting | connected | streaming | replay
        self.busy = None                 # label of the BLE operation in progress (UI spinner), else None
        self.status = {}
        self.dsp = RealtimeDSP(2000.0)
        self.rate = 2000
        self.settings = {"fmt": 24, "rate": 2000, "gain": 6, "mode": "normal", "leadoff": "off",
                         "rld": "0x0f", "filter": "emg", "notch": 50}
        # plain .npz recording (Record button)
        self.recording = False
        self.recorder = None
        self.rec_path = None
        self.rec_meta = None
        # labelled capture session (Capture & Train)
        self.capture = None
        # synchronized sandbox review session (Drawing Sandbox: signals + FSM + board video + mic)
        self.review = None
        self.review_job = {"running": False, "review_id": None, "stage": "idle", "result": None, "error": None}
        self.runtime = MLRuntime(emg_fs=2000.0, mains_hz=50.0)
        # Auto-load the newest compatible v2 model so Sandbox is ready immediately on launch
        for m in self.runtime.list_models():
            try:
                self.runtime.load_model(m["model_id"])
                break
            except Exception:
                continue
        self.typing_capture = None
        self.typing_runtime = TypingRuntime(emg_fs=2000.0, mains_hz=50.0)
        for m in self.typing_runtime.list_models():
            try:
                self.typing_runtime.load_model(m["model_id"])
                break
            except Exception:
                continue
        self.drone_capture = None
        self.drone_runtime = DroneRuntime(emg_fs=2000.0, mains_hz=50.0)
        for m in self.drone_runtime.list_models():
            try:
                self.drone_runtime.load_model(m["model_id"])
                break
            except Exception:
                continue
        self.ml_error = None
        # stream bookkeeping
        self.clock = MarkerClock()
        self.epoch = 0
        self.sample_count = 0
        self.missed_samples = 0
        self.next_sample = None
        self.last_sample = None
        self.bad_packets = 0
        self._seen_pkts = collections.deque(maxlen=16)
        self.last_diag = None
        self.psd_ring = np.zeros((2048, NUM_CH), dtype=np.float32)
        self.psd_pos = 0
        self.psd_filled = 0
        self.emg_pending, self.emg_first = [], 0
        self.imu_pending, self.imu_first = [], 0
        self.infer_pending = []
        self.typing_pending = []
        self.drone_pending = []
        self._ble_lock = asyncio.Lock()
        self._expect_disconnect = False
        self._replay_task = None
        self._replay_path = None
        self._last_psd_t = 0.0
        self._last_status_poll = 0.0

    # ------------------------------------------------------------------ plumbing
    def spawn(self, coro):
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)

        def _done(task):
            self._tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                e = task.exception()
                traceback.print_exception(type(e), e, e.__traceback__)
                self.toast("err", f"Internal error: {e}")
        t.add_done_callback(_done)
        return t

    def toast(self, level, msg):
        self.spawn(self.broadcast_json({"type": "toast", "level": level, "msg": msg}))

    def push_state(self):
        self.spawn(self.broadcast_json(self.state_snapshot()))

    async def broadcast_json(self, obj):
        if self.clients:
            await self._broadcast(dumps(obj), False)

    async def broadcast_bytes(self, payload: bytes):
        if self.clients:
            await self._broadcast(payload, True)

    async def _broadcast(self, data, binary):
        dead = []
        for ws in list(self.clients):
            try:
                await (ws.send_bytes(data) if binary else ws.send_str(data))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def connected(self):
        return self.ble_client is not None and self.ble_client.is_connected

    def band_st(self):
        return self.status.get("st") if self.connected() else None

    def state_snapshot(self):
        return {
            "type": "state", "ble_state": self.ble_state, "busy": self.busy, "st": self.band_st(),
            "sim": bool(self.args.sim), "address": self.ble_addr, "rssi": self.ble_rssi, "rate": self.rate,
            "status": self.status, "settings": self.settings, "recording": self.recording,
            "rec_path": str(self.rec_path) if self.rec_path else None,
            "rec_samples": self.recorder.n if self.recorder else 0,
            "capturing": self.capture is not None, "replay_path": self._replay_path,
            "review_recording": self.review is not None,
            "review_id": self.review.rid if self.review else None,
            "review_job": self.review_job,
            "samples": self.sample_count, "missed_samples": self.missed_samples, "diag": self.last_diag,
            "epoch": self.epoch, "inference_enabled": self.runtime.inference_enabled,
        }

    def capture_snapshot(self):
        if self.capture:
            return self.capture.snapshot()
        return {"type": "capture", "active": False}

    def ml_status(self):
        snap = self.runtime.status_snapshot()
        snap["type"] = "ml"
        snap["tracker_defaults"] = TrackerConfig().to_dict()
        snap["fsm_defaults"] = FSMConfig().to_dict()
        snap["heading_locked"] = bool(self.runtime.tracker.heading_locked)
        snap["error"] = self.ml_error
        return snap

    # ------------------------------------------------------------------ stream ingest
    def reset_display(self, reason):
        """Drop queued traces and bump the epoch so every client clears its rings before new data."""
        self.epoch = (self.epoch + 1) & 0xFFFF
        self.emg_pending.clear()
        self.imu_pending.clear()
        self.infer_pending.clear()
        self.psd_filled = 0
        self.spawn(self.broadcast_json({"type": "clear", "epoch": self.epoch, "reason": reason}))

    def reset_stream_state(self, reason):
        self.sample_count = 0
        self.missed_samples = 0
        self.next_sample = None
        self.last_sample = None
        self.clock = MarkerClock()
        self.dsp.reset()
        self.runtime.reset_stream(emg_fs=float(self.rate), mains_hz=float(self.settings["notch"] or 50.0))
        self.reset_display(reason)

    def _psd_push(self, uv):
        ring, n, size = self.psd_ring, len(uv), len(self.psd_ring)
        if n >= size:
            ring[:] = uv[-size:]
            self.psd_pos = 0
        else:
            end = self.psd_pos + n
            if end <= size:
                ring[self.psd_pos:end] = uv
            else:
                k = size - self.psd_pos
                ring[self.psd_pos:] = uv[:k]
                ring[:n - k] = uv[k:]
            self.psd_pos = end % size
        self.psd_filled = min(size, self.psd_filled + n)

    def _queue_emg(self, arr, first):
        if not self.emg_pending:
            self.emg_first = int(first)
        self.emg_pending.append(arr)

    def ingest_emg(self, volts, s0, rate, flags=0):
        """Pod-order EMG volts [n, 8] starting at hardware sample s0 -> display, PSD, ML runtime."""
        n = len(volts)
        if rate != self.rate:
            self.rate = rate
            self.dsp.configure(fs=rate)
            self.reset_stream_state("rate change")
        if self.next_sample is not None:
            gap = s0 - self.next_sample
            if gap > 0:
                self.missed_samples += gap
                if gap <= MAX_GAP_FILL:
                    self._queue_emg(np.full((gap, NUM_CH), np.nan, np.float32), self.next_sample)
                else:
                    self.reset_display("gap")
            elif gap < 0:
                self.reset_display("restart")
        self.next_sample = s0 + n
        self.last_sample = s0 + n - 1
        self.sample_count += n
        uv = self.dsp.process(volts)
        self._queue_emg(uv, s0)
        self._psd_push(uv)
        self.clock.update(time.monotonic(), s0 + n, rate)
        if flags & F_MARKER:
            self.spawn(self.broadcast_json({"type": "marker", "sample": int(s0), "src": "button"}))
        try:  # always: the contact-quality monitor needs raw EMG even with inference off
            outs = self.runtime.push_emg(volts, int(s0))
            if outs:
                if self.review is not None:
                    c_ov = self.runtime.contact_snapshot().get("overall", "unknown")
                    self.review.append_fsm_frames(outs, c_ov)
                self.infer_pending.extend(outs)
            t_outs = self.typing_runtime.push_emg(volts, int(s0))
            if t_outs:
                self.typing_pending.extend(t_outs)
            d_outs = self.drone_runtime.push_emg(volts, int(s0))
            if d_outs:
                self.drone_pending.extend(d_outs)
        except Exception as e:  # never kill the BLE callback
            self._ml_fail(e)

    def ingest_imu(self, rows, samples):
        if not self.imu_pending:
            self.imu_first = int(samples[0])
        self.imu_pending.append(np.asarray(rows, np.float32))
        try:
            self.runtime.push_imu(rows, samples)
            self.typing_runtime.push_imu(rows, samples)
            self.drone_runtime.push_imu(rows, samples)
        except Exception as e:
            self._ml_fail(e)

    def _ml_fail(self, e):
        msg = f"{type(e).__name__}: {e}"
        was = self.runtime.inference_enabled
        self.runtime.inference_enabled = False
        if msg != self.ml_error or was:  # report each distinct failure once
            self.ml_error = msg
            traceback.print_exc()
            self.toast("err", f"ML runtime error{' — live inference stopped' if was else ''}: {msg}")
            self.spawn(self.broadcast_json(self.ml_status()))

    def on_notify(self, _sender, data):
        if threading.get_ident() == self._loop_tid:
            self.handle_packet(bytes(data))
        else:
            self.loop.call_soon_threadsafe(self.handle_packet, bytes(data))

    def handle_packet(self, raw: bytes):
        p = parse_packet(raw)
        if p is None:
            self.bad_packets += 1
            return
        # Guard against BlueZ/bleak firing duplicate GATT notifications after reconnect
        pkt_key = (p["type"], p["seq"], p["sample"])
        if pkt_key in self._seen_pkts:
            return
        self._seen_pkts.append(pkt_key)
        if self.recording and self.recorder is not None:
            self.recorder.add(p)
        if self.capture is not None:
            self.capture.recorder.add(p)
        if self.typing_capture is not None:
            self.typing_capture.recorder.add(p)
        if self.drone_capture is not None:
            self.drone_capture.recorder.add(p)
        if self.review is not None:
            self.review.recorder.add(p)
        q = to_pods(p)
        typ = q["type"]
        if typ == T_DIAG:
            self.last_diag = {
                "dc_mv": [round(float(v) * 1e3, 2) for v in q["dc"]],
                "loff_p": int(q["loff_p"]), "loff_n": int(q["loff_n"]), "rail": int(q["rail"]),
                "clip": int(q["clip"]), "rld_cfg": int(q["rld_cfg"]), "rld_active": int(q["rld_active"]),
                "vbat_mv": int(q["vbat_mv"]), "overruns": int(q["overruns"]), "drops": int(q["drops"]),
            }
            try:
                self.runtime.push_diag(self.last_diag)
            except Exception as e:
                self._ml_fail(e)
        elif typ == T_IMU:
            self.ingest_imu(q["imu"], q["imu_sample"])
        elif typ in (T_I16, T_I24):
            self.ingest_emg(q["volts"], int(q["sample"]), int(q["rate"]), q["flags"])

    async def flush_loop(self):
        """Batched EMG/IMU binary frames + inference at ~30 Hz, telemetry/FFT at 4 Hz."""
        while True:
            await asyncio.sleep(0.033)
            try:
                await self._flush_once()
            except Exception:
                traceback.print_exc()

    async def _flush_once(self):
        cap = self.capture
        if cap and time.monotonic() - cap.last_ckpt >= self.args.checkpoint_s and cap.ckpt_future is None:
            self._checkpoint(cap)
        if self.connected() and time.monotonic() - self._last_status_poll > (8.0 if self.ble_state == "streaming" else 3.0):
            self._last_status_poll = time.monotonic()
            self.spawn(self.poll_status())
        if not self.clients:
            self.emg_pending.clear()
            self.imu_pending.clear()
            self.infer_pending.clear()
            self.typing_pending.clear()
            self.drone_pending.clear()
            return
        if self.emg_pending:
            arr = np.concatenate(self.emg_pending, axis=0).astype("<f4", copy=False)
            self.emg_pending.clear()
            for a in range(0, len(arr), 60000):  # u16 row count
                blk = arr[a:a + 60000]
                hdr = FRAME_HDR.pack(FRAME_EMG, 0, len(blk), int(self.rate), self.epoch, (self.emg_first + a) & 0xFFFFFFFF)
                await self.broadcast_bytes(hdr + blk.tobytes())
        if self.imu_pending:
            iarr = np.concatenate(self.imu_pending, axis=0).astype("<f4", copy=False)
            self.imu_pending.clear()
            hdr = FRAME_HDR.pack(FRAME_IMU, 0, len(iarr), int(IMU_FS), self.epoch, self.imu_first & 0xFFFFFFFF)
            await self.broadcast_bytes(hdr + iarr.tobytes())
        if self.infer_pending:
            frames, self.infer_pending = self.infer_pending, []
            await self.broadcast_json({"type": "inference", "frames": frames})
        if self.typing_pending:
            tframes, self.typing_pending = self.typing_pending, []
            await self.broadcast_json({"type": "typing_frames", "frames": tframes})
        if self.drone_pending:
            dframes, self.drone_pending = self.drone_pending, []
            await self.broadcast_json({"type": "drone_frames", "frames": dframes})

        now = time.monotonic()
        if now - self._last_psd_t < 0.25:
            return
        self._last_psd_t = now
        payload = {
            "type": "telemetry", "ble_state": self.ble_state, "st": self.band_st(), "rssi": self.ble_rssi,
            "samples": self.sample_count, "missed_samples": self.missed_samples, "last_sample": self.last_sample,
            "diag": self.last_diag, "recording": self.recording,
            "rec_samples": self.recorder.n if self.recorder else 0, "rate": self.rate,
        }
        if cap:
            payload["capture"] = cap.stats()
        if self.ble_state in ("streaming", "replay") and self.sample_count > 0:
            try:
                payload["contact"] = self.runtime.contact_snapshot()
            except Exception as e:
                self._ml_fail(e)
        if self.psd_filled >= 512:
            nseg = 1024 if self.psd_filled >= 1024 else 512
            idx = (np.arange(nseg) + self.psd_pos - nseg) % len(self.psd_ring)
            seg = self.psd_ring[idx]
            rms = np.sqrt(np.mean(seg ** 2, axis=0))
            f, pxx = signal.welch(seg, fs=self.rate, nperseg=min(512, nseg), axis=0)
            mask = f <= 500.0
            asd = np.sqrt(pxx[mask])
            step = max(1, len(f[mask]) // 128)
            payload["rms_uv"] = [round(float(v), 2) for v in rms]
            payload["fft_f"] = [round(float(v), 1) for v in f[mask][::step]]
            payload["fft_asd"] = [[round(float(v), 3) for v in asd[::step, c]] for c in range(NUM_CH)]
        await self.broadcast_json(payload)

    # ------------------------------------------------------------------ BLE
    async def _send_ble_cmd(self, cmd: str, wait=0.3):
        if not self.connected():
            raise ConnectionError("band not connected")
        await self.ble_client.write_gatt_char(CTRL_UUID, cmd.encode(), response=True)
        await asyncio.sleep(wait)
        await self._read_status()
        return self.status

    async def _read_status(self):
        raw = (await self.ble_client.read_gatt_char(STATUS_UUID)).decode("ascii", "replace")
        self.status = parse_status(raw)

    async def poll_status(self):
        """Periodic status refresh (battery, charger, auto-sleep after 2 min idle) when no command is running."""
        if self._ble_lock.locked() or not self.connected():
            return
        try:
            prev = (self.status.get("st"), self.status.get("chg"))
            await self._read_status()
            if self.ble_state == "streaming" and self.status.get("st") != "stream":
                self.ble_state = "connected"
                await self._finalize_all("band stopped streaming")
            if (self.status.get("st"), self.status.get("chg")) != prev:
                self.push_state()
        except Exception:
            pass

    def _set_busy(self, label):
        self.busy = label
        self.push_state()

    async def _scan(self):
        from bleak import BleakScanner

        found = {}

        def cb(d, adv):
            if found:
                return
            nm = adv.local_name or d.name or ""
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            if (self.args.address and d.address.upper() == self.args.address.upper()) or (
                    not self.args.address and (nm == self.args.name or SVC_UUID in uuids)):
                found["dev"] = d
                if adv.rssi is not None and adv.rssi != -127:
                    found["rssi"] = adv.rssi

        kw = {"adapter": self.args.adapter} if self.args.adapter else {}
        scanner = BleakScanner(detection_callback=cb, scanning_mode="active", **kw)
        await scanner.start()
        try:
            t0 = time.monotonic()
            while not found and time.monotonic() - t0 < 8.0:
                await asyncio.sleep(0.1)
        finally:
            await scanner.stop()
        return found.get("dev"), found.get("rssi")

    def _on_ble_disconnected(self, client):
        """bleak callback (may run on another thread on some backends)."""
        self.loop.call_soon_threadsafe(self._handle_ble_lost, client)

    def _handle_ble_lost(self, client):
        if self.ble_client is not None and client is not self.ble_client:
            return  # stale callback from an older client
        intentional = self._expect_disconnect
        self.ble_client = None
        self.ble_state = "disconnected"
        self.status = dict(self.status, st=None)
        if not intentional:
            had = self.capture is not None or self.typing_capture is not None or self.recording
            self.toast("warn", "BLE link lost" + (" — saving the active recording…" if had else "") +
                       " Click ⚡ Wake to reconnect.")
            self.spawn(self._finalize_all("BLE link lost"))
        self.push_state()

    async def _finalize_all(self, reason):
        if self.capture is not None:
            await self.stop_capture(reason)
        if self.typing_capture is not None:
            await self.stop_typing_capture(reason)   # no data is coming: do not keep labelling against an extrapolated clock
        if self.drone_capture is not None:
            await self.stop_drone_capture(reason)
        if self.review is not None:
            await self.stop_review(reason=reason)
        if self.recording:
            await self._stop_record()

    async def connect_ble(self, wake=False):
        if self._ble_lock.locked():
            self.toast("info", f"Busy ({self.busy or 'BLE'}) — please wait.")
            return
        async with self._ble_lock:
            try:
                if self.connected():
                    if wake:
                        await self._wake_and_start_unlocked()
                    return
                if self._replay_task and not self._replay_task.done():
                    await self._stop_replay_unlocked()
                self.ble_state = "scanning"
                self._set_busy("Scanning…")
                if self.args.sim:
                    await asyncio.sleep(0.4)
                    client = SimBand(disconnected_callback=self._on_ble_disconnected)
                    self.ble_addr, self.ble_rssi = client.address, -48
                else:
                    try:
                        dev, rssi = await self._scan()
                    except Exception as e:
                        self.ble_state = "disconnected"
                        self.toast("err", f"BLE scan failed: {e} (is Bluetooth on?)")
                        return
                    if dev is None:
                        self.ble_state = "disconnected"
                        self.toast("warn", "Band not found — check its battery and BLE range, then click ⚡ Wake again.")
                        return
                    from bleak import BleakClient
                    self.ble_addr = dev.address
                    if rssi is not None:
                        self.ble_rssi = rssi
                    kw = {"adapter": self.args.adapter} if self.args.adapter else {}
                    client = BleakClient(dev, disconnected_callback=self._on_ble_disconnected, timeout=15.0, **kw)
                self.ble_state = "connecting"
                self._set_busy("Connecting…")
                try:
                    await client.connect()
                except Exception as e:
                    self.ble_state = "disconnected"
                    self.toast("err", f"Connect failed: {e}")
                    return
                self._expect_disconnect = False
                self.ble_client = client
                self.ble_state = "connected"
                await asyncio.sleep(0.5)  # PHY / DLE negotiation
                await self._read_status()
                await client.start_notify(DATA_UUID, self.on_notify)
                self._last_status_poll = time.monotonic()
                if self.status.get("st") == "stream":
                    self.ble_state = "streaming"  # band was left streaming by a previous session
                    self.reset_stream_state("reconnect")
                if wake:
                    await self._wake_and_start_unlocked()
                else:
                    self.toast("ok", f"Connected — band is {self.status.get('st', '?')}"
                               + (" (low-power standby). Click ⚡ Wake to stream." if self.status.get("st") == "sleep" else "."))
            except Exception as e:
                traceback.print_exc()
                self.toast("err", f"BLE error: {e}")
            finally:
                self.busy = None
                self.push_state()

    async def _wake_and_start_unlocked(self):
        if not self.connected():
            return
        self._set_busy("Waking…")
        await self._apply_and_start_unlocked(wake=True)

    def _hw_cmds(self, keys):
        s = self.settings
        cmds = []
        if "fmt" in keys:
            cmds.append(f"fmt {s['fmt']}")
        if "rate" in keys and int(s["fmt"]) == 24:
            cmds.append(f"rate {s['rate']}")
        if "gain" in keys:
            cmds.append(f"gain {s['gain']}")
        if "rld" in keys:
            cmds.append(f"rld {s['rld']}")
        if "leadoff" in keys:
            cmds.append(f"leadoff {s['leadoff']}")
        if "mode" in keys:
            cmds.append({"test": "test on", "short": "short on"}.get(s["mode"], "short off"))
        return cmds

    async def _apply_and_start_unlocked(self, wake=False):
        """Wake the AFE if needed, write every setting, (re)start streaming and reset all stream state."""
        if not self.connected():
            return
        s = self.settings
        if wake or self.status.get("st") == "sleep":
            await self._send_ble_cmd("wake", 0.9)  # ADS1298 power-up ~0.6 s
            if self.status.get("st") == "sleep":
                why = " (charger connected: AFE interlock)" if self.status.get("chg") == "1" else ""
                self.toast("err", f"Band refused to wake{why} — last={self.status.get('last', '?')}")
                return
        self._set_busy("Configuring…")
        await self._send_ble_cmd("stop", 0.15)
        for c in self._hw_cmds(HW_KEYS):
            await self._send_ble_cmd(c, 0.12)
        self.rate = int(s["rate"]) if int(s["fmt"]) == 24 else 2000
        self.dsp.configure(fs=self.rate, filter_mode=s["filter"], notch_hz=float(s["notch"]))
        self.reset_stream_state("stream start")
        await self._send_ble_cmd("start", 0.4)
        if self.status.get("st") == "stream":
            self.ble_state = "streaming"
            self.toast("ok", "Band awake & streaming.")
        else:
            self.ble_state = "connected"
            why = " (charger connected: AFE interlock)" if self.status.get("chg") == "1" else ""
            self.toast("err", f"Band did not start streaming{why} — last={self.status.get('last', '?')}")

    async def _guarded(self, label, coro_fn):
        if self._ble_lock.locked():
            self.toast("info", f"Busy ({self.busy or 'BLE'}) — please wait.")
            return
        async with self._ble_lock:
            try:
                self._set_busy(label)
                await coro_fn()
            except Exception as e:
                traceback.print_exc()
                self.toast("err", f"{label.rstrip('…')} failed: {e}")
            finally:
                self.busy = None
                self.push_state()

    async def wake_band(self):
        """Scan/connect if needed, send `wake`, apply settings and start streaming."""
        if not self.connected():
            await self.connect_ble(wake=True)
            return
        await self._guarded("Waking…", lambda: self._apply_and_start_unlocked(wake=True))

    async def start_stream(self):
        if not self.connected():
            self.toast("warn", "Not connected — click ⚡ Wake or Connect first.")
            return
        await self._guarded("Starting…", self._apply_and_start_unlocked)

    async def stop_stream(self):
        async def _stop():
            await self._finalize_all("stream stopped")
            if self.connected():
                await self._send_ble_cmd("stop", 0.25)
                self.ble_state = "connected"
        await self._guarded("Stopping…", _stop)

    async def _disconnect_unlocked(self, cmd):
        await self._finalize_all("disconnect")
        if self.connected():
            try:
                await self._send_ble_cmd(cmd, 0.25)
            except Exception:
                pass
            self._expect_disconnect = True
            try:
                await self.ble_client.disconnect()
            except Exception:
                pass
        self.ble_client = None
        self.ble_state = "disconnected"

    async def sleep_band(self):
        async def _sleep():
            await self._disconnect_unlocked("sleep")
            self.toast("info", "Band in low-power BLE standby (~50 µA). Click ⚡ Wake anytime to reconnect.")
        await self._guarded("Sleeping…", _sleep)

    async def disconnect_ble(self):
        await self._guarded("Disconnecting…", lambda: self._disconnect_unlocked("stop"))

    async def update_settings(self, patch: dict):
        clean = {}
        for k, v in (patch or {}).items():
            if k not in SETTINGS_ALLOWED:
                continue
            if k in ("fmt", "rate", "gain", "notch"):
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    continue
            if v in SETTINGS_ALLOWED[k]:
                clean[k] = v
        changed = {k for k, v in clean.items() if v != self.settings.get(k)}
        hw = [k for k in HW_KEYS if k in changed]
        if hw and self.capture is not None:
            self.toast("warn", "Hardware settings are locked while a capture session is recording.")
            self.push_state()
            return
        self.settings.update(clean)
        if self.dsp.configure(filter_mode=self.settings["filter"], notch_hz=float(self.settings["notch"])):
            self.reset_display("filter change")
        if "notch" in changed:
            self.runtime.reset_stream(mains_hz=float(self.settings["notch"] or 50.0))
        if hw and self.connected():
            async def _apply():
                if self.ble_state == "streaming":
                    await self._apply_and_start_unlocked()
                else:
                    for c in self._hw_cmds(hw):
                        await self._send_ble_cmd(c, 0.12)
                    self.toast("ok", "Settings written to the band (applied on next start).")
            await self._guarded("Applying…", _apply)
        else:
            self.push_state()

    # ------------------------------------------------------------------ plain recording
    async def toggle_record(self):
        if self.recording:
            await self._stop_record()
        elif self.ble_state != "streaming":
            self.toast("warn", "Start streaming before recording (⚡ Wake or Start).")
        else:
            try:
                RECORDINGS_DIR.mkdir(exist_ok=True)
            except OSError as e:
                self.toast("err", f"Cannot create {RECORDINGS_DIR}: {e}")
                return
            self.rec_path = RECORDINGS_DIR / datetime.datetime.now().strftime("neurband_%Y%m%d_%H%M%S.npz")
            self.recorder = Recorder(mains=float(self.settings["notch"] or 50.0))
            self.rec_meta = {"transport": "sim" if self.args.sim else "ble", "mode": self.settings["mode"],
                             "fmt": self.settings["fmt"], "mains": float(self.settings["notch"] or 50.0),
                             "started": now_iso(), "status_start": dict(self.status)}
            self.recording = True
            self.toast("info", f"Recording to {self.rec_path.name}")
        self.push_state()

    async def _stop_record(self):
        rec, path, meta = self.recorder, self.rec_path, self.rec_meta
        self.recording = False
        self.recorder = None
        if rec is None or path is None:
            return
        meta["status_end"] = dict(self.status)
        try:
            ok = await self.loop.run_in_executor(None, save_stream_atomic, rec, path, meta)
            if ok:
                self.toast("ok", f"Saved {rec.n} samples ({rec.n / (rec.rate or 2000):.1f} s) to {path.name}")
            else:
                self.toast("warn", "Nothing recorded — no EMG samples arrived.")
        except Exception as e:
            traceback.print_exc()
            self.toast("err", f"Failed to save recording: {e}")
        self.push_state()

    # ------------------------------------------------------------------ capture sessions
    async def start_capture(self, donning_id, notes):
        if self.capture is not None:
            self.toast("info", "A capture session is already recording.")
            return
        if self.ble_state != "streaming":
            self.toast("warn", "Wake the band and start streaming before starting a capture session.")
            return
        donning_id = (donning_id or "donning_1").strip()[:32] or "donning_1"
        try:
            sid, sdir = self.runtime.sessions.create_session_dir(donning_id)
        except OSError as e:
            self.toast("err", f"Cannot create session folder: {e}")
            return
        cap = CaptureSession(self, sid, sdir, donning_id, (notes or "")[:2000])
        self.capture = cap
        if cap.save_labels():
            self.toast("ok", f"Capture session {sid} started — hold a gesture key while performing it.")
        await self.broadcast_json(cap.snapshot())
        self.push_state()

    def _checkpoint(self, cap):
        if cap.recorder.n == 0:
            cap.last_ckpt = time.monotonic()
            return
        snap = snapshot_recorder(cap.recorder)
        meta = dict(cap.meta, checkpoint=now_iso())
        cap.save_labels()

        def _done(fut):
            cap.ckpt_future = None
            cap.last_ckpt = time.monotonic()
            if fut.exception() is not None:
                self.toast("err", f"Session checkpoint failed: {fut.exception()}")
        cap.ckpt_future = self.loop.run_in_executor(None, save_stream_atomic, snap, cap.sdir / "stream.npz", meta)
        cap.ckpt_future.add_done_callback(_done)

    async def stop_capture(self, reason="stopped"):
        cap = self.capture
        if cap is None:
            return
        self.capture = None  # detach first: no more packets go into this recorder
        if cap.active:
            sp = cap.close_span(None)
            if sp:
                await self.broadcast_json({"type": "span", "op": "close", "span": sp, **cap.stats()})
        if cap.ckpt_future is not None:
            try:
                await cap.ckpt_future
            except Exception:
                pass
        meta = dict(cap.meta, ended=now_iso(), status_end=dict(self.status), end_reason=reason)
        dur = cap.duration_s()
        try:
            ok = await self.loop.run_in_executor(None, save_stream_atomic, cap.recorder, cap.sdir / "stream.npz", meta)
            cap.save_labels()
            if ok:
                n_sp = sum(1 for s in cap.doc["spans"] if not s.get("discarded"))
                self.toast("ok", f"Session {cap.sid} saved: {dur / 60:.1f} min, {n_sp} spans ({reason}).")
            else:
                self.toast("warn", f"Session {cap.sid}: no EMG recorded, nothing saved.")
        except Exception as e:
            traceback.print_exc()
            rescue = RECORDINGS_DIR / f"{cap.sid}_rescue.npz"
            try:
                RECORDINGS_DIR.mkdir(exist_ok=True)
                await self.loop.run_in_executor(None, save_stream_atomic, cap.recorder, rescue, meta)
                self.toast("err", f"Session save failed ({e}); rescued stream to {rescue}")
            except Exception as e2:
                self.toast("err", f"Session save FAILED: {e} / rescue failed: {e2}")
        await self.broadcast_json({"type": "capture", "active": False, "ended": cap.sid, "reason": reason})
        await self.broadcast_json({"type": "sessions_changed"})
        self.push_state()

    async def capture_action(self, act, data):
        cap = self.capture
        if cap is None:
            if act in ("label_down", "marker", "invalidate"):
                self.toast("warn", "Start a capture session first (Capture tab → Start Session).")
            return
        sp, op = None, None
        if act == "label_down":
            label = data.get("gesture")
            if label not in CLASS_BY_NAME or label == "rest":
                return
            source = data.get("source") if data.get("source") in ("keybind", "guided") else "keybind"
            prev = cap.active
            sp = cap.open_span(label, source)
            if sp is None:
                self.toast("warn", "No samples received yet — is the band streaming?")
                return
            if prev is not None and prev is not sp:
                await self.broadcast_json({"type": "span", "op": "close", "span": prev, **cap.stats()})
            op = "open"
        elif act == "label_up":
            sp, op = cap.close_span(data.get("gesture")), "close"
        elif act in ("label_undo", "label_cancel"):
            sp, op = cap.undo(), "discard"
            if sp is None:
                self.toast("info", "Nothing to undo.")
                return
        elif act == "invalidate":
            inv, changed = cap.invalidate_recent()
            if inv is None:
                self.toast("warn", "No samples received yet — nothing to invalidate.")
                return
            await self.broadcast_json({"type": "invalid", "inv": inv, "spans": changed, **cap.stats()})
            return
        elif act == "span_discard":
            sp = cap.set_discarded(data.get("span_id"), bool(data.get("discarded", True)))
            op = "discard" if sp and sp["discarded"] else "restore"
        elif act == "marker":
            s = cap.marker()
            if s is not None:
                await self.broadcast_json({"type": "marker", "sample": s, "src": "soft"})
            return
        if sp is not None:
            await self.broadcast_json({"type": "span", "op": op, "span": sp, **cap.stats()})

    # ------------------------------------------------------------------ replay
    async def start_replay(self, path):
        if self.connected():
            self.toast("warn", "Disconnect the band before starting a replay.")
            return
        if self.capture is not None:
            await self.stop_capture("replay")
        await self._stop_replay_unlocked()
        try:
            with np.load(path, allow_pickle=True) as d:
                emg = np.asarray(d["emg"], np.float32)
                meta = json.loads(str(d["meta"])) if "meta" in d else {}
                imu = np.asarray(d["imu"], np.float32) if "imu" in d else None
        except Exception as e:
            self.toast("err", f"Cannot open replay {path}: {e}")
            return
        if len(emg) < 10:
            self.toast("err", "Replay file holds no EMG.")
            return
        rate = int(meta.get("rate", 2000))
        self.rate = rate
        self.dsp.configure(fs=rate, filter_mode=self.settings["filter"], notch_hz=float(self.settings["notch"]))
        self.ble_state = "replay"
        self.ble_addr = Path(path).name
        self._replay_path = str(path)
        self.status = {"fw": meta.get("firmware", "replay"), "st": "replay", "phy": "FILE", "dle": "-", "ci": "-",
                       "vbat": "4150", "ads": "0x92", "imu": "1" if imu is not None else "0"}
        self.reset_stream_state("replay start")
        self.push_state()
        self._replay_task = asyncio.ensure_future(self._replay_loop(emg, imu, rate))

    async def _replay_loop(self, emg, imu, rate):
        chunk = max(1, rate // 50)
        n_emg = len(emg)
        imu_per = IMU_FS / rate
        pos = total = ipos = 0
        imu_acc = 0.0
        t_next = time.monotonic()
        try:
            while True:
                idx = (pos + np.arange(chunk)) % n_emg
                pos = (pos + chunk) % n_emg
                self.ingest_emg(emg[idx], total, rate)
                if imu is not None and len(imu):
                    imu_acc += chunk * imu_per
                    k = int(imu_acc)
                    imu_acc -= k
                    if k:
                        iidx = (ipos + np.arange(k)) % len(imu)
                        ipos = (ipos + k) % len(imu)
                        self.ingest_imu(imu[iidx], total + np.round(np.arange(k) / imu_per).astype(np.int64))
                total += chunk
                t_next += chunk / rate
                await asyncio.sleep(max(0.0, t_next - time.monotonic()))
        except asyncio.CancelledError:
            pass

    async def _stop_replay_unlocked(self):
        if self._replay_task and not self._replay_task.done():
            self._replay_task.cancel()
            try:
                await self._replay_task
            except asyncio.CancelledError:
                pass
        self._replay_task = None
        if self.ble_state == "replay":
            self.ble_state = "disconnected"
            self.status = {}
            self._replay_path = None
            self.reset_display("replay stop")

    async def stop_replay(self):
        await self._stop_replay_unlocked()
        self.push_state()

    # ------------------------------------------------------------------ sandbox review sessions
    async def start_review(self, tag="review"):
        if self.review is not None:
            raise ApiError(409, f"review session {self.review.rid} is already recording")
        if self.ble_state not in ("streaming", "replay"):
            raise ApiError(409, "wake the band and start streaming (or replay) before recording a review")
        if not self.runtime.inference_enabled:
            self.runtime.reset_stream(emg_fs=float(self.rate), mains_hz=float(self.settings["notch"] or 50.0))
            self.runtime.inference_enabled = True
            await self.broadcast_json(self.ml_status())
        rid, rdir = create_review_dir(tag)
        rev = ReviewSession(self, rid, rdir)
        self.review = rev
        self.toast("info", f"Review recording {rid} started (EMG/IMU + FSM + board + mic).")
        await self.broadcast_json({"type": "review", "active": True, "review_id": rid,
                                   "started_epoch_ms": rev.t0_epoch_ms, "stage": "recording"})
        self.push_state()
        return {"review_id": rid, "started_epoch_ms": rev.t0_epoch_ms, "model_id": self.runtime.model_id}

    async def stop_review(self, board_state=None, reason="stopped by user"):
        rev = self.review
        if rev is None:
            return None
        self.review = None
        rev.close_trace()
        dur = round(rev.duration_s(), 2)
        meta = dict(
            rev.meta,
            ended=now_iso(),
            ended_epoch_ms=int(time.time() * 1000),
            duration_s=dur,
            emg_samples=int(rev.recorder.n),
            fsm_frames=int(rev.n_frames),
            status_end=dict(self.status),
            end_reason=reason,
            tracker_config_end=self.runtime.tracker.cfg.to_dict(),
            fsm_config_end=self.runtime.fsm.cfg.to_dict(),
        )
        if board_state is not None:
            try:
                (rev.rdir / "board_state.json").write_text(dumps(board_state), encoding="utf-8")
            except OSError as e:
                self.toast("err", f"Failed to write board_state.json: {e}")
        try:
            (rev.rdir / "meta.json").write_text(dumps(meta), encoding="utf-8")
        except OSError as e:
            self.toast("err", f"Failed to write review meta.json: {e}")
        try:
            await self.loop.run_in_executor(None, save_stream_atomic, rev.recorder, rev.rdir / "stream.npz", meta)
        except Exception as e:
            traceback.print_exc()
            self.toast("err", f"Failed to save review stream.npz: {e}")
        await self.broadcast_json({"type": "review", "active": False, "review_id": rev.rid,
                                   "duration_s": dur, "fsm_frames": rev.n_frames, "reason": reason,
                                   "stage": "saved_signals"})
        self.push_state()
        return {"review_id": rev.rid, "duration_s": dur, "emg_samples": int(rev.recorder.n), "fsm_frames": int(rev.n_frames)}

    def start_review_transcription(self, rid: str, language: str = "en"):
        rdir = REVIEWS_DIR / rid
        if not rdir.is_dir():
            raise ApiError(404, f"review {rid} not found")
        if self.review_job.get("running"):
            raise ApiError(409, f"already transcribing {self.review_job.get('review_id')}")
        self.review_job = {"running": True, "review_id": rid, "stage": "starting", "result": None, "error": None}

        def _emit(upd):
            self.review_job = {
                "running": upd.get("stage") not in ("done", "error"),
                "review_id": rid,
                "stage": upd.get("stage", "working"),
                "result": upd if upd.get("stage") == "done" else None,
                "error": upd.get("error"),
            }
            self.loop.call_soon_threadsafe(self._review_job_main, dict(self.review_job))

        def _worker():
            try:
                transcribe_review_dir(rdir, model_name="turbo", language=language, on_progress=_emit)
            except Exception as e:
                traceback.print_exc()
                _emit({"stage": "error", "error": f"{type(e).__name__}: {e}"})

        threading.Thread(target=_worker, daemon=True).start()
        return dict(self.review_job)

    def _review_job_main(self, job):
        self.spawn(self.broadcast_json({"type": "review", "active": self.review is not None, **job}))
        if not job.get("running"):
            if job.get("stage") == "done":
                r = job.get("result") or {}
                self.toast("ok", f"Review {job['review_id']} transcribed on {r.get('device', 'GPU')}: "
                                 f"{r.get('segments', 0)} segments in {r.get('transcribe_seconds', 0)}s.")
            elif job.get("stage") == "error":
                self.toast("err", f"Review transcription failed: {job.get('error')}")
            self.push_state()

    # ------------------------------------------------------------------ training
    def on_train_update(self, state):
        """Called from the training worker thread."""
        self.loop.call_soon_threadsafe(self._train_update_main, dict(state))

    def _train_update_main(self, state):
        self.spawn(self.broadcast_json({"type": "train", "state": state}))
        if state.get("status") in ("done", "error"):
            self.spawn(self.broadcast_json(self.ml_status()))
            self.spawn(self.broadcast_json({"type": "models_changed"}))
            if state.get("status") == "done":
                r = state.get("result") or {}
                self.toast("ok", f"Training done: {r.get('model_id')} — val macro-F1 {r.get('val_macro_f1')}")
            else:
                self.toast("err", f"Training failed: {state.get('error')}")

    # ------------------------------------------------------------------ typing capture & training
    def typing_capture_snapshot(self):
        return self.typing_capture.snapshot() if self.typing_capture else {"type": "typing_capture", "active": False}

    async def start_typing_capture(self, donning_id=None, notes="", cap_mode="char"):
        if self.typing_capture is not None:
            self.toast("warn", "A typing capture session is already running.")
            return
        if self.ble_state not in ("streaming", "replay"):
            self.toast("warn", "Start streaming from the band before capturing typing data.")
            return
        don = (donning_id or "").strip() or "donning_1"
        sid, sdir = self.typing_runtime.sessions.create_session_dir(don, "words" if cap_mode == "word" else "characters")
        tcap = TypingCaptureSession(self, sid, sdir, don, notes or "")
        tcap.save_labels()
        self.typing_capture = tcap
        await self.broadcast_json(tcap.snapshot())
        self.push_state()
        self.toast("ok", f"Typing capture started: {sid} — hold Space while scribbling the prompted letter!")

    async def stop_typing_capture(self, reason="stopped"):
        tcap = self.typing_capture
        if tcap is None:
            return
        self.typing_capture = None
        if tcap.active:
            tcap.close_span(discard=True)
        n_samp = tcap.recorder.n
        tcap.save_labels()
        if n_samp > 0:
            try:
                await self.loop.run_in_executor(None, lambda: save_stream_atomic(tcap.recorder, tcap.stream_path, tcap.meta))
            except Exception as e:
                self.toast("err", f"Failed to save typing stream.npz: {e}")
        await self.broadcast_json({"type": "typing_capture", "active": False, "ended": tcap.sid, "reason": reason})
        await self.broadcast_json(self.typing_runtime.status_snapshot())
        await self.broadcast_json({"type": "typing_sessions_changed"})
        self.push_state()
        st = tcap.stats()
        self.toast("ok", f"Saved typing session {tcap.sid}: {st['n_chars']} chars, {st['n_words']} words ({st['duration_s']} s).")

    async def typing_capture_action(self, act: str, data: dict):
        tcap = self.typing_capture
        if tcap is None:
            return
        if act == "typing_span_down":
            if self.ble_state not in ("streaming", "replay"):
                self.toast("warn", "No data from the band — this label was not recorded.")
                return
            txt = str(data.get("text") or "")
            kind = str(data.get("kind") or ("word" if len(txt) > 1 else "char"))
            sp = tcap.open_span(txt, kind=kind)
            if sp:
                await self.broadcast_json({"type": "typing_span", "op": "open", "span": sp, **tcap.stats()})
        elif act == "typing_span_up":
            sp = tcap.close_span(discard=bool(data.get("discard", False)))
            if sp:
                await self.broadcast_json({"type": "typing_span", "op": "close", "span": sp, **tcap.stats()})
        elif act == "typing_span_undo":
            sp = tcap.undo()
            if sp:
                await self.broadcast_json({"type": "typing_span", "op": "undo", "span": sp, **tcap.stats()})

    def on_typing_train_update(self, state):
        self.loop.call_soon_threadsafe(self._typing_train_update_main, dict(state))

    def _typing_train_update_main(self, state):
        self.spawn(self.broadcast_json({"type": "typing_train", "state": state}))
        if state.get("status") in ("done", "error"):
            self.spawn(self.broadcast_json(self.typing_runtime.status_snapshot()))
            self.spawn(self.broadcast_json({"type": "typing_models_changed"}))
            if state.get("status") == "done":
                r = state.get("result") or {}
                self.toast("ok", f"Typing CTC model ready: {r.get('model_id')} — Top-1 {(r.get('val_top1', 0) * 100):.1f}%, CER {(r.get('val_cer', 0) * 100):.1f}%")
            else:
                self.toast("err", f"Typing training failed: {state.get('error')}")

    # ------------------------------------------------------------------ drone capture & training
    def drone_capture_snapshot(self):
        return self.drone_capture.snapshot() if self.drone_capture else {"type": "drone_capture", "active": False}

    async def start_drone_capture(self, donning_id=None, notes=""):
        if self.drone_capture is not None:
            self.toast("warn", "A drone capture session is already running.")
            return
        if self.ble_state not in ("streaming", "replay"):
            self.toast("warn", "Start streaming from the band before capturing drone poses.")
            return
        don = (donning_id or "").strip() or "donning_1"
        sid, sdir = self.drone_runtime.sessions.create_session_dir(don)
        dcap = DroneCaptureSession(self, sid, sdir, don, notes or "")
        dcap.save_labels()
        self.drone_capture = dcap
        await self.broadcast_json(dcap.snapshot())
        self.push_state()
        self.toast("ok", f"Drone capture started: {sid} — hold Space while holding each wrist pose!")

    async def stop_drone_capture(self, reason="stopped"):
        dcap = self.drone_capture
        if dcap is None:
            return
        self.drone_capture = None
        if dcap.active is not None:
            dcap.close_span(discard=True)
        dcap.stats()
        dcap.save_labels()
        try:
            snap = snapshot_recorder(dcap.recorder)
            await asyncio.to_thread(save_stream_atomic, snap, dcap.stream_path, dcap.meta)
        except Exception as e:
            self.toast("err", f"Failed to save drone stream.npz: {e}")
        await self.broadcast_json({"type": "drone_capture", "active": False, "ended": dcap.sid, "reason": reason})
        await self.broadcast_json(self.drone_runtime.status_snapshot())
        await self.broadcast_json({"type": "drone_sessions_changed"})
        self.push_state()
        self.toast("ok", f"Drone session saved: {dcap.sid} ({dcap.stats()['n_spans']} poses)")

    async def drone_capture_action(self, act: str, data: dict):
        dcap = self.drone_capture
        if dcap is None:
            return
        if act == "drone_span_down":
            sp = dcap.open_span(
                str(data.get("pose_id") or data.get("segment") or "center"),
                int(data.get("yaw", 0)), int(data.get("pitch", 0)),
                kind=str(data.get("kind") or "sweep"),
                segment=str(data.get("segment") or data.get("pose_id") or "center"),
            )
            if sp:
                await self.broadcast_json({"type": "drone_span", "op": "open", "span": sp, **dcap.stats()})
        elif act == "drone_span_up":
            sp = dcap.close_span(discard=bool(data.get("discard", False)), laps=float(data.get("laps", 1.0)))
            if sp:
                await self.broadcast_json({"type": "drone_span", "op": "close", "span": sp, **dcap.stats()})
        elif act == "drone_span_undo":
            sp = dcap.undo()
            if sp:
                await self.broadcast_json({"type": "drone_span", "op": "undo", "span": sp, **dcap.stats()})

    def on_drone_train_update(self, state):
        self.loop.call_soon_threadsafe(self._drone_train_update_main, dict(state))

    def _drone_train_update_main(self, state):
        self.spawn(self.broadcast_json({"type": "drone_train", "state": state}))
        if state.get("status") in ("done", "error"):
            self.spawn(self.broadcast_json(self.drone_runtime.status_snapshot()))
            self.spawn(self.broadcast_json({"type": "drone_models_changed"}))
            if state.get("status") == "done":
                r = state.get("result") or {}
                self.toast("ok", f"Drone model ready: {r.get('model_id')} — MAE {r.get('val_mae')}, R² {r.get('val_r2')}")
            else:
                self.toast("err", f"Drone training failed: {state.get('error')}")


# ====================================================================== HTTP
def _json_response(obj, status=200):
    return web.Response(text=dumps(obj), status=status, content_type="application/json")


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


@web.middleware
async def api_middleware(request, handler):
    try:
        resp = await handler(request)
    except ApiError as e:
        return _json_response({"error": str(e)}, e.status)
    except web.HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        if request.path.startswith("/api/"):
            return _json_response({"error": f"{type(e).__name__}: {e}"}, 500)
        raise
    if request.path == "/" or request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
    return resp


def _hub(request) -> LiveHub:
    return request.app["hub"]


def _safe_id(v, what):
    if not v or not SAFE_ID.match(v) or ".." in v:
        raise ApiError(400, f"invalid {what}")
    return v


def _session_id(request):
    sid = _safe_id(request.match_info["sid"], "session id")
    if not (SESSIONS_DIR / sid).is_dir():
        raise ApiError(404, f"session {sid} not found")
    return sid


def _not_live(hub, sid):
    if hub.capture is not None and hub.capture.sid == sid:
        raise ApiError(409, "this session is still recording — stop it first")


async def _body(request):
    if not request.can_read_body:
        return {}
    try:
        d = await request.json()
    except Exception:
        raise ApiError(400, "body must be JSON")
    return d if isinstance(d, dict) else {}


async def _run(hub, fn, *a):
    return await hub.loop.run_in_executor(None, fn, *a)


async def api_state(request):
    hub = _hub(request)
    return _json_response({"hub": hub.state_snapshot(), "ml": hub.ml_status(), "capture": hub.capture_snapshot()})


async def api_sessions(request):
    hub = _hub(request)
    rows = await _run(hub, hub.runtime.sessions.list_sessions)
    live = hub.capture.sid if hub.capture else None
    for r in rows:
        r["live"] = r["session_id"] == live
    return _json_response({"sessions": rows, "live": live})


async def api_session(request):
    hub = _hub(request)
    sid = _session_id(request)
    if hub.capture and hub.capture.sid == sid:
        return _json_response(hub.capture.doc)
    return _json_response(await _run(hub, hub.runtime.sessions.load_labels, sid))


async def api_session_trim(request):
    hub = _hub(request)
    sid = _session_id(request)
    _not_live(hub, sid)
    if not (SESSIONS_DIR / sid / "stream.npz").exists():
        raise ApiError(409, "session has no stream.npz yet")
    return _json_response(await _run(hub, hub.runtime.sessions.auto_trim_session, sid))


async def api_span_set(request):
    hub = _hub(request)
    sid = _session_id(request)
    span_id = _safe_id(request.match_info["span"], "span id")
    body = await _body(request)
    disc = bool(body.get("discarded", True))
    if hub.capture and hub.capture.sid == sid:
        sp = hub.capture.set_discarded(span_id, disc)
        if sp:
            await hub.broadcast_json({"type": "span", "op": "discard" if disc else "restore", "span": sp,
                                      **hub.capture.stats()})
        return _json_response(hub.capture.doc)
    return _json_response(await _run(hub, hub.runtime.sessions.set_span_discarded, sid, span_id, disc))


async def api_span_preview(request):
    hub = _hub(request)
    sid = _session_id(request)
    _not_live(hub, sid)
    span_id = _safe_id(request.match_info["span"], "span id")
    try:
        return _json_response(await _run(hub, hub.runtime.sessions.get_span_preview, sid, span_id))
    except KeyError as e:
        raise ApiError(404, str(e))


async def api_models(request):
    hub = _hub(request)
    return _json_response({"models": await _run(hub, hub.runtime.list_models), "loaded": hub.runtime.model_id})


async def api_model_load(request):
    hub = _hub(request)
    mid = _safe_id(request.match_info["mid"], "model id")
    if not (MODELS_DIR / mid).is_dir():
        raise ApiError(404, f"model {mid} not found")
    try:
        meta = await _run(hub, hub.runtime.load_model, mid)
    except FileNotFoundError as e:
        raise ApiError(404, str(e))
    hub.ml_error = None
    await hub.broadcast_json(hub.ml_status())
    return _json_response({"ok": True, "model_id": mid, "meta": meta})


async def api_train_get(request):
    return _json_response(_hub(request).runtime.train_state)


async def api_train(request):
    hub = _hub(request)
    body = await _body(request)
    sids = body.get("sessions") or []
    if not isinstance(sids, list) or not sids:
        raise ApiError(400, "select at least one session")
    sids = [_safe_id(str(s), "session id") for s in sids]
    for s in sids:
        if not (SESSIONS_DIR / s / "stream.npz").exists():
            raise ApiError(404, f"session {s} has no stream.npz")
        if hub.capture and hub.capture.sid == s:
            raise ApiError(409, f"session {s} is still recording")
    arch = body.get("arch", "tcn")
    if arch not in ("tcn", "mlp"):
        raise ApiError(400, "arch must be tcn or mlp")
    try:
        epochs = int(body.get("epochs", 35))
    except (TypeError, ValueError):
        raise ApiError(400, "epochs must be an integer")
    if not 1 <= epochs <= 500:
        raise ApiError(400, "epochs must be 1..500")
    name = (body.get("model_name") or "").strip() or None
    if name is not None:
        name = _safe_id(name, "model name")
        if (MODELS_DIR / name).exists():
            raise ApiError(409, f"model {name} already exists — pick another name")
    if hub.runtime.train_state.get("running"):
        raise ApiError(409, "a training job is already running")
    state = hub.runtime.start_training_async(sids, arch=arch, epochs=epochs, model_name=name,
                                             on_update=hub.on_train_update)
    await hub.broadcast_json({"type": "train", "state": state})
    return _json_response(state)


async def api_inference(request):
    hub = _hub(request)
    body = await _body(request)
    en = bool(body.get("enabled"))
    if en and not hub.runtime.inference_enabled:
        hub.runtime.reset_stream(emg_fs=float(hub.rate), mains_hz=float(hub.settings["notch"] or 50.0))
        hub.ml_error = None
    hub.runtime.inference_enabled = en
    await hub.broadcast_json(hub.ml_status())
    hub.push_state()
    return _json_response({"inference_enabled": en})


def _coerce_patch(patch, defaults):
    out = {}
    for k, v in (patch or {}).items():
        if k not in defaults:
            continue
        typ = type(defaults[k])
        try:
            if typ is bool:
                out[k] = bool(v)
            elif typ is int:
                out[k] = int(v)
            elif typ is str:
                out[k] = str(v)
            else:
                f = float(v)
                if not math.isfinite(f):
                    continue
                out[k] = f
        except (TypeError, ValueError):
            continue
    return out


async def api_tracker(request):
    hub = _hub(request)
    patch = _coerce_patch(await _body(request), TrackerConfig().to_dict())
    if "track_mode" in patch and patch["track_mode"] not in ("raycast", "accel", "desk", "hybrid", "gyro"):
        raise ApiError(400, "track_mode must be raycast, accel, desk, hybrid or gyro")
    if "roll_axis" in patch and patch["roll_axis"] not in (0, 1, 2):
        raise ApiError(400, "roll_axis must be 0, 1 or 2")
    if "roll_sign" in patch:
        patch["roll_sign"] = 1.0 if patch["roll_sign"] >= 0 else -1.0
    hub.runtime.tracker.update_config(patch)  # API handlers and packet ingest share the event-loop thread
    return _json_response({"tracker_config": hub.runtime.tracker.cfg.to_dict()})


async def api_tracker_cmd(request):
    hub = _hub(request)
    cmd = request.match_info["cmd"]
    if cmd == "lock_heading":
        hub.runtime.tracker.lock_heading()
    elif cmd == "zero":
        hub.runtime.tracker.zero_velocity()
    elif cmd == "reset":
        hub.runtime.tracker.reset()
    else:
        raise ApiError(404, "unknown tracker command")
    return _json_response({"ok": True, "heading_locked": bool(hub.runtime.tracker.heading_locked)})


async def api_fsm(request):
    hub = _hub(request)
    patch = _coerce_patch(await _body(request), FSMConfig().to_dict())
    hub.runtime.fsm.update_config(patch)
    return _json_response({"fsm_config": hub.runtime.fsm.cfg.to_dict()})


async def api_fsm_reset(request):
    hub = _hub(request)
    hub.runtime.fsm.reset()
    return _json_response({"ok": True})


def _replay_candidates():
    out = []
    if RECORDINGS_DIR.exists():
        for p in sorted(RECORDINGS_DIR.glob("*.npz"), reverse=True):
            out.append({"id": f"recordings/{p.name}", "name": p.name, "size_mb": round(p.stat().st_size / 2 ** 20, 1)})
    if SESSIONS_DIR.exists():
        for d in sorted(SESSIONS_DIR.iterdir(), reverse=True):
            p = d / "stream.npz"
            if p.exists():
                out.append({"id": f"sessions/{d.name}", "name": f"session {d.name}",
                            "size_mb": round(p.stat().st_size / 2 ** 20, 1)})
    return out


def _replay_path(rid):
    kind, _, name = (rid or "").partition("/")
    _safe_id(name, "replay id")
    if kind == "recordings":
        p = RECORDINGS_DIR / name
    elif kind == "sessions":
        p = SESSIONS_DIR / name / "stream.npz"
    else:
        raise ApiError(400, "invalid replay id")
    if not p.exists():
        raise ApiError(404, "replay file not found")
    return p


async def api_replays(request):
    return _json_response({"replays": await _run(_hub(request), _replay_candidates)})


async def api_reviews(request):
    hub = _hub(request)
    return _json_response({
        "reviews": await _run(hub, list_reviews),
        "active": hub.review.rid if hub.review else None,
        "job": hub.review_job,
    })


async def api_review_start(request):
    hub = _hub(request)
    body = await _body(request)
    tag = str(body.get("tag") or "review")
    return _json_response(await hub.start_review(tag))


async def api_review_stop(request):
    hub = _hub(request)
    rid = _safe_id(request.match_info["rid"], "review id")
    body = await _body(request)
    if hub.review is not None and hub.review.rid == rid:
        res = await hub.stop_review(board_state=body.get("board_state"), reason="stopped by user")
        return _json_response(res)
    # If already finalized (e.g., BLE drop right before Stop), still persist board_state.json
    rdir = REVIEWS_DIR / rid
    if not rdir.is_dir():
        raise ApiError(404, f"review {rid} not found")
    if body.get("board_state") is not None:
        (rdir / "board_state.json").write_text(dumps(body["board_state"]), encoding="utf-8")
    return _json_response({"review_id": rid, "already_stopped": True})


async def api_review_media(request):
    hub = _hub(request)
    rid = _safe_id(request.match_info["rid"], "review id")
    rdir = REVIEWS_DIR / rid
    if not rdir.is_dir():
        raise ApiError(404, f"review {rid} not found")
    ctype = (request.content_type or "").lower()
    fname = "mic.webm" if ctype.startswith("audio/") else "board_av.webm"
    out_p = rdir / fname
    tmp_p = rdir / (fname + ".part")
    nbytes = 0
    try:
        with open(tmp_p, "wb") as fp:
            async for chunk in request.content.iter_chunked(256 * 1024):
                fp.write(chunk)
                nbytes += len(chunk)
        os.replace(tmp_p, out_p)
    except Exception:
        if tmp_p.exists():
            tmp_p.unlink(missing_ok=True)
        raise
    if nbytes < 100:
        raise ApiError(400, "uploaded media is empty")
    auto_tr = request.query.get("transcribe", "0") == "1"
    job = hub.start_review_transcription(rid) if auto_tr else None
    if not auto_tr:
        hub.toast("ok", f"Review {rid} saved ({nbytes / (1024 * 1024):.1f} MB media + EMG/IMU + FSM trace).")
        await hub.broadcast_json({"type": "review", "active": False, "review_id": rid,
                                  "stage": "saved", "bytes": nbytes})
    return _json_response({"ok": True, "review_id": rid, "file": fname, "bytes": nbytes, "job": job})


async def api_review_transcribe(request):
    hub = _hub(request)
    rid = _safe_id(request.match_info["rid"], "review id")
    return _json_response(hub.start_review_transcription(rid))


async def api_sim_drop(request):
    hub = _hub(request)
    if not hub.args.sim or not isinstance(hub.ble_client, SimBand):
        raise ApiError(409, "only available with --sim while connected")
    hub.ble_client.drop()
    return _json_response({"ok": True})


async def api_typing_sessions(request):
    hub = _hub(request)
    return _json_response({
        "sessions": hub.typing_runtime.sessions.list_sessions(),
        "total_char_counts": hub.typing_runtime.sessions.total_char_counts(),
    })


async def api_typing_session_rename(request):
    hub = _hub(request)
    sid = _safe_id(request.match_info["sid"], "typing session id")
    body = await _body(request)
    new_name = str(body.get("name") or "").strip()
    donning_id = body.get("donning_id")
    if not new_name:
        raise ApiError(400, "new name is required")
    if hub.typing_capture and hub.typing_capture.sid == sid:
        raise ApiError(409, "cannot rename a session while it is recording")
    if hub.typing_runtime.train_state.get("running"):
        raise ApiError(409, "cannot rename a session while training is running")
    try:
        res = hub.typing_runtime.sessions.rename_session(sid, new_name, donning_id=donning_id)
    except FileNotFoundError as e:
        raise ApiError(404, str(e))
    except FileExistsError as e:
        raise ApiError(409, str(e))
    except ValueError as e:
        raise ApiError(400, str(e))
    await hub.broadcast_json({"type": "typing_sessions_changed"})
    hub.toast("ok", f"Renamed session to {res['session_id']}")
    return _json_response({"ok": True, **res})


async def api_typing_session_delete(request):
    hub = _hub(request)
    sid = _safe_id(request.match_info["sid"], "typing session id")
    if hub.typing_capture and hub.typing_capture.sid == sid:
        raise ApiError(409, "cannot delete a session while it is recording")
    if hub.typing_runtime.train_state.get("running"):
        raise ApiError(409, "cannot delete a session while training is running")
    if not hub.typing_runtime.sessions.delete_session(sid):
        raise ApiError(404, f"typing session {sid} not found")
    await hub.broadcast_json({"type": "typing_sessions_changed"})
    await hub.broadcast_json(hub.typing_runtime.status_snapshot())
    hub.toast("ok", f"Deleted typing session {sid}")
    return _json_response({"ok": True, "deleted": sid})


async def api_typing_models(request):
    return _json_response({"models": _hub(request).typing_runtime.list_models()})


async def api_typing_model_load(request):
    hub = _hub(request)
    mid = _safe_id(request.match_info["mid"], "typing model id")
    try:
        meta = hub.typing_runtime.load_model(mid)
    except FileNotFoundError:
        raise ApiError(404, f"typing model {mid} not found")
    await hub.broadcast_json(hub.typing_runtime.status_snapshot())
    return _json_response({"ok": True, "model_id": mid, "meta": meta})


async def api_typing_train_get(request):
    return _json_response(_hub(request).typing_runtime.train_state)


async def api_typing_train_cancel(request):
    hub = _hub(request)
    ok = hub.typing_runtime.cancel_training()
    if ok:
        hub.toast("info", "Stopping typing training after the current epoch…")
        await hub.broadcast_json({"type": "typing_train", "state": dict(hub.typing_runtime.train_state)})
    return _json_response({"ok": ok})


async def api_typing_train(request):
    hub = _hub(request)
    body = await _body(request)
    sids = body.get("sessions") or []
    if not isinstance(sids, list) or not sids:
        raise ApiError(400, "select at least one typing session")
    sids = [_safe_id(str(s), "typing session id") for s in sids]
    for s in sids:
        if not (TYPING_SESSIONS_DIR / s / "stream.npz").exists():
            raise ApiError(404, f"typing session {s} has no stream.npz")
        if hub.typing_capture and hub.typing_capture.sid == s:
            raise ApiError(409, f"typing session {s} is still recording")
    try:
        epochs = int(body.get("epochs", 80))
    except (TypeError, ValueError):
        raise ApiError(400, "epochs must be an integer")
    if not 1 <= epochs <= 400:
        raise ApiError(400, "epochs must be 1..400")
    name = (body.get("model_name") or "").strip() or None
    if name is not None:
        name = _safe_id(name, "typing model name")
        if (TYPING_MODELS_DIR / name).exists():
            raise ApiError(409, f"typing model {name} already exists")
    target = str(body.get("target") or "band").strip().lower()
    if target not in ("both", "pc", "band"):
        raise ApiError(400, "target must be 'both', 'pc', or 'band'")
    if hub.typing_runtime.train_state.get("running"):
        raise ApiError(409, "a typing training job is already running")
    state = hub.typing_runtime.start_training_async(
        sids, epochs=epochs, model_name=name, target=target, on_update=hub.on_typing_train_update,
    )
    await hub.broadcast_json({"type": "typing_train", "state": state})
    return _json_response(state)


async def api_typing_inference(request):
    hub = _hub(request)
    body = await _body(request)
    en = bool(body.get("enabled"))
    if en and not hub.typing_runtime.enabled:
        hub.typing_runtime.reset_stream(emg_fs=float(hub.rate), mains_hz=float(hub.settings["notch"] or 50.0))
    hub.typing_runtime.enabled = en
    await hub.broadcast_json(hub.typing_runtime.status_snapshot())
    return _json_response({"enabled": en})


async def api_typing_decoder(request):
    hub = _hub(request)
    patch = _coerce_patch(await _body(request), TypingDecoderConfig().to_dict())
    cfg = hub.typing_runtime.update_config(patch)
    await hub.broadcast_json(hub.typing_runtime.status_snapshot())
    return _json_response({"decoder_config": cfg})


async def api_drone_sessions(request):
    hub = _hub(request)
    return _json_response({
        "sessions": hub.drone_runtime.sessions.list_sessions(),
        "total_pose_counts": hub.drone_runtime.sessions.total_pose_counts(),
    })


async def api_drone_models(request):
    return _json_response({"models": _hub(request).drone_runtime.list_models()})


async def api_drone_model_load(request):
    hub = _hub(request)
    mid = _safe_id(request.match_info["mid"], "drone model id")
    try:
        meta = hub.drone_runtime.load_model(mid)
    except FileNotFoundError:
        raise ApiError(404, f"drone model {mid} not found")
    await hub.broadcast_json(hub.drone_runtime.status_snapshot())
    return _json_response({"ok": True, "model_id": mid, "meta": meta})


async def api_drone_session_delete(request):
    hub = _hub(request)
    sid = _safe_id(request.match_info["sid"], "drone session id")
    if hub.drone_capture and hub.drone_capture.sid == sid:
        raise ApiError(409, f"drone session {sid} is currently recording")
    if not hub.drone_runtime.sessions.delete_session(sid):
        raise ApiError(404, f"drone session {sid} not found")
    await hub.broadcast_json({"type": "drone_sessions_changed"})
    await hub.broadcast_json(hub.drone_runtime.status_snapshot())
    return _json_response({"ok": True, "deleted": sid})


async def api_drone_session_rename(request):
    hub = _hub(request)
    sid = _safe_id(request.match_info["sid"], "drone session id")
    if hub.drone_capture and hub.drone_capture.sid == sid:
        raise ApiError(409, f"drone session {sid} is currently recording")
    body = await _body(request)
    new_name = str(body.get("new_name") or "").strip()
    try:
        new_sid = hub.drone_runtime.sessions.rename_session(sid, new_name)
    except ValueError as e:
        raise ApiError(400, str(e))
    except FileNotFoundError as e:
        raise ApiError(404, str(e))
    except FileExistsError as e:
        raise ApiError(409, str(e))
    await hub.broadcast_json({"type": "drone_sessions_changed"})
    await hub.broadcast_json(hub.drone_runtime.status_snapshot())
    return _json_response({"ok": True, "old_id": sid, "session_id": new_sid})


async def api_drone_train(request):
    hub = _hub(request)
    body = await _body(request)
    sids = body.get("sessions") or []
    if not sids:
        # Default to all completed saved drone sessions
        sids = [
            s["session_id"] for s in hub.drone_runtime.sessions.list_sessions()
            if not (hub.drone_capture and hub.drone_capture.sid == s["session_id"]) and s.get("n_spans", 0) > 0
        ]
    if not isinstance(sids, list) or not sids:
        raise ApiError(400, "no saved drone sessions with sweeps found")
    sids = [_safe_id(str(s), "drone session id") for s in sids]
    for s in sids:
        if not (DRONE_SESSIONS_DIR / s / "stream.npz").exists():
            raise ApiError(404, f"drone session {s} has no stream.npz")
        if hub.drone_capture and hub.drone_capture.sid == s:
            raise ApiError(409, f"drone session {s} is still recording")
    epochs = int(body.get("epochs", 100))
    if not 1 <= epochs <= 400:
        raise ApiError(400, "epochs must be 1..400")
    name = (body.get("model_name") or body.get("name") or "").strip() or None
    if name is not None:
        name = _safe_id(name, "drone model name")
    if hub.drone_runtime.train_state.get("running"):
        raise ApiError(409, "a drone training job is already running")
    state = hub.drone_runtime.start_training_async(
        sids, epochs=epochs, model_name=name, on_update=hub.on_drone_train_update,
    )
    await hub.broadcast_json({"type": "drone_train", "state": state})
    return _json_response(state)


async def api_drone_inference(request):
    hub = _hub(request)
    body = await _body(request)
    mid = (body.get("model_id") or "").strip()
    if mid and mid != hub.drone_runtime.model_id:
        try:
            hub.drone_runtime.load_model(_safe_id(mid, "drone model id"))
        except FileNotFoundError:
            raise ApiError(404, f"drone model {mid} not found")
    en = bool(body.get("enabled"))
    if en and not hub.drone_runtime.enabled:
        hub.drone_runtime.reset_stream(emg_fs=float(hub.rate), mains_hz=float(hub.settings["notch"] or 50.0))
    hub.drone_runtime.enabled = en
    await hub.broadcast_json(hub.drone_runtime.status_snapshot())
    return _json_response({"enabled": en, "model_id": hub.drone_runtime.model_id})


async def api_drone_zero_roll(request):
    hub = _hub(request)
    z = hub.drone_runtime.zero_roll()
    await hub.broadcast_json(hub.drone_runtime.status_snapshot())
    hub.toast("ok", f"Zeroed accelerometer roll at {z}°")
    return _json_response({"ok": True, "roll_zero_deg": z})


async def api_drone_zero_center(request):
    hub = _hub(request)
    yz, pz = hub.drone_runtime.zero_center()
    hub.toast("ok", f"Zeroed center EMG trim ({yz:+.1f}, {pz:+.1f})")
    return _json_response({"ok": True, "yaw_zero": yz, "pitch_zero": pz})


async def api_drone_config(request):
    hub = _hub(request)
    patch = _coerce_patch(await _body(request), DroneControlConfig().to_dict())
    cfg = hub.drone_runtime.update_config(patch)
    await hub.broadcast_json(hub.drone_runtime.status_snapshot())
    return _json_response({"config": cfg})


async def ws_handler(request):
    hub = _hub(request)
    ws = web.WebSocketResponse(max_msg_size=1024 * 1024, heartbeat=20.0)
    await ws.prepare(request)
    hub.clients.add(ws)
    try:
        await ws.send_str(dumps(hub.state_snapshot()))
        await ws.send_str(dumps({"type": "clear", "epoch": hub.epoch, "reason": "client connect"}))
        await ws.send_str(dumps(hub.ml_status()))
        await ws.send_str(dumps(hub.capture_snapshot()))
        await ws.send_str(dumps({"type": "train", "state": hub.runtime.train_state}))
        await ws.send_str(dumps(hub.typing_runtime.status_snapshot()))
        await ws.send_str(dumps(hub.typing_capture_snapshot()))
        await ws.send_str(dumps({"type": "typing_train", "state": hub.typing_runtime.train_state}))
        await ws.send_str(dumps(hub.drone_runtime.status_snapshot()))
        await ws.send_str(dumps(hub.drone_capture_snapshot()))
        await ws.send_str(dumps({"type": "drone_train", "state": hub.drone_runtime.train_state}))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            act = data.get("action")
            if act == "wake":
                hub.spawn(hub.wake_band())
            elif act == "connect":
                hub.spawn(hub.connect_ble(wake=False))
            elif act == "disconnect":
                hub.spawn(hub.disconnect_ble())
            elif act == "start":
                hub.spawn(hub.start_stream())
            elif act == "stop":
                hub.spawn(hub.stop_stream())
            elif act == "sleep":
                hub.spawn(hub.sleep_band())
            elif act == "settings":
                hub.spawn(hub.update_settings(data.get("settings", {})))
            elif act == "record":
                hub.spawn(hub.toggle_record())
            elif act == "capture_start":
                hub.spawn(hub.start_capture(data.get("donning_id"), data.get("notes")))
            elif act == "capture_stop":
                hub.spawn(hub.stop_capture("stopped by user"))
            elif act in ("label_down", "label_up", "label_undo", "label_cancel", "span_discard", "marker", "invalidate"):
                await hub.capture_action(act, data)  # inline: keeps key-event order and timing exact
            elif act == "typing_cap_start":
                hub.spawn(hub.start_typing_capture(data.get("donning_id"), data.get("notes"), data.get("cap_mode") or "char"))
            elif act == "typing_cap_stop":
                hub.spawn(hub.stop_typing_capture("stopped by user"))
            elif act in ("typing_span_down", "typing_span_up", "typing_span_undo"):
                await hub.typing_capture_action(act, data)
            elif act == "typing_gate":
                ev = hub.typing_runtime.set_gate(bool(data.get("down")))
                if ev:
                    await hub.broadcast_json({"type": "typing_emit", **ev})
            elif act == "drone_cap_start":
                hub.spawn(hub.start_drone_capture(data.get("donning_id"), data.get("notes")))
            elif act == "drone_cap_stop":
                hub.spawn(hub.stop_drone_capture("stopped by user"))
            elif act in ("drone_span_down", "drone_span_up", "drone_span_undo"):
                await hub.drone_capture_action(act, data)
            elif act == "replay":
                try:
                    hub.spawn(hub.start_replay(_replay_path(data.get("id"))))
                except ApiError as e:
                    hub.toast("err", str(e))
            elif act == "replay_stop":
                hub.spawn(hub.stop_replay())
    finally:
        hub.clients.discard(ws)
    return ws


async def index_handler(request):
    return web.FileResponse(HTML_PATH)


async def on_startup(app):
    hub: LiveHub = app["hub"]
    hub.loop = asyncio.get_running_loop()
    hub._loop_tid = threading.get_ident()
    app["flush_task"] = asyncio.ensure_future(hub.flush_loop())
    if hub.args.replay:
        await hub.start_replay(hub.args.replay)
    elif hub.args.autoconnect:
        hub.spawn(hub.connect_ble(wake=True))


async def on_shutdown(app):
    hub: LiveHub = app["hub"]
    for ws in list(hub.clients):
        await ws.close()


async def on_cleanup(app):
    hub: LiveHub = app["hub"]
    app["flush_task"].cancel()
    await hub._stop_replay_unlocked()
    try:
        await hub._finalize_all("server shutdown")
    except Exception:
        traceback.print_exc()
    if hub.connected():
        try:
            await hub.ble_client.write_gatt_char(CTRL_UUID, b"stop", response=True)
            hub._expect_disconnect = True
            await hub.ble_client.disconnect()
        except Exception:
            pass


def build_app(args):
    hub = LiveHub(args)
    app = web.Application(middlewares=[api_middleware], client_max_size=512 * 1024 * 1024)
    app["hub"] = hub
    r = app.router
    r.add_get("/", index_handler)
    r.add_get("/favicon.ico", lambda _: web.Response(status=204))
    r.add_get("/ws", ws_handler)
    r.add_static("/static/", STATIC_DIR)
    r.add_get("/api/state", api_state)
    r.add_get("/api/sessions", api_sessions)
    r.add_get("/api/sessions/{sid}", api_session)
    r.add_post("/api/sessions/{sid}/trim", api_session_trim)
    r.add_post("/api/sessions/{sid}/spans/{span}", api_span_set)
    r.add_get("/api/sessions/{sid}/spans/{span}/preview", api_span_preview)
    r.add_get("/api/models", api_models)
    r.add_post("/api/models/{mid}/load", api_model_load)
    r.add_get("/api/train", api_train_get)
    r.add_post("/api/train", api_train)
    r.add_post("/api/inference", api_inference)
    r.add_post("/api/tracker", api_tracker)
    r.add_post("/api/tracker/{cmd}", api_tracker_cmd)
    r.add_post("/api/fsm", api_fsm)
    r.add_post("/api/fsm/reset", api_fsm_reset)
    r.add_get("/api/replays", api_replays)
    r.add_get("/api/reviews", api_reviews)
    r.add_post("/api/review/start", api_review_start)
    r.add_post("/api/review/{rid}/stop", api_review_stop)
    r.add_post("/api/review/{rid}/media", api_review_media)
    r.add_post("/api/review/{rid}/transcribe", api_review_transcribe)
    r.add_get("/api/typing/sessions", api_typing_sessions)
    r.add_post("/api/typing/sessions/{sid}/rename", api_typing_session_rename)
    r.add_delete("/api/typing/sessions/{sid}", api_typing_session_delete)
    r.add_get("/api/typing/models", api_typing_models)
    r.add_post("/api/typing/models/{mid}/load", api_typing_model_load)
    r.add_get("/api/typing/train", api_typing_train_get)
    r.add_post("/api/typing/train", api_typing_train)
    r.add_post("/api/typing/train/cancel", api_typing_train_cancel)
    r.add_post("/api/typing/inference", api_typing_inference)
    r.add_post("/api/typing/decoder", api_typing_decoder)
    r.add_get("/api/drone/sessions", api_drone_sessions)
    r.add_delete("/api/drone/sessions/{sid}", api_drone_session_delete)
    r.add_post("/api/drone/sessions/{sid}/rename", api_drone_session_rename)
    r.add_get("/api/drone/models", api_drone_models)
    r.add_post("/api/drone/models/{mid}/load", api_drone_model_load)
    r.add_post("/api/drone/train", api_drone_train)
    r.add_post("/api/drone/inference", api_drone_inference)
    r.add_post("/api/drone/zero_roll", api_drone_zero_roll)
    r.add_post("/api/drone/zero_center", api_drone_zero_center)
    r.add_post("/api/drone/config", api_drone_config)
    r.add_post("/api/sim/drop", api_sim_drop)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--name", default=NAME)
    ap.add_argument("--address", default=None, help="Optional BLE MAC address (default: auto-scan for 'neurband')")
    ap.add_argument("--adapter", default=None, help="Linux HCI adapter (e.g. hci0)")
    ap.add_argument("--replay", default=None, help="Replay an existing .npz recording in a loop")
    ap.add_argument("--sim", action="store_true", help="Use a synthetic band instead of BLE (UI testing)")
    ap.add_argument("--checkpoint-s", type=float, default=CKPT_INTERVAL_S,
                    help="Capture sessions: rewrite stream.npz this often (s) so a crash loses little")
    ap.add_argument("--autoconnect", action=argparse.BooleanOptionalAction, default=False,
                    help="Wake & stream on launch (default: off — the band stays asleep until you click Wake)")
    ap.add_argument("--open-browser", action="store_true", help="Automatically open default browser")
    args = ap.parse_args()

    app = build_app(args)
    url = f"http://{args.host}:{args.port}"
    print(f"neurband live app running at {url}" + (" (SIMULATED band)" if args.sim else ""), flush=True)
    if args.open_browser:
        webbrowser.open(url)
    try:
        web.run_app(app, host=args.host, port=args.port, print=None)
    except OSError as e:
        sys.exit(f"cannot listen on {url}: {e} (is another neurband_live.py running?)")


if __name__ == "__main__":
    main()
