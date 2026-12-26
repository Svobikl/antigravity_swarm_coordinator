#!/usr/bin/env python3
"""Zero-token deterministic swarm watchdog, wave lease store, and ConversationService probe.

Implements:
- Atomic active-wave lease lifecycle (`.asw/state/active-wave.json`)
- Strict loopback-only `ConversationService/GetConversation` probe (fail-open)
- Deterministic transcript liveness & premature-stop classifier (4 states)
- CLI `--start-wave`, `--update-wave`, `--complete-wave`, `--check` (`--format json|toon`)
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import datetime as dt
import importlib.util
import ipaddress
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

STATE_ACTIVE_WORKING = "ACTIVE_WORKING"
STATE_COMPLETED_SILENT_HANDOFF = "COMPLETED_SILENT_HANDOFF"
STATE_STALLED_NO_PROGRESS = "STALLED_NO_PROGRESS"
STATE_WAITING_ON_USER = "WAITING_ON_USER"

DEFAULT_ACTIVE_WINDOW_SEC = 60.0
DEFAULT_STALL_SECONDS = 180.0
DEFAULT_MAX_NUDGES = 2
DEFAULT_LEASE_TTL_SEC = 6 * 3600

VALID_LEASE_FINAL_STATUSES: frozenset[str] = frozenset(
    {"completed", "waiting_on_user", "blocked", "cancelled"}
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_RETRY_BACKOFF_DELAYS: tuple[float, ...] = (0.01, 0.03, 0.05)

_WAITING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\?\s*(?:[`'\"*_)\]]\s*)*$"),
    re.compile(r"\bask_question\b", re.IGNORECASE),
    re.compile(r"\bchce[sš]\b|\bchcete\b", re.IGNORECASE),
    re.compile(r"\bm[aá]m\s+pokra[cč]ovat\b|\bm[uů][zž]u\s+pokra[cč]ovat\b", re.IGNORECASE),
    re.compile(r"\bp[rř]eje[sš]\s+si\b|\bco\s+preferuje[sš]\b", re.IGNORECASE),
    re.compile(r"\bwould\s+you\s+like\b|\bdo\s+you\s+want\s+me\s+to\b", re.IGNORECASE),
    re.compile(r"\bshould\s+i\b|\bshall\s+i\b", re.IGNORECASE),
    re.compile(r"\bplease\s+confirm\b|\bpotvr[dď]\b|\bschval\b", re.IGNORECASE),
    re.compile(r"\bapprove\b", re.IGNORECASE),
    re.compile(r"\borchestration\s+complete\b", re.IGNORECASE),
)

_PROMISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bspou[sš]t[ií]m\b", re.IGNORECASE),
    re.compile(r"\bnyn[ií]\s+(?:spust[ií]m|oprav[ií]m|implementuji)\b", re.IGNORECASE),
    re.compile(r"\b[cč]ek[aá]m\s+na\s+dokon[cč]en[ií]\b", re.IGNORECASE),
    re.compile(r"\bte[dď]\s+spust[ií]m\b", re.IGNORECASE),
    re.compile(r"(?<!finished\s)(?<!completed\s)(?<!done\s)\brunning\s+tests\b", re.IGNORECASE),
    re.compile(r"\bnow\s+i\s+will\b", re.IGNORECASE),
    re.compile(r"\bnext\s+i['’]ll\b", re.IGNORECASE),
    re.compile(r"(?<!finished\s)(?<!completed\s)(?<!done\s)\bstarting\s+", re.IGNORECASE),
    re.compile(r"(?<!finished\s)(?<!completed\s)(?<!done\s)\bimplementing\s+", re.IGNORECASE),
    re.compile(r"(?<!finished\s)(?<!completed\s)(?<!done\s)\bchecking\s+", re.IGNORECASE),
)

_ERROR_TEXT_RE = re.compile(
    r"(?:Command exited with code\s+(?!0\b)-?\d+|^\s*(?:Error|Traceback \(most recent call last\)|Tool error|Exception):)",
    re.IGNORECASE | re.MULTILINE,
)
_TIMESTAMP_LINE_RE = re.compile(r"(?m)^(?:Created At|Completed At):\s*[^\r\n]*(?:\r?\n|$)")
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
_ZERO_EXIT_RE = re.compile(r"Command exited with code\s+0\b")
_NONZERO_EXIT_RE = re.compile(r"Command exited with code\s+(-?\d+)")

_SECRET_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE), "Bearer [REDACTED_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{8,}"), "[REDACTED_GOOGLE_KEY]"),
)


def _utc_now_iso(now_ts: float | None = None) -> str:
    ts = time.time() if now_ts is None else float(now_ts)
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_epoch(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(val)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _normalize_subagent_ids(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        uid = str(item).strip()
        if uid and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def _lease_path(repo: str | Path) -> Path:
    return Path(repo) / ".asw" / "state" / "active-wave.json"


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        for idx in range(len(_RETRY_BACKOFF_DELAYS) + 1):
            try:
                os.replace(tmp_path, target)
                break
            except PermissionError:
                if idx >= len(_RETRY_BACKOFF_DELAYS):
                    raise
                time.sleep(_RETRY_BACKOFF_DELAYS[idx])
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return target


def _read_raw_lease(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _extract_lease_epoch(lease: dict[str, Any], path: Path) -> float:
    for key in ("updated_ts", "updated_at", "started_ts", "started_at"):
        epoch = _parse_iso_epoch(lease.get(key))
        if epoch is not None:
            return epoch
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def read_wave_lease(repo: str | Path, *, ttl_sec: float = DEFAULT_LEASE_TTL_SEC) -> dict[str, Any] | None:
    """Read `.asw/state/active-wave.json`; return None if missing, corrupt, or expired."""
    path = _lease_path(repo)
    data = _read_raw_lease(path)
    if data is None:
        return None
    updated_epoch = _extract_lease_epoch(data, path)
    if ttl_sec >= 0 and (time.time() - updated_epoch) > float(ttl_sec):
        return None
    return data


def start_wave_lease(
    repo: str | Path,
    *,
    wave_id: str,
    phase: str = "implementing",
    subagent_ids: list[str] | tuple[str, ...] | str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Create or reset `.asw/state/active-wave.json` atomically."""
    now_ts = time.time()
    now_iso = _utc_now_iso(now_ts)
    lease = {
        "wave_id": str(wave_id),
        "phase": str(phase),
        "status": "active",
        "subagent_ids": _normalize_subagent_ids(subagent_ids),
        "nudge_count": 0,
        "note": str(note or ""),
        "started_at": now_iso,
        "updated_at": now_iso,
        "started_ts": now_ts,
        "updated_ts": now_ts,
    }
    _atomic_write_json(_lease_path(repo), lease)
    return lease


def update_wave_lease(
    repo: str | Path,
    *,
    phase: str | None = None,
    subagent_ids: list[str] | tuple[str, ...] | str | None = None,
    status: str | None = None,
    nudge_increment: int | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Update fields on an existing active-wave lease atomically."""
    path = _lease_path(repo)
    lease = _read_raw_lease(path)
    if lease is None:
        raise FileNotFoundError(f"Active wave lease missing or unreadable: {path}")
    if phase is not None:
        lease["phase"] = str(phase)
    if subagent_ids is not None:
        lease["subagent_ids"] = _normalize_subagent_ids(subagent_ids)
    if status is not None:
        lease["status"] = str(status)
    if nudge_increment is not None:
        lease["nudge_count"] = max(0, int(lease.get("nudge_count", 0)) + int(nudge_increment))
    if note is not None:
        lease["note"] = str(note)
    now_ts = time.time()
    lease["updated_at"] = _utc_now_iso(now_ts)
    lease["updated_ts"] = now_ts
    _atomic_write_json(path, lease)
    return lease


def complete_wave_lease(
    repo: str | Path,
    *,
    status: str = "completed",
    note: str = "",
) -> dict[str, Any]:
    """Mark `.asw/state/active-wave.json` with a terminal or waiting status."""
    if status not in VALID_LEASE_FINAL_STATUSES:
        raise ValueError(f"Invalid completion status {status!r}; expected one of {sorted(VALID_LEASE_FINAL_STATUSES)}")
    path = _lease_path(repo)
    now_ts = time.time()
    now_iso = _utc_now_iso(now_ts)
    lease = _read_raw_lease(path) or {
        "wave_id": "",
        "phase": "completed",
        "subagent_ids": [],
        "nudge_count": 0,
        "started_at": now_iso,
        "started_ts": now_ts,
    }
    lease["status"] = status
    lease["completed_at"] = now_iso
    lease["updated_at"] = now_iso
    lease["updated_ts"] = now_ts
    if note:
        lease["note"] = str(note)
    elif "note" not in lease:
        lease["note"] = ""
    _atomic_write_json(path, lease)
    return lease


def _is_strict_loopback_host(host: str) -> bool:
    norm = host.strip().lower()
    if norm in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(norm)
    except ValueError:
        return False
    return str(ip) in ("127.0.0.1", "::1")


def _parse_http_authority_parts(ls_address: str) -> tuple[str, int | None] | None:
    raw = str(ls_address or "").strip()
    if not raw:
        return None
    candidate = raw if "://" in raw else f"http://{raw}"
    try:
        parsed = urllib.parse.urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() != "http" or parsed.username or parsed.password:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname or ""
    return (host, port) if host else None


def _validate_loopback_authority(ls_address: str) -> str | None:
    parts = _parse_http_authority_parts(ls_address)
    if parts is None:
        return None
    host, port = parts
    if not _is_strict_loopback_host(host):
        return None
    formatted_host = f"[{host}]" if ":" in host else host
    return f"{formatted_host}:{port}" if port is not None else formatted_host


def _extract_conv_state_fields(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    source = payload
    for nested in ("conversation", "summary"):
        if isinstance(payload.get(nested), dict):
            source = payload[nested]
            break
    run_state = source.get("run_state", source.get("runState"))
    update_time = source.get("update_time", source.get("updateTime"))
    if run_state is None and update_time is None:
        return None
    return {"run_state": run_state, "update_time": update_time}


def query_conversation_state(
    conversation_id: str,
    *,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    """Probe local Language Server `ConversationService/GetConversation` safely (loopback only)."""
    if not conversation_id:
        return None
    eff_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "") if ls_address is None else ls_address
    eff_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "") if csrf_token is None else csrf_token
    authority = _validate_loopback_authority(eff_addr)
    if authority is None:
        return None
    url = f"http://{authority}/product.v1.ConversationService/GetConversation"
    body = json.dumps({"conversationId": str(conversation_id)}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": str(eff_csrf or ""),
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            raw_bytes = resp.read()
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return None
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError):
        return None
    return _extract_conv_state_fields(parsed)


def redact_secrets(text: str) -> str:
    """Redact common API keys and bearer tokens from text excerpts."""
    cleaned = str(text or "")
    for pattern, replacement in _SECRET_REDACTIONS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _format_tail_excerpt(text: str, limit: int = 400) -> str:
    redacted = redact_secrets(text).strip()
    if len(redacted) <= limit:
        return redacted
    return "..." + redacted[-(limit - 3) :]


def detect_user_waiting_text(text: str) -> bool:
    """Return True if text explicitly asks the user a question, confirmation, or decision."""
    stripped = str(text or "").strip()
    if not stripped:
        return False
    return any(pattern.search(stripped) for pattern in _WAITING_PATTERNS)


def _trailing_clause(text: str) -> str:
    lines = [ln.strip() for ln in str(text or "").strip().splitlines() if ln.strip()]
    if not lines:
        return ""
    tail = "\n".join(lines[-2:])
    return tail[-220:]


def detect_premature_promise_text(text: str) -> bool:
    """Return True if text ends with an interim action promise and is not waiting on user."""
    stripped = str(text or "").strip()
    if not stripped or detect_user_waiting_text(stripped):
        return False
    tail = _trailing_clause(stripped)
    return any(pattern.search(tail) for pattern in _PROMISE_PATTERNS)


def _extract_row_text(row: dict[str, Any]) -> str:
    for key in ("text", "content", "output", "result", "message", "prompt"):
        val = row.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, list):
            parts = [
                item if isinstance(item, str) else item.get("text", "")
                for item in val
                if isinstance(item, (str, dict))
            ]
            joined = "\n".join(p for p in parts if isinstance(p, str) and p)
            if joined:
                return joined
    for nested_key in ("userInput", "plannerResponse", "modelResponse", "generic"):
        nested = row.get(nested_key)
        if isinstance(nested, dict):
            txt = _extract_row_text(nested)
            if txt:
                return txt
    return ""


def _row_type(row: dict[str, Any]) -> str:
    return str(row.get("type") or row.get("step_type") or "").strip().upper()


def _row_tool_calls(row: dict[str, Any]) -> list[Any]:
    pr = row.get("plannerResponse") if isinstance(row.get("plannerResponse"), dict) else row
    tcs = pr.get("tool_calls") or pr.get("toolCalls")
    return list(tcs) if isinstance(tcs, list) else []


def _is_result_row(row: dict[str, Any]) -> bool:
    rtype = _row_type(row)
    subtype = str(row.get("subtype") or row.get("kind") or "").strip().upper()
    role = str(row.get("role") or "").strip().lower()
    if rtype == "MODEL" and subtype in ("GENERIC", "", "TOOL_RESULT", "COMMAND_STATUS"):
        return True
    if rtype in ("TOOL_RESULT", "TOOL_RESPONSE", "GENERIC", "RUN_COMMAND_RESPONSE", "VIEW_FILE_RESPONSE"):
        return True
    return role == "tool"


def _is_error_row(row: dict[str, Any]) -> bool:
    rtype = _row_type(row)
    if rtype in ("ERROR", "TOOL_ERROR"):
        return True
    if bool(row.get("is_error")) or bool(row.get("error")):
        return True
    if str(row.get("status") or "").strip().lower() in ("error", "failed"):
        return True
    exit_code = row.get("exit_code")
    if exit_code is not None and int(exit_code) != 0:
        return True
    if _is_result_row(row):
        txt = _extract_row_text(row)
        if _ZERO_EXIT_RE.search(txt):
            return False
        m = _NONZERO_EXIT_RE.search(txt)
        if m and int(m.group(1)) != 0:
            return True
        return bool(_ERROR_TEXT_RE.search(txt))
    return False


def _error_signature(row: dict[str, Any]) -> str:
    err_val = row.get("error")
    if isinstance(err_val, str) and err_val.strip():
        raw = err_val
    elif isinstance(err_val, dict):
        raw = json.dumps(err_val, sort_keys=True)
    else:
        raw = _extract_row_text(row)
    cleaned = _TIMESTAMP_LINE_RE.sub(" ", raw)
    cleaned = _ISO_TS_RE.sub(" ", cleaned)
    norm_msg = " ".join(cleaned.lower().split())[:240]
    tool = str(row.get("tool") or row.get("name") or "").strip().lower()
    return f"{tool}|{norm_msg}" if tool else norm_msg


def count_repeated_trailing_errors(rows: list[dict[str, Any]]) -> int:
    """Count consecutive identical error signatures at the tail of transcript rows."""
    target_sig: str | None = None
    count = 0
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        rtype = _row_type(row)
        role = str(row.get("role") or "").strip().lower()
        if rtype == "USER_INPUT" or role == "user":
            break
        if rtype == "PLANNER_RESPONSE" or role == "assistant":
            if _row_tool_calls(row):
                continue
            break
        if _is_error_row(row):
            sig = _error_signature(row)
            if target_sig is None:
                target_sig = sig
                count = 1
            elif sig == target_sig:
                count += 1
            else:
                break
        elif _is_result_row(row):
            break
    return count


def _load_transcript_rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _extract_last_row_epoch(rows: list[dict[str, Any]], path: Path) -> float:
    for row in reversed(rows):
        for key in ("updated_at", "created_at", "ts", "timestamp"):
            epoch = _parse_iso_epoch(row.get(key))
            if epoch is not None:
                return epoch
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _summarize_transcript_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    last_planner_text = ""
    has_terminal_planner = False
    pending_calls = 0
    last_kind = ""
    for row in rows:
        rtype = _row_type(row)
        role = str(row.get("role") or "").strip().lower()
        if rtype == "USER_INPUT" or role == "user":
            last_planner_text = ""
            has_terminal_planner = False
            pending_calls = 0
            last_kind = "user"
        elif rtype == "PLANNER_RESPONSE" or role == "assistant" or _row_tool_calls(row):
            tcs = _row_tool_calls(row)
            txt = _extract_row_text(row)
            if txt.strip():
                last_planner_text = txt
            if tcs:
                pending_calls += len(tcs)
                has_terminal_planner = False
                last_kind = "tool_call"
            else:
                pending_calls = 0
                has_terminal_planner = bool(txt.strip())
                last_kind = "planner"
        elif _is_result_row(row):
            pending_calls = max(0, pending_calls - 1)
            has_terminal_planner = False
            last_kind = "tool_result"
    return {
        "last_planner_text": last_planner_text,
        "has_terminal_planner": has_terminal_planner,
        "has_pending_tool_call": pending_calls > 0 or last_kind in ("tool_call", "tool_result", "user"),
        "repeated_errors": count_repeated_trailing_errors(rows),
    }


def _nudge_or_escalate(nudge_count: int, max_nudges: int) -> str:
    return "nudge_once" if int(nudge_count) < int(max_nudges) else "escalate_or_takeover"


def _is_handoff_ready(
    last_text: str,
    has_terminal: bool,
    run_state: str | None,
    is_subagent: bool,
) -> bool:
    has_output = has_terminal or (run_state == "RUN_STATE_IDLE" and bool(last_text.strip()))
    if not has_output:
        return False
    return is_subagent or detect_premature_promise_text(last_text)


def _is_active_window_hit(
    age_sec: float,
    active_window_sec: float,
    has_pending: bool,
    run_state: str | None,
    is_handoff: bool,
) -> bool:
    if age_sec >= active_window_sec or is_handoff:
        return False
    return has_pending or (age_sec < 10.0 and run_state != "RUN_STATE_IDLE")


def _classify_liveness(
    summary: dict[str, Any],
    *,
    age_sec: float,
    active_window_sec: float,
    stall_seconds: float,
    run_state: str | None,
    nudge_count: int,
    max_nudges: int,
    is_subagent: bool,
) -> tuple[str, str, int, bool, str]:
    last_text = str(summary["last_planner_text"])
    if detect_user_waiting_text(last_text) and run_state != "RUN_STATE_RUNNING":
        return (STATE_WAITING_ON_USER, "do_not_interrupt", 0, False, "user_question_detected")
    if run_state == "RUN_STATE_RUNNING":
        return (STATE_ACTIVE_WORKING, "wait_with_backoff", 240, False, "conv_state_running")
    if int(summary["repeated_errors"]) >= 3:
        return (STATE_STALLED_NO_PROGRESS, _nudge_or_escalate(nudge_count, max_nudges), 0, True, "repeated_trailing_errors")

    is_handoff = _is_handoff_ready(last_text, bool(summary["has_terminal_planner"]), run_state, is_subagent)
    if _is_active_window_hit(age_sec, active_window_sec, bool(summary["has_pending_tool_call"]), run_state, is_handoff):
        return (STATE_ACTIVE_WORKING, "wait_with_backoff", 240, False, "active_within_window")
    if is_handoff:
        reason = "subagent_completed_handoff" if is_subagent else "premature_promise_handoff"
        return (STATE_COMPLETED_SILENT_HANDOFF, "extract_and_continue", 0, True, reason)
    if age_sec >= stall_seconds:
        return (STATE_STALLED_NO_PROGRESS, _nudge_or_escalate(nudge_count, max_nudges), 0, True, "idle_exceeded_stall_threshold")
    return (STATE_ACTIVE_WORKING, "wait_with_backoff", 180, False, "within_stall_window")


def _build_liveness_result(
    classification: tuple[str, str, int, bool, str],
    *,
    age_sec: float,
    repeated_errors: int,
    has_pending: bool,
    run_state: str | None,
    nudge_count: int,
    max_nudges: int,
    tail_excerpt: str,
    path: Path,
) -> dict[str, Any]:
    status, action, timer, needs_action, reason = classification
    return {
        "status": status,
        "recommended_action": action,
        "next_timer_sec": timer,
        "needs_action": needs_action,
        "age_sec": round(age_sec, 3),
        "repeated_errors": int(repeated_errors),
        "has_pending_tool_call": bool(has_pending),
        "run_state": run_state,
        "nudge_count": int(nudge_count),
        "max_nudges": int(max_nudges),
        "tail_excerpt": tail_excerpt,
        "transcript_path": str(path),
        "reason": reason,
    }


def _empty_transcript_result(
    path: Path, run_state: str | None, nudge_count: int, max_nudges: int
) -> dict[str, Any]:
    if run_state == "RUN_STATE_RUNNING":
        cls = (STATE_ACTIVE_WORKING, "wait_with_backoff", 240, False, "conv_state_running")
    else:
        cls = (STATE_STALLED_NO_PROGRESS, _nudge_or_escalate(nudge_count, max_nudges), 0, True, "transcript_missing_or_empty")
    return _build_liveness_result(
        cls, age_sec=0.0, repeated_errors=0, has_pending=False, run_state=run_state,
        nudge_count=nudge_count, max_nudges=max_nudges, tail_excerpt="", path=path,
    )


def inspect_transcript_liveness(
    transcript_path: str | Path,
    *,
    now_ts: float | None = None,
    active_window_sec: float = DEFAULT_ACTIVE_WINDOW_SEC,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    conv_state: dict[str, Any] | None = None,
    nudge_count: int = 0,
    max_nudges: int = DEFAULT_MAX_NUDGES,
    is_subagent: bool = False,
) -> dict[str, Any]:
    """Deterministically inspect a transcript.jsonl file and classify swarm liveness."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    path = Path(transcript_path)
    run_state = conv_state.get("run_state") if isinstance(conv_state, dict) else None
    rows = _load_transcript_rows(path)
    if not rows:
        return _empty_transcript_result(path, run_state, nudge_count, max_nudges)

    age_sec = max(0.0, eff_now - _extract_last_row_epoch(rows, path))
    summary = _summarize_transcript_rows(rows)
    cls = _classify_liveness(
        summary, age_sec=age_sec, active_window_sec=float(active_window_sec),
        stall_seconds=float(stall_seconds), run_state=run_state,
        nudge_count=nudge_count, max_nudges=max_nudges, is_subagent=is_subagent,
    )
    tail_src = summary["last_planner_text"] or _extract_row_text(rows[-1])
    return _build_liveness_result(
        cls, age_sec=age_sec, repeated_errors=int(summary["repeated_errors"]),
        has_pending=bool(summary["has_pending_tool_call"]), run_state=run_state,
        nudge_count=nudge_count, max_nudges=max_nudges,
        tail_excerpt=_format_tail_excerpt(tail_src, limit=400), path=path,
    )


def _aggregate_targets(targets: list[dict[str, Any]], wave: dict[str, Any] | None) -> tuple[str, bool, str, int]:
    if not targets:
        w_status = str((wave or {}).get("status") or "").lower()
        if w_status == "waiting_on_user":
            return (STATE_WAITING_ON_USER, False, "do_not_interrupt", 0)
        if w_status == "completed":
            return (STATE_COMPLETED_SILENT_HANDOFF, False, "none", 0)
        return (STATE_ACTIVE_WORKING, False, "wait_with_backoff", 180)

    priority = (
        STATE_STALLED_NO_PROGRESS,
        STATE_COMPLETED_SILENT_HANDOFF,
        STATE_WAITING_ON_USER,
        STATE_ACTIVE_WORKING,
    )
    for candidate in priority:
        for t in targets:
            if t.get("status") == candidate:
                return (
                    candidate,
                    bool(t.get("needs_action")),
                    str(t.get("recommended_action")),
                    int(t.get("next_timer_sec") or 0),
                )
    return (STATE_ACTIVE_WORKING, False, "wait_with_backoff", 180)


def _inspect_target(
    path: Path,
    *,
    target_id: str,
    kind: str,
    conv_id: str,
    active_window_sec: float,
    stall_seconds: float,
    nudge_count: int,
    max_nudges: int,
) -> dict[str, Any]:
    conv_state = query_conversation_state(conv_id) if conv_id else None
    res = inspect_transcript_liveness(
        path,
        active_window_sec=active_window_sec,
        stall_seconds=stall_seconds,
        conv_state=conv_state,
        nudge_count=nudge_count,
        max_nudges=max_nudges,
        is_subagent=(kind == "subagent"),
    )
    return {"target_id": target_id, "kind": kind} | res


def _collect_health_targets(
    sub_ids: list[str],
    eff_brain: Path,
    transcript_path: str | Path | None,
    *,
    active_window_sec: float,
    stall_seconds: float,
    nudge_count: int,
    max_nudges: int,
) -> list[dict[str, Any]]:
    targets = [
        _inspect_target(
            eff_brain / uid / ".system_generated" / "logs" / "transcript.jsonl",
            target_id=uid, kind="subagent", conv_id=uid,
            active_window_sec=active_window_sec, stall_seconds=stall_seconds,
            nudge_count=nudge_count, max_nudges=max_nudges,
        )
        for uid in sub_ids
    ]
    if transcript_path is not None:
        tp = Path(transcript_path)
        is_std = tp.parent.name == "logs" and tp.parent.parent.name == ".system_generated"
        conv_id = tp.parent.parent.parent.name if is_std else ""
        targets.append(
            _inspect_target(
                tp, target_id=conv_id or tp.stem, kind="root", conv_id=conv_id,
                active_window_sec=active_window_sec, stall_seconds=stall_seconds,
                nudge_count=nudge_count, max_nudges=max_nudges,
            )
        )
    return targets


def check_swarm_health(
    repo: str | Path,
    *,
    subagent_ids: list[str] | tuple[str, ...] | str | None = None,
    transcript_path: str | Path | None = None,
    brain_root: str | Path | None = None,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    active_window_sec: float = DEFAULT_ACTIVE_WINDOW_SEC,
    max_nudges: int = DEFAULT_MAX_NUDGES,
) -> dict[str, Any]:
    """Aggregate active-wave lease and subagent/root transcript liveness checks."""
    wave = read_wave_lease(repo)
    nudge_count = int(wave.get("nudge_count", 0)) if isinstance(wave, dict) else 0
    raw_subs = subagent_ids if subagent_ids is not None else (wave.get("subagent_ids") if isinstance(wave, dict) else [])
    eff_brain = Path(brain_root) if brain_root is not None else (Path.home() / ".gemini" / "antigravity" / "brain")
    targets = _collect_health_targets(
        _normalize_subagent_ids(raw_subs), eff_brain, transcript_path,
        active_window_sec=active_window_sec, stall_seconds=stall_seconds,
        nudge_count=nudge_count, max_nudges=max_nudges,
    )
    status, needs_action, action, timer = _aggregate_targets(targets, wave)
    return {
        "status": status, "needs_action": needs_action, "recommended_action": action,
        "next_timer_sec": timer, "wave": wave, "targets": targets,
    }


def _load_encode_toon():
    sibling = Path(__file__).resolve().parent / "toon_codec.py"
    if not sibling.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_toon_codec_for_watchdog", sibling)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fn = getattr(mod, "encode_toon", None)
        return fn if callable(fn) else None
    except Exception:
        return None


def _format_output(payload: dict[str, Any], fmt: str) -> str:
    if fmt == "toon":
        encode_fn = _load_encode_toon()
        if encode_fn is not None:
            try:
                return str(encode_fn(payload, name="watchdog"))
            except Exception:
                pass
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic Antigravity swarm watchdog and wave lease CLI.")
    parser.add_argument("--repo", default=".", help="Repository root containing .asw/state.")
    parser.add_argument("--start-wave", action="store_true", help="Start a new active-wave lease.")
    parser.add_argument("--update-wave", action="store_true", help="Update the existing active-wave lease.")
    parser.add_argument("--complete-wave", action="store_true", help="Mark the active-wave lease complete/terminal.")
    parser.add_argument("--wave-id", default="", help="Wave identifier for --start-wave.")
    parser.add_argument("--phase", default=None, help="Wave phase (e.g. implementing, reviewing).")
    parser.add_argument("--status", default=None, help="Wave status for update/complete.")
    parser.add_argument("--subagents", default=None, help="Comma-separated subagent UUIDs.")
    parser.add_argument("--note", default=None, help="Optional wave note.")
    parser.add_argument("--nudge-increment", type=int, default=None, help="Increment wave nudge counter.")
    parser.add_argument("--check", action="store_true", help="Inspect swarm health and active transcripts.")
    parser.add_argument("--transcript", default=None, help="Path to root transcript.jsonl.")
    parser.add_argument("--brain-root", default=None, help="Override Antigravity brain root directory.")
    parser.add_argument("--stall-seconds", type=float, default=DEFAULT_STALL_SECONDS, help="Stall idle threshold.")
    parser.add_argument("--active-window-seconds", type=float, default=DEFAULT_ACTIVE_WINDOW_SEC, help="Active tool window.")
    parser.add_argument("--max-nudges", type=int, default=DEFAULT_MAX_NUDGES, help="Max watchdog nudges before escalation.")
    parser.add_argument("--format", choices=["json", "toon"], default="json", help="Output serialization format.")
    parser.add_argument("--json", action="store_true", help="Alias for --format json.")
    return parser


def _dispatch_cli(args: argparse.Namespace) -> dict[str, Any]:
    if args.start_wave:
        return start_wave_lease(
            args.repo,
            wave_id=args.wave_id or "wave-1",
            phase=args.phase or "implementing",
            subagent_ids=args.subagents,
            note=args.note or "",
        )
    if args.update_wave:
        return update_wave_lease(
            args.repo,
            phase=args.phase,
            subagent_ids=args.subagents,
            status=args.status,
            nudge_increment=args.nudge_increment,
            note=args.note,
        )
    if args.complete_wave:
        return complete_wave_lease(
            args.repo,
            status=args.status or "completed",
            note=args.note or "",
        )
    return check_swarm_health(
        args.repo,
        subagent_ids=args.subagents,
        transcript_path=args.transcript,
        brain_root=args.brain_root,
        stall_seconds=args.stall_seconds,
        active_window_sec=args.active_window_seconds,
        max_nudges=args.max_nudges,
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    parser = _build_parser()
    args = parser.parse_args(argv)
    has_action = bool(args.start_wave or args.update_wave or args.complete_wave or args.check or args.transcript)
    if not has_action:
        parser.print_help()
        return 2
    fmt = "json" if args.json else args.format
    try:
        result = _dispatch_cli(args)
    except (FileNotFoundError, ValueError) as exc:
        print(_format_output({"ok": False, "error": str(exc)}, fmt), file=sys.stderr)
        return 1
    print(_format_output(result, fmt))
    return 0


if __name__ == "__main__":
    sys.exit(main())
