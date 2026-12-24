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
import http.client
import inspect
import ipaddress
import json
import math
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

DEFAULT_OMNIROUTE_ENDPOINT = "http://127.0.0.1:20128/v1"
DEFAULT_CRITICAL_QUOTA_PCT = 3.0
DEFAULT_QUOTA_SNAPSHOT_MAX_AGE_SECONDS = 1800.0
DEFAULT_LOCAL_DISCOVERY_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("strata", "http://127.0.0.1:8090/v1/models", "http://127.0.0.1:8090/v1"),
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
    re.compile(r"\byour\s+quota\s+has\s+reached\b", re.IGNORECASE),
    re.compile(r"\bindividual\s+quota\s+reached\b", re.IGNORECASE),
    re.compile(r"\bsubscription_limit_reached\b", re.IGNORECASE),
    re.compile(r"\brate_limit_exceeded\b", re.IGNORECASE),
    re.compile(r"\bANTIGRAVITY_SUBSCRIPTION_EXHAUSTED\s*=\s*(?:1|true|yes)\b", re.IGNORECASE),
)

_BANNED_DOMAINS: tuple[str, ...] = (
    "omniroute.online",
    "trycloudflare.com",
)
_LOCAL_HOSTNAME_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".lan",
    ".home.arpa",
    ".internal",
    ".localdomain",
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


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _resolve_critical_quota_pct(critical_threshold_pct: float | None = None) -> float:
    explicit = _finite_float(critical_threshold_pct)
    if explicit is not None:
        return max(0.0, min(100.0, explicit))
    env_val = _finite_float(os.environ.get("ASW_CRITICAL_QUOTA_PCT"))
    if env_val is not None:
        return max(0.0, min(100.0, env_val))
    return DEFAULT_CRITICAL_QUOTA_PCT


def _format_reset_seconds(seconds: float | int | None) -> str:
    raw = _finite_float(seconds)
    if raw is None or raw <= 0:
        return ""
    total = int(raw)
    days = total // 86400
    hours = (total % 86400) // 3600
    minutes = (total % 3600) // 60
    if days > 0:
        return f"{days}d{hours}h"
    if hours > 0:
        return f"{hours}h{minutes}m"
    return f"{max(1, minutes)}m"


def _format_pct(value: float) -> str:
    rounded = round(float(value), 2)
    text = f"{rounded:.2f}".rstrip("0").rstrip(".")
    return text if text else "0"


def _parse_timestamp_epoch(node: dict[str, Any]) -> float | None:
    for key in ("ts", "timestamp", "recorded_at", "recordedAt", "updated_at", "updatedAt", "captured_at"):
        raw = node.get(key)
        if raw is None:
            continue
        num = _finite_float(raw)
        if num is not None and num > 0:
            return num / 1000.0 if num > 1e11 else num
        if isinstance(raw, str) and raw.strip():
            s = raw.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def _extract_row_remaining_and_reset(row: dict[str, Any]) -> tuple[float | None, float | None, str]:
    rem: float | None = None
    for key in ("remaining_pct", "remaining_percentage", "remainingPercentage", "remaining_percent", "remainingPercent"):
        cand = _finite_float(row.get(key))
        if cand is not None:
            rem = max(0.0, min(100.0, cand))
            break
    if rem is None:
        for key in ("used_pct", "used_percentage", "usedPercentage", "percentage"):
            cand = _finite_float(row.get(key))
            if cand is not None:
                rem = max(0.0, min(100.0, 100.0 - cand))
                break

    reset_sec: float | None = None
    for key in ("refreshes_in_seconds", "refreshesInSeconds", "reset_in_seconds", "resetSeconds"):
        cand = _finite_float(row.get(key))
        if cand is not None and cand > 0:
            reset_sec = cand
            break

    label = ""
    for key in ("model", "display_name", "displayName", "name", "id"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            label = val.strip()
            break
    return rem, reset_sec, label


def evaluate_quota_telemetry(
    payload_or_snapshot: dict[str, Any] | str | Path | None = None,
    critical_threshold_pct: float | None = None,
    *,
    max_age_seconds: float = DEFAULT_QUOTA_SNAPSHOT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Extract remaining quota %, reset window, staleness, and <=3% critical threshold status."""
    threshold = _resolve_critical_quota_pct(critical_threshold_pct)
    empty_res: dict[str, Any] = {
        "has_telemetry": False,
        "remaining_pct": None,
        "used_pct": None,
        "critical_threshold_pct": threshold,
        "is_critical": False,
        "is_exhausted": False,
        "stale": False,
        "age_seconds": None,
        "reset_in_seconds": None,
        "reset_display": "",
        "source": "none",
        "model": "",
    }

    data: dict[str, Any] | None = None
    source = "none"
    if isinstance(payload_or_snapshot, dict):
        data = payload_or_snapshot
        source = str(data.get("source") or "payload")
    elif isinstance(payload_or_snapshot, Path):
        if payload_or_snapshot.is_file():
            try:
                loaded = json.loads(payload_or_snapshot.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
                    source = "snapshot_file"
            except (OSError, json.JSONDecodeError):
                data = None
    elif isinstance(payload_or_snapshot, str) and payload_or_snapshot.strip():
        raw_str = payload_or_snapshot.strip()
        if raw_str.startswith("{"):
            try:
                loaded = json.loads(raw_str)
                if isinstance(loaded, dict):
                    data = loaded
                    source = "json_text"
            except json.JSONDecodeError:
                data = None
        else:
            cand_path = Path(raw_str)
            if cand_path.is_file():
                try:
                    loaded = json.loads(cand_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                        source = "snapshot_file"
                except (OSError, json.JSONDecodeError):
                    data = None

    if data is not None:
        ts_epoch = _parse_timestamp_epoch(data)
        age_seconds: float | None = None
        if ts_epoch is not None:
            age_seconds = max(0.0, time.time() - ts_epoch)
            if age_seconds > max_age_seconds:
                return {
                    **empty_res,
                    "stale": True,
                    "age_seconds": round(age_seconds, 2),
                    "source": source,
                }

        candidates: list[tuple[float, float | None, str]] = []

        # 1. Direct top-level scalar fields (e.g. snapshot JSON)
        top_rem, top_reset, top_model = _extract_row_remaining_and_reset(data)
        if top_rem is not None:
            candidates.append((top_rem, top_reset, top_model))

        # 2. Model quota arrays across Antigravity statusline/hook shapes
        usage = data.get("usage") or data.get("model_usage") or data.get("modelUsage") or {}
        if not isinstance(usage, dict):
            usage = {}
        rows: list[Any] = []
        for container in (
            data.get("model_quota"),
            data.get("modelQuota"),
            data.get("model_quotas"),
            data.get("modelQuotas"),
            usage.get("model_quota"),
            usage.get("modelQuota"),
            usage.get("model_quotas"),
            usage.get("modelQuotas"),
            usage.get("models"),
        ):
            if isinstance(container, list) and container:
                rows = container
                break

        active_model_name = ""
        if isinstance(data.get("model"), dict):
            active_model_name = str(
                data["model"].get("display_name")
                or data["model"].get("displayName")
                or data["model"].get("id")
                or ""
            ).strip().lower()
        elif isinstance(data.get("model"), str):
            active_model_name = data["model"].strip().lower()

        row_entries: list[tuple[float, float | None, str]] = []
        matched_entries: list[tuple[float, float | None, str]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            r_rem, r_reset, r_label = _extract_row_remaining_and_reset(item)
            if r_rem is not None:
                entry = (r_rem, r_reset, r_label)
                row_entries.append(entry)
                if active_model_name and r_label and (
                    active_model_name in r_label.lower() or r_label.lower() in active_model_name
                ):
                    matched_entries.append(entry)

        if matched_entries:
            candidates.extend(matched_entries)
        elif row_entries:
            candidates.extend(row_entries)

        # 3. Windowed quota objects (5h / five_hour / weekly / 1w)
        quota_obj = data.get("quota") or data.get("quotas")
        if isinstance(quota_obj, dict):
            for w_key in ("five_hour", "fiveHour", "5h", "weekly", "one_week", "1w"):
                w_val = quota_obj.get(w_key)
                if isinstance(w_val, dict):
                    w_rem, w_reset, _ = _extract_row_remaining_and_reset(w_val)
                    if w_rem is not None:
                        candidates.append((w_rem, w_reset, w_key))

        if candidates:
            best_rem, best_reset, best_model = min(candidates, key=lambda c: c[0])
            if best_reset is None:
                for _, cand_reset, _ in candidates:
                    if cand_reset is not None and cand_reset > 0:
                        best_reset = cand_reset
                        break
            return {
                "has_telemetry": True,
                "remaining_pct": round(best_rem, 4),
                "used_pct": round(100.0 - best_rem, 4),
                "critical_threshold_pct": threshold,
                "is_critical": 0.0 <= best_rem <= threshold,
                "is_exhausted": best_rem <= 0.0,
                "stale": False,
                "age_seconds": round(age_seconds, 2) if age_seconds is not None else None,
                "reset_in_seconds": best_reset,
                "reset_display": _format_reset_seconds(best_reset),
                "source": source,
                "model": best_model or top_model,
            }

    # 4. Fallback to ASW_QUOTA_REMAINING_PCT env var when payload is None or had no telemetry
    if payload_or_snapshot is None or (isinstance(data, dict) and not data):
        env_rem = _finite_float(os.environ.get("ASW_QUOTA_REMAINING_PCT"))
        if env_rem is not None:
            clamped = max(0.0, min(100.0, env_rem))
            return {
                "has_telemetry": True,
                "remaining_pct": round(clamped, 4),
                "used_pct": round(100.0 - clamped, 4),
                "critical_threshold_pct": threshold,
                "is_critical": 0.0 <= clamped <= threshold,
                "is_exhausted": clamped <= 0.0,
                "stale": False,
                "age_seconds": None,
                "reset_in_seconds": None,
                "reset_display": "",
                "source": "env_ASW_QUOTA_REMAINING_PCT",
                "model": "",
            }

    return empty_res


def detect_critical_quota_minimum(
    payload_or_snapshot: dict[str, Any] | str | Path | None = None,
    critical_threshold_pct: float | None = None,
) -> bool:
    """Return True when live/snapshot remaining quota is <= critical threshold (default 3.0%)."""
    return bool(evaluate_quota_telemetry(payload_or_snapshot, critical_threshold_pct)["is_critical"])


_CZECH_DIACRITIC_RE = re.compile(r"[ěščřžůďťňĚŠČŘŽŮĎŤŇ]")
_CZECH_KEYWORD_RE = re.compile(
    r"(?<![A-Za-z0-9_\u00c0-\u024f])(?:oprav|vytvo[řr]|p[řr]idej|zkontroluj|spus[ťt]|ud[ěe]lej|kv[óo]ta|úkol|chybu|p[řr]ihl[áa][šs]en[íi]|pros[íi]m|m[ůu][žz]e[šs]|nechci|pou[žz]ij)(?![A-Za-z0-9_\u00c0-\u024f])",
    re.IGNORECASE,
)


def _normalize_ui_lang(raw_lang: str | None) -> str | None:
    val = str(raw_lang or "").strip().lower()
    if not val or val == "auto":
        return None
    if re.match(r"^(?:cs|cz|czech)(?:[-_]|$)", val):
        return "cs"
    return "en"


def detect_prompt_language(user_prompt: str | None = None, lang: str | None = None) -> str:
    """Resolve UI prompt language ('en' default for global community, 'cs' for Czech tasks/flags)."""
    explicit = _normalize_ui_lang(lang)
    if explicit is not None:
        return explicit

    env_raw = str(os.environ.get("ASW_UI_LANG") or "").strip().lower()
    if env_raw and env_raw != "auto":
        if re.match(r"^(?:cs|cz|czech)(?:[-_]|$)", env_raw):
            return "cs"
        if re.match(r"^(?:en|english)(?:[-_]|$)", env_raw):
            return "en"

    text = str(user_prompt or "").strip()
    if text and (_CZECH_DIACRITIC_RE.search(text) or _CZECH_KEYWORD_RE.search(text)):
        return "cs"
    return "en"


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
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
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


def _probe_url_zero_payload(
    probe_url: str,
    *,
    timeout: float = 0.35,
    host_header: str | None = None,
) -> tuple[bool, list[str]]:
    parsed = urllib.parse.urlsplit(probe_url)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or ""
    if not host:
        return False, []
    port = parsed.port
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    headers = {"Accept": "application/json"}
    if host_header:
        headers["Host"] = host_header

    conn: http.client.HTTPConnection | None = None
    try:
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port=port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
        conn.request("GET", path, body=None, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            return False, []
        raw_body = resp.read(262_144).decode("utf-8", errors="replace")
        parsed_json = json.loads(raw_body)
        return True, _extract_models_from_json(parsed_json)
    except (http.client.HTTPException, OSError, TimeoutError, json.JSONDecodeError, ValueError):
        return False, []
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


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

    with ThreadPoolExecutor(max_workers=max(1, min(8, len(validated_targets)))) as pool:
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


_RFC1918_IPV4_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network(".".join(["192", "168", "0", "0"]) + "/16"),
)
_IPV6_ULA_NETWORK = ipaddress.IPv6Network("fc00::/7")
_IPV4_LIMITED_BROADCAST = ipaddress.IPv4Address("255.255.255.255")


def _unwrap_ip_address(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_forbidden_special_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj == _IPV4_LIMITED_BROADCAST:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and (ip_obj.sixtofour is not None or ip_obj.teredo is not None):
        return True
    return False


def _is_strict_private_lan_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip_obj = _unwrap_ip_address(ip_obj)
    if _is_forbidden_special_ip(ip_obj) or ip_obj.is_loopback:
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return any(ip_obj in net for net in _RFC1918_IPV4_NETWORKS)
    return ip_obj in _IPV6_ULA_NETWORK


def _host_in_etc_hosts(host: str) -> bool:
    hosts_path = (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "drivers" / "etc" / "hosts"
        if os.name == "nt"
        else Path("/etc/hosts")
    )
    try:
        if not hosts_path.is_file():
            return False
        for line in hosts_path.read_text(encoding="utf-8", errors="replace").splitlines():
            clean = line.split("#", 1)[0].strip()
            if not clean:
                continue
            parts = clean.split()
            if len(parts) >= 2 and any(alias.lower() == host for alias in parts[1:]):
                return True
    except OSError:
        return False
    return False


def _is_local_domain_name(host: str) -> bool:
    if "." not in host:
        return True
    if any(host.endswith(suffix) for suffix in _LOCAL_HOSTNAME_SUFFIXES):
        return True
    return _host_in_etc_hosts(host)


def _resolve_host_ips(
    host: str,
    port: int | None,
    dns_resolver: Any | None = None,
) -> list[str]:
    if dns_resolver is not None:
        try:
            sig = inspect.signature(dns_resolver)
            pos_params = [
                p for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
            raw_entries = dns_resolver(host, port) if (len(pos_params) >= 2 and not has_varargs) else dns_resolver(host)
        except (ValueError, TypeError):
            raw_entries = dns_resolver(host)
    else:
        raw_entries = socket.getaddrinfo(host, port or 0, type=socket.SOCK_STREAM)

    ips: list[str] = []
    for entry in raw_entries or ():
        if isinstance(entry, (tuple, list)) and len(entry) >= 5 and isinstance(entry[4], (tuple, list)) and entry[4]:
            ip_str = str(entry[4][0]).strip()
        else:
            ip_str = str(entry).strip()
        if "%" in ip_str:
            ip_str = ip_str.split("%", 1)[0]
        if ip_str and ip_str not in ips:
            ips.append(ip_str)
    return ips


def _validate_custom_local_endpoint(
    url: str,
    *,
    user_provided: bool,
    dns_resolver: Any | None = None,
) -> dict[str, Any]:
    """Validate user-provided custom loopback, private RFC1918 LAN IP, or DNS-verified local/LAN hostname."""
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

    resolved_ips: list[str] = []
    host_is_ip_literal = False
    if host in _LOOPBACK_HOSTS:
        is_loopback = True
        is_private_lan = False
        resolved_ips = [host]
    else:
        try:
            ip_obj = _unwrap_ip_address(ipaddress.ip_address(host))
            host_is_ip_literal = True
        except ValueError:
            ip_obj = None

        if ip_obj is not None:
            if _is_forbidden_special_ip(ip_obj):
                raise OmniRouteSecurityError(f"Reserved, link-local, unspecified, or multicast IP '{host}' is forbidden.")
            if ip_obj.is_loopback:
                is_loopback = True
                is_private_lan = False
            elif _is_strict_private_lan_ip(ip_obj):
                is_loopback = False
                is_private_lan = True
            else:
                raise OmniRouteSecurityError(f"Non-RFC1918 or public IP '{host}' is forbidden for local model endpoints.")
            resolved_ips = [str(ip_obj)]
        else:
            if not _is_local_domain_name(host):
                raise OmniRouteSecurityError(
                    f"Public or external hostname '{host}' is forbidden; enter localhost, a private LAN IP, or a local/LAN domain."
                )
            try:
                resolved_ips = _resolve_host_ips(host, port, dns_resolver=dns_resolver)
            except (OSError, socket.gaierror, ValueError) as exc:
                raise OmniRouteSecurityError(
                    f"Local hostname '{host}' failed DNS resolution: {exc}"
                ) from exc
            if not resolved_ips:
                raise OmniRouteSecurityError(
                    f"Local hostname '{host}' did not resolve to any loopback or private IP."
                )
            saw_private = False
            for ip_str in resolved_ips:
                try:
                    resolved_ip = _unwrap_ip_address(ipaddress.ip_address(ip_str))
                except ValueError as exc:
                    raise OmniRouteSecurityError(
                        f"Local hostname '{host}' resolved to invalid address '{ip_str}'."
                    ) from exc
                if _is_forbidden_special_ip(resolved_ip):
                    raise OmniRouteSecurityError(
                        f"Local hostname '{host}' resolved to forbidden reserved/link-local/unspecified/multicast IP '{ip_str}'."
                    )
                if resolved_ip.is_loopback:
                    continue
                if _is_strict_private_lan_ip(resolved_ip):
                    saw_private = True
                else:
                    raise OmniRouteSecurityError(
                        f"Local hostname '{host}' resolved to non-RFC1918 or public IP '{ip_str}', which is forbidden."
                    )
            is_loopback = not saw_private
            is_private_lan = saw_private

    return {
        "valid": True,
        "endpoint": cleaned,
        "scheme": scheme,
        "host": host,
        "port": port,
        "loopback": is_loopback,
        "is_private_lan": is_private_lan,
        "host_is_ip_literal": host_is_ip_literal,
        "resolved_ips": resolved_ips,
        "user_provided": True,
    }


def _build_pinned_probe_request(
    probe_url: str,
    validated: dict[str, Any],
) -> tuple[str, str | None]:
    """Use validated resolved IP for HTTP hostname probes to prevent DNS rebinding and support injected resolvers."""
    if validated.get("scheme") != "http":
        return probe_url, None
    host = str(validated.get("host") or "")
    if host in _LOOPBACK_HOSTS or validated.get("host_is_ip_literal"):
        return probe_url, None
    resolved_ips = validated.get("resolved_ips") or []
    if not resolved_ips:
        return probe_url, None
    target_ip = str(resolved_ips[0])
    netloc_ip = f"[{target_ip}]" if ":" in target_ip else target_ip
    port = validated.get("port")
    pinned_netloc = f"{netloc_ip}:{port}" if port is not None else netloc_ip
    parsed = urllib.parse.urlsplit(probe_url)
    pinned_url = urllib.parse.urlunsplit((parsed.scheme, pinned_netloc, parsed.path, parsed.query, ""))
    return pinned_url, parsed.netloc


def probe_custom_local_endpoint(
    url: str,
    *,
    user_provided: bool = True,
    timeout: float = 0.5,
    dns_resolver: Any | None = None,
) -> dict[str, Any]:
    """Validate and probe a user-supplied custom local/LAN LLM endpoint with 0 prompt payload."""
    validated = _validate_custom_local_endpoint(url, user_provided=user_provided, dns_resolver=dns_resolver)
    cleaned = str(validated["endpoint"])
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.path.rstrip("/").endswith("/api/tags"):
        probe_url = cleaned
    else:
        probe_url = _models_probe_url(cleaned)

    connect_url, host_header = _build_pinned_probe_request(probe_url, validated)
    online, models = _probe_url_zero_payload(connect_url, timeout=timeout, host_header=host_header)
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


_CLOUD_MODEL_PREFIXES: tuple[str, ...] = (
    "openrouter/",
    "free/",
    "gemini-",
    "claude-",
    "gpt-",
    "openai/",
    "anthropic/",
    "google/",
)
_FREE_CLOUD_MODEL_SET = frozenset(m.lower() for m in DEFAULT_FREE_CLOUD_MODELS)


def _is_cloud_model_id(model_id: str) -> bool:
    low = model_id.strip().lower()
    return low in _FREE_CLOUD_MODEL_SET or low.startswith(_CLOUD_MODEL_PREFIXES)


def _is_local_model_id(
    model_id: str,
    *,
    local_endpoint: str | None = None,
    discovered_models: list[str] | tuple[str, ...] | set[str] | None = None,
) -> bool:
    low = model_id.strip().lower()
    if not low:
        return False
    if low.startswith(("ollama/", "lmstudio/", "local/")) or low.endswith(":local"):
        return True
    if _is_cloud_model_id(low):
        return False
    if discovered_models and any(str(m).strip().lower() == low for m in discovered_models):
        return True
    if local_endpoint:
        try:
            _validate_custom_local_endpoint(local_endpoint, user_provided=True)
            return True
        except OmniRouteSecurityError:
            return False
    return False


def _collect_discovered_models(discovered_servers: list[dict[str, Any]] | None) -> list[str]:
    found: list[str] = []
    for srv in discovered_servers or ():
        if isinstance(srv, dict):
            for m in srv.get("models") or ():
                s = str(m).strip()
                if s and s not in found:
                    found.append(s)
    return found


def _partition_models(
    models: list[str] | None,
    *,
    local_endpoint: str | None = None,
    discovered_models: list[str] | tuple[str, ...] | set[str] | None = None,
) -> tuple[list[str], list[str]]:
    local_list = list(DEFAULT_LOCAL_MODELS)
    cloud_list = list(DEFAULT_FREE_CLOUD_MODELS)
    if models:
        for m in models:
            s = str(m).strip()
            if not s:
                continue
            if _is_local_model_id(s, local_endpoint=local_endpoint, discovered_models=discovered_models):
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
    remaining_pct: float | None = None,
    reset_in_seconds: float | None = None,
    critical_threshold_pct: float | None = None,
    critical_quota_detected: bool = False,
    lang: str | None = None,
    user_prompt: str | None = None,
) -> dict[str, Any]:
    """Return a 3-choice ask_question prompt enforcing explicit task-scoped consent."""
    validated = validate_omniroute_endpoint(endpoint)
    local_ep = endpoint if str(validated["endpoint"]).rstrip("/") != DEFAULT_OMNIROUTE_ENDPOINT.rstrip("/") else None
    local_models, free_cloud_models = _partition_models(
        models, local_endpoint=local_ep, discovered_models=_collect_discovered_models(discovered_servers)
    )
    resolved_lang = detect_prompt_language(user_prompt, lang=lang)
    is_critical = bool(critical_quota_detected or trigger_reason == "critical_quota_minimum")
    resolved_threshold = _resolve_critical_quota_pct(critical_threshold_pct)
    effective_reason = "critical_quota_minimum" if is_critical else trigger_reason

    rem_num = _finite_float(remaining_pct)
    reset_str = _format_reset_seconds(reset_in_seconds)

    if resolved_lang == "cs":
        local_sub_choices = [
            "Vybrat automaticky detekovaný lokální model",
            "Zadat vlastní IP adresu / URL lokálního modelu",
        ]
        if is_critical:
            if rem_num is not None:
                rem_str = _format_pct(rem_num)
                detail = f" (zbývá {rem_str}%{f', reset za {reset_str}' if reset_str else ''})"
            else:
                detail = f" (<= {_format_pct(resolved_threshold)}%{f', reset za {reset_str}' if reset_str else ''})"
            question = (
                f"Vaše kvóta dosáhla kritického minima{detail} pro úlohu '{task_id}'. "
                "Žádný kód ani prompty nebyly nikam odeslány. "
                "Vyberte prosím další postup — lokální model, vlastní IP/URL, free OmniRoute model, nebo uložení checkpointu:"
            )
        else:
            question = (
                f"Detekováno vyčerpání kvóty / rate-limit pro úlohu '{task_id}'. "
                "Žádný kód ani prompty nebyly nikam odeslány. Vyberte prosím další postup:"
            )
        opt_decline = "(Doporučeno pro citlivá repa) Odmítnout OmniRoute i free modely — zachovat 100% soukromí dat a uložit checkpoint"
        opt_local = f"Použít lokální model na {validated['endpoint']} (vybrat automaticky detekovaný model nebo zadat vlastní IP/URL)"
        opt_cloud = f"Použít OmniRoute na {validated['endpoint']} s vybraným free cloud modelem (jen pro tuto úlohu)"
    else:
        local_sub_choices = [
            "Select auto-detected local model",
            "Enter custom IP address / URL for local model",
        ]
        if is_critical:
            if rem_num is not None:
                rem_str = _format_pct(rem_num)
                detail = f" ({rem_str}% remaining{f', resets in {reset_str}' if reset_str else ''})"
            else:
                detail = f" (<= {_format_pct(resolved_threshold)}% remaining{f', resets in {reset_str}' if reset_str else ''})"
            question = (
                f"Your quota has reached a critical minimum{detail} for task '{task_id}'. "
                "No code or prompts were sent. "
                "Choose how to proceed — local model, custom IP/URL, free OmniRoute model, or save checkpoint:"
            )
        else:
            question = (
                f"Subscription quota/rate-limit detected for task '{task_id}'. "
                "No code or prompts were sent. Choose how to proceed:"
            )
        opt_decline = "(Recommended for sensitive repos) Decline OmniRoute & free models — preserve 100% data privacy and save checkpoint"
        opt_local = f"Use local model on {validated['endpoint']} (Select auto-detected local model or Enter custom IP address / URL for local model)"
        opt_cloud = f"Use OmniRoute on {validated['endpoint']} with a selected free cloud model (scoped to current-task)"

    return {
        "tool": "ask_question",
        "task_id": task_id,
        "language": resolved_lang,
        "endpoint": validated["endpoint"],
        "trigger_reason": effective_reason,
        "critical_quota_detected": is_critical,
        "remaining_pct": remaining_pct,
        "reset_in_seconds": reset_in_seconds,
        "critical_threshold_pct": resolved_threshold,
        "recommended_default": "decline_preserve_privacy",
        "question": question,
        "local_models": local_models,
        "free_cloud_models": free_cloud_models,
        "discovered_local_servers": discovered_servers or [],
        "local_selection_actions": local_sub_choices,
        "options": [
            {
                "id": "decline_preserve_privacy",
                "label": opt_decline,
                "privacy_tier": "strict_no_external",
                "external_tokens_sent": 0,
                "checkpoint_saved": True,
                "reroute_allowed": False,
                "scope": "current-task",
            },
            {
                "id": "approve_local_only",
                "label": opt_local,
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
                "label": opt_cloud,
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
    lang: str | None = None,
    user_prompt: str | None = None,
) -> dict[str, Any]:
    """Return the 3-way fallback prompt when Claude Opus 5.5 credits exhaust during review."""
    validated = validate_omniroute_endpoint(endpoint)
    local_ep = endpoint if str(validated["endpoint"]).rstrip("/") != DEFAULT_OMNIROUTE_ENDPOINT.rstrip("/") else None
    local_models, free_cloud_models = _partition_models(
        models, local_endpoint=local_ep, discovered_models=_collect_discovered_models(discovered_servers)
    )
    all_models = local_models + free_cloud_models
    resolved_lang = detect_prompt_language(user_prompt, lang=lang)
    if resolved_lang == "cs":
        local_sub_choices = [
            "Vybrat automaticky detekovaný lokální model",
            "Zadat vlastní IP adresu / URL lokálního modelu",
        ]
        question = (
            "Kredity pro Claude Opus 5.5 byly během oponentního review vyčerpány. "
            "Vyberte záložní cestu pro review:"
        )
        lbl_neon = "(Doporučeno) Interní deterministický adversariální engine + Gemini 4 Neon/Carbon High"
        lbl_omni = (
            f"Odeslat anonymizovaný ARTIFACT + CONTRACT diff balíček přes {validated['endpoint']} "
            "(vybrat lokální model, zadat vlastní IP/URL, nebo zvolit free model)"
        )
        lbl_pause = "Uložit checkpoint review a počkat na obnovení kvóty Claude Opus 5.5"
    else:
        local_sub_choices = [
            "Select auto-detected local model",
            "Enter custom IP address / URL for local model",
        ]
        question = (
            "Claude Opus 5.5 credits exhausted during opposing review. "
            "Select review fallback path:"
        )
        lbl_neon = "(Recommended) Internal Deterministic Adversarial Engine + Gemini 4 Neon/Carbon High"
        lbl_omni = (
            f"Route secret-redacted ARTIFACT + CONTRACT diff packet via {validated['endpoint']} "
            "(Select auto-detected local model, Enter custom IP address / URL for local model, or pick free model)"
        )
        lbl_pause = "Save review checkpoint and wait for Claude Opus 5.5 quota reset"
    return {
        "tool": "ask_question",
        "task_id": task_id or "opus-review",
        "language": resolved_lang,
        "endpoint": validated["endpoint"],
        "recommended_default": "neon_carbon",
        "question": question,
        "discovered_local_servers": discovered_servers or [],
        "local_selection_actions": local_sub_choices,
        "options": [
            {
                "id": "neon_carbon",
                "label": lbl_neon,
                "recommended": True,
                "privacy_tier": "internal_only",
                "external_tokens_sent": 0,
                "reroute_allowed": False,
            },
            {
                "id": "omniroute:<model>",
                "prefix": "omniroute:",
                "label": lbl_omni,
                "requires_consent": True,
                "requires_secret_redaction": True,
                "scope": "current-task",
                "models": all_models,
                "sub_choices": local_sub_choices,
                "custom_local_url_supported": True,
            },
            {
                "id": "decline_pause",
                "label": lbl_pause,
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


def _validate_local_consent_model(
    chosen_model: str,
    *,
    explicit_local_endpoint: str | None,
    discovered_models: list[str] | tuple[str, ...] | set[str] | None,
) -> None:
    if _is_local_model_id(
        chosen_model,
        local_endpoint=explicit_local_endpoint,
        discovered_models=discovered_models,
    ):
        return
    if explicit_local_endpoint is None and not _is_cloud_model_id(chosen_model):
        discovered = discover_local_model_endpoints(timeout=0.2).get("models") or []
        if _is_local_model_id(chosen_model, discovered_models=discovered):
            return
    raise ValueError(
        f"approve_local_only requires a local model prefix (ollama/, lmstudio/, local/) or validated local endpoint; got '{chosen_model}'."
    )


def _resolve_local_consent_target(
    selected_model: str | None,
    *,
    validated: dict[str, Any],
    local_endpoint: str | None,
    user_provided_endpoint: bool,
    discovered_models: list[str] | tuple[str, ...] | set[str] | None,
) -> tuple[str, str]:
    validated_local = (
        _validate_custom_local_endpoint(local_endpoint, user_provided=True)
        if local_endpoint is not None
        else None
    )
    chosen_model = (selected_model or DEFAULT_LOCAL_MODELS[0]).strip()
    target_endpoint = str((validated_local or validated)["endpoint"])
    is_explicit_local = (
        validated_local is not None
        or user_provided_endpoint
        or target_endpoint.rstrip("/") != DEFAULT_OMNIROUTE_ENDPOINT.rstrip("/")
    )
    _validate_local_consent_model(
        chosen_model,
        explicit_local_endpoint=target_endpoint if is_explicit_local else None,
        discovered_models=discovered_models,
    )
    return chosen_model, target_endpoint


def record_consent_decision(
    task_id: str,
    decision: str,
    *,
    selected_model: str | None = None,
    endpoint: str = DEFAULT_OMNIROUTE_ENDPOINT,
    user_provided_endpoint: bool = False,
    local_endpoint: str | None = None,
    discovered_models: list[str] | tuple[str, ...] | set[str] | None = None,
    state_path: Path | None = None,
    repo_root: Path | None = None,
    checkpoint_path: str | None = None,
) -> dict[str, Any]:
    """Persist a task-scoped user consent decision atomically to .asw/state/omniroute_consent.json."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string.")
    tid = task_id.strip()

    validated = (
        _validate_custom_local_endpoint(endpoint, user_provided=True)
        if user_provided_endpoint
        else validate_omniroute_endpoint(endpoint)
    )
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
        chosen_model, target_endpoint = _resolve_local_consent_target(
            selected_model,
            validated=validated,
            local_endpoint=local_endpoint,
            user_provided_endpoint=user_provided_endpoint,
            discovered_models=discovered_models,
        )
        receipt = {
            "task_id": tid,
            "decision": norm_decision,
            "scope": "current-task",
            "privacy_tier": "local_only",
            "selected_model": chosen_model,
            "endpoint": target_endpoint,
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
    remaining_pct: float | None = None,
    quota_snapshot: dict[str, Any] | str | Path | None = None,
    critical_threshold_pct: float | None = None,
    lang: str | None = None,
    user_prompt: str | None = None,
) -> dict[str, Any]:
    """Evaluate OmniRoute fallback without ever auto-switching without task-scoped consent."""
    del auto_switch  # Non-negotiable invariant: caller auto_switch=True NEVER bypasses consent.
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string.")
    tid = task_id.strip()

    validated = validate_omniroute_endpoint(endpoint, config=config)
    exhaustion_detected = detect_subscription_exhaustion(signal)
    resolved_lang = detect_prompt_language(user_prompt, lang=lang)

    if remaining_pct is not None:
        telemetry = evaluate_quota_telemetry(
            {"remaining_pct": remaining_pct},
            critical_threshold_pct=critical_threshold_pct,
        )
    elif quota_snapshot is not None:
        telemetry = evaluate_quota_telemetry(
            quota_snapshot,
            critical_threshold_pct=critical_threshold_pct,
        )
    elif isinstance(signal, dict):
        telemetry = evaluate_quota_telemetry(
            signal,
            critical_threshold_pct=critical_threshold_pct,
        )
    elif signal is None or signal == "":
        telemetry = evaluate_quota_telemetry(
            None,
            critical_threshold_pct=critical_threshold_pct,
        )
    else:
        telemetry = evaluate_quota_telemetry(
            {},
            critical_threshold_pct=critical_threshold_pct,
        )

    critical_quota_detected = bool(telemetry["is_critical"])
    trigger_reason = "critical_quota_minimum" if critical_quota_detected else "subscription_exhausted"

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
                "critical_quota_detected": critical_quota_detected,
                "trigger_reason": trigger_reason,
                "remaining_pct": telemetry["remaining_pct"],
                "reset_in_seconds": telemetry["reset_in_seconds"],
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
                    "critical_quota_detected": critical_quota_detected,
                    "trigger_reason": trigger_reason,
                    "remaining_pct": telemetry["remaining_pct"],
                    "reset_in_seconds": telemetry["reset_in_seconds"],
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
        trigger_reason=trigger_reason,
        remaining_pct=telemetry["remaining_pct"],
        reset_in_seconds=telemetry["reset_in_seconds"],
        critical_threshold_pct=telemetry["critical_threshold_pct"],
        critical_quota_detected=critical_quota_detected,
        lang=resolved_lang,
        user_prompt=user_prompt,
    )
    return {
        "status": "AWAITING_USER_CONSENT",
        "auto_switched": False,
        "reroute_allowed": False,
        "consent_required": True,
        "task_id": tid,
        "language": resolved_lang,
        "endpoint": validated["endpoint"],
        "exhaustion_detected": exhaustion_detected,
        "critical_quota_detected": critical_quota_detected,
        "trigger_reason": trigger_reason,
        "remaining_pct": telemetry["remaining_pct"],
        "reset_in_seconds": telemetry["reset_in_seconds"],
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


scrub_secrets_for_external_review = redact_payload_secrets


def _load_local_helium_config() -> dict[str, Any]:
    """Load local_helium_auto and local_llm_urls from layered decision_config.json files."""
    cfg: dict[str, Any] = {
        "local_helium_auto": True,
        "local_llm_urls": [],
    }
    candidates = [
        Path.home() / ".gemini" / ".antigravity" / "decision_config.json",
        Path.home() / ".gemini" / "decision_config.json",
        Path(__file__).resolve().parent.parent / "decision_config.json",
        Path.cwd() / ".antigravity" / "decision_config.json",
    ]
    seen: set[Path] = set()
    for c in candidates:
        try:
            resolved = c.resolve()
        except OSError:
            resolved = c
        if resolved in seen:
            continue
        seen.add(resolved)
        if c.is_file():
            try:
                loaded = json.loads(c.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    if "local_helium_auto" in loaded:
                        cfg["local_helium_auto"] = bool(loaded["local_helium_auto"])
                    if isinstance(loaded.get("local_llm_urls"), list):
                        cfg["local_llm_urls"] = [str(u).strip() for u in loaded["local_llm_urls"] if str(u).strip()]
            except (OSError, json.JSONDecodeError):
                pass
    return cfg


def _parse_local_llm_urls(raw_value: list[str] | tuple[str, ...] | str | None) -> list[str]:
    if raw_value is None:
        return []
    if isinstance(raw_value, str):
        parts = re.split(r"[,;]+", raw_value)
    elif isinstance(raw_value, (list, tuple)):
        parts = [str(item) for item in raw_value]
    else:
        return []
    return [p.strip() for p in parts if p and p.strip()]


def _normalize_openai_base_url(cleaned_url: str) -> str:
    parsed = urllib.parse.urlsplit(cleaned_url)
    path = parsed.path.rstrip("/")
    if not path:
        norm_path = "/v1"
    elif path.endswith("/v1/models"):
        norm_path = path[:-7]
    elif path.endswith("/api/tags"):
        norm_path = f"{path[:-9]}/v1" or "/v1"
    elif path.endswith("/models"):
        norm_path = path[:-7] or "/v1"
    else:
        norm_path = path
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, norm_path, "", ""))


def _is_local_helium_auto_enabled(auto_enabled: bool | None, cfg: dict[str, Any]) -> bool:
    if auto_enabled is not None:
        return bool(auto_enabled)
    env_auto = os.environ.get("ASW_LOCAL_HELIUM_AUTO")
    if env_auto is not None and env_auto.strip():
        return env_auto.strip().lower() not in ("0", "false", "no", "off", "disabled")
    return bool(cfg.get("local_helium_auto", True))


def _build_helium_probe_items(
    custom_urls: list[str] | tuple[str, ...] | str | None,
    cfg: dict[str, Any],
    targets: tuple[tuple[str, str, str], ...] | None,
    dns_resolver: Any | None,
    strict_urls: bool,
) -> tuple[list[tuple[str, str, str, str | None]], list[dict[str, str]]]:
    ordered_urls: list[str] = []
    for candidate in (
        _parse_local_llm_urls(custom_urls)
        + _parse_local_llm_urls(os.environ.get("ASW_LOCAL_LLM_URLS"))
        + _parse_local_llm_urls(cfg.get("local_llm_urls"))
    ):
        if candidate not in ordered_urls:
            ordered_urls.append(candidate)

    probe_items: list[tuple[str, str, str, str | None]] = []
    rejected_urls: list[dict[str, str]] = []

    for idx, raw_url in enumerate(ordered_urls, start=1):
        try:
            validated = _validate_custom_local_endpoint(
                raw_url,
                user_provided=True,
                dns_resolver=dns_resolver,
            )
        except OmniRouteSecurityError as exc:
            rejected_urls.append({"url": raw_url, "error": str(exc)})
            if strict_urls:
                raise
            continue
        cleaned = str(validated["endpoint"])
        parsed = urllib.parse.urlsplit(cleaned)
        probe_url = cleaned if parsed.path.rstrip("/").endswith("/api/tags") else _models_probe_url(cleaned)
        base_url = _normalize_openai_base_url(cleaned)
        connect_url, host_header = _build_pinned_probe_request(probe_url, validated)
        probe_items.append((f"custom_{idx}", connect_url, base_url, host_header))

    std_targets = targets if targets is not None else DEFAULT_LOCAL_DISCOVERY_TARGETS
    for name, probe_url, base_url in std_targets:
        validate_omniroute_endpoint(probe_url)
        validate_omniroute_endpoint(base_url)
        probe_items.append((name, probe_url, base_url, None))

    return probe_items, rejected_urls


def resolve_local_helium_target(
    *,
    auto_enabled: bool | None = None,
    custom_urls: list[str] | tuple[str, ...] | str | None = None,
    timeout: float = 0.35,
    targets: tuple[tuple[str, str, str], ...] | None = None,
    dns_resolver: Any | None = None,
    config: dict[str, Any] | None = None,
    strict_urls: bool = False,
) -> dict[str, Any]:
    """Resolve active local OpenAI-compatible Helium target or deterministic Gemini 4 Helium fallback."""
    cfg = _load_local_helium_config() if config is None else dict(config)
    if not _is_local_helium_auto_enabled(auto_enabled, cfg):
        return {
            "active": False,
            "status": "LOCAL_HELIUM_DISABLED",
            "endpoint": None,
            "model": None,
            "models": [],
            "server": None,
            "fallback_model": "gemini-4-helium",
            "fallback_subagent_model": "flash",
            "reason": "disabled_by_config",
            "payload_bytes_sent": 0,
            "running_servers": [],
            "rejected_urls": [],
        }

    probe_items, rejected_urls = _build_helium_probe_items(
        custom_urls, cfg, targets, dns_resolver, strict_urls
    )

    def _probe_one(item: tuple[str, str, str, str | None]) -> dict[str, Any]:
        name, connect_url, base_url, host_header = item
        online, models = _probe_url_zero_payload(connect_url, timeout=timeout, host_header=host_header)
        return {
            "name": name,
            "probe_url": connect_url,
            "endpoint": base_url,
            "online": online,
            "models": models,
        }

    if probe_items:
        with ThreadPoolExecutor(max_workers=max(1, min(10, len(probe_items)))) as pool:
            servers = list(pool.map(_probe_one, probe_items))
    else:
        servers = []

    running = [s for s in servers if s["online"]]
    chosen = next((s for s in running if s.get("models")), None)
    if chosen is not None:
        return {
            "active": True,
            "status": "LOCAL_HELIUM_ACTIVE",
            "endpoint": chosen["endpoint"],
            "model": chosen["models"][0],
            "models": list(chosen["models"]),
            "server": chosen["name"],
            "fallback_model": "gemini-4-helium",
            "fallback_subagent_model": "flash",
            "reason": "local_server_detected",
            "payload_bytes_sent": 0,
            "running_servers": running,
            "rejected_urls": rejected_urls,
        }

    return {
        "active": False,
        "status": "LOCAL_HELIUM_FALLBACK",
        "endpoint": None,
        "model": None,
        "models": [],
        "server": None,
        "fallback_model": "gemini-4-helium",
        "fallback_subagent_model": "flash",
        "reason": "no_models_loaded" if running else "no_local_server_online",
        "payload_bytes_sent": 0,
        "running_servers": running,
        "rejected_urls": rejected_urls,
    }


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
    parser.add_argument("--resolve-helium", action="store_true", help="Resolve active local Helium LLM target or Gemini 4 Helium fallback.")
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
    parser.add_argument("--remaining-pct", type=float, default=None, help="Remaining quota percentage (0..100) for proactive <=3 percent guard.")
    parser.add_argument("--quota-snapshot", type=Path, default=None, help="Path to quota snapshot JSON emitted by statusline/hook.")
    parser.add_argument("--critical-threshold", type=float, default=None, help="Override critical minimum quota threshold percent (default 3.0).")
    parser.add_argument("--lang", default=None, help="Prompt language override (default 'en', or 'cs' / 'auto').")
    parser.add_argument("--user-prompt", default=None, help="Original user task prompt for automatic task-language detection.")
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

        if args.resolve_helium:
            res = resolve_local_helium_target()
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
            res = build_opus_exhaustion_prompt(
                task_id=args.task_id,
                endpoint=args.endpoint,
                lang=args.lang,
                user_prompt=args.user_prompt,
            )
            print(json.dumps(res, indent=2))
            return 0

        if args.consent_prompt:
            tel = (
                evaluate_quota_telemetry({"remaining_pct": args.remaining_pct}, critical_threshold_pct=args.critical_threshold)
                if args.remaining_pct is not None
                else evaluate_quota_telemetry(args.quota_snapshot, critical_threshold_pct=args.critical_threshold)
                if args.quota_snapshot is not None
                else {"is_critical": False, "remaining_pct": None, "reset_in_seconds": None, "critical_threshold_pct": _resolve_critical_quota_pct(args.critical_threshold)}
            )
            res = build_consent_prompt(
                args.task_id,
                endpoint=args.endpoint,
                trigger_reason="critical_quota_minimum" if tel["is_critical"] else "subscription_exhausted",
                remaining_pct=tel["remaining_pct"],
                reset_in_seconds=tel["reset_in_seconds"],
                critical_threshold_pct=tel["critical_threshold_pct"],
                critical_quota_detected=bool(tel["is_critical"]),
                lang=args.lang,
                user_prompt=args.user_prompt,
            )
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
                remaining_pct=args.remaining_pct,
                quota_snapshot=args.quota_snapshot,
                critical_threshold_pct=args.critical_threshold,
                lang=args.lang,
                user_prompt=args.user_prompt,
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
