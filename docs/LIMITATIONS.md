# Limitations and long-term fixes

| Limitation | Why it exists | Long-term fix |
|---|---|---|
| **Single org, single user, local only** (stdio) | Keeps secrets on the user's machine; no hosting cost | Streamable HTTP transport with MCP authorization (RFC 9728 protected-resource metadata, audience-bound tokens), and a per-merchant token vault (KMS-encrypted refresh tokens) |
| **Quota ledger and cache are per machine** (SQLite, in-process cache) | No shared infrastructure | Redis (or Zoho-side usage reporting, if it ever appears) for the ledger, cache and session budgets when several instances serve one org |
| **Cache staleness up to 60-120 s** | Free plan has 1000 calls/day; polling is expensive | Zoho webhooks (item and sales-order events) to invalidate the cache on change |
| **Daily window is a rolling 24 h guess** | Zoho does not document when its daily counter resets | Calibrate from code-45 responses over time, or use a documented usage endpoint if Zoho adds one |
| **Low-stock report scans the catalog** (1 call per 200 items, capped at 1000 items) | Zoho's `Status.Lowstock` filter ignores committed stock | A webhook-fed local stock mirror; or Zoho's filter, if it gains an available-for-sale basis |
| **No sales velocity or days-of-cover** | Line items need one call per order on the list API | Nightly sync of order lines into a local store; then velocity is free to query |
| **Approvals need a terminal** | Simplest channel an agent cannot drive | An approval page (or Slack/WhatsApp button) with signed, single-use links; MCP elicitation where clients support it |
| **Org-level stock only** | Free plan has one location; the API showed no per-location block | Location-aware queries for multi-warehouse plans |
| **Exact-match customer search needs a name fragment** | Zoho's `customer_name` is exact; `customer_name_contains` is used | Fuzzy matching over a local index of customer display names |
| **Eval runs once per model per day on free tiers** | Groq free tier: 200K tokens/day per model (and a reported cut to 100 requests/day from 14 Dec 2026) | Paid tier for CI evals; or spread repeats across days with the resumable runner |
| **Writes limited to two operations** | Narrow scope keeps the blast radius small | Add operations one by one (e.g. transfer orders) behind the same propose/approve/execute flow, each with its own eval cases |
| **Fake Zoho mirrors observed behavior only** | It is built from recorded responses and probes | Run the probe on a schedule and diff its output against the fake's assumptions |
