# Project2_Stock

한국 주식·경제 퀀트 리서치 대시보드 (Streamlit).
`https://economicccccs-xbkkseeb7cefbqmobhsyuo.streamlit.app/?pwd=...`

## 구조

| 경로 | 역할 |
| --- | --- |
| `app.py` | 진입점. 페이지 설정 → 테마 주입 → 로그인 → 사이드바 → 헤더 → 7개 탭 호출만 담당 |
| `config.py` | 모델명(`gemini-4-neon`, `gemini-helium` …), 퀀트 상수, KST, 공통 lock, Secrets 접근 |
| `state.py` | 세션 실시간 캐시 + 탭이 공유하는 `AppContext` |
| `auth.py` | 비밀번호 게이트(`?pwd=` 또는 입력) |
| `theme.py` | 커스텀 CSS(금융 터미널 룩) + 상단 전광판/사이드바 |
| `services/storage.py` | SQLite 스키마·연결, 구글 드라이브 백업/복구, 노션 매매일지 저장 |
| `services/market_data.py` | 네이버 증권·DART·람다(드라이브 JSON) 조회, 퀀트 지표·몬테카를로 계산 |
| `services/ai_advisor.py` | Gemini 호출(폴백·동시성 제한), 탭별 분석 프롬프트, 응답 파싱 |
| `services/quant_engine.py` | 종목 1개 정밀 분석(`process_single_ticker`)과 관심종목 진단 오케스트레이션 |
| `services/diagnosis_log.py` | 관심종목 진단 스냅샷 저장(`portfolio` 요약 컬럼 + `portfolio_diagnosis_history`)과 매매일지(Tab 7)용 AI 진단 요약 자동 반영·즉석 생성 |
| `tabs/tab1~7` | 탭별 화면. 각 모듈은 `render(ctx)` 하나만 노출 |
| `pages/backtest_dart.py` | (별도 페이지) 섹터별 PBR 백테스트 |

탭 이름·핵심 버튼 텍스트·`st.session_state` 키·SQLite 스키마·Secrets 키·노션/드라이브 연동은
기존과 동일하게 유지한다. 매일 아침 자동 보고가 이 텍스트를 기준으로 앱을 조작하기 때문이다.

## 로컬 실행

```bash
pip install -r requirements.txt
streamlit run app.py
```

`.streamlit/secrets.toml` 에 `USER_PASSWORDS`, `GEMINI_API_KEY`, `GOOGLE_SERVICE_ACCOUNT_JSON`,
`GOOGLE_BACKUP_FOLDER_ID`, `GOOGLE_REALTIME_FOLDER_ID`, `NAVER_CLIENT_ID/SECRET`, `DART_API_KEY`,
`NOTION_TOKEN`, `NOTION_TRADING_DB_ID` 를 둔다(Cloud에서는 Settings → Secrets).

## 검증

```bash
python -m py_compile app.py config.py state.py auth.py theme.py services/*.py tabs/*.py pages/backtest_dart.py
```

## Tab 7 매매일지 AI 의견 자동 반영

- 관심종목 등록·진단 실행 시 AI 진단 요약(투자의견·한 줄 요약·이유)이 `portfolio` 컬럼과 `portfolio_diagnosis_history`에 저장된다.
- Tab 7에서 매수/매도 등 매매 구분을 고르면 저장된 관심종목 진단이 `AI 제시 매매 이유`에 자동으로 채워지고,
  저장된 진단이 없거나 24시간보다 오래됐으면 최신 데이터로 `gemini-helium` 즉석 요약을 생성해 채운다.
- 저장 버튼을 누를 때 `AI 제시 매매 이유`·`다듬어진 칸`·`괴리·손익 사후 분석`이 비어 있으면 자동으로 채워 노션에 저장한다.

