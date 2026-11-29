"""Market news for the trading strands (Phase 12, 2026-11-29).

Source: Alpaca's News API — the licensed feed that comes with the
account. It was Benzinga; since 2026-04-29 it serves fiscal.ai items, and
that date is also where its history begins. Paywalled sites (Reuters,
Bloomberg, FT, Benzinga Pro) and sites whose terms forbid automated
access (TradingView, Nasdaq) are deliberately NOT scraped.

Uses — none of them places or blocks a trade, by design, until a news
rule has evidence behind it (the replay needs history the feed doesn't
have before 2026-04-29):
  * context — the latest headlines for a symbol, appended to the
    qualified-setup Telegram alert;
  * shadow rule — whether a "material headline in the last 60 minutes"
    rule WOULD have blocked an entry, printed to stdout so the run-log
    archive accumulates the evidence to test it on the replay later.

Every function fails soft: news trouble must never stop a scan.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

UTC = timezone.utc
SHADOW_WINDOW_MIN = 60

# Transparent keyword tags — reviewable, deterministic, no model in the
# loop. A headline can carry several.
MATERIAL_PATTERNS: dict[str, re.Pattern] = {
    "earnings": re.compile(r"\b(earnings|results|eps|revenue|quarterly|guidance|outlook|forecast)\b", re.I),
    "rating": re.compile(r"\b(upgrades?|upgraded|downgrades?|downgraded|initiates?|price target|reiterates?)\b", re.I),
    "deal": re.compile(r"\b(acquires?|acquisition|acquire|merger|takeover|buyout)\b", re.I),
    "legal": re.compile(r"\b(sec|lawsuit|sued|sues|investigation|probe|antitrust|settlement|recall|subpoena)\b", re.I),
    "capital": re.compile(r"\b(offering|buyback|repurchase|dividend|stock split)\b", re.I),
    "regulatory": re.compile(r"\b(fda|approval|approves|approved|tariffs?|sanctions?|ban)\b", re.I),
    "halt": re.compile(r"\b(halt|halted|halts|trading suspended)\b", re.I),
}


@dataclass
class NewsItem:
    created_at: datetime
    headline: str
    source: str
    symbols: list[str]
    url: str = ""
    tags: list[str] = field(default_factory=list)


def tag_headline(headline: str) -> list[str]:
    return [name for name, pat in MATERIAL_PATTERNS.items() if pat.search(headline or "")]


def _client():
    from alpaca.data.historical.news import NewsClient
    return NewsClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"])


def fetch_news(symbols: Iterable[str], since: datetime,
               until: Optional[datetime] = None, limit: int = 50,
               client=None) -> list[NewsItem]:
    """Newest-first news for `symbols` in [since, until]. [] on any error."""
    syms = ",".join(s.replace("/", "") for s in symbols)
    try:
        from alpaca.data.requests import NewsRequest
        client = client or _client()
        resp = client.get_news(NewsRequest(symbols=syms, start=since,
                                           end=until or datetime.now(UTC),
                                           limit=limit, sort="desc"))
        raw = resp.data["news"] if hasattr(resp, "data") else resp.news
    except Exception as exc:
        print(f"[news] fetch failed for {syms}: {exc}", file=sys.stderr)
        return []
    items = []
    for n in raw:
        ts = n.created_at if n.created_at.tzinfo else n.created_at.replace(tzinfo=UTC)
        items.append(NewsItem(created_at=ts.astimezone(UTC), headline=n.headline,
                              source=str(n.source), symbols=list(n.symbols or []),
                              url=str(getattr(n, "url", "") or ""),
                              tags=tag_headline(n.headline)))
    return items


def recent_material(items: list[NewsItem], symbol: str, now: datetime,
                    minutes: int = SHADOW_WINDOW_MIN) -> list[NewsItem]:
    """Tagged items about `symbol` published in the last `minutes`."""
    cutoff = now.astimezone(UTC) - timedelta(minutes=minutes)
    sym = symbol.replace("/", "")
    return [n for n in items
            if n.tags and sym in n.symbols and cutoff <= n.created_at <= now.astimezone(UTC)]


def format_news_context(items: list[NewsItem], symbol: str, now: datetime,
                        max_items: int = 3) -> str:
    """'📰 News (24h)' block for an alert, or '' when there is none."""
    sym = symbol.replace("/", "")
    mine = [n for n in items if sym in n.symbols][:max_items]
    if not mine:
        return ""
    lines = [f"📰 {sym} news (last 24h, {mine[0].source}):"]
    for n in mine:
        age_min = int((now.astimezone(UTC) - n.created_at).total_seconds() // 60)
        age = f"{age_min}m" if age_min < 120 else f"{age_min // 60}h"
        tag = f" [{','.join(n.tags)}]" if n.tags else ""
        lines.append(f"  • {age} ago{tag}: {n.headline[:140]}")
    return "\n".join(lines)


def news_for_alert(symbol: str, now: datetime, client=None) -> tuple[str, str]:
    """(context block for the alert, one-line shadow-rule log). Never raises."""
    try:
        items = fetch_news([symbol], now - timedelta(hours=24), now, client=client)
        material = recent_material(items, symbol, now)
        shadow = (f"news-shadow {symbol.replace('/', '')} items_24h={len(items)} "
                  f"material_{SHADOW_WINDOW_MIN}m={len(material)} "
                  f"tags={sorted({t for n in material for t in n.tags})} "
                  f"would_block={'YES' if material else 'no'}")
        return format_news_context(items, symbol, now), shadow
    except Exception as exc:  # belt and braces — news must never stop a scan
        return "", f"news-shadow {symbol} error={exc}"
