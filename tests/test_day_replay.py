"""Phase 11 day-trade replay — fidelity and simulator tests.

The central guarantee: the replay's precomputed-then-sliced frames give
the production evaluators EXACTLY what run_intraday_scan would, tick by
tick (test_replay_matches_production_scan_candidate_every_tick).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import src.day_replay as dr
from src.day_watcher import (
    _add_5min_indicators,
    _drop_in_progress_bars,
    _drop_today_daily,
    _scan_candidate,
)

ET = ZoneInfo("America/New_York")
UTC = timezone.utc


# ---------------------------------------------------------------------------
# synthetic market
# ---------------------------------------------------------------------------

def _business_days(end: date, n: int) -> list[date]:
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


def _m1(days: list[date], seed: int, base: float = 100.0,
        drift: float = 0.0) -> pd.DataFrame:
    """1-min bars: sparse pre-market 08:00-09:29, full 09:30-15:59."""
    rng = np.random.default_rng(seed)
    rows, idx, px = [], [], base
    for d in days:
        minutes = ([datetime.combine(d, time(8, m), tzinfo=ET) for m in range(0, 60, 7)]
                   + [datetime.combine(d, time(9, m), tzinfo=ET) for m in range(0, 30, 7)]
                   + [datetime.combine(d, time(9, 30), tzinfo=ET) + timedelta(minutes=i)
                      for i in range(390)])
        for t in minutes:
            ret = rng.normal(drift, 0.0009)
            o = px
            c = px * (1 + ret)
            h = max(o, c) * (1 + abs(rng.normal(0, 0.0004)))
            l = min(o, c) * (1 - abs(rng.normal(0, 0.0004)))
            mins = (t.hour * 60 + t.minute) - (9 * 60 + 30)
            u = 3.0 if 0 <= mins < 30 or mins > 360 else 1.0
            v = float(rng.lognormal(7, 0.6) * (u if mins >= 0 else 0.05))
            rows.append((o, h, l, c, v))
            idx.append(pd.Timestamp(t).tz_convert(UTC))
            px = c
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"],
                        index=pd.DatetimeIndex(idx))


def _daily_from(m1: pd.DataFrame, extra_days: int, base: float,
                trend: float) -> pd.DataFrame:
    """Daily bars: `extra_days` synthetic trend days, then the m1 days."""
    reg = dr.regular_session(m1)
    et = reg.index.tz_convert(ET)
    g = reg.groupby(et.date)
    real = pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(),
                         "low": g["low"].min(), "close": g["close"].last(),
                         "volume": g["volume"].sum()})
    first = min(real.index)
    syn_days = _business_days(first - timedelta(days=1), extra_days)
    closes = base * np.exp(trend * np.arange(len(syn_days)))
    syn = pd.DataFrame({"open": closes, "high": closes * 1.004,
                        "low": closes * 0.996, "close": closes,
                        "volume": 1e6}, index=syn_days)
    out = pd.concat([syn, real])
    out.index = pd.DatetimeIndex([pd.Timestamp(datetime.combine(d, time(0), tzinfo=ET))
                                  for d in out.index]).tz_convert(UTC)
    return out


@pytest.fixture(scope="module")
def market():
    test_day = date(2026, 3, 18)
    days = _business_days(test_day, 34)       # > 30 calendar days of history
    m1 = {"SPY": _m1(days, 1, 500.0, 0.00002),
          "NVDA": _m1(days, 2, 200.0, 0.00004),
          "AAPL": _m1(days, 3, 250.0, -0.00002)}
    daily = {"SPY": _daily_from(m1["SPY"], 280, 380.0, 0.0009),
             "NVDA": _daily_from(m1["NVDA"], 10, 190.0, 0.001),
             "AAPL": _daily_from(m1["AAPL"], 10, 240.0, 0.0)}
    m5 = {s: dr.to_5min(df) for s, df in m1.items()}
    return test_day, m1, m5, daily


# ---------------------------------------------------------------------------
# fidelity: precomputed frames == production's per-tick frames
# ---------------------------------------------------------------------------

def _production_frames(sym, now, test_day, m5, daily):
    open_ = datetime.combine(test_day, time(9, 30), tzinfo=ET)
    df = m5[sym]
    today = df[(df.index >= open_) & (df.index <= now)]
    today = _drop_in_progress_bars(today, now.astimezone(UTC))
    hist = df[(df.index >= now - timedelta(days=30)) & (df.index < open_)]
    d = daily[sym]
    cand_daily = _drop_today_daily(d[(d.index >= now - timedelta(days=5)) & (d.index <= now)], now)
    return today, hist, cand_daily


def test_replay_matches_production_scan_candidate_every_tick(market):
    test_day, m1, m5, daily = market
    spy_daily_all = daily["SPY"]
    sds = {s: dr.build_symbol_day(s, test_day, m5[s], daily[s], None, "production")
           for s in m5}
    compared = 0
    for boundary in dr.tick_boundaries(test_day):
        now = boundary + dr.LATENCY
        spy_today, spy_hist, _ = _production_frames("SPY", now, test_day, m5, daily)
        spy_with_ind = _add_5min_indicators(spy_today, spy_hist)
        spy_daily = _drop_today_daily(
            spy_daily_all[(spy_daily_all.index >= now - timedelta(days=400))
                          & (spy_daily_all.index <= now)], now)
        spy5_replay = sds["SPY"].ind5.loc[:pd.Timestamp(boundary - dr.BAR5)]
        pd.testing.assert_frame_equal(spy5_replay, spy_with_ind, check_freq=False)
        for sym in ("NVDA", "AAPL", "SPY"):
            today, hist, cand_daily = _production_frames(sym, now, test_day, m5, daily)
            prod = _scan_candidate(
                symbol=sym, now_et=now, spy_daily_df=spy_daily,
                spy_5min_with_indicators=spy_with_ind,
                cand_5min_today=today, cand_5min_history=hist,
                cand_daily=cand_daily, has_position=False,
                in_earnings_blackout=False)
            rep = dr.evaluate_symbol(sds[sym], boundary, spy5_replay,
                                     dr.spy_daily_for(test_day, spy_daily_all))
            if prod["skip_reason"] == "dead_session":
                assert rep is None, (sym, boundary)
                continue
            assert rep is not None, (sym, boundary)
            for key, pkey in (("A", "setup_a"), ("B", "setup_b"),
                              ("AS", "setup_a_short"), ("BS", "setup_b_short")):
                pc = [(c["name"], c["passed"], c["detail"]) for c in prod[pkey]["conditions"]]
                rc = [(c["name"], c["passed"], c["detail"]) for c in rep[key]["conditions"]]
                assert pc == rc, (sym, boundary, key)
                for f in ("qualified", "entry", "stop", "tp1", "tp2"):
                    assert prod[pkey][f] == rep[key][f], (sym, boundary, key, f)
            compared += 1
    assert compared > 100      # the comparison really ran across the day


def test_pruning_never_changes_a_winner(market):
    test_day, m1, m5, daily = market
    sds = {s: dr.build_symbol_day(s, test_day, m5[s], daily[s], None, "production")
           for s in m5}
    spy_d = dr.spy_daily_for(test_day, daily["SPY"])
    for b in dr.tick_boundaries(test_day):
        pruned = dr.evaluate_tick(b, sds, spy_d, prune=True)
        full = dr.evaluate_tick(b, sds, spy_d, prune=False)
        assert [(h["symbol"], h["result"]["setup"], h["result"]["direction"])
                for h in pruned] == \
               [(h["symbol"], h["result"]["setup"], h["result"]["direction"])
                for h in full], b


def test_production_indicators_exist_from_the_first_bar_since_the_fix(market):
    test_day, m1, m5, daily = market
    old = dr.build_symbol_day("NVDA", test_day, m5["NVDA"], daily["NVDA"], None, "today_only")
    prod = dr.build_symbol_day("NVDA", test_day, m5["NVDA"], daily["NVDA"], None, "production")
    cont = dr.build_symbol_day("NVDA", test_day, m5["NVDA"], daily["NVDA"], None, "continuous")
    first = pd.Timestamp(datetime.combine(test_day, time(9, 45), tzinfo=ET))
    # The pre-2026-11-29 computation: NaN inside Setup A's window.
    assert old.ind5.loc[:first, "ema20"].isna().all()
    assert old.ind5.loc[:first, "atr14"].isna().all()
    # Production now: present from 09:30; VWAP and bar-RVOL unchanged.
    assert prod.ind5["ema20"].notna().all() and prod.ind5["atr14"].notna().all()
    pd.testing.assert_series_equal(prod.ind5["vwap"], old.ind5["vwap"])
    pd.testing.assert_series_equal(prod.ind5["bar_rvol"], old.ind5["bar_rvol"])
    # The research "continuous" mode (full-history warm-up) agrees.
    for col in ("ema9", "ema20", "atr14"):
        assert np.allclose(prod.ind5[col], cont.ind5[col], rtol=1e-6), col


def test_setup_b_is_disabled_but_still_evaluated(market):
    import src.day_strategy as ds
    test_day, m1, m5, daily = market
    sd = dr.build_symbol_day("NVDA", test_day, m5["NVDA"], daily["NVDA"], None, "production")
    spy = dr.build_symbol_day("SPY", test_day, m5["SPY"], daily["SPY"], None, "production")
    b = datetime.combine(test_day, time(11, 0), tzinfo=ET)
    res = dr.evaluate_symbol(sd, b, spy.ind5.loc[:pd.Timestamp(b - dr.BAR5)],
                             dr.spy_daily_for(test_day, daily["SPY"]))
    assert ds.SETUP_B_ENABLED is False
    for key in ("B", "BS"):
        first = res[key]["conditions"][0]
        assert first["name"] == "setup_b_enabled" and first["passed"] is False
        assert res[key]["qualified"] is False


def test_to_5min_matches_bucket_convention():
    idx = pd.date_range("2026-03-18 14:30", periods=10, freq="1min", tz="UTC")
    m1 = pd.DataFrame({"open": range(10), "high": range(1, 11), "low": range(10),
                       "close": range(10), "volume": [1.0] * 10}, index=idx)
    m5 = dr.to_5min(m1)
    assert list(m5.index) == [pd.Timestamp("2026-03-18 14:30", tz="UTC"),
                              pd.Timestamp("2026-03-18 14:35", tz="UTC")]
    assert m5.iloc[0].tolist() == [0, 5, 0, 4, 5.0]


# ---------------------------------------------------------------------------
# simulator: fills, OCO legs, management, gates
# ---------------------------------------------------------------------------

DAY = date(2026, 3, 18)


def _bars(spec: list[tuple[str, float, float, float, float]]) -> pd.DataFrame:
    """[(HH:MM, o, h, l, c)] on DAY, ET -> 1-min frame."""
    idx = [pd.Timestamp(datetime.combine(DAY, time.fromisoformat(t), tzinfo=ET)).tz_convert(UTC)
           for t, *_ in spec]
    return pd.DataFrame([r[1:] + (1000.0,) for r in spec],
                        columns=["open", "high", "low", "close", "volume"],
                        index=pd.DatetimeIndex(idx))


def _flat_day(px: float, until: str = "15:59") -> list:
    out, t = [], datetime.combine(DAY, time(9, 30))
    end = datetime.combine(DAY, time.fromisoformat(until))
    while t <= end:
        out.append((t.strftime("%H:%M"), px, px, px, px))
        t += timedelta(minutes=1)
    return out


def _replace(spec, hhmm, o, h, l, c):
    return [(t, o, h, l, c) if t == hhmm else row for t, *r in spec for row in [(t, *r)]]


def _sig(direction="long", entry=100.0, stop=99.0, boundary="10:00", setup="B"):
    b = datetime.combine(DAY, time.fromisoformat(boundary), tzinfo=ET)
    r = entry - stop
    return {"day": DAY.isoformat(), "boundary": b.astimezone(UTC).isoformat(),
            "symbol": "NVDA", "setup": setup, "direction": direction,
            "entry": entry, "stop": stop, "tp1": entry + r, "tp2": entry + 2 * r,
            "atr": 0.5, "signal_bar_ts": (b - timedelta(minutes=5)).isoformat()}


def _spy5(close_minus_vwap: float = 1.0) -> pd.DataFrame:
    idx = pd.date_range(datetime.combine(DAY, time(9, 30), tzinfo=ET), periods=78,
                        freq="5min").tz_convert(UTC)
    return pd.DataFrame({"close": 500.0 + close_minus_vwap, "vwap": 500.0}, index=idx)


def _run(spec, sigs, cfg=None, spy5=None):
    m1 = _bars(spec)
    spy = _bars(_flat_day(500.0))
    return dr.simulate(sigs, [DAY], lambda s, d: m1 if s == "NVDA" else spy,
                       lambda d: spy5 if spy5 is not None else _spy5(),
                       cfg or dr.ReplayConfig(market_slippage_bps=0, stop_slippage_bps=0))


def test_tp1_then_breakeven_at_next_run_then_stopped_at_entry():
    spec = _flat_day(100.0)
    spec = _replace(spec, "10:03", 100.0, 101.2, 100.0, 101.0)   # TP1 101 traded through
    spec = [(t, 100.5, 100.5, 100.5, 100.5) if "10:03" < t < "10:12" else (t, o, h, l, c)
            for t, o, h, l, c in spec]                           # holds above entry
    spec = _replace(spec, "10:12", 100.5, 100.5, 99.98, 100.0)   # back to entry after BE move
    out = _run(spec, [_sig()])
    t = out["trades"][0]
    assert [e[3] for e in t["exits"]] == ["tp1", "stop"]
    assert t["exits"][1][1] == pytest.approx(100.0)               # breakeven, not 99
    assert t["shares"] == 300 and t["pnl"] > 0


def test_tp1_touch_only_fills_in_the_optimistic_model():
    spec = _replace(_flat_day(100.0), "10:03", 100.0, 101.0, 100.0, 100.5)  # touch 101
    cons = _run(spec, [_sig()])
    opt = _run(spec, [_sig()], dr.ReplayConfig(fill_model="optimistic",
                                               market_slippage_bps=0, stop_slippage_bps=0))
    assert "tp1" not in cons["trades"][0]["exit_reasons"]
    assert "tp1" in opt["trades"][0]["exit_reasons"]


def test_stop_and_tp_in_same_bar_resolves_by_fill_model():
    spec = _replace(_flat_day(100.0), "10:04", 100.0, 101.5, 98.9, 100.0)
    cons = _run(spec, [_sig()])
    opt = _run(spec, [_sig()], dr.ReplayConfig(fill_model="optimistic",
                                               market_slippage_bps=0, stop_slippage_bps=0))
    assert cons["trades"][0]["exit_reasons"] == ["stop"]
    assert "tp1" in opt["trades"][0]["exit_reasons"]


def test_gap_through_stop_fills_at_the_open():
    spec = _replace(_flat_day(100.0), "10:06", 98.5, 98.6, 98.4, 98.5)
    t = _run(spec, [_sig()])["trades"][0]
    assert t["exit_reasons"] == ["stop_gap"]
    assert t["exits"][0][1] == pytest.approx(98.5)


def test_time_stop_after_30_minutes_without_progress():
    t = _run(_flat_day(100.0), [_sig()])["trades"][0]
    assert t["exit_reasons"] == ["time_stop"]
    # fill at the 10:01 ET run; first run >= 30 min later is 10:31 ET
    # (EDT on 2026-03-18 -> 14:31 UTC)
    assert t["entry_time"].startswith("2026-03-18T14:01")
    assert t["exits"][0][2].startswith("2026-03-18T14:31")


def test_spy_vwap_break_exits_at_the_next_run():
    spy = _spy5(+1.0)
    spy.loc[spy.index[7], "close"] = 499.0     # 10:05 bar closes below VWAP
    t = _run(_flat_day(100.0), [_sig()], spy5=spy)["trades"][0]
    assert t["exit_reasons"] == ["spy_vwap_break"]


def test_hard_close_at_1556_with_tp1_already_taken():
    spec = _replace(_flat_day(100.0), "10:03", 100.0, 101.2, 100.0, 100.6)
    spec = [(t, 100.6, 100.7, 100.5, 100.6) if t > "10:03" else (t, o, h, l, c)
            for t, o, h, l, c in spec]
    t = _run(spec, [_sig()])["trades"][0]
    assert t["exit_reasons"] == ["hard_close_355pm", "tp1"]


def test_live_stop_gate_skips_a_drifted_entry():
    # Signal close 100 / stop 99.60 (0.40% at signal). Tape at the run is
    # 99.80 -> 0.20% above the stop: production now skips it.
    spec = _flat_day(99.80)
    sig = _sig(entry=100.0, stop=99.60)
    on = _run(spec, [sig])
    off = _run(spec, [sig], dr.ReplayConfig(live_stop_gate=False,
                                            market_slippage_bps=0, stop_slippage_bps=0))
    assert on["trades"] == [] and on["skips"] == {"stop_too_tight_at_live_price": 1}
    assert len(off["trades"]) == 1


def test_short_mirror_hits_tp1_and_tp2():
    spec = _flat_day(100.0)
    spec = _replace(spec, "10:05", 100.0, 100.0, 98.5, 98.6)    # TP1 99 through
    spec = [(t, 98.6, 98.6, 98.6, 98.6) if "10:05" < t < "10:20" else (t, o, h, l, c)
            for t, o, h, l, c in spec]                          # stays below entry
    spec = _replace(spec, "10:20", 98.6, 98.6, 97.8, 97.9)      # TP2 98 through
    # SPY below its VWAP all day (a bearish tape — above it would be the
    # short's SPY-VWAP exit).
    t = _run(spec, [_sig(direction="short", entry=100.0, stop=101.0, setup="BS")],
             spy5=_spy5(-1.0))["trades"][0]
    assert t["exit_reasons"] == ["tp1", "tp2"]
    assert t["pnl"] > 0 and t["direction"] == "short"


def test_session_stops_after_two_losers():
    spec = _flat_day(100.0)
    # three signals; each stops out immediately after its fill
    for hhmm in ("10:03", "10:13", "10:23"):
        spec = _replace(spec, hhmm, 100.0, 100.0, 98.0, 98.0)
        nxt = (datetime.strptime(hhmm, "%H:%M") + timedelta(minutes=1)).strftime("%H:%M")
        spec = _replace(spec, nxt, 100.0, 100.0, 100.0, 100.0)
    sigs = [_sig(boundary=b) for b in ("10:00", "10:10", "10:20")]
    out = _run(spec, sigs)
    assert len(out["trades"]) == 2
    assert out["skips"] == {"session_loss_cooldown": 1}


def test_half_day_position_is_closed_and_flagged():
    spec = _flat_day(100.0, until="12:59")
    spec = _replace(spec, "10:03", 100.0, 101.2, 100.0, 100.6)  # TP1, so no time stop
    spec = [(t, 100.6, 100.7, 100.5, 100.6) if t > "10:03" else (t, o, h, l, c)
            for t, o, h, l, c in spec]
    m1 = _bars(spec)
    spy = _bars(_flat_day(500.0, until="12:59"))
    out = dr.simulate([_sig()], [DAY], lambda s, d: m1 if s == "NVDA" else spy,
                      lambda d: _spy5(), dr.ReplayConfig(market_slippage_bps=0,
                                                         stop_slippage_bps=0),
                      close_for=lambda d: datetime.combine(d, time(13, 0), tzinfo=ET))
    assert out["counters"]["half_day_close"] == 1
    assert "half_day_close" in out["trades"][0]["exit_reasons"]


# ---------------------------------------------------------------------------
# optional: real cached data (skipped when .day_replay_cache is absent)
# ---------------------------------------------------------------------------

_CACHE = Path(__file__).parent.parent / ".day_replay_cache"


@pytest.mark.skipif(not (_CACHE / "SPY").exists(), reason="no local replay cache")
def test_real_data_replay_equals_production_on_a_cached_day():
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    from day_replay_data import daily_bars, minute_bars
    day = date(2026, 11, 20)
    syms = ["SPY", "GOOGL", "AAPL"]
    try:
        m1 = {s: minute_bars(s, day - timedelta(days=35), day, _CACHE, fetch=False) for s in syms}
        daily = {s: daily_bars(s, date(2022, 10, 1), date(2026, 11, 27), _CACHE, fetch=False)
                 for s in syms}
    except FileNotFoundError:
        pytest.skip("cache incomplete")
    if any(len(v) == 0 for v in m1.values()):
        pytest.skip("cache incomplete")
    m5 = {s: dr.to_5min(v) for s, v in m1.items()}
    sds = {s: dr.build_symbol_day(s, day, m5[s], daily[s], None, "production") for s in syms}
    for boundary in dr.tick_boundaries(day)[::3]:
        now = boundary + dr.LATENCY
        spy_today, spy_hist, _ = _production_frames("SPY", now, day, m5, daily)
        spy_with_ind = _add_5min_indicators(spy_today, spy_hist)
        spy_daily = _drop_today_daily(daily["SPY"][(daily["SPY"].index >= now - timedelta(days=400))
                                                   & (daily["SPY"].index <= now)], now)
        spy5_replay = sds["SPY"].ind5.loc[:pd.Timestamp(boundary - dr.BAR5)]
        for sym in ("GOOGL", "AAPL"):
            today, hist, cand_daily = _production_frames(sym, now, day, m5, daily)
            prod = _scan_candidate(symbol=sym, now_et=now, spy_daily_df=spy_daily,
                                   spy_5min_with_indicators=spy_with_ind,
                                   cand_5min_today=today, cand_5min_history=hist,
                                   cand_daily=cand_daily, has_position=False,
                                   in_earnings_blackout=False)
            rep = dr.evaluate_symbol(sds[sym], boundary, spy5_replay,
                                     dr.spy_daily_for(day, daily["SPY"]))
            if prod["skip_reason"] == "dead_session":
                assert rep is None
                continue
            for key, pkey in (("B", "setup_b"), ("BS", "setup_b_short")):
                assert ([(c["name"], c["passed"]) for c in prod[pkey]["conditions"]]
                        == [(c["name"], c["passed"]) for c in rep[key]["conditions"]])


def test_override_changes_the_simulator_and_typos_fail_loudly(monkeypatch):
    import src.day_trader as _dt
    monkeypatch.setattr(_dt, "_TIME_STOP_MINUTES", _dt._TIME_STOP_MINUTES)  # restore after
    dr.apply_overrides({"src.day_trader._TIME_STOP_MINUTES": 60})
    t = _run(_flat_day(100.0), [_sig()])["trades"][0]
    assert t["exit_reasons"] == ["time_stop"]
    assert t["exits"][0][2].startswith("2026-03-18T15:01")    # 11:01 ET, not 10:31
    with pytest.raises(AttributeError):
        dr.apply_overrides({"src.day_trader._TIME_STOP_MINUTS": 60})


def test_runner_parses_overrides_including_times():
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    from day_replay import overrides_suffix, parse_overrides
    o = parse_overrides(["src.day_strategy._DEAD_SESSION_RVOL_MAX=0.5",
                         "src.day_strategy._SETUP_A_WINDOW_END=10:45"])
    assert o == {"src.day_strategy._DEAD_SESSION_RVOL_MAX": 0.5,
                 "src.day_strategy._SETUP_A_WINDOW_END": time(10, 45)}
    assert overrides_suffix({}) == "" and len(overrides_suffix(o)) == 9
