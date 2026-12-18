"""화면 테마(CSS)와 공통 레이아웃(상단 전광판 · 사이드바).

디자인 원칙: 금융 리서치/퀀트 터미널 — 딥 네이비 포인트 + 밝은 배경,
카드형 컨테이너, 숫자는 tabular-nums 로 정렬. Streamlit 위젯은 건드리지 않고
data-testid 기반 셀렉터로만 다듬어 기본 동작이 깨지지 않게 한다.
"""
import json
import urllib.parse

import streamlit as st
import streamlit.components.v1 as components

from config import db_write_lock
from services import storage
from services.market_data import fetch_cached_global_data, fetch_realtime_data_direct
from state import merge_realtime_data

_THEME_CSS = """
<style>
@import url("https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css");

:root{
  --p2s-ink:#0E1B2E;
  --p2s-navy:#16233D;
  --p2s-navy-2:#22375C;
  --p2s-slate:#5C6B82;
  --p2s-line:#E3E7EE;
  --p2s-line-soft:#EEF1F6;
  --p2s-bg:#F6F8FB;
  --p2s-card:#FFFFFF;
  --p2s-up:#E23D46;
  --p2s-down:#1F6FE0;
  --p2s-gold:#C8A44D;
  --p2s-radius:14px;
}

html, body, .stApp, [data-testid="stAppViewContainer"], input, textarea, select, button{
  font-family:"Pretendard Variable", Pretendard, "Inter", -apple-system, BlinkMacSystemFont,
              "Segoe UI", "Apple SD Gothic Neo", "Malgun Gothic", sans-serif;
  -webkit-font-smoothing:antialiased;
}
.stApp{background:var(--p2s-bg); color:var(--p2s-ink);}
[data-testid="stHeader"]{background:transparent;}
[data-testid="stMainBlockContainer"], .block-container{padding-top:1.5rem; padding-bottom:3.2rem; max-width:1560px;}

/* ---------- 타이포그래피 ---------- */
[data-testid="stMain"] h1,[data-testid="stMain"] h2,[data-testid="stMain"] h3,[data-testid="stMain"] h4{
  color:var(--p2s-ink); letter-spacing:-.015em;
}
[data-testid="stMain"] h3{font-size:1.22rem; font-weight:750; margin:.15rem 0 .5rem;}
[data-testid="stMain"] h4{font-size:1.02rem; font-weight:700;}
[data-testid="stMain"] p,[data-testid="stMain"] li,[data-testid="stMain"] label,
[data-testid="stMain"] td,[data-testid="stMain"] th{color:#22303F;}
[data-testid="stCaptionContainer"] p{color:var(--p2s-slate); font-size:.8rem; line-height:1.5;}
hr{border-color:var(--p2s-line-soft); margin:1.1rem 0;}
[data-testid="stMain"] code{background:#F1F4F9; color:#1B2A44; border-radius:6px; padding:.1rem .35rem;}

/* ---------- 사이드바 ---------- */
[data-testid="stSidebar"]{background:#FFFFFF; border-right:1px solid var(--p2s-line);}
[data-testid="stSidebar"] h3{font-size:.95rem; letter-spacing:.01em; color:var(--p2s-ink);}
[data-testid="stSidebar"] [data-testid="stSidebarNavLink"]{border-radius:10px;}
[data-testid="stSidebarNav"]{padding-top:.2rem;}
[data-testid="stSidebarNavLink"]{margin:.1rem 0; padding:.3rem .5rem; border-radius:9px; transition:background .15s ease;}
[data-testid="stSidebarNavLink"] span{font-size:.82rem; font-weight:600; color:#5C6B82;}
[data-testid="stSidebarNavLink"]:hover{background:#F3F6FB;}
[data-testid="stSidebarNavLink"][aria-current="page"]{background:#EDF2F9;}
[data-testid="stSidebarNavLink"][aria-current="page"] span{color:var(--p2s-navy); font-weight:750;}
[data-testid="stSidebarNavSeparator"]{margin:.55rem 0;}
.p2s-side-brand{font-size:.82rem; font-weight:800; letter-spacing:.22em; color:var(--p2s-navy); padding:.3rem 0 .1rem;}
.p2s-side-brand span{color:var(--p2s-gold);}
.p2s-side-sub{font-size:.6rem; letter-spacing:.22em; color:#94A2B8; margin-bottom:.75rem;}

/* ---------- 상단 히어로(전광판) ---------- */
.p2s-hero{
  display:flex; justify-content:space-between; align-items:center; gap:1rem; flex-wrap:wrap;
  padding:1.05rem 1.3rem; border-radius:18px; margin:.1rem 0 .85rem;
  background:radial-gradient(130% 165% at 0% 0%, #23395F 0%, #16233D 48%, #0B1422 100%);
  box-shadow:0 12px 28px rgba(11,20,34,.22);
}
.p2s-hero-title{display:flex; flex-direction:column; gap:.28rem;}
.p2s-brand{color:#fff; font-size:1.28rem; font-weight:800; letter-spacing:.16em; line-height:1;}
.p2s-brand span{color:var(--p2s-gold); margin:0 .12em;}
.p2s-hero-sub{color:#9DB0CB; font-size:.63rem; letter-spacing:.24em;}
.p2s-pills{display:flex; gap:.55rem; flex-wrap:wrap;}
.p2s-pill{
  display:flex; flex-direction:column; gap:.18rem; min-width:104px; padding:.5rem .72rem;
  border-radius:12px; background:rgba(255,255,255,.06); border:1px solid rgba(255,255,255,.12);
}
.p2s-pill-k{color:#A4B6CF; font-size:.61rem; letter-spacing:.1em; font-weight:600;}
.p2s-pill-v{color:#fff; font-size:.95rem; font-weight:750; font-variant-numeric:tabular-nums;}
.p2s-pill-d{font-size:.7rem; font-weight:650; font-variant-numeric:tabular-nums;}
.p2s-up{color:#FF7B83;} .p2s-down{color:#7FB2FF;} .p2s-flat{color:#B9C4D4;}
.p2s-pill-empty{color:#9DB0CB; font-size:.75rem; align-items:center; justify-content:center;}

/* ---------- 탭 ---------- */
[data-testid="stTabs"] [role="tablist"]{
  gap:.3rem; border-bottom:1px solid var(--p2s-line); padding-bottom:.05rem; flex-wrap:wrap;
}
[data-testid="stTab"]{
  padding:.5rem .95rem .6rem; border-radius:10px 10px 0 0; background:transparent;
  transition:background .15s ease;
}
[data-testid="stTab"] p{font-size:.9rem; font-weight:650; color:var(--p2s-slate); margin:0;}
[data-testid="stTab"]:hover{background:#EDF1F7;}
[data-testid="stTab"]:hover p{color:var(--p2s-navy);}
[data-testid="stTab"][data-selected="true"]{background:transparent;}
[data-testid="stTab"][data-selected="true"] p{color:var(--p2s-navy); font-weight:750;}
[data-testid="stTab"] .react-aria-SelectionIndicator{
  background:var(--p2s-navy); height:3px; border-radius:3px 3px 0 0;
}
[data-testid="stTabPanel"]{padding-top:1.15rem;}
button[data-baseweb="tab"]{font-weight:650; color:var(--p2s-slate);}
button[data-baseweb="tab"][aria-selected="true"]{color:var(--p2s-navy);}
[data-baseweb="tab-border"]{background:var(--p2s-line)!important;}

/* ---------- 카드(테두리 컨테이너) ---------- */
[data-testid="stVerticalBlockBorderWrapper"]{
  background:var(--p2s-card);
  border:1px solid var(--p2s-line)!important;
  border-radius:var(--p2s-radius)!important;
  box-shadow:0 1px 2px rgba(14,27,46,.04);
}

/* ---------- 지표 ---------- */
[data-testid="stMetric"]{
  background:#FBFCFE; border:1px solid var(--p2s-line-soft); border-radius:12px; padding:.65rem .8rem;
}
[data-testid="stMetricLabel"] p{font-size:.76rem; font-weight:600; color:var(--p2s-slate);}
[data-testid="stMetricValue"]{font-size:1.3rem; font-weight:750; color:var(--p2s-navy); font-variant-numeric:tabular-nums;}
[data-testid="stMetricDelta"]{font-size:.78rem; font-variant-numeric:tabular-nums;}

/* ---------- 아코디언 ---------- */
[data-testid="stExpander"]{
  background:#fff; border:1px solid var(--p2s-line)!important; border-radius:12px!important;
  box-shadow:0 1px 2px rgba(14,27,46,.03); overflow:hidden;
}
[data-testid="stExpander"] details{border:none!important;}
[data-testid="stExpander"] summary{padding:.55rem .85rem; font-weight:650;}
[data-testid="stExpander"] summary:hover{background:#F7F9FC;}
[data-testid="stExpander"] summary p{font-size:.88rem;}

/* ---------- 버튼 ---------- */
.stButton > button, [data-testid="stBaseButton-secondary"], [data-testid="stBaseButton-primary"]{
  border-radius:10px; font-weight:650; font-size:.86rem; letter-spacing:-.01em;
  transition:all .15s ease; padding:.42rem .9rem;
}
.stButton > button p{font-size:.86rem;}
/* primary 버튼 라벨은 항상 흰색(본문 p 색상 규칙에 덮이지 않게) */
.stButton > button[kind="primary"] p,
[data-testid="stBaseButton-primary"] p{color:#fff!important;}
.stButton > button[kind="secondary"], [data-testid="stBaseButton-secondary"]{
  background:#fff; color:#1B2A44; border:1px solid #DCE2EB;
}
.stButton > button[kind="secondary"]:hover, [data-testid="stBaseButton-secondary"]:hover{
  border-color:var(--p2s-navy); color:var(--p2s-navy);
  box-shadow:0 6px 16px rgba(14,27,46,.10); transform:translateY(-1px);
}
.stButton > button[kind="primary"], [data-testid="stBaseButton-primary"]{
  background:linear-gradient(180deg,#22375C 0%, #12203A 100%); color:#fff; border:1px solid #12203A;
}
.stButton > button[kind="primary"]:hover, [data-testid="stBaseButton-primary"]:hover{
  background:linear-gradient(180deg,#2A436E 0%, #16253F 100%); color:#fff;
  box-shadow:0 8px 20px rgba(18,32,58,.28); transform:translateY(-1px);
}

/* ---------- 입력 ---------- */
[data-baseweb="input"], [data-baseweb="base-input"], [data-baseweb="textarea"],
[data-testid="stTextInput"] input, [data-testid="stNumberInput"] input,
[data-testid="stDateInput"] input, [data-testid="stTextArea"] textarea{
  border-radius:10px!important; border-color:#DCE2EB!important;
}
[data-baseweb="select"] > div{border-radius:10px!important; border-color:#DCE2EB!important;}
[data-testid="stWidgetLabel"] p{font-size:.82rem; font-weight:600; color:#3A4760;}
[data-testid="stForm"]{border:1px solid var(--p2s-line); border-radius:12px; padding:1rem;}

/* ---------- 알림 · 진행 ---------- */
[data-testid="stAlert"]{border-radius:12px; border:1px solid var(--p2s-line);}
[data-testid="stProgressBar"] > div > div{background:var(--p2s-navy);}
[data-testid="stIFrame"]{border-radius:12px; overflow:hidden; border:1px solid var(--p2s-line); background:#fff;}
</style>
"""


def inject_theme():
    """전역 CSS를 한 번 주입한다(페이지 최상단에서 호출)."""
    st.markdown(_THEME_CSS, unsafe_allow_html=True)


def _embed_iframe(url, height=80):
    """버전 호환: 새 Streamlit은 st.iframe, 구버전은 components.iframe."""
    embed = getattr(st, "iframe", None)
    if embed is not None:
        try:
            embed(url, height=height)
            return
        except Exception:
            pass
    components.iframe(url, height=height)


def _market_pills(market_data):
    pills = []
    for key in ["코스피", "코스닥", "S&P 500", "원/달러 환율"]:
        item = market_data.get(key) or {}
        val = item.get("current", 0.0) or 0.0
        if not val:
            continue
        diff = item.get("diff", 0.0) or 0.0
        diff_pct = item.get("diff_pct", 0.0) or 0.0
        cls = "p2s-up" if diff > 0 else "p2s-down" if diff < 0 else "p2s-flat"
        sign = "+" if diff > 0 else ""
        pills.append(
            '<div class="p2s-pill">'
            f'<span class="p2s-pill-k">{key}</span>'
            f'<span class="p2s-pill-v">{val:,.2f}</span>'
            f'<span class="p2s-pill-d {cls}">{sign}{diff_pct:.2f}%</span>'
            '</div>'
        )
    return "".join(pills) or '<div class="p2s-pill p2s-pill-empty">지표 대기 중</div>'


def render_header(g_data):
    """상단 히어로 카드 + 트레이딩뷰 전광판 + 동기화 시각/갱신 버튼."""
    market_data = (g_data or {}).get("market_status", {}) or {}

    st.markdown(
        f"""
<div class="p2s-hero">
  <div class="p2s-hero-title">
    <div class="p2s-brand">PROJECT2<span>·</span>STOCK</div>
    <div class="p2s-hero-sub">QUANT RESEARCH TERMINAL</div>
  </div>
  <div class="p2s-pills">{_market_pills(market_data)}</div>
</div>
""",
        unsafe_allow_html=True,
    )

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
        "isTransparent": True,
        "displayMode": "adaptive",
        "colorTheme": "light",
        "locale": "kr"
    }
    tv_url = f"https://s.tradingview.com/embed-widget/ticker-tape/?locale=kr#{urllib.parse.quote(json.dumps(tv_config))}"
    _embed_iframe(tv_url, height=80)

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


def _render_diagnostics():
    """조용히 삼켜진 예외를 사이드바에서 확인할 수 있게 한다."""
    warns = st.session_state.get("_p2s_warnings") or []
    if not warns:
        return
    with st.expander(f"⚠️ 내부 진단 로그 ({len(warns)})", expanded=False):
        for msg in warns[-12:]:
            st.caption(f"· {msg}")
        if st.button("로그 비우기", key="p2s_clear_warn", use_container_width=True):
            st.session_state["_p2s_warnings"] = []
            st.rerun()


def render_sidebar(current_user):
    """계정 · 리스크 계수 · DB 백업/복구. 리스크 계수(k)를 돌려준다."""
    c = storage.c

    with st.sidebar:
        st.markdown(
            '<div class="p2s-side-brand">PROJECT2<span>·</span>STOCK</div>'
            '<div class="p2s-side-sub">QUANT RESEARCH TERMINAL</div>',
            unsafe_allow_html=True,
        )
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
                storage.conn.commit()

        st.divider()
        st.subheader("💾 데이터베이스 관리")
        if st.button("☁️ 구글 드라이브 백업", use_container_width=True):
            with st.spinner("클라우드 백업 중..."):
                ok, msg = storage.backup_db_to_drive()
                if ok:
                    st.success("✅ DB 백업 완료")
                else:
                    st.error(f"❌ 백업 실패: {msg}")

        if st.button("🔄 드라이브에서 복구", use_container_width=True):
            with st.spinner("데이터 복구 중..."):
                ok, msg = storage.restore_db_from_drive()
                if ok:
                    st.success("✅ 복구 완료! 새로고침 진행합니다.")
                    st.rerun()
                else:
                    st.error(f"❌ 복구 실패: {msg}")

        _render_diagnostics()

    return k_factor
