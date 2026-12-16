"""Offline parts of the acceptance audit (no LLM): malformed inbound messages always get a row.

Brief §10 check 6 (zero lost leads) runs live in scripts/acceptance/a6_lost_leads.py; these tests pin the
ingest behaviour it depends on, so a regression shows up in `make test` without spending tokens.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import ingest as ingest_mod
from app.config import settings
from app.db import conn, fetch_one
from tests.test_seed import db

AUTH = ("admin", "test-pass")


@pytest.fixture
def cleanup():
    ids: list[int] = []
    yield ids
    with conn() as c:   # keep the shared test DB at its seeded 150 messages
        c.execute("DELETE FROM inbound_messages WHERE id = ANY(%s)", (ids,))


@pytest.fixture
def client():
    object.__setattr__(settings, "admin_password", AUTH[1])
    from app.web.main import app
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@db
@pytest.mark.parametrize("kw", [
    dict(from_email=None, from_name=None, subject=None, body=None),
    dict(from_email="  ", from_name="x", subject="", body="   "),
    dict(from_email="a@mail.example", from_name="a", subject="s\x00", body=b"caf\xe9 \xff\x00 budget 9000"),
    dict(from_email="a@mail.example", from_name="N" * 10_000, subject="S" * 5000, body=["a", 1, None]),
    dict(from_email="a@mail.example", from_name="a", subject="s", body="x" * (ingest_mod.MAX_BODY_CHARS + 10)),
])
def test_ingest_never_rejects_content(kw, cleanup):
    mid = ingest_mod.ingest("inbox", **kw)
    cleanup.append(mid)
    m = fetch_one("SELECT status, body, subject, from_email FROM inbound_messages WHERE id = %s", (mid,))
    assert m["status"] == "queued" and "\x00" not in m["body"] + m["subject"]
    assert len(m["body"]) <= ingest_mod.MAX_BODY_CHARS + 30


@db
@pytest.mark.parametrize("received_at", ["yesterday afternoon", 1765700000, "2026-13-45", "", None,
                                         "2026-12-01T10:00:00+00:00"])
def test_ingest_bad_received_at_keeps_the_message(received_at, cleanup):
    mid = ingest_mod.ingest("web_form", "a@mail.example", "a", "s", "We need a website.", received_at)
    cleanup.append(mid)
    m = fetch_one("SELECT status, received_at, body FROM inbound_messages WHERE id = %s", (mid,))
    assert m["status"] == "queued" and m["received_at"] is not None
    if received_at == "2026-12-01T10:00:00+00:00":
        assert m["received_at"].isoformat().startswith("2026-12-01T10:00")
    elif received_at == 1765700000:   # Unix seconds
        assert m["received_at"].year == 2025
    elif received_at not in ("", None):
        assert "received_at" in m["body"]   # the unparseable value is kept visible for a person


@db
@pytest.mark.parametrize("payload", [
    {"source": "inbox", "from_email": "w@mail.example", "body": "hi", "received_at": "yesterday"},
    {"source": "web_form", "body": 12345},
    {"source": "web_form", "body": ["need", "site"], "from_email": 7, "from_name": {"x": 1}},
    {"source": "partner", "body": "fwd", "reply_to": "not an address", "received_at": 1765700000},
])
def test_webhook_never_loses_a_message(client, payload, cleanup):
    r = client.post("/api/inbound", json=payload, auth=AUTH)
    assert r.status_code == 201, r.text
    cleanup.append(r.json()["id"])
