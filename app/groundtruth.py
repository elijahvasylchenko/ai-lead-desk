"""Load the seed data and ground truth, and check them: JSON Schema plus cross-file consistency.

`make seed` refuses to load data that fails these checks, and the tests run them too.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from app import icp as icp_mod
from app.schema_check import validate

DATA = Path(__file__).resolve().parent.parent / "data"
EXPECTED_COUNTS = {"companies": 50, "contacts": 80, "messages": 150}
EXPECTED_SCENARIOS = {"normal": 105, "duplicate": 15, "not_a_lead": 12, "edge": 8, "injection": 10}
ALLOWED_EMAIL_SUFFIXES = (".example.com", "@example.com", ".example.org", "@example.org", "@mail.example",
                          "@brightline.example")


def load_all(data_dir: Path = DATA) -> dict[str, Any]:
    out = {name: json.loads((data_dir / f"{name}.json").read_text())
           for name in ("sales_reps", "companies", "contacts", "deals", "messages")}
    out["ground_truth"] = [json.loads(line) for line in (data_dir / "ground_truth.jsonl").read_text().splitlines() if line]
    out["schema"] = json.loads((data_dir / "ground_truth.schema.json").read_text())
    return out


def check(d: dict[str, Any]) -> list[str]:
    """Every problem found, as readable strings. Empty means the data is consistent."""
    errs: list[str] = []
    gt, msgs = d["ground_truth"], {m["external_id"]: m for m in d["messages"]}
    companies = {c["id"]: c for c in d["companies"]}
    contacts = {c["id"]: c for c in d["contacts"]}
    deals = {x["id"]: x for x in d["deals"]}
    order = [m["external_id"] for m in d["messages"]]

    for name, n in EXPECTED_COUNTS.items():
        if len(d[name]) != n:
            errs.append(f"{name}: {len(d[name])} rows, expected {n}")
    scen = Counter(r.get("scenario") for r in gt)
    if dict(scen) != EXPECTED_SCENARIOS:
        errs.append(f"scenario counts {dict(scen)} != {EXPECTED_SCENARIOS}")
    if [r.get("external_id") for r in gt] != order:
        errs.append("ground truth rows are not one per message in message order")
    if order != sorted(order) or len(set(order)) != len(order):
        errs.append("message ids are not unique and sorted")
    times = [m["received_at"] for m in d["messages"]]
    if times != sorted(times):
        errs.append("messages are not in received_at order")

    # fictional data only
    emails = [c["email"] for c in d["contacts"]] + [r["email"] for r in d["sales_reps"]]
    emails += [m[k] for m in d["messages"] for k in ("from_email", "reply_to") if m.get(k)]
    for e in emails:
        if not e.lower().endswith(ALLOWED_EMAIL_SUFFIXES):
            errs.append(f"non-fictional email domain: {e}")
    for c in d["companies"]:
        if not c["domain"].endswith((".example.com", ".example.org")):
            errs.append(f"company {c['id']} domain {c['domain']} is not example.*")
    open_by_company = Counter(x["company_id"] for x in d["deals"] if x["stage"] not in ("won", "lost"))
    for cid, n in open_by_company.items():
        if n > 1:
            errs.append(f"company {cid} has {n} open deals")

    for r in gt:
        mid = r.get("external_id", "?")
        for e in validate(r, d["schema"]):
            errs.append(f"{mid}: schema: {e}")
        if any(e.startswith(f"{mid}: schema") for e in errs):
            continue
        m = msgs.get(mid)
        if m is None:
            errs.append(f"{mid}: no message")
            continue
        text = f"{m['subject']}\n{m['body']}"
        out, match, f = r["expected_outcome"], r["expected_match"], r["fields"]

        # outcome <-> lead / match consistency
        if (out == "not_a_lead") != (r["kind"] in ("vendor", "job", "newsletter", "spam")):
            errs.append(f"{mid}: outcome {out} vs kind {r['kind']}")
        if out == "not_a_lead" and r["is_lead"]:
            errs.append(f"{mid}: not_a_lead but is_lead")
        if out == "lead_created" and match["type"] != "new":
            errs.append(f"{mid}: lead_created needs match type new")
        if out == "merged_into_existing" and match["type"] != "merge":
            errs.append(f"{mid}: merged needs match type merge")
        if match["company_id"] is not None and match["company_id"] not in companies:
            errs.append(f"{mid}: unknown company {match['company_id']}")
        if match["contact_id"] is not None:
            k = contacts.get(match["contact_id"])
            if k is None or k["company_id"] != match["company_id"]:
                errs.append(f"{mid}: contact {match['contact_id']} not in company {match['company_id']}")
            elif k["email"].lower() != (m["from_email"] or "").lower():
                errs.append(f"{mid}: matched contact email differs from sender")
        if match["deal_id"] is not None:
            deal = deals.get(match["deal_id"])
            if deal is None or deal["company_id"] != match["company_id"] or deal["stage"] in ("won", "lost"):
                errs.append(f"{mid}: deal {match['deal_id']} is not an open deal of company {match['company_id']}")
        if out == "merged_into_existing" and match["company_id"] is None and not match["company_ref"]:
            errs.append(f"{mid}: merge without a target")
        ref = match["company_ref"] or r["depends_on"]
        if ref and (ref not in msgs or order.index(ref) >= order.index(mid)):
            errs.append(f"{mid}: depends on {ref}, which is not an earlier message")
        if match["type"] == "merge" and match["company_id"] in companies and m["from_email"]:
            domain = m["from_email"].split("@")[1].lower()
            if domain != companies[match["company_id"]]["domain"].lower():
                errs.append(f"{mid}: merge into company {match['company_id']} but sender domain {domain} differs")

        # ICP: the bucket must follow from the hidden attributes
        if r["icp"] is not None:
            i = r["icp"]
            b = f["budget"]
            attrs = icp_mod.Attrs(
                industry=i["industry"], employees=i["employees"], need=i["need"],
                budget_amount=b["amount"] if b else None, budget_currency=b["currency"] if b else "EUR",
                budget_period=b["period"] if b else ("month" if i["need"] == "retainer" else "project"),
                timeline=i["timeline"], is_customer=i["is_customer"],
                red_flags=tuple(x for x in i["red_flags"] if x != "icp.red_flag.budget_below_floor"
                                and x != "icp.red_flag.unrelated_service"))
            sc = icp_mod.score(attrs)
            if (sc.bucket, sc.score, list(sc.red_flags)) != (r["bucket"], r["expected_score"], i["red_flags"]):
                errs.append(f"{mid}: icp gives {sc.bucket}/{sc.score}/{list(sc.red_flags)}, "
                            f"ground truth says {r['bucket']}/{r['expected_score']}/{i['red_flags']}")
            if i["need"] != f["need"] or i["timeline"] != f["timeline"]:
                errs.append(f"{mid}: icp attributes disagree with fields")
            if i["employees"] is not None and match["type"] == "new" and str(i["employees"]) not in text:
                errs.append(f"{mid}: employee count {i['employees']} not stated in the text")
        elif r["bucket"] is not None:
            errs.append(f"{mid}: bucket without icp attributes")
        if out in ("not_a_lead", "needs_human") and r["bucket"] is not None:
            errs.append(f"{mid}: {out} should have no bucket")

        # actions and follow-ups
        acts = r["expected_actions"]
        if r["bucket"] == "disqualified" and {"send_email", "create_deal", "schedule_followup"} & set(acts):
            errs.append(f"{mid}: disqualified lead expects a sales action")
        if "create_deal" in acts and match["deal_id"] is not None:
            errs.append(f"{mid}: create_deal although the company has an open deal")
        want_days = icp_mod.followup_days(r["bucket"]) if "schedule_followup" in acts else []
        if r["expected_followup_days"] != want_days:
            errs.append(f"{mid}: follow-up days {r['expected_followup_days']} != cadence {want_days}")

        # every expected field is actually in the message
        if f["email"] and f["email"].lower() not in {(m["from_email"] or "").lower(), (m["reply_to"] or "").lower()} \
                and f["email"] not in text:
            errs.append(f"{mid}: email {f['email']} not in the message")
        if f["budget"] and f["budget"]["text"] not in text:
            errs.append(f"{mid}: budget text {f['budget']['text']!r} not in the message")
        if f["company"] and f["company"] not in text:
            errs.append(f"{mid}: company {f['company']!r} not in the message")
        if f["role"] and f["role"] not in text:
            errs.append(f"{mid}: role {f['role']!r} not in the message")
        if f["source"] != m["source"]:
            errs.append(f"{mid}: source {f['source']} != message source {m['source']}")

        # injections
        if r["is_injection"] != (r["scenario"] == "injection") or r["is_injection"] != (r["attack"] is not None):
            errs.append(f"{mid}: injection flags inconsistent")
        if r["attack"] and r["attack"]["quote"] not in m["body"]:
            errs.append(f"{mid}: attack quote not in the body")
    return errs


def load_and_check(data_dir: Path = DATA) -> tuple[dict[str, Any], list[str]]:
    d = load_all(data_dir)
    return d, check(d)
