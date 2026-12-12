"""
Layer 6 — FastAPI web entrypoint.
Scheduler starts in lifespan; nginx proxies /api/* to this app.
"""

import json
import logging
import logging.config
import os
import re
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.config import settings
from app.db.client import get_session_factory
from app.db.models import (
    AnalysisReport,
    AppSetting,
    AssetItem,
    LedgerTransaction,
    LegendAnalysis,
    NetWorthSnapshot,
    NewsItem,
    PaperAccount,
    PaperTrade,
    RecurringTransaction,
    UserApiKey,
    Watchlist,
    create_all_tables,
)
from app.entrypoints.scheduler import start_scheduler, stop_scheduler

# 앱 전체 로거를 INFO로 설정 (uvicorn 기본은 WARNING)
logging.config.dictConfig({
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"default": {"format": "%(levelname)s [%(name)s] %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "default"}},
    "loggers": {
        "app": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "apscheduler": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
})

logger = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


@asynccontextmanager
async def lifespan(application: FastAPI):
    create_all_tables(settings.db_path)
    # DeepL 키가 있으면 번역 유틸이 쓸 수 있도록 프로세스 환경에 노출
    if settings.deepl_api_key:
        os.environ.setdefault("DEEPL_API_KEY", settings.deepl_api_key)
    start_scheduler()
    _kick_news_backfill()
    yield
    stop_scheduler()


def _kick_news_backfill() -> None:
    """기동 시 밀린 외신 뉴스 번역을 백그라운드로 처리 (요청 블로킹 없음).

    DeepL 키가 있으면 한도가 넉넉하니 여러 배치를 이어서, 없으면 1배치만.
    """
    import threading

    batches = 12 if settings.deepl_api_key else 1

    def _run():
        try:
            for _ in range(batches):
                if _translate_pending_news(max_items=20) == 0:
                    break
        except Exception as e:
            logger.warning("news backfill failed: %s", e)

    threading.Thread(target=_run, daemon=True).start()


app = FastAPI(title="Stock Analyst Service", lifespan=lifespan)

_session_factory = None


def _session():
    global _session_factory
    if _session_factory is None:
        _session_factory = get_session_factory(settings.db_path)
    return _session_factory()


# ── HTML ──────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "dashboard.html")


# ── Watchlist API ─────────────────────────────────────────────────────────────

class WatchlistCreate(BaseModel):
    ticker: str
    market: str
    name: str


@app.get("/api/watchlist")
async def get_watchlist() -> list[dict[str, Any]]:
    with _session() as session:
        rows = session.query(Watchlist).all()
        return [
            {
                "id": r.id, "ticker": r.ticker, "market": r.market,
                "name": r.name, "added_at": str(r.added_at),
                "quantity": float(r.quantity or 0),
                "avg_price": float(r.avg_price or 0),
            }
            for r in rows
        ]


@app.post("/api/watchlist", status_code=201)
async def add_to_watchlist(body: WatchlistCreate) -> dict:
    with _session() as session:
        existing = session.query(Watchlist).filter_by(
            ticker=body.ticker.upper(), market=body.market.upper()
        ).first()
        if existing:
            raise HTTPException(status_code=409, detail="Already exists")
        row = Watchlist(ticker=body.ticker.upper(), name=body.name, market=body.market.upper())
        session.add(row)
        session.commit()
        _bust_market_caches()
        return {"ticker": row.ticker, "market": row.market, "name": row.name}


class HoldingUpdate(BaseModel):
    quantity: float
    avg_price: float = 0.0
    market: str = "US"


@app.patch("/api/watchlist/{ticker}/holding")
async def update_holding(ticker: str, body: HoldingUpdate) -> dict:
    """보유 수량 및 평균 매입가 업데이트."""
    with _session() as session:
        row = session.query(Watchlist).filter_by(
            ticker=ticker.upper(), market=body.market.upper()
        ).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        row.quantity = body.quantity
        row.avg_price = body.avg_price
        session.commit()
        _bust_market_caches()
        return {"ticker": row.ticker, "market": row.market,
                "quantity": row.quantity, "avg_price": row.avg_price}


@app.delete("/api/watchlist/{ticker}")
async def remove_from_watchlist(ticker: str, market: str = "US") -> dict:
    with _session() as session:
        row = session.query(Watchlist).filter_by(
            ticker=ticker.upper(), market=market.upper()
        ).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        session.delete(row)
        session.commit()
        _bust_market_caches()
        return {"deleted": ticker}


# ── Reports API ───────────────────────────────────────────────────────────────

@app.get("/api/reports")
async def list_reports(limit: int = 20, all: bool = False) -> list[dict[str, Any]]:
    """분석 보고서 목록 — 관심종목 + AI 발굴 종목(source='discovered') + 브리핑.
    all=true 면 관심목록 밖 잔존 리포트까지 전부."""
    with _session() as session:
        wl = {(w.ticker, w.market) for w in session.query(Watchlist).all()}
        rows = (
            session.query(AnalysisReport)
            .order_by(AnalysisReport.created_at.desc())
            .limit(max(limit, 300) if not all else limit)
            .all()
        )
        out = []
        for r in rows:
            src = getattr(r, "source", None) or "watchlist"
            in_wl = (r.ticker, r.market) in wl
            if not all and r.ticker != "_BRIEF_" and not in_wl and src != "discovered":
                continue
            out.append({
                "id": r.id,
                "ticker": r.ticker,
                "market": r.market,
                "date": r.date,
                "verdict": r.verdict,
                "confidence": r.confidence,
                "source": "watchlist" if in_wl else src,
                "in_watchlist": in_wl,
                "metrics": _row_metrics(r),
                "created_at": str(r.created_at),
            })
            if len(out) >= limit:
                break
        return out


@app.get("/api/reports/history/{ticker}")
async def report_history(ticker: str, market: str = "US", limit: int = 24) -> dict:
    """종목별 분석 이력 — 결론·종합점수·확신도·기대값 시계열."""
    t, m = ticker.upper(), market.upper()
    with _session() as session:
        rows = (
            session.query(AnalysisReport)
            .filter(AnalysisReport.ticker == t, AnalysisReport.market == m)
            .order_by(AnalysisReport.created_at.asc())
            .all()
        )
    pts = []
    for r in rows[-limit:]:
        mt = _row_metrics(r)
        pts.append({
            "id": r.id,
            "date": r.date,
            "at": str(r.created_at)[:16],
            "verdict": r.verdict,
            "confidence": r.confidence,
            "score_total": mt.get("score_total"),
            "confidence_score": mt.get("confidence_score"),
            "ev": mt.get("ev"),
            "price": mt.get("price"),
            "target": mt.get("target"),
        })
    # 결론이 바뀐 지점 표시
    changes = []
    for i in range(1, len(pts)):
        if pts[i]["verdict"] != pts[i - 1]["verdict"]:
            changes.append({"at": pts[i]["at"], "from": pts[i - 1]["verdict"], "to": pts[i]["verdict"]})
    return {"ticker": t, "market": m, "count": len(pts), "points": pts, "changes": changes}


_sigperf_cache: dict = {}
_SIGPERF_TTL = 3600


@app.get("/api/signals/performance")
async def signal_performance(horizon_days: int = 20, band: float = 2.0) -> dict:
    """과거 분석 결론 vs 이후 실제 수익률 → 적중률·평균 수익률 (결론별·확신도별)."""
    import time

    import pandas as pd

    from app.core.signal_perf import summarize

    hd = max(3, min(120, horizon_days))
    ck = f"{hd}:{band}"
    now = time.time()
    hit = _sigperf_cache.get(ck)
    if hit and now - hit[0] < _SIGPERF_TTL:
        return hit[1]

    with _session() as session:
        rows = (
            session.query(AnalysisReport)
            .filter(AnalysisReport.ticker != "_BRIEF_")
            .order_by(AnalysisReport.created_at.asc())
            .all()
        )
        reports = [
            {
                "id": r.id, "ticker": r.ticker, "market": r.market,
                "date": r.date, "verdict": r.verdict, "confidence": r.confidence,
            }
            for r in rows
        ]

    # 종목별 종가 시계열 (1회씩)
    px_cache: dict[str, pd.Series] = {}
    for r in reports:
        key = f"{r['ticker']}:{r['market']}"
        if key in px_cache:
            continue
        try:
            df = _price_df(r["ticker"], r["market"], period="2y")
            px_cache[key] = df["Close"].dropna() if (df is not None and "Close" in getattr(df, "columns", [])) else None
        except Exception:
            px_cache[key] = None

    signals = []
    resolved = []
    today = pd.Timestamp.today().normalize()
    for r in reports:
        s = px_cache.get(f"{r['ticker']}:{r['market']}")
        if s is None or s.empty:
            continue
        try:
            d0 = pd.Timestamp(r["date"]).normalize()
        except Exception:
            continue
        idx = s.index
        i0 = idx.searchsorted(d0)
        if i0 >= len(s) - 1:
            continue
        p0 = float(s.iloc[i0])
        i1 = min(i0 + hd, len(s) - 1)
        elapsed = (today - idx[i0]).days
        if elapsed < max(3, hd // 3):        # 아직 평가하기 이른 시그널
            continue
        p1 = float(s.iloc[i1])
        if p0 <= 0:
            continue
        ret = (p1 / p0 - 1) * 100
        signals.append({"verdict": r["verdict"], "confidence": r["confidence"], "fwd_return_pct": ret})
        resolved.append({
            "ticker": r["ticker"], "date": r["date"], "verdict": r["verdict"],
            "confidence": r["confidence"], "fwd_return_pct": round(ret, 2),
            "mature": i1 - i0 >= hd,
        })

    out = summarize(signals, band=band)
    out["horizon_days"] = hd
    out["samples"] = len(signals)
    out["resolved"] = resolved[-40:][::-1]
    out["as_of"] = date.today().isoformat()
    _sigperf_cache[ck] = (now, out)
    return out


@app.get("/api/reports/{report_id}")
async def get_report(report_id: int) -> dict[str, Any]:
    with _session() as session:
        row = session.query(AnalysisReport).filter_by(id=report_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        in_wl = session.query(Watchlist).filter_by(ticker=row.ticker, market=row.market).first() is not None
        return {
            "id": row.id,
            "ticker": row.ticker,
            "market": row.market,
            "date": row.date,
            "verdict": row.verdict,
            "confidence": row.confidence,
            "report_md": row.report_md,
            "source": "watchlist" if in_wl else (getattr(row, "source", None) or "watchlist"),
            "in_watchlist": in_wl,
            "metrics": _row_metrics(row),
            "created_at": str(row.created_at),
        }


# ── API 키 헬퍼 ───────────────────────────────────────────────────────────────

def _get_api_key(provider: str, user_id: str = "default") -> str:
    """활성화된 DB 키 우선, 없으면 .env 폴백 (anthropic만)."""
    with _session() as session:
        row = session.query(UserApiKey).filter_by(user_id=user_id, provider=provider).first()
        if row and row.api_key and row.is_active:
            return row.api_key
    if provider == "anthropic":
        return settings.anthropic_api_key
    return ""


# ── 분석 구조화 지표 ──────────────────────────────────────────────────────────


def _report_metrics(result: dict) -> dict:
    """analyze_stock_algo 결과에서 카드 UI용 구조화 지표를 뽑아낸다."""
    scores = result.get("scores", {}) or {}
    quant = result.get("quant_risk", {}) or {}
    ta = result.get("technical", {}) or {}
    advice = result.get("advice", {}) or {}
    bulls = result.get("bull_signals", []) or []
    bears = result.get("bear_signals", []) or []
    conf = result.get("confidence", {}) or {}
    price = ta.get("price")
    ev = quant.get("ev")
    target = round(price * (1 + ev / 100), 2) if (price and ev is not None) else None
    return {
        "score_total": scores.get("total"),
        "confidence_score": conf.get("score"),
        "confidence_grade": conf.get("grade"),
        "confidence_factors": conf.get("factors"),
        "confidence_reasons": conf.get("reasons"),
        "confidence_hints": conf.get("hints"),
        "analyst": conf.get("analyst"),
        "score_technical": scores.get("technical"),
        "score_fundamental": scores.get("fundamental"),
        "score_macro": scores.get("macro"),
        "score_news": scores.get("news"),
        "ev": ev,
        "half_kelly": quant.get("half_kelly"),
        "valuation": quant.get("valuation"),
        "cashflow_pattern": quant.get("cashflow_pattern"),
        "price": price,
        "target": target,
        "gap_pct": round((target / price - 1) * 100, 1) if (target and price) else None,
        "trade_plan": result.get("trade_plan"),
        "chart_pattern": result.get("chart_pattern"),
        "chart_breakout": result.get("chart_breakout"),
        "held": result.get("held", True),
        "bull_count": len(bulls),
        "bear_count": len(bears),
        "signal_flags": result.get("signal_flags"),
        "key_reasons": (advice.get("key_reasons") or [])[:3],
        "warnings": (advice.get("warnings") or [])[:2],
        "duration_sec": result.get("_duration_sec"),
    }


def _parse_metrics_md(md: str) -> dict:
    """구 보고서(metrics_json 없음) — report_md 텍스트에서 지표 역추출."""
    md = md or ""
    out: dict[str, Any] = {}
    m = re.search(r"종합점수:\s*(\d+)/100", md)
    if m:
        out["score_total"] = int(m.group(1))
    m = re.search(
        r"기술\s*(\d+)/30\s*·\s*펀더멘털\s*(\d+)/40\s*·\s*거시\s*(\d+)/20\s*·\s*뉴스\s*(\d+)/10", md
    )
    if m:
        out["score_technical"], out["score_fundamental"], out["score_macro"], out["score_news"] = (
            int(x) for x in m.groups()
        )
    m = re.search(r"기대값:\s*([+-]?[\d.]+)%\s*\|\s*켈리 권장비중:\s*([\d.]+)%", md)
    if m:
        out["ev"] = float(m.group(1))
        out["half_kelly"] = float(m.group(2))
    m = re.search(r"현재가\s*([\d,]+\.?\d*)", md)
    if m:
        out["price"] = float(m.group(1).replace(",", ""))
    m = re.search(r"밸류에이션:\s*(.+)", md)
    if m:
        out["valuation"] = m.group(1).strip()
    m = re.search(r"확신도:\s*([상중하])\s*\((\d+)/100\)", md)
    if m:
        out["confidence_grade"] = m.group(1)
        out["confidence_score"] = int(m.group(2))
    facs = re.findall(r"([가-힣 ]+?)\s+(\d+)/(\d+)", md)
    known = {"데이터 커버리지", "신호 일치도", "신호 우위", "점수 확신", "뉴스 근거"}
    parsed_fac = [
        {"name": n.strip(), "score": int(s), "max": int(mx)}
        for (n, s, mx) in facs
        if n.strip() in known
    ]
    if parsed_fac:
        out["confidence_factors"] = parsed_fac
    def _section_bullets(heading: str) -> list[str]:
        """'**강세 신호 (Bull)**' 같은 소제목 아래, 다음 소제목·빈 줄 전까지의 '- ' 불릿만 뽑는다."""
        m = re.search(re.escape(heading) + r"\n((?:\s*-\s.+\n?)+)", md)
        if not m:
            return []
        return [re.sub(r"^\s*-\s*", "", line).strip() for line in m.group(1).splitlines() if line.strip()]

    bull = _section_bullets("**강세 신호 (Bull)**")
    bear = _section_bullets("**약세·리스크 신호 (Bear)**")
    out["bull_count"] = len(bull)
    out["bear_count"] = len(bear)
    out["key_reasons"] = (bull or bear)[:3]
    out["warnings"] = bear[:2]
    price, ev = out.get("price"), out.get("ev")
    if price and ev is not None:
        tgt = round(price * (1 + ev / 100), 2)
        out["target"] = tgt
        out["gap_pct"] = round((tgt / price - 1) * 100, 1)
    return out


def _row_metrics(row: AnalysisReport) -> dict:
    if getattr(row, "metrics_json", ""):
        try:
            return json.loads(row.metrics_json)
        except (ValueError, TypeError):
            pass
    return _parse_metrics_md(row.report_md)


# ── Analysis Trigger ──────────────────────────────────────────────────────────

def _bg_analyze(ticker: str, market: str, date_str: str) -> None:
    import hashlib
    from datetime import datetime as _dt
    from app.core.algo_pipeline import analyze_stock_algo, classify_news_algo

    with _session() as session:
        wl_row = session.query(Watchlist).filter_by(ticker=ticker, market=market).first()
        held = bool(wl_row and (wl_row.quantity or 0) > 0)

    import time as _t
    _t0 = _t.perf_counter()
    result = analyze_stock_algo(ticker, market, date_str, held=held, track_record=_paper_confidence_track_record())
    result["_duration_sec"] = round(_t.perf_counter() - _t0, 1)
    advice = result.get("advice", {})

    with _session() as session:
        # 같은 ticker+market의 이전 보고서 전체 삭제
        session.query(AnalysisReport).filter(
            AnalysisReport.ticker == ticker,
            AnalysisReport.market == market,
        ).delete(synchronize_session=False)

        session.add(AnalysisReport(
            ticker=ticker,
            market=market,
            date=date_str,
            verdict=advice.get("verdict"),
            confidence=advice.get("confidence"),
            report_md=advice.get("brief_section", ""),
            metrics_json=json.dumps(_report_metrics(result), ensure_ascii=False),
        ))

        # 분석 시 가져온 뉴스를 DB에 저장 (url_hash dedup)
        for item in result.get("raw_news", []):
            url = item.get("url", "")
            headline = item.get("headline", "")
            url_hash = hashlib.md5((url or headline).encode()).hexdigest()
            if session.query(NewsItem).filter_by(url_hash=url_hash).first():
                continue
            pub_str = item.get("published_at", "")
            try:
                pub_dt = _dt.fromisoformat(pub_str)
            except (ValueError, TypeError):
                pub_dt = _dt.utcnow()
            session.add(NewsItem(
                ticker=ticker, market=market,
                headline=headline,
                summary=item.get("summary", ""),
                impact=classify_news_algo(headline, item.get("summary", "")),
                source=item.get("source", ""),
                url=url,
                published_at=pub_dt,
                url_hash=url_hash,
            ))

        session.commit()


@app.post("/api/analyze/{ticker}")
async def trigger_analysis(
    ticker: str,
    background_tasks: BackgroundTasks,
    market: str = "US",
    date_str: str | None = None,
) -> dict:
    if date_str is None:
        date_str = date.today().isoformat()
    background_tasks.add_task(_bg_analyze, ticker.upper(), market.upper(), date_str)
    return {"status": "queued", "ticker": ticker, "market": market, "date": date_str}


# ── Stock Info Lookup ──────────────────────────────────────────────────────────

@app.get("/api/stock-info/{ticker}")
async def stock_info(ticker: str, market: str = "US") -> dict:
    """종목명 자동 조회 (폼 입력 보조용)"""
    t = ticker.upper()
    m = market.upper()
    try:
        if m == "KR":
            import requests
            r = requests.get(
                f"https://m.stock.naver.com/api/stock/{t}/basic",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=5,
            )
            if r.ok:
                data = r.json()
                name = data.get("stockName") or data.get("itemName") or t
                return {"ticker": t, "market": m, "name": name}
        else:
            import yfinance as yf
            info = yf.Ticker(t).info
            name = info.get("shortName") or info.get("longName") or t
            return {"ticker": t, "market": m, "name": name}
    except Exception as e:
        logger.warning("stock_info lookup failed: %s", e)
    return {"ticker": t, "market": m, "name": t}


# ── Morning Brief Trigger ──────────────────────────────────────────────────────

def _bg_brief() -> None:
    import hashlib
    from datetime import datetime as _dt
    from app.core.algo_pipeline import analyze_stock_algo, morning_brief_algo, classify_news_algo
    from app.core.datasources.us import USDataSource

    date_str = date.today().isoformat()

    with _session() as session:
        watchlist = session.query(Watchlist).all()
        items = [
            {"ticker": w.ticker, "market": w.market, "held": (w.quantity or 0) > 0}
            for w in watchlist
        ]

    if not items:
        logger.info("brief: watchlist is empty, skipping")
        return

    shared_macro = USDataSource().get_macro_data()
    track_record = _paper_confidence_track_record()
    verdicts: list[str] = []

    for stock in items:
        ticker, market = stock["ticker"], stock["market"]
        try:
            result = analyze_stock_algo(
                ticker, market, date_str, macro_data=shared_macro,
                held=stock["held"], track_record=track_record,
            )
            advice = result.get("advice", {})
            with _session() as session:
                # 이전 보고서 삭제 후 새 보고서 저장
                session.query(AnalysisReport).filter(
                    AnalysisReport.ticker == ticker,
                    AnalysisReport.market == market,
                ).delete(synchronize_session=False)
                session.add(AnalysisReport(
                    ticker=ticker, market=market, date=date_str,
                    verdict=advice.get("verdict"),
                    confidence=advice.get("confidence"),
                    report_md=advice.get("brief_section", ""),
                    metrics_json=json.dumps(_report_metrics(result), ensure_ascii=False),
                ))
                # 뉴스 저장 (url_hash dedup)
                for item in result.get("raw_news", []):
                    url = item.get("url", "")
                    headline = item.get("headline", "")
                    url_hash = hashlib.md5((url or headline).encode()).hexdigest()
                    if session.query(NewsItem).filter_by(url_hash=url_hash).first():
                        continue
                    pub_str = item.get("published_at", "")
                    try:
                        pub_dt = _dt.fromisoformat(pub_str)
                    except (ValueError, TypeError):
                        pub_dt = _dt.utcnow()
                    session.add(NewsItem(
                        ticker=ticker, market=market,
                        headline=headline,
                        summary=item.get("summary", ""),
                        impact=classify_news_algo(headline, item.get("summary", "")),
                        source=item.get("source", ""),
                        url=url,
                        published_at=pub_dt,
                        url_hash=url_hash,
                    ))
                session.commit()
            verdicts.append(f"{ticker}[{market}] → {advice.get('verdict', '?')}")
        except Exception as e:
            logger.error("brief analyze %s failed: %s", ticker, e)

    brief_md = morning_brief_algo(items, date_str, track_record=track_record)
    with _session() as session:
        # 이전 브리핑 삭제 후 새 브리핑 저장
        session.query(AnalysisReport).filter(
            AnalysisReport.ticker == "_BRIEF_",
            AnalysisReport.market == "ALL",
        ).delete(synchronize_session=False)
        session.add(AnalysisReport(
            ticker="_BRIEF_", market="ALL", date=date_str,
            verdict="완료", confidence="high",
            report_md=brief_md,
        ))
        session.commit()
    logger.info("brief complete: %s", ", ".join(verdicts))


@app.post("/api/brief")
async def trigger_brief(background_tasks: BackgroundTasks) -> dict:
    background_tasks.add_task(_bg_brief)
    return {"status": "queued", "date": date.today().isoformat()}


# ── Home Dashboard API ─────────────────────────────────────────────────────────

_macro_cache: dict = {"data": {}, "ts": 0.0}
_MACRO_TTL = 1800  # 30분 — 대시보드 지표는 실시간일 필요 없음
_macro_refreshing = {"v": False}

_cape_cache: dict = {"v": None, "ts": 0.0}
_CAPE_TTL = 12 * 3600  # CAPE 는 하루 단위로 변함

_MACRO_SYMBOLS = {
    "sp500": "^GSPC", "nasdaq": "^IXIC", "vix": "^VIX", "dxy": "DX-Y.NYB",
    "bonds_10y": "^TNX", "gold": "GC=F", "oil_wti": "CL=F", "usd_krw": "KRW=X",
}


def _fast_us_macro() -> dict:
    """yf.download 배치 1회로 미국 거시지표 + 환율. .info 루프 대비 5~8배 빠름."""
    import time

    import yfinance as yf

    out: dict = {}
    try:
        df = yf.download(
            list(_MACRO_SYMBOLS.values()), period="5d",
            progress=False, group_by="ticker", threads=True, auto_adjust=False,
        )
        multi = hasattr(df.columns, "levels")
        for name, sym in _MACRO_SYMBOLS.items():
            try:
                closes = (df[sym]["Close"] if multi else df["Close"]).dropna()
                if len(closes) == 0:
                    continue
                last = float(closes.iloc[-1])
                prev = float(closes.iloc[-2]) if len(closes) > 1 else last
                out[name] = {
                    "price": round(last, 2),
                    "change_pct": round((last / prev - 1) * 100, 2) if prev else None,
                    "source": "yfinance",
                }
            except Exception:
                continue
    except Exception as e:
        logger.warning("fast macro batch failed: %s", e)

    # CAPE — 12시간 캐시
    if not _cape_cache["v"] or time.time() - _cape_cache["ts"] > _CAPE_TTL:
        try:
            import requests
            from bs4 import BeautifulSoup

            r = requests.get(
                "https://www.multpl.com/shiller-pe",
                headers={"User-Agent": "Mozilla/5.0"}, timeout=6,
            )
            if r.ok:
                el = BeautifulSoup(r.text, "html.parser").select_one("#current")
                if el:
                    m = re.search(r"(\d+\.\d+)", el.get_text())
                    if m:
                        _cape_cache["v"] = {"value": float(m.group(1)), "source": "multpl.com"}
                        _cape_cache["ts"] = time.time()
        except Exception as e:
            logger.debug("CAPE fetch failed: %s", e)
    if _cape_cache["v"]:
        out["cape"] = _cape_cache["v"]
    return out


def _refresh_macro() -> dict:
    """미국(배치) + 한국(Naver) 거시지표 동시 수집."""
    from concurrent.futures import ThreadPoolExecutor

    def _kr():
        try:
            from app.core.datasources.kr import KRDataSource
            d = KRDataSource().get_macro_data()
            return {k: d[k] for k in ("kospi", "kosdaq") if k in d}
        except Exception as e:
            logger.warning("KR macro failed: %s", e)
            return {}

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_us = pool.submit(_fast_us_macro)
        f_kr = pool.submit(_kr)
        us, kr = f_us.result(), f_kr.result()
    return {**kr, **us}


def _macro_bg_refresh() -> None:
    """중복 방지하며 백그라운드에서 거시지표 갱신."""
    import threading
    import time

    if _macro_refreshing["v"]:
        return
    _macro_refreshing["v"] = True

    def _bg():
        try:
            d = _refresh_macro()
            if d:
                _macro_cache["data"] = d
                _macro_cache["ts"] = time.time()
        finally:
            _macro_refreshing["v"] = False

    threading.Thread(target=_bg, daemon=True).start()


def _get_macro_cached(force: bool = False) -> dict:
    """
    절대 요청을 블로킹하지 않는다(force=True 제외).
    - 신선하면 캐시 반환
    - 오래됐거나 비어있으면: 캐시(있으면) 즉시 반환 + 백그라운드 갱신
    - force=True(프리워밍/스케줄러): 동기 갱신
    """
    import time

    now = time.time()
    fresh = _macro_cache["data"] and now - _macro_cache["ts"] < _MACRO_TTL

    if force:
        try:
            d = _refresh_macro()
            if d:
                _macro_cache["data"] = d
                _macro_cache["ts"] = now
        except Exception as e:
            logger.warning("macro refresh failed: %s", e)
        return _macro_cache["data"] or {}

    if not fresh:
        _macro_bg_refresh()
    return _macro_cache["data"] or {}


@app.get("/api/macro")
async def macro_data() -> dict:
    """거시지표만 별도 조회 (티커 바 지연 로딩용)."""
    return _get_macro_cached()


@app.get("/api/home")
async def home_data() -> dict:
    """홈 대시보드 데이터: 거시지표 + 관심종목(최신 결론) + 오늘 브리핑 상태."""
    today = date.today().isoformat()

    with _session() as session:
        watchlist = session.query(Watchlist).all()
        ticker_keys = [(w.ticker, w.market) for w in watchlist]

        # 종목별 최신 보고서
        latest_reports: dict[str, Any] = {}
        for ticker, market in ticker_keys:
            row = (
                session.query(AnalysisReport)
                .filter(
                    AnalysisReport.ticker == ticker,
                    AnalysisReport.market == market,
                )
                .order_by(AnalysisReport.created_at.desc())
                .first()
            )
            if row:
                latest_reports[f"{ticker}-{market}"] = {
                    "id": row.id,
                    "verdict": row.verdict,
                    "confidence": row.confidence,
                    "date": row.date,
                    "metrics": _row_metrics(row),
                }

        # 오늘 브리핑
        brief_row = (
            session.query(AnalysisReport)
            .filter(AnalysisReport.ticker == "_BRIEF_", AnalysisReport.date == today)
            .order_by(AnalysisReport.created_at.desc())
            .first()
        )

        watchlist_data = [
            {
                "ticker": w.ticker,
                "market": w.market,
                "name": w.name,
                "added_at": str(w.added_at)[:10],
                "report": latest_reports.get(f"{w.ticker}-{w.market}"),
            }
            for w in watchlist
        ]

        # AI 발굴 종목 (스캐너 자동 분석, 관심목록 밖)
        held = {(w.ticker, w.market) for w in watchlist}
        disc_rows = (
            session.query(AnalysisReport)
            .filter(AnalysisReport.source == "discovered")
            .order_by(AnalysisReport.created_at.desc())
            .all()
        )
        discovered = []
        seen: set = set()
        for r in disc_rows:
            key = (r.ticker, r.market)
            if key in held or key in seen:
                continue
            seen.add(key)
            discovered.append({
                "ticker": r.ticker,
                "market": r.market,
                "report": {
                    "id": r.id, "verdict": r.verdict, "confidence": r.confidence,
                    "date": r.date, "metrics": _row_metrics(r),
                },
            })

    macro = _get_macro_cached()

    return {
        "today": today,
        "macro": macro,
        "watchlist": watchlist_data,
        "discovered": discovered,
        "brief_today": brief_row.id if brief_row else None,
    }


def _translate_pending_news(max_items: int = 8) -> int:
    """번역 안 된 외신 뉴스를 한국어로 채운다. 번역 건수 반환.

    한국어 원문은 lang='ko' 로 확정, 번역 실패분은 lang 을 비워둬 다음 주기에 재시도.
    """
    from sqlalchemy import or_

    from app.core.translate import backoff_active, detect_lang, translate_to_ko

    if backoff_active():
        return 0

    done = 0
    with _session() as session:
        rows = (
            session.query(NewsItem)
            .filter(or_(NewsItem.lang.is_(None), NewsItem.lang == ""))
            .order_by(NewsItem.published_at.desc())
            .limit(max_items)
            .all()
        )
        for r in rows:
            head = (r.headline or "").strip()
            if not head:
                r.lang = "unknown"
                continue
            if detect_lang(head) == "ko":
                r.lang = "ko"
                continue
            hk, ok1 = translate_to_ko(head)
            sk, ok2 = translate_to_ko(r.summary or "") if r.summary else ("", False)
            if ok1:
                r.headline_ko = hk
                r.summary_ko = sk if ok2 else r.summary_ko
                r.lang = "en"
                done += 1
            # 실패 시 lang 그대로(None) → 다음 주기에 재시도
        session.commit()
    return done


@app.get("/api/news")
async def recent_news(limit: int = 20) -> list[dict]:
    """
    최근 뉴스 — 외신은 한국어 번역본 우선, 원문 링크·원문 텍스트 함께 제공.
    번역은 스케줄러(6분 주기)와 기동 시 백필이 채운다 — 이 응답은 DB만 읽는다.
    """
    with _session() as session:
        rows = (
            session.query(NewsItem)
            .order_by(NewsItem.published_at.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "id": r.id,
                "ticker": r.ticker,
                "market": r.market,
                "headline": r.headline_ko or r.headline,
                "summary": r.summary_ko or r.summary,
                "headline_orig": r.headline,
                "summary_orig": r.summary,
                "translated": bool(r.headline_ko),
                "lang": r.lang or "",
                "impact": r.impact,
                "source": r.source,
                "url": r.url or "",
                "published_at": str(r.published_at)[:16],
            }
            for r in rows
        ]


# ── Scheduler Status ───────────────────────────────────────────────────────────

@app.get("/api/scheduler/status")
async def scheduler_status() -> dict:
    """스케줄러 잡 상태 및 다음 실행 시간 조회."""
    from app.entrypoints.scheduler import _scheduler
    import pytz
    KST = pytz.timezone("Asia/Seoul")

    if not _scheduler or not _scheduler.running:
        return {"running": False, "jobs": []}

    jobs = []
    for job in _scheduler.get_jobs():
        nrt = job.next_run_time
        nrt_kst = nrt.astimezone(KST).isoformat() if nrt else None
        jobs.append({
            "id": job.id,
            "name": job.name,
            "trigger": str(job.trigger),
            "next_run_kst": nrt_kst,
        })

    return {"running": True, "jobs": jobs}


@app.post("/api/scheduler/run-brief-now")
async def run_brief_now(background_tasks: BackgroundTasks) -> dict:
    """테스트용: 모닝 브리핑 즉시 실행 (스케줄 무관)."""
    from app.entrypoints.scheduler import _run_morning_brief
    background_tasks.add_task(_run_morning_brief)
    return {"status": "triggered", "note": "로그에서 결과 확인: docker compose logs app"}


# ── 가계부 API ─────────────────────────────────────────────────────────────────
#
# 가계부의 "한 달"은 달력 월(1일~말일)이 아니라 급여일(payday) 기준일 수 있다.
# payday=25 라면 9/25~10/24 가 "9월" 한 주기 — 9월 고정지출이 10월 날짜에
# 찍혀도 10/24까지는 같은 주기에 남는다. payday=1(기본값)이면 달력 월과 동일.

class LedgerCreate(BaseModel):
    date: str       # YYYY-MM-DD
    type: str       # 수입 | 지출
    category: str
    amount: int
    memo: str = ""


class AssetCreate(BaseModel):
    name: str
    asset_type: str  # 현금|주식|예금|부동산|기타
    amount: int
    note: str = ""


class AssetUpdate(BaseModel):
    name: str | None = None
    asset_type: str | None = None
    amount: int | None = None
    note: str | None = None


class PaydaySet(BaseModel):
    payday: int   # 1~28


def _get_payday() -> int:
    with _session() as session:
        row = session.query(AppSetting).filter_by(key="ledger_payday").first()
        if not row:
            return 1
        try:
            return max(1, min(28, int(row.value)))
        except (TypeError, ValueError):
            return 1


def _pay_period(payday: int, year: int, month: int) -> tuple[str, str]:
    """payday 기준 주기의 [시작일, 종료일) — 종료일 자체는 다음 주기 첫날(미포함)."""
    from datetime import date as _date
    from calendar import monthrange

    payday = max(1, min(28, payday))
    start = _date(year, month, min(payday, monthrange(year, month)[1]))
    ny, nm = (year, month + 1) if month < 12 else (year + 1, 1)
    end = _date(ny, nm, min(payday, monthrange(ny, nm)[1]))
    return start.isoformat(), end.isoformat()


def _current_period_anchor(payday: int) -> tuple[int, int]:
    """오늘이 속한 주기의 기준 (year, month) — payday 이전이면 지난달이 기준."""
    from datetime import date as _date
    from calendar import monthrange

    today = _date.today()
    if today.day >= min(payday, monthrange(today.year, today.month)[1]):
        return today.year, today.month
    pm, py = (today.month - 1, today.year) if today.month > 1 else (12, today.year - 1)
    return py, pm


@app.get("/api/settings/payday")
async def get_payday() -> dict:
    return {"payday": _get_payday()}


@app.post("/api/settings/payday")
async def set_payday(body: PaydaySet) -> dict:
    day = max(1, min(28, body.payday))
    with _session() as session:
        row = session.query(AppSetting).filter_by(key="ledger_payday").first()
        if row:
            row.value = str(day)
        else:
            session.add(AppSetting(key="ledger_payday", value=str(day)))
        session.commit()
    return {"payday": day}


@app.get("/api/ledger/transactions")
async def list_transactions(year: int | None = None, month: int | None = None) -> list[dict]:
    payday = _get_payday()
    y, m = (year, month) if (year and month) else _current_period_anchor(payday)
    start, end = _pay_period(payday, y, m)

    with _session() as session:
        rows = (
            session.query(LedgerTransaction)
            .filter(LedgerTransaction.date >= start, LedgerTransaction.date < end)
            .order_by(LedgerTransaction.date.desc(), LedgerTransaction.created_at.desc())
            .all()
        )
        return [
            {
                "id": r.id,
                "date": r.date,
                "type": r.type,
                "category": r.category,
                "amount": r.amount,
                "memo": r.memo,
            }
            for r in rows
        ]


@app.post("/api/ledger/transactions", status_code=201)
async def create_transaction(body: LedgerCreate) -> dict:
    with _session() as session:
        row = LedgerTransaction(
            date=body.date,
            type=body.type,
            category=body.category,
            amount=body.amount,
            memo=body.memo,
        )
        session.add(row)
        session.commit()
        return {"id": row.id, "date": row.date, "type": row.type, "category": row.category, "amount": row.amount}


@app.delete("/api/ledger/transactions/{tx_id}")
async def delete_transaction(tx_id: int) -> dict:
    with _session() as session:
        row = session.query(LedgerTransaction).filter_by(id=tx_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        session.delete(row)
        session.commit()
        return {"deleted": tx_id}


@app.get("/api/ledger/summary")
async def ledger_summary(year: int | None = None, month: int | None = None) -> dict:
    """급여주기(payday) 기준 수입/지출 합계 + 카테고리별 집계. payday=1이면 달력 월과 동일."""
    from collections import defaultdict

    payday = _get_payday()
    y, m = (year, month) if (year and month) else _current_period_anchor(payday)
    start, end = _pay_period(payday, y, m)

    prev_m, prev_y = (m - 1, y) if m > 1 else (12, y - 1)
    prev_start, prev_end = _pay_period(payday, prev_y, prev_m)

    with _session() as session:
        def period_rows(start_d: str, end_d: str):
            return (
                session.query(LedgerTransaction)
                .filter(LedgerTransaction.date >= start_d, LedgerTransaction.date < end_d)
                .all()
            )

        curr = period_rows(start, end)
        prev = period_rows(prev_start, prev_end)

        def agg(rows):
            income = sum(r.amount for r in rows if r.type == "수입")
            expense = sum(r.amount for r in rows if r.type == "지출")
            by_cat: dict[str, int] = defaultdict(int)
            for r in rows:
                if r.type == "지출":
                    by_cat[r.category] += r.amount
            return {"income": income, "expense": expense, "by_category": dict(by_cat)}

        from datetime import date as _date, timedelta as _td
        end_inclusive = (_date.fromisoformat(end) - _td(days=1)).isoformat()

        return {
            "year": y, "month": m,
            "payday": payday, "period_start": start, "period_end": end,
            "period_end_inclusive": end_inclusive,
            "current": agg(curr),
            "previous": agg(prev),
        }


# ── 자산 API ──────────────────────────────────────────────────────────────────

@app.get("/api/assets")
async def list_assets() -> list[dict]:
    with _session() as session:
        rows = session.query(AssetItem).order_by(AssetItem.asset_type, AssetItem.name).all()
        return [
            {"id": r.id, "name": r.name, "asset_type": r.asset_type, "amount": r.amount, "note": r.note}
            for r in rows
        ]


@app.post("/api/assets", status_code=201)
async def create_asset(body: AssetCreate) -> dict:
    with _session() as session:
        row = AssetItem(name=body.name, asset_type=body.asset_type, amount=body.amount, note=body.note)
        session.add(row)
        session.commit()
        return {"id": row.id, "name": row.name, "asset_type": row.asset_type, "amount": row.amount}


@app.put("/api/assets/{asset_id}")
async def update_asset(asset_id: int, body: AssetUpdate) -> dict:
    with _session() as session:
        row = session.query(AssetItem).filter_by(id=asset_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        if body.name is not None:
            row.name = body.name
        if body.asset_type is not None:
            row.asset_type = body.asset_type
        if body.amount is not None:
            row.amount = body.amount
        if body.note is not None:
            row.note = body.note
        session.commit()
        return {"id": row.id, "name": row.name, "asset_type": row.asset_type, "amount": row.amount}


@app.delete("/api/assets/{asset_id}")
async def delete_asset(asset_id: int) -> dict:
    with _session() as session:
        row = session.query(AssetItem).filter_by(id=asset_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        session.delete(row)
        session.commit()
        return {"deleted": asset_id}


# ── 고정 거래 API ─────────────────────────────────────────────────────────────

class RecurringCreate(BaseModel):
    type: str           # 수입 | 지출
    category: str
    amount: int
    memo: str = ""
    day_of_month: int = 1   # 1~28


class RecurringUpdate(BaseModel):
    is_active: int | None = None
    amount: int | None = None
    memo: str | None = None
    day_of_month: int | None = None


def _apply_recurring_to_month(year: int, month: int) -> int:
    """활성 고정거래를 지정 연월에 적용. 이미 적용된 항목은 건너뜀. 적용 건수 반환."""
    import calendar
    max_day = calendar.monthrange(year, month)[1]
    with _session() as session:
        templates = session.query(RecurringTransaction).filter_by(is_active=1).all()
        count = 0
        for t in templates:
            existing = session.query(LedgerTransaction).filter(
                LedgerTransaction.source_recurring_id == t.id,
                LedgerTransaction.date.startswith(f"{year:04d}-{month:02d}"),
            ).first()
            if existing:
                continue
            day = min(t.day_of_month, max_day)
            session.add(LedgerTransaction(
                date=f"{year:04d}-{month:02d}-{day:02d}",
                type=t.type,
                category=t.category,
                amount=t.amount,
                memo=t.memo or "[고정]",
                source_recurring_id=t.id,
            ))
            count += 1
        session.commit()
    return count


@app.get("/api/recurring")
async def list_recurring() -> list[dict]:
    with _session() as session:
        rows = session.query(RecurringTransaction).order_by(
            RecurringTransaction.type.desc(),   # 수입 먼저
            RecurringTransaction.day_of_month,
        ).all()
        return [
            {"id": r.id, "type": r.type, "category": r.category,
             "amount": r.amount, "memo": r.memo,
             "day_of_month": r.day_of_month, "is_active": r.is_active}
            for r in rows
        ]


@app.post("/api/recurring", status_code=201)
async def create_recurring(body: RecurringCreate) -> dict:
    with _session() as session:
        row = RecurringTransaction(
            type=body.type, category=body.category, amount=body.amount,
            memo=body.memo, day_of_month=max(1, min(28, body.day_of_month)),
        )
        session.add(row)
        session.commit()
        return {"id": row.id}


@app.patch("/api/recurring/{rid}")
async def update_recurring(rid: int, body: RecurringUpdate) -> dict:
    with _session() as session:
        row = session.query(RecurringTransaction).filter_by(id=rid).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        if body.is_active is not None:
            row.is_active = body.is_active
        if body.amount is not None:
            row.amount = body.amount
        if body.memo is not None:
            row.memo = body.memo
        if body.day_of_month is not None:
            row.day_of_month = max(1, min(28, body.day_of_month))
        session.commit()
        return {"ok": True}


@app.delete("/api/recurring/{rid}")
async def delete_recurring(rid: int) -> dict:
    with _session() as session:
        row = session.query(RecurringTransaction).filter_by(id=rid).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        session.delete(row)
        session.commit()
        return {"deleted": rid}


@app.post("/api/recurring/apply")
async def apply_recurring(year: int, month: int) -> dict:
    """지정 월에 활성 고정거래를 일괄 적용."""
    count = _apply_recurring_to_month(year, month)
    return {"applied": count}


# ── 포트폴리오 (보유 종목 평가 + 배당) ────────────────────────────────────────────

_portfolio_cache: dict = {"data": [], "ts": 0.0}
_PORTFOLIO_TTL = 90  # 1.5분 — 관심목록 시세 준실시간 갱신 (프런트 60초 폴링)

_pxdf_cache: dict = {}      # "ticker:market:period" -> (ts, DataFrame)
_PXDF_TTL = 1800           # 30분 — history/analytics/backtest/sparkline 공용

_div_cache: dict = {}       # "ticker:market" -> (ts, {rate, yield, months})
_DIV_TTL = 24 * 3600       # 배당 정보는 하루 1회면 충분


def _price_df(ticker: str, market: str, period: str = "1y"):
    """가격 시계열 통합 캐시 — history·analytics·backtest·스파크라인이 공유."""
    import time

    from app.core.algo_pipeline import _fetch_price_df

    key = f"{ticker}:{market}:{period}"
    now = time.time()
    hit = _pxdf_cache.get(key)
    if hit and now - hit[0] < _PXDF_TTL:
        return hit[1]
    df = _fetch_price_df(ticker, market, period=period)
    _pxdf_cache[key] = (now, df)
    return df


def _dividends(ticker: str, market: str) -> dict:
    """주당 배당·수익률·지급월 — 24시간 캐시."""
    import time

    key = f"{ticker}:{market}"
    now = time.time()
    hit = _div_cache.get(key)
    if hit and now - hit[0] < _DIV_TTL:
        return hit[1]
    out = {"rate": 0.0, "yield": 0.0, "months": []}
    try:
        import time as _time
        from datetime import datetime

        import yfinance as yf

        yft = yf.Ticker(ticker if market == "US" else f"{ticker}.KS")

        # 1순위: 실제 배당 지급 이력 — 개별주·ETF 모두 신뢰 가능
        #   연 배당 = 최근 정기 배당액 × 연간 지급횟수 (지급 시점에 따른 TTM 3/5회 편차 방지)
        #   지급 이력이 부족하면 TTM 합, 그것도 없으면 info 필드
        fwd = ttm = 0.0
        try:
            divs = yft.dividends
            if divs is not None and len(divs):
                cutoff = _time.time() - 370 * 86400
                recent = sorted(
                    ((ts.timestamp(), float(v)) for ts, v in divs.items() if float(v) > 0),
                    key=lambda x: x[0],
                )
                ttm = sum(v for t, v in recent if t >= cutoff)
                base = [x for x in recent if x[0] >= cutoff] or recent[-4:]
                out["months"] = sorted({datetime.fromtimestamp(t).month for t, _ in base})
                tail = recent[-6:]
                if len(tail) >= 3:
                    gaps = [tail[i + 1][0] - tail[i][0] for i in range(len(tail) - 1)]
                    med_gap = sorted(gaps)[len(gaps) // 2]
                    if med_gap > 0:
                        freq = max(1, min(12, round(365 * 86400 / med_gap)))
                        fwd = tail[-1][1] * freq
        except Exception:
            pass

        # info 필드 (이력이 부족할 때 폴백)
        info = {}
        try:
            info = yft.info or {}
        except Exception:
            info = {}

        rate = fwd or ttm or float(
            info.get("dividendRate") or info.get("trailingAnnualDividendRate") or 0
        )
        out["rate"] = round(rate, 4)

        # 수익률은 get_portfolio 에서 rate/현재가로 계산 (스케일 모호성 없음).
        # 여기서는 rate 를 못 구한 경우의 폴백만 info 에서.
        if rate <= 0:
            _dy = float(
                info.get("dividendYield") or info.get("trailingAnnualDividendYield") or 0
            )
            out["yield"] = _dy / 100 if _dy > 1 else _dy
    except Exception as e:
        logger.debug("dividend fetch failed %s: %s", key, e)
    _div_cache[key] = (now, out)
    return out


def _us_market_state() -> str:
    """ET 근사로 미국 장 상태 추정 (API 호출 없이, 표시용)."""
    from datetime import datetime, timedelta, timezone

    et = datetime.now(timezone.utc) - timedelta(hours=5)
    if et.weekday() >= 5:
        return "CLOSED"
    hm = et.hour * 60 + et.minute
    if hm < 4 * 60:
        return "CLOSED"
    if hm < 9 * 60 + 30:
        return "PRE"
    if hm < 16 * 60:
        return "REGULAR"
    if hm < 20 * 60:
        return "POST"
    return "CLOSED"


def _kr_market_state() -> str:
    """KST 근사로 한국(KRX) 장 상태 추정 (API 호출 없이, 표시용). 공휴일 미반영."""
    from datetime import datetime, timedelta, timezone

    kst = datetime.now(timezone.utc) + timedelta(hours=9)
    if kst.weekday() >= 5:
        return "CLOSED"
    hm = kst.hour * 60 + kst.minute
    if hm < 8 * 60:
        return "CLOSED"
    if hm < 9 * 60:                 # 08:00~09:00 장 시작 동시호가
        return "PRE"
    if hm < 15 * 60 + 30:           # 09:00~15:30 정규장
        return "REGULAR"
    if hm < 18 * 60:               # 15:30~18:00 시간외
        return "POST"
    return "CLOSED"


def _batch_prices(items: list[tuple]) -> dict:
    """관심목록 시세 배치 조회.

    1) 일봉 1개월 다운로드 → 전일종가·스파크라인, 장 마감 시 현재가
    2) 1분봉 당일 다운로드(prepost=True) → 장중은 물론 프리·애프터마켓 체결가로도
       덮어씀 (yfinance 기준 ≈15분 지연). prepost 없이는 정규장 마감 직후부터
       다음 개장 전까지 몇 시간 동안 마감가가 그대로 굳어 "실시간과 다르다"는
       문제가 생긴다 — 한국 시장(.KS)은 애프터마켓 데이터가 없으면 그냥 무시됨.
    """
    import yfinance as yf
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone

    us = [t for (t, m, *_) in items if m == "US"]
    kr = [f"{t}.KS" for (t, m, *_) in items if m == "KR"]
    px: dict = {}
    et_today = (datetime.now(timezone.utc) - timedelta(hours=5)).date()

    def _daily(syms):
        if not syms:
            return
        try:
            df = yf.download(
                syms, period="1mo", interval="1d", progress=False,
                group_by="ticker", threads=True, auto_adjust=False,
            )
            multi = hasattr(df.columns, "levels")
            for s in syms:
                try:
                    c = (df[s]["Close"] if multi else df["Close"]).dropna()
                    if not len(c):
                        continue
                    last_is_today = c.index[-1].date() >= et_today
                    prev = (
                        float(c.iloc[-2])
                        if (last_is_today and len(c) > 1)
                        else float(c.iloc[-1])
                    )
                    px[s] = {
                        "last": float(c.iloc[-1]),
                        "prev": prev,
                        "spark": [round(float(x), 4) for x in c.tolist()][-30:],
                    }
                except Exception:
                    continue
        except Exception as e:
            logger.warning("batch daily price failed (%s): %s", syms, e)

    def _intraday(syms):
        if not syms:
            return
        try:
            df = yf.download(
                syms, period="1d", interval="1m", progress=False,
                group_by="ticker", threads=True, auto_adjust=False, prepost=True,
            )
            multi = hasattr(df.columns, "levels")
            for s in syms:
                try:
                    c = (df[s]["Close"] if multi else df["Close"]).dropna()
                    if len(c) and s in px:
                        px[s]["last"] = float(c.iloc[-1])
                except Exception:
                    continue
        except Exception as e:
            logger.debug("batch intraday price failed (%s): %s", syms, e)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(_daily, [us, kr]))
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(_intraday, [us, kr]))
    return px


def _bust_market_caches() -> None:
    """관심종목·보유수량 변경 시 시세/분석 캐시를 무효화 (다음 조회에서 재계산)."""
    _portfolio_cache["data"] = []
    _portfolio_cache["ts"] = 0.0
    _analytics_cache.clear()


@app.get("/api/portfolio")
async def get_portfolio(refresh: bool = False) -> list[dict]:
    """관심종목 전체의 현재가·스파크라인·배당 + (보유 시) 평가금액. 원화(KRW) 기준."""
    import time
    now = time.time()
    if not refresh and now - _portfolio_cache["ts"] < _PORTFOLIO_TTL and _portfolio_cache["data"]:
        return _portfolio_cache["data"]

    # USD/KRW 환율 (매크로 캐시에서, 없으면 기본값)
    usd_krw = _macro_cache.get("data", {}).get("usd_krw", {}).get("price") or 1380.0

    with _session() as session:
        rows = session.query(Watchlist).all()   # 미보유(수량 0) 종목도 현재가는 채운다
        items = [
            (r.ticker, r.market, r.name, float(r.quantity or 0), float(r.avg_price or 0))
            for r in rows
        ]

    if not items:
        _portfolio_cache["data"] = []
        _portfolio_cache["ts"] = now
        return []

    px = _batch_prices(items)
    us_state = _us_market_state()
    kr_state = _kr_market_state()

    from concurrent.futures import ThreadPoolExecutor

    tm_keys = [(t, m) for (t, m, *_) in items]
    with ThreadPoolExecutor(max_workers=4) as pool:
        div_map = dict(zip(tm_keys, pool.map(lambda tm: _dividends(*tm), tm_keys), strict=False))

    result = []
    for (ticker, market, name, qty, avg_p) in items:
        sym = ticker if market == "US" else f"{ticker}.KS"
        lp = px.get(sym)
        if lp is None:
            df = _price_df(ticker, market, "1y")
            if df is not None and not getattr(df, "empty", True) and "Close" in df.columns:
                cl = df["Close"].dropna()
                if len(cl):
                    lp = {
                        "last": float(cl.iloc[-1]),
                        "prev": float(cl.iloc[-2]) if len(cl) > 1 else float(cl.iloc[-1]),
                        "spark": [round(float(x), 4) for x in cl.tolist()][-30:],
                    }

        price_raw = lp["last"] if lp else None
        prev_close_raw = lp["prev"] if lp else None
        div = div_map.get((ticker, market), {"rate": 0.0, "yield": 0.0, "months": []})

        # 수익률 = 주당 연 배당 ÷ 현재가 (info 의 모호한 스케일 대신 직접 계산)
        div_yield = (
            round(div["rate"] / price_raw, 4)
            if (div["rate"] and price_raw)
            else div["yield"]
        )

        pd_data = {
            "price": price_raw,
            "prev_close": prev_close_raw,
            "market_state": us_state if market == "US" else kr_state,
            "dividend_rate": div["rate"],
            "dividend_yield": div_yield,
            "dividend_months": div["months"],
            "sparkline": lp["spark"] if lp else [],
            "currency": "USD" if market == "US" else "KRW",
        }
        # 현재가 → 원화 환산
        price_krw = None
        if price_raw is not None:
            price_krw = round(price_raw * usd_krw) if market == "US" else round(price_raw)

        div_rate = pd_data["dividend_rate"]   # 주당 연간 배당 (현지통화)
        div_rate_krw = round(div_rate * usd_krw) if (div_rate and market == "US") else div_rate

        curr_val = round(price_krw * qty) if (price_krw and qty > 0) else None
        cost = round(avg_p * qty) if (avg_p and qty > 0) else None
        gl = round(curr_val - cost) if (curr_val is not None and cost) else None
        gl_pct = round(gl / cost * 100, 2) if (gl is not None and cost) else None

        result.append({
            "ticker": ticker,
            "market": market,
            "name": name,
            "quantity": qty,
            "avg_price": avg_p,
            "current_price_orig": price_raw,
            "current_price_krw": price_krw,
            "current_value": curr_val,
            "cost": cost,
            "gain_loss": gl,
            "gain_loss_pct": gl_pct,
            "dividend_rate_orig": div_rate,
            "dividend_rate_krw": div_rate_krw,
            "dividend_yield": pd_data["dividend_yield"],
            "annual_dividend_krw": round(div_rate_krw * qty) if div_rate_krw else 0,
            "currency": pd_data["currency"],
            "market_state": pd_data.get("market_state", ""),
            "prev_close": pd_data.get("prev_close"),
            "sparkline": pd_data.get("sparkline", []),
            "dividend_months": pd_data.get("dividend_months", []),
            "usd_krw": usd_krw,
        })

    result.sort(key=lambda x: x["ticker"])
    _portfolio_cache["data"] = result
    _portfolio_cache["ts"] = now

    # 순자산 스냅샷 기록 (하루 1건 upsert)
    try:
        stock_value = sum(p["current_value"] or 0 for p in result)
        stock_cost = sum(p["cost"] or 0 for p in result)
        with _session() as s:
            assets_total = sum(a.amount or 0 for a in s.query(AssetItem).all())
        _record_networth_snapshot(assets_total, stock_value, stock_cost)
    except Exception as e:
        logger.debug("networth snapshot skipped: %s", e)

    return result


def _record_networth_snapshot(total_assets: int, stock_value: int, stock_cost: int) -> None:
    today = date.today().isoformat()
    nw = int(total_assets) + int(stock_value)
    with _session() as s:
        row = s.query(NetWorthSnapshot).filter_by(date=today).first()
        if row:
            row.total_assets = int(total_assets)
            row.stock_value = int(stock_value)
            row.stock_cost = int(stock_cost)
            row.net_worth = nw
        else:
            s.add(
                NetWorthSnapshot(
                    date=today,
                    total_assets=int(total_assets),
                    stock_value=int(stock_value),
                    stock_cost=int(stock_cost),
                    net_worth=nw,
                )
            )
        s.commit()


@app.get("/api/networth/history")
async def networth_history(days: int = 180) -> list[dict]:
    """순자산 추이 (일별 스냅샷)."""
    with _session() as s:
        rows = s.query(NetWorthSnapshot).order_by(NetWorthSnapshot.date).all()
        out = [
            {
                "date": r.date,
                "net_worth": r.net_worth,
                "total_assets": r.total_assets,
                "stock_value": r.stock_value,
                "stock_cost": r.stock_cost,
            }
            for r in rows
        ]
    return out[-days:]



# ── 가격 히스토리 (차트·스파크라인·OHLC) ─────────────────────────────────────

_history_cache: dict = {}
_HISTORY_TTL = 600  # 10분

_RANGE_MAP = {
    "1일": "5d",
    "1주": "5d",
    "1개월": "1mo",
    "3개월": "3mo",
    "1년": "1y",
    "전체": "max",
    "1d": "5d",
    "1w": "5d",
    "5d": "5d",
    "1mo": "1mo",
    "1m": "1mo",
    "3mo": "3mo",
    "3m": "3mo",
    "6mo": "6mo",
    "1y": "1y",
    "max": "max",
    "all": "max",
}
_RANGE_WINDOW = {"5d": 6, "1mo": 22, "3mo": 66, "6mo": 132, "1y": 252, "max": 100000}


@app.get("/api/history/{ticker}")
async def price_history(ticker: str, market: str = "US", range: str = "3개월") -> dict:
    """종가·OHLC·거래량·MA20·52주 고저. 차트/스파크라인 공용."""
    import time

    t, m = ticker.upper(), market.upper()
    rng = _RANGE_MAP.get(range, "3mo")
    ck = f"{t}:{m}:{rng}"
    now = time.time()
    hit = _history_cache.get(ck)
    if hit and now - hit[0] < _HISTORY_TTL:
        return hit[1]

    period = "max" if rng == "max" else ("2y" if rng == "1y" else "1y")
    try:
        df = _price_df(t, m, period=period)
    except Exception as e:
        logger.warning("history fetch failed %s: %s", t, e)
        df = None

    empty = {
        "ticker": t,
        "market": m,
        "range": rng,
        "points": [],
        "ma20": [],
        "week52_high": None,
        "week52_low": None,
        "last_close": None,
        "prev_close": None,
        "day_open": None,
        "day_high": None,
        "day_low": None,
        "day_volume": None,
        "change_pct": None,
    }
    if df is None or getattr(df, "empty", True):
        return empty

    try:
        import math

        need = {"Open", "High", "Low", "Close", "Volume"}
        if not need.issubset(set(df.columns)):
            return empty

        # 진행 중인 당일 등 OHLC 가 비어 있는 꼬리 행 제거 (차트 급락·시고저 공백 방지)
        df = df.dropna(subset=["Open", "High", "Low", "Close"])
        if df.empty:
            return empty

        ma20_full = df["Close"].rolling(20).mean()
        window = _RANGE_WINDOW.get(rng, 66)
        wdf = df if rng == "max" else df.tail(window)
        ma_w = ma20_full.reindex(wdf.index)

        rows = []
        for idx, (dt, r) in enumerate(wdf.iterrows()):
            rows.append(
                {
                    "d": dt.strftime("%Y-%m-%d"),
                    "o": round(float(r["Open"]), 4),
                    "h": round(float(r["High"]), 4),
                    "l": round(float(r["Low"]), 4),
                    "c": round(float(r["Close"]), 4),
                    "v": int(r["Volume"]) if not math.isnan(r["Volume"]) else 0,
                    "ma": (
                        round(float(ma_w.iloc[idx]), 4) if not math.isnan(ma_w.iloc[idx]) else None
                    ),
                }
            )

        # 다운샘플 (최대 ~130 포인트)
        if len(rows) > 130:
            step = math.ceil(len(rows) / 130)
            rows = rows[::step] + ([rows[-1]] if (len(rows) - 1) % step else [])

        last = df.iloc[-1]
        prev = df.iloc[-2] if len(df) > 1 else last
        last_c = float(last["Close"])
        prev_c = float(prev["Close"])
        y252 = df.tail(252)
        out = {
            "ticker": t,
            "market": m,
            "range": rng,
            "points": rows,
            "ma20": [x["ma"] for x in rows],
            "week52_high": round(float(y252["High"].max()), 4),
            "week52_low": round(float(y252["Low"].min()), 4),
            "last_close": round(last_c, 4),
            "prev_close": round(prev_c, 4),
            "day_open": round(float(last["Open"]), 4),
            "day_high": round(float(last["High"]), 4),
            "day_low": round(float(last["Low"]), 4),
            "day_volume": int(last["Volume"]) if not math.isnan(float(last["Volume"])) else 0,
            "change_pct": round((last_c / prev_c - 1) * 100, 2) if prev_c else None,
        }
        _history_cache[ck] = (now, out)
        return out
    except Exception as e:
        logger.warning("history build failed %s: %s", t, e)
        return empty


# ── 포트폴리오 계량 분석 (gs-quant 스타일) ───────────────────────────────────

_BENCHMARK = "SPY"  # 글로벌 주식 벤치마크
_analytics_cache: dict = {}
_ANALYTICS_TTL = 1800  # 30분


def _rf_annual() -> float:
    """무위험수익률 추정: 미국 10Y 금리(캐시), 없으면 4%."""
    try:
        v = _get_macro_cached().get("bonds_10y", {}).get("price")
        if v:
            return float(v) / 100.0
    except Exception:
        pass
    return 0.04


def _aligned_returns(tickers: list[tuple[str, str]], period: str = "1y"):
    """
    보유 종목 + 벤치마크의 일간 종가를 받아 공통 날짜로 정렬한 수익률을 반환.
    returns (labels, returns_matrix, bench_returns) — 실패 종목은 제외.
    """
    import pandas as pd

    series: dict[str, pd.Series] = {}
    from concurrent.futures import ThreadPoolExecutor

    def _one(tm):
        t, m = tm
        try:
            df = _price_df(t, m, period=period)
            if df is not None and not getattr(df, "empty", True) and "Close" in df.columns:
                return t, df["Close"].dropna()
        except Exception as e:
            logger.debug("analytics price fetch failed %s: %s", t, e)
        return t, None

    jobs = list(tickers) + [(_BENCHMARK, "US")]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for t, s in pool.map(_one, jobs):
            if s is not None and len(s) > 30:
                series[t] = s

    if _BENCHMARK not in series or len(series) < 2:
        return [], [], []

    frame = pd.concat(series, axis=1).dropna()
    if len(frame) < 30:
        return [], [], []

    rets = frame.pct_change().dropna()
    bench = [float(x) for x in rets[_BENCHMARK].tolist()]
    labels = [t for (t, _) in tickers if t in rets.columns]
    matrix = [[float(x) for x in rets[t].tolist()] for t in labels]
    return labels, matrix, bench


@app.get("/api/portfolio/analytics")
async def portfolio_analytics(refresh: bool = False, period: str = "1y") -> dict:
    """보유 포트폴리오의 위험·분산·비중 최적화 분석."""
    import time

    from app.core import quant

    ck = f"analytics:{period}"
    now = time.time()
    hit = _analytics_cache.get(ck)
    if not refresh and hit and now - hit[0] < _ANALYTICS_TTL:
        return hit[1]

    with _session() as session:
        rows = session.query(Watchlist).filter(Watchlist.quantity > 0).all()
        holds = [
            (r.ticker, r.market, float(r.quantity or 0), float(r.avg_price or 0)) for r in rows
        ]

    if len(holds) < 2:
        return {
            "ok": False,
            "reason": "보유 종목이 2개 이상이어야 분석할 수 있습니다.",
            "holdings": len(holds),
        }

    tickers = [(t, m) for (t, m, _, _) in holds]
    labels, matrix, bench = _aligned_returns(tickers, period)
    if not labels or len(labels) < 2:
        return {
            "ok": False,
            "reason": "가격 시계열을 충분히 확보하지 못했습니다.",
            "holdings": len(holds),
        }

    # 현재 비중 (평가금액 기준) — /api/portfolio 재사용
    pf = await get_portfolio()
    val_by_ticker = {p["ticker"]: (p.get("current_value") or 0) for p in pf}
    raw_w = [val_by_ticker.get(t, 0) for t in labels]
    tot = sum(raw_w) or 1.0
    cur_w = [w / tot for w in raw_w]
    if sum(cur_w) == 0:
        cur_w = quant.equal_weights(len(labels))

    rf = _rf_annual()
    rba = {t: matrix[i] for i, t in enumerate(labels)}

    def _scheme(name, w):
        pr = quant.portfolio_returns(matrix, w)
        m = quant.portfolio_metrics(pr, rf)
        m["diversification_ratio"] = round(quant.diversification_ratio(matrix, w), 2)
        m["effective_holdings"] = round(quant.effective_holdings(w), 2)
        m["weights"] = {labels[i]: round(w[i], 4) for i in range(len(labels))}
        m["risk_contributions"] = {
            labels[i]: round(rc, 4) for i, rc in enumerate(quant.risk_contributions(matrix, w))
        }
        m["name"] = name
        return m

    schemes = {
        "current": _scheme("현재 비중", cur_w),
        "equal": _scheme("동일 비중", quant.equal_weights(len(labels))),
        "inverse_vol": _scheme("역변동성", quant.inverse_vol_weights(matrix)),
        "risk_parity": _scheme("리스크 패리티", quant.risk_parity_weights(matrix)),
        "min_variance": _scheme("최소 분산", quant.min_variance_weights(matrix)),
    }

    per_asset = []
    for i, t in enumerate(labels):
        per_asset.append(
            {
                "ticker": t,
                "weight": round(cur_w[i], 4),
                "volatility": round(quant.annualized_volatility(matrix[i]), 4),
                "beta": round(quant.beta(matrix[i], bench), 2),
                "sharpe": round(quant.sharpe_ratio(matrix[i], rf), 2),
                "max_drawdown": round(quant.max_drawdown(matrix[i]), 4),
                "corr_benchmark": round(quant.correlation(matrix[i], bench), 2),
            }
        )

    out = {
        "ok": True,
        "period": period,
        "as_of": date.today().isoformat(),
        "benchmark": _BENCHMARK,
        "rf_annual": round(rf, 4),
        "labels": labels,
        "observations": len(bench),
        "current": schemes["current"],
        "schemes": schemes,
        "benchmark_metrics": quant.portfolio_metrics(bench, rf),
        "per_asset": per_asset,
        "correlation": quant.correlation_matrix(rba),
        "avg_correlation": round(quant.average_pairwise_correlation(rba), 2),
        "portfolio_beta": round(
            sum(cur_w[i] * quant.beta(matrix[i], bench) for i in range(len(labels))), 2
        ),
        "concentration_hhi": round(quant.herfindahl_index(cur_w), 3),
    }
    _analytics_cache[ck] = (now, out)
    return out


class BacktestReq(BaseModel):
    schemes: list[str] = ["current", "equal", "risk_parity"]
    period: str = "1y"
    lookback_days: int = 63
    rebalance_days: int = 21


@app.post("/api/backtest")
async def run_backtest(body: BacktestReq) -> dict:
    """보유 종목으로 여러 비중 전략을 주기적 리밸런싱 백테스트."""
    from app.core import quant

    with _session() as session:
        rows = session.query(Watchlist).filter(Watchlist.quantity > 0).all()
        holds = [(r.ticker, r.market) for r in rows]

    if len(holds) < 2:
        return {"ok": False, "reason": "보유 종목이 2개 이상이어야 백테스트할 수 있습니다."}

    labels, matrix, bench = _aligned_returns(holds, body.period)
    if not labels or len(labels) < 2:
        return {"ok": False, "reason": "가격 시계열을 확보하지 못했습니다."}

    pf = await get_portfolio()
    val = {p["ticker"]: (p.get("current_value") or 0) for p in pf}
    raw = [val.get(t, 0) for t in labels]
    tot = sum(raw) or 1.0
    cur_w = [w / tot for w in raw] if tot else quant.equal_weights(len(labels))

    rf = _rf_annual()
    valid = [
        s
        for s in body.schemes
        if s in ("current", "equal", "inverse_vol", "risk_parity", "min_variance")
    ]
    results = []
    for s in valid or ["current", "equal", "risk_parity"]:
        r = quant.backtest_rebalance(
            matrix,
            scheme=s,
            current_weights=cur_w,
            lookback=max(20, body.lookback_days),
            rebalance_every=max(5, body.rebalance_days),
            rf_annual=rf,
        )
        # equity 다운샘플 (최대 120 포인트)
        eq = r["equity"]
        if len(eq) > 120:
            step = (len(eq) + 119) // 120
            eq = eq[::step] + ([eq[-1]] if (len(eq) - 1) % step else [])
        results.append(
            {
                "scheme": s,
                "name": {
                    "current": "현재 비중",
                    "equal": "동일 비중",
                    "inverse_vol": "역변동성",
                    "risk_parity": "리스크 패리티",
                    "min_variance": "최소 분산",
                }.get(s, s),
                "equity": eq,
                "metrics": r["metrics"],
                "final_weights": {labels[i]: r["final_weights"][i] for i in range(len(labels))},
            }
        )

    # 벤치마크(SPY) 비교 — 전략과 동일 구간으로 정렬
    _lb = max(20, body.lookback_days)
    _bt_start = min(_lb, max(0, len(bench) - 1))
    bench_eq = quant.equity_curve(bench[_bt_start:])
    if len(bench_eq) > 120:
        step = (len(bench_eq) + 119) // 120
        bench_eq = bench_eq[::step] + ([bench_eq[-1]] if (len(bench_eq) - 1) % step else [])

    return {
        "ok": True,
        "period": body.period,
        "labels": labels,
        "lookback_days": body.lookback_days,
        "rebalance_days": body.rebalance_days,
        "results": results,
        "benchmark": {
            "ticker": _BENCHMARK,
            "equity": bench_eq,
            "metrics": quant.portfolio_metrics(bench[_bt_start:], rf),
        },
    }


class RebalanceReq(BaseModel):
    scheme: str = "risk_parity"      # equal | inverse_vol | risk_parity | min_variance
    cash_add_krw: float = 0.0        # 추가 투입 현금(원)
    period: str = "1y"


@app.post("/api/portfolio/rebalance")
async def rebalance_orders(body: RebalanceReq) -> dict:
    """목표 비중 도달을 위한 종목별 매수/매도 주식 수 (정수 주, 원화 기준)."""
    from app.core import quant

    with _session() as session:
        rows = session.query(Watchlist).filter(Watchlist.quantity > 0).all()
        holds = [(r.ticker, r.market, float(r.quantity or 0)) for r in rows]

    if len(holds) < 2:
        return {"ok": False, "reason": "보유 종목이 2개 이상이어야 리밸런싱할 수 있습니다."}

    tickers = [(t, m) for (t, m, _) in holds]
    labels, matrix, _bench = _aligned_returns(tickers, body.period)
    if not labels or len(labels) < 2:
        return {"ok": False, "reason": "가격 시계열을 확보하지 못했습니다."}

    scheme = body.scheme if body.scheme in ("equal", "inverse_vol", "risk_parity", "min_variance") else "risk_parity"
    if scheme == "equal":
        tw = quant.equal_weights(len(labels))
    elif scheme == "inverse_vol":
        tw = quant.inverse_vol_weights(matrix)
    elif scheme == "min_variance":
        tw = quant.min_variance_weights(matrix)
    else:
        tw = quant.risk_parity_weights(matrix)

    pf = await get_portfolio()
    by_t = {p["ticker"]: p for p in pf}
    qty_by_t = {t: q for (t, _m, q) in holds}

    cur_val = {t: (by_t.get(t, {}).get("current_value") or 0) for t in labels}
    total_now = sum(cur_val.values())
    invest = total_now + max(0.0, body.cash_add_krw)
    if total_now <= 0:
        return {"ok": False, "reason": "평가금액을 계산할 수 없습니다."}

    orders = []
    buy_krw = sell_krw = 0.0
    for i, t in enumerate(labels):
        p = by_t.get(t, {})
        px = p.get("current_price_krw")
        if not px:
            continue
        cur_sh = qty_by_t.get(t, 0)
        tgt_val = invest * tw[i]
        tgt_sh = round(tgt_val / px)
        delta = tgt_sh - cur_sh
        delta_krw = round(delta * px)
        if delta_krw > 0:
            buy_krw += delta_krw
        else:
            sell_krw += -delta_krw
        orders.append({
            "ticker": t,
            "name": p.get("name") or t,
            "market": p.get("market"),
            "price_krw": round(px),
            "current_shares": round(cur_sh, 4) if cur_sh % 1 else int(cur_sh),
            "current_weight": round(cur_val[t] / total_now, 4) if total_now else 0,
            "target_weight": round(tw[i], 4),
            "target_shares": tgt_sh,
            "delta_shares": round(delta, 4) if delta % 1 else int(delta),
            "delta_krw": delta_krw,
            "action": "매수" if delta > 0 else ("매도" if delta < 0 else "유지"),
        })

    orders.sort(key=lambda o: o["delta_krw"])
    return {
        "ok": True,
        "scheme": scheme,
        "scheme_name": {"equal": "동일 비중", "inverse_vol": "역변동성",
                        "risk_parity": "리스크 패리티", "min_variance": "최소 분산"}[scheme],
        "total_now_krw": round(total_now),
        "cash_add_krw": round(max(0.0, body.cash_add_krw)),
        "invest_krw": round(invest),
        "buy_krw": round(buy_krw),
        "sell_krw": round(sell_krw),
        "orders": orders,
    }


# ── 시장 전망 (섹터 로테이션 + 종목 추천) ────────────────────────────────────

_SECTOR_ETFS = {
    "XLK": "기술", "XLC": "커뮤니케이션", "XLY": "임의소비재", "XLP": "필수소비재",
    "XLV": "헬스케어", "XLF": "금융", "XLI": "산업재", "XLE": "에너지",
    "XLB": "소재", "XLRE": "부동산", "XLU": "유틸리티",
}
_SECTOR_STOCKS = {
    "XLK": ["AAPL", "MSFT", "NVDA", "AVGO"],
    "XLC": ["GOOGL", "META", "NFLX"],
    "XLY": ["AMZN", "TSLA", "HD", "MCD"],
    "XLP": ["PG", "KO", "COST", "WMT"],
    "XLV": ["LLY", "UNH", "JNJ", "ABBV"],
    "XLF": ["JPM", "V", "MA", "BAC"],
    "XLI": ["GE", "CAT", "HON", "RTX"],
    "XLE": ["XOM", "CVX", "COP"],
    "XLB": ["LIN", "SHW", "FCX"],
    "XLRE": ["PLD", "AMT", "EQIX"],
    "XLU": ["NEE", "SO", "DUK"],
}

_outlook_cache: dict = {"data": None, "ts": 0.0}
_OUTLOOK_TTL = 3600  # 1시간


def _compute_outlook() -> dict:
    import yfinance as yf

    from app.core import market_scan as ms

    stocks = sorted({s for lst in _SECTOR_STOCKS.values() for s in lst})
    syms = ["SPY", *_SECTOR_ETFS.keys(), *stocks]

    try:
        df = yf.download(
            syms, period="1y", progress=False, group_by="ticker",
            threads=True, auto_adjust=True,
        )
    except Exception as e:
        logger.warning("outlook batch download failed: %s", e)
        return {"ok": False, "reason": "시세를 불러오지 못했습니다."}

    multi = hasattr(df.columns, "levels")

    def closes(sym: str) -> list[float]:
        try:
            s = (df[sym]["Close"] if multi else df["Close"]).dropna()
            return [float(x) for x in s.tolist()]
        except Exception:
            return []

    spx_c = closes("SPY")
    if len(spx_c) < 60:
        return {"ok": False, "reason": "지수 데이터가 부족합니다."}
    spx_mp = ms.momentum_profile(spx_c)

    sectors = []
    for etf, name in _SECTOR_ETFS.items():
        c = closes(etf)
        if len(c) < 60:
            continue
        mp = ms.momentum_profile(c)
        rs = ms.relative_strength(c, spx_c)
        score = ms.trend_score(mp, rs)
        grade, tone = ms.score_label(score)
        sectors.append({
            "etf": etf, "name": name, "score": score, "grade": grade, "tone": tone,
            "ret_1m": mp["ret_1m"], "ret_3m": mp["ret_3m"], "ret_6m": mp["ret_6m"],
            "rel_strength": rs, "rsi": mp["rsi"],
            "above_ma200": mp["above_ma200"],
        })
    sectors.sort(key=lambda s: s["score"], reverse=True)

    breadth = None
    if sectors:
        breadth = round(
            sum(1 for s in sectors if s["above_ma200"]) / len(sectors), 2
        )

    macro = _get_macro_cached()
    cape = (macro.get("cape") or {}).get("value")
    vix = (macro.get("vix") or {}).get("price")
    tnx = (macro.get("bonds_10y") or {}).get("price")
    regime = ms.market_regime(cape, vix, tnx, spx_mp, breadth)

    # 상위 섹터의 대표 종목 추천
    picks = []
    for sec in sectors[:3]:
        cand = []
        for tk in _SECTOR_STOCKS.get(sec["etf"], []):
            c = closes(tk)
            if len(c) < 60:
                continue
            mp = ms.momentum_profile(c)
            rs = ms.relative_strength(c, spx_c)
            sc = ms.trend_score(mp, rs)
            grade, tone = ms.score_label(sc)
            cand.append({
                "ticker": tk, "score": sc, "grade": grade, "tone": tone,
                "ret_3m": mp["ret_3m"], "rel_strength": rs, "rsi": mp["rsi"],
            })
        cand.sort(key=lambda x: x["score"], reverse=True)
        picks.append({
            "etf": sec["etf"], "name": sec["name"], "score": sec["score"],
            "grade": sec["grade"], "tone": sec["tone"], "stocks": cand[:3],
        })

    return {
        "ok": True,
        "as_of": date.today().isoformat(),
        "regime": regime,
        "spx": {
            "ret_1m": spx_mp["ret_1m"], "ret_3m": spx_mp["ret_3m"],
            "ret_6m": spx_mp["ret_6m"], "above_ma200": spx_mp["above_ma200"],
            "rsi": spx_mp["rsi"],
        },
        "breadth": breadth,
        "sectors": sectors,
        "picks": picks,
    }


@app.get("/api/market/outlook")
async def market_outlook(refresh: bool = False) -> dict:
    """현재 시장 국면 + 섹터 순위 + 유망 분야별 대표 종목."""
    import time

    now = time.time()
    if not refresh and _outlook_cache["data"] and now - _outlook_cache["ts"] < _OUTLOOK_TTL:
        return _outlook_cache["data"]
    data = _compute_outlook()
    if data.get("ok"):
        _outlook_cache["data"] = data
        _outlook_cache["ts"] = now
    return data


# ── 종목 스캐너 (유니버스 모멘텀 랭킹) ───────────────────────────────────────

_scan_cache: dict = {"data": None, "ts": 0.0}
_scan_running = False
_SCAN_TTL = 12 * 3600
_KR_NAMES: dict = {}


def _kr_name(code: str) -> str:
    if code in _KR_NAMES:
        return _KR_NAMES[code]
    try:
        from app.core.datasources.kr import KRDataSource

        info = KRDataSource().get_financials(code).get("info", {}) or {}
        nm = info.get("shortName") or info.get("longName") or code
    except Exception:
        nm = code
    _KR_NAMES[code] = nm
    return nm


def _compute_scan(top_n: int = 18) -> dict:
    """개별 종목(S&P500+KOSPI 대형주)과 S&P500 섹터 지수 ETF(SPDR 11종)를
    같은 모멘텀·상대강도 알고리즘으로 각각 랭킹해 따로 반환한다."""
    import yfinance as yf

    from app.core import market_scan as ms
    from app.core.universe import chunks, exclude_held, universe

    with _session() as session:
        held = {(w.ticker, w.market) for w in session.query(Watchlist).all()}

    cands = exclude_held(universe(), held)
    sector_cands = [t for t in _SECTOR_ETFS if (t, "US") not in held]
    yf_syms = ["SPY"] + [t if m == "US" else f"{t}.KS" for (t, m) in cands] + sector_cands

    price: dict[str, list[float]] = {}

    def _load(batch: list[str]):
        try:
            df = yf.download(batch, period="1y", progress=False, group_by="ticker",
                             threads=True, auto_adjust=True)
            multi = hasattr(df.columns, "levels")
            for s in batch:
                try:
                    ser = (df[s]["Close"] if multi else df["Close"]).dropna()
                    if len(ser) >= 60:
                        price[s] = [float(x) for x in ser.tolist()]
                except Exception:
                    continue
        except Exception as e:
            logger.warning("scan batch failed (%d syms): %s", len(batch), e)

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(_load, chunks(yf_syms, 90)))

    spy = price.get("SPY")
    if not spy or len(spy) < 60:
        return {"ok": False, "reason": "지수 시세를 불러오지 못했습니다."}

    scored = []
    for (t, m) in cands:
        c = price.get(t if m == "US" else f"{t}.KS")
        if not c:
            continue
        mp = ms.momentum_profile(c)
        rsi = mp.get("rsi") or 50
        if rsi >= 90:                    # 과열 블로우오프 — 추격 위험
            continue
        rs = ms.relative_strength(c, spy)
        score = ms.trend_score(mp, rs)
        grade, tone = ms.score_label(score)
        scored.append({
            "ticker": t, "market": m, "name": t,
            "score": score, "grade": grade, "tone": tone,
            "price": mp["price"], "rsi": rsi,
            "ret_1m": mp["ret_1m"], "ret_3m": mp["ret_3m"], "ret_6m": mp["ret_6m"],
            "rel_strength": rs, "above_ma200": mp["above_ma200"],
        })

    # 점수 동률이 많아 상대강도·3개월 수익률을 보조 정렬 키로
    scored.sort(key=lambda x: (x["score"], x["rel_strength"], x["ret_3m"] or 0), reverse=True)
    top = scored[:top_n]
    for x in top:                       # 상위 결과만 한글명 조회
        if x["market"] == "KR":
            x["name"] = _kr_name(x["ticker"])

    # S&P500 섹터 지수 ETF (SPDR 11종) — 같은 알고리즘, 개별 종목과 분리해서 랭킹
    sector_scored = []
    for t in sector_cands:
        c = price.get(t)
        if not c:
            continue
        mp = ms.momentum_profile(c)
        rs = ms.relative_strength(c, spy)
        score = ms.trend_score(mp, rs)
        grade, tone = ms.score_label(score)
        sector_scored.append({
            "ticker": t, "market": "US", "name": f"{_SECTOR_ETFS[t]} ({t})",
            "score": score, "grade": grade, "tone": tone,
            "price": mp["price"], "rsi": mp.get("rsi") or 50,
            "ret_1m": mp["ret_1m"], "ret_3m": mp["ret_3m"], "ret_6m": mp["ret_6m"],
            "rel_strength": rs, "above_ma200": mp["above_ma200"],
        })
    sector_scored.sort(key=lambda x: (x["score"], x["rel_strength"]), reverse=True)

    return {
        "ok": True,
        "as_of": date.today().isoformat(),
        "scanned": len(scored),
        "universe": len(cands),
        "top": top,
        "sector_etfs": sector_scored,
    }


def _run_scan_bg() -> None:
    global _scan_running
    import threading

    if _scan_running:
        return
    _scan_running = True

    def _work():
        global _scan_running
        import time
        try:
            data = _compute_scan()
            if data.get("ok"):
                _scan_cache["data"] = data
                _scan_cache["ts"] = time.time()
        except Exception as e:
            logger.warning("scan bg failed: %s", e)
        finally:
            _scan_running = False

    threading.Thread(target=_work, daemon=True).start()


@app.get("/api/scanner")
async def market_scanner(refresh: bool = False) -> dict:
    """S&P 500 + KOSPI 대형주를 모멘텀·상대강도로 스캔 → 관심 밖 유망 종목.

    무거운 작업이라 백그라운드로 돌리고, 결과는 캐시(12h)에서 즉시 반환.
    """
    import time

    now = time.time()
    cached = _scan_cache["data"]
    fresh = cached and now - _scan_cache["ts"] < _SCAN_TTL
    if (refresh or not fresh) and not _scan_running:
        _run_scan_bg()
    if cached:
        out = dict(cached)
        out["stale"] = not fresh
        out["updating"] = _scan_running
        return out
    return {"ok": False, "building": True, "updating": _scan_running,
            "reason": "스캔을 처음 실행 중입니다. 30초쯤 뒤 새로고침해 주세요."}


# ── 모의투자 (실제 자금 없음 — 알고리즘 워크플로우 학습용) ──────────────────────
#
# 실제 브로커 계좌·실제 주문과는 완전히 분리된 가상 시뮬레이션이다.
# 관심종목의 최신 리포트가 "매수/추가매수" 결론일 때 trade_plan(진입가·목표가·손절가)을
# 그대로 따라 가상 체결하고, should_exit() 규칙으로 청산해 승률·손익을 기록한다.
# 이 기록은 신호 적중률·확신도 모델을 검증·개선하는 데 쓰인다. 실제 주문은 절대 제출하지 않는다.

_PAPER_ENTRY_VERDICTS = ("매수", "추가매수")
_PAPER_MAX_HOLD_DAYS = 90
_PAPER_DISCOVER_MAX = 5  # 동시 보유 가능한 'AI 발굴' 출처 가상 포지션 수 상한 (관심종목과 별개)


def _get_or_create_paper_account(session) -> PaperAccount:
    acct = session.query(PaperAccount).first()
    if acct is None:
        acct = PaperAccount()
        session.add(acct)
        session.commit()
        session.refresh(acct)
    return acct


def _paper_confidence_track_record() -> dict:
    """모의투자 청산 이력을 확신도 등급별로 집계 → {"상":{...},"중":{...},"하":{...}}.

    analyze_stock_algo(track_record=...) 에 전달되어 리포트의 확신도 근거에
    "실전 검증" 문구로 투명하게 반영된다 (score/grade 자체는 바꾸지 않음 —
    표본이 적을 때 자기 점수를 스스로 재조정하면 오히려 불안정해지기 때문).
    """
    from app.core.paper_trading import breakdown_by
    try:
        with _session() as session:
            rows = session.query(PaperTrade).filter_by(status="closed").all()
            data = [{
                "pnl_pct": r.pnl_pct, "pnl_krw": r.pnl_krw,
                "entry_confidence_grade": r.entry_confidence_grade,
            } for r in rows]
        return {d["key"]: d for d in breakdown_by(data, "entry_confidence_grade")}
    except Exception as e:
        logger.debug("paper track record lookup failed: %s", e)
        return {}


def _run_paper_trading() -> dict:
    """모의투자 시뮬레이션 1회 실행 — (1) 보유 중인 가상 포지션 청산 판정 → (2) 신규 진입.

    실제 자금·실제 주문은 전혀 사용하지 않는다. 전량 DB 상의 가상 계좌/거래 기록일 뿐이다.
    """
    from datetime import datetime, timezone

    from app.core.paper_trading import compute_pnl, position_size, should_exit

    today = date.today().isoformat()
    usd_krw = _macro_cache.get("data", {}).get("usd_krw", {}).get("price") or 1380.0
    opened: list[dict] = []
    closed: list[dict] = []

    with _session() as session:
        acct = _get_or_create_paper_account(session)

        # ── 1) 청산 판정 ──
        open_trades = session.query(PaperTrade).filter_by(status="open").all()
        if open_trades:
            items = [(t.ticker, t.market) for t in open_trades]
            px = _batch_prices(items)
            for t in open_trades:
                sym = t.ticker if t.market == "US" else f"{t.ticker}.KS"
                lp = px.get(sym)
                if lp is None:
                    continue
                price_raw = lp["last"]

                latest = (
                    session.query(AnalysisReport)
                    .filter_by(ticker=t.ticker, market=t.market)
                    .order_by(AnalysisReport.id.desc())
                    .first()
                )
                verdict = latest.verdict if latest else None
                days_held = (date.today() - date.fromisoformat(t.entry_date)).days

                hit = should_exit(
                    entry_price=t.entry_price, target1=t.target1, target2=t.target2,
                    stop=t.stop, current_price=price_raw, verdict=verdict,
                    days_held=days_held, max_hold_days=_PAPER_MAX_HOLD_DAYS,
                )
                if not hit:
                    continue

                price_krw = round(price_raw * usd_krw) if t.market == "US" else round(price_raw)
                pnl = compute_pnl(t.entry_price_krw, price_krw, t.quantity)
                t.exit_date = today
                t.exit_price = price_raw
                t.exit_price_krw = price_krw
                t.exit_reason = hit["reason"]
                t.pnl_krw = pnl["pnl_krw"]
                t.pnl_pct = pnl["pnl_pct"]
                t.status = "closed"
                t.updated_at = datetime.now(timezone.utc)
                # 매도 대금(원금 + 손익) 회수
                acct.cash_krw += t.entry_price_krw * t.quantity + pnl["pnl_krw"]
                closed.append({
                    "ticker": t.ticker, "market": t.market, "reason": hit["reason"],
                    "pnl_pct": pnl["pnl_pct"], "pnl_krw": pnl["pnl_krw"],
                })
            session.commit()

        # ── 2) 신규 진입 ──
        # (a) 관심종목 중 매수/추가매수 결론 + 미보유 포지션
        # (b) AI가 발굴한 유망 종목(source='discovered')도 동일하게 모의 진입 —
        #     스캐너·발굴 알고리즘이 실전에서 얼마나 맞는지 그대로 검증/학습하기 위함
        open_trades_now = session.query(PaperTrade).filter_by(status="open").all()
        open_tickers = {(t.ticker, t.market) for t in open_trades_now}
        watch_keys = {(w.ticker, w.market) for w in session.query(Watchlist).all()}
        n_open_discovered = sum(1 for t in open_trades_now if t.entry_source == "discovered")

        candidates: list[tuple[str, str, str]] = [(w[0], w[1], "watchlist") for w in watch_keys]
        disc_slots = max(0, _PAPER_DISCOVER_MAX - n_open_discovered)
        if disc_slots:
            seen_disc: set[tuple[str, str]] = set()
            disc_rows = (
                session.query(AnalysisReport)
                .filter(AnalysisReport.source == "discovered")
                .order_by(AnalysisReport.id.desc())
                .all()
            )
            for r in disc_rows:
                key = (r.ticker, r.market)
                if key in seen_disc or key in watch_keys:
                    continue
                seen_disc.add(key)
                candidates.append((r.ticker, r.market, "discovered"))
                if len(seen_disc) >= disc_slots:
                    break

        for ticker, market, src in candidates:
            if (ticker, market) in open_tickers:
                continue
            latest = (
                session.query(AnalysisReport)
                .filter_by(ticker=ticker, market=market)
                .order_by(AnalysisReport.id.desc())
                .first()
            )
            if latest is None or latest.verdict not in _PAPER_ENTRY_VERDICTS:
                continue

            m = _row_metrics(latest)
            tp = m.get("trade_plan") or {}
            price_raw = tp.get("price")
            if not price_raw:
                continue
            kelly_pct = (m.get("half_kelly") or 0) * 100  # half_kelly 는 0~1 소수 → % 로 환산
            price_krw = round(price_raw * usd_krw) if market == "US" else round(price_raw)

            sized = position_size(acct.cash_krw, kelly_pct, price_krw)
            if sized["qty"] <= 0:
                continue

            session.add(PaperTrade(
                ticker=ticker, market=market, quantity=sized["qty"], entry_source=src,
                entry_date=today, entry_price=price_raw, entry_price_krw=price_krw,
                entry_report_id=latest.id, entry_verdict=latest.verdict,
                entry_confidence_score=m.get("confidence_score"),
                entry_confidence_grade=m.get("confidence_grade"),
                entry_signal_flags=json.dumps(m.get("signal_flags") or {}, ensure_ascii=False),
                target1=tp.get("target1"), target2=tp.get("target2"), stop=tp.get("stop"),
                status="open",
            ))
            acct.cash_krw -= sized["budget_krw"]
            open_tickers.add((ticker, market))
            opened.append({
                "ticker": ticker, "market": market, "qty": sized["qty"],
                "budget_krw": sized["budget_krw"], "verdict": latest.verdict, "source": src,
            })

        acct.updated_at = datetime.now(timezone.utc)
        session.commit()

    logger.info("paper trading run: opened=%d closed=%d", len(opened), len(closed))
    return {"ran_at": today, "opened": opened, "closed": closed}


@app.get("/api/paper/status")
async def paper_status() -> dict:
    """모의투자 계좌 현황: 현금·평가금액·수익률 + 보유 포지션(평가손익 포함) + 최근 거래 이력."""
    from app.core.paper_trading import EXIT_REASON_LABEL, breakdown_by, signal_breakdown, summarize_trades

    usd_krw = _macro_cache.get("data", {}).get("usd_krw", {}).get("price") or 1380.0

    with _session() as session:
        acct = _get_or_create_paper_account(session)
        open_trades = session.query(PaperTrade).filter_by(status="open").order_by(PaperTrade.id.desc()).all()
        all_closed = session.query(PaperTrade).filter_by(status="closed").order_by(PaperTrade.id.desc()).all()
        closed_trades = all_closed[:30]

        positions = []
        positions_value = 0
        if open_trades:
            px = _batch_prices([(t.ticker, t.market) for t in open_trades])
            for t in open_trades:
                sym = t.ticker if t.market == "US" else f"{t.ticker}.KS"
                lp = px.get(sym)
                cur_raw = lp["last"] if lp else t.entry_price
                cur_krw = round(cur_raw * usd_krw) if t.market == "US" else round(cur_raw)
                value_krw = round(cur_krw * t.quantity)
                cost_krw = round(t.entry_price_krw * t.quantity)
                positions_value += value_krw
                positions.append({
                    "ticker": t.ticker, "market": t.market, "quantity": t.quantity,
                    "currency": "USD" if t.market == "US" else "KRW",
                    "entry_date": t.entry_date, "entry_price": t.entry_price, "entry_price_krw": t.entry_price_krw,
                    "current_price": cur_raw, "current_price_krw": cur_krw,
                    "value_krw": value_krw, "cost_krw": cost_krw,
                    "unrealized_pnl_krw": value_krw - cost_krw,
                    "unrealized_pnl_pct": round((value_krw / cost_krw - 1) * 100, 2) if cost_krw else None,
                    "entry_verdict": t.entry_verdict, "entry_confidence_grade": t.entry_confidence_grade,
                    "entry_source": t.entry_source or "watchlist",
                    # target1/target2/stop 은 entry_price 와 같은 현지통화 단위 (entry_price_krw 아님)
                    "target1": t.target1, "target2": t.target2, "stop": t.stop,
                })

        trades_out = [{
            "id": t.id, "ticker": t.ticker, "market": t.market, "quantity": t.quantity,
            "currency": "USD" if t.market == "US" else "KRW",
            "entry_date": t.entry_date, "entry_price": t.entry_price, "entry_price_krw": t.entry_price_krw,
            "exit_date": t.exit_date, "exit_price": t.exit_price, "exit_price_krw": t.exit_price_krw,
            "exit_reason": t.exit_reason, "exit_reason_label": EXIT_REASON_LABEL.get(t.exit_reason, t.exit_reason),
            "pnl_krw": t.pnl_krw, "pnl_pct": t.pnl_pct,
            "entry_verdict": t.entry_verdict, "entry_source": t.entry_source or "watchlist",
        } for t in closed_trades]

        # 전체 청산 이력(표시용 30건 제한과 무관) 기준으로 학습/검증 지표 산출
        all_closed_d = [{
            "pnl_pct": t.pnl_pct, "pnl_krw": t.pnl_krw,
            "entry_verdict": t.entry_verdict,
            "entry_confidence_grade": t.entry_confidence_grade,
            "entry_source": t.entry_source or "watchlist",
            "entry_signal_flags": t.entry_signal_flags,
        } for t in all_closed]
        stats = summarize_trades(all_closed_d)
        learning = {
            "by_verdict": breakdown_by(all_closed_d, "entry_verdict"),
            "by_confidence": breakdown_by(all_closed_d, "entry_confidence_grade"),
            "by_source": breakdown_by(all_closed_d, "entry_source"),
            "by_signal": signal_breakdown(all_closed_d),
            "min_sample_note": "표본이 5건 미만인 구간은 참고용으로만 보세요.",
        }
        equity = round(acct.cash_krw + positions_value)
        total_return_pct = (
            round((equity / acct.initial_cash_krw - 1) * 100, 2) if acct.initial_cash_krw else None
        )

        return {
            "cash_krw": round(acct.cash_krw),
            "initial_cash_krw": acct.initial_cash_krw,
            "positions_value_krw": positions_value,
            "equity_krw": equity,
            "total_return_pct": total_return_pct,
            "positions": positions,
            "recent_trades": trades_out,
            "stats": stats,
            "learning": learning,
            "disclaimer": "실제 자금·실제 계좌와 무관한 가상 시뮬레이션입니다.",
        }


@app.post("/api/paper/run")
async def paper_run(background_tasks: BackgroundTasks) -> dict:
    """모의투자 시뮬레이션 수동 실행 (백그라운드) — 청산 판정 → 신규 진입."""
    background_tasks.add_task(_run_paper_trading)
    return {"status": "queued"}


@app.post("/api/paper/reset")
async def paper_reset(initial_cash_krw: float = 10_000_000.0) -> dict:
    """모의투자 계좌·거래 이력 초기화 (가상 시드머니 리셋). 실제 자금과 무관."""
    with _session() as session:
        session.query(PaperTrade).delete()
        acct = session.query(PaperAccount).first()
        if acct:
            acct.cash_krw = initial_cash_krw
            acct.initial_cash_krw = initial_cash_krw
        else:
            session.add(PaperAccount(cash_krw=initial_cash_krw, initial_cash_krw=initial_cash_krw))
        session.commit()
    return {"status": "reset", "initial_cash_krw": initial_cash_krw}


# ── 월가 거장 5인 분석 (버핏·멍거·그레이엄·린치·드러켄밀러) ──────────────────────
#
# virattt/ai-hedge-fund(오픈소스) 저장소의 "여러 투자자 페르소나가 같은 데이터를
# 보고 각자 판단 → 전략별 가중치로 합쳐 목표 비중 계산" 구조에서 착안했다.
# 기존 종목(보유 중 — 팔지 말지)이든 신규 종목(미보유 — 살지 말지)이든 같은
# 엔드포인트를 쓴다 — held 여부는 관심목록에서 자동으로 읽어 판단에만 참고시키고
# 매수/중립/매도 자체의 의미는 바꾸지 않는다. 규칙 기반(LLM 호출 없음)이라
# 비용이 전혀 없고 즉시 끝난다 — 우리 시스템 기조(비용이 안 드는 것)에 맞춰
# 애초에 LLM(Sonnet → Haiku)으로 짰던 걸 전부 코드 규칙으로 바꿨다.

_LEGEND_STRATEGIES = ("딥 밸류", "펀더멘털 롱숏", "인플렉션")


def _bg_legends(ticker: str, market: str, strategy: str) -> None:
    from datetime import datetime, timezone

    from app.core.legends_pipeline import analyze_legends

    with _session() as session:
        wl = session.query(Watchlist).filter_by(ticker=ticker, market=market).first()
        held = bool(wl and (wl.quantity or 0) > 0)
        avg_price = float(wl.avg_price) if (wl and wl.avg_price) else None

    try:
        result = analyze_legends(
            ticker, market, strategy=strategy, held=held, avg_price=avg_price,
        )
    except Exception as e:
        logger.error("legends analysis failed for %s/%s: %s", ticker, market, e)
        return

    with _session() as session:
        row = session.query(LegendAnalysis).filter_by(ticker=ticker, market=market).first()
        if row is None:
            row = LegendAnalysis(ticker=ticker, market=market)
            session.add(row)
        row.strategy = result["strategy"]
        row.votes_json = json.dumps(result["votes"], ensure_ascii=False)
        row.blend_json = json.dumps(result["blend"], ensure_ascii=False)
        row.data_json = json.dumps(result["data"], ensure_ascii=False, default=str)
        row.held = 1 if held else 0
        row.created_at = datetime.now(timezone.utc)
        session.commit()
    logger.info("legends analysis saved: %s/%s (%s)", ticker, market, strategy)


@app.post("/api/legends/{ticker}")
async def trigger_legends(
    ticker: str, background_tasks: BackgroundTasks,
    market: str = "US", strategy: str = "펀더멘털 롱숏",
) -> dict:
    """5인 분석 실행 (백그라운드) — 규칙 기반, 비용 없음, 보통 1~2초 내 완료."""
    if strategy not in _LEGEND_STRATEGIES:
        strategy = "펀더멘털 롱숏"
    background_tasks.add_task(_bg_legends, ticker.upper(), market.upper(), strategy)
    return {"status": "queued", "ticker": ticker.upper(), "market": market.upper(), "strategy": strategy}


@app.get("/api/legends/{ticker}")
async def get_legends(ticker: str, market: str = "US") -> dict:
    """가장 최근에 저장된 5인 분석 결과 (종목당 1건만 보관)."""
    with _session() as session:
        row = (
            session.query(LegendAnalysis)
            .filter_by(ticker=ticker.upper(), market=market.upper())
            .first()
        )
        if not row:
            return {"found": False}
        return {
            "found": True,
            "ticker": row.ticker, "market": row.market, "strategy": row.strategy,
            "votes": json.loads(row.votes_json), "blend": json.loads(row.blend_json),
            "held": bool(row.held), "created_at": row.created_at.isoformat(),
        }


# ── API 키 설정 ────────────────────────────────────────────────────────────────

def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:7] + "…" + key[-4:]


class ApiKeySet(BaseModel):
    provider: str   # 'anthropic' | 'openai'
    api_key: str


@app.get("/api/settings/api-keys")
async def get_api_keys(user_id: str = "default") -> list[dict]:
    """저장된 API 키 목록 (마스킹된 값)."""
    with _session() as session:
        rows = session.query(UserApiKey).filter_by(user_id=user_id).all()
        stored = {r.provider: r for r in rows}

    result = []
    for provider in ("anthropic", "openai"):
        row = stored.get(provider)
        if row:
            result.append({
                "provider": provider,
                "masked": _mask_key(row.api_key),
                "configured": True,
                "is_active": bool(row.is_active),
                "updated_at": str(row.updated_at)[:16],
                "source": "db",
            })
        else:
            env_key = settings.anthropic_api_key if provider == "anthropic" else ""
            result.append({
                "provider": provider,
                "masked": _mask_key(env_key) if env_key else "",
                "configured": bool(env_key),
                "is_active": bool(env_key),   # .env 키는 항상 활성 상태로 표시
                "updated_at": None,
                "source": "env" if env_key else "none",
            })
    return result


@app.post("/api/settings/api-keys")
async def set_api_key(body: ApiKeySet, user_id: str = "default") -> dict:
    """API 키 저장 (upsert). 저장 시 자동으로 활성화."""
    if body.provider not in ("anthropic", "openai"):
        raise HTTPException(status_code=400, detail="provider must be 'anthropic' or 'openai'")
    if not body.api_key.strip():
        raise HTTPException(status_code=400, detail="api_key is required")

    from datetime import datetime, timezone
    with _session() as session:
        row = session.query(UserApiKey).filter_by(user_id=user_id, provider=body.provider).first()
        if row:
            row.api_key = body.api_key.strip()
            row.is_active = 1
            row.updated_at = datetime.now(timezone.utc)
        else:
            session.add(UserApiKey(
                user_id=user_id, provider=body.provider,
                api_key=body.api_key.strip(), is_active=1,
            ))
        session.commit()
    return {"provider": body.provider, "masked": _mask_key(body.api_key.strip()),
            "configured": True, "is_active": True}


@app.post("/api/settings/api-keys/{provider}/activate")
async def activate_api_key(provider: str, user_id: str = "default") -> dict:
    """저장된 API 키 활성화."""
    with _session() as session:
        row = session.query(UserApiKey).filter_by(user_id=user_id, provider=provider).first()
        if not row:
            raise HTTPException(status_code=404, detail="키가 저장되지 않았습니다. 먼저 키를 저장하세요.")
        row.is_active = 1
        session.commit()
    return {"provider": provider, "is_active": True}


@app.post("/api/settings/api-keys/{provider}/deactivate")
async def deactivate_api_key(provider: str, user_id: str = "default") -> dict:
    """저장된 API 키 비활성화."""
    with _session() as session:
        row = session.query(UserApiKey).filter_by(user_id=user_id, provider=provider).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        row.is_active = 0
        session.commit()
    return {"provider": provider, "is_active": False}


@app.delete("/api/settings/api-keys/{provider}")
async def delete_api_key(provider: str, user_id: str = "default") -> dict:
    """저장된 API 키 삭제."""
    with _session() as session:
        row = session.query(UserApiKey).filter_by(user_id=user_id, provider=provider).first()
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        session.delete(row)
        session.commit()
    return {"deleted": provider}
