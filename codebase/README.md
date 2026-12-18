# Digga proxy codebase

- `decision-router.py` — the decision-router: task classification (Decision 2 → Clef → Jev),
  canonical-group selection by cards and live statistics, fallback and bans.
- `decision-router.config.example.json` — its config (port 8799, confidence threshold).
- `free-router/` — free-router (Node): the single OpenAI-compatible entry point 8787,
  providers and routes from config.json, keys only via keyEnv from .env.
  `config.example.json` — the original's config without a single key value
  (the Cloudflare account id is replaced with a placeholder).
- `systemd/` — unit files for both services (user systemd).

How to bring it up — see `../README.md` (the agent instruction, steps 1–7).
