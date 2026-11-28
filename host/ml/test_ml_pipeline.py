#!/usr/bin/env python3
"""End-to-end test suite for host/ml: features, auto-trimmer, AHRS table-slide tracker,
CausalTCN + FrameMLP RTX 3090 training, checkpoint reload, and GestureFSM live inference.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ml.contact import ContactQualityMonitor
from ml.features import FeatureExtractor, auto_trim_span, extract_session_features
from ml.fsm import GestureFSM
from ml.imu_tracker import TableSlideTracker, TrackerConfig
from ml.runtime import MLRuntime, SessionStore
from ml.schema import CLASS_BY_NAME, CLASS_INDEX, CLASS_NAMES, FEATURE_DIM
from ml.trainer import load_session_arrays, train_model


def _make_synth_session(sdir: Path, donning_id: str, seed: int = 0) -> None:
    rng = np.random.default_rng(seed)
    fs = 2000.0
    imu_fs = 208.0
    dur_s = 32.0
    n = int(dur_s * fs)
    m = int(dur_s * imu_fs)

    # Background 2 uV EMG noise + slight 50 Hz mains
    t = np.arange(n, dtype=np.float64) / fs
    emg = rng.normal(0.0, 2.5e-6, size=(n, 8)).astype(np.float32)
    emg += (15e-6 * np.sin(2 * np.pi * 50.0 * t)[:, None]).astype(np.float32)

    imu = np.zeros((m, 6), dtype=np.float32)
    imu[:, 2] = 1.0  # +1g gravity along Z
    imu += rng.normal(0.0, 0.005, size=(m, 6)).astype(np.float32)
    imu_sample = np.round(np.arange(m) * (fs / imu_fs)).astype(np.int64)
    sample_index = np.arange(n, dtype=np.int64)

    # Distinct spatial EMG templates per class (volar/dorsal/radial differences)
    templates = {
        "index_tap":      np.array([25, 45, 10,  8,  6, 12, 18, 10], np.float32) * 1e-6,
        "thumb_tap":      np.array([50, 15,  8,  6,  8, 10, 12, 42], np.float32) * 1e-6,
        "two_finger_tap": np.array([20, 40, 38, 15,  8, 12, 22, 10], np.float32) * 1e-6,
        "index_press":    np.array([10,  8, 45, 55, 40, 12,  8, 15], np.float32) * 1e-6,
        "three_pinch":    np.array([35, 42, 12, 10, 12, 35, 48, 30], np.float32) * 1e-6,
        "all_press":      np.array([45, 48, 15, 14, 42, 50, 52, 46], np.float32) * 1e-6,
        "pen_hover":      np.array([38, 22, 12, 10, 10, 14, 18, 32], np.float32) * 1e-6,
        "pen_draw":       np.array([42, 52, 22, 18, 14, 18, 30, 36], np.float32) * 1e-6,
    }

    spans = []
    cur_t = 1.2
    sp_i = 0
    for rep in range(3):
        for cname, amp in templates.items():
            kind = CLASS_BY_NAME[cname].kind
            sp_i += 1
            if kind == "timeframe":
                # Loose keybind bracket [cur_t .. cur_t + 0.85 s] with 2 taps inside!
                s0 = int(cur_t * fs)
                s1 = int((cur_t + 0.85) * fs)
                for tap_off in (0.20, 0.52):
                    a = int((cur_t + tap_off) * fs)
                    b = int((cur_t + tap_off + 0.09) * fs)
                    emg[a:b] += rng.normal(0.0, 1.0, size=(b - a, 8)).astype(np.float32) * amp[None, :]
                    ia = int((cur_t + tap_off) * imu_fs)
                    ib = min(m, ia + 5)
                    imu[ia:ib, 2] += 0.65 if cname != "thumb_tap" else 0.45
                    if cname == "thumb_tap":
                        imu[ia:ib, 0] += 0.45
                spans.append({"id": f"sp_{sp_i:04d}", "label": cname, "kind": kind,
                              "start_sample": s0, "end_sample": s1, "source": "keybind", "discarded": False})
                cur_t += 1.05
            else:
                # Held gesture: 150 ms lead-in + 750 ms steady hold + 150 ms tail
                s0 = int(cur_t * fs)
                s1 = int((cur_t + 1.05) * fs)
                a = int((cur_t + 0.15) * fs)
                b = int((cur_t + 0.90) * fs)
                emg[a:b] += rng.normal(0.0, 1.0, size=(b - a, 8)).astype(np.float32) * amp[None, :]
                ia, ib = int((cur_t + 0.15) * imu_fs), min(m, int((cur_t + 0.90) * imu_fs))
                if cname == "three_pinch":
                    imu[ia:ib, 4] += 65.0  # wrist roll around Y
                elif cname == "index_press":
                    imu[ia:ib, 1] += 0.15 * np.sin(np.linspace(0, 2 * np.pi, ib - ia))  # forward/back table slide
                elif cname in ("all_press", "pen_draw"):
                    imu[ia:ib, 0] += 0.12 * np.sin(np.linspace(0, 2 * np.pi, ib - ia))
                spans.append({"id": f"sp_{sp_i:04d}", "label": cname, "kind": kind,
                              "start_sample": s0, "end_sample": s1, "source": "keybind", "discarded": False})
                cur_t += 1.25
            if cur_t > dur_s - 2.0:
                break
        if cur_t > dur_s - 2.0:
            break

    sdir.mkdir(parents=True, exist_ok=True)
    meta = {"rate": fs, "mains": 50.0, "n_samples": n, "board": "neurband_c"}
    np.savez(sdir / "stream.npz", emg=emg, sample_index=sample_index, imu=imu, imu_sample=imu_sample, meta=json.dumps(meta))
    (sdir / "labels.json").write_text(json.dumps({
        "version": 1, "session_id": sdir.name, "donning_id": donning_id, "hand": "right",
        "rate_hz": fs, "duration_s": dur_s, "spans": spans,
    }, indent=2))


def test_imu_tracker():
    # 1) Default Air-Mouse / Wrist Raycast mode: still = 0, yaw right = +dx, pitch up = +dy, pure roll = ~0 aim leak!
    trk = TableSlideTracker()
    ang = np.radians(25.0)
    # Pitched up 25 deg around Y (-ax = sin(25)) + rolled 30 deg around X (+ay = sin(30)*cos(25))
    still = np.tile(np.array([-np.sin(ang), np.sin(np.radians(30.0)) * np.cos(ang), np.cos(np.radians(30.0)) * np.cos(ang), 0.2, -0.3, 0.1], np.float32), (120, 1))
    trk.push_samples(still)
    trk.lock_heading()
    trk.push_samples(still)
    d_still = trk.drain_delta()
    assert abs(d_still["dx_px"]) < 2.0 and abs(d_still["dy_px"]) < 2.0, f"Drift while tilted still: {d_still}"
    assert d_still["stationary"] is True

    # Pure wrist roll along forearm axis (-90 dps on X) while pitched 25 deg & rolled 30 deg -> roll_deg > 15 AND ~0 cursor leak!
    roll = still[:60].copy()
    roll[:, 3] -= 90.0
    trk.push_samples(roll)
    d_roll = trk.drain_delta()
    assert d_roll["roll_deg"] > 15.0, f"Expected wrist roll deg > 15, got {d_roll}"
    assert abs(d_roll["dx_px"]) < 5.0 and abs(d_roll["dy_px"]) < 5.0, f"Raycast roll-decoupling leaked: {d_roll}"

    # Pure yaw right (-60 dps around Earth Z) -> positive dx!
    trk.push_samples(still); trk.drain_delta()
    yaw_r = still[:60].copy()
    yaw_r[:, 5] -= 60.0
    trk.push_samples(yaw_r)
    d_yaw = trk.drain_delta()
    assert d_yaw["dx_px"] > 100.0, f"Expected raycast rightward yaw dx > 100 px, got {d_yaw}"

    # 2) Pure Accel mode flat-table slide still works
    trk_a = TableSlideTracker(TrackerConfig(track_mode="accel"))
    flat = np.tile(np.array([0.0, 0.0, 1.0, 0.2, -0.3, 0.1], np.float32), (120, 1))
    trk_a.push_samples(flat); trk_a.lock_heading(); trk_a.drain_delta()
    slide = np.tile(flat[0], (100, 1))
    slide[:30, 1] += 0.20
    slide[60:90, 1] -= 0.20
    trk_a.push_samples(slide)
    d_move = trk_a.drain_delta()
    assert d_move["dx_px"] > 50.0, f"Expected accel rightward slide dx > 50 px, got {d_move}"
    print(f"OK imu_tracker: still_err=({d_still['dx_px']:.2f},{d_still['dy_px']:.2f})px, raycast_yaw_dx={d_yaw['dx_px']:.1f}px, roll={d_roll['roll_deg']:.1f}deg (roll_leak={d_roll['dx_px']:.2f},{d_roll['dy_px']:.2f}px), accel_dx={d_move['dx_px']:.1f}px")


def test_fsm_compound():
    fsm = GestureFSM()
    zero_imu = {"dx_px": 0.0, "dy_px": 0.0, "dy_m": 0.0, "pan_dx_px": 0.0, "pan_dy_px": 0.0, "roll_deg": 0.0}

    # 1) 2x index_tap + lift (no index_press) -> fires cycle_tool after disambiguation window
    evts = []
    modes_dt = []
    for step_i in range(45):
        p = np.zeros(len(CLASS_NAMES), np.float32)
        if step_i in (5, 6, 18, 19):
            p[CLASS_INDEX["index_tap"]] = 0.92
        else:
            p[0] = 0.95
        out = fsm.step(p, zero_imu, dt_s=0.02)
        evts.extend(out["events"])
        modes_dt.append(out["mode"])
    assert "cycle_tool" in evts, f"Expected cycle_tool on 2x index_tap + lift, got {evts}"
    assert "brush_size" not in modes_dt, f"Unexpected brush_size on lift: {modes_dt}"

    # 2) Bare index_press without preceding 2x index_tap -> must NOT enter brush_size
    for _ in range(12):
        p = np.zeros(len(CLASS_NAMES), np.float32)
        p[CLASS_INDEX["index_press"]] = 0.92
        out = fsm.step(p, {**zero_imu, "dy_m": 0.01}, dt_s=0.02)
        assert out["mode"] == "idle", f"Bare index_press should stay idle, got {out['mode']}"
    for _ in range(6):
        p = np.zeros(len(CLASS_NAMES), np.float32); p[0] = 0.98
        fsm.step(p, zero_imu, dt_s=0.02)

    # 3) 2x index_tap + hold index_press + forward table slide -> brush_size (NO cycle_tool!), holds until release
    fsm.reset()
    evts_bs = []
    bs_modes = []
    bs_total = 0.0
    for step_i in range(55):
        p = np.zeros(len(CLASS_NAMES), np.float32)
        if step_i in (4, 5, 16, 17):
            p[CLASS_INDEX["index_tap"]] = 0.92
        elif 18 <= step_i <= 42:
            p[CLASS_INDEX["index_press"]] = 0.92
        else:
            p[0] = 0.95
        imu_d = {**zero_imu, "dy_m": 0.004} if 20 <= step_i <= 40 else zero_imu
        out = fsm.step(p, imu_d, dt_s=0.02)
        evts_bs.extend(out["events"])
        bs_modes.append(out["mode"])
        bs_total += out["brush_delta"]
    assert "cycle_tool" not in evts_bs, f"cycle_tool must NOT fire when holding index_press: {evts_bs}"
    assert "brush_size" in bs_modes and bs_modes[-1] == "idle", f"Bad brush_size lifecycle: {bs_modes}"
    assert bs_total > 10.0, f"Expected positive brush_delta from forward table slide, got {bs_total}"

    # 4) three_pinch + wrist roll -> zoom (with sticky-hold dip immunity!)
    fsm.reset()
    zoom_total = 0.0
    z_modes = []
    for step_i in range(32):
        p = np.zeros(len(CLASS_NAMES), np.float32)
        if step_i < 10 or (13 <= step_i < 18):
            p[CLASS_INDEX["three_pinch"]] = 0.92
        elif 10 <= step_i < 13:
            # Brief 60 ms flicker toward pen_hover MUST NOT break sticky zoom!
            p[CLASS_INDEX["pen_hover"]] = 0.80
        else:
            p[0] = 0.96
        out = fsm.step(p, {**zero_imu, "roll_deg": 4.0}, dt_s=0.02)
        zoom_total += out["zoom_delta"]
        z_modes.append(out["mode"])
    assert zoom_total > 0.1, f"Expected wrist-roll zoom_delta on three_pinch, got {zoom_total}"
    assert "pen_hover" not in z_modes, f"Sticky zoom should never teleport into pen_hover on a 60 ms dip: {z_modes}"
    assert z_modes[-1] == "idle", f"Zoom should cleanly exit to idle after sustained rest: {z_modes}"

    # 5) pen_hover -> pen_draw -> pen_hover -> rest
    fsm.reset()
    modes = []
    for step_i in range(42):
        p = np.zeros(len(CLASS_NAMES), np.float32)
        if step_i < 8:
            p[CLASS_INDEX["pen_hover"]] = 0.90
        elif step_i < 18:
            p[CLASS_INDEX["pen_draw"]] = 0.90
        elif step_i < 26:
            p[CLASS_INDEX["pen_hover"]] = 0.90
        else:
            p[0] = 0.96
        out = fsm.step(p, {"dx_px": 4.0, "dy_px": -2.0, "dy_m": 0.0, "pan_dx_px": 0, "pan_dy_px": 0, "roll_deg": 0},
                       rms_uv=np.full(8, 90.0, np.float32), dt_s=0.02)
        modes.append(out["mode"])
    assert "pen_hover" in modes and "pen_draw" in modes and modes[-1] == "idle", f"Bad hover/draw transitions: {modes}"
    print(f"OK fsm_compound: 2x-tap lift vs hold-press brush_size (+{bs_total:.1f}px), sticky wrist-roll zoom (+{zoom_total:.2f}), & hover<->draw verified")


def test_train_and_runtime():
    import ml.schema as S
    import ml.trainer as T
    import ml.runtime as R

    tmp = Path(tempfile.mkdtemp(prefix="nb_ml_test_"))
    orig_sess, orig_mod = S.SESSIONS_DIR, S.MODELS_DIR
    try:
        S.SESSIONS_DIR = T.SESSIONS_DIR = R.SESSIONS_DIR = tmp / "sessions"
        S.MODELS_DIR = T.MODELS_DIR = R.MODELS_DIR = tmp / "models"
        _make_synth_session(S.SESSIONS_DIR / "s1_d1", "donning_1", seed=1)
        _make_synth_session(S.SESSIONS_DIR / "s2_d2", "donning_2", seed=2)

        store = SessionStore(S.SESSIONS_DIR)
        trimmed = store.auto_trim_session("s1_d1")
        tap_sp = next(sp for sp in trimmed["spans"] if sp["label"] == "index_tap")
        assert len(tap_sp.get("trim_spans", [])) == 2, f"Expected 2 auto-trimmed tap bursts, got {tap_sp}"

        # Train CausalTCN on RTX 3090 CUDA
        t0 = time.monotonic()
        res_tcn = train_model(["s1_d1", "s2_d2"], arch="tcn", epochs=18, model_name="test_tcn")
        dt_tcn = time.monotonic() - t0
        print(f"OK CausalTCN ({res_tcn['device']} {res_tcn['gpu_name']}): {res_tcn['n_params']} params, "
              f"int8~{res_tcn['est_int8_flash_bytes']/1024:.1f}KB, split={res_tcn['split']}, "
              f"val_macro_f1={res_tcn['val_macro_f1']}, null_fp/min={res_tcn['null_fp_per_min']}, {dt_tcn:.2f}s")
        assert res_tcn["val_macro_f1"] > 0.85, f"Low TCN F1: {res_tcn}"

        # Train MLP baseline
        res_mlp = train_model(["s1_d1", "s2_d2"], arch="mlp", epochs=15, model_name="test_mlp")
        print(f"OK FrameMLP ({res_mlp['device']}): val_macro_f1={res_mlp['val_macro_f1']}, {res_mlp['train_seconds']:.2f}s")
        assert res_mlp["val_macro_f1"] > 0.80

        # Test streaming MLRuntime speed
        rt = MLRuntime()
        rt.load_model("test_tcn")
        rt.inference_enabled = True
        d = np.load(S.SESSIONS_DIR / "s2_d2" / "stream.npz")
        emg, imu, imu_s = d["emg"][:4000], d["imu"][:416], d["imu_sample"][:416]
        t_inf = time.monotonic()
        n_out = 0
        for i in range(0, len(emg), 8):  # 8-sample BLE packets
            mask = (imu_s >= i) & (imu_s < i + 8)
            if np.any(mask):
                rt.push_imu(imu[mask], imu_s[mask])
            n_out += len(rt.push_emg(emg[i:i + 8], i))
        ms_per_frame = (time.monotonic() - t_inf) * 1000.0 / max(1, n_out)
        print(f"OK MLRuntime live inference: {n_out} frames @ {ms_per_frame:.2f} ms/frame (budget 20.0 ms)")
        assert n_out >= 90 and ms_per_frame < 5.0
    finally:
        S.SESSIONS_DIR = T.SESSIONS_DIR = R.SESSIONS_DIR = orig_sess
        S.MODELS_DIR = T.MODELS_DIR = R.MODELS_DIR = orig_mod
        shutil.rmtree(tmp, ignore_errors=True)


def test_contact_and_invalidate():
    # 1) Per-pod contact quality detector (passive 50 Hz Goertzel + DC + rail/loff)
    mon = ContactQualityMonitor(emg_fs=2000.0, mains_hz=50.0)
    rng = np.random.default_rng(7)
    t = np.arange(1200) / 2000.0
    raw = rng.normal(0.0, 4e-6, size=(1200, 8)).astype(np.float32)
    raw[:, 0] += 3e-6 * np.sin(2 * np.pi * 50.0 * t)       # Pod 1: clean contact
    raw[:, 1] += 350e-6 * np.sin(2 * np.pi * 50.0 * t)     # Pod 2: poor high-impedance 50 Hz hum
    raw[:, 2] += 1500e-6 * np.sin(2 * np.pi * 50.0 * t)    # Pod 3: open electrode huge 50 Hz
    mon.push_raw_emg(raw)
    mon.push_diag({"dc_mv": [10, 40, 20, 15, 20, 15, 10, 10], "loff_p": (1 << 3), "loff_n": 0, "rail": 0, "clip": 0})
    rep = mon.evaluate()
    st = [p["status"] for p in rep["pods"]]
    assert st[0] == "good", f"Expected Pod 1 good, got {rep['pods'][0]}"
    assert st[1] == "poor", f"Expected Pod 2 poor, got {rep['pods'][1]}"
    assert st[2] == "open", f"Expected Pod 3 open, got {rep['pods'][2]}"
    assert st[3] == "open", f"Expected Pod 4 open (loff_p), got {rep['pods'][3]}"
    print(f"OK contact_quality: pods 1..4 = {st[:4]} (hum_uv={[p['hum_uv'] for p in rep['pods'][:3]]})")

    # 2) Last-10s invalidate rounding back to straddling gesture start + TCN guard
    doc = {
        "spans": [
            {"id": "sp_1", "label": "index_press", "kind": "held", "start_sample": 10000, "end_sample": 14000, "discarded": False},
            {"id": "sp_2", "label": "pen_draw", "kind": "held", "start_sample": 39000, "end_sample": 42000, "discarded": False},
            {"id": "sp_3", "label": "index_tap", "kind": "timeframe", "start_sample": 50000, "end_sample": 52000, "discarded": False},
        ],
        "invalid_spans": [],
    }
    # now=60000 -> raw_start = 60000 - 20000 = 40000, which lands INSIDE sp_2 [39000..42000] -> MUST round back to 39000!
    inv = SessionStore.invalidate_recent(doc, now_sample=60000, window_s=10.0, rate_hz=2000.0)
    assert inv["start_sample"] == 39000 and inv["end_sample"] == 60000, f"Bad rounding: {inv}"
    assert doc["spans"][0]["discarded"] is False
    assert doc["spans"][1]["discarded"] is True and doc["spans"][2]["discarded"] is True
    print(f"OK invalidate_recent: rounded 40000 -> {inv['start_sample']} (discarded {inv['discarded_spans']})")


if __name__ == "__main__":
    print(f"PyTorch {torch.__version__}, CUDA available={torch.cuda.is_available()}, "
          f"devices={torch.cuda.device_count()}")
    test_contact_and_invalidate()
    test_imu_tracker()
    test_fsm_compound()
    test_train_and_runtime()
    print("ALL ML PIPELINE TESTS PASSED!")
