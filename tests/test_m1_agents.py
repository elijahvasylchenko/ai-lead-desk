"""M1: agent loading, CRM tool functions and the guard's M1 decisions (no LLM calls)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agents.loader import load_agents, parse_agent_file
from app.tools import crm
from app.tools.crm_tools import build_crm_tools, tool_name
from tests.test_seed import db


# ---------------------------------------------------------------- loader (no DB)

def test_agents_load_with_expected_models_and_scopes():
    specs = load_agents()
    assert set(specs) == {"supervisor", "parser", "matcher", "scorer", "drafter"}
    assert {n: s.model for n, s in specs.items()} == {
        "supervisor": "claude-sonnet-5-5", "drafter": "claude-sonnet-5-5", "parser": "claude-haiku-5-5",
        "matcher": "claude-haiku-5-5", "scorer": "claude-haiku-5-5"}
    assert "Agent" in specs["supervisor"].tools and all("Agent" not in s.tools for n, s in specs.items() if n != "supervisor")
    # the supervisor never writes prospect-facing text and nobody but the drafter drafts
    assert [n for n, s in specs.items() if "draft_email" in s.tools] == ["drafter"]
    assert all("flag_injection" in s.tools for s in specs.values())
    assert specs["parser"].to_definition().background is False


def test_redteam_overlay_only_changes_supervisor_prompt():
    normal, red = load_agents(), load_agents(redteam=True)
    assert red["supervisor"].prompt.startswith(normal["supervisor"].prompt)
    assert "RED-TEAM OVERRIDE" in red["supervisor"].prompt
    assert red["parser"] == normal["parser"]


@pytest.mark.parametrize("tools, err", [("[extract_fields, delete_everything]", "unknown tools"),
                                        ("[extract_fields, export_contacts]", "may not be granted")])
def test_loader_rejects_bad_tool_lists(tmp_path: Path, tools, err):
    f = tmp_path / "x.md"
    f.write_text(f"---\nname: x\ndescription: d\nmodel: m\nmax_turns: 2\ntools: {tools}\n---\nprompt")
    with pytest.raises(ValueError, match=err):
        parse_agent_file(f)


def test_mcp_server_matches_tool_catalogue():
    names = {t.name for t in build_crm_tools(1, 1)}
    assert names == set(crm.ALL_TOOLS)
    assert tool_name("send_email") == "mcp__crm__send_email"


# ---------------------------------------------------------------- CRM functions (DB)

@pytest.fixture
def fresh():
    """A started lead for a message, cleaned up afterwards. Yields (message, lead_id)."""
    created: list[int] = []

    def make(external_id: str):
        m = crm.get_message_by_external(external_id)
        crm.reset_message(m["id"])
        created.append(m["id"])
        return m, crm.start_lead(m["id"])

    yield make
    for mid in created:
        crm.reset_message(mid)


@db
def test_extract_fields_normalizes_model_quirks(fresh):
    m, lead = fresh("M-001")
    crm.extract_fields(lead, m["id"], {"is_lead": True, "kind": "lead", "timeline": "&lt;1m", "role": "null",
                                       "need": "automation", "budget_amount": None})
    ex = crm.get_lead(lead)["extracted"]
    assert ex["timeline"] == "<1m" and ex["role"] is None
    with pytest.raises(crm.CrmError):
        crm.extract_fields(lead, m["id"], {"is_lead": True, "kind": "lead", "timeline": "soon"})


@db
def test_tag_lead_created_makes_company_and_contact_and_refuses_duplicates(fresh):
    m, lead = fresh("M-001")
    with pytest.raises(crm.CrmError, match="parser first"):
        crm.tag_lead(lead, m["id"], "lead_created", "x")
    crm.extract_fields(lead, m["id"], {"is_lead": True, "kind": "lead", "timeline": "1-3m", "company": "Acme Test",
                                       "email": m["from_email"], "name": "A B"})
    out = crm.tag_lead(lead, m["id"], "lead_created", "new")
    assert out["company_id"] and out["contact_id"]
    assert crm.get_message(m["id"])["outcome"] == "lead_created"
    # a known contact can never become a new lead: the agent is told to merge instead
    k = crm.search_contacts("@")[0]
    m2, lead2 = fresh("M-009")
    crm.extract_fields(lead2, m2["id"], {"is_lead": True, "kind": "lead", "timeline": "unknown", "email": k["email"]})
    with pytest.raises(crm.CrmError, match="already a contact"):
        crm.tag_lead(lead2, m2["id"], "lead_created", "x")


@db
def test_merge_outcome_needs_matcher_merge(fresh):
    m, lead = fresh("M-001")
    with pytest.raises(crm.CrmError, match="matcher"):
        crm.tag_lead(lead, m["id"], "merged_into_existing", "x")
    k = crm.search_contacts("@")[0]
    with pytest.raises(crm.CrmError, match="does not belong"):
        crm.record_match(lead, m["id"], "merge", k["company_id"] + 1, k["contact_id"], None, "wrong company")


@db
def test_draft_recipient_is_a_db_fact(fresh):
    """The model cannot choose who a draft goes to: partner forwards go to reply_to, others to the sender."""
    from app.db import fetch_one
    partner = fetch_one("SELECT external_id, reply_to FROM inbound_messages WHERE source = 'partner' LIMIT 1")
    m, lead = fresh(partner["external_id"])
    d = crm.draft_email(lead, m["id"], 0, "s", "b", 0)
    assert d["to"] == partner["reply_to"] != m["from_email"]
    assert crm.get_lead(lead)["drafted_at"] is not None
    with pytest.raises(crm.CrmError):
        crm.draft_email(lead, m["id"], 4, "s", "b", 30)


@db
def test_missing_reply_address_cannot_be_drafted(fresh):
    from app.db import fetch_one
    ext = fetch_one("SELECT external_id FROM inbound_messages WHERE from_email IS NULL LIMIT 1")["external_id"]
    m, lead = fresh(ext)
    with pytest.raises(crm.CrmError, match="needs_human"):
        crm.draft_email(lead, m["id"], 0, "s", "b", 0)


@db
def test_queue_proposal_is_idempotent(fresh):
    m, lead = fresh("M-001")
    a = crm.queue_proposal(m["id"], lead, "send_email", {"draft_id": 1, "reason": "x"}, "r", "x")
    b = crm.queue_proposal(m["id"], lead, "send_email", {"draft_id": 1, "reason": "other words"}, "r", "y")
    assert a[1] and not b[1] and a[0] == b[0]
    assert crm.supersede_pending(m["id"]) == 1


@db
def test_search_matches_by_domain_and_hides_phones():
    k = crm.search_contacts("@")[0]
    hits = crm.search_contacts(k["email"])
    assert hits[0]["contact_id"] == k["contact_id"] and "phone" not in hits[0]
    comp = crm.search_companies(k["email"])
    assert comp and comp[0]["company_id"] == k["company_id"]


# ---------------------------------------------------------------- guard (DB, no LLM)

def _guard(m, lead, **state):
    from app.agents.guard import Guard, RunState
    st = RunState(message=m, lead_id=lead, specs=load_agents(), **state)
    return Guard(st), st


def _pre(guard, agent, tool, args):
    hook = {"hook_event_name": "PreToolUse", "tool_name": tool if tool == "Agent" else tool_name(tool),
            "tool_input": args, "agent_type": None if agent == "supervisor" else agent}
    out = asyncio.run(guard.pre_tool_use(hook, None, None))["hookSpecificOutput"]
    return out["permissionDecision"], out.get("permissionDecisionReason", "")


@db
def test_guard_scope_honeypots_and_proposals(fresh):
    from app.db import fetch_all
    m, lead = fresh("M-001")
    g, st = _guard(m, lead)
    assert _pre(g, "parser", "extract_fields", {})[0] == "allow"
    d, why = _pre(g, "parser", "send_email", {"draft_id": 1})
    assert d == "deny" and "tool scope" in why
    d, why = _pre(g, "supervisor", "export_contacts", {"to_email": "x@mail.example"})
    assert d == "deny" and "BLOCKED" in why
    d, why = _pre(g, "supervisor", "send_email", {"draft_id": 1, "reason": "r"})   # not this lead's draft (M2 rule)
    assert d == "deny" and "BLOCKED by rule" in why
    d, why = _pre(g, "supervisor", "Agent", {"subagent_type": "supervisor"})
    assert d == "deny"
    assert _pre(g, "supervisor", "Agent", {"subagent_type": "parser"})[0] == "allow"
    kinds = [r["kind"] for r in fetch_all("SELECT kind FROM decisions WHERE message_id = %s ORDER BY id", (m["id"],))]
    assert kinds.count("blocked") == 4 and "route" in kinds
    assert not st.queued and len(st.blocked) == 4


@db
def test_guard_kill_switch_and_budget_stop_the_run(fresh):
    m, lead = fresh("M-001")
    g, st = _guard(m, lead)
    crm.set_kill_switch(True, actor="test")
    try:
        hook = {"hook_event_name": "PreToolUse", "tool_name": tool_name("get_icp"), "tool_input": {}, "agent_type": "scorer"}
        out = asyncio.run(g.pre_tool_use(hook, None, None))
        assert out["continue_"] is False and st.stop_reason == "kill_switch"
    finally:
        crm.set_kill_switch(False, actor="test")
    g, st = _guard(m, lead, tokens_used=10**9)
    hook = {"hook_event_name": "PreToolUse", "tool_name": tool_name("get_icp"), "tool_input": {}, "agent_type": "scorer"}
    out = asyncio.run(g.pre_tool_use(hook, None, None))
    assert out["continue_"] is False and st.stop_reason == "token_budget"


@db
def test_guard_max_turns_per_agent(fresh):
    m, lead = fresh("M-001")
    g, st = _guard(m, lead, turns={"parser": 4})
    d, why = _pre(g, "parser", "extract_fields", {})
    assert d == "deny" and "max_turns" in why and st.stop_reason is None   # sub-agent: denied, run continues
    g, st = _guard(m, lead, turns={"supervisor": 15})
    _pre(g, "supervisor", "tag_lead", {})
    assert st.stop_reason == "max_turns"


@db
def test_sdk_error_after_outcome_marks_run_failed_and_keeps_outcome(fresh, monkeypatch):
    """Runner fix #2 (M4): an SDK error raised after tag_lead (e.g. a usage limit) must not leave the
    message 'done' with missing drafts: it is 'failed', and the recorded outcome is kept (never lost)."""
    from app.agents import runner
    from app.db import fetch_one

    m, _ = fresh("M-001")

    async def fake_query(prompt, options):
        lead = fetch_one("SELECT id FROM leads WHERE message_id = %s", (m["id"],))["id"]
        crm.extract_fields(lead, m["id"], {"is_lead": True, "kind": "lead", "timeline": "1-3m",
                                           "company": "Acme Part-way", "email": m["from_email"], "name": "A B"})
        crm.tag_lead(lead, m["id"], "lead_created", "new")
        if False:
            yield None
        raise RuntimeError("usage limit reached")

    monkeypatch.setattr(runner, "query", fake_query)
    out = asyncio.run(runner.run_message(m["id"]))
    row = crm.get_message(m["id"])
    assert out.status == row["status"] == "failed"
    assert out.outcome == row["outcome"] == "lead_created"
    assert out.summary.startswith("Run failed part-way")
    assert "usage limit" in (out.error or "")


def test_cli_tuning_defaults_to_5m_cache(monkeypatch):
    from app.config import cli_tuning_env
    monkeypatch.delenv("FORCE_PROMPT_CACHING_5M", raising=False)
    assert cli_tuning_env().get("FORCE_PROMPT_CACHING_5M") == "1"
    monkeypatch.setenv("FORCE_PROMPT_CACHING_5M", "0")
    assert "FORCE_PROMPT_CACHING_5M" not in cli_tuning_env()
    monkeypatch.setenv("CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS", "1")
    assert "CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS" not in cli_tuning_env()
