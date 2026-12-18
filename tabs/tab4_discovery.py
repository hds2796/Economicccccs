"""탭 4 · 종목 발굴 — 모멘텀 후보를 퀀트로 걸러 Top 3 리포트를 만든다."""
import concurrent.futures
import re

import streamlit as st

from config import LITE_MODEL_NAME, MODEL_NAME, db_write_lock, extract_stock_names_from_json, now_kst, parse_horizon_label
from services.ai_advisor import (
    build_discovery_prompt,
    call_gemini_lite_summary,
    call_gemini_stream_with_fallback,
    call_gemini_with_fallback,
)
from services import storage
from services.market_data import dedupe_news, fetch_current_prices, search_stock_code
from services.quant_engine import process_single_ticker


def render(ctx):
    c, conn = storage.c, storage.conn
    current_user = ctx.current_user
    k_factor = ctx.k_factor
    cached_data = ctx.cached_data
    analyst_universe = ctx.analyst_universe
    g_data = ctx.g_data

    st.subheader("종목 발굴 (시니어 애널리스트 퀀트 분석)")
    investment_horizon = st.radio("투자기간", ["단기 (1~3개월)", "중기 (3~6개월)", "장기 (1년 이상)"], horizontal=True)

    if st.button("추천 종목 발굴", use_container_width=True, key="btn_recommend"):
        all_raw_news = (g_data.get("realtime_news", []) if g_data else []) + (cached_data.get("eco_news", []) if cached_data else [])
        sec_data = g_data.get("sectors") or cached_data.get("sectors") or {}
        for sec, items in sec_data.items():
            all_raw_news.extend(items[:30])

        rec_news = dedupe_news(all_raw_news)

        if not rec_news:
            st.error("분석 대상 뉴스 풀이 비어있습니다.")
        else:
            with st.spinner("[1단계] 주도 테마 및 모멘텀 문맥 추출 중..."):
                news_str = "\n".join([f"- {n.get('title', '')}: {n.get('summary', '')}" for n in rec_news])
                momentum_context = call_gemini_lite_summary(
                    f"다음 핵심 뉴스 목록을 요약하여 지배적 테마 3~5개를 선별하십시오:\n\n{news_str}"
                )

            with st.spinner("[2단계] 후보군 종목 코드 매핑 중..."):
                prompt = (
                    f"투자 [{investment_horizon}] 모멘텀 수혜 예상 종목 15개의 '종목명'만 JSON 배열로 출력하라.\n\n"
                    f"{momentum_context}\n\n"
                    f"※ 반드시 대한민국 코스피·코스닥 상장사만 출력하라(미국·해외 주식, ETF, 비상장사 절대 제외).\n"
                    f"※ 티커 번호나 괄호 없이 순수 한국어 종목명만 [\"기업A\", \"기업B\"] 형태의 JSON 배열로 반환하시오."
                )
                res = call_gemini_with_fallback(prompt, model=LITE_MODEL_NAME)

                names = extract_stock_names_from_json(res)
                selected_tickers = []
                failed_lookups = []

                for name in names:
                    code, _ = search_stock_code(name)
                    if code and code not in selected_tickers:
                        selected_tickers.append(code)
                    elif not code:
                        failed_lookups.append(name)
                    if len(selected_tickers) >= 10:
                        break

            if not selected_tickers:
                if not names:
                    reason_summary = "AI 응답에서 JSON 종목명 배열을 추출하지 못했습니다. (API 호출 실패 또는 포맷 오류)"
                else:
                    reason_summary = f"종목명 {len(names)}개는 추출했으나 네이버 자동완성 코드 매핑에 모두 실패했습니다."
                st.error(f"⚠️ 후보 종목 매핑 오류: {reason_summary}")
                with st.expander("🔍 오류 상세 원인 확인", expanded=True):
                    st.markdown("**1. AI 원본 응답 (`res`)**")
                    st.code(res or "(빈 응답)")
                    st.markdown(f"**2. JSON 파싱된 종목명 ({len(names)}개):** `{names}`")
                    st.markdown(f"**3. 네이버 종목코드 조회 실패 목록:** `{failed_lookups}`")
                # 예전에는 st.stop() 이라 이 탭 이후의 모든 탭이 빈 화면이 됐다. 지금은 이 탭만 멈춘다.
                return

            passed_results = []
            killed_logs = []

            with st.spinner("[3단계] 후보군 병렬 퀀트 및 몬테카를로 시뮬레이션 가동 중..."):
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                    futures = [executor.submit(process_single_ticker, t, investment_horizon, k_factor, True, analyst_universe) for t in selected_tickers]
                    for f in concurrent.futures.as_completed(futures):
                        f_res = f.result()
                        if f_res:
                            if f_res.get("status") == "KILLED":
                                killed_logs.append(f_res)
                            elif f_res.get("status") == "PASSED":
                                passed_results.append(f_res)

            tried_tickers = set(selected_tickers)
            max_retry = 2
            retry_count = 0

            while len(passed_results) < 10 and retry_count < max_retry:
                deficit = 10 - len(passed_results)
                with st.spinner(f"[보충 단계] 부족분 {deficit}개 보충 및 필터링 중 (시도 {retry_count+1}/{max_retry})..."):
                    extra_prompt = (
                        f"[시장 모멘텀]\n{momentum_context}\n\n"
                        f"위 모멘텀의 수혜가 예상되는 투자 [{investment_horizon}] 종목 중 다음 코드를 제외하고 {deficit}개의 '종목명'만 JSON 배열로 출력하라.\n"
                        f"(제외: {', '.join(tried_tickers)})\n"
                        f"※ 반드시 대한민국 코스피·코스닥 상장사만 출력하라(해외 주식, ETF 제외). 다른 설명 생략."
                    )
                    extra_res = call_gemini_with_fallback(extra_prompt, model=LITE_MODEL_NAME)

                    extra_tickers = []
                    for name in extract_stock_names_from_json(extra_res):
                        code, _ = search_stock_code(name)
                        if code and code not in tried_tickers and code not in extra_tickers:
                            extra_tickers.append(code)
                        if len(extra_tickers) >= deficit:
                            break

                    if not extra_tickers:
                        break

                    tried_tickers.update(extra_tickers)

                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                        futures = [executor.submit(process_single_ticker, t, investment_horizon, k_factor, True, analyst_universe) for t in extra_tickers]
                        for f in concurrent.futures.as_completed(futures):
                            f_res = f.result()
                            if f_res:
                                if f_res.get("status") == "KILLED":
                                    killed_logs.append(f_res)
                                elif f_res.get("status") == "PASSED":
                                    passed_results.append(f_res)
                    retry_count += 1

            st.session_state.valid_results_cache = passed_results
            st.session_state.killed_results_cache = killed_logs
            st.session_state.rec_horizon = parse_horizon_label(investment_horizon)

            if len(passed_results) == 0:
                st.warning(f"⚠️ 후보 {len(tried_tickers)}개 중 퀀트 가치평가 및 Tier 3 하드 필터를 통과한 종목이 없습니다. (Hard Kill 탈락: {len(killed_logs)}건)")
                st.session_state.today_recommendation = ""
            else:
                tech_data_str_all = "".join([r['tech_data_str'] for r in passed_results])

                if "단기" in investment_horizon:
                    persona = "모멘텀 스윙 트레이더"
                    strategy_guide = "▶ [단기 전략]: 파이썬 로그의 장기 지표(BPS, RIM 등)는 참고만 하고, 몬테카를로 확률 밴드, 20일 변동성, 수급동향, MACD 및 뉴스테마 모멘텀에 집중하십시오."
                elif "중기" in investment_horizon:
                    persona = "실적 가치투자 애널리스트"
                    strategy_guide = "▶ [중기 전략]: 분기 영업이익률 트렌드, PER 상대매력, 몬테카를로 P50 적정가 및 3x3 크로스 시그널 정합성에 집중하십시오."
                else:
                    persona = "장기 구조적 성장 전략가"
                    strategy_guide = "▶ [장기 전략]: 선행 ROE(E)와 잔여이익모델(RIM)의 장기 내재가치 팩트에 집중하십시오."


                step3_prompt = build_discovery_prompt(
                    persona, investment_horizon, momentum_context, tech_data_str_all, strategy_guide
                )
                stream_placeholder_t4 = st.empty()
                with stream_placeholder_t4.container():
                    st.session_state.today_recommendation = st.write_stream(call_gemini_stream_with_fallback(step3_prompt, model=MODEL_NAME))
                stream_placeholder_t4.empty()
                st.rerun()

    if st.session_state.get('today_recommendation'):
        raw = st.session_state.today_recommendation
        cached_results = st.session_state.get('valid_results_cache', [])
        cached_killed = st.session_state.get('killed_results_cache', [])
        saved_rec_horizon = st.session_state.get('rec_horizon', parse_horizon_label(investment_horizon))

        if cached_killed:
            with st.expander("🛑 [시스템 스크리닝] 3x3 매트릭스 Hard Kill 탈락 내역", expanded=False):
                for k_item in cached_killed:
                    st.error(f"**[KILLED]** 종목: `{k_item['name']}` ({k_item['ticker']}) ➡️ 사유: `{k_item['reason']}`")

        with st.expander("추천 리포트", expanded=False):
            display_text = re.sub(r'</?ANALYSIS_[^>]+>', '', raw.split("[SELECTED_TICKERS]")[0].strip())
            st.write(display_text)

            all_ticks = re.findall(r'\b\d{6}\b', raw)
            valid_tickers = [r['ticker'] for r in cached_results]

            selected_ticks = []
            for t in all_ticks:
                if t in valid_tickers and t not in selected_ticks:
                    selected_ticks.append(t)
            selected_ticks = selected_ticks[:3]

            if selected_ticks:
                price_map = fetch_current_prices(selected_ticks)
                cols_rec = st.columns(3)

                for idx, tick in enumerate(selected_ticks):
                    tick_data = next((r for r in cached_results if r['ticker'] == tick), None)
                    if not tick_data:
                        continue

                    name = tick_data['name']
                    tp_s, tp_m, tp_l = tick_data['tp_s'], tick_data['tp_m'], tick_data['tp_l']
                    sl_s, sl_m, sl_l = tick_data['sl_s'], tick_data['sl_m'], tick_data['sl_l']
                    q_str = tick_data.get('quadrant_str', '정상')

                    price_info = price_map.get(tick, {})
                    current, diff, diff_pct = price_info.get("current", 0.0), price_info.get("diff", 0.0), price_info.get("diff_pct", 0.0)

                    with cols_rec[idx % 3]:
                        with st.container(border=True):
                            st.markdown(f"**{name}** `{tick}`")
                            if current > 0:
                                st.metric("현재가", f"{current:,.0f}", delta=f"{diff:+,.0f} ({diff_pct:+.2f}%)")
                            c_tp, c_bp = st.columns(2)
                            c_tp.markdown(f"**목표가 밴드**<br>단: {tp_s:,.0f}<br>중: {tp_m:,.0f}<br>장: {tp_l:,.0f}", unsafe_allow_html=True)
                            c_bp.markdown(f"**손절가 라인**<br>단: <span style='color:red;'>{sl_s:,.0f}</span><br>중: <span style='color:red;'>{sl_m:,.0f}</span>", unsafe_allow_html=True)

                            st.info(f"**🧮 파이썬 산출 시스템 신뢰도: {tick_data.get('system_confidence', 0)}%**\n\n*(감점 사유: {tick_data.get('reasons_str', '없음')})*")

                            if "고평가 국면" in q_str:
                                st.warning(f"⚠️ **시스템 진단 경고**\n현재가({current:,.0f}원)가 상대가치 및 절대가치를 모두 초과한 4분면 고평가 국면입니다.")
                            elif "가치 함정" in q_str:
                                st.warning("⚠️ **시스템 진단 경고**\n절대가치는 높으나 상대가치는 고평가된 가치 함정(Value Trap) 의심 국면입니다.")

                            is_short_term_view = (saved_rec_horizon == "단기")
                            if not is_short_term_view and "고평가" in q_str:
                                analysis_match = re.search(f"<ANALYSIS_{tick}>(.*?)</ANALYSIS_{tick}>", raw, re.DOTALL)
                                stock_analysis_text = analysis_match.group(1) if analysis_match else display_text
                                if re.search(r'매수|비중\s*확대|추가\s*매수', stock_analysis_text):
                                    st.error("🚨 시스템 경고: 서술문이 '매수/비중확대' 톤인데, 실제 4분면 진단은 '고평가 국면'입니다.")

                            if st.button("📥 스크랩북 저장", key=f"rec_s_{tick}", use_container_width=True):
                                analysis_match = re.search(f"<ANALYSIS_{tick}>(.*?)</ANALYSIS_{tick}>", raw, re.DOTALL)
                                specific_analysis = analysis_match.group(1).strip() if analysis_match else display_text

                                with db_write_lock:
                                    c.execute(
                                        "INSERT INTO scrapbook (title, analysis, stock_name, ticker, saved_price, target_price, target_price_mid, target_price_long, buy_recommend_price, sl_s, sl_m, sl_l, scrap_date, model_used, user_id, risk_flags, system_confidence, reasons_str, horizon) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                        (f"{name} 퀀트 심층분석", specific_analysis, name, tick, current, tp_s, tp_m, tp_l, current, sl_s, sl_m, sl_l, now_kst().strftime("%Y-%m-%d %H:%M"), MODEL_NAME, current_user, tick_data.get('risk_flags', -1), tick_data.get('system_confidence', 0), tick_data.get('reasons_str', ''), saved_rec_horizon)
                                    )
                                    conn.commit()
                                st.success("✅ 리포트 스크랩 완료!")
