import streamlit as st

from roboguard.app import views

views.history_page(st.session_state["runtime"])
