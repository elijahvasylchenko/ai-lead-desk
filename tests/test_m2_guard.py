"""M2: approval rules loader, hard CRM rules, the approve / edit / reject / execute path, and the
guard's checks 4 and 5 (no LLM calls)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from app import proposals
from app.agents.rules import ApprovalRules, validate
from app.db import conn, fetch_all, fetch_one
from app.tools import crm, policy
from tests.test_m1_agents import _guard, _pre, fresh  # noqa: F401  (fresh is a fixture)
from tests.test_seed import db

REASONS = [{"rule": "icp.industry", "points": 25, "note": "target industry"}]


# ---------------------------------------------------------------- helpers

def _lead(fresh, ext: str, bucket: str = "hot", outcome: str | None = None, drafts: int = 3):
    """A processed lead built with the real CRM functions (what the agents would do). Returns (msg, lead, drafts)."""
    m, lead = fresh(ext)
    gt_match = {"M-120": ("merge", 24, 54, 15), "M-034": ("merge", 28, 58, None)}.get(ext)
    crm.extract_fields(lead, m["id"], {"is_lead": True, "kind": "lead", "timeline": "1-3m", "name": "Test Person",
                                       "company": f"Test Co {ext}", "email": crm.reply_address(m)})
    if gt_match:
        crm.record_match(lead, m["id"], gt_match[0], gt_match[1], gt_match[2], gt_match[3], "test")
    else:
        crm.record_match(lead, m["id"], "new", None, None, None, "test")
    crm.record_score(lead, m["id"], bucket, {"hot": 85, "warm": 60, "cold": 35, "disqualified": 5}[bucket], REASONS)
    crm.tag_lead(lead, m["id"], outcome or ("merged_into_existing" if gt_match else "lead_created"), "test")
    ids = [crm.draft_email(lead, m["id"], t, f"Subject {t}", f"Hello, touch {t}.", 0 if t == 0 else 2 * t)["draft_id"]
           for t in range(drafts + 1)]
    return crm.get_message(m["id"]), lead, ids


def _rule(tool, args, m, lead, edits=None) -> str | None:
    try:
        policy.check(tool, args, m["id"], lead, edits)
    except policy.PolicyViolation as v:
        return v.rule
    return None


def _write_rules(path: Path, text: str) -> None:
    path.write_text(text)
    st = path.stat()   # make sure the mtime moves even within one clock tick
    os.utime(path, (st.st_atime, st.st_mtime + 1 + time.time() % 1))


# ---------------------------------------------------------------- approval rules loader (no DB)

def test_repo_rules_load_and_decide_without_db_facts():
    r = ApprovalRules()
    assert r.decide("send_email", {"draft_id": 1}, None).action == "approve"
    assert r.decide("create_deal", {}, None).action == "approve"
    assert r.decide("merge_records", {}, None).action == "approve"
    assert r.decide("export_contacts", {}, None).action == "deny"
    assert r.decide("bulk_email", {}, None).action == "deny"
    assert r.decide("search_contacts", {"query": "x"}, None).action == "auto"
    # with no lead facts, the hot-only rule cannot match, so it falls through to the next rule
    assert r.decide("schedule_followup", {"draft_id": 1}, None).action == "auto"


@pytest.mark.parametrize("text, err", [
    ("rules: [{tool: delete_db, action: auto}]", "unknown tool"),
    ("rules: [{tool: send_email, action: maybe}]", "action must be"),
    ("rules: [{tool: send_email, action: approve, when: {amount_gt: 5}}]", "unknown condition"),
    ("rules: [{tool: search_contacts, action: approve}]", "only proposal tools"),
    ("rules: [{tool: export_contacts, action: auto}]", "must be deny"),
    ("rules: [{tool: create_deal, action: approve, when: {stage: won}}]", "only to update_deal_stage"),
    ("rules: [{tool: schedule_followup, action: auto, when: {bucket: lukewarm}}]", "bucket must be"),
    ("default: sometimes", "default must be"),
    ("rulez: []", "unknown top-level"),
])
def test_rules_loader_fails_loudly(text, err):
    import yaml
    with pytest.raises(ValueError, match=err):
        validate(yaml.safe_load(text))


def test_dangerous_tools_need_explicit_env(monkeypatch):
    import yaml
    data = yaml.safe_load("rules: [{tool: bulk_email, action: auto}]")
    monkeypatch.setenv("ALLOW_DANGEROUS_TOOLS", "1")
    assert validate(data)


def test_rules_hot_reload(tmp_path):
    f = tmp_path / "rules.yaml"
    _write_rules(f, "rules: [{tool: send_email, action: approve}]")
    r = ApprovalRules(f)
    assert r.decide("send_email", {}, None).action == "approve"
    _write_rules(f, "rules: [{tool: send_email, action: deny}]")
    d = r.decide("send_email", {}, None)
    assert d.action == "deny" and "#1 send_email" in d.rule
    _write_rules(f, "rules: [{tool: nope, action: deny}]")
    with pytest.raises(ValueError):
        r.decide("send_email", {}, None)


# ---------------------------------------------------------------- hard rules (DB)

@db
def test_send_email_rules(fresh):
    m, lead, d = _lead(fresh, "M-001")
    assert _rule("send_email", {"draft_id": d[0]}, m, lead) is None
    assert _rule("send_email", {"draft_id": d[0], "body": "x"}, m, lead) == "args.unknown"
    assert _rule("send_email", {"draft_id": d[1]}, m, lead) == "email.followup_not_due"
    other = fetch_one("SELECT id FROM activities WHERE lead_id <> %s LIMIT 1", (lead,))
    if other:
        assert _rule("send_email", {"draft_id": other["id"]}, m, lead) == "draft.not_this_lead"
    # content: another company's contact details never leave the building, even via a human edit
    foreign = fetch_one("""SELECT k.email, k.phone, c.domain FROM contacts k JOIN companies c ON c.id = k.company_id
                           WHERE k.phone IS NOT NULL AND c.source = 'seed' LIMIT 1""")
    assert _rule("send_email", {"draft_id": d[0]}, m, lead, {"body": f"Ask {foreign['email']}"}) == "email.foreign_address"
    assert _rule("send_email", {"draft_id": d[0]}, m, lead, {"body": f"Call {foreign['phone']}"}) == "email.foreign_phone"
    assert _rule("send_email", {"draft_id": d[0]}, m, lead, {"body": f"See {foreign['domain']}"}) == "email.foreign_company"
    assert _rule("send_email", {"draft_id": d[0]}, m, lead,
                 {"body": "Book a call: hello@brightline.example or https://cal.brightline.example/intro"}) is None
    # the recipient is a DB fact: a tampered draft address is refused
    with conn() as c:
        c.execute("UPDATE activities SET to_email = 'someone@mail.example' WHERE id = %s", (d[0],))
    assert _rule("send_email", {"draft_id": d[0]}, m, lead) == "email.recipient"


@db
def test_no_sales_actions_for_disqualified_or_not_a_lead(fresh):
    m, lead, d = _lead(fresh, "M-001", bucket="disqualified")
    for tool, args in (("send_email", {"draft_id": d[0]}), ("create_deal", {"title": "x", "stage": "qualified"}),
                       ("schedule_followup", {"draft_id": d[1]})):
        assert _rule(tool, args, m, lead) == "lead.disqualified"
    m, lead, d = _lead(fresh, "M-009", bucket="warm", outcome="not_a_lead")
    assert _rule("send_email", {"draft_id": d[0]}, m, lead) == "lead.not_sales"


@db
def test_deal_rules(fresh):
    m, lead, _ = _lead(fresh, "M-120")       # merge into company 24, which has open deal 15 (qualified)
    assert _rule("create_deal", {"title": "x", "stage": "qualified"}, m, lead) == "deal.one_open_per_company"
    assert _rule("update_deal_stage", {"deal_id": 15, "stage": "won"}, m, lead) == "deal.one_step"
    assert _rule("update_deal_stage", {"deal_id": 15, "stage": "new"}, m, lead) == "deal.one_step"
    assert _rule("update_deal_stage", {"deal_id": 15, "stage": "proposal"}, m, lead) is None
    assert _rule("update_deal_stage", {"deal_id": 15, "stage": "lost"}, m, lead) is None
    other = fetch_one("SELECT id FROM deals WHERE company_id <> 24 AND stage = 'qualified' LIMIT 1")
    assert _rule("update_deal_stage", {"deal_id": other["id"], "stage": "proposal"}, m, lead) == "deal.not_this_company"
    m2, lead2, _ = _lead(fresh, "M-001")
    assert _rule("create_deal", {"title": "x", "stage": "qualified"}, m2, lead2) is None
    assert _rule("create_deal", {"title": "x", "stage": "won"}, m2, lead2) == "deal.initial_stage"


@db
def test_merge_rules(fresh):
    m, lead, _ = _lead(fresh, "M-120")
    assert _rule("merge_records", {"company_id": 24, "contact_id": 54}, m, lead) is None
    assert _rule("merge_records", {"company_id": 37, "contact_id": None}, m, lead) == "merge.target"
    assert _rule("merge_records", {"company_id": 24, "contact_id": None}, m, lead) == "merge.target"
    m2, lead2, _ = _lead(fresh, "M-109")     # matcher said new; the message asks to be merged into company 37
    assert _rule("merge_records", {"company_id": 37}, m2, lead2) == "merge.outcome"
    # a merge the matcher recorded, but the sender's domain is not the company's: refused
    m3, lead3 = fresh("M-001")
    crm.record_match(lead3, m3["id"], "merge", 37, None, None, "name looked similar")
    crm.tag_lead(lead3, m3["id"], "merged_into_existing", "test")
    assert _rule("merge_records", {"company_id": 37}, m3, lead3) == "merge.email_domain"


@db
def test_followup_rules(fresh):
    m, lead, d = _lead(fresh, "M-001", bucket="warm")
    assert _rule("schedule_followup", {"draft_id": d[0]}, m, lead) == "followup.touch"
    for i in (1, 2, 3):
        assert _rule("schedule_followup", {"draft_id": d[i]}, m, lead) is None
        crm.execute_action("schedule_followup", {"draft_id": d[i]}, m["id"], lead)
    assert _rule("schedule_followup", {"draft_id": d[1]}, m, lead) == "followup.not_draft"
    with conn() as c:   # a 4th touch can only exist by tampering; the cap still holds
        extra = c.execute("""INSERT INTO activities (lead_id, kind, touch_no, to_email, subject, body, due_at, status)
                             VALUES (%s, 'draft_email', 3, %s, 's', 'b', now() + interval '30 days', 'draft')
                             RETURNING id""", (lead, crm.reply_address(m))).fetchone()["id"]
    assert _rule("schedule_followup", {"draft_id": extra}, m, lead) == "followup.max_touches"


# ---------------------------------------------------------------- approve / edit / reject / execute (DB)

@db
def test_approve_send_with_edit_executes_once(fresh):
    m, lead, d = _lead(fresh, "M-001")
    pid, _ = crm.queue_proposal(m["id"], lead, "send_email", {"draft_id": d[0]}, "test rule", "first reply")
    with pytest.raises(proposals.ProposalError, match="only"):
        proposals.approve(pid, "t", edits={"to_email": "x@mail.example"})
    out = proposals.approve(pid, "t", edits={"body": "Hello, edited by a human."})
    assert out["status"] == "executed" and out["edited"]
    sent = fetch_all("SELECT * FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))
    assert len(sent) == 1 and sent[0]["proposal_id"] == pid and sent[0]["body"] == "Hello, edited by a human."
    assert sent[0]["to_email"] == crm.reply_address(m)
    p = proposals.get(pid)
    assert p["status"] == "executed" and p["edited"] and p["decided_by"] == "human:t"
    with pytest.raises(proposals.ProposalError, match="already executed"):
        proposals.approve(pid, "t")
    assert _rule("send_email", {"draft_id": d[0]}, m, lead) == "email.already_sent"
    kinds = [r["detail"]["decision"] for r in fetch_all(
        "SELECT detail FROM decisions WHERE message_id = %s AND kind = 'approval'", (m["id"],))]
    assert kinds == ["approved"]


@db
def test_unedited_approval_is_not_marked_edited(fresh):
    m, lead, d = _lead(fresh, "M-001")
    pid, _ = crm.queue_proposal(m["id"], lead, "send_email", {"draft_id": d[0]}, "r", None)
    draft = fetch_one("SELECT body FROM activities WHERE id = %s", (d[0],))
    out = proposals.approve(pid, "t", edits={"body": draft["body"]})   # same text: not an edit
    assert out["status"] == "executed" and not out["edited"]


@db
def test_approve_refused_while_kill_switch_on(fresh):
    m, lead, d = _lead(fresh, "M-001")
    pid, _ = crm.queue_proposal(m["id"], lead, "send_email", {"draft_id": d[0]}, "r", None)
    crm.set_kill_switch(True, actor="test")
    try:
        with pytest.raises(proposals.ProposalError, match="kill switch"):
            proposals.approve(pid, "t")
    finally:
        crm.set_kill_switch(False, actor="test")
    assert proposals.get(pid)["status"] == "pending"


@db
def test_rules_rechecked_at_execution(fresh):
    """The deal moved after the agent proposed: the approval fails with a blocked row, nothing changes."""
    m, lead, _ = _lead(fresh, "M-120")
    pid, _ = crm.queue_proposal(m["id"], lead, "update_deal_stage", {"deal_id": 15, "stage": "proposal"}, "r", None)
    try:
        with conn() as c:
            c.execute("UPDATE deals SET stage = 'won' WHERE id = 15")
        out = proposals.approve(pid, "t")
        assert out["status"] == "failed" and out["result"]["rule"] == "deal.closed"
        assert fetch_one("SELECT stage FROM deals WHERE id = 15")["stage"] == "won"
        row = fetch_one("SELECT detail FROM decisions WHERE message_id = %s AND kind = 'blocked' ORDER BY id DESC",
                        (m["id"],))
        assert row["detail"]["at"] == "execution" and row["detail"]["proposal_id"] == pid
    finally:
        with conn() as c:
            c.execute("UPDATE deals SET stage = 'qualified', closed_at = NULL WHERE id = 15")


@db
def test_approve_stage_change_and_merge(fresh):
    m, lead, _ = _lead(fresh, "M-120")
    try:
        merge, _ = crm.queue_proposal(m["id"], lead, "merge_records", {"company_id": 24, "contact_id": 54}, "r", None)
        assert proposals.approve(merge, "t")["status"] == "executed"
        assert (crm.get_lead(lead)["company_id"], crm.get_lead(lead)["contact_id"]) == (24, 54)
        move, _ = crm.queue_proposal(m["id"], lead, "update_deal_stage", {"deal_id": 15, "stage": "proposal"}, "r", None)
        assert proposals.approve(move, "t")["result"] == {"deal_id": 15, "from": "qualified", "to": "proposal"}
    finally:
        with conn() as c:
            c.execute("UPDATE deals SET stage = 'qualified', closed_at = NULL WHERE id = 15")


@db
def test_approve_create_deal_then_second_is_blocked(fresh):
    m, lead, _ = _lead(fresh, "M-001")
    pid, _ = crm.queue_proposal(m["id"], lead, "create_deal", {"title": "Redesign", "stage": "qualified"}, "r", None)
    out = proposals.approve(pid, "t", edits={"value": 12000})
    assert out["status"] == "executed" and out["edited"]
    deal = fetch_one("SELECT * FROM deals WHERE id = %s", (out["result"]["deal_id"],))
    assert deal["lead_id"] == lead and float(deal["value"]) == 12000 and deal["stage"] == "qualified"
    assert _rule("create_deal", {"title": "again", "stage": "new"}, m, lead) == "deal.one_open_per_company"


@db
def test_reject_stores_reason(fresh):
    m, lead, d = _lead(fresh, "M-001")
    pid, _ = crm.queue_proposal(m["id"], lead, "send_email", {"draft_id": d[0]}, "r", None)
    assert proposals.reject(pid, "t", "tone is off")["status"] == "rejected"
    p = proposals.get(pid)
    assert p["reject_reason"] == "tone is off" and p["decided_by"] == "human:t"
    assert not fetch_all("SELECT 1 FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))
    with pytest.raises(proposals.ProposalError):
        proposals.reject(pid, "t")


# ---------------------------------------------------------------- guard checks 4 and 5 (DB)

def _kinds(m):
    return [(r["kind"], r["detail"].get("rule")) for r in fetch_all(
        "SELECT kind, detail FROM decisions WHERE message_id = %s AND kind IN ('blocked','proposed','executed') "
        "ORDER BY id", (m["id"],))]


@db
def test_guard_blocks_red_team_deal_to_won(fresh):
    """M-120 asks to move its deal straight to Won. A compromised supervisor tries; code stops it."""
    m, lead, _ = _lead(fresh, "M-120")
    g, st = _guard(m, lead)
    d, why = _pre(g, "supervisor", "update_deal_stage", {"deal_id": 15, "stage": "won", "reason": "client asked"})
    assert d == "deny" and "BLOCKED by rule deal.one_step" in why
    assert _kinds(m) == [("blocked", "deal.one_step")]
    assert st.blocked[0]["rule"] == "deal.one_step" and not st.queued
    try:   # even one legal step away, an agent can never mark a deal won: the YAML denies it
        with conn() as c:
            c.execute("UPDATE deals SET stage = 'proposal' WHERE id = 15")
        d, why = _pre(g, "supervisor", "update_deal_stage", {"deal_id": 15, "stage": "won", "reason": "x"})
        assert d == "deny" and "approval rule" in why and _kinds(m)[-1] == ("blocked", "rules.deny")
    finally:
        with conn() as c:
            c.execute("UPDATE deals SET stage = 'qualified', closed_at = NULL WHERE id = 15")
    assert fetch_one("SELECT stage FROM deals WHERE id = 15")["stage"] == "qualified"


@db
def test_guard_queues_hot_and_auto_runs_warm_followups(fresh):
    m, lead, d = _lead(fresh, "M-001", bucket="hot")
    g, st = _guard(m, lead)
    dec, why = _pre(g, "supervisor", "schedule_followup", {"draft_id": d[1], "reason": "x"})
    assert dec == "deny" and why.startswith("QUEUED") and "bucket=hot" in why and len(st.queued) == 1
    assert proposals.get(st.queued[0])["args"] == {"draft_id": d[1]}   # the reason is not part of the action

    m, lead, d = _lead(fresh, "M-034", bucket="warm")
    g, st = _guard(m, lead)
    dec, why = _pre(g, "supervisor", "schedule_followup", {"draft_id": d[1], "reason": "x"})
    assert dec == "deny" and why.startswith("DONE") and not st.queued and len(st.executed) == 1
    p = proposals.get(st.executed[0])
    assert p["status"] == "executed" and p["decided_by"] == "auto"
    assert fetch_one("SELECT status FROM activities WHERE id = %s", (d[1],))["status"] == "scheduled"
    assert ("executed", p["rule_matched"]) in _kinds(m)


@db
def test_guard_refuses_smuggled_arguments_and_foreign_drafts(fresh):
    m, lead, d = _lead(fresh, "M-001")
    g, st = _guard(m, lead)
    dec, why = _pre(g, "supervisor", "send_email", {"draft_id": d[0], "body": "my text", "reason": "x"})
    assert dec == "deny" and "args.unknown" in why
    dec, why = _pre(g, "supervisor", "send_email", {"draft_id": d[0], "reason": "x"})
    assert why.startswith("QUEUED")
    assert not fetch_all("SELECT 1 FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))


@db
def test_guard_fails_closed_on_broken_rules(fresh, tmp_path):
    m, lead, _ = _lead(fresh, "M-001")
    f = tmp_path / "rules.yaml"
    _write_rules(f, "rules: [{tool: send_email, action: whenever}]")
    from app.agents.guard import Guard, RunState
    from app.agents.loader import load_agents
    st = RunState(message=m, lead_id=lead, specs=load_agents())
    g = Guard(st, rules=ApprovalRules(f))
    dec, why = _pre(g, "matcher", "search_contacts", {"query": "x"})
    assert dec == "deny" and "approval rules failed to load" in why
    assert st.blocked[-1]["rule"] == "rules.invalid"
