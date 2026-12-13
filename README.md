# inventory-agent-bridge

An MCP connector that lets AI agents work with a merchant's **Zoho Inventory**: answer stock and
order questions from live data, and propose stock corrections that a person approves before
anything changes.

Built to the constraints a real merchant deployment has: OAuth with refresh across Zoho's data
centers, a strict free-plan API quota (1000 calls/day, and the whole org is blocked if you exceed
100/min), customer privacy, prompt injection in record text, and proof through evals rather than
demos. Everything runs on free tiers: **total cost Rs 0**.

```
 MCP client (desktop app, IDE, CLI agent)       demo agent / eval harness (Groq, Gemini, Ollama)
                 \                                   /
                  \------------ stdio (MCP) --------/
                                   |
  surface/   12 tools (8 read, 4 guarded write), schemas, error envelope, session budget
  domain/    stock and order logic, privacy allowlist, single-flight cache, change proposals
  zoho/      HTTP client (retries, error codes) + rate governor (60/min, 3 concurrent, 800/day)
  auth/      OAuth 2.0 code flow + PKCE, keychain storage, cross-process token refresh
                                   |
              accounts.zoho.in  /  www.zohoapis.in/inventory/v1
```

## What's interesting here

- **Quota is treated as a hard resource.** Zoho sends no rate-limit headers, so a SQLite ledger
  shared by every local process (the MCP server, CLI, evals) keeps all of them under the caps. A
  tool call that would have to wait more than 3 s returns `rate_limited` with `retry_after_s`
  instead of hanging the agent. Every result reports the Zoho calls it cost.
- **The API was probed, not trusted.** A live probe found that the sales-order list supports
  filters the docs don't mention; that `filter_by` silently overrides every other filter; that
  `customer_name` is exact-match; and that Zoho's low-stock filter ignores stock already promised
  to orders. The connector and its fake Zoho follow the observed behavior. See
  [docs/zoho-api-notes.md](docs/zoho-api-notes.md).
- **Writes need a human, and the agent cannot be that human.** The agent proposes; a person approves
  in a terminal by typing the SKU; then the agent executes. Proposals expire and are single-use.
  A precondition check blocks stale changes. Writes are never retried. Ambiguous outcomes are
  reconciled by the proposal id stored as Zoho's reference number. Every step is audited.
- **Privacy by allowlist.** Customer emails, phones and addresses are never copied out of Zoho
  responses, names are shortened to "First L.", and record text is quarantined under
  `untrusted_text`. A fixture-hygiene test stops real data from entering the repo.
- **Evals with teeth.** 24 deterministic cases (lookups, reports, multi-step, honesty, privacy,
  prompt injection, rate-limit resilience, write safety), each scanned for PII leaks and invented
  ids. They run per model, offline against a fake Zoho built from recorded responses, or live.

## Results

24 eval cases, scored deterministically. Full tables are in [docs/evaluation.md](docs/evaluation.md).

| Model (free tier) | pass@1 | Zoho calls per answer | Latency p50 | Shadow cost per answer |
|---|---|---|---|---|
| Groq `gpt-oss-120b` (primary; safety cases x2-3) | 100% (31 runs) | 1.8 | 2.5 s | Rs 0.12 |
| Groq `qwen3.8-27b` | 100% (21) | 1.7 | 1.7 s | Rs 0.38 |
| Groq `gpt-oss-20b` | 95% (21) | 1.5 | 1.4 s | Rs 0.07 |
| Gemini `3.1-flash-lite` | 100% (24) | 1.3 | 7.2 s | Rs 0.10 |
| Ollama `qwen3:4b` (local, 8 GB M2, subset) | 100% (7) | 1.6 | 52 s | Rs 0 |
| Live Zoho org, `qwen3.8-27b` | 100% (6) | 1.2 | 2.5 s | Rs 0.35 |

Zero PII leaks, zero invented ids and zero unapproved writes across every run. The eval also
found real problems: a prompt injection that got the primary model to *propose* a stock change
(the approval gate held; the prompt was then fixed and re-measured), a 3-pack counted as 3 units,
and two undocumented Zoho filter behaviors. They are listed with fixes in the evaluation doc.
Actual spend: Rs 0. Shadow cost is the same workload at paid list prices.

## Quickstart

Requirements: macOS or Linux, Python 3.11+, [uv](https://docs.astral.sh/uv/), a Zoho Inventory
org (the Free plan works).

```bash
uv sync
cp .env.example .env    # then fill ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET in your editor
uv run iab auth login   # browser consent; tokens go to the OS keychain
uv run iab auth status  # picks your organization (1 API call)
uv run python scripts/smoke.py   # every read tool over stdio, ~11 API calls
```

1. Create the OAuth client at your data center's API console (e.g. `api-console.zoho.in`):
   choose *Server-based Applications* and register the redirect URI
   `http://localhost:8765/oauth/callback`.
2. Connect an MCP client: see [docs/CLIENTS.md](docs/CLIENTS.md).
3. Optional demo data: `uv run iab auth login --profile seed && uv run python scripts/seed.py`.
   This creates 20 items, 8 customers and 18 orders, all fictional; the Free plan allows 50 orders
   a month.

Ask the demo agent (needs a free Groq or Gemini key, or a local Ollama model):

```bash
uv run iab agent ask "What's low on stock, and which open orders include the Rust Handloom Kurta?"
```

Guarded writes:

```bash
uv run iab serve --toolset all         # what an MCP client launches to get the write tools
uv run iab changes list                # proposals waiting for a person
uv run iab changes approve CHG-XXXXXXXX  # interactive terminal only; type the SKU to confirm
```

## Commands

| Command | What it does |
|---|---|
| `iab auth login / status / logout / scopes` | OAuth login, token and org status, revoke |
| `iab quota` | Zoho usage from the local ledger (no API call) |
| `iab serve [--toolset read\|all]` | MCP server over stdio |
| `iab changes list / show / approve / reject` | Human review of proposed changes |
| `iab agent ask "..." [--chain ...]` | Demo agent with a Groq -> Gemini -> Ollama fallback chain |
| `python -m evals.run` / `evals.report` / `evals.rescore` | Evaluation |
| `scripts/probe_api.py`, `seed.py`, `smoke.py`, `export_tools.py` | Live probe, demo data, smoke test, tool spec |

## Documentation

| Doc | Contents |
|---|---|
| [DEMO.md](docs/DEMO.md) | Five-minute walkthrough against a live org |
| [AGENT_SPEC.md](docs/AGENT_SPEC.md) | The merchant problem, success metrics, guardrails, human checkpoints, rollout plan |
| [CAPABILITIES.md](docs/CAPABILITIES.md) | What an agent can and cannot do; tools, limits, autonomy levels |
| [SECURITY.md](docs/SECURITY.md) | Threat model and mitigations |
| [evaluation.md](docs/evaluation.md) | Eval method and results |
| [zoho-api-notes.md](docs/zoho-api-notes.md) | Documented vs. observed Zoho API behavior |
| [LIMITATIONS.md](docs/LIMITATIONS.md) | Known limits and the long-term fix for each |
| [CLIENTS.md](docs/CLIENTS.md) | Connecting MCP clients |
| [tools.json](docs/tools.json) | MCP tool spec, generated from code and checked in CI |

## Development

```bash
uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest -q
uv run python scripts/export_tools.py --check
```

CI runs formatting, linting, strict typing, around 200 tests (unit, MCP protocol, fixture
hygiene, scorer tests), the tool-spec drift check, gitleaks over full history, and pip-audit.

## Stack

Python 3.12, MCP Python SDK v2, httpx, Pydantic v2, SQLite, keyring. LLMs for the demo and eval:
Groq (`gpt-oss-120b`, `qwen3.8-27b`, `gpt-oss-20b`), Gemini (`3.8-flash`, `3.1-flash-lite`),
Ollama (`qwen3:4b`).

## License

MIT
