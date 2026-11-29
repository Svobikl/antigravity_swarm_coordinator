#!/usr/bin/env python3
"""Consent-Gated Loopback Security Guard for OmniRoute (#202) & 3-Way Opus Fallback.

Enforces non-negotiable security and privacy invariants:
  1. Never auto-switch models silently (even if auto_switch=True or config enables it).
  2. Allow ONLY loopback endpoints (127.0.0.1, localhost, [::1]); reject remote http://,
     omniroute.online relays, *.trycloudflare.com tunnels, RFC1918 LAN endpoints, and
     mitm / wreq-js / tls_spoofing / CORS_ORIGIN=* configurations.
  3. Zero-payload read-only GET /v1/models discovery.
  4. Per-task atomic consent persistence in .asw/state/omniroute_consent.json.
  5. Secret and LAN-IP redaction before any consented external/diff packet dispatch.
"""
from __future__ import annotations

import argparse
import datetime
import ipaddress
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

DEFAULT_OMNIROUTE_ENDPOINT = "http://127.0.0.1:20128/v1"
DEFAULT_LOCAL_DISCOVERY_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("ollama", "http://127.0.0.1:11434/api/tags", "http://127.0.0.1:11434/v1"),
    ("ollama_openai", "http://127.0.0.1:11434/v1/models", "http://127.0.0.1:11434/v1"),
    ("lmstudio", "http://127.0.0.1:1234/v1/models", "http://127.0.0.1:1234/v1"),
    ("llamacpp", "http://127.0.0.1:8080/v1/models", "http://127.0.0.1:8080/v1"),
    ("vllm", "http://127.0.0.1:8000/v1/models", "http://127.0.0.1:8000/v1"),
    ("omniroute", "http://127.0.0.1:20128/v1/models", "http://127.0.0.1:20128/v1"),
)
DEFAULT_LOCAL_MODELS: tuple[str, ...] = (
    "ollama/qwen2.5-coder:7b",
    "ollama/deepseek-coder-v2:16b",
    "lmstudio/qwen2.5-coder-14b",
)
DEFAULT_FREE_CLOUD_MODELS: tuple[str, ...] = (
    "qwen3-coder-plus",
    "deepseek-r1",
    "kimi-k2-thinking",
    "gemini-flash",
)
VALID_CONSENT_DECISIONS: tuple[str, ...] = (
    "decline_preserve_privacy",
    "approve_local_only",
    "approve_free_cloud",
)

_EXHAUSTION_ENV_KEYS: tuple[str, ...] = (
    "ANTIGRAVITY_SUBSCRIPTION_EXHAUSTED",
    "ANTIGRAVITY_OPUS_CREDITS_EXHAUSTED",
    "OMNIROUTE_SUBSCRIPTION_EXHAUSTED",
)

_EXHAUSTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<!port\s)(?<!line\s)\b(?:http(?:/[0-9.]+)?\s+)?429(?:\s+too\s+many\s+requests)?\b", re.IGNORECASE),
    re.compile(r"\btoo\s+many\s+requests\b", re.IGNORECASE),
    re.compile(r"\bresource_exhausted\b", re.IGNORECASE),
    re.compile(r"\binsufficient_quota\b", re.IGNORECASE),
    re.compile(r"\bcredit\s+balance\s+is\s+too\s+low\b", re.IGNORECASE),
    re.compile(r"\bquota_exhausted\b", re.IGNORECASE),
    re.compile(r"\bsubscription_limit_reached\b", re.IGNORECASE),
    re.compile(r"\brate_limit_exceeded\b", re.IGNORECASE),
    re.compile(r"\bANTIGRAVITY_SUBSCRIPTION_EXHAUSTED\s*=\s*(?:1|true|yes)\b", re.IGNORECASE),
)

_BANNED_DOMAINS: tuple[str, ...] = (
    "omniroute.online",
    "trycloudflare.com",
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_URL_CONFIG_KEYS = frozenset({"url", "base_url", "endpoint", "relay_url", "proxy_url", "tunnel", "server_url"})
_SECRET_ENV_KEYS = ("STORAGE_ENCRYPTION_KEY", "JWT_SECRET", "API_KEY_SECRET")
_WEAK_SECRET_VALUES = frozenset({
    "",
    "changeme",
    "change-me",
    "default",
    "secret",
    "password",
    "12345",
    "123456",
    "12345678",
    "test",
    "dev",
    "admin",
    "placeholder",
    "your-secret-here",
})

_SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), "[REDACTED_STRIPE_KEY]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9]{10,}"), "[REDACTED_WEBHOOK_SECRET]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{12,}"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._-]{12,}", re.IGNORECASE), "Bearer [REDACTED_TOKEN]"),
    (
        re.compile(
            r"\b(STORAGE_ENCRYPTION_KEY|JWT_SECRET|API_KEY_SECRET|OPENAI_API_KEY|ANTHROPIC_API_KEY|"
            r"GEMINI_API_KEY|OPENROUTER_API_KEY|SECRET_KEY|ACCESS_TOKEN|REFRESH_TOKEN|PASSWORD)\b"
            r"(\s*[:=]\s*[\"']?)([^\s\"'\r\n]{4,})([\"']?)",
            re.IGNORECASE,
        ),
        r"\1\2[REDACTED_SECRET]\4",
    ),
    (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "[REDACTED_LAN_IP]"),
    (re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "[REDACTED_LAN_IP]"),
    (re.compile(r"\b172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}\b"), "[REDACTED_LAN_IP]"),
)


class OmniRouteSecurityError(ValueError):
    """Raised when an OmniRoute endpoint or config violates loopback or security bans."""


class ConsentRequiredError(PermissionError):
    """Raised in strict mode when OmniRoute fallback lacks valid task-scoped user consent."""


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on", "enabled")
    return False


def detect_subscription_exhaustion(text_or_env: str | dict[str, Any] | None = None) -> bool:
    """Return True only on real quota/429/subscription exhaustion signals or env flags."""
    for env_key in _EXHAUSTION_ENV_KEYS:
        if os.environ.get(env_key, "").strip().lower() in ("1", "true", "yes", "exhausted"):
            return True

    if text_or_env is None:
        return False

    if isinstance(text_or_env, dict):
        for env_key in _EXHAUSTION_ENV_KEYS:
            if env_key in text_or_env and _is_truthy(text_or_env[env_key]):
                return True
        haystack = json.dumps(text_or_env, ensure_ascii=False)
    elif isinstance(text_or_env, str):
        haystack = text_or_env
    else:
        haystack = str(text_or_env)

    if not haystack.strip():
        return False
    return any(pat.search(haystack) is not None for pat in _EXHAUSTION_PATTERNS)


def _scan_banned_config_node(node: Any, trail: str = "config") -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            key_str = str(k).strip()
            key_low = key_str.lower()
            child_trail = f"{trail}.{key_str}"
            if key_low in ("configtype", "config_type") and isinstance(v, str) and v.strip().lower() == "mitm":
                raise OmniRouteSecurityError(f"Forbidden MITM proxy configuration at {child_trail}")
            if key_low in ("mitm", "wreq_js", "wreq-js", "tls_spoofing", "tlsspoofing") and _is_truthy(v):
                raise OmniRouteSecurityError(f"Forbidden OmniRoute security bypass '{key_str}' at {child_trail}")
            if key_low in ("cors_origin", "corsorigin") and isinstance(v, str) and v.strip() == "*":
                raise OmniRouteSecurityError(f"Forbidden wildcard CORS_ORIGIN='*' at {child_trail}")
            if key_low in _URL_CONFIG_KEYS and isinstance(v, str) and v.strip():
                validate_omniroute_endpoint(v.strip(), config=None)
            _scan_banned_config_node(v, child_trail)
    elif isinstance(node, (list, tuple)):
        for idx, item in enumerate(node):
            _scan_banned_config_node(item, f"{trail}[{idx}]")
    elif isinstance(node, str):
        low = node.lower()
        for banned in _BANNED_DOMAINS:
            if banned in low:
                raise OmniRouteSecurityError(f"Forbidden remote domain '{banned}' in {trail}")
        if "wreq-js" in low or "wreq_js" in low:
            raise OmniRouteSecurityError(f"Forbidden wreq-js directive in {trail}")


def validate_omniroute_endpoint(
    url: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Allow ONLY loopback OmniRoute endpoints and reject remote relays, tunnels, and MITM flags."""
    if not isinstance(url, str) or not url.strip():
        raise OmniRouteSecurityError("OmniRoute endpoint URL must be a non-empty string.")
    cleaned = url.strip()
    if any(ch.isspace() for ch in cleaned):
        raise OmniRouteSecurityError("OmniRoute endpoint URL must not contain whitespace.")

    low = cleaned.lower()
    for banned in _BANNED_DOMAINS:
        if banned in low:
            raise OmniRouteSecurityError(f"Forbidden remote domain '{banned}' in endpoint: {cleaned}")

    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise OmniRouteSecurityError(f"Unsupported OmniRoute endpoint scheme '{scheme}'; only loopback http/https allowed.")
    if parsed.username or parsed.password:
        raise OmniRouteSecurityError("Credentials must not be embedded in OmniRoute endpoint URL.")

    host = (parsed.hostname or "").lower()
    if not host:
        raise OmniRouteSecurityError(f"Missing host in OmniRoute endpoint URL: {cleaned}")

    if host not in _LOOPBACK_HOSTS:
        try:
            ip_obj = ipaddress.ip_address(host)
            if ip_obj.is_unspecified:
                raise OmniRouteSecurityError(f"Unspecified bind host '{host}' is forbidden; use 127.0.0.1.")
            if not ip_obj.is_loopback:
                raise OmniRouteSecurityError(f"Non-loopback IP '{host}' is forbidden for OmniRoute.")
        except ValueError as exc:
            raise OmniRouteSecurityError(
                f"Non-loopback host '{host}' is forbidden; only 127.0.0.1, localhost, or [::1] allowed."
            ) from exc

    try:
        port = parsed.port
    except ValueError as exc:
        raise OmniRouteSecurityError(f"Invalid port in OmniRoute endpoint URL: {cleaned}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise OmniRouteSecurityError(f"Out-of-range port {port} in OmniRoute endpoint URL.")

    if config is not None:
        _scan_banned_config_node(config)

    return {
        "valid": True,
        "endpoint": cleaned,
        "scheme": scheme,
        "host": host,
        "port": port,
        "loopback": True,
    }


def _models_probe_url(endpoint: str) -> str:
    parsed = urllib.parse.urlsplit(endpoint.strip())
    path = parsed.path.rstrip("/")
    if not path:
        target_path = "/v1/models"
    elif path.endswith("/v1"):
        target_path = f"{path}/models"
    elif path.endswith("/models"):
        target_path = path
    else:
        target_path = f"{path}/models"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, target_path, "", ""))


def _extract_models_from_json(parsed: Any) -> list[str]:
    if not isinstance(parsed, dict):
        return []
    raw_items = parsed.get("data")
    if raw_items is None:
        raw_items = parsed.get("models")
    models: list[str] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            if isinstance(item, str) and item.strip():
                models.append(item.strip())
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
                if mid:
                    models.append(mid)
    return models


def _probe_url_zero_payload(probe_url: str, *, timeout: float = 0.35) -> tuple[bool, list[str]]:
    req = urllib.request.Request(
        probe_url,
        data=None,
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False, []
            raw_body = resp.read(262_144).decode("utf-8", errors="replace")
        parsed = json.loads(raw_body)
        return True, _extract_models_from_json(parsed)
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, ValueError):
        return False, []


def discover_local_model_endpoints(
    timeout: float = 0.35,
    targets: tuple[tuple[str, str, str], ...] | None = None,
) -> dict[str, Any]:
    """Probe standard loopback local LLM servers with 0 prompt payload bytes."""
    probe_targets = targets if targets is not None else DEFAULT_LOCAL_DISCOVERY_TARGETS
    validated_targets: list[tuple[str, str, str]] = []
    for name, probe_url, base_url in probe_targets:
        validate_omniroute_endpoint(probe_url)
        validate_omniroute_endpoint(base_url)
        validated_targets.append((name, probe_url, base_url))

    def _check_one(item: tuple[str, str, str]) -> dict[str, Any]:
        name, p_url, b_url = item
        online, models = _probe_url_zero_payload(p_url, timeout=timeout)
        return {
            "name": name,
            "probe_url": p_url,
            "endpoint": b_url,
            "online": online,
            "models": models,
        }

    with ThreadPoolExecutor(max_workers=max(1, min(6, len(validated_targets)))) as pool:
        servers = list(pool.map(_check_one, validated_targets))

    running = [s for s in servers if s["online"]]
    discovered_models: list[str] = []
    for srv in running:
        for m in srv["models"]:
            if m not in discovered_models:
                discovered_models.append(m)

    return {
        "payload_bytes_sent": 0,
        "servers": servers,
        "running_servers": running,
        "models": discovered_models,
    }


def _validate_custom_local_endpoint(url: str, *, user_provided: bool) -> dict[str, Any]:
    """Validate user-provided custom loopback or private RFC1918 LAN endpoint (banning link-local & public internet)."""
    if not user_provided:
        raise OmniRouteSecurityError("Custom local endpoint requires explicit user_provided=True.")
    if not isinstance(url, str) or not url.strip():
        raise OmniRouteSecurityError("Custom local endpoint URL must be a non-empty string.")
    cleaned = url.strip()
    if any(ch.isspace() for ch in cleaned):
        raise OmniRouteSecurityError("Custom local endpoint URL must not contain whitespace.")

    low = cleaned.lower()
    for banned in _BANNED_DOMAINS:
        if banned in low:
            raise OmniRouteSecurityError(f"Forbidden remote domain '{banned}' in custom endpoint: {cleaned}")

    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise OmniRouteSecurityError(f"Unsupported scheme '{scheme}'; only http/https allowed.")
    if parsed.username or parsed.password:
        raise OmniRouteSecurityError("Credentials must not be embedded in custom local endpoint URL.")

    host = (parsed.hostname or "").lower()
    if not host:
        raise OmniRouteSecurityError(f"Missing host in custom local endpoint URL: {cleaned}")

    try:
        port = parsed.port
    except ValueError as exc:
        raise OmniRouteSecurityError(f"Invalid port in custom local endpoint URL: {cleaned}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise OmniRouteSecurityError(f"Out-of-range port {port} in custom local endpoint URL.")

    if host in _LOOPBACK_HOSTS:
        is_loopback = True
        is_private_lan = False
    else:
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError as exc:
            raise OmniRouteSecurityError(
                f"Public or external hostname '{host}' is forbidden; enter localhost or a private LAN IP."
            ) from exc
        if ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast:
            raise OmniRouteSecurityError(f"Link-local, unspecified, or multicast IP '{host}' is forbidden.")
        if ip_obj.is_loopback:
            is_loopback = True
            is_private_lan = False
        elif ip_obj.is_private:
            is_loopback = False
            is_private_lan = True
        else:
            raise OmniRouteSecurityError(f"Public internet IP '{host}' is forbidden for local model endpoints.")

    return {
        "valid": True,
        "endpoint": cleaned,
        "scheme": scheme,
        "host": host,
        "port": port,
        "loopback": is_loopback,
        "is_private_lan": is_private_lan,
        "user_provided": True,
    }


def probe_custom_local_endpoint(
    url: str,
    *,
    user_provided: bool = True,
    timeout: float = 0.5,
) -> dict[str, Any]:
    """Validate and probe a user-supplied custom local/LAN LLM endpoint with 0 prompt payload."""
    validated = _validate_custom_local_endpoint(url, user_provided=user_provided)
    cleaned = str(validated["endpoint"])
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.path.rstrip("/").endswith("/api/tags"):
        probe_url = cleaned
    else:
        probe_url = _models_probe_url(cleaned)

    online, models = _probe_url_zero_payload(probe_url, timeout=timeout)
    return {
        **validated,
        "probe_url": probe_url,
        "daemon_online": online,
        "payload_bytes_sent": 0,
        "models": models,
    }


def probe_local_omniroute_models(
    endpoint: str = DEFAULT_OMNIROUTE_ENDPOINT,
    *,
    timeout: float = 0.5,
) -> dict[str, Any]:
    """Read-only GET /v1/models probe transmitting 0 prompt/code bytes."""
    validated = validate_omniroute_endpoint(endpoint)
    probe_url = _models_probe_url(str(validated["endpoint"]))
    fallback_models = list(DEFAULT_LOCAL_MODELS + DEFAULT_FREE_CLOUD_MODELS)

    req = urllib.request.Request(
        probe_url,
        data=None,
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            raw_body = resp.read(262_144).decode("utf-8", errors="replace")
        if status_code != 200:
            return {
                "daemon_online": False,
                "endpoint": validated["endpoint"],
                "probe_url": probe_url,
                "payload_bytes_sent": 0,
                "models": fallback_models,
                "source": "fallback_catalog",
            }
        parsed = json.loads(raw_body)
        raw_items = parsed.get("data") if isinstance(parsed, dict) else None
        if raw_items is None and isinstance(parsed, dict):
            raw_items = parsed.get("models")
        models: list[str] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, str) and item.strip():
                    models.append(item.strip())
                elif isinstance(item, dict):
                    mid = str(item.get("id") or item.get("name") or "").strip()
                    if mid:
                        models.append(mid)
        if not models:
            models = fallback_models
        return {
            "daemon_online": True,
            "endpoint": validated["endpoint"],
            "probe_url": probe_url,
            "payload_bytes_sent": 0,
            "models": models,
            "source": "live_daemon",
        }
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, ValueError):
        return {
            "daemon_online": False,
            "endpoint": validated["endpoint"],
            "probe_url": probe_url,
            "payload_bytes_sent": 0,
            "models": fallback_models,
            "source": "fallback_catalog",
        }


def _is_local_model_id(model_id: str) -> bool:
    low = model_id.strip().lower()
    return low.startswith(("ollama/", "lmstudio/", "local/")) or low.endswith(":local")


def _partition_models(models: list[str] | None) -> tuple[list[str], list[str]]:
    local_list = list(DEFAULT_LOCAL_MODELS)
    cloud_list = list(DEFAULT_FREE_CLOUD_MODELS)
    if models:
        for m in models:
            s = str(m).strip()
            if not s:
                continue
            if _is_local_model_id(s):
                if s not in local_list:
                    local_list.insert(0, s)
            else:
                if s not in cloud_list:
                    cloud_list.append(s)
    return local_list, cloud_list


def build_consent_prompt(
    task_id: str,
    *,
    models: list[str] | None = None,
    endpoint: str = DEFAULT_OMNIROUTE_ENDPOINT,
    trigger_reason: str = "subscription_exhausted",
    discovered_servers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a 3-choice ask_question prompt enforcing explicit task-scoped consent."""
    validated = validate_omniroute_endpoint(endpoint)
    local_models, free_cloud_models = _partition_models(models)
    local_sub_choices = [
        "Select auto-detected local model",
        "Enter custom IP address / URL for local model",
    ]
    return {
        "tool": "ask_question",
        "task_id": task_id,
        "endpoint": validated["endpoint"],
        "trigger_reason": trigger_reason,
        "recommended_default": "decline_preserve_privacy",
        "question": (
            f"Subscription quota/rate-limit detected for task '{task_id}'. "
            "No code or prompts were sent. Choose how to proceed:"
        ),
        "local_models": local_models,
        "free_cloud_models": free_cloud_models,
        "discovered_local_servers": discovered_servers or [],
        "local_selection_actions": local_sub_choices,
        "options": [
            {
                "id": "decline_preserve_privacy",
                "label": "(Recommended for sensitive repos) Decline OmniRoute & free models — preserve 100% data privacy and save checkpoint",
                "privacy_tier": "strict_no_external",
                "external_tokens_sent": 0,
                "checkpoint_saved": True,
                "reroute_allowed": False,
                "scope": "current-task",
            },
            {
                "id": "approve_local_only",
                "label": f"Use local model on {validated['endpoint']} (Select auto-detected local model or Enter custom IP address / URL for local model)",
                "privacy_tier": "local_only",
                "external_tokens_sent": 0,
                "reroute_allowed": True,
                "scope": "current-task",
                "models": local_models,
                "sub_choices": local_sub_choices,
                "custom_local_url_supported": True,
            },
            {
                "id": "approve_free_cloud",
                "label": f"Use OmniRoute on {validated['endpoint']} with a selected free cloud model (scoped to current-task)",
                "privacy_tier": "free_cloud",
                "reroute_allowed": True,
                "scope": "current-task",
                "models": free_cloud_models,
            },
        ],
    }


def build_opus_exhaustion_prompt(
    task_id: str | None = None,
    *,
    models: list[str] | None = None,
    endpoint: str = DEFAULT_OMNIROUTE_ENDPOINT,
    discovered_servers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return the 3-way fallback prompt when Claude Opus 5.5 credits exhaust during review."""
    validated = validate_omniroute_endpoint(endpoint)
    local_models, free_cloud_models = _partition_models(models)
    all_models = local_models + free_cloud_models
    local_sub_choices = [
        "Select auto-detected local model",
        "Enter custom IP address / URL for local model",
    ]
    return {
        "tool": "ask_question",
        "task_id": task_id or "opus-review",
        "endpoint": validated["endpoint"],
        "recommended_default": "neon_carbon",
        "question": (
            "Claude Opus 5.5 credits exhausted during opposing review. "
            "Select review fallback path:"
        ),
        "discovered_local_servers": discovered_servers or [],
        "local_selection_actions": local_sub_choices,
        "options": [
            {
                "id": "neon_carbon",
                "label": "(Recommended) Internal Deterministic Adversarial Engine + Gemini 4 Neon/Carbon High",
                "recommended": True,
                "privacy_tier": "internal_only",
                "external_tokens_sent": 0,
                "reroute_allowed": False,
            },
            {
                "id": "omniroute:<model>",
                "prefix": "omniroute:",
                "label": (
                    f"Route secret-redacted ARTIFACT + CONTRACT diff packet via {validated['endpoint']} "
                    "(Select auto-detected local model, Enter custom IP address / URL for local model, or pick free model)"
                ),
                "requires_consent": True,
                "requires_secret_redaction": True,
                "scope": "current-task",
                "models": all_models,
                "sub_choices": local_sub_choices,
                "custom_local_url_supported": True,
            },
            {
                "id": "decline_pause",
                "label": "Save review checkpoint and wait for Claude Opus 5.5 quota reset",
                "privacy_tier": "strict_no_external",
                "external_tokens_sent": 0,
                "checkpoint_saved": True,
                "reroute_allowed": False,
            },
        ],
    }


def _resolve_consent_path(state_path: Path | None = None, repo_root: Path | None = None) -> Path:
    if state_path is not None:
        return Path(state_path)
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    return base / ".asw" / "state" / "omniroute_consent.json"


def _load_consent_store(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"tasks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"tasks": {}}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".omniroute_consent_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def record_consent_decision(
    task_id: str,
    decision: str,
    *,
    selected_model: str | None = None,
    endpoint: str = DEFAULT_OMNIROUTE_ENDPOINT,
    user_provided_endpoint: bool = False,
    state_path: Path | None = None,
    repo_root: Path | None = None,
    checkpoint_path: str | None = None,
) -> dict[str, Any]:
    """Persist a task-scoped user consent decision atomically to .asw/state/omniroute_consent.json."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string.")
    tid = task_id.strip()

    if user_provided_endpoint:
        validated = _validate_custom_local_endpoint(endpoint, user_provided=True)
    else:
        validated = validate_omniroute_endpoint(endpoint)
    norm_decision = decision.strip()
    if norm_decision == "decline":
        norm_decision = "decline_preserve_privacy"
    if norm_decision not in VALID_CONSENT_DECISIONS:
        raise ValueError(f"Unsupported consent decision '{decision}'; expected one of {VALID_CONSENT_DECISIONS}.")

    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if norm_decision == "decline_preserve_privacy":
        receipt: dict[str, Any] = {
            "task_id": tid,
            "decision": norm_decision,
            "scope": "current-task",
            "privacy_tier": "strict_no_external",
            "selected_model": None,
            "endpoint": validated["endpoint"],
            "reroute_allowed": False,
            "external_tokens_sent": 0,
            "checkpoint_saved": True,
            "checkpoint_path": checkpoint_path or f".asw/state/checkpoints/{tid}.json",
            "recorded_at": timestamp,
        }
    elif norm_decision == "approve_local_only":
        chosen_model = (selected_model or DEFAULT_LOCAL_MODELS[0]).strip()
        if not _is_local_model_id(chosen_model):
            raise ValueError(
                f"approve_local_only requires a local model prefix (ollama/, lmstudio/, local/); got '{chosen_model}'."
            )
        receipt = {
            "task_id": tid,
            "decision": norm_decision,
            "scope": "current-task",
            "privacy_tier": "local_only",
            "selected_model": chosen_model,
            "endpoint": validated["endpoint"],
            "reroute_allowed": True,
            "external_tokens_sent": 0,
            "checkpoint_saved": False,
            "recorded_at": timestamp,
        }
    else:  # approve_free_cloud
        if not selected_model or not str(selected_model).strip():
            raise ValueError("selected_model is required for approve_free_cloud.")
        receipt = {
            "task_id": tid,
            "decision": norm_decision,
            "scope": "current-task",
            "privacy_tier": "free_cloud",
            "selected_model": str(selected_model).strip(),
            "endpoint": validated["endpoint"],
            "reroute_allowed": True,
            "external_tokens_sent": 0,
            "checkpoint_saved": False,
            "recorded_at": timestamp,
        }

    target = _resolve_consent_path(state_path=state_path, repo_root=repo_root)
    store = _load_consent_store(target)
    store["tasks"][tid] = receipt
    store["updated_at"] = timestamp
    _atomic_write_json(target, store)
    return receipt


def evaluate_omniroute_fallback(
    task_id: str,
    *,
    signal: str | dict[str, Any] | None = None,
    endpoint: str = DEFAULT_OMNIROUTE_ENDPOINT,
    config: dict[str, Any] | None = None,
    auto_switch: bool = False,
    strict: bool = False,
    state_path: Path | None = None,
    repo_root: Path | None = None,
    probe_daemon: bool = False,
) -> dict[str, Any]:
    """Evaluate OmniRoute fallback without ever auto-switching without task-scoped consent."""
    del auto_switch  # Non-negotiable invariant: caller auto_switch=True NEVER bypasses consent.
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string.")
    tid = task_id.strip()

    validated = validate_omniroute_endpoint(endpoint, config=config)
    exhaustion_detected = detect_subscription_exhaustion(signal)

    consent_file = _resolve_consent_path(state_path=state_path, repo_root=repo_root)
    store = _load_consent_store(consent_file)
    receipt = store.get("tasks", {}).get(tid)

    if isinstance(receipt, dict) and receipt.get("scope") == "current-task" and receipt.get("task_id") == tid:
        dec = receipt.get("decision")
        if dec == "decline_preserve_privacy" or receipt.get("reroute_allowed") is False:
            return {
                "status": "USER_DECLINED",
                "auto_switched": False,
                "reroute_allowed": False,
                "consent_required": False,
                "task_id": tid,
                "endpoint": validated["endpoint"],
                "exhaustion_detected": exhaustion_detected,
                "external_tokens_sent": 0,
                "checkpoint_saved": True,
                "privacy_tier": "strict_no_external",
                "selected_model": None,
            }
        if dec in ("approve_local_only", "approve_free_cloud") and receipt.get("reroute_allowed") is True:
            stored_endpoint = str(receipt.get("endpoint") or "").strip()
            stored_valid = False
            if stored_endpoint:
                try:
                    if dec == "approve_local_only":
                        _validate_custom_local_endpoint(stored_endpoint, user_provided=True)
                    else:
                        validate_omniroute_endpoint(stored_endpoint, config=config)
                    stored_valid = True
                except OmniRouteSecurityError:
                    stored_valid = False
            if stored_valid:
                return {
                    "status": "CONSENT_APPROVED",
                    "auto_switched": False,
                    "reroute_allowed": True,
                    "consent_required": False,
                    "task_id": tid,
                    "endpoint": stored_endpoint,
                    "exhaustion_detected": exhaustion_detected,
                    "external_tokens_sent": 0,
                    "privacy_tier": receipt.get("privacy_tier"),
                    "selected_model": receipt.get("selected_model"),
                    "scope": "current-task",
                }

    if strict:
        raise ConsentRequiredError(
            f"Explicit user consent required before OmniRoute fallback for task '{tid}' (auto-switch forbidden)."
        )

    probe_info = (
        probe_local_omniroute_models(str(validated["endpoint"]))
        if probe_daemon
        else {
            "daemon_online": False,
            "payload_bytes_sent": 0,
            "models": list(DEFAULT_LOCAL_MODELS + DEFAULT_FREE_CLOUD_MODELS),
        }
    )
    consent_prompt = build_consent_prompt(
        tid,
        models=probe_info["models"],
        endpoint=str(validated["endpoint"]),
    )
    return {
        "status": "AWAITING_USER_CONSENT",
        "auto_switched": False,
        "reroute_allowed": False,
        "consent_required": True,
        "task_id": tid,
        "endpoint": validated["endpoint"],
        "exhaustion_detected": exhaustion_detected,
        "external_tokens_sent": 0,
        "payload_bytes_sent": probe_info.get("payload_bytes_sent", 0),
        "daemon_online": probe_info.get("daemon_online", False),
        "consent_prompt": consent_prompt,
    }


def redact_payload_secrets(text: str) -> str:
    """Scrub API keys, tokens, PEM blocks, secret env lines, and RFC1918 LAN IPs."""
    if not isinstance(text, str) or not text:
        return ""
    redacted = text
    for pat, repl in _SECRET_REDACTION_PATTERNS:
        redacted = pat.sub(repl, redacted)
    return redacted


def _parse_env_file(env_path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        parsed[key.strip()] = val.strip().strip("\"'")
    return parsed


def run_security_check(
    *,
    env_file: Path | None = None,
    config_path: Path | None = None,
    endpoint: str = DEFAULT_OMNIROUTE_ENDPOINT,
) -> dict[str, Any]:
    """Audit OmniRoute endpoint, .env secrets, CORS_ORIGIN, and banned MITM/wreq-js flags."""
    violations: list[str] = []

    try:
        validate_omniroute_endpoint(endpoint)
    except OmniRouteSecurityError as exc:
        violations.append(str(exc))

    env_checked = False
    if env_file is not None and env_file.is_file():
        env_checked = True
        env_vars = _parse_env_file(env_file)
        for sec_key in _SECRET_ENV_KEYS:
            if sec_key in env_vars:
                val = env_vars[sec_key]
                if val.lower() in _WEAK_SECRET_VALUES or len(val) < 16:
                    violations.append(f"Weak or placeholder secret for {sec_key} in {env_file.name}")
            else:
                violations.append(f"Missing required secret {sec_key} in {env_file.name}")

        cors_val = env_vars.get("CORS_ORIGIN", "")
        if cors_val.strip() == "*":
            violations.append(f"Forbidden wildcard CORS_ORIGIN=* in {env_file.name}")

        for k, v in env_vars.items():
            low_k = k.lower()
            low_v = v.lower()
            if low_k in ("mitm", "wreq_js", "wreq-js", "tls_spoofing") and _is_truthy(v):
                violations.append(f"Forbidden flag {k}={v} in {env_file.name}")
            if any(b in low_v for b in _BANNED_DOMAINS):
                violations.append(f"Forbidden remote domain in {k} in {env_file.name}")
    elif env_file is not None and not env_file.exists():
        violations.append(f"Specified env file does not exist: {env_file}")

    cfg_checked = False
    if config_path is not None:
        if not config_path.is_file():
            violations.append(f"Specified config file does not exist: {config_path}")
        else:
            cfg_checked = True
            try:
                cfg_data = json.loads(config_path.read_text(encoding="utf-8"))
                validate_omniroute_endpoint(endpoint, config=cfg_data if isinstance(cfg_data, dict) else {"raw": cfg_data})
            except (json.JSONDecodeError, OmniRouteSecurityError) as exc:
                violations.append(str(exc))

    return {
        "ok": len(violations) == 0,
        "endpoint": endpoint,
        "env_checked": env_checked,
        "config_checked": cfg_checked,
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OmniRoute Loopback & Consent Security Guard (#202).")
    parser.add_argument("--check", action="store_true", help="Check subscription exhaustion and consent state.")
    parser.add_argument("--opus-prompt", action="store_true", help="Emit 3-way Claude Opus 5.5 exhaustion prompt.")
    parser.add_argument("--consent-prompt", action="store_true", help="Emit 3-way OmniRoute consent prompt.")
    parser.add_argument("--probe", action="store_true", help="Probe local loopback /v1/models with 0 payload bytes.")
    parser.add_argument("--discover-local", action="store_true", help="Auto-discover running local LLM servers on 127.0.0.1 with 0 payload bytes.")
    parser.add_argument("--custom-local-url", default=None, help="Validate and probe a user-supplied custom local/LAN LLM endpoint.")
    parser.add_argument("--record-consent", action="store_true", help="Record task-scoped user consent decision.")
    parser.add_argument("--security-check", action="store_true", help="Audit .env/config/endpoint security rules.")
    parser.add_argument("--redact", action="store_true", help="Redact secrets and LAN IPs from --text.")
    parser.add_argument("--task-id", default="current-task", help="Task identifier for scoped consent.")
    parser.add_argument("--decision", default=None, help="Consent decision: decline_preserve_privacy|approve_local_only|approve_free_cloud.")
    parser.add_argument("--model", default=None, help="Selected model ID when approving OmniRoute.")
    parser.add_argument("--text", default="", help="Input text or error string to inspect/redact.")
    parser.add_argument("--endpoint", default=DEFAULT_OMNIROUTE_ENDPOINT, help="Loopback OmniRoute endpoint URL.")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional .env file for --security-check.")
    parser.add_argument("--config", type=Path, default=None, help="Optional JSON config file for --security-check.")
    parser.add_argument("--state-path", type=Path, default=None, help="Override omniroute_consent.json path.")
    parser.add_argument("--probe-daemon", action="store_true", help="Probe local daemon during --check.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    try:
        if args.security_check:
            res = run_security_check(env_file=args.env_file, config_path=args.config, endpoint=args.endpoint)
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1

        if args.redact:
            red = redact_payload_secrets(args.text)
            if args.json:
                print(json.dumps({"redacted": red}, indent=2))
            else:
                print(red)
            return 0

        if args.discover_local:
            res = discover_local_model_endpoints()
            print(json.dumps(res, indent=2))
            return 0

        if args.record_consent and not args.decision:
            raise ValueError("--decision is required with --record-consent")

        if args.custom_local_url:
            res = probe_custom_local_endpoint(args.custom_local_url, user_provided=True)
            if args.record_consent:
                receipt = record_consent_decision(
                    args.task_id,
                    args.decision,
                    selected_model=args.model,
                    endpoint=args.custom_local_url,
                    user_provided_endpoint=True,
                    state_path=args.state_path,
                )
                res["consent_receipt"] = receipt
            print(json.dumps(res, indent=2))
            return 0

        if args.opus_prompt:
            res = build_opus_exhaustion_prompt(task_id=args.task_id, endpoint=args.endpoint)
            print(json.dumps(res, indent=2))
            return 0

        if args.consent_prompt:
            res = build_consent_prompt(args.task_id, endpoint=args.endpoint)
            print(json.dumps(res, indent=2))
            return 0

        if args.probe:
            res = probe_local_omniroute_models(args.endpoint)
            print(json.dumps(res, indent=2))
            return 0

        if args.record_consent:
            if not args.decision:
                raise ValueError("--decision is required with --record-consent")
            res = record_consent_decision(
                args.task_id,
                args.decision,
                selected_model=args.model,
                endpoint=args.endpoint,
                state_path=args.state_path,
            )
            print(json.dumps(res, indent=2))
            return 0

        if args.check:
            res = evaluate_omniroute_fallback(
                args.task_id,
                signal=args.text,
                endpoint=args.endpoint,
                state_path=args.state_path,
                probe_daemon=args.probe_daemon,
            )
            print(json.dumps(res, indent=2))
            return 0

        parser.print_help()
        return 0
    except (OmniRouteSecurityError, ConsentRequiredError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
