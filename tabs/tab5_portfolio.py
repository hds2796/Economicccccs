"""탭 5 · 관심종목 진단 — 등록 종목의 퀀트 진단·보유 정보 관리."""
import concurrent.futures
import re

import streamlit as st

from config import db_write_lock, now_kst, parse_horizon_label
from services import diagnosis_log, storage
from services.ai_advisor import GEMINI_CONCURRENCY_LIMIT
from services.market_data import fetch_current_prices, generate_report_badges, search_stock_code
from services.quant_engine import run_single_portfolio_diagnosis


def render(ctx):
    c, conn = storage.c, storage.conn
    current_user = ctx.current_user
    k_factor = ctx.k_factor
    cached_data = ctx.cached_data
    analyst_universe = ctx.analyst_universe

    st.subheader("관심종목 진단 (보유종목 정밀 평가)")
    if st.session_state.get("t5_add_notice"):
        st.info(st.session_state.pop("t5_add_notice"))
    eval_horizon = st.radio("진단 관점 (투자기간)", ["단기 (1~3개월)", "중기 (3~6개월)", "장기 (1년 이상)"], horizontal=True)
    st.divider()

    own_status = st.radio("상태", ["미보유", "보유"], horizontal=True, key="add_own_status")

    with st.form("add_stock", clear_on_submit=True):
        new_s = st.text_input("종목명 (예: 삼성전자)")
        c2, c3 = st.columns(2)
        avg_p = c2.text_input("평단가", value="0", disabled=(own_status == "미보유"))
        qty = c3.number_input("수량", min_value=0, value=0, disabled=(own_status == "미보유"))

        if st.form_submit_button("추가") and new_s:
            is_owned_flag = 1 if own_status == "보유" else 0
            try:
                final_avg_p = float(str(avg_p).replace(',', '').strip() or 0) if is_owned_flag else 0.0
            except ValueError:
                st.error("평단가는 숫자만 입력할 수 있습니다. (예: 29545)")
                final_avg_p = None

            if final_avg_p is not None:
                code, matched_name = search_stock_code(new_s.strip())
                target_name = matched_name or new_s.strip()

                c.execute(
                    "SELECT id FROM portfolio WHERE user_id = ? AND (ticker = ? OR stock_name = ?)",
                    (current_user, code or '', target_name)
                )
                if c.fetchone():
                    st.warning(f"'{target_name}'은(는) 이미 등록된 종목입니다.")
                else:
                    new_pid = None
                    with db_write_lock:
                        c.execute(
                            "INSERT INTO portfolio (stock_name, ticker, is_owned, avg_price, quantity, user_id) VALUES (?,?,?,?,?,?)",
                            (target_name, code or '', is_owned_flag, final_avg_p, qty if is_owned_flag else 0, current_user)
                        )
                        new_pid = c.lastrowid
                        conn.commit()
                    # 관심종목 등록 시점에 AI 진단 요약을 자동 생성해 저장(매매일지 자동 반영용)
                    try:
                        with st.spinner(f"🤖 {target_name} AI 진단 요약 자동 생성 중..."):
                            _diag, _diag_err = diagnosis_log.generate_live_diagnosis_summary(
                                current_user, code or "", target_name, k_factor=k_factor,
                                horizon=eval_horizon, analyst_universe=analyst_universe,
                                portfolio_id=new_pid, is_owned=is_owned_flag, avg_price=final_avg_p,
                            )
                        if _diag and _diag.get("ai_generated", True):
                            st.session_state["t5_add_notice"] = f"✅ '{target_name}' 관심종목 등록 완료 — AI 진단 요약도 자동 저장했습니다. 매매일지(매수/매도)에 자동으로 반영됩니다."
                        elif _diag:
                            st.session_state["t5_add_notice"] = f"✅ '{target_name}' 관심종목 등록 완료 — AI 요약 모델 호출은 실패({_diag_err[:120]})해 퀀트 수치 요약만 저장했습니다."
                        else:
                            st.session_state["t5_add_notice"] = f"✅ '{target_name}' 관심종목 등록 완료 — AI 진단 요약 자동 생성은 실패({str(_diag_err)[:120]}). 매매일지에서 다시 시도할 수 있습니다."
                    except Exception as add_exc:
                        st.session_state["t5_add_notice"] = f"✅ '{target_name}' 관심종목 등록 완료 — AI 진단 요약 자동 생성 중 오류({add_exc}). 매매일지에서 다시 시도할 수 있습니다."
                    st.rerun()

    c.execute("SELECT id, stock_name, is_owned, avg_price, quantity, report_text, tp_s, tp_m, tp_l, bp, sl_s, sl_m, sl_l, model_used, report_time, ticker, risk_flags, system_confidence, reasons_str FROM portfolio WHERE user_id = ?", (current_user,))
    portfolios = c.fetchall()

    if portfolios:
        st.divider()
        price_map_watch = fetch_current_prices([p[15] for p in portfolios if p[15]])
        my_stock_news_pool = cached_data.get("my_stock_news", {})

        col_bulk_del, col_bulk_run, _ = st.columns([2, 2.5, 5.5])
        with col_bulk_del:
            if st.button("🗑️ 선택 항목 삭제", key="bulk_del_t5", use_container_width=True):
                if to_del := [p[0] for p in portfolios if st.session_state.get(f"chk_t5_{p[0]}", False)]:
                    with db_write_lock:
                        c.execute(f"DELETE FROM portfolio WHERE id IN ({','.join(['?']*len(to_del))})", to_del)
                        conn.commit()
                    st.rerun()

        with col_bulk_run:
            run_all_btn = st.button(f"🚀 전체 종목 일괄 진단 ({len(portfolios)}개)", key="bulk_run_t5", type="primary", use_container_width=True)

        if run_all_btn:
            progress_bar = st.progress(0, text=f"전체 {len(portfolios)}개 종목 일괄 진단 시작...")
            done_count = 0
            failed_details = []

            with concurrent.futures.ThreadPoolExecutor(max_workers=GEMINI_CONCURRENCY_LIMIT) as executor:
                future_to_name = {
                    executor.submit(
                        run_single_portfolio_diagnosis,
                        p_row, eval_horizon, k_factor, price_map_watch, analyst_universe, my_stock_news_pool
                    ): p_row[1]
                    for p_row in portfolios
                }
                for future in concurrent.futures.as_completed(future_to_name):
                    done_count += 1
                    s_name_fallback = future_to_name[future]
                    try:
                        _, s_name, ok, err_msg = future.result()
                        if not ok:
                            failed_details.append(f"{s_name}: {err_msg}")
                    except Exception as e:
                        failed_details.append(f"{s_name_fallback}: 예외 발생 ({e})")
                    progress_bar.progress(done_count / len(portfolios), text=f"진단 진행 중... ({done_count}/{len(portfolios)} 완료)")

            progress_bar.empty()
            st.session_state["t5_bulk_errors"] = failed_details
            st.rerun()

        if st.session_state.get("t5_bulk_errors"):
            st.warning("⚠️ 일부 종목 일괄 진단 실패:")
            for err in st.session_state["t5_bulk_errors"]:
                st.caption(f"- {err}")
            if st.button("오류 메시지 닫기", key="clear_t5_errs"):
                st.session_state["t5_bulk_errors"] = []
                st.rerun()

        for p in portfolios:
            p_id, name, is_owned, avg_price, quantity, report_text, tp_s, tp_m, tp_l, bp, sl_s, sl_m, sl_l, model_used, report_time, ticker, p_risk_flags, p_sys_conf, p_reasons = p
            code = re.sub(r'[^\d]', '', ticker or "")
            price_info = price_map_watch.get(code, {})
            current, diff, diff_pct = price_info.get("current", 0.0), price_info.get("diff", 0.0), price_info.get("diff_pct", 0.0)

            ai_opinion_badge = ""
            ai_summary = ""
            if report_text:
                clean_rep = report_text.replace('*', '')
                op_match = re.search(r'🎯 투자의견:\s*\[?([^\]\n]+)\]?', clean_rep)
                if op_match:
                    op_val = op_match.group(1).strip()
                    if "매수" in op_val:
                        ai_opinion_badge = f"<span style='color:#ff4b4b; font-weight:bold; background-color:rgba(255,75,75,0.1); padding:4px 10px; border-radius:6px; font-size:0.55em; vertical-align:middle; margin-left:10px;'>🎯 AI 투자의견: {op_val}</span>"
                    elif any(kw in op_val for kw in ["손절", "축소", "매도"]):
                        ai_opinion_badge = f"<span style='color:#1c83e1; font-weight:bold; background-color:rgba(28,131,225,0.1); padding:4px 10px; border-radius:6px; font-size:0.55em; vertical-align:middle; margin-left:10px;'>🎯 AI 투자의견: {op_val}</span>"
                    else:
                        ai_opinion_badge = f"<span style='color:#666; font-weight:bold; background-color:#eee; padding:4px 10px; border-radius:6px; font-size:0.55em; vertical-align:middle; margin-left:10px;'>🎯 AI 투자의견: {op_val}</span>"

                sum_match = re.search(r'한 줄 요약:\s*(.+)', clean_rep)
                if sum_match:
                    ai_summary = sum_match.group(1).strip()

            st.markdown(f"### {name} `{code}` {ai_opinion_badge}", unsafe_allow_html=True)
            if ai_summary:
                st.caption(f"💡 **AI 퀀트 요약:** {ai_summary}")

            col_sel, col_info, col_price, col_btn, col_del = st.columns([0.5, 3.5, 3, 1.5, 1.5])

            with col_sel:
                st.checkbox("선택", key=f"chk_t5_{p_id}", label_visibility="collapsed")
            with col_info:
                if is_owned:
                    st.markdown(f"보유 \\| 평단: {avg_price:,.0f} \\| 수량: {quantity}")
                    if current > 0 and avg_price > 0:
                        st.markdown(f"수익률: {((current - avg_price) / avg_price * 100):+.1f}%")
            with col_price:
                if current > 0:
                    st.metric("현재가", f"{current:,.0f}", delta=f"{diff:+,.0f} ({diff_pct:+.2f}%)")

            with col_btn:
                if st.button("진단 실행", key=f"run_{p_id}", use_container_width=True):
                    with st.spinner("파이썬 퀀트 및 몬테카를로 시뮬레이션 연산 중..."):
                        _, _, ok, msg = run_single_portfolio_diagnosis(
                            p, eval_horizon, k_factor, price_map_watch, analyst_universe, my_stock_news_pool
                        )
                        if not ok:
                            st.error(f"❌ 진단 실패: {msg}")
                        else:
                            st.rerun()

            with col_del:
                if st.button("개별 삭제", key=f"del_t5_{p_id}", use_container_width=True):
                    with db_write_lock:
                        c.execute("DELETE FROM portfolio WHERE id=?", (p_id,))
                        conn.commit()
                    st.rerun()

            with st.expander("✏️ 보유 정보 수정", expanded=False):
                with st.form(f"edit_pos_{p_id}"):
                    e_owned = st.checkbox("보유 중", value=bool(is_owned))
                    ec1, ec2 = st.columns(2)
                    e_avg = ec1.number_input("평단가", min_value=0.0, value=float(avg_price or 0), step=100.0)
                    e_qty = ec2.number_input("수량", min_value=0, value=int(quantity or 0), step=1)
                    if st.form_submit_button("저장"):
                        with db_write_lock:
                            c.execute(
                                "UPDATE portfolio SET is_owned=?, avg_price=?, quantity=? WHERE id=?",
                                (1 if e_owned else 0, e_avg if e_owned else 0.0, e_qty if e_owned else 0, p_id)
                            )
                            conn.commit()
                        st.rerun()

            target_news = my_stock_news_pool.get(name, [])
            if target_news:
                with st.expander(f"📰 {name} 관련 수집 뉴스 ({len(target_news)}건)", expanded=False):
                    limit_key = f"news_limit_t5_{p_id}"
                    if limit_key not in st.session_state:
                        st.session_state[limit_key] = 5

                    current_limit = st.session_state[limit_key]

                    for idx, n in enumerate(target_news[:current_limit]):
                        st.markdown(f"**{idx+1}. [{n['title']}]({n['link']})**")
                        if n.get('summary'):
                            st.caption(f"{n['summary']}")

                    if len(target_news) > current_limit:
                        if st.button("🔽 뉴스 더보기", key=f"btn_more_news_{p_id}", use_container_width=True):
                            st.session_state[limit_key] += 5
                            st.rerun()
            else:
                st.info(f"ℹ️ {name} 관련 수집된 뉴스가 없습니다. (드라이브 백업 후 람다 스케줄러 실행 대기 필요)")

            reports_for_ticker = sorted([rep for rep in analyst_universe.values() if rep.get("ticker") == ticker], key=lambda x: x.get('date', ''), reverse=True)
            matched_report = reports_for_ticker[0] if reports_for_ticker else None

            if matched_report:
                broker = matched_report.get('broker', '증권사')
                badge_html = generate_report_badges(matched_report)

                with st.expander(f"📑 {name} 최신 애널리스트 리포트 ({broker})", expanded=False):
                    st.markdown(f"**제목:** {matched_report.get('title', '제목 없음')}")
                    st.markdown(f"**투자의견 및 목표가:** {badge_html}", unsafe_allow_html=True)
                    if matched_report.get('summary'):
                        st.info(f"{matched_report.get('summary')}")

            if report_text:
                with st.expander("진단 리포트", expanded=False):
                    if p_sys_conf is not None and p_sys_conf > 0:
                        st.info(f"**🧮 파이썬 산출 시스템 신뢰도: {p_sys_conf}%**\n\n*(감점 사유: {p_reasons if p_reasons else '없음'})*")

                    if "고평가 국면" in (p_reasons or ""):
                        st.warning("⚠️ 시스템 경고: 해당 종목은 4분면 진단 상 상대가치 및 절대가치를 모두 초과한 '고평가 국면'입니다.")
                    elif "가치 함정" in (p_reasons or ""):
                        st.warning("⚠️ 시스템 경고: 절대가치(BPS+ROE)는 저평가이나 상대가치(PER)가 고평가된 '가치 함정' 의심 국면입니다.")

                    is_short_term_view = "단기" in eval_horizon
                    if not is_short_term_view and "고평가" in (p_reasons or "") and re.search(r'매수|비중\s*확대|추가\s*매수', report_text):
                        st.error("🚨 시스템 경고: 아래 서술문이 '매수/비중확대' 톤인데, 중장기 진단 관점에서 실제 4분면 진단은 '고평가 국면'입니다. 서술보다 숫자를 우선하세요.")

                    st.write(report_text)
                    st.divider()
                    col_tgt, col_sl = st.columns(2)
                    with col_tgt:
                        st.markdown(f"**🎯 AI 최종 채택 목표가 밴드**\n* **단기 목표가:** {tp_s:,.0f}원\n* **중기 목표가:** {tp_m:,.0f}원\n* **장기 목표가:** {tp_l:,.0f}원")
                    with col_sl:
                        st.markdown(f"**🔴 파이썬 연산 리스크 규격 (k={k_factor:.1f})**\n* **단기 손절선:** {sl_s:,.0f}원\n* **중기 손절선:** {sl_m:,.0f}원\n* **장기 손절선:** {sl_l:,.0f}원")

                    if st.button("📥 스크랩북에 저장하여 가격 추적하기", key=f"scrap_t5_{p_id}", use_container_width=True):
                        with db_write_lock:
                            c.execute(
                                "INSERT INTO scrapbook (title, analysis, stock_name, ticker, saved_price, target_price, target_price_mid, target_price_long, buy_recommend_price, sl_s, sl_m, sl_l, scrap_date, model_used, user_id, risk_flags, system_confidence, reasons_str, horizon) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (f"{name} 관심종목 진단", report_text, name, ticker, current, tp_s, tp_m, tp_l, bp, sl_s, sl_m, sl_l, now_kst().strftime("%Y-%m-%d %H:%M"), model_used, current_user, p_risk_flags, p_sys_conf, p_reasons, parse_horizon_label(eval_horizon))
                            )
                            conn.commit()
                        st.success("스크랩북 저장 완료")
            st.divider()
