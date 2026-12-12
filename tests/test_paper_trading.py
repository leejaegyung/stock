"""모의투자 의사결정 로직 — 순수 함수 테스트 (실제 자금 없음)."""

import json

from app.core.paper_trading import (
    breakdown_by,
    compute_pnl,
    position_size,
    should_exit,
    signal_breakdown,
    summarize_trades,
)


def test_position_size_basic():
    r = position_size(equity_krw=10_000_000, kelly_pct=10.0, price_krw=100_000)
    assert r["qty"] == 10          # 10% * 1000만 = 100만원 예산 / 10만원 = 10주
    assert r["weight_pct"] == 10.0


def test_position_size_capped_at_max():
    r = position_size(equity_krw=10_000_000, kelly_pct=90.0, price_krw=100_000)
    assert r["weight_pct"] == 25.0   # MAX_POSITION_PCT 캡
    assert r["qty"] == 25


def test_position_size_too_small_skips():
    r = position_size(equity_krw=10_000_000, kelly_pct=0.01, price_krw=100_000)
    assert r["qty"] == 0


def test_position_size_zero_equity_or_price():
    assert position_size(0, 10, 1000)["qty"] == 0
    assert position_size(1_000_000, 10, 0)["qty"] == 0


def test_should_exit_stop_priority_over_target():
    # 손절가와 목표가를 동시에 만족하는 극단적 상황이어도 손절이 우선
    hit = should_exit(entry_price=100, target1=110, target2=120, stop=95, current_price=95)
    assert hit["reason"] == "stop"


def test_should_exit_target2_before_target1():
    hit = should_exit(entry_price=100, target1=110, target2=120, stop=90, current_price=125)
    assert hit["reason"] == "target2"


def test_should_exit_target1():
    hit = should_exit(entry_price=100, target1=110, target2=120, stop=90, current_price=112)
    assert hit["reason"] == "target1"


def test_should_exit_verdict_sell():
    hit = should_exit(entry_price=100, target1=110, target2=120, stop=90, current_price=105, verdict="매도")
    assert hit["reason"] == "verdict_sell"


def test_should_exit_timeout():
    hit = should_exit(entry_price=100, target1=110, target2=120, stop=90, current_price=101,
                       days_held=100, max_hold_days=90)
    assert hit["reason"] == "timeout"


def test_should_exit_none_when_holding():
    assert should_exit(entry_price=100, target1=110, target2=120, stop=90, current_price=102) is None


def test_compute_pnl():
    r = compute_pnl(entry_price_krw=100_000, exit_price_krw=110_000, qty=10)
    assert r["pnl_krw"] == 100_000
    assert r["pnl_pct"] == 10.0

    loss = compute_pnl(entry_price_krw=100_000, exit_price_krw=90_000, qty=5)
    assert loss["pnl_krw"] == -50_000
    assert loss["pnl_pct"] == -10.0


def test_summarize_trades():
    trades = [
        {"pnl_pct": 5.0, "pnl_krw": 50_000},
        {"pnl_pct": -3.0, "pnl_krw": -30_000},
        {"pnl_pct": 8.0, "pnl_krw": 80_000},
        {"pnl_pct": None},  # 아직 청산 안 된 거래는 통계에서 제외
    ]
    s = summarize_trades(trades)
    assert s["count"] == 3
    assert s["wins"] == 2
    assert abs(s["win_rate"] - 2 / 3) < 1e-3
    assert s["total_pnl_krw"] == 100_000


def test_summarize_trades_empty():
    s = summarize_trades([])
    assert s["count"] == 0
    assert s["win_rate"] is None


def test_breakdown_by_groups_and_sorts_by_count():
    trades = [
        {"pnl_pct": 5.0, "pnl_krw": 50_000, "entry_source": "watchlist"},
        {"pnl_pct": -3.0, "pnl_krw": -30_000, "entry_source": "watchlist"},
        {"pnl_pct": 8.0, "pnl_krw": 80_000, "entry_source": "watchlist"},
        {"pnl_pct": 2.0, "pnl_krw": 20_000, "entry_source": "discovered"},
        {"pnl_pct": None, "entry_source": "discovered"},  # 미청산 — 제외
    ]
    out = breakdown_by(trades, "entry_source")
    assert out[0]["key"] == "watchlist"
    assert out[0]["count"] == 3
    assert out[1]["key"] == "discovered"
    assert out[1]["count"] == 1


def test_breakdown_by_missing_key_bucketed_as_unknown():
    trades = [{"pnl_pct": 1.0, "pnl_krw": 1000}]
    out = breakdown_by(trades, "entry_confidence_grade")
    assert out[0]["key"] == "미상"


def test_breakdown_by_empty():
    assert breakdown_by([], "entry_source") == []


# ── 신호별 실전 적중률 (signal_breakdown) ────────────────────────────────────

def _signal_trade(pnl_pct, **flags):
    return {"pnl_pct": pnl_pct, "pnl_krw": pnl_pct * 1000, "entry_signal_flags": json.dumps(flags)}


def test_signal_breakdown_splits_by_individual_flag():
    trades = (
        [_signal_trade(5.0, rsi_oversold=True, high_roe=True) for _ in range(5)]
        + [_signal_trade(-3.0, rsi_oversold=False, high_roe=True) for _ in range(5)]
    )
    out = {d["key"]: d for d in signal_breakdown(trades)}
    assert out["rsi_oversold"]["count"] == 5
    assert out["rsi_oversold"]["win_rate"] == 1.0
    assert out["high_roe"]["count"] == 10  # 둘 다 high_roe=True


def test_signal_breakdown_excludes_small_samples():
    trades = [_signal_trade(5.0, rsi_oversold=True) for _ in range(3)]  # MIN_TRACK_RECORD_N(5) 미만
    assert signal_breakdown(trades) == []


def test_signal_breakdown_ignores_trades_without_flags():
    trades = [{"pnl_pct": 1.0, "pnl_krw": 1000}] * 10  # entry_signal_flags 없음
    assert signal_breakdown(trades) == []


def test_signal_breakdown_sorted_by_win_rate_desc():
    trades = (
        [_signal_trade(5.0, good_signal=True) for _ in range(5)]
        + [_signal_trade(-5.0, bad_signal=True) for _ in range(5)]
    )
    out = signal_breakdown(trades)
    assert out[0]["key"] == "good_signal"
    assert out[0]["win_rate"] == 1.0
    assert out[1]["key"] == "bad_signal"
    assert out[1]["win_rate"] == 0.0
