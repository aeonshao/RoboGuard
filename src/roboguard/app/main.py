"""Streamlit entry point:  streamlit run src/roboguard/app/main.py

Builds the process-wide Runtime once (cached) and routes to the page scripts.
"""

import streamlit as st

from roboguard.app.runtime import Runtime, build_runtime

st.set_page_config(page_title="RoboGuard", page_icon="🛡️", layout="wide")


@st.cache_resource(show_spinner="Starting RoboGuard…")
def runtime() -> Runtime:
    return build_runtime()


st.session_state["runtime"] = runtime()
st.navigation(
    [
        st.Page("pages/review.py", title="Review a case", url_path="review", default=True),
        st.Page("pages/history.py", title="Review history", url_path="history"),
    ]
).run()
