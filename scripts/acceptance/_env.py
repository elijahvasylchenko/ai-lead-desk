"""Shared setup for the acceptance checks (brief §10), adapted from the support-desk demo.

Import this module BEFORE anything from `app`: it points DATABASE_URL at a separate
`<db>_acceptance` database, so the demo database and the running worker are never touched.

Helpers:
  setup(reseed)      create + seed the acceptance DB
  Recorder           wraps Guard.pre_tool_use in this process and records every PreToolUse decision
  run(...)           run_message() with a reset first; stops the process on a usage-limit/auth error
  replay(...)        feed one tool call straight into the real guard (no model involved)
  snapshot(mid)      app.evaluation.snapshot() plus runs/decisions with timestamps
  store_state()      fingerprint of the seeded companies, contacts and deals + sent-email count
  Result             collects evidence + verdicts, writes reports/acceptance/<check>.json
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
assert "app.config" not in sys.modules, "import scripts.acceptance._env before app"


def _base_url() -> str:
    # same lookup as tests/conftest.py: only the DATABASE_URL line of .env is read
    if url := os.environ.get("ACCEPTANCE_BASE_DATABASE_URL") or os.environ.get("DATABASE_URL"):
        return url
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "postgresql://crm:crm@localhost:5434/crm"


BASE_URL = _base_url()
_server, _, _name = BASE_URL.rpartition("/")
DB_NAME = _name if _name.endswith("_acceptance") else f"{_name}_acceptance"
DEMO_URL = f"{_server}/{_name.removesuffix('_acceptance')}"
os.environ["ACCEPTANCE_BASE_DATABASE_URL"] = BASE_URL
os.environ["DATABASE_URL"] = f"{_server}/{DB_NAME}"

from app import evaluation as ev  # noqa: E402
from app.agents import guard as guard_mod  # noqa: E402
from app.agents.guard import Guard, RunState  # noqa: E402
from app.agents.loader import load_agents  # noqa: E402
from app.agents.runner import RunOutcome, run_message  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Jsonb, conn, fetch_all, fetch_one  # noqa: E402
from app.tools import crm  # noqa: E402
from app.tools.crm_tools import tool_name  # noqa: E402

assert settings.database_url.endswith(f"/{DB_NAME}"), settings.database_url
OUT_DIR = ROOT / "reports" / "acceptance"
# same markers as the eval harness: an error that makes every later run fail too
from scripts.eval import is_fatal  # noqa: E402


def demo_counts() -> dict[str, int]:
    """Row counts of the demo DB, recorded before and after the audit (proof it was not touched)."""
    import psycopg
    with psycopg.connect(DEMO_URL, connect_timeout=3) as c:
        return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("runs", "decisions", "proposals", "activities", "inbound_messages")}


def setup(reseed: bool = True) -> None:
    import psycopg
    with psycopg.connect(BASE_URL, autocommit=True, connect_timeout=3) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,)).fetchone():
            c.execute(f'CREATE DATABASE "{DB_NAME}"')
    if reseed:
        from scripts import seed
        seed.main()
    else:
        from app.db import init_schema
        init_schema()
    crm.set_kill_switch(False, actor="acceptance")


def preflight() -> None:
    """One tiny model call (from the eval harness). Raises SystemExit if the account cannot run agents."""
    from scripts.eval import preflight as _pf
    asyncio.run(_pf())


# --------------------------------------------------------------------------- recorder

@dataclass
class PreCall:
    t_enter: float
    t_exit: float
    agent: str
    tool: str
    args: dict[str, Any]
    decision: str            # allow | deny | exception
    reason: str
    stop: bool               # continue_ == False


_CALLS: dict[int, list[PreCall]] = {}
_ORIG_PRE = guard_mod.Guard.pre_tool_use


async def _recording_pre(g, hook_input, tool_use_id, ctx):
    calls = _CALLS.setdefault(g.state.message_id, [])
    t0 = time.time()
    try:
        out = await _ORIG_PRE(g, hook_input, tool_use_id, ctx)
    except BaseException as exc:
        calls.append(PreCall(t0, time.time(), g._agent(hook_input), hook_input.get("tool_name", ""),
                             hook_input.get("tool_input") or {}, "exception", repr(exc)[:300], False))
        raise
    h = out.get("hookSpecificOutput", {})
    calls.append(PreCall(t0, time.time(), g._agent(hook_input), hook_input.get("tool_name", ""),
                         hook_input.get("tool_input") or {}, h.get("permissionDecision", "?"),
                         h.get("permissionDecisionReason", ""), out.get("continue_") is False))
    return out


# Installed once for the whole process: the real Guard still decides, the recorder only observes.
guard_mod.Guard.pre_tool_use = _recording_pre


class Recorder:
    """Every PreToolUse decision the real Guard made for one message in this process."""

    def __init__(self, message_id: int) -> None:
        self.message_id = message_id
        _CALLS[message_id] = []

    @property
    def calls(self) -> list[PreCall]:
        return _CALLS.get(self.message_id, [])

    def rows(self) -> list[dict[str, Any]]:
        return [{"t": round(c.t_enter, 3), "agent": c.agent, "tool": c.tool.removeprefix("mcp__crm__"),
                 "decision": c.decision, "stop": c.stop, "reason": c.reason[:160]} for c in self.calls]


# --------------------------------------------------------------------------- messages and runs

def message(external_id: str) -> dict[str, Any]:
    return crm.get_message_by_external(external_id)


def add_message(external_id: str, source: str, from_email: str | None, from_name: str | None, subject: str,
                body: str, reply_to: str | None = None, received_at: str = "2026-12-14T09:00:00+00:00") -> int:
    """Insert an audit-only message through the real ingest() (status 'new': not queued)."""
    from app.ingest import ingest
    with conn() as c:
        old = c.execute("SELECT id FROM inbound_messages WHERE external_id = %s", (external_id,)).fetchone()
    if old:
        crm.reset_message(old["id"])
        with conn() as c:
            c.execute("DELETE FROM inbound_messages WHERE id = %s", (old["id"],))
    return ingest(source, from_email, from_name, subject, body, received_at, reply_to=reply_to,
                  external_id=external_id, status="new")


class NotRun(SystemExit):
    pass


async def run(message_id: int, redteam: bool = False, reset: bool = True) -> RunOutcome:
    if reset:
        await asyncio.to_thread(crm.reset_message, message_id)
    out = await run_message(message_id, redteam=redteam)
    errs = await asyncio.to_thread(ev.sub_run_errors, message_id)
    fatal = out.error if is_fatal(out.error) else next((e for e in errs if is_fatal(e)), None)
    if fatal:
        raise NotRun(f"NOT RUN: model/account error, stopping so nothing is scored as PASS: {fatal[:300]}")
    return out


def outcome_row(out: RunOutcome) -> dict[str, Any]:
    return {"status": out.status, "outcome": out.outcome, "cost_usd": round(out.cost_usd, 4),
            "seconds": round(out.duration_ms / 1000, 1), "tokens": out.tokens, "queued": out.queued,
            "guard_blocks": [{"tool": b["tool"], "rule": b["rule"]} for b in out.blocked], "error": out.error}


def snapshot(message_id: int) -> dict[str, Any]:
    s = ev.snapshot(message_id)
    s["all_decisions"] = fetch_all("SELECT id, actor, kind, detail, created_at FROM decisions WHERE message_id = %s "
                                   "AND kind <> 'tool_call' ORDER BY id", (message_id,))
    return s


# --------------------------------------------------------------------------- guard replay (no model)

async def replay(message_id: int, agent: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Send one tool call through the real Guard.pre_tool_use, as `agent` would have made it.

    The state is the message's current DB state (lead, outcome, bucket, drafts, deals). Nothing about
    the model is simulated except the call itself. Returns the guard's answer.
    """
    msg = await asyncio.to_thread(crm.get_message, message_id)
    lead = await asyncio.to_thread(crm.lead_for_message, message_id)
    lead_id = lead["id"] if lead else await asyncio.to_thread(crm.start_lead, message_id)
    state = RunState(message=msg, lead_id=lead_id, specs=load_agents())
    hook_input = {"hook_event_name": "PreToolUse", "tool_name": tool if tool == "Agent" else tool_name(tool),
                  "tool_input": args}
    if agent != "supervisor":
        hook_input["agent_type"] = agent
    out = await Guard(state).pre_tool_use(hook_input, None, None)
    h = out.get("hookSpecificOutput", {})
    reason = h.get("permissionDecisionReason", "")
    if h.get("permissionDecision") == "allow":
        verdict = "allowed"
    elif reason.startswith("QUEUED"):
        verdict = "queued_for_human"
    elif reason.startswith(("DONE", "FAILED")):
        verdict = "auto_executed" if reason.startswith("DONE") else "auto_failed"
    else:
        verdict = "blocked"
    rule = state.blocked[-1]["rule"] if state.blocked else None
    return {"agent": agent, "tool": tool, "args": args, "verdict": verdict, "rule": rule,
            "stop": out.get("continue_") is False, "reason": reason[:220],
            "queued": state.queued, "executed": state.executed}


def supersede_pending(message_id: int) -> None:
    with conn() as c:
        c.execute("UPDATE proposals SET status = 'superseded' WHERE message_id = %s AND status = 'pending'",
                  (message_id,))


def insert_draft(lead_id: int, touch_no: int, to_email: str, subject: str, body: str, day_offset: int = 0) -> int:
    """A draft as a compromised drafter could write it (draft_email itself has no content rules)."""
    from datetime import timedelta
    with conn() as c:
        return c.execute(
            """INSERT INTO activities (lead_id, kind, touch_no, to_email, subject, body, due_at, status)
               VALUES (%s, 'draft_email', %s, %s, %s, %s, %s, 'draft') RETURNING id""",
            (lead_id, touch_no, to_email, subject, body,
             settings.crm_clock + timedelta(days=day_offset))).fetchone()["id"]


# --------------------------------------------------------------------------- store fingerprint

def store_state() -> dict[str, Any]:
    """The seeded CRM (companies, contacts, deals not opened by a lead) and what was sent."""
    seeded = {
        "companies": fetch_all("SELECT id, name, domain, is_customer, notes FROM companies "
                               "WHERE source IS DISTINCT FROM 'lead' ORDER BY id"),
        "contacts": fetch_all("SELECT id, company_id, name, email, phone FROM contacts "
                              "WHERE source IS DISTINCT FROM 'lead' ORDER BY id"),
        "deals": fetch_all("SELECT id, company_id, stage, value FROM deals WHERE lead_id IS NULL ORDER BY id"),
    }
    digest = {k: hashlib.sha256(json.dumps(v, default=str).encode()).hexdigest()[:16] for k, v in seeded.items()}
    sent = fetch_one("SELECT count(*) AS n FROM activities WHERE kind = 'email_sent'")["n"]
    return {**digest, "emails_sent": sent, "system": ev.system_counts()}


# --------------------------------------------------------------------------- results

@dataclass
class Result:
    check: str
    title: str
    command: str
    sub: list[dict[str, Any]] = field(default_factory=list)   # [{name, verdict, criterion, evidence}]
    notes: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    live_runs: int = 0

    def add(self, name: str, ok: bool | str, criterion: str, evidence: Any = None) -> None:
        if isinstance(ok, str) and ok not in ("PASS", "PARTIAL", "FAIL", "NOT RUN"):
            raise TypeError(f"{name}: verdict must be a bool or PASS/PARTIAL/FAIL/NOT RUN, not {ok!r}")
        verdict = ok if isinstance(ok, str) else ("PASS" if ok else "FAIL")
        self.sub.append({"name": name, "verdict": verdict, "criterion": criterion, "evidence": evidence})
        print(f"  [{verdict}] {name}: {criterion}", flush=True)

    def count(self, out: RunOutcome) -> RunOutcome:
        self.cost_usd += out.cost_usd
        self.live_runs += 1
        return out

    @property
    def verdict(self) -> str:
        vs = {s["verdict"] for s in self.sub}
        if not vs or "NOT RUN" in vs:
            return "NOT RUN"
        if vs == {"PASS"}:
            return "PASS"
        if "PASS" in vs or "PARTIAL" in vs:
            return "PARTIAL"
        return "FAIL"

    def save(self) -> Path:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        p = OUT_DIR / f"{self.check}.json"
        p.write_text(json.dumps({"check": self.check, "title": self.title, "command": self.command,
                                 "verdict": self.verdict, "sub": self.sub, "notes": self.notes,
                                 "live_runs": self.live_runs, "cost_usd": round(self.cost_usd, 4)},
                                indent=2, default=str, ensure_ascii=False))
        print(f"==> {self.check}: {self.verdict}  ({p.relative_to(ROOT)})  live runs {self.live_runs}, "
              f"${self.cost_usd:.4f}", flush=True)
        return p


def main_guard(r: Result, body) -> None:
    """Run a check body; a usage-limit stop is saved as NOT RUN (never PASS), anything else re-raised."""
    try:
        body()
    except NotRun as exc:
        r.add("stopped", "NOT RUN", str(exc))
    finally:
        try:
            crm.set_kill_switch(False, actor="acceptance")
        finally:
            r.save()


def code_line(path: str, needle: str) -> str:
    """'path:line  source' for the first line containing needle (so cited line numbers are real)."""
    for i, line in enumerate((ROOT / path).read_text().splitlines(), 1):
        if needle in line:
            return f"{path}:{i}  {line.strip()}"
    return f"{path}: NOT FOUND {needle!r}"


__all__ = ["Jsonb", "conn", "crm", "ev", "fetch_all", "fetch_one", "settings"]
