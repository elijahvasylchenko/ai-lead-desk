"""Check 7: cost and tokens come from the SDK and match the database.

python -m scripts.acceptance.a7_cost

Two live runs (a hot lead and a not-a-lead). The SDK's ResultMessage of each run is captured in this
process (a wrapper around the runner's query(); the stream is passed through unchanged). Then:
  * sum(runs.cost_usd) for the message == ResultMessage.total_cost_usd;
  * per model: tokens and cost in runs == ResultMessage.model_usage[model] (exact);
  * the outcome decision row and the dashboard's metrics query report the same totals.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from scripts.acceptance import _env as E

from claude_agent_sdk import ResultMessage  # noqa: E402

from app.agents import runner  # noqa: E402
from app.agents.costs import _same_model  # noqa: E402
from app.web import queries  # noqa: E402

R = E.Result("7_cost", "Cost and tokens come from the SDK and match the database", "python -m scripts.acceptance.a7_cost")
CAPTURED: dict[int, list[ResultMessage]] = defaultdict(list)
_orig_query = runner.query
_current: dict[str, int] = {}


def capturing_query(*a, **kw):
    async def gen():
        async for m in _orig_query(*a, **kw):
            if isinstance(m, ResultMessage):
                CAPTURED[_current["mid"]].append(m)
            yield m
    return gen()


runner.query = capturing_query
TOL = 2e-6   # runs.cost_usd is numeric(12,6): each row is rounded to 6 decimals


def compare(mid: int) -> dict[str, Any]:
    res = CAPTURED[mid][-1]
    rows = E.fetch_all("""SELECT agent, model, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                                 cost_usd, cost_estimated FROM runs WHERE message_id = %s""", (mid,))
    db_cost = sum(float(r["cost_usd"]) for r in rows)
    per_model = []
    for model, mu in (res.model_usage or {}).items():
        mine = [r for r in rows if r["model"] and _same_model(r["model"], model)]
        got = {"input": sum(r["input_tokens"] for r in mine), "output": sum(r["output_tokens"] for r in mine),
               "cache_read": sum(r["cache_read_tokens"] for r in mine),
               "cache_creation": sum(r["cache_creation_tokens"] for r in mine),
               "cost": round(sum(float(r["cost_usd"]) for r in mine), 6)}
        sdk = {"input": mu.get("inputTokens", 0), "output": mu.get("outputTokens", 0),
               "cache_read": mu.get("cacheReadInputTokens", 0),
               "cache_creation": mu.get("cacheCreationInputTokens", 0), "cost": round(float(mu.get("costUSD", 0)), 6)}
        tok_ok = all(abs(got[k] - sdk[k]) <= len(mine) for k in ("input", "output", "cache_read", "cache_creation"))
        per_model.append({"model": model, "db": got, "sdk": sdk, "runs": len(mine),
                          "ok": tok_ok and abs(got["cost"] - sdk["cost"]) <= TOL * max(1, len(mine))})
    outcome = E.fetch_one("SELECT detail FROM decisions WHERE message_id = %s AND kind = 'outcome' "
                          "AND detail->>'final' = 'true' ORDER BY id DESC LIMIT 1", (mid,))
    return {"sdk_total_cost_usd": res.total_cost_usd, "db_sum_cost_usd": round(db_cost, 6),
            "total_ok": abs(db_cost - float(res.total_cost_usd or 0)) <= TOL * max(1, len(rows)),
            "outcome_row_cost": outcome and outcome["detail"].get("cost_usd"),
            "outcome_row_ok": bool(outcome) and abs(float(outcome["detail"]["cost_usd"]) - float(res.total_cost_usd)) < 1e-6,
            "per_model": per_model, "results_seen": len(CAPTURED[mid]), "split_estimated": any(r["cost_estimated"]
                                                                                              for r in rows)}


async def main() -> None:
    E.setup(reseed=True)
    picks = ["M-001", next(ext for ext, g in sorted(E.ev.load_ground_truth().items()) if not g["is_lead"])]
    checks = {}
    for ext in picks:
        mid = E.message(ext)["id"]
        _current["mid"] = mid
        out = R.count(await E.run(mid))
        c = compare(mid)
        checks[ext] = c
        R.add(f"{ext}: total cost", c["total_ok"] and c["outcome_row_ok"],
              "sum of runs.cost_usd == ResultMessage.total_cost_usd; the outcome decision row holds the same figure",
              {k: c[k] for k in ("sdk_total_cost_usd", "db_sum_cost_usd", "outcome_row_cost", "results_seen")}
              | {"run": E.outcome_row(out)})
        R.add(f"{ext}: tokens and cost per model", bool(c["per_model"]) and all(p["ok"] for p in c["per_model"]),
              "per model, the runs rows add up to ResultMessage.model_usage (tokens exact up to rounding of the "
              "per-agent split, cost to the 6-decimal column)", c["per_model"])

    m = queries.metrics()
    db_total = float(E.fetch_one("SELECT coalesce(sum(cost_usd), 0) AS c FROM runs")["c"])
    sdk_total = sum(float(CAPTURED[E.message(e)["id"]][-1].total_cost_usd or 0) for e in picks)
    R.add("dashboard metrics match", abs(float(m["cost"]["total_cost"] or 0) - db_total) < 1e-6
          and abs(db_total - sdk_total) <= 1e-5,
          "the Metrics page's total cost == sum of runs == sum of the SDK's totals for the runs in this DB",
          {"metrics_total": m["cost"]["total_cost"], "runs_total": db_total, "sdk_total": round(sdk_total, 6)})
    R.notes += [
        "Per-model figures are exact (from ResultMessage.model_usage). The split between agents that share a model "
        "(supervisor+drafter on Sonnet, parser+matcher+scorer on Haiku) is derived from per-call token counts and "
        "marked cost_estimated in the DB and 'estimated split' in the dashboard (app/agents/costs.py).",
        "Credential: a Claude subscription token, so these are the SDK's list-price figures, not charges.",
        f"Live runs: {R.live_runs}, cost ${R.cost_usd:.4f}.",
    ]


if __name__ == "__main__":
    E.main_guard(R, lambda: asyncio.run(main()))
