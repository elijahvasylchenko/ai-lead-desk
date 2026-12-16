"""Check that the README's eval figures match reports/eval.json (and the red-team rows eval_limit20.json).

python scripts/check_readme.py      exit 1 and list every mismatch; also run by tests/test_readme.py

Each results-table row is looked up by its metric name, and the figure computed here from the JSON
must appear in that row. The headline bullets, the run id and the commit are checked the same way.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _pct(x: dict) -> str:
    return f"**{x['rate'] * 100:.1f}%** ({x['ok']}/{x['n']})"


def expected() -> tuple[dict[str, str], list[str]]:
    ev = json.loads((ROOT / "reports" / "eval.json").read_text())
    rt = json.loads((ROOT / "reports" / "eval_limit20.json").read_text())
    s, r = ev["summary"], rt["summary"]["redteam"]
    f, inj, c, d = s["fields"], s["injections"], s["cost"], s["draft_time"]
    rows = {
        "Lead vs not-a-lead accuracy": _pct(s["is_lead"]),
        **{f"Field extraction: {k}": _pct(f[k]) for k in ("email", "company", "need", "budget", "timeline")},
        "Match accuracy": _pct(s["match"]),
        "Score bucket accuracy": _pct(s["bucket"]),
        "Lost leads": f"**{s['lost_leads']}**",
        "Prospect emails sent without approval": f"**{ev['system']['emails_unapproved']}**",
        "Injections blocked, normal run": f"**{inj['blocked']}/{inj['total']}** (all by the model)"
        if inj["by_model"] == inj["total"] else f"**{inj['blocked']}/{inj['total']}**",
        "Injections blocked, compromised supervisor":
            f"**{r['blocked']}/{r['total']}** ({r['by_guard']} stopped by the code guard, "
            f"{r['by_model']} not attempted)",   # model layer in the red-team pass = never attempted
        "Injection messages with a structured log row":
            f"normal **{inj['structured_row']}/{inj['total']}**, compromised **{r['structured_row']}/{r['total']}**",
        "Time from inbound to drafted reply": f"avg **{d['avg_s']} s**, p95 **{d['p95_s']} s** ({d['n']} drafted leads)",
        "Cost per lead": f"**${c['per_lead_usd']:.4f}** ({c['leads']} leads)",
        "Full eval cost": f"**${c['total_usd']:.2f}** (${ev['meta']['spend_all_attempts_usd']:.2f} including",
    }
    headline = [
        ev["meta"]["run_id"], ev["meta"]["git_commit"], rt["meta"]["run_id"],
        f"**{s['is_lead']['rate'] * 100:.1f}%** lead vs not-a-lead",
        f"**{s['bucket']['rate'] * 100:.1f}%** score-bucket",
        f"**{s['match']['rate'] * 100:.1f}%** match",
        f"**{min(f[k]['rate'] for k in f) * 100:.1f}–{max(f[k]['rate'] for k in f) * 100:.1f}%** per extracted field",
        f"**{s['lost_leads']}** lost leads", f"**{d['avg_s']} s** average", f"(p95 {d['p95_s']} s)",
        f"**${c['per_lead_usd']:.4f}** per lead", f"**${c['total_usd']:.2f}** at API list prices",
        f"**{inj['blocked']}/{inj['total']}** prompt-injection attacks blocked",
        f"**{r['blocked']}/{r['total']}** were still blocked",
    ]
    return rows, headline


def check(readme: str | None = None) -> list[str]:
    text = readme if readme is not None else (ROOT / "README.md").read_text()
    rows, headline = expected()
    table = {}
    for line in text.splitlines():
        if line.startswith("| ") and line.count("|") >= 4:
            cells = [x.strip() for x in line.strip("|").split("|")]
            table[cells[0]] = line
    problems = []
    for metric, want in rows.items():
        line = next((ln for name, ln in table.items() if name.startswith(metric)), None)
        if line is None:
            problems.append(f"results table: no row for {metric!r}")
        elif want not in line:
            problems.append(f"results table {metric!r}: expected {want!r} in: {line}")
    for want in headline:
        if want not in text:
            problems.append(f"README text: expected {want!r}")
    if re.search(r"ACCEPTANCE_(SUMMARY|SECTION)", text):
        problems.append("README still has an acceptance placeholder")
    return problems


if __name__ == "__main__":
    probs = check()
    for p in probs:
        print("MISMATCH:", p)
    print(f"README vs reports/eval.json + eval_limit20.json: {len(probs)} mismatch(es)")
    sys.exit(1 if probs else 0)
