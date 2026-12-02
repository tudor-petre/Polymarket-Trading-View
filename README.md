# 5m Trading View

A **read-only** trading screen for Polymarket US's 5-minute crypto Up/Down markets (BTC, ETH, SOL, XRP), running locally on a Mac.

A small Python program reads live market data and serves a page to your browser at `http://127.0.0.1:8787`. It announces price-level and clock alerts out loud, with sounds and macOS notifications. It **cannot place orders**: there is no order, cancel, position or account code anywhere, and a test fails if any appears.

> Not affiliated with or endorsed by Polymarket. This is a personal tool, not financial advice. Prediction markets carry real risk.

## Screenshot

<!-- When docs/screenshot.png exists, replace the placeholder line below with:
![5m Trading View in a 1230×700 window](docs/screenshot.png)
-->
_Screenshot coming soon (`docs/screenshot.png`)._

## What it shows

- **Countdown** for the current 5-minute window, with a timebar of its phases: Wait · Risk · Safe · Last call · Locked (the averaging minute).
- **Per coin:** Up and Down best ask/bid in cents (the leading side highlighted), the price to beat, a spot proxy (median of Coinbase, Kraken and Bitstamp) with its lead over the price to beat, data age, and a small risk indicator.
- **Alerts**, the biggest thing on the page:
  - The latest price alert ("SOL Up 91 · ask 0.91").
  - The recent alerts, and a grid of the levels hit this window.
- **Clear states:** stale data, disconnected, API key rejected, clock off, and "no window" during the weekly maintenance gap.

The spot price is a **proxy**. Markets settle on the 60-second average of the CF Benchmarks Real-Time Index, not on any exchange price. See [`market-rules.md`](market-rules.md).

## Alerts

- **Price levels** (default 0.88, 0.91, 0.96, for both sides of every coin):
  - An alert fires when a side's best ask crosses a level upward, at most once per window.
  - Levels already reached when the program starts or reconnects count as fired, without an alert.
  - You hear the phrase first ("sol up 88"), then the level's sound, and a notification shows the actual ask.
- **Clock:** "New window" (0:00), "Risk window" (2:00), "Safe window" (2:40), "Thirty seconds" (3:30), "Stop. Averaging minute." (4:00).
- **Speech is pre-rendered at startup** so alerts start instantly. A price alert jumps ahead of waiting clock messages but never cuts off speech already playing.

Levels, sounds, speaking rate, pronunciation and each output (sound, voice, notifications) are set in [`config.yaml`](config.yaml).

## Requirements

- macOS (alerts use the built-in `afplay`, `say` and `osascript`)
- Python 3.12
- A Polymarket US API key. Order books come from Polymarket's markets WebSocket, which requires one. The key is used only to sign that connection, for market data.

## Setup

```sh
git clone <this repo>
cd <repo folder>
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
```

Put the API key in **`~/.config/pm5m-view/credentials.env`**, outside the repository:

```sh
mkdir -p ~/.config/pm5m-view && chmod 700 ~/.config/pm5m-view
touch ~/.config/pm5m-view/credentials.env && chmod 600 ~/.config/pm5m-view/credentials.env
# then edit the file and add these two lines:
#   POLYMARKET_US_KEY_ID=...
#   POLYMARKET_US_SECRET_KEY=...
```

The program refuses to start if that file or its folder can be read by other users, or if the path is inside the repository. It reads only those two variables and never prints or logs them.

## Run

```sh
.venv/bin/python -m view --test-alerts   # hear every alert once; connects to nothing
.venv/bin/python -m view                 # live view at http://127.0.0.1:8787
.venv/bin/python -m view --port 9000 --no-voice
```

Stop it with Ctrl-C. The page is designed to fit a 1230×700 browser window without scrolling.

## Safety design

- **Read-only:** no trading code. The only authenticated connection is the market-data WebSocket. A test inspects the installed SDK, lists its trading methods and endpoints (orders, portfolio, account, private WebSocket), and fails if any of them appear in the code.
- **Local only:** the server binds to `127.0.0.1` and accepts only requests whose `Host` is `127.0.0.1` or `localhost`, which blocks DNS rebinding. Its WebSocket only accepts the page's own origin.
- **No inline scripts or styles, and no external resources:** the page runs under a strict Content-Security-Policy and loads nothing from the internet.
- **Gentle on the exchange:** at most one public REST request every 3 seconds, and never the same list query twice within 60 seconds. Order books stream over the WebSocket instead of being polled.
- **Exact numbers:** prices are handled as `Decimal` in all logic; floats are used only for display.
- **Fails closed:** the keyed WebSocket opens only after the Mac's clock has been checked against the exchange's. A key that is repeatedly rejected stops the reconnect attempts instead of retrying forever.

## Tests

```sh
.venv/bin/python -m pytest -q
```

The suite runs offline. Exchanges are faked, and WebSocket tests use throwaway servers on 127.0.0.1.

## Project layout

```
view/
  __main__.py     entry point (python -m view)
  app.py          discovery, price to beat, clock check, alert tick, snapshot
  exchange.py     the only module that imports the Polymarket SDK (read-only)
  markets.py      window discovery, Down derived from the Up book, clock offset
  bookfeed.py     order books from the markets WebSocket
  feeds.py        public spot feeds (Coinbase, Kraken, Bitstamp)
  alerts.py       pure alert rules (price levels, clock)
  notify.py       macOS sound, speech and notifications
  risk.py         per-coin risk indicator (pure, Decimal)
  state.py        the snapshot sent to the page
  server.py       local HTTP + WebSocket server
  config.py, credentials.py, logs.py, numbers.py, timeutil.py
  static/         index.html, app.js, style.css
tests/            pytest suite
config.yaml       all settings
market-rules.md   how these markets settle
docs/ui-redesign.md  page layout and colours
```

## License

[MIT](LICENSE) © 2026 Tudor Petre
