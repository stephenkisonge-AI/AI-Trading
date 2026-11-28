"""swing_runtime — closed-bar cut for the management pass (2026-11-28).

regime_for / runner_ctx_for used to drop the last bar blindly
(iloc[:-1]). When Alpaca has no partial bar yet (thin coin just after a
boundary) that drops a CLOSED bar. They now cut by timestamp, like the
watcher.
"""
from datetime import datetime, timedelta, timezone

import pandas as pd

import src.swing_runtime as rt


def _daily(n, last_start):
    idx = pd.date_range(end=last_start, periods=n, freq="1D", tz="UTC")
    return pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0,
                         "close": 1.0, "volume": 1.0}, index=idx)


def _capture_regime(monkeypatch, bars):
    seen = {}
    monkeypatch.setattr(rt, "get_bars", lambda s, tf, limit: bars)

    def fake_classify(df):
        seen["last"] = df.index[-1]
        seen["n"] = len(df)
        return "BEARISH"
    monkeypatch.setattr(rt, "classify_regime", fake_classify)
    return seen


def test_regime_keeps_last_closed_bar_when_no_partial_bar(monkeypatch):
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0,
                                               microsecond=0)
    yesterday = today - timedelta(days=1)
    seen = _capture_regime(monkeypatch, _daily(250, yesterday))  # no partial
    assert rt.regime_for("XTZ/USD") == "BEARISH"
    assert seen["n"] == 250
    assert seen["last"] == pd.Timestamp(yesterday)


def test_regime_drops_todays_partial_bar(monkeypatch):
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0,
                                               microsecond=0)
    seen = _capture_regime(monkeypatch, _daily(250, today))  # partial today
    rt.regime_for("BTC/USD")
    assert seen["n"] == 249
    assert seen["last"] == pd.Timestamp(today - timedelta(days=1))
