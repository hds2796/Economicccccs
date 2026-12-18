"""시장 데이터 계층: 네이버 증권 · DART · 람다(드라이브 JSON) 조회와 퀀트 지표 계산."""
import io
import json
import re
import sqlite3
import zipfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

import config
from config import (
    API_GATEWAY_REALTIME_URL,
    DART_API_KEY,
    dart_init_lock,
    db_write_lock,
    NAVER_CLIENT_ID,
    NAVER_CLIENT_SECRET,
    logger,
    now_kst,
    warn_silent,
    xml_parse_lock,
    get_session,
)

# =======================================================
# 몬테카를로 시뮬레이션 (Monte Carlo Simulation, GBM)
# =======================================================
def run_monte_carlo_simulation(current_price, expected_annual_return, daily_volatility, days=60, simulations=5000):
    if current_price <= 0:
        return {"P5": 0.0, "P50": 0.0, "P75": 0.0, "P95": 0.0, "mean": 0.0}

    mu_annual = 0.45 * np.tanh(expected_annual_return / 0.45)
    mu_daily = mu_annual / 252.0
    sigma_daily = max(0.005, min(daily_volatility, 0.08))

    dt = 1.0
    rng = np.random.default_rng(42)
    random_shocks = rng.standard_normal((days, simulations))

    drift_term = (mu_daily - 0.5 * (sigma_daily ** 2)) * dt
    shock_term = sigma_daily * np.sqrt(dt) * random_shocks
    daily_factors = np.exp(drift_term + shock_term)

    price_paths = current_price * np.cumprod(daily_factors, axis=0)
    final_prices = price_paths[-1]

    return {
        "P5": float(np.percentile(final_prices, 5)),
        "P50": float(np.percentile(final_prices, 50)),
        "P75": float(np.percentile(final_prices, 75)),
        "P95": float(np.percentile(final_prices, 95)),
        "mean": float(np.mean(final_prices))
    }

# =======================================================
# 선후관계 기반 거래 결과 평가 및 신뢰도 자가 튜닝 인프라
# =======================================================
def get_horizon_levels(horizon, tp_s, tp_m, tp_l, sl_s, sl_m, sl_l):
    h = horizon or "중기"
    if "단기" in h:
        return tp_s, sl_s
    if "장기" in h:
        return tp_l, sl_l
    return tp_m, sl_m

@st.cache_data(ttl=1800)
def evaluate_trade_outcome(code, start_date_str, tp, sl):
    """저장일 이후 일봉을 날짜순으로 순회하여 선후관계(HIT/STOP/OPEN)와 고가/저가를 반환"""
    try:
        if not code or not start_date_str:
            return "OPEN", 0.0, 0.0
        url = f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count=250&requestType=0"
        res = get_session().get(url, timeout=5)
        with xml_parse_lock:
            root = ET.fromstring(res.text)
            items = root.findall('.//item')

        start_date = datetime.strptime(start_date_str.split()[0], "%Y-%m-%d").date()
        max_h, min_l = 0.0, float('inf')
        outcome = "OPEN"

        for item in items:
            data = item.attrib['data'].split('|')
            item_date = datetime.strptime(data[0], "%Y%m%d").date()
            if item_date < start_date:
                continue

            high, low = float(data[2]), float(data[3])
            if high > max_h:
                max_h = high
            if low < min_l:
                min_l = low

            if outcome == "OPEN":
                if sl > 0 and low <= sl:
                    outcome = "STOP"
                elif tp > 0 and high >= tp:
                    outcome = "HIT"

        return outcome, max_h, (min_l if min_l != float('inf') else 0.0)
    except Exception:
        return "OPEN", 0.0, 0.0

@st.cache_data(ttl=3600)
def get_calibrated_confidence():
    try:
        local_conn = sqlite3.connect('market_analysis.db', check_same_thread=False)
        local_c = local_conn.cursor()
        local_c.execute("""
            SELECT risk_flags, target_price, target_price_mid, target_price_long,
                   sl_s, sl_m, sl_l, scrap_date, ticker, horizon
            FROM scrapbook WHERE risk_flags >= 0
        """)
        rows = local_c.fetchall()
        local_conn.close()
    except Exception as exc:
        warn_silent("신뢰도 캘리브레이션 조회 실패(예비 추정치로 대체)", exc)
        return {}

    bucket = {}
    for rf_raw, tp_s, tp_m, tp_l, sl_s, sl_m, sl_l, s_date, ticker, horizon in rows:
        try:
            rf = int(rf_raw)
        except (ValueError, TypeError):
            continue

        code = re.sub(r'[^\d]', '', ticker or "")
        tp, sl = get_horizon_levels(horizon, tp_s, tp_m, tp_l, sl_s, sl_m, sl_l)
        outcome, _, _ = evaluate_trade_outcome(code, s_date, tp, sl)

        if outcome in ("HIT", "STOP"):
            bucket.setdefault(rf, {"resolved": 0, "hit": 0})
            bucket[rf]["resolved"] += 1
            if outcome == "HIT":
                bucket[rf]["hit"] += 1

    result = {}
    for rf, b in bucket.items():
        if b["resolved"] >= 5:
            result[rf] = {
                "rate": round(b["hit"] / b["resolved"] * 100),
                "count": b["resolved"]
            }
    return result


# =======================================================
# CAPM 전용 매크로 지표 추출
# =======================================================
@st.cache_data(ttl=3600)
def get_kospi_returns():
    try:
        url = "https://fchart.stock.naver.com/sise.nhn?symbol=KOSPI&timeframe=day&count=250&requestType=0"
        res = get_session().get(url, timeout=5)
        with xml_parse_lock:
            root = ET.fromstring(res.text)
            items = root.findall('.//item')
        dates, prices = [], []
        for item in items:
            data = item.attrib['data'].split('|')
            dates.append(datetime.strptime(data[0], "%Y%m%d"))
            prices.append(float(data[4]))
        df = pd.DataFrame({"kospi_close": prices}, index=dates)
        df["kospi_return"] = df["kospi_close"].pct_change()
        return df["kospi_return"].dropna()
    except Exception:
        return pd.Series(dtype=float)

@st.cache_data(ttl=3600)
def get_risk_free_rate():
    try:
        url = "https://finance.naver.com/marketindex/interestDailyQuote.naver?marketindexCd=IRR_GOVT10Y"
        res = get_session().get(url, timeout=5)
        soup = BeautifulSoup(res.text, "html.parser")
        val = soup.select_one("div.head_info > span.value").text.strip()
        rf_rate = float(val) / 100
        if rf_rate > 0.10 or rf_rate <= 0:
            return 0.032
        return rf_rate
    except Exception:
        return 0.032


# =======================================================
# 데이터 가공 및 팩트 추출 유틸
# =======================================================
@st.cache_data(ttl=600)
def get_dart_filings(stock_code):
    if not DART_API_KEY:
        return "DART API 키 없음"
    try:
        local_conn = sqlite3.connect('market_analysis.db', check_same_thread=False)
        local_c = local_conn.cursor()
        local_c.execute("SELECT corp_code FROM dart_corp_codes WHERE stock_code = ?", (stock_code,))
        row = local_c.fetchone()
        local_conn.close()

        if not row:
            if ensure_dart_codes_loaded():
                local_conn = sqlite3.connect('market_analysis.db', check_same_thread=False)
                local_c = local_conn.cursor()
                local_c.execute("SELECT corp_code FROM dart_corp_codes WHERE stock_code = ?", (stock_code,))
                row = local_c.fetchone()
                local_conn.close()

        if not row:
            return "DART 매핑 데이터 없음"

        bgn_de = (now_kst() - timedelta(days=90)).strftime("%Y%m%d")
        url = f"https://opendart.fss.or.kr/api/list.json?crtfc_key={DART_API_KEY}&corp_code={row[0]}&bgn_de={bgn_de}&page_count=5"
        session = get_session()
        res = session.get(url, timeout=10).json()
        if res.get("status") == "000":
            return "\n".join([f"- [{i['rcept_dt']}] {i['report_nm']}" for i in res.get("list", [])])
        if res.get("status") == "013":
            return "최근 3개월 주요 공시 없음"
        return f"DART 응답 코드({res.get('status')}): {res.get('message', '조회 실패')}"
    except Exception as e:
        return f"DART 조회 실패 ({e})"



@st.cache_data(ttl=600)
def get_advanced_fundamental_data(code):
    data = {
        "per": "-", "pbr": "-", "eps": None, "bps": None, "industry_per": "-", "industry_name": "분류 안됨",
        "quarter_trend": "정보 없음", "supply_demand": "수급 정보 없음",
        "sales_history": [], "op_history": [], "eps_history": [], "roe_history": [], "annual_eps_history": [], "annual_pbr_history": [],
        "forward_eps_e": None, "forward_roe_e": None, "consensus_source": "Past Actual (A)"
    }
    ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
    m_headers = {'User-Agent': ua, 'Referer': 'https://m.stock.naver.com/'}
    pc_headers = {'User-Agent': ua, 'Referer': 'https://finance.naver.com/'}
    session = get_session()

    def parse_num(text):
        cleaned = re.sub(r'[^\d.\-]', '', str(text or ''))
        try:
            return float(cleaned) if cleaned and cleaned not in ('-', '.') else None
        except ValueError:
            return None

    def parse_mobile_finance(fin_json):
        """네이버 모바일 재무 JSON(finance/quarter, finance/annual) 파싱"""
        out = {}
        fin_info = fin_json.get("financeInfo") if isinstance(fin_json, dict) else None
        if not fin_info:
            return out
        title_list = fin_info.get("trTitleList", [])
        row_list = fin_info.get("rowList", [])

        actual_keys = [t.get("key") for t in title_list if t.get("key") and str(t.get("isConsensus", "N")).upper() != "Y"]
        consensus_keys = [t.get("key") for t in title_list if t.get("key") and str(t.get("isConsensus", "N")).upper() == "Y"]

        for row in row_list:
            r_title = str(row.get("title", "")).strip()
            cols = row.get("columns", {})
            actual_vals = []
            for k in actual_keys:
                cell = cols.get(k, {})
                v = parse_num(cell.get("value") if isinstance(cell, dict) else cell)
                if v is not None:
                    actual_vals.append(v)

            cons_val = None
            for k in consensus_keys:
                cell = cols.get(k, {})
                v = parse_num(cell.get("value") if isinstance(cell, dict) else cell)
                if v is not None:
                    cons_val = v
                    break

            out[r_title] = {"actual": actual_vals, "consensus": cons_val}
        return out

    # 1. [우선] 네이버 모바일 JSON API: 기본 지표 (EPS, BPS, PER, PBR, 업종)
    try:
        m_int = session.get(f"https://m.stock.naver.com/api/stock/{code}/integration", headers=m_headers, timeout=5).json()
        for info in m_int.get("totalInfos", []):
            key = info.get("code", "")
            val = info.get("value", "")
            if key == "eps":
                data["eps"] = parse_num(val)
            elif key == "bps":
                data["bps"] = parse_num(val)
            elif key == "per":
                cleaned_per = str(val).replace("배", "").strip()
                if cleaned_per:
                    data["per"] = cleaned_per
            elif key == "pbr":
                cleaned_pbr = str(val).replace("배", "").strip()
                if cleaned_pbr:
                    data["pbr"] = cleaned_pbr
            elif key == "cnsEps":
                if (v := parse_num(val)) is not None:
                    data["forward_eps_e"] = v
                    data["consensus_source"] = "Forward Estimate (Mobile API)"

        if ind_info := m_int.get("industryCompareInfo"):
            if ind_name := ind_info.get("industryName"):
                data["industry_name"] = ind_name
            if ind_per := ind_info.get("industryPer"):
                data["industry_per"] = str(ind_per).replace("배", "").strip()
    except Exception:
        pass

    # 2. [우선] 네이버 모바일 JSON API: 분기 실적 (매출, 영업이익, EPS, ROE, BPS)
    try:
        q_json = session.get(f"https://m.stock.naver.com/api/stock/{code}/finance/quarter", headers=m_headers, timeout=5).json()
        q_parsed = parse_mobile_finance(q_json)
        if q_parsed:
            data["quarter_trend"] = "모바일 분기실적 JSON 파싱 완료"
            for r_title, vals in q_parsed.items():
                act = vals["actual"]
                if r_title == "매출액" and act:
                    data["sales_history"] = act[-3:]
                elif r_title == "영업이익" and act:
                    data["op_history"] = act[-3:]
                elif "EPS" in r_title and act:
                    data["eps_history"] = act[-3:]
                    if data["eps"] is None:
                        data["eps"] = act[-1]
                elif "BPS" in r_title and act:
                    if data["bps"] is None:
                        data["bps"] = act[-1]
                elif r_title == "ROE" and act:
                    data["roe_history"] = act[-3:]
    except Exception:
        pass

    # 3. [우선] 네이버 모바일 JSON API: 연간 실적 (시클리컬 4년 EPS, 선행 EPS/ROE)
    try:
        a_json = session.get(f"https://m.stock.naver.com/api/stock/{code}/finance/annual", headers=m_headers, timeout=5).json()
        a_parsed = parse_mobile_finance(a_json)
        if a_parsed:
            for r_title, vals in a_parsed.items():
                act, cons = vals["actual"], vals["consensus"]
                if "EPS" in r_title:
                    if act:
                        data["annual_eps_history"] = act[-4:]
                        if data["eps"] is None:
                            data["eps"] = act[-1]
                    if data["forward_eps_e"] is None and cons is not None:
                        data["forward_eps_e"] = cons
                        data["consensus_source"] = "Forward Estimate (Annual E)"
                elif "BPS" in r_title and act and data["bps"] is None:
                    data["bps"] = act[-1]
                elif "PBR" in r_title and act:
                    data["annual_pbr_history"] = [v for v in act[-4:] if v > 0]
                elif "ROE" in r_title:
                    if not data["roe_history"] and act:
                        data["roe_history"] = act[-3:]
                    if data["forward_roe_e"] is None and cons is not None:
                        data["forward_roe_e"] = cons
    except Exception:
        pass

    # 4. [우선] 네이버 모바일 JSON API: 기관/외국인 수급 (최근 5일/20일)
    try:
        t_res = session.get(f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=20&page=1", headers=m_headers, timeout=5).json()
        trend_rows = t_res if isinstance(t_res, list) else (t_res.get("datas") or t_res.get("dealTrendInfos") or [])
        inst_sum_5, fore_sum_5, inst_sum_20, fore_sum_20, count = 0, 0, 0, 0, 0
        for row in trend_rows[:20]:
            i_v = parse_num(row.get("organPureBuyQuant"))
            f_v = parse_num(row.get("foreignerPureBuyQuant"))
            if i_v is None and f_v is None:
                continue
            i_int = int(i_v or 0)
            f_int = int(f_v or 0)
            if count < 5:
                inst_sum_5 += i_int
                fore_sum_5 += f_int
            inst_sum_20 += i_int
            fore_sum_20 += f_int
            count += 1
        if count > 0:
            data["supply_demand"] = f"[수급 동향] 최근 5일(기관 {inst_sum_5:+,}주 / 외인 {fore_sum_5:+,}주) | 최근 20일(기관 {inst_sum_20:+,}주 / 외인 {fore_sum_20:+,}주)"
    except Exception:
        pass

    # 5. [보완/폴백] 동일업종 PER·업종명 또는 누락 항목만 PC 네이버 금융에서 보완
    if data["industry_per"] == "-" or data["industry_name"] == "분류 안됨" or data["eps"] is None or data["bps"] is None:
        try:
            url = f"https://finance.naver.com/item/main.naver?code={code}"
            res = session.get(url, headers=pc_headers, timeout=5)
            soup = BeautifulSoup(res.content.decode('euc-kr', 'ignore'), "html.parser")

            if data["industry_name"] == "분류 안됨":
                trade_compare = soup.find("div", class_="trade_compare")
                if trade_compare:
                    th_tags = trade_compare.find_all("th", scope="col")
                    if th_tags and th_tags[0].find("a"):
                        data["industry_name"] = th_tags[0].find("a").get_text().strip()

            if data["industry_per"] == "-":
                for th in soup.find_all("th"):
                    if "동일업종 PER" in th.get_text():
                        td = th.find_next("td")
                        if td:
                            data["industry_per"] = td.get_text().strip().replace('배', '')
                            break

            if data["eps"] is None and (eps_elem := soup.find(id="_eps")):
                data["eps"] = parse_num(eps_elem.get_text())
            if data["per"] == "-" and (per_elem := soup.find(id="_per")):
                data["per"] = per_elem.get_text().strip()
        except Exception:
            pass

    if data.get("forward_roe_e") is None:
        if data.get("forward_eps_e") is not None and data.get("bps") is not None and data["bps"] > 0:
            data["forward_roe_e"] = round((data["forward_eps_e"] / data["bps"]) * 100, 2)

    return data



@st.cache_data(ttl=600)
def get_technical_data(code):
    try:
        kospi_returns = get_kospi_returns()
        url = f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count=250&requestType=0"
        session = get_session()
        res = session.get(url, timeout=5)
        with xml_parse_lock:
            root = ET.fromstring(res.text)
            items = root.findall('.//item')
        if not items:
            return None

        dates, prices = [], []
        for item in items:
            data = item.attrib['data'].split('|')
            dates.append(datetime.strptime(data[0], "%Y%m%d"))
            prices.append(float(data[4]))

        df_stock = pd.DataFrame({"stock_close": prices}, index=dates)
        df_stock["stock_return"] = df_stock["stock_close"].pct_change()
        returns = df_stock["stock_return"].dropna()

        current_price = prices[-1]

        if len(returns) >= 20:
            daily_vol_20 = returns.ewm(span=20, adjust=False).std().iloc[-1]
        else:
            daily_vol_20 = 0.0

        if len(returns) >= 60:
            daily_vol_60 = returns.ewm(span=60, adjust=False).std().iloc[-1]
        else:
            daily_vol_60 = daily_vol_20

        if len(returns) >= 250:
            daily_vol_250 = returns.ewm(span=250, adjust=False).std().iloc[-1]
        elif len(returns) > 0:
            daily_vol_250 = returns.ewm(span=len(returns), adjust=False).std().iloc[-1]
        else:
            daily_vol_250 = daily_vol_60

        df_series = pd.Series(prices)
        macd = df_series.ewm(span=12, adjust=False).mean() - df_series.ewm(span=26, adjust=False).mean()
        signal = macd.ewm(span=9, adjust=False).mean()

        beta = 1.0
        if not kospi_returns.empty and not returns.empty:
            combined_df = pd.concat([returns, kospi_returns], axis=1, join="inner").dropna()
            if len(combined_df) > 30:
                cov_matrix = np.cov(combined_df.iloc[:, 0], combined_df.iloc[:, 1])
                if cov_matrix[1, 1] != 0:
                    beta = cov_matrix[0, 1] / cov_matrix[1, 1]
                    beta = max(0.5, min(beta, 2.5))

        return {
            "current": current_price, "high_52": max(prices), "low_52": min(prices),
            "ma20": sum(prices[-20:]) / 20, "ma60": sum(prices[-60:]) / 60,
            "macd": macd.iloc[-1], "signal": signal.iloc[-1],
            "daily_vol_20": daily_vol_20, "daily_vol_60": daily_vol_60, "daily_vol_250": daily_vol_250,
            "beta": beta
        }
    except Exception as exc:
        warn_silent("차트/기술적 지표 계산 실패(해당 종목은 진단 불가로 표시)", exc)
        return None



@st.cache_data(ttl=600)
def fetch_stock_news(query, display=5):
    if not NAVER_CLIENT_ID or not NAVER_CLIENT_SECRET:
        return []
    try:
        url = f"https://naverapihub.apigw.ntruss.com/search/v1/news?query={urllib.parse.quote(query)}&display={display}&sort=date&format=json"
        req = urllib.request.Request(url, headers={"X-NCP-APIGW-API-KEY-ID": NAVER_CLIENT_ID, "X-NCP-APIGW-API-KEY": NAVER_CLIENT_SECRET})
        with urllib.request.urlopen(req, timeout=3) as response:
            return [{
                "title": BeautifulSoup(i['title'], "html.parser").get_text(),
                "link": i['link'],
                "summary": BeautifulSoup(i.get('description', ''), "html.parser").get_text()
            } for i in json.loads(response.read().decode('utf-8')).get("items", [])]
    except Exception:
        return []



@st.cache_data(ttl=86400, show_spinner=False)
def search_stock_code(name):
    """종목명 → (종목코드, 매칭 종목명). 네이버 증권 자동완성 결과를 재사용하며 1일 캐시한다."""
    name = str(name or "").strip()
    if not name:
        return None, None
    try:
        url = f"https://m.stock.naver.com/front-api/search/autoComplete?query={requests.utils.quote(name)}&target=stock,index,marketindicator,coin,ipo"
        res = requests.get(url, timeout=5, headers={"User-Agent": "Mozilla/5.0"}).json()
        items = (res.get("result") or {}).get("items", [])
        stock_items = [i for i in items if i.get("typeName") in ("코스피", "코스닥")] or items
        if stock_items:
            def _norm(s):
                return re.sub(r"\s+", "", str(s or "")).lower()
            exact = [i for i in stock_items if _norm(i.get("name")) == _norm(name)]
            pick = exact[0] if exact else stock_items[0]
            return pick.get("code"), pick.get("name")
    except Exception as exc:
        logger.debug("종목코드 자동완성 조회 실패(%s): %s", name, exc)
    return None, None


def fetch_current_prices(codes):
    valid_codes = [re.sub(r'[^\d]', '', str(c)) for c in codes if len(re.sub(r'[^\d]', '', str(c))) == 6]
    if not valid_codes:
        return {}
    try:
        url = f"https://polling.finance.naver.com/api/realtime/domestic/stock/{','.join(valid_codes)}"
        payload = requests.get(url, timeout=5, headers={"User-Agent": "Mozilla/5.0"}).json()

        def find_datas(obj):
            if isinstance(obj, dict):
                if "datas" in obj and isinstance(obj["datas"], list):
                    return obj["datas"]
                for v in obj.values():
                    if (found := find_datas(v)) is not None:
                        return found
            return None

        datas = find_datas(payload) or []
        out = {}
        for item in datas:
            code = str(item.get("itemCode") or item.get("code") or item.get("cd") or "")

            def to_f(*keys):
                for k in keys:
                    if k in item and item[k] not in (None, ""):
                        try:
                            return float(str(item[k]).replace(",", ""))
                        except Exception:
                            continue
                return 0.0

            out[code] = {
                "current": to_f("closePrice", "nv"),
                "diff": to_f("compareToPreviousClosePrice", "cv"),
                "diff_pct": to_f("fluctuationsRatio", "cr")
            }
        return out
    except Exception as exc:
        warn_silent("현재가 일괄 조회 실패(현재가 0원 표시)", exc)
        return {}


def dedupe_news(news_list):
    seen, out = set(), []
    for n in news_list or []:
        if (key := n.get("title", "").strip()) and key not in seen:
            seen.add(key)
            out.append(n)
    return out



@st.cache_data(ttl=1800)
def fetch_cached_global_data():
    try:
        info = json.loads(config.GOOGLE_SERVICE_ACCOUNT_JSON)
        creds = Credentials.from_service_account_info(info, scopes=['https://www.googleapis.com/auth/drive.readonly'])
        drive_service = build('drive', 'v3', credentials=creds)
        folder_id = config.GOOGLE_REALTIME_FOLDER_ID
        results = drive_service.files().list(q=f"'{folder_id}' in parents and name = 'market_data_latest.json' and trashed = false", fields="files(id)").execute()
        if not (files := results.get('files', [])):
            return None
        request = drive_service.files().get_media(fileId=files[0]['id'])
        fh = io.BytesIO()
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            status, done = downloader.next_chunk()
        fh.seek(0)
        return json.loads(fh.read().decode('utf-8'))
    except Exception as exc:
        # 예전엔 이 실패가 조용히 None 이 되어 리포트 유니버스 탭이 통째로 비었다.
        warn_silent("드라이브 market_data_latest.json 로드 실패(리포트 유니버스·뉴스 비게 됨)", exc)
        return None


def fetch_realtime_data_direct():
    if not API_GATEWAY_REALTIME_URL:
        return None
    try:
        res = requests.post(API_GATEWAY_REALTIME_URL, json={"seen_links": []}, timeout=30)
        res.raise_for_status()
        return res.json()
    except Exception:
        return None


def generate_report_badges(r):
    tp_change_html = ""
    op_change_html = ""

    tp_history = r.get('tp_history', [])
    op_history = r.get('op_history', [])
    opinion = r.get('opinion', '').strip()

    if len(tp_history) >= 2:
        prev_tp = tp_history[-2]
        curr_tp = tp_history[-1]
        if curr_tp > prev_tp:
            tp_change_html = f"<span style='color:#ff4b4b; font-weight:bold; background-color:rgba(255,75,75,0.1); padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[목표가 🔺상향] {prev_tp:,.0f} → {curr_tp:,.0f}</span>"
        elif curr_tp < prev_tp:
            tp_change_html = f"<span style='color:#1c83e1; font-weight:bold; background-color:rgba(28,131,225,0.1); padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[목표가 🔻하향] {prev_tp:,.0f} → {curr_tp:,.0f}</span>"
        elif curr_tp > 0:
            tp_change_html = f"<span style='color:#666; font-weight:bold; background-color:#eee; padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[목표가 유지] {curr_tp:,.0f}</span>"
        else:
            tp_change_html = "<span style='color:#999; font-weight:bold; background-color:#f5f5f5; padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[목표가 미제시]</span>"
    else:
        curr_tp_str = re.sub(r'[^\d]', '', str(r.get('target_price', '0')))
        curr_tp = float(curr_tp_str) if curr_tp_str else 0.0
        if curr_tp > 0:
            tp_change_html = f"<span style='color:#666; font-weight:bold; background-color:#eee; padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[목표가 신규/유지] {curr_tp:,.0f}</span>"
        else:
            tp_change_html = "<span style='color:#999; font-weight:bold; background-color:#f5f5f5; padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[목표가 미제시]</span>"

    if len(op_history) >= 2 and op_history[-1] != op_history[-2] and op_history[-1].lower() != 'none':
        op_change_html = f"<span style='color:#FF8C00; font-weight:bold; background-color:rgba(255,140,0,0.1); padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[의견 변경] {op_history[-2]} → {op_history[-1]}</span>"
    elif opinion and opinion.lower() != 'none' and opinion != '-':
        op_color = "#FF8C00" if "buy" in opinion.lower() or "매수" in opinion else "#666"
        op_bg = "rgba(255,140,0,0.1)" if "buy" in opinion.lower() or "매수" in opinion else "#eee"
        op_change_html = f"<span style='color:{op_color}; font-weight:bold; background-color:{op_bg}; padding:2px 6px; border-radius:4px; font-size:0.85em; margin-right:4px;'>[{opinion}]</span>"

    badges = []
    if tp_change_html:
        badges.append(tp_change_html)
    if op_change_html:
        badges.append(op_change_html)

    return " ".join(badges) if badges else ""


def ensure_dart_codes_loaded():
    if not DART_API_KEY:
        return False
    with dart_init_lock:
        try:
            local_conn = sqlite3.connect('market_analysis.db', check_same_thread=False, timeout=30)
            local_c = local_conn.cursor()
            local_c.execute("SELECT count(*) FROM dart_corp_codes")
            if local_c.fetchone()[0] > 0:
                local_conn.close()
                return True

            url = f"https://opendart.fss.or.kr/api/corpCode.xml?crtfc_key={DART_API_KEY}"
            res = requests.get(url, timeout=20)
            res.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(res.content)) as z:
                with z.open('CORPCODE.xml') as f:
                    tree = ET.parse(f)
                    root = tree.getroot()
                    data = [
                        (lst.findtext('corp_code'), lst.findtext('corp_name'), lst.findtext('stock_code').strip())
                        for lst in root.findall('list')
                        if lst.findtext('stock_code') and lst.findtext('stock_code').strip()
                    ]
                    with db_write_lock:
                        local_c.executemany("INSERT OR IGNORE INTO dart_corp_codes (corp_code, corp_name, stock_code) VALUES (?, ?, ?)", data)
                        local_conn.commit()
            local_conn.close()
            return len(data) > 0
        except Exception as exc:
            warn_silent("DART 고유번호 매핑 로드 실패(공시 조회가 '매핑 데이터 없음'으로 표시됨)", exc)
            return False
