"""Phase 11 — historical earnings dates for the day-trade replay.

Production's earnings blackout reads state/earnings.json, which only
holds UPCOMING dates (Finnhub, refreshed weekly), so a historical replay
needs the past dates from elsewhere. yfinance's earnings calendar goes
back ~5 years. Run in a throwaway environment (yfinance is NOT a project
dependency):

    uv run --with yfinance --with lxml python scripts/fetch_earnings_history.py \
        --out docs/phase11/earnings_history.json

Output: {"source": ..., "fetched_at": ..., "earnings": {SYM: [YYYY-MM-DD]}}
— the same per-symbol date-list shape as state/earnings.json, so the
replay can feed it to src.day_calendar.is_earnings_blackout unchanged.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.universe import STOCKS_WITH_EARNINGS


def main(argv=None) -> int:
    import yfinance as yf
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", required=True)
    p.add_argument("--limit", type=int, default=24,
                   help="quarters per symbol (24 ~ 6 years incl. upcoming)")
    a = p.parse_args(argv)
    out: dict[str, list[str]] = {}
    for sym in sorted(STOCKS_WITH_EARNINGS):
        for attempt in range(3):
            try:
                df = yf.Ticker(sym).get_earnings_dates(limit=a.limit)
                out[sym] = sorted({str(ts.date()) for ts in df.index})
                print(f"{sym}: {len(out[sym])} dates "
                      f"({out[sym][0]} .. {out[sym][-1]})", flush=True)
                break
            except Exception as exc:
                print(f"{sym}: attempt {attempt + 1} failed: {exc}",
                      flush=True)
                time.sleep(5)
        else:
            raise SystemExit(f"could not fetch earnings for {sym}")
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps({
        "source": "yfinance get_earnings_dates (Yahoo Finance)",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "earnings": out,
    }, indent=1))
    print(f"written {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
