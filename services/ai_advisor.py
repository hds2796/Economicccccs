"""AI 계층: Gemini 호출(모델 폴백·동시성 제한), 분석 프롬프트, 모델 응답 파싱."""
import json
import re
import sqlite3
import threading

from google import genai

from config import (
    CONSENSUS_CAVEAT_RULE,
    FALLBACK_MODEL_NAME,
    GEMINI_API_KEY,
    LITE_MODEL_NAME,
    MODEL_NAME,
    db_write_lock,
)


# =======================================================
# AI 통신 및 파싱
# =======================================================
GEMINI_CONCURRENCY_LIMIT = 3
_gemini_semaphore = threading.Semaphore(GEMINI_CONCURRENCY_LIMIT)

def call_gemini_lite_summary(prompt):
    acquired = _gemini_semaphore.acquire(timeout=40)
    if not acquired:
        return "API 대기 시간 초과(Lite)"
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        return client.models.generate_content(model=LITE_MODEL_NAME, contents=prompt).text
    except Exception as e1:
        try:
            client = genai.Client(api_key=GEMINI_API_KEY)
            return client.models.generate_content(model=FALLBACK_MODEL_NAME, contents=prompt).text
        except Exception as e2:
            return f"요약 실패 (1차 {LITE_MODEL_NAME}: {e1} | 2차 {FALLBACK_MODEL_NAME}: {e2})"
    finally:
        _gemini_semaphore.release()

def call_gemini_with_fallback(prompt, model=MODEL_NAME):
    acquired = _gemini_semaphore.acquire(timeout=40)
    if not acquired:
        return "API 호출 대기 시간 초과"
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        return client.models.generate_content(model=model, contents=prompt).text
    except Exception as e1:
        try:
            client = genai.Client(api_key=GEMINI_API_KEY)
            fallback_res = client.models.generate_content(model=FALLBACK_MODEL_NAME, contents=prompt).text
            return f"[⚠️ 우회 안내] {model} 에러(원인: {str(e1)})로 인해 {FALLBACK_MODEL_NAME} 모델로 대체함:\n\n{fallback_res}"
        except Exception as e2:
            return f"최종 실패. 1차에러({model}): {e1} | 2차에러({FALLBACK_MODEL_NAME}): {e2}"
    finally:
        _gemini_semaphore.release()

def call_gemini_stream_with_fallback(prompt, model=MODEL_NAME):
    acquired = _gemini_semaphore.acquire(timeout=40)
    if not acquired:
        yield "API 호출 대기 시간 초과"
        return
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        try:
            response = client.models.generate_content_stream(model=model, contents=prompt)
            for chunk in response:
                if chunk.text:
                    yield chunk.text
        except Exception as e1:
            try:
                yield f"\n\n---\n⚠️ **[안내] {model} 오류로 인해 {FALLBACK_MODEL_NAME} 모델로 우회하여 분석을 재개합니다.**\n*(오류 원인: {str(e1)})*\n---\n\n"
                fallback_response = client.models.generate_content_stream(model=FALLBACK_MODEL_NAME, contents=prompt)
                for chunk in fallback_response:
                    if chunk.text:
                        yield chunk.text
            except Exception as e2:
                yield f"\n\n❌ [최종 호출 실패] 1차({model}): {str(e1)} | 2차({FALLBACK_MODEL_NAME}): {str(e2)}"
    finally:
        _gemini_semaphore.release()

def get_ai_sector_classification(ticker, stock_name):
    """업종 미분류 시 AI(Lite) 1회 분류 후 SQLite 캐싱"""
    local_conn = sqlite3.connect('market_analysis.db', check_same_thread=False)
    local_c = local_conn.cursor()
    local_c.execute("CREATE TABLE IF NOT EXISTS stock_sector_cache (ticker TEXT PRIMARY KEY, industry_name TEXT, is_cyclical INTEGER)")
    local_c.execute("SELECT industry_name, is_cyclical FROM stock_sector_cache WHERE ticker = ?", (ticker,))
    if row := local_c.fetchone():
        local_conn.close()
        return row[0], bool(row[1])

    prompt = (
        f"한국 상장사 '{stock_name}({ticker})'의 주요 업종명과 경기민감주(시클리컬) 여부를 판단하라.\n"
        f"반드시 아래 JSON 형식으로만 출력하라: {{\"industry_name\": \"업종명\", \"is_cyclical\": true/false}}"
    )
    res = call_gemini_lite_summary(prompt)
    industry_name, is_cyclical = "분류 안됨", False
    try:
        match = re.search(r'\{.*?\}', res, re.DOTALL)
        if match:
            parsed = json.loads(match.group(0))
            industry_name = str(parsed.get("industry_name", "분류 안됨")).strip()
            is_cyclical = bool(parsed.get("is_cyclical", False))
            with db_write_lock:
                local_c.execute("INSERT OR REPLACE INTO stock_sector_cache VALUES (?, ?, ?)", (ticker, industry_name, int(is_cyclical)))
                local_conn.commit()
    except Exception:
        pass
    local_conn.close()
    return industry_name, is_cyclical


# =======================================================
# 분석 프롬프트 (탭별 리포트 생성 규격)
# =======================================================
def build_diagnosis_prompt(name, data_dict, extra_ctx, persona_t5, eval_horizon, t5_strategy, position_guide, opinion_choices):
    """관심종목 진단 리포트 프롬프트."""
    return (
        f"[{name} 진단]\n[팩트 데이터 로그]\n{data_dict['tech_data_str']}\n{extra_ctx}\n\n"
        f"당신은 리스크와 기회를 종합적으로 분석하는 {persona_t5}입니다. 투자 타임라인은 {eval_horizon}입니다.\n\n"
        f"=== ⚠️ AI 분석 지침 ===\n"
        f"1. 결론을 맨 앞에 배치하는 구조(BLUF)를 준수하십시오.\n"
        f"2. {t5_strategy}\n"
        f"3. {position_guide}\n"
        f"4. 파이썬 로그에 찍힌 몬테카를로 확률 밴드(P5, P50, P75, P95) 및 3x3 시그널 해설을 포함하여 직관적으로 이해할 수 있게 작성하십시오.\n"
        f"5. [자기 검증 - 치명적 리스크] 스스로 도출한 결론이 틀릴 가능성 3가지를 서술하십시오.\n\n"
        f"6. {CONSENSUS_CAVEAT_RULE}\n\n"
        f"=== 리포트 작성 포맷 ===\n"
        f"**🎯 투자의견: {opinion_choices}**\n"
        f"- **현재가:** 000원\n"
        f"- **목표가:** [{eval_horizon} 목표가 00원]\n"
        f"- **시스템 손절가:** [{eval_horizon} 손절가 00원]\n"
        f"- **💡 4분면 및 3x3 진단:** [국면 기입] (파이썬 로그 해설)\n"
        f"- **한 줄 요약:** (가장 핵심이 되는 판단 근거 1줄)\n\n"
        f"---\n"
        f"**📖 핵심 투자 스토리 (Investment Story)**\n\n"
        f"**📊 {eval_horizon} 맞춤형 팩트 분석 (몬테카를로 확률 밴드 포함)**\n\n"
        f"**🛑 AI 자기검증: 이 분석이 틀릴 가능성 3가지 (Bear Case)**\n\n"
        f"**🏢 [참고] 주요 증권사 목표가 변동 내역**\n"
        f"(로그에 제공된 증권사 변동 내역을 목록화하여 기재)\n"
    )


def build_morning_prompt(lite_macro_summary, tech_data_str_all):
    """핵심 경제 탭의 '모닝 핫브리핑' 프롬프트."""
    return (
            f"당신은 엄격한 숫자의 지배를 받는 대형 자산운용사 리서치 센터장입니다.\n"
            f"[거시 경제 및 미국 시황 요약 팩트]:\n{lite_macro_summary}\n\n"
            f"[파이썬 퀀트 엔진 연산 및 교차검증 로그]:\n{tech_data_str_all}\n\n"
            f"=== ⚠️ 작성 지침 및 데이터 스펙 ===\n"
            f"1. 오늘 한국 증시의 자산 배분 방안과 주도 섹터 흐름을 상세히 서술하십시오.\n"
            f"2. 제공된 [퀀트 엔진 로그]를 분석하여 가장 매력적인 핫픽 2종목을 엄선하십시오.\n"
            f"3. 핫픽 종목 작성 시 로그에 찍힌 **[현재가], [우리의 시스템 퀀트 중기 목표가(tp_m)], [몬테카를로 P50 적정가]**를 모두 명시하십시오.\n"
            f"4. 강세/약세 논리 서술 시 차트 데이터와 밸류에이션 숫자를 인용하십시오.\n"
            f"5. 오늘의 종합 시장 심리 수치(0~100)를 아래 기준표에 따라 정밀하게 산출하여 마지막에 [SENTIMENT_SCORE]: 50 형식으로 출력하십시오.\n"
            f"   - 0~20: 극단적 공포 (패닉 매도, 시스템 위기, 급락)\n"
            f"   - 21~40: 공포 (약세장, 부정적 매크로 우세, 투심 위축)\n"
            f"   - 41~60: 중립 (방향성 탐색, 호재/악재 혼조)\n"
            f"   - 61~80: 탐욕 (강세장, 실적/유동성 모멘텀 우세)\n"
            f"   - 81~100: 극단적 탐욕 (과열, FOMO, 밸류에이션 부담)\n"
            f"6. {CONSENSUS_CAVEAT_RULE}\n\n"
            f"=== 리포트 출력 포맷 ===\n"
            f"## 📰 1. 글로벌 매크로 국면 및 주도 섹터 심층 브리핑\n\n"
            f"## 🎯 2. 당일 기관 퀀트-모멘텀 핫픽 (Top 2)\n"
            f"<ANALYSIS_종목티커>\n"
            f"### 📌 [종목명] ([티커])\n"
            f"- **주가 현황:** 현재가 [숫자]원\n"
            f"- **퀀트 시스템 적정가:** **[숫자]원**\n"
            f"- **거시 국면 연결고리:** (매크로 수혜 논리 서술)\n"
            f"- **펀더멘털 및 퀀트 강세 논리:** (파이썬 로그의 PER, BPS, 몬테카를로 밴드 수치 인용)\n"
            f"</ANALYSIS_종목티커>\n\n"
            f"[SELECTED_TICKERS]: 000000, 111111\n"
            f"[SENTIMENT_SCORE]: (점수)"
        )


def build_discovery_prompt(persona, investment_horizon, momentum_context, tech_data_str_all, strategy_guide):
    """종목 발굴 탭의 Top 3 선정 리포트 프롬프트."""
    return (
                    f"당신은 월스트리트 헤지펀드의 {persona}입니다. 투자 타임라인은 {investment_horizon}입니다.\n\n"
                    f"[시장 모멘텀]\n{momentum_context}\n\n"
                    f"[팩트 데이터 로그]\n{tech_data_str_all}\n\n"
                    f"=== ⚠️ 시니어 애널리스트 분석 지침 ===\n"
                    f"1. 전달받은 전체 후보군 데이터를 비교 평가하여 최상위 Top 3 종목만 엄선해 서술하십시오.\n"
                    f"2. {strategy_guide}\n"
                    f"3. 종목명을 포함한 결론을 맨 앞에 배치하는 구조(BLUF)를 준수하십시오.\n"
                    f"4. 파이썬 로그의 몬테카를로 확률 밴드 수치(P5, P50, P95) 및 3x3 시그널 인용 시 뜻풀이를 포함하여 설명하십시오.\n"
                    f"5. [자기 검증 - 치명적 리스크] 스스로 도출한 결론이 틀릴 가능성 3가지를 서술하십시오.\n\n"
                    f"6. {CONSENSUS_CAVEAT_RULE}\n\n"
                    f"=== 리포트 작성 포맷 ===\n"
                    f"<ANALYSIS_종목티커>\n"
                    f"### 📌 [종목명] ([티커])\n"
                    f"**🎯 투자의견: [매수 / 분할매수 / 관망]**\n"
                    f"- **현재가:** 000원\n"
                    f"- **단기 목표가(기술적 상단):** [00원]\n"
                    f"- **중기 적정가(성장 가치 / P50):** [00원]\n"
                    f"- **시스템 손절가:** [{investment_horizon} 손절가 00원]\n"
                    f"- **💡 3x3 매트릭스 진단:** [Tier 등급 기입] (사유 해설)\n"
                    f"- **한 줄 요약:** (가장 핵심이 되는 투자 논리 1줄)\n\n"
                    f"---\n"
                    f"**📖 핵심 투자 스토리 (Investment Story)**\n\n"
                    f"**📊 집중 전략 팩트 분석 (몬테카를로 확률 밴드 및 4분면 매핑 진단 해설 포함)**\n\n"
                    f"**🛑 AI 자기검증: 이 분석이 틀릴 가능성 3가지 (Bear Case)**\n\n"
                    f"**🏢 [참고] 주요 증권사 목표가 변동 내역**\n"
                    f"(로그에 제공된 증권사 변동 내역을 빠짐없이 기재)\n"
                    f"</ANALYSIS_종목티커>\n\n"
                    f"[SELECTED_TICKERS]: 000000, 111111, 222222"
                )


def build_trade_refine_prompt(stock_name, stock_code, trade_date, trade_type, avg_price, exit_price, qty,
                              ret_pct, pnl, my_opinion, ai_opinion, match_label, my_reason_raw, ai_reason_raw):
    """매매일지 탭의 문장 다듬기·괴리 분석 프롬프트."""
    return (
                "당신은 기관 리서치팀의 시니어 애널리스트입니다. 아래 개인 투자자의 매매 기록을 포트폴리오 리포트에 그대로 실어도 손색없는 문장으로 정리하고, AI 판단과의 괴리를 냉철하게 사후 분석하십시오.\n\n"
                "[매매 기록]\n"
                f"- 종목: {stock_name or '미기재'} ({stock_code or '코드 미기재'})\n"
                f"- 거래일: {trade_date}\n"
                f"- 매매 구분: {trade_type}\n"
                f"- 진입 평단: {float(avg_price):,.2f}원 / 청산·체결 단가: {float(exit_price):,.2f}원 / 수량: {int(qty):,}주\n"
                f"- 수익률: {float(ret_pct):+.2f}% / 실현 손익: {float(pnl):+,.0f}원\n"
                f"- 내 의견: {my_opinion} / AI 의견: {ai_opinion} / 의견 일치 여부: {match_label}\n"
                f"- 내 매매 이유(원본 메모): {my_reason_raw or '(미기재)'}\n"
                f"- AI 제시 매매 이유(원본): {ai_reason_raw or '(미기재)'}\n\n"
                "[작성 지침]\n"
                "1. refined_my_reason: 내 메모의 의도와 사실관계를 그대로 살려 3~5문장의 논리적이고 객관적인 매매 근거로 정리하십시오. 없는 사실은 절대 만들어내지 마십시오. 내 매매 이유(원본 메모)가 '(미기재)'이거나 비어 있으면 투자 동기를 지어내지 말고, 매매 구분·진입 평단·체결 단가·수량·수익률·손익·내 의견만 담은 사실 요약 1~2문장으로 채우십시오.\n"
                "2. refined_ai_reason: AI 근거를 퀀트(모멘텀·밸류에이션)·펀더멘털·수급 축으로 나누어 3~4문장으로 요약하십시오. AI 제시 매매 이유(원본)가 비어 있거나 관심종목 진단 자동 요약이면 그 내용을 훼손하지 말고 그대로 요약하십시오.\n"
                "3. divergence_analysis: 내 의견과 AI 의견이 갈렸거나 손익이 발생한 원인을 추세/밸류에이션/수급/타이밍/심리 중 해당 축으로 진단하고, 사후적으로 누구의 판단이 옳았는지, 다음 매매에서 지킬 실행 규칙 2~3가지를 냉철하게 쓰십시오. 위로나 칭찬은 금지하며 5~8문장으로 작성하십시오. 내 매매 이유가 없어도 매매 구분·손익·의견 비교를 근거로 분석하십시오.\n"
                "4. 출력은 반드시 아래 JSON 객체 하나만, 다른 설명 없이:\n"
                '{"refined_my_reason": "...", "refined_ai_reason": "...", "divergence_analysis": "..."}'
            )


# =======================================================
# 모델 응답 파싱 (매매일지 · 리포트 텍스트)
# =======================================================
def parse_json_object(raw_text):
    """모델 응답에서 첫 JSON 객체만 안전하게 추출"""
    cleaned = re.sub(r'```(?:json)?', '', raw_text or '').replace('```', '').strip()
    start, end = cleaned.find('{'), cleaned.rfind('}')
    if start != -1 and end > start:
        for candidate in (cleaned[start:end + 1], cleaned[start:end + 1].replace("\n", " ")):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    return None

def opinion_bucket(opinion_text):
    """내 의견·AI 의견을 매수/중립/축소 3구간으로 묶어 일치 여부 판정"""
    v = str(opinion_text or "").replace(" ", "")
    if any(k in v for k in ("관망", "유지")):
        return "hold"
    if any(k in v for k in ("축소", "매도", "손절")):
        return "sell"
    if any(k in v for k in ("매수", "확대")):
        return "buy"
    return "hold"

def _first_opinion_token(opinion_text):
    """'[추가매수 / 유지 / 비중축소 / 손절]'처럼 선택지 목록이 통째로 들어온 경우 첫 항목만 취함"""
    raw = str(opinion_text or "").strip().strip("[]")
    if not raw:
        return ""
    first = re.split(r"[/,|]", raw)[0].strip().strip("[]")
    return first or raw

def map_report_opinion_to_trade(opinion_text):
    """관심종목 진단 리포트의 '투자의견' 문구를 매매일지 3구간으로 매핑"""
    v = _first_opinion_token(opinion_text).replace(" ", "")
    if not v:
        return ""
    if any(k in v for k in ("관망", "보류", "중립")):
        return "유지/관망"
    if any(k in v for k in ("축소", "매도", "손절")):
        return "비중축소/매도"
    if any(k in v for k in ("매수", "확대")):
        return "적극매수/비중확대"
    return "유지/관망"

def extract_ai_reason_from_report(report_text, tp_s=None, tp_m=None, tp_l=None, sl_s=None, sl_m=None, sl_l=None, sys_conf=None, reasons_str=""):
    """관심종목 진단 리포트에서 AI 의견·핵심 근거·목표가/손절선을 뽑아 매매일지용 AI 이유 문장으로 정리"""
    if not report_text:
        return ""
    clean = str(report_text).replace('*', '')
    lines = []
    op_match = re.search(r'투자의견:\s*\[?([^\]\n]+)\]?', clean)
    if op_match:
        lines.append("AI 투자의견: " + _first_opinion_token(op_match.group(1)))
    sum_match = re.search(r'한\s*줄\s*요약:\s*(.+)', clean)
    if sum_match:
        lines.append("핵심 근거: " + sum_match.group(1).strip())
    quad_match = re.search(r'4분면 및 3x3 진단:\s*(.+)', clean)
    if quad_match:
        lines.append("국면 진단: " + quad_match.group(1).strip())
    band = []
    if tp_m:
        band.append("중기 목표가 " + f"{tp_m:,.0f}원")
    if sl_m:
        band.append("중기 손절선 " + f"{sl_m:,.0f}원")
    if band:
        lines.append("시스템 밴드: " + " / ".join(band))
    if sys_conf is not None and sys_conf > 0:
        _reason_tail = (str(reasons_str)[:200] + "...") if reasons_str and len(str(reasons_str)) > 200 else str(reasons_str or "")
        lines.append(f"파이썬 산출 시스템 신뢰도: {sys_conf}%" + (" (감점 사유: " + _reason_tail + ")" if _reason_tail else ""))
    if not lines:
        lines.append(clean.strip()[:600])
    return "\n".join(lines)
