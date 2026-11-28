# Phase 10 — Strategy Review (2026-11-28)

Owner's request: fix the Alpaca MCP timeout, raise the crypto cap to
$1,000, review the entire strategy, add trading pairs if needed, and fix
any issues found.

Evidence used:
- Every fill on the paper account since it opened (2026-04-21): 113 fills.
- The archived run logs, 2026-08-17 → 2026-11-28: 5,541 day-watcher scans.
- Replays:
  - the current 8 coins, 2024-01-01 → 2026-11-22 (Phase 9 window);
  - all 24 other tradable /USD pairs, 2024-01-01 → 2026-11-28.

Raw results: `docs/phase10/`.

## Account

Equity **$100,104.71** (+0.10% since open), no open positions.

## Day-trade strand

### Results (reconstructed from fills)

| Setup | Trades | Wins | Sum R | P&L |
|---|---|---|---|---|
| B (VWAP reclaim, long) | 9 | 4 | +0.31 | +$81.51 |
| B-Short | 2 | 1 | +0.21 | +$177.73 |
| A / A-Short (ORB) | **0** | — | — | — |
| Pre-tag trades (Jun–Jul) | 3 | 2 | −0.53 | −$139.07 |
| **All** | **14** | 7 | | **+$120.17** |

Since 2026-09-01 (after the July close-path fixes): **9 trades, +1.84R,
+$621.54** — about +0.20R and +$69 per trade. The all-time total is held
down by June–July, including the MU unprotected-position loss (−$391,
fixed 2026-11-16).

Funnel: 5,541 scans since Aug 17 → 9 qualified setups → **all 9
executed**. No execution gate is wrongly blocking trades. The binding
constraint is how rarely setups qualify (~1 per week).

### Issues found and fixed

1. **Fills drifted inside the 0.3% stop floor** (50b8a7a). The floor was
   checked only at the signal candle's close; the market order fills ~1
   minute later.

   | Trade | Signal → fill | Stop distance signal → fill | Result |
   |---|---|---|---|
   | LLY long 10-20 | 1299.64 → 1296.92 | 0.35% → **0.14%** | −1.28R |
   | AAPL short 11-24 | 350.78 → 351.42 | 0.39% → **0.21%** | −0.97R (3 min) |
   | NVDA long 11-04 | 203.96 → 203.84 | 0.31% → **0.26%** | −1.02R |
   | TSLA long 10-28 | 402.06 → 401.73 | 0.37% → **0.29%** | −0.34R |
   | AMD long 10-21 | 546.00 → 546.41 | 0.59% → 0.67% | +1.24R |

   A new last pre-entry gate re-checks the floor against the latest IEX
   trade and skips the entry if the stop is now under 0.3% away. It
   fails open when the tape is unavailable.

2. **Management could be skipped entirely** (65bbaa1). `run_intraday_scan`
   ran the management pass only after three checks had passed:
   - **Econ blackout** — returned early, skipping the time stop, the
     SPY-VWAP exit and the unprotected flatten for the whole halo.
   - **Stale calendar** — returned early, same effect.
   - **SPY data pull** — unguarded. The Sep 11 Alpaca data outage
     (~40 min of 504s) crashed every tick there.

   At 15:55 that last case would skip the hard close, and the DAY exit
   orders expire at 16:00, leaving an unprotected overnight hold.
   Management now runs first; those three only block new entries.

3. **Docs** — the sizing section still said "Cap at $500" (the cap is
   $30,000). The doc also claimed the 0.5% risk rule binds at $30K; in
   fact it binds only for stops wider than ~1.7%, so almost every trade
   is capped near $29,900.

### Findings, not changed (no evidence base yet)

- **Setup A has never qualified.** Inside its 09:45–10:30 window:
  - ~30% of symbol checks are blocked as dead sessions;
  - every remaining check fails at least two conditions — mostly the
    regime/intraday filter, close above ORH, and bar-RVOL ≥ 1.5.

  The strategy therefore runs on Setup B alone. Loosening A without a
  replay would be guesswork.
- **Dead-session filter** blocks ~24% of all symbol checks. It's computed
  on IEX-only volume. I checked whether extended-hours bars bias it: the
  effect is negligible, so it works as designed.
- **There is no day-trade replay harness.** Any change to the setups,
  thresholds or exits should be tested on one first.

## Crypto swing strand

- **No real trades yet** (only the 2026-11-15 smoke tests). Scans run on
  schedule. Every coin has been BREAKDOWN/BEARISH, and Setup B needs
  BULLISH, so this is correct behaviour.
- **Cap raised $500 → $1,000** (aae63f5). The cap alone sets crypto size:
  the 1% risk budget would need $12,500+ at the ≥2% fee floor. Risk per
  trade is now $20–$80.
- **Swing manager candle cut** (445d4aa). The regime exit and runner
  context dropped the newest bar blindly. On a thin coin with no partial
  bar yet, that judged the regime a day stale. Both now cut by
  timestamp, like the watcher.

### Universe rescreen

The gate is unchanged from Phase 8: non-negative net R at both fill
bounds.

Candidates, 2024-01-01 → 2026-11-28:

| Coin | Trades | Net R (cons / opt) | Verdict |
|---|---|---|---|
| **LTC** | 1 | **+0.51 / +0.51** | **PASS — added** (thin n) |
| CRV | 3 | −0.01 / −0.01 | fail |
| XRP | 7 | −0.06 / +0.19 | fail (unchanged since July) |
| BCH | 2 | −0.29 / −0.29 | fail |
| BAT | 2 | −1.13 / +0.62 | fail (flips on fill model) |
| AAVE, DOT, GRT, SUSHI | 1–3 | −1.15…−1.23 | fail |
| PEPE, SHIB, TRUMP, YFI | 0 | — | no signals |
| ADA, ARB, BONK, FIL, HYPE, LDO, ONDO, POL, RENDER, WIF, SKY | 0 | — | new listings, ~3 months scannable — rescreen ~May 2027 |

Current universe, 2024-01-01 → 2026-11-22:

| Coin | Trades | Net R (cons / opt) |
|---|---|---|
| SOL | 1 | +2.81 / +2.81 |
| AVAX | 2 | +1.70 / +1.70 |
| XTZ | 1 | +1.53 / +1.53 |
| DOGE | 5 | +0.96 / +0.82 |
| UNI | 2 | **−0.30** / +0.57 |
| ETH | 3 | **−0.08 / −0.08** |
| LINK | 3 | **−1.15 / −1.15** |
| BTC | 0 | no signals in 35 months |

**Decision left to the owner:** LINK, ETH and UNI now fail the inclusion
gate, and BTC never signals. Removing incumbents was out of scope.
The samples are tiny (n ≤ 3); a LINK stop-out costs ~$20–$80.

## Infrastructure

- **Alpaca MCP timeout** (b22a04d). uvx rebuilt its environment on a
  cold start ("Installed 69 packages"). The launcher now starts a
  persistent `uv tool install` and skips FastMCP's PyPI update check;
  `MCP_TIMEOUT` is 90s locally. Startup is now 13–19s.
- **Telegram retry** (f7c0336). One retry on connection errors, 429 and
  5xx. A dropped alert ("Connection reset by peer") had been lost.
- **Healthy otherwise.** The Doctor reported "all healthy" on 60 of 62
  November checks. The two exceptions:
  - the Nov 15 crypto-trigger setup;
  - Nov 9 Day Watcher runs that failed on GitHub's side, with no logs.

## Recommended next steps

1. Build a day-trade replay harness (5-min IEX bars, 21 symbols, the
   production evaluators) before retuning Setup A, the dead-session
   threshold or the exits.
2. Decide on LINK / ETH / UNI / BTC.
3. Rescreen the 11 new crypto listings around May 2027.
4. December: add the 2027 PCE/GDP dates to the econ calendar (open
   follow-up).
