"""Layer 1 순수 함수 테스트 — API 키 불필요."""

from app.core.confidence import analysis_confidence, improvement_hints

_FULL_COV = {
    "technical_ok": True, "has_ma200": True,
    "has_pe": True, "has_roe": True, "has_cashflow": True, "n_analysts": 20,
}
_NO_COV = {k: (0 if k == "n_analysts" else False) for k in _FULL_COV}

_ALIGN_BUY = {"n": 20, "rec_mean": 1.8, "target_gap_pct": 12.0, "dispersion": 0.2}


def _c(tech, fund, macro, news, cov=_FULL_COV, bulls=3, bears=1, nc=5,
       verdict="매수", analyst=_ALIGN_BUY, vol_ratio=None):
    return analysis_confidence(
        {"technical": tech, "fundamental": fund, "macro": macro, "news": news},
        cov, bulls, bears, nc,
        verdict=verdict, analyst=analyst, vol_ratio=vol_ratio,
    )


def test_all_aligned_bullish_high_confidence():
    r = _c(26, 34, 16, 8, bulls=5, bears=1, nc=6)
    assert r["grade"] == "상"
    assert r["score"] >= 68
    assert any("일치" in x for x in r["reasons"])


def test_conflicting_signals_lower_confidence():
    aligned = _c(26, 34, 16, 8)
    conflict = _c(27, 8, 15, 2, bulls=3, bears=3)   # 기술 강세 / 펀더 약세, 신호 팽팽
    assert conflict["score"] < aligned["score"]
    assert any("상충" in x or "팽팽" in x for x in conflict["reasons"])


def test_missing_data_penalized():
    full = _c(24, 30, 12, 6)
    sparse = _c(24, 30, 12, 6, cov=_NO_COV, nc=0)
    assert sparse["score"] < full["score"]
    assert any("누락" in x for x in sparse["reasons"])
    assert sparse["grade"] in ("중", "하")


def test_threshold_proximity_penalty_and_reason():
    # 종합 72 = 매수 경계선
    r = _c(22, 30, 12, 8)
    assert sum([22, 30, 12, 8]) == 72
    assert any("경계선" in x for x in r["reasons"])


def test_no_news_flagged():
    r = _c(24, 30, 12, 0, nc=0)
    assert any("뉴스 없음" in x for x in r["reasons"])


def test_score_bounds_and_factor_sum():
    r = _c(30, 40, 20, 10, bulls=8, bears=0, nc=10)
    assert 0 <= r["score"] <= 100
    assert sum(f["score"] for f in r["factors"]) == r["score"] or r["score"] == 100
    assert [f["max"] for f in r["factors"]] == [20, 24, 13, 21, 8, 14]
    assert sum(f["max"] for f in r["factors"]) == 100


def test_analyst_alignment_raises_confidence():
    base = _c(24, 30, 14, 4, analyst={"n": 2})            # 커버리지 없음
    aligned = _c(24, 30, 14, 4, verdict="매수", analyst=_ALIGN_BUY)
    contra = _c(24, 30, 14, 4, verdict="매수",
                analyst={"n": 18, "rec_mean": 4.1, "target_gap_pct": -14.0})
    assert aligned["score"] > base["score"]
    assert aligned["score"] > contra["score"]
    assert any("상반" in x for x in contra["reasons"])


# ── 애널리스트 커버리지 없을 때 기관투자자 보유 비중을 대체 신호로 사용 ──

def test_no_coverage_no_inst_data_stays_neutral():
    r = _c(24, 30, 14, 4, analyst={"n": 1})
    assert not any("기관투자자" in x for x in r["reasons"])


def test_no_coverage_high_inst_pct_gives_partial_credit():
    low_inst = _c(24, 30, 14, 4, analyst={"n": 1, "inst_pct": 10.0})
    high_inst = _c(24, 30, 14, 4, analyst={"n": 1, "inst_pct": 65.0})
    assert high_inst["score"] > low_inst["score"]
    assert any("기관투자자 보유 비중 65%" in x for x in high_inst["reasons"])
    assert any("취약" in x for x in low_inst["reasons"])


def test_hints_skip_analyst_warning_when_inst_pct_sufficient():
    low_cov = {**_FULL_COV, "n_analysts": 1}
    conf = _c(24, 30, 14, 4, cov=low_cov, analyst={"n": 1, "inst_pct": 60.0})
    hints = improvement_hints(conf, low_cov, 4, "US", analyst={"n": 1, "inst_pct": 60.0})
    assert not any("소형주" in h for h in hints)


def test_hints_warn_when_no_analyst_and_no_inst_data():
    low_cov = {**_FULL_COV, "n_analysts": 1}
    conf = _c(24, 30, 14, 4, cov=low_cov, analyst={"n": 1})
    hints = improvement_hints(conf, low_cov, 4, "US", analyst={"n": 1})
    assert any("소형주" in h for h in hints)


def test_volume_confirmation_bonus():
    quiet = _c(26, 30, 14, 5, bulls=5, bears=1, vol_ratio=1.0)
    loud = _c(26, 30, 14, 5, bulls=5, bears=1, vol_ratio=1.6)
    assert loud["score"] >= quiet["score"]
    assert any("거래가 실림" in x for x in loud["reasons"])


def test_grade_thresholds():
    assert _c(30, 40, 20, 10, bulls=9, bears=0, nc=10)["grade"] == "상"
    weak = _c(15, 18, 9, 4, cov=_NO_COV, bulls=1, bears=1, nc=0)
    assert weak["grade"] == "하"


def test_improvement_hints_kr_dart():
    conf = _c(20, 8, 10, 1, cov={**_NO_COV, "technical_ok": True}, nc=1)
    hints = improvement_hints(conf, {**_NO_COV, "technical_ok": True}, 1, "KR")
    assert any("DART" in h for h in hints)
    assert any("뉴스" in h for h in hints)


# ── 모의투자 실전 검증(track_record) — reasons에만 반영, score는 불변 ──

def _score(track_record=None):
    return analysis_confidence(
        {"technical": 26, "fundamental": 34, "macro": 16, "news": 8},
        _FULL_COV, 5, 1, 6, verdict="매수", analyst=_ALIGN_BUY, track_record=track_record,
    )


def test_track_record_not_shown_below_min_sample():
    r = _score(track_record={"상": {"count": 3, "win_rate": 0.8, "avg_pnl_pct": 5.0}})
    assert not any("실전 검증" in x for x in r["reasons"])


def test_track_record_shown_when_enough_samples():
    base = _score(track_record=None)
    r = _score(track_record={"상": {"count": 10, "win_rate": 0.6, "avg_pnl_pct": 3.2}})
    assert any("실전 검증" in x and "60%" in x for x in r["reasons"])
    assert r["score"] == base["score"]   # score/grade는 절대 바뀌지 않는다
    assert r["grade"] == base["grade"]


def test_track_record_warns_on_poor_performance():
    r = _score(track_record={"상": {"count": 10, "win_rate": 0.3, "avg_pnl_pct": -2.1}})
    assert any("실전 검증" in x and "기대보다 낮습니다" in x for x in r["reasons"])
