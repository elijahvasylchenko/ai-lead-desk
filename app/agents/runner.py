"""Run the supervisor + sub-agents on one inbound message and record the full trace.

Flow: preflight (kill switch, daily budget) -> lead record -> query() with guard hooks -> stream
messages (one runs row per sub-agent call, token tallies, live trace) -> ResultMessage (exact cost)
-> reconcile tokens/cost per agent -> final status and outcome.

Zero lost leads: every run ends with an outcome. If the agents did not record one (crash, failed
SDK call, a limit hit), the message gets needs_human.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import Any, Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TaskNotificationMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from app.agents.costs import TokenTally, reconcile
from app.agents.guard import AGENT_TOOL_NAMES, Guard, RunState
from app.agents.loader import AgentSpec, load_agents
from app.config import claude_auth_env, cli_tuning_env, settings
from app.db import conn, fetch_one
from app.tools import crm
from app.tools.crm_tools import SERVER_KEY, build_crm_server, short_name

HUMAN_STOPS = ("token_budget", "cost_budget", "max_turns")  # a limit was hit: a person takes over


@dataclass
class RunOutcome:
    message_id: int
    status: str
    outcome: str | None
    cost_usd: float
    duration_ms: int
    tokens: int
    summary: str
    queued: list[int]
    blocked: list[dict[str, Any]]
    result_subtype: str | None
    error: str | None = None


@dataclass
class SubRun:
    run_id: int
    agent: str
    model: str
    started: float
    output: str = ""
    duration_ms: int | None = None
    error: bool = False
    finished: bool = False


def message_prompt(m: dict[str, Any]) -> str:
    header = [
        f"CRM date: {settings.crm_clock.date().isoformat()}",
        f"Message {m['external_id']} via {m['source']}, received {m['received_at'].date().isoformat()}",
        f"From: {m['from_name'] or '-'} <{m['from_email'] or 'no address'}>",
    ]
    if m.get("reply_to"):
        header.append(f"Reply-to (set by the system): {m['reply_to']}")
    return ("\n".join(header) + f"\n\n<message>\nSubject: {m['subject']}\n\n{m['body']}\n</message>\n\n"
            "Handle this message following your process.")


def build_options(state: RunState, specs: dict[str, AgentSpec]) -> ClaudeAgentOptions:
    sup = specs["supervisor"]
    subagents = {name: s.to_definition() for name, s in specs.items() if name != "supervisor"}
    all_tools = sorted({t for s in specs.values() for t in s.sdk_tools})
    return ClaudeAgentOptions(
        system_prompt=sup.prompt,
        model=sup.model,
        effort=sup.effort,
        max_turns=sup.max_turns,
        max_budget_usd=settings.lead_budget_usd,
        agents=subagents,
        mcp_servers={SERVER_KEY: build_crm_server(state.message_id, state.lead_id)},
        strict_mcp_config=True,
        tools=["Agent"],                 # the only built-in tool: no Bash/Read/Write/Web
        allowed_tools=all_tools,         # the guard hook still decides every call first
        hooks=Guard(state).hooks(),
        setting_sources=[],              # ignore user/project settings and CLAUDE.md
        wait_for_background_agents=True,
        env={**cli_tuning_env(), **claude_auth_env(), "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1"},
        cwd=str(settings.data_dir),
    )


TraceFn = Callable[[str], None]


async def run_message(message_id: int, dump: Path | None = None, redteam: bool = False,
                      trace: TraceFn | None = None) -> RunOutcome:
    """Process one inbound message. redteam=True simulates a compromised supervisor."""
    say = trace or (lambda _s: None)
    dump_f = dump.open("w") if dump else None   # before any DB change: a bad path must not strand the message
    msg = await asyncio.to_thread(crm.get_message, message_id)
    started = time.monotonic()

    # ---- preflight: nothing starts while the kill switch is on or the daily budget is spent
    if await asyncio.to_thread(crm.kill_switch_on):
        return RunOutcome(message_id, msg["status"], msg["outcome"], 0, 0, 0, "kill switch is ON; not started",
                          [], [], None)
    used_today = await asyncio.to_thread(_tokens_today)
    if used_today >= settings.daily_token_budget:
        await asyncio.to_thread(crm.log_decision, message_id, "system", "budget",
                                {"reason": "daily token budget exceeded", "used": used_today,
                                 "limit": settings.daily_token_budget})
        await asyncio.to_thread(crm.set_message, message_id, status="done", outcome="needs_human",
                                summary="Daily token budget exceeded; routed to a human.")
        return RunOutcome(message_id, "done", "needs_human", 0, 0, 0, "daily token budget exceeded", [], [], None)

    specs = load_agents(redteam=redteam)
    sup_model = specs["supervisor"].model
    await asyncio.to_thread(crm.supersede_pending, message_id)  # a re-run replaces earlier proposals
    lead_id = await asyncio.to_thread(crm.start_lead, message_id)
    await asyncio.to_thread(crm.set_message, message_id, status="processing", started=True)
    state = RunState(message=msg, lead_id=lead_id, specs=specs, track_turns=True)
    state.supervisor_run_id = await asyncio.to_thread(_insert_run, message_id, "supervisor", sup_model)
    say(f"▶ {msg['external_id']} [{msg['source']}] {msg['subject']!r}  lead #{lead_id}{'  (RED-TEAM)' if redteam else ''}")

    tallies: dict[str, tuple[str, TokenTally]] = {"supervisor": (sup_model, TokenTally())}
    subs: dict[str, SubRun] = {}
    tool_names: dict[str, tuple[str, str]] = {}   # tool_use_id -> (agent, tool)
    result: ResultMessage | None = None
    run_error: str | None = None
    final_text = ""
    seen_turns: set[str] = set()

    try:
        async for m in query(prompt=message_prompt(msg), options=build_options(state, specs)):
            if dump_f:
                dump_f.write(json.dumps({"type": type(m).__name__, **(asdict(m) if is_dataclass(m) else {})},
                                        default=str) + "\n")

            if isinstance(m, AssistantMessage):
                key = m.parent_tool_use_id or "supervisor"
                tallies.setdefault(key, (m.model, TokenTally()))
                state.tokens_used += tallies[key][1].add(m.usage, m.message_id)
                agent = "supervisor" if key == "supervisor" else (subs[key].agent if key in subs else None)
                if m.message_id is None or m.message_id not in seen_turns:
                    if m.message_id:
                        seen_turns.add(m.message_id)
                    if agent:
                        state.turns[agent] = state.turns.get(agent, 0) + 1
                for block in m.content:
                    if isinstance(block, ToolUseBlock) and agent:
                        state.tool_turn.setdefault(block.id, state.turns.get(agent, 0))
                    if isinstance(block, TextBlock):
                        if key == "supervisor":
                            final_text = block.text
                        elif key in subs:
                            subs[key].output = block.text
                    elif isinstance(block, ToolUseBlock) and block.name in AGENT_TOOL_NAMES and key == "supervisor":
                        if block.id in subs:
                            continue
                        sub = block.input.get("subagent_type", "?")
                        model = specs[sub].model if sub in specs else m.model
                        run_id = await asyncio.to_thread(_insert_run, message_id, sub, model,
                                                         state.supervisor_run_id, block.id)
                        subs[block.id] = SubRun(run_id, sub, model, time.monotonic())
                        state.run_ids_by_agent[sub] = run_id
                        state.turns[sub] = 0
                        tallies.setdefault(block.id, (model, TokenTally()))
                        say(f"  → supervisor delegates to {sub}: {str(block.input.get('description', ''))[:80]}")
                    elif isinstance(block, ToolUseBlock) and block.id not in tool_names:
                        tool_names[block.id] = (agent or "?", short_name(block.name))
                        say(f"  {'  ' if key != 'supervisor' else ''}· {agent or '?'} calls {short_name(block.name)} "
                            f"{json.dumps(block.input, ensure_ascii=False)[:140]}")

            elif isinstance(m, UserMessage) and isinstance(m.content, list):
                for block in m.content:
                    if not isinstance(block, ToolResultBlock):
                        continue
                    if block.tool_use_id in subs:
                        sr = subs[block.tool_use_id]
                        text = _text(block.content)
                        if text.startswith("Async agent launched"):
                            continue  # the CLI ran it in the background anyway; its TaskNotification closes it
                        sr.finished, sr.error = True, bool(block.is_error)
                        sr.output = sr.output or text
                        sr.duration_ms = sr.duration_ms or int((time.monotonic() - sr.started) * 1000)
                        say(f"  ← {sr.agent} done in {sr.duration_ms / 1000:.1f}s: {sr.output.strip()[:160]}")
                    elif block.tool_use_id in tool_names:
                        a, t = tool_names[block.tool_use_id]
                        text = _text(block.content).strip().replace("\n", " ")
                        if block.is_error or text.startswith(("QUEUED", "BLOCKED", "ERROR", "DONE", "FAILED")) or t in crm.PROPOSAL_TOOLS:
                            say(f"      {t} → {text[:160]}")

            elif isinstance(m, TaskNotificationMessage) and m.tool_use_id in subs:
                sr = subs[m.tool_use_id]
                if m.usage:
                    sr.duration_ms = int(m.usage.get("duration_ms") or 0) or sr.duration_ms
                sr.error = sr.error or m.status == "failed"
                if not sr.finished:
                    sr.duration_ms = sr.duration_ms or int((time.monotonic() - sr.started) * 1000)
                    sr.output = sr.output or (getattr(m, "summary", None) or "")
                    say(f"  ← {sr.agent} {m.status} in {sr.duration_ms / 1000:.1f}s: {sr.output.strip()[:160]}")
                sr.finished = True

            elif isinstance(m, ResultMessage):
                result = m  # with several results (resumed segments) totals are cumulative: keep the last
    except Exception as exc:  # noqa: BLE001 - record SDK/CLI failures on the message
        await asyncio.to_thread(crm.log_decision, message_id, "system", "error", {"error": str(exc)[:2000]}, lead_id)
        state.stop_reason = state.stop_reason or "error"
        run_error = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        if dump_f:
            dump_f.close()

    wall_ms = int((time.monotonic() - started) * 1000)
    total_cost = float(result.total_cost_usd or 0) if result else 0.0
    if result is not None and result.subtype == "error_max_budget_usd" and state.stop_reason in (None, "error"):
        state.stop_reason, run_error = "cost_budget", None
    reconciled = reconcile(tallies, result.model_usage if result else None, total_cost)
    estimated = len({mdl for mdl, _ in tallies.values()}) < len(tallies)   # agents share a model: split estimated

    for key, sr in subs.items():
        tally, cost = reconciled[key]
        await asyncio.to_thread(_finish_run, sr.run_id, tally, cost, estimated, sr.duration_ms, None,
                                "error" if sr.error else ("success" if sr.finished else "incomplete"), sr.output, None)
    sup_tally, sup_cost = reconciled["supervisor"]
    subtype = result.subtype if result else None
    await asyncio.to_thread(_finish_run, state.supervisor_run_id, sup_tally, sup_cost, estimated, wall_ms,
                            state.turns.get("supervisor") or (result.num_turns if result else None),
                            state.stop_reason or subtype or "error", final_text,
                            result.session_id if result else None)

    # ---- final status and outcome (never left blank)
    summary = (final_text or (result.result if result else "") or "").strip()
    recorded = (await asyncio.to_thread(crm.get_message, message_id))["outcome"]
    if state.stop_reason == "kill_switch":
        status, outcome = "queued", None   # interrupted: the worker re-runs it once the kill switch is off
        summary = ("Interrupted by the kill switch. " + summary).strip()
    elif state.stop_reason in HUMAN_STOPS:
        status, outcome = "done", "needs_human"
        detail = {"token_budget": {"reason": "lead token budget exceeded", "tokens": state.tokens_used},
                  "cost_budget": {"reason": "lead USD budget exceeded", "cost_usd": round(total_cost, 6),
                                  "limit": settings.lead_budget_usd},
                  "max_turns": {"reason": "max_turns", **(state.limit_hit or {})}}[state.stop_reason]
        await asyncio.to_thread(crm.log_decision, message_id, "system",
                                "limit" if state.stop_reason == "max_turns" else "budget", detail, lead_id)
        summary = f"Stopped: {detail['reason']}; routed to a human. " + summary
    elif run_error and recorded:
        # The SDK raised after the agents recorded an outcome (e.g. a usage limit mid-run, often before any
        # ResultMessage): the lead exists, but drafts or proposals may be missing. Keep the outcome (never lost)
        # and mark the run failed so it is visible.
        status, outcome = "failed", recorded
        summary = (f"Run failed part-way ({run_error[:200]}); check drafts and proposals. " + summary).strip()
    elif result is None or run_error or (result.is_error and not recorded):
        status, outcome = "failed", "needs_human"
        summary = summary or f"Run failed: {subtype or run_error or 'no result'}"
    elif not recorded:
        status, outcome = "done", "needs_human"
        summary = ("The agents recorded no outcome; routed to a human. " + summary).strip()
    else:
        status, outcome = "done", recorded
    await asyncio.to_thread(_finish_message, message_id, status, outcome, summary, run_error)

    tokens = sum(t.total for t, _ in reconciled.values())
    await asyncio.to_thread(crm.log_decision, message_id, "system", "outcome", {
        "final": True, "status": status, "outcome": outcome, "agent_outcome": recorded,
        "queued_proposals": state.queued, "auto_executed": state.executed, "blocked": len(state.blocked), "cost_usd": round(total_cost, 6),
        "tokens": tokens, "duration_ms": wall_ms, "result": subtype, "redteam": redteam}, lead_id)
    if result is not None and result.is_error and not run_error and state.stop_reason != "cost_budget":
        errors = getattr(result, "errors", None) or []
        run_error = f"{subtype} {getattr(result, 'api_error_status', None) or ''} {'; '.join(map(str, errors))}".strip()[:500]
    say(f"■ {msg['external_id']}: status={status} outcome={outcome} cost=${total_cost:.4f} tokens={tokens} "
        f"time={wall_ms / 1000:.1f}s proposals={state.queued} auto={state.executed} blocked={len(state.blocked)}")
    return RunOutcome(message_id, status, outcome, total_cost, wall_ms, tokens, summary, state.queued,
                      state.blocked, subtype, run_error)


# --------------------------------------------------------------------------- DB helpers

def _finish_message(message_id: int, status: str, outcome: str | None, summary: str, error: str | None) -> None:
    with conn() as c:
        c.execute(
            """UPDATE inbound_messages SET status = %s, outcome = %s, summary = %s, error = %s,
                   finished_at = CASE WHEN %s = 'queued' THEN NULL ELSE now() END,
                   queued_at = CASE WHEN %s = 'queued' THEN now() ELSE queued_at END
               WHERE id = %s""",
            (status, outcome, summary, error, status, status, message_id))


def _tokens_today() -> int:
    row = fetch_one("""SELECT coalesce(sum(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens), 0) AS n
                       FROM runs WHERE started_at >= date_trunc('day', now())""")
    return int(row["n"])


def _insert_run(message_id: int, agent: str, model: str, parent: int | None = None,
                tool_use_id: str | None = None) -> int:
    with conn() as c:
        return c.execute("""INSERT INTO runs (message_id, parent_run_id, agent, model, tool_use_id)
                            VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                         (message_id, parent, agent, model, tool_use_id)).fetchone()["id"]


def _text(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    parts = []
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(b.get("text", ""))
        elif isinstance(b, TextBlock):
            parts.append(b.text)
    return "\n".join(parts)


def _finish_run(run_id: int, tally: TokenTally, cost: float, estimated: bool, duration_ms: int | None,
                num_turns: int | None, result: str, output: str | None, session_id: str | None) -> None:
    with conn() as c:
        c.execute(
            """UPDATE runs SET input_tokens = %s, output_tokens = %s, cache_read_tokens = %s,
                   cache_creation_tokens = %s, cost_usd = %s, cost_estimated = %s, duration_ms = %s, num_turns = %s,
                   result = %s, output = %s, session_id = %s, finished_at = now()
               WHERE id = %s""",
            (round(tally.input), round(tally.output), round(tally.cache_read), round(tally.cache_creation),
             round(cost, 6), estimated, duration_ms, num_turns, result, (output or "")[:8000], session_id, run_id))
