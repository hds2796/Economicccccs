"""관심종목 진단 스냅샷 저장·조회와 매매일지용 AI 진단 요약 자동 생성.

- portfolio 테이블에 ai_summary / ai_opinion / ai_reason / diagnosis_at 컬럼을 추가하고
  portfolio_diagnosis_history 테이블에 진단 이력을 쌓는다.
  (ALTER TABLE / CREATE TABLE IF NOT EXISTS만 사용하므로 구버전 SQLite·드라이브 백업과 호환)
- 매매일지(Tab 7)에서 매수·매도 시점에 저장된 진단을 자동으로 불러오고,
  없거나 오래됐으면 최신 데이터로 AI 진단 요약을 즉석 생성해 반영한다.
"""
import re
from datetime import datetime

import streamlit as st

from config import FAST_MODEL_NAME, db_write_lock, now_kst, warn_silent
from services.ai_advisor import (
    call_gemini_with_fallback,
    extract_ai_reason_from_report,
    opinion_bucket,
    parse_json_object,
)

DIAGNOSIS_FRESH_HOURS = 24
_schema_ready = False


# =======================================================
# 스키마 보장 (구버전 DB·드라이브 복구 호환)
# =======================================================
def ensure_schema():
    """진단 이력 테이블과 portfolio 요약 컬럼이 없으면 만든다."""
    global _schema_ready
    if _schema_ready:
        return
    try:
        from services import storage

        c, conn = storage.c, storage.conn
        if c is None or conn is None:
            return
        with db_write_lock:
            c.execute(
                """CREATE TABLE IF NOT EXISTS portfolio_diagnosis_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT,
                    portfolio_id INTEGER,
                    stock_name TEXT,
                    ticker TEXT,
                    eval_horizon TEXT,
                    ai_opinion TEXT,
                    ai_summary TEXT,
                    ai_reason TEXT,
                    report_text TEXT,
                    tp_m REAL DEFAULT 0.0,
                    sl_m REAL DEFAULT 0.0,
                    system_confidence INTEGER DEFAULT 0,
                    reasons_str TEXT,
                    model_used TEXT,
                    diagnosed_at TEXT
                )"""
            )
            existing = {r[1] for r in c.execute("PRAGMA table_info(portfolio)").fetchall()}
            for col, dtype in (
                ("ai_summary", "TEXT"),
                ("ai_opinion", "TEXT"),
                ("ai_reason", "TEXT"),
                ("diagnosis_at", "TEXT"),
            ):
                if col not in existing:
                    c.execute(f"ALTER TABLE portfolio ADD COLUMN {col} {dtype}")
            conn.commit()
        _schema_ready = True
    except Exception as exc:
        warn_silent("진단 이력 스키마 보장 실패", exc)


# =======================================================
# 리포트 파싱 · 문장 구성
# =======================================================
def parse_diagnosis_fields(report_text):
    """진단 리포트 원문에서 투자의견(첫 항목)·한 줄 요약·국면 진단을 뽑는다."""
    clean = str(report_text or "").replace("*", "")
    out = {"opinion": "", "summary": "", "quadrant": ""}
    if not clean.strip():
        return out
    op_match = re.search(r"투자의견:\s*\[?([^\]\n]+)\]?", clean)
    if op_match:
        out["opinion"] = re.split(r"[/,|]", op_match.group(1).strip().strip("[]"))[0].strip()
    sum_match = re.search(r"한\s*줄\s*요약:\s*(.+)", clean)
    if sum_match:
        out["summary"] = sum_match.group(1).strip()
    quad_match = re.search(r"4분면 및 3x3 진단:\s*(.+)", clean)
    if quad_match:
        out["quadrant"] = quad_match.group(1).strip()
    return out


def build_reason_from_report(report_text, tp_m=0.0, sl_m=0.0, system_confidence=0, reasons_str=""):
    """진단 리포트 원문 → 매매일지 'AI 제시 매매 이유' 문장(기존 추출 로직 재사용)."""
    if not report_text:
        return ""
    return extract_ai_reason_from_report(
        report_text,
        None,
        tp_m if tp_m else None,
        None,
        None,
        sl_m if sl_m else None,
        None,
        system_confidence if system_confidence is not None else 0,
        reasons_str or "",
    )


def build_report_text_from_summary(stock_name, ticker, current, tp_m, sl_m, quadrant, opinion,
                                   one_line, key_reasons, risks, horizon_label="중기"):
    """즉석 요약 결과를 관심종목 진단 리포트와 같은 형식의 텍스트로 만든다."""
    lines = [
        f"[{stock_name} ({ticker}) 즉석 AI 진단 요약 · {horizon_label}]",
        f"**🎯 투자의견: [{opinion or '요약 미생성'}]**",
        f"- **현재가:** {float(current or 0):,.0f}원",
        f"- **목표가:** [{horizon_label} 목표가 {float(tp_m or 0):,.0f}원]",
        f"- **시스템 손절가:** [{horizon_label} 손절가 {float(sl_m or 0):,.0f}원]",
        f"- **💡 4분면 및 3x3 진단:** {quadrant or '-'}",
        f"- **한 줄 요약:** {one_line or '-'}",
    ]
    if key_reasons:
        lines.append("")
        lines.append("**주요 근거**")
        lines.extend(f"- {r}" for r in key_reasons)
    if risks:
        lines.append("")
        lines.append("**리스크**")
        lines.extend(f"- {r}" for r in risks)
    return "\n".join(lines)


def compose_ai_reason(opinion, one_line, quadrant, key_reasons, risks, tp_m, sl_m,
                      system_confidence=0, reasons_str=""):
    """즉석 요약 결과를 Tab 7 'AI 제시 매매 이유' 문장으로 조립한다."""
    lines = []
    if opinion:
        lines.append("AI 투자의견: " + str(opinion).strip())
    if one_line:
        lines.append("핵심 근거: " + str(one_line).strip())
    if quadrant:
        lines.append("국면 진단: " + str(quadrant).strip())
    if key_reasons:
        lines.append("주요 근거:")
        lines.extend("· " + str(r).strip() for r in key_reasons[:4] if str(r).strip())
    if risks:
        lines.append("리스크:")
        lines.extend("· " + str(r).strip() for r in risks[:3] if str(r).strip())
    band = []
    if tp_m:
        band.append("중기 목표가 " + f"{float(tp_m):,.0f}원")
    if sl_m:
        band.append("중기 손절선 " + f"{float(sl_m):,.0f}원")
    if band:
        lines.append("시스템 밴드: " + " / ".join(band))
    if system_confidence is not None and system_confidence > 0:
        reason_tail = str(reasons_str or "")
        if len(reason_tail) > 200:
            reason_tail = reason_tail[:200] + "..."
        lines.append(
            f"파이썬 산출 시스템 신뢰도: {system_confidence}%"
            + (" (감점 사유: " + reason_tail + ")" if reason_tail else "")
        )
    return "\n".join(lines)


# =======================================================
# 저장 · 조회
# =======================================================
def _parse_kst(text):
    s = str(text or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _age_hours(diagnosed_at):
    dt = _parse_kst(diagnosed_at)
    if dt is None:
        return None
    return (now_kst().replace(tzinfo=None) - dt).total_seconds() / 3600.0


def record_diagnosis(user_id, stock_name, ticker, report_text="", tp_m=0.0, sl_m=0.0,
                     system_confidence=0, reasons_str="", model_used="", diagnosed_at="",
                     eval_horizon="", portfolio_id=None, ai_opinion="", ai_summary="", ai_reason=""):
    """진단 스냅샷을 portfolio 요약 컬럼과 진단 이력 테이블에 저장한다."""
    ensure_schema()
    try:
        from services import storage

        c, conn = storage.c, storage.conn
    except Exception as exc:
        warn_silent("진단 스냅샷 저장 준비 실패", exc)
        return False

    code = re.sub(r"\D", "", str(ticker or ""))
    name = str(stock_name or "").strip()
    diagnosed_at = str(diagnosed_at or "").strip() or now_kst().strftime("%Y-%m-%d %H:%M")
    fields = parse_diagnosis_fields(report_text)
    op = str(ai_opinion or "").strip() or fields["opinion"]
    sm = str(ai_summary or "").strip() or fields["summary"]
    rs = str(ai_reason or "").strip() or build_reason_from_report(
        report_text, tp_m, sl_m, system_confidence, reasons_str
    )

    with db_write_lock:
        try:
            if portfolio_id is not None:
                c.execute("SELECT user_id, stock_name, ticker FROM portfolio WHERE id = ?", (portfolio_id,))
                prow = c.fetchone()
                if prow:
                    user_id = user_id or prow[0] or ""
                    name = name or str(prow[1] or "")
                    code = code or re.sub(r"\D", "", str(prow[2] or ""))
            else:
                if user_id and (code or name):
                    c.execute(
                        "SELECT id FROM portfolio WHERE user_id = ? AND ((? != '' AND ticker = ?) OR (? != '' AND stock_name = ?)) "
                        "ORDER BY id DESC LIMIT 1",
                        (user_id, code, code, name, name),
                    )
                    hit = c.fetchone()
                    if hit:
                        portfolio_id = hit[0]

            if portfolio_id is not None:
                c.execute(
                    "UPDATE portfolio SET ai_summary=?, ai_opinion=?, ai_reason=?, diagnosis_at=? WHERE id=?",
                    (sm, op, rs, diagnosed_at, portfolio_id),
                )

            c.execute(
                "INSERT INTO portfolio_diagnosis_history "
                "(user_id, portfolio_id, stock_name, ticker, eval_horizon, ai_opinion, ai_summary, ai_reason, "
                " report_text, tp_m, sl_m, system_confidence, reasons_str, model_used, diagnosed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    user_id or "", portfolio_id, name, code, str(eval_horizon or ""), op, sm, rs,
                    str(report_text or ""), float(tp_m or 0), float(sl_m or 0), int(system_confidence or 0),
                    str(reasons_str or ""), str(model_used or ""), diagnosed_at,
                ),
            )
            conn.commit()
        except Exception as exc:
            warn_silent("진단 스냅샷 저장 실패", exc)
            try:
                conn.rollback()
            except Exception:
                pass
            return False
    return True


def _candidate_from_portfolio(row, fresh_hours):
    (p_id, stock_name, ticker, report_text, tp_m, sl_m, sys_conf, reasons_str, model_used,
     report_time, ai_summary, ai_opinion, ai_reason, diagnosis_at) = row
    content_check = (report_text or "").strip() or (ai_summary or "").strip() or (ai_reason or "").strip()
    if not content_check:
        return None
    fields = parse_diagnosis_fields(report_text)
    op = str(ai_opinion or "").strip() or fields["opinion"]
    sm = str(ai_summary or "").strip() or fields["summary"]
    rs = str(ai_reason or "").strip() or build_reason_from_report(
        report_text, tp_m or 0, sl_m or 0, sys_conf or 0, reasons_str or ""
    )
    when = str(diagnosis_at or "").strip() or str(report_time or "").strip()
    age = _age_hours(when)
    return {
        "source": "portfolio",
        "portfolio_id": p_id,
        "stock_name": str(stock_name or ""),
        "ticker": re.sub(r"\D", "", str(ticker or "")),
        "report_text": str(report_text or ""),
        "tp_m": float(tp_m or 0),
        "sl_m": float(sl_m or 0),
        "system_confidence": int(sys_conf or 0),
        "reasons_str": str(reasons_str or ""),
        "model_used": str(model_used or ""),
        "diagnosed_at": when,
        "ai_summary": sm,
        "ai_opinion": op,
        "ai_reason": rs,
        "age_hours": age,
        "stale": (age is None) or (age > fresh_hours),
        "ai_generated": True,
    }


def _candidate_from_history(row, fresh_hours):
    (p_id, stock_name, ticker, eval_horizon, ai_opinion, ai_summary, ai_reason, report_text,
     tp_m, sl_m, sys_conf, reasons_str, model_used, diagnosed_at) = row
    content_check = (report_text or "").strip() or (ai_summary or "").strip() or (ai_reason or "").strip()
    if not content_check:
        return None
    fields = parse_diagnosis_fields(report_text)
    op = str(ai_opinion or "").strip() or fields["opinion"]
    sm = str(ai_summary or "").strip() or fields["summary"]
    rs = str(ai_reason or "").strip() or build_reason_from_report(
        report_text, tp_m or 0, sl_m or 0, sys_conf or 0, reasons_str or ""
    )
    when = str(diagnosed_at or "").strip()
    age = _age_hours(when)
    return {
        "source": "history",
        "portfolio_id": p_id,
        "stock_name": str(stock_name or ""),
        "ticker": re.sub(r"\D", "", str(ticker or "")),
        "eval_horizon": str(eval_horizon or ""),
        "report_text": str(report_text or ""),
        "tp_m": float(tp_m or 0),
        "sl_m": float(sl_m or 0),
        "system_confidence": int(sys_conf or 0),
        "reasons_str": str(reasons_str or ""),
        "model_used": str(model_used or ""),
        "diagnosed_at": when,
        "ai_summary": sm,
        "ai_opinion": op,
        "ai_reason": rs,
        "age_hours": age,
        "stale": (age is None) or (age > fresh_hours),
        "ai_generated": True,
    }


def get_latest_diagnosis(user_id, ticker="", stock_name="", fresh_hours=DIAGNOSIS_FRESH_HOURS):
    """해당 종목의 가장 최근 저장된 진단(관심종목 portfolio 또는 이력)을 돌려준다.

    저장된 진단이 없으면 None. 있으면 stale(진단 시각이 fresh_hours보다 오래됨) 여부를 함께 담는다.
    """
    ensure_schema()
    code = re.sub(r"\D", "", str(ticker or ""))
    name = str(stock_name or "").strip()
    if not (code or name):
        return None
    try:
        from services import storage

        c = storage.c
    except Exception:
        return None

    candidates = []
    try:
        rows = c.execute(
            "SELECT id, stock_name, ticker, report_text, tp_m, sl_m, system_confidence, reasons_str, "
            "model_used, report_time, ai_summary, ai_opinion, ai_reason, diagnosis_at "
            "FROM portfolio WHERE user_id = ? AND ((? != '' AND ticker = ?) OR (? != '' AND stock_name = ?)) "
            "ORDER BY CASE WHEN ticker = ? THEN 0 ELSE 1 END, id DESC LIMIT 3",
            (user_id, code, code, name, name, code),
        ).fetchall()
        for row in rows:
            cand = _candidate_from_portfolio(row, fresh_hours)
            if cand:
                candidates.append(cand)
                break
    except Exception as exc:
        warn_silent("관심종목 진단 조회 실패", exc)

    try:
        rows = c.execute(
            "SELECT portfolio_id, stock_name, ticker, eval_horizon, ai_opinion, ai_summary, ai_reason, report_text, "
            "tp_m, sl_m, system_confidence, reasons_str, model_used, diagnosed_at "
            "FROM portfolio_diagnosis_history WHERE user_id = ? AND ((? != '' AND ticker = ?) OR (? != '' AND stock_name = ?)) "
            "ORDER BY id DESC LIMIT 3",
            (user_id, code, code, name, name),
        ).fetchall()
        for row in rows:
            cand = _candidate_from_history(row, fresh_hours)
            if cand:
                candidates.append(cand)
                break
    except Exception as exc:
        warn_silent("진단 이력 조회 실패", exc)

    if not candidates:
        return None

    def _sort_key(d):
        dt = _parse_kst(d.get("diagnosed_at"))
        has_reason = 1 if (d.get("ai_reason") or d.get("report_text")) else 0
        epoch = dt.timestamp() if dt else 0.0
        return (epoch, has_reason)

    best = max(candidates, key=_sort_key)
    return best


# =======================================================
# 즉석 AI 진단 요약 생성
# =======================================================
def _build_quick_summary_prompt(stock_name, ticker, tech_data_str, extra_ctx, horizon):
    return (
        f"당신은 관심종목 진단 리포트를 매매일지 'AI 제시 매매 이유'용으로 압축 요약하는 시니어 애널리스트입니다.\n"
        f"[종목] {stock_name} ({ticker}) · 투자 타임라인: {horizon}\n"
        f"[팩트 데이터 로그]\n{tech_data_str}\n{extra_ctx}\n\n"
        "=== 작성 지침 ===\n"
        "1. opinion: 팩트 로그의 4분면/3x3 진단, 몬테카를로 밴드, 밸류에이션, 수급, 뉴스 요약을 종합한 투자의견 하나만. "
        "보유 중이면 [추가매수 / 유지 / 비중축소 / 손절] 중, 미보유면 [매수 / 분할매수 / 관망 / 진입 보류] 중에서 고르십시오.\n"
        "2. one_line_summary: 핵심 판단 근거 1문장(로그의 수치를 인용).\n"
        "3. key_reasons: 핵심 근거 2~3개 배열.\n"
        "4. risks: 이 판단이 틀릴 수 있는 리스크 1~2개 배열.\n"
        "5. 반드시 아래 JSON 객체 하나만, 다른 설명 없이 출력하십시오:\n"
        '{"opinion": "...", "one_line_summary": "...", "key_reasons": ["...", "..."], "risks": ["..."]}'
    )


def generate_live_diagnosis_summary(user_id, ticker, stock_name="", k_factor=1.0,
                                    horizon="중기 (3~6개월)", analyst_universe=None,
                                    portfolio_id=None, is_owned=0, avg_price=0.0):
    """최신 데이터로 관심종목 진단 요약을 즉석 생성해 저장하고 돌려준다.

    Returns: (diag_dict_or_None, error_message)
    """
    code = re.sub(r"\D", "", str(ticker or ""))
    if len(code) != 6:
        return None, f"유효하지 않은 종목코드('{ticker}')"
    ensure_schema()

    try:
        from services.quant_engine import process_single_ticker

        data_dict = process_single_ticker(code, horizon, k_factor, False, analyst_universe)
    except Exception as exc:
        warn_silent(f"[{code}] 즉석 AI 진단 요약용 퀀트 연산 실패", exc)
        return None, f"퀀트 데이터 수집 실패: {exc}"
    if not data_dict:
        return None, "네이버 금융/차트 데이터 수집 실패"

    name = str(data_dict.get("name") or stock_name or code).strip()
    current = float(data_dict.get("current_price") or 0)
    tp_m = float(data_dict.get("tp_m") or 0)
    sl_m = float(data_dict.get("sl_m") or 0)
    sys_conf = int(data_dict.get("system_confidence") or 0)
    reasons_str = str(data_dict.get("reasons_str") or "")
    quadrant = str(data_dict.get("quadrant_str") or "")

    extra_ctx = f"\n현재가: {current:,.0f}\n"
    if is_owned and avg_price and current > 0:
        extra_ctx += (
            f"[내 계좌 정보] 보유 중 | 평단가: {float(avg_price):,.0f} | "
            f"현재 수익률: {((current - float(avg_price)) / float(avg_price) * 100):+.1f}%\n"
        )
    elif is_owned:
        extra_ctx += "[내 계좌 정보] 보유 중 (평단가 미입력)\n"
    else:
        extra_ctx += "[내 계좌 정보] 미보유 (신규 매수 검토 관점)\n"

    prompt = _build_quick_summary_prompt(name, code, data_dict.get("tech_data_str", ""), extra_ctx, horizon)
    raw = call_gemini_with_fallback(prompt, model=FAST_MODEL_NAME)

    opinion = ""
    one_line = ""
    key_reasons = []
    risks = []
    ai_generated = False
    ai_err = ""

    if not (raw.startswith("최종 실패") or raw.startswith("API 호출 대기 시간 초과")):
        parsed = parse_json_object(raw) or {}
        if isinstance(parsed, dict) and (parsed.get("opinion") or parsed.get("one_line_summary")):
            opinion = str(parsed.get("opinion") or "").strip().strip("[]")
            one_line = str(parsed.get("one_line_summary") or "").strip()
            raw_reasons = parsed.get("key_reasons")
            raw_risks = parsed.get("risks")
            if isinstance(raw_reasons, list):
                key_reasons = [str(x).strip() for x in raw_reasons if str(x).strip()]
            if isinstance(raw_risks, list):
                risks = [str(x).strip() for x in raw_risks if str(x).strip()]
            ai_generated = True
        else:
            ai_err = "AI 응답 JSON 파싱 실패"
    else:
        ai_err = str(raw)[:200]

    model_used = FAST_MODEL_NAME
    if not ai_generated:
        # AI 호출이 실패해도 퀀트 수치만으로 쓸 수 있는 요약을 남긴다.
        opinion = "요약 미생성"
        one_line = f"퀀트 진단: {quadrant or '-'} · 시스템 신뢰도 {sys_conf}%"
        key_reasons = [
            f"4분면/3x3 국면: {quadrant or '-'}",
            f"유효 목표 밴드: 중기 목표가 {tp_m:,.0f}원 / 중기 손절선 {sl_m:,.0f}원",
        ]
        risks = [
            f"AI 요약 모델({FAST_MODEL_NAME}) 호출 실패로 수치 중심 요약만 반영"
            + (f" ({ai_err[:120]})" if ai_err else "")
        ]
        model_used = f"{FAST_MODEL_NAME}(fallback)"

    diagnosed_at = now_kst().strftime("%Y-%m-%d %H:%M")
    horizon_label = "단기" if "단기" in horizon else ("장기" if "장기" in horizon else "중기")
    report_text = build_report_text_from_summary(
        name, code, current, tp_m, sl_m, quadrant, opinion, one_line, key_reasons, risks, horizon_label
    )
    ai_reason = compose_ai_reason(
        opinion, one_line, quadrant, key_reasons, risks, tp_m, sl_m, sys_conf, reasons_str
    )

    record_diagnosis(
        user_id=user_id,
        stock_name=name,
        ticker=code,
        report_text=report_text,
        tp_m=tp_m,
        sl_m=sl_m,
        system_confidence=sys_conf,
        reasons_str=reasons_str,
        model_used=model_used,
        diagnosed_at=diagnosed_at,
        eval_horizon=horizon,
        portfolio_id=portfolio_id,
        ai_opinion=opinion,
        ai_summary=one_line,
        ai_reason=ai_reason,
    )

    diag = {
        "source": "live",
        "portfolio_id": portfolio_id,
        "stock_name": name,
        "ticker": code,
        "eval_horizon": horizon,
        "report_text": report_text,
        "tp_m": tp_m,
        "sl_m": sl_m,
        "system_confidence": sys_conf,
        "reasons_str": reasons_str,
        "model_used": model_used,
        "diagnosed_at": diagnosed_at,
        "ai_summary": one_line,
        "ai_opinion": opinion,
        "ai_reason": ai_reason,
        "age_hours": 0.0,
        "stale": False,
        "ai_generated": ai_generated,
    }
    return diag, ("" if ai_generated else ai_err)


def ensure_trade_diagnosis(user_id, ticker, stock_name="", k_factor=1.0, horizon="중기 (3~6개월)",
                           analyst_universe=None, fresh_hours=DIAGNOSIS_FRESH_HOURS,
                           force_generate=False, portfolio_id=None, is_owned=0, avg_price=0.0):
    """매매 기록에 쓸 AI 진단을 확보한다(저장된 최신 진단 우선, 없거나 오래됐으면 즉석 생성).

    Returns: (diag_dict_or_None, error_message)
    """
    saved = get_latest_diagnosis(user_id, ticker, stock_name, fresh_hours=fresh_hours)
    if saved and not saved.get("stale") and not force_generate:
        return saved, ""
    live, err = generate_live_diagnosis_summary(
        user_id, ticker, stock_name, k_factor=k_factor, horizon=horizon,
        analyst_universe=analyst_universe, portfolio_id=portfolio_id,
        is_owned=is_owned, avg_price=avg_price,
    )
    if live:
        return live, err
    if saved:
        saved = dict(saved)
        saved["fallback_used"] = True
        return saved, (err or "최신 진단 자동 생성 실패 — 이전 진단을 사용합니다.")
    return None, (err or "AI 진단 요약을 생성하지 못했습니다.")


def format_auto_ai_reason(diag, trade_type="매수"):
    """저장된 진단을 Tab 7 'AI 제시 매매 이유' 칸에 자동으로 넣을 문장으로 만든다."""
    if not diag:
        return ""
    core = str(diag.get("ai_reason") or "").strip()
    if not core and diag.get("report_text"):
        core = build_reason_from_report(
            diag.get("report_text"), diag.get("tp_m", 0), diag.get("sl_m", 0),
            diag.get("system_confidence", 0), diag.get("reasons_str", ""),
        )
    if not core:
        return ""
    when = str(diag.get("diagnosed_at") or "").strip() or "진단 시각 미상"
    origin = "방금 자동 생성" if diag.get("source") == "live" else "관심종목 진단"
    header = f"[AI 진단 자동 반영 · {trade_type} 시점 · {when} {origin}]"
    return header + "\n" + core


# =======================================================
# 저장 시 최소 보완 문구 (AI 정리 실패 대비)
# =======================================================
def build_fallback_my_reason(trade_type, avg_price, exit_price, qty, ret_pct, pnl, my_opinion):
    parts = [f"{trade_type} 기록 (내 매매 메모 미입력)"]
    if float(avg_price or 0) > 0:
        parts.append(f"진입 평단 {float(avg_price):,.0f}원")
    if float(exit_price or 0) > 0:
        parts.append(f"체결 단가 {float(exit_price):,.0f}원")
    if int(qty or 0) > 0:
        parts.append(f"{int(qty):,}주")
    if float(avg_price or 0) > 0 and float(exit_price or 0) > 0:
        parts.append(f"수익률 {float(ret_pct):+.2f}% · 실현 손익 {float(pnl):+,.0f}원")
    parts.append(f"내 의견 '{my_opinion}'")
    return " · ".join(parts)


def build_fallback_divergence(my_opinion, ai_opinion, match_label, trade_type, ret_pct, pnl, ai_reason):
    same = opinion_bucket(my_opinion) == opinion_bucket(ai_opinion)
    pnl_txt = f"{float(ret_pct):+.2f}% ({float(pnl):+,.0f}원)"
    if same:
        text = f"내 의견('{my_opinion}')과 AI 의견('{ai_opinion}')이 같은 방향이었습니다. 이번 {trade_type} 결과는 {pnl_txt}입니다."
    else:
        text = f"내 의견('{my_opinion}')과 AI 의견('{ai_opinion}')이 갈린 {trade_type} 기록입니다. 이번 결과는 {pnl_txt}입니다."
    if float(pnl or 0) > 0 and not same:
        text += " 결과적으로는 이번 한 건은 내 판단이 유리했지만, 단일 결과로 우열을 단정하지 말고 같은 상황에서 반복했을 때의 기대값을 점검하십시오."
    elif float(pnl or 0) < 0 and not same:
        text += " AI 진단의 경고 신호를 무시한 결과일 수 있으니, 다음에는 진입 전 시스템 손절선과 리스크 지표를 먼저 확인하십시오."
    elif float(pnl or 0) < 0:
        text += " 방향은 같았지만 진입·청산 타이밍에서 손실이 났으니, 다음에는 AI 진단의 목표가·손절선 밴드 안에서 분할 청산 규칙을 지키십시오."
    else:
        text += " 의견 정렬과 손익이 맞아떨어졌으니, 같은 기준(퀀트 진단·손절선)을 반복 적용하십시오."
    if ai_reason:
        first_lines = " / ".join([ln.strip() for ln in str(ai_reason).splitlines()[:2] if ln.strip()])
        if first_lines:
            text += f"\nAI 진단 요약: {first_lines[:300]}"
    text += "\n(참고: AI 모델 호출 없이 저장 시점에 자동 생성한 기본 분석입니다. 'AI 다듬기 & 괴리 분석 생성' 버튼으로 더 자세히 다듬을 수 있습니다.)"
    return text
