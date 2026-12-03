# CLAUDE.md — Polymarket Trading View

## What this project is
A personal **manual-trading screen** for Polymarket US's 5-minute crypto Up/Down markets (BTC, ETH, SOL, XRP), running on the user's Mac. A small Python program holds the API key, reads live market data, and serves a page to the user's browser at `http://127.0.0.1:<port>`. It also plays macOS alerts (sound, voice, notification).

It is **separate from the bot** (`~/Documents/Polymarket 5min Crypto Bot`, repo `tudor-petre/Polymarket-5min-Crypto-Bot`). Never read, edit or run anything in the bot's folder. The bot's recorder runs 24/7 on a VPS with a *different* API key; nothing here may affect it.

Phases:
1. **v1, read-only:** live prices for all four coins, countdown, price-level and clock alerts. **No order code of any kind.**
2. **v2, order entry by click:** only after v1 has been used and is stable. Will get its own rules section (size caps, per-window caps, confirmation, CSRF protection) *before* any code is written.

Current phase: **1 (read-only)**. Update this line when the phase changes.

## Market rules (READ FIRST)
Read `market-rules.md` before touching prices, windows or the countdown. Key points: windows are exact 5-minute UTC slots; settlement is the 60-second average of the CF Benchmarks RTI (not spot); ties go to Up; the last 60 s of each window is the averaging minute.

## Hard rules (never break these)
1. **Read-only in phase 1.** No order, cancel, position or account endpoints; no private WebSocket (`/v1/ws/private`); never import or call SDK order methods. A test must scan the `view/` package and fail if any order-related endpoint or SDK method name appears.
2. **Secrets live only in `~/.config/pm5m-view/credentials.env`** (file `600`, folder `700`), outside the repo. Claude Code must **never read, cat, grep, source, edit or list the contents of** that file, nor anything in `~/.config/pm5m/` (the bot's key), nor any `.env`.
   - The loader (`view/credentials.py`) reads only `POLYMARKET_US_KEY_ID` and `POLYMARKET_US_SECRET_KEY`, ignores every other line, and refuses a file readable by group or others, or a path inside the repo.
   - Values are wrapped in a `Secret` type and revealed only to sign the markets-WebSocket handshake. Never print, log, commit, or send them to the browser. Logs, errors and tracebacks are scrubbed of the key, secret and signatures.
3. **Local only.** The server binds to `127.0.0.1`, never `0.0.0.0`. Reject HTTP and WebSocket requests whose `Host` is not `127.0.0.1:<port>` or `localhost:<port>`, and WebSocket upgrades whose `Origin` is not the same (blocks DNS-rebinding and other websites talking to it).
4. **Respect the exchange's limits** (lessons from the bot):
   - All keyless REST goes through one limiter: at most 1 request per 3 s.
   - Never repeat an identical list URL within 60 s (the exchange caches `GET /v1/markets` per exact URL for about 36 s), and never vary parameters to get around the cache.
   - Never change the SDK's User-Agent to avoid Cloudflare's rate limit.
5. **Exact numbers.** Prices are `Decimal` (or integer ticks), never float, in all logic. Floats only for display.
6. **UTC internally**, epoch milliseconds. Local time only for display.
7. **Don't touch the bot.** Never run commands in `~/Documents/Polymarket 5min Crypto Bot`.

## Exchange facts (Polymarket US; verified 2026-11-20/22 in the bot project)
- SDK `polymarket-us==2.4.1`. Public REST `https://gateway.polymarket.us` needs no key (markets, `/book`, `/bbo`, `/settlement`, `/v1/asset-prices/history`).
- The markets WebSocket `wss://api.polymarket.us/v1/ws/markets` **requires API keys**. The SDK's WebSocket has no auto-reconnect.
- Cloudflare limits REST traffic carrying the SDK's User-Agent to roughly 5 requests per 10–15 s (error 1015). So books come from the authenticated markets WebSocket (market data only), and REST stays on a separate keyless client with the limiter above.
- One book per market (the Up instrument). Down is derived: `down_bid = 1 − up_ask`, `down_ask = 1 − up_bid`.
- Identify windows by typed fields (`assetPriceTerms.marketType`, `horizon`, `asset.symbol`, `windowStart`/`windowEnd`), not by parsing slugs. Windows are listed about 12 h ahead and open exactly at `windowStart`.
- The price to beat (`assetPriceTerms.priceToBeat`) is published a few seconds **after** window open, not at second 0.
- Weekly maintenance (Thursday 6:00–8:00 AM ET): no windows are listed. The page must show this gap clearly, not break.

## Reference code
`reference/` (gitignored) holds a snapshot of the bot's `bot/`, `tests/` and `requirements.txt`, copied 2026-12-02. It is **read-only source material**:
- Copy only the modules needed into `view/` and adapt them. Start each copied file with a comment: `# Adapted from Polymarket-5min-Crypto-Bot bot/<file>.py (copied 2026-12-02)`.
- Never import from `reference/`. Never edit it. It is deleted once v1 is merged.
- Copy the matching tests too and keep them passing.

## Layout (target for v1)
```
view/
  __main__.py      # python -m view [--port N] [--no-voice] [--test-alerts]
  config.py        # loads and validates config.yaml
  credentials.py   # adapted from bot; reads the two key variables
  exchange.py      # ONLY SDK importer; keyless REST reader + market-data WebSocket connector
  markets.py       # adapted: find current/next window per coin, price to beat
  bookfeed.py      # adapted: books from the markets WebSocket, reconnect, stale detection
  feeds.py         # adapted: public spot WebSockets (RTI constituents), median composite
  numbers.py, timeutil.py   # adapted helpers
  alerts.py        # PURE functions: price-level crossings, clock alerts (no I/O)
  strategy.py      # PURE: strategy indicator (z, GO/WATCH/NO/NO DATA, hysteresis, trend, don't add)
  notify.py        # macOS output: afplay, say (single queue), osascript notification
  state.py         # in-memory snapshot of all four coins for the page
  server.py        # local HTTP + WebSocket to the browser (127.0.0.1 only)
  app.py           # orchestrator: discovery, price to beat, clock check, tick (alerts + snapshot)
  logs.py          # console logging with secret scrubbing (installed first at startup)
  static/index.html, app.js, style.css  # the page (same-origin files, no inline script/style, no external resources)
tests/
config.yaml
market-rules.md
requirements.txt   # pinned
```

## Alerts (v1 spec)
**Price levels** (`config.yaml`, default 0.88, 0.91, 0.96), all four coins, both sides:
- Price = best **ask** of each side.
- Fire when the ask crosses **upward**: previous valid ask below the level, current at or above it.
- At most once per (window, coin, side, level); reset at each new window.
- Startup or reconnect mid-window: levels already reached count as fired, silently.
- Ignore stale or empty books. A gap is not "below"; compare the next valid ask with the last valid one.
- **Detection is as fast as possible:** checked on **every book update** as it arrives (the book feed's `on_book`), and also on each 4 Hz tick. Both share one state, so the once-per-window rule still holds. A book for a window that is not open yet is ignored.

**Price alerts must be heard first and fast:**
- **Order:** the spoken phrase FIRST, then the level's sound effect. The phrase starts with the coin: "sol up 88", "B T C down 91".
- **Pronunciation and speaking rate** are set in `config.yaml` (`alerts.voice`): rate 260 words/min by default; BTC and XRP spelled out, ETH as "eth", SOL as "sol".
- **Pre-rendered:** at startup, every coin × side × level phrase, every clock message and every GO phrase (37 files by default: 24 + 5 + 8; 45 with `strategy.alert_fading`) is rendered with `say -r <rate> -o` into one private temp folder (`$TMPDIR`, never ~/Documents or ~/Downloads). An alert just plays its file with `afplay`. Any phrase that isn't rendered (still rendering, failed, file gone) is spoken live with `say -r <rate>`. The folder is deleted on shutdown.
- **Priority:** GO > level (price) > clock. A GO goes ahead of every waiting level and clock message; a level alert ahead of every waiting clock message. Nothing ever cuts off speech already playing. First-in-first-out within each kind.
- **Drop rule:** when more than 3 are waiting, drop the oldest *level* message first, then (only if none waits) the oldest GO; never a clock one.

**GO alerts** (strategy indicator, `view/alerts.py` `update_go`, checked on each tick):
- Fire when a coin's strategy state changes to GO, at most once per (window, coin, side); a GO that drops and returns in the same window is silent.
- Silent baseline like the levels: the first non-NO-DATA assessment after start or after a markets-WebSocket reconnect counts a GO as fired, silently. NO DATA is a gap. A new window resets the fired set but is not a baseline.
- Spoken "[coin] go [up/down]" ("B T C go up"), then `strategy.go_sound`; with voice off the sound plays at once.
- `strategy.go_sound` is a built-in name or a **local file in `sounds/`** (now `sounds/reload-gun-sound_CpHCnmK.mp3`). Audio files in `sounds/` are gitignored and must **never be committed** (the repo is public, the licence is unknown): copy the file in by hand on a new machine. At startup the file must exist, be non-empty, not be a symlink and resolve inside `sounds/` (itself not a symlink); otherwise a warning and the fallback Submarine.
- Gap: GO phrases are pre-rendered as WAV (stdlib `wave`, never `aifc`) and their speech end is measured; the GO sound starts `strategy.go_sound_gap_ms` (490) after the speech ends, timed from the phrase's own start. Measured 2026-12-02: phrase trailing silence 149 ms, afplay overhead ~1050 ms, mp3 lead-in 220 ms, so the old gap was ~1.4 s and the new one ~0.7 s. Level and clock timing is unchanged (sound after the phrase ends). Console "GO BTC Up (z 3.1, ask 0.91)"; notification "BTC Up GO" / "z 3.1 · ask 0.91".
- Optional fading (`strategy.alert_fading`, off by default): the side that was GO on the previous evaluation now has z < z_hold (a leader flip counts); spoken "[coin] fading [up/down]", no sound, level priority, Recent list only.
- The console line and the notification are immediate and keep the full text with the actual ask: "SOL Up 88 (ask 0.89)".

**Clock** (seconds into the window, configurable): 0 "New window", 120 "Risk window", 160 "Safe window", 210 "Thirty seconds", 240 "Stop. Averaging minute." These match the window phases in `config.yaml` (`phases`): Wait 0–120, Risk 120–160, Safe 160–210, Last call 210–240, Locked 240–300 (the averaging minute). Detect crossings each tick, including the wrap from ~299 s to 0, with no double fires. The clock sound plays at once; the message goes through the voice queue.

**Output:** `afplay` with built-in `/System/Library/Sounds/` sounds (one per level, one for the clock) and for the pre-rendered phrases; `say` for rendering and the live fallback, all speech through ONE queue/worker; `osascript` notifications with the text passed as `argv`. Use `subprocess` with argument lists (never `shell=True`), never block the event loop. Each output can be turned off in config (`--no-voice`: no speech, and the level sound plays at once). Every alert also gets a timestamped console line. `--test-alerts` pre-renders, plays one price alert per level (rotating coin and side), then each clock alert, then every GO phrase (each coin Up then Down, with the GO sound; fading too when enabled), and exits.

## The page (v1 spec; layout and colours in `docs/ui-redesign.md`)
- **Alerts are the largest element.** Latest-alert card: the latest ANNOUNCED level or GO alert (never a clock or fading alert, never a silent baseline), e.g. "SOL Up 91 · ask 0.91", "Crossed 91 upward. Next level for this side: 96.", or "BTC Up GO" with "z 3.1 · ask 91¢". Green/red by side for this window; neutral with "last window" once its window has closed. Below it: the last ~10 alerts (level, GO, fading and clock mixed, newest first; GO dots use the side colour, fading amber) and the "Levels hit this window" grid, read from the alert rules' own state (silent baselines included; resets each window).
- Clock card: big countdown, phase name and "Next: … in m:ss", window times in local time, and a timebar (Wait / Risk / Safe / Last / Locked) whose boundaries come from `config.yaml`, with a moving now-marker.
- One card per coin: Up and Down tiles (ask and bid in cents, leader filled), price to beat, spot composite and its signed lead (ties count as Up). The spot composite is labelled a **proxy**, not the CF Benchmarks RTI.
- **Risk pill** per coin ("Risk 8% · Low"), computed server-side in `view/risk.py` (pure, Decimal only; settings under `risk_indicator` in `config.yaml`): once per second, the Up mid m = (up bid + up ask) / 2 from a FRESH book (stale/empty skipped), current window only (reset each window); each sample is read from the side that leads NOW (q = m if Up leads, else 1 − m); over the last 30 s, p_eff = mean(q) − population stdev(q), risk = 1 − p_eff clamped to [0, 1]; Low if p_eff ≥ 0.90, Medium if ≥ 0.75, else High; fewer than 10 samples → "Risk —". It is a display aid, not a trading limit (the config section is deliberately not called `risk`).
- **Strategy row** per coin card (state pill, z and trend, reason, "Don't add") with whole-card GO / WATCH / don't-add borders, and the **slot risk panel** above the coins; see `docs/ui-redesign.md` "Strategy row and slot panel". Thresholds and the stake come from `strategy_cfg`, never from JS.
- Per-coin data age; grey out and say "Stale" past the stale threshold. Status cards for disconnected, key rejected, clock offset ≥ 5 s and "no window (maintenance?)"; a reconnect countdown when the page loses its connection.
- System fonts only (no font files, no external requests); no inline styles or scripts; all price arithmetic (cents, lead side, next level) is done server-side with Decimal.
- Updates pushed over a local WebSocket right after each 4 Hz tick (no separate timer), at most `server.push_hz` (5) per second; a too-soon push is deferred, never dropped.

## Strategy indicator (display and alerts only; settings under `strategy:` in `config.yaml`)
`view/strategy.py`: pure, **Decimal only** (sigma, sd and z included; no float exception to rule 5).
- lead_bps = 10000·(S − P0)/P0 for Up (negative for Down); leading side has lead ≥ 0 (ties Up). S = spot composite (proxy).
- sigma = SAMPLE stdev (n−1) of 1 s SIMPLE returns in bps over `sigma_lookback_s` (300); only pairs exactly 1 s apart (gaps skipped). Fewer than `min_sigma_history_s` (120) returns → NO DATA. The spot buffer is NOT reset per window.
- tau = seconds left. tau > 60: sd = sigma·√(tau−40); tau ≤ 60: sd = sigma·√(tau³/10800). z = |lead|/sd; sd = 0 → NO DATA.
- Deliberately uses the CURRENT spot inside the averaging minute (not market-rules.md 4.4 Case B's blended mean); a blended `z_blend` may be logged for comparison only, never used for states or alerts.
- States, first match wins: NO DATA (no P0, spot stale, < 120 returns, book stale by its own timestamp) → NO "no ask" (book fresh but nobody offers the leading side; z still computed) → GO held (latched, z ≥ z_hold, ask in band, tau ≥ 20) → NO (tau < 20) → NO (ask in avoid band [0.80, 0.85)) → NO DATA (sd 0) → NO (z < 2.0) → GO (z ≥ 2.5, ask in [0.85, 0.98]) → WATCH (z ≥ 2.5, ask out of band) → WATCH (2.0 ≤ z < 2.5). NO DATA and a leader flip drop the latch.
- Trend: z now vs `trend_lookback_s` ago, from the current leader's side. don't_add: this side was GO earlier this window and z is now below its first-GO z. All but the spot buffer resets each window.
- `stake_usd` is display text only; nothing sizes, places or tracks a trade. The page cannot see positions, so the slot panel only warns.
- **CSV log** (`view/strategylog.py`, gitignored `logs/strategy/`, UTC date per file, header once): `YYYY-MM-DD.csv`, one row per coin per second for coins with a current window: ts_ms, window_start, coin, seconds_left, p0, spot, sigma_bps, lead_bps, z, z_blend, state, leader_side, up_ask, down_ask, up_bid, down_bid (prices exact Decimal text; statistics at 6 decimals). `YYYY-MM-DD-outcomes.csv`: window_start, coin, p0, settlement_price, outcome, source=next_p0, where settlement_price is the price to beat of the window starting EXACTLY at window N's end (never just "the next window seen"); outcome Up if settlement ≥ p0 (Decimal, ties Up). No next p0 within two windows (app stopped, maintenance gap): no row. The tick only appends to a buffer; the buffers are swapped on the event loop and the batch is written in a worker thread every second; a failed write logs once and is dropped; a final synchronous flush runs on stop and on Ctrl-C.
- **GO transitions** (`YYYY-MM-DD-go.csv`): ts_ms, window_start, coin, side, seconds_left, z, z_blend, ask, bid, alerted, one row at the tick a coin becomes GO on a side it was not GO on at the previous tick (same window): first GO, re-entry after a drop, a side flip, a new window, or already GO at startup. A held GO adds nothing. `alerted` is update_go's own decision on that tick (the same one that puts GO on the Latest alert card; independent of `--no-voice`), never recomputed.
- **z_blend** (log only, never for states, the panel or alerts): equals z for seconds_left > 60; inside the last minute s = 60 − seconds_left, m = mean of the 1 s composite samples from (window_end − 60 s) to now (those present; none → blank), E = (s·m + seconds_left·spot)/60, lead_blend = 10000·(E − p0)/p0 signed toward z's leader side (may be negative), z_blend = lead_blend / the same sd as z.
- **Known issue (live test 2026-12-02, one quiet 5-minute stretch):** the spot composite has many exactly-zero 1 s returns (SOL ~76%, BTC/ETH/XRP 30–45%), while sigma stayed in 0.5–0.7 bps (the thresholds were calibrated on Binance 1 s data, typical sigma 0.5–1.0). Check the calibration against the step 5 CSV logs before changing the formula, the thresholds or the feeds.

## How to work in this repo
- Plan mode for anything non-trivial. One chunk per branch; one reviewed commit per step.
- After each step: run `.venv/bin/python -m pytest -q`, show the changed files, summarise each, and **wait for the user's OK before committing**.
- **Never `git push`**; the user pushes. Merge into `main` with `--no-ff` only after a passing live test.
- Tests for: crossing logic, clock wrap, Down derivation, credentials loader refusals, the read-only scan, Host/Origin checks, and notifier argument lists (subprocess mocked). No network in tests.
- Pin dependency versions; use a `.venv` virtual environment.
- Teach as you go: the user is learning Python, git and trading infrastructure. Explain non-obvious choices briefly.
