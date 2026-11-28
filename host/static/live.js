/* neurband live app — Live Stream view: 8-pod EMG strips, wrist ring (dorsal/volar + contact), spectrum, IMU. */
"use strict";
(() => {
  const $ = NB.$, R = NB.rings, COLORS = NB.COLORS;
  let paused = false;
  let timeWindowS = 5;
  let scaleMode = "200";
  let sharedSmoothScale = 200;
  let focusedPod = -1;
  let latestRms = new Array(8).fill(0);
  let fftF = [], fftAsd = [];
  let lastTextT = 0;
  let podEnabled = NB.store.get("nb_pods", null);
  if (!Array.isArray(podEnabled) || podEnabled.length !== 8) podEnabled = new Array(8).fill(true);
  podEnabled = podEnabled.map(Boolean);

  const chContainer = $("channels"), podToggles = $("podToggles"), selFocus = $("selFocus"), sidebar = $("sidebar");
  const chEls = [], podBtns = [];

  /* ---------------------------------------------------------------- channel cards */
  function setFocus(idx) {
    focusedPod = idx >= 0 && idx < 8 ? idx : -1;
    if (focusedPod >= 0 && !podEnabled[focusedPod]) { podEnabled[focusedPod] = true; applyPodVisibility(); }
    chContainer.classList.toggle("has-focus", focusedPod >= 0);
    selFocus.value = String(focusedPod);
    for (let c = 0; c < 8; c++) chEls[c].card.classList.toggle("focused", c === focusedPod);
    NB.dirty = true;
  }
  function applyPodVisibility() {
    for (let c = 0; c < 8; c++) {
      chEls[c].card.classList.toggle("hidden", !podEnabled[c]);
      podBtns[c].classList.toggle("on", podEnabled[c]);
      podBtns[c].style.borderColor = podEnabled[c] ? COLORS[c] : "";
    }
    if (focusedPod >= 0 && !podEnabled[focusedPod]) setFocus(-1);
    NB.store.set("nb_pods", podEnabled);
    NB.dirty = true;
  }

  for (let c = 0; c < 8; c++) {
    const b = document.createElement("button");
    b.className = "pod-btn";
    b.textContent = `P${c + 1}`;
    b.title = `Show/hide Pod ${c + 1} (double-click to solo)`;
    b.onclick = () => { podEnabled[c] = !podEnabled[c]; applyPodVisibility(); };
    b.ondblclick = () => {
      const onlyMe = podEnabled.every((v, i) => v === (i === c));
      for (let i = 0; i < 8; i++) podEnabled[i] = onlyMe ? true : i === c;
      applyPodVisibility();
    };
    podToggles.appendChild(b);
    podBtns.push(b);

    const card = document.createElement("div");
    card.className = "ch-card";
    card.style.setProperty("--focus-color", COLORS[c]);
    card.innerHTML = `
      <div class="ch-meta">
        <div class="ch-head">
          <span class="ch-title"><span class="swatch" style="background:${COLORS[c]}"></span>Pod ${c + 1}</span>
          <span style="display:flex;align-items:center;gap:3px;">
            <span class="badge" data-k="bdg">—</span>
            <button class="ch-btn ch-focus" data-k="foc" title="Spotlight Pod ${c + 1}">✦</button>
            <button class="ch-btn" data-k="hide" title="Hide Pod ${c + 1}">×</button>
          </span>
        </div>
        <div class="ch-rms" data-k="rms" style="color:${COLORS[c]}">0.0 µV</div>
        <div class="bar-wrap"><div class="bar-fill" data-k="bar" style="background:${COLORS[c]}"></div></div>
        <div class="ch-sub"><span data-k="dc">DC —</span><span data-k="pp">p-p —</span></div>
        <div class="ch-sub"><span data-k="hum">hum —</span><span data-k="score"></span></div>
      </div>
      <div class="ch-canvas-wrap"><canvas></canvas><span class="scale-tag" data-k="sc"></span></div>`;
    chContainer.appendChild(card);
    const q = (k) => card.querySelector(`[data-k="${k}"]`);
    card.onclick = () => setFocus(focusedPod === c ? -1 : c);
    q("foc").onclick = (e) => { e.stopPropagation(); setFocus(focusedPod === c ? -1 : c); };
    q("hide").onclick = (e) => { e.stopPropagation(); podEnabled[c] = false; applyPodVisibility(); };
    chEls.push({
      card, cvs: NB.canvas(card.querySelector("canvas")),
      rms: q("rms"), bar: q("bar"), dc: q("dc"), pp: q("pp"), bdg: q("bdg"), sc: q("sc"), hum: q("hum"), score: q("score"),
      smoothScale: 100,
    });
  }
  const allBtn = document.createElement("button");
  allBtn.className = "pod-btn on";
  allBtn.textContent = "All";
  allBtn.onclick = () => { podEnabled.fill(true); applyPodVisibility(); };
  podToggles.appendChild(allBtn);
  applyPodVisibility();
  selFocus.onchange = (e) => setFocus(Number(e.target.value));

  const cvRing = NB.canvas("cRing"), cvFft = NB.canvas("cFft"), cvAcc = NB.canvas("cAcc"), cvGyr = NB.canvas("cGyr");

  /* ---------------------------------------------------------------- server messages */
  NB.on("clear", () => { latestRms.fill(0); fftF = []; fftAsd = []; });
  NB.on("state", (d) => {
    const s = d.settings || {};
    const map = { selMode: s.mode, selGain: s.gain, selFilter: s.filter, selNotch: s.notch, selLoff: s.leadoff, selRld: s.rld };
    for (const [id, v] of Object.entries(map)) if (v != null && document.activeElement !== $(id)) $(id).value = String(v);
    for (const id of ["selMode", "selGain", "selLoff", "selRld"]) {
      $(id).disabled = !!d.capturing;
      $(id).title = d.capturing ? "Locked while a capture session is recording" : "";
    }
    const rp = d.ble_state === "replay";
    NB.setText($("btnReplay"), rp ? "■" : "▶");
    $("btnReplay").disabled = !rp && (d.ble_state === "connected" || d.ble_state === "streaming");
    $("selReplay").disabled = rp;
  });

  const BADGE = { good: ["GOOD", ""], fair: ["FAIR", "warn"], poor: ["POOR", "bad"], open: ["OPEN", "bad"], unknown: ["…", ""] };
  NB.on("telemetry", (d) => {
    if (d.rms_uv) {
      latestRms = d.rms_uv;
      for (let c = 0; c < 8; c++) {
        const r = d.rms_uv[c];
        NB.setText(chEls[c].rms, r >= 1000 ? `${(r / 1000).toFixed(2)} mV` : `${r.toFixed(1)} µV`);
        chEls[c].bar.style.width = `${NB.clamp((Math.log10(Math.max(1, r)) / 2.5) * 100, 0, 100)}%`;
      }
    }
    if (d.fft_f) { fftF = d.fft_f; fftAsd = d.fft_asd; }
    const diag = d.diag, ct = d.contact;
    for (let c = 0; c < 8; c++) {
      const el = chEls[c];
      if (diag) NB.setText(el.dc, `DC ${diag.dc_mv[c].toFixed(1)}mV`);
      const p = ct && ct.pods ? ct.pods[c] : null;
      if (p) {
        const [txt, cls] = BADGE[p.status] || BADGE.unknown;
        NB.setText(el.bdg, txt);
        el.bdg.className = "badge " + cls;
        el.bdg.style.background = NB.alpha(NB.CONTACT[p.status] || "#64748b", 0.18);
        el.bdg.style.color = NB.CONTACT[p.status] || "";
        el.bdg.title = `Contact ${p.status.toUpperCase()} (score ${p.score})\n${ct.mains_hz} Hz hum ${p.hum_uv} µV (×${p.hum_ratio} vs neighbours)\nDC ${p.dc_mv} mV\n${p.reason}`;
        el.card.title = el.bdg.title;
        NB.setText(el.hum, `${Math.round(ct.mains_hz)}Hz ${p.hum_uv.toFixed(1)}µV`);
        NB.setText(el.score, `◉ ${p.score}`);
        el.score.style.color = NB.CONTACT[p.status];
      } else if (diag) {
        const lp = (diag.loff_p >> c) & 1, ln = (diag.loff_n >> c) & 1, rail = (diag.rail >> c) & 1, clip = (diag.clip >> c) & 1;
        let txt = "OK", cls = "";
        if (rail || clip) { txt = rail ? "RAIL" : "CLIP"; cls = "bad"; }
        else if (lp || ln) { txt = lp && ln ? "OPEN" : lp ? "LO-P" : "LO-N"; cls = "warn"; }
        NB.setText(el.bdg, txt);
        el.bdg.className = "badge " + cls;
        el.bdg.style.background = el.bdg.style.color = "";
      }
    }
  });

  /* ---------------------------------------------------------------- drawing */
  function drawChannels(textNow) {
    const rate = R.rate || 2000;
    const nWin = Math.min(R.EMG_N, Math.round(timeWindowS * rate));
    const avail = Math.min(R.count, nWin);
    const startIdx = (R.head - avail + R.EMG_N) % R.EMG_N;

    if (scaleMode === "shared" && avail >= 2) {
      let gmax = 15;
      const step = Math.max(1, (avail / 400) | 0);
      for (let c = 0; c < 8; c++) {
        if (!podEnabled[c]) continue;
        const ring = R.emg[c];
        for (let i = 0; i < avail; i += step) { const a = Math.abs(ring[(startIdx + i) % R.EMG_N]); if (a > gmax) gmax = a; }
      }
      const target = Math.max(20, gmax * 1.25);
      sharedSmoothScale = target > sharedSmoothScale ? sharedSmoothScale * 0.7 + target * 0.3 : sharedSmoothScale * 0.96 + target * 0.04;
    }

    for (let c = 0; c < 8; c++) {
      if (!podEnabled[c]) continue;
      const el = chEls[c], { ctx, w, h, dpr } = el.cvs;
      if (w < 2 || h < 2) continue;
      ctx.fillStyle = "#0b0f17";
      ctx.fillRect(0, 0, w, h);
      ctx.strokeStyle = "rgba(148,163,184,0.09)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (const fy of [0.275, 0.5, 0.725]) { ctx.moveTo(0, h * fy); ctx.lineTo(w, h * fy); }
      for (let s = 1; s < timeWindowS; s++) { const x = Math.round((s / timeWindowS) * w); ctx.moveTo(x, 0); ctx.lineTo(x, h); }
      ctx.stroke();
      if (avail < 2) continue;
      const ring = R.emg[c];

      let vmax = 0, vmin = Infinity, vhi = -Infinity;
      const st = Math.max(1, (avail / 600) | 0);
      for (let i = 0; i < avail; i += st) {
        const v = ring[(startIdx + i) % R.EMG_N];
        if (v < vmin) vmin = v;
        if (v > vhi) vhi = v;
        const a = Math.abs(v);
        if (a > vmax) vmax = a;
      }
      let halfRange;
      if (scaleMode === "auto") {
        const target = Math.max(15, vmax * 1.25);
        el.smoothScale = target > el.smoothScale ? el.smoothScale * 0.7 + target * 0.3 : el.smoothScale * 0.94 + target * 0.06;
        halfRange = el.smoothScale;
      } else halfRange = scaleMode === "shared" ? sharedSmoothScale : Number(scaleMode);
      if (textNow) {
        const pp = vhi - vmin;
        NB.setText(el.pp, !isFinite(pp) ? "p-p —" : pp >= 1000 ? `p-p ${(pp / 1000).toFixed(2)}mV` : `p-p ${pp.toFixed(1)}µV`);
        NB.setText(el.sc, halfRange >= 1000 ? `±${(halfRange / 1000).toFixed(2)} mV` : `±${halfRange.toFixed(0)} µV`);
      }

      // hardware markers (button / Space) by sample index
      const last = R.emgLast;
      if (R.markers.length && last != null) {
        ctx.strokeStyle = "rgba(251,191,36,0.6)";
        ctx.setLineDash([4 * dpr, 4 * dpr]);
        ctx.beginPath();
        for (const m of R.markers) {
          const age = last - m.sample;
          if (age >= 0 && age <= nWin) { const x = w * (1 - age / nWin); ctx.moveTo(x, 0); ctx.lineTo(x, h); }
        }
        ctx.stroke();
        ctx.setLineDash([]);
      }

      const isFocused = c === focusedPod;
      const xOffset = w * (1 - avail / nWin);
      const drawW = Math.max(1, Math.round(w - xOffset));
      const spp = avail / drawW;
      ctx.strokeStyle = COLORS[c];
      ctx.lineWidth = Math.max(1, (isFocused ? 1.7 : 1.2) * dpr);
      if (isFocused) { ctx.shadowColor = COLORS[c]; ctx.shadowBlur = 8 * dpr; }
      ctx.beginPath();
      const mid = h * 0.5, yScale = (h * 0.45) / halfRange, top = 1, bot = h - 1;
      let penUp = true;
      for (let px = 0; px < drawW; px++) {
        const i0 = Math.floor(px * spp), i1 = Math.max(i0 + 1, Math.floor((px + 1) * spp));
        let lo = Infinity, hi = -Infinity;
        for (let i = i0; i < i1 && i < avail; i++) {
          const v = ring[(startIdx + i) % R.EMG_N];
          if (v < lo) lo = v;
          if (v > hi) hi = v;
        }
        if (lo === Infinity) { penUp = true; continue; } // NaN gap: break the trace
        const x = xOffset + px;
        const yLo = NB.clamp(mid - lo * yScale, top, bot), yHi = NB.clamp(mid - hi * yScale, top, bot);
        if (penUp) { ctx.moveTo(x, (yLo + yHi) * 0.5); penUp = false; }
        if (Math.abs(yLo - yHi) < 1.0) ctx.lineTo(x, (yLo + yHi) * 0.5);
        else { ctx.lineTo(x, yHi); ctx.lineTo(x, yLo); }
      }
      ctx.stroke();
      if (isFocused) ctx.shadowBlur = 0;
    }
  }

  // Pod k sits at angle -90° + (k - 3.5)·45°: pods 3–4 straddle the top (dorsal), 7–8 the bottom (volar).
  const podAngle = (c) => -Math.PI / 2 + ((c + 1) - 3.5) * (Math.PI / 4);

  function drawRing() {
    const { ctx, w, h, dpr } = cvRing;
    if (w < 2) return;
    ctx.fillStyle = "#0b0f17";
    ctx.fillRect(0, 0, w, h);
    const cx = w / 2, cy = h / 2, Rr = Math.min(w, h) * 0.33;
    const act = latestRms.map((v, i) => (podEnabled[i] ? v : 0));
    const maxR = Math.max(20, ...act);
    NB.setText($("ringMax"), `max ${maxR >= 1000 ? (maxR / 1000).toFixed(1) + " mV" : maxR.toFixed(0) + " µV"}`);
    const ct = NB.contact && NB.contact.pods ? NB.contact : null;

    // dorsal / volar halves
    ctx.fillStyle = "rgba(56,189,248,0.045)";
    ctx.beginPath(); ctx.arc(cx, cy, Rr * 1.22, Math.PI, 2 * Math.PI); ctx.fill();
    ctx.fillStyle = "rgba(232,121,249,0.045)";
    ctx.beginPath(); ctx.arc(cx, cy, Rr * 1.22, 0, Math.PI); ctx.fill();
    ctx.strokeStyle = "rgba(148,163,184,0.12)";
    ctx.setLineDash([3 * dpr, 4 * dpr]);
    ctx.beginPath(); ctx.moveTo(cx - Rr * 1.3, cy); ctx.lineTo(cx + Rr * 1.3, cy); ctx.stroke();
    ctx.setLineDash([]);
    ctx.font = `600 ${9.5 * dpr}px Inter, system-ui, sans-serif`;
    ctx.textAlign = "left"; ctx.textBaseline = "top";
    ctx.fillStyle = "rgba(125,211,252,0.85)";
    ctx.fillText("DORSAL · P3–P4", 6 * dpr, 5 * dpr);
    ctx.textBaseline = "bottom";
    ctx.fillStyle = "rgba(240,171,252,0.85)";
    ctx.fillText("VOLAR · P7–P8", 6 * dpr, h - 5 * dpr);
    if (ct) {
      ctx.textAlign = "right";
      ctx.fillStyle = NB.CONTACT[ct.overall] || "#94a3b8";
      ctx.fillText(`contact ${ct.good_count}/8 good`, w - 6 * dpr, h - 5 * dpr);
    }

    ctx.strokeStyle = "rgba(148,163,184,0.22)";
    ctx.lineWidth = 1.5 * dpr;
    ctx.beginPath(); ctx.arc(cx, cy, Rr, 0, Math.PI * 2); ctx.stroke();

    ctx.beginPath();
    for (let c = 0; c < 8; c++) {
      const a = podAngle(c), fr = podEnabled[c] ? 0.25 + 0.72 * Math.min(1, act[c] / maxR) : 0.18;
      const x = cx + Math.cos(a) * Rr * fr, y = cy + Math.sin(a) * Rr * fr;
      if (c === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.closePath();
    ctx.fillStyle = "rgba(56,189,248,0.16)"; ctx.fill();
    ctx.strokeStyle = "#38bdf8"; ctx.lineWidth = 1.5 * dpr; ctx.stroke();

    ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.font = `${10 * dpr}px ui-monospace, monospace`;
    for (let c = 0; c < 8; c++) {
      const a = podAngle(c), x = cx + Math.cos(a) * Rr, y = cy + Math.sin(a) * Rr;
      const on = podEnabled[c], isFoc = c === focusedPod, lvl = Math.min(1, act[c] / maxR);
      const rad = (on ? 5 + 7 * lvl : 3.5) * dpr;
      const p = ct ? ct.pods[c] : null;
      if (p && on) { // contact-quality halo ring
        ctx.strokeStyle = NB.CONTACT[p.status] || "#64748b";
        ctx.lineWidth = (p.status === "good" ? 1.6 : 2.6) * dpr;
        ctx.globalAlpha = p.status === "good" ? 0.7 : 1;
        if (p.status === "open") ctx.setLineDash([3 * dpr, 2.5 * dpr]);
        ctx.beginPath(); ctx.arc(x, y, 13 * dpr, 0, Math.PI * 2); ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
      }
      if (isFoc) {
        ctx.fillStyle = COLORS[c]; ctx.globalAlpha = 0.25;
        ctx.beginPath(); ctx.arc(x, y, rad + 9 * dpr, 0, Math.PI * 2); ctx.fill();
      }
      ctx.fillStyle = on ? COLORS[c] : "#334155";
      ctx.globalAlpha = !on ? 0.45 : focusedPod >= 0 && !isFoc ? 0.25 : 0.25 + 0.75 * lvl;
      ctx.beginPath(); ctx.arc(x, y, rad, 0, Math.PI * 2); ctx.fill();
      ctx.globalAlpha = 1;
      const lx = cx + Math.cos(a) * (Rr + 25 * dpr), ly = cy + Math.sin(a) * (Rr + 24 * dpr);
      ctx.fillStyle = isFoc ? COLORS[c] : on && focusedPod < 0 ? "#cbd5e1" : "#475569";
      ctx.fillText(`P${c + 1}`, lx, ly - (p && p.status !== "good" ? 5 * dpr : 0));
      if (p && p.status !== "good" && on) {
        ctx.fillStyle = NB.CONTACT[p.status];
        ctx.font = `700 ${8.5 * dpr}px ui-monospace, monospace`;
        ctx.fillText(p.status.toUpperCase(), lx, ly + 6 * dpr);
        ctx.font = `${10 * dpr}px ui-monospace, monospace`;
      }
    }
  }

  function drawFft() {
    const { ctx, w, h, dpr } = cvFft;
    if (w < 2) return;
    ctx.fillStyle = "#0b0f17";
    ctx.fillRect(0, 0, w, h);
    if (!fftF.length) return;
    const padL = 30 * dpr, padB = 16 * dpr, padT = 8 * dpr, padR = 6 * dpr;
    const pw = w - padL - padR, ph = h - padT - padB, logMin = -2, logMax = 3;
    ctx.strokeStyle = "rgba(148,163,184,0.12)"; ctx.lineWidth = 1;
    ctx.font = `${9 * dpr}px ui-monospace, monospace`; ctx.fillStyle = "#64748b";
    ctx.textAlign = "left"; ctx.textBaseline = "alphabetic";
    for (let dec = logMin; dec <= logMax; dec++) {
      const y = padT + ph * (1 - (dec - logMin) / (logMax - logMin));
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
      ctx.fillText(dec >= 0 ? `${10 ** dec}` : `${(10 ** dec).toFixed(-dec)}`, 2 * dpr, y + 3 * dpr);
    }
    const mains = Number(NB.state.settings && NB.state.settings.notch) || 50;
    ctx.strokeStyle = "rgba(251,191,36,0.28)";
    for (const f0 of [mains, 2 * mains]) {
      const x = padL + (f0 / 500) * pw;
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + ph); ctx.stroke();
    }
    ctx.textAlign = "center";
    for (let hz = 0; hz <= 500; hz += 100) ctx.fillText(`${hz}`, padL + (hz / 500) * pw, h - 3 * dpr);
    for (let c = 0; c < 8; c++) {
      if (!podEnabled[c] || !fftAsd[c]) continue;
      const arr = fftAsd[c], isFoc = c === focusedPod;
      ctx.strokeStyle = COLORS[c];
      ctx.globalAlpha = focusedPod >= 0 && !isFoc ? 0.14 : isFoc ? 1 : 0.8;
      ctx.lineWidth = (isFoc ? 2.1 : 1.1) * dpr;
      ctx.beginPath();
      for (let i = 0; i < fftF.length; i++) {
        const x = padL + (fftF[i] / 500) * pw;
        const lv = NB.clamp(Math.log10(Math.max(1e-3, arr[i])), logMin, logMax);
        const y = padT + ph * (1 - (lv - logMin) / (logMax - logMin));
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  // Auto-ranging IMU plots: accel steps up to the LSM6DSL ±4 g full scale, gyro up to ±500 dps.
  const imuScale = {
    acc: { steps: [0.5, 1, 2, 4], cur: 2, below: 0, unit: "g", fs: 4 },
    gyr: { steps: [62.5, 125, 250, 500], cur: 250, below: 0, unit: "°/s", fs: 500 },
  };
  function drawImu(cvs, offset, sc, labelId, textNow, now) {
    const { ctx, w, h, dpr } = cvs;
    if (w < 2) return;
    ctx.fillStyle = "#0b0f17";
    ctx.fillRect(0, 0, w, h);
    const N = Math.min(R.imuCount, Math.round(5 * 208), R.IMU_N);
    const start = (R.imuHead - N + R.IMU_N) % R.IMU_N;
    let peak = 0;
    for (let k = 0; k < 3; k++) {
      const ring = R.imu[offset + k];
      for (let i = 0; i < N; i++) { const a = Math.abs(ring[(start + i) % R.IMU_N]); if (a > peak) peak = a; }
    }
    const want = sc.steps.find((s) => s >= peak * 1.08) || sc.steps[sc.steps.length - 1];
    if (want > sc.cur) { sc.cur = want; sc.below = 0; }
    else if (want < sc.cur) { if (!sc.below) sc.below = now; else if (now - sc.below > 1500) { sc.cur = want; sc.below = 0; } }
    else sc.below = 0;
    const half = sc.cur, mid = h / 2, ys = (h * 0.44) / half;
    ctx.strokeStyle = "rgba(148,163,184,0.10)"; ctx.lineWidth = 1;
    ctx.beginPath();
    for (const f of [-1, -0.5, 0, 0.5, 1]) { const y = mid - f * half * ys; ctx.moveTo(26 * dpr, y); ctx.lineTo(w, y); }
    ctx.stroke();
    ctx.font = `${8.5 * dpr}px ui-monospace, monospace`; ctx.fillStyle = "#64748b";
    ctx.textAlign = "left"; ctx.textBaseline = "middle";
    ctx.fillText(`+${half}`, 2 * dpr, mid - half * ys);
    ctx.fillText(`−${half}`, 2 * dpr, mid + half * ys);
    ctx.fillText("0", 2 * dpr, mid);
    if (N < 2) return;
    for (let k = 0; k < 3; k++) {
      const ring = R.imu[offset + k];
      ctx.strokeStyle = NB.AXIS[k]; ctx.lineWidth = 1.2 * dpr;
      ctx.beginPath();
      for (let i = 0; i < N; i++) {
        const x = 26 * dpr + (i / (Math.round(5 * 208) - 1)) * (w - 26 * dpr);
        const y = NB.clamp(mid - ring[(start + i) % R.IMU_N] * ys, 1, h - 1);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
    if (textNow) {
      const li = (R.imuHead - 1 + R.IMU_N) % R.IMU_N;
      const mag = Math.hypot(R.imu[offset][li], R.imu[offset + 1][li], R.imu[offset + 2][li]);
      const sat = peak >= sc.fs * 0.985 ? " · SAT" : "";
      NB.setText($(labelId), `±${half} ${sc.unit} · |v| ${mag.toFixed(sc.unit === "g" ? 2 : 0)}${sat}`);
    }
  }

  /* ---------------------------------------------------------------- controls */
  for (const [id, key, conv] of [["selMode", "mode", String], ["selGain", "gain", Number], ["selFilter", "filter", String],
    ["selNotch", "notch", Number], ["selLoff", "leadoff", String], ["selRld", "rld", String]]) {
    $(id).onchange = (e) => NB.send({ action: "settings", settings: { [key]: conv(e.target.value) } });
  }
  $("selWin").onchange = (e) => { timeWindowS = Number(e.target.value); NB.dirty = true; };
  $("selScale").onchange = (e) => { scaleMode = e.target.value; NB.dirty = true; };
  $("btnPause").onclick = (e) => {
    paused = !paused;
    R.frozen = paused;
    e.target.classList.toggle("active-btn", paused);
    e.target.textContent = paused ? "Resume" : "Pause";
  };
  $("btnLayout").onclick = (e) => {
    const g = chContainer.classList.toggle("grid2x4");
    e.target.classList.toggle("active-btn", g);
    e.target.textContent = g ? "8 Strips" : "2×4 Grid";
  };
  $("btnSidebar").onclick = (e) => {
    const hid = sidebar.classList.toggle("hidden");
    e.target.classList.toggle("active-btn", !hid);
  };
  async function loadReplays() {
    const d = await NB.api("GET", "/api/replays").catch(() => null);
    if (!d) return;
    const sel = $("selReplay"), cur = sel.value;
    sel.innerHTML = `<option value="">— file —</option>` +
      d.replays.map((r) => `<option value="${NB.esc(r.id)}">${NB.esc(r.name)} (${r.size_mb} MB)</option>`).join("");
    sel.value = cur;
  }
  $("selReplay").onfocus = loadReplays;
  $("btnReplay").onclick = () => {
    if (NB.state.ble_state === "replay") { NB.send({ action: "replay_stop" }); return; }
    const id = $("selReplay").value;
    if (!id) { NB.toast("Pick a recording or session to replay.", "info"); loadReplays(); return; }
    NB.send({ action: "replay", id });
  };
  NB.on("ws_open", loadReplays);
  NB.on("sessions_changed", loadReplays);

  NB.registerView("live", {
    onKey(e, down) {
      if (down && e.key === "Escape" && focusedPod >= 0 && !NB.isTyping(e)) setFocus(-1);
    },
    draw(t) {
      const textNow = t - lastTextT > 250;
      if (textNow) lastTextT = t;
      drawChannels(textNow); // while paused the ring is frozen, so this redraws the frozen frame
      if (!sidebar.classList.contains("hidden")) {
        drawRing();
        drawFft();
        drawImu(cvAcc, 0, imuScale.acc, "imuG", textNow, t);
        drawImu(cvGyr, 3, imuScale.gyr, "imuW", textNow, t);
      }
    },
  });
})();
