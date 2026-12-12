# Security and threat model

Scope: the connector process (`iab serve`), its CLI, local state, and the path to Zoho. The LLM,
the MCP client, and Zoho itself are outside the trust boundary.

## Assets

| Asset | Where it lives | Why it matters |
|---|---|---|
| Zoho refresh token | OS keychain (macOS Keychain via `keyring`) | Long-lived access to the merchant's inventory |
| Zoho access token | OS keychain, alongside the refresh token | 1 hour of API access |
| OAuth client secret | `.env` (git-ignored, never logged) | Mints tokens with the client id |
| Customer PII in Zoho | Zoho; transiently in process memory while parsing | Names, emails, phones, addresses |
| Stock levels | Zoho | Wrong writes cause overselling or lost sales |
| Daily API quota | Zoho, tracked in local SQLite ledger | Exhaustion blocks the merchant's other integrations |

## Threats and mitigations

| # | Threat | Mitigation | Residual risk |
|---|---|---|---|
| T1 | **Prompt injection through record text** (item descriptions, order notes) makes the agent act on attacker text | Free text is returned only under `untrusted_text` with an explicit note; server instructions and the agent prompt say never to follow it; no read tool can write; writes need human approval regardless. Seeded injection records are covered by tests and eval cases. | A model may still *repeat* injected text. It cannot act on it without a human. |
| T2 | **Agent approves its own write** (confused deputy) | No MCP tool can approve. `iab changes approve` refuses without an interactive terminal and the typed SKU. The project ships deny rules for assistant shells. The approver's OS user is recorded in the audit log. | A user who pastes the approve command into an agent's shell defeats this by choice. |
| T3 | **Stale or duplicated writes** | Precondition check (stock must equal the proposal snapshot); atomic `approved -> executing` claim; proposals expire; no automatic retry of POSTs; ambiguous outcomes reconciled by `reference_number`. | A crash between Zoho's success and the local commit leaves `outcome_unknown` for a human to check. |
| T4 | **PII exposure to the model or LLM provider** | Allowlist shaping: email, phone and addresses are never copied out; names are shortened; the cache stores shaped data only. Free-tier LLM providers may use inputs for training, so only fictional data is used with them. | Order totals and shortened names still reach the model. A production deployment would use a paid tier with no-training terms. |
| T5 | **Token theft** | Tokens are in the OS keychain, not files. The client secret is in `.env` (git-ignored, gitleaks in CI). Logs pass through a redaction filter for Zoho tokens, bearer and basic headers, client secrets and provider keys. Tokens go only to `https` hosts under the configured DC's `zohoapis` domain. Redirects are disabled. | Malware running as the user can read the keychain item. |
| T6 | **OAuth flow attacks** (CSRF, code interception) | `state` checked in constant time; PKCE S256; loopback callback bound to 127.0.0.1/::1 only; code exchanged immediately; callback URL never logged; previous refresh token revoked on re-login. | None significant for a single-user CLI. |
| T7 | **Quota exhaustion as denial of service** (looping agent) | Per-session budgets (40 tool calls, 60 Zoho calls); 60/min and 800/day caps shared across processes; cooldown after Zoho code 44/45; fail-fast instead of queueing. | An attacker with shell access can still spend quota directly. |
| T8 | **Data-center confusion** (token or data sent to the wrong region) | DC detected from the OAuth callback and checked against `ZOHO_DC`; `api_domain` validated. | None. |
| T9 | **Log leakage** | JSON logs to stderr only; path templates instead of record ids; query strings and bodies never logged; the stdlib HTTP server's request logging is disabled. | Third-party libraries could log at DEBUG; the default level is INFO and httpx is pinned to WARNING. |
| T10 | **Supply chain** | Locked dependencies (`uv.lock`); `pip-audit --strict` and full-history gitleaks in CI; GitHub Actions pinned to commit SHAs with `persist-credentials: false`. | Zero-day in a pinned dependency. |
| T11 | **Fixture leakage** (real org data committed) | Fixtures come only from fictional seed data; the sanitizer replaces org ids and owner identities; a hygiene test fails the build on any non-`example.com` email or unscrubbed person field. | None known. |

## Least privilege

| Credential | Scopes |
|---|---|
| `runtime` token (what the server uses) | `settings.READ`, `items.READ`, `items.UPDATE`, `salesorders.READ`, `inventoryadjustments.READ`, `inventoryadjustments.CREATE` |
| `seed` token (one-off demo data) | Runtime scopes plus create items, contacts, sales orders |
| Never requested | Any `DELETE`, `FullAccess` |

The MCP server subprocess started by the demo agent receives only `ZOHO_*`, `IAB_*` and basic
OS variables; LLM API keys are not in its environment.

## Not yet covered

- The HTTP transport (planned) needs MCP authorization (OAuth 2.0 Protected Resource Metadata,
  RFC 9728) and per-tenant token storage before it can be exposed beyond localhost.
- No at-rest encryption of the local SQLite state. It holds proposals, the audit log and the
  quota ledger, and no secrets or PII.
