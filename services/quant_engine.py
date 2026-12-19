"""퀀트 엔진: 종목 1개 정밀 분석(퀀트+몬테카를로+컨센서스)과 관심종목 진단 오케스트레이션."""
import re

import numpy as np

from config import (
    MODEL_NAME,
    NO_IND_PER_CAP,
    PER_CAP_CEILING,
    db_write_lock,
    get_session,
    now_kst,
    warn_silent,
)
from services import diagnosis_log, storage
from services.ai_advisor import (
    build_diagnosis_prompt,
    call_gemini_lite_summary,
    call_gemini_with_fallback,
    get_ai_sector_classification,
)
from services.storage import fetch_holding_ticker_list_from_db
from services.market_data import (
    fetch_stock_news,
    get_advanced_fundamental_data,
    get_calibrated_confidence,
    get_dart_filings,
    get_risk_free_rate,
    get_technical_data,
    run_monte_carlo_simulation,
)

# =======================================================
# 핵심 퀀트 엔진: 퀀트/차트/뉴스 및 몬테카를로 융합
# =======================================================
def process_single_ticker(ticker, investment_horizon, user_k, is_discovery_mode=False, analyst_data=None):
    ticker = re.sub(r'[^\d]', '', str(ticker))
    if len(ticker) != 6:
        return None

    session = get_session()
    try:
        res = session.get(f"https://m.stock.naver.com/api/stock/{ticker}/basic", timeout=3).json()
        name = res.get("stockName", ticker)
    except Exception as exc:
        warn_silent(f"[{ticker}] 종목명 조회 실패 → 코드로 대체", exc)
        name = ticker

    tech = get_technical_data(ticker)
    fund = get_advanced_fundamental_data(ticker)
    dart_info = get_dart_filings(ticker)
    news_raw = fetch_stock_news(name, display=4)

    news_text = "\n".join([f"- 제목: {n['title']}\n  내용: {n.get('summary', '요약 없음')}" for n in news_raw])
    lite_summary = call_gemini_lite_summary(f"[{name}] 관련 기업 공시 및 뉴스 정보 요약:\n{dart_info}\n{news_text}")

    current_price = tech['current'] if tech else 0.0
    daily_vol_20 = tech['daily_vol_20'] if tech else 0.0
    daily_vol_60 = tech['daily_vol_60'] if tech else 0.0
    daily_vol_250 = tech['daily_vol_250'] if tech else 0.0
    beta = tech['beta'] if tech and 'beta' in tech else 1.0

    eps_val = fund.get('forward_eps_e') if fund.get('forward_eps_e') is not None else fund.get('eps')
    bps_val = fund.get('bps')

    annual_eps_history = fund.get('annual_eps_history', [])
    op_history = fund.get('op_history', [])
    eps_history = fund.get('eps_history', [])

    # 1. 업종 분류 및 시클리컬 판별 (업종 누락 시 AI 1회 분류 + DB 캐시)
    industry_name = fund.get('industry_name', '분류 안됨')
    ai_cyclical = False
    if industry_name == "분류 안됨":
        ai_ind, ai_cyclical = get_ai_sector_classification(ticker, name)
        if ai_ind != "분류 안됨":
            industry_name = f"{ai_ind} (AI 분류)"

    cyclical_sectors = ['석유와가스', '정유', '화학', '에너지장비', '철강', '비철금속', '조선', '기계', '건설', '해운', '반도체', '자동차', '디스플레이', '전기제품', '전자장비', '배터리', '2차전지']
    cyclical_keywords = ['화학', '정유', '에너지', '석유', '가스', '철강', '제철', '금속', '조선', '기계', '건설', '해운', '해상', '반도체', '자동차', '디스플레이', '전지', '배터리']
    is_cyclical = ai_cyclical or any(kw in name for kw in cyclical_keywords) or any(kw in industry_name for kw in cyclical_sectors)

    normalized_eps_applied = False
    normalization_skipped_warning = ""
    blend_log_str = ""

    if fund.get('forward_roe_e') is not None:
        forward_roe = fund.get('forward_roe_e') / 100
    else:
        roe_history = fund.get('roe_history', [])
        forward_roe = (roe_history[-1] / 100) if roe_history else 0.05

    expected_roe = forward_roe

    if is_cyclical:
        if len(annual_eps_history) >= 3:
            median_eps = float(np.median(annual_eps_history[:4]))
            eps_val = median_eps
            normalized_eps_applied = True

            if bps_val is not None and bps_val > 0:
                backward_roe = median_eps / bps_val
                expected_roe = (0.5 * backward_roe) + (0.5 * forward_roe)
                blend_log_str = f"(과거 중앙값 ROE {backward_roe*100:.1f}% + 선행 컨센서스 ROE {forward_roe*100:.1f}% ➡️ 최종 {expected_roe*100:.1f}%)"
        else:
            normalization_skipped_warning = "⚠️ [시클리컬 정규화 실패] 과거 연간 EPS 데이터가 3년 미만이라 정상화(Normalization) 과정이 스킵되었습니다. "

    try:
        float_ind_per = float(fund['industry_per'].replace(',', '')) if fund['industry_per'] != '-' else 0.0
    except Exception:
        float_ind_per = 0.0

    fund['pbr'] = f"{current_price / bps_val:.2f}" if (bps_val and bps_val > 0 and current_price > 0) else "-"

    # 2. 성장률 연속적 감쇠 (적자→흑자 전환 기저효과 차단)
    op_growth = 0.0
    if len(op_history) >= 2 and op_history[-2] != 0:
        op_growth = (op_history[-1] - op_history[-2]) / abs(op_history[-2])
    elif len(op_history) >= 2 and op_history[-2] <= 0 and op_history[-1] > 0:
        op_growth = 2.0

    eps_growth = 0.0
    is_turnaround_base_effect = False
    if len(eps_history) >= 2 and eps_history[0] != 0:
        eps_growth = (eps_history[-1] - eps_history[0]) / abs(eps_history[0])
        if eps_history[0] < 0 and eps_history[-1] > 0:
            is_turnaround_base_effect = True
            eps_growth = min(eps_growth, 0.30)
        else:
            eps_growth = min(max(eps_growth, -0.5), 2.0)

    surge_warning_text = ""
    original_growth = eps_growth
    squashed_eps_growth = 0.15 * np.tanh(eps_growth / 0.15) if eps_growth > 0 else eps_growth
    weight_surge = 1.0 / (1.0 + np.exp(-8 * (op_growth - 1.0)))
    eps_growth = (original_growth * (1.0 - weight_surge)) + (squashed_eps_growth * weight_surge)

    if weight_surge > 0.2:
        surge_warning_text = f"⚠️ [성장률 연속 감쇠] 영업이익 급증({op_growth*100:.0f}%) 국면으로 반영 성장률을 {original_growth*100:.0f}%에서 {eps_growth*100:.1f}%로 감쇠했습니다. "

    rf = get_risk_free_rate()
    risk_premium = 0.02 if (beta > 1.2 or daily_vol_20 > 0.035) else 0.0
    required_return = rf + (beta * 0.06) + risk_premium

    # 3. 몬테카를로 시뮬레이션 확률 밴드
    expected_annual_return = max(-0.20, min(expected_roe, 0.40))
    mc_res = run_monte_carlo_simulation(current_price, expected_annual_return, daily_vol_60, days=60, simulations=5000)
    mc_res_s = run_monte_carlo_simulation(current_price, expected_annual_return, daily_vol_20, days=20, simulations=5000)

    # 4. 리스크 관리 손절/목표 밴드
    # 4. 리스크 관리 손절/목표 밴드 (k 계수 직접 반영, 상한 캡 완화)
    sl_s = current_price * (1 - min(user_k * daily_vol_20 * np.sqrt(20), 0.25)) if daily_vol_20 > 0 else current_price * 0.95
    sl_m = current_price * (1 - min(user_k * daily_vol_60 * np.sqrt(60), 0.45)) if daily_vol_60 > 0 else current_price * 0.90
    sl_l = current_price * (1 - min(user_k * daily_vol_250 * np.sqrt(250), 0.65)) if daily_vol_250 > 0 else current_price * 0.80
    tp_s_raw = current_price * min(1 + 0.8 * user_k * daily_vol_20 * np.sqrt(20), 1.25) if daily_vol_20 > 0 else current_price * 1.05
    tp_s = min(tp_s_raw, mc_res_s["P75"]) if mc_res_s["P75"] > current_price else tp_s_raw

    # 5. 증권사 컨센서스 연산 (0건일 때 '부재'로 분리)
    tp_trend = "부재"
    broker_log_str = ""
    avg_curr = 0
    consensus_label = "컨센서스 부재"

    if analyst_data:
        reps_for_ticker = sorted([rep for rep in analyst_data.values() if rep.get("ticker") == ticker], key=lambda x: x.get('date', ''), reverse=True)
        if reps_for_ticker:
            valid_curr_tps, valid_prev_tps = [], []
            broker_log_str = "▶ [증권사 목표가 변동 요약 (최근 캐시 기반)]\n"
            for r in reps_for_ticker:
                b_name, b_date = r.get('broker', '알수없음'), r.get('date', '')
                t_hist, op_hist = r.get('tp_history', []), r.get('op_history', [])
                op_str = op_hist[-1] if op_hist else r.get('opinion', 'None')

                if len(t_hist) >= 2:
                    p_tp, c_tp = t_hist[-2], t_hist[-1]
                elif len(t_hist) == 1:
                    p_tp = c_tp = t_hist[0]
                else:
                    p_tp = c_tp = r.get('target_price', 0)

                if c_tp > 0:
                    valid_curr_tps.append(c_tp)
                    valid_prev_tps.append(p_tp)

                trend_dir = "🔺상향" if c_tp > p_tp else "🔻하향" if c_tp < p_tp else "유지"
                broker_log_str += f"   - {b_name} ({b_date}): {p_tp:,.0f}원 ➡️ {c_tp:,.0f}원 ({trend_dir}) | 의견: {op_str}\n"

            if valid_curr_tps:
                sample_size = len(valid_curr_tps)
                avg_curr = sum(valid_curr_tps) / sample_size
                avg_prev = sum(valid_prev_tps) / len(valid_prev_tps)
                tp_trend = "상향" if avg_curr > avg_prev * 1.005 else "하향" if avg_curr < avg_prev * 0.995 else "유지"
                consensus_label = "종합 컨센서스" if sample_size >= 5 else f"최근 갱신 리포트 평균(표본 {sample_size}건 부족)"
                broker_log_str += f"   => 📊 [{consensus_label} 판정] 이전 평균 {avg_prev:,.0f}원 ➡️ 현재 평균 {avg_curr:,.0f}원 ({tp_trend})\n"

    # 6. 밸류에이션 체제 분류
    normal_holdings, financial_holdings = fetch_holding_ticker_list_from_db()
    is_financial = any(kw in name for kw in ['금융지주']) or (ticker in financial_holdings)
    is_holding = (any(kw in name for kw in ['지주', '홀딩스']) or (ticker in normal_holdings)) and not is_financial

    current_per = (current_price / eps_val) if (eps_val and eps_val > 0) else 999.0
    PER_METHOD_LIMIT = 80.0

    if bps_val is None or eps_val is None:
        regime = "TECHNICAL_ONLY"
    elif is_holding or is_financial:
        regime = "NAV_ANCHOR"
    elif is_cyclical and bps_val and bps_val > 0:
        regime = "CYCLICAL_BLEND_CANDIDATE"
    elif eps_val <= 0:
        regime = "DEFICIT_TECHNICAL"
    elif current_per > PER_METHOD_LIMIT:
        regime = "CONSENSUS_ANCHOR"
    else:
        regime = "STANDARD_PER"

    # 7. 밸류에이션 연산
    structural_warning = ""
    data_incomplete = False
    conservative_bps = bps_val if bps_val else 0.0
    omega_val = 0.8 if regime in ["NAV_ANCHOR", "CYCLICAL_NAV_ANCHOR", "CYCLICAL_BLEND_CANDIDATE"] else 0.7
    tp_l = 0.0
    fallback_penalty_flag = False
    fallback_blend_flag = False
    monte_carlo_capped_flag = False

    if bps_val is not None:
        tp_l = bps_val + (bps_val * (expected_roe - required_return) / (1 + required_return - omega_val))
        tp_l = max(tp_l, bps_val * 0.2)

    if regime == "TECHNICAL_ONLY":
        tp_m = mc_res["P50"] if mc_res["P50"] > 0 else current_price * 1.10
        tp_l = current_price * 1.15
        fund_type = "BPS/EPS 데이터 누락 (기술적 밴드 대체)"
        structural_warning = "⚠️ [핵심 데이터 누락] 재무 데이터 누락으로 기술적 밴드 연산으로 갈음합니다."
        data_incomplete = True

    elif regime == "DEFICIT_TECHNICAL":
        tp_m = mc_res["P50"] if mc_res["P50"] > 0 else current_price * 1.10
        tp_l = current_price * 1.15
        fund_type = "적자 운영 기업 (기술적 밴드 대용)"
        bps_discount = 0.8 if len(eps_history) >= 2 and eps_history[-1] < 0 and eps_history[0] < 0 and eps_history[-1] < eps_history[0] else 1.0
        conservative_bps = bps_val * bps_discount

    elif regime == "CYCLICAL_BLEND_CANDIDATE":
        target_pbr = 0.2 + 0.8 / (1.0 + np.exp(-20.0 * (expected_roe - 0.05)))
        tp_nav = bps_val * target_pbr

        growth_pct_val = max(eps_growth * 100, 5.0)
        if float_ind_per > 0:
            base_cap = max(8.0, min(float_ind_per * 0.8, PER_CAP_CEILING))
            dynamic_per_cap = max(base_cap, min(growth_pct_val * 1.2, 40.0))
            eps_multiplier = (1 + np.log1p(eps_growth)) if eps_growth > 0 else (1 + eps_growth)
            adjusted_ind_per = min(float_ind_per * eps_multiplier, dynamic_per_cap)
        else:
            adjusted_ind_per = min(max(8.0, growth_pct_val * 0.8), NO_IND_PER_CAP)

        tp_per = eps_val * adjusted_ind_per if eps_val > 0 else 0.0

        current_roe = eps_val / bps_val
        weight_per = 1.0 / (1.0 + np.exp(-150 * (current_roe - 0.025)))
        weight_nav = 1.0 - weight_per
        tp_m = (tp_nav * weight_nav) + (tp_per * weight_per)

        if weight_per < 0.05:
            regime = "CYCLICAL_NAV_ANCHOR"
            fund_type = f"시클리컬 자산가치 앵커링 (PBR {target_pbr:.2f}배)"
            structural_warning = f"⚠️ [자산가치 폴백] 중앙값 ROE({current_roe*100:.1f}%)가 낮아 PBR 목표가({tp_nav:,.0f}원) 중심으로 평가되었습니다. "
            fallback_penalty_flag = True
        elif weight_nav < 0.05:
            regime = "STANDARD_PER"
            fund_type = "정상화 EPS 상대 가치 (시클리컬 평균 가치 적용)"
            structural_warning = f"⚠️ [시클리컬 밸류에이션] 최근 4년 중앙값 EPS({eps_val:,.0f}원) 기반 PER 타겟({tp_per:,.0f}원)이 적용되었습니다. "
        else:
            regime = "CYCLICAL_BLEND"
            fund_type = f"시클리컬 하이브리드 모델 (PBR {weight_nav*100:.0f}% + PER {weight_per*100:.0f}%)"
            structural_warning = f"⚠️ [시클리컬 완충구간] PBR 목표가와 PER 목표가를 가중평균({tp_m:,.0f}원)했습니다. "
            fallback_blend_flag = True

        conservative_bps = bps_val
        tp_l = max(bps_val + (bps_val * (expected_roe - required_return) / (1 + required_return - omega_val)), bps_val * 0.2)

        if normalized_eps_applied and blend_log_str:
            structural_warning += f"장기가치 산출 시 {blend_log_str} 하이브리드 ROE가 사용되었습니다. "
        if surge_warning_text:
            structural_warning += surge_warning_text

    elif regime == "NAV_ANCHOR":
        if is_financial:
            target_pbr_financial = max(0.4, min(expected_roe / required_return, 1.2))
            tp_m = bps_val * target_pbr_financial
            fund_type = f"금융지주 특수 모델 (Target PBR {target_pbr_financial:.2f}배)"
            structural_warning = f"⚠️ [금융지주 밸류에이션] ROE({expected_roe*100:.1f}%) 연동 적정 PBR 산출."
        else:
            effective_bps = bps_val * 0.5
            tp_m = effective_bps
            fund_type = "일반 지주사 특수 모델 (NAV 50% 할인 앵커링)"
            structural_warning = f"⚠️ [지주사 디스카운트] 타겟 PBR 0.5 수준({tp_m:,.0f}원) 앵커링."
            conservative_bps = effective_bps
            tp_l = max(effective_bps + (effective_bps * (expected_roe - required_return) / (1 + required_return - omega_val)), effective_bps * 0.2)

    elif regime == "CONSENSUS_ANCHOR":
        if avg_curr > 0:
            tp_m = avg_curr
            fund_type = f"PER 방식 부적합 (현재 PER {current_per:.0f}배) ➡️ 시장 컨센서스 앵커링"
            structural_warning = f"⚠️ [PER 연산 무력화] 현재 PER({current_per:.0f}배)이 80배를 초과해 증권사 평균 목표가({avg_curr:,.0f}원)를 채택합니다."
        else:
            tp_m = mc_res["P50"] if mc_res["P50"] > 0 else current_price * 1.10
            fund_type = "PER 80배 초과 및 컨센서스 부재 (기술적 밴드 폴백)"
            structural_warning = "⚠️ [PER 무력화] 컨센서스 데이터가 없어 기술적 밴드(P50)로 대용합니다."

    elif regime == "STANDARD_PER":
        growth_pct_val = max(eps_growth * 100, 5.0)
        if not is_turnaround_base_effect and fund.get('forward_eps_e') is not None and eps_history and eps_history[-1] > 0:
            forward_growth_pct = ((fund['forward_eps_e'] - eps_history[-1]) / abs(eps_history[-1])) * 100
            growth_pct_val = max(growth_pct_val, min(forward_growth_pct, 50.0), 5.0)

        if float_ind_per > 0:
            base_cap = max(8.0, min(float_ind_per * 0.8, PER_CAP_CEILING))
            dynamic_per_cap = max(base_cap, min(growth_pct_val * 1.2, PER_CAP_CEILING))
            eps_multiplier = (1 + np.log1p(eps_growth)) if eps_growth > 0 else (1 + eps_growth)
            adjusted_ind_per = float_ind_per * eps_multiplier
        else:
            dynamic_per_cap = NO_IND_PER_CAP
            adjusted_ind_per = min(max(8.0, growth_pct_val * 0.8), NO_IND_PER_CAP)

        if adjusted_ind_per > dynamic_per_cap:
            fund_type = "상대 가치 (Value Trap 방어 캡 적용)"
            structural_warning = f"⚠️ [Value Trap 방어] 시스템 한계 PER {dynamic_per_cap:.1f}배로 밸류에이션을 억제합니다."
            tp_m = eps_val * dynamic_per_cap
        else:
            fund_type = "기본 상대 가치" if float_ind_per > 0 else f"업종 PER 부재 (보수적 PER {adjusted_ind_per:.1f}배 참고치)"
            tp_m = eps_val * adjusted_ind_per

        if surge_warning_text:
            structural_warning += surge_warning_text

    # 몬테카를로 오버슈팅 억제: P95 초과 시 P75로 보수적 캡핑
    if mc_res["P95"] > 0 and tp_m > mc_res["P95"]:
        tp_m_original = tp_m
        tp_m = mc_res["P75"] if mc_res["P75"] > 0 else mc_res["P50"]
        monte_carlo_capped_flag = True
        structural_warning += f"⚠️ [몬테카를로 오버슈팅 억제] 퀀트 수치({tp_m_original:,.0f}원)가 P95({mc_res['P95']:,.0f}원)를 초과해 보수적 상단 P75({tp_m:,.0f}원)로 보정되었습니다. "

    if normalization_skipped_warning:
        structural_warning += normalization_skipped_warning

    # 8. 3x3 교차검증 매트릭스 (컨센서스 부재 시 분리)
    eps_e_trend = "유지"
    if len(eps_history) >= 2:
        if eps_history[-1] > eps_history[-2] * 1.05:
            eps_e_trend = "상향"
        elif eps_history[-1] < eps_history[-2] * 0.95:
            eps_e_trend = "하향"

    if tp_trend == "부재":
        if eps_e_trend == "상향":
            cross_signal, tier, penalty = "No Consensus / 실적 상향 (증권사 리포트 부재, 실적 추세만 양호)", "Tier 1 (Pass)", 0
        elif eps_e_trend == "하향":
            cross_signal, tier, penalty = "No Consensus / 실적 하향 (증권사 리포트 부재, 실적 둔화 주의)", "Tier 2 (Warning)", -10
        else:
            cross_signal, tier, penalty = "No Consensus / 실적 유지 (증권사 리포트 부재, 중립)", "Tier 1 (Pass)", 0
    elif "상향" in tp_trend:
        if "상향" in eps_e_trend:
            cross_signal, tier, penalty = "True Bull (목표가 컨센상향 + 실적 상향 ➡️ 건전한 동반 성장)", "Tier 1 (Pass)", 0
        elif "하향" in eps_e_trend:
            cross_signal, tier, penalty = "Critical Value Trap (목표가 컨센상향 + 실적 하향 ➡️ 목표가 거품 리스크)", "Tier 3 (Fatal)", -20
        else:
            cross_signal, tier, penalty = "Momentum Driven (목표가 컨센상향 + 실적 유지 ➡️ 수급 주도 모멘텀)", "Tier 1 (Pass)", -5
    elif "하향" in tp_trend:
        if "상향" in eps_e_trend:
            cross_signal, tier, penalty = "Hidden Turnaround (목표가 컨센하향 + 실적 상향 ➡️ 소외 우량주)", "Tier 1 (Pass)", 10
        elif "하향" in eps_e_trend:
            cross_signal, tier, penalty = "Genuine Bear (목표가 컨센하향 + 실적 하향 ➡️ 구조적 침체)", "Tier 3 (Fatal)", 0
        else:
            cross_signal, tier, penalty = "Sentiment Driven Drop (목표가 컨센하향 + 실적 유지 ➡️ 심리적 과매도)", "Tier 2 (Warning)", 0
    else:
        if "상향" in eps_e_trend:
            cross_signal, tier, penalty = "Quiet Accumulation (목표가 컨센유지 + 실적 상향 ➡️ 선취매 구간)", "Tier 1 (Pass)", 5
        elif "하향" in eps_e_trend:
            cross_signal, tier, penalty = "Hidden Value Trap (목표가 컨센유지 + 실적 하향 ➡️ 눈치보기 하락장)", "Tier 2 (Warning)", -10
        else:
            cross_signal, tier, penalty = "Neutral (목표가 컨센유지 + 실적 유지 ➡️ 뚜렷한 방향성 없음)", "Tier 1 (Pass)", 0

    if is_discovery_mode and tier == "Tier 3 (Fatal)":
        return {"ticker": ticker, "name": name, "status": "KILLED", "reason": f"{cross_signal} ({tier} 치명적 리스크 제어 작동)"}

    if is_discovery_mode:
        if data_incomplete:
            pass
        elif regime == "DEFICIT_TECHNICAL":
            if current_price > 0 and conservative_bps < current_price:
                return None
        else:
            if current_price > 0 and (tp_m <= current_price or tp_l <= current_price):
                return None

    is_flag_m_inv = (tp_s > tp_m and tp_m > 0)
    is_flag_l_inv = (tp_m > tp_l and tp_l > 0)
    flag_m = f"⚠️역전됨 (단기 모멘텀 {tp_s:,.0f}원 대비 중기 가치가 낮음)" if is_flag_m_inv else "정상"
    flag_l = f"⚠️역전됨 (중기 가치 대비 장기 RIM 가치({tp_l:,.0f}원)가 낮음)" if is_flag_l_inv else "정상"

    # 9. 4분면 매핑 진단 (업종 PER 부재 또는 캡핑 시 상대가치 판정 분리)
    quadrant_str = "정상"
    is_overvalued_flag = False
    relative_val_valid = (float_ind_per > 0 and not monte_carlo_capped_flag and regime in ("STANDARD_PER", "CYCLICAL_BLEND", "CYCLICAL_NAV_ANCHOR", "NAV_ANCHOR"))

    if tp_m > 0 and tp_l > 0 and current_price > 0:
        m_gap = (tp_m - current_price) / current_price
        l_gap = (tp_l - current_price) / current_price

        if not relative_val_valid:
            abs_label = "절대가치(RIM) 저평가" if l_gap > 0 else "절대가치(RIM) 고평가"
            quadrant_str = f"상대가치 산출 불가(참고치) / {abs_label}"
            if l_gap <= 0:
                is_overvalued_flag = True
        else:
            if m_gap > 0 and l_gap > 0:
                quadrant_str = "저평가 국면 (상대/절대 모두 저평가)"
            elif m_gap > 0 and l_gap <= 0:
                quadrant_str = "성장 프리미엄 (상대가치 저평가, 절대가치 고평가)"
            elif m_gap <= 0 and l_gap > 0:
                quadrant_str = "가치 함정 의심 (상대가치 고평가, 절대가치 저평가)"
            else:
                quadrant_str = "고평가 국면 (상대/절대 모두 고평가)"
                is_overvalued_flag = True

    confidence_reasons = []
    if tier == "Tier 3 (Fatal)":
        confidence_reasons.append("3x3 매트릭스 치명적 위험 침체 국면(Tier 3) 진입")
    elif tier == "Tier 2 (Warning)":
        confidence_reasons.append("3x3 매트릭스 밸류 트랩 및 심리 과매도 경고 국면(Tier 2) 진입")
    if fallback_penalty_flag:
        confidence_reasons.append("자산가치 폴백 (장부단 손상차손/영업권 과대계상 리스크 반영)")
    if fallback_blend_flag:
        confidence_reasons.append("자산가치 블렌딩 (수익성 저하에 따른 장부단 훼손 리스크 일부 반영)")
    if monte_carlo_capped_flag:
        confidence_reasons.append("몬테카를로 P75 상한 캡핑 작동 (수학적 오버슈팅 방지)")
    if is_flag_l_inv:
        confidence_reasons.append("장기 가치 선행 역전 현상 감지 (중기 가치 > 장기 RIM 내재가치)")
    if is_flag_m_inv:
        confidence_reasons.append("중기 모멘텀 역전 현상 감지 (단기 밴드 상단 > 중기 적정가)")
    if is_overvalued_flag:
        confidence_reasons.append("4분면 진단 상 고평가 국면 진입")
    if bool(structural_warning):
        confidence_reasons.append(f"구조적 밸류에이션 변형 작동 ({structural_warning.replace('⚠️', '').strip()})")
    if data_incomplete:
        confidence_reasons.append("기업의 핵심 재무 팩트 데이터(EPS/BPS) 누락 발생")

    risk_flags = len(confidence_reasons)
    calibrated_map = get_calibrated_confidence()
    if risk_flags in calibrated_map:
        system_confidence = calibrated_map[risk_flags]["rate"]
        confidence_note = f" (스크랩북 종료 {calibrated_map[risk_flags]['count']}건 실측 기반 자동 갱신)"
    else:
        system_confidence = max(30, 90 - risk_flags * 15)
        confidence_note = " (스크랩북 실측 미달, 예비 추정치)"

    reasons_str = " | ".join(confidence_reasons) if confidence_reasons else "없음 (최상위 안정 규격 충족)"
    struct_warn_line = f"   - 구조적 분석: {structural_warning}\n" if structural_warning else ""
    bps_disp_val = f"{bps_val:,.0f}원" if bps_val is not None else "데이터 누락"

    consensus_log = ""
    if avg_curr > 0 and tp_m > 0 and regime != "CONSENSUS_ANCHOR":
        divergence = (tp_m - avg_curr) / avg_curr
        consensus_log = f"   - ⚖️ {consensus_label} 교차검증: 시장 평균 목표가 {avg_curr:,.0f}원(추세: {tp_trend}) vs 퀀트 중기 적정가 {tp_m:,.0f}원 (괴리율: {divergence*100:+.1f}%) ➡️ 판정 (페널티 계수: {penalty}%)\n"

    calc_result_log = (
        f"▶ 분석 기준 투자기간: {investment_horizon}\n"
        f"▶ 리스크 팩트 (k={user_k:.1f}): 단기손절 {sl_s:,.0f}원 | 중기손절 {sl_m:,.0f}원 | 장기손절 {sl_l:,.0f}원\n"
        f"▶ [🎲 몬테카를로 시뮬레이션 확률 밴드 (5,000회 연산)]:\n"
        f"   - 단기(20일) P5 손절지지선: {mc_res_s['P5']:,.0f}원 | P50 중앙값: {mc_res_s['P50']:,.0f}원 | P75 상단: {mc_res_s['P75']:,.0f}원 | P95 확장상한: {mc_res_s['P95']:,.0f}원\n"
        f"   - 중기(60일) P5 손절지지선: {mc_res['P5']:,.0f}원 | P50 적정가: {mc_res['P50']:,.0f}원 | P75 상단: {mc_res['P75']:,.0f}원 | P95 확장상한: {mc_res['P95']:,.0f}원\n"
        f"▶ [최종 채택 목표가]\n"
        f"   - 단기 목표가: {tp_s:,.0f}원\n"
        f"   - 중기 목표가: {tp_m:,.0f}원\n"
        f"   - 장기 목표가: {tp_l:,.0f}원\n"
        f"▶ [퀀트 엔진 내부 검증 로그 (리스크 플래그)]:\n"
        f"   - 밸류에이션 모델 타입: [{regime}] {fund_type}\n"
        f"   - 데이터 소스 엔진: {fund.get('consensus_source')}\n"
        f"{struct_warn_line}"
        f"   - 4분면 매핑 진단: {quadrant_str}\n"
        f"   - 중기 시그널 상태: {flag_m}\n"
        f"   - 장기 시그널 상태: {flag_l}\n"
        f"   - 🧭 3x3 트렌드 매트릭스 판정: {tier} | 시그널: {cross_signal}\n"
        f"   - 🧮 시스템 신뢰도 점수(파이썬 산출, 감점요인 {risk_flags}개): {system_confidence}%{confidence_note}\n"
        f"   - 🧩 시스템 신뢰도 감점 내역: {reasons_str}\n"
        f"{consensus_log}"
        f"   - 참고 원본 BPS: {bps_disp_val}\n"
        f"{broker_log_str}"
    )

    raw_eps = fund.get('eps')
    raw_eps_str = f"{raw_eps:,}원" if raw_eps is not None else "데이터 누락"
    norm_eps_note = f" (시클리컬 4년 중앙값 정상화 EPS: {eps_val:,}원)" if normalized_eps_applied and eps_val is not None else ""
    bps_str = f"{bps_val:,}원" if bps_val is not None else "데이터 누락"

    tech_data_str = f"[{name} ({ticker})]\n"
    if tech:
        tech_data_str += f"- 차트/리스크: 현재가 {tech['current']:,.0f} | Beta {beta:.2f} | 20일선 {tech['ma20']:,.0f} | 60일선 {tech['ma60']:,.0f} | MACD {tech['macd']:,.2f} | 변동성(20/60/250일): {daily_vol_20*100:.1f}%/{daily_vol_60*100:.1f}%/{daily_vol_250*100:.1f}%\n"

    fund_str = f"- 업종명: {industry_name} (시클리컬 여부: {'예' if is_cyclical else '아니오'})\n"
    fund_str += f"- 재무 비율: PER {fund.get('per', '-')} (업종PER {fund.get('industry_per', '-')}) | PBR {fund.get('pbr', '-')} | TTM EPS {raw_eps_str}{norm_eps_note} | BPS {bps_str}\n"
    fund_str += f"- 분기 실적 추세: 매출액(억원) {fund.get('sales_history', [])} | 영업이익(억원) {fund.get('op_history', [])} | 단일분기 EPS(원) {fund.get('eps_history', [])} | ROE(%, 4분기 누적/연환산) {fund.get('roe_history', [])}\n"
    fund_str += f"- {fund.get('supply_demand', '수급 정보 없음')}\n"

    tech_data_str += fund_str
    tech_data_str += f"{calc_result_log}\n- 뉴스/공시 요약본:\n{lite_summary}\n\n"

    return {
        "ticker": ticker,
        "name": name,
        "tp_s": tp_s, "tp_m": tp_m, "tp_l": tp_l,
        "sl_s": sl_s, "sl_m": sl_m, "sl_l": sl_l,
        "current_price": current_price,
        "conservative_bps": conservative_bps,
        "tech_data_str": tech_data_str,
        "is_flag_m_inv": is_flag_m_inv,
        "is_flag_l_inv": is_flag_l_inv,
        "quadrant_str": quadrant_str,
        "risk_flags": risk_flags,
        "system_confidence": system_confidence,
        "reasons_str": reasons_str,
        "status": "PASSED"
    }


def run_single_portfolio_diagnosis(p_row, eval_horizon, user_k, price_map_watch, analyst_universe, my_stock_news_pool):
    c, conn = storage.c, storage.conn
    p_id, name, is_owned, avg_price, quantity, _, _, _, _, _, _, _, _, _, _, ticker, _, _, _ = p_row
    code = re.sub(r'[^\d]', '', ticker or "")
    if len(code) != 6:
        return p_id, name, False, f"유효하지 않은 종목코드 ('{ticker}')"

    current = price_map_watch.get(code, {}).get("current", 0.0)

    try:
        data_dict = process_single_ticker(code, eval_horizon, user_k, False, analyst_universe)
    except Exception as e:
        return p_id, name, False, f"퀀트 연산 예외: {e}"

    if not data_dict:
        return p_id, name, False, "네이버 금융/차트 데이터 수집 실패"

    if current <= 0:
        current = data_dict.get("current_price", 0.0)

    extra_ctx = f"\n현재가: {current:,.0f}\n"
    if is_owned and avg_price > 0 and current > 0:
        extra_ctx += f"[내 계좌 정보] 보유 중 | 평단가: {avg_price:,.0f} | 현재 수익률: {((current - avg_price) / avg_price * 100):+.1f}%\n"
        opinion_choices = "[추가매수 / 유지 / 비중축소 / 손절]"
        position_guide = "계좌 수익률과 주가의 위치를 참고하여 추가매수/유지/비중축소/손절 여부를 권고하십시오."
    elif is_owned:
        extra_ctx += "[내 계좌 정보] 보유 중 (평단가 미입력)\n"
        opinion_choices = "[추가매수 / 유지 / 비중축소 / 손절]"
        position_guide = "현재 보유 중인 종목이므로 추가매수/유지/비중축소/손절 여부를 권고하십시오."
    else:
        extra_ctx += "[내 계좌 정보] 미보유 (신규 매수 검토 중)\n"
        opinion_choices = "[매수 / 분할매수 / 관망 / 진입 보류]"
        position_guide = "현재 미보유 상태이므로 신규 진입 관점에서 매수/분할매수/관망/진입 보류 중 하나를 권고하십시오. ('유지', '비중축소', '손절' 같은 보유자용 표현은 절대 쓰지 마십시오.)"

    target_news = my_stock_news_pool.get(name, [])
    if target_news:
        extra_ctx += f"\n[{name} 최근 핵심 뉴스 요약 및 모멘텀 소스]\n"
        extra_ctx += "\n".join([f"- 제목: {n['title']}\n  내용: {n.get('summary', '')}" for n in target_news[:5]])
        extra_ctx += "\n"

    if "단기" in eval_horizon:
        persona_t5 = "단기 스윙 트레이더"
        t5_strategy = "▶ [단기 전략]: 파이썬 로그의 몬테카를로 확률 밴드, 20일 수급 및 차트 흐름 위주로 판단하십시오."
    elif "중기" in eval_horizon:
        persona_t5 = "가치/성장 투자 애널리스트"
        t5_strategy = "▶ [중기 전략]: 실적 증감 추세, 선행 이익 가이드라인, 몬테카를로 P50 적정가 및 4분면 매핑 진단에 집중하십시오."
    else:
        persona_t5 = "장기 구조적 매크로 전략가"
        t5_strategy = "▶ [장기 전략]: 본질적 잔여이익 펀더멘털과 장기 ROE(E)에 집중하십시오."



    prompt = build_diagnosis_prompt(
        name, data_dict, extra_ctx, persona_t5, eval_horizon, t5_strategy, position_guide, opinion_choices
    )

    report = call_gemini_with_fallback(prompt, model=MODEL_NAME)
    if report.startswith("최종 실패") or report.startswith("API 호출 대기 시간 초과"):
        return p_id, name, False, report

    diagnosed_at = now_kst().strftime("%Y-%m-%d %H:%M")
    with db_write_lock:
        c.execute(
            "UPDATE portfolio SET report_text=?, tp_s=?, tp_m=?, tp_l=?, bp=?, sl_s=?, sl_m=?, sl_l=?, model_used=?, report_time=?, risk_flags=?, system_confidence=?, reasons_str=? WHERE id=?",
            (
                report,
                data_dict['tp_s'], data_dict['tp_m'], data_dict['tp_l'],
                current,
                data_dict['sl_s'], data_dict['sl_m'], data_dict['sl_l'],
                MODEL_NAME, diagnosed_at,
                data_dict.get('risk_flags', -1), data_dict.get('system_confidence', 0), data_dict.get('reasons_str', ''),
                p_id
            )
        )
        conn.commit()

    # 매매일지(Tab 7) 자동 반영용: 요약·투자의견·이유를 portfolio에 채우고 진단 이력에 남긴다.
    try:
        diagnosis_log.record_diagnosis(
            user_id="", stock_name=name, ticker=code, report_text=report,
            tp_m=data_dict.get('tp_m', 0), sl_m=data_dict.get('sl_m', 0),
            system_confidence=data_dict.get('system_confidence', 0),
            reasons_str=data_dict.get('reasons_str', ''), model_used=MODEL_NAME,
            diagnosed_at=diagnosed_at, eval_horizon=eval_horizon, portfolio_id=p_id,
        )
    except Exception as exc:
        warn_silent("진단 스냅샷 저장 실패(관심종목 진단)", exc)

    return p_id, name, True, "완료"
