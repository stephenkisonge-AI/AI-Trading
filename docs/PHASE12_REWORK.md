# Phase 12 — Day-Strategy Rework + News Layer (2026-11-29)

Owner's request: rework the day strategy, including Setup B's rules;
pull news from 12 named platforms and use it in trading where warranted.

## Protocol (fixed before any variant ran)

- **Exploration** 2024-01-02 → 2025-12-31: every variant compared, the
  finalist chosen here only.
- **Holdout** 2026-01-02 → 2026-11-27: run once, finalist and reference
  only (`scripts/day_rework.py` refuses more than two variants there).
- **Baseline:** indicators fixed (EMA9/EMA20/ATR14 continuous — without
  this Setup A cannot fire) + the live stop-distance gate.
- **Variants:** one change each, with a stated reason.
- **Selection:** best exploration mean R, conservative fills.

## Diagnostics (exploration, baseline: 82 trades, −0.11R)

- **Setup B lost in every slice:**

  | Slice | Mean R |
  |---|---|
  | 09:45–10:30 | −0.76 |
  | 10:30–11:30 | −0.17 |
  | 14:00–15:00 | −0.11 |
  | Each stop-distance bucket | negative |

  So the problem is the entry, not the stop width.
- **Targets were rarely reached.** 24 of 82 trades got to +1R, 4 to
  +2R; 1 of 46 losers got to +1R before losing.

## Exploration results (2024–2025, conservative; optimistic identical)

| Variant | Change | Trades | Win | Mean R | P&L |
|---|---|---|---|---|---|
| baseline | — | 82 | 44% | −0.114 | −$1,326 |
| **orb_only** | Setup B / B-Short off | 41 | 54% | **+0.072** | **+$371** |
| b_rvol_1.5 | B bar-RVOL ≥ 1.5× | 59 | 42% | −0.119 | −$1,166 |
| b_buffer_0.5atr | B stop 0.5 ATR under touch | 84 | 42% | −0.148 | −$2,204 |
| tp2_1.5r | TP2 1.5R | 83 | 43% | −0.152 | −$1,661 |
| time_stop_60 | time stop 60 min | 84 | 45% | −0.166 | −$1,818 |

No Setup B repair helped; only removing it did.

## Holdout (2026, run once)

| | Trades | Win | Mean R | P&L | Max DD |
|---|---|---|---|---|---|
| baseline | 46 | 54% | −0.06 | −$163 | 0.85% |
| **orb_only** | 14 | 79% | **+0.33** | **+$646** | 0.13% |

## Deployed (this commit)

1. **Indicators fixed.**
   - `_add_5min_indicators` now warms EMA9/EMA20/ATR14 up on the last
     200 regular-session bars before today.
   - That makes Setup A able to fire at all.
   - The fixed warm-up count keeps values identical at every tick (the
     replay's exact-equivalence test still passes).
2. **Setup B and B-Short switched off** (`SETUP_B_ENABLED = False`).
   The evaluators still run for telemetry and cannot qualify.

The day strand now trades the opening-range breakout, long (A, BULLISH /
IMPROVING regime) and short (A-Short, BEARISH), 09:45–10:30 ET.

**Check:** the replay of the deployed code (`docs/phase12/results.json`)
reproduces the tested variant exactly.

| Window | Trades | Win | Mean R | P&L | Max DD |
|---|---|---|---|---|---|
| 2024–2026, gate on | 55 | 60% | +0.137 | +$1,016 | 0.85% |

### Honest caveats

- n = 55 over three years, about 0.36 trades per week. +0.14R is about
  one standard error from zero: consistent in both windows, not proven.
- Most of the edge is A-Short: +0.82R, but only n = 10. ORB longs come
  in about flat (−0.01R, n = 45).
- In this configuration the live stop gate removes 8 trades and costs
  $245 (gate off: +$1,261). That is noise-level, and the gate stays: it
  is the doc's 0.3% rule and was fixed in the protocol, and changing it
  after seeing results would be fitting.

## News layer

| Requested source | Status |
|---|---|
| Benzinga (Pro) | Via Alpaca's licensed News API, now serving **fiscal.ai** items (Benzinga no longer appears); history starts **2026-04-29** |
| Reuters, Bloomberg, FT | Paywalled; no licensed free feed — **not scraped** |
| TradingView calendar, Nasdaq earnings | No public API; terms forbid automated access — **not scraped**. Same data from primary sources: official econ calendars, Finnhub earnings |
| CNBC | Public RSS exists; not wired (general market headlines, no symbol tags) |
| SEC EDGAR | **Dropped (owner's decision, 2026-11-30).** The free API requires a contact email in every request's User-Agent |
| Federal Reserve (FOMC) | Already in the econ calendar (2026–2027) |
| BEA | **2027 PCE + GDP added from BEA's official 2027 schedule**; the Q1 PCE guesses were wrong (fixed) |
| BLS | Blocks automated downloads; CPI/NFP 2027 already present (flagged in the file) |
| EIA petroleum | Wednesdays 10:30 ET, XOM-relevant. A global blackout would block every symbol's ORB on Wednesdays — needs per-symbol events; not done |

**How news is used** (`src/news.py`):

- **Context.** After a day setup's entry attempt (never before the order —
  fills already drift ~1 min), a "📰 SYM news (last 24h)" Telegram
  block lists the latest headlines with keyword tags: earnings, rating,
  deal, legal, capital, regulatory, halt.
- **Shadow rule.** `news-shadow SYM ... material_60m=N would_block=YES|no`
  is logged on every qualified setup, so the run-log archive collects
  the evidence for a "skip on fresh material news" rule.
- **News does not place or block trades yet.** Seven months of feed
  history hold too few day trades to validate any news rule. Once the
  shadow log has enough cases, the replay can test the rule properly.
