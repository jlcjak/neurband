/* neurband live app — Typing tab: hold-key character/word capture, GPU CTC training, and hands-free streaming notepad. */
"use strict";

(() => {
  const { $ } = NB;

  const S = {
    sub: "capture",        // "capture" | "live"
    capMode: "char",       // "char" | "word"
    status: null,          // typing_status from server
    cap: { active: false, char_counts: {}, n_chars: 0, n_words: 0, duration_s: 0, spans: [] },
    sessions: [],
    models: [],
    totalCounts: {},
    targetPerChar: 100,
    curPrompt: "",
    curKind: "char",
    charBag: [],           // Fisher-Yates shuffled deck: lagging tokens catch up first, then full shuffled rounds
    wordBag: [],
    customWords: [],       // Optional user-entered word(s) to drill in word mode
    holding: false,
    holdPointerId: null,
    gateHeld: false,
    lastFrame: null,
    text: "",
  };

  const SCROLL_LABELS = {
    "←": "← SCROLL LEFT",
    "→": "→ SCROLL RIGHT",
    "↑": "↑ SCROLL UP",
    "↓": "↓ SCROLL DOWN",
  };
  const SCROLL_SHORT = { "←": "← left", "→": "→ right", "↑": "↑ up", "↓": "↓ down" };

  function tokLabel(t) {
    if (t === " ") return "SPACE";
    if (t === "\b") return "⌫ BKSP";
    if (t === "\n") return "Double tap - Enter";
    if (SCROLL_LABELS[t]) return SCROLL_LABELS[t];
    return t;
  }
  function tokShort(t) {
    if (t === " ") return "SPC";
    if (t === "\b") return "⌫";
    if (t === "\n") return "2×↵";
    if (SCROLL_SHORT[t]) return SCROLL_SHORT[t];
    return t;
  }

  /* ---------------------------------------------------------------- sub-tab & prompt sampling */
  function setSub(sub) {
    S.sub = sub;
    $("tySubCap").classList.toggle("on", sub === "capture");
    $("tySubLive").classList.toggle("on", sub === "live");
    $("tyPaneCap").hidden = sub !== "capture";
    $("tyPaneLive").hidden = sub !== "live";
    if (sub === "live") {
      refreshModels();
    } else {
      refreshSessions();
    }
  }
  $("tySubCap").onclick = () => setSub("capture");
  $("tySubLive").onclick = () => setSub("live");

  function combinedCount(tok) {
    const base = Number(S.totalCounts[tok] || 0);
    const cur = S.cap.active ? Number((S.cap.char_counts || {})[tok] || 0) : 0;
    return base + cur;
  }

  function shuffle(arr) {
    const a = arr.slice();
    for (let i = a.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [a[i], a[j]] = [a[j], a[i]];
    }
    return a;
  }

  function pickNextPrompt(forceAdvance = false) {
    const tokens = (S.status && S.status.tokens) || [];
    if (S.capMode === "repeat" && tokens.length) {
      S.curKind = "char";
      const valid = tokens.some((m) => m.token === S.curPrompt);
      if (!valid) {
        S.curPrompt = tokens[0].token;
      } else if (forceAdvance) {
        const idx = tokens.findIndex((m) => m.token === S.curPrompt);
        S.curPrompt = tokens[(idx + 1) % tokens.length].token;
      }
      renderPrompt();
      return;
    }
    if (S.capMode === "word") {
      if (S.customWords.length) {
        if (!S.wordBag.length) {
          S.wordBag = S.customWords.length > 1 ? shuffle(S.customWords) : S.customWords.slice();
          if (S.wordBag.length > 1 && S.wordBag[0] === S.curPrompt) {
            S.wordBag.push(S.wordBag.shift());
          }
        }
        S.curPrompt = S.wordBag.shift();
        S.curKind = "word";
      } else {
        const words = (S.status && S.status.word_prompts) || ["the", "quick", "brown", "fox", "hello"];
        if (!S.wordBag.length) {
          S.wordBag = shuffle(words);
          if (S.wordBag.length > 1 && S.wordBag[0] === S.curPrompt) {
            S.wordBag.push(S.wordBag.shift());
          }
        }
        S.curPrompt = S.wordBag.shift();
        S.curKind = "word";
      }
    } else if (tokens.length) {
      // Shuffled-bag randomization: if >=2 tokens are lagging behind (e.g. newly added scroll gestures at 0),
      // drill them in random order first until they catch up; otherwise shuffle a full pass of all tokens!
      if (!S.charBag.length) {
        let minC = Infinity, maxC = -Infinity;
        for (const m of tokens) {
          const c = combinedCount(m.token);
          if (c < minC) minC = c;
          if (c > maxC) maxC = c;
        }
        const lagging = tokens.filter((m) => combinedCount(m.token) === minC).map((m) => m.token);
        const rest = tokens.filter((m) => combinedCount(m.token) > minC).map((m) => m.token);
        if (minC < maxC && lagging.length >= 2) {
          S.charBag = shuffle(lagging);
        } else {
          S.charBag = shuffle(lagging).concat(shuffle(rest));
        }
        // Avoid back-to-back repeat across round boundaries
        if (S.charBag.length > 1 && S.charBag[0] === S.curPrompt) {
          S.charBag.push(S.charBag.shift());
        }
      }
      S.curPrompt = S.charBag.shift();
      S.curKind = "char";
    }
    renderPrompt();
  }

  function renderPrompt() {
    const el = $("tyPromptChar");
    if (!el) return;
    const isWord = S.curKind === "word";
    const dispText = isWord ? S.curPrompt : tokLabel(S.curPrompt);
    el.classList.toggle("word", isWord || dispText.length > 8);
    NB.setText(el, dispText);
    const tokens = (S.status && S.status.tokens) || [];
    const meta = tokens.find((m) => m.token === S.curPrompt);
    if (isWord) {
      const tag = S.customWords.length
        ? ` · custom (${S.customWords.length === 1 ? "locked" : `${S.customWords.length} words`})`
        : "";
      NB.setText($("tyPromptHint"), `Hold Space and scribble the whole word smoothly, then release${tag}`);
    } else {
      const c = combinedCount(S.curPrompt);
      const what = SCROLL_LABELS[S.curPrompt] ? `${SCROLL_LABELS[S.curPrompt].slice(2).toLowerCase()} gesture — ` : "";
      const lockTag = S.capMode === "repeat" ? "🔒 REPEAT · " : "";
      NB.setText($("tyPromptHint"), `${lockTag}${what}${meta ? meta.hint : "scribble"} · ${c} / ${S.targetPerChar} total reps`);
    }
    const lockBtn = $("tyLockChar");
    if (lockBtn) {
      lockBtn.classList.toggle("active", S.capMode === "repeat");
      lockBtn.hidden = S.capMode === "word";
      NB.setText(lockBtn, S.capMode === "repeat" ? "🔒 Locked" : "🔓 Repeat");
    }
    $("tyPromptBox").classList.toggle("holding", S.holding);
    const bar = $("tyCustomBar");
    if (bar) bar.hidden = S.capMode !== "word";
    const clr = $("tyCustomClear");
    if (clr) clr.hidden = !S.customWords.length;
    // Highlight active tile in grid
    for (const tile of $("tyGrid").children) {
      tile.classList.toggle("cur", !isWord && tile.dataset.tok === S.curPrompt);
    }
  }

  function renderGrid() {
    const box = $("tyGrid");
    const tokens = (S.status && S.status.tokens) || [];
    if (!tokens.length) return;
    if (box.children.length !== tokens.length) {
      box.innerHTML = tokens.map((m) =>
        `<button class="ty-tile" data-tok="${NB.esc(m.token)}" title="${NB.esc(m.name)}: ${NB.esc(m.hint)}"><b>${NB.esc(tokShort(m.token))}</b><span>0</span></button>`
      ).join("");
      for (const tile of box.children) {
        tile.onclick = () => {
          if (S.capMode === "word") {
            S.capMode = "char";
            $("tyCapMode").value = "char";
          }
          S.curPrompt = tile.dataset.tok;
          S.curKind = "char";
          renderPrompt();
        };
      }
    }
    let grand = 0;
    for (const tile of box.children) {
      const tok = tile.dataset.tok;
      const c = combinedCount(tok);
      grand += c;
      tile.querySelector("span").textContent = String(c);
      tile.classList.toggle("done", c >= S.targetPerChar);
      tile.classList.toggle("mid", c >= Math.round(S.targetPerChar * 0.2) && c < S.targetPerChar);
      tile.classList.toggle("cur", S.curKind === "char" && tok === S.curPrompt);
    }
    NB.setText($("tyProgress"), `${grand} / ${tokens.length * S.targetPerChar} total chars`);
  }

  /* ---------------------------------------------------------------- capture controls */
  function applyCustomWords() {
    const inp = $("tyCustomWord");
    if (!inp) return;
    const raw = inp.value.trim();
    if (!raw) {
      S.customWords = [];
      S.wordBag = [];
      pickNextPrompt();
      inp.blur();
      return;
    }
    const validSet = new Set(((S.status && S.status.tokens) || []).map((m) => m.token));
    // Support comma-separated list (unless user explicitly wrote a phrase with comma like "hi, there!")
    // Split on comma only when every piece is non-empty and not followed by space+punctuation phrase
    const parts = raw.split(";").map((w) => w.trim().toLowerCase()).filter(Boolean);
    const cleaned = [];
    let dropped = false;
    for (const p of parts) {
      let s = "";
      for (const ch of p) {
        if (!validSet.size || validSet.has(ch)) s += ch;
        else dropped = true;
      }
      if (s) cleaned.push(s);
    }
    if (!cleaned.length) {
      NB.toast("No supported characters in custom word (use a-z, space, . , !).", "warn");
      return;
    }
    if (dropped) NB.toast("Unsupported characters were stripped from custom word.", "warn");
    S.capMode = "word";
    $("tyCapMode").value = "word";
    S.customWords = cleaned;
    S.wordBag = [];
    pickNextPrompt();
    inp.blur();
  }
  $("tyCustomSet").onclick = applyCustomWords;
  $("tyCustomWord").onkeydown = (e) => {
    if (e.key === "Enter") { e.preventDefault(); applyCustomWords(); }
  };
  $("tyCustomClear").onclick = () => {
    $("tyCustomWord").value = "";
    S.customWords = [];
    S.wordBag = [];
    pickNextPrompt();
  };

  function toggleRepeatChar() {
    if (S.capMode === "repeat") {
      S.capMode = "char";
    } else {
      S.capMode = "repeat";
      S.curKind = "char";
      const tokens = (S.status && S.status.tokens) || [];
      if (tokens.length && !tokens.some((m) => m.token === S.curPrompt)) {
        S.curPrompt = tokens[0].token;
      }
    }
    $("tyCapMode").value = S.capMode;
    renderPrompt();
  }
  if ($("tyLockChar")) $("tyLockChar").onclick = toggleRepeatChar;

  $("tyCapMode").onchange = (e) => {
    S.capMode = e.target.value;
    S.wordBag = [];
    pickNextPrompt();
  };
  $("tyTargetSel").onchange = (e) => {
    S.targetPerChar = Number(e.target.value) || 100;
    renderGrid();
    renderPrompt();
  };
  $("tySkip").onclick = () => pickNextPrompt(true);
  $("tyUndo").onclick = () => NB.send({ action: "typing_span_undo" });
  $("tyCapBtn").onclick = () => {
    if (S.cap.active) {
      NB.send({ action: "typing_cap_stop" });
    } else {
      NB.send({
        action: "typing_cap_start",
        donning_id: $("tyDonning").value.trim() || "donning_1",
        notes: $("tyNotes").value.trim(),
        cap_mode: S.capMode,
      });
    }
  };

  function startHold() {
    if (!S.cap.active || S.holding) return;
    S.holding = true;
    NB.send({ action: "typing_span_down", text: S.curPrompt, kind: S.curKind });
    NB.audio.chime("down");
    renderPrompt();
  }
  function endHold(discard = false) {
    if (!S.holding) return;
    S.holding = false;
    S.holdPointerId = null;
    if (discard) {
      NB.send({ action: "typing_span_up", discard: true });
      renderPrompt();
    } else {
      NB.send({ action: "typing_span_up" });
      NB.audio.chime("up");
      pickNextPrompt();
    }
  }

  // Touch & mouse press-and-hold on the big prompt box (phone-friendly alternative to Spacebar!)
  const promptBox = $("tyPromptBox");
  if (promptBox) {
    promptBox.addEventListener("contextmenu", (e) => e.preventDefault());
    promptBox.addEventListener("pointerdown", (e) => {
      if (e.pointerType === "mouse" && e.button !== 0) return;
      e.preventDefault();
      if (!S.cap.active) {
        NB.toast("Tap ● Start Typing Capture first, then press & hold here!", "info");
        return;
      }
      if (S.holding) return;
      S.holdPointerId = e.pointerId;
      try { promptBox.setPointerCapture(e.pointerId); } catch {}
      startHold();
    });
    const finishTouch = (e, discard) => {
      if (!S.holding || S.holdPointerId !== e.pointerId) return;
      e.preventDefault();
      try { promptBox.releasePointerCapture(e.pointerId); } catch {}
      endHold(discard);
    };
    promptBox.addEventListener("pointerup", (e) => finishTouch(e, false));
    promptBox.addEventListener("pointercancel", (e) => finishTouch(e, true));
    promptBox.addEventListener("lostpointercapture", (e) => {
      if (S.holding && S.holdPointerId === e.pointerId) endHold(false);
    });
  }

  function renderCaptureState() {
    const act = !!S.cap.active;
    const btn = $("tyCapBtn");
    NB.setText(btn, act ? "■ Stop & Save Session" : "● Start Typing Capture");
    btn.classList.toggle("active", act);
    const streaming = NB.state.ble_state === "streaming" || NB.state.ble_state === "replay";
    btn.disabled = !NB.serverUp || (!act && !streaming);
    $("tyDonning").disabled = act;
    $("tyUndo").disabled = !act;
    const st = act
      ? `REC ${S.cap.n_chars || 0} chars · ${S.cap.n_words || 0} words · ${NB.fmtDur(S.cap.duration_s || 0)}`
      : "Not recording — click Start Typing Capture";
    NB.setText($("tyCapStats"), st);
    renderGrid();
    renderPrompt();
  }

  /* ---------------------------------------------------------------- sessions & GPU training */
  async function refreshSessions() {
    const d = await NB.apiSafe("GET", "/api/typing/sessions");
    if (!d) return;
    S.sessions = d.sessions || [];
    S.totalCounts = d.total_char_counts || {};
    const box = $("tySessList");
    if (!S.sessions.length) {
      box.innerHTML = `<div class="muted" style="font-size:11.5px;padding:6px">No typing sessions yet. Start a capture and hold Space while scribbling letters!</div>`;
    } else {
      const checked = new Set(Array.from(box.querySelectorAll("input:checked")).map((i) => i.value));
      box.innerHTML = S.sessions.map((s) => {
        const isChk = checked.size ? checked.has(s.session_id) : true;
        const shortName = s.session_id.replace(/_\d{8}_\d{6}$/, "");
        return `<label class="ty-sess-row">
          <input type="checkbox" value="${NB.esc(s.session_id)}" ${isChk ? "checked" : ""} />
          <span class="ts-id">${NB.esc(shortName)} <i class="muted">${NB.esc(s.donning_id)}</i></span>
          <span class="ts-meta">${s.n_chars}c · ${s.n_words}w · ${s.duration_s}s</span>
          <button type="button" class="small-btn ty-ren-btn" data-sid="${NB.esc(s.session_id)}" data-short="${NB.esc(shortName)}" title="Rename session" style="padding:1px 5px;font-size:11px;margin-left:4px">✎</button>
          <button type="button" class="small-btn ty-del-btn" data-sid="${NB.esc(s.session_id)}" data-short="${NB.esc(shortName)}" title="Delete session permanently" style="padding:1px 5px;font-size:11px;color:#f87171">✕</button>
        </label>`;
      }).join("");
      for (const btn of box.querySelectorAll(".ty-ren-btn")) {
        btn.onclick = async (e) => {
          e.preventDefault();
          e.stopPropagation();
          const sid = btn.dataset.sid;
          const cur = btn.dataset.short || sid;
          const next = window.prompt("Rename session:", cur);
          if (!next || next.trim() === cur) return;
          const res = await NB.apiSafe("POST", `/api/typing/sessions/${encodeURIComponent(sid)}/rename`, { name: next.trim() });
          if (res && res.ok) refreshSessions();
        };
      }
      for (const btn of box.querySelectorAll(".ty-del-btn")) {
        btn.onclick = async (e) => {
          e.preventDefault();
          e.stopPropagation();
          const sid = btn.dataset.sid;
          const label = btn.dataset.short || sid;
          if (!window.confirm(`Delete typing session "${label}" permanently?`)) return;
          const res = await NB.apiSafe("DELETE", `/api/typing/sessions/${encodeURIComponent(sid)}`);
          if (res && res.ok) refreshSessions();
        };
      }
    }
    renderGrid();
    renderPrompt();
  }

  async function refreshModels() {
    const d = await NB.apiSafe("GET", "/api/typing/models");
    if (!d) return;
    S.models = d.models || [];
    const sel = $("tyModelSel");
    if (!S.models.length) {
      sel.innerHTML = `<option value="">(no typing CTC model yet)</option>`;
    } else {
      sel.innerHTML = S.models.map((m) => {
        const isBand = m.preset === "band";
        const tag = isBand ? ` [BAND ${m.int8_kb || Math.round((m.n_params || 33000) / 1024)}KB]` : "";
        const t1 = m.val_top1 != null ? ` · ${(m.val_top1 * 100).toFixed(0)}%` : "";
        const cer = m.val_cer != null ? ` CER ${(m.val_cer * 100).toFixed(0)}%` : "";
        const q = m.val_cer_int8 != null ? ` (int8 ${(m.val_cer_int8 * 100).toFixed(0)}%)` : "";
        return `<option value="${NB.esc(m.model_id)}" ${m.active ? "selected" : ""}>${NB.esc(m.model_id)}${tag}${t1}${cer}${q}</option>`;
      }).join("");
    }
  }

  $("tyModelSel").onchange = async (e) => {
    const mid = e.target.value;
    if (!mid) return;
    const d = await NB.apiSafe("POST", `/api/typing/models/${encodeURIComponent(mid)}/load`);
    if (d) NB.toast(`Loaded typing model ${mid}`, "ok");
  };

  $("tyTrainBtn").onclick = async () => {
    if (S.trainRunning) { await NB.apiSafe("POST", "/api/typing/train/cancel"); return; }
    const sids = Array.from($("tySessList").querySelectorAll("input:checked")).map((i) => i.value);
    if (!sids.length) { NB.toast("Select at least one typing session to train.", "warn"); return; }
    const epochs = Number($("tyEpochs").value) || 80;
    const model_name = $("tyModelName").value.trim() || null;
    const target = ($("tyTrainTarget") && $("tyTrainTarget").value) || "band";
    await NB.apiSafe("POST", "/api/typing/train", { sessions: sids, epochs, model_name, target });
  };

  function renderTrainState(st) {
    if (!st) return;
    S.trainRunning = !!st.running;
    $("tyTrainBtn").disabled = st.status === "cancelling";
    NB.setText($("tyTrainBtn"), st.running ? (st.status === "cancelling" ? "Stopping…" : "■ Stop Training") : "⚡ Train Band CTC on Selected Sessions");
    const bar = $("tyTrainBar"), txt = $("tyTrainTxt");
    if (st.running && st.progress) {
      const p = st.progress;
      const stages = p.stages || 1, stage = p.stage || 1;
      const pct = p.parallel
        ? Math.round((p.epoch / Math.max(1, p.epochs)) * 100)
        : Math.round((((stage - 1) + (p.epoch / Math.max(1, p.epochs))) / stages) * 100);
      bar.style.width = `${pct}%`;
      if (p.parallel) {
        const bStr = p.band_cer != null ? ` · Band CER ${(p.band_cer * 100).toFixed(1)}%` : "";
        NB.setText(txt, `[2-GPU PC+BAND] Ep ${p.epoch}/${p.epochs} · PC CER ${(p.val_cer * 100).toFixed(1)}%${bStr}`);
      } else {
        const pfx = stages > 1 ? `[${stage}/${stages} ${(p.preset || "pc").toUpperCase()}] ` : (p.preset === "band" ? "[BAND] " : "");
        NB.setText(txt, `${pfx}Epoch ${p.epoch}/${p.epochs} · loss ${p.train_loss} · Top-1 ${(p.val_top1 * 100).toFixed(1)}% · CER ${(p.val_cer * 100).toFixed(1)}%`);
      }
    } else if (st.running) {
      bar.style.width = "5%";
      NB.setText(txt, "Extracting 50 Hz EMG+IMU features & preparing CTC splices…");
    } else if (st.status === "done" && st.result) {
      const r = st.result;
      bar.style.width = "100%";
      let msg = `Done (${r.train_time_s}s): Top-1 ${(r.val_top1 * 100).toFixed(1)}% · CER ${(r.val_cer * 100).toFixed(1)}%`;
      if (r.val_cer_int8 != null) msg += ` (int8 CER ${(r.val_cer_int8 * 100).toFixed(1)}%, ${r.int8_kb} KB)`;
      if (r.band_result) {
        const b = r.band_result;
        msg += ` | Band (${b.int8_kb} KB): CER ${(b.val_cer * 100).toFixed(1)}% (int8 ${(b.val_cer_int8 * 100).toFixed(1)}%)`;
      }
      NB.setText(txt, msg);
    } else if (st.status === "cancelled") {
      bar.style.width = "0%";
      NB.setText(txt, "Training stopped — nothing was saved.");
    } else if (st.status === "error") {
      bar.style.width = "0%";
      NB.setText(txt, `Error: ${st.error}`);
    } else {
      bar.style.width = "0%";
      NB.setText(txt, "Idle — collect ~20–100 reps/char across donnings, then train on GPU.");
    }
  }

  /* ---------------------------------------------------------------- live typing notepad & decoder */
  $("tyInfBtn").onclick = async () => {
    const en = !(S.status && S.status.enabled);
    await NB.apiSafe("POST", "/api/typing/inference", { enabled: en });
  };
  $("tyClearPad").onclick = () => { S.text = ""; $("tyPad").value = ""; };
  $("tyCopyPad").onclick = () => {
    navigator.clipboard && navigator.clipboard.writeText($("tyPad").value).then(() => NB.toast("Copied typed text!", "ok"));
  };
  $("tyPad").oninput = (e) => { S.text = e.target.value; };

  let actionPillTimer = null;
  function flashAction(label) {
    const pill = $("tyActionPill");
    if (!pill) return;
    NB.setText(pill, label);
    pill.style.color = "#38bdf8";
    clearTimeout(actionPillTimer);
    actionPillTimer = setTimeout(() => { pill.style.color = ""; }, 900);
  }

  // Scroll gestures act as the arrow keys on the notepad: they move the caret; letters and backspace
  // then type at the caret, like a keyboard.
  function caretMove(text, pos, tok) {
    if (tok === "←") return Math.max(0, pos - 1);
    if (tok === "→") return Math.min(text.length, pos + 1);
    const lineStart = text.lastIndexOf("\n", pos - 1) + 1;
    const col = pos - lineStart;
    if (tok === "↑") {
      if (lineStart === 0) return 0;
      const prevStart = text.lastIndexOf("\n", lineStart - 2) + 1;
      return Math.min(prevStart + col, lineStart - 1);
    }
    const lineEnd = text.indexOf("\n", pos);
    if (lineEnd < 0) return text.length;
    const nextEnd = text.indexOf("\n", lineEnd + 1);
    return Math.min(lineEnd + 1 + col, nextEnd < 0 ? text.length : nextEnd);
  }

  function applyToken(tok) {
    if (!tok) return;
    const pad = $("tyPad");
    S.text = pad.value;
    let pos = pad.selectionStart == null ? S.text.length : pad.selectionStart;
    if (SCROLL_LABELS[tok]) {
      pos = caretMove(S.text, pos, tok);
      const before = S.text.slice(0, pos).split("\n");
      flashAction(`${SCROLL_LABELS[tok]} · line ${before.length}, col ${before[before.length - 1].length + 1}`);
      NB.audio.chime("tick");
    } else if (tok === "\b") {
      if (pos > 0) { S.text = S.text.slice(0, pos - 1) + S.text.slice(pos); pos -= 1; }
      NB.audio.chime("undo");
    } else {
      S.text = S.text.slice(0, pos) + tok + S.text.slice(pos);
      pos += tok.length;
      if (tok === "\n") flashAction("↵ ENTER");
      NB.audio.chime("tick");
    }
    pad.value = S.text;
    // no focus(): the page listens for Space (push-to-type); a focused textarea would swallow it
    pad.setSelectionRange(pos, pos);
    if (pos >= S.text.length) pad.scrollTop = pad.scrollHeight;
  }

  const DEC_SLIDERS = [
    ["peak_commit", "Peak-Commit (wait for stroke end; prevents a→d misfires)", "chk"],
    ["push_to_type", "Push-to-Type (Hold Space; off = Hands-Free CTC)", "chk"],
    ["min_prob", "Min emit confidence", 0.15, 0.90, 0.05],
    ["min_peak_frames", "Min peak frames (@50Hz, instant mode)", 1, 8, 1],
    ["blank_reset_frames", "Blank reset frames", 1, 10, 1],
    ["lm_weight", "English bigram LM weight (0=Raw)", 0.0, 1.0, 0.05],
  ];
  const decEls = {};
  let decTimer = null, decPending = {};
  function sendDecPatch(k, v) {
    decPending[k] = v;
    clearTimeout(decTimer);
    decTimer = setTimeout(async () => {
      const p = decPending; decPending = {};
      await NB.apiSafe("POST", "/api/typing/decoder", p);
    }, 90);
  }
  function buildDecSliders() {
    const box = $("tyDecTune");
    box.innerHTML = "";
    for (const [k, label, a, b, step] of DEC_SLIDERS) {
      const row = document.createElement("div");
      if (a === "chk") {
        row.className = "tune check";
        row.innerHTML = `<label>${label}</label><input type="checkbox" />`;
        const inp = row.querySelector("input");
        inp.onchange = () => sendDecPatch(k, inp.checked);
        decEls[k] = { inp, kind: "chk" };
      } else {
        row.className = "tune";
        row.innerHTML = `<label>${label}</label><output>—</output><input type="range" min="${a}" max="${b}" step="${step}" />`;
        const inp = row.querySelector("input"), out = row.querySelector("output");
        inp.oninput = () => {
          const v = Number(inp.value);
          out.textContent = step >= 1 ? v.toFixed(0) : v.toFixed(2);
          sendDecPatch(k, v);
        };
        decEls[k] = { inp, out, step, kind: "num" };
      }
      box.appendChild(row);
    }
  }
  buildDecSliders();

  function syncStatus() {
    const st = S.status;
    if (!st) return;
    const en = !!st.enabled;
    const btn = $("tyInfBtn");
    NB.setText(btn, en ? "■ Stop Live Typing" : "▶ Start Live Typing");
    btn.classList.toggle("active", en);
    const badge = $("tyBadge");
    if (S.cap.active) {
      NB.setText(badge, "CAPTURING");
      badge.className = "i2-badge tilt";
    } else if (en) {
      const mode = st.decoder_config && st.decoder_config.push_to_type ? "PUSH-TO-TYPE" : "HANDS-FREE CTC";
      NB.setText(badge, st.model_id ? `LIVE · ${mode}` : "LIVE · NO MODEL");
      badge.className = "i2-badge moving";
    } else {
      NB.setText(badge, "IDLE");
      badge.className = "i2-badge";
    }
    const cfg = st.decoder_config || {};
    for (const [k, el] of Object.entries(decEls)) {
      if (cfg[k] === undefined || document.activeElement === el.inp) continue;
      if (el.kind === "chk") el.inp.checked = !!cfg[k];
      else {
        el.inp.value = String(cfg[k]);
        el.out.textContent = el.step >= 1 ? Number(cfg[k]).toFixed(0) : Number(cfg[k]).toFixed(2);
      }
    }
    S.totalCounts = st.total_char_counts || S.totalCounts;
    if (st.train_state) renderTrainState(st.train_state);
    renderGrid();
    renderPrompt();
  }

  function renderLiveFrame(f) {
    if (!f) return;
    const activePct = Math.round((1 - (f.blank_prob || 0)) * 100);
    $("tyBlankBar").style.width = `${activePct}%`;
    NB.setText($("tyBlankVal"), `${activePct}% stroke · ${f.emg_uv} µV`);
    const top5 = f.top5 || [];
    $("tyTop5").innerHTML = top5.map(([tok, p], idx) => `
      <div class="prob ${idx === 0 ? "top" : ""}" style="--c:${idx === 0 ? "#38bdf8" : "#64748b"}">
        <span class="pl" style="font-family:var(--mono);font-size:13px">${NB.esc(tokLabel(tok))}</span>
        <div class="pb"><div style="width:${(p * 100).toFixed(1)}%"></div></div>
        <span class="pv">${(p * 100).toFixed(0)}%</span>
      </div>
    `).join("");
  }

  /* ---------------------------------------------------------------- contact quality indicator */
  const contactBad = { since: 0, goodSince: 0 };
  function renderContact(ct) {
    const dots = $("tyContactDots"), ov = $("tyContactOverall"), strip = $("tyContactStrip");
    if (!dots || !strip) return;
    if (!dots.children.length) dots.innerHTML = Array.from({ length: 8 }, (_, i) => `<i title="Pod ${i + 1}"></i>`).join("");
    if (!ct || !ct.pods) {
      for (const d of dots.children) { d.style.background = ""; d.className = ""; }
      NB.setText(ov, "—");
      strip.hidden = true;
      return;
    }
    const pods = ct.pods;
    for (let i = 0; i < 8; i++) {
      const p = pods[i], el = dots.children[i];
      if (!p || !el) continue;
      el.style.background = NB.CONTACT[p.status] || "#64748b";
      el.className = p.status === "open" ? "open" : "";
      el.title = `Pod ${p.pod}: ${p.status.toUpperCase()} (${p.reason || "ok"}) · 50Hz ${p.hum_uv ?? "?"} µV`;
    }
    NB.setText(ov, (ct.overall || "unknown").toUpperCase());
    ov.style.color = NB.CONTACT[ct.overall] || "";
    const bad = pods.filter((p) => p.status === "poor" || p.status === "open");
    const now = performance.now();
    if (bad.length) {
      contactBad.goodSince = 0;
      if (!contactBad.since) contactBad.since = now;
      if (now - contactBad.since > 900) {
        const open = bad.some((p) => p.status === "open");
        strip.className = "contact-strip" + (open ? " open" : "");
        NB.setHTML(strip, `<span class="cs-ico">⚠</span><span class="cs-pods">${bad.map((p) =>
          `<span class="cs-pod" style="color:${NB.CONTACT[p.status]}" title="${NB.esc(p.reason)}">P${p.pod} ${p.status.toUpperCase()} · ${NB.esc(p.reason)}</span>`).join("")}</span>
          <span class="cs-tip">${open ? "Electrode lifted? Re-seat it — press Backspace/Z to undo bad reps." : "Check electrode contact / gel."}</span>`);
        strip.hidden = false;
      }
    } else {
      contactBad.since = 0;
      if (!contactBad.goodSince) contactBad.goodSince = now;
      if (now - contactBad.goodSince > 700) strip.hidden = true;
    }
  }

  /* ---------------------------------------------------------------- WS events */
  NB.on("telemetry", (d) => renderContact(d.contact));
  NB.on("typing_status", (d) => {
    S.status = d;
    if (!S.curPrompt && d.tokens && d.tokens.length) pickNextPrompt();
    syncStatus();
  });
  NB.on("typing_capture", (d) => {
    S.cap = d.active ? d : { active: false, char_counts: {}, n_chars: 0, n_words: 0, duration_s: 0, spans: [] };
    S.holding = false;
    renderCaptureState();
    syncStatus();
  });
  NB.on("typing_span", (d) => {
    Object.assign(S.cap, d);
    renderCaptureState();
  });
  NB.on("typing_sessions_changed", () => refreshSessions());
  NB.on("typing_models_changed", () => refreshModels());
  NB.on("typing_train", (d) => renderTrainState(d.state));
  NB.on("typing_emit", (d) => { if (d.token) applyToken(d.token); });
  NB.on("typing_frames", (d) => {
    for (const f of d.frames || []) {
      S.lastFrame = f;
      if (f.emitted) applyToken(f.emitted);
    }
    if (NB.activeView === "typing" && S.sub === "live" && S.lastFrame) {
      renderLiveFrame(S.lastFrame);
    }
  });
  NB.on("header", renderCaptureState);
  NB.on("blur", () => {
    if (S.holding) endHold(true);
    if (S.gateHeld) { S.gateHeld = false; NB.send({ action: "typing_gate", down: false }); }
  });

  NB.registerView("typing", {
    onShow() {
      refreshSessions();
      refreshModels();
      syncStatus();
      renderCaptureState();
    },
    onKey(e, down) {
      if (NB.isTyping(e) || e.ctrlKey || e.metaKey || e.altKey) return;
      if (S.sub === "capture") {
        if (e.code === "Space") {
          e.preventDefault();
          if (down && !e.repeat && S.cap.active && !S.holding) {
            startHold();
          } else if (!down && S.holding) {
            endHold(false);
          }
        } else if (down && !e.repeat && (e.code === "Backspace" || e.code === "KeyZ")) {
          if (S.cap.active) { e.preventDefault(); NB.send({ action: "typing_span_undo" }); NB.audio.chime("undo"); }
        } else if (down && !e.repeat && (e.code === "ArrowRight" || e.code === "Tab")) {
          e.preventDefault();
          pickNextPrompt(true);
        } else if (down && !e.repeat && e.code === "KeyL" && S.capMode !== "word") {
          e.preventDefault();
          toggleRepeatChar();
        }
      } else if (S.sub === "live") {
        const pushMode = S.status && S.status.decoder_config && S.status.decoder_config.push_to_type;
        if (pushMode && e.code === "Space") {
          e.preventDefault();
          if (down && !e.repeat && !S.gateHeld) {
            S.gateHeld = true;
            NB.send({ action: "typing_gate", down: true });
          } else if (!down && S.gateHeld) {
            S.gateHeld = false;
            NB.send({ action: "typing_gate", down: false });
          }
        }
      }
    },
  });
})();
