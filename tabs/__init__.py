"""탭 화면 모음.

각 모듈은 `render(ctx)` 하나만 노출하고, ctx(state.AppContext)로
접속 계정·리스크 계수·캐시된 백엔드 데이터를 받는다.
탭 이름은 자동 보고(scheduled action)가 클릭 기준으로 쓰므로 그대로 유지한다.
"""
import streamlit as st

from tabs import (
    tab1_briefing,
    tab2_economy,
    tab3_sector,
    tab4_discovery,
    tab5_portfolio,
    tab6_scrapbook,
    tab7_journal,
)

TAB_LABELS = ["실시간 브리핑", "핵심 경제", "섹터 뉴스", "종목 발굴", "관심종목 진단", "스크랩북", "📔 매매일지 & AI 복기"]


def render_all(ctx):
    """7개 탭을 순서대로 그린다(탭 하나가 실패해도 나머지는 그려진다)."""
    tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(TAB_LABELS)
    with tab1:
        tab1_briefing.render(ctx)
    with tab2:
        tab2_economy.render(ctx)
    with tab3:
        tab3_sector.render(ctx)
    with tab4:
        tab4_discovery.render(ctx)
    with tab5:
        tab5_portfolio.render(ctx)
    with tab6:
        tab6_scrapbook.render(ctx)
    with tab7:
        tab7_journal.render(ctx)
