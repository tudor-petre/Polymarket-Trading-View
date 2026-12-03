# UI redesign spec — Polymarket Trading View

_Written 2026-12-02 from the "Trading View — modern UI" design canvas. Applies to v1 (read-only). Nothing here adds order code._

## Scope
Restyle the page and reorganise it so **alerts are the largest element**. Allowed changes: `view/static/*` (HTML, CSS, JS, new font files), `view/server.py` (one new static route + CSP `font-src`), `view/state.py` (expose data the new panels need), and tests. Hard rules in `CLAUDE.md` still apply: read-only scan must stay green, no inline styles or scripts (CSP has no `unsafe-inline`), no external requests, Decimal in logic.

## CSP-safe styling (important)
- No `style="..."` attributes in HTML and no `setAttribute('style', …)`. All static styling goes in `style.css` as classes.
- Live values (phase marker position, phase colours, stale state, leader side) are applied from `app.js` with **CSSOM**: `el.style.left = '44.3%'`, `el.classList.toggle('is-stale', …)`. CSSOM assignments are allowed under a strict `style-src`.
- Prefer class toggles (`.is-up-lead`, `.is-down-lead`, `.is-stale`, `.phase-risk` …) over setting colours from JS.

## Font
- **Geist** (text) and **Geist Mono** (all numbers: prices, countdown, times). SIL Open Font License; download the variable `woff2` files from fonts.google.com (Geist, Geist Mono) or github.com/vercel/geist-font, put them in `view/static/fonts/` with `OFL.txt`.
- Serve them from the local server: route `/fonts/<name>.woff2` for an explicit allow-list of file names only (no path joining from user input), `Content-Type: font/woff2`, same Host checks as other routes. Add `font-src 'self'` to the CSP.
- `@font-face` in `style.css`; fallback stack `Geist, -apple-system, system-ui, sans-serif` and `"Geist Mono", ui-monospace, "SF Mono", Menlo, monospace`.
- Numbers: `font-variant-numeric: tabular-nums; letter-spacing: -0.02em`.
- If the user prefers no server change: skip fonts, use `-apple-system` (SF Pro) — everything else stays the same.

## Colour tokens (put in `:root`)
| Token | Value | Use |
|---|---|---|
| `--bg` | `#0A0C11` | page |
| `--surface` | `#12161F` | cards |
| `--surface-2` | `#181D28` | inactive tiles/cells |
| `--border` | `#222838` | card border |
| `--border-2` | `#262C3B` | tile border |
| `--divider` | `#1C2130` | list rows |
| `--text` | `#E6E8EE` | body |
| `--text-strong` | `#F4F6FA` | big numbers |
| `--muted` | `#9097A6` | labels |
| `--muted-2` | `#7D8496` | footnotes |
| `--up` | `#1F7A50` | Up fill (white text) |
| `--up-text` | `#7FD9A8` | Up text on dark |
| `--up-bright` | `#5FD49A` | positive lead, Safe phase label |
| `--risk` | `#E07B39` | timebar Risk (dark text `#1F0E00`, `--risk-ink`); Risk phase label `#F09A5C` |
| `--down` | `#C2413E` | Down fill (white text) |
| `--down-text` | `#FF9B95` | Down text on dark |
| `--down-bright` | `#FF8A8F` | negative lead |
| `--wait` | `#333B4C` | timebar wait |
| `--last` | `#E0A93A` | timebar last call (dark text `#1F1600`) |
| `--alert-up-bg` / `--alert-up-border` | `#0F2A1D` / `#1F7A50` | latest alert card, Up |
| `--alert-down-bg` / `--alert-down-border` | `#2B1518` / `#5A2328` | latest alert card, Down |
| `--clock-dot` | `#6B7385` | clock alerts |
| coin badges | BTC `#F7931A`, ETH `#7B8CF2`, SOL `#A97CF8`, XRP `#4C9BFF` | badge background, dark letter |

Radii: cards 20px, tiles 12px, pills 999px. Card padding 16–24px. Gaps 16px between sections.

## Layout (top to bottom, max-width 1440px, page padding 20px 24px)
1. **Header** (row, wraps): icon tile + "5m Trading View" (16px/600) + "Polymarket US · read-only" (muted). Right: pills (32px tall) — connection dot + "Live" / "Disconnected", voice on/off, local clock.
2. **Clock card** (surface):
   - Left: time left, Geist Mono 72px/600. Next to it: phase name (13px, uppercase, 0.08em tracking, phase colour) and "Next: {phase} in {m:ss}" (20px/600).
   - Right: "Window 3:10–3:15 PM · next opens 3:15" (muted, local time).
   - **Timebar** below: 64px tall, 16px radius, 2px border `#3A4254`, `overflow:hidden`. Four absolutely-positioned segments with labels bottom-left (16px, padding 0 0 10px 14px):
     Wait 0–120 s (0–40%) `--wait` · Risk 120–160 s (40–53.3%) `--risk`, text `#1F0E00` · Safe 160–210 s (53.3–70%) `--up`, white text · Last 210–240 s (70–80%) `--last`, text `#1F1600` · Locked 240–300 s (80–100%) `--down`. (Changed 2026-12-02: the old Entry 90–210 phase was split into Risk + Safe, and the dotted 2:30 line removed.)
     Now-marker: 6px white bar, full height, `box-shadow: 0 0 0 2px var(--bg)`, `left` set from JS = secondsIn/300.
   - Tick labels under the bar: 0:00, 1:00 … 5:00 (Geist Mono 14px, muted); first left-aligned, last right-aligned, others centred.
   - Phase boundaries come from `config.yaml` `phases` (risk_s 120, safe_s 160, last_call_s 210, averaging_s 240), not hard-coded in JS. Phase names: Wait, Risk window (`#F09A5C`), Safe window (`#5FD49A`), Last call, Locked; "Next: …" follows them.
3. **Main row** (flex, wraps): **alerts column** `flex: 1 1 520px` on the left, **coin grid** `flex: 1 1 640px` on the right. Below ~1200px wide the coins wrap under the alerts.

### Alerts column (the biggest thing on screen)
a. **Latest alert card** (24px padding): header row "LATEST ALERT" (13px uppercase) + "9 s ago · 3:12:04 PM". Main line: "SOL Up 91" at **64px/700, -0.04em**, white, plus "ask 0.91" (Geist Mono 22px). Sub-line: "Crossed 91 upward. Next level for this side: 96." (or "Highest level reached" at 96). Up alerts use the green card tokens, Down alerts the red ones. Clock alerts do **not** replace the latest price alert. Empty state: "No price alerts yet this session" in muted text, neutral surface.
b. **Recent** list (surface card): heading 22px/600. Rows: 12px coloured dot (Up `#3FB97A`, Down `#E5534B`, clock `--clock-dot`), text 22px/600, ask Geist Mono 18px, time Geist Mono 16px right-aligned in a 76px column. Row padding 15px 0, 1px divider. Last ~10 alerts, newest first, price and clock alerts mixed.
c. **Levels hit this window** (compact card, 16px radius, 14px padding): heading 14px. Grid `44px + 6 columns`, header row "Up" (3 cols) / "Down" (3 cols). One row per coin; cells 26px tall, 12px Geist Mono, labels 88/91/96. Fired: Up cell `--up`, Down cell `--down`, white text. Not fired: `--surface-2`, border `--border-2`, text `#8A91A1`. Resets at each new window (follows the same "fired" state as `alerts.py`, including silent baseline fires on start/reconnect).

### Coin cards (2×2, `grid-template-columns: repeat(auto-fit, minmax(300px, 1fr))`)
- Header: 30px badge (coin colour, dark letter) + coin name 17px/600. Right: the **risk pill** ("Risk 8% · Low", 11px, left of the data age; Low `#1F7A50` bg / white text, Medium `#E0A93A` / `#1F1600`, High `#C2413E` / white, no level `#2A2F3B` "Risk —"), then data age (Geist Mono 12px muted), or a "Stale 6.2 s" pill when past the stale threshold; whole card `opacity: .45` when stale. The risk value comes from the snapshot (`coins[].risk = {level, risk_pct, samples}`, computed in `view/risk.py` with Decimal); the page only displays it.
- Two-column row: "To beat" + price to beat; "Spot proxy · lead" + signed lead (green if spot ≥ price to beat, else red — ties go to Up).
- Optional sparkline (see step 4).
- Up / Down tiles side by side: label + "bid NN" on top (13px), ask 28px Geist Mono. **Leader** tile filled (`--up` / `--down`, white text); other tile `--surface-2` with coloured text. Leader = higher ask.
- Prices shown as cents (`52¢`) from the Decimal ask; display only.

4. **Footer** (12px, `--muted-2`): "Spot is a median of exchange feeds — a proxy, not the CF Benchmarks RTI." and "Settlement: 60 s RTI average · ties go to Up".

## Compact layout: fits a 1230×700 viewport with no page scroll (2026-12-02, after the first live run)
This section **overrides** the sizes above where they differ.
- **Full-height page:** `html, body { height: 100%; overflow: hidden }`; `.page { height: 100vh; overflow: hidden }`, a column flex with padding 12px 16px and gap 12px. The clock card takes its natural height; the main row is `flex: 1 1 auto; min-height: 0` and fills the rest. Flex/grid children have `min-height: 0` so they can shrink. Nothing below the main row.
- **Header merged into the clock card's top row:** title (15px) on the left, then the countdown and the phase block, then the pills (28px tall, Live / books / spot / voice / local clock) on the right. The "Window …" line sits under the "Next:" line. The two footer lines become one 11px line under the pills, hidden below 760 px viewport height.
- **Clock card ~150 px:** padding 14px 20px; countdown `clamp(32px, 6.9vh, 48px)`; "Next:" 17px; window line 12px; timebar 40px tall, radius 12px, segment labels 14px with `z-index: 2` above the now-marker (`z-index: 1`, 4px wide) and a subtle dark `text-shadow`; tick labels 12px.
- **Latest alert ~125–140 px:** padding 18px; main line `clamp(28px, 6.3vh, 44px)`; ask 18px.
- **Recent:** the newest 3 rows by default; a real `<button type="button">` "Show all (N)" / "Show less" in the panel header (click handler attached in `app.js`; local UI state only, nothing sent). Expanded, the list scrolls inside its panel (`overflow-y: auto`); the page never scrolls. Rows: text 20px, padding 10px 0. Times `h:mm:ss` in local time without AM/PM, `white-space: nowrap`, column `max-content`.
- **Levels grid ~150 px:** heading 13px, cells 22px tall, gap 4px, padding 12px 14px.
- **Coin cards (2 rows fill the remaining height):** padding 14px, gap 10px; "To beat", "Spot proxy" and "Lead" each on one `nowrap` line; tile ask `clamp(18px, 3.4vh, 24px)`.
- **Display formatting (page only, string-based, no float math):** price to beat and spot as `$59,401.39` (dollar sign and thousands separators from the exact strings); lead with thousands separators; alert asks with trailing zeros stripped (`0.960` → `0.96`).
- **Smaller windows:** below 640 px tall, or under 1200 px wide (when the columns would wrap), the page scrolls instead of clipping.

## Strategy row and slot panel (2026-12-02, strategy indicator step 3)
Data comes from the snapshot (`coins[].strategy`, `slot`, `strategy_cfg`; computed in `view/strategy.py`). The page only displays it; every threshold and the stake come from `strategy_cfg`.
- **Coin card:** one row under the header: state pill `.strat-state` (13px/700: GO `--up`/white, WATCH `--last`/`--last-ink`, NO `#2A2F3B`/`--muted`, NO DATA and none transparent with a `--border-2` inset line), then `z 2.7 ↑` (13px mono), the reason (12px muted, ellipsis; for GO only the ask, "ask 91¢", plus " · holding" when z is between z_hold and z_go), and a "Don't add" pill (Down alert tokens) when flagged.
- **Whole-card state (class toggles):** `.coin.is-go`: `--alert-up-bg` tint, `--up` border + 1px inset shadow (2px look). `.coin.is-watch`: `--last` border. `.coin.is-dont-add` (any card with dont_add): `--alert-down-bg` tint + `--alert-down-border` border and inset, declared after `is-go`, so red replaces green. NO / NO DATA: normal card. The border stays 1px; the extra pixel is an inset box-shadow, so no state changes the card size.
- **Slot panel** (`#slot`, above the coin grid in `.coins-col`): two fixed rows. Row 1: "SLOT", the GO chips ("BTC Up · z 3.1", Up/Down colours) or "No coin is GO", and "Stake $5 flat · one bet per direction per slot" on the right. Row 2: "Same direction = one bet. Best: BTC (z 3.1)" (amber, hidden with `visibility` when there is no conflict, so the cards never jump), and the rule legend on the right. The page cannot see positions: it only warns.
- All new text is at most 16px, so the latest-alert card stays the largest element.
- **Spacing to fit 1230×700** (measured: cards clipped 19 px before): slot padding 7px 14px, row gap 2px, rows 22px; coin card padding 12px 14px, gap 7px; fact lines gap 0; tile padding 6px 12px. No font size changed. With every state shown, each card has ~9 px to spare at 1230×700.

## GO alerts on the page (2026-12-02, strategy indicator step 4)
- **Latest alert card** also shows GO alerts: title "BTC Up GO" (no ask on the title line), sub-line "z 3.1 · ask 91¢". Card colours follow the side like level alerts (`is-up` green, `is-down` red), neutral "last window" once closed. Fading alerts never replace it.
- **Recent list:** GO rows "BTC Up GO" with the side's dot (`dot-up` / `dot-down`) and the ask; fading rows "SOL Up fading" with an amber dot (`dot-fading`, `--last`) and its z.

### States
- Disconnected: full-width banner above the clock card, bg `#2B1518`, border `#5A2328`, title `#FFD3D5`, detail `#E0A9AC`, with reconnect countdown; prices greyed.
- No window (maintenance?), key rejected, clock offset ≥5 s: surface cards with a 40px icon tile, 17px title, 14px muted explanation, one status line. Same wording as the current page.

## Data the page needs (check `state.py` snapshot; add only what's missing)
- Per coin: up/down best ask and bid, price to beat, spot composite, data age, stale flag. (Existing.)
- Window start/end (epoch ms) and server time, so JS can compute secondsIn. (Likely existing.)
- Alert history entries with: kind (`price`/`clock`), coin, side, level, ask, timestamp. (Check what's sent now.)
- **Risk indicator** per coin: `{level: "Low"|"Medium"|"High"|null, risk_pct: "8", samples: 30}` (added 2026-12-02; formula in CLAUDE.md "The page").
- **Fired levels for the current window** per coin/side — new field, read from the same state `alerts.py` uses; don't recompute in JS.
- Phase thresholds from config (120/160/210/240).

## Build order (one branch `view-ui`, one reviewed commit per step)
1. Fonts: files + OFL, `/fonts/` allow-listed route, CSP `font-src 'self'`, tests (route serves only listed names, Host check applies, CSP header contains `font-src 'self'`).
2. Snapshot fields: fired-levels-this-window and any missing alert fields in `state.py`; tests.
3. HTML + CSS: new structure and `style.css` tokens/classes. No inline styles (add a test that fails if `style=` appears in `index.html`).
4. `app.js`: render timebar, latest alert, recent list, levels grid, coin cards, states; class toggles + CSSOM only.
5. (Optional, separate commit) Sparkline: `state.py` keeps the last 300 s of spot composite per coin (downsampled to ~1 point/s), drawn as an SVG polyline against a dashed price-to-beat line. Skip if it adds complexity.
6. Live test with `--test-alerts`, then a normal run through a full window; merge with `--no-ff` after it passes.
