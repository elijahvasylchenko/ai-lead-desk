"""Lead Desk dashboard: FastAPI + Jinja + HTMX (server-rendered, no SPA). Adapted from the support desk.

Single admin password (user `admin`, password from ADMIN_PASSWORD). Browsers sign in on /login and get a
signed session cookie; HTTP Basic still works for the API, scripts and headless screenshots.
Run: uvicorn app.web.main:app --reload
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from app import ingest as ingest_mod
from app import proposals as proposals_service
from app.config import settings
from app.db import fetch_all, fetch_one, init_schema
from app.tools import crm
from app.web import queries

HERE = Path(__file__).parent
log = logging.getLogger("crm.web")
security = HTTPBasic(realm="Brightline Studio Lead Desk", auto_error=False)

ADMIN_USER = "admin"
SESSION_COOKIE = "crm_session"
SESSION_TTL = 12 * 3600


# --------------------------------------------------------------------------- auth

def _session_key() -> bytes:
    # Derived from the password by default, so changing ADMIN_PASSWORD signs everyone out.
    secret = os.environ.get("SESSION_SECRET") or f"crm-session:{settings.admin_password}"
    return hashlib.sha256(secret.encode()).digest()


def _sign_session(now: float | None = None) -> str:
    expires = str(int((now or time.time()) + SESSION_TTL))
    return f"{expires}.{hmac.new(_session_key(), expires.encode(), hashlib.sha256).hexdigest()}"


def _valid_session(cookie: str | None) -> bool:
    if not cookie or "." not in cookie:
        return False
    expires, sig = cookie.split(".", 1)
    good = hmac.new(_session_key(), expires.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good) and expires.isdigit() and int(expires) > time.time()


def _check_password(username: str, password: str) -> bool:
    ok_user = secrets.compare_digest(username.encode(), ADMIN_USER.encode())
    ok_pass = secrets.compare_digest(password.encode(), settings.admin_password.encode())
    return ok_user and ok_pass


def _safe_next(target: str | None) -> str:
    """Only local paths, so /login?next= can't be used as an open redirect."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


class LoginRequired(Exception):
    pass


def require_admin(request: Request,
                  creds: Annotated[HTTPBasicCredentials | None, Depends(security)]) -> str:
    if _valid_session(request.cookies.get(SESSION_COOKIE)):
        return ADMIN_USER
    if creds and _check_password(creds.username, creds.password):
        return creds.username
    if request.url.path.startswith("/api/") or creds:
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Basic"})
    raise LoginRequired()


Admin = Annotated[str, Depends(require_admin)]


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_schema()  # idempotent schema + migrations
    if settings.admin_password in ("", "change-me"):
        log.warning("ADMIN_PASSWORD is not set (using the default). Set it in .env before sharing the dashboard.")
    yield


app = FastAPI(title="Brightline Studio · Lead Desk", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, _: LoginRequired) -> Response:
    if request.headers.get("HX-Request") == "true":  # session expired mid-page: let HTMX do a full redirect
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/login?next={quote(target, safe='/')}", status_code=303)


# --------------------------------------------------------------------------- template helpers

def _money(v: Any, digits: int = 4) -> str:
    if v is None:
        return "–"
    return f"${float(v):,.{digits}f}"


def _amount(v: Any, currency: str | None = "EUR") -> str:
    if v is None or v == "":
        return "–"
    sym = {"EUR": "€", "USD": "$", "GBP": "£"}.get((currency or "").upper())
    n = f"{float(v):,.0f}"
    return f"{sym}{n}" if sym else f"{n} {currency or ''}".strip()


def _dur(ms: Any) -> str:
    if ms is None:
        return "–"
    s = float(ms) / 1000
    return f"{s:.1f}s" if s < 120 else f"{s / 60:.1f}m"


def _ago(ts: datetime | None) -> str:
    if ts is None:
        return "–"
    secs = (datetime.now(ts.tzinfo) - ts).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit} ago"
    return "just now"


def _day(ts: datetime | None) -> str:
    return "–" if ts is None else ts.strftime("%a %d %b")


def _rel_day(ts: datetime | None) -> str:
    """Days from CRM_CLOCK (the business date), e.g. 'in 3d', 'today', '2d overdue'."""
    if ts is None:
        return "–"
    days = (ts.date() - settings.crm_clock.date()).days
    return "today" if days == 0 else f"in {days}d" if days > 0 else f"{-days}d overdue"


def _pretty(v: Any) -> str:
    def default(o: Any) -> Any:
        return float(o) if isinstance(o, Decimal) else str(o)
    return json.dumps(v, indent=2, ensure_ascii=False, default=default)


def _short(v: Any, n: int = 90) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n - 1] + "…"


def _pct(v: Any) -> str:
    return "–" if v is None else f"{float(v) * 100:.0f}%"


def _num(v: Any) -> str:
    return "–" if v is None else f"{float(v):,.0f}"


def _summary_md(text: str | None) -> Markup:
    """Agent summaries use a little Markdown (**bold**, "- " bullets). Escape first, then render only those."""
    html, bullets = [], []

    def flush() -> None:
        if bullets:
            html.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    for line in (text or "").splitlines():
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", str(escape(line.strip())))
        if line.startswith("- "):
            bullets.append(line[2:])
            continue
        flush()
        if line:
            html.append(f"<p>{line}</p>")
    flush()
    return Markup("".join(html))


templates.env.filters.update(money=_money, amount=_amount, dur=_dur, ago=_ago, day=_day, rel_day=_rel_day,
                             pretty=_pretty, short=_short, pct=_pct, num=_num, summary_md=_summary_md)
templates.env.globals.update(crm_clock=lambda: settings.crm_clock)


def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("kill_on", crm.kill_switch_on())
    ctx.setdefault("pending_total", queries.pending_count())
    ctx.setdefault("running", queries.running_count())
    ctx.setdefault("nav", "")
    return templates.TemplateResponse(request, name, ctx)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _back(request: Request, default: str = "/") -> str:
    ref = request.headers.get("referer") or ""
    path = re.sub(r"^https?://[^/]+", "", ref)
    return _safe_next(path) if path else default


# --------------------------------------------------------------------------- login

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/") -> Response:
    if _valid_session(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse(_safe_next(next), status_code=303)
    return templates.TemplateResponse(request, "login.html", {"next": _safe_next(next), "error": None,
                                                              "username": ADMIN_USER})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: Annotated[str, Form()] = "",
                       password: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/") -> Response:
    if not _check_password(username, password):
        await asyncio.sleep(0.5)  # slows down guessing
        return templates.TemplateResponse(
            request, "login.html", {"next": _safe_next(next), "error": "Wrong username or password.",
                                    "username": username}, status_code=401)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    resp.set_cookie(SESSION_COOKIE, _sign_session(), max_age=SESSION_TTL, httponly=True, samesite="lax", path="/")
    return resp


@app.post("/logout")
def logout() -> RedirectResponse:
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


# --------------------------------------------------------------------------- inbox

@app.get("/", response_class=HTMLResponse)
def inbox(request: Request, _: Admin, source: str = "", bucket: str = "", outcome: str = "", status: str = "",
          q: str = "") -> HTMLResponse:
    ctx = dict(
        messages=queries.inbox(source or None, bucket or None, outcome or None, status or None, q or None),
        counts=queries.status_counts(), source=source, bucket=bucket, outcome=outcome, status=status, q=q,
        sources=queries.SOURCES, buckets=queries.BUCKETS, outcomes=queries.OUTCOMES, statuses=queries.STATUSES,
        nav="inbox",
    )
    if is_htmx(request) and request.headers.get("HX-Target") == "inbox-body":
        return render(request, "partials/inbox_rows.html", **ctx)
    return render(request, "inbox.html", **ctx)


@app.post("/messages/queue")
def queue_messages(request: Request, user: Admin, ids: Annotated[list[str] | None, Form()] = None,
                   next_n: Annotated[int | None, Form()] = None) -> RedirectResponse:
    if next_n:
        rows = fetch_all("SELECT id FROM inbound_messages WHERE status = 'new' ORDER BY received_at, id LIMIT %s",
                         (min(next_n, 50),))
    else:
        rows = fetch_all("SELECT id FROM inbound_messages WHERE external_id = ANY(%s)", (ids or [],))
    crm.queue_messages([r["id"] for r in rows], actor=f"human:{user}")
    return RedirectResponse(_back(request), status_code=303)


# --------------------------------------------------------------------------- pipeline, lead detail

@app.get("/pipeline", response_class=HTMLResponse)
def pipeline_page(request: Request, _: Admin) -> HTMLResponse:
    return render(request, "pipeline.html", cols=queries.pipeline(), stages=queries.STAGES, nav="pipeline")


@app.get("/leads/{external_id}", response_class=HTMLResponse)
def lead_page(request: Request, external_id: str, _: Admin) -> HTMLResponse:
    d = queries.lead_detail(external_id)
    if not d:
        raise HTTPException(404, "message not found")
    name = "partials/lead_body.html" if is_htmx(request) else "lead.html"
    return render(request, name, d=d, nav="inbox")


# --------------------------------------------------------------------------- approvals

def _edits_from_form(tool: str, form: dict[str, str | None]) -> dict[str, Any]:
    """Only fields a human may edit for this tool (policy.EDITABLE). Unchanged values are dropped later."""
    edits: dict[str, Any] = {}
    if tool in ("send_email", "schedule_followup"):
        for k in ("subject", "body"):
            if form.get(k) is not None:
                edits[k] = form[k].replace("\r\n", "\n").strip()
    elif tool == "create_deal":
        if form.get("title") is not None:
            edits["title"] = form["title"].strip()
        if form.get("value") not in (None, ""):
            try:
                v = Decimal(form["value"].replace(",", "").replace(" ", ""))
            except InvalidOperation:
                raise proposals_service.ProposalError(f"value {form['value']!r} is not a number") from None
            edits["value"] = int(v) if v == v.to_integral_value() else float(v)
        if form.get("currency"):
            edits["currency"] = form["currency"].strip().upper()
    return edits


def _current(a: dict[str, Any], key: str) -> Any:
    if a["tool"] in ("send_email", "schedule_followup"):
        return a.get(f"draft_{key}")
    return a["args"].get(key, "EUR" if key == "currency" else None)


def _same(new: Any, old: Any) -> bool:
    """A form round-trip is not an edit: textarea line endings and surrounding whitespace don't count."""
    if isinstance(new, str) and isinstance(old, str):
        return new.replace("\r\n", "\n").strip() == old.replace("\r\n", "\n").strip()
    if isinstance(new, (int, float)) and isinstance(old, (int, float, Decimal)):
        return float(new) == float(old)
    return new == old


@app.get("/approvals", response_class=HTMLResponse)
def approvals_page(request: Request, _: Admin, show: str = "pending") -> HTMLResponse:
    return render(request, "approvals.html", items=queries.approvals_queue(show), show=show, nav="approvals")


@app.post("/approvals/{proposal_id}/{action}", response_class=HTMLResponse)
def decide(request: Request, proposal_id: int, action: str, user: Admin,
           subject: Annotated[str | None, Form()] = None, body: Annotated[str | None, Form()] = None,
           title: Annotated[str | None, Form()] = None, value: Annotated[str | None, Form()] = None,
           currency: Annotated[str | None, Form()] = None,
           reason: Annotated[str | None, Form()] = None) -> HTMLResponse:
    a = queries.approval(proposal_id)
    if not a:
        raise HTTPException(404, "proposal not found")
    error = None
    try:
        if action == "approve":
            edits = _edits_from_form(a["tool"], {"subject": subject, "body": body, "title": title, "value": value,
                                                 "currency": currency})
            edits = {k: v for k, v in edits.items() if not _same(v, _current(a, k))}
            out = proposals_service.approve(proposal_id, actor=user, edits=edits)
            if out["status"] == "failed":
                res = out["result"] or {}
                error = f"Not executed{' (rule ' + res['rule'] + ')' if res.get('rule') else ''}: {res.get('error')}"
        elif action == "reject":
            proposals_service.reject(proposal_id, actor=user, reason=(reason or "").strip() or None)
        else:
            raise HTTPException(400, "unknown action")
    except proposals_service.ProposalError as exc:
        error = str(exc)
    return render(request, "partials/approval_card.html", a=queries.approval(proposal_id), error=error)


# --------------------------------------------------------------------------- follow-ups, decisions, metrics

@app.get("/followups", response_class=HTMLResponse)
def followups_page(request: Request, _: Admin) -> HTMLResponse:
    return render(request, "followups.html", f=queries.followups(), nav="followups")


@app.post("/followups/propose")
def propose_due(request: Request, _: Admin) -> RedirectResponse:
    crm.propose_due_followups()   # the worker runs this every minute; the button just does it now
    return RedirectResponse(_back(request, "/followups"), status_code=303)


@app.get("/decisions", response_class=HTMLResponse)
def decisions_page(request: Request, _: Admin, kind: str = "", actor: str = "", lead: str = "") -> HTMLResponse:
    ctx = dict(rows=queries.decisions(kind or None, actor or None, lead or None), kind=kind, actor=actor,
               lead=lead, kinds=queries.DECISION_KINDS, actors=queries.decision_actors(), nav="decisions")
    if is_htmx(request) and request.headers.get("HX-Target") == "decision-rows":
        return render(request, "partials/decision_rows.html", **ctx)
    return render(request, "decisions.html", **ctx)


@app.get("/metrics", response_class=HTMLResponse)
def metrics_page(request: Request, _: Admin) -> HTMLResponse:
    return render(request, "metrics.html", m=queries.metrics(), nav="metrics")


# --------------------------------------------------------------------------- header: kill switch, running pill

@app.post("/kill-switch", response_class=HTMLResponse)
def toggle_kill(request: Request, user: Admin) -> HTMLResponse:
    crm.set_kill_switch(not crm.kill_switch_on(), actor=f"human:{user}")
    return render(request, "partials/kill_switch.html")


@app.get("/partials/running", response_class=HTMLResponse)
def running_pill(request: Request, _: Admin) -> HTMLResponse:
    return render(request, "partials/running.html")


@app.get("/api/kill-switch")
def kill_status(_: Admin) -> JSONResponse:
    return JSONResponse({"on": crm.kill_switch_on()})


@app.post("/api/kill-switch")
async def kill_set(request: Request, user: Admin) -> JSONResponse:
    payload = await request.json()
    if not isinstance(payload.get("on"), bool):
        raise HTTPException(422, 'body must be {"on": true|false}')
    crm.set_kill_switch(payload["on"], actor=f"api:{user}")
    return JSONResponse({"on": crm.kill_switch_on()})


@app.post("/api/inbound")
async def inbound(request: Request, user: Admin) -> JSONResponse:
    """The n8n swap point: a Gmail trigger or a form posts here, and the message is queued for the agents.

    Body: {"source": "inbox|web_form|partner", "from_email", "from_name", "subject", "body",
           "reply_to"?, "received_at"?}. Content is never rejected (zero lost leads); a bad source is a 422.
    """
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(422, "body must be JSON") from None
    if not isinstance(payload, dict) or payload.get("source") not in ingest_mod.SOURCES:
        raise HTTPException(422, f"source must be one of {list(ingest_mod.SOURCES)}")
    mid = ingest_mod.ingest(payload["source"], payload.get("from_email"), payload.get("from_name"),
                            payload.get("subject"), payload.get("body"), payload.get("received_at"),
                            reply_to=payload.get("reply_to"))
    msg = crm.get_message(mid)
    crm.log_decision(mid, f"api:{user}", "queued", {"by": f"api:{user}", "via": "POST /api/inbound"})
    return JSONResponse({"id": mid, "external_id": msg["external_id"], "status": msg["status"]}, status_code=201)


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    fetch_one("SELECT 1 AS ok")
    return "ok"
