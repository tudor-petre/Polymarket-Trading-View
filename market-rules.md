# Market Rules: Polymarket 5-Minute Crypto Up/Down (BTC, ETH, SOL, XRP)

Reference for anyone (human or Claude Code) writing prompts or code for this bot.
Section 1 is the official rule text, recorded as given. Sections 2–4 are the parameters and consequences for the code.
Labels used: **[Rule]** = stated in the official market text. **[Inference]** = follows from the rules but is not stated; check it against recorded data.

---

## 1. Official resolution rules (verbatim)

**Source:** the `description` field of each market on the Polymarket US Retail API (`GET https://gateway.polymarket.us/v1/market/slug/{slug}`). The BTC 5m text below was checked word for word against a live market on 2026-11-20. The 60 samples cover the half-open interval **`[T − 60 s, T)`**: the second at T itself is excluded ([Crypto FAQs](https://docs.polymarket.us/faqs/crypto-faqs.md), [Asset Prices API](https://docs.polymarket.us/api-reference/asset-prices/overview.md)). A changelog entry of 2026-09-21 says "59 seconds before … up to and including" T; that entry contradicts the FAQ and the live data and should be ignored.

### BTC Up or Down 5m
> This market will settle to Up if the Bitcoin price at [time] on [date] is greater than or equal to the price at [time-5min] on [date]. Otherwise, this market will settle to Down. Outcome sourced from CF Benchmarks' Bitcoin Real-Time Index (BRTI), available at https://www.cfbenchmarks.com/data/indices/BRTI. The price at the beginning and at the end of the time range is determined the same way: in the last minute before each of those two times, 60 BRTI prices are collected. The official value for that time is the simple average of these prices, rounded to the nearest 2 decimal places. Please note that this market is about the price according to CF Benchmarks' BRTI, not according to other sources or spot markets.

### ETH Up or Down 5m
> This market will settle to Up if the Ethereum price at [time] on [date] is greater than or equal to the price at [time-5min] on [date]. Otherwise, this market will settle to Down. Outcome sourced from CF Benchmarks' Ether-Dollar Real-Time Index (ETHUSD_RTI), available at https://www.cfbenchmarks.com/data/indices/ETHUSD_RTI. The price at the beginning and at the end of the time range is determined the same way: in the last minute before each of those two times, 60 ETHUSD_RTI prices are collected. The official value for that time is the simple average of these prices, rounded to the nearest 2 decimal places. Please note that this market is about the price according to CF Benchmarks' ETHUSD_RTI, not according to other sources or spot markets.

### SOL Up or Down 5m
> This market will settle to Up if the Solana price at [time] on [date] is greater than or equal to the price at [time-5min] on [date]. Otherwise, this market will settle to Down. Outcome sourced from CF Benchmarks' Solana-Dollar Real-Time Index (SOLUSD_RTI), available at https://www.cfbenchmarks.com/data/indices/SOLUSD_RTI. The price at the beginning and at the end of the time range is determined the same way: in the last minute before each of those two times, 60 SOLUSD_RTI prices are collected. The official value for that time is the simple average of these prices, rounded to the nearest 4 decimal places. Please note that this market is about the price according to CF Benchmarks' SOLUSD_RTI, not according to other sources or spot markets.

### XRP Up or Down 5m
> This market will settle to Up if the XRP price at [time] on [date] is greater than or equal to the price at [time-5min] on [date]. Otherwise, this market will settle to Down. Outcome sourced from CF Benchmarks' XRP-Dollar Real-Time Index (XRPUSD_RTI), available at https://www.cfbenchmarks.com/data/indices/XRPUSD_RTI. The price at the beginning and at the end of the time range is determined the same way: in the last minute before each of those two times, 60 XRPUSD_RTI prices are collected. The official value for that time is the simple average of these prices, rounded to the nearest 5 decimal places. Please note that this market is about the price according to CF Benchmarks' XRPUSD_RTI, not according to other sources or spot markets.

### Common market mechanics (same for all four)
- Prices move with supply and demand; a price of 60¢ implies a 60% market-estimated probability.
- The market resolves when the outcome is officially determined under the rules above.
- **Winning shares redeem at $1.** Losing shares are worth $0.
- **Positions can be sold at the current market price any time before resolution.** Holding to expiry is not required.
- Profit per winning share = $1 − price paid (before fees).
- Odds come from traders, not a bookmaker.

---

## 2. Per-asset parameters (for `config.yaml` / `markets.py`)

| Asset | Settlement index | Index URL | Rounding (decimals) | Tick for ties ($\delta$) |
|---|---|---|---|---|
| BTC | BRTI | https://www.cfbenchmarks.com/data/indices/BRTI | 2 | 0.01 |
| ETH | ETHUSD_RTI | https://www.cfbenchmarks.com/data/indices/ETHUSD_RTI | 2 | 0.01 |
| SOL | SOLUSD_RTI | https://www.cfbenchmarks.com/data/indices/SOLUSD_RTI | 4 | 0.0001 |
| XRP | XRPUSD_RTI | https://www.cfbenchmarks.com/data/indices/XRPUSD_RTI | 5 | 0.00001 |

These decimals are the **expected** values (they matched the live markets on 2026-11-20). Polymarket's docs say `assetPriceTerms.priceDecimals` can differ between windows of one asset, and a window keeps the decimals it was listed with. Code must read `priceDecimals` per window and log a mismatch with this table rather than assume it.

```yaml
# suggested config.yaml block
assets:
  BTC: { index: BRTI,       decimals: 2 }
  ETH: { index: ETHUSD_RTI, decimals: 2 }
  SOL: { index: SOLUSD_RTI, decimals: 4 }
  XRP: { index: XRPUSD_RTI, decimals: 5 }
settlement:
  window_seconds: 300        # [Rule] end time minus start time = 5 min
  averaging_seconds: 60      # [Rule] last minute before each boundary
  samples: 60                # [Rule] 60 index prices per boundary
  tie_goes_to: UP            # [Rule] "greater than or equal to"
```

---

## 3. Exact settlement definitions

Let the window run from $T_0$ (start) to $T_1 = T_0 + 300\,\text{s}$ (end). Let $I(t)$ be the settlement index and $d$ the asset's decimals.

- **[Rule] Start value ("price to beat"):**
  $S_0 = \mathrm{round}_d\!\left(\frac{1}{60}\sum_{k=1}^{60} I(t_k)\right)$, with the 60 samples $t_k$ in the minute $[T_0 - 60\text{ s},\, T_0)$.
- **[Rule] End value:** $S_1$, computed the same way over $[T_1 - 60\text{ s},\, T_1)$.
- **[Rule] Outcome:** Up if $S_1 \ge S_0$, otherwise Down. **Ties resolve Up.**
- **[Rule] Only the CF Benchmarks index counts.** Coinbase, Kraken, Binance or any other spot price is a proxy, not the settlement price.

---

## 4. What this means for each part of the code

### 4.1 `feeds.py` (price data)
- **[Rule]** Settlement uses the CF Benchmarks RTI, not any one exchange. A single-exchange feed will sometimes show Up when the index settles Down (basis risk), and this matters most for close calls.
- **[Inference]** The 60 samples per minute suggest one index value per second. Check this in CF Benchmarks' methodology docs.
- Best proxy: a volume-weighted or median price across the index's **constituent exchanges** (listed in CF Benchmarks' methodology; check the current list, don't hard-code it from memory). If RTI data can be accessed directly, prefer it.
- Log the proxy alongside the eventual official settlement so the proxy error can be measured (see 4.3).

### 4.2 `markets.py` (window discovery, price-to-beat)
- **[Inference]** $S_0$ is fully *determined* at $T_0$, since it averages the minute *before* the window opens, and it never changes during the window. But it is *published* (`assetPriceTerms.priceToBeat`) only after $T_0$: docs say "a few seconds after `windowStart`", and it was observed at $T_0 + 1.1$ s on 2026-11-20. **Code must not assume the price to beat is available at second 0.** Poll at most every 2 s and give up after 60 s, as the docs advise.
- **[Inference, confirmed on a small sample]** Window $N$'s end value and window $N{+}1$'s start value average the same minute, so they should be equal: $S_1^{(N)} = S_0^{(N+1)}$. This held for all 6 consecutive BTC windows checked on 2026-11-20 (20:50 → 21:25 UTC). The recorder checks it on every window.
- Store prices as `Decimal` or as integer ticks ($\text{price} \times 10^{d}$). Floats can mis-round at the boundary, and tie handling depends on exact equality.

### 4.3 `recorder.py` (Phase 1)
Record what is needed to test the inferences above:
- the official `price_to_beat` and `settlement_price` per window (in the `windows` table);
- the **official rolling 60-second average** of the settlement index, every second, from Polymarket's public Asset Prices API (`index_avg` table). On 2026-11-20 its 1-second candles carried `tickCount: 60`, and the candle at $T-1$ equalled the published price to beat for all four coins. This is observed behaviour, not documented, so the recorder monitors `tickCount`.
- per-venue spot prices every second (`spot` table), from which the proxy's own 60-second average and the proxy-vs-index error are **derived later**, not stored;
- exact ties ($S_1 = S_0$) are **derived** from the stored values, not stored as a flag.

### 4.4 `fairvalue.py` (P(Up) model) — important correction
The end value is a **60-second average**, not the spot price at $T_1$. Averaging lowers variance, so a point-price model ($\sigma\sqrt{\tau}$) overstates uncertainty, especially in the last minute. Under a random-walk approximation with per-second volatility $\sigma$ (a continuous approximation of 60 discrete samples):

**Case A: before the averaging minute starts** ($\tau > 60$ s left, where $\tau = T_1 - t$):
$$\mathbb{E}[S_1] \approx P_t, \qquad \mathrm{Var}[S_1] \approx \sigma^2\left(\tau - 60\right) + \sigma^2\cdot\frac{60}{3} = \sigma^2(\tau - 40)$$

**Case B: inside the averaging minute** ($\tau \le 60$ s left, so $s = 60 - \tau$ seconds of samples are already fixed with mean $\bar{P}_{\text{obs}}$):
$$\mathbb{E}[S_1] \approx \frac{s\,\bar{P}_{\text{obs}} + \tau\,P_t}{60}, \qquad \mathrm{Var}[S_1] \approx \frac{\sigma^2\,\tau^3}{3\cdot 60^2}$$

Then, using the normal approximation and the tie rule:
$$P(\text{Up}) \approx \Phi\!\left(\frac{\mathbb{E}[S_1] - S_0}{\sqrt{\mathrm{Var}[S_1]}}\right)$$

Consequences:
- Effective standard deviation is $\sigma\sqrt{\tau - 40}$, not $\sigma\sqrt{\tau}$. At $\tau = 60$ s it is about 58% of the point-price value.
- Inside the last minute, uncertainty collapses as $\tau^{3/2}$, and the fixed samples anchor the outcome. A late price spike moves the result only by its share of the average ($\tau/60$).
- **Strategy v0 in CLAUDE.md uses $\sigma\sqrt{\tau}$.** Its 0.5σ lead threshold should be re-derived with the variance above. Entry at 90–240 s is mostly Case A, so the difference there is moderate: for example, with $\tau = 90$ s, $\sqrt{50/90} \approx 0.75$.
- These formulas assume driftless Brownian motion and ignore fat tails and volatility clustering. Calibrate on recorded data before trusting them.

### 4.5 Ties
- **[Rule]** $S_1 = S_0$ resolves Up. This is a small structural edge for Up.
- Rough size: $P(\text{tie}) \approx \dfrac{\delta}{\sqrt{2\pi}\,\sigma_{S_1 - S_0}}$, where $\delta$ is the rounding tick from Section 2. This should be negligible for BTC/ETH at typical volatility and larger, though likely still small, for SOL/XRP. Measure it in recorded data rather than assuming.

### 4.6 `strategy.py`, `trader.py`, `backtest.py`
- **[Rule]** Early exit is allowed: positions can be sold at the bid before resolution. Exits (stop-loss or profit-taking) are a valid strategy branch. In the backtester, model them as fills at the **bid**, capped by bid depth, with fees.
- Held-to-expiry P&L per share: $1 - \text{ask} - \text{fee}$ if it wins, $-\text{ask} - \text{fee}$ if it loses. The fee formula is **not** in these rules; use the exchange's current published fee schedule (see CLAUDE.md).
- All four coins resolve at the same timestamps and are driven by correlated crypto moves. Keep the per-slot exposure cap across coins.

### 4.7 Things the market rules do NOT say (answers found 2026-11-20)
- **Fee schedule:** not in the market rules. See the exchange's fee page; currently unresolved (conflicting versions), so no fee number is recorded here yet.
- **Incomplete index data:** "Settlement requires the complete set of index prices for the settlement minute … If prices are missing, settlement is deferred until the data is complete or the exchange reviews the market. No market settles on partial data." ([Crypto FAQs](https://docs.polymarket.us/faqs/crypto-faqs.md))
- **Resolution timing** (observed for one BTC window, $T_1$ = 21:25:00 UTC): status OPEN → CLOSED at about $T_1$ + 0.2 s, RESOLVING at $T_1$ + 13 s, `settlementPrice` published at **$T_1$ + 15 s**, RESOLVED at $T_1$ + 17 s. The 0/1 payout from `GET /v1/markets/{slug}/settlement` appeared about **$T_1$ + 5 min**. The recorder measures these on every window. Whether a published value can later be corrected is not documented; the recorder re-checks and logs changes.
- **Window grid:** start and end are exact UTC multiples of 5 minutes (`windowStart`, `windowEnd` in `assetPriceTerms`). Windows are listed about 12 h ahead but stay closed with no book until $T_0$; 5m windows open exactly at $T_0$.
- **Maintenance:** windows that would overlap the weekly maintenance (Thursday 6:00–8:00 AM ET) are not listed, so expect a regular gap.
- **Rounding mode for half-way cases** (half-up vs half-even): not stated for crypto. Still UNVERIFIED; the published values are authoritative.

---

## 5. Prompting checklist for Claude Code
When asking Claude Code to build or change any module, include or reference this file and state:
1. Settlement is the **60-second average of the CF Benchmarks RTI**, rounded per asset (Section 2), not spot.
2. **Ties go to Up** (`>=`).
3. The price to beat is fixed at window open, and window $N$'s close should equal window $N{+}1$'s open (to be verified).
4. Use the averaged-variance formulas in Section 4.4, not $\sigma\sqrt{\tau}$.
5. Use `Decimal` or integer ticks for index prices.
6. Early exit at the bid is allowed and must be modeled realistically.
