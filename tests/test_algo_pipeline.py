"""algo_pipeline.py의 순수 함수 테스트 — 네트워크·API 키 불필요."""

from app.core.algo_pipeline import _build_signal_flags, _dedupe_news, _score_technical


# ── 뉴스 중복 제거 ───────────────────────────────────────────────────────────

def test_dedupe_news_removes_identical_headline_different_url():
    items = [
        {"headline": "Chevron starts drilling at new well", "url": "https://a.com/1"},
        {"headline": "Chevron starts drilling at new well", "url": "https://b.com/2"},
    ]
    out = _dedupe_news(items)
    assert len(out) == 1


def test_dedupe_news_removes_identical_url():
    items = [
        {"headline": "Headline A", "url": "https://a.com/1"},
        {"headline": "Headline A (updated)", "url": "https://a.com/1"},
    ]
    out = _dedupe_news(items)
    assert len(out) == 1


def test_dedupe_news_keeps_distinct_articles():
    items = [
        {"headline": "Company X beats earnings", "url": "https://a.com/1"},
        {"headline": "Company X announces buyback", "url": "https://a.com/2"},
    ]
    out = _dedupe_news(items)
    assert len(out) == 2


def test_dedupe_news_handles_missing_url():
    items = [
        {"headline": "Same headline", "url": ""},
        {"headline": "Same headline", "url": ""},
        {"headline": "Different headline", "url": ""},
    ]
    out = _dedupe_news(items)
    assert len(out) == 2


# ── 기술 점수 — 거래량·볼린저밴드 보너스/페널티 ───────────────────────────────

def _base_ta(**overrides):
    ta = {
        "ok": True, "rsi": 55, "macd": 0.1, "macd_hist": 0.05,
        "price": 100, "sma20": 98, "sma50": 95, "sma200": 90,
        "bb_upper": 110, "bb_lower": 90,
    }
    ta.update(overrides)
    return ta


def test_volume_confirms_uptrend_adds_points():
    low_vol = _score_technical(_base_ta(vol_ratio=1.0))[0]
    high_vol_up = _score_technical(_base_ta(vol_ratio=2.0))[0]
    assert high_vol_up > low_vol


def test_high_volume_on_downtrend_is_penalized():
    base = _score_technical(_base_ta(price=90, sma50=95, vol_ratio=1.0))[0]
    heavy_down = _score_technical(_base_ta(price=90, sma50=95, vol_ratio=2.0))[0]
    assert heavy_down < base


def test_bollinger_upper_breakout_reduces_score():
    # price·SMA는 고정하고 밴드 폭만 좁혀서 "밴드 상단 이탈"만 분리해서 본다
    inside = _score_technical(_base_ta())[0]
    overbought = _score_technical(_base_ta(bb_upper=95, bb_lower=80))[0]
    assert overbought < inside


def test_bollinger_lower_breakout_increases_score():
    inside = _score_technical(_base_ta())[0]
    oversold = _score_technical(_base_ta(bb_upper=120, bb_lower=105))[0]
    assert oversold > inside


# ── 신호 플래그 (모의투자 신호별 적중률 추적용) ───────────────────────────────

def test_build_signal_flags_captures_oversold_and_above_sma200():
    ta = _base_ta(rsi=28, price=100, sma50=95, sma200=90)
    flags = _build_signal_flags(ta, {}, {}, None)
    assert flags["rsi_oversold"] is True
    assert flags["rsi_overbought"] is False
    assert flags["above_sma200"] is True


def test_build_signal_flags_fundamental_and_macro():
    flags = _build_signal_flags(
        {"ok": False}, {"trailingPE": 8, "returnOnEquity": 0.3, "debtToEquity": 20}, {"VIX": {"price": 12}}, 20.0,
    )
    assert flags["low_per"] is True
    assert flags["high_roe"] is True
    assert flags["low_debt"] is True
    assert flags["vix_calm"] is True


def test_build_signal_flags_empty_on_missing_data():
    flags = _build_signal_flags({"ok": False}, {}, {}, None)
    assert flags == {}


def test_score_technical_stays_within_bounds():
    # 모든 신호가 최악으로 겹쳐도 0 밑으로 안 내려가야 한다
    worst = _score_technical(_base_ta(
        rsi=80, macd=-1, macd_hist=-1, price=80, sma50=95, sma200=100,
        vol_ratio=2.0, bb_upper=90, bb_lower=70,
    ))[0]
    assert 0 <= worst <= 30
