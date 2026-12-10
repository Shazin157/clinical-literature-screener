"""Streamlit Community Cloud entry point for the isolated public demo."""

import os
import runpy
from pathlib import Path

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from screener.settings import HOSTED_MODEL_SETTINGS


os.environ["SCREENER_DEMO"] = "1"
os.environ["SCREENER_HOSTED_DEMO"] = "1"
for setting in HOSTED_MODEL_SETTINGS:
    key = f"SCREENER_HOSTED_{setting}"
    try:
        value = st.secrets.get(key)
    except StreamlitSecretNotFoundError:
        break
    if isinstance(value,str) and value.strip():
        os.environ[key] = value.strip()

runpy.run_path(str(Path(__file__).with_name("app.py")),run_name="__main__")
