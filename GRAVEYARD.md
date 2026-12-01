# Provider Graveyard

Providers found by the free-provider-hunt audits but **never wired into free-router** — and why.
Kept so nobody (human or agent) wastes time re-researching dead ends. The hunt checks this list before re-testing a name.

Rules that kill a candidate here (the "no-card rule"): no bank card, no real-name ID verification,
no paid entry. A provider that needs any of those is structurally unusable for this stack, however good its models are.

Statuses: **dead** — the service or its free tier is gone / API down at last check.
**archived** — evaluated and rejected on our side (card/ID gate, no real free tier, wrong product shape).
**waiting** — registered, blocked on the provider's side, may still land.

| Provider | What it is | Why it never landed | Last checked | Status |
|---|---|---|---|---|
| Scaleway | European cloud, Generative APIs | Signup requires a bank card (3D Secure verification) — no-card rule | 2026-10-29 | archived |
| inference.net | Paid production inference platform | No free tier — per-token pricing, $9.98/hr deploys; the "free tier" catalogue entry is stale | 2026-11-06 | archived |
| Nebius | Cloud AI platform (Token Factory) | Bank card mandatory, no trial credit documented — no-card rule | 2026-11-06 | archived |
| Nscale | Cloud inference platform | $5 top-up required to start — paid entry, no free tier | 2026-11-06 | archived |
| Onomeo | API gateway | Free tier retired — all API models paid now | 2026-11-06 | dead |
| Cerebras | Wafer-scale inference (very fast) | Free tier retired — new accounts get a one-time $5 credit only after adding a verified payment method; existing key probed dead (HTTP 502) | 2026-11-06 | dead |
| SiliconFlow | Chinese inference platform | Identity verification required at signup — no-card/no-ID rule | 2026-11-10 | archived |
| SambaNova | Fast inference cloud | Wired via a legacy key (live in the router), but **new** signups are payment-gated: free tier requires adding a payment method and buying pay-as-you-go credits first. Listed here so nobody tries to re-register it | 2026-11-13 | archived |
| HiAPI | API gateway | Black Friday free tokens (10M/day, Nov 24–30) only for accounts with at least one successful top-up — payment-gated | 2026-11-19 | archived |
| Inferway | Inference gateway | Registered, but no free tier in reality: prepaid wallet, all 16 models paid, only a one-time $20 signup credit. The hunt's "1.5M free tokens/day" claim did not match the live account | 2026-11-23 | archived |
| Braintrust | LLM eval/observability platform with a proxy | No free inference: built-in models require a Pro or Enterprise plan; a Starter account gets HTTP 403 on the proxy. Everything else is BYOK-only | 2026-11-23 | archived |
| AIgateway.sh | API gateway | Payment method required before any API call ($1 / 30-day trial credit sits behind the card gate) — no-card rule | 2026-11-24 | archived |
| SCNet | Chinese compute platform | Real-name ID verification required at signup — no-card/no-ID rule. Free tier also covers only its own small models; third-party flagships are paid | 2026-11-29 | archived |
| DeepInfra | Popular inference platform | No confirmed free tier without a bank card — official pricing lists no free allowance; card required | 2026-11-29 | archived |
| LLMTR | API gateway | No free tier found — paid credit top-up gateway (+8% margin on top-ups) | 2026-11-17 | archived |
| Puter | Puter.js "Internet OS" / JS SDK | Not an OpenAI-compatible key API at all — a JS SDK with a user-pays model. Wrong product shape for a router | 2026-11-03 | archived |
| Drex | Decision-API trial product | Not LLM inference — a decision-API trial, nothing to route | 2026-11 (catalogue sweep) | archived |
| SimpleLLM | EU API gateway (simplellm.eu) | Free testing tier exists, but limits and model list were never stated or verified; the hunt dropped it rather than chase an unquantified tier | 2026-12-01 | archived |
| GonkaGate | Broker for the Gonka decentralised network | Account registered and email-verified (2026-11-22), one-time $10 credit, no recurring free tier. API has been down since: `GET api.gonkagate.com/v1/models` returned HTTP 503 at the last check | 2026-12-01 | dead |
| Novita Apodex | One-model launch promo on Novita AI | A one-time launch promotion for a single model; the promo was later removed from Novita's pricing entirely. Nothing left to register | 2026-12-01 | dead |
| FreeInference | Community free inference (freeinference.org) | Registered 2026-12-01 — but every non-Harvard account waits for **manual admin approval**; no API key can be created until the approval email arrives. Finish script is ready on our side | 2026-12-01 | waiting |

Counts: 21 entries — dead 4 (Onomeo, Cerebras, GonkaGate, Novita Apodex), archived 16, waiting 1 (FreeInference).

Source of record on our side: `~/free-router/dead-providers.json` (the hunt's do-not-re-research list) plus the dated hunt reports.
