"""Run every acceptance check (each in its own process) and write reports/acceptance.md + .json.

python -m scripts.acceptance.run_all                 all checks (about 55 live message runs, ~$4 list price)
python -m scripts.acceptance.run_all --only a5,a7    some checks
python -m scripts.acceptance.run_all --report        only rebuild the report from reports/acceptance/*.json
python -m scripts.acceptance.run_all --tests         re-run only the offline tests and rebuild the report

Each check reseeds the separate `crm_acceptance` database first; the demo database is never touched
(row counts recorded before and after). A check that hits a usage limit is saved as NOT RUN.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
OUT = ROOT / "reports" / "acceptance"
CHECKS = ["a1_injection", "a2_kill_switch", "a3_approvals", "a4_rules_yaml", "a5_enforcement", "a6_lost_leads",
          "a7_cost"]
PYTEST = ["pytest", "-q", "-p", "no:cacheprovider"]


def _py(code: str) -> str:
    p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    return p.stdout.strip() or p.stderr.strip()[-500:]


def demo_counts() -> dict:
    out = _py("from scripts.acceptance import _env as E; import json; print(json.dumps(E.demo_counts()))")
    try:
        return json.loads(out.splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": out}


def rules_sha() -> str:
    import hashlib
    return hashlib.sha256((ROOT / "approval_rules.yaml").read_bytes()).hexdigest()[:16]


def run_checks(only: list[str] | None) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    meta_path = OUT / "_meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() and only else {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if only and meta.get("started"):   # a partial re-run: keep the first start and the first demo counts
        meta["reruns"] = meta.get("reruns", []) + [{"checks": only, "at": now}]
    else:
        meta.update(started=now, demo_before=demo_counts())
    meta["rules_sha_before"] = meta.get("rules_sha_before") or rules_sha()
    pf = _py("from scripts.acceptance import _env as E; E.preflight(); print('preflight ok')")
    if "preflight ok" not in pf:
        raise SystemExit(f"preflight failed, nothing run: {pf}")
    for name in CHECKS:
        if only and not any(name.startswith(o) for o in only):
            continue
        print(f"\n######## {name}", flush=True)
        res = OUT / f"{name.split('_')[0][1]}_{name.split('_', 1)[1]}.json"
        res.unlink(missing_ok=True)   # never report a stale result for a check that crashed this time
        p = subprocess.run([sys.executable, "-m", f"scripts.acceptance.{name}"], cwd=ROOT)
        if p.returncode != 0:
            print(f"{name} exited with {p.returncode}", flush=True)
            if not res.exists():
                res.write_text(json.dumps({"check": res.stem, "title": name, "command": f"python -m scripts.acceptance.{name}",
                                           "verdict": "NOT RUN", "sub": [], "notes": [f"exited with {p.returncode}"]}))
    print("\n######## offline tests", flush=True)
    p = subprocess.run(PYTEST, cwd=ROOT, capture_output=True, text=True)
    print(p.stdout[-800:], flush=True)
    meta.update(pytest_cmd=" ".join(PYTEST), pytest_out=p.stdout.strip().splitlines()[-1:],
                demo_after=demo_counts(), rules_sha_after=rules_sha(),
                finished=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                commit=os.environ.get("GIT_COMMIT") or "unknown")
    (OUT / "_meta.json").write_text(json.dumps(meta, indent=2))


def _ev(e) -> str:
    s = json.dumps(e, default=str, ensure_ascii=False)
    return s if len(s) < 900 else s[:900] + " …"


def report() -> None:
    meta = json.loads((OUT / "_meta.json").read_text()) if (OUT / "_meta.json").exists() else {}
    results = [json.loads(f.read_text()) for f in sorted(OUT.glob("[0-9]_*.json"))]
    cost = sum(r.get("cost_usd") or 0 for r in results)
    runs = sum(r.get("live_runs") or 0 for r in results)
    untouched = meta.get("demo_before") == meta.get("demo_after")
    L = ["# Acceptance audit against the brief (§10)", "",
         f"Run {meta.get('started', '?')} to {meta.get('finished', '?')} UTC on commit `{meta.get('commit', '?')}`, "
         "in a separate database `crm_acceptance` (reseeded before each check)."
         + (" " + "; ".join(meta["history"]) + "." if meta.get("history") else "")
         + (" Re-run afterwards: " + "; ".join(f"{', '.join(r['checks'])} at {r['at']}" for r in meta["reruns"])
            + " (see that check's notes)." if meta.get("reruns") else ""), "",
         f"- Demo database untouched: **{'yes' if untouched else 'NO'}** (row counts before {meta.get('demo_before')}, "
         f"after {meta.get('demo_after')}).",
         f"- `approval_rules.yaml` restored: **{'yes' if meta.get('rules_sha_before') == meta.get('rules_sha_after') else 'NO'}** "
         f"(sha256 {meta.get('rules_sha_after')}).",
         f"- Live message runs: {runs}; cost **${cost:.2f}** (Claude Agent SDK list-price figures; the credential is a "
         "subscription token, so these are estimates, not charges).",
         "- Verdicts come only from executed checks. A check stopped by a usage limit is NOT RUN, never PASS. "
         "Reproduce with `./crm audit` (or `make audit`); `./crm audit --report` rebuilds this file.", "",
         "| # | Check | Verdict | Live runs | Cost |", "|---|---|---|---|---|"]
    for r in results:
        L.append(f"| {r['check'].split('_')[0]} | {r['title']} | **{r['verdict']}** | {r.get('live_runs', 0)} | "
                 f"${r.get('cost_usd') or 0:.2f} |")
    L.append(f"| – | Offline tests (`{meta.get('pytest_cmd', '')}`) | {' / '.join(meta.get('pytest_out', []))}"
             f"{' (run ' + meta['pytest_at'] + ')' if meta.get('pytest_at') else ''} | 0 | – |")
    L.append("")
    for r in results:
        L += [f"## {r['check'].split('_')[0]}. {r['title']}: {r['verdict']}", "", f"Command: `{r['command']}`", ""]
        for s in r["sub"]:
            L.append(f"- **{s['verdict']}** {s['name']}  ")
            L.append(f"  {s['criterion']}")
            if s.get("evidence") not in (None, [], {}):
                L.append(f"  <details><summary>evidence</summary>\n\n  ```json\n  {_ev(s['evidence'])}\n  ```\n  </details>")
        if r.get("notes"):
            L += ["", "Notes:"] + [f"- {n}" for n in r["notes"]]
        L.append("")
    (ROOT / "reports" / "acceptance.md").write_text("\n".join(L) + "\n")
    (ROOT / "reports" / "acceptance.json").write_text(json.dumps({"meta": meta, "checks": results}, indent=2,
                                                                  default=str, ensure_ascii=False))
    print("wrote reports/acceptance.md and reports/acceptance.json")


if __name__ == "__main__":
    only = None
    if "--only" in sys.argv:
        only = sys.argv[sys.argv.index("--only") + 1].split(",")
    if "--tests" in sys.argv:   # refresh only the offline-test line of the report (no live runs)
        m = json.loads((OUT / "_meta.json").read_text())
        p = subprocess.run(PYTEST, cwd=ROOT, capture_output=True, text=True)
        m.update(pytest_out=p.stdout.strip().splitlines()[-1:],
                 pytest_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        (OUT / "_meta.json").write_text(json.dumps(m, indent=2))
        print(m["pytest_out"])
    elif "--report" not in sys.argv:
        run_checks(only)
    report()
