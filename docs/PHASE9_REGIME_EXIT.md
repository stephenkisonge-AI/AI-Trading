# Phase 9 — Regime-Exit Rule Replay

Date: 2026-11-22. Window: **2024-01-01 → 2026-11-22** (includes the
Nov 2026 sell-off). Universe: the live 8 coins. Harness:
`scripts/phase6_replay.py --setup B --regime-exits label,confirmed`.
Raw results: `docs/phase9/regime_exit_results.json`.

## Question

In Nov 2026, 6 of 8 coins read `UNCLASSIFIED`: daily close 8–22% below
EMA200 while EMA50 was still above EMA200 (a sell-off out of an
uptrend, before the EMA50/200 cross). That combination has no label in
`Crypto Strategy.md`. Production exits a swing position only on the
`BEARISH` label, and treats `UNCLASSIFIED` as "unknown → hold". The
strategy doc's written hard exit is different: "daily close below
EMA 200 with confirmation candle". Would the written rule have changed
outcomes?

## Rules compared (same signals, same simulator)

- `label` — production: exit on `BEARISH`.
- `confirmed` — exit on `BEARISH` **or** the last 2 completed daily
  closes both below their EMA200.

## Result: identical

| | label | confirmed |
|---|---|---|
| Trades | 17 | 17 |
| Win rate | 52.9% | 52.9% |
| Mean R net (gross) | +0.48 (+0.67) | +0.48 (+0.67) |
| Total R net | +8.24 | +8.24 |
| Regime exits | 0 | 0 |

48,631 scans, 22 signals, 17 sequential-book trades. Exit mix (both
rules): 17 stop exits (including post-TP1 breakeven/trail stops), 9 TP1,
8 TP2.

## Why: the stop always comes first

Setup B enters only in `BULLISH` (close above EMA200), and the fee floor
requires the structural stop to sit ≥2% below entry, near the breakout
level. Across the 17 trades:

- stop distance below entry: 2.0% – **6.1%** max
- EMA200 distance below entry: **8.0%** min, 36% median
- longest trade: 153 h (6.4 days)

Every trade reaches its stop or target ladder within days, long before
price could post two daily closes below EMA200. Under the current entry
and stop rules, the regime exit cannot be reached with either definition.

## Decision

No change to the production exit logic: it would add complexity with no
measured effect. The doc/code mismatch is real but has no effect under
Setup B's geometry. **Revisit this replay if** stops get materially
wider or holding periods longer, e.g. if a reworked Setup A returns.
