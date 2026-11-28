"""Phase 11 — day-trade replay runner (analysis only; places no orders).

Usage:
    python scripts/day_replay.py --start 2024-01-02 --end 2026-11-27
        [--modes production,continuous] [--workers 6]
        [--cache-dir .day_replay_cache] [--out-dir docs/phase11]
        [--rebuild-signals]

Needs the bar cache filled by scripts/day_replay_data.py (same --end)
and docs/phase11/earnings_history.json from
scripts/fetch_earnings_history.py.

Steps:
  1. Exchange calendar, so half days (13:00 close) are known.
  2. Signals for each indicator mode, in parallel by month. Each worker
     rebuilds the production frames for every symbol-day; the results
     are cached as signals_<mode>.json.
  3. The portfolio book for each mode x {live stop gate on/off} x
     {conservative, optimistic fills}.
  4. results.json, a printed summary, and, if docs/phase11/
     live_trades.json exists, a signal-by-signal comparison with the
     real trades.
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pandas as pd
from dotenv import load_dotenv

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
DAILY_START = date(2022, 10, 1)

# FOMC decision days before the production calendar's coverage (which
# starts 2026-01). 14:00 ET, second day of each meeting; the 8:30 ET
# releases (CPI/NFP/PCE/GDP) cannot reach the 09:45+ scan ticks through
# a +-30 min halo, so only FOMC matters for the replay window.
FOMC_HISTORY = [
    date(2024, 1, 31), date(2024, 3, 20), date(2024, 5, 1), date(2024, 6, 12),
    date(2024, 7, 31), date(2024, 9, 18), date(2024, 11, 7), date(2024, 12, 18),
    date(2025, 1, 29), date(2025, 3, 19), date(2025, 5, 7), date(2025, 6, 18),
    date(2025, 7, 30), date(2025, 9, 17), date(2025, 10, 29), date(2025, 12, 10),
]


# --------------------------------------------------------------------- inputs

def econ_payload():
    from types import SimpleNamespace
    from econ_calendar_data import ECON_CALENDAR
    events = [("FOMC", datetime.combine(d, time(14, 0), tzinfo=ET).astimezone(UTC))
              for d in FOMC_HISTORY]
    for e in ECON_CALENDAR:
        ts = datetime.fromisoformat(e["datetime_et"]).astimezone(UTC)
        events.append((e["name"], ts))
    return SimpleNamespace(events=sorted(events, key=lambda x: x[1]))


def earnings_payload(path: Path):
    from src.day_calendar import EarningsPayload
    raw = json.loads(path.read_text())
    return EarningsPayload(
        refreshed_at=datetime.now(UTC), source=raw["source"],
        earnings={s: [date.fromisoformat(d) for d in ds]
                  for s, ds in raw["earnings"].items()})


def exchange_calendar(start: date, end: date, cache_dir: Path) -> dict:
    """{date: (open_et, close_et)} from Alpaca's trading calendar."""
    path = cache_dir / f"calendar_{start:%Y%m%d}_{end:%Y%m%d}.json"
    if not path.exists():
        from alpaca.trading.requests import GetCalendarRequest
        from src.data import get_client
        cal = get_client().get_calendar(GetCalendarRequest(start=start, end=end))
        rows = {}
        for c in cal:
            o, cl = c.open, c.close
            o = o if o.tzinfo else o.replace(tzinfo=ET)
            cl = cl if cl.tzinfo else cl.replace(tzinfo=ET)
            rows[c.date.isoformat()] = [o.isoformat(), cl.isoformat()]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows))
    raw = json.loads(path.read_text())
    return {date.fromisoformat(k): (datetime.fromisoformat(v[0]),
                                    datetime.fromisoformat(v[1]))
            for k, v in raw.items()}


# ------------------------------------------------------------------ overrides

def parse_overrides(items: list[str]) -> dict:
    """["src.day_strategy._DEAD_SESSION_RVOL_MAX=0.5", ...] -> {name: value}.
    Values are Python literals; for a datetime.time constant, "HH:MM"."""
    import ast
    import importlib
    out = {}
    for item in items or []:
        name, _, raw = item.partition("=")
        mod_name, _, attr = name.rpartition(".")
        current = getattr(importlib.import_module(mod_name), attr)
        if isinstance(current, time):
            value = time.fromisoformat(raw.strip().strip("'\""))
        else:
            value = ast.literal_eval(raw)
        out[name] = value
    return out


def overrides_suffix(overrides: dict) -> str:
    if not overrides:
        return ""
    import hashlib
    key = json.dumps({k: str(v) for k, v in sorted(overrides.items())})
    return "_" + hashlib.sha1(key.encode()).hexdigest()[:8]


# -------------------------------------------------------------------- signals

def _month_job(job: dict) -> list[dict]:
    from day_replay_data import daily_bars, minute_bars
    import src.day_replay as dr
    from src.universe import UNIVERSE
    dr.apply_overrides(parse_overrides(job.get("overrides_raw") or []))
    cache = Path(job["cache_dir"])
    first = date.fromisoformat(job["days"][0])
    last = date.fromisoformat(job["days"][-1])
    end_all = date.fromisoformat(job["end"])
    m5, daily = {}, {}
    for sym in UNIVERSE:
        m1 = minute_bars(sym, first - timedelta(days=31), last, cache, fetch=False)
        if len(m1):
            m5[sym] = dr.to_5min(m1)
        try:
            daily[sym] = daily_bars(sym, DAILY_START, end_all, cache, fetch=False)
        except FileNotFoundError:
            pass
    return dr.generate_signals(
        [date.fromisoformat(d) for d in job["days"]], m5, daily,
        earnings_payload(Path(job["earnings"])), econ_payload(), job["mode"])


def build_signals(mode: str, days: list[date], args) -> list[dict]:
    by_month: dict[str, list[str]] = {}
    for d in days:
        by_month.setdefault(f"{d:%Y-%m}", []).append(d.isoformat())
    jobs = [{"mode": mode, "days": ds, "cache_dir": args.cache_dir,
             "earnings": args.earnings, "end": args.end,
             "overrides_raw": args.set}
            for ds in by_month.values()]
    sigs: list[dict] = []
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(_month_job, j): j["days"][0][:7] for j in jobs}
        for f in as_completed(futs):
            got = f.result()
            sigs.extend(got)
            print(f"[replay] {mode}: {futs[f]} -> {len(got)} signals", flush=True)
    return sorted(sigs, key=lambda s: (s["boundary"], UNIVERSE_ORDER[s["symbol"]]))


# ----------------------------------------------------------------------- book

class Bars:
    """Lazy month-cached regular-session bars for the simulator."""

    def __init__(self, cache_dir: Path, calendar: dict, end: date):
        self.cache_dir, self.calendar, self.end = cache_dir, calendar, end
        self._month: dict = {}
        self._spy5: dict = {}

    def m1_for(self, sym: str, day: date) -> pd.DataFrame:
        from day_replay_data import minute_bars
        key = (sym, day.year, day.month)
        if key not in self._month:
            m0 = date(day.year, day.month, 1)
            m_end = date(day.year + (day.month == 12), day.month % 12 + 1, 1) - timedelta(days=1)
            df = minute_bars(sym, m0, min(m_end, self.end), self.cache_dir, fetch=False)
            self._month[key] = df
        df = self._month[key]
        if day not in self.calendar or len(df) == 0:
            return df.iloc[0:0]
        o, c = self.calendar[day]
        i0 = df.index.searchsorted(pd.Timestamp(o), side="left")
        i1 = df.index.searchsorted(pd.Timestamp(c), side="left")
        return df.iloc[i0:i1]

    def spy5_for(self, day: date) -> pd.DataFrame:
        if day not in self._spy5:
            import src.day_replay as dr
            from src.day_indicators import session_vwap
            m5 = dr.to_5min(self.m1_for("SPY", day))
            m5["vwap"] = session_vwap(m5) if len(m5) else []
            self._spy5[day] = m5
        return self._spy5[day]


# ------------------------------------------------------------------- reports

def weeks(days: list[date]) -> float:
    return max(1.0, (days[-1] - days[0]).days / 7.0)


def print_summary(key: str, s: dict, n_weeks: float, extra: dict) -> None:
    if s.get("n", 0) == 0:
        print(f"{key:42} no trades  skips={extra['skips']}")
        return
    by = ", ".join(f"{k}:{v['n']}/{v['mean_r']:+.2f}R" for k, v in sorted(s["by_setup"].items()))
    print(f"{key:42} n={s['n']:4} ({s['n'] / n_weeks:.2f}/wk) win={s['win_rate'] * 100:4.1f}% "
          f"meanR={s['mean_r']:+.3f} P&L=${s['total_pnl']:>10,.2f} maxDD={s['max_drawdown_pct']:.2f}% "
          f"[{by}]")


def compare_live(signals: list[dict], book: dict, live_path: Path) -> list[dict]:
    live = json.loads(live_path.read_text())
    by_sig = {(s["symbol"], s["signal_bar_ts"]): s for s in signals}
    trades = {(t["symbol"], t["signal_bar_ts"]): t for t in book["trades"]}
    rows = []
    for lt in live:
        k = (lt["symbol"], pd.Timestamp(lt["signal_bar_ts"]).isoformat())
        s, t = by_sig.get(k), trades.get(k)
        rows.append({"symbol": lt["symbol"], "setup": lt["setup"],
                     "signal_bar_ts": lt["signal_bar_ts"],
                     "replay_signal": s is not None,
                     "live_fill": lt["fill_px"], "replay_fill": t and t["entry_px"],
                     "live_pnl": lt["pnl"], "replay_pnl": t and t["pnl"],
                     "live_exits": lt["exits"], "replay_exits": t and t["exit_reasons"]})
    return rows


# ----------------------------------------------------------------------- main

def main(argv=None) -> int:
    global UNIVERSE_ORDER
    import src.day_replay as dr
    from src.universe import UNIVERSE
    UNIVERSE_ORDER = {s: i for i, s in enumerate(UNIVERSE)}

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--start", default="2024-01-02")
    p.add_argument("--end", required=True)
    p.add_argument("--modes", default="production,continuous")
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--cache-dir", default=".day_replay_cache")
    p.add_argument("--out-dir", default="docs/phase11")
    p.add_argument("--earnings", default="docs/phase11/earnings_history.json")
    p.add_argument("--rebuild-signals", action="store_true")
    p.add_argument("--set", action="append", default=[], metavar="MODULE.NAME=VALUE",
                   help="override a strategy/risk constant for this run, e.g. "
                        "src.day_strategy._DEAD_SESSION_RVOL_MAX=0.5 (repeatable)")
    args = p.parse_args(argv)
    load_dotenv()
    overrides = parse_overrides(args.set)
    dr.apply_overrides(overrides)
    suffix = overrides_suffix(overrides)
    if overrides:
        print(f"[replay] overrides {overrides} -> files suffixed {suffix}")
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cal = exchange_calendar(start, end, Path(args.cache_dir))
    days = sorted(d for d in cal if start <= d <= end)
    half_days = [d.isoformat() for d in days if cal[d][1].astimezone(ET).time() < time(16, 0)]
    print(f"[replay] {len(days)} sessions {days[0]}..{days[-1]}; half days: {half_days}")

    bars = Bars(Path(args.cache_dir), cal, end)
    results = {"start": args.start, "end": args.end, "sessions": len(days),
               "half_days": half_days, "overrides": {k: str(v) for k, v in overrides.items()},
               "configs": {}}
    for mode in [m.strip() for m in args.modes.split(",") if m.strip()]:
        sig_path = out / f"signals_{mode}{suffix}.json"
        if sig_path.exists() and not args.rebuild_signals:
            sigs = json.loads(sig_path.read_text())
        else:
            sigs = build_signals(mode, days, args)
            sig_path.write_text(json.dumps(sigs, indent=0))
        print(f"[replay] {mode}: {len(sigs)} qualified setups "
              f"({sum(s['setup'].startswith('A') for s in sigs)} ORB A/AS)")
        for gate in (False, True):
            for fill in ("conservative", "optimistic"):
                cfg = dr.ReplayConfig(live_stop_gate=gate, fill_model=fill)
                book = dr.simulate(sigs, days, bars.m1_for, bars.spy5_for, cfg,
                                   close_for=lambda d: cal[d][1])
                key = f"{mode}|gate={'on' if gate else 'off'}|{fill}"
                summ = dr.summarize(book["trades"])
                results["configs"][key] = {"summary": summ, "skips": book["skips"],
                                           "counters": book["counters"],
                                           "final_equity": book["final_equity"]}
                if fill == "conservative":
                    results["configs"][key]["trades"] = book["trades"]
                print_summary(key, summ, weeks(days), book)
                live = Path(args.out_dir) / "live_trades.json"
                if mode == "production" and not gate and fill == "conservative" and live.exists():
                    results["live_comparison"] = compare_live(sigs, book, live)
    res_path = out / f"results{suffix}.json"
    res_path.write_text(json.dumps(results, indent=1, default=str))
    if "live_comparison" in results:
        print("\n[replay] live vs replay (production indicators, gate off — as traded):")
        for r in results["live_comparison"]:
            print(f"  {r['symbol']:6}{r['setup']:3} {r['signal_bar_ts'][:16]} "
                  f"signal={'Y' if r['replay_signal'] else 'N'} "
                  f"fill live={r['live_fill']:.2f} replay={r['replay_fill'] or 0:.2f} "
                  f"pnl live={r['live_pnl']} replay={r['replay_pnl']} "
                  f"exits live={r['live_exits']} replay={r['replay_exits']}")
    print(f"\n[replay] written {res_path}")
    return 0


UNIVERSE_ORDER: dict = {}

if __name__ == "__main__":
    sys.exit(main())
