"""Phase 12 — day-strategy rework experiments on the replay (analysis only).

Protocol (fixed BEFORE any variant was run, 2026-11-29):
  * exploration window 2024-01-02 .. 2025-12-31 — every variant is
    compared here, and only here, to pick a finalist;
  * holdout window 2026-01-02 .. 2026-11-27 — run once, for the chosen
    finalist(s) only (`--phase holdout --variants ...`), to check the
    exploration result is not noise-fitting;
  * baseline = continuous indicators (the today-only EMA/ATR bug fixed,
    otherwise Setup A cannot fire) + the live stop-distance gate;
  * every variant is ONE change with a stated reason (see VARIANTS).

Usage:
    python scripts/day_rework.py --phase explore [--workers 6]
    python scripts/day_rework.py --phase holdout --variants orb_only
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from dotenv import load_dotenv

EXPLORE = (date(2024, 1, 2), date(2025, 12, 31))
HOLDOUT = (date(2026, 1, 2), date(2026, 11, 27))
END_ALL = date(2026, 11, 27)

# name -> (signal-affecting overrides [src.day_strategy.*],
#          simulation overrides [src.day_trader.*], ReplayConfig kwargs, reason)
VARIANTS = {
    "baseline": ({}, {}, {}, "fixed indicators + live gate (reference)"),
    "orb_only": ({"src.day_strategy._SETUP_B_WINDOWS": "()"}, {}, {},
                 "Setup B/B-Short off: B negative in every time/stop bucket"),
    "b_rvol_1.5": ({"src.day_strategy._SETUP_B_BAR_RVOL_MIN": "1.5"}, {}, {},
                   "B reclaim candle needs bar-RVOL >= 1.5x (was 1.0x)"),
    "b_buffer_0.5atr": ({"src.day_strategy._SETUP_B_STOP_BUFFER_ATR": "0.5"}, {}, {},
                        "B stop 0.5 ATR below the VWAP touch (was 0.25)"),
    "tp2_1.5r": ({}, {}, {"tp2_r": 1.5},
                 "TP2 at 1.5R (was 2R): only 4/82 trades reached 2R"),
    "time_stop_60": ({}, {"src.day_trader._TIME_STOP_MINUTES": "60"}, {},
                     "time stop after 60 min (was 30)"),
}


def _signals(strategy_overrides: dict, args, days_all) -> list[dict]:
    """Signals over the FULL window for these strategy overrides (cached)."""
    import day_replay as runner
    raw = [f"{k}={v}" for k, v in strategy_overrides.items()]
    suffix = runner.overrides_suffix(runner.parse_overrides(raw))
    path = ROOT / "docs/phase11" / f"signals_continuous{suffix}.json"
    if path.exists():
        return json.loads(path.read_text())

    class A:  # the runner's build_signals reads these attributes
        pass
    a = A()
    a.cache_dir, a.earnings, a.end = args.cache_dir, args.earnings, END_ALL.isoformat()
    a.workers, a.set = args.workers, raw
    sigs = runner.build_signals("continuous", days_all, a)
    path.write_text(json.dumps(sigs, indent=0))
    return sigs


def _book(name: str, window, sigs, cal, bars):
    import src.day_replay as dr
    import day_replay as runner
    strat, sim, cfg_kw, _ = VARIANTS[name]
    dr.apply_overrides(runner.parse_overrides([f"{k}={v}" for k, v in {**strat, **sim}.items()]))
    try:
        days = sorted(d for d in cal if window[0] <= d <= window[1])
        lo, hi = window[0].isoformat(), window[1].isoformat()
        in_win = [s for s in sigs if lo <= s["day"] <= hi]
        out = {}
        for fill in ("conservative", "optimistic"):
            cfg = dr.ReplayConfig(live_stop_gate=True, fill_model=fill, **cfg_kw)
            b = dr.simulate(in_win, days, bars.m1_for, bars.spy5_for, cfg,
                            close_for=lambda d: cal[d][1])
            out[fill] = {"summary": dr.summarize(b["trades"]), "skips": b["skips"],
                         "trades": b["trades"] if fill == "conservative" else None}
        return out, len(days)
    finally:
        # restore baseline constants for the next variant
        dr.apply_overrides(_BASELINE_CONSTANTS)


_BASELINE_CONSTANTS: dict = {}


def main(argv=None) -> int:
    global _BASELINE_CONSTANTS
    import importlib
    import src.day_replay as dr  # noqa: F401
    import day_replay as runner
    from src.universe import UNIVERSE
    runner.UNIVERSE_ORDER = {s: i for i, s in enumerate(UNIVERSE)}
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--phase", choices=("explore", "holdout"), required=True)
    p.add_argument("--variants", default=",".join(VARIANTS))
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--cache-dir", default=".day_replay_cache")
    p.add_argument("--earnings", default="docs/phase11/earnings_history.json")
    args = p.parse_args(argv)
    load_dotenv()
    names = [n.strip() for n in args.variants.split(",") if n.strip()]
    if args.phase == "holdout" and len(names) > 2:
        raise SystemExit("holdout is for the chosen finalist(s) only — pass --variants")
    # remember every constant any variant touches, to restore between runs
    for strat, sim, _, _ in VARIANTS.values():
        for k in {**strat, **sim}:
            mod, _, attr = k.rpartition(".")
            _BASELINE_CONSTANTS[k] = getattr(importlib.import_module(mod), attr)

    cal = runner.exchange_calendar(date(2024, 1, 2), END_ALL, Path(args.cache_dir))
    days_all = sorted(d for d in cal if date(2024, 1, 2) <= d <= END_ALL)
    bars = runner.Bars(Path(args.cache_dir), cal, END_ALL)
    window = EXPLORE if args.phase == "explore" else HOLDOUT
    out_path = ROOT / "docs/phase12" / f"rework_{args.phase}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    results = json.loads(out_path.read_text()) if out_path.exists() else {}
    for name in names:
        strat, sim, cfg_kw, reason = VARIANTS[name]
        sigs = _signals(strat, args, days_all)
        res, n_days = _book(name, window, sigs, cal, bars)
        results[name] = {"reason": reason, "window": [str(window[0]), str(window[1])],
                         "sessions": n_days, **res}
        s, so = res["conservative"]["summary"], res["optimistic"]["summary"]
        wk = n_days / 5.0
        if s.get("n"):
            by = ", ".join(f"{k}:{v['n']}/{v['mean_r']:+.2f}R" for k, v in sorted(s["by_setup"].items()))
            print(f"[{args.phase}] {name:16} n={s['n']:3} ({s['n']/wk:.2f}/wk) win={s['win_rate']*100:4.1f}% "
                  f"meanR={s['mean_r']:+.3f} (opt {so['mean_r']:+.3f}) P&L=${s['total_pnl']:>9,.0f} "
                  f"maxDD={s['max_drawdown_pct']:.2f}% [{by}]", flush=True)
        else:
            print(f"[{args.phase}] {name:16} no trades", flush=True)
        out_path.write_text(json.dumps(results, indent=1, default=str))
    print(f"[{args.phase}] written {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
