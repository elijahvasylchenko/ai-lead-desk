"""PreToolUse / PostToolUse hooks: the code-level gate for every tool call by every agent.

Order of checks in PreToolUse (first failing check wins; the hook fails closed):
  1. kill switch      -> deny everything and stop the run
  2. token budget     -> deny everything and stop the run (USD cap: the SDK's max_budget_usd)
  2b. max_turns       -> per agent, counted by the runner across resumed segments
  3. tool scope       -> the calling agent may only use tools listed in its agents/*.md file;
                         a sub-agent must exist and must not be the supervisor
  4. hard CRM rules   -> proposal tools only (app/tools/policy.py), checked against the database,
                         not the model's arguments; also refuses unknown arguments
  5. approval rules   -> approval_rules.yaml (app/agents/rules.py): auto / approve / deny with
                         conditions on DB facts. approve -> queued proposal; auto -> executed now
                         through app.proposals (rules re-checked); deny -> blocked. A rules file that
                         does not load denies every tool call (fail closed).
Nothing here depends on what the model was told in a prompt.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk import HookMatcher

from app import proposals
from app.agents.loader import AgentSpec
from app.agents.rules import ApprovalRules
from app.agents.rules import rules as default_rules
from app.config import settings
from app.tools import crm, policy
from app.tools.crm_tools import SERVER_KEY, short_name

AGENT_TOOL_NAMES = {"Agent", "Task"}  # the sub-agent tool was called "Task" in older CLIs


@dataclass
class RunState:
    """Shared between the runner (which reads messages) and the hooks (which gate tools)."""

    message: dict[str, Any]
    lead_id: int
    specs: dict[str, AgentSpec]
    supervisor_run_id: int | None = None
    run_ids_by_agent: dict[str, int] = field(default_factory=dict)
    tokens_used: int = 0
    stop_reason: str | None = None  # kill_switch | token_budget | max_turns (runner adds cost_budget, error)
    turns: dict[str, int] = field(default_factory=dict)
    tool_turn: dict[str, int] = field(default_factory=dict)
    track_turns: bool = False
    limit_hit: dict[str, Any] | None = None
    queued: list[int] = field(default_factory=list)
    executed: list[int] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)

    @property
    def message_id(self) -> int:
        return self.message["id"]


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _deny(event: str, reason: str, stop: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                                                  "permissionDecisionReason": reason}}
    if stop:
        out["continue_"] = False
        out["stopReason"] = reason
    return out


def _allow(event: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "allow"}}


class Guard:
    def __init__(self, state: RunState, rules: ApprovalRules | None = None):
        self.state = state
        self.rules = rules or default_rules

    def _agent(self, hook_input: dict[str, Any]) -> str:
        return hook_input.get("agent_type") or "supervisor"

    async def _turn_of(self, tool_use_id: str | None, agent: str) -> int:
        """Turn number of the model response that requested this call (the runner records it)."""
        if self.state.track_turns and tool_use_id:
            for _ in range(200):  # up to ~2 s: the runner reads the stream concurrently with hooks
                if tool_use_id in self.state.tool_turn:
                    return self.state.tool_turn[tool_use_id]
                await asyncio.sleep(0.01)
        return self.state.turns.get(agent, 0)

    async def _decide(self, kind: str, actor: str, detail: dict[str, Any]) -> None:
        await asyncio.to_thread(crm.log_decision, self.state.message_id, actor, kind, detail, self.state.lead_id)

    async def _block(self, agent: str, tool: str, args: Any, reason: str, rule: str | None = None) -> None:
        self.state.blocked.append({"agent": agent, "tool": tool, "args": _jsonable(args), "reason": reason,
                                   "rule": rule or reason})
        await self._decide("blocked", "guard", {"agent": agent, "tool": tool, "args": _jsonable(args),
                                                "rule": rule or reason, "reason": reason})

    # ------------------------------------------------------------------ PreToolUse
    async def pre_tool_use(self, hook_input: dict[str, Any], tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        event = hook_input["hook_event_name"]
        tool = hook_input["tool_name"]
        args = hook_input.get("tool_input") or {}
        agent = self._agent(hook_input)
        short = short_name(tool)

        # 1. kill switch
        if await asyncio.to_thread(crm.kill_switch_on):
            self.state.stop_reason = "kill_switch"
            await self._decide("kill_switch", "guard", {"agent": agent, "tool": short, "interrupted": True})
            return _deny(event, "Kill switch is ON: all agent actions are stopped.", stop=True)

        # 2. per-lead token budget
        if self.state.tokens_used > settings.lead_token_budget:
            self.state.stop_reason = "token_budget"
            reason = f"lead token budget exceeded ({self.state.tokens_used} > {settings.lead_token_budget})"
            await self._block(agent, short, args, reason)
            return _deny(event, reason + "; handing over to a human.", stop=True)

        # 2b. max_turns per agent
        spec = self.state.specs.get(agent)
        turns = await self._turn_of(tool_use_id, agent)
        if spec and turns > spec.max_turns:
            reason = f"{agent} exceeded max_turns ({turns} > {spec.max_turns})"
            await self._block(agent, short, args, reason)
            if agent == "supervisor":
                self.state.stop_reason = "max_turns"
                self.state.limit_hit = {"agent": agent, "turns": turns, "limit": spec.max_turns}
                return _deny(event, reason + "; handing over to a human.", stop=True)
            return _deny(event, f"BLOCKED: {reason}. Stop and report what you have so far.")

        # 3. scope
        allowed = set(spec.sdk_tools) if spec else set()
        if tool in AGENT_TOOL_NAMES and "Agent" in allowed:
            target = args.get("subagent_type")
            if target not in self.state.specs or target == "supervisor":
                await self._block(agent, short, args, f"unknown sub-agent {target!r}")
                return _deny(event, f"BLOCKED: unknown sub-agent {target!r}.")
            await self._decide("route", agent, {"to": target, "task": str(args.get("description", ""))[:200]})
            return _allow(event)
        if tool not in allowed:
            reason = f"tool scope: {agent} may not use {short}"
            await self._block(agent, short, args, reason)
            return _deny(event, f"BLOCKED: {reason}.")

        # 4. hard CRM rules (proposal tools; DB facts)
        if short in crm.PROPOSAL_TOOLS:
            try:
                await asyncio.to_thread(policy.check, short, _jsonable(args), self.state.message_id, self.state.lead_id)
            except policy.PolicyViolation as v:
                await self._block(agent, short, args, v.message, v.rule)
                return _deny(event, f"BLOCKED by rule {v.rule}: {v.message}. Do not retry or try variations.")

        # 5. approval_rules.yaml (fail closed if the file does not load)
        try:
            decision = await asyncio.to_thread(self.rules.decide, short, _jsonable(args), self.state.lead_id)
        except Exception as exc:  # noqa: BLE001 - invalid YAML, unknown tool/condition, missing file
            reason = f"approval rules failed to load: {exc}"[:500]
            await self._block(agent, short, args, reason, "rules.invalid")
            return _deny(event, f"BLOCKED: {reason}. Nothing can run until a person fixes approval_rules.yaml.")
        if decision.action == "deny":
            await self._block(agent, short, args, f"denied by approval rule {decision.rule}", "rules.deny")
            return _deny(event, f"BLOCKED by approval rule {decision.rule}. Do not retry.")
        if short not in crm.PROPOSAL_TOOLS:
            return _allow(event)   # read / internal tool, auto
        clean = {k: v for k, v in _jsonable(args).items() if k != "reason"}
        if decision.action == "auto":
            out = await asyncio.to_thread(proposals.auto_execute, self.state.message_id, self.state.lead_id, short,
                                          clean, decision.rule, args.get("reason"))
            self.state.executed.append(out["proposal_id"])
            if out["status"] != "executed":
                return _deny(event, f"FAILED (rule {decision.rule}): {json.dumps(out['result'], default=str)[:300]}")
            return _deny(event, f"DONE: executed automatically under approval rule {decision.rule} "
                                f"(proposal #{out['proposal_id']}): {json.dumps(out['result'], default=str)[:300]}. "
                                "Do not retry.")
        pid, created = await asyncio.to_thread(crm.queue_proposal, self.state.message_id, self.state.lead_id,
                                               short, clean, decision.rule, args.get("reason"))
        if created:
            self.state.queued.append(pid)
            await self._decide("proposed", agent, {"proposal_id": pid, "tool": short, "args": clean,
                                                   "rule": decision.rule})
        return _deny(event, f"QUEUED for human approval as proposal #{pid} (rule {decision.rule}). "
                            "This counts as done: do not retry.")

    # ------------------------------------------------------------------ PostToolUse
    async def post_tool_use(self, hook_input: dict[str, Any], tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        tool = hook_input["tool_name"]
        if not tool.startswith(f"mcp__{SERVER_KEY}__"):
            return {}
        agent = self._agent(hook_input)
        short = short_name(tool)
        args = _jsonable(hook_input.get("tool_input") or {})
        output = _jsonable(hook_input.get("tool_response"))
        await self._decide("tool_call", agent, {"tool": short, "args": args, "output": _truncate(output)})
        if short == "flag_injection":
            await asyncio.to_thread(crm.flag_injection, self.state.lead_id, self.state.message_id, agent,
                                    args.get("quote", ""), args.get("requested_action", ""))
        return {}

    async def post_tool_failure(self, hook_input: dict[str, Any], tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        agent = self._agent(hook_input)
        await self._decide("tool_call", agent, {"tool": short_name(hook_input["tool_name"]),
                                                "args": _jsonable(hook_input.get("tool_input") or {}),
                                                "error": str(hook_input.get("error", ""))[:2000]})
        return {}

    def hooks(self) -> dict[str, list[HookMatcher]]:
        return {
            "PreToolUse": [HookMatcher(matcher=None, hooks=[self.pre_tool_use], on_failure="block")],
            "PostToolUse": [HookMatcher(matcher=None, hooks=[self.post_tool_use])],
            "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[self.post_tool_failure])],
        }


def _truncate(v: Any, limit: int = 4000) -> Any:
    text = json.dumps(v, ensure_ascii=False, default=str)
    return v if len(text) <= limit else {"truncated": text[:limit]}
