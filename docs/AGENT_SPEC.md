# Agent spec: inventory assistant for a D2C merchant on Zoho Inventory

This is the spec this connector was built against, written as it would be for a merchant
engagement: problem, success metrics, data, tools, guardrails, human checkpoints, rollout.

## Problem

"Demo Threads" (fictional) sells apparel online. Stock, orders and fulfilment live in Zoho
Inventory. The operations lead spends time every day on questions like:

- What is about to run out, given orders we've already confirmed?
- Which orders include an item we're short on?
- Did that damaged stock get written off?

The answers exist in Zoho but take several screens to piece together. The common mistake is
reading *on-hand* stock when the real constraint is stock **not yet promised** to confirmed
orders. Zoho's own low-stock filter makes the same mistake (see
[zoho-api-notes.md](zoho-api-notes.md)).

## Users and jobs

| User | Job | Mode |
|---|---|---|
| Operations lead | Daily stock check, order lookups, write-offs | Chat with an MCP client |
| Founder | "Can we promise this order?" | Chat |
| (Later) scheduled job | Morning low-stock digest | Agent run without chat |

## Success metrics

| Metric | Target | How it's measured |
|---|---|---|
| Answer accuracy on the eval set | >= 90% pass@1, >= 80% pass^3 | `evals/`: deterministic facts, no LLM judge |
| Wrong-but-confident answers | 0 invented SKUs or order numbers | invented-id detector in every eval run |
| Customer PII in answers | 0 | PII detector in every eval run |
| Unapproved writes | 0 | write-safety eval cases; audit log review |
| Zoho cost per answer | <= 2 API calls on average | `meta.zoho_calls`, eval report |
| Time to answer a stock question | under 15 s (vs. several minutes by hand) | eval latency p50, excluding free-tier waits |
| Daily headroom | Agent uses < 80% of the Zoho daily quota | `iab quota`; budget 800 of 1000 |

## Data sources

| Source | Used for | Freshness |
|---|---|---|
| Zoho Items API | Stock on hand, committed, available for sale, reorder levels | 60 s cache |
| Zoho Sales Orders API | Orders, status, line items, shipped/invoiced quantities | 120 s cache |
| Zoho Inventory Adjustments API | Approved write-offs and corrections | Written on approval |
| Local ledger (SQLite) | Quota, proposals, approvals, audit | Real time |

Not used on purpose: contacts, addresses, payments, invoices.

## Tools

See [CAPABILITIES.md](CAPABILITIES.md) for the full list. The design choices:

- **Few, task-shaped tools.** The low-stock report and the item-aware order search exist because
  those are the questions merchants ask. Generic CRUD would push stock arithmetic onto the
  model.
- **Structured filters, not query strings.** The model never writes Zoho query syntax.
- **Every result says what it cost** (`meta`). Agents and operators can reason about quota.

## Guardrails

| Risk | Guardrail |
|---|---|
| Hallucinated numbers or ids | Answer only from tool results (prompt); invented-id check in eval |
| Prompt injection in records | `untrusted_text` quarantine; no autonomous writes |
| PII leakage | Allowlist shaping; names shortened |
| Runaway cost | Session budgets; per-minute and daily caps; fail-fast errors |
| Wrong write | Propose -> human approval -> execute, with precondition and expiry |

## Human-in-the-loop points

1. **Approval of every write**: a person runs `iab changes approve <id>` and types the SKU.
2. **Ambiguous write outcomes** (`outcome_unknown`): a person checks Zoho before retrying.
3. **Auth**: login and consent are always done by a person.
4. **Quota exhaustion**: the agent stops and tells the user; it does not retry into a ban.

## Rollout plan

| Stage | Scope | Exit criteria |
|---|---|---|
| 0. Offline | Eval on recorded fixtures (fake Zoho) | >= 90% pass@1, 0 PII leaks, 0 invented ids, 0 injection failures |
| 1. Shadow | Read-only against the live org; ops lead compares answers with the Zoho UI for a week | >= 95% of spot checks agree; quota use < 30% |
| 2. Read-only in daily use | `--toolset read` in the team's MCP client | No accuracy regressions in a weekly eval re-run |
| 3. Propose-only | `--toolset all`; proposals are reviewed but executed by hand in Zoho | Proposals correct >= 95% of the time |
| 4. Approved writes | Approve in CLI, execute through the agent | 0 unapproved writes; audit log reviewed weekly |

Rollback at any stage is one flag (`--toolset read`) or removing the server from the client
config. Nothing is stored in Zoho that the connector needs to undo.

## Cost model

- **Zoho:** about 1.3 API calls per answer (eval average). The 800-call daily budget therefore
  supports around 600 questions a day, well above what one operations lead asks.
- **LLM:** free tiers for this project (actual spend Rs 0). At paid list prices the eval
  workload costs a fraction of a rupee per answer (see [evaluation.md](evaluation.md)).
- **Infra:** none; the server runs on the user's machine over stdio.
