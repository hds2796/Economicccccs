"""탭 7 · 매매일지 & AI 복기 — 매매 기록 정리, AI 의견 괴리 분석, 노션 저장."""
import re

import streamlit as st

from config import FAST_MODEL_NAME, NOTION_TOKEN, NOTION_TRADING_DB_ID, db_write_lock, now_kst
from services import storage
from services.ai_advisor import (
    build_trade_refine_prompt,
    call_gemini_with_fallback,
    extract_ai_reason_from_report,
    map_report_opinion_to_trade,
    opinion_bucket,
    parse_json_object,
)
from services.market_data import search_stock_code
from services.storage import (
    _notion_block_bullet,
    _notion_block_heading,
    _notion_block_paragraph,
    _notion_rt,
    create_notion_trade_page,
    ensure_trade_journal_table,
)


# =======================================================
# [Tab 7] 매매일지 & AI 복기 — 상수
# =======================================================
T7_TRADE_TYPES = ["매수", "익절", "손절", "부분 매도", "비중 확대"]
T7_MY_OPINIONS = ["매수/보유", "관망", "비중축소/매도"]
T7_AI_OPINIONS = ["적극매수/비중확대", "유지/관망", "비중축소/매도"]
T7_MATCH_LABELS = ["일치", "괴리 (AI 판단 승)", "괴리 (내 판단 승)", "괴리 (검증 중)"]


def render(ctx):
    c, conn = storage.c, storage.conn
    current_user = ctx.current_user

    st.subheader("📔 매매일지 & AI 의견 괴리 복기")
    st.caption("내 매매 기록을 논리적인 문장으로 정리하고, AI 진단과 내 판단이 갈린 지점을 복기해 노션 매매일지에 쌓아 둡니다.")

    ensure_trade_journal_table()

    c.execute(
        "SELECT stock_name, ticker, is_owned, avg_price, quantity, report_text, tp_s, tp_m, tp_l, sl_s, sl_m, sl_l, system_confidence, reasons_str "
        "FROM portfolio WHERE user_id = ? ORDER BY id DESC",
        (current_user,),
    )
    t7_rows = c.fetchall()
    t7_label_map = {}
    t7_labels = ["직접 입력 (새 기록)"]
    for row in t7_rows:
        row_code = re.sub(r"\D", "", row[1] or "")
        lbl = str(row[0]) + (f" ({row_code})" if row_code else "")
        if lbl in t7_label_map:
            continue
        t7_label_map[lbl] = row
        t7_labels.append(lbl)

    st.markdown("##### 1️⃣ 종목 선택 및 매매 정보")
    t7_pick = st.selectbox(
        "관심종목 진단에서 종목·AI 의견 불러오기",
        t7_labels,
        key="t7_pick",
        help="'관심종목 진단' 탭에서 진단을 실행해 둔 종목이면 AI 투자의견과 근거가 자동으로 채워집니다.",
    )

    t7_defaults = {
        "t7_stock_name": "",
        "t7_stock_code": "",
        "t7_auto_name": "",
        "t7_auto_code": "",
        "t7_auto_matched_name": "",
        "t7_auto_lookup_failed": False,
        "t7_code_manual": False,
        "t7_avg_price": 0.0,
        "t7_exit_price": 0.0,
        "t7_qty": 0,
        "t7_my_reason_raw": "",
        "t7_ai_reason_raw": "",
        "t7_refined_my": "",
        "t7_refined_ai": "",
        "t7_divergence": "",
        "t7_my_opinion": T7_MY_OPINIONS[0],
        "t7_ai_opinion": T7_AI_OPINIONS[1],
        "t7_trade_type": T7_TRADE_TYPES[0],
        "t7_trade_date": now_kst().date(),
    }
    for _k, _v in t7_defaults.items():
        if _k not in st.session_state:
            st.session_state[_k] = _v

    if t7_pick != t7_labels[0] and st.session_state.get("t7_loaded_pick") != t7_pick:
        _row = t7_label_map[t7_pick]
        _row_code = re.sub(r"\D", "", _row[1] or "")
        st.session_state["t7_stock_name"] = str(_row[0] or "")
        st.session_state["t7_stock_code"] = _row_code
        # 이미 코드가 있는 관심종목은 그 코드를 그대로 유지(자동 조회로 덮어쓰지 않음). 코드가 비어 있으면 자동 조회 대상.
        st.session_state["t7_auto_name"] = str(_row[0] or "").strip() if _row_code else ""
        st.session_state["t7_auto_code"] = _row_code
        st.session_state["t7_auto_matched_name"] = str(_row[0] or "").strip() if _row_code else ""
        st.session_state["t7_auto_lookup_failed"] = False
        st.session_state["t7_code_manual"] = False
        if _row[2] and _row[3]:
            st.session_state["t7_avg_price"] = float(_row[3])
        if _row[2] and _row[4]:
            st.session_state["t7_qty"] = int(_row[4])
        st.session_state["t7_ai_reason_raw"] = extract_ai_reason_from_report(
            _row[5], _row[6], _row[7], _row[8], _row[9], _row[10], _row[11], _row[12], _row[13]
        )
        _mapped_op = map_report_opinion_to_trade(_row[5]) if _row[5] else ""
        if _mapped_op in T7_AI_OPINIONS:
            st.session_state["t7_ai_opinion"] = _mapped_op
        st.session_state["t7_loaded_pick"] = t7_pick

    fc1, fc2, fc3 = st.columns([2.2, 1.3, 1.3])
    with fc1:
        stock_name = st.text_input("종목명", key="t7_stock_name", placeholder="예: 우리금융지주")

    # ── 종목명 → 종목코드 자동 조회 ──
    # 종목명이 바뀌었고 사용자가 종목코드를 직접 고친 적이 없으면 네이버 증권 자동완성(1일 캐시)으로
    # 종목코드를 채운다. 관심종목 불러오기로 이미 코드가 있으면 건드리지 않고, 못 찾아도 수동 입력을 막지 않는다.
    _t7_name_now = (stock_name or "").strip()
    _t7_code_state = re.sub(r"\D", "", str(st.session_state.get("t7_stock_code") or ""))
    _t7_prev_auto_code = str(st.session_state.get("t7_auto_code") or "")
    _t7_prev_auto_name = str(st.session_state.get("t7_auto_name") or "")

    # 종목코드 칸이 비어 있지 않고 자동 입력값과 다르면 사용자가 직접 고친 것으로 간주
    if _t7_code_state and _t7_code_state != _t7_prev_auto_code:
        st.session_state["t7_code_manual"] = True
    elif not _t7_code_state:
        st.session_state["t7_code_manual"] = False
    _t7_code_manual = bool(st.session_state.get("t7_code_manual"))

    if _t7_name_now != _t7_prev_auto_name:
        if not _t7_name_now:
            # 종목명을 지우면 자동으로 채워 둔 코드도 함께 비운다(직접 입력한 코드는 유지)
            if _t7_prev_auto_code and _t7_code_state == _t7_prev_auto_code:
                st.session_state["t7_stock_code"] = ""
            st.session_state["t7_auto_code"] = ""
            st.session_state["t7_auto_name"] = ""
            st.session_state["t7_auto_matched_name"] = ""
            st.session_state["t7_auto_lookup_failed"] = False
        elif not _t7_code_manual:
            _looked_code, _looked_name = search_stock_code(_t7_name_now)
            _looked_code = re.sub(r"\D", "", _looked_code or "")
            if _looked_code:
                st.session_state["t7_stock_code"] = _looked_code
                st.session_state["t7_auto_code"] = _looked_code
                st.session_state["t7_auto_name"] = _t7_name_now
                st.session_state["t7_auto_matched_name"] = str(_looked_name or "")
                st.session_state["t7_auto_lookup_failed"] = False
            else:
                # 못 찾음: 이전 자동 입력값이면 지우고(직접 입력 코드는 유지) 오류 없이 수동 입력 안내
                if _t7_prev_auto_code and _t7_code_state == _t7_prev_auto_code:
                    st.session_state["t7_stock_code"] = ""
                st.session_state["t7_auto_code"] = ""
                st.session_state["t7_auto_name"] = _t7_name_now
                st.session_state["t7_auto_matched_name"] = ""
                st.session_state["t7_auto_lookup_failed"] = True
        else:
            # 직접 입력한 코드는 유지하되 같은 종목명으로 다시 조회하지 않도록 기준만 갱신
            st.session_state["t7_auto_name"] = _t7_name_now

    with fc2:
        stock_code = st.text_input("종목코드 (선택)", key="t7_stock_code", placeholder="316140")
    with fc3:
        trade_date = st.date_input("거래일", key="t7_trade_date")

    if _t7_code_manual:
        st.caption("✏️ 종목코드를 직접 입력했습니다. 종목명을 바꿔도 입력한 코드를 유지합니다.")
    elif (stock_code or "").strip() and (stock_name or "").strip():
        _t7_matched = str(st.session_state.get("t7_auto_matched_name") or "").strip()
        if _t7_matched and _t7_matched != (stock_name or "").strip():
            st.caption(f"🔎 '{stock_name.strip()}' → `{stock_code}` ({_t7_matched}) 자동 입력됨 · 다른 종목이면 종목코드를 직접 수정하세요.")
        else:
            st.caption(f"🔎 '{stock_name.strip()}' → `{stock_code}` 자동 입력됨")
    elif (stock_name or "").strip():
        if st.session_state.get("t7_auto_lookup_failed"):
            st.caption("종목코드를 자동으로 찾지 못했습니다. 종목코드 칸에 직접 입력해 주세요.")

    tc1, tc2 = st.columns([1.2, 3.8])
    with tc1:
        trade_type = st.selectbox("매매 구분", T7_TRADE_TYPES, key="t7_trade_type")

    pr1, pr2, pr3 = st.columns(3)
    with pr1:
        avg_price = st.number_input("진입 평단 (원)", key="t7_avg_price", min_value=0.0, step=100.0, format="%.2f")
    with pr2:
        exit_price = st.number_input("청산/체결 단가 (원)", key="t7_exit_price", min_value=0.0, step=100.0, format="%.2f")
    with pr3:
        qty = st.number_input("수량 (주)", key="t7_qty", min_value=0, step=1)

    calc_ok = float(avg_price) > 0 and float(exit_price) > 0
    calc_pct = ((float(exit_price) - float(avg_price)) / float(avg_price) * 100.0) if calc_ok else 0.0
    calc_pnl = (float(exit_price) - float(avg_price)) * float(qty) if calc_ok else 0.0

    manual_math = st.checkbox("수익률·실현 손익 직접 입력 (자동 계산값 덮어쓰기)", value=False, key="t7_manual_math")
    if manual_math:
        om1, om2 = st.columns(2)
        with om1:
            ret_pct = st.number_input("수익률 (%)", key="t7_ret_pct", step=0.1, format="%.2f")
        with om2:
            pnl = st.number_input("실현 손익 (원)", key="t7_pnl", step=1000.0, format="%.0f")
    else:
        st.session_state["t7_ret_pct"] = round(calc_pct, 2)
        st.session_state["t7_pnl"] = round(calc_pnl, 0)
        ret_pct, pnl = round(calc_pct, 2), round(calc_pnl, 0)
        mm1, mm2 = st.columns(2)
        mm1.metric("수익률 (자동 계산)", f"{calc_pct:+.2f}%")
        mm2.metric("실현 손익 (자동 계산)", f"{calc_pnl:+,.0f}원")
        if not calc_ok:
            st.caption("진입 평단과 체결 단가를 모두 넣어야 수익률·실현 손익이 계산됩니다. (단순 매수 기록이면 0으로 저장됩니다)")

    st.divider()
    st.markdown("##### 2️⃣ 내 판단 vs AI 판단")
    oc1, oc2 = st.columns(2)
    with oc1:
        my_opinion = st.selectbox("내 의견", T7_MY_OPINIONS, key="t7_my_opinion")
    with oc2:
        ai_opinion = st.selectbox("AI 의견", T7_AI_OPINIONS, key="t7_ai_opinion")

    my_reason_raw = st.text_area(
        "내 매매 이유 (대충 메모해도 됩니다)",
        key="t7_my_reason_raw",
        height=110,
        placeholder="예: 실적이 계속 좋아지고 배당도 나오는데 주가가 안 올라서 추가로 담음",
    )
    ai_reason_raw = st.text_area(
        "AI 제시 매매 이유 (관심종목 진단에서 자동 연동, 직접 수정 가능)",
        key="t7_ai_reason_raw",
        height=150,
    )

    auto_match_label = "일치" if opinion_bucket(my_opinion) == opinion_bucket(ai_opinion) else "괴리 (검증 중)"
    auto_match = st.checkbox("의견 일치 여부 자동 판정", value=True, key="t7_match_auto")
    if auto_match and st.session_state.get("t7_match_label") != auto_match_label:
        st.session_state["t7_match_label"] = auto_match_label
    if "t7_match_label" not in st.session_state:
        st.session_state["t7_match_label"] = auto_match_label
    match_label = st.selectbox("의견 일치 여부", T7_MATCH_LABELS, key="t7_match_label")

    st.divider()
    st.markdown("##### 3️⃣ AI 정리 & 괴리 분석")
    col_ai_btn, col_ai_note = st.columns([2.4, 7.6])
    with col_ai_btn:
        refine_clicked = st.button("🤖 AI 다듬기 & 괴리 분석 생성", key="t7_ai_refine", type="primary", use_container_width=True)
    with col_ai_note:
        st.caption(f"모델: `{FAST_MODEL_NAME}` · 내 메모를 리포트 수준 문장으로 다듬고, 괴리·손익 원인을 냉철하게 사후 분석합니다.")

    if refine_clicked:
        if not (my_reason_raw.strip() or ai_reason_raw.strip()):
            st.warning("내 매매 이유나 AI 제시 매매 이유 중 최소 하나는 적어 주세요.")
        else:

            refine_prompt = build_trade_refine_prompt(
                stock_name, stock_code, trade_date, trade_type, avg_price, exit_price, qty,
                ret_pct, pnl, my_opinion, ai_opinion, match_label, my_reason_raw, ai_reason_raw,
            )
            with st.spinner(f"{FAST_MODEL_NAME} 모델로 매매 이유 정리 및 괴리 분석 중..."):
                raw_res = call_gemini_with_fallback(refine_prompt, model=FAST_MODEL_NAME)

            if raw_res.startswith("최종 실패") or raw_res.startswith("API 호출 대기 시간 초과"):
                st.session_state["t7_ai_notice"] = "❌ AI 호출 실패: " + raw_res[:300]
            else:
                parsed_res = parse_json_object(raw_res)
                if parsed_res and any(parsed_res.get(k) for k in ("refined_my_reason", "refined_ai_reason", "divergence_analysis")):
                    st.session_state["t7_refined_my"] = str(parsed_res.get("refined_my_reason") or my_reason_raw)
                    st.session_state["t7_refined_ai"] = str(parsed_res.get("refined_ai_reason") or ai_reason_raw)
                    st.session_state["t7_divergence"] = str(parsed_res.get("divergence_analysis") or "")
                    st.session_state["t7_ai_notice"] = "✅ AI 정리·분석을 생성했습니다. 아래에서 직접 고친 뒤 노션에 저장하세요."
                else:
                    st.session_state["t7_refined_my"] = my_reason_raw
                    st.session_state["t7_refined_ai"] = ai_reason_raw
                    st.session_state["t7_divergence"] = raw_res
                    st.session_state["t7_ai_notice"] = "⚠️ 구조화(JSON) 파싱에 실패해 모델 원문을 '괴리·손익 사후 분석'에 넣었습니다. 필요하면 직접 다듬어 주세요."

    if st.session_state.get("t7_ai_notice"):
        st.info(st.session_state["t7_ai_notice"])

    st.markdown("##### ✍️ 저장 전 검토 (자유롭게 수정)")
    refined_my = st.text_area("다듬어진 내 매매 이유", key="t7_refined_my", height=130, placeholder="🤖 버튼을 누르면 여기에 정리된 문장이 채워집니다.")
    refined_ai = st.text_area("다듬어진 AI 제시 매매 이유", key="t7_refined_ai", height=130)
    divergence = st.text_area("괴리·손익 사후 분석", key="t7_divergence", height=210)

    st.divider()
    st.markdown("##### 4️⃣ 노션 매매일지 저장")

    manual_token_val = ""
    if not NOTION_TOKEN:
        with st.expander("🔐 노션 연동 1회 설정 (NOTION_TOKEN이 없습니다)", expanded=True):
            st.markdown(
                "1. [notion.so/my-integrations](https://www.notion.so/my-integrations) → **New integration** → 이름(예: 매매일지) → Internal → 저장\n"
                "2. 생성된 **Internal Integration Secret**(`ntn_...` 또는 `secret_...`) 복사\n"
                "3. 노션의 `📊 매매일지 & AI 의견 괴리 복기` 데이터베이스에서 우측 상단 `⋯` → **Connections** → 방금 만든 통합 추가\n"
                "4. Streamlit Cloud → 이 앱 → `Settings` → `Secrets`에 아래 두 줄을 추가하고 저장(앱이 자동 재시작됩니다)"
            )
            st.code(
                'NOTION_TOKEN = "ntn_여기에_복사한_토큰"\nNOTION_TRADING_DB_ID = "43a9b887-52e2-81af-bb9b-eb80e5fb9721"',
                language="toml",
            )
            manual_token_val = st.text_input(
                "지금 바로 테스트하려면 토큰을 임시로 붙여넣기 (이 브라우저 세션에만 유지)",
                type="password",
                key="t7_manual_token",
            )

    active_token = (NOTION_TOKEN or (manual_token_val or "").strip()).strip()
    if active_token:
        st.caption(f"대상 노션 DB: `{NOTION_TRADING_DB_ID}` · 매매일지 & AI 의견 괴리 복기")
    else:
        st.caption("⚠️ 토큰이 없어 노션 저장이 비활성 상태입니다. 위 설정 안내를 따라 주세요.")

    if st.button("📤 노션 매매일지에 자동 저장", key="t7_notion_save", type="primary"):
        final_name = (stock_name or "").strip()
        final_code = re.sub(r"\D", "", stock_code or "")
        if not active_token:
            st.error("❌ 노션 토큰(NOTION_TOKEN)이 설정되지 않았습니다. 위 설정 안내를 따라 주세요.")
        elif not final_name:
            st.error("❌ 종목명을 입력해 주세요.")
        else:
            if not final_code:
                looked_code, _looked_name = search_stock_code(final_name)
                final_code = re.sub(r"\D", "", looked_code or "")
            title_txt = final_name + (" (" + final_code + ")" if final_code else "")
            final_my_reason = (refined_my or "").strip() or (my_reason_raw or "").strip()
            final_ai_reason = (refined_ai or "").strip() or (ai_reason_raw or "").strip()

            notion_props = {
                "종목명 (코드)": {"title": _notion_rt(title_txt)},
                "거래일": {"date": {"start": trade_date.isoformat()}},
                "매매 구분": {"select": {"name": trade_type}},
                "체결 단가(원)": {"number": float(exit_price)},
                "수량(주)": {"number": float(qty)},
                "수익률(%)": {"number": round(float(ret_pct), 2)},
                "실현 손익(원)": {"number": round(float(pnl), 0)},
                "내 의견": {"select": {"name": my_opinion}},
                "AI 의견": {"select": {"name": ai_opinion}},
                "의견 일치 여부": {"select": {"name": match_label}},
                "내 매매 이유": {"rich_text": _notion_rt(final_my_reason)},
                "AI 제시 매매 이유": {"rich_text": _notion_rt(final_ai_reason)},
                "괴리·손익 사후 분석": {"rich_text": _notion_rt(divergence)},
            }

            notion_children = [
                _notion_block_heading(title_txt + " 매매 기록", 2),
                _notion_block_bullet(f"진입 평단: {float(avg_price):,.0f}원"),
                _notion_block_bullet(f"청산·체결 단가: {float(exit_price):,.0f}원"),
                _notion_block_bullet(f"수량: {int(qty):,}주"),
                _notion_block_bullet(f"수익률: {float(ret_pct):+.2f}%"),
                _notion_block_bullet(f"실현 손익: {float(pnl):+,.0f}원"),
                _notion_block_bullet(f"의견: 내 판단 '{my_opinion}' vs AI '{ai_opinion}' → {match_label}"),
            ]
            if (divergence or "").strip():
                notion_children.append(_notion_block_heading("괴리·손익 사후 분석 요약", 3))
                notion_children.append(_notion_block_paragraph(divergence))

            with st.spinner("노션 매매일지에 저장 중..."):
                page_url, page_id, page_err = create_notion_trade_page(active_token, notion_props, notion_children)

            if page_err:
                st.error("❌ 노션 저장 실패: " + page_err)
                if "401" in page_err or "unauthorized" in page_err.lower():
                    st.caption("토큰이 만료·오타이거나 통합이 이 데이터베이스에 연결되지 않았을 수 있습니다. 'Connections'에 통합을 추가했는지 확인해 주세요.")
                elif "404" in page_err:
                    st.caption("데이터베이스 ID를 찾지 못했습니다. NOTION_TRADING_DB_ID 값과 통합 연결 여부를 확인해 주세요.")
                elif "400" in page_err:
                    st.caption("속성명·타입이 데이터베이스 스키마와 다를 수 있습니다. 속성명을 그대로 두었는지 확인해 주세요.")
            else:
                st.success("✅ 노션 매매일지에 저장했습니다.")
                st.markdown(f"**🔗 [노션 페이지 열기]({page_url})**")
                st.code(page_url, language=None)
                try:
                    with db_write_lock:
                        c.execute(
                            "INSERT INTO trade_journal (user_id, stock_name, ticker, trade_date, trade_type, entry_price, exit_price, qty, ret_pct, pnl, my_opinion, ai_opinion, match_label, notion_url, saved_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                current_user, title_txt, final_code, trade_date.isoformat(), trade_type,
                                float(avg_price), float(exit_price), float(qty), float(ret_pct), float(pnl),
                                my_opinion, ai_opinion, match_label, page_url, now_kst().strftime("%Y-%m-%d %H:%M"),
                            ),
                        )
                        conn.commit()
                except Exception as log_ex:
                    st.caption(f"(로컬 이력 기록은 실패했습니다: {log_ex})")

    with st.expander("📚 최근 노션 저장 기록 (이 앱 기준 최근 10건)", expanded=False):
        try:
            c.execute(
                "SELECT stock_name, trade_date, trade_type, ret_pct, pnl, notion_url, saved_at FROM trade_journal WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                (current_user,),
            )
            t7_logs = c.fetchall()
        except Exception:
            t7_logs = []
        if not t7_logs:
            st.caption("아직 저장 기록이 없습니다.")
        else:
            for lg in t7_logs:
                sm, sd, stype, sret, spnl, surl, sat = lg
                ret_txt = f"{float(sret):+.2f}%" if sret is not None else "-"
                pnl_txt = f"{float(spnl):+,.0f}원" if spnl is not None else "-"
                if surl:
                    st.markdown(f"- [{sm} · {sd} · {stype}]({surl}) — 수익률 {ret_txt} · 손익 {pnl_txt}")
                else:
                    st.markdown(f"- {sm} · {sd} · {stype} — 수익률 {ret_txt} · 손익 {pnl_txt}")
