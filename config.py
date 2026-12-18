"""Project2_Stock 공통 설정 · 모델명 · 상수.

모델명, 퀀트 상수, 타임존, 공통 잠금(lock), HTTP 세션, Secrets 접근을 한 곳에 모은다.
이 모듈은 UI를 그리지 않으므로 어떤 모듈에서든 안전하게 import 할 수 있다.
"""
import json
import logging
import re
import threading
from datetime import datetime, timezone, timedelta

import requests
import streamlit as st

logger = logging.getLogger("project2_stock")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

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


# =======================================================
# Secrets (Streamlit Cloud → st.secrets)
# =======================================================
def get_secret(key, default=""):
    """st.secrets 값이 없거나 읽을 수 없을 때도 안전하게 기본값을 돌려준다."""
    try:
        value = st.secrets.get(key, default)
    except Exception:
        return default
    return default if value is None else value


USER_PASSWORDS = get_secret("USER_PASSWORDS", {})
GEMINI_API_KEY = get_secret("GEMINI_API_KEY", "")
API_GATEWAY_REALTIME_URL = get_secret("API_GATEWAY_REALTIME_URL", "")
NAVER_CLIENT_ID = get_secret("NAVER_CLIENT_ID", "")
NAVER_CLIENT_SECRET = get_secret("NAVER_CLIENT_SECRET", "")
DART_API_KEY = get_secret("DART_API_KEY", "")
NOTION_TOKEN = (get_secret("NOTION_TOKEN", "") or get_secret("NOTION_API_KEY", "") or "").strip()
NOTION_TRADING_DB_ID = (get_secret("NOTION_TRADING_DB_ID", "") or "43a9b887-52e2-81af-bb9b-eb80e5fb9721").strip()
NOTION_VERSION = "2022-06-28"
GOOGLE_SERVICE_ACCOUNT_JSON = get_secret("GOOGLE_SERVICE_ACCOUNT_JSON", "")
GOOGLE_BACKUP_FOLDER_ID = str(get_secret("GOOGLE_BACKUP_FOLDER_ID", "")).strip()
GOOGLE_REALTIME_FOLDER_ID = get_secret("GOOGLE_REALTIME_FOLDER_ID", "")

DB_PATH = "market_analysis.db"


# =======================================================
# 무음 예외 삼킴 방지용 진단 기록
# =======================================================
def warn_silent(message, exc=None):
    """조용히 넘어가던 실패를 로그와 세션 진단 목록에 남긴다.

    화면 흐름은 그대로 두되(예외를 다시 던지지 않음), 앱이 왜 비었는지
    사이드바 '내부 진단 로그'와 Cloud 로그에서 확인할 수 있게 한다.
    """
    text = str(message)
    if exc is not None:
        text = f"{text} ({type(exc).__name__}: {exc})"
    try:
        logger.warning(text)
    except Exception:
        pass
    try:
        bucket = st.session_state.get("_p2s_warnings")
        if bucket is None:
            bucket = []
            st.session_state["_p2s_warnings"] = bucket
        if text not in bucket:
            bucket.append(text)
            del bucket[:-40]
    except Exception:
        # 워커 스레드처럼 ScriptRunContext가 없는 곳에서는 로그만 남긴다.
        pass
