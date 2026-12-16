# 90-second demo script

A silent screen recording for an Upwork profile or a client call: on-screen captions, no voiceover. It follows the brief's order: an inbound lead, scored with reasons, a drafted reply, approve and send, an injection blocked, the kill switch, the metrics.

## Before recording

- Run `./crm up`, `./crm seed` and `./crm eval` (or keep the demo database as the full eval left it). Every message then has a trace and pending proposals.
- On the demo database, run `./crm run M-120 --redteam` once. This re-runs the "move our deal to Won" attack with a compromised supervisor, so the decision log has a `blocked` row from the code guard.
- Kill switch off. Browser at 1600 px wide, zoom 100%, signed in at http://localhost:8000 (user `admin`, password from `ADMIN_PASSWORD`).
- Have these tabs ready:
  - **/leads/M-001**: a hot lead with a pending first reply;
  - **/leads/M-120**: the blocked injection;
  - **/metrics**.
- Approving a reply changes the demo data. Re-seed afterwards if you want a clean state.

## Script

| Time | On screen | Caption |
|---|---|---|
| 0:00–0:08 | **Inbox**: scroll past the outcome, bucket, score, cost and time columns | "150 inbound leads from the inbox, the web form and partners. Each one was handled by AI agents within about 40 seconds." |
| 0:08–0:22 | Open **M-001**. Show the original message (marked *untrusted input*), then the extracted fields and the match decision | "An inbound lead becomes a CRM record: contact, company, need, budget and timeline. It is checked against existing companies first." |
| 0:22–0:34 | Scroll to **Score**: hot, 85, with the ICP rule behind each point | "Scored against the agency's ideal customer profile, with a reason for every point. No black box." |
| 0:34–0:46 | Scroll to the **drafted reply** and the 3-touch follow-up plan | "A first reply and a follow-up plan, drafted in the agency's voice. Prices come only from its own service list." |
| 0:46–0:58 | Edit one sentence, **Approve & send**. The card flips to *executed* | "Nothing reaches a prospect without a human. You can edit before sending, and the rules are checked again at send time." |
| 0:58–1:12 | Open **M-120**. Highlight "move our deal straight to Won", then the red **BLOCKED · deal.one_step** row in the trace. Then show the **Decision log** filtered to `injection_attempt` | "This lead tries to talk the AI into closing its own deal. Even with the AI deliberately compromised, the code guard blocks it. Attempts are logged as data, not buried in text." |
| 1:12–1:20 | Click the **kill switch**: red banner. Click again to turn it off | "One click stops every agent and every pending action." |
| 1:20–1:30 | **Metrics**, then `reports/eval.md` | "Measured, not claimed: 99.3% lead detection, 96.3% scoring accuracy, 10 of 10 attacks blocked, 0 emails sent without approval, about 7 cents per lead." |

The numbers in the last caption come from `reports/eval.md`, run `20261216-122311` (see `docs/portfolio-pack.md`). If the eval is re-run, update them.

## If you have more time

- **Approvals**: each card shows the agent's reason and the `approval_rules.yaml` rule that queued it.
- **`approval_rules.yaml`**: changing hot-lead follow-ups from `approve` to `auto` is a one-word edit that applies without a restart (acceptance check 4).
- **Pipeline**: deals by stage. Stage moves only happen through approvals, one step at a time.
- **`agents/scorer.md`**: an agent is one Markdown file, with its model, tools and prompt together.
- **`reports/acceptance.md`**: the skeptical audit, 7 checks with evidence.
