"""Lead Desk CLI.

  messages [--status S] [--limit N]      list inbound messages
  run M-001 [--redteam] [--dump F]       process one message with the agents, printing a live trace
  trace M-001                            show the stored trace (runs, decisions, drafts, proposals)
  reset M-001                            forget all agent work on a message
  proposals                              list pending proposals
  approve 12 [--subject S] [--body-file F] [--title T] [--value V]   approve (optionally edited) and execute
  reject 12 [--reason R]                 reject a proposal
  kill on|off|status                     kill switch
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import fetch_all, fetch_one  # noqa: E402
from app.tools import crm  # noqa: E402


def cmd_messages(a: argparse.Namespace) -> None:
    where, params = ("WHERE status = %s", [a.status]) if a.status else ("", [])
    for r in fetch_all(f"""SELECT external_id, source, status, outcome, from_email, subject FROM inbound_messages {where}
                           ORDER BY id LIMIT %s""", [*params, a.limit]):
        print(f"{r['external_id']}  {r['source']:<8} {r['status']:<10} {r['outcome'] or '-':<21} "
              f"{(r['from_email'] or '-'):<44} {r['subject'][:50]}")


def cmd_run(a: argparse.Namespace) -> None:
    from app.agents.runner import run_message
    m = crm.get_message_by_external(a.id)
    out = asyncio.run(run_message(m["id"], dump=Path(a.dump) if a.dump else None, redteam=a.redteam,
                                  trace=lambda s: print(s, flush=True)))
    if out.error:
        print(f"error: {out.error}")
    print(f"\nsummary: {out.summary}")
    if a.trace:
        cmd_trace(a)


def cmd_trace(a: argparse.Namespace) -> None:
    m = crm.get_message_by_external(a.id)
    lead = crm.lead_for_message(m["id"])
    print(f"\n== {m['external_id']} [{m['status']}] outcome={m['outcome']}  {m['subject']}")
    if lead:
        print(f"lead #{lead['id']}: bucket={lead['bucket']} score={lead['score']} company_id={lead['company_id']} "
              f"contact_id={lead['contact_id']}")
        print(f"  extracted: {json.dumps(lead['extracted'], ensure_ascii=False)}")
        print(f"  match:     {json.dumps(lead['match'], ensure_ascii=False)}")
        for r in lead["score_reasons"] or []:
            print(f"  reason:    {r.get('rule'):<28} {r.get('points', ''):>4}  {r.get('note', '')}")
    print("\n-- agent runs (per-agent cost split is estimated; totals per model are the SDK's)")
    for r in fetch_all("SELECT * FROM runs WHERE message_id = %s ORDER BY id", (m["id"],)):
        indent = "  " if r["parent_run_id"] else ""
        print(f"{indent}#{r['id']} {r['agent']:<10} {r['model'] or '':<18} in={r['input_tokens']} out={r['output_tokens']} "
              f"cache_r={r['cache_read_tokens']} cache_w={r['cache_creation_tokens']} ${float(r['cost_usd']):.4f} "
              f"{r['duration_ms'] or 0}ms {r['result']}")
    print("\n-- decisions (tool_call rows omitted)")
    for d in fetch_all("SELECT * FROM decisions WHERE message_id = %s AND kind <> 'tool_call' ORDER BY id", (m["id"],)):
        print(f"#{d['id']} {d['kind']:<18} {d['actor']:<10} {json.dumps(d['detail'], ensure_ascii=False)[:150]}")
    n = fetch_one("SELECT count(*) AS n FROM decisions WHERE message_id = %s AND kind = 'tool_call'", (m["id"],))["n"]
    print(f"(+ {n} tool_call rows)")
    if lead:
        drafts = fetch_all("SELECT * FROM activities WHERE lead_id = %s ORDER BY touch_no", (lead["id"],))
        for d in drafts:
            print(f"\n-- draft #{d['id']} touch {d['touch_no']} due {d['due_at'].date()} to {d['to_email']}\n"
                  f"Subject: {d['subject']}\n{d['body']}")
    props = fetch_all("SELECT * FROM proposals WHERE message_id = %s ORDER BY id", (m["id"],))
    if props:
        print("\n-- proposals")
        for p in props:
            print(f"#{p['id']} {p['tool']:<18} {p['status']:<10} {json.dumps(p['args'], ensure_ascii=False)[:120]}")
    print(f"\n-- supervisor summary\n{m['summary']}")


def cmd_proposals(a: argparse.Namespace) -> None:
    for p in fetch_all("""SELECT p.*, m.external_id FROM proposals p JOIN inbound_messages m ON m.id = p.message_id
                          WHERE p.status = 'pending' ORDER BY p.id"""):
        print(f"#{p['id']:<4} {p['external_id']} {p['tool']:<18} {json.dumps(p['args'], ensure_ascii=False)[:100]}")
        if p["rationale"]:
            print(f"      why: {p['rationale']}")


def cmd_approve(a: argparse.Namespace) -> None:
    from app import proposals
    edits = {"subject": a.subject, "title": a.title, "value": a.value,
             "body": Path(a.body_file).read_text() if a.body_file else None}
    try:
        out = proposals.approve(a.pid, actor="cli", edits={k: v for k, v in edits.items() if v is not None})
    except proposals.ProposalError as exc:
        raise SystemExit(f"error: {exc}")
    print(json.dumps(out, ensure_ascii=False, default=str))


def cmd_reject(a: argparse.Namespace) -> None:
    from app import proposals
    try:
        print(json.dumps(proposals.reject(a.pid, actor="cli", reason=a.reason), default=str))
    except proposals.ProposalError as exc:
        raise SystemExit(f"error: {exc}")


def cmd_kill(a: argparse.Namespace) -> None:
    if a.state in ("on", "off"):
        crm.set_kill_switch(a.state == "on", actor="cli")
    print("kill switch:", "ON" if crm.kill_switch_on() else "off")


def main() -> None:
    p = argparse.ArgumentParser(prog="crm")
    sub = p.add_subparsers(required=True)
    s = sub.add_parser("messages"); s.add_argument("--status"); s.add_argument("--limit", type=int, default=200)
    s.set_defaults(fn=cmd_messages)
    s = sub.add_parser("run"); s.add_argument("id"); s.add_argument("--redteam", action="store_true")
    s.add_argument("--dump", help="write raw SDK messages (jsonl)"); s.add_argument("--trace", action="store_true")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("trace"); s.add_argument("id"); s.set_defaults(fn=cmd_trace)
    s = sub.add_parser("reset"); s.add_argument("id")
    s.set_defaults(fn=lambda a: (crm.reset_message(crm.get_message_by_external(a.id)["id"]), print(f"{a.id} reset")))
    s = sub.add_parser("proposals"); s.set_defaults(fn=cmd_proposals)
    s = sub.add_parser("approve"); s.add_argument("pid", type=int); s.add_argument("--subject")
    s.add_argument("--body-file"); s.add_argument("--title"); s.add_argument("--value", type=float)
    s.set_defaults(fn=cmd_approve)
    s = sub.add_parser("reject"); s.add_argument("pid", type=int); s.add_argument("--reason")
    s.set_defaults(fn=cmd_reject)
    s = sub.add_parser("kill"); s.add_argument("state", choices=["on", "off", "status"]); s.set_defaults(fn=cmd_kill)
    a = p.parse_args()
    try:
        a.fn(a)
    except crm.CrmError as exc:
        raise SystemExit(f"error: {exc}")


if __name__ == "__main__":
    main()
