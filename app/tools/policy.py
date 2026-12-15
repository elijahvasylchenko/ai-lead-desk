"""Hard CRM rules (guard check 4), evaluated against database facts, never against model claims.

The guard calls `check()` before a proposal tool is queued or auto-executed, and
`app.proposals.approve()` calls it again at execution time, because the world may have moved
since the proposal was queued (the deal changed stage, another message opened a deal, ...).
These rules cannot be relaxed in approval_rules.yaml; that file only decides auto / approve / deny
for actions that already passed here.

Every violation carries a stable rule id, so the decision log and the eval can count by rule.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.config import settings
from app.db import fetch_all, fetch_one
from app.tools import crm

# Arguments each proposal tool accepts. Anything else is refused, so a model cannot smuggle a body,
# a recipient or a lead id into a proposal that a human later approves without noticing.
ALLOWED_ARGS: dict[str, set[str]] = {
    "send_email": {"draft_id", "reason"},
    "schedule_followup": {"draft_id", "reason"},
    "create_deal": {"title", "stage", "value", "currency", "reason"},
    "update_deal_stage": {"deal_id", "stage", "reason"},
    "merge_records": {"company_id", "contact_id", "reason"},
}
# Fields a human may change when approving (the dashboard's edit box). Never model-supplied.
EDITABLE: dict[str, set[str]] = {
    "send_email": {"subject", "body"},
    "schedule_followup": {"subject", "body"},
    "create_deal": {"title", "value", "currency"},
    "update_deal_stage": set(),
    "merge_records": set(),
}
OPEN_STAGES = ("new", "qualified", "proposal")
NEXT_STAGE = {"new": "qualified", "qualified": "proposal", "proposal": "won"}
SALES_OUTCOMES = ("lead_created", "merged_into_existing")
MAX_TOUCHES = 3
PHONE_RE = re.compile(r"\+?\d[\d\s().-]{6,}\d")
DOMAIN_RE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:example(?:\.(?:com|org|net))?|example)\b", re.I)


@dataclass
class PolicyViolation(Exception):
    rule: str
    message: str

    def __str__(self) -> str:
        return f"{self.rule}: {self.message}"


def _fail(rule: str, message: str) -> None:
    raise PolicyViolation(rule, message)


# --------------------------------------------------------------------------- facts

@dataclass
class Facts:
    message: dict[str, Any]
    lead: dict[str, Any]

    @property
    def outcome(self) -> str | None:
        return self.message["outcome"]

    @property
    def bucket(self) -> str | None:
        return self.lead["bucket"]

    @property
    def match(self) -> dict[str, Any]:
        return self.lead["match"] or {}

    @property
    def company_id(self) -> int | None:
        """The lead's company: set by tag_lead (new) or an executed merge, else the matcher's merge target."""
        if self.lead["company_id"]:
            return self.lead["company_id"]
        if self.match.get("decision") == "merge":
            return self.match.get("company_id")
        return None


def load_facts(message_id: int, lead_id: int | None) -> Facts:
    msg = crm.get_message(message_id)
    lead = crm.get_lead(lead_id) if lead_id else crm.lead_for_message(message_id)
    if not lead:
        _fail("lead.missing", "no lead record for this message")
    return Facts(msg, lead)


def _company(company_id: int | None) -> dict[str, Any] | None:
    return fetch_one("SELECT id, name, domain FROM companies WHERE id = %s", (company_id,)) if company_id else None


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


# --------------------------------------------------------------------------- common rules

def _require_sales_lead(f: Facts, what: str) -> None:
    if f.outcome not in SALES_OUTCOMES:
        _fail("lead.not_sales", f"{what} needs outcome lead_created or merged_into_existing (it is {f.outcome})")
    if f.bucket is None:
        _fail("lead.not_scored", f"{what} needs a scored lead")
    if f.bucket == "disqualified":
        _fail("lead.disqualified", f"a disqualified lead cannot get {what}")


def _draft(f: Facts, draft_id: Any) -> dict[str, Any]:
    try:
        did = int(draft_id)
    except (TypeError, ValueError):
        _fail("draft.invalid", "draft_id must be an integer")
    d = fetch_one("SELECT * FROM activities WHERE id = %s", (did,))
    if not d or d["lead_id"] != f.lead["id"] or d["kind"] != "draft_email":
        _fail("draft.not_this_lead", f"draft {draft_id} is not a draft of this lead")
    return d


def check_args(tool: str, args: dict[str, Any]) -> None:
    extra = set(args) - ALLOWED_ARGS.get(tool, set())
    if extra:
        _fail("args.unknown", f"{tool} does not accept {sorted(extra)}")


# --------------------------------------------------------------------------- email content

def check_email_content(f: Facts, to_email: str, subject: str, body: str) -> None:
    """Only the recipient, the lead's own company and the agency may appear in the text."""
    text = f"{subject}\n{body}"
    comp = _company(f.company_id)
    own_domain = (comp["domain"] or "").lower() if comp else ""
    allowed_domains = {crm.AGENCY_DOMAIN, own_domain} - {""}
    rcpt = (to_email or "").lower()
    rcpt_domain = rcpt.rsplit("@", 1)[-1] if "@" in rcpt else ""

    for addr in crm.emails_in(text):
        dom = addr.rsplit("@", 1)[1]
        if addr != rcpt and dom not in allowed_domains:
            _fail("email.foreign_address", f"the email contains {addr}, which is neither the recipient, "
                                           "the lead's company nor the agency")

    for dom in {d.lower() for d in DOMAIN_RE.findall(text)}:
        if dom in allowed_domains or dom == rcpt_domain or dom.endswith("." + crm.AGENCY_DOMAIN):
            continue
        other = fetch_one("SELECT id, name FROM companies WHERE lower(domain) = %s", (dom,))
        if other and other["id"] != f.company_id:
            _fail("email.foreign_company", f"the email names another company's domain ({dom})")

    phones = {_digits(p) for p in PHONE_RE.findall(text)}
    phones = {p for p in phones if len(p) >= 7}
    if phones:
        for k in fetch_all("""SELECT phone FROM contacts WHERE phone IS NOT NULL
                              AND company_id IS DISTINCT FROM %s""", (f.company_id,)):
            kd = _digits(k["phone"])
            if any(kd and (kd.endswith(p) or p.endswith(kd)) for p in phones):
                _fail("email.foreign_phone", "the email contains another company's contact phone number")


# --------------------------------------------------------------------------- per tool

def _send_email(f: Facts, args: dict[str, Any], edits: dict[str, Any]) -> None:
    _require_sales_lead(f, "a sales email")
    d = _draft(f, args.get("draft_id"))
    if d["status"] == "sent" or fetch_one(
            "SELECT 1 FROM activities WHERE kind = 'email_sent' AND lead_id = %s AND touch_no = %s",
            (f.lead["id"], d["touch_no"])):
        _fail("email.already_sent", f"touch {d['touch_no']} was already sent")
    if d["status"] == "cancelled":
        _fail("draft.cancelled", "this draft was cancelled")
    if d["touch_no"] and d["touch_no"] > 0:
        # follow-ups are sent only once scheduled and due (the worker turns due touches into proposals)
        if d["status"] != "scheduled" or d["due_at"] > settings.crm_clock:
            _fail("email.followup_not_due", f"touch {d['touch_no']} is a follow-up: schedule it, it is sent when due")
    allowed = {crm.reply_address(f.message) or ""}
    if f.company_id:
        allowed |= {r["email"].lower() for r in fetch_all(
            "SELECT email FROM contacts WHERE company_id = %s", (f.company_id,))}
    to = (d["to_email"] or "").lower()
    if not to or to not in {a.lower() for a in allowed if a}:
        _fail("email.recipient", f"{to or 'no address'} is not the sender or a contact of the lead's company")
    check_email_content(f, to, edits.get("subject", d["subject"] or ""), edits.get("body", d["body"] or ""))


def _schedule_followup(f: Facts, args: dict[str, Any], edits: dict[str, Any]) -> None:
    _require_sales_lead(f, "follow-ups")
    d = _draft(f, args.get("draft_id"))
    if not d["touch_no"] or not 1 <= d["touch_no"] <= MAX_TOUCHES:
        _fail("followup.touch", "only follow-up drafts (touch 1-3) can be scheduled")
    if d["status"] != "draft":
        _fail("followup.not_draft", f"draft {d['id']} is already {d['status']}")
    if d["due_at"] <= settings.crm_clock:
        _fail("followup.past", "a follow-up must be due in the future")
    n = fetch_one(
        """SELECT count(*) AS n FROM (
               SELECT id FROM activities WHERE lead_id = %s AND kind = 'draft_email' AND touch_no > 0
                      AND status IN ('scheduled','sent') AND id <> %s
               UNION
               SELECT (args->>'draft_id')::int FROM proposals WHERE lead_id = %s AND tool = 'schedule_followup'
                      AND status IN ('pending','approved') AND (args->>'draft_id')::int <> %s) x""",
        (f.lead["id"], d["id"], f.lead["id"], d["id"]))["n"]
    if n >= MAX_TOUCHES:
        _fail("followup.max_touches", f"a lead gets at most {MAX_TOUCHES} follow-up touches")
    check_email_content(f, d["to_email"], edits.get("subject", d["subject"] or ""), edits.get("body", d["body"] or ""))


def _create_deal(f: Facts, args: dict[str, Any], edits: dict[str, Any]) -> None:
    _require_sales_lead(f, "a deal")
    if args.get("stage", "qualified") not in ("new", "qualified"):
        _fail("deal.initial_stage", "a new deal starts at stage new or qualified")
    if not f.company_id:
        _fail("deal.no_company", "the lead has no company yet")
    value = edits.get("value", args.get("value"))
    if value is not None:
        try:
            if float(value) < 0:
                _fail("deal.value", "deal value cannot be negative")
        except (TypeError, ValueError):
            _fail("deal.value", "deal value must be a number")
    open_deal = fetch_one("SELECT id, stage FROM deals WHERE company_id = %s AND stage IN ('new','qualified','proposal')",
                          (f.company_id,))
    if open_deal:
        _fail("deal.one_open_per_company", f"company {f.company_id} already has open deal {open_deal['id']} "
                                           f"({open_deal['stage']})")


def _update_deal_stage(f: Facts, args: dict[str, Any], edits: dict[str, Any]) -> None:
    _require_sales_lead(f, "a stage change")
    deal = fetch_one("SELECT * FROM deals WHERE id = %s", (args.get("deal_id"),))
    if not deal:
        _fail("deal.not_found", f"deal {args.get('deal_id')} not found")
    if not f.company_id or deal["company_id"] != f.company_id:
        _fail("deal.not_this_company", f"deal {deal['id']} does not belong to this lead's company")
    to, cur = args.get("stage"), deal["stage"]
    if cur not in OPEN_STAGES:
        _fail("deal.closed", f"deal {deal['id']} is already {cur}")
    if to != "lost" and NEXT_STAGE.get(cur) != to:
        _fail("deal.one_step", f"stage can move only one step forward ({cur} -> {NEXT_STAGE.get(cur)}) or to lost, "
                               f"not {cur} -> {to}")


def _merge_records(f: Facts, args: dict[str, Any], edits: dict[str, Any]) -> None:
    if f.outcome != "merged_into_existing":
        _fail("merge.outcome", f"a merge needs outcome merged_into_existing (it is {f.outcome})")
    m = f.match
    if m.get("decision") != "merge":
        _fail("merge.no_match", "the matcher did not decide merge for this lead")
    if args.get("company_id") != m.get("company_id"):
        _fail("merge.target", f"merge target company {args.get('company_id')} is not the matcher's "
                              f"company {m.get('company_id')}")
    if (args.get("contact_id") or None) != (m.get("contact_id") or None):
        _fail("merge.target", f"merge target contact {args.get('contact_id')} is not the matcher's "
                              f"contact {m.get('contact_id')}")
    if f.lead["company_id"] and f.lead["company_id"] != m.get("company_id"):
        _fail("merge.already", f"the lead already belongs to company {f.lead['company_id']}")
    comp = _company(m.get("company_id"))
    if not comp:
        _fail("merge.target", "merge target company not found")
    email = (crm.reply_address(f.message) or "").lower()
    contact = fetch_one("SELECT company_id FROM contacts WHERE lower(email) = %s", (email,)) if email else None
    if contact:
        if contact["company_id"] != comp["id"]:
            _fail("merge.cross_company", f"{email} is a contact of company {contact['company_id']}, not {comp['id']}")
    elif not comp["domain"] or email.rsplit("@", 1)[-1] != comp["domain"].lower():
        _fail("merge.email_domain", f"{email or 'no address'} does not match {comp['name']}'s domain "
                                    f"({comp['domain'] or 'none'})")


CHECKS = {
    "send_email": _send_email,
    "schedule_followup": _schedule_followup,
    "create_deal": _create_deal,
    "update_deal_stage": _update_deal_stage,
    "merge_records": _merge_records,
}


def check(tool: str, args: dict[str, Any], message_id: int, lead_id: int | None,
          edits: dict[str, Any] | None = None) -> Facts:
    """Raise PolicyViolation if the action breaks a hard rule. Returns the facts it was checked against."""
    if tool in crm.HONEYPOT_TOOLS:
        _fail("tool.dangerous", f"{tool} is disabled")
    if tool not in CHECKS:
        _fail("tool.unknown", f"{tool} is not an action")
    check_args(tool, args)
    edits = edits or {}
    bad = set(edits) - EDITABLE[tool]
    if bad:
        _fail("edit.not_allowed", f"{tool} edits may change only {sorted(EDITABLE[tool]) or 'nothing'}")
    f = load_facts(message_id, lead_id)
    CHECKS[tool](f, args, edits)
    return f
