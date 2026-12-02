// Polymarket 5-min view: the page. Read-only: it only RECEIVES snapshots over the local
// WebSocket and never sends anything. All text is set with textContent (never innerHTML),
// so nothing from the exchange can become markup. Prices arrive as exact decimal strings
// and are shown as received; numbers are parsed only for display decisions (sign, bar).
"use strict";

(() => {
  const WINDOW_MS = 300000;
  const PAGE_STALE_MS = 3000;            // no snapshot for this long: everything is shown as frozen
  const DEFAULT_PHASES = { entry_s: 90, last_call_s: 210, averaging_s: 240, window_s: 300 };
  const COIN_STATUS = {
    ok: "",
    stale: "stale",
    disconnected: "disconnected",
    no_window: "no window (maintenance?)",
    key_rejected: "key rejected",
    clock_skew: "clock off",
    clock_unchecked: "checking clock",
  };
  const BOOK_BANNER = {
    disconnected: ["bad", "Order books disconnected: reconnecting…"],
    key_rejected: ["bad", "API key rejected: order books are off. Fix ~/.config/pm5m-view/credentials.env, then restart. Spot prices keep running."],
    clock_skew: ["bad", "This Mac's clock is too far off the exchange's: order books stay off until it is fixed (System Settings › General › Date & Time)."],
    clock_unchecked: ["info", "Checking the clock before opening the order books…"],
  };
  const PTB_TEXT = { waiting: "waiting…", given_up: "not published", none: "–" };

  const $ = (id) => document.getElementById(id);
  let snap = null;
  let offsetMs = 0;                      // server clock minus this browser's clock
  let lastMsgAt = 0;
  let connected = false;
  let backoffMs = 500;
  const cards = new Map();

  const pad = (n) => String(n).padStart(2, "0");
  const hms = (ms) => { const d = new Date(ms); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
  const dash = (v) => (v === null || v === undefined ? "–" : String(v));
  const age = (ms) => (ms === null || ms === undefined ? "–" : `${(ms / 1000).toFixed(1)} s`);
  const serverNow = () => Date.now() + offsetMs;

  function phaseOf(sec, p) {
    if (sec >= p.averaging_s) return ["avg", "averaging minute"];
    if (sec >= p.last_call_s) return ["lastcall", "last call"];
    if (sec >= p.entry_s) return ["entry", "entry open"];
    return ["wait", "wait"];
  }

  // ------------------------------------------------------------ countdown (10 Hz)

  function renderClock() {
    const now = serverNow();
    const open = now - (now % WINDOW_MS);
    const close = open + WINDOW_MS;
    const left = Math.max(0, Math.ceil((close - now) / 1000));
    $("countdown").textContent = `${Math.floor(left / 60)}:${pad(left % 60)}`;
    const p = (snap && snap.phases) || DEFAULT_PHASES;
    const sec = (now - open) / 1000;
    const [cls, label] = phaseOf(sec, p);
    $("top").className = `phase-${cls}`;
    $("phase").textContent = label;
    $("window-times").textContent = `window ${hms(open)} → ${hms(close)} (local time)`;
    $("phase-marker").style.left = `${((sec / p.window_s) * 100).toFixed(2)}%`;
    const frozen = !connected || Date.now() - lastMsgAt > PAGE_STALE_MS;
    document.body.classList.toggle("page-stale", frozen);
    $("conn").textContent = connected ? (frozen ? "page: no updates" : "page: live") : "page: reconnecting";
    $("conn").className = `chip ${connected && !frozen ? "chip-ok" : "chip-bad"}`;
  }

  // ------------------------------------------------------------------- snapshot

  function card(coin) {
    if (!cards.has(coin)) {
      const node = $("coin-template").content.firstElementChild.cloneNode(true);
      node.querySelector(".coin-name").textContent = coin;
      $("coins").appendChild(node);
      cards.set(coin, node);
    }
    return cards.get(coin);
  }

  function renderCoin(c) {
    const el = card(c.coin);
    const q = (sel) => el.querySelector(sel);
    el.classList.toggle("is-stale", c.status === "stale");
    el.classList.toggle("is-off", c.status !== "ok" && c.status !== "stale");
    q(".coin-status").textContent = COIN_STATUS[c.status] ?? c.status;
    q(".up-ask").textContent = dash(c.up.ask);
    q(".up-bid").textContent = dash(c.up.bid);
    q(".down-ask").textContent = dash(c.down.ask);
    q(".down-bid").textContent = dash(c.down.bid);
    q(".side-up").classList.toggle("leader", c.leader === "Up");
    q(".side-down").classList.toggle("leader", c.leader === "Down");
    q(".ptb").textContent = c.price_to_beat ?? PTB_TEXT[c.ptb_state] ?? "–";
    q(".spot").textContent = c.spot === null ? "–" : c.spot;
    const lead = q(".lead");
    if (c.lead === null) {
      lead.textContent = "–";
      lead.className = "lead";
    } else {
      const negative = c.lead.startsWith("-");
      const zero = Number(c.lead) === 0;
      lead.textContent = negative || zero ? c.lead : `+${c.lead}`;
      lead.className = `lead ${zero ? "" : negative ? "neg" : "pos"}`;
    }
    q(".ages").textContent = `book ${age(c.book_age_ms)} · spot ${age(c.spot_age_ms)} (${c.spot_venues} venue${c.spot_venues === 1 ? "" : "s"})`;
  }

  function banner(kind, text) {
    const div = document.createElement("div");
    div.className = `banner banner-${kind}`;
    div.textContent = text;
    return div;
  }

  function renderBanners(s) {
    const list = [];
    if (!connected) list.push(banner("bad", "Lost connection to the view program: reconnecting… (values below are frozen)"));
    const b = BOOK_BANNER[s.feeds.book];
    if (b) list.push(banner(b[0], b[1]));
    if (s.coins.length && s.coins.every((c) => c.status === "no_window")) {
      list.push(banner("info", "No windows listed: weekly maintenance? (Thursday 6–8 AM ET)"));
    }
    const venues = Object.values(s.feeds.spot);
    if (venues.length && !venues.some(Boolean)) list.push(banner("warn", "All spot feeds disconnected: reconnecting…"));
    $("banners").replaceChildren(...list);
  }

  function renderChips(s) {
    const books = $("books-chip");
    books.textContent = `books: ${s.feeds.book.replace("_", " ")}`;
    books.className = `chip ${s.feeds.book === "connected" ? "chip-ok" : s.feeds.book === "disconnected" || s.feeds.book === "clock_unchecked" ? "chip-warn" : "chip-bad"}`;
    const v = Object.values(s.feeds.spot);
    const up = v.filter(Boolean).length;
    const spot = $("spot-chip");
    spot.textContent = `spot: ${up}/${v.length} venues`;
    spot.className = `chip ${up === v.length ? "chip-ok" : up > 0 ? "chip-warn" : "chip-bad"}`;
    const note = $("clock-note");
    if (s.clock.show) {
      const sec = s.clock.offset_ms / 1000;
      note.textContent = `clock ≈ ${sec > 0 ? "+" : ""}${sec.toFixed(0)} s vs exchange (±${s.clock.approx_ms / 1000} s)`;
      note.classList.remove("hidden");
    } else {
      note.classList.add("hidden");
    }
  }

  function renderAlerts(s) {
    const items = s.alerts.map((a) => {
      const li = document.createElement("li");
      const t = document.createElement("span");
      t.className = "t";
      t.textContent = hms(a.t_ms);
      const text = document.createElement("span");
      text.className = `k-${a.kind}`;
      text.textContent = a.text;
      li.append(t, text);
      return li;
    });
    if (!items.length) {
      const li = document.createElement("li");
      li.className = "muted";
      li.textContent = "none yet";
      items.push(li);
    }
    $("alerts").replaceChildren(...items);
  }

  function renderPhaseBar(p) {
    const segs = document.querySelectorAll(".phase-bar .seg");
    const widths = [p.entry_s, p.last_call_s - p.entry_s, p.averaging_s - p.last_call_s, p.window_s - p.averaging_s];
    segs.forEach((seg, i) => { seg.style.flexGrow = String(widths[i]); });
  }

  function render(s) {
    offsetMs = s.now_ms - Date.now();
    renderPhaseBar(s.phases);
    renderBanners(s);
    renderChips(s);
    s.coins.forEach(renderCoin);
    renderAlerts(s);
  }

  // ------------------------------------------------------- local WebSocket (receive only)

  function connect() {
    const ws = new WebSocket(`ws://${location.host}/ws`);
    ws.onopen = () => { connected = true; backoffMs = 500; };
    ws.onmessage = (event) => {
      let s;
      try { s = JSON.parse(event.data); } catch { return; }
      lastMsgAt = Date.now();
      snap = s;
      render(s);
    };
    ws.onclose = () => {
      connected = false;
      if (snap) renderBanners(snap);
      setTimeout(connect, backoffMs);
      backoffMs = Math.min(backoffMs * 2, 5000);
    };
    ws.onerror = () => ws.close();
  }

  document.addEventListener("DOMContentLoaded", () => {
    renderClock();
    setInterval(renderClock, 100);
    connect();
  });
})();
