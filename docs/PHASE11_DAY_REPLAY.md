# Phase 11 — Day-Trade Replay Tool & Baseline (2026-11-28)

The day strand had no way to test a change before it went live. This
phase builds one and runs it on the strategy as deployed.

- Window: **2024-01-02 → 2026-11-27**, 730 sessions, including 7 half
  days.
- Universe: the 21 production symbols.
- Raw output: `docs/phase11/results.json`; signals in
  `signals_<mode>.json`.

## How to use it

```
python scripts/day_replay_data.py --start 2023-12-01 --end 2026-11-27   # bar cache (once)
uv run --with yfinance --with lxml python scripts/fetch_earnings_history.py \
    --out docs/phase11/earnings_history.json                            # earnings (once)
python scripts/day_replay.py --start 2024-01-02 --end 2026-11-27 --workers 6
python scripts/day_replay.py ... --set src.day_strategy._DEAD_SESSION_RVOL_MAX=0.5
```

- `--set` overrides any strategy or risk constant for one run (repeat
  it for several).
- Overridden runs write their own `signals_*_<hash>.json` and
  `results_<hash>.json`, so they never touch the baseline files.
- Each run books every mode × {live stop gate off, on} ×
  {conservative, optimistic fills}.

## What it replays (fidelity)

- **Signals.** Every 5-minute tick runs through the production
  evaluators, fed exactly the frames `run_intraday_scan` builds: IEX 5-min
  bars, today's closed bars and the history window, the production
  indicator functions, SPY regime, gap, dead-session, earnings and econ
  blackouts, and `pick_winner`. The test suite checks this against
  production's `_scan_candidate` **at every tick**, on a synthetic day
  and on real cached bars (GOOGL and AAPL, 2026-11-20): identical
  condition vectors, entries and stops for all four setups.
- **Book.** Fills come from 1-minute bars, one minute after each 5-min
  boundary (real runs land 50–70 s after it). The two OCO halves rest
  "at the broker".
  - **Management order:** 3:55 close, then SPY-VWAP exit, then
    breakeven at the next run, then the 30-min time stop.
  - **Gates, in production's order:** sizing, shorts switch, expectancy
    breaker, session and losing-streak cooldowns, one position, 3 per
    session, daily and weekly loss caps, live stop re-check.
  - **Cannot be replayed:** the IEX spread gate (no historical quotes),
    which is treated as passing.

### Validation against the 11 live trades since July

| Live trade | Signal reproduced | Fill live / replay | P&L live / replay | Exit live / replay |
|---|---|---|---|---|
| MU B 07-15 | yes | 912.80 / 913.39 | −391 / −126 | market / time stop ¹ |
| XOM B 07-31 | **no** | — | +29 / — | — |
| META B 09-15 | yes | 669.51 / 669.35 | +17 / +38 | SPY-VWAP / SPY-VWAP |
| LLY B 10-20 | yes | 1296.92 / 1298.84 | −54 / −96 | stop / stop |
| AMD B 10-21 | yes | 546.41 / 546.36 | +245 / +242 | TP / TP1+TP2 |
| TSLA B 10-28 | yes | 401.73 / 401.71 | −29 / −12 | market / time stop |
| NVDA B 11-04 | yes | 203.84 / 203.88 | −79 / −91 | stop / stop |
| MU B 11-13 | yes | 765.72 / 766.10 | +364 / +17 | TP / time stop ² |
| GOOGL B 11-16 | yes | 288.60 / 288.48 | −21 / +12 | SPY-VWAP / SPY-VWAP ³ |
| GOOGL BS 11-20 | yes | 277.30 / 277.30 | +238 / +232 | TP / TP1+TP2 |
| AAPL BS 11-24 | yes | 351.42 / 351.17 | −61 / −91 | stop / stop |

¹ The live loss is the unprotected-position bug (fixed 2026-11-16); the
replay models the fixed code.

² A $0.38 entry difference put the 30-min time stop just above
(replay) or just below (live) MU's price at 14:51. Live held and hit
both targets. Individual trades can flip on cents at a threshold.

³ The live exit fired a tick late (bug fixed 2026-11-17, ca6fb09).

10 of 11 signals reproduced at the same bar. Fills land within $0–$2,
and every exit mechanism matches except the threshold case above.

## Finding 1 — Setup A cannot fire in production

`_add_5min_indicators` computes EMA9, EMA20 and ATR14 on **today's bars
only**, and those helpers are SMA-seeded, so they return NaN until
enough bars of the day exist:

| Indicator | First usable bar (ET) |
|---|---|
| EMA9 | 10:10 |
| ATR14 | 10:40 |
| EMA20 | 11:05 |

Confirmed on the real AAPL frame at 10:21 ET on 2026-11-24. Consequences:

- **Setup A** (window 09:45–10:30, needs EMA9 > EMA20 and an ATR stop
  cap) **can never qualify**: 0 of 104 replayed signals in 3 years.
- **Setup B's** morning window effectively starts at 11:10. Every live
  morning entry came off an 11:05–11:20 bar.

`indicator_mode="continuous"` carries the three indicators across
sessions (regular-session history + today), the way a chart shows them.

## Finding 2 — no demonstrated edge, in any configuration

| Config (conservative fills) | Trades | /week | Win | Mean R | P&L | Max DD |
|---|---|---|---|---|---|---|
| Production, gate off (as traded until today) | 68 | 0.47 | 47.1% | −0.14 | −$1,186 | 1.9% |
| **Production, gate on (deployed now)** | **53** | 0.36 | 52.8% | **−0.09** | **−$706** | 1.3% |
| Continuous indicators, gate off | 152 | 1.04 | 42.8% | −0.02 | −$3,177 | 3.6% |
| Continuous indicators, gate on | 124 | 0.85 | 47.6% | −0.08 | −$1,329 | 2.3% |

Optimistic fills move these by under $20, so target-touch ambiguity is
not what drives the result.

By setup (continuous, gate on):

| Setup | Trades | Mean R | P&L |
|---|---|---|---|
| A | 33 | +0.00 | +$271 |
| **A-Short** | 10 | **+0.82** | +$1,276 |
| B | 73 | −0.19 | −$1,890 |
| B-Short | 8 | −0.63 | −$987 |

By year (production, gate on):

| Year | P&L |
|---|---|
| 2024 | −$602 |
| 2025 | +$11 |
| 2026 | −$115 |

Reading:

- **The strategy as specified has no measurable edge over 2024–2026.**
  Mean R runs −0.02 to −0.14 across configurations. With σ ≈ 1R and
  53–152 trades, that is statistically indistinguishable from zero: not
  proven negative, certainly not positive. The live +$622 since
  September is within that noise.
- **The live-price stop gate (50b8a7a) is validated.** It improves
  every configuration: +$480 at production settings, +$1,848 with
  continuous indicators, and about +5 points of win rate.
- **Fixing the indicator bug alone would not make money.** It roughly
  doubles activity and exposure. ORB longs come in about breakeven; the
  small A-Short sample is strong.
- **Setup B is the weak link** in both modes (−0.12R to −0.19R).
- **Losing-streak pause:** the 3-losing-sessions pause blocked 12–66
  later entries per configuration.
- **Half-day risk didn't materialise:** no position would have been
  open at a half-day's 13:00 close in 3 years, and no entry was
  attempted after one. Production has no early-close handling, but
  this is low priority.

## Known fidelity gaps

- **IEX bars** contain IEX's own trades only, so 1-min highs and lows
  understate the full-market range by roughly 0.02–0.05% (checked on
  MU 11-13). TP and stop detection is close but not exact. Full-market
  (SIP) bars are available on the free tier if more precision is
  wanted.
- **Fill price** is the last 1-min close at the run, so threshold
  decisions (time stop, live gate) can flip on cents.
- **Weekly cap** uses equity 7 calendar days earlier, not Alpaca's 1W
  window.
- **Earnings dates** come from Yahoo (yfinance); production uses
  Finnhub.
- **FOMC dates for 2024–2025** are hardcoded in `scripts/day_replay.py`.

## Recommendations

1. **Keep the live-price gate** (deployed).
2. **Don't deploy the indicator fix on its own.** It's a genuine bug,
   but fixing it alone adds exposure without adding expectancy.
3. **Use the tool to rework the strategy before tuning live**, with
   2024–2025 for exploration and 2026 as a held-out check (to avoid
   fitting the noise). Candidate questions:
   - Setup B's rules (−0.19R);
   - ORB with the indicators fixed;
   - the time stop and SPY-VWAP exits (33 SPY-VWAP and 22 time-stop
     exits among the 152 continuous-mode, gate-off trades);
   - the dead-session threshold.
