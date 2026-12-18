"""탭 2 · 핵심 경제 — 시장 심리, 미국/국내 뉴스, 당일 리포트, 모닝 핫브리핑."""
import concurrent.futures
import re

import pandas as pd
import streamlit as st

from config import MODEL_NAME, db_write_lock, now_kst
from services import storage
from services.ai_advisor import (
    build_morning_prompt,
    call_gemini_lite_summary,
    call_gemini_stream_with_fallback,
)
from services.market_data import (
    fetch_current_prices,
    generate_report_badges,
    search_stock_code,
)
from services.quant_engine import process_single_ticker


def render(ctx):
    c, conn = storage.c, storage.conn
    current_user = ctx.current_user
    k_factor = ctx.k_factor
    cached_data = ctx.cached_data
    analyst_universe = ctx.analyst_universe
    g_data = ctx.g_data

    st.subheader("핵심 경제 종합 브리핑 및 시장 심리")
    today_str = now_kst().strftime('%Y-%m-%d')

    c.execute("SELECT calc_date, score FROM sentiment_history ORDER BY calc_date ASC")
    if sentiment_rows := c.fetchall():
        df_sent = pd.DataFrame(sentiment_rows, columns=['date', 'score'])
        df_sent['date'] = pd.to_datetime(df_sent['date']).dt.strftime('%Y-%m-%d')
        df_avg = df_sent.groupby('date')['score'].mean().reset_index().set_index('date')
        df_avg_7d = df_avg.tail(7)
        if not df_avg.empty:
            today_score = df_avg.loc[today_str, 'score'] if today_str in df_avg.index else df_avg.iloc[-1]['score']
            prev_score = df_avg.iloc[-2]['score'] if len(df_avg) > 1 else today_score
            col_s1, col_s2 = st.columns([2, 8])
            with col_s1:
                diff = today_score - prev_score
                st.metric("오늘의 평균 시장 심리", f"{today_score:.1f}점", f"{diff:+.1f}p" if len(df_avg) > 1 else "첫 측정")
                st.caption("0(공포) ◀ 50(중립) ▶ 100(탐욕)\n*최근 7일 트렌드")
            with col_s2:
                st.line_chart(df_avg_7d['score'], height=150)

    st.divider()
    st.markdown("### 🌐 실시간 마켓 데이터 및 리포트 유니버스 상황")

    today_active_reps = []
    if analyst_universe:
        all_reps = [r for r in analyst_universe.values() if isinstance(r, dict)]
        valid_reps = [r for r in all_reps if re.match(r'\d{4}-\d{2}-\d{2}', str(r.get('date', '')))]
        today_active_reps = [r for r in valid_reps if str(r.get('date', '')) == today_str]
        today_active_reps.sort(key=lambda x: x.get('date', ''), reverse=True)

    us_news_pool = cached_data.get("us_market_news", [])
    eco_news_pool = cached_data.get("eco_news", [])
    realtime_news_pool = g_data.get("realtime_news", [])

    if "us_news_limit" not in st.session_state:
        st.session_state.us_news_limit = 6
    if "kr_news_limit" not in st.session_state:
        st.session_state.kr_news_limit = 6
    if "rep_news_limit" not in st.session_state:
        st.session_state.rep_news_limit = 6

    c_us_news, c_kr_news, c_rep_news = st.columns(3)

    with c_us_news:
        with st.container(border=True):
            st.markdown("🇺🇸 **미국 증시 및 빅테크 (24h)**")
            if us_news_pool:
                for idx, n in enumerate(us_news_pool[:st.session_state.us_news_limit]):
                    st.markdown(f"{idx+1}. [{n['title']}]({n['link']})")
                if len(us_news_pool) > st.session_state.us_news_limit:
                    if st.button("🔽 6개 더보기", key="more_us", use_container_width=True):
                        st.session_state.us_news_limit += 6
                        st.rerun()
            else:
                st.info("수집된 미국 증시 뉴스가 없습니다.")

    with c_kr_news:
        with st.container(border=True):
            st.markdown("🇰🇷 **국내 거시 및 증시 (24h)**")
            if eco_news_pool:
                for idx, n in enumerate(eco_news_pool[:st.session_state.kr_news_limit]):
                    st.markdown(f"{idx+1}. [{n['title']}]({n['link']})")
                if len(eco_news_pool) > st.session_state.kr_news_limit:
                    if st.button("🔽 6개 더보기", key="more_kr", use_container_width=True):
                        st.session_state.kr_news_limit += 6
                        st.rerun()
            else:
                st.info("수집된 국내 거시 뉴스가 없습니다.")

    with c_rep_news:
        with st.container(border=True):
            st.markdown(f"🔥 **당일 신규 애널리스트 리포트** ({today_str})")

            if today_active_reps:
                st.success(f"오늘자 신규/수정 리포트 **{len(today_active_reps)}건**")

                for idx, r in enumerate(today_active_reps[:st.session_state.rep_news_limit]):
                    stock_name = r.get('stock_name', '종목명')
                    broker = r.get('broker', '증권사')

                    badge_html = generate_report_badges(r)
                    badge_str = "<br>" + badge_html if badge_html else ""

                    st.markdown(f"- **{stock_name}** ({broker}){badge_str}<br>&nbsp;&nbsp;<span style='font-size:0.9em; color:gray;'>{r.get('title', '제목 없음')}</span>", unsafe_allow_html=True)

                if len(today_active_reps) > st.session_state.rep_news_limit:
                    remain_count = min(6, len(today_active_reps) - st.session_state.rep_news_limit)
                    if st.button(f"🔽 {remain_count}개 더보기", key="more_rep", use_container_width=True):
                        st.session_state.rep_news_limit += 6
                        st.rerun()
            else:
                st.info("오늘 자 신규 리포트 없음 (현재 DB에 수집된 당일 리포트가 없습니다. 람다 백엔드 파싱 상태를 점검하세요.)")

    st.divider()

    st.markdown("### 🎯 초강력 국면 융합형 모닝 핫브리핑")
    st.caption("단순 뉴스 나열을 넘어, 파이썬 퀀트 엔진의 목표가(tp_m)와 몬테카를로 확률 밴드를 교차검증하여 시장을 관통하는 핫픽 2종목을 도출합니다.")

    btn_cols = st.columns([1, 4, 1])
    with btn_cols[1]:
        run_morning = st.button("🚀 당일 퀀트-모멘텀 통합 모닝 핫브리핑 가동", use_container_width=True, type="primary")

    if run_morning and not analyst_universe:
        st.error("람다 파일 시스템에서 리포트 유니버스 DB를 로드하지 못했습니다.")

    if run_morning and analyst_universe:
        with st.spinner("1단계: 시황 뉴스 심층 분석 및 매크로 국면 압축 중..."):
            all_news_text = "== 미국 증시/빅테크 ==\n" + "\n".join([f"- 제목: {n['title']}\n  내용: {n.get('summary', '')}" for n in us_news_pool[:15]])
            all_news_text += "\n== 국내 매크로/증시 ==\n" + "\n".join([f"- 제목: {n['title']}\n  내용: {n.get('summary', '')}" for n in eco_news_pool[:15]])
            all_news_text += "\n== 실시간 긴급 속보 ==\n" + "\n".join([f"- 제목: {n['title']}\n  내용: {n.get('summary', '')}" for n in realtime_news_pool[:15]])

            macro_prompt = (
                f"아래 뉴스 스트림과 실시간 지표를 종합하여 오늘 장을 지배할 '3가지 핵심 매크로 이슈'와 "
                f"'주도 섹터에 미칠 파급 효과'를 매우 구체적이고 전문적인 리서치 수준으로 풍부하게 작성하라:\n{all_news_text}"
            )
            lite_macro_summary = call_gemini_lite_summary(macro_prompt)

        with st.spinner("2단계: 퀀트 엔진 및 몬테카를로 확률 시뮬레이션 가동 중..."):
            target_pool = today_active_reps if today_active_reps else list(analyst_universe.values())[:30]
            tickers_to_process = []
            for r in target_pool:
                t = r.get("ticker")
                if not t:
                    t, _ = search_stock_code(r["stock_name"])
                if t and t not in tickers_to_process:
                    tickers_to_process.append(t)
                if len(tickers_to_process) >= 10:
                    break

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                futures = [executor.submit(process_single_ticker, t, "중기 (3~6개월)", k_factor, False, analyst_universe) for t in tickers_to_process]
                valid_results = [f.result() for f in concurrent.futures.as_completed(futures) if f.result() and isinstance(f.result(), dict) and f.result().get("status") == "PASSED"]

            tech_data_str_all = "".join([r['tech_data_str'] for r in valid_results])
            st.session_state.morning_valid_results = valid_results


        prompt = build_morning_prompt(lite_macro_summary, tech_data_str_all)

        stream_placeholder = st.empty()
        with stream_placeholder.container():
            full_report = st.write_stream(call_gemini_stream_with_fallback(prompt, model=MODEL_NAME))
        stream_placeholder.empty()

        clean_report_for_regex = full_report.replace('*', '').replace('#', '')
        if score_match := re.search(r'\[SENTIMENT_SCORE\]\s*:\s*(\d+)', clean_report_for_regex):
            with db_write_lock:
                c.execute("INSERT INTO sentiment_history (calc_date, score) VALUES (?, ?)", (now_kst().strftime("%Y-%m-%d"), float(score_match.group(1))))
                conn.commit()
        st.session_state.morning_report = re.sub(r'\[SENTIMENT_SCORE\].*', '', full_report, flags=re.DOTALL).strip()
        st.rerun()

    if st.session_state.get('morning_report'):
        raw_report = st.session_state.morning_report
        display_text = re.sub(r'</?ANALYSIS_[^>]+>', '', raw_report.split("[SELECTED_TICKERS]")[0].strip())

        with st.container(border=True):
            st.markdown(display_text)

            cached_results = st.session_state.get('morning_valid_results', [])
            all_ticks = re.findall(r'\b\d{6}\b', raw_report)
            valid_tickers = [r['ticker'] for r in cached_results]

            selected_ticks = []
            for t in all_ticks:
                if t in valid_tickers and t not in selected_ticks:
                    selected_ticks.append(t)
            selected_ticks = selected_ticks[:2]

            if selected_ticks:
                st.markdown("---")
                st.subheader("📌 핫픽 빠른 스크랩")
                price_map = fetch_current_prices(selected_ticks)
                cols_rec = st.columns(len(selected_ticks))

                for idx, tick in enumerate(selected_ticks):
                    tick_data = next((r for r in cached_results if r['ticker'] == tick), None)
                    if not tick_data:
                        continue

                    name = tick_data['name']
                    tp_s, tp_m, tp_l = tick_data['tp_s'], tick_data['tp_m'], tick_data['tp_l']
                    sl_s, sl_m, sl_l = tick_data['sl_s'], tick_data['sl_m'], tick_data['sl_l']

                    price_info = price_map.get(tick, {})
                    current, diff, diff_pct = price_info.get("current", 0.0), price_info.get("diff", 0.0), price_info.get("diff_pct", 0.0)

                    with cols_rec[idx % len(cols_rec)]:
                        with st.container(border=True):
                            st.markdown(f"**{name}** `{tick}`")
                            if current > 0:
                                st.metric("현재가", f"{current:,.0f}", delta=f"{diff:+,.0f} ({diff_pct:+.2f}%)")
                            c_tp, c_bp = st.columns(2)
                            c_tp.markdown(f"**목표가 밴드**<br>단: {tp_s:,.0f}<br>중: {tp_m:,.0f}", unsafe_allow_html=True)
                            c_bp.markdown(f"**손절가 라인**<br>단: <span style='color:red;'>{sl_s:,.0f}</span><br>중: <span style='color:red;'>{sl_m:,.0f}</span>", unsafe_allow_html=True)

                            q_str = tick_data.get('quadrant_str', '정상')
                            if "고평가" in q_str:
                                analysis_match = re.search(f"<ANALYSIS_{tick}>(.*?)</ANALYSIS_{tick}>", raw_report, re.DOTALL)
                                stock_analysis_text = analysis_match.group(1) if analysis_match else display_text
                                if re.search(r'매수|비중\s*확대|추가\s*매수', stock_analysis_text):
                                    st.error("🚨 시스템 경고: 서술문이 '매수/비중확대' 톤인데, 실제 4분면 진단은 '고평가 국면'입니다.")

                            if st.button("📥 스크랩북 저장", key=f"morning_s_{tick}", use_container_width=True):
                                analysis_match = re.search(f"<ANALYSIS_{tick}>(.*?)</ANALYSIS_{tick}>", raw_report, re.DOTALL)
                                specific_analysis = analysis_match.group(1).strip() if analysis_match else display_text

                                with db_write_lock:
                                    c.execute(
                                        "INSERT INTO scrapbook (title, analysis, stock_name, ticker, saved_price, target_price, target_price_mid, target_price_long, buy_recommend_price, sl_s, sl_m, sl_l, scrap_date, model_used, user_id, risk_flags, system_confidence, reasons_str, horizon) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                        (f"[모닝 핫픽] {name}", specific_analysis, name, tick, current, tp_s, tp_m, tp_l, current, sl_s, sl_m, sl_l, now_kst().strftime("%Y-%m-%d %H:%M"), MODEL_NAME, current_user, tick_data.get('risk_flags', -1), tick_data.get('system_confidence', 0), tick_data.get('reasons_str', ''), "중기")
                                    )
                                    conn.commit()
                                st.success("✅ 리포트 스크랩 완료!")
