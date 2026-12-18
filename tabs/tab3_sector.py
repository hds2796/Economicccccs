"""탭 3 · 섹터 뉴스 — 섹터별 뉴스 묶음과 섹터 모멘텀 심층 분석."""
import streamlit as st

from config import FAST_MODEL_NAME
from services.ai_advisor import call_gemini_lite_summary, call_gemini_with_fallback


def render(ctx):
    cached_data = ctx.cached_data
    g_data = ctx.g_data

    st.subheader("섹터별 모멘텀 분석")
    sec_news = g_data.get("sectors") or cached_data.get("sectors") or {}

    if sec_news:
        for sec, items in sec_news.items():
            if not items:
                continue

            page_key = f"page_{sec}"
            if page_key not in st.session_state:
                st.session_state[page_key] = 10

            with st.expander(f"📁 {sec} ({len(items)}건)"):
                current_limit = st.session_state[page_key]
                for i in items[:current_limit]:
                    score_badge = f"⭐{i.get('score', 0)}점" if 'score' in i else ""
                    st.markdown(f"- {score_badge} [{i['title']}]({i.get('link', '#')})")

                col_m1, col_m2 = st.columns(2)
                with col_m1:
                    if len(items) > current_limit:
                        if st.button("🔽 다음 10개 더보기", key=f"more_{sec}"):
                            st.session_state[page_key] += 10
                            st.rerun()
                with col_m2:
                    if st.button("🧠 상위 30개 핵심 분석", key=f"sec_{sec}"):
                        with st.spinner("상위 30개 핵심 뉴스 요약 및 분석 중..."):
                            top_30_titles = "\n".join([i['title'] for i in items[:30]])
                            l_sum = call_gemini_lite_summary(f"아래 상위 30개 뉴스를 바탕으로 {sec} 섹터의 핵심 모멘텀을 요약하라:\n{top_30_titles}")
                            st.write(
                                call_gemini_with_fallback(
                                    f"[{sec} 요약]\n{l_sum}\n\n위 요약을 바탕으로 해당 섹터의 주도주 흐름, 핵심 호재/리스크, 향후 모멘텀을 심층 분석하라.",
                                    model=FAST_MODEL_NAME
                                )
                            )
