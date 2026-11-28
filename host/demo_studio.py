#!/usr/bin/env python3
"""Standalone Neurband Demo Video Studio (http://127.0.0.1:8770).

Connects to the running neurband_live.py server (ws://127.0.0.1:8765) for live band data +
real-time Typing CTC model outputs, while managing a live scrcpy phone camera feed and
recording frame-synchronized demo takes to data/demos/<take_id>/:
  - camera.mp4          (1080p H.264 phone video)
  - camera_frames.csv   (frame_idx, t_mono_ns, t_rel_s for exact post-processing sync)
  - band_stream.npz     (full 2000 Hz 8-ch EMG + 208 Hz IMU + diag + pkt_rx_mono_ns)
  - typing_events.jsonl (50 Hz CTC probs, top-5, emitted tokens, typed text, t_mono_ns)
  - sync_manifest.json  (shared CLOCK_MONOTONIC offsets, model id, decoder cfg, final text)
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
from aiohttp import web

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEMOS_DIR = ROOT / "data" / "demos"
RECORDINGS_DIR = ROOT / "recordings"
HTML_PATH = HERE / "demo_studio.html"

DEFAULT_SCRCPY_ARGS = (
    "--video-source=camera --camera-facing=back "
    "--camera-size=1920x1080 --no-audio --capture-orientation=180"
)


class CameraPipeline:
    """Manages scrcpy -> FIFO -> ffmpeg (MJPEG frames) -> live preview + on-demand H.264 MP4 recording."""

    def __init__(self):
        self.running = False
        self.status = "stopped"
        self.error: Optional[str] = None
        self.args_str = DEFAULT_SCRCPY_ARGS
        self.fps = 0.0
        self.frame_count = 0
        self.last_frame: Optional[bytes] = None
        self.last_frame_mono_ns = 0
        self._frame_cond = threading.Condition()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._scrcpy_proc: Optional[subprocess.Popen] = None
        self._dec_proc: Optional[subprocess.Popen] = None
        self._fifo_path: Optional[Path] = None

        # Active take recording state (protected by _rec_lock)
        self._rec_lock = threading.Lock()
        self._enc_proc: Optional[subprocess.Popen] = None
        self._csv_fp = None
        self._rec_t0_ns = 0
        self._rec_frames = 0
        self._rec_first_ns: Optional[int] = None
        self._rec_last_ns: Optional[int] = None

    def start(self, args_str: Optional[str] = None) -> dict:
        if self.running:
            return self.snapshot()
        if args_str is not None and args_str.strip():
            self.args_str = args_str.strip()
        self.error = None
        self.status = "starting"
        self.frame_count = 0
        self.fps = 0.0
        self._stop_ev.clear()
        self.running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        return self.snapshot()

    def stop(self) -> dict:
        self._stop_ev.set()
        self.stop_recording()
        for p in (self._scrcpy_proc, self._dec_proc):
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        for p in (self._scrcpy_proc, self._dec_proc):
            if p is not None and p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
        self._scrcpy_proc = None
        self._dec_proc = None
        if self._fifo_path and self._fifo_path.exists():
            try:
                self._fifo_path.unlink()
            except Exception:
                pass
        self._fifo_path = None
        self.running = False
        self.status = "stopped"
        with self._frame_cond:
            self._frame_cond.notify_all()
        return self.snapshot()

    def start_recording(self, out_mp4: Path, out_csv: Path, t0_mono_ns: int) -> None:
        with self._rec_lock:
            self._stop_recording_unlocked()
            # Re-encode incoming JPEG frames cleanly to H.264 MP4 with zero drop to live preview
            enc_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-use_wallclock_as_timestamps", "1",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-i", "-",
                "-fps_mode", "vfr",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                str(out_mp4),
            ]
            self._enc_proc = subprocess.Popen(
                enc_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            self._csv_fp = open(out_csv, "w", buffering=1)
            self._csv_fp.write("frame_idx,t_mono_ns,t_rel_s\n")
            self._rec_t0_ns = int(t0_mono_ns)
            self._rec_frames = 0
            self._rec_first_ns = None
            self._rec_last_ns = None

    def stop_recording(self) -> dict:
        with self._rec_lock:
            return self._stop_recording_unlocked()

    def _stop_recording_unlocked(self) -> dict:
        info = {
            "video_frames": self._rec_frames,
            "video_first_mono_ns": self._rec_first_ns,
            "video_last_mono_ns": self._rec_last_ns,
        }
        if self._enc_proc is not None:
            try:
                if self._enc_proc.stdin:
                    self._enc_proc.stdin.close()
                self._enc_proc.wait(timeout=8.0)
            except Exception:
                try:
                    self._enc_proc.kill()
                except Exception:
                    pass
            self._enc_proc = None
        if self._csv_fp is not None:
            try:
                self._csv_fp.close()
            except Exception:
                pass
            self._csv_fp = None
        self._rec_frames = 0
        self._rec_first_ns = None
        self._rec_last_ns = None
        return info

    def _run_loop(self) -> None:
        """Connect directly to scrcpy-server's raw H.264 TCP stream for <1s startup & 30 fps live preview."""
        sock: Optional[socket.socket] = None
        port = 27183
        dev: Optional[str] = None
        try:
            user_args = shlex.split(self.args_str)
            camera_facing = "back"
            camera_size = "1920x1080"
            orientation = "180"
            i = 0
            while i < len(user_args):
                a = user_args[i]
                if a == "-s" and i + 1 < len(user_args):
                    dev = user_args[i + 1]; i += 2; continue
                elif a.startswith("--serial="):
                    dev = a.split("=", 1)[1]
                elif a.startswith("--camera-facing="):
                    camera_facing = a.split("=", 1)[1]
                elif a.startswith("--camera-size="):
                    camera_size = a.split("=", 1)[1]
                elif a.startswith("--orientation=") or a.startswith("--capture-orientation="):
                    orientation = a.split("=", 1)[1]
                i += 1

            adb_base = ["adb"] + (["-s", dev] if dev else [])
            if dev and ":" in dev:
                subprocess.run(["adb", "connect", dev], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)

            self.status = "pushing"
            subprocess.run(adb_base + ["shell", "pkill -f com.genymobile.scrcpy.Server 2>/dev/null || true"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            scrcpy_jar = "/usr/share/scrcpy/scrcpy-server"
            subprocess.run(adb_base + ["push", scrcpy_jar, "/data/local/tmp/scrcpy-server.jar"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
            subprocess.run(adb_base + ["forward", f"tcp:{port}", "localabstract:scrcpy"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5)

            ver_out = subprocess.check_output(["scrcpy", "--version"], text=True, timeout=5)
            scrcpy_ver = ver_out.splitlines()[0].split()[1] if ver_out.splitlines() else "5.0.1"

            srv_cmd = adb_base + [
                "shell",
                "CLASSPATH=/data/local/tmp/scrcpy-server.jar",
                "app_process", "/", "com.genymobile.scrcpy.Server", scrcpy_ver,
                "tunnel_forward=true", "audio=false", "control=false", "cleanup=false",
                "video_source=camera", f"camera_facing={camera_facing}",
                f"camera_size={camera_size}", f"capture_orientation={orientation}",
                "video_bit_rate=12000000", "max_fps=30",
                "video_codec_options=i-frame-interval=1",
                "send_device_meta=false", "send_frame_meta=false", "send_dummy_byte=false",
            ]
            self._scrcpy_proc = subprocess.Popen(srv_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.status = "connecting"

            init_buf = bytearray()
            for _ in range(50):
                if self._stop_ev.is_set():
                    return
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=1.5)
                    c = s.recv(4096)
                    if c:
                        sock = s
                        init_buf.extend(c)
                        break
                    s.close()
                except Exception:
                    pass
                time.sleep(0.1)

            if sock is None:
                raise RuntimeError("Could not connect to phone scrcpy-server (check ADB / IP)")

            sock.settimeout(2.0)
            while b"\x00\x00\x00\x01" not in init_buf and not self._stop_ev.is_set():
                c = sock.recv(4096)
                if not c:
                    raise RuntimeError("Phone closed video stream before H.264 start")
                init_buf.extend(c)
            nal_pos = init_buf.find(b"\x00\x00\x00\x01")

            dec_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-probesize", "300000", "-analyzeduration", "300000",
                "-threads", "2", "-f", "h264", "-i", "pipe:0",
                "-threads", "2",
                "-vf", "scale=960:-1:in_range=limited:out_range=full,format=yuvj420p",
                "-q:v", "5", "-flush_packets", "1", "-f", "mjpeg", "pipe:1",
            ]
            self._dec_proc = subprocess.Popen(
                dec_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
            )
            assert self._dec_proc.stdin is not None and self._dec_proc.stdout is not None
            in_fd = self._dec_proc.stdin.fileno()
            out_fd = self._dec_proc.stdout.fileno()

            def _write_all(fd: int, data: bytes) -> None:
                mv = memoryview(data)
                while mv:
                    n = os.write(fd, mv)
                    mv = mv[n:]

            def _pump_h264():
                try:
                    _write_all(in_fd, bytes(init_buf[nal_pos:]))
                    while not self._stop_ev.is_set():
                        try:
                            chunk = sock.recv(65536)
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        _write_all(in_fd, chunk)
                except Exception:
                    pass
                finally:
                    try:
                        if self._dec_proc and self._dec_proc.stdin:
                            self._dec_proc.stdin.close()
                    except Exception:
                        pass

            pump_th = threading.Thread(target=_pump_h264, daemon=True)
            pump_th.start()

            buf = bytearray()
            fps_t0 = time.monotonic()
            fps_n = 0

            while not self._stop_ev.is_set():
                chunk = os.read(out_fd, 65536)
                if not chunk:
                    break
                buf.extend(chunk)
                # Extract complete JPEG frames (\xff\xd8 ... \xff\xd9)
                while True:
                    soi = buf.find(b"\xff\xd8")
                    if soi < 0:
                        if len(buf) > 2:
                            del buf[:-2]
                        break
                    if soi > 0:
                        del buf[:soi]
                    eoi = buf.find(b"\xff\xd9", 2)
                    if eoi < 0:
                        break
                    frame = bytes(buf[:eoi + 2])
                    del buf[:eoi + 2]

                    now_ns = time.monotonic_ns()
                    self.status = "live"
                    self.frame_count += 1
                    fps_n += 1
                    dt = time.monotonic() - fps_t0
                    if dt >= 1.0:
                        self.fps = round(fps_n / dt, 1)
                        fps_t0 = time.monotonic()
                        fps_n = 0

                    with self._frame_cond:
                        self.last_frame = frame
                        self.last_frame_mono_ns = now_ns
                        self._frame_cond.notify_all()

                    with self._rec_lock:
                        if self._enc_proc is not None and self._enc_proc.stdin is not None:
                            try:
                                self._enc_proc.stdin.write(frame)
                                if self._rec_first_ns is None:
                                    self._rec_first_ns = now_ns
                                self._rec_last_ns = now_ns
                                if self._csv_fp is not None:
                                    rel = (now_ns - self._rec_t0_ns) / 1e9
                                    self._csv_fp.write(f"{self._rec_frames},{now_ns},{rel:.6f}\n")
                                self._rec_frames += 1
                            except BrokenPipeError:
                                pass

            if not self._stop_ev.is_set():
                self.error = "Phone camera stream ended"
                self.status = "error"
            else:
                self.status = "stopped"
        except Exception as e:
            self.error = str(e)
            self.status = "error"
        finally:
            self.running = False
            self.stop_recording()
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            for p in (self._scrcpy_proc, self._dec_proc):
                if p is not None and p.poll() is None:
                    try:
                        p.terminate()
                    except Exception:
                        pass
            with self._frame_cond:
                self._frame_cond.notify_all()

    def snapshot(self) -> dict:
        return {
            "running": self.running,
            "status": self.status,
            "error": self.error,
            "args": self.args_str,
            "fps": self.fps,
            "frame_count": self.frame_count,
        }


class DemoStudioHub:
    """Bridges neurband_live.py WS/REST + CameraPipeline + synchronized demo take recording."""

    def __init__(self, live_url: str = "http://127.0.0.1:8765"):
        self.live_url = live_url.rstrip("/")
        self.live_ws_url = self.live_url.replace("http://", "ws://").replace("https://", "wss://") + "/ws"
        self.camera = CameraPipeline()
        self.clients: set[web.WebSocketResponse] = set()
        self.live_connected = False
        self.live_ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self.live_state: dict = {}
        self.typing_status: dict = {}
        self.typed_text = ""

        # Active demo take state
        self.recording = False
        self.take_id: Optional[str] = None
        self.take_dir: Optional[Path] = None
        self.take_t0_ns = 0
        self.take_t0_wall = 0.0
        self._events_fp = None
        self._event_count = 0
        self._band_rec_started = False
        self._band_npz_before: set[str] = set()
        DEMOS_DIR.mkdir(parents=True, exist_ok=True)

    async def broadcast(self, msg: dict) -> None:
        if not self.clients:
            return
        raw = json.dumps(msg)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_str(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def studio_snapshot(self) -> dict:
        return {
            "type": "studio_status",
            "live_connected": self.live_connected,
            "live_state": self.live_state,
            "typing_status": self.typing_status,
            "camera": self.camera.snapshot(),
            "recording": self.recording,
            "take_id": self.take_id,
            "take_elapsed_s": round((time.monotonic_ns() - self.take_t0_ns) / 1e9, 1) if self.recording else 0.0,
            "typed_text": self.typed_text,
            "takes": self.list_takes(),
        }

    def list_takes(self) -> List[dict]:
        out: List[dict] = []
        if not DEMOS_DIR.exists():
            return out
        for d in sorted(DEMOS_DIR.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            mp = d / "sync_manifest.json"
            m = json.loads(mp.read_text()) if mp.exists() else {"take_id": d.name}
            files = []
            for fn in ("camera.mp4", "camera_frames.csv", "band_stream.npz", "typing_events.jsonl", "sync_manifest.json"):
                fp = d / fn
                if fp.exists():
                    files.append({"name": fn, "mb": round(fp.stat().st_size / (1024 * 1024), 2)})
            m["take_id"] = d.name
            m["files"] = files
            out.append(m)
        return out[:20]

    def _apply_token(self, tok: str) -> None:
        if tok in ("←", "→", "↑", "↓"):
            return
        if tok == "\b":
            self.typed_text = self.typed_text[:-1]
        else:
            self.typed_text += tok

    async def live_bridge_loop(self) -> None:
        """Persistent WebSocket client to neurband_live.py (port 8765)."""
        while True:
            try:
                async with aiohttp.ClientSession() as sess:
                    async with sess.ws_connect(self.live_ws_url, heartbeat=15) as ws:
                        self.live_ws = ws
                        self.live_connected = True
                        await self.broadcast(self.studio_snapshot())
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                continue
                            data = json.loads(msg.data)
                            t = data.get("type")
                            now_ns = time.monotonic_ns()
                            if t == "state":
                                self.live_state = data
                                await self.broadcast({"type": "live_state", "state": data})
                            elif t == "typing_status":
                                self.typing_status = data
                                await self.broadcast({"type": "typing_status", "status": data})
                            elif t == "telemetry":
                                await self.broadcast({"type": "telemetry", "data": data})
                            elif t == "typing_frames":
                                for f in data.get("frames") or []:
                                    if f.get("emitted"):
                                        self._apply_token(f["emitted"])
                                    if self.recording and self._events_fp is not None:
                                        rec = {
                                            "t_mono_ns": now_ns,
                                            "t_rel_s": round((now_ns - self.take_t0_ns) / 1e9, 4),
                                            "sample_index": f.get("sample_index"),
                                            "blank_prob": f.get("blank_prob"),
                                            "top5": f.get("top5"),
                                            "emitted": f.get("emitted"),
                                            "emg_uv": f.get("emg_uv"),
                                            "text": self.typed_text,
                                        }
                                        self._events_fp.write(json.dumps(rec) + "\n")
                                        self._event_count += 1
                                await self.broadcast({
                                    "type": "typing_frames",
                                    "frames": data.get("frames") or [],
                                    "typed_text": self.typed_text,
                                })
                            elif t == "typing_emit":
                                tok = data.get("token")
                                if tok:
                                    self._apply_token(tok)
                                    if self.recording and self._events_fp is not None:
                                        self._events_fp.write(json.dumps({
                                            "t_mono_ns": now_ns,
                                            "t_rel_s": round((now_ns - self.take_t0_ns) / 1e9, 4),
                                            "emitted": tok,
                                            "prob": data.get("prob"),
                                            "source": data.get("source"),
                                            "text": self.typed_text,
                                        }) + "\n")
                                        self._event_count += 1
                                    await self.broadcast({"type": "typing_emit", "token": tok, "typed_text": self.typed_text})
            except Exception:
                pass
            finally:
                self.live_ws = None
                self.live_connected = False
                await self.broadcast({"type": "live_disconnected"})
            await asyncio.sleep(1.5)

    async def start_take(self, clear_text: bool = True) -> dict:
        if self.recording:
            return self.studio_snapshot()
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.take_id = f"demo_{ts}"
        self.take_dir = DEMOS_DIR / self.take_id
        self.take_dir.mkdir(parents=True, exist_ok=True)
        if clear_text:
            self.typed_text = ""

        self.take_t0_ns = time.monotonic_ns()
        self.take_t0_wall = time.time()
        self._event_count = 0
        self._events_fp = open(self.take_dir / "typing_events.jsonl", "w", buffering=1)

        # 1. Start synchronized video MP4 + per-frame monotonic CSV (if camera preview is running)
        if self.camera.running:
            self.camera.start_recording(
                self.take_dir / "camera.mp4",
                self.take_dir / "camera_frames.csv",
                self.take_t0_ns,
            )

        # 2. Trigger full raw band recording on neurband_live.py (if streaming & not already recording)
        self._band_rec_started = False
        self._band_npz_before = {p.name for p in RECORDINGS_DIR.glob("neurband_*.npz")} if RECORDINGS_DIR.exists() else set()
        if self.live_ws is not None and self.live_state.get("ble_state") == "streaming" and not self.live_state.get("recording"):
            await self.live_ws.send_str(json.dumps({"action": "record"}))
            self._band_rec_started = True

        self.recording = True
        await self.broadcast(self.studio_snapshot())
        return self.studio_snapshot()

    async def stop_take(self) -> dict:
        if not self.recording:
            return self.studio_snapshot()
        t1_ns = time.monotonic_ns()
        self.recording = False
        dur_s = round((t1_ns - self.take_t0_ns) / 1e9, 3)

        # 1. Stop camera MP4 encoding cleanly (live preview stays running!)
        vid_info = self.camera.stop_recording()

        # 2. Close typing events log
        if self._events_fp is not None:
            try:
                self._events_fp.close()
            except Exception:
                pass
            self._events_fp = None

        # 3. Stop full raw band recording on neurband_live.py and copy the saved .npz into take_dir
        band_npz_rel = None
        band_first_ns = None
        if self._band_rec_started and self.live_ws is not None:
            await self.live_ws.send_str(json.dumps({"action": "record"}))
            # Wait up to 4s for neurband_live.py to flush recordings/neurband_*.npz
            new_file: Optional[Path] = None
            for _ in range(40):
                await asyncio.sleep(0.1)
                if RECORDINGS_DIR.exists():
                    cur = {p.name for p in RECORDINGS_DIR.glob("neurband_*.npz")}
                    diff = sorted(cur - self._band_npz_before)
                    if diff:
                        cand = RECORDINGS_DIR / diff[-1]
                        if cand.stat().st_size > 0:
                            new_file = cand
                            break
            if new_file is not None and self.take_dir is not None:
                dst = self.take_dir / "band_stream.npz"
                shutil.copy2(new_file, dst)
                band_npz_rel = dst.name
                try:
                    import numpy as np
                    with np.load(dst, allow_pickle=True) as z:
                        if "pkt_rx_mono_ns" in z and len(z["pkt_rx_mono_ns"]):
                            band_first_ns = int(z["pkt_rx_mono_ns"][0])
                except Exception:
                    pass

        # 4. Write sync_manifest.json with exact shared-clock offsets
        v_first = vid_info.get("video_first_mono_ns")
        v_last = vid_info.get("video_last_mono_ns")
        v_frames = int(vid_info.get("video_frames") or 0)
        v_fps = round(v_frames / max(1e-3, (v_last - v_first) / 1e9), 2) if (v_first and v_last and v_last > v_first) else 0.0
        manifest = {
            "take_id": self.take_id,
            "created": datetime.datetime.now().isoformat(timespec="seconds"),
            "duration_s": dur_s,
            "t0_mono_ns": self.take_t0_ns,
            "t1_mono_ns": t1_ns,
            "t0_wall_s": round(self.take_t0_wall, 4),
            "model_id": self.typing_status.get("model_id"),
            "decoder_config": self.typing_status.get("decoder_config"),
            "final_text": self.typed_text,
            "typing_event_count": self._event_count,
            "video_frames": v_frames,
            "video_fps_actual": v_fps,
            "video_first_mono_ns": v_first,
            "band_first_mono_ns": band_first_ns,
            "video_minus_band_s": round((v_first - band_first_ns) / 1e9, 4) if (v_first and band_first_ns) else None,
            "band_stream": band_npz_rel,
        }
        if self.take_dir is not None:
            (self.take_dir / "sync_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

        self.take_id = None
        self.take_dir = None
        await self.broadcast(self.studio_snapshot())
        return self.studio_snapshot()


# ====================================================================== HTTP / WS routes
def make_app(live_url: str) -> web.Application:
    hub = DemoStudioHub(live_url=live_url)
    app = web.Application()
    app["hub"] = hub

    async def index(request):
        return web.Response(text=HTML_PATH.read_text(), content_type="text/html")

    async def api_status(request):
        return web.json_response(hub.studio_snapshot())

    async def api_camera_start(request):
        body = await request.json() if request.can_read_body else {}
        st = hub.camera.start(body.get("args"))
        await hub.broadcast(hub.studio_snapshot())
        return web.json_response(st)

    async def api_camera_stop(request):
        st = hub.camera.stop()
        await hub.broadcast(hub.studio_snapshot())
        return web.json_response(st)

    async def api_camera_mjpeg(request):
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-cache, no-store",
            },
        )
        await resp.prepare(request)
        loop = asyncio.get_running_loop()
        last_sent_ns = 0

        def _wait_next(prev_ns: int):
            with hub.camera._frame_cond:
                hub.camera._frame_cond.wait_for(
                    lambda: (hub.camera.last_frame_mono_ns != prev_ns and hub.camera.last_frame is not None) or not hub.camera.running,
                    timeout=1.0,
                )
                return hub.camera.last_frame, hub.camera.last_frame_mono_ns, hub.camera.running

        try:
            while True:
                frame, f_ns, running = await loop.run_in_executor(None, _wait_next, last_sent_ns)
                if not running and frame is None:
                    break
                if frame is not None and f_ns != last_sent_ns:
                    last_sent_ns = f_ns
                    part = (
                        b"--frame\r\nContent-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(frame)}\r\n\r\n".encode()
                        + frame
                        + b"\r\n"
                    )
                    await resp.write(part)
                elif not running:
                    break
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        return resp

    async def api_take_start(request):
        body = await request.json() if request.can_read_body else {}
        return web.json_response(await hub.start_take(clear_text=bool(body.get("clear_text", True))))

    async def api_take_stop(request):
        return web.json_response(await hub.stop_take())

    async def api_clear_text(request):
        hub.typed_text = ""
        await hub.broadcast({"type": "text_cleared"})
        return web.json_response({"ok": True})

    async def api_proxy_live(request):
        """Proxy typing model / inference / decoder REST calls straight to neurband_live.py."""
        sub = request.match_info["tail"]
        url = f"{hub.live_url}/api/{sub}"
        body = await request.read()
        async with aiohttp.ClientSession() as sess:
            async with sess.request(request.method, url, data=body or None, headers={"Content-Type": "application/json"}) as r:
                txt = await r.text()
                return web.Response(text=txt, status=r.status, content_type="application/json")

    async def ws_handler(request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        hub.clients.add(ws)
        await ws.send_str(json.dumps(hub.studio_snapshot()))
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    d = json.loads(msg.data)
                    if d.get("action") == "set_text":
                        hub.typed_text = str(d.get("text") or "")
        finally:
            hub.clients.discard(ws)
        return ws

    async def on_startup(app):
        app["bridge_task"] = asyncio.create_task(hub.live_bridge_loop())

    async def on_cleanup(app):
        app["bridge_task"].cancel()
        hub.camera.stop()

    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/camera/start", api_camera_start)
    app.router.add_post("/api/camera/stop", api_camera_stop)
    app.router.add_get("/api/camera.mjpeg", api_camera_mjpeg)
    app.router.add_post("/api/take/start", api_take_start)
    app.router.add_post("/api/take/stop", api_take_stop)
    app.router.add_post("/api/text/clear", api_clear_text)
    app.router.add_route("*", "/api/live/{tail:.*}", api_proxy_live)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    ap = argparse.ArgumentParser(description="Neurband Demo Video Studio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--live-url", default="http://127.0.0.1:8765")
    args = ap.parse_args()
    print(f"Neurband Demo Studio running at http://{args.host}:{args.port} (bridged to {args.live_url})", flush=True)
    web.run_app(make_app(args.live_url), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
