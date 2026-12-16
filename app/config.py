"""Settings from environment variables, with a minimal .env loader (no extra dependency)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE lines into os.environ without overriding variables that are already set."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if value and key not in os.environ:
            os.environ[key] = value


_load_dotenv(ROOT / ".env")

# Fixed business clock: the seed's 30-day message window ends here and follow-up due dates are
# computed from it, so the demo data never goes stale.
DEFAULT_CRM_CLOCK = "2026-12-14T18:00:00+00:00"


def _env(key: str, default: str):
    return field(default_factory=lambda: os.environ.get(key, default))


@dataclass(frozen=True)
class Settings:
    """Read from the environment when instantiated (not at import), so tests can override it."""

    database_url: str = _env("DATABASE_URL", "postgresql://crm:crm@localhost:5434/crm")
    admin_password: str = _env("ADMIN_PASSWORD", "change-me")
    lead_budget_usd: float = field(default_factory=lambda: float(os.environ.get("LEAD_BUDGET_USD", "0.25")))
    lead_token_budget: int = field(default_factory=lambda: int(os.environ.get("LEAD_TOKEN_BUDGET", "210000")))
    daily_token_budget: int = field(default_factory=lambda: int(os.environ.get("DAILY_TOKEN_BUDGET", "20000000")))
    agents_dir: Path = ROOT / "agents"
    rules_path: Path = ROOT / "approval_rules.yaml"
    data_dir: Path = ROOT / "data"
    crm_clock: datetime = field(default_factory=lambda: datetime.fromisoformat(
        os.environ.get("CRM_CLOCK", DEFAULT_CRM_CLOCK)))


settings = Settings()


# Claude Code CLI settings the runner forwards to the CLI when they are set (cost/behaviour tuning, plan §21).
# An explicit list, so nothing else from the environment changes how the agents run.
CLI_TUNING_ENV = ("FORCE_PROMPT_CACHING_5M", "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES")
# M4 cost cut: 5-minute cache writes ($2.50/M) instead of the CLI's 1-hour TTL ($4/M). Set =0 to turn off.
CLI_TUNING_DEFAULTS: dict[str, str] = {"FORCE_PROMPT_CACHING_5M": "1"}


def cli_tuning_env() -> dict[str, str]:
    out = dict(CLI_TUNING_DEFAULTS)
    out.update({k: os.environ[k] for k in CLI_TUNING_ENV if os.environ.get(k)})
    return {k: v for k, v in out.items() if v not in ("", "0")}


def claude_auth_env() -> dict[str, str]:
    """Environment passed to the Claude Code CLI. The API key wins; the subscription token is a fallback."""
    if key := os.environ.get("ANTHROPIC_API_KEY"):
        return {"ANTHROPIC_API_KEY": key}
    if token := os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return {"CLAUDE_CODE_OAUTH_TOKEN": token}
    return {}
