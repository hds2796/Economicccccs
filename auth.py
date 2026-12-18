"""비밀번호 게이트 (query param `?pwd=...` 또는 직접 입력)."""
import streamlit as st

import config


def check_password():
    """로그인 여부를 돌려준다. 실패하면 로그인 카드만 그리고 False."""
    passwords_dict = config.USER_PASSWORDS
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

    _, mid, _ = st.columns([1, 1.15, 1])
    with mid:
        with st.container(border=True):
            st.markdown("#### 📊 PROJECT2 · STOCK")
            st.caption("퀀트 리서치 터미널에 접속합니다.")
            password = st.text_input("비밀번호를 입력하세요", type="password")
            if st.button("접속하기", type="primary", use_container_width=True):
                if password in passwords_dict:
                    st.session_state["password_correct"] = True
                    st.session_state["user_id"] = passwords_dict[password]
                    st.rerun()
                else:
                    st.error("비밀번호가 일치하지 않습니다.")
    return False
