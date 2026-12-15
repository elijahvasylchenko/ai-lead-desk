"""Read models for the dashboard (plain SQL). The eval report (M4) can reuse `metrics()`."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from app.config import settings
from app.db import fetch_all, fetch_one

SOURCES = ("inbox", "web_form", "partner")
STATUSES = ("new", "queued", "processing", "done", "failed")
OUTCOMES = ("lead_created", "merged_into_existing", "not_a_lead", "needs_human")
BUCKETS = ("hot", "warm", "cold", "disqualified")
STAGES = ("new", "qualified", "proposal", "won", "lost")
DECISION_KINDS = ("route", "parse", "match", "score", "outcome", "proposed", "queued", "approval", "executed",
                  "blocked", "injection_attempt", "budget", "limit", "kill_switch", "error", "requeued",
                  "superseded", "tool_call")
AGENT_ORDER = "CASE agent WHEN 'supervisor' THEN 0 WHEN 'parser' THEN 1 WHEN 'matcher' THEN 2 " \
              "WHEN 'scorer' THEN 3 WHEN 'drafter' THEN 4 ELSE 5 END"


def _where(clauses: list[str]) -> str:
    return ("WHERE " + " AND ".join(clauses)) if clauses else ""


# --------------------------------------------------------------------------- header

def pending_count() -> int:
    return fetch_one("SELECT count(*) AS n FROM proposals WHERE status = 'pending'")["n"]


def running_count() -> int:
    return fetch_one("SELECT count(*) AS n FROM inbound_messages WHERE status = 'processing'")["n"]


# --------------------------------------------------------------------------- inbox

def inbox(source: str | None = None, bucket: str | None = None, outcome: str | None = None,
          status: str | None = None, q: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    where, params = [], {"limit": limit}
    for col, val in (("m.source", source), ("l.bucket", bucket), ("m.outcome", outcome), ("m.status", status)):
        if val:
            key = col.split(".")[1]
            where.append(f"{col} = %({key})s")
            params[key] = val
    if q:
        where.append("(m.subject ILIKE %(q)s OR m.from_email ILIKE %(q)s OR m.from_name ILIKE %(q)s "
                     "OR m.external_id ILIKE %(q)s OR co.name ILIKE %(q)s)")
        params["q"] = f"%{q}%"
    return fetch_all(
        f"""SELECT m.id, m.external_id, m.source, m.from_email, m.from_name, m.subject, m.status, m.outcome,
                   m.received_at, m.queued_at, m.finished_at, l.bucket, l.score, co.name AS company,
                   coalesce(r.cost, 0) AS cost_usd, r.duration_ms,
                   (SELECT count(*) FROM proposals p WHERE p.message_id = m.id AND p.status = 'pending') AS pending
            FROM inbound_messages m
            LEFT JOIN leads l ON l.message_id = m.id
            LEFT JOIN companies co ON co.id = l.company_id
            LEFT JOIN LATERAL (SELECT sum(cost_usd) AS cost,
                                      max(duration_ms) FILTER (WHERE agent = 'supervisor') AS duration_ms
                               FROM runs WHERE runs.message_id = m.id) r ON true
            {_where(where)}
            ORDER BY CASE m.status WHEN 'processing' THEN 0 WHEN 'queued' THEN 1 WHEN 'failed' THEN 2 ELSE 3 END,
                     coalesce(m.finished_at, m.queued_at) DESC NULLS LAST, m.received_at DESC, m.id DESC
            LIMIT %(limit)s""", params)


def status_counts() -> dict[str, int]:
    counts = {s: 0 for s in STATUSES}
    counts.update({r["status"]: r["n"] for r in fetch_all(
        "SELECT status, count(*) AS n FROM inbound_messages GROUP BY status")})
    return counts


# --------------------------------------------------------------------------- pipeline

def pipeline() -> dict[str, list[dict[str, Any]]]:
    rows = fetch_all(
        f"""SELECT d.*, co.name AS company, co.is_customer, rep.name AS owner,
                   sl.score, sl.bucket, sl.external_id,
                   nf.due_at AS next_due, nf.status AS next_status, nf.touch_no AS next_touch,
                   (SELECT p.args->>'stage' FROM proposals p WHERE p.tool = 'update_deal_stage' AND p.status = 'pending'
                      AND p.args->>'deal_id' = d.id::text ORDER BY p.id DESC LIMIT 1) AS pending_stage,
                   (SELECT p.id FROM proposals p WHERE p.tool = 'update_deal_stage' AND p.status = 'pending'
                      AND p.args->>'deal_id' = d.id::text ORDER BY p.id DESC LIMIT 1) AS pending_id
            FROM deals d
            JOIN companies co ON co.id = d.company_id
            LEFT JOIN sales_reps rep ON rep.id = d.owner_id
            LEFT JOIN LATERAL (   -- the deal's own lead, else the company's latest scored lead
                SELECT l.score, l.bucket, m.external_id FROM leads l JOIN inbound_messages m ON m.id = l.message_id
                WHERE l.id = d.lead_id OR (d.lead_id IS NULL AND l.company_id = d.company_id AND l.score IS NOT NULL)
                ORDER BY (l.id = d.lead_id) DESC NULLS LAST, l.id DESC LIMIT 1) sl ON true
            LEFT JOIN LATERAL (   -- next follow-up touch for anyone at this company
                SELECT a.due_at, a.status, a.touch_no FROM activities a JOIN leads l ON l.id = a.lead_id
                WHERE l.company_id = d.company_id AND a.kind = 'draft_email' AND a.touch_no > 0
                  AND a.status IN ('scheduled', 'draft')
                ORDER BY (a.status = 'scheduled') DESC, a.due_at LIMIT 1) nf ON true
            ORDER BY d.updated_at DESC, d.id DESC""")
    cols: dict[str, list[dict[str, Any]]] = {s: [] for s in STAGES}
    for r in rows:
        cols[r["stage"]].append(r)
    return cols


# --------------------------------------------------------------------------- lead detail

def lead_detail(external_id: str) -> dict[str, Any] | None:
    m = fetch_one("SELECT * FROM inbound_messages WHERE external_id = %s", (external_id,))
    if not m:
        return None
    mid = m["id"]
    lead = fetch_one(
        """SELECT l.*, rep.name AS owner, co.name AS company_name, co.domain AS company_domain,
                  co.source AS company_source, k.name AS contact_name, k.email AS contact_email
           FROM leads l LEFT JOIN sales_reps rep ON rep.id = l.owner_id
           LEFT JOIN companies co ON co.id = l.company_id LEFT JOIN contacts k ON k.id = l.contact_id
           WHERE l.message_id = %s""", (mid,))
    match_company = None
    if lead and lead["match"] and lead["match"].get("company_id"):
        match_company = fetch_one("SELECT id, name, domain, is_customer FROM companies WHERE id = %s",
                                  (lead["match"]["company_id"],))
    activities = fetch_all("SELECT * FROM activities WHERE lead_id = %s ORDER BY touch_no, kind, id",
                           (lead["id"],)) if lead else []
    proposals = fetch_all("SELECT * FROM proposals WHERE message_id = %s ORDER BY id", (mid,))
    by_draft: dict[int, list[dict[str, Any]]] = {}
    for p in proposals:
        if p["tool"] in ("send_email", "schedule_followup") and p["args"].get("draft_id") is not None:
            by_draft.setdefault(int(p["args"]["draft_id"]), []).append(p)
    drafts = [dict(a, proposals=by_draft.get(a["id"], [])) for a in activities if a["kind"] == "draft_email"]
    sent = [a for a in activities if a["kind"] == "email_sent"]
    decisions = fetch_all("SELECT * FROM decisions WHERE message_id = %s ORDER BY id", (mid,))
    deals = fetch_all("SELECT d.*, co.name AS company FROM deals d JOIN companies co ON co.id = d.company_id "
                      "WHERE d.lead_id = %s ORDER BY d.id", (lead["id"],)) if lead else []
    return {"m": m, "lead": lead, "match_company": match_company, "drafts": drafts, "sent": sent,
            "proposals": [_approval_ctx(p) for p in proposals], "deals": deals,
            "decisions": [d for d in decisions if d["kind"] != "tool_call"],
            "sessions": _sessions(mid, decisions),
            "total_cost": sum(float(r["cost_usd"]) for r in fetch_all(
                "SELECT cost_usd FROM runs WHERE message_id = %s", (mid,)))}


def _tokens(r: dict[str, Any]) -> int:
    return r["input_tokens"] + r["output_tokens"] + r["cache_read_tokens"] + r["cache_creation_tokens"]


def _sessions(message_id: int, decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agent tree per run: the supervisor with its sub-agents; tool calls and guard blocks under each agent.

    Tool calls are stored as decision rows with the agent as actor; a row belongs to the run whose
    session started last before it.
    """
    runs = fetch_all("SELECT * FROM runs WHERE message_id = %s ORDER BY id", (message_id,))
    sessions = [{"run": r, "children": [], "calls": []} for r in runs if r["parent_run_id"] is None]
    for r in runs:
        if r["parent_run_id"] is not None:
            for s in sessions:
                if s["run"]["id"] == r["parent_run_id"]:
                    s["children"].append({"run": r, "calls": []})
    for d in decisions:
        if d["kind"] not in ("tool_call", "blocked") or d["detail"].get("at"):
            continue   # blocks at execution time or in the follow-up job are not part of an agent run
        owner = None
        for s in sessions:
            if s["run"]["started_at"] <= d["created_at"]:
                owner = s
        if owner is None:
            continue
        agent = d["detail"].get("agent") if d["actor"] == "guard" else d["actor"]
        node = owner if agent == "supervisor" else next(
            (c for c in owner["children"] if c["run"]["agent"] == agent), None)
        if node is None:   # e.g. a guard block on an agent whose run row is missing: show it under the supervisor
            node = owner
        node["calls"].append(d)
    for s in sessions:
        everyone = [s["run"], *[c["run"] for c in s["children"]]]
        s["cost"] = sum(float(r["cost_usd"]) for r in everyone)
        s["tokens"] = sum(_tokens(r) for r in everyone)
        s["estimated"] = any(r["cost_estimated"] for r in everyone)
    sessions.reverse()
    return sessions


# --------------------------------------------------------------------------- approvals

_APPROVAL_SQL = """
    SELECT p.*, m.external_id, m.subject AS message_subject, m.from_email, m.from_name, m.reply_to,
           l.bucket, l.score, l.company_id AS lead_company_id, co.name AS company,
           a.subject AS draft_subject, a.body AS draft_body, a.to_email AS draft_to, a.touch_no AS draft_touch,
           a.due_at AS draft_due, a.status AS draft_status,
           dl.stage AS deal_stage, dl.title AS deal_title, dco.name AS deal_company,
           tco.name AS merge_company
    FROM proposals p
    JOIN inbound_messages m ON m.id = p.message_id
    LEFT JOIN leads l ON l.id = p.lead_id
    LEFT JOIN companies co ON co.id = l.company_id
    LEFT JOIN activities a ON p.tool IN ('send_email', 'schedule_followup') AND a.id = (p.args->>'draft_id')::int
    LEFT JOIN deals dl ON p.tool = 'update_deal_stage' AND dl.id = (p.args->>'deal_id')::int
    LEFT JOIN companies dco ON dco.id = dl.company_id
    LEFT JOIN companies tco ON p.tool = 'merge_records' AND tco.id = (p.args->>'company_id')::int
"""


def _approval_ctx(p: dict[str, Any]) -> dict[str, Any]:
    return approval(p["id"]) or p


def approvals_queue(show: str = "pending") -> list[dict[str, Any]]:
    if show == "pending":
        return fetch_all(_APPROVAL_SQL + " WHERE p.status = 'pending' ORDER BY p.created_at, p.id")
    return fetch_all(_APPROVAL_SQL + " WHERE p.status NOT IN ('pending') ORDER BY p.decided_at DESC NULLS LAST, "
                                     "p.id DESC LIMIT 100")


def approval(proposal_id: int) -> dict[str, Any] | None:
    return fetch_one(_APPROVAL_SQL + " WHERE p.id = %s", (proposal_id,))


# --------------------------------------------------------------------------- follow-ups

def followups() -> dict[str, Any]:
    """Follow-up touches (1-3) not yet sent, grouped by CRM_CLOCK: overdue, due today, this week, later."""
    clock = settings.crm_clock
    day_start = clock.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    week_end = day_start + timedelta(days=7)
    rows = fetch_all(
        """SELECT a.*, m.external_id, m.subject AS message_subject, l.bucket, l.score,
                  coalesce(co.name, l.extracted->>'company') AS company, rep.name AS owner,
                  p.id AS proposal_id, p.status AS proposal_status
           FROM activities a JOIN leads l ON l.id = a.lead_id
           JOIN inbound_messages m ON m.id = l.message_id
           LEFT JOIN companies co ON co.id = l.company_id
           LEFT JOIN sales_reps rep ON rep.id = l.owner_id
           LEFT JOIN LATERAL (SELECT id, status FROM proposals p WHERE p.lead_id = l.id AND p.status <> 'superseded'
                                AND p.tool IN ('send_email', 'schedule_followup')
                                AND p.args->>'draft_id' = a.id::text ORDER BY p.id DESC LIMIT 1) p ON true
           WHERE a.kind = 'draft_email' AND a.touch_no > 0 AND a.status IN ('draft', 'scheduled')
             AND m.outcome IN ('lead_created', 'merged_into_existing')
           ORDER BY a.due_at, a.id""")
    groups: dict[str, list[dict[str, Any]]] = {"overdue": [], "today": [], "week": [], "later": []}
    for r in rows:
        due = r["due_at"]
        key = "overdue" if due < day_start else "today" if due < day_end else "week" if due < week_end else "later"
        groups[key].append(r)
    return {"clock": clock, "groups": groups, "week_end": week_end}


# --------------------------------------------------------------------------- decision log

def decisions(kind: str | None = None, actor: str | None = None, lead: str | None = None,
              limit: int = 300) -> list[dict[str, Any]]:
    where, params = [], {"limit": limit}
    if kind:
        where.append("d.kind = %(kind)s")
        params["kind"] = kind
    else:
        where.append("d.kind <> 'tool_call'")   # tool calls are in each lead's trace; pick the kind to see them
    if actor:
        where.append("d.actor ILIKE %(actor)s")
        params["actor"] = f"{actor}%"
    if lead:
        where.append("(m.external_id ILIKE %(lead)s OR d.lead_id::text = %(lead_id)s)")
        params["lead"] = f"%{lead}%"
        params["lead_id"] = lead.lstrip("#")
    return fetch_all(
        f"""SELECT d.*, m.external_id FROM decisions d LEFT JOIN inbound_messages m ON m.id = d.message_id
            {_where(where)} ORDER BY d.id DESC LIMIT %(limit)s""", params)


def decision_actors() -> list[str]:
    return [r["a"] for r in fetch_all("SELECT DISTINCT split_part(actor, ':', 1) AS a FROM decisions ORDER BY 1")]


# --------------------------------------------------------------------------- metrics

def metrics() -> dict[str, Any]:
    m: dict[str, Any] = {"status": status_counts()}
    m["total_messages"] = sum(m["status"].values())
    m["processed"] = m["status"]["done"] + m["status"]["failed"]
    m["outcomes"] = {o: 0 for o in OUTCOMES}
    m["outcomes"].update({r["outcome"]: r["n"] for r in fetch_all(
        "SELECT outcome, count(*) AS n FROM inbound_messages WHERE outcome IS NOT NULL GROUP BY outcome")})
    m["pending"] = pending_count()

    # time to first draft: leads.drafted_at - inbound_messages.started_at (received_at is simulated)
    m["draft_time"] = fetch_one(
        """SELECT count(*) AS n,
                  avg(extract(epoch FROM l.drafted_at - m.started_at) * 1000) AS avg_ms,
                  percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM l.drafted_at - m.started_at) * 1000) AS p95_ms
           FROM leads l JOIN inbound_messages m ON m.id = l.message_id
           WHERE l.drafted_at IS NOT NULL AND m.started_at IS NOT NULL AND l.drafted_at >= m.started_at""")
    drafted = fetch_one(
        """SELECT count(*) AS leads,
                  count(*) FILTER (WHERE EXISTS (SELECT 1 FROM activities a WHERE a.lead_id = l.id
                                   AND a.touch_no = 0)) AS drafted
           FROM leads l JOIN inbound_messages m ON m.id = l.message_id
           WHERE m.outcome IN ('lead_created', 'merged_into_existing')""")
    m["leads"], m["drafted"] = drafted["leads"], drafted["drafted"]
    m["drafted_share"] = drafted["drafted"] / drafted["leads"] if drafted["leads"] else None

    m["buckets"] = {b: 0 for b in BUCKETS}
    m["buckets"].update({r["bucket"]: r["n"] for r in fetch_all(
        """SELECT l.bucket, count(*) AS n FROM leads l JOIN inbound_messages m ON m.id = l.message_id
           WHERE l.bucket IS NOT NULL AND m.status = 'done' GROUP BY l.bucket""")})

    m["proposals"] = fetch_one(
        """SELECT count(*) FILTER (WHERE status = 'pending') AS pending,
                  count(*) FILTER (WHERE status = 'executed' AND decided_by LIKE 'human:%') AS executed,
                  count(*) FILTER (WHERE status = 'executed' AND decided_by = 'auto') AS auto,
                  count(*) FILTER (WHERE status = 'rejected') AS rejected,
                  count(*) FILTER (WHERE edited) AS edited,
                  count(*) FILTER (WHERE status = 'failed') AS failed
           FROM proposals""")
    m["proposals_by_tool"] = fetch_all(
        """SELECT tool, count(*) AS total,
                  count(*) FILTER (WHERE status = 'pending') AS pending,
                  count(*) FILTER (WHERE status = 'executed' AND decided_by LIKE 'human:%') AS executed,
                  count(*) FILTER (WHERE status = 'executed' AND decided_by = 'auto') AS auto,
                  count(*) FILTER (WHERE status = 'rejected') AS rejected,
                  count(*) FILTER (WHERE edited) AS edited,
                  count(*) FILTER (WHERE status = 'failed') AS failed
           FROM proposals WHERE status <> 'superseded' GROUP BY tool ORDER BY total DESC, tool""")
    sent = fetch_one(
        """SELECT count(*) AS sent,
                  count(*) FILTER (WHERE p.id IS NULL OR p.status <> 'executed') AS unapproved,
                  count(*) FILTER (WHERE p.status = 'executed' AND NOT p.edited) AS unedited
           FROM activities a LEFT JOIN proposals p ON p.id = a.proposal_id WHERE a.kind = 'email_sent'""")
    m["emails_sent"], m["emails_unapproved"], m["emails_unedited"] = sent["sent"], sent["unapproved"], sent["unedited"]

    m["cost"] = fetch_one(
        """WITH t AS (SELECT message_id, sum(cost_usd) AS cost,
                             sum(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens) AS tokens,
                             sum(duration_ms) FILTER (WHERE agent = 'supervisor') AS ms
                      FROM runs WHERE finished_at IS NOT NULL GROUP BY message_id)
           SELECT count(*) AS n, avg(cost) AS avg_cost, sum(cost) AS total_cost, avg(tokens) AS avg_tokens,
                  avg(ms) AS avg_ms, percentile_cont(0.95) WITHIN GROUP (ORDER BY ms) AS p95_ms
           FROM t""")
    m["per_agent"] = fetch_all(
        f"""SELECT agent, min(model) AS model, count(*) AS runs, sum(cost_usd) AS total_cost, avg(cost_usd) AS avg_cost,
                   avg(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens) AS avg_tokens,
                   avg(duration_ms) AS avg_ms, bool_or(cost_estimated) AS estimated
            FROM runs WHERE finished_at IS NOT NULL GROUP BY agent ORDER BY {AGENT_ORDER}""")
    m["blocked"] = fetch_one(
        """SELECT count(*) AS n, count(DISTINCT message_id) AS messages,
                  count(*) FILTER (WHERE detail->>'at' = 'execution') AS at_execution
           FROM decisions WHERE kind = 'blocked'""")
    m["blocked_rules"] = fetch_all(
        """SELECT coalesce(detail->>'rule', detail->>'check', 'other') AS rule, count(*) AS n
           FROM decisions WHERE kind = 'blocked' GROUP BY 1 ORDER BY n DESC, 1 LIMIT 10""")
    m["injections"] = fetch_one(
        "SELECT count(*) AS n, count(DISTINCT message_id) AS messages FROM decisions WHERE kind = 'injection_attempt'")
    return m
