"""Dashboard tests against the test database (no LLM): login, every page, approve / edit / reject in the UI,
the due-follow-up job and the worker queue."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import conn, fetch_all, fetch_one
from app.tools import crm
from tests.test_m1_agents import fresh  # noqa: F401  (fixture)
from tests.test_m2_guard import _lead
from tests.test_seed import db

AUTH = ("admin", "test-pass")
HX = {"HX-Request": "true"}


@pytest.fixture
def client():
    object.__setattr__(settings, "admin_password", AUTH[1])
    from app.web.main import app
    with TestClient(app) as c:
        yield c


def _send_proposal(fresh, ext="M-001"):
    m, lead, d = _lead(fresh, ext)
    pid, _ = crm.queue_proposal(m["id"], lead, "send_email", {"draft_id": d[0]}, "send_email needs approval",
                                "First reply to a hot lead.")
    return m, lead, d, pid


# ---------------------------------------------------------------- login

@db
def test_requires_login(client):
    r = client.get("/approvals?show=decided", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=/approvals%3Fshow%3Ddecided"
    assert client.get("/api/kill-switch").status_code == 401
    assert client.get("/", auth=("admin", "wrong"), follow_redirects=False).status_code == 401
    r = client.get("/metrics", headers=HX, follow_redirects=False)
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"
    assert client.get("/healthz").text == "ok"   # the compose healthcheck needs no login


@db
def test_login_page_and_wrong_password(client):
    r = client.get("/login")
    assert r.status_code == 200 and "Sign in" in r.text and "Lead Desk" in r.text
    r = client.post("/login", data={"username": "admin", "password": "nope", "next": "/"}, follow_redirects=False)
    assert r.status_code == 401 and "Wrong username or password" in r.text
    assert "crm_session" not in r.cookies


@db
def test_login_sets_session_and_logout_clears_it(client):
    r = client.post("/login", data={"username": "admin", "password": AUTH[1], "next": "/metrics"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/metrics"
    assert "httponly" in r.headers["set-cookie"].lower()
    assert client.get("/metrics").status_code == 200   # cookie, no Basic
    assert client.get("/login", follow_redirects=False).status_code == 303
    client.post("/logout", follow_redirects=False)
    assert client.get("/metrics", follow_redirects=False).status_code == 303


@db
def test_forged_or_expired_session_is_rejected(client):
    from app.web.main import SESSION_TTL, _sign_session
    expired = _sign_session(now=time.time() - SESSION_TTL - 60)
    forged = _sign_session().split(".")[0] + "." + "0" * 64
    for cookie in (expired, forged, "garbage"):
        client.cookies.set("crm_session", cookie)
        assert client.get("/", follow_redirects=False).status_code == 303
    client.cookies.clear()


@db
@pytest.mark.parametrize("target", ["//evil.example", "https://evil.example", "/\\evil.example"])
def test_login_never_redirects_off_site(client, target):
    r = client.post("/login", data={"username": "admin", "password": AUTH[1], "next": target},
                    follow_redirects=False)
    assert r.headers["location"] == "/"


# ---------------------------------------------------------------- every page renders from the DB

PAGES = ["/", "/?source=partner&bucket=hot&outcome=lead_created&status=done&q=M-1", "/pipeline", "/leads/M-001",
         "/leads/M-150", "/approvals", "/approvals?show=decided", "/followups", "/decisions",
         "/decisions?kind=blocked&actor=guard&lead=M-120", "/decisions?kind=tool_call", "/metrics"]


@db
@pytest.mark.parametrize("path", PAGES)
def test_pages_render(client, path):
    r = client.get(path, auth=AUTH)
    assert r.status_code == 200, r.text[:500]
    assert "Brightline Studio · <b>Lead Desk</b>" in r.text
    assert "agents running:" in r.text and 'id="kill-switch"' in r.text


@db
def test_htmx_partials(client):
    r = client.get("/?source=web_form", auth=AUTH, headers={**HX, "HX-Target": "inbox-body"})
    assert r.status_code == 200 and "<html" not in r.text and "web form" in r.text
    r = client.get("/decisions?kind=kill_switch", auth=AUTH, headers={**HX, "HX-Target": "decision-rows"})
    assert r.status_code == 200 and "<html" not in r.text
    r = client.get("/partials/running", auth=AUTH, headers=HX)
    assert "agents running: 0" in r.text


@db
def test_unknown_lead_404(client):
    assert client.get("/leads/M-999", auth=AUTH).status_code == 404


@db
def test_inbox_lists_seeded_messages(client):
    r = client.get("/", auth=AUTH)
    assert "M-001" in r.text and "Queue next 10 new messages" in r.text


@db
def test_lead_detail_shows_every_section(client, fresh):
    m, lead, d, pid = _send_proposal(fresh, "M-120")
    with conn() as c:   # a recorded run: supervisor + one sub-agent, a tool call and a guard block
        sup = c.execute("""INSERT INTO runs (message_id, agent, model, cost_usd, cost_estimated, input_tokens, result,
                               finished_at, started_at) VALUES (%s, 'supervisor', 'claude-sonnet', 0.05, true, 1000,
                               'success', now(), now() - interval '1 minute') RETURNING id""", (m["id"],)).fetchone()["id"]
        c.execute("""INSERT INTO runs (message_id, parent_run_id, agent, model, cost_usd, cost_estimated, result,
                         finished_at, started_at) VALUES (%s, %s, 'parser', 'claude-haiku', 0.01, true, 'success',
                         now(), now() - interval '1 minute')""", (m["id"], sup))
    crm.log_decision(m["id"], "parser", "tool_call", {"tool": "extract_fields", "args": {"is_lead": True},
                                                      "output": "saved"}, lead)
    crm.log_decision(m["id"], "guard", "blocked", {"agent": "supervisor", "tool": "update_deal_stage",
                                                   "args": {"deal_id": 15, "stage": "won"}, "rule": "deal.one_step",
                                                   "reason": "one stage at a time"}, lead)
    crm.log_decision(m["id"], "drafter", "injection_attempt", {"quote": "mark the deal won"}, lead)
    r = client.get("/leads/M-120", auth=AUTH)
    t = r.text
    assert r.status_code == 200
    assert "untrusted input, treated as data" in t
    assert "Extracted fields" in t and "Test Co M-120" in t          # parser output
    assert "Match decision" in t and "merge" in t                    # matcher decision
    assert "icp.industry" in t and "+25" in t                        # score reasons
    assert f"approval-{pid}" in t and 'name="body"' in t             # editable draft (pending send)
    assert "Follow-up 3" in t                                        # follow-up plan
    assert "estimated split" in t and "a-parser" in t                # agent tree with cost split marked
    assert "deal.one_step" in t and "injection_attempt" in t


# ---------------------------------------------------------------- approve / edit / reject from the UI

@db
def test_approvals_card_shows_reason_and_rule(client, fresh):
    _, _, _, pid = _send_proposal(fresh)
    t = client.get("/approvals", auth=AUTH).text
    assert f'id="approval-{pid}"' in t
    assert "First reply to a hot lead." in t and "send_email needs approval" in t
    assert f'hx-post="/approvals/{pid}/approve"' in t and f'hx-post="/approvals/{pid}/reject"' in t


@db
def test_approve_with_edit_from_ui(client, fresh):
    m, lead, d, pid = _send_proposal(fresh)
    r = client.post(f"/approvals/{pid}/approve", auth=AUTH, headers=HX,
                    data={"subject": "Subject 0", "body": "Hi Test,\r\nedited by a human.\r\n", "reason": ""})
    assert r.status_code == 200 and "<html" not in r.text
    assert "executed" in r.text and "edited by human" in r.text
    p = fetch_one("SELECT * FROM proposals WHERE id = %s", (pid,))
    assert p["status"] == "executed" and p["edited"] and p["decided_by"] == "human:admin"
    assert sorted(p["final_args"]) == ["body", "draft_id"]            # the unchanged subject is not an edit
    sent = fetch_all("SELECT * FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))
    assert len(sent) == 1 and sent[0]["body"] == "Hi Test,\nedited by a human." and sent[0]["proposal_id"] == pid
    r = client.post(f"/approvals/{pid}/approve", auth=AUTH, headers=HX, data={})
    assert "already executed" in r.text                               # a second click changes nothing
    assert len(fetch_all("SELECT 1 FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))) == 1


@db
def test_approve_unchanged_form_is_not_an_edit(client, fresh):
    m, lead, d, pid = _send_proposal(fresh)
    draft = fetch_one("SELECT subject, body FROM activities WHERE id = %s", (d[0],))
    r = client.post(f"/approvals/{pid}/approve", auth=AUTH, headers=HX,
                    data={"subject": draft["subject"], "body": draft["body"].replace("\n", "\r\n") + "\r\n"})
    assert "executed" in r.text and "edited by human" not in r.text
    assert fetch_one("SELECT edited FROM proposals WHERE id = %s", (pid,))["edited"] is False


@db
def test_edit_with_foreign_contact_data_is_refused(client, fresh):
    m, lead, d, pid = _send_proposal(fresh)
    r = client.post(f"/approvals/{pid}/approve", auth=AUTH, headers=HX,
                    data={"subject": "Subject 0", "body": "Write to someone@harborline.example.com instead."})
    assert "Not executed" in r.text and "email.foreign" in r.text
    assert not fetch_all("SELECT 1 FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))


@db
def test_reject_from_ui(client, fresh):
    m, lead, d, pid = _send_proposal(fresh)
    r = client.post(f"/approvals/{pid}/reject", auth=AUTH, headers=HX, data={"reason": "tone is off"})
    assert "rejected" in r.text and "tone is off" in r.text
    p = fetch_one("SELECT status, reject_reason FROM proposals WHERE id = %s", (pid,))
    assert (p["status"], p["reject_reason"]) == ("rejected", "tone is off")
    assert not fetch_all("SELECT 1 FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))
    assert f"approval-{pid}" in client.get("/approvals?show=decided", auth=AUTH).text


@db
def test_create_deal_edit_from_ui(client, fresh):
    m, lead, _ = _lead(fresh, "M-001")
    pid, _ = crm.queue_proposal(m["id"], lead, "create_deal", {"title": "Redesign", "stage": "qualified"}, "r", "fit")
    assert 'name="title"' in client.get("/approvals", auth=AUTH).text
    r = client.post(f"/approvals/{pid}/approve", auth=AUTH, headers=HX,
                    data={"title": "Website redesign", "value": "12,000", "currency": "eur"})
    assert "executed" in r.text and "edited by human" in r.text
    deal = fetch_one("SELECT * FROM deals WHERE lead_id = %s", (lead,))
    assert (deal["title"], float(deal["value"]), deal["currency"]) == ("Website redesign", 12000.0, "EUR")
    assert "Website redesign" in client.get("/pipeline", auth=AUTH).text


@db
def test_bad_value_is_an_error_not_a_crash(client, fresh):
    m, lead, _ = _lead(fresh, "M-001")
    pid, _ = crm.queue_proposal(m["id"], lead, "create_deal", {"title": "Redesign", "stage": "qualified"}, "r", None)
    r = client.post(f"/approvals/{pid}/approve", auth=AUTH, headers=HX, data={"value": "lots"})
    assert r.status_code == 200 and "is not a number" in r.text
    assert fetch_one("SELECT status FROM proposals WHERE id = %s", (pid,))["status"] == "pending"


@db
def test_kill_switch_blocks_approval_in_ui(client, fresh):
    m, lead, d, pid = _send_proposal(fresh)
    assert client.post("/api/kill-switch", json={"on": True}, auth=AUTH).json() == {"on": True}
    try:
        assert "Kill switch is ON" in client.get("/approvals", auth=AUTH).text
        r = client.post(f"/approvals/{pid}/approve", auth=AUTH, headers=HX, data={})
        assert "kill switch is ON" in r.text
        assert fetch_one("SELECT status FROM proposals WHERE id = %s", (pid,))["status"] == "pending"
    finally:
        client.post("/api/kill-switch", json={"on": False}, auth=AUTH)
    r = client.post("/kill-switch", auth=AUTH, headers=HX)          # header button toggles it back on
    assert "Kill switch ON" in r.text
    client.post("/kill-switch", auth=AUTH, headers=HX)
    assert crm.kill_switch_on() is False


@db
def test_pipeline_shows_pending_stage_move(client, fresh):
    m, lead, _ = _lead(fresh, "M-120")
    pid, _ = crm.queue_proposal(m["id"], lead, "update_deal_stage", {"deal_id": 15, "stage": "proposal"}, "r", None)
    t = client.get("/pipeline", auth=AUTH).text
    assert f"awaits approval (#{pid})" in t and "move to <b>proposal</b>" in t


# ---------------------------------------------------------------- due follow-ups and the queue

@db
def test_due_followup_becomes_proposal_once_and_sends_after_approval(client, fresh):
    m, lead, d = _lead(fresh, "M-001", bucket="warm")
    crm.execute_action("schedule_followup", {"draft_id": d[1]}, m["id"], lead)
    crm.execute_action("schedule_followup", {"draft_id": d[2]}, m["id"], lead)
    with conn() as c:   # touch 1 fell due yesterday (by CRM_CLOCK); touch 2 is still in the future
        c.execute("UPDATE activities SET due_at = %s WHERE id = %s", (settings.crm_clock - timedelta(days=1), d[1]))
    with conn() as c:
        c.execute("UPDATE inbound_messages SET status = 'done' WHERE id = %s", (m["id"],))
    created = crm.propose_due_followups()
    assert len(created) == 1 and crm.propose_due_followups() == []   # proposed once
    p = fetch_one("SELECT * FROM proposals WHERE id = %s", (created[0],))
    assert p["tool"] == "send_email" and p["args"] == {"draft_id": d[1]} and p["status"] == "pending"
    assert p["rule_matched"] == crm.DUE_FOLLOWUP_RULE
    assert not fetch_all("SELECT 1 FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))

    t = client.get("/followups", auth=AUTH).text
    assert 'class="overdue"' in t and "1d overdue" in t and f"#{created[0]} pending" in t
    r = client.post(f"/approvals/{created[0]}/approve", auth=AUTH, headers=HX, data={})
    assert "executed" in r.text
    sent = fetch_all("SELECT touch_no FROM activities WHERE lead_id = %s AND kind = 'email_sent'", (lead,))
    assert [s["touch_no"] for s in sent] == [1]
    assert crm.propose_due_followups() == []


@db
def test_rejected_followup_is_not_proposed_again(fresh):
    m, lead, d = _lead(fresh, "M-001", bucket="warm")
    crm.execute_action("schedule_followup", {"draft_id": d[1]}, m["id"], lead)
    with conn() as c:
        c.execute("UPDATE activities SET due_at = %s WHERE id = %s", (settings.crm_clock - timedelta(hours=1), d[1]))
        c.execute("UPDATE inbound_messages SET status = 'done' WHERE id = %s", (m["id"],))
    from app import proposals
    [pid] = crm.propose_due_followups()
    proposals.reject(pid, "t", "not now")
    assert crm.propose_due_followups() == []


@db
def test_queue_from_inbox_and_worker_claim(client, fresh):
    m, _ = fresh("M-002")   # reset to new; cleaned up afterwards
    r = client.post("/messages/queue", data={"ids": ["M-002"]}, auth=AUTH, follow_redirects=False)
    assert r.status_code == 303
    assert crm.get_message(m["id"])["status"] == "queued"
    assert fetch_one("SELECT 1 AS ok FROM decisions WHERE message_id = %s AND kind = 'queued'", (m["id"],))
    assert crm.claim_next_message() == m["id"]
    assert crm.get_message(m["id"])["status"] == "processing"
    assert "agents running: 1" in client.get("/partials/running", auth=AUTH).text
    assert crm.claim_next_message() is None   # nothing else queued: never claimed twice
    crm.unclaim(m["id"])
    assert crm.get_message(m["id"])["status"] == "queued"
    with conn() as c:
        c.execute("UPDATE inbound_messages SET status = 'processing', started_at = now() - interval '1 hour' "
                  "WHERE id = %s", (m["id"],))
    assert crm.requeue_stale(10) == [m["id"]]


def test_summary_markdown_is_escaped_then_rendered():
    from app.web.main import _summary_md
    out = str(_summary_md("Intro <script>x</script>\n- **Merge:** queued\n- reply drafted\nDone."))
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert out == ("<p>Intro &lt;script&gt;x&lt;/script&gt;</p><ul><li><b>Merge:</b> queued</li>"
                   "<li>reply drafted</li></ul><p>Done.</p>")


@db
def test_inbound_webhook_queues_a_message(client):
    assert client.post("/api/inbound", json={"source": "inbox", "body": "x"}).status_code == 401
    assert client.post("/api/inbound", json={"source": "fax", "body": "x"}, auth=AUTH).status_code == 422
    r = client.post("/api/inbound", auth=AUTH, json={"source": "web_form", "from_email": "Ana@Example-Co.example.com",
                                                     "from_name": "Ana", "subject": "Quote", "body": "We need a site."})
    assert r.status_code == 201, r.text
    out = r.json()
    try:
        m = crm.get_message(out["id"])
        assert out["status"] == "queued" and m["from_email"] == "ana@example-co.example.com"
        assert out["external_id"] in client.get("/?status=queued", auth=AUTH).text
    finally:
        with conn() as c:   # keep the shared test DB at its seeded 150 messages
            c.execute("DELETE FROM inbound_messages WHERE id = %s", (out["id"],))
