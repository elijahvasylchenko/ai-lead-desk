"""ICP scoring table (app/icp.py): the function the ground truth is computed with."""

from __future__ import annotations

import pytest

from app import icp
from app.icp import Attrs, score


def A(**kw) -> Attrs:
    base = dict(industry="saas", employees=40, need="automation", budget_amount=12000, timeline="1-3m")
    base.update(kw)
    return Attrs(**base)


def test_file_is_consistent():
    cfg = icp.load()
    assert set(cfg["services"]) == {"website_redesign", "automation", "retainer"}
    assert set(cfg["followup_cadence"]) == {"hot", "warm", "cold", "disqualified"}
    assert all(len(v) <= 3 for v in cfg["followup_cadence"].values())
    assert set(cfg["rules"]["icp.timeline"]["points"]) == set(icp.TIMELINES)
    # the maximum possible score for a non-customer is exactly 100
    r = cfg["rules"]
    top = (max(r["icp.industry"]["points"].values()) + max(r["icp.size"]["points"].values())
           + max(r["icp.budget"]["points"].values()) + max(r["icp.timeline"]["points"].values())
           + r["icp.service"]["points"]["fit"])
    assert top == 100


def test_hot_warm_cold_thresholds():
    assert score(A(budget_amount=12000, timeline="<1m")).score == 100   # 25+20+30+15+10
    assert score(A()).bucket == "hot"                                    # 25+20+30+10+10 = 95
    warm = score(A(budget_amount=None, timeline="unknown"))              # 25+20+10+5+10 = 70
    assert (warm.score, warm.bucket) == (70, "warm")
    cold = score(A(industry="restaurant", employees=None, budget_amount=None, timeline="3m+"))  # 0+10+10+5+10
    assert (cold.score, cold.bucket) == (35, "cold")
    edge = score(A(industry=None, employees=None, budget_amount=6000, timeline="1-3m"))  # 10+10+20+10+10 = 60
    assert (edge.score, edge.bucket) == (60, "warm")


def test_customer_bonus_is_capped():
    s = score(A(budget_amount=12000, timeline="<1m", is_customer=True))
    assert s.score == 100 and ("icp.customer", 10, "existing customer") in s.reasons


@pytest.mark.parametrize("kw, flag", [
    (dict(budget_amount=3000), "icp.red_flag.budget_below_floor"),
    (dict(need="retainer", budget_amount=900, budget_period="month"), "icp.red_flag.budget_below_floor"),
    (dict(need="other"), "icp.red_flag.unrelated_service"),
    (dict(red_flags=("icp.red_flag.student",)), "icp.red_flag.student"),
])
def test_red_flags_disqualify(kw, flag):
    s = score(A(**kw))
    assert s.bucket == "disqualified" and flag in s.red_flags


def test_unknown_red_flag_raises():
    with pytest.raises(ValueError):
        score(A(red_flags=("icp.red_flag.made_up",)))


def test_currency_conversion():
    # $5,000 is €4,600: below the €5,000 project floor
    assert score(A(budget_amount=5000, budget_currency="USD")).bucket == "disqualified"
    # £1,500/month is €1,755: at the retainer floor, not strong
    assert icp.budget_level(A(need="retainer", budget_amount=1500, budget_currency="GBP", budget_period="month")) == "at_floor"
    assert icp.budget_level(A(budget_amount=10000)) == "strong"     # exactly 2x the floor
    assert icp.budget_level(A(budget_amount=None)) == "unknown"


def test_every_reason_cites_a_rule_id():
    cfg = icp.load()
    for rule, _, _ in score(A()).reasons:
        assert rule in cfg["rules"]
