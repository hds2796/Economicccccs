import streamlit as st
import json
import sqlite3
import re
import threading
import requests
import time
import pandas as pd
import numpy as np
import urllib.request
import urllib.error
import urllib.parse
import os
import io
import zipfile
import xml.etree.ElementTree as ET
import concurrent.futures
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaFileUpload
from google import genai
import streamlit.components.v1 as components

# =======================================================
# 설정, 모델 및 타임존
# =======================================================
MODEL_NAME = "gemini-4-neon"              # Tab 2, 4, 5 정밀 퀀트·리포트 분석
FAST_MODEL_NAME = "gemini-helium"          # Tab 1, 3 실시간 브리핑·섹터 분석
LITE_MODEL_NAME = "gemini-3.5-flash-lite" # 중간 뉴스/공시 요약 및 JSON 추출
FALLBACK_MODEL_NAME = "gemini-3.8-flash"  # 장애 우회 폴백 모델
PER_CAP_CEILING = 60.0
NO_IND_PER_CAP = 18.0  # 업종 PER 누락 시 보수적 상한 캡
CONSENSUS_CAVEAT_RULE = (
    "[컨센서스 신뢰도 명시 의무] 팩트 로그의 컨센서스 판정 문구에 '표본 부족'이라는 단어가 있다면, "
    "이는 애널리스트 표본이 5건 미만이라는 뜻입니다. 이 경우 절대로 '확고한 컨센서스', '시장의 합의' 같은 "
    "표현을 쓰지 말고, 반드시 '제한된 표본(N건) 기반 참고치'라는 식으로 한계를 명시하십시오."
)

KST = timezone(timedelta(hours=9))

def now_kst():
    return datetime.now(KST)

def parse_horizon_label(horizon_text):
    if "단기" in (horizon_text or ""):
        return "단기"
    if "장기" in (horizon_text or ""):
        return "장기"
    return "중기"

def extract_stock_names_from_json(raw_text):
    """응답 문자열에서 [⚠️ 우회 안내] 등을 무시하고 유효한 JSON 문자열 배열만 추출"""
    if not raw_text:
        return []
    cleaned = re.sub(r'```(?:json)?', '', raw_text).replace('```', '')
    for match in re.finditer(r'\[.*?\]', cleaned, re.DOTALL):
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed) and len(parsed) > 0:
                return [re.sub(r'\(.*?\)', '', x).strip() for x in parsed if x.strip()]
        except Exception:
            continue
    return []

db_backup_lock = threading.Lock()
db_schema_lock = threading.Lock()
xml_parse_lock = threading.Lock()
db_write_lock = threading.Lock()
dart_init_lock = threading.Lock()
thread_local = threading.local()

def get_session():
    if not hasattr(thread_local, "session"):
        thread_local.session = requests.Session()
    return thread_local.session

st.set_page_config(page_title="Project2_Stock", page_icon="📊", layout="wide", initial_sidebar_state="expanded")

# =======================================================
# 보안 및 로그인
# =======================================================
def check_password():
    passwords_dict = st.secrets.get("USER_PASSWORDS", {})
    for key, val in st.query_params.items():
        if key in passwords_dict:
            st.session_state["password_correct"] = True
            st.session_state["user_id"] = passwords_dict[key]
            break
        if val in passwords_dict:
            st.session_state["password_correct"] = True
            st.session_state["user_id"] = passwords_dict[val]
            break

    if "password_correct" in st.session_state and st.session_state["password_correct"]:
        return True

    st.title("Project2_Stock 로그인")
    password = st.text_input("비밀번호를 입력하세요", type="password")
    if st.button("접속하기"):
        if password in passwords_dict:
            st.session_state["password_correct"] = True
            st.session_state["user_id"] = passwords_dict[password]
            st.rerun()
        else:
            st.error("비밀번호가 일치하지 않습니다.")
    return False

if not check_password():
    st.stop()

current_user = st.session_state["user_id"]

GEMINI_API_KEY = st.secrets.get("GEMINI_API_KEY", "")
API_GATEWAY_REALTIME_URL = st.secrets.get("API_GATEWAY_REALTIME_URL", "")
NAVER_CLIENT_ID = st.secrets.get("NAVER_CLIENT_ID", "")
NAVER_CLIENT_SECRET = st.secrets.get("NAVER_CLIENT_SECRET", "")
DART_API_KEY = st.secrets.get("DART_API_KEY", "")
NOTION_TOKEN = (st.secrets.get("NOTION_TOKEN", "") or st.secrets.get("NOTION_API_KEY", "") or "").strip()
NOTION_TRADING_DB_ID = (st.secrets.get("NOTION_TRADING_DB_ID", "") or "43a9b887-52e2-81af-bb9b-eb80e5fb9721").strip()
NOTION_VERSION = "2022-06-28"

# =======================================================
# 데이터베이스 초기화
# =======================================================
@st.cache_resource
def init_db():
    with db_schema_lock:
        connection = sqlite3.connect('market_analysis.db', check_same_thread=False, timeout=30)
        cursor = connection.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS scrapbook (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, link TEXT, summary TEXT, analysis TEXT, scrap_date TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS portfolio (id INTEGER PRIMARY KEY AUTOINCREMENT, stock_name TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS sentiment_history (id INTEGER PRIMARY KEY AUTOINCREMENT, calc_date TEXT, score REAL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS dart_corp_codes (corp_code TEXT, corp_name TEXT, stock_code TEXT PRIMARY KEY)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS user_settings (user_id TEXT PRIMARY KEY, k_factor REAL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS holding_companies (stock_code TEXT PRIMARY KEY, corp_name TEXT, is_financial INTEGER DEFAULT 0)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS stock_sector_cache (ticker TEXT PRIMARY KEY, industry_name TEXT, is_cyclical INTEGER)''')

        cursor.execute("SELECT count(*) FROM holding_companies")
        if cursor.fetchone()[0] == 0:
            default_holdings = [
                ('078930', 'GS', 0), ('000880', '한화', 0), ('001040', 'CJ', 0), ('006260', 'LS', 0),
                ('034730', 'SK', 0), ('000150', '두산', 0), ('004800', '효성', 0), ('028260', '삼성물산', 0),
                ('267250', 'HD현대', 0), ('004990', '롯데지주', 0), ('002020', '코오롱', 0), ('000240', '한국앤컴퍼니', 0),
                ('002790', '아모레G', 0), ('000210', 'DL', 0), ('058650', '세아홀딩스', 0), ('000140', '하이트진로홀딩스', 0),
                ('005720', '넥센', 0), ('003550', 'LG', 0),
                ('105560', 'KB금융', 1), ('055550', '신한지주', 1), ('086790', '하나금융지주', 1), ('316140', '우리금융지주', 1),
                ('138040', '메리츠금융지주', 1), ('138930', 'BNK금융지주', 1), ('139130', 'DGB금융지주', 1), ('175330', 'JB금융지주', 1)
            ]
            cursor.executemany("INSERT OR IGNORE INTO holding_companies (stock_code, corp_name, is_financial) VALUES (?, ?, ?)", default_holdings)

        connection.commit()

        columns_to_add = [
            ("portfolio", "is_owned", "INTEGER DEFAULT 0"), ("portfolio", "avg_price", "REAL DEFAULT 0.0"),
            ("portfolio", "quantity", "INTEGER DEFAULT 0"), ("portfolio", "report_text", "TEXT"),
            ("portfolio", "tp_s", "REAL DEFAULT 0.0"), ("portfolio", "tp_m", "REAL DEFAULT 0.0"), ("portfolio", "tp_l", "REAL DEFAULT 0.0"),
            ("portfolio", "bp", "REAL DEFAULT 0.0"),
            ("portfolio", "sl_s", "REAL DEFAULT 0.0"), ("portfolio", "sl_m", "REAL DEFAULT 0.0"), ("portfolio", "sl_l", "REAL DEFAULT 0.0"),
            ("scrapbook", "stock_name", "TEXT"), ("scrapbook", "ticker", "TEXT"),
            ("scrapbook", "saved_price", "REAL DEFAULT 0.0"),
            ("scrapbook", "target_price", "REAL DEFAULT 0.0"), ("scrapbook", "target_price_mid", "REAL DEFAULT 0.0"), ("scrapbook", "target_price_long", "REAL DEFAULT 0.0"),
            ("scrapbook", "buy_recommend_price", "REAL DEFAULT 0.0"),
            ("scrapbook", "sl_s", "REAL DEFAULT 0.0"), ("scrapbook", "sl_m", "REAL DEFAULT 0.0"), ("scrapbook", "sl_l", "REAL DEFAULT 0.0"),
            ("portfolio", "model_used", "TEXT"), ("portfolio", "report_time", "TEXT"),
            ("portfolio", "ticker", "TEXT"), ("scrapbook", "model_used", "TEXT"),
            ("portfolio", "user_id", "TEXT DEFAULT 'dongsu'"), ("scrapbook", "user_id", "TEXT DEFAULT 'dongsu'"),
            ("portfolio", "risk_flags", "INTEGER DEFAULT -1"), ("scrapbook", "risk_flags", "INTEGER DEFAULT -1"),
            ("portfolio", "system_confidence", "INTEGER DEFAULT 0"), ("scrapbook", "system_confidence", "INTEGER DEFAULT 0"),
            ("portfolio", "reasons_str", "TEXT"), ("scrapbook", "reasons_str", "TEXT"),
            ("scrapbook", "horizon", "TEXT DEFAULT '중기'"),
            ("holding_companies", "is_financial", "INTEGER DEFAULT 0")
        ]
        for table, col, dtype in columns_to_add:
            try:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {dtype}")
                connection.commit()
            except Exception:
                pass

        return connection

conn = init_db()
c = conn.cursor()

@st.cache_data(ttl=86400)
def fetch_holding_ticker_list_from_db():
    local_conn = sqlite3.connect('market_analysis.db', check_same_thread=False)
    local_c = local_conn.cursor()
    try:
        local_c.execute("SELECT stock_code, is_financial FROM holding_companies")
        rows = local_c.fetchall()
    except Exception:
        local_c.execute("SELECT stock_code FROM holding_companies")
        rows = [(r[0], 0) for r in local_c.fetchall()]
    local_conn.close()

    normal_holdings = [row[0] for row in rows if row[1] == 0]
    financial_holdings = [row[0] for row in rows if row[1] == 1]
    return normal_holdings, financial_holdings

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
        except Exception:
            return False

ensure_dart_codes_loaded()

# =======================================================
# 드라이브 백업 및 복구
# =======================================================
def get_drive_service_for_file():
    info = json.loads(st.secrets["GOOGLE_SERVICE_ACCOUNT_JSON"])
    creds = Credentials.from_service_account_info(info, scopes=['https://www.googleapis.com/auth/drive'])
    return build('drive', 'v3', credentials=creds)

def backup_db_to_drive():
    with db_backup_lock:
        try:
            conn.commit()
            drive_service = get_drive_service_for_file()
            folder_id = st.secrets.get("GOOGLE_BACKUP_FOLDER_ID", "").strip()
            if not folder_id:
                return False, "GOOGLE_BACKUP_FOLDER_ID 시크릿이 비어 있습니다."
            query = f"'{folder_id}' in parents and name = 'market_analysis.db' and trashed = false"
            results = drive_service.files().list(q=query, fields="files(id)").execute()
            files = results.get('files', [])
            if files:
                media = MediaFileUpload('market_analysis.db', mimetype='application/octet-stream', resumable=True)
                drive_service.files().update(fileId=files[0]['id'], media_body=media).execute()
                return True, "완료"
            return False, "드라이브 백업 폴더에 기존 market_analysis.db 파일이 없습니다."
        except Exception as e:
            return False, str(e)

def restore_db_from_drive():
    with db_backup_lock:
        try:
            drive_service = get_drive_service_for_file()
            folder_id = st.secrets.get("GOOGLE_BACKUP_FOLDER_ID", "").strip()
            if not folder_id:
                return False, "GOOGLE_BACKUP_FOLDER_ID 시크릿이 비어 있습니다."
            query = f"'{folder_id}' in parents and name = 'market_analysis.db' and trashed = false"
            results = drive_service.files().list(q=query, fields="files(id)").execute()
            files = results.get('files', [])
            if not files:
                return False, "드라이브 백업 폴더에서 market_analysis.db를 찾을 수 없습니다."
            request = drive_service.files().get_media(fileId=files[0]['id'])
            fh = io.BytesIO()
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()
            conn.close()
            with open('market_analysis.db', 'wb') as f:
                f.write(fh.getvalue())
            return True, "완료"
        except Exception as e:
            return False, str(e)

# =======================================================
# 사이드바 제어
# =======================================================
with st.sidebar:
    st.markdown(f"**👤 접속 계정:** `{current_user}`")
    st.divider()

    c.execute("SELECT k_factor FROM user_settings WHERE user_id = ?", (current_user,))
    row = c.fetchone()
    saved_k = row[0] if row else 2.0

    st.subheader("⚙️ 시스템 설정")
    k_factor = st.slider("리스크 관리 계수 (k)", min_value=1.0, max_value=3.5, value=saved_k, step=0.1)

    if k_factor != saved_k:
        with db_write_lock:
            c.execute("INSERT OR REPLACE INTO user_settings (user_id, k_factor) VALUES (?, ?)", (current_user, k_factor))
            conn.commit()

    st.divider()
    st.subheader("💾 데이터베이스 관리")
    if st.button("☁️ 구글 드라이브 백업", use_container_width=True):
        with st.spinner("클라우드 백업 중..."):
            ok, msg = backup_db_to_drive()
            if ok:
                st.success("✅ DB 백업 완료")
            else:
                st.error(f"❌ 백업 실패: {msg}")

    if st.button("🔄 드라이브에서 복구", use_container_width=True):
        with st.spinner("데이터 복구 중..."):
            ok, msg = restore_db_from_drive()
            if ok:
                init_db.clear()
                st.success("✅ 복구 완료! 새로고침 진행합니다.")
                st.rerun()
            else:
                st.error(f"❌ 복구 실패: {msg}")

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
    except Exception:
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
    except Exception:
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
    except Exception:
        pass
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
    except Exception:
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
        info = json.loads(st.secrets["GOOGLE_SERVICE_ACCOUNT_JSON"])
        creds = Credentials.from_service_account_info(info, scopes=['https://www.googleapis.com/auth/drive.readonly'])
        drive_service = build('drive', 'v3', credentials=creds)
        folder_id = st.secrets.get("GOOGLE_REALTIME_FOLDER_ID", "")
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
    except Exception:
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
    except Exception:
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

    prompt = (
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

    report = call_gemini_with_fallback(prompt, model=MODEL_NAME)
    if report.startswith("최종 실패") or report.startswith("API 호출 대기 시간 초과"):
        return p_id, name, False, report

    with db_write_lock:
        c.execute(
            "UPDATE portfolio SET report_text=?, tp_s=?, tp_m=?, tp_l=?, bp=?, sl_s=?, sl_m=?, sl_l=?, model_used=?, report_time=?, risk_flags=?, system_confidence=?, reasons_str=? WHERE id=?",
            (
                report,
                data_dict['tp_s'], data_dict['tp_m'], data_dict['tp_l'],
                current,
                data_dict['sl_s'], data_dict['sl_m'], data_dict['sl_l'],
                MODEL_NAME, now_kst().strftime("%Y-%m-%d %H:%M"),
                data_dict.get('risk_flags', -1), data_dict.get('system_confidence', 0), data_dict.get('reasons_str', ''),
                p_id
            )
        )
        conn.commit()

    return p_id, name, True, "완료"

# =======================================================
# 상태 변수 선언 및 상단 레이아웃 제어
# =======================================================
cached_data = fetch_cached_global_data() or {}
analyst_universe = cached_data.get("analyst_universe", {})

if "realtime_cache" not in st.session_state:
    st.session_state.realtime_cache = {
        "market_status": cached_data.get("market_status") or {
            "코스피": {"current": 0.0, "diff": 0.0, "diff_pct": 0.0},
            "코스닥": {"current": 0.0, "diff": 0.0, "diff_pct": 0.0},
            "S&P 500": {"current": 0.0, "diff": 0.0, "diff_pct": 0.0},
            "원/달러 환율": {"current": 0.0, "diff": 0.0, "diff_pct": 0.0}
        },
        "realtime_news": cached_data.get("realtime_news", []),
        "sectors": cached_data.get("sectors") or cached_data.get("sector_news", {}),
        "updated_at": cached_data.get("updated_at", "대기 중")
    }

def merge_realtime_data(new_data):
    if not new_data:
        return
    old = st.session_state.realtime_cache
    old_market = old.get("market_status", {})
    old_market.update(new_data.get("market_status", {}))
    merged_news = dedupe_news(new_data.get("realtime_news", []) + old.get("realtime_news", []))
    old_sec = old.get("sectors") or old.get("sector_news", {})
    new_sec = new_data.get("sectors") or new_data.get("sector_news", {})
    merged_sec = {sec: dedupe_news(new_sec.get(sec, []) + old_sec.get(sec, [])) for sec in set(old_sec.keys()).union(new_sec.keys())}
    st.session_state.realtime_cache = {
        "market_status": old_market,
        "realtime_news": merged_news,
        "sectors": merged_sec,
        "updated_at": new_data.get("updated_at", old.get("updated_at", "알 수 없음"))
    }

if not st.session_state.realtime_cache.get("realtime_news") or st.session_state.realtime_cache["market_status"]["코스피"]["current"] == 0.0:
    with st.spinner("데이터 인프라 초기화 중..."):
        if new_data := fetch_realtime_data_direct():
            merge_realtime_data(new_data)

g_data = st.session_state.realtime_cache

# =======================================================
# 상단 레이아웃: 트레이딩뷰 실시간 웹소켓 티커 및 파이썬 요약 지표
# =======================================================
market_data = g_data.get("market_status", {})
metrics_html = ""

for key in ["코스피", "코스닥", "S&P 500", "원/달러 환율"]:
    if key in market_data:
        val = market_data[key].get("current", 0.0)
        diff = market_data[key].get("diff", 0.0)
        diff_pct = market_data[key].get("diff_pct", 0.0)
        if val:
            color = "red" if diff > 0 else "blue" if diff < 0 else "gray"
            sign = "+" if diff > 0 else ""
            metrics_html += f"<span style='font-size:0.55em; margin-left:15px; font-weight:normal; color:#444;'><b>{key}</b> {val:,.2f} <span style='color:{color};'>({sign}{diff_pct:.2f}%)</span></span>"

st.markdown(f"### 📊 글로벌 마켓 실시간 전광판 {metrics_html}", unsafe_allow_html=True)

tv_config = {
    "symbols": [
        {"proName": "OANDA:SPX500USD", "title": "S&P 500"},
        {"proName": "OANDA:NAS100USD", "title": "나스닥 100"},
        {"proName": "FX_IDC:USDKRW", "title": "원/달러 환율"},
        {"proName": "BINANCE:BTCUSDT", "title": "비트코인"},
        {"proName": "OANDA:XAUUSD", "title": "금(Gold)"},
        {"proName": "OANDA:WTICOUSD", "title": "WTI 원유"}
    ],
    "showSymbolLogo": True,
    "isTransparent": False,
    "displayMode": "adaptive",
    "colorTheme": "light",
    "locale": "kr"
}

tv_url = f"https://s.tradingview.com/embed-widget/ticker-tape/?locale=kr#{urllib.parse.quote(json.dumps(tv_config))}"
components.iframe(tv_url, height=80)

col_title, col_refresh = st.columns([5, 1.2])
with col_refresh:
    if st.button("뉴스/리포트 갱신", use_container_width=True):
        with st.spinner("AI 서버와 동기화 중..."):
            fetch_cached_global_data.clear()
            if new_data := fetch_realtime_data_direct():
                merge_realtime_data(new_data)
            st.rerun()
with col_title:
    st.caption(f"🧠 AI 백엔드 동기화 시점: {g_data.get('updated_at', '대기 중')} (뉴스는 수동 갱신, 지수는 자동 실시간)")

st.divider()

# =======================================================
# [Tab 7] 매매일지 & AI 복기 — 상수 및 헬퍼
# =======================================================
T7_TRADE_TYPES = ["매수", "익절", "손절", "부분 매도", "비중 확대"]
T7_MY_OPINIONS = ["매수/보유", "관망", "비중축소/매도"]
T7_AI_OPINIONS = ["적극매수/비중확대", "유지/관망", "비중축소/매도"]
T7_MATCH_LABELS = ["일치", "괴리 (AI 판단 승)", "괴리 (내 판단 승)", "괴리 (검증 중)"]

@st.cache_resource
def ensure_trade_journal_table():
    """노션 저장 이력(로컬 로그) 테이블 보장"""
    try:
        local_conn = sqlite3.connect('market_analysis.db', check_same_thread=False, timeout=30)
        local_c = local_conn.cursor()
        local_c.execute('''CREATE TABLE IF NOT EXISTS trade_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, stock_name TEXT, ticker TEXT,
            trade_date TEXT, trade_type TEXT, entry_price REAL, exit_price REAL, qty REAL,
            ret_pct REAL, pnl REAL, my_opinion TEXT, ai_opinion TEXT, match_label TEXT,
            notion_url TEXT, saved_at TEXT)''')
        local_conn.commit()
        local_conn.close()
    except Exception:
        pass

def _notion_rt(text, chunk=1800, max_items=90):
    """Notion rich_text 배열 생성 — 항목당 2,000자 제한을 넘지 않게 안전 분할(내용 손실 없이)"""
    s = str(text or "").strip()
    if not s:
        return []
    parts = [s[i:i + chunk] for i in range(0, len(s), chunk)][:max_items]
    if len(s) > chunk * max_items:
        parts[-1] = parts[-1][:-3] + "..."
    return [{"type": "text", "text": {"content": p}} for p in parts]

def _notion_block_heading(text, level=2):
    key = "heading_" + str(level)
    return {"object": "block", "type": key, key: {"rich_text": _notion_rt(text)}}

def _notion_block_bullet(text):
    return {"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": _notion_rt(text)}}

def _notion_block_paragraph(text):
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": _notion_rt(text)}}

def create_notion_trade_page(token, properties, children):
    """Notion REST API로 매매일지 한 건 생성 → (page_url, page_id, error)"""
    payload = {
        "parent": {"database_id": NOTION_TRADING_DB_ID},
        "properties": properties,
        "children": children[:100],
    }
    req = urllib.request.Request(
        "https://api.notion.com/v1/pages",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Notion-Version": NOTION_VERSION,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        return res.get("url", ""), res.get("id", ""), None
    except urllib.error.HTTPError as he:
        detail = ""
        try:
            err = json.loads(he.read().decode("utf-8"))
            detail = str(err.get("code", "")) + " - " + str(err.get("message", ""))
        except Exception:
            detail = str(he)
        return "", "", "HTTP " + str(he.code) + ": " + detail
    except Exception as ex:
        return "", "", str(ex)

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

# =======================================================
# 각 탭별 기능
# =======================================================
tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(["실시간 브리핑", "핵심 경제", "섹터 뉴스", "종목 발굴", "관심종목 진단", "스크랩북", "📔 매매일지 & AI 복기"])

with tab1:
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

with tab2:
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

        prompt = (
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

with tab3:
    st.subheader("섹터별 모멘텀 분석")
    sec_news = g_data.get("sectors") or cached_data.get("sectors") or {}

    if sec_news:
        for sec, items in sec_news.items():
            if not items:
                continue

            page_key = f"page_{sec}"
            if page_key not in st.session_state:
                st.session_state[page_key] = 10

            with st.expander(f"📁 {sec} ({len(items)}건)"):
                current_limit = st.session_state[page_key]
                for i in items[:current_limit]:
                    score_badge = f"⭐{i.get('score', 0)}점" if 'score' in i else ""
                    st.markdown(f"- {score_badge} [{i['title']}]({i.get('link', '#')})")

                col_m1, col_m2 = st.columns(2)
                with col_m1:
                    if len(items) > current_limit:
                        if st.button("🔽 다음 10개 더보기", key=f"more_{sec}"):
                            st.session_state[page_key] += 10
                            st.rerun()
                with col_m2:
                    if st.button("🧠 상위 30개 핵심 분석", key=f"sec_{sec}"):
                        with st.spinner("상위 30개 핵심 뉴스 요약 및 분석 중..."):
                            top_30_titles = "\n".join([i['title'] for i in items[:30]])
                            l_sum = call_gemini_lite_summary(f"아래 상위 30개 뉴스를 바탕으로 {sec} 섹터의 핵심 모멘텀을 요약하라:\n{top_30_titles}")
                            st.write(
                                call_gemini_with_fallback(
                                    f"[{sec} 요약]\n{l_sum}\n\n위 요약을 바탕으로 해당 섹터의 주도주 흐름, 핵심 호재/리스크, 향후 모멘텀을 심층 분석하라.",
                                    model=FAST_MODEL_NAME
                                )
                            )

with tab4:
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
                st.stop()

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

                step3_prompt = (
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

with tab5:
    st.subheader("관심종목 진단 (보유종목 정밀 평가)")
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
                st.error("평단가는 숫자만 입력할 수 있습니다.")
                st.stop()

            code, matched_name = search_stock_code(new_s.strip())
            target_name = matched_name or new_s.strip()

            c.execute(
                "SELECT id FROM portfolio WHERE user_id = ? AND (ticker = ? OR stock_name = ?)",
                (current_user, code or '', target_name)
            )
            if c.fetchone():
                st.warning(f"'{target_name}'은(는) 이미 등록된 종목입니다.")
            else:
                with db_write_lock:
                    c.execute(
                        "INSERT INTO portfolio (stock_name, ticker, is_owned, avg_price, quantity, user_id) VALUES (?,?,?,?,?,?)",
                        (target_name, code or '', is_owned_flag, final_avg_p, qty if is_owned_flag else 0, current_user)
                    )
                    conn.commit()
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

with tab6:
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

# =======================================================
# Tab 7: 매매일지 & AI 의견 괴리 복기
# =======================================================
with tab7:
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
            refine_prompt = (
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
                "1. refined_my_reason: 내 메모의 의도와 사실관계를 그대로 살려 3~5문장의 논리적이고 객관적인 매매 근거로 정리하십시오. 없는 사실은 절대 만들어내지 마십시오.\n"
                "2. refined_ai_reason: AI 근거를 퀀트(모멘텀·밸류에이션)·펀더멘털·수급 축으로 나누어 3~4문장으로 요약하십시오.\n"
                "3. divergence_analysis: 내 의견과 AI 의견이 갈렸거나 손익이 발생한 원인을 추세/밸류에이션/수급/타이밍/심리 중 해당 축으로 진단하고, 사후적으로 누구의 판단이 옳았는지, 다음 매매에서 지킬 실행 규칙 2~3가지를 냉철하게 쓰십시오. 위로나 칭찬은 금지하며 5~8문장으로 작성하십시오.\n"
                "4. 출력은 반드시 아래 JSON 객체 하나만, 다른 설명 없이:\n"
                '{"refined_my_reason": "...", "refined_ai_reason": "...", "divergence_analysis": "..."}'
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
