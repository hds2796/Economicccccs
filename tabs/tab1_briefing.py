"""탭 1 · 실시간 브리핑 — 수집 뉴스와 지표로 시황 브리핑을 생성한다."""
import json

import streamlit as st

from config import FAST_MODEL_NAME
from services.ai_advisor import call_gemini_lite_summary, call_gemini_stream_with_fallback
from services.market_data import dedupe_news


def render(ctx):
    g_data = ctx.g_data

    st.subheader("실시간 시황 브리핑")
    news_pool = dedupe_news(g_data.get("realtime_news", []))
    if news_pool:
        with st.expander(f"📰 수집된 실시간 뉴스 (최신 10건 표시 / 총 {len(news_pool)}건 누적)"):
            for idx, n in enumerate(news_pool[:10]):
                st.markdown(f"{idx+1}. [{n['title']}]({n['link']})")
    if st.button("브리핑 생성", key="btn_briefing"):
        if not news_pool:
            st.error("분석할 뉴스가 없습니다.")
        else:
            news_str = "\n".join([f"- {n['title']}: {n.get('summary', '')}" for n in news_pool[:50]])
            with st.spinner("Lite 모델 압축 중..."):
                lite_summary = call_gemini_lite_summary(f"다음 뉴스를 요약하라:\n\n{news_str}")
            with st.spinner("Helium 모델 분석 중..."):
                briefing_prompt = (
                    f"[실시간 시장 지표]\n{json.dumps(g_data.get('market_status', {}), ensure_ascii=False)}\n\n"
                    f"[실시간 뉴스 요약]\n{lite_summary}\n\n"
                    f"위 지표와 뉴스를 바탕으로 아래 형식에 맞춰 간결하고 명확하게 실시간 시황 브리핑을 작성하십시오.\n"
                    f"### 1. 현재 장세 핵심 요약 (3줄 이내)\n"
                    f"### 2. 지수·환율 변동 원인 및 매크로 해석\n"
                    f"### 3. 수급·이슈 주목 섹터 및 단기 대응 포인트\n"
                )
                st.write_stream(call_gemini_stream_with_fallback(briefing_prompt, model=FAST_MODEL_NAME))
