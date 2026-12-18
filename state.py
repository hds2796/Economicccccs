"""세션 상태(실시간 캐시)와 탭이 공유하는 컨텍스트."""
from dataclasses import dataclass

import streamlit as st

from services.market_data import dedupe_news, fetch_realtime_data_direct


@dataclass
class AppContext:
    """모든 탭이 함께 쓰는 읽기 전용 값 묶음."""

    current_user: str
    k_factor: float
    cached_data: dict
    analyst_universe: dict
    g_data: dict


def init_realtime_cache(cached_data):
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


def prepare_realtime_cache(cached_data):
    """세션에 실시간 캐시를 준비하고, 비어 있으면 백엔드에서 한 번 당겨온다."""
    init_realtime_cache(cached_data)
    if not st.session_state.realtime_cache.get("realtime_news") or st.session_state.realtime_cache["market_status"]["코스피"]["current"] == 0.0:
        with st.spinner("데이터 인프라 초기화 중..."):
            if new_data := fetch_realtime_data_direct():
                merge_realtime_data(new_data)
    return st.session_state.realtime_cache
