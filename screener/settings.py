"""Server-side operator settings. Credentials never enter a report or trace."""

import os
import re
import secrets
import sqlite3
from contextlib import closing

from .core import RUNTIME


FIELDS = frozenset({
    "GEMINI_API_KEY", "GEMINI_MODEL", "GROQ_API_KEY", "GROQ_MODEL",
    "GMAIL_TEST_RECIPIENT", "GMAIL_OAUTH_CLIENT_FILE",
    "NCBI_API_KEY", "NCBI_EMAIL", "TAVILY_API_KEY",
    "OPIK_API_KEY", "OPIK_WORKSPACE",
    "LOCAL_DATASET",
})
HOSTED_MODEL_SETTINGS = ("GEMINI_API_KEY","GEMINI_MODEL","GROQ_API_KEY","GROQ_MODEL")


def is_local_request(headers):
    if os.getenv("SCREENER_SHARED") == "1":
        return False
    headers = {name.lower():value for name,value in headers.items()}
    if {"forwarded", "x-forwarded-for", "x-forwarded-host", "cf-connecting-ip"} & headers.keys():
        return False
    loopback = r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?"
    return bool(re.fullmatch(loopback, headers.get("host", ""), re.I) and
                re.fullmatch(r"https?://"+loopback,headers.get("origin", ""),re.I))


def configured(name, default=""):
    if os.getenv("SCREENER_DEMO") == "1" and name in FIELDS:
        if os.getenv("SCREENER_HOSTED_DEMO")=="1" and name in HOSTED_MODEL_SETTINGS:
            return os.getenv(f"SCREENER_HOSTED_{name}",default)
        return default
    path = RUNTIME / "settings.sqlite3"
    if name in FIELDS and path.is_file():
        with closing(sqlite3.connect(path, timeout=5)) as db:
            row = db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
            if row is not None:
                return row[0]
    return os.getenv(name, default)


def save(values):
    if set(values) - FIELDS:
        raise ValueError("Unsupported setting.")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(RUNTIME / "settings.sqlite3", timeout=5)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", values.items())


def operator_code():
    RUNTIME.mkdir(parents=True, exist_ok=True)
    path = RUNTIME / "settings-access.txt"
    try:
        with path.open("x", encoding="utf8") as handle:
            handle.write(secrets.token_urlsafe(24))
    except FileExistsError:
        pass
    return path.read_text(encoding="utf8").strip()
