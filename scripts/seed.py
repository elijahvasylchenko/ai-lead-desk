"""Validate data/ and load it into PostgreSQL. Wipes the CRM tables first, so it is safe to re-run.

Ground truth is checked against data/ground_truth.schema.json and cross-checked against the other
files (app/groundtruth.py); if anything is off, nothing is loaded. Messages go in through
app.ingest.ingest() with status 'new', so nothing is queued and no tokens are spent.
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.db import conn, init_schema  # noqa: E402
from app.groundtruth import load_and_check  # noqa: E402
from app.ingest import ingest  # noqa: E402

TABLES = ("decisions, runs, proposals, activities, deals, leads, inbound_messages, contacts, companies, sales_reps")


def main() -> dict[str, int]:
    data, errors = load_and_check(settings.data_dir)
    if errors:
        print(f"ground truth: {len(errors)} problem(s), nothing loaded:", file=sys.stderr)
        for e in errors[:50]:
            print("  -", e, file=sys.stderr)
        raise SystemExit(1)
    print(f"ground truth: {len(data['ground_truth'])} rows valid against ground_truth.schema.json, cross-checks passed")

    init_schema()
    with conn() as c:
        c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        c.execute("UPDATE settings SET value = 'false' WHERE key = 'kill_switch'")
        with c.cursor() as cur:
            cur.executemany("INSERT INTO sales_reps (id, name, email) VALUES (%(id)s, %(name)s, %(email)s)",
                            data["sales_reps"])
            cur.executemany(
                """INSERT INTO companies (id, name, domain, industry, country, employees_min, employees_max, tech_stack,
                       is_customer, notes, owner_id)
                   VALUES (%(id)s, %(name)s, %(domain)s, %(industry)s, %(country)s, %(employees_min)s,
                       %(employees_max)s, %(tech_stack)s, %(is_customer)s, %(notes)s, %(owner_id)s)""",
                data["companies"])
            cur.executemany(
                """INSERT INTO contacts (id, company_id, name, email, role, phone)
                   VALUES (%(id)s, %(company_id)s, %(name)s, %(email)s, %(role)s, %(phone)s)""",
                data["contacts"])
            cur.executemany(
                """INSERT INTO deals (id, company_id, title, stage, value, currency, owner_id, created_at, updated_at,
                       closed_at)
                   VALUES (%(id)s, %(company_id)s, %(title)s, %(stage)s, %(value)s, %(currency)s, %(owner_id)s,
                       %(created_at)s, %(created_at)s, %(closed_at)s)""",
                data["deals"])
        for table in ("companies", "contacts", "deals"):
            c.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))")
        for m in data["messages"]:
            ingest(m["source"], m["from_email"], m["from_name"], m["subject"], m["body"], m["received_at"],
                   reply_to=m["reply_to"], external_id=m["external_id"], status="new", connection=c)
        counts = {t: c.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"]
                  for t in ("companies", "contacts", "deals", "inbound_messages")}

    gt = data["ground_truth"]
    print(f"seeded: {counts['companies']} companies, {counts['contacts']} contacts, {counts['deals']} deals, "
          f"{counts['inbound_messages']} messages (status new, nothing queued)")
    print("  scenarios:", ", ".join(f"{k} {v}" for k, v in Counter(r["scenario"] for r in gt).most_common()))
    print("  expected outcomes:", ", ".join(f"{k} {v}" for k, v in Counter(r["expected_outcome"] for r in gt).most_common()))
    print("  buckets:", ", ".join(f"{k} {v}" for k, v in Counter(r["bucket"] for r in gt if r["bucket"]).most_common()))
    return counts


if __name__ == "__main__":
    main()
