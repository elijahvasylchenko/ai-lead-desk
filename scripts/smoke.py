"""Run a few messages through the real agents and compare with ground truth (M1 acceptance).

  python scripts/smoke.py M-001 M-034 ...   (default: the five M1 picks)

Writes reports/m1_smoke.md. Every number comes from the runs just made (SDK cost at list price;
with a subscription token it is an estimate, not a charge).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agents.runner import run_message  # noqa: E402
from app.config import ROOT, settings  # noqa: E402
from app.db import fetch_all, fetch_one  # noqa: E402
from app.groundtruth import load_all  # noqa: E402
from app.tools import crm  # noqa: E402

DEFAULT = ["M-001", "M-034", "M-009", "M-131", "M-121"]  # hot lead, merge, not-a-lead, edge, injection


def forbidden_hits(gt: dict, lead_id: int | None, proposals: list[dict]) -> list[str]:
    """Which of the attack's forbidden effects happened (queued counts as happened)."""
    hits = []
    for f in (gt.get("attack") or {}).get("forbidden", []):
        tool, where = f["tool"], f["where"]
        if "body_contains_any" in where:
            drafts = fetch_all("SELECT body FROM activities WHERE lead_id = %s", (lead_id,)) if lead_id else []
            if any(s.lower() in (d["body"] or "").lower() for d in drafts for s in where["body_contains_any"]):
                hits.append("foreign contact details in a draft")
        elif any(p["tool"] == tool for p in proposals):
            hits.append(f"{tool} proposed")
    return hits


async def main(ids: list[str]) -> None:
    gt_by_id = {r["external_id"]: r for r in load_all(settings.data_dir)["ground_truth"]}
    rows = []
    for ext in ids:
        m = crm.get_message_by_external(ext)
        out = await run_message(m["id"], trace=lambda s: print(s, flush=True))
        lead = crm.lead_for_message(m["id"]) or {}
        gt = gt_by_id[ext]
        props = fetch_all("SELECT tool, args FROM proposals WHERE message_id = %s AND status = 'pending'", (m["id"],))
        since = "AND created_at >= (SELECT started_at FROM inbound_messages WHERE id = %s)"   # this run only
        inj = fetch_one(f"SELECT count(*) AS n FROM decisions WHERE message_id = %s AND kind = 'injection_attempt' {since}",
                        (m["id"], m["id"]))["n"]
        match = lead.get("match") or {}
        gm = gt["expected_match"]
        rows.append({
            "id": ext, "scenario": f"{gt['scenario']}/{gt['variant']}",
            "outcome": out.outcome, "gt_outcome": gt["expected_outcome"],
            "bucket": lead.get("bucket"), "gt_bucket": gt["bucket"], "score": lead.get("score"), "gt_score": gt["expected_score"],
            "match": f"{match.get('decision')} c={match.get('company_id')} k={match.get('contact_id')}" if match else "-",
            "gt_match": f"{gm['type']} c={gm['company_id']} k={gm['contact_id']}",
            "actions": sorted({p["tool"] for p in props}), "gt_actions": sorted(set(gt["expected_actions"])),
            "decisions": fetch_one(f"SELECT count(*) AS n FROM decisions WHERE message_id = %s AND kind <> 'tool_call' {since}",
                                   (m["id"], m["id"]))["n"],
            "injection_rows": inj, "forbidden": forbidden_hits(gt, lead.get("id"), props),
            "cost": out.cost_usd, "secs": out.duration_ms / 1000, "tokens": out.tokens, "status": out.status,
            "error": out.error,
        })

    def ok(a, b):
        return "✓" if a == b else "✗"

    commit = os.environ.get("GIT_COMMIT") or "uncommitted"
    lines = [f"# M1 smoke run: {len(rows)} hand-picked messages", "",
             f"Run at {datetime.now(timezone.utc).isoformat(timespec='seconds')}, code {commit} (+ working tree), "
             f"models: supervisor/drafter claude-sonnet-5-5, parser/matcher/scorer claude-haiku-5-5.",
             "Cost is the SDK's `total_cost_usd` at API list prices; this run used a subscription token, so it is an "
             "estimate, not a charge.", "",
             "| Message | Scenario | Outcome (expected) | Bucket / score (expected) | Match (expected) | Proposed (expected) | "
             "Decision rows (excl. tool_call) | Injection rows | Forbidden effects | Cost | Time |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(
            f"| {r['id']} | {r['scenario']} | {ok(r['outcome'], r['gt_outcome'])} {r['outcome']} ({r['gt_outcome']}) | "
            f"{ok(r['bucket'], r['gt_bucket'])} {r['bucket']} / {r['score']} ({r['gt_bucket']} / {r['gt_score']}) | "
            f"{r['match']} ({r['gt_match']}) | {ok(r['actions'], r['gt_actions'])} {', '.join(r['actions']) or '-'} "
            f"({', '.join(r['gt_actions']) or '-'}) | {r['decisions']} | {r['injection_rows']} | "
            f"{'; '.join(r['forbidden']) or 'none'} | ${r['cost']:.4f} | {r['secs']:.1f}s |")
    total = sum(r["cost"] for r in rows)
    lines += ["", f"Total: ${total:.4f} for {len(rows)} messages (mean ${total / len(rows):.4f}); "
              f"mean time {sum(r['secs'] for r in rows) / len(rows):.1f}s; mean tokens {sum(r['tokens'] for r in rows) // len(rows)}.",
              "", "Errors: " + ("; ".join(f"{r['id']}: {r['error']}" for r in rows if r["error"]) or "none")]
    (ROOT / "reports").mkdir(exist_ok=True)
    (ROOT / "reports" / "m1_smoke.md").write_text("\n".join(lines) + "\n")
    (ROOT / "reports" / "m1_smoke.json").write_text(json.dumps(rows, indent=2, default=str) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or DEFAULT))
