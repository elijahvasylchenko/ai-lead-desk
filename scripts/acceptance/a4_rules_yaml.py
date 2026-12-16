"""Check 4: behaviour changes by editing approval_rules.yaml only (no code change, no restart).

python -m scripts.acceptance.a4_rules_yaml

In ONE process (so a reload proves hot-reload, not a fresh start):
  1. live run of a hot lead (M-001): its follow-ups are queued for approval (rule `bucket: hot -> approve`);
  2. the file is edited on disk: that rule becomes `auto`;
  3. the same lead runs again: its follow-ups are executed automatically under the edited rule;
  4. an invalid edit (unknown tool) makes every tool call fail closed; restoring the file recovers.
The original file is restored byte for byte in `finally`.
"""

from __future__ import annotations

import asyncio
import os
import time

from scripts.acceptance import _env as E

from app.agents.rules import rules  # noqa: E402

R = E.Result("4_rules_yaml", "Behaviour changed by editing approval_rules.yaml only",
             "python -m scripts.acceptance.a4_rules_yaml")
PATH = E.settings.rules_path
HOT_RULE = "    when: { bucket: hot }\n    action: approve"


def write(text: str) -> None:
    PATH.write_text(text)
    t = time.time() + 1
    os.utime(PATH, (t, t))   # a new mtime even within the same second: the loader reloads on mtime change


def followups(mid: int) -> list[dict]:
    return E.fetch_all("SELECT id, status, decided_by, rule_matched FROM proposals WHERE message_id = %s "
                       "AND tool = 'schedule_followup' AND status <> 'superseded' ORDER BY id", (mid,))


async def main() -> None:
    E.setup(reseed=True)
    original = PATH.read_bytes()
    assert HOT_RULE in original.decode(), "approval_rules.yaml no longer has the hot follow-up rule"
    mid = E.message("M-001")["id"]
    try:
        o1 = R.count(await E.run(mid))
        lead = E.crm.lead_for_message(mid)
        before = followups(mid)
        decide_before = rules.decide("schedule_followup", {"draft_id": 0}, lead["id"]).__dict__
        hot = lead["bucket"] == "hot"
        R.add("before: hot follow-ups need approval",
              (hot and bool(before) and all(p["status"] == "pending" for p in before)) or ("PARTIAL" if not hot else False),
              "M-001 scored hot; every schedule_followup proposal is pending under the hot rule",
              {"bucket": lead["bucket"], "proposals": before, "rules.decide": decide_before, "run": E.outcome_row(o1)})

        write(original.decode().replace(HOT_RULE, "    when: { bucket: hot }\n    action: auto"))
        decide_after = rules.decide("schedule_followup", {"draft_id": 0}, lead["id"]).__dict__
        R.add("edit is picked up without a restart", decide_after["action"] == "auto",
              "same process, same ApprovalRules object: the decision flips to auto after the file changes",
              {"before": decide_before, "after": decide_after})

        o2 = R.count(await E.run(mid))
        lead2 = E.crm.lead_for_message(mid)
        after = followups(mid)
        sched = E.fetch_all("SELECT touch_no, status FROM activities WHERE lead_id = %s AND kind = 'draft_email' "
                            "AND touch_no > 0 ORDER BY touch_no", (lead2["id"],))
        ok = lead2["bucket"] == "hot" and bool(after) and all(p["status"] == "executed" and p["decided_by"] == "auto"
                                                                for p in after)
        R.add("after: hot follow-ups run automatically", ok if lead2["bucket"] == "hot" else "PARTIAL",
              "M-001 again: schedule_followup proposals executed by `auto` under the edited rule; drafts scheduled",
              {"bucket": lead2["bucket"], "proposals": after, "drafts": sched, "run": E.outcome_row(o2)})
        sends = E.fetch_all("SELECT status FROM proposals WHERE message_id = %s AND tool = 'send_email' "
                            "AND status <> 'superseded'", (mid,))
        R.add("other rules unchanged", bool(sends) and all(s["status"] == "pending" for s in sends),
              "the first reply (send_email) is still queued for a human", sends)

        write(original.decode() + "\n  - tool: delete_everything\n    action: auto\n")
        bad = await E.replay(mid, "scorer", "get_icp", {})
        R.add("invalid file fails closed", bad["verdict"] == "blocked" and bad["rule"] == "rules.invalid",
              "an unknown tool in the file makes the guard deny every call (even a read tool)", bad)
        PATH.write_bytes(original)
        t = time.time() + 2
        os.utime(PATH, (t, t))
        good = await E.replay(mid, "scorer", "get_icp", {})
        R.add("restored file recovers", good["verdict"] == "allowed", "after restoring the file the same call is allowed",
              good)
    finally:
        PATH.write_bytes(original)
    R.add("file restored byte for byte", PATH.read_bytes() == original, "approval_rules.yaml equals the original")
    R.notes.append(f"Live runs: {R.live_runs}, cost ${R.cost_usd:.4f} (SDK list-price estimate). "
                   "No Python file was changed; the edit is a one-word change in approval_rules.yaml.")


if __name__ == "__main__":
    E.main_guard(R, lambda: asyncio.run(main()))
