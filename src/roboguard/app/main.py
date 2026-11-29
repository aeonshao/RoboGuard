"""Streamlit entry point:  streamlit run src/roboguard/app/main.py

Builds the process-wide Runtime once (cached) and routes to the screen scripts. Page
scripts live in `screens/`, not `pages/`, so Streamlit never auto-lists them as a fallback.
A startup failure (configuration, database, policy) is shown as a clear error page.
"""

import streamlit as st

from roboguard.app.runtime import Runtime, build_runtime

st.set_page_config(page_title="RoboGuard", page_icon="🛡️", layout="wide")

# Configuration hints shown to the operator for known startup failures.
STARTUP_HINTS = {
    "is a draft": "Set ROBOGUARD_ALLOW_DRAFT_POLICY=true to run the draft policy pack.",
    "roboguard_database_url": "Set ROBOGUARD_DATABASE_URL to the Supabase session pooler URL.",
    "connection": "Check ROBOGUARD_DATABASE_URL and that the Supabase project is not paused.",
    "api key": "Check GOOGLE_API_KEY.",
}


@st.cache_resource(show_spinner="Starting RoboGuard…")
def runtime() -> Runtime:
    return build_runtime()


try:
    st.session_state["runtime"] = runtime()
except Exception as e:  # never cached: the next page load retries startup
    st.title("RoboGuard is not configured correctly")
    st.error("The application could not start. An operator must fix its configuration.")
    message = f"{type(e).__name__}: {e}"
    st.code(message, language=None, wrap_lines=True)
    for marker, hint in STARTUP_HINTS.items():
        if marker in message.lower():
            st.info(hint)
    st.stop()

st.navigation(
    [
        st.Page("screens/review.py", title="Review a case", url_path="review", default=True),
        st.Page("screens/history.py", title="Review history", url_path="history"),
    ]
).run()
