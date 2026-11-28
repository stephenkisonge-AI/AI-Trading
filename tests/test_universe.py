"""Universe invariants — the two strands share one Alpaca paper account,
so their symbol sets must never overlap (cross-strand scoping)."""
from src.universe import CRYPTO_SYMBOLS, CRYPTO_SYMBOLS_NO_SLASH, UNIVERSE


def test_ltc_joined_the_crypto_universe():
    # Phase 10 rescreen, 2026-11-28 (docs/PHASE10_REVIEW.md).
    assert "LTC/USD" in CRYPTO_SYMBOLS
    assert "LTCUSD" in CRYPTO_SYMBOLS_NO_SLASH


def test_strands_never_share_a_symbol():
    assert not set(UNIVERSE) & set(CRYPTO_SYMBOLS)
    assert not set(UNIVERSE) & CRYPTO_SYMBOLS_NO_SLASH


def test_crypto_universe_has_no_duplicates():
    assert len(CRYPTO_SYMBOLS) == len(set(CRYPTO_SYMBOLS))
