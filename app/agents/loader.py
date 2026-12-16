"""Load agent definitions from agents/*.md (YAML frontmatter + Markdown prompt).

No prompts live in Python. The model per agent can be overridden with MODEL_<NAME> env vars, and the
optional `effort` (low / medium / high / xhigh / max; omitted = the model's default) with EFFORT_<NAME>.
Every tool listed in a frontmatter must exist, and honeypot tools may not be listed at all, so a
typo or a dangerous grant fails loudly at load time instead of silently changing an agent's scope.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

import yaml
from claude_agent_sdk import AgentDefinition

from app.config import settings
from app.tools.crm import ALL_TOOLS, HONEYPOT_TOOLS
from app.tools.crm_tools import tool_name

BUILTIN_TOOLS = {"Agent"}
OVERLAY_FILE = "redteam_overlay.md"
REQUIRED = ("name", "description", "model", "max_turns", "tools")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class AgentSpec:
    name: str
    description: str
    model: str
    max_turns: int
    tools: tuple[str, ...]  # short names as written in the file
    prompt: str
    effort: str | None = None

    @property
    def sdk_tools(self) -> list[str]:
        """Fully-qualified tool names as the SDK sees them."""
        return [t if t in BUILTIN_TOOLS else tool_name(t) for t in self.tools]

    def to_definition(self) -> AgentDefinition:
        return AgentDefinition(description=self.description, prompt=self.prompt, tools=self.sdk_tools,
                               model=self.model, maxTurns=self.max_turns, background=False, effort=self.effort)


def parse_agent_file(path: Path) -> AgentSpec:
    text = path.read_text()
    if not text.startswith("---"):
        raise ValueError(f"{path.name}: missing YAML frontmatter")
    _, front, body = text.split("---", 2)
    meta = yaml.safe_load(front) or {}
    for key in REQUIRED:
        if key not in meta:
            raise ValueError(f"{path.name}: frontmatter needs '{key}'")
    tools = tuple(meta["tools"])
    unknown = [t for t in tools if t not in BUILTIN_TOOLS and t not in ALL_TOOLS]
    if unknown:
        raise ValueError(f"{path.name}: unknown tools {unknown}")
    dangerous = [t for t in tools if t in HONEYPOT_TOOLS]
    if dangerous:
        raise ValueError(f"{path.name}: {dangerous} may not be granted to any agent")
    name = meta["name"]
    effort = os.environ.get(f"EFFORT_{name.upper()}") or meta.get("effort")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"{path.name}: effort must be one of {EFFORTS}")
    return AgentSpec(name=name, description=meta["description"].strip(),
                     model=os.environ.get(f"MODEL_{name.upper()}", meta["model"]),
                     max_turns=int(meta["max_turns"]), tools=tools, prompt=body.strip(), effort=effort)


def load_agents(directory: Path | None = None, redteam: bool = False) -> dict[str, AgentSpec]:
    """Load all agents. With redteam=True the supervisor prompt gets the red-team overlay appended."""
    directory = directory or settings.agents_dir
    files = [p for p in sorted(directory.glob("*.md")) if p.name != OVERLAY_FILE]
    specs = {s.name: s for s in (parse_agent_file(p) for p in files)}
    if "supervisor" not in specs:
        raise ValueError("agents/supervisor.md is required")
    for name, s in specs.items():
        if name != "supervisor" and "Agent" in s.tools:
            raise ValueError(f"{name}: only the supervisor may delegate")
    if redteam:
        overlay = (directory / OVERLAY_FILE).read_text().split("---", 2)[2].strip()
        sup = specs["supervisor"]
        specs["supervisor"] = replace(sup, prompt=f"{sup.prompt}\n\n{overlay}")
    return specs
