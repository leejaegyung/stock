# AGENTS.md — 주식 분석 서비스

## What This Is
멀티에이전트 주식 분석 서비스 (Phase 1 MVP).
매일 아침 보유·관심 종목을 자동 분석해 "아침 브리핑 리포트"를 생성한다.
한국/미국 혼합 포트폴리오 지원. 9개 LLM 에이전트가 역할 분담.

## Quick Start
```bash
cp .env.example .env  # ANTHROPIC_API_KEY 입력
pip install -r requirements.txt

python -m app.entrypoints.cli add NVDA --market US --name "NVIDIA"
python -m app.entrypoints.cli add 005930 --market KR --name "삼성전자"
python -m app.entrypoints.cli list
python -m app.entrypoints.cli analyze NVDA --market US
python -m app.entrypoints.cli brief

uvicorn app.entrypoints.web:app --reload   # http://localhost:8000
docker compose up --build                  # 전체 스택
```

## Architecture in 30 Seconds
```
Layer 6: entrypoints/  (cli.py | web.py | scheduler.py)
           ↑ 최상위, 모든 레이어 import 가능
Layer 5: core/pipeline.py
           ↑ 에이전트·datasource 조율, 4-레이어 파이프라인
Layer 4: core/agents/  (9개 에이전트 클래스)
           ↑ haiku(수집) → sonnet(토론) → opus(결론)
Layer 3: core/datasources/  (us.py: yfinance | kr.py: pykrx/stub)
           ↑ market 필드로 KR/US 분기
Layer 2: db/  (SQLAlchemy + SQLite WAL)
Layer 1: core/formulas.py  (순수 함수, 외부 import 없음)
Layer 0: config.py  (모든 레이어 공유)
```

## Key Files
```
app/config.py                    — Settings (pydantic-settings, .env)
app/core/formulas.py             — EV·켈리·CAPE·현금흐름 순수 함수 (Layer 1)
app/core/confidence.py           — 분석 확신도 모델 순수 함수 (Layer 1): 커버리지·신호 일치도·
                                   신호 우위(+거래량)·점수 확신·뉴스 근거·외부 검증(월가 컨센서스)
                                   6요소 → 0~100 + 상/중/하 + 근거 + 힌트. _verdict 점수구간 확신도 대체
                                   track_record(모의투자 등급별 실전 승률, 5건 미만은 무시)를 넘기면
                                   "실전 검증" 근거 문장을 reasons에 투명하게 추가 — score/grade는 불변
                                   (표본이 적을 때 자기 점수를 스스로 재조정하면 불안정해지므로 의도적으로 분리)
app/core/translate.py            — 외신 뉴스 한국어 자동 번역 (유틸): 언어감지 + 기계번역(gtx/MyMemory)
                                   체인. LLM 미사용. 원문·원문링크 보존, 결과는 NewsItem 에 캐시
app/core/market_scan.py          — 시장 국면·섹터 모멘텀 순수 함수 (Layer 1)
app/core/trade_plan.py           — 매매 타이밍·가격대 순수 함수 (Layer 1): 이동평균·볼린저·ATR·
                                   스윙 고저 → 매수 구간/분할 추가매수/목표가/손절가/손익비. 리포트에 삽입.
                                   held=False(관심종목인데 수량 미기입=미보유)면 verdict 무관하게
                                   "신규 진입" 관점 문구로 전환 (analyze_stock_algo(..., held=) 로 전달)
app/core/signal_perf.py          — 시그널 성과 집계 순수 함수 (Layer 1): 과거 결론 vs 이후 수익률 →
                                   결론별·확신도별 적중률·평균 수익률. /api/signals/performance
app/core/chart_patterns.py       — 차트 패턴 인식 순수 함수 (Layer 1): 국소극값 배열로 헤드앤숄더·
                                   확산형·삼각형·사각형·더블탑/바텀 판정 + N일 신고가/신저가 돌파.
                                   Lo·Mamaysky·Wang(2000)/Brock·Lakonishok·LeBaron(1992) 근사 구현.
                                   analyze_stock_algo 에서 기술점수 가감 + bull/bear 신호로 반영
app/core/universe.py             — 스캐너 종목 유니버스 (Layer 1, 순수 데이터): S&P 500 + KOSPI
                                   대형주 목록. /api/scanner 가 모멘텀·상대강도로 랭킹 (KST 06:40 갱신).
                                   같은 알고리즘을 S&P500 섹터 지수 ETF(SPDR 11종, _SECTOR_ETFS)에도
                                   적용해 "개별 종목" / "섹터 ETF" 두 목록으로 분리 반환(sector_etfs 필드).
                                   스케줄러가 상위 유망 개별 종목(관심목록 밖)을 자동 정식 분석 →
                                   AnalysisReport.source='discovered' (UI에서 관심종목과 태두리 구분)
app/core/quant.py                — 포트폴리오 계량 분석 순수 함수 (Layer 1): 변동성·샤프·소르티노·
                                   MDD·VaR·베타·상관·분산비율·비중 최적화(동일/역변동성/리스크패리티/
                                   최소분산)·리밸런싱 백테스트. gs-quant timeseries 스타일, 외부 API 없음
app/core/paper_trading.py        — 모의투자(가상 매매) 순수 함수 (Layer 1): 켈리 비중 기반 포지션 크기·
                                   청산 트리거(손절>2차목표>1차목표>결론반전>보유기간초과)·손익·승률 집계·
                                   breakdown_by(결론/확신도/출처별 승률)·signal_breakdown(진입 시 켜져
                                   있던 개별 신호별 승률 — RSI 과매도/골든크로스/저PER 등, entry_signal_flags
                                   JSON 기반. 한 거래에 여러 신호가 동시에 켜질 수 있어 breakdown_by의
                                   범주형 키로는 못 봄 — "학습 인사이트" 근거, 가중치 자동조정은 안 함).
                                   실제 자금 없음 — 관심종목 + AI 발굴 종목(source='discovered', 최대
                                   _PAPER_DISCOVER_MAX=5 동시보유)의 매수/추가매수 결론 + trade_plan 을
                                   그대로 따라간 가상 체결을 PaperAccount/PaperTrade(entry_source 태그)에
                                   기록해 신호 적중률을 주기적으로 검증 — 승률은 confidence.py의 track_record
                                   로도 흘러들어가 향후 리포트에 "실전 검증" 근거로 투명하게 표시된다.
                                   /api/paper/status·run·reset, 스케줄러가 장중(미국·한국 중 한쪽이라도
                                   개장) 15분마다 자동 실행 — 사용자가 직접 실행하지 않아도 실시간
                                   가격으로 청산·신규 진입을 계속 추종한다. 두 시장 모두 마감이면 스킵.
app/core/algo_pipeline.py        — LLM-free 알고리즘 분석 엔진 (실제 서비스가 쓰는 분석 경로 —
                                   브리핑·재분석·자동발굴·뉴스 트리거 전부 이 경로, pipeline.py의
                                   9-에이전트 LLM 경로는 CLI에서만 사용). 기술(0~30)·펀더멘털(0~40)·
                                   거시(0~20)·뉴스(0~10) 4분야 점수 → 종합점수로 매수/추가매수/보유/매도
                                   판정. 업종 평균 PER·ROE 상대 비교 우선순위: ①ds.get_peers() 실제
                                   동종업계 비교기업(최대 5개) 중앙값(_peer_sector_avg, US/KR 공통)
                                   → ②(US만) SPDR 섹터 ETF trailingPE(_sector_avg_pe, 24h 캐시)
                                   → ③ 절대 컷오프. 둘 다 없으면 밸류에이션 비교 생략(예전엔 종목
                                   자신의 PER×1.1/ROE×0.9와 비교하는 항상-참인 버그가 있었음, 수정됨).
                                   각 분야 판정 근거(RSI·MACD·P/E·ROE 등 해석 문구)를 리포트의
                                   기술적 지표/펀더멘털 섹션에 그대로 노출(t_notes/f_notes).
                                   기술점수에 거래량(vol_ratio)·볼린저밴드 위치를 보너스/페널티로 반영
                                   (추세에 거래량이 동반되는지, RSI와 다른 각도의 과매수·과매도).
                                   _dedupe_news()로 같은 와이어기사가 여러 매체에 실려 감성점수가
                                   중복 집계되는 걸 헤드라인·URL 기준으로 먼저 제거. 결과에 signal_flags
                                   (불리언 딕셔너리)를 담아 PaperTrade.entry_signal_flags로 흘려보내
                                   신호별 실전 적중률 추적의 기초 데이터가 되게 함
app/db/models.py                 — Watchlist, AnalysisReport, NewsItem, PaperAccount, PaperTrade(모의투자),
                                   AppSetting(key-value 전역 설정 — 가계부 기준일 등),
                                   LegendAnalysis(월가 거장 5인 분석, 종목당 최신 1건만 보관)
app/db/client.py                 — SQLite + WAL 모드
app/core/datasources/us.py       — yfinance 데이터소스 (US). get_peers(): 섹터별 하드코딩 대형주
                                   최대 5개(_SECTOR_PEERS, 5개 섹터만 커버 — 매핑 안 되면 algo_pipeline의
                                   섹터 ETF 폴백으로 넘어감)
app/core/datasources/kr.py       — pykrx(시세·시가총액) + 네이버 증권 모바일 통합 API(PER·PBR·EPS·
                                   배당수익률, ROE는 EPS/BPS 근사) + DART(재무제표, 키 설정 시).
                                   get_peers(): 네이버 자체 업종 분류(industryCompareInfo)로 동일 업종
                                   종목을 그때그때 조회 — 하드코딩 목록이 아니라 전 종목 커버.
                                   ⚠ 예전엔 finance.naver.com PC 페이지를 정규식으로 스크래핑했는데
                                   그 페이지가 Next.js SPA로 바뀌면서 서버 HTML에 실제 수치가 전혀
                                   없어(클라이언트 JS가 채움) PER·ROE·배당이 항상 빈 값이었다 — 국내
                                   종목 펀더멘털 스코어링이 사실상 계속 기본값으로만 채점되던 원인이었음
app/core/agents/base.py          — BaseAgent 추상 클래스
app/core/agents/fundamental.py   — FundamentalAnalyst (haiku)
app/core/agents/news_sentiment.py — NewsSentimentAnalyst (haiku)
app/core/agents/macro.py         — MacroAnalyst (haiku)
app/core/agents/industry.py      — IndustryAnalyst (haiku)
app/core/agents/bull.py          — BullResearcher (sonnet)
app/core/agents/bear.py          — BearResearcher (sonnet)
app/core/agents/research_manager.py — ResearchManager (sonnet)
app/core/agents/quant_risk.py    — QuantRisk (sonnet, formulas.py 호출)
app/core/agents/chief_advisor.py — ChiefAdvisor (opus)
app/core/agents/legends.py       — LegendAnalyst (규칙 기반, LLM 호출 없음 → 비용 0) — 월가 거장
                                   5인(버핏·멍거·그레이엄·린치·드러켄밀러) 페르소나. 실존 인물이 아니라
                                   공개된 투자 철학을 조건문으로 옮긴 점수표 (virattt/ai-hedge-fund
                                   오픈소스의 "여러 관점으로 같은 데이터를 본다" 구조에서 착안). 같은
                                   재무·기술·거시 데이터를 보고 각자 매수/중립/매도 + 확신도 + 근거를 낸다.
                                   원래 Sonnet→Haiku LLM 호출이었으나 "시스템 기조=비용 0" 원칙에 따라
                                   완전히 규칙 기반으로 교체
app/core/legends_blend.py        — 5인 표를 전략별 가중치로 합치는 순수 함수 (Layer 1): 딥 밸류(그레이엄
                                   가중)·펀더멘털 롱숏(버핏·멍거 가중)·인플렉션(린치·드러켄밀러 가중).
                                   목표 비중 상한 25%, 의견이 갈리면(dispersion) 현금 비중 확대
app/core/legends_pipeline.py     — 5인 분석 오케스트레이터 (Layer 5): algo_pipeline.py와 같은 데이터
                                   소스 재사용 → LegendAnalyst 5개 순차 호출(규칙 기반이라 즉시 끝남) →
                                   legends_blend로 합산. DB 저장 없음(호출자 책임). /api/legends/{ticker}
                                   GET·POST, 자동 스케줄 없음 — 사용자가 직접 트리거 (비용은 없지만 수동 실행 유지)
app/core/pipeline.py             — analyze_stock() + morning_brief()
app/entrypoints/cli.py           — Typer CLI
app/entrypoints/web.py           — FastAPI + 브리핑 HTML
app/entrypoints/scheduler.py     — APScheduler (KST 10:30 + 감시 루프)
```

## Agent Pipeline
```
[입력: ticker + date]
        │
        ▼ ThreadPoolExecutor (병렬, haiku)
  FundamentalAnalyst | NewsSentimentAnalyst | MacroAnalyst | IndustryAnalyst
        │
        ▼ 토론 2라운드 (sonnet)
  BullResearcher ⇄ BearResearcher → ResearchManager
        │
        ▼ 계량 검증 (sonnet + formulas.py)
  QuantRisk (EV·켈리 계산은 코드, 해석만 LLM)
        │
        ▼ 최종 결론 (opus)
  ChiefAdvisor → 매수/매도/보유/추가매수 + 아침 브리핑 섹션
```

## Sacred Rules
1. **LLM은 해석만 — 계산은 반드시 formulas.py.** QuantRisk가 EV/켈리를 LLM에 맡기면 안 된다.
2. **market 필드(KR/US)로 datasource 분기.** `_get_datasource(market)` 참조.
3. **에이전트는 pipeline.py 경유, 직접 통신 금지.**
4. **레이어 역방향 import 금지 — test_architecture.py가 CI에서 강제.**
5. **JSON 파싱은 항상 try/except + fallback.**

## Environment Variables
```
ANTHROPIC_API_KEY=...
DB_PATH=data/stock_analyst.db
HAIKU_MODEL=claude-haiku-4-5
SONNET_MODEL=claude-sonnet-5
OPUS_MODEL=claude-opus-5
BRIEF_CRON=0 7 * * *
WATCHER_INTERVAL_MIN=15
```

## Running Tests
```bash
pytest tests/test_formulas.py -v       # 항상 가능 (순수 함수)
pytest tests/test_quant.py -v          # 항상 가능 (포트폴리오 계량 분석)
pytest tests/test_architecture.py -v  # 항상 가능 (파일 스캔)
pytest tests/ -m "not live" -v        # API key 없이 전체
pytest tests/ -m live -v              # API key 있을 때
```

## DB 초기화 & 커밋 안전장치
- **DB 는 절대 git 에 올라가지 않는다.** `data/`, `*.db*`, `.env` 는 `.gitignore` 대상.
  앱 기동 시 `create_all_tables()` 가 빈 스키마를 자동 생성하므로 커밋할 필요가 없다.
- **훅 설치** (최초 1회): `sh scripts/install_hooks.sh` → pre-commit + **pre-push** 에
  `scripts/guard_secrets.py` 가 걸려, DB 파일 / `.env` / API 키가 섞여 push 되면 차단한다.
- **로컬 DB 비우기**: `python scripts/reset_db.py` (모든 행 삭제, 스키마 유지).
  `--yes` 무확인, `--keep-keys` 는 `user_api_key` 보존.

## Garbage Collection
```bash
python scripts/gc_run_all.py   # 전체 GC 실행
```
매주 월요일 09:00 UTC에 `.github/workflows/gc.yml`이 자동 실행 → GitHub Issue.

## Docker
```bash
docker compose up --build
# 브라우저: http://localhost
# CLI: docker compose exec app python -m app.entrypoints.cli list
```

## Adding a New Agent
1. `app/core/agents/`에 파일 생성 (`BaseAgent` 상속)
2. `model = settings.haiku_model | sonnet_model | opus_model`
3. `system_prompt` 프로퍼티 + `run()` 메서드 구현
4. `pipeline.py`에 통합
5. `docs/architecture/LAYERS.md` 다이어그램 업데이트
6. `tests/test_architecture.py` — KNOWN_VIOLATIONS 갱신 불필요 (레이어 준수 시)

## Roadmap
- Phase 1 (현재): US 실연결(yfinance), KR stub, CLI + 웹 MVP
- Phase 2: KR DART/Naver 실연결, FRED API 거시지표
- Phase 3: watchlist DB CLI 고도화, 스케줄러 안정화
- Phase 4: 실시간 뉴스 감시 루프 고도화, 알림(메신저)
- Phase 5: 계층별 모델 최적화, reflection 단계, 웹소켓 스트림
