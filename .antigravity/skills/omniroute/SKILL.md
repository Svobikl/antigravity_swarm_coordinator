---
name: omniroute
description: Consent-gated local OmniRoute gateway fallback for exhausted subscriptions and free models.
---

# OmniRoute Local Gateway & Consent-Gated Fallback (#202)

Safely route overflow or exhausted-subscription tasks through a **local loopback** OmniRoute OpenAI-compatible gateway (`http://127.0.0.1:20128/v1`) or MCP server (`omniroute --mcp`), strictly gated by explicit per-task user consent.

## 1. Local Gateway & MCP Setup

- **Local Gateway Endpoint (Loopback Only):** `http://127.0.0.1:20128/v1` (or `http://localhost:20128/v1`, `http://[::1]:20128/v1`).
- **MCP Server:** `omniroute --mcp` (connects locally over stdio/loopback without remote relay tunnels).
- **Recommended Free Combos / Models:**
  - Local-only (zero external tokens): `ollama/*` / LM Studio models via `127.0.0.1:20128/v1`.
  - User-selected free cloud tiers: `qwen3-coder-plus`, `deepseek-r1`, `kimi-k2-thinking`, `gemini-flash`.
- **Zero-Payload Discovery:** Probe `GET http://127.0.0.1:20128/v1/models` (`probe_local_omniroute_models`) or run `discover_local_model_endpoints` (`--discover-local`) across standard loopback servers (`Ollama :11434`, `LM Studio :1234`, `llama.cpp/LocalAI :8080`, `vLLM :8000`, `OmniRoute :20128`) with `0` prompt/code bytes before prompting the user.
- **Custom Local / Private LAN Endpoint:** Users may explicitly choose **"Select auto-detected local model"** or **"Enter custom IP address / URL for local model"** (`--custom-local-url http://<lan-ip>:<port>/v1`, persisted only in gitignored `.asw/state/omniroute_consent.json`). Public plaintext `http://` internet hosts and `169.254.169.254` link-local metadata endpoints remain strictly rejected.

## 2. Mandatory User Consent Invariant (Never Auto-Switch)

- When subscription or quota exhaustion is detected (`429 Too Many Requests`, `RESOURCE_EXHAUSTED`, `insufficient_quota`, `credit balance is too low`, `quota_exhausted`, `Your quota has reached`, `Individual quota reached`, `subscription_limit_reached`, `ANTIGRAVITY_SUBSCRIPTION_EXHAUSTED=1`), **never switch models automatically** — even if `auto_switch: true` or `auto_switch_free_models: true` is configured.
- **Proactive `<= 3%` Critical Minimum Quota Guard (`DEFAULT_CRITICAL_QUOTA_PCT = 3.0`, env `ASW_CRITICAL_QUOTA_PCT`):**
  - `asw-statusline.mjs` atomically persists fresh secret-free quota telemetry to `~/.gemini/.asw-quota-snapshot.json` (`ASW_QUOTA_SNAPSHOT_PATH`).
  - `asw-hook.mjs` inspects live/snapshot quota on every `PreInvocation` (both `invocationNum === 1` and `invocationNum > 1`) and injects `"Your quota has reached a critical minimum..."` (default English, or localized to the user's task language) before `0%` blocks the LLM turn.
  - `asw-stop-check.mjs` captures `ERROR` + `429`/`Your quota has reached`/`Individual quota reached` into `.asw/state/quota-exhausted-checkpoint.json` (zero-token, never loops) so the next `PreInvocation` prompts immediately.
- Always invoke `ask_question` via `python .antigravity/scripts/omniroute_guard.py --check --task-id "<id>" --json` (or `--remaining-pct 2.5 --user-prompt "<prompt>"` / `--quota-snapshot <path>` / `--lang <en|cs>`) offering 3 explicit options:
  1. `decline_preserve_privacy` — **Decline OmniRoute & free models**: preserve 100% data privacy, save a local checkpoint (`external_tokens_sent=0`), and pause.
  2. `approve_local_only` — **Use local OmniRoute (`ollama/*` / LM Studio)** on `127.0.0.1:20128/v1` (`external_tokens_sent=0`, `scope="current-task"`).
  3. `approve_free_cloud` — **Use a user-selected free cloud model** (`qwen3-coder-plus`, `deepseek-r1`, `kimi-k2-thinking`, `gemini-flash`), strictly scoped to `current-task` in `.asw/state/omniroute_consent.json`.

## 3. Three-Way Claude Opus 5.5 Exhaustion Fallback

When `Claude Opus 5.5` credits/quota exhaust during opposing review (`--opus-prompt`):
1. `neon_carbon` *(Recommended default)* — Internal `Deterministic Adversarial Engine + Gemini 4 Neon/Carbon High` (`external_tokens_sent=0`).
2. `omniroute:<model>` — Route a **secret-redacted** `ARTIFACT + CONTRACT` diff packet through loopback `127.0.0.1:20128/v1` after explicit task consent and `redact_payload_secrets()`.
3. `decline_pause` — Save review checkpoint and pause until Opus quota resets.

## 4. Non-Negotiable Security Bans

- **Strictly Forbidden:**
  - `mitm` / `"configType": "mitm"` / TLS interception proxies
  - `wreq-js` / `wreq_js` / `tls_spoofing`
  - `CORS_ORIGIN=*` wildcard origin
  - Remote plaintext `http://cloud.omniroute.online/v1`, `omniroute.online` cloud relays, RFC1918 LAN endpoints, or `*.trycloudflare.com` tunnels
  - Hardcoded weak defaults in `.env` (`STORAGE_ENCRYPTION_KEY`, `JWT_SECRET`, `API_KEY_SECRET`)
- Validate configuration before every routing step:
  ```bash
  python .antigravity/scripts/omniroute_guard.py --security-check --json
  ```
