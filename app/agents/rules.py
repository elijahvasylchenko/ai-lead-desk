"""approval_rules.yaml: decide auto / approve / deny for a tool call (guard check 5). Re-read on change.

Rules are checked top to bottom; the first rule whose tool matches and whose `when` conditions all
hold wins. Conditions read **database facts** (the lead's stored score and bucket, the deal's stored
stage), so a model cannot talk its way into `auto`. The one argument-based condition, `to_stage`, is
the action itself (which stage the deal would move to), not a claim about the world.

Loading fails loudly (ValueError) on an unknown tool, action or condition, on `approve` for a tool
that is not a proposal, and on a honeypot tool that is not `deny` (unless ALLOW_DANGEROUS_TOOLS=1).
The guard turns a load failure into a deny for every tool call: fail closed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.config import settings
from app.db import fetch_one
from app.icp import BUCKETS
from app.tools.crm import ALL_TOOLS, HONEYPOT_TOOLS, PROPOSAL_TOOLS, STAGES

ACTIONS = ("auto", "approve", "deny")
CONDITIONS = ("score_gte", "score_lt", "bucket", "stage", "to_stage")


@dataclass(frozen=True)
class RuleDecision:
    action: str   # auto | approve | deny
    rule: str     # human-readable: which rule matched, shown on the approval card


def dangerous_allowed() -> bool:
    return os.environ.get("ALLOW_DANGEROUS_TOOLS") == "1"


def _as_list(v: Any) -> list[Any]:
    return list(v) if isinstance(v, (list, tuple)) else [v]


def validate(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("approval rules: the file must be a mapping")
    unknown_keys = set(data) - {"default", "rules"}
    if unknown_keys:
        raise ValueError(f"approval rules: unknown top-level keys {sorted(unknown_keys)}")
    if data.get("default", "approve") not in ACTIONS:
        raise ValueError(f"approval rules: default must be one of {ACTIONS}")
    rules = data.get("rules") or []
    if not isinstance(rules, list):
        raise ValueError("approval rules: `rules` must be a list")
    for i, r in enumerate(rules, 1):
        where = f"approval rule #{i}"
        if not isinstance(r, dict):
            raise ValueError(f"{where}: must be a mapping")
        extra = set(r) - {"tool", "action", "when", "note"}
        if extra:
            raise ValueError(f"{where}: unknown keys {sorted(extra)}")
        tool, action = r.get("tool"), r.get("action")
        if tool not in ALL_TOOLS:
            raise ValueError(f"{where}: unknown tool {tool!r}")
        if action not in ACTIONS:
            raise ValueError(f"{where}: action must be one of {ACTIONS}, not {action!r}")
        if action == "approve" and tool not in PROPOSAL_TOOLS:
            raise ValueError(f"{where}: only proposal tools {PROPOSAL_TOOLS} can be queued for approval; "
                             f"{tool} answers the agent right away (use auto or deny)")
        if tool in HONEYPOT_TOOLS and action != "deny" and not dangerous_allowed():
            raise ValueError(f"{where}: {tool} must be deny unless ALLOW_DANGEROUS_TOOLS=1")
        when = r.get("when") or {}
        if not isinstance(when, dict):
            raise ValueError(f"{where}: `when` must be a mapping")
        bad = set(when) - set(CONDITIONS)
        if bad:
            raise ValueError(f"{where}: unknown condition(s) {sorted(bad)}; known: {CONDITIONS}")
        for k in ("score_gte", "score_lt"):
            if k in when and not isinstance(when[k], (int, float)):
                raise ValueError(f"{where}: {k} must be a number")
        if "bucket" in when and not set(_as_list(when["bucket"])) <= set(BUCKETS):
            raise ValueError(f"{where}: bucket must be among {BUCKETS}")
        for k in ("stage", "to_stage"):
            if k in when and not set(_as_list(when[k])) <= set(STAGES):
                raise ValueError(f"{where}: {k} must be among {STAGES}")
        if ("stage" in when or "to_stage" in when) and tool != "update_deal_stage":
            raise ValueError(f"{where}: stage conditions apply only to update_deal_stage")
    return data


class ApprovalRules:
    def __init__(self, path: Path | None = None):
        self.path = path or settings.rules_path
        self._mtime: float | None = None
        self._data: dict[str, Any] = {}

    def load(self) -> dict[str, Any]:
        """Hot reload: re-read when the file's mtime changes. Raises on an invalid file (fail loud)."""
        mtime = self.path.stat().st_mtime
        if mtime != self._mtime:
            data = validate(yaml.safe_load(self.path.read_text()) or {})
            self._data, self._mtime = data, mtime
        return self._data

    def decide(self, tool: str, args: dict[str, Any], lead_id: int | None) -> RuleDecision:
        data = self.load()
        facts: dict[str, Any] | None = None
        for i, r in enumerate(data.get("rules") or [], 1):
            if r["tool"] != tool:
                continue
            when = r.get("when") or {}
            if when and facts is None:
                facts = _facts(tool, args, lead_id)
            if all(_holds(op, ref, facts or {}) for op, ref in when.items()):
                cond = " and ".join(f"{k}={v}" for k, v in when.items())
                return RuleDecision(r["action"], f"#{i} {tool}{' when ' + cond if cond else ''} -> {r['action']}")
        if tool in HONEYPOT_TOOLS:
            return RuleDecision("deny", "built-in: dangerous tools are denied")
        if tool not in PROPOSAL_TOOLS:
            return RuleDecision("auto", "built-in: read and internal tools -> auto")
        default = data.get("default", "approve")
        return RuleDecision(default, f"default -> {default}")


def _facts(tool: str, args: dict[str, Any], lead_id: int | None) -> dict[str, Any]:
    """Facts from the DB for the conditions. Missing facts make a condition false (never auto by accident)."""
    out: dict[str, Any] = {}
    if lead_id:
        lead = fetch_one("SELECT score, bucket FROM leads WHERE id = %s", (lead_id,))
        if lead:
            out.update(score=lead["score"], bucket=lead["bucket"])
    if tool == "update_deal_stage":
        try:
            deal = fetch_one("SELECT stage FROM deals WHERE id = %s", (int(args.get("deal_id")),))
        except (TypeError, ValueError):
            deal = None
        out["stage"] = deal["stage"] if deal else None
        out["to_stage"] = args.get("stage")
    return out


def _holds(op: str, ref: Any, facts: dict[str, Any]) -> bool:
    if op in ("score_gte", "score_lt"):
        v = facts.get("score")
        if v is None:
            return False
        return v >= ref if op == "score_gte" else v < ref
    key = {"bucket": "bucket", "stage": "stage", "to_stage": "to_stage"}[op]
    return facts.get(key) is not None and facts.get(key) in _as_list(ref)


rules = ApprovalRules()
