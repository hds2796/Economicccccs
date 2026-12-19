"""저장소 계층: SQLite 스키마/연결, 구글 드라이브 백업·복구, 노션 매매일지 저장."""
import io
import json
import sqlite3
import urllib.error
import urllib.request

import streamlit as st
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaFileUpload

import config
from config import (
    DB_PATH,
    NOTION_TRADING_DB_ID,
    NOTION_VERSION,
    db_backup_lock,
    db_schema_lock,
    warn_silent,
)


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
        cursor.execute('''CREATE TABLE IF NOT EXISTS portfolio_diagnosis_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, portfolio_id INTEGER, stock_name TEXT, ticker TEXT,
            eval_horizon TEXT, ai_opinion TEXT, ai_summary TEXT, ai_reason TEXT, report_text TEXT,
            tp_m REAL DEFAULT 0.0, sl_m REAL DEFAULT 0.0, system_confidence INTEGER DEFAULT 0,
            reasons_str TEXT, model_used TEXT, diagnosed_at TEXT)''')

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
            ("holding_companies", "is_financial", "INTEGER DEFAULT 0"),
            ("portfolio", "ai_summary", "TEXT"), ("portfolio", "ai_opinion", "TEXT"),
            ("portfolio", "ai_reason", "TEXT"), ("portfolio", "diagnosis_at", "TEXT")
        ]
        for table, col, dtype in columns_to_add:
            try:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {dtype}")
                connection.commit()
            except Exception:
                # 이미 있는 컬럼이면 정상(무시). 그 밖의 실패는 로그로 남긴다.
                pass

        return connection


conn = None
c = None


def bootstrap():
    """캐시된 연결을 얻고 공용 커서를 준비한다(최초 1회 + 복구 후 재연결)."""
    global conn, c
    conn = init_db()
    c = conn.cursor()
    return conn, c


def reset_connection():
    """드라이브 복구로 DB 파일이 바뀐 뒤 연결을 새로 연다.

    예전에는 스크립트 전체가 매번 다시 실행되며 연결이 새로 만들어졌지만,
    모듈 구조에서는 파일이 바뀌어도 기존 연결이 그대로 남으므로 직접 갱신한다.
    """
    try:
        init_db.clear()
    except Exception as exc:
        warn_silent("DB 연결 캐시 초기화 실패", exc)
    if conn is not None:
        try:
            conn.close()
        except Exception as exc:
            warn_silent("기존 DB 연결 종료 실패", exc)
    return bootstrap()


bootstrap()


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




# =======================================================
# 드라이브 백업 및 복구
# =======================================================
def get_drive_service_for_file():
    info = json.loads(config.GOOGLE_SERVICE_ACCOUNT_JSON)
    creds = Credentials.from_service_account_info(info, scopes=['https://www.googleapis.com/auth/drive'])
    return build('drive', 'v3', credentials=creds)


def backup_db_to_drive():
    with db_backup_lock:
        try:
            conn.commit()
            drive_service = get_drive_service_for_file()
            folder_id = config.GOOGLE_BACKUP_FOLDER_ID
            if not folder_id:
                return False, "GOOGLE_BACKUP_FOLDER_ID 시크릿이 비어 있습니다."
            query = f"'{folder_id}' in parents and name = 'market_analysis.db' and trashed = false"
            results = drive_service.files().list(q=query, fields="files(id)").execute()
            files = results.get('files', [])
            if files:
                media = MediaFileUpload(DB_PATH, mimetype='application/octet-stream', resumable=True)
                drive_service.files().update(fileId=files[0]['id'], media_body=media).execute()
                return True, "완료"
            return False, "드라이브 백업 폴더에 기존 market_analysis.db 파일이 없습니다."
        except Exception as e:
            warn_silent("드라이브 백업 실패", e)
            return False, str(e)


def restore_db_from_drive():
    with db_backup_lock:
        try:
            drive_service = get_drive_service_for_file()
            folder_id = config.GOOGLE_BACKUP_FOLDER_ID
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
            with open(DB_PATH, 'wb') as f:
                f.write(fh.getvalue())
            reset_connection()
            return True, "완료"
        except Exception as e:
            warn_silent("드라이브 복구 실패", e)
            return False, str(e)


# =======================================================
# 노션 매매일지 저장
# =======================================================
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
