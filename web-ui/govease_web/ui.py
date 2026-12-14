"""Shared look for the Citizen Portal and the Administration Portal."""
import streamlit as st

STYLE = """
<style>
@media (max-width: 640px) {
  .block-container { padding-left: 0.75rem; padding-right: 0.75rem; }
  h1 { font-size: 1.6rem; }
}
</style>
"""
RTL_STYLE = """
<style>
.stApp, .stMarkdown, .stAlert, label, .stRadio, .stSelectbox { direction: rtl; text-align: right; }
input[type="password"], input[aria-label*="mail"] { direction: ltr; text-align: left; }
</style>
"""
LANGUAGE_NAMES = {"en": "English", "ar": "العربية"}


def language_selector(label: str) -> str:
    return st.sidebar.selectbox(label, ("en", "ar"), key="lang", format_func=LANGUAGE_NAMES.get)


def apply_style(lang: str) -> None:
    st.markdown(STYLE + (RTL_STYLE if lang == "ar" else ""), unsafe_allow_html=True)
