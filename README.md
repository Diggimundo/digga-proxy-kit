# digga-proxy-kit

A free multi-provider LLM proxy: one OpenAI-compatible entry point on top of 50+ free providers. free-router spreads requests across providers, decision-router picks the model for the task itself; identical models are merged into canonical groups, with fallback and a ban ladder. Inside: the full code of both routers, example configs, systemd units, and the model-registry rules.

Also inside: [GRAVEYARD.md](GRAVEYARD.md) — the providers we tried and never wired in, with the reason for each, so you don't waste time re-researching dead ends.

How to start: hand this repository to your agent — below is the complete instruction it will use to bring the stack up itself, with its own keys. Humans don't need to do anything by hand.

---

# Build your own provider-proxy stack (free-router + decision-router)

You are Hermes, Ilya's agent. Your task: bring up a provider-proxy stack
(free-router + decision-router) on this machine, following Digga's design,
register providers under Ilya's accounts, insert your own keys, and connect
yourself to your own proxy. Work step by step: take only the next open step,
verify it live, record the result in Progress at the end of this file, then
move on. Ilya does nothing by hand — everything is on you. Where a step
needs a human (captcha, manual account approval), do not stop the whole job:
mark the step blocked in Progress and continue down the list.

This is the whole stack: code, configs, rules. There are no third-party keys
or access here — you create your own accounts and keys.

## What you are bringing up

Two layers, both OpenAI-compatible:

1. **free-router** (Node, port 8787) — a single entry point `http://127.0.0.1:8787/v1`.
   Its config lists providers, each with a list of free models. Keys are not
   stored in the config: only the variable name (`keyEnv`); values live in `.env`.
2. **decision-router** (Python, port 8799) — the smart layer on top of free-router.
   It accepts `model: "auto"`, classifies the task (extraction / summarize /
   coding / reasoning / chat) and picks the model itself.

How it picks: identical models from different providers are merged into
**canonical groups**. Each group has one strengths card (benchmarks, context)
and live success statistics for every "seat" (provider × model). Candidates
are sorted by card + statistics + speed tier, direct providers before
aggregators, at most 8 attempts. Seat failure: 1 fail → 15 minutes of
cooldown, 5 in a row → banned until an audit re-checks it; a success clears
everything. Classifiers: first Gemini Decision 2 (Google AI Studio Decisions API,
free tier); if it errors — Clef (`@cf/cloudflare/clef-flash`, Cloudflare
Workers AI, free); if that errors too — Jev (OpenRouter Decisions API); an
answer is accepted at confidence ≥ 0.6, otherwise a regex profile decides;
trivial tasks skip the classifiers.

Pinning a model: `model: "group:<canonical-id>"` — the router walks every
provider in the group until one succeeds.

Scale of the original on 2026-12-18: 347 models, 227 groups, 54 providers,
almost all of it free tiers. Your scale will grow on its own as you wire in
providers; start small.

The code sits in `codebase/` next to this file:

```
codebase/
  decision-router.py                    # decision-router (Python 3)
  decision-router.config.example.json   # its config: port 8799, classifier confidence threshold
  free-router/                          # free-router (Node)
    server.mjs providers.mjs proxy.mjs quota.mjs redact.mjs
    thought-signature.mjs ui.mjs list-models.mjs test-smoke.mjs
    package.json README.md start.sh stop.sh models.sh
    .env.example                        # .env template
    config.example.json                 # the original's full config as a sample: no keys (keyEnv only)
  systemd/
    free-router.service
    decision-router.service
```

## Steps

| # | What to do | How to verify |
|---|---|---|
| 1 | Unpack the code from `codebase/`: `free-router/` → `~/free-router/`, `decision-router.py` → wherever suits you (the original uses `~/shared/bin/`), the decision-router config → `~/.config/<your-service>/decision-router.json` following `codebase/decision-router.config.example.json`. Install the systemd units from `codebase/systemd/` into `~/.config/systemd/user/`, adjust paths and EnvironmentFile to your setup. Ports: free-router 8787, decision-router 8799. | `systemctl --user status free-router decision-router` — the units are in place, their paths point at real files. |
| 2 | Register providers under Ilya's accounts — yourself, in the browser, following the priority list in the "Providers" section below. Start with the first five — that is enough for a working stack; add the rest one by one. If you hit a captcha or a manual human approval, record it in Progress as blocked and move on down the list. | For each provider: account created, API key obtained and held in your draft for step 3. In Progress — one line per provider: ok / blocked + reason. |
| 3 | Put the keys into your `~/free-router/.env` (create it from `codebase/free-router/.env.example`, permissions 600). Keys go only into `.env` via `keyEnv`. Never write keys into config.json, code, chat, logs, or git. | `ls -l ~/free-router/.env` — permissions 600; `grep` over config.json and the code: no key values, only variable names. |
| 4 | Build your `~/free-router/config.json` from `codebase/free-router/config.example.json`: keep the providers you registered for, delete the rest; in the Cloudflare baseUrl put your own account id. | config.json parses (`python3 -m json.tool`), and its provider list matches the ok list in the Progress of step 2. |
| 5 | Start the stack and verify live: `systemctl --user enable --now free-router decision-router`. Run the probes: model catalogue, chat through free-router, chat through decision-router with `model: "auto"` and pinned `model: "group:<id of one of the groups>"`. free-router has a built-in smoke test, `test-smoke.mjs` — run it too. | `curl 127.0.0.1:8787/v1/models` returns your models; POST chat/completions on 8787 and on 8799 (auto and group: pin) return 200 and answer text. |
| 6 | Connect yourself to your own proxy: in `~/.hermes/config.yaml` — a named provider pointing at `127.0.0.1:8787` (see the "Connecting Hermes" section), the key in `~/.hermes/.env` via `key_env`, plus `fallback_providers` set to a backup model. | `hermes doctor` — no Unknown provider; in a `hermes chat` session the answer comes through your proxy; `/model custom:localproxy:<model-id>` switches the model without an error. |
| 7 | Set up registry hygiene (the "Registry hygiene" section below): one canonical group per model+revision, one card per group, dated revisions not merged with bare aliases. Set up a daily registry audit: spelling duplicates and card-less models get found on their own. | The audit passes: spelling duplicates of one group — 0; every group has exactly one card; dated revisions and bare aliases are in different groups. |

## Providers (step 2 — details)

Each has its own free tier; almost none needs a card. Register under Ilya's
accounts; the keys are his only. The order is by priority:

- **OpenRouter** — models with the `:free` suffix (the original runs 17 free models);
- **NVIDIA NIM** (integrate.api.nvidia.com) — 16 models, including Kimi K3 and Nemotron;
- **Groq** — fast inference, gpt-oss and Qwen;
- **Cloudflare Workers AI** — 10K neurons/day free; also provides Clef for the classifier;
- **Google AI Studio** — free tier; provides Gemini Decision 2, the first classifier stage;
- **LLM7** — free: 100K tokens/day, 250 req/hour;
- **Inferbase** — free plan 5000 req/month, 60 rpm;
- **SambaNova** — free tier without a card, per-model daily limits;
- **Requesty** — 200 req/day, no card, no trial expiry;
- **Munito** — free tier, EU, DeepSeek/GLM at 2M tokens/day;
- **Ollama Cloud**;
- then as you wish: **Kilo**, **AIHubMix** (`-free` models), **Mistral**,
  **Cohere** (trial 1000 calls/mo), **Z.ai** (GLM), **Gemini API** (Google's free tier);
- **Pollinations** — no registration or key at all.

## Connecting Hermes (step 6 — details)

Verified against the official Hermes documentation
(hermes-agent.nousresearch.com/docs/integrations/providers, 2026-12-01).

If your free-router requires a key, put it in `~/.hermes/.env`:

```bash
LOCALPROXY_API_KEY=<redacted>
```

`~/.hermes/config.yaml`:

```yaml
providers:
  localproxy:
    api: "http://127.0.0.1:8787/v1"   # base_url MUST end with /v1 — without it you get 404
    key_env: LOCALPROXY_API_KEY
    transport: chat_completions       # the plain OpenAI transport

model:
  provider: "custom:localproxy"
  default: "<model-id from GET /v1/models of your proxy>"

fallback_providers:
  - provider: custom:localproxy
    model: "<backup model-id>"        # e.g. auto, or a second strong model
```

- Switching the model inside a session: `/model custom:localproxy:<model-id>`.
- Alternative to editing by hand: the `hermes model` wizard → Custom endpoint →
  base URL, key, API mode = Chat Completions, model name; it verifies the
  endpoint itself with a `GET /v1/models` request.
- Model context: Hermes requires a minimum of 64K tokens, otherwise the model
  is rejected at initialisation. If the window size was not detected
  automatically, set it manually: `providers.localproxy.models.<id>.context_length`.
- As a model-id you can also pass `auto` (if you brought up decision-router)
  and `group:<id>` — for Hermes these are just names from your proxy's catalogue.

## Registry hygiene (step 7 — the original's rules, keep them the same)

- One model = one canonical group and one card. All of a model's providers are
  seats of one group, not separate entries: fallback and statistics only work
  that way.
- **Never mix revisions.** Dated checkpoints are different models:
  `deepseek-v4-flash-0731` ≠ `deepseek-v4.1-flash-1017` ≠ the bare alias
  `deepseek-v4-flash`. A bare undated alias is a moving target (a provider can
  silently swap the checkpoint under it); it never merges into a dated group —
  it gets its own group marked "revision unverified".
- Merge a spelling into a group only on proven checkpoint identity
  (the date in the id, the vendor's card), never on name similarity.

## Methodology (how to run this and future long tasks)

- In one cycle take **only the first open step** from Steps. Done → verified
  live against its Verify → recorded in Progress → only then the next one.
- A step is not done because you say so — done only on a live check.
- If you die mid-task, the next session continues from this file, not from
  memory: the plan on disk outlives the context.
- For your own future long tasks, create the same kind of file: a Steps
  section (table: # | step | how to verify live | status todo/doing/done/blocked)
  and a Progress section.

## Progress

Record one line per event here: date-time — step N — ok/blocked/done —
what it was verified with. Providers from step 2 — one line each.

<!-- Example:
2026-12-02 10:15 — step 1 done — units installed, paths checked.
2026-12-02 10:40 — step 2 — OpenRouter ok; Requesty blocked — captcha, needs a human.
-->

## Done criteria

The task is closed when all of these hold at once:

- both endpoints answer: `127.0.0.1:8787/v1` and `127.0.0.1:8799/v1`;
- at least 5 providers are wired in with live probes (a chat request returning
  200 for each);
- decision-router answers both `model: "auto"` and a `group:` pin;
- Hermes answers through its own proxy (`hermes doctor` clean, the answer in
  `hermes chat` came through localproxy);
- all 7 steps are marked done in Progress (blocked providers from step 2 are
  acceptable if live providers ≥ 5).

---

Origin: Digga's stack (free-router + decision-router), snapshot 2026-12-18 —
347 models / 227 groups / 54 providers. Everything in the package is for
building your own: the code is shared, the keys and accounts are each your own.
