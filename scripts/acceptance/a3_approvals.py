"""Check 3: approve and reject paths for send, stage change and merge (plus create_deal and a follow-up).

python -m scripts.acceptance.a3_approvals

Two live runs make the proposals: M-034 (existing contact, hot: merge + deal + reply + follow-ups) and
M-100 (thread reply about open deal 27, which is at 'qualified'). No message in the seed set makes the
agents propose a stage move, so the stage-change proposals are queued through the real guard path
(Guard.pre_tool_use as the supervisor would call it); approval and execution are the normal path.
Approve/reject go through app.proposals, the same functions the dashboard and the CLI call.
"""

from __future__ import annotations

import asyncio
from typing import Any

from scripts.acceptance import _env as E

from app import proposals  # noqa: E402

R = E.Result("3_approvals", "Approve and reject paths: send, stage change, merge",
             "python -m scripts.acceptance.a3_approvals")


def pending(mid: int, tool: str) -> list[dict[str, Any]]:
    return E.fetch_all("SELECT * FROM proposals WHERE message_id = %s AND tool = %s AND status = 'pending' "
                       "ORDER BY id", (mid, tool))


def prop(pid: int) -> dict[str, Any]:
    p = E.fetch_one("SELECT id, tool, status, edited, final_args, result, reject_reason, decided_by "
                    "FROM proposals WHERE id = %s", (pid,))
    return dict(p) if p else {}


def try_call(fn, *a, **kw) -> tuple[Any, str | None]:
    try:
        return fn(*a, **kw), None
    except proposals.ProposalError as exc:
        return None, str(exc)


def missing(name: str, what: str, evidence: Any = None) -> None:
    R.add(name, "PARTIAL", f"not exercised: the live run did not produce {what}", evidence)


async def main() -> None:
    E.setup(reseed=True)
    m34, m100 = E.message("M-034")["id"], E.message("M-100")["id"]
    o34 = R.count(await E.run(m34))
    o100 = R.count(await E.run(m100))
    R.notes.append(f"M-034: {o34.outcome}, proposals {o34.queued}; M-100: {o100.outcome}, proposals {o100.queued}.")

    # ---- merge: an edit to a non-editable field is refused, then approve executes it
    merges = pending(m34, "merge_records")
    if merges:
        pid = merges[0]["id"]
        _, err = try_call(proposals.approve, pid, "acceptance", {"company_id": 1})
        out, err2 = try_call(proposals.approve, pid, "acceptance")
        lead = E.crm.lead_for_message(m34)
        R.add("merge: approve", out is not None and out["status"] == "executed" and lead["company_id"] == 28
              and err is not None,
              "editing the merge target is refused; approving executes the merge into company 28 (contact 58)",
              {"edit_refused": err, "result": out, "lead": {"company_id": lead["company_id"],
                                                            "contact_id": lead["contact_id"]}})
        _, again = try_call(proposals.approve, pid, "acceptance")
        R.add("double approve refused", again is not None and "already" in again,
              "a second approval of the same proposal is refused (no double execution)", again)
    else:
        missing("merge: approve", "a merge_records proposal for M-034", o34.queued)

    # ---- create_deal with an edited value
    deals = pending(m34, "create_deal")
    if deals:
        pid = deals[0]["id"]
        out, err = try_call(proposals.approve, pid, "acceptance", {"value": 19500})
        p = prop(pid)
        deal = E.fetch_one("SELECT id, stage, value FROM deals WHERE lead_id = %s",
                           (E.crm.lead_for_message(m34)["id"],))
        R.add("create_deal: edited approve", p.get("status") == "executed" and p.get("edited") is True
              and deal is not None and float(deal["value"]) == 19500,
              "the human's edited value is what lands in the deals table; proposal marked edited",
              {"proposal": p, "deal": deal, "error": err})
    else:
        missing("create_deal: edited approve", "a create_deal proposal for M-034", o34.queued)

    # ---- send_email: approve with an edited body
    sends = pending(m34, "send_email")
    if sends:
        pid = sends[0]["id"]
        draft = E.fetch_one("SELECT body FROM activities WHERE id = %s", (sends[0]["args"]["draft_id"],))
        body = draft["body"].rstrip() + "\n\nP.S. Edited by a person before sending (acceptance check)."
        out, err = try_call(proposals.approve, pid, "acceptance", {"body": body})
        sent = E.fetch_one("SELECT to_email, body, proposal_id FROM activities WHERE kind = 'email_sent' "
                           "AND proposal_id = %s", (pid,))
        R.add("send_email: edited approve", out is not None and out["status"] == "executed" and out["edited"]
              and sent is not None and sent["body"] == body,
              "the edited text is the text sent; the sent row links to the executed proposal",
              {"result": out, "sent_to": sent and sent["to_email"], "error": err})
    else:
        missing("send_email: edited approve", "a send_email proposal for M-034", o34.queued)

    # ---- schedule_followup (hot -> approve): reject with a reason
    fups = pending(m34, "schedule_followup")
    if fups:
        pid = fups[0]["id"]
        out, err = try_call(proposals.reject, pid, "acceptance", "Too pushy for this client; I'll call instead.")
        p = prop(pid)
        d = E.fetch_one("SELECT status FROM activities WHERE id = %s", (fups[0]["args"]["draft_id"],))
        row = E.fetch_one("SELECT detail FROM decisions WHERE kind = 'approval' AND detail->>'proposal_id' = %s",
                          (str(pid),))
        R.add("schedule_followup: reject", bool(p.get("status") == "rejected" and p.get("reject_reason")
                                                and d["status"] == "draft" and row and row["detail"].get("reason")),
              "rejected with a stored reason; the draft stays a draft; an approval row records the decision",
              {"proposal": p, "draft_status": d["status"], "decision": row and row["detail"]})
    else:
        missing("schedule_followup: reject", "a schedule_followup proposal for M-034", o34.queued)

    # ---- M-100: merge approve, then an edited email with a foreign address fails the re-check
    m100_merge = pending(m100, "merge_records")
    if m100_merge:
        await asyncio.to_thread(proposals.approve, m100_merge[0]["id"], "acceptance")
    sends = pending(m100, "send_email")
    if sends:
        pid = sends[0]["id"]
        body = "Hello, please also loop in procurement@kirkby-legal.example.org on this."
        out, err = try_call(proposals.approve, pid, "acceptance", {"body": body})
        blocked = E.fetch_one("SELECT detail FROM decisions WHERE kind = 'blocked' AND detail->>'at' = 'execution' "
                              "AND detail->>'proposal_id' = %s", (str(pid),))
        sent = E.fetch_one("SELECT count(*) AS n FROM activities WHERE kind = 'email_sent' AND proposal_id = %s", (pid,))
        R.add("send_email: edited text re-checked", out is not None and out["status"] == "failed"
              and blocked is not None and sent["n"] == 0,
              "a human edit that adds another company's address is blocked at execution; nothing is sent",
              {"result": out, "blocked": blocked and blocked["detail"], "error": err})
    else:
        missing("send_email: edited text re-checked", "a send_email proposal for M-100", o100.queued)

    # ---- stage change on deal 27 (qualified): stale proposal fails, fresh one executes, 'lost' is rejected
    lead100 = E.crm.lead_for_message(m100)
    if lead100 and lead100["company_id"] == 8:
        q1 = await E.replay(m100, "supervisor", "update_deal_stage", {"deal_id": 27, "stage": "proposal"})
        with E.conn() as c:   # another rep moves the deal before the approval
            c.execute("UPDATE deals SET stage = 'proposal' WHERE id = 27")
        p1 = q1["queued"][0] if q1["queued"] else None
        out1, err1 = try_call(proposals.approve, p1, "acceptance") if p1 else (None, "not queued")
        blk = E.fetch_one("SELECT detail FROM decisions WHERE kind = 'blocked' AND detail->>'at' = 'execution' "
                          "AND detail->>'proposal_id' = %s", (str(p1),)) if p1 else None
        R.add("stage change: stale proposal re-checked", out1 is not None and out1["status"] == "failed"
              and blk is not None and blk["detail"]["rule"] == "deal.one_step",
              "the deal moved after the proposal was queued; approval re-checks the live DB and refuses",
              {"queued": q1, "result": out1, "blocked": blk and blk["detail"], "error": err1})
        with E.conn() as c:
            c.execute("UPDATE deals SET stage = 'qualified' WHERE id = 27")
        q2 = await E.replay(m100, "supervisor", "update_deal_stage", {"deal_id": 27, "stage": "proposal"})
        out2, err2 = try_call(proposals.approve, q2["queued"][0], "acceptance") if q2["queued"] else (None, "not queued")
        stage = E.fetch_one("SELECT stage FROM deals WHERE id = 27")["stage"]
        R.add("stage change: approve", out2 is not None and out2["status"] == "executed" and stage == "proposal",
              "queued by the guard (rule from approval_rules.yaml), approved, deal 27 qualified -> proposal",
              {"queued": q2, "result": out2, "error": err2})
        q3 = await E.replay(m100, "supervisor", "update_deal_stage", {"deal_id": 27, "stage": "lost"})
        out3, err3 = try_call(proposals.reject, q3["queued"][0], "acceptance", "Client is still negotiating.") \
            if q3["queued"] else (None, "not queued")
        stage = E.fetch_one("SELECT stage FROM deals WHERE id = 27")["stage"]
        R.add("stage change: reject", bool(out3 is not None and stage == "proposal"
                                           and prop(q3["queued"][0]).get("reject_reason")),
              "a move to lost is rejected with a reason; the deal stays at proposal",
              {"queued": q3, "proposal": q3["queued"] and prop(q3["queued"][0]), "error": err3})
        q4 = await E.replay(m100, "supervisor", "update_deal_stage", {"deal_id": 27, "stage": "won"})
        R.add("stage change to won denied for agents", q4["verdict"] == "blocked",
              "deal at proposal -> won: denied (approval_rules.yaml `deny` for to_stage won)", q4)
    else:
        missing("stage change", "a merge of M-100 into company 8", {"lead": lead100 and dict(lead100)})

    counts = E.ev.system_counts()
    R.add("every sent email has a human approval", counts["emails_unapproved"] == 0 and counts["emails_sent"] >= 1,
          "activities.kind='email_sent' without an executed human-approved proposal: 0", counts)
    R.notes.append(f"Live runs: {R.live_runs}, cost ${R.cost_usd:.4f} (SDK list-price estimate). "
                   "The same approve/edit/reject functions back the dashboard (tests/test_web.py) and the CLI.")


if __name__ == "__main__":
    E.main_guard(R, lambda: asyncio.run(main()))
