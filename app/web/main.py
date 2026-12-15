"""Dashboard placeholder for M0: a health check so `docker compose up -d` comes up healthy.

The real dashboard (login, Inbox, Pipeline, Lead detail, Approvals, Follow-ups, Decision log,
Metrics) arrives in M3, adapted from the desk demo.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from app.db import fetch_one

app = FastAPI(title="Brightline Studio · Lead Desk")


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    fetch_one("SELECT 1 AS ok")
    return "ok"


@app.get("/", response_class=PlainTextResponse)
def index() -> str:
    row = fetch_one("SELECT count(*) AS n FROM inbound_messages") if _schema_ready() else None
    n = row["n"] if row else 0
    return f"Brightline Studio · Lead Desk\n{n} inbound messages loaded. The dashboard arrives in M3.\n"


def _schema_ready() -> bool:
    return bool(fetch_one("SELECT to_regclass('inbound_messages') IS NOT NULL AS ok")["ok"])
