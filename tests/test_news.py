"""src/news.py — tagging, windows, formatting, and fail-soft behaviour."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import src.news as news

UTC = timezone.utc
NOW = datetime(2026, 11, 24, 16, 21, tzinfo=UTC)


def _raw(minutes_ago, headline, symbols=("AAPL",), source="fiscal.ai"):
    return SimpleNamespace(created_at=NOW - timedelta(minutes=minutes_ago),
                           headline=headline, source=source,
                           symbols=list(symbols), url="https://x")


class _Client:
    def __init__(self, items=None, boom=False):
        self.items, self.boom, self.calls = items or [], boom, []

    def get_news(self, req):
        self.calls.append(req)
        if self.boom:
            raise RuntimeError("feed down")
        return SimpleNamespace(data={"news": self.items})


def test_tags_are_keyword_based_and_multi():
    assert news.tag_headline("Apple downgraded at Barclays, price target cut") == ["rating"]
    assert set(news.tag_headline("Microsoft to acquire X; SEC probe ongoing")) == {"deal", "legal"}
    assert news.tag_headline("Apple unveils new colors for iPhone") == []


def test_recent_material_respects_window_symbol_and_tags():
    items = news.fetch_news(["AAPL"], NOW - timedelta(hours=24), NOW, client=_Client([
        _raw(10, "Apple downgraded to Neutral"),            # material, fresh
        _raw(90, "Apple earnings beat estimates"),          # material, too old
        _raw(5, "Apple opens new store"),                   # not material
        _raw(5, "Nvidia upgraded", symbols=("NVDA",)),      # other symbol
    ]))
    got = news.recent_material(items, "AAPL", NOW, minutes=60)
    assert [n.headline for n in got] == ["Apple downgraded to Neutral"]


def test_news_for_alert_formats_context_and_shadow_line():
    block, shadow = news.news_for_alert("AAPL", NOW, client=_Client([
        _raw(10, "Apple downgraded to Neutral"),
        _raw(300, "Apple opens new store"),
    ]))
    assert block.startswith("📰 AAPL news")
    assert "10m ago [rating]: Apple downgraded to Neutral" in block
    assert "5h ago: Apple opens new store" in block
    assert "material_60m=1" in shadow and "would_block=YES" in shadow


def test_news_never_raises_and_returns_nothing_on_feed_errors():
    block, shadow = news.news_for_alert("AAPL", NOW, client=_Client(boom=True))
    assert block == ""
    assert "items_24h=0" in shadow and "would_block=no" in shadow


def test_crypto_symbols_are_queried_without_slash():
    c = _Client([])
    news.fetch_news(["BTC/USD"], NOW - timedelta(hours=1), NOW, client=c)
    assert c.calls[0].symbols in ("BTCUSD", ["BTCUSD"])
