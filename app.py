"""Project2_Stock — 퀀트 리서치 터미널 진입점.

이 파일은 조립만 한다:
  로그인 게이트 → (사이드바) 설정·DB 관리 → (상단) 글로벌 마켓 전광판 → 7개 탭

- 설정·상수:      config.py
- 저장소/백업/노션: services/storage.py
- 시장 데이터:    services/market_data.py
- AI 호출·프롬프트: services/ai_advisor.py
- 퀀트 엔진:      services/quant_engine.py
- 화면:           theme.py(공통 레이아웃) + tabs/tab1~7
"""
import streamlit as st

from auth import check_password
from services.market_data import ensure_dart_codes_loaded, fetch_cached_global_data
from state import AppContext, prepare_realtime_cache
from tabs import render_all
from theme import inject_theme, render_header, render_sidebar

st.set_page_config(
    page_title="Project2_Stock",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

inject_theme()

if not check_password():
    st.stop()

current_user = st.session_state["user_id"]

# DART 고유번호 매핑 테이블(있으면 no-op)
ensure_dart_codes_loaded()

# 람다 → 구글 드라이브 JSON (analyst_universe · 뉴스 · 섹터) + 실시간 캐시
cached_data = fetch_cached_global_data() or {}
g_data = prepare_realtime_cache(cached_data)

# 사이드바: 리스크 계수(k)를 받아 전 탭에 전달
k_factor = render_sidebar(current_user)

# 상단 전광판
render_header(g_data)

ctx = AppContext(
    current_user=current_user,
    k_factor=k_factor,
    cached_data=cached_data,
    analyst_universe=cached_data.get("analyst_universe", {}),
    g_data=g_data,
)

render_all(ctx)
