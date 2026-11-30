/* neurband live app — Drone Control tab: 7-level Up/Down Pitch Static Pose Ladder + Zeroable Accel Roll + 3D Flight Sim. */
"use strict";

(() => {
  const { $ } = NB;

  const DEFAULT_POSES = [
    { id: "p100",  yaw: 0, pitch:  100, label: "UP +100",   hint: "Tilt hand FULL UP" },
    { id: "p65",   yaw: 0, pitch:   65, label: "UP +65",    hint: "Tilt hand HIGH UP (~2/3)" },
    { id: "p30",   yaw: 0, pitch:   30, label: "UP +30",    hint: "Tilt hand SLIGHT UP (~1/3)" },
    { id: "p0",    yaw: 0, pitch:    0, label: "NEUTRAL 0", hint: "Hand straight & level" },
    { id: "p-30",  yaw: 0, pitch:  -30, label: "DOWN -30",  hint: "Tilt hand SLIGHT DOWN (~1/3)" },
    { id: "p-65",  yaw: 0, pitch:  -65, label: "DOWN -65",  hint: "Tilt hand HIGH DOWN (~2/3)" },
    { id: "p-100", yaw: 0, pitch: -100, label: "DOWN -100", hint: "Tilt hand FULL DOWN" },
  ];

  const S = {
    status: null,
    cap: { active: false, pose_counts: {}, n_spans: 0, duration_s: 0 },
    sessions: [],
    selectedSess: new Set(),
    models: [],
    totalCounts: {},
    poseBag: [],
    curPose: null,
    holding: false,
    holdStartMs: 0,
    live: { yaw: 0, pitch: 0, roll: 0, roll_deg: 0, raw_yaw: 0, raw_pitch: 0, emg_uv: 0 },
    simMode: false,
    simEmgOverlay: NB.store.get("nb_sim_emg_overlay", true),
    sim: null,
  };

  function getPoses() {
    return (S.status && S.status.poses && S.status.poses.length) ? S.status.poses : DEFAULT_POSES;
  }

  function poseCount(pid) {
    return Number(S.totalCounts[pid] || 0) + (S.cap.active ? Number((S.cap.pose_counts || {})[pid] || 0) : 0);
  }

  function shuffle(arr) {
    const a = arr.slice();
    for (let i = a.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [a[i], a[j]] = [a[j], a[i]];
    }
    return a;
  }

  function pickNextPose() {
    const poses = getPoses();
    if (!poses.length) return;
    if (!S.poseBag.length) {
      let minC = Infinity, maxC = -Infinity;
      for (const p of poses) {
        const c = poseCount(p.id);
        if (c < minC) minC = c;
        if (c > maxC) maxC = c;
      }
      const lag = poses.filter((p) => poseCount(p.id) === minC);
      const rest = poses.filter((p) => poseCount(p.id) > minC);
      S.poseBag = (minC < maxC && lag.length >= 2) ? shuffle(lag) : shuffle(lag).concat(shuffle(rest));
      if (S.poseBag.length > 1 && S.curPose && S.poseBag[0].id === S.curPose.id) {
        S.poseBag.push(S.poseBag.shift());
      }
    }
    S.curPose = S.poseBag.shift();
    renderPills();
    renderPrompt();
    draw();
  }

  function renderPills() {
    const el = $("drSegPills");
    if (!el) return;
    el.innerHTML = "";
    for (const p of getPoses()) {
      const b = document.createElement("button");
      const active = S.curPose && S.curPose.id === p.id;
      b.className = "small-btn" + (active ? " active" : "");
      const c = poseCount(p.id);
      b.textContent = `${p.label} (${c})`;
      b.title = p.hint;
      b.addEventListener("click", () => {
        if (S.holding) return;
        S.curPose = p;
        renderPills();
        renderPrompt();
        draw();
      });
      el.appendChild(b);
    }
  }

  function renderPrompt() {
    const p = S.curPose;
    if (!p) return;
    const c = poseCount(p.id);
    const holdTag = S.holding ? " ● HOLDING…" : " · HOLD Space ~1s";
    NB.setText($("drPromptBanner"), `${p.label} (${p.hint}) · ${c} reps${holdTag}`);
  }

  /* ---------------------------------------------------------------- Pitch Ladder + Roll Horizon Canvas */
  function pitchToY(pitch, cy, H2) {
    return cy - (pitch / 100) * H2;
  }

  function draw() {
    const cv = $("drCanvas");
    if (!cv || S.simMode) return;
    const rect = cv.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const dpr = window.devicePixelRatio || 1;
    const W = Math.round(rect.width * dpr), H = Math.round(rect.height * dpr);
    if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
    const ctx = cv.getContext("2d");
    ctx.save();
    ctx.scale(dpr, dpr);
    const w = rect.width, h = rect.height;
    ctx.clearRect(0, 0, w, h);

    const cx = w * 0.34;
    const cy = h * 0.5;
    const H2 = Math.max(80, h * 0.40);

    // Vertical pitch track
    ctx.strokeStyle = "#334155";
    ctx.lineWidth = 4;
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.moveTo(cx, cy - H2);
    ctx.lineTo(cx, cy + H2);
    ctx.stroke();

    // Horizontal neutral reference tick
    ctx.strokeStyle = "#475569";
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(cx - 48, cy);
    ctx.lineTo(cx + 48, cy);
    ctx.stroke();

    // Axis header/footer
    ctx.fillStyle = "#64748b";
    ctx.font = "700 11px ui-monospace, monospace";
    ctx.textAlign = "center";
    ctx.fillText("FULL UP (+100)", cx, cy - H2 - 14);
    ctx.fillText("FULL DOWN (-100)", cx, cy + H2 + 22);

    // Draw the 7 discrete pitch pose dots
    for (const p of getPoses()) {
      const py = pitchToY(p.pitch, cy, H2);
      const isCur = S.curPose && S.curPose.id === p.id;
      const cnt = poseCount(p.id);
      const r = isCur ? 16 : 12;

      if (isCur) {
        ctx.beginPath();
        ctx.arc(cx, py, r + 7, 0, Math.PI * 2);
        ctx.fillStyle = S.holding ? "rgba(244, 63, 94, 0.30)" : "rgba(56, 189, 248, 0.22)";
        ctx.fill();
      }
      ctx.beginPath();
      ctx.arc(cx, py, r, 0, Math.PI * 2);
      ctx.fillStyle = isCur ? (S.holding ? "#f43f5e" : "#38bdf8") : (cnt > 0 ? "#14532d" : "#1e293b");
      ctx.fill();
      ctx.strokeStyle = isCur ? "#ffffff" : (cnt > 0 ? "#4ade80" : "#475569");
      ctx.lineWidth = isCur ? 2 : 1.3;
      ctx.stroke();

      ctx.fillStyle = isCur ? "#070b12" : "#e2e8f0";
      ctx.font = "700 10.5px ui-monospace, monospace";
      ctx.textAlign = "center";
      ctx.fillText(String(cnt), cx, py + 3.5);

      ctx.fillStyle = isCur ? "#38bdf8" : "#94a3b8";
      ctx.font = isCur ? "700 11.5px ui-monospace, monospace" : "600 11px ui-monospace, monospace";
      ctx.textAlign = "right";
      ctx.fillText(p.label, cx - 26, py + 4);
    }

    // Live EMG Pitch bar + cursor on the right side of the ladder
    const liveOn = !!(S.status && S.status.enabled);
    if (liveOn) {
      const ly = pitchToY(S.live.pitch || 0, cy, H2);
      ctx.strokeStyle = "rgba(74, 222, 128, 0.6)";
      ctx.lineWidth = 4;
      ctx.beginPath();
      ctx.moveTo(cx + 30, cy);
      ctx.lineTo(cx + 30, ly);
      ctx.stroke();

      ctx.beginPath();
      ctx.arc(cx + 30, ly, 8.5, 0, Math.PI * 2);
      ctx.fillStyle = "#4ade80";
      ctx.fill();
      ctx.strokeStyle = "#052e16";
      ctx.lineWidth = 2;
      ctx.stroke();

      ctx.fillStyle = "#4ade80";
      ctx.font = "700 12px ui-monospace, monospace";
      ctx.textAlign = "left";
      ctx.fillText(`${(S.live.pitch || 0) >= 0 ? "+" : ""}${(S.live.pitch || 0).toFixed(0)}`, cx + 44, ly + 4);
    }

    // Right panel: Big Artificial Horizon for Forearm Accelerometer Roll
    const rx = w * 0.72;
    const rRad = Math.max(54, Math.min(w * 0.20, h * 0.34));
    ctx.beginPath();
    ctx.arc(rx, cy, rRad, 0, Math.PI * 2);
    ctx.fillStyle = "#0b1322";
    ctx.fill();
    ctx.strokeStyle = "#334155";
    ctx.lineWidth = 2;
    ctx.stroke();

    // Horizon wings rotated by live roll_deg
    const rollDeg = S.live.roll_deg || 0;
    const rollRad = rollDeg * Math.PI / 180;
    ctx.save();
    ctx.translate(rx, cy);
    ctx.rotate(rollRad);
    ctx.strokeStyle = "#f59e0b";
    ctx.lineWidth = 4;
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.moveTo(-rRad * 0.78, 0);
    ctx.lineTo(rRad * 0.78, 0);
    ctx.stroke();
    // Upward normal fin
    ctx.beginPath();
    ctx.moveTo(0, 0);
    ctx.lineTo(0, -rRad * 0.38);
    ctx.stroke();
    ctx.restore();

    // Roll zero tick at top
    ctx.fillStyle = "#94a3b8";
    ctx.beginPath();
    ctx.moveTo(rx, cy - rRad - 2);
    ctx.lineTo(rx - 5, cy - rRad - 10);
    ctx.lineTo(rx + 5, cy - rRad - 10);
    ctx.closePath();
    ctx.fill();

    ctx.fillStyle = "#f59e0b";
    ctx.font = "700 13px ui-monospace, monospace";
    ctx.textAlign = "center";
    ctx.fillText(`ROLL ${(S.live.roll || 0) >= 0 ? "+" : ""}${(S.live.roll || 0).toFixed(0)}% (${rollDeg >= 0 ? "+" : ""}${rollDeg.toFixed(0)}°)`, rx, cy + rRad + 22);
    ctx.fillStyle = "#64748b";
    ctx.font = "600 10.5px ui-monospace, monospace";
    ctx.fillText("Click '⟲ Zero Roll' at level forearm", rx, cy + rRad + 38);

    ctx.restore();
  }

  // Click any dot on the Pitch Ladder to jump directly to that pose
  if ($("drCanvas")) {
    $("drCanvas").addEventListener("click", (e) => {
      if (S.holding || S.simMode) return;
      const rect = $("drCanvas").getBoundingClientRect();
      const x = e.clientX - rect.left, y = e.clientY - rect.top;
      const cx = rect.width * 0.34, cy = rect.height * 0.5, H2 = Math.max(80, rect.height * 0.40);
      let best = null, bestD = 28;
      for (const p of getPoses()) {
        const d = Math.hypot(x - cx, y - pitchToY(p.pitch, cy, H2));
        if (d < bestD) { bestD = d; best = p; }
      }
      if (best) {
        S.curPose = best;
        renderPills();
        renderPrompt();
        draw();
      }
    });
  }

  /* ---------------------------------------------------------------- Sessions (Select + Rename + Delete) & Models */
  async function refreshSessions() {
    try {
      const d = await NB.api("GET", "/api/drone/sessions");
      const prevIds = new Set(S.sessions.map((s) => s.session_id));
      S.sessions = d.sessions || [];
      S.totalCounts = d.total_pose_counts || S.totalCounts;
      // Auto-select any newly saved session
      for (const s of S.sessions) {
        if (!prevIds.has(s.session_id)) S.selectedSess.add(s.session_id);
      }
      // Remove deleted sessions from selection
      const curIds = new Set(S.sessions.map((s) => s.session_id));
      for (const id of Array.from(S.selectedSess)) {
        if (!curIds.has(id)) S.selectedSess.delete(id);
      }
      renderSessions();
      renderPills();
      draw();
    } catch {}
  }

  function renderSessions() {
    const el = $("drSessList");
    if (!el) return;
    if (!S.sessions.length) {
      el.innerHTML = `<div class="muted" style="font-size:11.5px;padding:6px">No drone sessions yet. Click Start Pose Capture and hold Space at each of the 7 Pitch levels!</div>`;
      return;
    }
    el.innerHTML = "";
    for (const s of S.sessions) {
      const row = document.createElement("div");
      row.className = "ty-sess-row";
      const checked = S.selectedSess.has(s.session_id) ? "checked" : "";
      row.innerHTML = `
        <input type="checkbox" ${checked} style="margin:0 6px 0 0;cursor:pointer" title="Include in training" />
        <div style="flex:1;min-width:0">
          <div style="font-family:var(--mono);font-size:11.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis">${NB.esc(s.session_id)}</div>
          <div class="muted" style="font-size:10.5px">${s.n_spans} poses · ${s.duration_s}s · ${NB.esc(s.donning_id)}</div>
        </div>
        <button class="small-btn dr-ren" title="Rename session">✎</button>
        <button class="small-btn dr-del" title="Delete session">✕</button>
      `;
      row.querySelector("input").addEventListener("change", (ev) => {
        if (ev.target.checked) S.selectedSess.add(s.session_id);
        else S.selectedSess.delete(s.session_id);
      });
      row.querySelector(".dr-ren").addEventListener("click", async () => {
        const nn = prompt("Rename drone session:", s.session_id);
        if (!nn || nn.trim() === s.session_id) return;
        const r = await NB.apiSafe("POST", `/api/drone/sessions/${encodeURIComponent(s.session_id)}/rename`, { new_name: nn.trim() });
        if (r && r.session_id) {
          if (S.selectedSess.has(s.session_id)) {
            S.selectedSess.delete(s.session_id);
            S.selectedSess.add(r.session_id);
          }
          NB.toast(`Renamed to ${r.session_id}`, "ok");
          refreshSessions();
        }
      });
      row.querySelector(".dr-del").addEventListener("click", async () => {
        if (!confirm(`Delete drone session ${s.session_id}?`)) return;
        const r = await NB.apiSafe("DELETE", `/api/drone/sessions/${encodeURIComponent(s.session_id)}`);
        if (r) {
          S.selectedSess.delete(s.session_id);
          NB.toast(`Deleted ${s.session_id}`, "ok");
          refreshSessions();
        }
      });
      el.appendChild(row);
    }
  }

  async function refreshModels() {
    try {
      const d = await NB.api("GET", "/api/drone/models");
      S.models = d.models || [];
      const sel = $("drModelSel");
      if (!sel) return;
      const cur = (S.status && S.status.model_id) || sel.value;
      sel.innerHTML = S.models.length
        ? S.models.map((m) => `<option value="${m.model_id}">${m.model_id} (MAE ${m.val_mae ?? "?"} · R² ${m.val_r2 ?? "?"})</option>`).join("")
        : `<option value="">(no pitch model yet — Accel Roll still works)</option>`;
      if (cur && S.models.some((m) => m.model_id === cur)) sel.value = cur;
    } catch {}
  }

  function renderCaptureState() {
    const btn = $("drCapBtn");
    const st = $("drCapStats");
    const active = !!S.cap.active;
    if (btn) {
      const streaming = NB.state && (NB.state.ble_state === "streaming" || NB.state.ble_state === "connected" || NB.state.ble_state === "replay");
      NB.setText(btn, active ? "■ Stop & Save Capture" : "● Start Pose Capture");
      btn.classList.toggle("active", active);
      btn.disabled = !active && !streaming;
    }
    if (st) {
      if (active) {
        NB.setText(st, `REC ${S.cap.session_id} · ${S.cap.n_spans} poses · ${(S.cap.duration_s || 0).toFixed(1)}s`);
      } else {
        NB.setText(st, "Not recording — click Start Pose Capture, then hold Space ~1s at each Pitch level");
      }
    }
    renderPills();
    renderPrompt();
  }

  function renderTrainState(ts) {
    if (!ts) return;
    const bar = $("drTrainBar"), txt = $("drTrainTxt"), btn = $("drTrainBtn");
    const pct = Math.max(0, Math.min(100, Math.round((ts.progress || 0) * 100)));
    if (bar) bar.style.width = `${pct}%`;
    if (btn) btn.disabled = !!ts.running;
    if (txt) {
      if (ts.running) NB.setText(txt, `${ts.message || "Training…"} (${pct}%)`);
      else if (ts.status === "done" && ts.result) {
        const r = ts.result;
        const pd = r.val_mae_pod_drop != null ? ` · 1-pod drop ${r.val_mae_pod_drop}` : "";
        NB.setText(txt, `Ready: ${r.model_id} · MAE ${r.val_mae}/100${pd} · R² ${r.val_r2}`);
      } else if (ts.status === "error") NB.setText(txt, `Error: ${ts.error}`);
    }
  }

  /* ---------------------------------------------------------------- Tuning controls */
  const TUNE_SPEC = [
    ["smooth_alpha",  "Responsiveness",  0.08, 1.0,  0.04, "num"],
    ["slew_per_sec",  "Slew (%/s)",      100,  1500, 50,   "num"],
    ["deadzone",      "Pitch Deadzone",  0,    25,   1,    "num"],
    ["roll_max_deg",  "Roll Full (°)",   20,   80,   5,    "num"],
    ["roll_alpha",    "Roll Smooth",     0.08, 1.0,  0.04, "num"],
    ["invert_pitch",  "Invert Pitch",    0,    1,    1,    "chk"],
    ["invert_roll",   "Invert Roll",     0,    1,    1,    "chk"],
  ];
  const tuneEls = {};
  (function buildTune() {
    const box = $("drTune");
    if (!box) return;
    for (const [k, lbl, mn, mx, step, kind] of TUNE_SPEC) {
      const row = document.createElement("div");
      row.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:8px;padding:3px 0;font-size:11.5px";
      if (kind === "chk") {
        row.innerHTML = `<label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" /> ${lbl}</label>`;
        const inp = row.querySelector("input");
        inp.addEventListener("change", () => NB.apiSafe("POST", "/api/drone/config", { [k]: inp.checked }));
        tuneEls[k] = { kind, inp };
      } else {
        row.innerHTML = `<span>${lbl}</span><div style="display:flex;align-items:center;gap:6px"><input type="range" min="${mn}" max="${mx}" step="${step}" style="width:92px" /><span style="font-family:var(--mono);width:36px;text-align:right"></span></div>`;
        const inp = row.querySelector("input"), out = row.querySelectorAll("span")[1];
        inp.addEventListener("input", () => { out.textContent = step >= 1 ? Number(inp.value).toFixed(0) : Number(inp.value).toFixed(2); });
        inp.addEventListener("change", () => NB.apiSafe("POST", "/api/drone/config", { [k]: Number(inp.value) }));
        tuneEls[k] = { kind, inp, out, step };
      }
      box.appendChild(row);
    }
  })();

  /* ---------------------------------------------------------------- Button bindings */
  async function doZeroRoll() {
    const r = await NB.apiSafe("POST", "/api/drone/zero_roll", {});
    if (r) NB.toast(`Roll zeroed to level forearm (${r.roll_zero_deg}°)`, "ok");
  }

  $("drCapBtn").addEventListener("click", () => {
    if (S.cap.active) {
      NB.send({ action: "drone_cap_stop" });
    } else {
      const don = ($("drDonning").value || "donning_1").trim();
      const notes = ($("drNotes").value || "").trim();
      NB.send({ action: "drone_cap_start", donning_id: don, notes });
    }
  });
  $("drUndo").addEventListener("click", () => { if (S.cap.active) NB.send({ action: "drone_span_undo" }); });
  $("drSkip").addEventListener("click", pickNextPose);
  $("drInfBtn").addEventListener("click", async () => {
    const en = !(S.status && S.status.enabled);
    const mid = $("drModelSel").value || "";
    await NB.apiSafe("POST", "/api/drone/inference", { enabled: en, model_id: mid || undefined });
  });
  $("drModelSel").addEventListener("change", async () => {
    const mid = $("drModelSel").value;
    if (mid && S.status && S.status.enabled) {
      await NB.apiSafe("POST", "/api/drone/inference", { enabled: true, model_id: mid });
    }
  });
  $("drZeroRoll").addEventListener("click", doZeroRoll);
  if ($("drZeroCenter")) {
    $("drZeroCenter").addEventListener("click", async () => {
      const r = await NB.apiSafe("POST", "/api/drone/zero_center", {});
      if (r) NB.toast("Neutral Pitch zeroed", "ok");
    });
  }
  $("drTrainBtn").addEventListener("click", async () => {
    const name = ($("drModelName").value || "").trim();
    const epochs = Number($("drEpochs").value || 100);
    const sessions = Array.from(S.selectedSess);
    await NB.apiSafe("POST", "/api/drone/train", {
      sessions: sessions.length ? sessions : undefined,
      model_name: name || undefined,
      epochs,
    });
  });

  function syncStatus() {
    const st = S.status;
    if (!st) return;
    const en = !!st.enabled;
    const btn = $("drInfBtn");
    NB.setText(btn, en ? "■ Stop Live Drone" : "▶ Start Live Drone");
    btn.classList.toggle("active", en);
    const badge = $("drBadge");
    if (S.cap.active) { NB.setText(badge, "CAPTURING"); badge.className = "i2-badge tilt"; }
    else if (en) { NB.setText(badge, st.model_id ? "LIVE · PITCH+ROLL" : "LIVE · ROLL ONLY"); badge.className = "i2-badge moving"; }
    else { NB.setText(badge, "IDLE"); badge.className = "i2-badge"; }
    const cfg = st.config || {};
    for (const [k, el] of Object.entries(tuneEls)) {
      if (cfg[k] === undefined || document.activeElement === el.inp) continue;
      if (el.kind === "chk") el.inp.checked = !!cfg[k];
      else {
        el.inp.value = String(cfg[k]);
        el.out.textContent = el.step >= 1 ? Number(cfg[k]).toFixed(0) : Number(cfg[k]).toFixed(2);
      }
    }
    S.totalCounts = st.total_pose_counts || S.totalCounts;
    if (st.train_state) renderTrainState(st.train_state);
    if (!S.curPose) pickNextPose();
    renderPills();
    renderPrompt();
    draw();
  }

  /* ---------------------------------------------------------------- 3D Flight Sim mode toggle */
  function syncSimEmgBtn() {
    const b = $("drSimEmgBtn");
    if (b) {
      b.hidden = !S.simMode;
      b.classList.toggle("active", !!S.simEmgOverlay);
    }
    if (S.sim) S.sim.showEmgOverlay = !!S.simEmgOverlay;
  }
  function toggleSimEmgOverlay() {
    S.simEmgOverlay = !S.simEmgOverlay;
    NB.store.set("nb_sim_emg_overlay", S.simEmgOverlay);
    syncSimEmgBtn();
  }

  function setSimMode(on) {
    S.simMode = !!on;
    const gridBtn = $("drModeGrid"), simBtn = $("drModeSim"), rstBtn = $("drSimReset");
    const cv = $("drCanvas"), wrap = $("drSimWrap");
    if (gridBtn) gridBtn.classList.toggle("active", !S.simMode);
    if (simBtn) simBtn.classList.toggle("active", S.simMode);
    if (rstBtn) rstBtn.hidden = !S.simMode;
    if (cv) cv.hidden = S.simMode;
    if (wrap) wrap.hidden = !S.simMode;
    if (S.simMode) {
      if (!S.sim && window.NBDroneSim) {
        S.sim = new window.NBDroneSim.DroneSim($("drSimGl"), $("drSimHud"));
      }
      if (S.sim) {
        S.sim.showEmgOverlay = !!S.simEmgOverlay;
        S.sim.setEmgInput(S.live.pitch, 0, S.live.roll);
        S.sim.start(() => !!(S.status && S.status.enabled));
      }
    } else {
      if (S.sim) S.sim.stop();
      setTimeout(draw, 20);
    }
    syncSimEmgBtn();
  }
  if ($("drModeGrid"))  $("drModeGrid").addEventListener("click", () => setSimMode(false));
  if ($("drModeSim"))   $("drModeSim").addEventListener("click", () => setSimMode(true));
  if ($("drSimEmgBtn")) $("drSimEmgBtn").addEventListener("click", toggleSimEmgOverlay);
  if ($("drSimReset"))  $("drSimReset").addEventListener("click", () => { if (S.sim) S.sim.reset(); });

  /* ---------------------------------------------------------------- WS events */
  NB.on("drone_status", (d) => { S.status = d; syncStatus(); });
  NB.on("drone_capture", (d) => {
    S.cap = d.active ? d : { active: false, pose_counts: {}, n_spans: 0, duration_s: 0 };
    S.holding = false;
    renderCaptureState();
    syncStatus();
  });
  NB.on("drone_span", (d) => { Object.assign(S.cap, d); renderCaptureState(); draw(); });
  NB.on("drone_sessions_changed", refreshSessions);
  NB.on("drone_models_changed", refreshModels);
  NB.on("drone_train", (d) => renderTrainState(d.state));
  NB.on("drone_frames", (d) => {
    const fs = d.frames || [];
    if (!fs.length) return;
    S.live = fs[fs.length - 1];
    if (S.sim) S.sim.setEmgInput(S.live.pitch, 0, S.live.roll);
    if (NB.activeView === "drone") {
      NB.setText($("drReadout"), `PITCH ${S.live.pitch >= 0 ? "+" : ""}${S.live.pitch.toFixed(0)} · ROLL ${S.live.roll >= 0 ? "+" : ""}${S.live.roll.toFixed(0)} (${S.live.roll_deg >= 0 ? "+" : ""}${S.live.roll_deg.toFixed(0)}°)`);
      if (!S.simMode) draw();
    }
  });
  NB.on("header", renderCaptureState);
  NB.on("blur", () => {
    if (S.holding) { S.holding = false; NB.send({ action: "drone_span_up", discard: true }); renderPrompt(); draw(); }
  });
  window.addEventListener("resize", () => { if (NB.activeView === "drone" && !S.simMode) draw(); });

  NB.registerView("drone", {
    onShow() {
      refreshSessions();
      refreshModels();
      syncStatus();
      renderCaptureState();
      if (S.simMode && S.sim) S.sim.start(() => !!(S.status && S.status.enabled));
      else setTimeout(draw, 30);
    },
    onHide() {
      if (S.sim) S.sim.stop();
    },
    onKey(e, down) {
      if (NB.isTyping(e) || e.ctrlKey || e.metaKey || e.altKey) return;
      if (S.simMode && S.sim && !S.cap.active) {
        if (down && !e.repeat && e.code === "KeyZ") {
          e.preventDefault();
          doZeroRoll();
          return;
        }
        if (down && !e.repeat && e.code === "KeyM") {
          e.preventDefault();
          toggleSimEmgOverlay();
          return;
        }
        if (["KeyW","KeyA","KeyS","KeyD","KeyQ","KeyE","KeyR","KeyC","ShiftLeft","ShiftRight","ArrowUp","ArrowDown","ArrowLeft","ArrowRight"].includes(e.code)) {
          e.preventDefault();
          S.sim.onKey(e, down);
          return;
        }
      }
      if (e.code === "Space") {
        e.preventDefault();
        const p = S.curPose;
        if (down && !e.repeat && S.cap.active && !S.holding && p) {
          S.holding = true;
          S.holdStartMs = performance.now();
          NB.send({ action: "drone_span_down", kind: "static", segment: p.id, pose_id: p.id, yaw: 0, pitch: p.pitch });
          NB.audio.chime("down");
          renderPrompt();
          draw();
        } else if (!down && S.holding) {
          S.holding = false;
          NB.send({ action: "drone_span_up" });
          NB.audio.chime("up");
          pickNextPose();
        }
      } else if (down && !e.repeat && (e.code === "Backspace" || e.code === "KeyZ")) {
        if (S.cap.active) { e.preventDefault(); NB.send({ action: "drone_span_undo" }); NB.audio.chime("undo"); }
      } else if (down && !e.repeat && (e.code === "ArrowRight" || e.code === "Tab")) {
        e.preventDefault();
        pickNextPose();
      }
    },
  });
})();
