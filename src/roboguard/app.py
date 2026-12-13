"""Streamlit entry point:  streamlit run src/roboguard/app.py

Builds the process-wide Runtime once (cached) and routes between the pages. A startup
failure (configuration, database, policy) is shown as an error page with a hint.
"""

import streamlit as st

from roboguard import service, views

st.set_page_config(page_title="RoboGuard", page_icon="🛡️", layout="wide")

# Operator hints for known startup failures.
STARTUP_HINTS = {
    "is a draft": "Set ROBOGUARD_ALLOW_DRAFT_POLICY=true to run the draft policy pack.",
    "roboguard_database_url": "Set ROBOGUARD_DATABASE_URL to the Supabase session pooler URL.",
    "connection": "Check ROBOGUARD_DATABASE_URL and that the Supabase project is not paused.",
    "api key": "Check GOOGLE_API_KEY.",
}


@st.cache_resource(show_spinner="Starting RoboGuard…")
def runtime() -> service.Runtime:
    return service.build_runtime()


try:
    rt = runtime()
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
        st.Page(lambda: views.queue_page(rt), title="Case queue", url_path="queue"),
        st.Page(
            lambda: views.review_page(rt), title="Review a case", url_path="review", default=True
        ),
        st.Page(lambda: views.history_page(rt), title="Review history", url_path="history"),
    ]
).run()
