"""Phase 11 — data layer for the day-trade replay (analysis only).

Downloads and caches the bars the replay needs, through the SAME fetcher
production uses (src.day_data.get_stock_bars: Alpaca IEX feed, raw
prices), so replayed signals see exactly what the watcher would have:

    1-minute bars  — per symbol, one gzip CSV per calendar month. The
                     5-minute bars the evaluators read are rebuilt from
                     these (verified identical to Alpaca's own 5-min IEX
                     bars, 2026-11-28: OHLCV diff 0 on three sampled
                     days), and fills/exits are simulated on them.
    daily bars     — per symbol, one file (regime SMA200 + overnight gap).

Usage:
    python scripts/day_replay_data.py --start 2023-12-01 --end 2026-11-27
        [--symbols NVDA,TSLA,...] [--cache-dir .day_replay_cache]

Resumable: completed months are never re-downloaded. Rate limits (429)
back off and retry; run ONE fetcher at a time (four parallel crypto
fetchers hit 429 on 2026-11-28).
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

ET = ZoneInfo("America/New_York")
DEFAULT_CACHE = Path(".day_replay_cache")


def _with_retry(fn, *args, attempts: int = 6, **kwargs):
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            msg = str(exc).lower()
            transient = ("too many" in msg or "429" in msg or "timeout" in msg
                         or "502" in msg or "503" in msg or "504" in msg
                         or "connection" in msg)
            if not transient or i == attempts - 1:
                raise
            wait = 15 * (i + 1)
            print(f"[data]   transient error ({exc}); retry in {wait}s",
                  flush=True)
            time.sleep(wait)


def _month_starts(start: date, end: date) -> list[date]:
    out, d = [], date(start.year, start.month, 1)
    while d <= end:
        out.append(d)
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return out


def _read_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, index_col=0)
    df.index = pd.to_datetime(df.index, utc=True)
    return df


def _covering_file(sym_dir: Path, month: date, need_until: date) -> Path | None:
    """A cached file of `month` that covers it through `need_until`: the
    complete-month file, else a partial `_to_YYYYMMDD` one ending late
    enough (any later end works — callers filter by date)."""
    full = sym_dir / f"1Min_{month:%Y-%m}.csv.gz"
    if full.exists():
        return full
    for p in sorted(sym_dir.glob(f"1Min_{month:%Y-%m}_to_*.csv.gz"), reverse=True):
        try:
            until = datetime.strptime(p.name.split("_to_")[1][:8], "%Y%m%d").date()
        except ValueError:
            continue
        if until >= need_until:
            return p
    return None


def minute_bars(symbol: str, start: date, end: date,
                cache_dir: Path = DEFAULT_CACHE,
                fetch: bool = True) -> pd.DataFrame:
    """All 1-minute IEX bars for `symbol` with ET date in [start, end].

    A month whose last day is before `end` is cached as complete; the
    month containing `end` is cached under a name carrying `end`, so a
    later, longer run fetches it again instead of reusing a partial file.
    """
    from src.day_data import get_stock_bars
    frames = []
    for m in _month_starts(start, end):
        nxt = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
        month_end = min(nxt - timedelta(days=1), end)
        complete = month_end == nxt - timedelta(days=1)
        tag = f"{m:%Y-%m}" if complete else f"{m:%Y-%m}_to_{end:%Y%m%d}"
        path = cache_dir / symbol / f"1Min_{tag}.csv.gz"
        found = _covering_file(cache_dir / symbol, m, month_end)
        if found is not None:
            frames.append(_read_csv(found))
            continue
        if not fetch:
            continue
        s = datetime(m.year, m.month, m.day, tzinfo=ET)
        e = datetime(month_end.year, month_end.month, month_end.day,
                     tzinfo=ET) + timedelta(days=1)
        df = _with_retry(get_stock_bars, symbol, "1Min", start=s, end=e)
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(path, compression="gzip")
        print(f"[data] {symbol} 1Min {tag}: {len(df)} bars", flush=True)
        frames.append(df)
    if not frames:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"],
                            index=pd.DatetimeIndex([], tz="UTC"))
    out = pd.concat(frames).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    et_dates = out.index.tz_convert(ET).date
    return out[(et_dates >= start) & (et_dates <= end)]


def daily_bars(symbol: str, start: date, end: date,
               cache_dir: Path = DEFAULT_CACHE,
               fetch: bool = True) -> pd.DataFrame:
    from src.day_data import get_stock_bars
    path = cache_dir / symbol / f"1Day_{start:%Y%m%d}_{end:%Y%m%d}.csv.gz"
    if path.exists():
        return _read_csv(path)
    if not fetch:
        raise FileNotFoundError(path)
    s = datetime(start.year, start.month, start.day, tzinfo=ET)
    e = datetime(end.year, end.month, end.day, tzinfo=ET) + timedelta(days=1)
    df = _with_retry(get_stock_bars, symbol, "1Day", start=s, end=e)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, compression="gzip")
    print(f"[data] {symbol} 1Day: {len(df)} bars", flush=True)
    return df


def main(argv=None) -> int:
    from src.universe import UNIVERSE
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--start", default="2023-12-01",
                   help="first ET date of minute data (replay start - ~30d)")
    p.add_argument("--end", required=True)
    p.add_argument("--daily-start", default="2022-10-01",
                   help="daily bars start (SPY SMA200 needs ~300 trading days)")
    p.add_argument("--symbols", default=",".join(UNIVERSE))
    p.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    a = p.parse_args(argv)
    load_dotenv()
    start, end = date.fromisoformat(a.start), date.fromisoformat(a.end)
    dstart = date.fromisoformat(a.daily_start)
    cache = Path(a.cache_dir)
    for sym in [s.strip() for s in a.symbols.split(",") if s.strip()]:
        daily_bars(sym, dstart, end, cache)
        minute_bars(sym, start, end, cache)
        print(f"[data] {sym} done", flush=True)
    print("[data] ALL DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
