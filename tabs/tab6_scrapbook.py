"""탭 6 · 스크랩북 — 저장한 분석의 목표/손절 도달 여부와 자가 튜닝 통계."""
import re

import streamlit as st

from config import db_write_lock
from services import storage
from services.market_data import evaluate_trade_outcome, fetch_current_prices, get_horizon_levels


def render(ctx):
    c, conn = storage.c, storage.conn
    current_user = ctx.current_user
    k_factor = ctx.k_factor

    st.subheader("저장된 분석 리포트 및 모델 검증")
    c.execute("""
        SELECT id, title, stock_name, ticker, scrap_date, analysis, model_used,
               saved_price, target_price, target_price_mid, target_price_long, buy_recommend_price,
               sl_s, sl_m, sl_l, risk_flags, system_confidence, reasons_str, horizon
        FROM scrapbook
        WHERE user_id = ?
        ORDER BY id DESC
    """, (current_user,))
    scraps = c.fetchall()

    if scraps:
        tickers = [row[3] for row in scraps if row[3]]
        price_map_scrap = fetch_current_prices(tickers)
        total_evals = len(scraps)

        valid_yield_count = 0
        yield_sum = 0.0
        hit_count, stop_count, open_count = 0, 0, 0
        bucket_stats = {}
        outcome_cache = {}

        for row in scraps:
            s_id = row[0]
            s_saved_p, s_tp_s, s_tp_m, s_tp_l = row[7], row[8], row[9], row[10]
            s_sl_s, s_sl_m, s_sl_l, s_date, s_horizon = row[12], row[13], row[14], row[4], row[18] or "중기"
            c_code = re.sub(r'[^\d]', '', row[3] or "")
            c_price = price_map_scrap.get(c_code, {}).get("current", 0.0)

            tp, sl = get_horizon_levels(s_horizon, s_tp_s, s_tp_m, s_tp_l, s_sl_s, s_sl_m, s_sl_l)
            outcome, max_high, min_low = evaluate_trade_outcome(c_code, s_date, tp, sl)
            outcome_cache[s_id] = (outcome, max_high, min_low, tp, sl, s_horizon)

            if s_saved_p and s_saved_p > 0 and c_price > 0:
                yield_sum += ((c_price - s_saved_p) / s_saved_p) * 100
                valid_yield_count += 1

            if outcome == "HIT":
                hit_count += 1
            elif outcome == "STOP":
                stop_count += 1
            else:
                open_count += 1

            try:
                rf = int(row[15]) if row[15] is not None else -1
            except (ValueError, TypeError):
                rf = -1

            if rf >= 0 and outcome in ("HIT", "STOP"):
                bucket_stats.setdefault(rf, {"resolved": 0, "hit": 0, "stop": 0})
                bucket_stats[rf]["resolved"] += 1
                if outcome == "HIT":
                    bucket_stats[rf]["hit"] += 1
                else:
                    bucket_stats[rf]["stop"] += 1

        avg_current_yield = (yield_sum / valid_yield_count) if valid_yield_count > 0 else 0.0
        resolved_total = hit_count + stop_count

        with st.container(border=True):
            st.markdown(f"### 🎯 K={k_factor:.1f} 기반 시스템 트레이딩 성과 (투자기간별 선후관계 기준)")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("총 스크랩 (종료 / 진행)", f"{total_evals}개", f"종료 {resolved_total} / 진행 {open_count}", delta_color="off")
            if resolved_total > 0:
                m2.metric("목표 도달률 (종료 기준)", f"{(hit_count / resolved_total) * 100:.1f}%", f"{hit_count}건 도달", delta_color="off")
                m3.metric("손절 이탈률 (종료 기준)", f"{(stop_count / resolved_total) * 100:.1f}%", f"{stop_count}건 이탈", delta_color="off")
            else:
                m2.metric("목표 도달률 (종료 기준)", "집계 대기", "종료 건 없음", delta_color="off")
                m3.metric("손절 이탈률 (종료 기준)", "집계 대기", "종료 건 없음", delta_color="off")
            m4.metric("스크랩 평균 수익률", f"{avg_current_yield:+.2f}%", f"유효 {valid_yield_count}건 기준", delta_color="off")

        st.divider()

        st.markdown("### 📊 위험 신호 개수별 실측 적중률 (종료 건 기반 자가 튜닝 인프라)")
        if not bucket_stats:
            st.info("실측 데이터를 집계할 종료 스크랩(목표 도달 또는 손절 이탈 확정 건)이 부족합니다.")
        else:
            cols_rf = st.columns(max(len(bucket_stats), 4))
            for idx, rf in enumerate(sorted(bucket_stats.keys())):
                b = bucket_stats[rf]
                if idx < len(cols_rf):
                    with cols_rf[idx]:
                        if b["resolved"] < 5:
                            st.caption(f"**위험 신호 {rf}개**<br>종료 샘플 {b['resolved']}건 누적<br>*(통계 신뢰도 구축 중, 최소 5건 필요)*", unsafe_allow_html=True)
                        else:
                            hit_rate = b["hit"] / b["resolved"] * 100
                            stop_rate = b["stop"] / b["resolved"] * 100
                            st.metric(f"위험 신호 {rf}개 (n={b['resolved']})", f"목표도달 {hit_rate:.0f}%", f"손절이탈 {stop_rate:.0f}%", delta_color="off")

        st.divider()

        col_bulk_scrap, _ = st.columns([2, 8])
        with col_bulk_scrap:
            if st.button("🗑️ 선택 항목 삭제", key="bulk_del_t6", use_container_width=True):
                if to_del := [s[0] for s in scraps if st.session_state.get(f"chk_t6_{s[0]}", False)]:
                    with db_write_lock:
                        c.execute(f"DELETE FROM scrapbook WHERE id IN ({','.join(['?']*len(to_del))})", to_del)
                        conn.commit()
                    st.rerun()

        outcome_badge_map = {
            "HIT": "🟢 목표 도달",
            "STOP": "🔴 손절 이탈",
            "OPEN": "⏳ 진행 중"
        }

        for row in scraps:
            s_id, title, s_name, ticker, s_date, analysis, m_used, saved_p, tp_s, tp_m, tp_l, bp, sl_s, sl_m, sl_l, risk_flags, s_sys_conf, s_reasons, s_horizon = row
            code = re.sub(r'[^\d]', '', ticker or "")
            price_info = price_map_scrap.get(code, {})
            current_p = price_info.get("current", 0.0)
            outcome, max_high, min_low, target_tp, target_sl, horizon_label = outcome_cache[s_id]

            col_sel_s, col_exp_s = st.columns([0.5, 9.5])
            with col_sel_s:
                st.checkbox("선택", key=f"chk_t6_{s_id}", label_visibility="collapsed")
            with col_exp_s:
                with st.expander(f"📌 [{horizon_label} | {outcome_badge_map[outcome]}] {title} ({s_name} | {ticker}) - {s_date}"):
                    m_col1, m_col2, m_col3, m_col4 = st.columns(4)

                    if saved_p and current_p > 0:
                        scrap_diff = current_p - saved_p
                        scrap_diff_pct = (scrap_diff / saved_p) * 100
                        m_col1.metric("저장 당시 주가", f"{saved_p:,.0f}원", delta=f"스크랩 누적 {scrap_diff:+,.0f}원 ({scrap_diff_pct:+.2f}%)")
                    else:
                        m_col1.metric("저장 당시 주가", f"{saved_p:,.0f}원" if saved_p else "정보 없음")

                    if current_p > 0:
                        daily_diff = price_info.get("diff", 0.0)
                        daily_diff_pct = price_info.get("diff_pct", 0.0)
                        m_col2.metric("실시간 현재가", f"{current_p:,.0f}원", delta=f"전일 대비 {daily_diff:+,.0f}원 ({daily_diff_pct:+.2f}%)")
                    else:
                        m_col2.metric("실시간 현재가", "조회 실패")

                    m_col3.markdown(f"**손절가 라인 (기준: {horizon_label})**<br>단기: <span style='color:red;'>{sl_s:,.0f}</span><br>중기: <span style='color:red;'>{sl_m:,.0f}</span><br>장기: <span style='color:red;'>{sl_l:,.0f}</span>", unsafe_allow_html=True)
                    m_col4.markdown(f"**목표가 밴드 (기준: {horizon_label})**<br>단기: {tp_s:,.0f}<br>중기: {tp_m:,.0f}<br>장기: {tp_l:,.0f}", unsafe_allow_html=True)

                    if s_sys_conf is not None and s_sys_conf > 0:
                        st.info(f"**🧮 파이썬 산출 시스템 신뢰도: {s_sys_conf}%**\n\n*(감점 사유: {s_reasons if s_reasons else '없음'})*")

                    if "고평가 국면" in (s_reasons or ""):
                        st.warning("⚠️ 시스템 로그 (저장 시점 기준): 해당 분석 스크랩 당시 상대/절대 가치 모두 '고평가 국면'에 위치해 있었습니다.")

                    if tp_m > tp_l and tp_l > 0:
                        st.warning("⚠️ 시스템 로그 (저장 시점 기준): 해당 분석 스크랩 당시 '중기 가치 > 장기 RIM 가치' 역전 플래그 상태였습니다.")
                    if tp_s > tp_m and tp_m > 0:
                        st.warning("⚠️ 시스템 로그 (저장 시점 기준): 해당 분석 스크랩 당시 '단기 가치 > 중기 가치' 역전 플래그 상태였습니다.")

                    if current_p > 0 and target_tp > 0:
                        pct_target = (current_p / target_tp) * 100
                        st.progress(min(int(pct_target), 100), text=f"{horizon_label} 목표가({target_tp:,.0f}원) 대비 진행률: **{pct_target:.1f}%**")
                        if outcome == "STOP":
                            st.error(f"⚠️ **{horizon_label} 손절선({target_sl:,.0f}원) 선행 이탈 확정!** 현재 반등 여부와 무관하게 시스템 룰상 손절 종료 건으로 집계됩니다.")
                        elif outcome == "HIT":
                            st.success(f"✅ **{horizon_label} 목표가({target_tp:,.0f}원) 선행 도달 확정!**")
                        elif current_p <= target_sl and target_sl > 0:
                            st.error(f"⚠️ **{horizon_label} 손절선({target_sl:,.0f}원) 이탈 진행 중!** 기계적 규칙에 의거해 청산을 고려하십시오.")

                    st.markdown("---")
                    st.write(analysis)

                    if st.button("개별 삭제", key=f"del_t6_{s_id}", use_container_width=True):
                        with db_write_lock:
                            c.execute("DELETE FROM scrapbook WHERE id=?", (s_id,))
                            conn.commit()
                        st.rerun()
    else:
        st.info("저장된 분석 리포트가 없습니다.")
