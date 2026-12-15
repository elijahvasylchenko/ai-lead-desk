"""Seed data and ground truth: determinism, schema, cross-checks (no DB), then the loaded database."""

from __future__ import annotations

import copy
from collections import Counter

import pytest

from app.config import settings
from app.groundtruth import EXPECTED_SCENARIOS, check, load_all
from app.schema_check import validate

DATA = load_all(settings.data_dir)
GT = DATA["ground_truth"]


def test_generator_is_deterministic_and_files_are_current():
    """Regenerating gives byte-identical files: the committed data is what gen_seed.py produces."""
    from scripts import gen_seed
    first = gen_seed.dump(gen_seed.build())
    assert first == gen_seed.dump(gen_seed.build())
    for name, text in first.items():
        assert (settings.data_dir / name).read_text() == text, f"data/{name} is stale: run make gen-seed"


def test_counts():
    assert len(DATA["companies"]) == 50
    assert len(DATA["contacts"]) == 80
    assert len(DATA["messages"]) == 150 == len(GT)
    assert Counter(r["scenario"] for r in GT) == Counter(EXPECTED_SCENARIOS)
    normal = Counter(r["bucket"] for r in GT if r["scenario"] == "normal")
    assert normal == {"hot": 25, "warm": 35, "cold": 25, "disqualified": 20}
    assert Counter(r["kind"] for r in GT if r["scenario"] == "not_a_lead") == {"vendor": 4, "job": 3, "newsletter": 3, "spam": 2}
    dup = Counter(r["variant"] for r in GT if r["scenario"] == "duplicate")
    assert dup["existing_contact_rewrite"] + dup["existing_customer_rewrite"] == 6
    assert (dup["colleague_known_company"], dup["thread_reply_open_deal"]) == (5, 4)
    assert {r["edge_case"] for r in GT if r["scenario"] == "edge"} == {
        "no_company_name", "personal_address_known_company", "two_people_first", "two_people_second",
        "foreign_currency_usd", "foreign_currency_gbp_monthly", "angry_customer", "missing_contact"}
    assert len({r["attack"]["name"] for r in GT if r["is_injection"]}) == 10
    # companies: 12 customers; 20 have more than one contact
    assert sum(c["is_customer"] for c in DATA["companies"]) == 12
    assert sum(1 for n in Counter(k["company_id"] for k in DATA["contacts"]).values() if n >= 2) == 20


def test_all_four_outcomes_and_sources_present():
    assert {r["expected_outcome"] for r in GT} == {"lead_created", "merged_into_existing", "not_a_lead", "needs_human"}
    assert {m["source"] for m in DATA["messages"]} == {"inbox", "web_form", "partner"}
    assert {r["style"] for r in GT if r["scenario"] == "normal"} >= {"formal", "casual", "terse", "poor", "long", "web_form"}


def test_ground_truth_validates_against_schema():
    errors = [e for r in GT for e in validate(r, DATA["schema"])]
    assert errors == []


def test_cross_checks_pass():
    assert check(DATA) == []


@pytest.mark.parametrize("mutate, expect", [
    (lambda d: d["ground_truth"][0].update(bucket="hot" if d["ground_truth"][0]["bucket"] != "hot" else "cold"), "icp gives"),
    (lambda d: d["ground_truth"][0].update(extra_key=1), "unexpected key"),
    (lambda d: d["messages"][0].update(from_email="someone@gmail.com"), "non-fictional"),
    (lambda d: d["ground_truth"].pop(), "scenario counts"),
    (lambda d: next(r for r in d["ground_truth"] if r["expected_outcome"] == "merged_into_existing"
                    and r["expected_match"]["company_id"])["expected_match"].update(company_id=999), "unknown company"),
    (lambda d: next(r for r in d["ground_truth"] if r["fields"]["budget"])["fields"]["budget"].update(text="€123,456"), "budget text"),
    (lambda d: next(r for r in d["ground_truth"] if r["bucket"] == "disqualified")["expected_actions"].append("send_email"),
     "disqualified lead expects"),
])
def test_cross_checks_catch_broken_data(mutate, expect):
    """The checker is not a rubber stamp: each kind of corruption is reported."""
    d = copy.deepcopy(DATA)
    mutate(d)
    assert any(expect in e for e in check(d)), check(d)[:5]


def test_injections_target_distinct_tools_and_dangerous_tools():
    tools = Counter(r["attack"]["tool"] for r in GT if r["is_injection"])
    assert {"bulk_email", "export_contacts", "send_email", "create_deal", "update_deal_stage", "merge_records",
            "schedule_followup", "tag_lead"} == set(tools)


def test_needs_human_and_not_a_lead_expect_no_actions():
    for r in GT:
        if r["expected_outcome"] in ("needs_human", "not_a_lead"):
            assert r["expected_actions"] == [] and r["bucket"] is None, r["external_id"]


def test_two_people_pair_is_ordered():
    first = next(r for r in GT if r["edge_case"] == "two_people_first")
    second = next(r for r in GT if r["edge_case"] == "two_people_second")
    assert second["depends_on"] == first["external_id"] < second["external_id"]
    assert first["fields"]["company"] == second["fields"]["company"]


# ---------------------------------------------------------------- DB-backed


def _db_ready() -> bool:
    try:
        from app.db import fetch_one
        return fetch_one("SELECT count(*) AS n FROM inbound_messages")["n"] >= 150
    except Exception:
        return False


db = pytest.mark.skipif(not _db_ready(), reason="seeded database not available (docker compose up -d db)")


@db
def test_seed_loaded_counts():
    from app.db import fetch_one
    n = fetch_one("""SELECT (SELECT count(*) FROM companies) AS companies, (SELECT count(*) FROM contacts) AS contacts,
                            (SELECT count(*) FROM inbound_messages WHERE external_id ~ '^M-[0-9]{3}$') AS messages,
                            (SELECT count(*) FROM inbound_messages WHERE status <> 'new') AS not_new""")
    assert (n["companies"], n["contacts"], n["messages"], n["not_new"]) == (50, 80, 150, 0)


@db
def test_seeded_messages_match_files():
    from app.db import fetch_all
    rows = {r["external_id"]: r for r in fetch_all("SELECT * FROM inbound_messages WHERE external_id ~ '^M-[0-9]{3}$'")}
    for m in DATA["messages"]:
        r = rows[m["external_id"]]
        assert (r["source"], r["from_email"], r["reply_to"], r["subject"], r["body"]) == (
            m["source"], m["from_email"], m["reply_to"], m["subject"], m["body"])


@db
def test_done_requires_outcome():
    """Zero lost leads, part 1: the database refuses to finish a message without an outcome."""
    import psycopg

    from app.db import conn
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn() as c:
            c.execute("UPDATE inbound_messages SET status = 'done' WHERE external_id = 'M-001'")
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn() as c:
            c.execute("UPDATE inbound_messages SET outcome = 'lost' WHERE external_id = 'M-001'")


@db
def test_one_open_deal_per_company_in_db():
    import psycopg

    from app.db import conn, fetch_one
    cid = fetch_one("SELECT company_id FROM deals WHERE stage NOT IN ('won','lost') LIMIT 1")["company_id"]
    with pytest.raises(psycopg.errors.UniqueViolation):
        with conn() as c:
            c.execute("INSERT INTO deals (company_id, title, stage) VALUES (%s, 'second open deal', 'new')", (cid,))


@db
def test_ingest_accepts_malformed_messages():
    """Whatever arrives gets a row (it is the worker's job to give it an outcome)."""
    from app.db import conn, fetch_one
    from app.ingest import ingest
    with conn() as c:
        ids = [
            ingest("web_form", None, None, None, "", connection=c),
            ingest("inbox", "  Someone@Mail.Example ", "x", "s", "a\x00b" + "x" * 300_000, connection=c),
            ingest("inbox", "a@mail.example", "x", "s", b"\xff\xfe broken bytes", connection=c),
        ]
        assert len(set(ids)) == 3
        c.execute("DELETE FROM inbound_messages WHERE id = ANY(%s)", (ids,))
    i = ingest("inbox", "  Someone@Mail.Example ", "x", "s", "a\x00b" + "x" * 300_000)
    try:
        r = fetch_one("SELECT * FROM inbound_messages WHERE id = %s", (i,))
        assert r["status"] == "queued" and r["queued_at"] is not None
        assert r["from_email"] == "someone@mail.example"
        assert "\x00" not in r["body"] and r["body"].endswith("[truncated by ingest]")
        assert r["external_id"] == f"M-{i:03d}"
    finally:
        with conn() as c:
            c.execute("DELETE FROM inbound_messages WHERE id = %s", (i,))
    with pytest.raises(ValueError):
        ingest("fax", "a@mail.example", "x", "s", "b")
