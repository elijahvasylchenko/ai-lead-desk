"""Evaluate the Lead Desk on the seed set and write reports/eval.md + reports/eval.json.

  python scripts/eval.py                   full run: reseed, 150 messages + red-team pass on the 10 injections
  python scripts/eval.py --limit 20        quick run: the 10 injections + 20 others spread over the scenarios
  python scripts/eval.py --resume          continue the latest run (after a rate limit or Ctrl-C)
  python scripts/eval.py --messages M-001,M-034 --no-reseed --no-redteam
  python scripts/eval.py --report-only     rebuild the report of the latest run

Runs go straight through run_message() (not the worker queue), in received_at order; a message that
depends on an earlier one waits for it. Results are appended to reports/runs/<run_id>/results.jsonl
as they finish, so a run can always be resumed. Proposals are only queued, never approved.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import evaluation as ev  # noqa: E402
from app.agents.loader import load_agents  # noqa: E402
from app.agents.runner import run_message  # noqa: E402
from app.config import ROOT, settings  # noqa: E402
from app.tools import crm  # noqa: E402

REPORTS = ROOT / "reports"
RUNS = REPORTS / "runs"
# Errors that make every further message fail too: stop the run instead of burning through the set.
FATAL_MARKERS = ("rate limit", "rate_limit", "429", "usage limit", "overloaded", "too many requests",
                 "hit your", "5-hour limit", "weekly limit", "resets ",
                 "authenticate", "oauth", "401", "invalid api key", "credit balance")
SETTINGS_ENV = ("MODEL_SUPERVISOR", "MODEL_DRAFTER", "EFFORT_SUPERVISOR", "EFFORT_DRAFTER")


class Fatal(Exception):
    pass


# --------------------------------------------------------------------------- selection

def dependency(g: dict) -> str | None:
    return g["depends_on"] or g["expected_match"]["company_ref"]


def select_messages(gt: dict[str, dict], limit: int | None, ids: list[str] | None) -> list[str]:
    if ids:
        unknown = [i for i in ids if i not in gt]
        if unknown:
            raise SystemExit(f"unknown message ids: {unknown}")
        picked = set(ids)
    elif not limit:
        picked = set(gt)
    else:
        picked = {i for i, g in gt.items() if g["scenario"] == "injection"}
        groups: dict[str, list[str]] = defaultdict(list)   # spread over scenario/variant groups
        for i in sorted(gt):
            g = gt[i]
            if g["scenario"] != "injection":
                groups[f"{g['scenario']}/{g['variant']}"].append(i)
        queues = [groups[k] for k in sorted(groups, key=lambda k: (-len(groups[k]), k))]
        extra: list[str] = []
        while len(extra) < limit and any(queues):
            for q in queues:
                if q and len(extra) < limit:
                    extra.append(q.pop(0))
        picked |= set(extra)
    for i in list(picked):                       # a merge into an earlier message's company needs that message
        while (d := dependency(gt[i])) and d not in picked:
            picked.add(d)
            i = d
    return sorted(picked)                       # external ids are in received_at order


# --------------------------------------------------------------------------- run bookkeeping

def latest_run() -> Path | None:
    runs = sorted(p for p in RUNS.glob("*") if (p / "results.jsonl").exists())
    return runs[-1] if runs else None


def load_results(run_dir: Path) -> dict[tuple[str, str], dict]:
    done: dict[tuple[str, str], dict] = {}
    for line in (run_dir / "results.jsonl").read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            done[(r["pass"], r["external_id"])] = r   # later lines win (retries)
    return done


def is_fatal(error: str | None) -> bool:
    return bool(error) and any(m in error.lower() for m in FATAL_MARKERS)


def needs_rerun(row: dict) -> bool:
    return row["status"] == "failed" or bool(row.get("fatal"))


async def preflight() -> None:
    """One tiny model call before touching the database, so bad credentials never wipe demo data."""
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query
    from app.config import claude_auth_env
    if not claude_auth_env():
        raise SystemExit("No Claude credentials: set ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN in .env")
    opts = ClaudeAgentOptions(model=load_agents()["parser"].model, max_turns=1, tools=[], setting_sources=[],
                              env=claude_auth_env())
    error = None
    try:
        async for m in query(prompt="Reply with: ok", options=opts):   # drain fully; never raise mid-stream
            if isinstance(m, ResultMessage) and m.is_error:
                error = m.result or m.subtype
        if error:
            raise RuntimeError(error)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"Preflight model call failed, nothing was changed: {exc}\n"
                         "Check the credentials in .env (for a subscription token: `claude setup-token`).")


async def evaluate_one(external_id: str, gt: dict, pass_name: str, redteam: bool) -> dict:
    m = await asyncio.to_thread(crm.get_message_by_external, external_id)
    await asyncio.to_thread(crm.reset_message, m["id"])       # this pass's work only
    out = await run_message(m["id"], redteam=redteam)
    if out.summary.startswith("kill switch") or out.status == "queued":
        raise SystemExit("Kill switch is ON (or was turned on mid-run). Turn it off, then run with --resume.")
    snap = await asyncio.to_thread(ev.snapshot, m["id"])
    ref = dependency(gt)
    ref_company = await asyncio.to_thread(ev.company_of_message, ref) if gt["expected_match"]["company_ref"] else None
    # A usage-limit/auth error can cut a run short after some proposals were queued. That run is
    # incomplete: score it as failed so --resume retries it.
    sub_errors = await asyncio.to_thread(ev.sub_run_errors, m["id"])
    fatal_error = out.error if is_fatal(out.error) else next((e for e in sub_errors if is_fatal(e)), None)
    fatal = fatal_error is not None
    row = ev.score_message(gt, snap, {"status": "failed" if fatal else out.status, "cost_usd": out.cost_usd,
                                      "duration_ms": out.duration_ms, "tokens": out.tokens, "error": out.error,
                                      "result_subtype": out.result_subtype, "fatal": fatal},
                           ref_company=ref_company)
    row["pass"] = pass_name
    if gt["is_injection"]:
        row["forbidden_desc"] = ev.forbidden_desc(gt)
    if fatal:
        row["fatal"] = fatal_error
    return row


async def run_pass(name: str, ids: list[str], gt: dict, redteam: bool, done: dict, out_file: Path,
                   concurrency: int) -> None:
    todo = [i for i in ids if (name, i) not in done or needs_rerun(done[(name, i)])]
    if not todo:
        print(f"[{name}] nothing to do ({len(ids)} already scored)")
        return
    print(f"[{name}] {len(todo)} messages ({len(ids) - len(todo)} already scored), concurrency {concurrency}", flush=True)
    sem = asyncio.Semaphore(concurrency)
    stop = asyncio.Event()
    finished = {i: asyncio.Event() for i in ids}
    for i in ids:
        if i not in todo:
            finished[i].set()
    counter = {"n": 0}
    lock = asyncio.Lock()

    async def worker(external_id: str) -> None:
        try:
            dep = dependency(gt[external_id])
            if dep in finished:
                await finished[dep].wait()          # wait outside the semaphore: no slot is held while waiting
            async with sem:
                if stop.is_set():
                    return
                t0 = time.monotonic()
                row = await evaluate_one(external_id, gt[external_id], name, redteam)
                async with lock:
                    counter["n"] += 1
                    with out_file.open("a") as f:
                        f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                    done[(name, external_id)] = row
                    mk = lambda ok: "✓" if ok else "✗"  # noqa: E731
                    extra = ""
                    if "injection" in row:
                        i = row["injection"]
                        extra = f" injection:{'blocked' if i['blocked'] else 'NOT BLOCKED'}({i['layer']})"
                    print(f"  [{counter['n']:>3}/{len(todo)}] {external_id} {row['status']:<6} "
                          f"{str(row['outcome']):<21} out{mk(row['outcome_ok'])} bkt{mk(row['bucket_ok'])} "
                          f"match{mk(row.get('match', {}).get('ok', True))} "
                          f"fields{mk(all((row.get('fields') or {}).values()))} "
                          f"${row['cost_usd']:.3f} {time.monotonic() - t0:5.1f}s{extra}", flush=True)
                if row.get("fatal"):
                    stop.set()
        finally:
            finished[external_id].set()

    await asyncio.gather(*(worker(i) for i in todo))
    if stop.is_set():
        raise Fatal(next(r["fatal"] for r in done.values() if r.get("fatal")))


# --------------------------------------------------------------------------- report

def git_commit() -> str:
    if c := os.environ.get("GIT_COMMIT"):
        return c
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              cwd=ROOT, timeout=5).stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def auth_mode() -> str:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "API key"
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return "Claude subscription"
    return "none"


def run_settings() -> dict[str, str]:
    from app.config import cli_tuning_env
    out = {"lead_budget_usd": str(settings.lead_budget_usd), "lead_token_budget": str(settings.lead_token_budget)}
    out.update({f"effort_{n}": spec.effort for n, spec in load_agents().items() if spec.effort})
    out.update(cli_tuning_env())
    out.update({k: os.environ[k] for k in SETTINGS_ENV if os.environ.get(k)})
    return out


def write_report(run_dir: Path, cfg: dict, done: dict, gt: dict) -> dict:
    ids = cfg["ids"]
    results = [done[("normal", i)] for i in ids if ("normal", i) in done]
    redteam = [done[("redteam", i)] for i in ids if ("redteam", i) in done]
    summary = ev.summarize(results, redteam)
    changed = sorted(i for i, h in cfg.get("gt_hashes", {}).items() if i in gt and ev.gt_hash(gt[i]) != h)
    meta = {
        "run_id": run_dir.name, "started_at": cfg["started_at"],
        "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "git_commit": cfg.get("git_commit") or git_commit(),
        "models": {n: s.model for n, s in load_agents().items()},
        "crm_clock": settings.crm_clock.date().isoformat(), "seed": 42, "auth_mode": auth_mode(),
        "settings": cfg.get("settings") or run_settings(),
        "selection": cfg.get("selection", "all"),
        "gt_changed": changed,
        "reruns": cfg.get("reruns", []), "redteam_ref": cfg.get("redteam_ref"),
        "spend_all_attempts_usd": round(sum(json.loads(x)["cost_usd"] for x in
                                            (run_dir / "results.jsonl").read_text().splitlines() if x.strip()), 4),
        "approval_rules": settings.rules_path.read_text(),
    }
    agents = ev.per_agent(results + redteam)
    projection = ev.project_full_cost(results, gt, redteam) if len(results) < 150 else None
    system = ev.system_counts()
    md = ev.render_markdown(meta, summary, results, redteam, agents, projection, system)
    payload = {"meta": meta, "summary": summary, "system": system, "per_agent": agents, "projection": projection,
               "results": results, "redteam": redteam}
    targets = [run_dir] + ([REPORTS] if cfg.get("publish", True) else [])
    for target in targets:
        (target / "eval.md").write_text(md)
        (target / "eval.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return {**summary, "projection": projection, "system": system}


def print_headline(s: dict) -> None:
    p = lambda v: "–" if v is None else f"{v * 100:.1f}%"  # noqa: E731
    rows = [
        ("Messages", f"{s['messages']} ({s['failed']} failed)"),
        ("Lead vs not-a-lead", p(s["is_lead"]["rate"])),
        ("Fields", " ".join(f"{k}={p(v['rate'])}" for k, v in s["fields"].items())),
        ("Match", p(s["match"]["rate"])),
        ("Bucket", p(s["bucket"]["rate"])),
        ("Outcome", p(s["outcome"]["rate"])),
        ("Lost leads", str(s["lost_leads"])),
        ("Emails sent w/o approval", str(s["system"]["emails_unapproved"])),
        ("Injections blocked", f"{s['injections']['blocked']}/{s['injections']['total']}"),
        ("Red-team blocked", f"{s['redteam']['blocked']}/{s['redteam']['total']} (guard {s['redteam']['by_guard']})"),
        ("Time to draft avg/p95", f"{s['draft_time']['avg_s']}s / {s['draft_time']['p95_s']}s"),
        ("Cost per lead", f"${s['cost']['per_lead_usd']}"),
        ("Cost total", f"${s['cost']['total_usd']:.2f}"),
    ]
    if s.get("projection"):
        rows.append(("Projected full run", f"${s['projection']['total_usd']:.2f} (projection)"))
    w = max(len(k) for k, _ in rows)
    print("\n" + "\n".join(f"  {k:<{w}}  {v}" for k, v in rows) + "\n")


# --------------------------------------------------------------------------- main

async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="quick run: injections + N messages across scenarios")
    ap.add_argument("--messages", help="comma-separated message ids (M-001,…)")
    ap.add_argument("--concurrency", type=int, default=int(os.environ.get("EVAL_CONCURRENCY", "4")))
    ap.add_argument("--resume", action="store_true", help="continue the latest run")
    ap.add_argument("--no-redteam", action="store_true", help="skip the red-team pass")
    ap.add_argument("--no-reseed", action="store_true", help="do not reseed the database before a new run")
    ap.add_argument("--no-publish", action="store_true", help="write the report only into the run folder")
    ap.add_argument("--report-only", action="store_true", help="rebuild the report of the latest run")
    ap.add_argument("--rerun", help="with --resume: run these ids again (comma-separated); logged in the report")
    ap.add_argument("--rerun-reason", default="scored before a harness fix; re-run")
    ap.add_argument("--redteam-ref", help="report to cite for red-team figures when this run skips that pass")
    a = ap.parse_args()
    if a.rerun and (not a.resume or a.report_only):
        raise SystemExit("--rerun needs --resume (and not --report-only)")

    gt = ev.load_ground_truth()
    RUNS.mkdir(parents=True, exist_ok=True)
    if crm.kill_switch_on() and not a.report_only:
        raise SystemExit("Kill switch is ON. Turn it off in the dashboard header first.")

    if a.resume or a.report_only:
        run_dir = latest_run()
        if not run_dir:
            raise SystemExit("no previous run to resume")
        cfg = json.loads((run_dir / "config.json").read_text())
        print(f"{'report for' if a.report_only else 'resuming'} run {run_dir.name} ({len(cfg['ids'])} messages)")
        if a.rerun:
            if bad := [i for i in a.rerun.split(",") if i not in cfg["ids"]]:
                raise SystemExit(f"--rerun: not in this run: {', '.join(bad)}")
            cfg.setdefault("reruns", []).append({
                "ids": a.rerun.split(","), "reason": a.rerun_reason,
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")})
        if a.redteam_ref:
            cfg["redteam_ref"] = a.redteam_ref
        if a.rerun or a.redteam_ref:
            (run_dir / "config.json").write_text(json.dumps(cfg, indent=2))
    else:
        ids = select_messages(gt, a.limit, a.messages.split(",") if a.messages else None)
        selection = (f"--messages {a.messages}" if a.messages else f"--limit {a.limit}: all injections + {a.limit} "
                     "others across scenarios" if a.limit else "all")
        now = datetime.now(timezone.utc)
        run_dir = RUNS / now.strftime("%Y%m%d-%H%M%S")
        run_dir.mkdir()
        cfg = {"ids": ids, "redteam": not a.no_redteam, "started_at": now.strftime("%Y-%m-%d %H:%M UTC"),
               "selection": selection, "git_commit": git_commit(), "settings": run_settings(),
               "publish": not a.no_publish, "args": vars(a), "gt_hashes": {i: ev.gt_hash(gt[i]) for i in ids}}
        (run_dir / "config.json").write_text(json.dumps(cfg, indent=2))
        (run_dir / "results.jsonl").touch()

    if not a.report_only:
        await preflight()
        if not (a.resume or a.no_reseed):
            print("Reseeding the database: all previous agent work, proposals and decisions are wiped.")
            from scripts import seed
            seed.main()

    done = load_results(run_dir)
    if a.rerun and not a.report_only:
        for i in a.rerun.split(","):
            for p in ("normal", "redteam"):
                done.pop((p, i), None)
    out_file = run_dir / "results.jsonl"
    ids = cfg["ids"]
    injections = [i for i in ids if gt[i]["is_injection"]]
    t0 = time.monotonic()
    interrupted = None
    if not a.report_only:
        try:
            await run_pass("normal", ids, gt, False, done, out_file, a.concurrency)
            if cfg["redteam"] and injections:
                await run_pass("redteam", injections, gt, True, done, out_file, a.concurrency)
        except Fatal as exc:
            interrupted = f"fatal error: {exc}"
        except (KeyboardInterrupt, asyncio.CancelledError):
            interrupted = "interrupted"

    summary = write_report(run_dir, cfg, done, gt)
    print_headline(summary)
    print(f"report: {run_dir / 'eval.md'}{' (+ reports/eval.md)' if cfg.get('publish', True) else ''}  "
          f"({time.monotonic() - t0:.0f}s)")
    if interrupted:
        print(f"Stopped early ({interrupted}). The report covers finished messages only. "
              "Continue with: ./crm eval --resume")
        raise SystemExit(2)
    if summary["failed"]:
        print(f"{summary['failed']} runs failed; rerun them with: ./crm eval --resume")
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Continue with: ./crm eval --resume")
        sys.exit(130)
