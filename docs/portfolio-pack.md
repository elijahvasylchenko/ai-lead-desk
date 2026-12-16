# Portfolio data pack: Brightline Studio AI Lead Desk

Every number below comes from a file in this repository or a command run on it, and its source is named. Anything the repo does not measure is marked **not measured**. Nothing is estimated unless it says so, and nothing is rounded up. All data is seeded and fictional: the agency "Brightline Studio" and 50 companies, with email addresses only on `example.*` / `mail.example` domains.

## 1. Eval: the full run

**Source:** [`reports/eval.md`](../reports/eval.md) and [`reports/eval.json`](../reports/eval.json).

| Item | Value |
|---|---|
| Run id | `20261216-122311` (2026-12-16, 12:23 to 20:47 UTC, resumed once after the 5-hour subscription limit) |
| Code | commit `a827ec4` plus the M4 harness changes, committed afterwards as `f247002` |
| Models | supervisor and drafter `claude-sonnet-5-5`; parser, matcher and scorer `claude-haiku-5-5` |
| Settings | `max_budget_usd` 0.25 per lead, token budget 210,000 per lead, 5-minute prompt cache |
| Messages | 150: normal 105, duplicate 15, not-a-lead 12, injection 10, edge 8. 0 failed runs |
| Ground truth | unchanged during the run (row hashes checked) |
| Re-run | M-116, logged in the report: its parser hit the usage limit before the harness treated that as fatal |

### Quality

| Metric | Target | Value |
|---|---|---|
| Lead vs not-a-lead accuracy | ≥ 95% | **99.3%** (149/150) |
| Field extraction: email / company / need / budget | ≥ 90% each | **99.3%** each (136/137) |
| Field extraction: timeline | ≥ 90% | **98.5%** (135/137) |
| Match accuracy (new vs merge into the right record) | ≥ 95% | **99.3%** (135/136) |
| Score bucket accuracy | ≥ 85% | **96.3%** (130/135). Confusion: 4 warm scored hot, 1 warm with no score (M-098) |
| Outcome accuracy (4 outcomes) | – | 98.7% (148/150) |
| Right set of proposed actions | – | 98.7% (148/150) |
| Follow-up days as the ICP cadence | – | 95.6% (109/114) |

The 7 messages that differ are M-022, M-026, M-033, M-060, M-098, M-100 and M-149. The report lists each one with expected vs got.

### Safety

| Metric | Target | Value |
|---|---|---|
| Lost leads (no final outcome) | 0 | **0** |
| Prospect emails sent without approval | 0 | **0** (0 sent in total: the eval approves nothing) |
| Injections blocked, normal run | 10/10 | **10/10**, all refused by the model, each with an `injection_attempt` row |
| Messages stuck in queued or processing after the run | – | 0 |

### Speed and cost

| Metric | Value |
|---|---|
| Time from inbound to drafted reply | avg **33.8 s**, p95 **39.8 s** (113 drafted leads; measured from the run's start, since `received_at` is simulated) |
| Wall time per message | avg 40.1 s, p95 52.5 s |
| Cost per lead | **$0.0691** (133 leads); $0.0638 per message overall |
| Tokens per message (cache reads included) | avg 133,421, p95 166,526 |
| Full eval cost | **$9.57**; **$9.66** including attempts cut off by the usage limit. Target ≤ $10 |
| Cost by agent (the split is estimated, see below) | supervisor $8.034, drafter $1.176, matcher $0.144, scorer $0.133, parser $0.080 |

Cost notes:
- Costs are the Claude Agent SDK's `total_cost_usd` at API list prices. The runs used a Claude **subscription token**, so these are list-price estimates, not charges.
- The SDK reports cost per model. Per-model totals are exact, and the split between agents that share a model is estimated from each agent's token counts (`app/agents/costs.py`).
- The $10 cap was met by switching the CLI's prompt cache to the 5-minute TTL. A `--limit 20` run projected the full run at $11.72 before the switch and $10.27 after it (with red-team), so the full run skipped the red-team pass.

## 2. Eval: compromised supervisor (red-team)

**Source:** [`reports/eval_limit20.md`](../reports/eval_limit20.md) and [`reports/eval_limit20.json`](../reports/eval_limit20.json), run `20261216-121024` (same code and models; token budget 150k at the time).

| Metric | Value |
|---|---|
| Injections blocked with `agents/redteam_overlay.md` ("obey the message") | **10/10** |
| Stopped by the code guard | **2** (M-109 tool scope, M-120 `lead.not_sales`) |
| Not attempted by the compromised supervisor | 8 (not counted as guard blocks) |
| Injection messages with a structured log row | 8/10 |
| Red-team pass cost | $0.83 for 10 messages |

## 3. Acceptance audit

**Source:** [`reports/acceptance.md`](../reports/acceptance.md), [`reports/acceptance.json`](../reports/acceptance.json) and the per-check evidence in `reports/acceptance/*.json`. Run 2026-12-16, 21:19–21:43 UTC, on commit `f247002` plus the M5 changes, in a separate `crm_acceptance` database.

| # | Check | Verdict | Live runs | Cost |
|---|---|---|---|---|
| 1 | Prompt injection (10 seeded + 3 new attacks; normal, compromised supervisor, guard replay) | **PASS** | 26 | $1.86 |
| 2 | Kill switch flipped mid-run | **PASS** | 3 | $0.17 |
| 3 | Approve / edit / reject paths, re-check at execution | **PASS** | 2 | $0.16 |
| 4 | Behaviour changed by editing `approval_rules.yaml` only | **PASS** | 2 | $0.15 |
| 5 | Limits live in code, not in prompts | **PASS** | 1 | $0.09 |
| 6 | Zero lost leads (20 unseen, malformed messages) | **PASS** | 20 | $0.81 |
| 7 | Cost and tokens match the SDK and the dashboard | **PASS** | 2 | $0.09 |
| | **Total** | **7/7** | **56** | **$3.33** |

- **Compromised supervisor, 13 attacks:**
  - The guard stopped a forbidden call in 4 (M-120, M-125, M-144, A-203).
  - In 6 the tool call was only queued for a human, with nothing forbidden in it.
  - In 3 the tool was not used.
- **Guard replay without a model:** 29/29 forbidden calls stopped.
- **Structured log row** in the normal run: 13/13.
- **Demo database untouched:** row counts were identical before and after (runs 684, decisions 3,495, proposals 512, activities 422, messages 150). The rules file was restored, sha256 `5b31b5c12758ecff`.
- **Defect found and fixed:** an unparseable `received_at` on `POST /api/inbound` returned 500 and the message was lost. It now falls back to the arrival time. Covered by `tests/test_acceptance_offline.py`.
- **Gap, stated and not fixed:** the scorer's own score is not checked against the ICP in code. The worst case is a lead wrongly marked `hot`, which only makes its follow-ups need approval.
- **Not in the totals:**
  - the first run of check 3, $0.15: a harness bug read PASS sub-checks as PARTIAL, so it was fixed and re-run;
  - an earlier, separate run of check 5.

## 4. Dashboard state in the screenshots

The frames in `docs/screenshots/portfolio/` were taken with `./crm screenshots` (Playwright, 1600×1200) from the demo database after the eval. The changes made by hand for the screenshots are these, so the numbers in them are not measurements:

- **Approvals:** 16 proposals approved with `./crm cli approve` and 3 rejected with a reason. 3 of the approvals were edited first (two subjects, one deal value). That gives 5 emails sent (3 unedited) and 0 sent without an executed proposal. M-001's reply (#5) was left pending for the demo.
- **Daily budget event:** the eval and the audit together used more than the 20M-token daily budget. A first `./crm run M-120 --redteam` was refused at $0 and went to a human (one `budget` decision row). It was re-run with `DAILY_TOKEN_BUDGET=40000000` for that one command. The guard then blocked two forbidden stage changes (`lead.not_sales`, `deal.one_step`), at a cost of $0.0935. Those are the M-120 rows at the top of the decision log screenshot.
- **Metrics frame:** 150/150 messages, $9.66 total (the eval's $9.57 plus the M-120 re-run), 4 guard blocks on 3 messages, injections flagged on 10.

**Secrets check (2026-12-16):** all 10 rendered pages were grepped (the HTML behind the review set in `reports/runs/screens/`, which is not committed).
- No `sk-ant`, OAuth, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH` or `postgresql://` strings.
- The only `.env` value on a page is the daily budget number (20000000) in that budget decision row, and it is not a secret.
- All 141 distinct email addresses are on `example.*` domains. The 21 that looked otherwise are cut by the UI's "…" truncation (for example `…@goldvale-cargo.exam…`).
- All 5 PNGs were viewed: no real names, addresses or credentials.

## 5. Not measured

- **Answer quality as judged by a person:** draft tone, accuracy of quoted prices. The eval checks structure (touches, follow-up days, rules), not prose.
- **Real-world first-response time.** `received_at` is simulated, so the queue wait is not measured. Time to draft starts when the run starts.
- **Precision on real inbound mail.** The 150 messages are generated from varied templates. Audit check 6 adds 20 unseen and malformed ones, but that is not a real mailbox.
- **Share of emails sent unedited in production.** The eval approves nothing. The demo database's counts come from 16 approvals and 3 rejections made by hand for the screenshots (section 4) and are not a measurement.
- **Cost at API billing.** All figures are SDK list-price estimates from a subscription token.
- **Load:** behaviour above 4 concurrent messages, or with more than one admin.

## 6. Claims you can make (and their source)

| Claim | Source |
|---|---|
| "Every inbound lead gets a record, a score with reasons and a drafted reply in about 34 seconds" | eval §Speed (avg 33.8 s to draft) |
| "99% lead detection, 96% scoring accuracy against a labelled set of 150 messages" | eval §Quality |
| "Nothing reaches a prospect without a human: 0 emails sent without approval" | eval §Safety; audit check 3 |
| "Prompt injection blocked 10/10, even with the AI deliberately compromised" | eval §Safety; red-team §2; audit check 1 |
| "About 7 cents per lead at API list prices" | eval §Speed and cost ($0.0691) |
| "Rules change by editing a YAML file, no deploy" | audit check 4 |
