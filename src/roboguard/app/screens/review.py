import streamlit as st

from roboguard.app import views

views.review_page(st.session_state["runtime"])
