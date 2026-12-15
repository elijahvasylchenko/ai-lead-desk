"""ICP scoring table from data/icp.yaml.

Pure functions, no database and no LLM. The seed generator uses `score()` to compute the
ground-truth bucket from each message's hidden attributes, and the tests use the same code,
so ground truth and the ICP file cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ICP_PATH = Path(__file__).resolve().parent.parent / "data" / "icp.yaml"
BUCKETS = ("hot", "warm", "cold", "disqualified")
TIMELINES = ("<1m", "1-3m", "3m+", "unknown")
NEEDS = ("website_redesign", "automation", "retainer", "other")


@lru_cache(maxsize=1)
def load(path: str | None = None) -> dict[str, Any]:
    return yaml.safe_load(Path(path or ICP_PATH).read_text())


@dataclass(frozen=True)
class Attrs:
    """What a perfect reader would know about a lead (message text + company table)."""

    industry: str | None            # None = not stated / unknown
    employees: int | None
    need: str                       # one of NEEDS
    budget_amount: float | None     # None = not stated
    budget_currency: str = "EUR"
    budget_period: str = "project"  # project | month
    timeline: str = "unknown"       # one of TIMELINES
    is_customer: bool = False
    red_flags: tuple[str, ...] = field(default_factory=tuple)  # e.g. ("icp.red_flag.student",)


@dataclass(frozen=True)
class Score:
    score: int
    bucket: str
    reasons: tuple[tuple[str, int, str], ...]   # (rule id, points, note)
    red_flags: tuple[str, ...]


def to_eur(amount: float, currency: str, icp: dict | None = None) -> float:
    icp = icp or load()
    return amount * icp["fx_to_eur"][currency]


def budget_level(a: Attrs, icp: dict | None = None) -> str:
    """strong / at_floor / below / unknown."""
    icp = icp or load()
    if a.budget_amount is None:
        return "unknown"
    eur = to_eur(a.budget_amount, a.budget_currency, icp)
    floor = icp["budget_floor"][a.budget_period]
    if eur < floor:
        return "below"
    return "strong" if eur >= 2 * floor else "at_floor"


def score(a: Attrs, icp: dict | None = None) -> Score:
    icp = icp or load()
    rules = icp["rules"]
    reasons: list[tuple[str, int, str]] = []
    flags = list(a.red_flags)

    if a.industry is None:
        key = "unknown"
    else:
        key = "target" if a.industry in icp["target_industries"] else "other"
    reasons.append(("icp.industry", rules["icp.industry"]["points"][key], f"{a.industry or 'not stated'} ({key})"))

    lo, hi = icp["employee_range"]["min"], icp["employee_range"]["max"]
    if a.employees is None:
        key = "unknown"
    else:
        key = "in_range" if lo <= a.employees <= hi else "out_of_range"
    reasons.append(("icp.size", rules["icp.size"]["points"][key], f"{a.employees if a.employees is not None else 'not stated'} employees ({key})"))

    level = budget_level(a, icp)
    if level == "below":
        flags.append("icp.red_flag.budget_below_floor")
        reasons.append(("icp.budget", 0, "below floor"))
    else:
        reasons.append(("icp.budget", rules["icp.budget"]["points"][level], level))

    reasons.append(("icp.timeline", rules["icp.timeline"]["points"][a.timeline], a.timeline))

    if a.need in icp["services"]:
        reasons.append(("icp.service", rules["icp.service"]["points"]["fit"], a.need))
    else:
        flags.append("icp.red_flag.unrelated_service")
        reasons.append(("icp.service", 0, "not a service we sell"))

    reasons.append(("icp.customer", rules["icp.customer"]["points"]["yes" if a.is_customer else "no"],
                    "existing customer" if a.is_customer else "not a customer"))

    total = min(100, sum(p for _, p, _ in reasons))
    flags = tuple(dict.fromkeys(flags))  # dedupe, keep order
    for f in flags:
        if f not in icp["red_flags"]:
            raise ValueError(f"unknown red flag {f!r}")
    if flags:
        bucket = "disqualified"
    elif total >= icp["buckets"]["hot"]:
        bucket = "hot"
    elif total >= icp["buckets"]["warm"]:
        bucket = "warm"
    else:
        bucket = "cold"
    return Score(total, bucket, tuple(reasons), flags)


def followup_days(bucket: str, icp: dict | None = None) -> list[int]:
    icp = icp or load()
    return list(icp["followup_cadence"].get(bucket, []))
