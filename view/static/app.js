// 5m Trading View: the page (docs/ui-redesign.md). Read-only: it only RECEIVES snapshots
// over the local WebSocket and never sends anything. All text is set with textContent
// (never innerHTML), so nothing from the exchange can become markup. Styling is done with
// class toggles; the moving parts (now-marker, timebar segments) through the CSSOM only.
// Prices arrive as exact decimal strings, and cents labels, the lead side and the next
// level are computed by the server with Decimal: this script does no price arithmetic.
"use strict";

(() => {
  const WINDOW_MS = 300000;
  const PAGE_STALE_MS = 3000;            // no snapshot for this long: everything is shown as frozen
  const DEFAULT_PHASES = { risk_s: 120, safe_s: 160, last_call_s: 210, averaging_s: 240, window_s: 300 };
  const COIN_STATUS = {
    ok: "",
    stale: "Stale",
    disconnected: "Disconnected",
    no_window: "No window",
    key_rejected: "Key rejected",
    clock_skew: "Clock off",
    clock_unchecked: "Checking clock",
  };
  const BOOK_STATE = {
    disconnected: ["warn", "Order books disconnected", "Reconnecting to the markets WebSocket…"],
    key_rejected: ["bad", "API key rejected", "Order books are off. Fix ~/.config/pm5m-view/credentials.env, then restart. Spot prices keep running."],
    clock_skew: ["bad", "This Mac's clock is too far off the exchange's", "Order books stay off until it is fixed (System Settings › General › Date & Time)."],
    clock_unchecked: ["info", "Checking the clock", "Checking the clock before opening the order books…"],
  };
  const PTB_TEXT = { waiting: "waiting…", given_up: "not published", none: "–" };
  // Strategy indicator (computed server-side in view/strategy.py). Display maps only: every
  // threshold and the stake come from the snapshot's strategy_cfg, never from this file.
  const STRAT_CLASS = { GO: "strat-go", WATCH: "strat-watch", NO: "strat-no", "NO DATA": "strat-nodata" };
  const TREND = { up: "↑", down: "↓" };

  const $ = (id) => document.getElementById(id);
  let snap = null;
  let offsetMs = 0;                      // server clock minus this browser's clock
  let lastMsgAt = 0;
  let connected = false;
  let backoffMs = 500;
  let retryAt = 0;                       // when the next reconnect attempt starts (page socket)
  const cards = new Map();
  let levelHeader = null;
  let reconnectDetail = null;            // the "Reconnecting in N s" line while the page socket is down

  const RECENT_COLLAPSED = 3;            // Recent shows the newest 3 until "Show all" is pressed
  const pad = (n) => String(n).padStart(2, "0");
  const h12 = (d) => d.getHours() % 12 || 12;
  const hms = (ms) => { const d = new Date(ms); return `${h12(d)}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };  // 4:21:06 (local, no AM/PM)
  const hm = (ms) => { const d = new Date(ms); return `${h12(d)}:${pad(d.getMinutes())}`; };

  // Display-only formatting of EXACT decimal strings: plain string work, never float math.
  const group = (digits) => digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");      // "59401" -> "59,401"
  function splitNum(text) {                     // "-1190.19" -> ["-", "1190", ".19"]
    const sign = text.startsWith("-") || text.startsWith("+") ? text[0] : "";
    const body = sign ? text.slice(1) : text;
    const dot = body.indexOf(".");
    return [sign, dot < 0 ? body : body.slice(0, dot), dot < 0 ? "" : body.slice(dot)];
  }
  function money(text) {                        // "59401.39" -> "$59,401.39"
    if (text === null || text === undefined) return null;
    const [sign, int, frac] = splitNum(String(text));
    return `${sign === "-" ? "-" : ""}$${group(int)}${frac}`;
  }
  function grouped(text) {                      // "+1190.19" -> "+1,190.19"
    const [sign, int, frac] = splitNum(String(text));
    return `${sign}${group(int)}${frac}`;
  }
  function trimZeros(text) {                    // "0.960" -> "0.96", "0.90" -> "0.9"
    const t = String(text);
    return t.includes(".") ? t.replace(/0+$/, "").replace(/\.$/, "") : t;
  }
  let recentExpanded = false;                   // local UI state only
  const mss = (sec) => `${Math.floor(sec / 60)}:${pad(Math.floor(sec % 60))}`;
  const centsText = (c) => (c === null || c === undefined ? "–" : `${c}¢`);
  const age = (ms) => (ms === null || ms === undefined ? "–" : `${(ms / 1000).toFixed(1)} s`);
  const serverNow = () => Date.now() + offsetMs;
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };

  function ago(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    if (s < 60) return `${s} s ago`;
    const m = Math.floor(s / 60);
    return m < 60 ? `${m} min ago` : `${Math.floor(m / 60)} h ago`;
  }

  // phase at `sec` seconds into the window: [class, label, next label, seconds until next]
  function phaseOf(sec, p) {
    if (sec >= p.averaging_s) return ["avg", "Locked", "new window", p.window_s - sec];
    if (sec >= p.last_call_s) return ["lastcall", "Last call", "locked", p.averaging_s - sec];
    if (sec >= p.safe_s) return ["safe", "Safe window", "last call", p.last_call_s - sec];
    if (sec >= p.risk_s) return ["risk", "Risk window", "safe window", p.safe_s - sec];
    return ["wait", "Wait", "risk window", p.risk_s - sec];
  }

  // ------------------------------------------------------------ clock (10 Hz)

  function renderClock() {
    const now = serverNow();
    const open = now - (now % WINDOW_MS);
    const close = open + WINDOW_MS;
    const left = Math.max(0, Math.ceil((close - now) / 1000));
    const p = (snap && snap.phases) || DEFAULT_PHASES;
    const sec = (now - open) / 1000;
    const [cls, label, nextLabel, untilNext] = phaseOf(sec, p);
    $("countdown").textContent = mss(left);
    $("top").className = `phase-${cls}`;
    $("phase").textContent = label;
    $("next-phase").textContent = `Next: ${nextLabel} in ${mss(Math.max(0, Math.ceil(untilNext)))}`;
    $("window-times").textContent = `Window ${hm(open)}–${hm(close)} · next opens ${hm(close)}`;
    $("phase-marker").style.left = `${((sec / p.window_s) * 100).toFixed(2)}%`;
    $("local-clock").textContent = hms(Date.now());

    const frozen = !connected || Date.now() - lastMsgAt > PAGE_STALE_MS;
    document.body.classList.toggle("page-stale", frozen);
    $("conn").textContent = connected ? (frozen ? "No updates" : "Live") : "Disconnected";
    $("conn").className = `chip ${connected && !frozen ? "chip-ok" : "chip-bad"}`;
    if (!connected && reconnectDetail) {
      reconnectDetail.textContent = `Reconnecting in ${Math.max(0, Math.ceil((retryAt - Date.now()) / 1000))} s · prices below are frozen`;
    }
    if (snap) renderLatestWhen(snap.latest_price_alert);
  }

  function renderTimebar(p) {
    const seg = (id, from, to) => {
      $(id).style.left = `${(from / p.window_s) * 100}%`;
      $(id).style.width = `${((to - from) / p.window_s) * 100}%`;
    };
    seg("seg-wait", 0, p.risk_s);
    seg("seg-risk", p.risk_s, p.safe_s);
    seg("seg-safe", p.safe_s, p.last_call_s);
    seg("seg-last", p.last_call_s, p.averaging_s);
    seg("seg-locked", p.averaging_s, p.window_s);
  }

  // ------------------------------------------------------------ latest alert

  function renderLatestWhen(la) {
    if (!la) { $("latest-when").textContent = ""; return; }
    const when = `${ago(serverNow() - la.t_ms)} · ${hms(la.t_ms)}`;
    $("latest-when").textContent = la.in_current_window ? when : `last window · ${when}`;
  }

  function renderLatest(la) {
    const card = $("latest-alert");
    card.classList.toggle("is-empty", !la);
    card.classList.toggle("is-up", !!la && la.in_current_window && la.side === "Up");
    card.classList.toggle("is-down", !!la && la.in_current_window && la.side === "Down");
    card.classList.toggle("is-old", !!la && !la.in_current_window);
    if (!la) {
      $("latest-title").textContent = "No price alerts yet this session";
      $("latest-ask").textContent = "";
      $("latest-sub").textContent = "";
    } else if (la.kind === "go") {                 // strategy GO: side colours like levels, z and ask below
      $("latest-title").textContent = `${la.coin} ${la.side} GO`;
      $("latest-ask").textContent = "";
      $("latest-sub").textContent = `z ${la.z ?? "–"} · ask ${centsText(la.ask_c)}`;
    } else {
      $("latest-title").textContent = `${la.coin} ${la.side} ${la.label}`;
      $("latest-ask").textContent = `ask ${trimZeros(la.ask)}`;
      const next = la.next_label === null ? "Highest level reached." : `Next level for this side: ${la.next_label}.`;
      $("latest-sub").textContent = `Crossed ${la.label} upward. ${next}`;
    }
    renderLatestWhen(la);
  }

  // ------------------------------------------------------------ recent list

  function renderRecent(alerts) {
    const shown = recentExpanded ? alerts : alerts.slice(0, RECENT_COLLAPSED);
    const rows = shown.map((a) => {
      const li = el("li");
      const sideDot = a.side === "Up" ? "dot-up" : "dot-down";
      const dot = { price: sideDot, go: sideDot, fading: "dot-fading" }[a.kind] ?? "dot-clock";
      const text = { price: `${a.coin} ${a.side} ${a.label}`, go: `${a.coin} ${a.side} GO`,
                     fading: `${a.coin} ${a.side} fading` }[a.kind] ?? a.text;
      const right = a.kind === "price" || a.kind === "go" ? `ask ${trimZeros(a.ask)}`
                  : a.kind === "fading" ? `z ${a.z ?? "–"}` : "";
      li.append(el("span", `rl-dot ${dot}`), el("span", "rl-text", text),
                el("span", "rl-ask num", right), el("span", "rl-time num", hms(a.t_ms)));
      return li;
    });
    if (!rows.length) rows.push(el("li", "muted", "none yet"));
    $("alerts").replaceChildren(...rows);
    const toggle = $("recent-toggle");
    toggle.classList.toggle("hidden", alerts.length <= RECENT_COLLAPSED);
    toggle.textContent = recentExpanded ? "Show less" : `Show all (${alerts.length})`;
    toggle.setAttribute("aria-expanded", recentExpanded ? "true" : "false");
  }

  function onRecentToggle() {                   // local UI state only: nothing is sent anywhere
    recentExpanded = !recentExpanded;
    if (snap) renderRecent(snap.alerts);
  }

  // ------------------------------------------------------------ levels grid

  function renderLevels(s) {
    const grid = $("levels-grid");
    if (!levelHeader) levelHeader = Array.from(grid.children);      // the static header cells
    const cells = [...levelHeader];
    for (const c of s.coins) {
      const hit = s.levels_hit[c.coin] || { Up: [], Down: [] };
      cells.push(el("div", "lg-coin", c.coin));
      for (const side of ["Up", "Down"]) {
        for (const lv of s.levels) {
          const on = hit[side].includes(lv.price);
          const cell = el("div", "lg-cell num", lv.label);
          cell.classList.toggle(side === "Up" ? "is-hit-up" : "is-hit-down", on);
          cells.push(cell);
        }
      }
    }
    grid.replaceChildren(...cells);
  }

  // ------------------------------------------------------------ coin cards

  function card(coin) {
    if (!cards.has(coin)) {
      const node = $("coin-template").content.firstElementChild.cloneNode(true);
      node.querySelector(".coin-name").textContent = coin;
      const badge = node.querySelector(".badge");
      badge.textContent = coin.slice(0, 1);
      badge.classList.add(`badge-${coin.toLowerCase()}`);
      $("coins").appendChild(node);
      cards.set(coin, node);
    }
    return cards.get(coin);
  }

  function renderCoin(c) {
    const node = card(c.coin);
    const q = (sel) => node.querySelector(sel);
    const stale = c.status === "stale";
    node.classList.toggle("is-stale", stale);
    node.classList.toggle("is-off", c.status !== "ok" && !stale);
    const staleText = c.book_age_ms === null ? "No book yet" : `Stale ${age(c.book_age_ms)}`;
    q(".coin-status").textContent = stale ? staleText : (COIN_STATUS[c.status] ?? c.status);
    q(".coin-age").textContent = stale ? "" : age(c.book_age_ms);
    const r = c.risk;                                     // computed server-side with Decimal (view/risk.py)
    const pill = q(".risk-pill");
    pill.textContent = r.level ? `Risk ${r.risk_pct}% · ${r.level}` : "Risk —";
    pill.className = `risk-pill num risk-${r.level ? r.level.toLowerCase() : "none"}`;
    q(".ptb").textContent = money(c.price_to_beat) ?? PTB_TEXT[c.ptb_state] ?? "–";
    q(".spot").textContent = money(c.spot) ?? "–";
    const lead = q(".lead");
    if (c.lead === null || c.lead_side === null) {
      lead.textContent = "–";
      lead.className = "lead num";
    } else {
      const up = c.lead_side === "Up";                       // spot >= price to beat: ties go to Up
      lead.textContent = grouped(up && !c.lead.startsWith("-") ? `+${c.lead}` : c.lead);
      lead.className = `lead num ${up ? "pos" : "neg"}`;
    }
    q(".up-ask").textContent = centsText(c.up.ask_c);
    q(".up-bid").textContent = centsText(c.up.bid_c);
    q(".down-ask").textContent = centsText(c.down.ask_c);
    q(".down-bid").textContent = centsText(c.down.bid_c);
    q(".side-up").classList.toggle("leader", c.leader === "Up");
    q(".side-down").classList.toggle("leader", c.leader === "Down");
    renderStrategy(node, c.strategy);
  }

  function renderStrategy(node, st) {
    const q = (sel) => node.querySelector(sel);
    const state = q(".strat-state");
    node.classList.toggle("is-go", !!st && st.state === "GO");
    node.classList.toggle("is-watch", !!st && st.state === "WATCH");
    node.classList.toggle("is-dont-add", !!st && st.dont_add);
    q(".strat-warn").classList.toggle("hidden", !(st && st.dont_add));
    if (!st) {
      state.textContent = "–";
      state.className = "strat-state num strat-none";
      q(".strat-z").textContent = "";
      q(".strat-reason").textContent = "";
      return;
    }
    state.textContent = st.side ? `${st.state} · ${st.side}` : st.state;
    state.className = `strat-state num ${STRAT_CLASS[st.state] ?? "strat-none"}`;
    q(".strat-z").textContent = st.z === null ? "–" : `z ${st.z}${st.trend ? ` ${TREND[st.trend]}` : ""}`;
    q(".strat-reason").textContent = st.reason;
  }

  // ------------------------------------------------------------ slot risk panel

  function renderSlot(s) {
    const sc = s.strategy_cfg;
    const chips = s.slot.go.map((g) =>
      el("span", `slot-chip num ${g.side === "Up" ? "slot-up" : "slot-down"}`, `${g.coin} ${g.side} · z ${g.z}`));
    if (!chips.length) chips.push(el("span", "slot-muted", "No coin is GO"));
    $("slot-go").replaceChildren(...chips);
    const warn = s.slot.same_direction.map((grp) =>
      `Same direction = one bet. Best: ${grp.best_coin} (z ${grp.best_z})`).join(" · ");
    $("slot-warn").textContent = warn || "–";
    $("slot-warn").classList.toggle("is-quiet", !warn);
    $("slot-stake").textContent = `Stake $${sc.stake_usd} flat · one bet per direction per slot`;
    $("slot-rules").textContent = `GO z ≥ ${sc.z_go} · ask ${sc.ask_min_c}–${sc.ask_max_c}¢ · hold z ≥ ${sc.z_hold}`;
  }

  // ------------------------------------------------------------ pills and states

  function stateCard(kind, title, text, line) {
    const node = $("state-template").content.firstElementChild.cloneNode(true);
    node.classList.add(`is-${kind}`);
    node.querySelector(".state-title").textContent = title;
    node.querySelector(".state-text").textContent = text;
    node.querySelector(".state-line").textContent = line || "";
    return node;
  }

  function disconnectedBanner() {
    const div = el("div", "banner banner-bad", "Lost connection to the view program");
    reconnectDetail = el("div", "banner-detail", "Reconnecting…");      // the 10 Hz clock updates its countdown
    div.append(reconnectDetail);
    return div;
  }

  function renderStates(s) {
    const list = [];
    if (!connected) list.push(disconnectedBanner());
    if (s) {
      const b = BOOK_STATE[s.feeds.book];
      if (b) list.push(stateCard(b[0], b[1], b[2], `books: ${s.feeds.book.replace("_", " ")}`));
      if (s.coins.length && s.coins.every((c) => c.status === "no_window")) {
        list.push(stateCard("info", "No window (maintenance?)", "No windows listed: weekly maintenance? (Thursday 6–8 AM ET)", "discovery keeps checking"));
      }
      const venues = Object.values(s.feeds.spot);
      if (venues.length && !venues.some(Boolean)) {
        list.push(stateCard("warn", "Spot feeds disconnected", "All spot feeds disconnected: reconnecting…", `spot: 0/${venues.length} venues`));
      }
      if (s.clock.show) {
        const off = s.clock.offset_ms / 1000;
        list.push(stateCard(s.clock.skew ? "bad" : "warn", "Clock offset",
          "This Mac's clock differs from the exchange's (measured approximately).",
          `clock ≈ ${off > 0 ? "+" : ""}${off.toFixed(0)} s vs exchange (±${s.clock.approx_ms / 1000} s)`));
      }
    }
    $("banners").replaceChildren(...list);
  }

  function renderPills(s) {
    const books = $("books-chip");
    books.textContent = `books: ${s.feeds.book.replace("_", " ")}`;
    books.className = `chip ${s.feeds.book === "connected" ? "chip-ok" : s.feeds.book === "disconnected" || s.feeds.book === "clock_unchecked" ? "chip-warn" : "chip-bad"}`;
    const v = Object.values(s.feeds.spot);
    const up = v.filter(Boolean).length;
    const spot = $("spot-chip");
    spot.textContent = `spot: ${up}/${v.length}`;
    spot.className = `chip ${up === v.length ? "chip-ok" : up > 0 ? "chip-warn" : "chip-bad"}`;
    const voice = $("voice-pill");
    voice.textContent = s.voice_on ? "Voice on" : "Voice off";
    voice.className = `chip ${s.voice_on ? "chip-ok" : ""}`;
    const note = $("clock-note");
    if (s.clock.show) {
      const off = s.clock.offset_ms / 1000;
      note.textContent = `clock ≈ ${off > 0 ? "+" : ""}${off.toFixed(0)} s vs exchange (±${s.clock.approx_ms / 1000} s)`;
      note.classList.remove("hidden");
    } else {
      note.classList.add("hidden");
    }
  }

  function render(s) {
    offsetMs = s.now_ms - Date.now();
    renderTimebar(s.phases);
    renderStates(s);
    renderPills(s);
    s.coins.forEach(renderCoin);
    renderSlot(s);
    renderLatest(s.latest_price_alert);
    renderRecent(s.alerts);
    renderLevels(s);
  }

  // ------------------------------------------------------- local WebSocket (receive only)

  function connect() {
    const ws = new WebSocket(`ws://${location.host}/ws`);
    ws.onopen = () => { connected = true; backoffMs = 500; renderStates(snap); };
    ws.onmessage = (event) => {
      let s;
      try { s = JSON.parse(event.data); } catch { return; }
      lastMsgAt = Date.now();
      snap = s;
      render(s);
    };
    ws.onclose = () => {
      connected = false;
      retryAt = Date.now() + backoffMs;
      renderStates(snap);
      setTimeout(connect, backoffMs);
      backoffMs = Math.min(backoffMs * 2, 5000);
    };
    ws.onerror = () => ws.close();
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("recent-toggle").addEventListener("click", onRecentToggle);
    renderClock();
    setInterval(renderClock, 100);
    connect();
  });
})();
