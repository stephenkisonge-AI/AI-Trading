"""Tests for src/day_watcher.py — phase detection, eligibility resolution,
gap math. Network-free; the orchestration that calls Alpaca/yfinance is
tested via monkeypatched fakes elsewhere.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import math
import pandas as pd
import pytest

from src.day_calendar import EarningsPayload, EconEventsPayload
from src.day_watcher import (
    PHASE_INTRADAY_SCAN,
    PHASE_OPENING_OBSERVE,
    PHASE_OUTSIDE,
    PHASE_PRE_SESSION,
    _drop_in_progress_bars,
    _drop_today_daily,
    _is_first_blackout_tick,
    _overnight_gap_pct,
    _resolve_eligibility,
    determine_phase,
)

_ET = ZoneInfo("America/New_York")
_UTC = timezone.utc


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=_ET)


def _fresh_earnings(earnings: dict[str, list[date]] | None = None) -> EarningsPayload:
    return EarningsPayload(
        refreshed_at=datetime(2026, 5, 27, tzinfo=_UTC),
        source="test",
        earnings=earnings or {},
    )


def _fresh_econ(events: list[tuple[str, datetime]] | None = None) -> EconEventsPayload:
    return EconEventsPayload(
        refreshed_at=datetime(2026, 5, 27, tzinfo=_UTC),
        source="test",
        events=events or [],
    )


# ---------------------------------------------------------------------------
# determine_phase
# ---------------------------------------------------------------------------


def test_phase_pre_session_only_fires_at_925():
    # Pre-session is a single-tick window [9:25, 9:30) — exactly one cron
    # firing per weekday morning sends the summary.
    assert determine_phase(_et(date(2026, 5, 27), time(9, 25))) is PHASE_PRE_SESSION


def test_phase_outside_before_925():
    # Earlier ticks in the cron window (9:00-9:20 ET) used to fire the
    # full pre-session summary too — leading to 6 redundant Telegrams
    # per morning. They now map to PHASE_OUTSIDE and no-op.
    assert determine_phase(_et(date(2026, 5, 27), time(9, 0))) is PHASE_OUTSIDE
    assert determine_phase(_et(date(2026, 5, 27), time(9, 20))) is PHASE_OUTSIDE
    # 9:24 is the last tick before the window opens — still OUTSIDE.
    assert determine_phase(_et(date(2026, 5, 27), time(9, 24))) is PHASE_OUTSIDE


def test_phase_pre_session_boundary_at_930_exclusive():
    # 09:30 ET is the regular session open, not pre-session.
    assert determine_phase(_et(date(2026, 5, 27), time(9, 30))) is PHASE_OPENING_OBSERVE


def test_phase_opening_observe_between_930_and_945():
    assert determine_phase(_et(date(2026, 5, 27), time(9, 40))) is PHASE_OPENING_OBSERVE


def test_phase_intraday_scan_at_1000():
    assert determine_phase(_et(date(2026, 5, 27), time(10, 0))) is PHASE_INTRADAY_SCAN


def test_phase_intraday_scan_at_1554():
    assert determine_phase(_et(date(2026, 5, 27), time(15, 54))) is PHASE_INTRADAY_SCAN


def test_phase_intraday_scan_at_1555_so_hard_close_can_fire():
    # The 15:55 ET tick MUST land inside the intraday window so
    # manage_open_positions runs the 3:55 PM hard close. The previous
    # boundary at 15:55 (exclusive) made the hard-close branch unreachable.
    assert determine_phase(_et(date(2026, 5, 27), time(15, 55))) is PHASE_INTRADAY_SCAN
    assert determine_phase(_et(date(2026, 5, 27), time(15, 59))) is PHASE_INTRADAY_SCAN


def test_phase_outside_at_market_close():
    # 16:00 ET = market close. No further management actions are useful.
    assert determine_phase(_et(date(2026, 5, 27), time(16, 0))) is PHASE_OUTSIDE
    assert determine_phase(_et(date(2026, 5, 27), time(16, 1))) is PHASE_OUTSIDE


def test_phase_outside_at_3am():
    assert determine_phase(_et(date(2026, 5, 27), time(3, 0))) is PHASE_OUTSIDE


def test_end_of_session_window_includes_1550_excludes_1555():
    """End-of-session summary only fires inside [15:50, 15:55) ET — the
    single 5-min tick before the 15:55 hard close. Earlier intraday
    ticks log to stdout only; 15:55 itself is still intraday but runs
    management (hard close) instead of resending the EOS summary.
    """
    from src.day_watcher import _END_OF_SESSION_START, _END_OF_SESSION_END
    # The cron fires on 5-min boundaries. 15:50 is inside; 15:55 is the
    # exclusive end so only one tick (15:50) lands in the window.
    assert _END_OF_SESSION_START == time(15, 50)
    assert _END_OF_SESSION_END == time(15, 55)
    assert _END_OF_SESSION_START <= time(15, 50) < _END_OF_SESSION_END
    assert not (_END_OF_SESSION_START <= time(15, 45) < _END_OF_SESSION_END)
    assert not (_END_OF_SESSION_START <= time(15, 55) < _END_OF_SESSION_END)


def test_phase_outside_during_dead_zone_is_actually_intraday():
    # The doc's "midday dead zone" 11:30-14:00 — for our phase logic
    # this is still PHASE_INTRADAY_SCAN, because the watcher's time-of-day
    # filtering happens inside the setup evaluators (Setup B's window).
    # The watcher always runs the scan; the setups self-reject.
    assert determine_phase(_et(date(2026, 5, 27), time(13, 0))) is PHASE_INTRADAY_SCAN


def test_phase_requires_tz_aware():
    naive = datetime(2026, 5, 27, 10, 0)
    with pytest.raises(ValueError):
        determine_phase(naive)


# ---------------------------------------------------------------------------
# _overnight_gap_pct
# ---------------------------------------------------------------------------


def _daily(closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [1.0] * len(closes)},
        index=pd.DatetimeIndex(pd.date_range("2026-05-22", periods=len(closes), tz="UTC")),
    )


def _5min_today(opens: list[float]) -> pd.DataFrame:
    base = pd.Timestamp("2026-05-27 13:30", tz="UTC")
    return pd.DataFrame(
        {"open": opens, "high": opens, "low": opens, "close": opens, "volume": [1.0] * len(opens)},
        index=pd.DatetimeIndex([base + pd.Timedelta(minutes=5 * i) for i in range(len(opens))]),
    )


def test_overnight_gap_positive():
    yesterday = _daily([100.0])
    today = _5min_today([105.0])  # 5% gap up
    assert _overnight_gap_pct(yesterday, today) == pytest.approx(0.05)


def test_overnight_gap_negative():
    yesterday = _daily([100.0])
    today = _5min_today([96.0])  # 4% gap down
    assert _overnight_gap_pct(yesterday, today) == pytest.approx(-0.04)


def test_overnight_gap_zero_when_either_side_missing():
    empty_daily = pd.DataFrame(columns=["close"]).astype({"close": float})
    today = _5min_today([100.0])
    assert _overnight_gap_pct(empty_daily, today) == 0.0


def test_overnight_gap_zero_when_yesterday_close_is_zero():
    yesterday = _daily([0.0])
    today = _5min_today([100.0])
    assert _overnight_gap_pct(yesterday, today) == 0.0


# ---------------------------------------------------------------------------
# Closed-bar helpers — _drop_in_progress_bars / _drop_today_daily
# ---------------------------------------------------------------------------


def test_drop_in_progress_bars_removes_partial_bucket():
    # Bars start 13:30, 13:35, 13:40 UTC. At 13:42 the 13:40 bucket is
    # still forming (closes 13:45) — only the first two bars are closed.
    df = _5min_today([100.0, 101.0, 102.0])
    now = datetime(2026, 5, 27, 13, 42, tzinfo=_UTC)
    out = _drop_in_progress_bars(df, now)
    assert len(out) == 2
    assert out["close"].iloc[-1] == 101.0


def test_drop_in_progress_bars_keeps_bar_exactly_at_close():
    # At 13:45:00 the 13:40 bucket has fully elapsed — keep all three.
    df = _5min_today([100.0, 101.0, 102.0])
    now = datetime(2026, 5, 27, 13, 45, tzinfo=_UTC)
    out = _drop_in_progress_bars(df, now)
    assert len(out) == 3


def test_drop_in_progress_bars_empty_df_passthrough():
    empty = pd.DataFrame(
        columns=["open", "high", "low", "close", "volume"],
        index=pd.DatetimeIndex([], tz="UTC"),
    )
    now = datetime(2026, 5, 27, 13, 45, tzinfo=_UTC)
    assert len(_drop_in_progress_bars(empty, now)) == 0


def test_drop_today_daily_removes_todays_partial_bar():
    # Daily pull ending "today" includes the in-progress session bar on
    # the IEX feed — it must be dropped so iloc[-1] is yesterday's close.
    idx = pd.DatetimeIndex([
        pd.Timestamp("2026-05-26 04:00", tz="America/New_York"),
        pd.Timestamp("2026-05-27 04:00", tz="America/New_York"),  # today
    ])
    df = pd.DataFrame({"close": [100.0, 105.0]}, index=idx)
    now_et = _et(date(2026, 5, 27), time(10, 0))
    out = _drop_today_daily(df, now_et)
    assert len(out) == 1
    assert out["close"].iloc[-1] == 100.0


def test_drop_today_daily_no_op_when_no_today_bar():
    idx = pd.DatetimeIndex([
        pd.Timestamp("2026-05-22 04:00", tz="America/New_York"),
        pd.Timestamp("2026-05-26 04:00", tz="America/New_York"),
    ])
    df = pd.DataFrame({"close": [99.0, 100.0]}, index=idx)
    now_et = _et(date(2026, 5, 27), time(10, 0))
    out = _drop_today_daily(df, now_et)
    assert len(out) == 2


def test_gap_filter_end_to_end_with_todays_partial_daily_bar():
    # Regression for the real production shape: the daily pull's last bar
    # is TODAY's partial bar. Unfiltered, the gap computes vs today's own
    # price (≈0) and the 4% disqualifier never trips. Filtered, the true
    # 5% gap is visible.
    idx = pd.DatetimeIndex([
        pd.Timestamp("2026-05-26 04:00", tz="America/New_York"),
        pd.Timestamp("2026-05-27 04:00", tz="America/New_York"),
    ])
    daily = pd.DataFrame({"close": [100.0, 105.2]}, index=idx)
    today = _5min_today([105.0])
    now_et = _et(date(2026, 5, 27), time(10, 0))
    filtered = _drop_today_daily(daily, now_et)
    assert _overnight_gap_pct(filtered, today) == pytest.approx(0.05)


# ---------------------------------------------------------------------------
# _is_first_blackout_tick
# ---------------------------------------------------------------------------


def _cpi_payload():
    # CPI at 08:30 ET → blackout halo [08:00, 09:00] ET.
    return _fresh_econ([("CPI", datetime(2026, 5, 27, 12, 30, tzinfo=_UTC))])


def test_first_blackout_tick_true_at_window_open():
    payload = _cpi_payload()
    # Window opens 12:00 UTC; ticks at 12:00-12:04:59 are "first".
    now = datetime(2026, 5, 27, 12, 2, tzinfo=_UTC)
    assert _is_first_blackout_tick(now, "CPI", payload) is True


def test_first_blackout_tick_false_later_in_window():
    payload = _cpi_payload()
    now = datetime(2026, 5, 27, 12, 20, tzinfo=_UTC)
    assert _is_first_blackout_tick(now, "CPI", payload) is False


def test_first_blackout_tick_false_before_window():
    payload = _cpi_payload()
    now = datetime(2026, 5, 27, 11, 58, tzinfo=_UTC)
    assert _is_first_blackout_tick(now, "CPI", payload) is False


def test_first_blackout_tick_ignores_other_events():
    payload = _fresh_econ([
        ("CPI", datetime(2026, 5, 27, 12, 30, tzinfo=_UTC)),
        ("NFP", datetime(2026, 5, 27, 12, 30, tzinfo=_UTC)),
    ])
    now = datetime(2026, 5, 27, 12, 2, tzinfo=_UTC)
    # Matching name required — the helper keys off the event that
    # is_econ_blackout reported.
    assert _is_first_blackout_tick(now, "GDP", payload) is False


# ---------------------------------------------------------------------------
# _resolve_eligibility
# ---------------------------------------------------------------------------


def test_eligibility_all_eligible_when_clean():
    now = _et(date(2026, 5, 27), time(9, 25))
    eligible, blocked, econ = _resolve_eligibility(
        now_et=now,
        earnings_payload=_fresh_earnings(),
        econ_payload=_fresh_econ(),
    )
    # Clean calendar → the entire universe is eligible. Derived from the
    # single source of truth so universe changes don't restale this test.
    from src.universe import UNIVERSE
    assert set(eligible) == set(UNIVERSE)
    assert blocked == []
    assert econ is None


def test_eligibility_excludes_earnings_blackouts():
    now = _et(date(2026, 5, 27), time(9, 25))
    # NVDA reports today, TSLA reported yesterday — both blocked.
    eligible, blocked, _ = _resolve_eligibility(
        now_et=now,
        earnings_payload=_fresh_earnings({
            "NVDA": [date(2026, 5, 27)],
            "TSLA": [date(2026, 5, 26)],
        }),
        econ_payload=_fresh_econ(),
    )
    assert "NVDA" not in eligible
    assert "TSLA" not in eligible
    assert ("NVDA", "earnings") in blocked
    assert ("TSLA", "earnings") in blocked


def test_eligibility_gld_skips_earnings_filter():
    now = _et(date(2026, 5, 27), time(9, 25))
    # An earnings entry for GLD is meaningless (ETF), but even if some
    # bad refresh job inserts one, the eligibility resolver must not
    # exclude GLD on that basis.
    eligible, blocked, _ = _resolve_eligibility(
        now_et=now,
        earnings_payload=_fresh_earnings({"GLD": [date(2026, 5, 27)]}),
        econ_payload=_fresh_econ(),
    )
    assert "GLD" in eligible
    assert ("GLD", "earnings") not in blocked


def test_eligibility_stale_calendar_blocks_everything():
    now = _et(date(2026, 5, 27), time(9, 25))
    # 30-day-old earnings payload → stale → all blocked.
    stale = EarningsPayload(
        refreshed_at=datetime(2026, 4, 25, tzinfo=_UTC),
        source="test", earnings={},
    )
    eligible, blocked, _ = _resolve_eligibility(
        now_et=now, earnings_payload=stale, econ_payload=_fresh_econ(),
    )
    assert eligible == []
    assert all(reason == "stale_calendar" for _, reason in blocked)
    from src.universe import UNIVERSE
    assert len(blocked) == len(UNIVERSE)


def test_eligibility_econ_event_today_surfaced():
    now = _et(date(2026, 5, 27), time(9, 25))
    cpi_at_830_et = datetime(2026, 5, 27, 12, 30, tzinfo=_UTC)  # 08:30 ET
    eligible, _, econ = _resolve_eligibility(
        now_et=now,
        earnings_payload=_fresh_earnings(),
        econ_payload=_fresh_econ([("CPI", cpi_at_830_et)]),
    )
    assert econ == "CPI"
    # Econ event surfaces the warning but doesn't block eligibility —
    # the per-scan path applies the 30-min blackout.
    from src.universe import UNIVERSE
    assert len(eligible) == len(UNIVERSE)


# ---------------------------------------------------------------------------
# run_intraday_scan — management never depends on the entry-side gates
# (2026-11-28: an econ blackout, a stale calendar or an Alpaca data
# outage used to skip the whole management pass, 3:55 PM close included)
# ---------------------------------------------------------------------------


def _scan_harness(monkeypatch, *, blackout=False, eligible=("NVDA",),
                  spy_fails=False):
    import src.day_watcher as dw
    calls = {"mgmt": [], "alerts": []}
    monkeypatch.setattr(dw, "get_client", lambda: object())
    monkeypatch.setattr(dw, "day_auto_execute_enabled", lambda: True)

    def fake_spy(now_et, today_start_utc, now_utc):
        if spy_fails:
            raise RuntimeError('{"message":"backend request timeout"}')
        return "spy_daily", "spy_5min_with_ind", "spy_5min_mgmt"

    def fake_mgmt(*, now_et, spy_5min_with_indicators, client):
        calls["mgmt"].append(spy_5min_with_indicators)
        return []

    monkeypatch.setattr(dw, "_fetch_spy_frames", fake_spy)
    monkeypatch.setattr(dw, "manage_open_positions", fake_mgmt)
    monkeypatch.setattr(dw, "send_alert", lambda m: calls["alerts"].append(m))
    monkeypatch.setattr(dw, "load_earnings", lambda: None)
    monkeypatch.setattr(dw, "load_econ_events", lambda: None)
    monkeypatch.setattr(dw, "_resolve_eligibility",
                        lambda **kw: (list(eligible), [], None))
    monkeypatch.setattr(dw, "is_econ_blackout",
                        lambda now, payload: (blackout, "FOMC" if blackout else None))
    monkeypatch.setattr(dw, "_is_first_blackout_tick", lambda *a: True)
    return calls


def test_management_runs_during_econ_blackout(monkeypatch):
    import src.day_watcher as dw
    calls = _scan_harness(monkeypatch, blackout=True)
    res = dw.run_intraday_scan(_et(date(2026, 12, 9), time(14, 5)))
    assert res["skipped"] == "econ_blackout"
    assert calls["mgmt"] == ["spy_5min_mgmt"]      # management DID run
    assert any("econ blackout" in a for a in calls["alerts"])


def test_management_runs_when_calendar_is_stale(monkeypatch):
    import src.day_watcher as dw
    calls = _scan_harness(monkeypatch, eligible=())
    res = dw.run_intraday_scan(_et(date(2026, 12, 9), time(15, 55)))
    assert res["skipped"] == "no_eligible_universe"
    assert calls["mgmt"] == ["spy_5min_mgmt"]


def test_management_runs_without_spy_data_then_tick_still_fails(monkeypatch):
    # 2026-09-11 Alpaca data outage: SPY bars unavailable. Management
    # (3:55 PM close, unprotected flatten, time stop...) must still run —
    # without the SPY-VWAP rule — and the tick must still fail loudly.
    import src.day_watcher as dw
    calls = _scan_harness(monkeypatch, spy_fails=True)
    with pytest.raises(RuntimeError, match="backend request timeout"):
        dw.run_intraday_scan(_et(date(2026, 12, 9), time(15, 55)))
    assert calls["mgmt"] == [None]
