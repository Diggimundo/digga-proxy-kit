#!/usr/bin/env python3
"""decision-router.py — Decision Router: first-hop decider for free-router.

Koro 2026-10-11: renamed from jevdiy.py. The router leads every route and
executes through the free-router itself; per-model failure stats ban flaky
models.

Pipeline per request (2026-11-18 redesign, Claude; Koro approved):
  1. PROFILE: a local regex profile (trivial / standard / hard; min ctx from
     input length), then Gemini Decision 2 classifies the need (extraction /
     summarize / coding / reasoning / chat). Clef asks the same question
     only when Decision 2 errors, Jev on OpenRouter only when Clef errors
     too. A classifier answer is used at confidence >=
     need_min_conf (0.6); otherwise the regex profile stands. Trivial tasks
     skip the classifiers.
     (Measured: Clef cannot pick one of 8 similar model cards — flat
     probabilities, top 0.17-0.27 — but names the task type with 0.77-0.96
     confidence, where the regex called 10 of 12 real tasks "coding".)
  2. GROUP: the live candidate list (liveness-probed providers, banned or
     cooling-down keys excluded) is grouped by canonical model id, so every
     provider copy of a model shares one benchmark card and one rank.
  3. MATCH: groups are scored deterministically against the profile from
     benchmark cards + live stats + speed tier (no decider picks the model).
  4. EXECUTE: the top groups in order; inside a group every provider in
     order (direct first, aggregators after), max_attempts in total. First
     success wins; every attempt is recorded to the stats file.
     A request may pin one model ("group:<model>"): then only that model's
     providers are tried.
  5. LEARN: 1 fail -> 15min cooldown; 5 consecutive fails -> banned until
     the daily registry audit re-verifies. If ALL candidates are banned,
     bans are ignored for the request and an URGENT pager alert fires
     (Koro 2026-10-11: that means something is seriously broken).

Wiring (free-router config.json only, no free-router code changes):
  providers."decision-router" = {"baseUrl": "http://127.0.0.1:8799/v1",
                      "keyEnv": "DECISION_ROUTER_KEY", "freeModels": ["auto"]}
  routes.*: {"provider": "decision-router", "model": "auto"} FIRST, before
  every concrete provider. The managed typesafe/jev-router endpoint is NEVER
  called (Koro 2026-09-30).

Endpoints:
  POST /v1/chat/completions   OpenAI-compatible; non-streaming only
  GET  /v1/models             [{"id": "auto"}]
  GET  /health                {"ok": true}
  GET  /debug/candidates      live candidate list (runs liveness checks)

Config: ~/.config/digga/decision-router.json (defaults below).
Decision 2 keys: GEMINI_API_KEY rotation in ~/free-router/.env (segments
used one at a time; free tier).
Jev decision keys: ~/.config/digga/jev.env (mode 600).
Clef credentials: ~/.config/digga/cloudflare-workers-ai.env (mode 600).
Per-model stats: ~/free-router/decision-router-stats.json.
Per-request log: JSON lines to ~/free-router/decision-router.log.
"""

import concurrent.futures as futures
import hashlib
import http.client
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ------------------------------------------------------------------ config

HOME = os.path.expanduser("~")
CONFIG_PATH = os.path.join(HOME, ".config", "digga", "decision-router.json")
JEV_ENV_PATH = os.path.join(HOME, ".config", "digga", "jev.env")
CLEF_ENV_PATH = os.path.join(HOME, ".config", "digga", "cloudflare-workers-ai.env")
FREEROUTER_DIR = os.path.join(HOME, "free-router")
DISCOVERED_PATH = os.path.join(FREEROUTER_DIR, "discovered-free-models.json")
FREEROUTER_CONFIG = os.path.join(FREEROUTER_DIR, "config.json")

DEFAULTS = {
    "port": 8799,
    "bind": "127.0.0.1",
    "free_router_url": "http://127.0.0.1:8787/v1",
    # Provider set for the live candidate list. Empty/missing = EVERY provider
    # in free-router config.json except jevdiy itself (Koro 2026-09-29:
    # cover all available providers, not a fixed subset). Set explicitly in
    # ~/.config/digga/jevdiy.json to pin a subset.
    "providers": [],
    "top_n": 3,
    "liveness_timeout_s": 5,
    "candidate_timeout_s": 55,
    "jev_timeout_s": 45,
    "task_chars": 1500,
    "max_candidates": 60,
    # Koro 2026-10-11: below this confidence the next decider is consulted.
    "confidence_threshold": 0.8,
    # Koro 2026-10-25: final_floor RETIRED (was 0.65) — observed decider
    # confidence scales could never reach it (Clef max 0.11 over 8681
    # requests), so it degenerated every request to one flagship model.
    # Replaced by the clear-winner rule in clear_winner().
    # Ban ladder (Koro 2026-10-11): 1 fail -> cooldown; 5 consecutive fails
    # -> banned until the daily audit re-verifies. No demotion middle step.
    "cooldown_after_fails": 1,
    "cooldown_s": 900,
    "ban_after_fails": 5,
    # 2026-11-18 (Claude, Koro approved): model groups. The same model served
    # by several providers is ONE candidate; execution walks its providers
    # (direct first, aggregators after) before moving to the next model.
    # max_keys caps provider:model keys BEFORE grouping (the old 60-key
    # max_candidates cap silently dropped most providers; it is now only the
    # fallback when max_keys is unset).
    "max_keys": 600,
    "max_attempts": 8,
    "aggregators": ["openrouter", "kilo", "anyapi", "omniroute", "requesty",
                    "zenmux", "anyrouter", "anonrouter", "tokenharbor",
                    "novai", "codecraftapi", "opencodezen", "munito"],
    # 2026-11-18: Clef classifies the task (need) instead of ranking models;
    # its answer is used at or above this confidence, else regex profile.
    "need_min_conf": 0.6,
    "shadow_measured_enabled": False,
    "log_file": os.path.join(FREEROUTER_DIR, "decision-router.log"),
    "stats_file": os.path.join(FREEROUTER_DIR, "decision-router-stats.json"),
    "pager_dir": os.path.join(HOME, "digga-memory", "pager", "inbox"),
    "alert_cooldown_s": 3600,
}

# Capability cards: short, grounded notes per model, fed to the deciders
# alongside the candidate list (Koro 2026-10-11). Unknown models get a
# neutral description — no invented strengths.
# Capability cards: uniform benchmark scorecards, fed to the deciders
# alongside the candidate list (Koro 2026-10-11). Researched 2026-10-11:
# every cell is a published benchmark number; "no verified benchmarks"
# = nothing published found, no invented strengths. Format:
# reasoning <n> GPQA | coding <n> <bench> | IFB <n> | IFE <n> | MMLU-Pro <n> |
# arena <n> | ctx <size>. IFB = IFBench (NOT IFEval strict); IFE = IFEval strict.
STRENGTHS = {
    "deepseek-v4-flash": "no verified benchmarks (undated provider alias — checkpoint revision unverified, may differ per provider; dated builds have their own groups, e.g. deepseek-v4-flash-0731)",
    "deepseek-v4-flash-0731": "reasoning 71.2 GPQA | coding 73.7 SWE | MMLU-Pro 83.0 | ctx 1M",
    "DeepSeek-V4-Flash-0731": "reasoning 71.2 GPQA | coding 73.7 SWE | MMLU-Pro 83.0 | ctx 1M",
    "glm-5.3": "reasoning 91.7 GPQA | coding 66.9 DSWE | arena 1580+ | ctx 200K",
    "z-ai/glm-5.3": "reasoning 91.7 GPQA | coding 66.9 DSWE | arena 1580+ | ctx 200K",
    "z-ai/glm-5.3-free": "reasoning 91.7 GPQA | coding 66.9 DSWE | arena 1580+ | ctx 200K",
    "glm-5.3-flash": "reasoning 86.4 GPQA | coding 63.4 DSWE | MMLU-Pro 86.1 | ctx 1M",
    "z-ai/glm-5.3-flash": "reasoning 86.4 GPQA | coding 63.4 DSWE | MMLU-Pro 86.1 | ctx 1M",
    "GLM-5.3-Flash": "reasoning 86.4 GPQA | coding 63.4 DSWE | MMLU-Pro 86.1 | ctx 1M",
    "glm-4.7": "reasoning 85.7 GPQA | coding 73.8 SWE | MMLU-Pro 84.3 | arena 1441 | ctx 200K",
    "glm-4.7-flash": "reasoning 75.2 GPQA | coding 59.2 SWE | ctx 200K (vendor config max_position_embeddings 202752; AA Flash page)",
    "qwen-flash-character": "ctx 8K (Alibaba Model Studio docs)",
    "qwen-plus-character": "ctx 32K",
    "qwen3.8-flash": "ctx 1M",
    "qwen3-8b": "reasoning 55.8 GPQA | coding 79.2 MBPP | MMLU-Pro 74 | ctx 128K (131,072 with YaRN; 32K native, vendor HF card)",
    "qwen7b": "no verified benchmarks",
    "qwen/qwen3.6-27b": "reasoning 87.8 GPQA | coding 77.2 SWE | IFB 69.1",
    "qwen/qwen3.8-27b": "reasoning 89.2 GPQA | coding 90.3 LCBv6 | IFB 79.5 | MMLU-Pro 84.3 | arena 1435 | ctx 262K",
    "qwen-3.8-27b": "reasoning 89.2 GPQA | coding 90.3 LCBv6 | IFB 79.5 | MMLU-Pro 84.3 | ctx 262K",
    "apodex/apodex-1.1-mini:free": "coding 77.7 SWE",
    "hy3": "reasoning 90.4 GPQA | coding 78.0 SWE | ctx 256K",
    "mimo-v2.5": "reasoning 81.6 GPQA | coding 56.1 SWE | IFB 80 | MMLU-Pro 82.9 | ctx 1M",
    "gemma-4-31b": "reasoning 84.3 GPQA | coding 80.0 LCBv6 | MMLU-Pro 85.2 | ctx 262K",
    "gemma-4-31b-it": "reasoning 84.3 GPQA | coding 80.0 LCBv6 | IFE 98.9 | MMLU-Pro 85.2 | arena 1452 | ctx 262K",
    "google/gemma-4-31b-it:free": "reasoning 84.3 GPQA | coding 80.0 LCBv6 | IFE 98.9 | MMLU-Pro 85.2 | arena 1452 | ctx 262K",
    "gemma-4-26b-a4b-it": "reasoning 82.3 GPQA | coding 77.1 LCBv6 | MMLU-Pro 82.6 | ctx 262K",
    "google/gemma-4-26b-a4b-it:free": "reasoning 82.3 GPQA | coding 77.1 LCBv6 | MMLU-Pro 82.6 | ctx 262K",
    "gpt-oss-120b": "reasoning 80.9 GPQA | coding 41.9 SWE | IFB 69.0 | MMLU-Pro 81.0 | ctx 128K",
    "openai/gpt-oss-120b": "reasoning 80.9 GPQA | coding 41.9 SWE | IFB 69.0 | MMLU-Pro 81.0 | ctx 128K",
    "openai/gpt-oss-20b": "reasoning 71.5 GPQA | coding 52.4 SWE | MMLU-Pro 76.4 | ctx 128K",
    "gemini-3-flash-preview": "reasoning 90.4 GPQA | coding 78 SWE | MMLU-Pro 88.6 | ctx 1M",
    "gemini-3.1-flash-lite": "reasoning 86.9 GPQA | coding 72.0 LCB | MMLU-Pro 86.2 | Arena.ai Elo 1432 | ctx 1M (1,048,576, Google Cloud docs)",
    "gemini-3.1-flash-lite-preview": "reasoning 81.06 GPQA | coding 80.12 LCB | MMLU-Pro 86.24",
    "gemini-3.5-flash": "reasoning 92.2 GPQA | ctx 1M",
    "gemini-3.5-flash-lite": "reasoning 83.8 GPQA | coding 79.0 LCB | MMLU-Pro 85.8 | ctx 1M (vendor model card, 1,048,576)",
    "gemini-3.6-flash": "reasoning 92.8 GPQA | coding 79.6 SWE | MMLU-Pro 89.3 | ctx 1M",
    "gemini-3.7-flash": "reasoning 94.5 GPQA | coding 65.3 DSWE | MMLU-Pro 90.1 | ctx 1M",
    "gemini-3.8-flash": "reasoning 94.4 GPQA | coding 73.7 DSWE | MMLU-Pro 90.2 | ctx 1M",
    "gemini-3.8-flash-high": "reasoning 95.3 GPQA | coding 73.7 DSWE | MMLU-Pro 90.2 | TBWS 70.2 | ctx 1M",
    "gemini-pro-agent": "no verified benchmarks",
    "groq/compound": "no verified benchmarks",
    "groq/compound-mini": "no verified benchmarks",
    "cohere/north-mini-code:free": "coding 67.6 SWE | ctx 256K (vendor HF card)",
    "dots-studio/dots-3-note-preview:free": "coding 91.5 LCBv6 | ctx 512K",
    "inclusionai/ling-3.1-flash": "coding 68.7 SWE | ctx 262K (1M with YaRN, vendor card)",
    "inclusionai/ling-3.0-flash-sante:free": "no verified benchmarks",
    "novita/ling-3.1-flash": "coding 68.7 SWE | ctx 262K (1M with YaRN, vendor card)",
    "liquid/lfm-2.5-2.6b:free": "coding 59.4 LCBv6 | IFB 59.2 | MMLU-Pro 20.3 | ctx 131,072 (vendor HF card)",
    "codestral-2508": "reasoning 34.9 GPQA | coding 9.9 LCB | MMLU-Pro 49.1 | ctx 256K (OpenRouter / ModelsAtlas)",
    "codestral-latest": "reasoning 34.9 GPQA | coding 9.9 LCB | MMLU-Pro 49.1 | ctx 131K",
    "ministral-14b-latest": "reasoning 71.2 GPQA | coding 64.6 LCB | ctx 262K",
    "ministral-8b-latest": "reasoning 66.8 GPQA | coding 61.6 LCB | ctx 262K",
    "ministral-3b-latest": "reasoning 53.4 GPQA | coding 54.8 LCB | ctx 262K",
    "mistral/leanstral-1-5": "reasoning 34.9 GPQA | coding 9.9 LCB | MMLU-Pro 49.1 | ctx 262K",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": "reasoning 72.2 GPQA | coding 63.2 LCBv5 | IFB 74.2 | MMLU-Pro 77.3 | ctx 256K (OpenRouter :free listing)",
    "nvidia/nemotron-3-super-120b-a12b:free": "reasoning 79.2 GPQA | coding 60.5 SWE | IFB 72.6 | MMLU-Pro 83.7 | ctx 1M",
    "nvidia/nemotron-3-ultra-550b-a55b:free": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | ctx 1M (NVIDIA model card, both precisions)",
    "nvidia/nemotron-3.5-lightning:free": "reasoning 75.4 GPQA | coding 51.6 SWE | IFB 71.9 | MMLU-Pro 81.9 | ctx 1M",
    "nvidia/nemotron-3.5-lightning-30b-a3b": "reasoning 75.4 GPQA | coding 51.6 SWE | IFB 71.9 | MMLU-Pro 81.9 | ctx 1M",
    "nvidia/nemotron-3.5-content-safety:free": "no verified benchmarks",
    "moonshotai/kimi-k3": "reasoning 93.5 GPQA | coding 92.0 HE | MMLU-Pro 87.0 | arena 1475 | ctx 1M",
    "kilo-auto/free": "ctx 256K",
    "poolside/laguna-s-2.1:free": "coding 59.4 SWE-Pro | ctx 1M",
    "poolside/laguna-xs-2.1:free": "coding 70.9 SWE | ctx 262K",
    "thinkingmachines/inkling-small:free": "reasoning 89.5 GPQA | coding 80.2 SWE | IFB 82.2 | ctx 256K",
    "thinkingmachines/inkling:free": "reasoning 87.2 GPQA | coding 77.6 SWE | IFB 79.8 | ctx 256K",
    "google/gemma-4-31b-it": "reasoning 84.3 GPQA | coding 80.0 LCBv6 | IFE 98.9 | MMLU-Pro 85.2 | arena 1452 | ctx 262K",
    "nvidia/nemotron-3-ultra-550b-a55b": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | arena 1427 | ctx 1M (NVIDIA model card, both precisions)",
    "nvidia/nemotron-3-super-120b-a12b": "reasoning 79.2 GPQA | coding 60.5 SWE | IFB 72.6 | MMLU-Pro 83.7 | ctx 1M",
    "stealth/space-bunny-alpha": "reasoning 82.0 GPQA | IFE 57.3 | MMLU-Pro 71.2 | ctx 1M",
    "nvidia/nemotron-3.5-super-vl:free": "reasoning 89.52 GPQA | coding 71.10 SWE | IFB 70.86 | MMLU-ProX avg 76.91 | LMArena v3 proxy 52.67 | ctx 1M",
    "tokenharbor:deepseek-v4.1-flash:free": "reasoning 90.9 GPQA | coding 66.0 SWE | coding 74.2 DSWE | MMLU-Pro 74.1 | ctx 1M",
    "tokenharbor:deepseek-v4-flash:free": "no verified benchmarks (undated alias, revision unverified)",
    "tokenharbor:mimo-v2.6-flash:free": "coding 67.9 DSWE | ctx 1M",
    "tokenharbor:mimo-v2.5:free": "reasoning 81.6 GPQA | coding 56.1 SWE | IFB 80 | MMLU-Pro 82.9 | ctx 1M",
    "bazaarlink:qwen/qwen3.7-flash:free": "ctx 1M",
    "bazaarlink:auto:free": "no verified benchmarks",
    "bazaarlink:deepseek/deepseek-v4-flash-0731free:free": "reasoning 71.2 GPQA | coding 73.7 SWE | MMLU-Pro 83.0 | ctx 1M",
    "cloudflare:@cf/openai/gpt-oss-120b": "reasoning 80.9 GPQA | coding 41.9 SWE | IFB 69.0 | MMLU-Pro 81.0 | ctx 128K",
    "ollama:gemma4:31b": "reasoning 84.3 GPQA | coding 80.0 LCBv6 | MMLU-Pro 85.2 | ctx 262K",
    "ollama:gpt-oss:120b": "reasoning 80.9 GPQA | coding 41.9 SWE | IFB 69.0 | MMLU-Pro 81.0 | ctx 128K",
    "ollama:gpt-oss:20b": "reasoning 71.5 GPQA | coding 52.4 SWE | MMLU-Pro 76.4 | ctx 128K",
    "ollama:nemotron-3-super": "reasoning 79.2 GPQA | coding 60.5 SWE | IFB 72.6 | MMLU-Pro 83.7 | ctx 1M",
    "ollama:nemotron-3-ultra": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | arena 1427 | ctx 1M (NVIDIA model card, both precisions)",
    "cloudflare:@cf/meta/llama-3.3-70b-instruct-fp8-fast": "reasoning 50.5 GPQA | coding 88.4 HumanEval pass@1 | IFE 92.1 | MMLU-Pro 5-shot 68.9 | ctx 128K",
    "cloudflare:@cf/mistral/mistral-7b-instruct-v0.1": "MMLU 60.1 | MT-Bench 6.84 | ctx 8K (8192 sliding window, vendor)",
    "ollama:beam": "reasoning 90.6 GPQA | coding 81.6 SWE | IFB 79.6 | ctx 1M",
    "ollama:nemotron-3-nano:30b": "reasoning 73.0 GPQA | coding 68.3 LCBv6 | IFB 71.5 | MMLU-Pro 78.3 | ctx 262K",
    "hetzner:Qwen/Qwen3.6-35B-A3B-FP8": "reasoning 86.0 GPQA | coding 73.4 SWE | MMLU-Pro 85.2 | ctx 262K",
    "nous:meituan/longcat-2.0": "reasoning 88.9 GPQA | coding 59.5 SWE | IFE 90.0 | WritingBench 83.8 | ctx 1M",
    "nous:reflection/beam-1.0-501b-a23b": "reasoning 90.6 GPQA | coding 81.6 SWE | IFB 79.6 | ctx 1M",
    "nous:upstage/solar-mini4": "ctx 512K",
    "nous:stepfun/step-3.7-flash": "coding 56.3 SWE | ctx 256K",
    "nous:stepfun/step-5-preview": "reasoning 93.5 GPQA | coding 67.7 DSWE | ctx 1M",
    "nous:meituan/longcat-2.5-preview": "ctx 1M",
    "zenmux:atria-asi/atria-dawn-preview": "ctx 256K",
    "zenmux:atria-asi/atria-dawn": "coding 49.3 DSWE | ctx 524,288",
    "agnes:agnes-3.0-flash": "reasoning 85.05 GPQA | IFB 74.20 | ctx 262K",
    "agnes:agnes-2.5-flash": "ctx 512K",
    "zenmux:sapiens-ai/agnes-2.5-flash": "ctx 512K",
    "zenmux:z-ai/glm-4.7-flash-free": "reasoning 75.2 GPQA | coding 59.2 SWE | ctx 200K (vendor config max_position_embeddings 202752; AA Flash page)",
    "unorouter:qwen3.8-27b:free": "reasoning 89.2 GPQA | coding 90.3 LCBv6 | IFB 79.5 | MMLU-Pro 84.3 | ctx 262K",
    "unorouter:glm-5.3:free": "reasoning 91.7 GPQA | coding 66.9 DSWE | arena 1580+ | ctx 200K",
    "novai:glm-4.6v-flash": "ctx 128K",
    "zenmux:z-ai/glm-4.6v-flash-free": "ctx 128K",
    "novai:glm-4.1v-thinking-flash": "ctx 64K",
    "decision-router:auto": "no verified benchmarks",
    "minimax/minimax-m3.1-flash:free": "ctx 1M",
    "MiniMaxAI/MiniMax-M2.7": "reasoning 89.8 GPQA | coding 56.2 SWE | IFB 76.0 | MMLU-Pro 81.8 | ctx 192K",
    "pollinations:openai-fast": "reasoning 67.6 GPQA | coding 78.9 LCB | IFB 67.6 | MMLU-Pro 78.0 | ctx 400K",
    "llm7:mistral-Nemo-Instruct-2407": "coding 61.8 MBPP | ctx 128K",
    "nous:ornith/ornith-1.5-122b:free": "coding 84.5 SWE | ctx 262K",
    "anyapi:google/gemini-2.5-flash-lite": "reasoning 62.5 GPQA | coding 59.3 LCB | MMLU-Pro 75.9 | ctx 1M",
    "aionlabs:aion-labs/aion-3.5-mini": "ctx 256K",
    "aionlabs:aion-labs/aion-rp-llama-3.1-8b": "ctx 32K (vendor docs)",
    "kilo:reflection/beam-free": "reasoning 90.6 GPQA | coding 81.6 SWE | IFB 79.6 | ctx 1M",
    "freeai:qwen-coder": "no verified benchmarks",
    "freeai:qwen3-coder": "no verified benchmarks",
    "freeai:mistral": "no verified benchmarks",
    "freeai:qwen3-8b": "reasoning 55.8 GPQA | coding 79.2 MBPP | MMLU-Pro 74 | ctx 128K (131,072 with YaRN; 32K native, vendor HF card)",
    "freeai:qwen7b": "no verified benchmarks",
    "anyrouter:anyrouter/free": "no verified benchmarks",
    "nous:poolside/laguna-s-2.1": "coding 59.4 SWE-Pro | ctx 1M",
    "nous:meituan/longcat-2.5-preview:free": "ctx 1M",
    "nous:reflection/beam-1.0-501b-a23b:free": "reasoning 90.6 GPQA | coding 81.6 SWE | IFB 79.6 | ctx 1M",
    "river:deepseek-ai/DeepSeek-V4.1-Flash": "reasoning 90.9 GPQA | coding 66.0 SWE | coding 74.2 DSWE | MMLU-Pro 74.1 | ctx 1M",
    "inception:mercury-3": "reasoning 89.23 GPQA | coding 46.31 DSWE | IFB 76.84 | ctx 1M",
    "river:zai-org/GLM-5.3-Flash": "reasoning 86.4 GPQA | coding 63.4 DSWE | MMLU-Pro 86.1 | ctx 1M",
    "munito:deepseek-ai/deepseek-v4.1-flash-1017": "reasoning 90.9 GPQA | coding 79.0 SWE | MMLU-Pro 74.1 | ctx 1M",
    "munito:deepseek-ai/deepseek-v4-flash": "no verified benchmarks (undated alias, revision unverified)",
    "munito:zai-org/glm-5.3-flash": "reasoning 86.4 GPQA | coding 63.4 DSWE | MMLU-Pro 86.1 | ctx 1M",
    "cloudflare:@cf/qwen/qwen3.8-27b": "reasoning 89.2 GPQA | coding 90.3 LCBv6 | IFB 79.5 | MMLU-Pro 84.3 | arena 1435 | ctx 262K",
    "dahl:MiniMaxAI/MiniMax-M2.7": "reasoning 89.8 GPQA | coding 56.2 SWE | IFB 76.0 | MMLU-Pro 81.8 | ctx 192K",
    "groq:qwen/qwen3.8-27b": "reasoning 89.2 GPQA | coding 90.3 LCBv6 | IFB 79.5 | MMLU-Pro 84.3 | arena 1435 | ctx 262K",
    "kilo:nvidia/nemotron-3-ultra-550b-a55b:free": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | ctx 1M (NVIDIA model card, both precisions)",
    "mistral:ministral-3b-latest": "reasoning 53.4 GPQA | coding 54.8 LCB | ctx 262K",
    "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | ctx 1M (NVIDIA model card, both precisions)",
    "openrouter:baidu/ernie-5.5-flash-preview:free": 'MMLU-Pro 78.4 | ctx 1M (1,024,000, OpenRouter)',
    "dahl:deepseek-ai/DeepSeek-V4-Flash-0731": "reasoning 71.2 GPQA | coding 73.7 SWE | MMLU-Pro 83.0 | ctx 1M",
    "openrouter:particle-ai/particle-1:free": 'reasoning 90.40 GPQA | ctx 1M (1,048,576, OpenRouter)',
    "openrouter:inclusionai/ling-3.2-flash:free": "ctx 1M (1,048,576, OpenRouter)",
    "nvidia/nemotron-3.5-bolt-e4b": "IFB 58.72 | ctx 64K (NVIDIA NIM model card, WCE endpoint max context)",
    "poolside/laguna-xs-2.1": "coding 70.9 SWE | ctx 262K",
    "mistral-large-4-1t-a52b": "reasoning 88.1 GPQA | coding 61.7 DSWE | ctx 1M",
    "muse-glimmer-30b": "reasoning 83.5 GPQA | coding 51.2 SWE-Pro | IFB 77.0",
    "muse-spark-1.1": "reasoning 91.2 GPQA | coding 61.5 SWE-Pro | MMLU-Pro 88.7 | ctx 1M",
    "deepseek-v3.1": "reasoning 80.1 GPQA | coding 66.0 SWE | MMLU-Pro 84.8 | ctx 128K",
    "deepseek-v3.2": "reasoning 82.4 GPQA | coding 73.1 SWE | MMLU-Pro 85.0 | ctx 128K",
    "deepseek-v4-pro-0813": "reasoning 90.1 GPQA | coding 80.6 SWE | MMLU-Pro 87.5 | ctx 1M",
    "deepseek-v4-pro-max": "reasoning 90.1 GPQA | coding 80.6 SWE | MMLU-Pro 87.5 | ctx 1M",
    "meta-llama-3.3-70b-instruct": "reasoning 50.5 GPQA | coding 88.4 HumanEval | IFE 92.1 | MMLU-Pro 68.9 | arena 1318 | ctx 128K",
    "flint-v1.0": "coding 74.2 SWE | ctx 262K",
    "inkling-2-small": "reasoning 93.0 GPQA | coding 82.2 SWE | ctx 1M",
    "kolibri-1": "reasoning 84.3 GPQA | coding 66.4 SWE | ctx 262K",
    "lfm-3-1.7b": "reasoning 63.4 GPQA | coding 73.5 LCBv6 | IFB 73.0 | IFE 96.7 | ctx 256K",
    "gemma-4-12b": "reasoning 78.8 GPQA | coding 72.0 LCBv6 | IFB 74.0 | MMLU-Pro 77.2 | ctx 256K",
    "minimax-m3": "reasoning 92.7 GPQA | coding 80.5 SWE | IFB 82.9 | MMLU-Pro 84.2 | ctx 1M",
    "claude-fable-5": "reasoning 93.2 GPQA | coding 95.0 SWE | MMLU-Pro 91.5 | ctx 1M",
    "claude-fable-5.1": "reasoning 93.7 GPQA | coding 81.2 SWE-Pro",
    "claude-mythos-preview": "reasoning 94.6 GPQA | coding 93.9 SWE | MMLU-Pro 91.2",
    "claude-opus-4.6": "reasoning 91.3 GPQA | coding 80.8 SWE | MMLU-Pro 89.1",
    "claude-opus-4.7": "reasoning 94.2 GPQA | coding 87.6 SWE",
    "claude-opus-4.8": "reasoning 93.6 GPQA | coding 88.6 SWE",
    "claude-opus-5": "reasoning 93.2 GPQA | coding 96.0 SWE | ctx 1M",
    "claude-opus-5.5": "reasoning 90.6 GPQA | coding 89.9 SWE-Pro | MMLU-Pro 89 | ctx 1M",
    "claude-sonnet-5": "reasoning 88.9 GPQA | coding 63.2 SWE-Pro | MMLU-Pro 87.5 | ctx 1M",
    "gpt-5.5": "reasoning 93.6 GPQA | coding 58.6 SWE-Pro | MMLU-Pro 90.1 | ctx 1M",
    "gpt-5.6-luna": "reasoning 92.3 GPQA | coding 62.7 SWE-Pro | MMLU-Pro 86.0",
    "gpt-5.6-sol": "reasoning 94.6 GPQA | coding 64.6 SWE-Pro | MMLU-Pro 89.1",
    "gpt-5.6-terra": "reasoning 92.9 GPQA | coding 63.4 SWE-Pro",
    "gemini-3.1-pro": "reasoning 94.3 GPQA | coding 80.6 SWE | MMLU-Pro 91.2 | ctx 1M",
    "gemini-4-hydrogen": "reasoning 96.8 GPQA | ctx 1M (vendor model card, DeepMind, 1M unified context window)",
    "glm-5": "reasoning 87.8 GPQA | coding 72.8 SWE | MMLU-Pro 86.0 | arena 1457",
    "glm-5.2": "reasoning 91.2 GPQA | coding 62.1 SWE-Pro | MMLU-Pro 86.7 | ctx 1M",
    "grok-4.5": "reasoning 92.9 GPQA | coding 64.7 SWE-Pro | MMLU-Pro 89.2 | ctx 500K",
    "grok-4.6": "reasoning 94.0 GPQA | coding 65.9 DSWE | ctx 500K",
    "kimi-k2.6": "reasoning 90.5 GPQA | coding 80.2 SWE | MMLU-Pro 87.6 | arena 1461 | ctx 262K",
    "qwen3.7-max": "reasoning 92.4 GPQA | coding 80.4 SWE | IFB 79.1 | MMLU-Pro 89.6 | ctx 1M",
    "qwen3.8-max": "reasoning 92.6 GPQA | coding 67.7 SWE-Pro | MMLU-Pro 88.6 | ctx 1M",
    "command-a-03-2025": "reasoning 48.5 GPQA | MMLU-Pro 69.2 | arena 1354 | ctx 256K",
    "command-r-08-2024": "reasoning 28.4 GPQA | arena 1187 | ctx 128K",
    "command-r-plus-08-2024": "reasoning 31.1 GPQA | MMLU-Pro 44.0 | ctx 128K",
    "seed-2.1-pro": "reasoning 89.3 GPQA",
    "seed-2.1-turbo": "reasoning 89.6 GPQA | ctx 262K",
    "apodex/apodex-1.1-mini:free": "coding 77.7 SWE | ctx 262K (262,144, OpenRouter listing)",
    "inclusionai/ling-3.0-flash-sante:free": "ctx 256K (vendor HF card)",
    "nvidia/nemotron-3-ultra-550b-a55b:free": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | arena 1427 | ctx 1M (NVIDIA model card, both precisions)",
    "thinkingmachines/inkling-small:free": "reasoning 89.5 GPQA | coding 80.2 SWE | IFB 82.2 | ctx 1M",
    "unorouter:qwen3.8-27b:free": "reasoning 89.2 GPQA | coding 90.3 LCBv6 | IFB 79.5 | MMLU-Pro 84.3 | arena 1435 | ctx 262K",
    "aionlabs:aion-labs/aion-3.5-mini": "ctx 262K",
    "cloudflare:@cf/qwen/qwen3.8-27b": "reasoning 89.2 GPQA | coding 90.3 LCBv6 | IFB 79.5 | MMLU-Pro 84.3 | arena 1435 | ctx 262K",
    "kilo:nvidia/nemotron-3-ultra-550b-a55b:free": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | arena 1427 | ctx 1M (NVIDIA model card, both precisions)",
    "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free": "reasoning 87.0 GPQA | coding 71.9 SWE | IFB 81.7 | MMLU-Pro 86.8 | arena 1427 | ctx 1M (NVIDIA model card, both precisions)",
    "openrouter:baidu/ernie-5.5-flash-preview:free": "coding 71.2 DSWE | MMLU-Pro 78.4 | ctx 1M (1,024,000, OpenRouter)",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning": "reasoning 72.2 GPQA | coding 63.2 LCBv5 | IFB 74.2 | MMLU-Pro 77.3 | ctx 256K (OpenRouter :free listing)",
    "coding-glm-5.3": "reasoning 91.7 GPQA | coding 66.9 DSWE | arena 1580+ | ctx 200K",
    "aihubmix:coding-glm-5.3-free": "reasoning 91.7 GPQA | coding 66.9 DSWE | arena 1580+ | ctx 200K",
    "coding-kimi-k3": "reasoning 93.5 GPQA | coding 92.0 HE | MMLU-Pro 87.0 | arena 1475 | ctx 1M",
    "aihubmix:coding-kimi-k3-free": "reasoning 93.5 GPQA | coding 92.0 HE | MMLU-Pro 87.0 | arena 1475 | ctx 1M",
    "ling-3.2-flash": "ctx 1M (1,048,576, OpenRouter)",
    "xiaomi-mimo-v2.6-pro": "no verified benchmarks",
    "aihubmix:xiaomi-mimo-v2.6-pro-free": "no verified benchmarks",
    "coding-minimax-m3": "ctx 1M",
    "aihubmix:coding-minimax-m3-free": "ctx 1M",
    "openrouter:particle-ai/particle-1:free": "reasoning 90.40 GPQA | ctx 1M (1,048,576, OpenRouter)",
    "moonshotai/kimi-k3.1-pro": "reasoning 94.2 GPQA | coding 75.5 DSWE | ctx 1M",
}

# ------------------------------------------------------------------ capability
# Koro 2026-10-18: every model gets a capability score derived from its
# STRENGTHS benchmark card, fed to the deciders and used for the
# low-confidence fallback. All benchmark cells are 0-100 scales
# (GPQA, SWE/LCB/DSWE/MBPP, MMLU-Pro, IFB/IFE); arena Elo is skipped
# (different scale). Values outside (0, 100] are REJECTED, not clamped —
# a year or a count must never become a top-tier score. "no verified
# benchmarks" -> 0. Grounded in published numbers — nothing invented.
_SCORE_RES = [
    (re.compile(r"\breasoning\s+([\d.]+)"), 1.0),
    (re.compile(r"\bcoding\s+([\d.]+)"), 1.0),
    # MMLU-Pro variants: "83.0", "5-shot 68.9", "MMLU-ProX avg 76.91"
    (re.compile(r"\bMMLU-ProX?\s+(?:(?:\d+-shot|avg)\s+)?([\d.]+)"), 1.0),
    (re.compile(r"\bIFB\s+([\d.]+)"), 0.8),
    (re.compile(r"\bIFE\s+([\d.]+)"), 0.8),
]
_CTX_RE = re.compile(r"ctx\s+([\d.,]+)\s*([MK])?", re.IGNORECASE)


def _parse_ctx(text):
    m = _CTX_RE.search(text or "")
    if not m:
        return 0
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return 0
    suffix = (m.group(2) or "").upper()
    if suffix == "M":
        return int(val * 1_000_000)
    if suffix == "K":
        return int(val * 1_000)
    # Bare integer: large values are tokens, small ones are K.
    return int(val if val > 10_000 else val * 1_000)


def _fmt_ctx(tokens):
    if tokens >= 1_000_000:
        v = tokens / 1_000_000
        return ("%gM" % v)
    if tokens >= 1_000:
        return ("%gK" % (tokens / 1_000))
    return str(tokens)


# ------------------------------------------------------------------ model
# groups (2026-11-18, Claude; Koro approved). One model, many providers:
# 'nvidia:nvidia/nemotron-3-ultra-550b-a55b' and
# 'openrouter:nvidia/nemotron-3-ultra-550b-a55b:free' are the same model.
# The canonical id drops the provider, the vendor namespace and ':free', so
# every provider copy shares one benchmark card and one place in the ranking.

def split_key(key):
    """('provider', 'model') for 'provider:model'; ('', key) for a bare
    model id (STRENGTHS keys may be bare, e.g. 'z-ai/glm-5.3')."""
    key = str(key or "")
    head, sep, rest = key.partition(":")
    if sep and "/" not in head and rest:
        return head, rest
    return "", key


# Same model under a provider-specific short name -> full canonical id.
# Only pairs whose curated cards are identical or come from the same vendor
# card belong here (verified in the 2026-12-01 card unification).
# REVISION RULE (Koro 2026-12-01): dated/versioned checkpoints are DIFFERENT
# models — never alias a dated revision (e.g. -0731, -1017) into an undated
# group or vice versa; merge only on proven checkpoint identity.
_CANON_ALIASES = {
    "beam": "beam-1.0-501b-a23b",
    "deepseek-v4-1-flash-1017": "deepseek-v4.1-flash-1017",
    "deepseek-v4-flash-0731free": "deepseek-v4-flash-0731",
    "nemotron-3-super": "nemotron-3-super-120b-a12b",
    "nemotron-3-ultra": "nemotron-3-ultra-550b-a55b",
    "nemotron-3.5-lightning": "nemotron-3.5-lightning-30b-a3b",
}


def canonical_model(key):
    """Provider-independent model id: lowercase, no provider prefix, no
    vendor namespace, no ':free' / '-free' suffix."""
    _prov, model = split_key(key)
    m = model.strip().lower()
    for suffix in (":free", "-free"):
        if m.endswith(suffix):
            m = m[:-len(suffix)]
    if "/" in m:
        m = m.rsplit("/", 1)[1]
    return _CANON_ALIASES.get(m, m)


def _card_cells(card):
    if not card or "no verified benchmarks" in card:
        return 0
    return sum(len(rx.findall(card)) for rx, _w in _SCORE_RES)


_CANON_CARDS = {}


def _canon_cards():
    """canonical id -> richest STRENGTHS card among its spellings."""
    if not _CANON_CARDS:
        for k, card in STRENGTHS.items():
            c = canonical_model(k)
            prev = _CANON_CARDS.get(c)
            if prev is None or _card_cells(card) > _card_cells(prev):
                _CANON_CARDS[c] = card
    return _CANON_CARDS


def card_for(model_key):
    """Benchmark card for a provider:model key. Exact spelling first; a
    'no verified benchmarks' or missing card falls back to the card of the
    same model under another provider's spelling."""
    _prov, model = split_key(model_key)
    exact = STRENGTHS.get(model) or STRENGTHS.get(model_key) or ""
    if exact and "no verified benchmarks" not in exact:
        return exact
    canon = _canon_cards().get(canonical_model(model_key)) or ""
    if canon and "no verified benchmarks" not in canon:
        return canon
    return exact or canon


def is_aggregator(model_key):
    prov, _model = split_key(model_key)
    return prov in set(CFG.get("aggregators") or [])


def provider_order(keys, stats):
    """Order one group's provider keys: direct providers before
    aggregators, then clean record, then more successes."""
    def rank(key):
        st = (stats or {}).get(key) or {}
        if not isinstance(st, dict):
            st = {}
        return (1 if is_aggregator(key) else 0,
                _safe_int(st.get("consecutive_fails")),
                -_safe_int(st.get("success")))
    return sorted(keys, key=rank)


def group_candidates(candidates, stats):
    """{canonical id: [provider keys, best first]} in first-seen order."""
    groups = {}
    for key in candidates:
        groups.setdefault(canonical_model(key), []).append(key)
    return {c: provider_order(ks, stats) for c, ks in groups.items()}


def capability_score(model_key):
    """(score 0-100, ctx_tokens, tier_label) from the STRENGTHS card.

    Score = best in-range benchmark cell. Tier "strong" additionally
    requires breadth (>= 2 benchmark cells) — a single spike never makes
    a flagship."""
    card = card_for(model_key)
    if "no verified benchmarks" in card:
        return 0.0, _parse_ctx(card), "unrated"
    best = 0.0
    cells = 0
    for rx, w in _SCORE_RES:
        for m in rx.finditer(card):
            try:
                v = float(m.group(1))
            except ValueError:
                continue
            if not 0 < v <= 100:
                continue  # year, count, or parse garbage — never a score
            cells += 1
            v *= w
            if v > best:
                best = v
    score = round(min(100.0, best), 1)
    ctx = _parse_ctx(card)
    if score >= 85 and cells >= 2:
        tier = "strong"
    elif score >= 70:
        tier = "solid"
    elif score >= 50:
        tier = "standard"
    elif score > 0:
        tier = "basic"
    else:
        tier = "unrated"
    return score, ctx, tier


# ------------------------------------------------------------------ task
# profile + model registry + task-matched scoring (Koro 2026-10-25:
# router redesign). The registry (~/free-router/model-registry.json) is
# the live layer built by model-registry-audit.py: benchmark cards come
# from STRENGTHS (curated), speed/limits/availability from observed data.
# The router never invents a strength: unknown fields stay unknown and
# score neutrally.

REGISTRY_PATH = os.path.join(FREEROUTER_DIR, "model-registry.json")
_REGISTRY_CACHE = {"mtime": None, "data": None}
_REGISTRY_LOCK = threading.Lock()

MEASURED_SHADOW_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "measured-shadow-config.json")
MEASURED_SHADOW_DEFAULTS = {
    "shrinkage_k": 20,
    "prior": "fleet_mean",
    "min_attempts_7d": 30,
    "bonus_cap_fraction": 0.10,
    "penalty_cap_fraction": 0.25,
    "p50_cap_fraction": 0.02,
}
_MEASURED_SHADOW_CACHE = {"mtime": None, "data": None}
_MEASURED_SHADOW_LOCK = threading.Lock()

_TRIVIAL_RES = [
    re.compile(r"^(say ok|ok|hi|hello|hey|привет|ок|да|нет)[.!?]*$",
               re.IGNORECASE),
]
_CODING_RES = [
    re.compile(r"```"),
    re.compile(r"\b(code|function|script|debug|traceback|compile|refactor"
               r"|напиши код|исправь (ошибку|код)|функци|скрипт|программ)",
               re.IGNORECASE),
]
_REASONING_RES = [
    re.compile(r"\b(prove|proof|analy[sz]e|compare|decide|reasoning|strategy"
               r"|trade-?off|докажи|проанализируй|сравни|рассужд|почему"
               r"|обоснуй|план действий)", re.IGNORECASE),
]


def profile_task(messages):
    """Classify the request locally (no API call). Returns
    {need, difficulty, input_chars, min_ctx}."""
    text = ""
    for msg in reversed(messages or []):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            text = (content if isinstance(content, str)
                    else json.dumps(content, ensure_ascii=False))
            break
    input_chars = len(text)
    lowered = text.strip().lower()
    has_code = any(rx.search(text) for rx in _CODING_RES)
    has_reasoning = any(rx.search(text) for rx in _REASONING_RES)
    is_trivial = (input_chars <= 200 and not has_code and not has_reasoning
                  and (any(rx.search(lowered) for rx in _TRIVIAL_RES)
                       or input_chars <= 40))
    if is_trivial:
        need, difficulty = "trivial", "trivial"
    elif has_code:
        need, difficulty = "coding", "hard" if input_chars > 4000 else "standard"
    elif has_reasoning:
        need, difficulty = ("reasoning",
                            "hard" if input_chars > 4000 else "standard")
    else:
        need, difficulty = "general", "standard"
    # Min ctx: input tokens with headroom + output margin.
    min_ctx = int(input_chars / 4 * 1.5 + 2048) if input_chars else 0
    return {"need": need, "difficulty": difficulty,
            "input_chars": input_chars, "min_ctx": min_ctx}


def load_registry():
    """Registry JSON, reloaded when its mtime changes. Missing/corrupt
    registry -> empty (callers fall back to STRENGTHS)."""
    try:
        mtime = os.path.getmtime(REGISTRY_PATH)
    except OSError:
        return {}
    with _REGISTRY_LOCK:
        if _REGISTRY_CACHE["mtime"] == mtime:
            return _REGISTRY_CACHE["data"] or {}
        try:
            with open(REGISTRY_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        _REGISTRY_CACHE["mtime"] = mtime
        _REGISTRY_CACHE["data"] = data
        return data


def load_measured_shadow_config():
    """Lazy repo-local weights; invalid or unavailable settings are neutral
    defaults, never stale last-good data or a request failure."""
    try:
        mtime = os.path.getmtime(MEASURED_SHADOW_CONFIG_PATH)
        with _MEASURED_SHADOW_LOCK:
            if _MEASURED_SHADOW_CACHE["mtime"] == mtime:
                return dict(_MEASURED_SHADOW_CACHE["data"] or MEASURED_SHADOW_DEFAULTS)
            data = dict(MEASURED_SHADOW_DEFAULTS)
            try:
                with open(MEASURED_SHADOW_CONFIG_PATH, encoding="utf-8") as fh:
                    raw = json.load(fh)
                if not isinstance(raw, dict):
                    raise ValueError("shadow settings must be an object")
                data.update({key: raw[key] for key in data if key in raw})
                for key, minimum in (("shrinkage_k", 1), ("min_attempts_7d", 30)):
                    value = data[key]
                    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                        raise ValueError("invalid " + key)
                if data["prior"] != "fleet_mean":
                    raise ValueError("invalid prior")
                for key in ("bonus_cap_fraction", "penalty_cap_fraction", "p50_cap_fraction"):
                    value = data[key]
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise ValueError("invalid " + key)
                    data[key] = float(value)
                    if not math.isfinite(data[key]):
                        raise ValueError("invalid " + key)
                bonus = data["bonus_cap_fraction"]
                penalty = data["penalty_cap_fraction"]
                latency = data["p50_cap_fraction"]
                if not (0 < bonus <= 0.10 and 0 < penalty <= 0.25
                        and 0 <= latency <= min(bonus, penalty) / 2):
                    raise ValueError("invalid shadow caps")
            except BaseException:
                data = dict(MEASURED_SHADOW_DEFAULTS)
            _MEASURED_SHADOW_CACHE["mtime"] = mtime
            _MEASURED_SHADOW_CACHE["data"] = data
            return dict(data)
    except BaseException:
        return dict(MEASURED_SHADOW_DEFAULTS)


def registry_entry(key):
    models = (load_registry().get("models") or {})
    entry = models.get(key)
    return entry if isinstance(entry, dict) else {}


def _need_cell(key, need):
    """Benchmark cell for one need from the STRENGTHS card (0 if none).
    Trivial/general use the best overall cell."""
    card = card_for(key)
    if "no verified benchmarks" in card:
        return 0.0
    if need == "reasoning":
        rxs = [_SCORE_RES[0][0]]
    elif need == "coding":
        rxs = [_SCORE_RES[1][0]]
    elif need in ("extraction", "summarize"):
        # Instruction following (IFBench / IFEval) is the closest published
        # signal for faithful extraction and digests; no cell -> overall.
        rxs = [_SCORE_RES[3][0], _SCORE_RES[4][0]]
    else:
        return capability_score(key)[0]
    best = 0.0
    for rx in rxs:
        for m in rx.finditer(card):
            try:
                v = float(m.group(1))
            except ValueError:
                continue
            if 0 < v <= 100 and v > best:
                best = v
    if not best and need in ("extraction", "summarize"):
        return capability_score(key)[0]
    return best


def match_score(key, profile, stats):
    """Task-matched score (higher = better fit). Deterministic, grounded
    in benchmark cells + observed track record + observed speed tier.
    Trivial tasks: speed + clean record first, flagship capacity reserved
    (strong models take a penalty so light models win ties). Hard tasks:
    need capability dominates. Unknown speed/limits score neutrally."""
    need = profile["need"]
    difficulty = profile["difficulty"]
    score, ctx, tier = capability_score(key)
    need_cap = (_need_cell(key, need)
                if need in ("reasoning", "coding", "extraction", "summarize")
                else score)
    st = (stats or {}).get(key) or {}
    if not isinstance(st, dict):
        st = {}
    cf = _safe_int(st.get("consecutive_fails"))
    succ = _safe_int(st.get("success"))
    speed = registry_entry(key).get("speed_tier") or "unknown"
    speed_bonus = {"fast": 30, "medium": 15, "slow": 0,
                   "unknown": 5}.get(speed, 5)
    record_bonus = 10 if (succ > 0 and cf == 0) else (-25 if cf else 0)
    if difficulty == "trivial":
        # Good-enough wins; reserve the flagship for hard tasks.
        # Proven models beat never-tried ones (reliability first for
        # trivial tasks), and the capability term is a small tiebreak
        # (score/100) — the old min(score,50)/10 capped every decent
        # model at an identical 50.0 and the ranking collapsed to
        # discovery order, which picked exhausted models first.
        flagship_penalty = -25 if (tier == "strong" and score >= 90) else 0
        proven_bonus = 20 if (succ > 0 and cf == 0) else (-25 if cf else 0)
        total = (40 + speed_bonus + proven_bonus + flagship_penalty
                 + score / 100.0)
    elif difficulty == "hard":
        total = need_cap * 2.0 + record_bonus + speed_bonus / 2.0
    else:
        total = need_cap + score / 2.0 + record_bonus + speed_bonus / 2.0
    # Ctx fit is a gate, not a score: applied by shortlist().
    return round(total, 1)


def _shadow_number(value, minimum=0.0, maximum=None):
    """Finite numeric measurement, with bools/strings/out-of-range data absent."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if (not math.isfinite(value)
            or (minimum is not None and value < minimum)
            or (maximum is not None and value > maximum)):
        return None
    return value


def _shadow_model_rate(measured, need):
    if not isinstance(measured, dict):
        return None
    rates = measured.get("success_rate_by_need")
    if not isinstance(rates, dict):
        return None
    own = _shadow_number(rates.get(need), maximum=1.0)
    if own is not None:
        return own
    valid = []
    for key in sorted(rates):
        rate = _shadow_number(rates[key], maximum=1.0)
        if rate is not None:
            valid.append(rate)
    return math.fsum(valid) / len(valid) if valid else None


def _build_shadow_context(profile, control_scores):
    """One request's primitive-only weights, fleet measurements and provenance."""
    config = dict(load_measured_shadow_config())
    snapshot = load_registry()
    if not isinstance(snapshot, dict):
        snapshot = {}
    entries = snapshot.get("models")
    if not isinstance(entries, dict):
        entries = {}
    models = {}
    rates = []
    latencies = []
    for key in sorted(entries):
        entry = entries[key]
        measured = entry.get("measured") if isinstance(entry, dict) else None
        if not isinstance(measured, dict):
            continue
        rate = _shadow_model_rate(measured, profile["need"])
        n = measured.get("attempts_7d")
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            n = 0
        p50 = _shadow_number(measured.get("p50_ms"))
        models[key] = {"rate": rate, "attempts_7d": n, "p50_ms": p50}
        if rate is not None:
            rates.append(rate)
        if p50 is not None:
            latencies.append(p50)
    prior = math.fsum(rates) / len(rates) if rates else None
    latencies.sort()
    median = None
    if latencies:
        middle = len(latencies) // 2
        median = (latencies[middle] if len(latencies) % 2 else
                  latencies[middle - 1] / 2.0 + latencies[middle] / 2.0)
    baselines = [_shadow_number(value, minimum=None) for value in control_scores.values()]
    if any(value is None for value in baselines):
        raise ValueError("invalid shadow control scores")
    spread = max(baselines) - min(baselines) if baselines else 0.0
    if not math.isfinite(spread) or spread < 0:
        raise ValueError("invalid shadow control spread")
    updated = snapshot.get("updated_utc")
    return {
        "config": config,
        "models": models,
        "prior": prior,
        "p50_median": median,
        "R": spread,
        "measured_snapshot_id": updated if isinstance(updated, str) else None,
        "strengths_snapshot_id": hashlib.sha256(json.dumps(
            STRENGTHS, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
    }


def _shadow_adjustment(key, profile, control_scores, context):
    model = context["models"].get(key) or {}
    rate = model.get("rate")
    n = model.get("attempts_7d", 0)
    prior = context["prior"]
    config = context["config"]
    spread = context["R"]
    components = {"succ_adj": 0.0, "p50_adj": 0.0,
                  "attempts_7d": n, "shrunk_rate": None}
    if rate is None or prior is None:
        return 0.0, components
    minimum = config["min_attempts_7d"]
    shrunk = (prior if n < minimum else
              prior + (rate - prior) * (n / (n + config["shrinkage_k"])))
    components["shrunk_rate"] = shrunk
    if n < minimum or spread == 0:
        return 0.0, components
    bonus = config["bonus_cap_fraction"]
    penalty = config["penalty_cap_fraction"]
    latency = config["p50_cap_fraction"]
    succ_raw = spread * (shrunk - prior)
    components["succ_adj"] = min((bonus - latency) * spread,
                                 max(-(penalty - latency) * spread, succ_raw))
    median = context["p50_median"]
    p50 = model.get("p50_ms")
    if p50 is not None and median is not None and math.isfinite(median) and median > 0:
        ratio = min(1.0, max(-1.0, (median - p50) / median))
        components["p50_adj"] = latency * spread * ratio
    adjustment = min(bonus * spread, max(-penalty * spread,
                                        components["succ_adj"] + components["p50_adj"]))
    return adjustment, components


def shadow_score(key, profile, stats, control_scores, *, context=None):
    if context is None:
        context = _build_shadow_context(profile, control_scores)
    adjustment, _components = _shadow_adjustment(key, profile, control_scores, context)
    score = control_scores[key] + adjustment
    if not math.isfinite(score):
        raise ValueError("non-finite shadow score")
    return score


def shortlist(candidates, profile, stats, n=8, score_fn=None):
    """Filter + rank candidates for the task profile. Known-insufficient
    ctx drops out when anything else remains; unknown ctx stays as last
    resort, never first for a long input.
    Returns (ordered_keys, {key: score})."""
    min_ctx = profile["min_ctx"]
    scored = []
    for key in candidates:
        _s, ctx, _t = capability_score(key)
        fit = 2 if (ctx >= min_ctx if min_ctx else ctx) else (0 if ctx else 1)
        score = (match_score(key, profile, stats) if score_fn is None else
                 score_fn(key, profile, stats))
        scored.append((key, score, fit))
    if min_ctx:
        rest = [s for s in scored if s[2] > 0]
        if rest:
            scored = rest
        scored.sort(key=lambda s: (-s[2], -s[1]))
    else:
        scored.sort(key=lambda s: -s[1])
    ordered = [k for k, _s, _f in scored[:n]]
    return ordered, {k: s for k, s, _f in scored}


DOWN_CODES = {"000", "500", "502", "503", "504"}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            user = json.load(fh)
        if isinstance(user, dict):
            cfg.update(user)
    except (OSError, ValueError):
        pass
    # Test-only override: comma-separated "provider:model" list that bypasses
    # discovery+liveness (used by acceptance tests, never in production).
    return cfg


def _read_env_file(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("\"'")
    except OSError:
        pass
    return out


_FILE_SECRETS = _read_env_file(JEV_ENV_PATH)
# Koro 2026-09-29: the funded OpenRouter key lives in ~/free-router/.env —
# jevdiy reads it from there as a fallback (never written anywhere else).
FREEROUTER_ENV_PATH = os.path.join(FREEROUTER_DIR, ".env")
_FR_SECRETS = _read_env_file(FREEROUTER_ENV_PATH)


def _secret(name, fr_fallback=False):
    v = (os.environ.get(name) or _FILE_SECRETS.get(name) or "").strip()
    if not v and fr_fallback:
        v = (_FR_SECRETS.get(name) or "").strip()
    return v


OR_KEY = _secret("OPENROUTER_API_KEY", fr_fallback=True)  # last resort, Jev decision only
OR_KEY_SOURCE = ("jev.env" if (os.environ.get("OPENROUTER_API_KEY") or _FILE_SECRETS.get("OPENROUTER_API_KEY") or "").strip()
                 else "free-router/.env" if OR_KEY else "none")

CFG = load_config()
LOG_LOCK = threading.Lock()


def log_event(event):
    event = dict(event)
    event["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = json.dumps(event, ensure_ascii=False)
    try:
        with LOG_LOCK:
            with open(CFG["log_file"], "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError:
        pass


# ------------------------------------------------------- live candidate list

SELF_PROVIDER = "decision-router"


def _all_provider_names():
    """Every provider in free-router config.json except jevdiy itself
    (self-recursion guard)."""
    return sorted(p for p in _free_router_providers() if p != SELF_PROVIDER)


def _free_router_providers():
    try:
        with open(FREEROUTER_CONFIG, encoding="utf-8") as fh:
            return json.load(fh).get("providers", {})
    except (OSError, ValueError):
        return {}


def _normalize_discovered(entry, source_provider, known_providers):
    """'qwen/qwen3.8-27b:free' -> 'openrouter:qwen/qwen3.8-27b:free';
    'gemini:gemma-4-26b-a4b-it' stays as-is."""
    entry = str(entry).strip()
    if not entry:
        return ""
    head = entry.split(":", 1)[0]
    if head in known_providers:
        return entry
    return "%s:%s" % (source_provider, entry)


def _provider_models_url(name, pcfg):
    # The probe never sends a key: a 401/403 still proves the provider is UP.
    if pcfg.get("modelsUrl"):
        return pcfg["modelsUrl"]
    base = str(pcfg.get("baseUrl", "")).rstrip("/")
    return base + str(pcfg.get("modelsPath", "/models"))


def check_provider_live(name, pcfg, timeout_s):
    """Cheap reachability probe: GET the provider's /models. No key is sent —
    a 401/403 still proves the provider is UP. Only connection failures,
    timeouts and 5xx count as down."""
    url = _provider_models_url(name, pcfg)
    if not url or not url.startswith("http"):
        return False, "no models url"
    try:
        out = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "--max-time", str(timeout_s), url],
            capture_output=True, text=True, timeout=timeout_s + 5)
        code = (out.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "probe error: %s" % exc
    if code in DOWN_CODES or not code:
        return False, "http %s" % (code or "timeout")
    return True, "http %s" % code


def build_live_candidates(provider_names=None, timeout_s=None):
    """Assemble the live candidate list. Returns
    (candidates, providers_up, providers_down) where candidates are
    'provider:model' keys, deduplicated, capped. Default provider set is
    every provider in free-router config.json except jevdiy itself."""
    provider_names = (provider_names
                      or CFG.get("providers")
                      or _all_provider_names())
    timeout_s = timeout_s if timeout_s is not None else CFG["liveness_timeout_s"]
    all_providers = _free_router_providers()
    wanted = [p for p in provider_names if p in all_providers]

    # 1. Liveness per provider (parallel).
    up, down = [], {}
    with futures.ThreadPoolExecutor(max_workers=max(1, len(wanted))) as ex:
        futs = {ex.submit(check_provider_live, p, all_providers[p], timeout_s): p
                for p in wanted}
        for fut in futures.as_completed(futs):
            p = futs[fut]
            try:
                alive, detail = fut.result()
            except Exception as exc:  # noqa: BLE001 - probe must never crash
                alive, detail = False, "probe crashed: %s" % exc
            if alive:
                up.append(p)
            else:
                down[p] = detail

    # 2. Candidates = discovered free models + operator allowlists, only from
    #    providers that are up right now.
    candidates = []
    seen = set()

    def add(key):
        if key and key not in seen and len(candidates) < int(
                CFG.get("max_keys") or CFG["max_candidates"]):
            seen.add(key)
            candidates.append(key)

    try:
        with open(DISCOVERED_PATH, encoding="utf-8") as fh:
            discovered = json.load(fh)
    except (OSError, ValueError):
        discovered = {}
    known = set(all_providers)
    for entry in (discovered.get("freeModels") or []) + \
                 (discovered.get("addedModels") or []):
        key = _normalize_discovered(entry, "openrouter", known)
        prov = key.split(":", 1)[0]
        if prov in up:
            add(key)

    for p in up:
        for m in all_providers[p].get("freeModels", []) or []:
            add("%s:%s" % (p, m))

    return candidates, sorted(up), down


# ------------------------------------------------------------------ jev call

# ------------------------------------------------------------------ task
# classifier (2026-11-18, Claude; Koro approved). Measured on 12 real tasks
# from this log: asked to pick one of 8 near-identical model cards, Clef's
# probabilities were flat (top 0.17-0.27, uniform is 0.125; own confidence
# 0.01-0.04), so its model pick never passed and was close to a guess.
# Asked what KIND of work a task is, it answered with confidence 0.77-0.96
# and was right where the regex profile called 10 of 12 extraction and
# digest tasks "coding". So the deciders now classify the task; the model
# is chosen deterministically from benchmark cards + live stats.
# Order: Decision 2 (AI Studio free tier) -> Clef (free) -> Jev on
# OpenRouter (paid, only when both error) -> regex profile. A classifier
# answer is used at >= need_min_conf.

NEEDS = {
    "extraction": "Pull structured facts, entities or JSON out of given text",
    "summarize": "Condense or digest given material into a shorter text",
    "coding": "Write, review or debug program code",
    "reasoning": "Multi-step analysis, math, planning or judgment",
    "chat": "Short conversational reply or simple question",
}
NEED_QUESTION = "What kind of work does this request need?"

CLEF_MODEL = "@cf/cloudflare/clef-flash"
CLEF_API_TPL = ("https://api.cloudflare.com/client/v4/accounts/"
                "{acct}/ai/run/" + CLEF_MODEL)


class ClefError(Exception):
    pass


def _clef_creds():
    env = _read_env_file(CLEF_ENV_PATH)
    token = (env.get("CLOUDFLARE_WORKERS_AI_TOKEN") or "").strip()
    acct = (env.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    return token, acct


def _need_questions():
    return {"need": {"type": "choice",
                     "instructions": {"question": NEED_QUESTION},
                     "criteria": {k: {"what": v} for k, v in NEEDS.items()}}}


def _parse_need(ans):
    """(need, confidence, {need: prob}) from one 'need' answer."""
    probs = {}
    for k, v in ((ans or {}).get("probabilities") or {}).items():
        try:
            probs[k] = float(v or 0.0)
        except (TypeError, ValueError):
            continue
    probs = {k: v for k, v in probs.items() if k in NEEDS}
    if not probs:
        return None, 0.0, {}
    need = max(probs, key=probs.get)
    try:
        conf = float((ans or {}).get("confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    return need, conf, probs


# ---------------------------------------------------------------- decision 2

# Gemini Decision 2 (Google AI Studio Decisions API, free tier) is the
# FIRST classifier stage (added 2026-12-18). Keys: the GEMINI_API_KEY
# rotation in ~/free-router/.env -- comma-separated segments, each a
# standalone AI Studio key; the whole string is NOT a valid key (401
# ACCESS_TOKEN_TYPE_UNSUPPORTED), so segments go one at a time,
# round-robin.
D2_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
D2_MODEL = "gemini-decision-2"
_d2_rr = [0]  # round-robin cursor over key segments


class D2Error(Exception):
    pass


def _d2_keys():
    raw = (_FR_SECRETS.get("GEMINI_API_KEY") or "").strip()
    return [seg.strip() for seg in raw.split(",") if seg.strip()]


def _d2_classify(task_text):
    """Same need question on Gemini Decision 2 (direct AI Studio REST).
    Google form: shared `input` + per-question instructions/criteria as
    plain strings; the answer carries choice/probabilities/confidence
    (confidence = top probability), which _parse_need already understands."""
    keys = _d2_keys()
    if not keys:
        raise D2Error("no GEMINI_API_KEY segments")
    payload = {"model": D2_MODEL,
               "input": task_text[:CFG["task_chars"]],
               "questions": {"need": {
                   "type": "choice",
                   "instructions": NEED_QUESTION,
                   "criteria": dict(NEEDS)}}}
    last = None
    start = _d2_rr[0] % len(keys)
    for i in range(len(keys)):
        key = keys[(start + i) % len(keys)]
        req = urllib.request.Request(
            D2_URL,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"x-goog-api-key": key,
                     "Content-Type": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            last = D2Error("d2 HTTP %s: %s" % (exc.code, detail))
            continue
        except Exception as exc:  # noqa: BLE001
            last = D2Error("d2 request failed: %s" % exc)
            continue
        _d2_rr[0] = (start + i + 1) % len(keys)
        try:
            ans = data["answers"]["need"]
        except (KeyError, TypeError):
            raise D2Error("d2 unexpected response shape")
        need, conf, probs = _parse_need(ans)
        if not need:
            raise D2Error("d2 returned no need")
        return need, conf, probs
    raise last or D2Error("d2 all keys failed")


def _clef_classify(task_text):
    token, acct = _clef_creds()
    if not token or not acct:
        raise ClefError("clef credentials missing")
    payload = {"model": "clef-flash",
               "state": {"task": task_text[:CFG["task_chars"]]},
               "questions": _need_questions()}
    req = urllib.request.Request(
        CLEF_API_TPL.format(acct=acct),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise ClefError("clef HTTP %s: %s" % (exc.code, detail))
    except Exception as exc:  # noqa: BLE001
        raise ClefError("clef request failed: %s" % exc)
    try:
        ans = data["result"]["answers"]["need"]
    except (KeyError, TypeError):
        raise ClefError("clef unexpected response shape")
    need, conf, probs = _parse_need(ans)
    if not need:
        raise ClefError("clef returned no need")
    return need, conf, probs


OR_DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
OR_JEV_MODEL = "~typesafe/jev-latest"  # the Jev decision model; tilde = newest
# Koro 2026-09-30: the Jev DECISION MODEL itself. NEVER the managed
# typesafe/jev-router endpoint (verified 2026-09-29: ignores model
# restrictions, spends paid OpenRouter calls) — we do not call their router.


class JevError(Exception):
    pass


def _jev_classify(task_text):
    """Same question on the Jev decision model (OpenRouter decisions API,
    paid). Used only when Decision 2 and Clef both error."""
    if not OR_KEY:
        raise JevError("no OpenRouter key")
    payload = {"model": OR_JEV_MODEL,
               "state": {"task": task_text[:CFG["task_chars"]]},
               "questions": _need_questions()}
    req = urllib.request.Request(
        OR_DECISIONS_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + OR_KEY,
                 "Content-Type": "application/json",
                 "HTTP-Referer": "https://localhost/",
                 "X-Title": "decision-router"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=CFG["jev_timeout_s"]) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise JevError("openrouter HTTP %s: %s" % (exc.code, detail))
    except Exception as exc:  # noqa: BLE001
        raise JevError("openrouter request failed: %s" % exc)
    answers = data.get("answers", data) if isinstance(data, dict) else {}
    need, conf, probs = _parse_need(answers.get("need"))
    if not need:
        raise JevError("jev returned no need")
    return need, conf, probs


def classify(task_text, profile):
    """Refine the regex profile's need with Decision 2, then Clef on D2
    error, then Jev on Clef error. Returns (profile, info). Trivial tasks
    are not sent anywhere."""
    info = {"profile_source": "regex", "regex_need": profile["need"]}
    if profile["difficulty"] == "trivial":
        return profile, info
    need = conf = None
    probs = {}
    try:
        need, conf, probs = _d2_classify(task_text)
        info["classifier"] = "d2"
    except D2Error as exc:
        info["d2_error"] = str(exc)[:200]
        try:
            need, conf, probs = _clef_classify(task_text)
            info["classifier"] = "clef"
        except ClefError as exc1:
            info["clef_error"] = str(exc1)[:200]
            try:
                need, conf, probs = _jev_classify(task_text)
                info["classifier"] = "jev"
                info["paid_fallback"] = True
            except JevError as exc2:
                info["jev_error"] = str(exc2)[:200]
    if need:
        info["need_confidence"] = round(conf, 4)
        info["need_probs"] = {k: round(v, 3) for k, v in sorted(
            probs.items(), key=lambda kv: -kv[1])[:3]}
        if conf >= float(CFG.get("need_min_conf") or 0.6):
            info["profile_source"] = info["classifier"]
            profile = dict(profile)
            profile["need"] = need
            if need == "chat":
                profile["difficulty"] = "standard"
            else:
                profile["difficulty"] = ("hard" if profile["input_chars"] > 4000
                                         else "standard")
    return profile, info


def _shadow_error_text(exc):
    try:
        name = type(exc).__name__ or "BaseException"
        try:
            detail = str(exc)
        except BaseException:
            text = name
        else:
            text = name + ": " + detail
        return text.encode("utf-8", "backslashreplace").decode("utf-8")[:200]
    except BaseException:
        return "ShadowError"


def _measured_shadow_info(reps, profile, stats, control_scores, control_pick):
    """Optional metadata only: even a BaseException cannot change execution."""
    info = {
        "shadow_enabled": True,
        "control_pick": control_pick,
        "shadow_pick": None,
        "shadow_diverged": False,
        "shadow_adj": 0.0,
        "shadow_components": {"succ_adj": 0.0, "p50_adj": 0.0,
                              "attempts_7d": 0, "shrunk_rate": None},
        "measured_snapshot_id": None,
        "strengths_snapshot_id": None,
    }
    try:
        all_control_scores = dict(control_scores)
        for rep in reps:
            if rep not in all_control_scores:
                all_control_scores[rep] = match_score(rep, profile, stats)
        context = _build_shadow_context(profile, all_control_scores)
        measured_id = context["measured_snapshot_id"]
        strengths_id = context["strengths_snapshot_id"]
        if ((measured_id is not None and not isinstance(measured_id, str))
                or not isinstance(strengths_id, str) or len(strengths_id) != 64
                or any(char not in "0123456789abcdef" for char in strengths_id)):
            raise ValueError("invalid shadow snapshot identifiers")
        # Reject IDs the existing UTF-8 log cannot write before retaining them.
        if measured_id is not None:
            measured_id.encode("utf-8")
        info["measured_snapshot_id"] = measured_id
        info["strengths_snapshot_id"] = strengths_id

        def score(key, task_profile, task_stats):
            return shadow_score(key, task_profile, task_stats, all_control_scores, context=context)

        short, scores = shortlist(reps, profile, stats, n=8, score_fn=score)
        if any(_shadow_number(value, minimum=None) is None for value in scores.values()):
            raise ValueError("invalid shadow ranking scores")
        pick = canonical_model(short[0]) if short else None
        adjustment, components = (_shadow_adjustment(
            short[0], profile, all_control_scores, context) if short else
            (0.0, dict(info["shadow_components"])))
        if type(adjustment) is not float or not isinstance(components, dict) \
                or set(components) != set(info["shadow_components"]):
            raise ValueError("invalid shadow components")
        if any(type(components[key]) is not float for key in ("succ_adj", "p50_adj")):
            raise ValueError("invalid shadow component numbers")
        n = components["attempts_7d"]
        shrunk = components["shrunk_rate"]
        if (isinstance(n, bool) or not isinstance(n, int) or n < 0
                or (shrunk is not None and type(shrunk) is not float)):
            raise ValueError("invalid shadow diagnostics")
        ranked = {"shadow_pick": pick, "shadow_diverged": pick != control_pick,
                  "shadow_adj": adjustment, "shadow_components": components}
        json.dumps(dict(info, **ranked), ensure_ascii=False, allow_nan=False).encode("utf-8")
        info.update(ranked)
    except BaseException as exc:
        info["shadow_error"] = _shadow_error_text(exc)
    return info


def plan_attempts(profile, candidates, stats):
    """Deterministic plan: group provider copies of one model, rank the
    groups by match score (representative = best provider key), then try
    each top group's providers in order. Returns (attempt keys, info)."""
    groups = group_candidates(candidates, stats)
    reps = [ks[0] for ks in groups.values()]
    short, scores = shortlist(reps, profile, stats, n=8)
    top = short[:CFG["top_n"]]
    budget = int(CFG.get("max_attempts") or 8)
    attempts = []
    picked = []
    for i, rep in enumerate(top):
        canon = canonical_model(rep)
        picked.append(canon)
        # Walk this model's providers, but keep one slot for each model
        # still to come so a long provider list cannot starve them.
        room = budget - len(attempts) - (len(top) - i - 1)
        attempts.extend(groups[canon][:max(1, room)])
    info = {"groups": len(groups), "groups_picked": picked,
            "match_scores": {canonical_model(k): scores[k] for k in short}}
    if CFG.get("shadow_measured_enabled", False) is True:
        # The canonical rank pick is already captured, even when top_n is zero.
        info.update(_measured_shadow_info(reps, profile, stats, scores,
                                         next(iter(info["match_scores"]), None)))
    return attempts, info


_STATS_LOCK = threading.RLock()  # re-entrant: stats helpers nest safely


def _load_stats():
    try:
        with open(CFG["stats_file"], encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_stats(data):
    import tempfile as _tf
    try:
        d = os.path.dirname(CFG["stats_file"]) or "."
        fd, tmp = _tf.mkstemp(dir=d, prefix=".stats-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, CFG["stats_file"])
            # Koro 2026-10-25: readable files only, never 600 — the
            # stats file must stay inspectable from the koro account.
            try:
                os.chmod(CFG["stats_file"], 0o664)
            except OSError:
                pass
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except OSError:
        pass


def _safe_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def record_model_outcome(model_key, ok):
    """Record one execution attempt. Thread-safe, best-effort.

    Koro 2026-10-11 ban ladder: 1 fail -> 15min cooldown; 5 consecutive
    fails -> banned until the daily audit clears it. A success clears
    fails, cooldown and ban.
    """
    now = time.time()
    ban_after = _safe_int(CFG.get("ban_after_fails"), 5)
    with _STATS_LOCK:
        data = _load_stats()
        st = data.get(model_key) or {}
        if not isinstance(st, dict):
            st = {}
        if ok:
            st["success"] = _safe_int(st.get("success")) + 1
            st["consecutive_fails"] = 0
            st["last_success_ts"] = now
            st.pop("banned", None)
            st.pop("banned_ts", None)
        else:
            st["fails"] = _safe_int(st.get("fails")) + 1
            cf = _safe_int(st.get("consecutive_fails")) + 1
            st["consecutive_fails"] = cf
            st["last_fail_ts"] = now
            if cf >= ban_after and not st.get("banned"):
                st["banned"] = True
                st["banned_ts"] = now
        data[model_key] = st
        _save_stats(data)


def clear_ban(model_key):
    """Lift the ban for one model (called by the daily audit after a
    successful probe). Returns True if a ban was lifted."""
    with _STATS_LOCK:
        data = _load_stats()
        st = data.get(model_key) or {}
        if not isinstance(st, dict) or not st.get("banned"):
            return False
        st.pop("banned", None)
        st.pop("banned_ts", None)
        st["consecutive_fails"] = 0
        data[model_key] = st
        _save_stats(data)
        return True


def _model_excluded(model_key, stats, now):
    """(excluded: bool, reason: str) — banned or in cooldown."""
    st = (stats or {}).get(model_key) or {}
    if not isinstance(st, dict):
        st = {}
    if st.get("banned"):
        return True, "banned until audit"
    cf = _safe_int(st.get("consecutive_fails"))
    cooldown_after = _safe_int(CFG.get("cooldown_after_fails"), 1)
    cooldown_s = float(CFG.get("cooldown_s") or 900)
    if cf >= cooldown_after:
        try:
            last_fail = float(st.get("last_fail_ts") or 0)
        except (TypeError, ValueError):
            last_fail = 0
        age = max(0.0, now - last_fail) if last_fail else float("inf")
        if age < cooldown_s:
            return True, "cooldown %dm left" % int((cooldown_s - age) // 60 + 1)
    return False, ""


def send_urgent_alert(subject, body):
    """Page Digga via the pager inbox (rate-limited). The dell-pager hook
    wakes Digga, who notifies Koro in chat. Koro 2026-10-11: all-candidates
    banned means something is seriously broken."""
    now = time.time()
    cooldown = float(CFG.get("alert_cooldown_s") or 3600)
    with _STATS_LOCK:
        data = _load_stats()
        meta = data.get("_alert_meta") or {}
        last = float(meta.get("last_urgent_ts") or 0)
        if now - last < cooldown:
            return False
        meta["last_urgent_ts"] = now
        data["_alert_meta"] = meta
        _save_stats(data)
    pager_dir = CFG.get("pager_dir") or os.path.join(
        HOME, "digga-memory", "pager", "inbox")
    try:
        os.makedirs(pager_dir, exist_ok=True)
        fname = "decision-router-urgent-%d.json" % int(now)
        payload = {
            "from": "decision-router",
            "to": "digga",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "subject": subject,
            "body": body,
            "priority": "high",
        }
        tmp = os.path.join(pager_dir, fname + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, os.path.join(pager_dir, fname))
        return True
    except OSError:
        return False


def apply_stats_penalty(candidates):
    """Filter banned/in-cooldown models from the candidate list.

    Returns (filtered_candidates, stats). If filtering would empty the
    list, bans are ignored (safety floor) and an URGENT pager alert is
    sent — all candidates banned means something is broken (Koro 2026-10-11).
    """
    now = time.time()
    with _STATS_LOCK:
        stats = _load_stats()
    alive = []
    banned = []
    for key in candidates:
        excluded, reason = _model_excluded(key, stats, now)
        if excluded:
            banned.append((key, reason))
        else:
            alive.append(key)
    if alive:
        return alive, stats
    if candidates:
        # Safety floor: better a flaky model than none — but scream.
        send_urgent_alert(
            "URGENT: all free-model candidates banned",
            "Decision Router: every candidate is banned or in cooldown "
            "(%d models). Bans ignored for this request — something is "
            "seriously wrong, investigate now. Banned: %s" % (
                len(banned),
                ", ".join("%s (%s)" % (k, r) for k, r in banned[:10])))
        return list(candidates), stats
    return [], stats


def _stats_note(model_key):
    """One-line recent-performance note for the decider prompt."""
    with _STATS_LOCK:
        stats = _load_stats()
    st = stats.get(model_key) or {}
    if not isinstance(st, dict):
        return ""
    cf = _safe_int(st.get("consecutive_fails"))
    if cf:
        return "caution: %d consecutive recent failure(s)" % cf
    s = _safe_int(st.get("success"))
    f = _safe_int(st.get("fails"))
    if s + f >= 10 and f:
        return "track record: %d ok / %d failed" % (s, f)
    return ""


# ------------------------------------------------------------------ executor

class ExecutorError(Exception):
    def __init__(self, message, failures):
        super().__init__(message)
        self.failures = failures


def call_free_router(body, model_key, timeout_s):
    """POST the original body to the free-router with model='provider:model'.
    Returns (ok, status, payload_or_reason, ms)."""
    req_body = dict(body)
    req_body["model"] = model_key
    data = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
    url = CFG["free_router_url"].rstrip("/") + "/chat/completions"
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return True, 200, payload, int((time.monotonic() - t0) * 1000)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return False, exc.code, "http %s: %s" % (exc.code, detail), \
            int((time.monotonic() - t0) * 1000)
    except Exception as exc:  # noqa: BLE001 - any transport failure = try next
        return False, 0, "%s: %s" % (type(exc).__name__, exc), \
            int((time.monotonic() - t0) * 1000)


def route_request(body):
    """Full pipeline: live list -> task profile -> match -> decider
    (shortlist) -> failover execution.
    Returns (response_payload, log_record). Raises JevError/ExecutorError."""
    t0 = time.monotonic()
    messages = body.get("messages") or []
    task_text = ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            task_text = content if isinstance(content, str) else json.dumps(content)[:CFG["task_chars"]]
            break

    record = {
        "task_preview": task_text[:120],
        "live_list_size": 0,
        "providers_up": [],
        "providers_down": {},
        "decision_source": None,
        "decision_key_index": None,
        "paid_fallback": False,
        "jev_key_failures": [],
        "jev_top": [],
        "jev_confidence": 0.0,
        "decision_cost_usd": 0.0,
        "decision_input_tokens": 0,
        "attempts": [],
        "used_model": None,
        "error": None,
    }

    forced = (os.environ.get("DECISION_ROUTER_FORCE_CANDIDATES") or
              os.environ.get("JEVDIY_FORCE_CANDIDATES") or "").strip()
    if forced:
        candidates = [c.strip() for c in forced.split(",") if c.strip()]
        record["providers_up"] = ["forced"]
    else:
        candidates, up, down = build_live_candidates()
        record["providers_up"] = up
        record["providers_down"] = down
    all_live = list(candidates)
    # Koro 2026-10-11: flaky models sink to the back; dead ones are dropped.
    candidates, stats = apply_stats_penalty(candidates)

    # 2026-11-18: a request may pin one model ("group:<model>" or a bare
    # model id, e.g. Hindsight's fallback "group:nemotron-3-ultra-550b-a55b").
    # The router then walks every live provider of that model, direct first.
    requested = str(body.get("model") or "").strip()
    if requested and requested != "auto":
        want = canonical_model(requested[6:] if requested.startswith("group:")
                               else requested)
        group = [k for k in candidates if canonical_model(k) == want]
        if not group:  # every copy cooling down: try them anyway
            group = [k for k in all_live if canonical_model(k) == want]
        record["pinned_group"] = want
        record["live_list_size"] = len(group)
        record["decision_source"] = "pinned"
        if not group:
            record["error"] = "no live provider serves model %s" % want
            raise ExecutorError(record["error"], [])
        attempts = provider_order(group, stats)[
            :max(int(CFG.get("max_attempts") or 8), 1)]
    else:
        record["live_list_size"] = len(candidates)
        if not candidates:
            record["error"] = "no live candidates (providers down: %s)" % \
                ", ".join(record["providers_down"]) or "unknown"
            raise ExecutorError(record["error"], [])
        # 2026-11-18: deciders classify the task; the model choice is the
        # deterministic match over model groups (see classify/plan_attempts).
        profile, cinfo = classify(task_text, profile_task(messages))
        record["task_profile"] = {k: profile[k] for k in ("need", "difficulty")}
        record["decision_source"] = cinfo.get("profile_source")
        for k in ("classifier", "regex_need", "need_confidence", "need_probs",
                  "clef_error", "jev_error"):
            if k in cinfo:
                record[k] = cinfo[k]
        record["paid_fallback"] = bool(cinfo.get("paid_fallback"))
        attempts, pinfo = plan_attempts(profile, candidates, stats)
        record["groups"] = pinfo["groups"]
        record["groups_picked"] = pinfo["groups_picked"]
        record["match_scores"] = pinfo["match_scores"]
        for k in ("shadow_enabled", "control_pick", "shadow_pick", "shadow_diverged",
                  "shadow_adj", "shadow_components", "measured_snapshot_id",
                  "strengths_snapshot_id", "shadow_error"):
            if k in pinfo:
                record[k] = pinfo[k]
    record["plan"] = attempts

    failures = []
    for key in attempts:
        ok, status, payload, ms = call_free_router(
            body, key, CFG["candidate_timeout_s"])
        attempt = {"model": key, "status": status,
                   "reason": None if ok else str(payload)[:200], "ms": ms}
        record["attempts"].append(attempt)
        record_model_outcome(key, ok)
        if ok:
            record["used_model"] = key
            record["total_ms"] = int((time.monotonic() - t0) * 1000)
            return payload, record
        failures.append({"model": key, "status": status,
                         "reason": str(payload)[:200]})

    record["error"] = "all %d planned attempts failed" % len(attempts)
    record["total_ms"] = int((time.monotonic() - t0) * 1000)
    err = ExecutorError(record["error"], failures)
    err._record = record
    raise err


# ------------------------------------------------------------------ http api

class Handler(BaseHTTPRequestHandler):
    server_version = "decision-router/1.0"

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            return None

    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            reg = load_registry()
            self._send(200, {"ok": True, "jev": {
                "openrouter_fallback": bool(OR_KEY),
                "openrouter_key_source": OR_KEY_SOURCE},
                             "registry": {
                                 "updated_utc": reg.get("updated_utc"),
                                 "models": len(reg.get("models") or {}),
                                 "providers": len(reg.get("providers") or {})}})
        elif self.path == "/v1/models":
            self._send(200, {"object": "list",
                             "data": [{"id": "auto", "object": "model"}]})
        elif self.path == "/debug/candidates":
            candidates, up, down = build_live_candidates()
            self._send(200, {"count": len(candidates), "candidates": candidates,
                             "providers_up": up, "providers_down": down})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if self.path not in ("/v1/chat/completions", "/chat/completions"):
            self._send(404, {"error": "not found"})
            return
        body = self._read_body()
        if body is None:
            self._send(400, {"error": {"message": "invalid JSON",
                                       "type": "invalid_request"}})
            return
        if body.get("stream"):
            # Explicit refusal: the caller (free-router) treats this as a
            # candidate failure and moves on — no silent degradation.
            self._send(400, {"error": {
                "message": "jevdiy: streaming not supported; use a direct route",
                "type": "jevdiy_no_stream"}})
            return
        try:
            payload, record = route_request(body)
        except JevError as exc:
            record = {"error": "decision failed: %s" % exc,
                      "task_preview": "", "attempts": []}
            log_event(dict(record, event="jevdiy_request"))
            self._send(502, {"error": {"message": "jevdiy: decision failed: %s" % exc,
                                       "type": "jevdiy_decision_failed"}})
            return
        except ExecutorError as exc:
            record = getattr(exc, "_record", None) or {}
            record["error"] = str(exc)
            log_event(dict(record, event="jevdiy_request"))
            self._send(502, {"error": {"message": "jevdiy: %s" % exc,
                                       "type": "jevdiy_exhausted",
                                       "failures": exc.failures}})
            return
        log_event(dict(record, event="jevdiy_request"))
        self._send(200, payload)

    def log_message(self, fmt, *args):
        pass


def main():
    server = ThreadingHTTPServer((CFG["bind"], int(CFG["port"])), Handler)
    print("jevdiy listening on %s:%s (free-router %s)" %
          (CFG["bind"], CFG["port"], CFG["free_router_url"]), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
