/* neurband live app — core: WebSocket, shared sample rings, header/BLE controls, canvases, audio, render loop. */
"use strict";

const NB = (window.NB = {
  COLORS: ["#38bdf8", "#34d399", "#fbbf24", "#fb7185", "#a78bfa", "#2dd4bf", "#fb923c", "#e879f9"],
  AXIS: ["#f87171", "#4ade80", "#60a5fa"],
  CONTACT: { good: "#34d399", fair: "#fbbf24", poor: "#fb923c", open: "#f87171", unknown: "#64748b" },
  contact: null,
  state: { ble_state: "disconnected", busy: null, st: null, status: {}, settings: {}, recording: false, capturing: false },
  telem: {},
  ml: null,
  spec: [],
  specByName: {},
  serverUp: false,
  epoch: -1,
  activeView: "live",
  dirty: true,
  lastDataT: 0,
  views: {},
  _handlers: {},
});

/* ------------------------------------------------------------------ small utilities */
NB.$ = (id) => document.getElementById(id);
NB.clamp = (v, a, b) => Math.max(a, Math.min(b, v));
NB.on = (type, fn) => { (NB._handlers[type] = NB._handlers[type] || []).push(fn); };
NB.emit = (type, d) => { for (const fn of NB._handlers[type] || []) { try { fn(d); } catch (e) { console.error(type, e); } } };
NB.setText = (el, txt) => { if (el && el._t !== txt) { el._t = txt; el.textContent = txt; } };
NB.setHTML = (el, html) => { if (el && el._h !== html) { el._h = html; el.innerHTML = html; } };
NB.esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
NB.fmtDur = (s) => {
  if (s == null || !isFinite(s)) return "—";
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(ss).padStart(2, "0")}` : `${m}:${String(ss).padStart(2, "0")}`;
};
NB.alpha = (hex, a) => {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
};
NB.isTyping = (e) => {
  const t = e.target;
  return !!t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) && t.type !== "checkbox" && t.type !== "range";
};
NB.store = {
  get(k, def) { try { const v = localStorage.getItem(k); return v == null ? def : JSON.parse(v); } catch { return def; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};

/* ------------------------------------------------------------------ toasts */
NB.toast = (msg, level = "info") => {
  const box = NB.$("toasts");
  const el = document.createElement("div");
  el.className = `toast ${level}`;
  el.textContent = msg;
  box.appendChild(el);
  while (box.children.length > 4) box.firstChild.remove();
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 320); }, level === "err" ? 7000 : 4200);
};

/* ------------------------------------------------------------------ REST */
NB.api = async (method, path, body) => {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  let d = null;
  try { d = await r.json(); } catch {}
  if (!r.ok) throw new Error((d && d.error) || `${r.status} ${r.statusText}`);
  return d;
};
NB.apiSafe = async (method, path, body) => {
  try { return await NB.api(method, path, body); } catch (e) { NB.toast(e.message, "err"); return null; }
};

/* ------------------------------------------------------------------ audio & voice */
NB.audio = {
  ctx: null,
  enabled: NB.store.get("nb_chime", true),
  ensure() {
    try {
      if (!this.ctx) this.ctx = new (window.AudioContext || window.webkitAudioContext)();
      if (this.ctx.state === "suspended") this.ctx.resume();
    } catch {}
  },
  tone(freq, dur, { type = "sine", gain = 0.07, at = 0 } = {}) {
    const c = this.ctx;
    if (!c) return;
    const t0 = c.currentTime + at + 0.005;
    const o = c.createOscillator(), g = c.createGain();
    o.type = type; o.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, t0);
    g.gain.exponentialRampToValueAtTime(gain, t0 + 0.008);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
    o.connect(g).connect(c.destination);
    o.start(t0); o.stop(t0 + dur + 0.02);
  },
  sweep(f0, f1, dur, type = "sawtooth", gain = 0.05) {
    const c = this.ctx;
    if (!c) return;
    const t0 = c.currentTime + 0.005;
    const o = c.createOscillator(), g = c.createGain();
    o.type = type;
    o.frequency.setValueAtTime(f0, t0);
    o.frequency.exponentialRampToValueAtTime(f1, t0 + dur);
    g.gain.setValueAtTime(0.0001, t0);
    g.gain.exponentialRampToValueAtTime(gain, t0 + 0.01);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
    o.connect(g).connect(c.destination);
    o.start(t0); o.stop(t0 + dur + 0.02);
  },
  chime(kind) {
    if (!this.enabled) return;
    this.ensure();
    if (!this.ctx) return;
    switch (kind) {
      case "down": this.tone(880, 0.07); break;
      case "up": this.tone(587, 0.06, { gain: 0.05 }); break;
      case "undo": this.tone(660, 0.07); this.tone(392, 0.12, { at: 0.08 }); break;
      case "marker": this.tone(1175, 0.04, { gain: 0.04 }); break;
      case "tick": this.tone(523, 0.05, { gain: 0.05 }); break;
      case "go": this.tone(988, 0.1, { type: "triangle", gain: 0.09 }); this.tone(1319, 0.14, { type: "triangle", gain: 0.07, at: 0.07 }); break;
      case "rest": this.tone(440, 0.12, { gain: 0.05 }); break;
      case "done": [523, 659, 784, 1047].forEach((f, i) => this.tone(f, 0.12, { at: i * 0.09 })); break;
      case "err": this.tone(196, 0.16, { type: "square", gain: 0.03 }); break;
      case "invalid": this.sweep(900, 180, 0.32, "sawtooth", 0.05); this.tone(147, 0.18, { type: "square", gain: 0.035, at: 0.3 }); break;
      case "contact": this.tone(330, 0.09, { type: "triangle", gain: 0.05 }); this.tone(262, 0.14, { type: "triangle", gain: 0.05, at: 0.11 }); break;
    }
  },
};
NB.voice = {
  enabled: NB.store.get("nb_voice", true),
  say(text) {
    if (!this.enabled || !("speechSynthesis" in window)) return;
    try {
      speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.rate = 1.12; u.volume = 0.9;
      speechSynthesis.speak(u);
    } catch {}
  },
};
document.addEventListener("pointerdown", () => NB.audio.enabled && NB.audio.ensure(), { capture: true });
document.addEventListener("keydown", () => NB.audio.enabled && NB.audio.ensure(), { capture: true });

/* ------------------------------------------------------------------ canvases (ResizeObserver, cached 2D contexts) */
NB._cvs = new Map();
NB._ro = new ResizeObserver((entries) => {
  for (const e of entries) {
    const o = NB._cvs.get(e.target);
    if (!o) continue;
    const dpr = window.devicePixelRatio || 1;
    let w, h;
    if (e.devicePixelContentBoxSize && e.devicePixelContentBoxSize[0]) {
      w = e.devicePixelContentBoxSize[0].inlineSize; h = e.devicePixelContentBoxSize[0].blockSize;
    } else {
      w = Math.round(e.contentRect.width * dpr); h = Math.round(e.contentRect.height * dpr);
    }
    o.dpr = dpr; o.w = w; o.h = h;
    if (o.cv.width !== w) o.cv.width = Math.max(1, w);
    if (o.cv.height !== h) o.cv.height = Math.max(1, h);
    if (o.onResize) o.onResize(o);
    NB.dirty = true;
  }
});
NB.canvas = (cv, onResize) => {
  if (typeof cv === "string") cv = NB.$(cv);
  const o = { cv, ctx: cv.getContext("2d"), w: 0, h: 0, dpr: window.devicePixelRatio || 1, onResize };
  NB._cvs.set(cv, o);
  NB._ro.observe(cv);
  return o;
};

/* ------------------------------------------------------------------ shared sample rings */
const R = (NB.rings = {
  EMG_N: 40000, rate: 2000, head: 0, count: 0, emgLast: null, last: null, frozen: false,
  emg: Array.from({ length: 8 }, () => new Float32Array(40000)),
  // 10 ms RMS envelope bins for the capture timeline (60 s)
  ENV_N: 6000, envHead: 0, envCount: 0,
  env: Array.from({ length: 8 }, () => new Float32Array(6000)),
  envS: new Float64Array(6000),
  acc: new Float64Array(8), accRows: 0, accFinite: 0,
  // IMU rows with their EMG-sample index
  IMU_N: 12800, imuHead: 0, imuCount: 0,
  imu: Array.from({ length: 6 }, () => new Float32Array(12800)),
  imuS: new Float64Array(12800),
  markers: [],
});

NB.clearRings = () => {
  R.head = R.count = 0; R.emgLast = R.last = null;
  R.envHead = R.envCount = 0; R.acc.fill(0); R.accRows = R.accFinite = 0;
  R.imuHead = R.imuCount = 0;
  R.markers.length = 0;
  NB.dirty = true;
  NB.emit("clear");
};

function onBinary(buf) {
  if (buf.byteLength < 12) return;
  const dv = new DataView(buf);
  const type = dv.getUint8(0), n = dv.getUint16(2, true), rate = dv.getUint16(4, true);
  const epoch = dv.getUint16(6, true), first = dv.getUint32(8, true);
  if (epoch !== NB.epoch) { NB.epoch = epoch; NB.clearRings(); }
  NB.lastDataT = performance.now();
  NB.dirty = true;
  if (type === 1) {
    const f = new Float32Array(buf, 12, n * 8);
    if (rate && rate !== R.rate) R.rate = rate;
    const binLen = Math.max(1, Math.round(R.rate / 100));
    for (let i = 0; i < n; i++) {
      const b = i * 8;
      if (!R.frozen) {
        for (let c = 0; c < 8; c++) R.emg[c][R.head] = f[b + c];
        R.head = (R.head + 1) % R.EMG_N;
        R.count++;
      }
      const v0 = f[b];
      if (v0 === v0) { // not NaN (gap rows are all-NaN)
        for (let c = 0; c < 8; c++) R.acc[c] += f[b + c] * f[b + c];
        R.accFinite++;
      }
      if (++R.accRows >= binLen) {
        const k = R.envHead;
        for (let c = 0; c < 8; c++) R.env[c][k] = R.accFinite ? Math.sqrt(R.acc[c] / R.accFinite) : NaN;
        R.envS[k] = first + i;
        R.envHead = (k + 1) % R.ENV_N;
        R.envCount++;
        R.acc.fill(0); R.accRows = 0; R.accFinite = 0;
      }
    }
    R.last = first + n - 1;
    if (!R.frozen) R.emgLast = R.last;
    NB.emit("emg", n);
  } else if (type === 2) {
    const f = new Float32Array(buf, 12, n * 6);
    const step = R.rate / 208;
    for (let i = 0; i < n; i++) {
      const k = R.imuHead, b = i * 6;
      for (let a = 0; a < 6; a++) R.imu[a][k] = f[b + a];
      R.imuS[k] = first + i * step;
      R.imuHead = (k + 1) % R.IMU_N;
      R.imuCount++;
    }
  }
}

/* ------------------------------------------------------------------ WebSocket */
let ws = null;
NB.send = (obj) => {
  if (ws && ws.readyState === WebSocket.OPEN) { ws.send(JSON.stringify(obj)); return true; }
  NB.toast("Server offline — reconnecting…", "warn");
  return false;
};

function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => { NB.serverUp = true; renderHeader(); NB.emit("ws_open"); };
  ws.onclose = () => {
    if (NB.serverUp) NB.toast("Lost connection to the neurband server — retrying…", "warn");
    NB.serverUp = false;
    NB.contact = null;
    renderHeader();
    setTimeout(connectWS, 1500);
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data !== "string") { onBinary(ev.data); return; }
    let d;
    try { d = JSON.parse(ev.data); } catch { return; }
    handleJson(d);
  };
}

function handleJson(d) {
  switch (d.type) {
    case "toast": NB.toast(d.msg, d.level); return;
    case "clear":
      if (d.epoch !== NB.epoch) { NB.epoch = d.epoch; NB.clearRings(); }
      return;
    case "state":
      Object.assign(NB.state, d);
      renderHeader();
      break;
    case "telemetry":
      NB.telem = d;
      NB.contact = d.contact || null;
      NB.state.ble_state = d.ble_state; NB.state.st = d.st;
      if (d.rate) R.rate = d.rate;
      renderHeader();
      break;
    case "marker":
      R.markers.push({ sample: d.sample, src: d.src });
      if (R.markers.length > 400) R.markers.shift();
      NB.dirty = true;
      break;
    case "ml":
      NB.ml = d;
      if (d.gesture_spec && !NB.spec.length) {
        NB.spec = d.gesture_spec;
        NB.specByName = Object.fromEntries(d.gesture_spec.map((g) => [g.name, g]));
        NB.emit("spec", NB.spec);
      }
      renderHeader();
      break;
  }
  NB.emit(d.type, d);
}

/* ------------------------------------------------------------------ header & BLE controls */
const H = {
  dot: NB.$("dot"), badge: NB.$("badge"), addr: NB.$("addr"),
  bat: NB.$("pBat"), chg: NB.$("pChg"), link: NB.$("pLink"), rssi: NB.$("pRssi"), rate: NB.$("pRate"),
  gaps: NB.$("pGaps"), fw: NB.$("pFw"), inf: NB.$("pInf"),
  wake: NB.$("btnWake"), conn: NB.$("btnConnect"), stream: NB.$("btnStream"), rec: NB.$("btnRec"), sleep: NB.$("btnSleep"),
};
function setPill(el, html, cls) {
  NB.setHTML(el, html);
  const c = "pill" + (cls ? " " + cls : "");
  if (el.className !== c) el.className = c;
}
function setBtn(el, text, { disabled = false, busy = false, cls = null } = {}) {
  NB.setText(el, text);
  el.disabled = disabled;
  el.classList.toggle("busy", busy);
  if (cls) for (const [k, v] of Object.entries(cls)) el.classList.toggle(k, v);
}

function bandPhase() {
  const s = NB.state;
  if (!NB.serverUp) return ["offline", "SERVER OFFLINE", "The Python server is not reachable"];
  if (s.busy || s.ble_state === "scanning" || s.ble_state === "connecting")
    return ["busy", (s.busy || s.ble_state).replace("…", "").toUpperCase() + "…", "BLE operation in progress"];
  if (s.ble_state === "replay") return ["replay", "REPLAY", `Replaying ${s.replay_path || ""}`];
  if (s.ble_state === "disconnected") return ["off", "DISCONNECTED", "Band not connected (it may be in BLE standby)"];
  const st = s.st || (s.status || {}).st;
  if (s.ble_state === "streaming" || st === "stream") return ["stream", "STREAM", "AFE on, streaming EMG + IMU"];
  if (st === "ready") return ["ready", "READY", "AFE powered, not streaming (auto-sleeps after 2 min)"];
  return ["sleep", "SLEEP", "Connected, AFE off: ~50 µA standby. Wake to stream."];
}

function renderHeader() {
  const s = NB.state, t = NB.telem, st = s.status || {};
  const [phase, label, tip] = bandPhase();
  const dotCls = "dot " + (phase === "off" ? "" : phase);
  if (H.dot.className !== dotCls) H.dot.className = dotCls;
  NB.setText(H.badge, label);
  const bc = "badge-state " + phase;
  if (H.badge.className !== bc) H.badge.className = bc;
  H.badge.title = tip;
  NB.setText(H.addr, s.ble_state !== "disconnected" && s.address ? s.address : "");

  const diag = t.diag || s.diag;
  const vbat = (diag && diag.vbat_mv) || Number(st.vbat || 0);
  if (vbat > 0 && s.ble_state !== "disconnected") {
    const pct = NB.clamp(Math.round(((vbat - 3350) / (4180 - 3350)) * 100), 0, 100);
    setPill(H.bat, `BAT <b>${(vbat / 1000).toFixed(2)} V · ${pct}%</b>`, vbat >= 3600 ? "good" : vbat >= 3400 ? "warn" : "bad");
  } else setPill(H.bat, "BAT <b>—</b>");
  H.chg.hidden = !(st.chg === "1" && s.ble_state !== "disconnected");
  setPill(H.link, st.phy && s.ble_state !== "disconnected" ? `BLE <b>${NB.esc(st.phy)} · ${NB.esc(st.dle || "?")} · ${NB.esc(st.ci || "?")} ms</b>` : "BLE <b>—</b>");
  const rssi = t.rssi ?? s.rssi;
  setPill(H.rssi, rssi != null && s.ble_state !== "disconnected" ? `RSSI <b>${rssi} dBm</b>` : "RSSI <b>—</b>",
    rssi == null ? "" : rssi > -70 ? "good" : rssi > -82 ? "warn" : "bad");
  setPill(H.rate, `RATE <b>${s.ble_state === "streaming" || s.ble_state === "replay" ? R.rate + " Hz" : "—"}</b>`);
  const gaps = t.missed_samples ?? s.missed_samples ?? 0;
  setPill(H.gaps, `GAPS <b>${gaps}</b>`, gaps === 0 ? "good" : "warn");
  setPill(H.fw, `FW <b>${NB.esc(st.fw || "—")}</b>`, st.fw && !String(st.fw).startsWith("c0.5") && st.fw !== "replay" ? "warn" : "");
  H.inf.hidden = !(NB.ml && NB.ml.inference_enabled);

  const conn = s.ble_state === "connected" || s.ble_state === "streaming";
  const busy = !NB.serverUp || !!s.busy || s.ble_state === "scanning" || s.ble_state === "connecting";
  const streaming = s.ble_state === "streaming";
  const replay = s.ble_state === "replay";
  setBtn(H.wake, busy && s.busy ? s.busy : streaming ? "⚡ Awake" : "⚡ Wake",
    { disabled: busy || streaming || replay, busy: busy && NB.serverUp });
  setBtn(H.conn, conn ? "Disconnect" : "Connect", { disabled: busy || replay });
  setBtn(H.stream, streaming ? "■ Stop" : "▶ Start", { disabled: busy || !conn });
  const recS = (t.rec_samples || s.rec_samples || 0) / (R.rate || 2000);
  setBtn(H.rec, s.recording ? `■ Stop rec (${recS.toFixed(0)} s)` : "● Record",
    { disabled: !NB.serverUp || (!s.recording && !streaming), cls: { active: !!s.recording } });
  setBtn(H.sleep, "Sleep", { disabled: busy || !conn });
  NB.emit("header");
}

H.wake.onclick = () => NB.send({ action: "wake" });
H.conn.onclick = () => {
  const conn = NB.state.ble_state === "connected" || NB.state.ble_state === "streaming";
  if (conn && NB.state.capturing && !confirm("A capture session is recording. Disconnect and save it now?")) return;
  NB.send({ action: conn ? "disconnect" : "connect" });
};
H.stream.onclick = () => {
  if (NB.state.ble_state === "streaming") {
    if (NB.state.capturing && !confirm("A capture session is recording. Stop streaming and save it now?")) return;
    NB.send({ action: "stop" });
  } else NB.send({ action: "start" });
};
H.rec.onclick = () => NB.send({ action: "record" });
H.sleep.onclick = () => {
  if (NB.state.capturing && !confirm("A capture session is recording. Save it and put the band to sleep?")) return;
  NB.send({ action: "sleep" });
};

/* ------------------------------------------------------------------ views / tabs */
NB.registerView = (name, v) => { NB.views[name] = v; };
NB.setView = (name) => {
  if (!NB.views[name]) name = "live";
  const prev = NB.activeView;
  NB.activeView = name;
  for (const b of document.querySelectorAll("#tabs .tab")) b.classList.toggle("on", b.dataset.view === name);
  for (const k of Object.keys(NB.views)) NB.$("view-" + k).hidden = k !== name;
  if (prev !== name && NB.views[prev] && NB.views[prev].onHide) NB.views[prev].onHide();
  if (NB.views[name].onShow) NB.views[name].onShow();
  NB.store.set("nb_view", name);
  NB.dirty = true;
};
for (const b of document.querySelectorAll("#tabs .tab")) b.onclick = () => NB.setView(b.dataset.view);

document.addEventListener("keydown", (e) => {
  if (e.altKey && !e.ctrlKey && !e.metaKey && ["Digit1", "Digit2", "Digit3"].includes(e.code)) {
    NB.setView(["live", "typing", "drone"][Number(e.code.slice(-1)) - 1]);
    e.preventDefault();
    return;
  }
  const v = NB.views[NB.activeView];
  if (v && v.onKey) v.onKey(e, true);
});
document.addEventListener("keyup", (e) => {
  const v = NB.views[NB.activeView];
  if (v && v.onKey) v.onKey(e, false);
});
window.addEventListener("blur", () => NB.emit("blur"));
document.addEventListener("visibilitychange", () => { if (document.hidden) NB.emit("blur"); NB.dirty = true; });

/* ------------------------------------------------------------------ render loop (only the visible view; idles when nothing moves) */
let lastDraw = 0;
function frame(t) {
  requestAnimationFrame(frame);
  if (document.hidden) return;
  const v = NB.views[NB.activeView];
  if (!v || !v.draw) return;
  const flowing = t - NB.lastDataT < 400;
  const animating = v.animating && v.animating();
  if (!flowing && !NB.dirty && !animating && t - lastDraw < 1000) return;
  lastDraw = t;
  NB.dirty = false;
  try { v.draw(t); } catch (e) { console.error(e); }
}

NB.start = () => {
  NB.setView(NB.store.get("nb_view", "live"));
  renderHeader();
  connectWS();
  requestAnimationFrame(frame);
};
window.addEventListener("load", NB.start);
