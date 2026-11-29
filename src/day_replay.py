"""Phase 11 — historical replay of the equity day-trade strand.

Analysis only: nothing in production imports this module.

Signals — the production code, fed the production frames
--------------------------------------------------------
Every 5-minute scan tick the watcher runs (boundaries 09:45-15:55 ET; the
run itself lands ~1 minute after the boundary, see LATENCY) is replayed
with the PRODUCTION evaluators (src.day_strategy) and helpers, given
exactly the frames run_intraday_scan builds:

  * 5-min bars rebuilt from IEX 1-minute bars (identical to Alpaca's own
    5-min IEX bars — verified 2026-11-28);
  * today's closed bars since 09:30, plus a history window. Production
    asks for `now - 30 days`; for the bar being evaluated that is the
    same set of days as the 29 prior calendar days used here
    (`history_window`), so bar-RVOL and session-RVOL match;
  * indicators from day_watcher._add_5min_indicators, computed ONCE per
    symbol-day and sliced per tick. Exact, because every indicator is
    causal; tests/test_day_replay.py checks it against _scan_candidate
    tick by tick;
  * SPY daily regime, overnight gap, the dead-session filter, the
    earnings blackout, the econ blackout and pick_winner — all the
    production functions.

Two shortcuts, both exact for qualification: a setup is not evaluated
outside its own time window or when its C1 regime/intraday rule cannot
pass (it could not qualify), and dead-session symbols are skipped
(production returns before evaluating them).

indicator_mode="continuous" swaps in EMA9/EMA20/ATR14 carried across
sessions (regular-session history bars + today). This is the candidate
fix for the production computation, which runs those indicators on
TODAY's bars only: EMA20 is NaN until the 11:05 bar, so Setup A (window
09:45-10:30) can never qualify and Setup B's morning window effectively
starts at 11:10.

Execution and management — 1-minute bars
----------------------------------------
  * Entry: market order at the run time (boundary + 1 min), filled at
    the last 1-minute close before it, plus slippage. Sizing, shares and
    the excess-actual-risk flatten are production's
    (compute_position_size, _dt._ACTUAL_RISK_TOLERANCE).
  * Exits rest at the "broker" as production places them: two OCO
    halves (TP1 +1R and TP2 +2R limits, shared stop-market). They are
    checked on every 1-minute bar after the fill:
      - stops fill at the trigger (or at the open on a gap through it),
        plus slippage;
      - limit TPs need price to trade THROUGH the level in the
        conservative model, or merely touch it in the optimistic one;
      - when the stop and a TP hit in the same bar, the stop wins in
        the conservative model and the TP in the optimistic one.
  * Management runs at each run time, in production's order:
      1. 15:55 hard close;
      2. SPY-VWAP break (production's _spy_broke_vwap_after);
      3. after TP1, move the stop to breakeven (at the NEXT run, as
         production does);
      4. 30-minute time stop below +0.25R.
    Market exits fill at the last 1-minute close plus slippage.
  * Entry gates, in production's order:
      - sizing;
      - shorts switch;
      - expectancy breaker;
      - 2-loss session stop and 3-losing-session pause;
      - one position at a time;
      - 3 entries per session;
      - -1.5% daily and -4% weekly loss caps;
      - the live stop-distance re-check (togglable).
    The IEX spread gate cannot be replayed (no historical quotes) and
    is treated as passing.

Known fidelity gaps (documented, accepted):
  * Fill latency is modelled as exactly 1 minute; real runs land 50-70 s
    after the boundary.
  * The weekly loss cap uses equity 7 calendar days ago, not Alpaca's
    1W portfolio-history window.
  * Early-close (half-day) sessions: production has no early-close
    handling. The replay closes such a position at the session's last
    bar and flags it "half_day_close", and counts entries production
    would have attempted after the close (`after_close_attempts`);
    neither happens in the real broker the same way.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Callable, Iterable, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import src.day_strategy as _ds
import src.day_trader as _dt
from src.day_calendar import is_earnings_blackout, is_econ_blackout
from src.day_indicators import bar_rvol, session_rvol, session_vwap
from src.day_strategy import (
    classify_intraday_character,
    classify_regime,
    evaluate_setup_a,
    evaluate_setup_a_short,
    evaluate_setup_b,
    evaluate_setup_b_short,
    pick_winner,
)
from src.day_trader import (
    _breakeven_stop_price,
    _spy_broke_vwap_after,
    compute_position_size,
)
from src.day_watcher import _add_5min_indicators, _overnight_gap_pct
from src.indicators import atr, ema
from src.universe import STOCKS_WITH_EARNINGS, UNIVERSE

# Strategy / risk constants are read from their modules AT CALL TIME
# (`_ds.X`, `_dt.X`), never copied at import, so an experiment can
# override any of them — scripts/day_replay.py --set
# src.day_strategy._DEAD_SESSION_RVOL_MAX=0.5 — and the evaluators, the
# sizing and this simulator all see the same value.


def apply_overrides(overrides: dict[str, object]) -> None:
    """{"src.day_strategy._NAME": value, ...} -> setattr on the module.
    Unknown names raise, so a typo can't silently run the baseline."""
    import importlib
    for dotted, value in overrides.items():
        mod_name, _, attr = dotted.rpartition(".")
        mod = importlib.import_module(mod_name)
        if not hasattr(mod, attr):
            raise AttributeError(f"{mod_name} has no attribute {attr!r}")
        setattr(mod, attr, value)

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
LATENCY = timedelta(minutes=1)
BAR5 = timedelta(minutes=5)
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)
FIRST_TICK = time(9, 45)
LAST_TICK = time(15, 55)
_NOT_EVALUATED = {"qualified": False}


# =========================================================================
# Bars
# =========================================================================

def to_5min(m1: pd.DataFrame) -> pd.DataFrame:
    """Alpaca-equivalent 5-min bars from 1-min bars (bucket START label)."""
    if len(m1) == 0:
        return m1.copy()
    agg = m1.resample("5min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last",
         "volume": "sum"})
    return agg.dropna(subset=["open"])


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET)


def _between(df: pd.DataFrame, start: datetime, end: datetime) -> pd.DataFrame:
    """Rows with start <= index < end (index sorted, tz-aware)."""
    if len(df) == 0:
        return df
    i0 = df.index.searchsorted(pd.Timestamp(start), side="left")
    i1 = df.index.searchsorted(pd.Timestamp(end), side="left")
    return df.iloc[i0:i1]


def regular_session(df: pd.DataFrame) -> pd.DataFrame:
    if len(df) == 0:
        return df
    t = df.index.tz_convert(ET).time
    mask = np.array([SESSION_OPEN <= x < SESSION_CLOSE for x in t])
    return df[mask]


def history_window(day: date) -> tuple[datetime, datetime]:
    """[day-29 00:00 ET, day 09:30 ET) — see the module docstring."""
    return _et(day - timedelta(days=29), time(0)), _et(day, SESSION_OPEN)


# =========================================================================
# Indicators
# =========================================================================

def add_indicators_continuous(today5: pd.DataFrame,
                              hist5: pd.DataFrame) -> pd.DataFrame:
    """Like day_watcher._add_5min_indicators, but EMA9/EMA20/ATR14 run
    over the regular-session history bars + today (a chart's view), so
    they exist from the first bar of the session. VWAP stays
    session-anchored, bar-RVOL unchanged."""
    out = today5.copy()
    both = pd.concat([regular_session(hist5), today5])
    out["vwap"] = session_vwap(out)
    out["ema9"] = ema(both["close"], 9).iloc[-len(today5):].to_numpy()
    out["ema20"] = ema(both["close"], 20).iloc[-len(today5):].to_numpy()
    out["atr14"] = atr(both, 14).iloc[-len(today5):].to_numpy()
    out["bar_rvol"] = bar_rvol(out, hist5)
    return out


def add_indicators_today_only(today5: pd.DataFrame,
                              hist5: pd.DataFrame) -> pd.DataFrame:
    """The PRE-2026-11-29 production computation, kept for comparison:
    EMA9/EMA20/ATR14 on today's bars only (EMA20 NaN until 11:05)."""
    out = today5.copy()
    out["vwap"] = session_vwap(out)
    out["ema9"] = ema(out["close"], 9)
    out["ema20"] = ema(out["close"], 20)
    out["atr14"] = atr(out, 14)
    out["bar_rvol"] = bar_rvol(out, hist5)
    return out


def add_indicators(today5: pd.DataFrame, hist5: pd.DataFrame,
                   mode: str) -> pd.DataFrame:
    """production — whatever day_watcher._add_5min_indicators does now
    (continuous since 2026-11-29); today_only — the old computation;
    continuous — the Phase 11 research version (full history warm-up;
    equal to production to ~1e-9)."""
    if mode == "production":
        return _add_5min_indicators(today5, hist5)
    if mode == "today_only":
        return add_indicators_today_only(today5, hist5)
    if mode == "continuous":
        return add_indicators_continuous(today5, hist5)
    raise ValueError(f"unknown indicator_mode {mode!r}")


# =========================================================================
# Per symbol-day frames
# =========================================================================

@dataclass
class SymbolDay:
    symbol: str
    day: date
    ind5: pd.DataFrame        # today's 5-min bars (since 09:30) + indicators
    s_rvol: pd.Series         # session RVOL per bar
    gap_pct: float
    earnings_blackout: bool


def build_symbol_day(symbol: str, day: date, m5: pd.DataFrame,
                     daily: pd.DataFrame, earnings_payload,
                     mode: str) -> Optional[SymbolDay]:
    """Frames for one symbol-day, or None when it has no bars today.

    `m5` holds ALL-hours 5-min bars (production's history pull includes
    extended hours). Today's frame starts at 09:30 like production's
    `start=today_start_utc` pull and runs to the end of the day; each
    tick slices its closed bars from it.
    """
    open_ = _et(day, SESSION_OPEN)
    today5 = _between(m5, open_, _et(day + timedelta(days=1), time(0)))
    if len(today5) == 0:
        return None
    h0, h1 = history_window(day)
    hist5 = _between(m5, h0, h1)
    ind = add_indicators(today5, hist5, mode)
    s_rvol = session_rvol(today5, hist5)
    # cand_daily: production pulls 1Day bars from now-5d and drops today.
    prior = _between(daily, _et(day - timedelta(days=5), time(0)), _et(day, time(0)))
    gap = _overnight_gap_pct(prior, today5)
    blk = (symbol in STOCKS_WITH_EARNINGS and earnings_payload is not None
           and is_earnings_blackout(symbol, day, earnings_payload))
    return SymbolDay(symbol, day, ind, s_rvol, gap, blk)


def spy_daily_for(day: date, spy_daily: pd.DataFrame) -> pd.DataFrame:
    """Production: SPY 1Day from now-400d, today's partial bar dropped."""
    return _between(spy_daily, _et(day - timedelta(days=400), time(0)),
                    _et(day, time(0)))


# =========================================================================
# Signal generation
# =========================================================================

def tick_boundaries(day: date) -> list[datetime]:
    out, t = [], _et(day, FIRST_TICK)
    end = _et(day, LAST_TICK)
    while t <= end:
        out.append(t)
        t += BAR5
    return out


def _in(t: time, start: time, end: time) -> bool:
    return start <= t < end


def evaluate_tick(boundary: datetime, days: dict[str, SymbolDay],
                  spy_daily_df: pd.DataFrame, econ_payload=None,
                  prune: bool = True) -> list[dict]:
    """Qualified setups at one scan tick, in UNIVERSE order (production's
    scan order). Each item: {"symbol", "result"} where result is the
    production evaluator's dict (pick_winner's choice)."""
    run = boundary + LATENCY
    run_t = run.astimezone(ET).time()
    if econ_payload is not None and is_econ_blackout(run, econ_payload)[0]:
        return []
    spy = days.get("SPY")
    if spy is None:
        return []
    closed_upto = pd.Timestamp(boundary - BAR5)
    spy5 = spy.ind5.loc[:closed_upto]
    regime = classify_regime(spy_daily_df)
    intraday = classify_intraday_character(spy5)
    in_a = _in(run_t, _ds._SETUP_A_WINDOW_START, _ds._SETUP_A_WINDOW_END)
    in_b = any(_in(run_t, s, e) for s, e in _ds._SETUP_B_WINDOWS)
    if prune:
        ok = {
            "A": in_a and regime in ("BULLISH", "IMPROVING")
                 and intraday in ("BULLISH", "MIXED"),
            "B": in_b and _ds.SETUP_B_ENABLED and regime == "BULLISH"
                 and intraday == "BULLISH",
            "AS": in_a and regime == "BEARISH"
                  and intraday in ("BEARISH", "MIXED"),
            "BS": in_b and _ds.SETUP_B_ENABLED and regime == "BEARISH"
                  and intraday == "BEARISH",
        }
        if not any(ok.values()):
            return []
    else:
        ok = dict.fromkeys(("A", "B", "AS", "BS"), True)
    out = []
    for sym in UNIVERSE:
        sd = days.get(sym)
        if sd is None or sd.earnings_blackout:
            continue          # production: not in the eligible list
        res = evaluate_symbol(sd, boundary, spy5, spy_daily_df, ok)
        if res is None:
            continue
        winner = pick_winner(res["A"], res["B"]) or pick_winner(res["AS"], res["BS"])
        if winner is not None:
            out.append({"symbol": sym, "result": winner})
    return out


_EVALUATORS = {"A": evaluate_setup_a, "B": evaluate_setup_b,
               "AS": evaluate_setup_a_short, "BS": evaluate_setup_b_short}


def evaluate_symbol(sd: SymbolDay, boundary: datetime, spy5: pd.DataFrame,
                    spy_daily_df: pd.DataFrame,
                    ok: Optional[dict] = None) -> Optional[dict]:
    """The four production evaluator results for one symbol at one tick
    ({"A","B","AS","BS"} -> result dict), or None when production would
    not evaluate it (no bars yet / dead session). `ok` names the setups
    to evaluate; the rest get a not-qualified stub."""
    closed_upto = pd.Timestamp(boundary - BAR5)
    cand = sd.ind5.loc[:closed_upto]
    if len(cand) == 0:
        return None
    sr = sd.s_rvol.loc[:closed_upto]
    # Production's dead-session check in _scan_candidate hardcodes 0.7;
    # the replay reads the strategy constant it documents (same value)
    # so the threshold can be varied in experiments.
    if len(sr) and pd.notna(sr.iloc[-1]) and float(sr.iloc[-1]) < _ds._DEAD_SESSION_RVOL_MAX:
        return None           # production: dead_session, not evaluated
    ok = ok or dict.fromkeys(_EVALUATORS, True)
    common = dict(symbol=sd.symbol, now_et=(boundary + LATENCY).astimezone(ET),
                  spy_daily_df=spy_daily_df, spy_5min_df=spy5,
                  cand_5min_df=cand, has_position=False,
                  in_earnings_blackout=sd.earnings_blackout,
                  overnight_gap_pct=sd.gap_pct)
    return {k: (fn(**common) if ok.get(k) else _NOT_EVALUATED)
            for k, fn in _EVALUATORS.items()}


def generate_signals(trading_days: Iterable[date],
                     m5: dict[str, pd.DataFrame],
                     daily: dict[str, pd.DataFrame],
                     earnings_payload, econ_payload, mode: str,
                     progress: Optional[Callable[[date], None]] = None
                     ) -> list[dict]:
    """All qualified setups over `trading_days` (JSON-ready dicts)."""
    sigs: list[dict] = []
    for day in trading_days:
        if "SPY" not in daily:
            continue
        spy_d = spy_daily_for(day, daily["SPY"])
        # Exact shortcut: every setup's C1 needs BULLISH/IMPROVING (longs)
        # or BEARISH (shorts) — on any other regime nothing can qualify.
        if classify_regime(spy_d) not in ("BULLISH", "IMPROVING", "BEARISH"):
            if progress:
                progress(day)
            continue
        days = {}
        for sym in UNIVERSE:
            if sym not in m5:
                continue
            sd = build_symbol_day(sym, day, m5[sym], daily.get(sym, pd.DataFrame()),
                                  earnings_payload, mode)
            if sd is not None:
                days[sym] = sd
        if "SPY" not in days:
            continue
        for b in tick_boundaries(day):
            for hit in evaluate_tick(b, days, spy_d, econ_payload):
                r = hit["result"]
                sigs.append({
                    "day": day.isoformat(),
                    "boundary": b.astimezone(UTC).isoformat(),
                    "symbol": hit["symbol"],
                    "setup": r["setup"] + ("S" if r["direction"] == "short" else ""),
                    "direction": r["direction"],
                    "entry": float(r["entry"]), "stop": float(r["stop"]),
                    "tp1": float(r["tp1"]), "tp2": float(r["tp2"]),
                    "atr": float(r["atr"]) if r.get("atr") is not None else None,
                    "signal_bar_ts": pd.Timestamp(r["signal_bar_ts"]).isoformat(),
                })
        if progress:
            progress(day)
    return sigs


# =========================================================================
# Portfolio simulation
# =========================================================================

@dataclass
class ReplayConfig:
    live_stop_gate: bool = True         # 50b8a7a, production since 2026-11-28
    fill_model: str = "conservative"    # or "optimistic"
    market_slippage_bps: float = 1.0    # market entries / exits vs last trade
    stop_slippage_bps: float = 2.0      # stop-market beyond the trigger
    start_equity: float = 100_000.0
    shorts_enabled: bool = True
    expectancy_breaker: bool = True
    sec_fee_rate: float = 0.0000278     # per $ of SELL notional
    taf_per_share: float = 0.000166     # SELL shares, capped
    taf_cap: float = 8.30
    # Exit-side what-ifs (simulation only — no new signals needed).
    # None / True = production behaviour.
    tp1_r: Optional[float] = None       # TP1 at entry ± tp1_r × signal R
    tp2_r: Optional[float] = None       # TP2 likewise
    breakeven_after_tp1: bool = True    # move the stop to entry after TP1
    spy_vwap_exit: bool = True          # rule 2 of manage_position


@dataclass
class Leg:
    qty: int
    tp: float
    stop: float
    is_tp1: bool
    open: bool = True


@dataclass
class Position:
    sig: dict
    direction: str
    shares: int
    entry_px: float
    fill_time: datetime
    stop0: float
    legs: list
    tp1_filled: bool = False
    exits: list = field(default_factory=list)   # (qty, px, ts, reason)
    fees: float = 0.0
    hi: float = 0.0          # price extremes while open (excursion stats)
    lo: float = 0.0

    def __post_init__(self):
        self.hi = self.lo = self.entry_px

    @property
    def is_long(self) -> bool:
        return self.direction == "long"

    def open_qty(self) -> int:
        return sum(l.qty for l in self.legs if l.open)


def _sell_fees(cfg: ReplayConfig, qty: int, px: float) -> float:
    return cfg.sec_fee_rate * qty * px + min(cfg.taf_cap, cfg.taf_per_share * qty)


def _adverse(px: float, bps: float, long_exit_or_short_entry: bool) -> float:
    """Selling fills lower, buying fills higher."""
    k = bps / 10_000.0
    return px * (1 - k) if long_exit_or_short_entry else px * (1 + k)


def last_close_before(m1: pd.DataFrame, t: datetime) -> Optional[float]:
    """Close of the latest 1-min bar that has COMPLETED by `t`."""
    i = m1.index.searchsorted(pd.Timestamp(t - timedelta(minutes=1)), side="right")
    if i == 0:
        return None
    return float(m1["close"].iloc[i - 1])


def _close_leg(pos: Position, leg: Leg, px: float, ts, reason: str,
               cfg: ReplayConfig) -> None:
    leg.open = False
    pos.exits.append((leg.qty, px, ts, reason))
    if pos.is_long:                       # exits of a long are sells
        pos.fees += _sell_fees(cfg, leg.qty, px)


def process_bar(pos: Position, ts, o: float, h: float, l: float,
                cfg: ReplayConfig) -> None:
    """Resting OCO legs against one 1-minute bar."""
    pos.hi, pos.lo = max(pos.hi, h), min(pos.lo, l)
    cons = cfg.fill_model == "conservative"
    for leg in pos.legs:
        if not leg.open:
            continue
        if pos.is_long:
            gap, stop_hit = o <= leg.stop, l <= leg.stop
            tp_hit = h > leg.tp if cons else h >= leg.tp
        else:
            gap, stop_hit = o >= leg.stop, h >= leg.stop
            tp_hit = l < leg.tp if cons else l <= leg.tp
        sell = pos.is_long
        if gap:
            _close_leg(pos, leg, _adverse(o, cfg.stop_slippage_bps, sell), ts,
                       "stop_gap", cfg)
        elif stop_hit and (cons or not tp_hit):
            _close_leg(pos, leg, _adverse(leg.stop, cfg.stop_slippage_bps, sell),
                       ts, "stop", cfg)
        elif tp_hit:
            _close_leg(pos, leg, leg.tp, ts, "tp1" if leg.is_tp1 else "tp2", cfg)
            if leg.is_tp1:
                pos.tp1_filled = True


def manage_at(pos: Position, run: datetime, price: Optional[float],
              spy5_day: pd.DataFrame,
              cfg: Optional[ReplayConfig] = None) -> Optional[str]:
    """Production manage_position's rules at one run. Returns an exit
    reason for a market close, or None (a breakeven move happens in
    place, like production's replace — one action per run)."""
    cfg = cfg or ReplayConfig()
    if run.astimezone(ET).time() >= _dt._HARD_CLOSE_TIME_ET:
        return "hard_close_355pm"
    if cfg.spy_vwap_exit and _spy_broke_vwap_after(
            spy5_day, pos.fill_time, direction=pos.direction,
            now_utc=run.astimezone(UTC)):
        return "spy_vwap_break"
    if pos.tp1_filled and cfg.breakeven_after_tp1:
        be = _breakeven_stop_price(pos.entry_px)
        moved = False
        for leg in pos.legs:
            if leg.open and ((pos.is_long and leg.stop < be)
                             or (not pos.is_long and leg.stop > be)):
                leg.stop = be
                moved = True
        if moved:
            return None
    minutes = (run - pos.fill_time).total_seconds() / 60.0
    if minutes >= _dt._TIME_STOP_MINUTES and not pos.tp1_filled and price:
        stops = [l.stop for l in pos.legs if l.open]
        if stops:
            r = (pos.entry_px - stops[0]) if pos.is_long else (stops[0] - pos.entry_px)
            if r > 0:
                thr = (pos.entry_px + _dt._TIME_STOP_R_FRACTION * r if pos.is_long
                       else pos.entry_px - _dt._TIME_STOP_R_FRACTION * r)
                if (price < thr) if pos.is_long else (price > thr):
                    return "time_stop"
    return None


@dataclass
class _State:
    equity: float
    day_start_equity: float = 0.0
    entries_today: int = 0
    sessions: dict = field(default_factory=dict)      # date -> {net_pl, losing}
    closed: list = field(default_factory=list)        # (close_date, r)
    equity_by_day: dict = field(default_factory=dict)  # date -> close equity


def check_gates(sig: dict, st: _State, day: date, price: Optional[float],
                cfg: ReplayConfig) -> tuple[Optional[str], Optional[dict]]:
    """(skip_reason or None, sizing) — production check_pre_execution_gates
    order. The caller has already ensured no position is open."""
    sizing = compute_position_size(st.equity, sig["entry"], sig["stop"],
                                   direction=sig["direction"])
    if "skip_reason" in sizing:
        return sizing["skip_reason"], None
    if sig["direction"] == "short" and not cfg.shorts_enabled:
        return "shorts_disabled", None
    lookback = day - timedelta(days=_dt._LIFECYCLE_LOOKBACK_DAYS)
    if cfg.expectancy_breaker:
        recent = [r for d, r in st.closed if d >= lookback]
        if (len(recent) >= _dt._MIN_SAMPLE_FOR_EXPECTANCY
                and sum(recent) / len(recent) < _dt._EXPECTANCY_MIN_R):
            return "expectancy_warning", None
    sessions = {d: s for d, s in st.sessions.items() if d >= lookback}
    today = sessions.get(day)
    if today and today["losing"] >= _dt._SESSION_LOSS_STOP_COUNT:
        return "session_loss_cooldown", None
    recent_days = sorted(sessions)[-_dt._LOSING_SESSION_STREAK:]
    if (len(recent_days) == _dt._LOSING_SESSION_STREAK
            and all(sessions[d]["net_pl"] < 0 for d in recent_days)
            and (day - recent_days[-1]).days <= _dt._LOSING_STREAK_PAUSE_CAL_DAYS):
        return "losing_streak_pause", None
    if st.entries_today >= _dt._MAX_TRADES_PER_SESSION:
        return "session_trade_cap", None
    if st.day_start_equity and (st.equity - st.day_start_equity) / st.day_start_equity <= -_dt._DAILY_LOSS_CAP_PCT:
        return "daily_loss_limit", None
    wk = [e for d, e in st.equity_by_day.items() if d <= day - timedelta(days=7)]
    week_base = wk[-1] if wk else cfg.start_equity
    if (st.equity - week_base) / week_base <= -_dt._WEEKLY_LOSS_CAP_PCT:
        return "weekly_loss_limit", None
    if cfg.live_stop_gate and price:
        dist = ((price - sig["stop"]) / price if sig["direction"] == "long"
                else (sig["stop"] - price) / price)
        if dist < _dt._MIN_STOP_DIST_PCT:
            return "stop_too_tight_at_live_price", None
    return None, sizing


def _finish(pos: Position, st: _State, day: date, cfg: ReplayConfig,
            trades: list) -> None:
    sgn = 1 if pos.is_long else -1
    gross = sum(sgn * (px - pos.entry_px) * q for q, px, _, _ in pos.exits)
    net = gross - pos.fees
    risk = pos.shares * abs(pos.entry_px - pos.stop0)
    r = net / risk if risk > 0 else 0.0
    st.equity += net
    s = st.sessions.setdefault(day, {"net_pl": 0.0, "losing": 0})
    s["net_pl"] += net
    if net < 0:
        s["losing"] += 1
    st.closed.append((day, r))
    sig = pos.sig
    utc = lambda ts: pd.Timestamp(ts).tz_convert(UTC).isoformat()  # noqa: E731
    r_unit = abs(pos.entry_px - pos.stop0) or float("nan")
    fav = (pos.hi - pos.entry_px) if pos.is_long else (pos.entry_px - pos.lo)
    adv = (pos.entry_px - pos.lo) if pos.is_long else (pos.hi - pos.entry_px)
    last_exit = max(pd.Timestamp(ts) for _, _, ts, _ in pos.exits)
    held = (last_exit - pd.Timestamp(pos.fill_time)).total_seconds() / 60.0
    trades.append({
        "day": day.isoformat(), "symbol": sig["symbol"], "setup": sig["setup"],
        "direction": pos.direction, "signal_bar_ts": sig["signal_bar_ts"],
        "signal_entry": sig["entry"], "entry_time": utc(pos.fill_time),
        "entry_px": round(pos.entry_px, 4), "shares": pos.shares,
        "stop": pos.stop0, "tp1": sig["tp1"], "tp2": sig["tp2"],
        "stop_dist_pct_at_fill": abs(pos.entry_px - pos.stop0) / pos.entry_px,
        "exits": [(q, round(px, 4), utc(ts), why) for q, px, ts, why in pos.exits],
        "pnl_gross": round(gross, 2), "fees": round(pos.fees, 2),
        "pnl": round(net, 2), "r": round(r, 3),
        "mfe_r": round(fav / r_unit, 3), "mae_r": round(adv / r_unit, 3),
        "minutes_held": round(held, 1),
        "exit_reasons": sorted({why for *_, why in pos.exits}),
    })


def simulate(signals: list[dict], trading_days: list[date],
             m1_for: Callable[[str, date], pd.DataFrame],
             spy5_for: Callable[[date], pd.DataFrame],
             cfg: ReplayConfig,
             close_for: Optional[Callable[[date], datetime]] = None) -> dict:
    """Run the book. `m1_for(symbol, day)` returns that day's regular-
    session 1-min bars (09:30 to the session close); `spy5_for(day)`
    SPY's 5-min bars with `vwap`; `close_for(day)` the session close
    (default 16:00 ET — pass the exchange calendar to catch half days)."""
    by_day: dict[str, dict[str, list[dict]]] = {}
    for s in signals:
        by_day.setdefault(s["day"], {}).setdefault(s["boundary"], []).append(s)
    st = _State(equity=cfg.start_equity)
    trades: list[dict] = []
    skips: dict[str, int] = {}
    counters = {"half_day_close": 0, "after_close_attempts": 0}
    for day in trading_days:
        st.day_start_equity = st.equity
        st.entries_today = 0
        day_sigs = by_day.get(day.isoformat(), {})
        pos: Optional[Position] = None
        m1 = None
        spy5 = None
        spy_m1 = m1_for("SPY", day)
        if len(spy_m1) == 0:
            st.equity_by_day[day] = st.equity
            continue
        session_end = (close_for(day) if close_for is not None
                       else _et(day, SESSION_CLOSE))
        cursor = None
        for b in tick_boundaries(day):
            run = b + LATENCY
            if pos is not None:
                # resting legs: every bar that completed by this run
                bars = _between(m1, cursor, run - timedelta(minutes=1) + timedelta(seconds=1))
                for ts, row in bars.iterrows():
                    process_bar(pos, ts, float(row["open"]), float(row["high"]),
                                float(row["low"]), cfg)
                    if pos.open_qty() == 0:
                        break
                cursor = run
                if pos.open_qty() == 0:
                    _finish(pos, st, day, cfg, trades)
                    pos = None
            if pos is not None:
                if run > session_end:
                    px = float(m1["close"].iloc[-1]) if len(m1) else pos.entry_px
                    reason = "half_day_close"
                    counters["half_day_close"] += 1
                else:
                    px = last_close_before(m1, run)
                    reason = manage_at(pos, run, px, spy5, cfg)
                if reason and px:
                    fill = _adverse(px, cfg.market_slippage_bps, pos.is_long)
                    for leg in pos.legs:
                        if leg.open:
                            _close_leg(pos, leg, fill, run, reason, cfg)
                    _finish(pos, st, day, cfg, trades)
                    pos = None
            if pos is not None:
                continue
            for sig in day_sigs.get(b.astimezone(UTC).isoformat(), []):
                if run > session_end:
                    counters["after_close_attempts"] += 1
                    break
                sm1 = m1_for(sig["symbol"], day)
                price = last_close_before(sm1, run)
                reason, sizing = check_gates(sig, st, day, price, cfg)
                if reason:
                    skips[reason] = skips.get(reason, 0) + 1
                    continue
                if price is None:
                    skips["no_price"] = skips.get("no_price", 0) + 1
                    continue
                long = sig["direction"] == "long"
                fill = _adverse(price, cfg.market_slippage_bps, not long)
                shares = sizing["shares"]
                stop0 = round(sig["stop"], 2)
                tp1, tp2 = sig["tp1"], sig["tp2"]
                r_sig = abs(sig["entry"] - sig["stop"])
                sgn = 1 if long else -1
                if cfg.tp1_r is not None:
                    tp1 = sig["entry"] + sgn * cfg.tp1_r * r_sig
                if cfg.tp2_r is not None:
                    tp2 = sig["entry"] + sgn * cfg.tp2_r * r_sig
                q1 = shares // 2
                q2 = shares - q1
                legs = ([Leg(q1, round(tp1, 2), stop0, True),
                         Leg(q2, round(tp2, 2), stop0, False)]
                        if q1 >= 1 and q2 >= 1 else
                        [Leg(shares, round(tp1, 2), stop0, True)])
                pos = Position(sig, sig["direction"], shares, fill, run, stop0, legs)
                if not long:
                    pos.fees += _sell_fees(cfg, shares, fill)
                st.entries_today += 1
                m1, spy5, cursor = sm1, spy5_for(day), run
                approved = sizing["risk_dollars"]
                if shares * abs(fill - sig["stop"]) > approved * (1 + _dt._ACTUAL_RISK_TOLERANCE):
                    out = _adverse(price, cfg.market_slippage_bps, long)
                    for leg in pos.legs:
                        _close_leg(pos, leg, out, run, "excess_risk_flatten", cfg)
                    _finish(pos, st, day, cfg, trades)
                    pos = None
                break   # one position at a time (C10 for the rest)
        if pos is not None:           # defensive: nothing may stay open
            px = float(m1["close"].iloc[-1])
            for leg in pos.legs:
                if leg.open:
                    _close_leg(pos, leg, px, m1.index[-1], "end_of_data", cfg)
            _finish(pos, st, day, cfg, trades)
        st.equity_by_day[day] = st.equity
    return {"trades": trades, "skips": skips, "counters": counters,
            "equity_by_day": {d.isoformat(): round(e, 2)
                              for d, e in st.equity_by_day.items()},
            "final_equity": round(st.equity, 2)}


def summarize(trades: list[dict], start_equity: float = 100_000.0) -> dict:
    if not trades:
        return {"n": 0}
    rs = [t["r"] for t in trades]
    pnl = [t["pnl"] for t in trades]
    eq, peak, mdd = start_equity, start_equity, 0.0
    for p in pnl:
        eq += p
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak)
    by: dict[str, dict] = {}
    for t in trades:
        b = by.setdefault(t["setup"], {"n": 0, "wins": 0, "r": 0.0, "pnl": 0.0})
        b["n"] += 1
        b["wins"] += t["pnl"] > 0
        b["r"] += t["r"]
        b["pnl"] += t["pnl"]
    for b in by.values():
        b["mean_r"] = round(b["r"] / b["n"], 3)
        b["r"] = round(b["r"], 2)
        b["pnl"] = round(b["pnl"], 2)
    mix: dict[str, int] = {}
    for t in trades:
        for why in t["exit_reasons"]:
            mix[why] = mix.get(why, 0) + 1
    return {
        "n": len(trades), "win_rate": round(sum(p > 0 for p in pnl) / len(pnl), 3),
        "mean_r": round(sum(rs) / len(rs), 3), "total_r": round(sum(rs), 2),
        "total_pnl": round(sum(pnl), 2), "max_drawdown_pct": round(mdd * 100, 2),
        "by_setup": by, "exit_mix": mix,
    }
