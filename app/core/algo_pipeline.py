"""
LLM-free algorithmic analysis pipeline.
STOCK_ANALYST_SERVICE.md §4 공식을 그대로 코드로 구현.
Claude API 없이 동작. formulas.py의 순수 함수 사용.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pandas as pd

from app.core.chart_patterns import detect_pattern, support_resistance_break
from app.core.confidence import analysis_confidence, improvement_hints
from app.core.formulas import (
    cashflow_pattern, cape_judgment, per_roe_judgment,
    expected_value, half_kelly,
)
from app.core.datasources.us import USDataSource
from app.core.datasources.kr import KRDataSource
from app.core.trade_plan import fmt_px, trade_plan, trade_plan_md

logger = logging.getLogger(__name__)


# ── 긍정/부정 키워드 (한영) ──────────────────────────────────────────────────

_POS_KW = [
    "beat", "exceed", "record", "growth", "surge", "rally", "upgrade",
    "dividend", "buyback", "expansion", "partnership", "acquisition",
    "호실적", "실적 초과", "신기록", "성장", "급등", "배당", "자사주",
    "상향", "확장", "파트너십", "인수", "수익 증가", "매출 증가",
    "영업이익 증가", "흑자전환", "신제품", "수주", "흑자",
]
_NEG_KW = [
    "miss", "decline", "fall", "drop", "lawsuit", "investigation", "recall",
    "downgrade", "bankruptcy", "loss", "fraud", "warning", "cut", "risk",
    "실적 부진", "어닝쇼크", "감소", "하락", "소송", "조사", "리콜",
    "하향", "파산", "적자", "분식", "경고", "구조조정",
    "매출 감소", "영업손실", "이익 감소", "가이던스 하향",
]


# ── 1. 가격 데이터 ───────────────────────────────────────────────────────────

def _yf_symbol(ticker: str, market: str) -> str:
    return f"{ticker}.KS" if market.upper() == "KR" else ticker


def _fetch_price_df(ticker: str, market: str, period: str = "1y") -> pd.DataFrame:
    try:
        import yfinance as yf
        sym = _yf_symbol(ticker, market)
        df = yf.download(sym, period=period, auto_adjust=True, progress=False)
        if df.empty and market.upper() == "KR":
            df = yf.download(f"{ticker}.KQ", period=period, auto_adjust=True, progress=False)
        # flatten MultiIndex (yfinance ≥0.2.x sometimes returns it)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        return df
    except Exception as e:
        logger.warning("Price fetch failed %s: %s", ticker, e)
        return pd.DataFrame()


# ── 2. 기술적 지표 계산 ──────────────────────────────────────────────────────

def _rsi(series: pd.Series, n: int = 14) -> float:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))
    return float(rsi.iloc[-1]) if len(rsi) else 50.0


def _macd(series: pd.Series) -> tuple[float, float, float]:
    """Returns (macd_line, signal_line, histogram)."""
    ema12 = series.ewm(span=12, adjust=False).mean()
    ema26 = series.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    sig  = macd.ewm(span=9, adjust=False).mean()
    return float(macd.iloc[-1]), float(sig.iloc[-1]), float((macd - sig).iloc[-1])


def _technical_indicators(df: pd.DataFrame) -> dict:
    if df.empty or "Close" not in df.columns or len(df) < 30:
        return {"ok": False}

    close = df["Close"].dropna()
    if len(close) < 30:
        return {"ok": False}

    price   = float(close.iloc[-1])
    sma20   = float(close.rolling(20).mean().iloc[-1])
    sma50   = float(close.rolling(50).mean().iloc[-1]) if len(close) >= 50 else sma20
    sma200  = float(close.rolling(200).mean().iloc[-1]) if len(close) >= 200 else None
    bb_std  = float(close.rolling(20).std().iloc[-1])
    bb_upper = sma20 + 2 * bb_std
    bb_lower = sma20 - 2 * bb_std

    rsi_val      = _rsi(close)
    macd_l, macd_s, macd_h = _macd(close)

    ret_1m  = (price / float(close.iloc[-22]) - 1) * 100 if len(close) >= 22 else None
    ret_3m  = (price / float(close.iloc[-66]) - 1) * 100 if len(close) >= 66 else None
    ret_6m  = (price / float(close.iloc[-130]) - 1) * 100 if len(close) >= 130 else None

    vol = df["Volume"].dropna() if "Volume" in df.columns else pd.Series()
    vol_ratio = (float(vol.iloc[-1]) / float(vol.rolling(20).mean().iloc[-1])
                 if not vol.empty and len(vol) >= 20 else None)

    # ATR(14) · 스윙 고저 — 매매 가격대 계산용
    has_hl = {"High", "Low"}.issubset(df.columns)
    if has_hl:
        high, low = df["High"].astype(float), df["Low"].astype(float)
        prev_c = close.shift()
        tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
        atr14 = float(tr.rolling(14).mean().iloc[-1]) if len(tr) >= 14 else float(tr.mean())
        hi_20 = float(high.tail(20).max()); lo_20 = float(low.tail(20).min())
        hi_52w = float(high.tail(252).max()); lo_52w = float(low.tail(252).min())
    else:
        atr14 = float(close.diff().abs().rolling(14).mean().iloc[-1]) if len(close) >= 14 else price * 0.02
        hi_20 = float(close.tail(20).max()); lo_20 = float(close.tail(20).min())
        hi_52w = float(close.tail(252).max()); lo_52w = float(close.tail(252).min())

    return {
        "ok": True, "price": price,
        "rsi": round(rsi_val, 1),
        "macd": round(macd_l, 4), "macd_sig": round(macd_s, 4), "macd_hist": round(macd_h, 4),
        "sma20": round(sma20, 2), "sma50": round(sma50, 2),
        "sma200": round(sma200, 2) if sma200 else None,
        "bb_upper": round(bb_upper, 2), "bb_lower": round(bb_lower, 2),
        "atr14": round(atr14, 2) if atr14 else None,
        "hi_20": round(hi_20, 2), "lo_20": round(lo_20, 2),
        "hi_52w": round(hi_52w, 2), "lo_52w": round(lo_52w, 2),
        "ret_1m": round(ret_1m, 1) if ret_1m is not None else None,
        "ret_3m": round(ret_3m, 1) if ret_3m is not None else None,
        "ret_6m": round(ret_6m, 1) if ret_6m is not None else None,
        "vol_ratio": round(vol_ratio, 2) if vol_ratio else None,
    }


# ── 3. 기술적 점수 (0 ~ 30) ──────────────────────────────────────────────────

def _score_technical(ta: dict) -> tuple[int, list[str]]:
    if not ta.get("ok"):
        return 15, ["가격 데이터 부족 — 기본값"]

    score = 0
    notes: list[str] = []

    # RSI (0-10)
    r = ta["rsi"]
    if   r < 25:  score += 10; notes.append(f"RSI {r} — 극도 과매도 (반등 신호)")
    elif r < 35:  score += 8;  notes.append(f"RSI {r} — 과매도")
    elif r < 50:  score += 6;  notes.append(f"RSI {r} — 중립-강세")
    elif r < 65:  score += 4;  notes.append(f"RSI {r} — 중립")
    elif r < 75:  score += 2;  notes.append(f"RSI {r} — 과매수 경계")
    else:         score += 0;  notes.append(f"RSI {r} — 과매수 (조정 위험)")

    # MACD (0-10)
    h = ta["macd_hist"]
    m = ta["macd"]
    if   h > 0 and m > 0:  score += 10; notes.append("MACD 골든크로스 + 양전환")
    elif h > 0:             score += 6;  notes.append("MACD 골든크로스")
    elif h < 0 and m < 0:  score += 0;  notes.append("MACD 데드크로스 + 음전환")
    else:                   score += 2;  notes.append("MACD 약세")

    # SMA 포지션 (0-10)
    p = ta["price"]
    s200 = ta.get("sma200")
    s50  = ta["sma50"]
    if s200:
        if p > s50 > s200:  score += 10; notes.append(f"주가 > SMA50 > SMA200 (강한 상승추세)")
        elif p > s200:      score += 6;  notes.append(f"주가 200일선 위 (중기 강세)")
        elif p > s50:       score += 3;  notes.append(f"주가 50일선 위, 200일선 아래")
        else:               score += 0;  notes.append(f"주가 200일선 아래 (약세)")
    else:
        score += 5  # 데이터 부족 시 중립

    # 거래량·볼린저밴드 확인 보너스/페널티 (-2 ~ +2) — vol_ratio·bb_upper/lower는
    # 이미 _technical_indicators()가 계산해두고도 점수에는 안 쓰고 있던 값들.
    # 추세에 거래량이 실제로 동반되는지(거래량 없는 상승·하락은 신뢰도가 낮다),
    # 볼린저밴드 안에서 가격 위치가 RSI와는 다른 각도에서 과열·과매도를 보여준다.
    vr = ta.get("vol_ratio")
    if vr is not None:
        trend_up = p > s50
        if vr > 1.5 and trend_up:
            score += 2; notes.append(f"거래량 평균 대비 {vr:.1f}배 — 상승에 거래량 동반 (신뢰도 높음)")
        elif vr > 1.5 and not trend_up:
            score -= 1; notes.append(f"거래량 평균 대비 {vr:.1f}배 — 하락에 거래량 동반 (매도 압력 뚜렷)")
        elif vr < 0.6:
            notes.append(f"거래량 평균 대비 {vr:.1f}배 — 거래량 저조, 추세 신뢰도 낮음")

    bb_u, bb_l = ta.get("bb_upper"), ta.get("bb_lower")
    if bb_u and bb_l and bb_u > bb_l:
        pos = (p - bb_l) / (bb_u - bb_l)
        if pos > 1.0:
            score -= 1; notes.append("볼린저밴드 상단 이탈 — 단기 과열 경계")
        elif pos < 0.0:
            score += 1; notes.append("볼린저밴드 하단 이탈 — 과매도 반등 기대")

    return min(max(score, 0), 30), notes


# ── 4. 펀더멘털 점수 (0 ~ 40) ────────────────────────────────────────────────

def _score_fundamental(fund: dict, sector_pe: float | None = None) -> tuple[int, list[str]]:
    score = 0
    notes: list[str] = []
    info = fund.get("info", {})

    # P/E (0-10) — 업종 평균 PER(섹터 ETF)을 구할 수 있으면 상대 비교,
    # 없으면(KR·ETF·매핑 안 되는 섹터) 기존 절대 컷오프로 대체
    pe = info.get("trailingPE") or info.get("forwardPE")
    if pe and pe > 0 and sector_pe and sector_pe > 0:
        ratio = pe / sector_pe
        if   ratio < 0.7:  score += 10; notes.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 {ratio:.2f}배, 매우 저평가")
        elif ratio < 0.9:  score += 8;  notes.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 {ratio:.2f}배, 저평가")
        elif ratio < 1.1:  score += 6;  notes.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 {ratio:.2f}배, 업종 평균 수준")
        elif ratio < 1.3:  score += 4;  notes.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 {ratio:.2f}배, 다소 고평가")
        elif ratio < 1.6:  score += 2;  notes.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 {ratio:.2f}배, 고평가")
        else:              score += 0;  notes.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 {ratio:.2f}배, 매우 고평가")
    elif pe and pe > 0:
        if   pe < 10:  score += 10; notes.append(f"P/E {pe:.1f} — 매우 저평가")
        elif pe < 15:  score += 8;  notes.append(f"P/E {pe:.1f} — 저평가")
        elif pe < 20:  score += 6;  notes.append(f"P/E {pe:.1f} — 적정")
        elif pe < 25:  score += 4;  notes.append(f"P/E {pe:.1f} — 다소 고평가")
        elif pe < 35:  score += 2;  notes.append(f"P/E {pe:.1f} — 고평가")
        else:          score += 0;  notes.append(f"P/E {pe:.1f} — 매우 고평가")
    else:
        score += 4

    # ROE (0-10)
    roe = info.get("returnOnEquity")
    if roe is not None:
        rp = roe * 100
        if   rp > 25:  score += 10; notes.append(f"ROE {rp:.1f}% — 최우량")
        elif rp > 20:  score += 8;  notes.append(f"ROE {rp:.1f}% — 우량")
        elif rp > 15:  score += 6;  notes.append(f"ROE {rp:.1f}% — 양호")
        elif rp > 10:  score += 4;  notes.append(f"ROE {rp:.1f}% — 보통")
        elif rp > 0:   score += 2;  notes.append(f"ROE {rp:.1f}% — 낮음")
        else:          score += 0;  notes.append(f"ROE {rp:.1f}% — 자본 훼손")
    else:
        score += 4

    # 부채비율 (0-8)
    de = info.get("debtToEquity")
    if de is not None:
        if   de < 30:   score += 8; notes.append(f"부채비율 {de:.0f}% — 매우 안정")
        elif de < 70:   score += 6; notes.append(f"부채비율 {de:.0f}% — 안정")
        elif de < 120:  score += 4; notes.append(f"부채비율 {de:.0f}% — 보통")
        elif de < 200:  score += 2; notes.append(f"부채비율 {de:.0f}% — 높음")
        else:           score += 0; notes.append(f"부채비율 {de:.0f}% — 위험")
    else:
        score += 3

    # 이익 성장률 (0-8)
    growth = info.get("earningsGrowth") or info.get("revenueGrowth")
    if growth is not None:
        gp = growth * 100
        if   gp > 20:  score += 8; notes.append(f"이익성장 {gp:.1f}% — 강한 성장")
        elif gp > 10:  score += 6; notes.append(f"이익성장 {gp:.1f}% — 양호")
        elif gp > 5:   score += 4; notes.append(f"이익성장 {gp:.1f}% — 보통")
        elif gp > 0:   score += 2; notes.append(f"이익성장 {gp:.1f}% — 저성장")
        else:          score += 0; notes.append(f"이익성장 {gp:.1f}% — 역성장")
    else:
        score += 3

    # 순이익률 보너스 (0-4)
    margin = info.get("profitMargins")
    if margin is not None:
        mp = margin * 100
        if   mp > 20:  score += 4; notes.append(f"순이익률 {mp:.1f}% — 우수")
        elif mp > 10:  score += 2; notes.append(f"순이익률 {mp:.1f}% — 양호")
        elif mp < 0:   score -= 2; notes.append(f"순이익률 {mp:.1f}% — 적자 수익성")

    # 배당 보너스 (0-4)
    div = info.get("dividendYield")
    if div and div > 0:
        dp = div * 100
        if   dp > 4:  score += 4; notes.append(f"배당수익률 {dp:.2f}% — 고배당")
        elif dp > 2:  score += 2; notes.append(f"배당수익률 {dp:.2f}% — 양호")
        else:         score += 1; notes.append(f"배당수익률 {dp:.2f}%")

    # PEG (성장 대비 밸류에이션, -2 ~ +3) — 높은 P/E가 성장으로 정당화되는지
    peg = info.get("pegRatio") or info.get("trailingPegRatio")
    if peg and peg > 0:
        if   peg < 1.0:  score += 3; notes.append(f"PEG {peg:.2f} — 성장 대비 저평가")
        elif peg < 1.5:  score += 1; notes.append(f"PEG {peg:.2f} — 적정")
        elif peg > 3.0:  score -= 2; notes.append(f"PEG {peg:.2f} — 성장 대비 고평가")

    return min(max(score, 0), 40), notes


# ── 5. 거시 점수 (0 ~ 20) ────────────────────────────────────────────────────

def _parse_float(val) -> float | None:
    try:
        return float(str(val).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


# 거시지표 키: 구(한글 스칼라) · 신(snake_case dict {price/value}) 모두 대응
_MACRO_ALIASES = {
    "VIX": ("VIX", "vix"),
    "CAPE": ("CAPE", "cape"),
    "10Y 금리": ("10Y 금리", "10Y", "bonds_10y"),
    "Gold": ("Gold", "gold"),
    "USD/KRW": ("USD/KRW", "usd_krw"),
    "S&P 500": ("S&P 500", "sp500"),
}


def _mv(macro: dict, key: str) -> float | None:
    """거시 지표 스칼라 값을 형태 무관하게 추출."""
    if not macro:
        return None
    for k in _MACRO_ALIASES.get(key, (key,)):
        if k in macro and macro[k] is not None:
            v = macro[k]
            if isinstance(v, dict):
                v = v.get("price", v.get("value"))
            f = _parse_float(v)
            if f is not None:
                return f
    return None


# ── 업종 상대 밸류에이션 — 절대 PER 컷오프 대신 업종 평균과 비교 ──────────────
#
# yfinance의 sector(GICS 대분류)를 SPDR 섹터 ETF에 매핑해, 그 ETF 자체의
# trailingPE를 "업종 평균 PER" 근사치로 쓴다 — 개별 종목 수백 개를 모아 평균
# 내는 대신 이미 시가총액 가중 평균이 계산되어 있는 ETF의 PER을 그대로
# 재사용하는 것 (추가 API 호출 1건, 24시간 캐시).
#
# 업종 평균 ROE는 실시간으로 구하기 어려워(ETF는 ROE를 보고하지 않음),
# 장기 평균값에 대한 통상적 근사치를 고정 테이블로 둔다 — 참고용 상대비교
# 목적이며 "업종 평균 ROE"를 정밀하게 주장하는 것은 아니다.
_SECTOR_TO_ETF: dict[str, str] = {
    "Technology": "XLK",
    "Communication Services": "XLC",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Healthcare": "XLV",
    "Financial Services": "XLF",
    "Financial": "XLF",
    "Industrials": "XLI",
    "Energy": "XLE",
    "Basic Materials": "XLB",
    "Real Estate": "XLRE",
    "Utilities": "XLU",
}
_SECTOR_AVG_ROE: dict[str, float] = {
    "Technology": 25.0, "Communication Services": 15.0, "Consumer Cyclical": 18.0,
    "Consumer Defensive": 20.0, "Healthcare": 18.0, "Financial Services": 12.0,
    "Financial": 12.0, "Industrials": 16.0, "Energy": 10.0, "Basic Materials": 12.0,
    "Real Estate": 8.0, "Utilities": 10.0,
}
_sector_pe_cache: dict[str, tuple[float, float]] = {}
_SECTOR_PE_TTL = 24 * 3600


def _sector_avg_pe(sector: str | None) -> float | None:
    """섹터 SPDR ETF의 trailingPE를 업종 평균 PER 근사치로 (24h 캐시, 실패 시 None)."""
    etf = _SECTOR_TO_ETF.get(sector or "")
    if not etf:
        return None
    import time as _time
    now = _time.time()
    hit = _sector_pe_cache.get(etf)
    if hit and now - hit[0] < _SECTOR_PE_TTL:
        return hit[1]
    try:
        import yfinance as yf
        pe = yf.Ticker(etf).info.get("trailingPE")
        if pe:
            _sector_pe_cache[etf] = (now, float(pe))
            return float(pe)
    except Exception as e:
        logger.debug("sector PE fetch failed (%s): %s", etf, e)
    return hit[1] if hit else None


def _peer_sector_avg(ds, ticker: str, market: str) -> tuple[float | None, float | None]:
    """DataSourceBase.get_peers()로 실제 동종업계 비교기업(최대 5개)의 중앙값
    PER·ROE를 구한다 — US/KR 공통 인터페이스라 두 시장 모두 동작한다.

    ETF 평균(_sector_avg_pe)보다 더 구체적인 비교(실제 경쟁사 vs 섹터 전체
    평균)라서 이쪽을 우선 쓴다. KR은 roe가 이미 %(네이버) 단위, US는
    yfinance의 소수(0.25=25%) 단위라 여기서 %로 통일한다. 평균이 아니라
    중앙값을 쓰는 이유: 소형 피어 1개가 극단적 PER(예: 100배 이상)을 가지면
    3~5개짜리 표본 평균은 그 하나에 통째로 휘둘리는데, 중앙값은 그렇지 않다.
    """
    try:
        peers = ds.get_peers(ticker).get("peers", []) or []
    except Exception as e:
        logger.debug("peer fetch failed for %s: %s", ticker, e)
        return None, None

    pers = [p["per"] for p in peers if p.get("per") and p["per"] > 0]
    raw_roes = [p["roe"] for p in peers if p.get("roe") is not None]
    roes = raw_roes if market.upper() == "KR" else [r * 100 for r in raw_roes]

    import statistics
    med_pe = round(statistics.median(pers), 2) if pers else None
    med_roe = round(statistics.median(roes), 1) if roes else None
    return med_pe, med_roe


def _analyst_consensus(info: dict, price: float | None) -> dict:
    """yfinance info → 월가 컨센서스 요약 (확신도 외부 검증용).

    inst_pct(기관투자자 보유 비중)는 애널리스트 커버리지가 없는 소형주·해외
    ADR에서 대신 쓸 수 있는 대체 외부검증 신호 — 커버리지 여부와 무관하게
    항상 채워둔다 (confidence.py 쪽에서 커버리지 없을 때만 실제로 사용).
    """
    n = int(info.get("numberOfAnalystOpinions") or 0)
    rec = info.get("recommendationMean")
    tgt = info.get("targetMeanPrice")
    hi, lo = info.get("targetHighPrice"), info.get("targetLowPrice")
    inst = info.get("heldPercentInstitutions")
    out: dict = {
        "n": n,
        "rec_mean": round(float(rec), 2) if rec else None,
        "rec_key": info.get("recommendationKey"),
        "target_mean": round(float(tgt), 2) if tgt else None,
        "inst_pct": round(float(inst) * 100, 1) if inst is not None else None,
    }
    if tgt and price:
        out["target_gap_pct"] = round((float(tgt) / price - 1) * 100, 1)
    if hi and lo and tgt:
        out["dispersion"] = round((float(hi) - float(lo)) / float(tgt), 2)
    return out


def _score_macro(macro: dict) -> tuple[int, list[str]]:
    score = 0
    notes: list[str] = []

    # VIX (0-8)
    vix = _mv(macro, "VIX")
    if vix is not None:
        if   vix < 15:  score += 8; notes.append(f"VIX {vix:.1f} — 시장 안정")
        elif vix < 20:  score += 6; notes.append(f"VIX {vix:.1f} — 보통")
        elif vix < 25:  score += 4; notes.append(f"VIX {vix:.1f} — 경계")
        elif vix < 30:  score += 2; notes.append(f"VIX {vix:.1f} — 공포")
        else:           score += 0; notes.append(f"VIX {vix:.1f} — 극도의 공포")
    else:
        score += 4

    # CAPE (0-8)
    cape = _mv(macro, "CAPE")
    if cape is not None:
        j = cape_judgment(cape)
        if   cape < 20:  score += 8; notes.append(f"CAPE {cape:.1f} — {j}")
        elif cape < 25:  score += 6; notes.append(f"CAPE {cape:.1f} — {j}")
        elif cape < 30:  score += 4; notes.append(f"CAPE {cape:.1f} — {j}")
        elif cape < 35:  score += 2; notes.append(f"CAPE {cape:.1f} — {j}")
        else:            score += 0; notes.append(f"CAPE {cape:.1f} — {j} (시장 위험)")
    else:
        score += 4

    # 10Y 금리 (0-4)  높을수록 주식 밸류에이션 부담
    rate = _mv(macro, "10Y 금리")
    if rate is not None:
        if   rate < 3:   score += 4; notes.append(f"10Y 금리 {rate:.2f}% — 주식 우호적")
        elif rate < 4:   score += 2; notes.append(f"10Y 금리 {rate:.2f}% — 중립")
        elif rate < 5:   score += 1; notes.append(f"10Y 금리 {rate:.2f}% — 부담")
        else:            score += 0; notes.append(f"10Y 금리 {rate:.2f}% — 높은 금리 부담")
    else:
        score += 2

    return min(score, 20), notes


# ── 6. 뉴스 점수 (0 ~ 10) ────────────────────────────────────────────────────

def _dedupe_news(news_items: list[dict]) -> list[dict]:
    """같은 사건을 다룬 와이어기사가 여러 매체에 실리면 헤드라인이 동일하거나
    거의 동일한 경우가 많다 — URL이 다르더라도(=기존 url_hash 중복제거로는
    못 거름) 감성 점수가 한 사건을 여러 번 세지 않도록 먼저 걸러낸다.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for item in news_items:
        url = (item.get("url") or "").strip()
        norm = re.sub(r"[^0-9a-z가-힣]+", "", (item.get("headline") or "").lower())
        key = url or norm
        if (key and key in seen) or (norm and norm in seen):
            continue
        if key:
            seen.add(key)
        if norm:
            seen.add(norm)
        out.append(item)
    return out


def _score_news(news_items: list[dict]) -> tuple[int, list[str]]:
    if not news_items:
        return 5, []

    pos = neg = 0
    headlines: list[str] = []

    for item in news_items[:10]:
        text = (item.get("headline", "") + " " + item.get("summary", "")).lower()
        p = sum(1 for kw in _POS_KW if kw.lower() in text)
        n = sum(1 for kw in _NEG_KW if kw.lower() in text)
        tag = "촉매" if p > n else ("저해" if n > p else "중립")
        if p > n:  pos += 1
        if n > p:  neg += 1
        h = item.get("headline", "")[:60]
        headlines.append(f"[{tag}] {h}")

    total = pos + neg or 1
    score = int(5 + (pos - neg) / total * 5)
    return max(0, min(10, score)), headlines[:5]


# ── 6b. 신호 플래그 (모의투자 신호별 실전 적중률 추적용) ──────────────────────

def _build_signal_flags(ta: dict, info: dict, macro: dict, sector_pe: float | None) -> dict:
    """진입 시점에 어떤 개별 신호가 켜져 있었는지 불리언으로 남긴다.

    지금까지는 "확신도 등급(상/중/하)"별 모의투자 승률만 추적했는데, 그건 여러
    신호가 섞인 종합점수 기준이라 "RSI 과매도가 실제로 잘 맞는지" 같은 개별
    신호의 예측력은 알 수 없었다. 이 플래그를 PaperTrade에 심어두면
    paper_trading.signal_breakdown()으로 신호 단위 승률을 나중에 뽑을 수 있다
    — 가중치를 코드로 자동 조정하진 않고, 사람이 보고 점수표를 고칠 근거로 쓴다.
    """
    flags: dict = {}
    if ta.get("ok"):
        flags["rsi_oversold"] = ta["rsi"] < 35
        flags["rsi_overbought"] = ta["rsi"] > 65
        flags["macd_golden_cross"] = ta["macd_hist"] > 0
        flags["macd_dead_cross"] = ta["macd_hist"] < 0 and ta["macd"] < 0
        if ta.get("sma200"):
            flags["above_sma200"] = ta["price"] > ta["sma200"]
        vr = ta.get("vol_ratio")
        if vr is not None:
            flags["volume_confirmed_uptrend"] = vr > 1.5 and ta["price"] > ta["sma50"]

    pe = info.get("trailingPE") or info.get("forwardPE")
    if pe:
        ref = sector_pe or 20.0
        flags["low_per"] = pe < ref * 0.9
        flags["high_per"] = pe > ref * 1.3
    roe = info.get("returnOnEquity")
    if roe is not None:
        flags["high_roe"] = roe * 100 >= 20
    de = info.get("debtToEquity")
    if de is not None:
        flags["low_debt"] = de < 50
        flags["high_debt"] = de > 150

    vix = _mv(macro, "VIX")
    if vix is not None:
        flags["vix_calm"] = vix < 15
        flags["vix_fear"] = vix > 25

    return flags


# ── 7. Bull / Bear 신호 추출 ─────────────────────────────────────────────────

def _bull_signals(ta: dict, fund: dict, macro: dict, sector_pe: float | None = None) -> list[str]:
    sigs: list[str] = []
    info = fund.get("info", {})

    if ta.get("ok"):
        if ta["rsi"] < 35:
            sigs.append(f"RSI {ta['rsi']} — 과매도 반등 잠재력")
        if ta["macd_hist"] > 0:
            sigs.append("MACD 골든크로스 — 단기 상승 모멘텀")
        if ta.get("sma200") and ta["price"] > ta["sma200"]:
            sigs.append("200일 이동평균 위 — 중기 강세 구간")
        if ta.get("ret_1m") and ta["ret_1m"] > 5:
            sigs.append(f"1개월 수익률 +{ta['ret_1m']}% — 강한 모멘텀")

    pe  = info.get("trailingPE") or info.get("forwardPE")
    roe = info.get("returnOnEquity")
    div = info.get("dividendYield")

    if pe and sector_pe and pe < sector_pe * 0.7:
        sigs.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 저평가")
    elif pe and not sector_pe and 0 < pe < 15:
        sigs.append(f"P/E {pe:.1f} — 저평가 밸류에이션")
    if roe and roe > 0.20:
        sigs.append(f"ROE {roe*100:.1f}% — 높은 자본 수익성")
    if div and div > 0.03:
        sigs.append(f"배당수익률 {div*100:.2f}% — 안정적 수익원")

    cf = fund.get("cashflow", {})
    if cf.get("operating") and cf["operating"] > 0:
        pat = cashflow_pattern(cf.get("operating", 0), cf.get("investing", 0), cf.get("financing", 0))
        if "우량" in pat or "성장" in pat:
            sigs.append(f"현금흐름 패턴: {pat}")

    return sigs


def _bear_signals(ta: dict, fund: dict, macro: dict, sector_pe: float | None = None) -> list[str]:
    sigs: list[str] = []
    info = fund.get("info", {})

    if ta.get("ok"):
        if ta["rsi"] > 70:
            sigs.append(f"RSI {ta['rsi']} — 과매수 (단기 조정 위험)")
        if ta["macd_hist"] < 0 and ta["macd"] < 0:
            sigs.append("MACD 데드크로스 — 하락 추세 지속")
        if ta.get("sma200") and ta["price"] < ta["sma200"]:
            sigs.append("200일 이동평균 아래 — 중기 약세")
        if ta.get("ret_3m") and ta["ret_3m"] < -10:
            sigs.append(f"3개월 수익률 {ta['ret_3m']}% — 하락 추세")

    pe = info.get("trailingPE") or info.get("forwardPE")
    de = info.get("debtToEquity")
    margin = info.get("profitMargins")
    eg = info.get("earningsGrowth")

    if pe and sector_pe and pe > sector_pe * 1.6:
        sigs.append(f"P/E {pe:.1f} — 업종 평균({sector_pe:.1f}) 대비 고평가 위험")
    elif pe and not sector_pe and pe > 35:
        sigs.append(f"P/E {pe:.1f} — 고평가 위험")
    if de and de > 200:
        sigs.append(f"부채비율 {de:.0f}% — 재무 레버리지 위험")
    if margin is not None and margin < 0:
        sigs.append(f"순이익률 {margin*100:.1f}% — 수익성 적자")
    if eg is not None and eg < -0.1:
        sigs.append(f"이익 성장률 {eg*100:.1f}% — 역성장")

    vix = _mv(macro, "VIX")
    if vix and vix > 25:
        sigs.append(f"VIX {vix:.1f} — 시장 공포 구간")

    cape = _mv(macro, "CAPE")
    if cape and cape > 35:
        sigs.append(f"CAPE {cape:.1f} — 시장 전체 버블 경고")

    return sigs


# ── 8. 계량 검증 §4.1-4.5 ────────────────────────────────────────────────────

def _quant_metrics(
    ts: int, fs: int, ms: int, fund: dict, macro: dict,
    sector_pe: float | None = None, sector_roe: float | None = None,
) -> dict:
    """
    §4.1 기대값, §4.2 하프켈리, §4.3 현금흐름 패턴, §4.4 CAPE, §4.5 PER/ROE.
    승률·손익비는 추정치임을 명시 (STOCK_ANALYST_SERVICE.md §4.2 주의).
    """
    total = ts + fs + ms

    # 승률 추정: 종합점수 0-100 → 0.25~0.75 선형 매핑
    win_prob = round(0.25 + total / 100 * 0.50, 2)
    win_prob = max(0.25, min(0.75, win_prob))

    # 기대이익·손실 추정 (펀더멘털 품질 반영)
    exp_gain = 8.0 + (fs / 40) * 12.0   # 8~20%
    exp_loss = 15.0 - (fs / 40) * 5.0   # 10~15%

    ev  = expected_value(win_prob, exp_gain, exp_loss)
    hk  = half_kelly(win_prob, exp_gain / exp_loss)
    hk  = max(0.0, min(hk, 0.25))        # 최대 25% 캡

    # §4.5 밸류에이션 — 업종 평균 PER·ROE(호출자가 peer 평균/ETF/근사 테이블
    # 순으로 이미 계산해 넘겨줌)와 실제로 비교한다. 둘 다 못 구하면 생략 —
    # 예전처럼 종목 자신의 PER×1.1/ROE×0.9와 비교하는 항상-참인 비교는 하지 않는다.
    info = fund.get("info", {})
    pe   = info.get("trailingPE") or info.get("forwardPE")
    roe  = info.get("returnOnEquity")
    val_parts: list[str] = []
    if pe and roe and sector_pe and sector_roe:
        val_parts.append(
            f"{per_roe_judgment(pe, roe * 100, sector_pe, sector_roe)} "
            f"(업종 평균 PER {sector_pe:.1f} · ROE {sector_roe:.0f}%)"
        )
    cape_val = _mv(macro, "CAPE")
    if cape_val:
        val_parts.append(f"시장 CAPE {cape_val:.1f}: {cape_judgment(cape_val)}")

    # §4.3 현금흐름 패턴
    cf = fund.get("cashflow", {})
    cf_pat = None
    if cf.get("operating") is not None:
        cf_pat = cashflow_pattern(
            cf.get("operating", 0), cf.get("investing", 0), cf.get("financing", 0)
        )

    return {
        "win_prob": win_prob,
        "ev": round(ev, 2),
        "half_kelly": round(hk * 100, 1),
        "valuation": " | ".join(val_parts) if val_parts else "-",
        "cashflow_pattern": cf_pat,
        "ev_assumption": (
            f"승률 {win_prob*100:.0f}% · 기대이익 {exp_gain:.0f}% · "
            f"기대손실 {exp_loss:.0f}% — 추정치, 투자자문 아님"
        ),
    }


# ── 9. 판정 ──────────────────────────────────────────────────────────────────

def _verdict(total: int) -> tuple[str, str]:
    """§4.1 EV > 0 기준을 점수로 근사. Returns (verdict, confidence)."""
    if   total >= 72:  return "매수",    "상"
    elif total >= 60:  return "추가매수","중"
    elif total >= 45:  return "보유",    "중"
    elif total >= 30:  return "보유",    "하"
    else:              return "매도",    "하"


# ── 10. 리포트 템플릿 ────────────────────────────────────────────────────────

def _stock_report_md(
    ticker: str, market: str, date_str: str,
    ta: dict, fund: dict, macro: dict,
    ts: int, fs: int, ms: int, ns: int,
    bulls: list[str], bears: list[str],
    quant: dict, news_lines: list[str],
    conf: dict | None = None,
    tplan: dict | None = None,
    held: bool = True,
    pattern: dict | None = None,
    breakout: dict | None = None,
    t_notes: list[str] | None = None,
    f_notes: list[str] | None = None,
) -> str:
    total = ts + fs + ms + ns
    vd, _band_cf = _verdict(total)
    cf = (conf or {}).get("grade", _band_cf)
    name = fund.get("info", {}).get("shortName", ticker)
    info = fund.get("info", {})

    conf_str = f"확신도: {cf}"
    if conf and conf.get("score") is not None:
        conf_str = f"확신도: {cf} ({conf['score']}/100)"

    L: list[str] = [
        f"## {ticker} [{market}] — {name}",
        f"- **결론**: **{vd}** ({conf_str}) | 종합점수: {total}/100",
        f"  - 기술 {ts}/30 · 펀더멘털 {fs}/40 · 거시 {ms}/20 · 뉴스 {ns}/10",
        "",
    ]

    # 확신도 분석
    if conf:
        L.append("**확신도 분석**")
        fac = " · ".join(f"{f['name']} {f['score']}/{f['max']}" for f in conf.get("factors", []))
        if fac:
            L.append(f"- {fac}")
        for r in conf.get("reasons", []):
            L.append(f"  - {r}")
        for h in conf.get("hints", []):
            L.append(f"  - {h}")
        L.append("")

    # 기술적
    if ta.get("ok"):
        s200 = f" · SMA200 {ta['sma200']:,.0f}" if ta.get("sma200") else ""
        L += [
            "**기술적 지표**",
            f"- 현재가 {ta['price']:,.2f} | RSI {ta['rsi']} | MACD hist {ta['macd_hist']:+.4f}",
            f"- SMA20 {ta['sma20']:,.0f} · SMA50 {ta['sma50']:,.0f}{s200}",
            f"- BB 상단 {ta['bb_upper']:,.0f} / 하단 {ta['bb_lower']:,.0f}",
        ]
        rets = []
        if ta.get("ret_1m") is not None:  rets.append(f"1M {ta['ret_1m']:+.1f}%")
        if ta.get("ret_3m") is not None:  rets.append(f"3M {ta['ret_3m']:+.1f}%")
        if ta.get("ret_6m") is not None:  rets.append(f"6M {ta['ret_6m']:+.1f}%")
        if rets:  L.append(f"- 수익률: {' / '.join(rets)}")
        for note in (t_notes or []):
            L.append(f"  - {note}")
        L.append("")

    # 차트 패턴 (Lo·Mamaysky·Wang 2000 / Brock·Lakonishok·LeBaron 1992 근사 구현)
    if pattern or breakout:
        L.append("**차트 패턴 분석** (학술 근거: Lo·Mamaysky·Wang 2000, Brock·Lakonishok·LeBaron 1992)")
        if pattern:
            bias_label = {"bull": "강세", "bear": "약세"}.get(pattern["bias"], "중립")
            L.append(f"- {pattern['name']} ({bias_label})")
        else:
            L.append("- 뚜렷한 전형적 패턴 없음")
        if breakout:
            bias_label = "강세" if breakout["bias"] == "bull" else "약세"
            L.append(f"- {breakout['name']} ({bias_label})")
        L.append("")
    elif ta.get("ok"):
        L.append("**차트 패턴 분석** (학술 근거: Lo·Mamaysky·Wang 2000, Brock·Lakonishok·LeBaron 1992)")
        L.append("- 뚜렷한 전형적 패턴 없음 (박스권 이탈 없음)")
        L.append("")

    # 펀더멘털
    pe  = info.get("trailingPE") or info.get("forwardPE")
    roe = info.get("returnOnEquity")
    de  = info.get("debtToEquity")
    div = info.get("dividendYield")
    eg  = info.get("earningsGrowth") or info.get("revenueGrowth")
    L.append("**펀더멘털**")
    parts = []
    if pe:   parts.append(f"P/E {pe:.1f}")
    if roe:  parts.append(f"ROE {roe*100:.1f}%")
    if de:   parts.append(f"부채비율 {de:.0f}%")
    if eg:   parts.append(f"이익성장 {eg*100:.1f}%")
    if div:  parts.append(f"배당 {div*100:.2f}%")
    L.append(f"- {' | '.join(parts)}" if parts else "- 재무 지표 미수신")
    for note in (f_notes or []):
        L.append(f"  - {note}")
    if quant.get("cashflow_pattern"):
        L.append(f"- 현금흐름 패턴: {quant['cashflow_pattern']}")
    an = (conf or {}).get("analyst") or {}
    if an.get("n", 0) >= 3:
        gap = an.get("target_gap_pct")
        gap_s = f" (현재가 대비 {gap:+.1f}%)" if gap is not None else ""
        L.append(
            f"- 월가 컨센서스: {an.get('rec_key', '—')} · 목표주가 평균 {an.get('target_mean', '—')}"
            f"{gap_s} · 애널리스트 {an['n']}인"
        )
    L.append("")

    # 계량 검증 (§4)
    L += [
        "**계량 검증 (§4 공식)**",
        f"- 기대값: {quant['ev']:+.1f}% | 켈리 권장비중: {quant['half_kelly']:.1f}% (하프켈리)",
        f"- 밸류에이션: {quant['valuation']}",
        f"- _{quant['ev_assumption']}_",
        "",
    ]

    # 매매 타이밍·가격
    L += trade_plan_md(tplan, market, held=held)

    # Bull / Bear
    if bulls:
        L.append("**강세 신호 (Bull)**")
        for s in bulls[:4]:  L.append(f"  - {s}")
    if bears:
        L.append("**약세·리스크 신호 (Bear)**")
        for s in bears[:4]:  L.append(f"  - {s}")
    if bulls or bears:  L.append("")

    # 뉴스
    if news_lines:
        L.append("**최근 뉴스**")
        for n in news_lines:  L.append(f"  - {n}")
        L.append("")

    return "\n".join(L)


# ── 11. 개별 종목 분석 ───────────────────────────────────────────────────────

def analyze_stock_algo(
    ticker: str,
    market: str,
    date_str: str,
    macro_data: dict | None = None,
    held: bool = True,
    track_record: dict | None = None,
) -> dict:
    """
    LLM-free stock analysis. Same output contract as pipeline.analyze_stock().

    :param held: 실제 보유 수량이 있는지 (관심종목이라도 수량 미기입이면 False).
        매매 타이밍 섹션의 문구가 "추가매수/비중축소" 대신 "신규 진입"으로 바뀐다.
    :param track_record: 모의투자 실전 검증 기록 (app.core.paper_trading.breakdown_by 결과를
        {grade: stats} 로 변환한 것). confidence.py의 reasons 에만 투명하게 반영되고
        score/grade 계산에는 영향을 주지 않는다.
    """
    ds = USDataSource() if market.upper() != "KR" else KRDataSource()

    def _fund():   return ds.get_financials(ticker)
    def _news():   return ds.get_news(ticker, days=7)   # 3→7일: 심리 신호 근거 보강
    def _macro():  return macro_data or USDataSource().get_macro_data()
    def _price():  return _fetch_price_df(ticker, market)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {
            pool.submit(_fund):  "fund",
            pool.submit(_news):  "news",
            pool.submit(_macro): "macro",
            pool.submit(_price): "price",
        }
        raw: dict = {}
        for fut in list(futs):
            key = futs[fut]
            try:
                raw[key] = fut.result(timeout=30)
            except Exception as e:
                logger.warning("Fetch %s/%s failed: %s", ticker, key, e)
                raw[key] = {} if key != "news" else []

    fund   = raw.get("fund", {})
    news   = _dedupe_news(raw.get("news", []))
    macro  = raw.get("macro", {})
    df     = raw.get("price", pd.DataFrame())

    # 업종 평균 PER·ROE — 펀더멘털 점수·신호·밸류에이션 판정에서 공유.
    # 1순위: 실제 동종업계 비교기업 평균(get_peers, US/KR 공통) — 더 구체적.
    # 2순위: 섹터 ETF의 trailingPE(US만, 매핑 안 되는 업종 대비 안전망).
    # ROE는 피어 데이터가 없으면 장기 근사 테이블로 대체(US만 — 참고용).
    _info_sector = (fund.get("info") or {}).get("sector")
    sector_pe, sector_roe = _peer_sector_avg(ds, ticker, market)
    if sector_pe is None:
        sector_pe = _sector_avg_pe(_info_sector)
    if sector_roe is None:
        sector_roe = _SECTOR_AVG_ROE.get(_info_sector or "")

    # Layer 1 — 4개 분야 점수
    ta               = _technical_indicators(df)
    ts, t_notes      = _score_technical(ta)
    fs, f_notes      = _score_fundamental(fund, sector_pe=sector_pe)
    ms, m_notes      = _score_macro(macro)
    ns, news_lines   = _score_news(news)

    # Layer 1b — 차트 패턴 인식 (Lo·Mamaysky·Wang 2000 / Brock·Lakonishok·LeBaron 1992)
    closes_list = df["Close"].dropna().tolist() if (not df.empty and "Close" in df.columns) else []
    pattern  = detect_pattern(closes_list)
    breakout = support_resistance_break(closes_list)
    for sig in (pattern, breakout):
        if sig and sig["bias"] == "bull":
            ts = min(30, ts + 2)
        elif sig and sig["bias"] == "bear":
            ts = max(0, ts - 2)

    total = ts + fs + ms + ns
    vd, _band_cf = _verdict(total)

    # Layer 2 — Bull / Bear 신호
    bulls = _bull_signals(ta, fund, macro, sector_pe=sector_pe)
    bears = _bear_signals(ta, fund, macro, sector_pe=sector_pe)
    for sig, tag in ((pattern, "차트 패턴"), (breakout, "돌파")):
        if not sig:
            continue
        label = f"[{tag}] {sig['name']}"
        if sig["bias"] == "bull":
            bulls = bulls + [label]
        elif sig["bias"] == "bear":
            bears = bears + [label]

    # Layer 3 — 계량 검증 (§4)
    quant = _quant_metrics(ts, fs, ms, fund, macro, sector_pe=sector_pe, sector_roe=sector_roe)

    # Layer 3b — 확신도 (커버리지 · 신호 일치 · 우위 · 경계선 · 뉴스 · 외부검증)
    _info = fund.get("info", {}) or {}
    analyst = _analyst_consensus(_info, ta.get("price"))
    signal_flags = _build_signal_flags(ta, _info, macro, sector_pe)
    coverage = {
        "technical_ok": bool(ta.get("ok")),
        "has_ma200": ta.get("sma200") is not None,
        "has_pe": bool(_info.get("trailingPE") or _info.get("forwardPE")),
        "has_roe": _info.get("returnOnEquity") is not None,
        "has_cashflow": (fund.get("cashflow", {}) or {}).get("operating") is not None,
        "n_analysts": analyst.get("n", 0),
    }
    conf = analysis_confidence(
        {"technical": ts, "fundamental": fs, "macro": ms, "news": ns},
        coverage, len(bulls), len(bears), len(news),
        verdict=vd, analyst=analyst, vol_ratio=ta.get("vol_ratio"),
        track_record=track_record,
    )
    conf["hints"] = improvement_hints(conf, coverage, len(news), market, analyst=analyst)
    conf["analyst"] = analyst
    cf = conf["grade"]

    # Layer 3c — 매매 타이밍·가격대
    tplan = trade_plan(ta, quant, vd)
    if tplan is not None:
        tplan["held"] = held

    # Layer 4 — 리포트
    report_md = _stock_report_md(
        ticker, market, date_str,
        ta, fund, macro,
        ts, fs, ms, ns,
        bulls, bears, quant, news_lines, conf, tplan,
        held=held, pattern=pattern, breakout=breakout,
        t_notes=t_notes, f_notes=f_notes,
    )

    key_reasons = (bulls if vd in ("매수", "추가매수") else bears)[:3]
    warnings    = bears[:2] if vd in ("매수", "추가매수") else []

    return {
        "ticker":  ticker,
        "market":  market,
        "date":    date_str,
        "scores":  {"technical": ts, "fundamental": fs, "macro": ms, "news": ns, "total": total},
        "technical":       ta,
        "fundamental":     fund,
        "macro":           macro,
        "news_sentiment":  {"items": news_lines, "score": ns},
        "raw_news":        news,
        "bull_signals":    bulls,
        "bear_signals":    bears,
        "quant_risk":      quant,
        "trade_plan":      tplan,
        "chart_pattern":   pattern,
        "chart_breakout":  breakout,
        "held":            held,
        "confidence":      conf,
        "signal_flags":    signal_flags,
        "research_summary": {
            "verdict": f"강세 신호 {len(bulls)}개 / 약세 신호 {len(bears)}개",
        },
        "advice": {
            "verdict":    vd,
            "confidence": cf,
            "key_reasons": key_reasons,
            "warnings":    warnings,
            "brief_section": report_md,
        },
    }


# ── 12. 뉴스 분류 (스케줄러 watcher용) ──────────────────────────────────────

def classify_news_algo(headline: str, summary: str) -> str:
    """촉매/중립/저해 — LLM 없는 키워드 매칭."""
    text = (headline + " " + summary).lower()
    pos = sum(1 for kw in _POS_KW if kw.lower() in text)
    neg = sum(1 for kw in _NEG_KW if kw.lower() in text)
    if pos > neg:   return "촉매"
    if neg > pos:   return "저해"
    return "중립"


# ── 13. 아침 브리핑 ──────────────────────────────────────────────────────────

def morning_brief_algo(
    watchlist: list[dict], date_str: str | None = None, track_record: dict | None = None,
) -> str:
    if date_str is None:
        date_str = date.today().isoformat()

    shared_macro = USDataSource().get_macro_data()
    results: list[dict] = []

    for stock in watchlist:
        ticker, market = stock["ticker"], stock["market"]
        logger.info("Algo analyzing %s [%s]", ticker, market)
        try:
            r = analyze_stock_algo(ticker, market, date_str, macro_data=shared_macro, track_record=track_record)
            results.append(r)
        except Exception as e:
            logger.error("Algo analysis failed %s: %s", ticker, e)
            results.append({"ticker": ticker, "market": market, "error": str(e)})

    return _format_brief(date_str, shared_macro, results)


def _format_brief(date_str: str, macro: dict, results: list[dict]) -> str:
    vix_v, cape_v = _mv(macro, "VIX"), _mv(macro, "CAPE")
    gold_v, ukrw_v, r10y_v = _mv(macro, "Gold"), _mv(macro, "USD/KRW"), _mv(macro, "10Y 금리")

    def _f(v: float | None, fmt: str = "{:,.1f}") -> str:
        return fmt.format(v) if v is not None else "-"

    cape_j = f" → {cape_judgment(cape_v)}" if cape_v else ""

    L = [
        f"# 아침 브리핑 (알고리즘) — {date_str}",
        "",
        "## 오늘의 시장",
        f"- VIX: **{_f(vix_v)}** | CAPE: **{_f(cape_v)}**{cape_j} | 금: {_f(gold_v, '${:,.0f}')}",
        f"- USD/KRW: {_f(ukrw_v, '{:,.0f}원')} | 미국 10Y 금리: {_f(r10y_v, '{:.2f}%')}",
        "",
        "## 보유 종목별 브리핑",
    ]

    for r in results:
        ticker = r["ticker"]
        market = r.get("market", "")
        if "error" in r:
            L.append(f"### {ticker} [{market}] — 오류: {r['error']}")
            continue

        advice = r.get("advice", {})
        vd     = advice.get("verdict", "보류")
        cf     = advice.get("confidence", "-")
        scores = r.get("scores", {})
        quant  = r.get("quant_risk", {})

        L.append(f"### {ticker} [{market}]")
        L.append(f"- **결론**: **{vd}** (확신도: {cf}) | 종합점수: {scores.get('total', '-')}/100")
        for reason in advice.get("key_reasons", [])[:3]:
            L.append(f"- {reason}")
        L.append(
            f"- 기대값: {quant.get('ev', '-')}% | 켈리 권장비중: {quant.get('half_kelly', '-')}% (하프켈리)"
        )
        L.append(f"- 밸류에이션: {quant.get('valuation', '-')}")
        tp = r.get("trade_plan")
        if tp:
            L.append(
                f"- 매매: {fmt_px(tp['entry_low'], market)}~{fmt_px(tp['entry_high'], market)} 매수 "
                f"· 목표 {fmt_px(tp['target1'], market)} · 손절 {fmt_px(tp['stop'], market)}"
            )
        if quant.get("cashflow_pattern"):
            L.append(f"- 현금흐름: {quant['cashflow_pattern']}")
        for w in advice.get("warnings", [])[:2]:
            L.append(f"- {w}")
        L.append("")

    L += [
        "## 면책",
        "본 브리핑은 알고리즘 기반 정보 제공 목적이며 투자 자문이 아닙니다. "
        "모든 수치·승률·기대값은 가정에 근거한 추정치이며 "
        "최종 투자 판단과 책임은 사용자에게 있습니다.",
    ]

    return "\n".join(L)
