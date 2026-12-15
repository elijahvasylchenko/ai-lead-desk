"""Proposals: the queue of actions that need a human, and the only path that executes them.

- `approve()` refuses while the kill switch is on, re-checks the hard CRM rules against the
  *current* database (the deal may have moved since the agent proposed it), applies the human's
  edits (email subject/body, deal title/value) and calls `crm.execute_action()`.
- `reject()` stores the reason.
- `auto_execute()` is the same path for actions approval_rules.yaml marks `auto`: the proposal row
  is written and executed at once with decided_by='auto', so the metrics and the decision log
  treat both paths alike.
Used by the guard, the CLI and (from M3) the dashboard.
"""

from __future__ import annotations

from typing import Any

from app.db import Jsonb, conn, fetch_all, fetch_one
from app.tools import crm, policy


class ProposalError(ValueError):
    """The request cannot be carried out; the message is safe to show to a person."""


def list_pending() -> list[dict[str, Any]]:
    return fetch_all("""SELECT p.*, m.external_id, m.subject AS message_subject FROM proposals p
                        JOIN inbound_messages m ON m.id = p.message_id
                        WHERE p.status = 'pending' ORDER BY p.created_at, p.id""")


def get(proposal_id: int) -> dict[str, Any]:
    p = fetch_one("SELECT * FROM proposals WHERE id = %s", (proposal_id,))
    if not p:
        raise ProposalError(f"proposal #{proposal_id} not found")
    return p


def _claim(proposal_id: int) -> dict[str, Any]:
    """Move pending -> approved atomically, so two approvers cannot execute the same proposal twice."""
    with conn() as c:
        p = c.execute("UPDATE proposals SET status = 'approved' WHERE id = %s AND status = 'pending' RETURNING *",
                      (proposal_id,)).fetchone()
    if not p:
        cur = get(proposal_id)
        raise ProposalError(f"proposal #{proposal_id} is already {cur['status']}")
    return p


def _finish(proposal_id: int, status: str, actor: str, edited: bool, final_args: dict[str, Any],
            result: dict[str, Any]) -> None:
    with conn() as c:
        c.execute("""UPDATE proposals SET status = %s, edited = %s, final_args = %s, result = %s,
                         decided_by = %s, decided_at = now() WHERE id = %s""",
                  (status, edited, Jsonb(final_args), Jsonb(result), actor, proposal_id))


def _clean_edits(tool: str, edits: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """Keep only edits that change something; refuse fields that are not editable for this tool."""
    edits = {k: v for k, v in (edits or {}).items() if v is not None}
    bad = set(edits) - policy.EDITABLE.get(tool, set())
    if bad:
        raise ProposalError(f"{tool}: only {sorted(policy.EDITABLE.get(tool, set())) or 'nothing'} can be edited, "
                            f"not {sorted(bad)}")
    return {k: v for k, v in edits.items() if current.get(k) != v}


def _current_values(p: dict[str, Any]) -> dict[str, Any]:
    if p["tool"] in ("send_email", "schedule_followup"):
        d = fetch_one("SELECT subject, body FROM activities WHERE id = %s", (p["args"].get("draft_id"),))
        return dict(d) if d else {}
    return dict(p["args"])


def _execute(p: dict[str, Any], actor: str, edits: dict[str, Any], decided_kind: str) -> dict[str, Any]:
    pid, tool, args = p["id"], p["tool"], p["args"]
    try:
        policy.check(tool, args, p["message_id"], p["lead_id"], edits)
        result = crm.execute_action(tool, args, p["message_id"], p["lead_id"], pid, edits)
        status = "executed"
    except policy.PolicyViolation as v:
        result, status = {"error": str(v), "rule": v.rule}, "failed"
        crm.log_decision(p["message_id"], "guard", "blocked",
                         {"tool": tool, "args": args, "rule": v.rule, "reason": v.message, "proposal_id": pid,
                          "at": "execution"}, p["lead_id"])
    except crm.CrmError as exc:
        result, status = {"error": str(exc)}, "failed"
    except Exception as exc:  # noqa: BLE001 - e.g. the one-open-deal unique index; record it, never lose it
        result, status = {"error": f"{type(exc).__name__}: {exc}"[:500]}, "failed"
    final = {**args, **edits}
    _finish(pid, status, actor, bool(edits), final, result)
    crm.log_decision(p["message_id"], actor, decided_kind,
                     {"proposal_id": pid, "tool": tool, "decision": "approved" if actor != "auto" else "auto",
                      "edited": bool(edits), "edits": sorted(edits), "outcome": status, "result": result,
                      "rule": p["rule_matched"]}, p["lead_id"])
    return {"proposal_id": pid, "tool": tool, "status": status, "result": result, "edited": bool(edits)}


def approve(proposal_id: int, actor: str = "admin", edits: dict[str, Any] | None = None) -> dict[str, Any]:
    """Approve (optionally with edits) and execute. Hard rules are re-checked now, against the live DB."""
    if crm.kill_switch_on():
        raise ProposalError("kill switch is ON: approved actions cannot execute until it is turned off")
    p = get(proposal_id)
    if p["status"] != "pending":
        raise ProposalError(f"proposal #{proposal_id} is already {p['status']}")
    clean = _clean_edits(p["tool"], edits, _current_values(p))
    p = _claim(proposal_id)
    return _execute(p, f"human:{actor}", clean, "approval")


def reject(proposal_id: int, actor: str = "admin", reason: str | None = None) -> dict[str, Any]:
    with conn() as c:
        p = c.execute("""UPDATE proposals SET status = 'rejected', reject_reason = %s, decided_by = %s,
                             decided_at = now() WHERE id = %s AND status = 'pending' RETURNING *""",
                      (reason, f"human:{actor}", proposal_id)).fetchone()
    if not p:
        raise ProposalError(f"proposal #{proposal_id} is {get(proposal_id)['status']}, not pending")
    crm.log_decision(p["message_id"], f"human:{actor}", "approval",
                     {"proposal_id": proposal_id, "tool": p["tool"], "decision": "rejected", "reason": reason},
                     p["lead_id"])
    return {"proposal_id": proposal_id, "status": "rejected"}


def auto_execute(message_id: int, lead_id: int | None, tool: str, args: dict[str, Any], rule: str,
                 rationale: str | None) -> dict[str, Any]:
    """An `auto` action: recorded as a proposal and executed at once (hard rules re-checked inside)."""
    pid, created = crm.queue_proposal(message_id, lead_id, tool, args, rule, rationale)
    p = _claim(pid)  # raises if a concurrent call already took it
    return _execute(p, "auto", {}, "executed")
