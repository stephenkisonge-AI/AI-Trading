"""Day-trade universe — single source of truth.

The watcher (`src/day_watcher.py`), the trader (`src/day_trader.py`),
and the calendar refresh script (`scripts/refresh_day_calendars.py`)
all consume these constants. Adding or removing a symbol here is
sufficient — there's no other location to update.

ETFs are excluded from the earnings filter because they have no
quarterly earnings to gap on. Stocks must all be in `STOCKS_WITH_EARNINGS`
so the watcher can block them on report days.
"""
from __future__ import annotations


# Liquid, low-spread names with reliable intraday opening-range and
# VWAP behavior. Mega-caps + sector ETFs. No leveraged ETFs (slippage
# risk on 3x funds) and no small-caps (can't absorb $30K orders cleanly).
UNIVERSE: list[str] = [
    # Mega-cap tech (original universe)
    "NVDA", "TSLA", "AAPL", "AMZN", "GOOGL", "MSFT",
    # Tech additions
    "META", "NFLX",
    # Semiconductors
    "AMD", "AVGO", "MU",
    # Financials
    "JPM", "V",
    # Healthcare / pharma
    "LLY", "UNH",
    # Consumer / staples
    "WMT", "COST",
    # Energy
    "XOM",
    # Broad-market ETFs (ultra-liquid)
    "QQQ", "SPY",
    # Gold (uncorrelated to equity regime)
    "GLD",
]

# Symbols subject to the earnings-blackout filter. ETFs have no earnings.
ETFS: set[str] = {"QQQ", "SPY", "GLD"}
STOCKS_WITH_EARNINGS: set[str] = {s for s in UNIVERSE if s not in ETFS}

# Crypto swing universe (src/watcher.py + src/trader.py). Kept here so the
# two strands can tell their positions apart — they share one Alpaca paper
# account, and each strand must only count/manage its own symbols.
# DOGE/UNI/XTZ added 2026-07-19 after passing the Phase 8 replay gate
# (non-negative net expectancy at both fill bounds with the fee floor
# active — docs/PHASE8_UNIVERSE.md). 13 other candidates failed or had
# no signals; 11 more lack regime history and get rescreened later.
# LTC added 2026-11-28 by the Phase 10 rescreen of all 24 non-universe
# pairs over 2024-01-01..2026-11-28 — the only one passing the same gate
# (+0.51R net at both bounds, n=1: thin, like UNI/XTZ were).
# docs/PHASE10_REVIEW.md.
CRYPTO_SYMBOLS: list[str] = [
    "BTC/USD", "ETH/USD", "SOL/USD", "LINK/USD", "AVAX/USD",
    "DOGE/USD", "UNI/USD", "XTZ/USD", "LTC/USD",
]

# Alpaca returns crypto position/order symbols without the slash (BTCUSD).
CRYPTO_SYMBOLS_NO_SLASH: set[str] = {s.replace("/", "") for s in CRYPTO_SYMBOLS}
