"""The single entry point for inbound messages.

Seed data, the `POST /api/inbound` webhook (the n8n swap point) and the acceptance audit's
malformed-message test all call `ingest()`. It never rejects a message for bad content: whatever
arrives gets a row, so the worker can give it an outcome (zero lost leads). Bad *source* values
are a programming error and raise.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from psycopg import Connection

from app.db import conn as pooled_conn

SOURCES = ("inbox", "web_form", "partner")
MAX_BODY_CHARS = 200_000   # far above any real email; longer bodies are cut and marked


def _clean(value: Any, limit: int | None = None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = str(value).replace("\x00", "")   # PostgreSQL text cannot hold NUL
    if limit is not None and len(text) > limit:
        text = text[:limit] + "\n[truncated by ingest]"
    return text


def _received(value: Any) -> tuple[datetime, str | None]:
    """Parse received_at. Whatever cannot be read becomes the arrival time, plus a note for a person:
    a bad timestamp must never cost the message (it used to raise in PostgreSQL, so the webhook lost it)."""
    now = datetime.now(timezone.utc)
    if value is None or (isinstance(value, str) and not value.strip()):
        return now, None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)), None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 32503680000:
        return datetime.fromtimestamp(value, tz=timezone.utc), None   # Unix seconds (n8n often sends these)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip())
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)), None
        except ValueError:
            pass
    return now, f"[ingest: received_at {str(value)[:80]!r} could not be read; the arrival time was used]"


def ingest(source: str, from_email: str | None, from_name: str | None, subject: str | None, body: Any,
           received_at: datetime | str | None = None, *, reply_to: str | None = None,
           external_id: str | None = None, status: str = "queued",
           connection: Connection | None = None) -> int:
    """Insert one inbound message and return its id. `status='new'` keeps it out of the queue."""
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}")
    if status not in ("new", "queued"):
        raise ValueError(f"ingest status must be new or queued, not {status!r}")
    received_at, note = _received(received_at)
    text = _clean(body, MAX_BODY_CHARS) or ""
    if note:
        text = f"{text}\n\n{note}" if text else note
    email = (_clean(from_email) or "").strip() or None
    reply = (_clean(reply_to) or "").strip() or None

    def _insert(c: Connection) -> int:
        new_id = c.execute("SELECT nextval(pg_get_serial_sequence('inbound_messages', 'id')) AS id").fetchone()["id"]
        ext = external_id or f"M-{new_id:03d}"
        c.execute(
            """INSERT INTO inbound_messages (id, external_id, source, from_email, from_name, reply_to, subject, body,
                   received_at, status, queued_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s = 'queued' THEN now() END)""",
            (new_id, ext, source, email.lower() if email else None, _clean(from_name, 500), reply.lower() if reply else None,
             _clean(subject, 2000) or "", text, received_at, status, status),
        )
        return new_id

    if connection is not None:
        return _insert(connection)
    with pooled_conn() as c:
        return _insert(c)
