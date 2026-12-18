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
| Pendra | Sovereign AI platform (pendra.ai) | No free hosted models exist: Free is one self-hosted worker on your own hardware (personal use only); hosted access starts at GBP 99/mo Pro plus GPU money. Aggregator llmmodels.org recorded its flat-rate pricing as bash and invented a free models list | 2026-12-16 | archived |
| Y-API | LLM API gateway (y-api.com) | New registrations disabled by the site administrator (signup form says so); no Google OAuth either | 2026-12-16 | archived |
| InferRoute | Free LLM gateway | Service dead: app returns HTTP 503, root domain 522 (origin down) | 2026-12-16 | dead |
| CodeRouter | Coding-models gateway (coderouter.io) | The TokenWatt promo that made it free expired 2026-12-06 | 2026-12-16 | archived |
| EXAONE | LG AI Research model portal | Terms allow non-commercial use only, and keys live 30 days (monthly re-issue) for a single model - not worth wiring into a router that serves work tasks | 2026-12-16 | archived |
| OpenAI Free tier | OpenAI API free tier | Was wired and removed the same day by owner order: the free tier was a 00/mo spend ceiling, not free money (429 credit_balance_exhausted) | 2026-12-16 | archived |
| AMD Radeon Cloud | AMD GPU cloud | Registration wall: phone + slider CAPTCHA; parked by owner decision | 2026-12-16 | archived |
| Perch | perch.ai | Domain is parked / for sale; the candidate rested on a single weak source | 2026-12-16 | dead |
| OpenCode Zen | OpenCode free models | Free tier works only inside the OpenCode client, not via an external API key - unusable as a router provider | 2026-12-16 | archived |
| OrcaRouter | LLM API gateway (orcarouter.ai) | Card/deposit required, no free tier usable under the no-card rule | 2026-12-17 | archived |
| TokenRa | API gateway (tokenra.io) | No free tier and no signup credit - paid entry only | 2026-12-17 | archived |

Counts: 32 entries — dead 6 (Onomeo, Cerebras, GonkaGate, Novita Apodex, InferRoute, Perch), archived 25, waiting 1 (FreeInference).
Source of record on our side: `~/free-router/dead-providers.json` (the hunt's do-not-re-research list) plus the dated hunt reports.
