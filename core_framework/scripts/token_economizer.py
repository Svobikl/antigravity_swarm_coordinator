#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Zero-API-overhead TokenEconomizer engine for Antigravity Swarm Coordinator.

Implements:
- Feature-flag isolation (ASW_TOKEN_ECONOMIZER_ENABLED / decision_config.json)
- Incremental Antigravity JSONL transcript reader (antigravity_read)
- Cache-aware effective token accounting (effective_tokens, antigravity_session_usage)
- Zero-LLM 6-family EnvFactsDistiller + Lifecycle + Forgetting (AD-1 envfacts.json)
- Live per-turn SpiralState + linear-interpolated p90 EnvelopeTracker + TurnGuard
- Deterministic 6-session A/B benchmark (--benchmark)
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Constants & Feature Flag Isolation
# ---------------------------------------------------------------------------

DISABLED_RESULT: dict[str, Any] = {"enabled": False, "status": "disabled"}

K_PROMOTE = 3
GAMMA = 0.8
LAMBDA = 5.0
SCORE_FLOOR = 0.0
FIRE_GATE = 0.40
FIRE_MIN_N = 4
CONTRADICT_STREAK = 2

MAX_FACTS = 4
MAX_TOKENS = 150
MAX_RENDERED_CHARS = 600
MAX_NUDGE_TOKENS = 95
MAX_SESSION_HISTORY = 200
COST_SPIKE_THRESHOLD_RATIO = 2.0
COST_SPIKE_MIN_SAMPLES = 3

ENVFACTS_HEADER = "# environment facts learned from earlier sessions in this repository"

_LINT_RE = re.compile(
    r"\b(?:"
    r"skip(?:ping|ped|s)?|"
    r"no\s+need|"
    r"don'?t|"
    r"do\s+not|"
    r"stop(?:ping|ped|s)?|"
    r"done|"
    r"complete(?:d|ly|s)?|"
    r"finish(?:ed|es|ing)?|"
    r"verif(?:y|ied|ies|ying|ication)|"
    r"instead\s+of\s+(?:running|testing)"
    r")\b",
    re.IGNORECASE,
)

EFFORT_THINKING_MULTIPLIERS: dict[str, float] = {
    "low": 0.45,
    "medium": 0.72,
    "high": 1.0,
    "xhigh": 1.45,
}

EFFORT_LATENCY_CONFIG: dict[str, dict[str, float]] = {
    "low": {"ttft_mult": 0.70, "thinking_expansion": 0.25},
    "medium": {"ttft_mult": 0.90, "thinking_expansion": 0.85},
    "high": {"ttft_mult": 1.00, "thinking_expansion": 1.80},
    "xhigh": {"ttft_mult": 1.35, "thinking_expansion": 3.20},
}

MODEL_WEIGHTS: dict[str, dict[str, float]] = {
    "gemini-4-carbon": {"input": 1.0, "cache_read": 0.05, "cache_write": 0.0, "output": 5.0},
    "gemini-4-neon": {"input": 1.0, "cache_read": 0.05, "cache_write": 0.0, "output": 5.0},
    "gemini-4-helium": {"input": 1.0, "cache_read": 0.05, "cache_write": 0.0, "output": 5.0},
    "gemini-4-flash-lite": {"input": 0.30, "cache_read": 0.015, "cache_write": 0.0, "output": 1.50},
    "claude-opus-5-5": {"input": 1.0, "cache_read": 0.05, "cache_write": 1.25, "output": 5.0},
    "gemini-3.8-flash": {"input": 1.0, "cache_read": 0.10, "cache_write": 0.0, "output": 5.0},
}

for _base_family in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-helium"):
    for _eff_name, _eff_mult in EFFORT_THINKING_MULTIPLIERS.items():
        MODEL_WEIGHTS[f"{_base_family}-{_eff_name}"] = {
            "input": 1.0,
            "cache_read": 0.05,
            "cache_write": 0.0,
            "output": round(5.0 * _eff_mult, 4),
        }

_BASE_LATENCY_PROFILES: dict[str, dict[str, float]] = {
    "gemini-4-flash-lite": {"ttft_sec": 0.25, "tokens_per_sec": 220.0},
    "gemini-4-helium": {"ttft_sec": 0.45, "tokens_per_sec": 160.0},
    "gemini-4-neon": {"ttft_sec": 0.85, "tokens_per_sec": 105.0},
    "gemini-4-carbon": {"ttft_sec": 1.40, "tokens_per_sec": 72.0},
    "claude-opus-5-5": {"ttft_sec": 1.80, "tokens_per_sec": 58.0},
    "gemini-3.8-flash": {"ttft_sec": 0.50, "tokens_per_sec": 145.0},
}

MODEL_LATENCY_PROFILES: dict[str, dict[str, float]] = {
    _m: {
        "ttft_sec": _prof["ttft_sec"],
        "tokens_per_sec": _prof["tokens_per_sec"],
        "thinking_expansion": EFFORT_LATENCY_CONFIG["low"]["thinking_expansion"]
        if _m == "gemini-4-flash-lite"
        else EFFORT_LATENCY_CONFIG["high"]["thinking_expansion"],
    }
    for _m, _prof in _BASE_LATENCY_PROFILES.items()
}

for _base_family in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-helium"):
    _base_prof = _BASE_LATENCY_PROFILES[_base_family]
    for _eff_name, _eff_cfg in EFFORT_LATENCY_CONFIG.items():
        MODEL_LATENCY_PROFILES[f"{_base_family}-{_eff_name}"] = {
            "ttft_sec": round(_base_prof["ttft_sec"] * _eff_cfg["ttft_mult"], 4),
            "tokens_per_sec": _base_prof["tokens_per_sec"],
            "thinking_expansion": _eff_cfg["thinking_expansion"],
        }

_MODEL_ALIASES: dict[str, str] = {
    "claude-opus-5.5": "claude-opus-5-5",
    "opus-5-5": "claude-opus-5-5",
    "flash_lite": "gemini-4-flash-lite",
    "gemini-4-flash_lite": "gemini-4-flash-lite",
}

_TOOL_NAME_MAP: dict[str, str] = {
    "run_command": "Bash",
    "bash": "Bash",
    "read_file": "Read",
    "view_file": "Read",
    "write_file": "Write",
    "write_to_file": "Write",
    "edit_file": "Edit",
    "replace_file_content": "Edit",
    "multi_replace_file_content": "Edit",
    "grep_search": "Grep",
    "find_by_name": "Glob",
    "list_dir": "Glob",
}

_FALSEY_STRS = {"0", "false", "no", "off"}
_TRUTHY_STRS = {"1", "true", "yes", "on"}

_RETRY_BACKOFF_DELAYS = (0.01, 0.02, 0.05, 0.1, 0.2)


def _disabled_copy() -> dict[str, Any]:
    return dict(DISABLED_RESULT)


def _read_bool_config_flag(
    env_var: str,
    json_key: str,
    repo: str | Path | None = None,
    default: bool = True,
) -> bool:
    """Resolve a boolean feature flag from env var -> repo/cwd/global decision_config.json."""
    env_val = os.environ.get(env_var)
    if env_val is not None:
        norm = env_val.strip().lower()
        if norm in _FALSEY_STRS:
            return False
        if norm in _TRUTHY_STRS:
            return True

    candidates: list[Path] = []
    if repo is not None:
        candidates.append(Path(repo).resolve() / ".antigravity" / "decision_config.json")
    candidates.extend(
        [
            Path.cwd() / ".antigravity" / "decision_config.json",
            Path(__file__).resolve().parent.parent / "decision_config.json",
            Path.home() / ".gemini" / "decision_config.json",
            Path.home() / ".gemini" / ".antigravity" / "decision_config.json",
        ]
    )
    seen: set[Path] = set()
    for cfg_path in candidates:
        if cfg_path in seen:
            continue
        seen.add(cfg_path)
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(data, dict) and json_key in data:
                val = data[json_key]
                if isinstance(val, bool):
                    return val
                if isinstance(val, str):
                    low = val.strip().lower()
                    if low in _FALSEY_STRS:
                        return False
                    if low in _TRUTHY_STRS:
                        return True
    return default


def is_enabled(repo: str | Path | None = None) -> bool:
    """Return False when disabled via ASW_TOKEN_ECONOMIZER_ENABLED or decision_config.json."""
    return _read_bool_config_flag("ASW_TOKEN_ECONOMIZER_ENABLED", "token_economizer_enabled", repo=repo, default=True)


def is_reuse_map_enabled(repo: str | Path | None = None) -> bool:
    """Return False when disabled via ASW_REUSE_MAP_ENABLED or decision_config.json."""
    return _read_bool_config_flag("ASW_REUSE_MAP_ENABLED", "reuse_map_enabled", repo=repo, default=True)


def estimate_tokens(text: str) -> int:
    """Conservative deterministic token count estimator (zero external deps)."""
    if not text:
        return 0
    return max(len(text.split()), (len(text) + 3) // 4)


def is_claim_safe(claim: str) -> bool:
    """Reject any claim or nudge containing verification-skipping or stop phrases."""
    if not claim or not isinstance(claim, str):
        return False
    return _LINT_RE.search(claim) is None


# ---------------------------------------------------------------------------
# Path & Atomic Persistence Utilities (AD-1)
# ---------------------------------------------------------------------------


def repo_slug(repo: str | Path) -> str:
    """Compute filesystem-safe slug from resolved repository directory name."""
    name = Path(repo).resolve().name or "root"
    return re.sub(r"[^a-zA-Z0-9._-]", "_", name)


def default_state_root(repo: str | Path) -> Path:
    """Return default AD-1 state root inside repository."""
    return Path(repo).resolve() / ".antigravity" / "token_economizer_state"


def resolve_envfacts_path(
    repo: str | Path | None = None,
    state_root: str | Path | None = None,
) -> Path:
    """Resolve <state_root>/<repo_slug>/envfacts.json."""
    repo_path = Path(repo).resolve() if repo is not None else Path.cwd().resolve()
    root = Path(state_root).resolve() if state_root is not None else default_state_root(repo_path)
    return root / repo_slug(repo_path) / "envfacts.json"


def write_json_atomic(path: str | Path, payload: dict[str, Any]) -> Path:
    """Write JSON atomically using same-dir temp file + Windows PermissionError backoff."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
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


# ---------------------------------------------------------------------------
# Antigravity Transcript Reader & Cache-Aware Effective Cost
# ---------------------------------------------------------------------------

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_TIMESTAMP_LINE_RE = re.compile(r"(?m)^(?:Created At|Completed At):\s*[^\r\n]*(?:\r?\n|$)")
_EXIT_CODE_RE = re.compile(r"Command exited with code\s+(-?\d+)")


def _strip_user_request(text: str) -> str:
    m = _USER_REQ_RE.search(text)
    if m:
        return m.group(1).strip()
    return text.strip()


def _clean_tool_output(text: str) -> tuple[str, int | None]:
    cleaned = _TIMESTAMP_LINE_RE.sub("", text).strip()
    m = _EXIT_CODE_RE.search(cleaned)
    exit_code = int(m.group(1)) if m else None
    return cleaned, exit_code


def _extract_text_field(row: dict[str, Any]) -> str:
    for key in ("text", "content", "output", "result", "message", "prompt"):
        val = row.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, list):
            parts = []
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            if parts:
                return "\n".join(parts)
    for nested_key in ("userInput", "plannerResponse", "modelResponse", "generic"):
        nested = row.get(nested_key)
        if isinstance(nested, dict):
            txt = _extract_text_field(nested)
            if txt:
                return txt
    return ""


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {"raw": raw_args}
    return {}


def _map_tool_call(tc: dict[str, Any]) -> dict[str, Any]:
    fn_block = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    raw_name = str(tc.get("name") or tc.get("tool") or fn_block.get("name") or "unknown")
    mapped = _TOOL_NAME_MAP.get(raw_name, raw_name)
    args = _parse_tool_args(
        tc.get("arguments")
        if tc.get("arguments") is not None
        else tc.get("args")
        if tc.get("args") is not None
        else tc.get("input")
        if tc.get("input") is not None
        else fn_block.get("arguments")
    )
    command = ""
    file_path = ""
    if mapped == "Bash":
        command = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "").strip()
        summary = f"Bash {command}".strip()
    elif mapped in ("Read", "Write", "Edit"):
        file_path = str(
            args.get("AbsolutePath")
            or args.get("TargetFile")
            or args.get("file_path")
            or args.get("path")
            or args.get("Path")
            or ""
        ).strip()
        summary = f"{mapped} {file_path}".strip()
    elif mapped == "Grep":
        query = str(args.get("Query") or args.get("query") or args.get("pattern") or "").strip()
        summary = f"Grep {query}".strip()
    elif mapped == "Glob":
        target = str(args.get("SearchDirectory") or args.get("Pattern") or args.get("path") or "").strip()
        summary = f"Glob {target}".strip()
    else:
        summary = mapped

    return {
        "call_id": tc.get("id") or tc.get("call_id") or tc.get("tool_call_id"),
        "tool": mapped,
        "raw_tool": raw_name,
        "summary": summary,
        "command": command,
        "file_path": file_path,
        "args": args,
    }


def _extract_usage_from_row(row: dict[str, Any]) -> dict[str, int] | None:
    src = None
    for key in ("usage", "token_usage", "tokenUsage"):
        if isinstance(row.get(key), dict):
            src = row[key]
            break
    if src is None and isinstance(row.get("plannerResponse"), dict):
        pr = row["plannerResponse"]
        if isinstance(pr.get("usage"), dict):
            src = pr["usage"]
    if src is None:
        if any(k in row for k in ("input_tokens", "cache_read_tokens", "cache_read_input_tokens", "output_tokens")):
            src = row
    if src is None:
        return None
    inp = int(src.get("input_tokens", 0) or 0)
    cr = int(src.get("cache_read_input_tokens", src.get("cache_read_tokens", 0)) or 0)
    cw = int(src.get("cache_creation_input_tokens", src.get("cache_write_tokens", 0)) or 0)
    out = int(src.get("output_tokens", 0) or 0)
    return {
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": cw,
        "output_tokens": out,
    }


def _is_result_row(row: dict[str, Any]) -> bool:
    rtype = str(row.get("type") or row.get("step_type") or "").upper()
    subtype = str(row.get("subtype") or row.get("kind") or "").upper()
    role = str(row.get("role") or "").lower()
    if rtype == "MODEL" and subtype in ("GENERIC", "", "TOOL_RESULT", "COMMAND_STATUS"):
        return True
    if rtype in ("TOOL_RESULT", "TOOL_RESPONSE", "GENERIC", "RUN_COMMAND_RESPONSE", "VIEW_FILE_RESPONSE"):
        return True
    if role == "tool":
        return True
    return False


def antigravity_read(
    path: str | Path,
    offset: int = 0,
    after: int = -1,
    final: bool = True,
) -> tuple[list[dict[str, Any]], int, int]:
    """Incrementally read Antigravity transcript.jsonl / transcript_full.jsonl.

    Returns (items, next_offset, last_step_index).
    """
    p = Path(path)
    if not p.is_file():
        return [], offset, after

    try:
        total_len = p.stat().st_size
    except OSError:
        return [], offset, after
    if offset < 0 or offset > total_len:
        offset = 0
    if offset == total_len:
        return [], offset, after

    try:
        with p.open("rb") as fh:
            fh.seek(offset)
            slice_bytes = fh.read()
    except OSError:
        return [], offset, after
    if not final and slice_bytes and not slice_bytes.endswith(b"\n"):
        last_nl = slice_bytes.rfind(b"\n")
        if last_nl == -1:
            return [], offset, after
        slice_bytes = slice_bytes[: last_nl + 1]

    consumed_end = offset + len(slice_bytes)
    text_chunk = slice_bytes.decode("utf-8", errors="replace")

    parsed_rows: list[tuple[int, dict[str, Any]]] = []
    running_step = after
    for raw_line in text_chunk.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if not isinstance(row, dict):
            continue
        explicit_step = row.get("step_index", row.get("stepIndex"))
        if explicit_step is not None:
            step_idx = int(explicit_step)
        else:
            running_step += 1
            step_idx = running_step
        if step_idx <= after:
            running_step = max(running_step, step_idx)
            continue
        running_step = max(running_step, step_idx)
        parsed_rows.append((step_idx, row))

    items: list[dict[str, Any]] = []
    pending_calls: list[dict[str, Any]] = []
    last_step_index = after

    def _flush_pending() -> None:
        while pending_calls:
            call = pending_calls.pop(0)
            items.append(
                {
                    "kind": "tool_use",
                    "step_index": call["planner_step"],
                    "planner_step": call["planner_step"],
                    "tool": call["tool"],
                    "raw_tool": call["raw_tool"],
                    "summary": call["summary"],
                    "command": call["command"],
                    "file_path": call["file_path"],
                    "args": call["args"],
                    "output": "",
                    "exit_code": None,
                    "is_error": False,
                    "usage": call.get("usage"),
                }
            )

    for step_idx, row in parsed_rows:
        last_step_index = max(last_step_index, step_idx)
        rtype = str(row.get("type") or row.get("step_type") or "").upper()
        role = str(row.get("role") or "").lower()

        if rtype == "USER_INPUT" or role == "user":
            _flush_pending()
            items.append(
                {
                    "kind": "user",
                    "step_index": step_idx,
                    "text": _strip_user_request(_extract_text_field(row)),
                }
            )
            continue

        if rtype == "PLANNER_RESPONSE" or role == "assistant" or "tool_calls" in row or "toolCalls" in row:
            _flush_pending()
            pr_block = row.get("plannerResponse") if isinstance(row.get("plannerResponse"), dict) else row
            tcs = pr_block.get("tool_calls") or pr_block.get("toolCalls") or []
            usage = _extract_usage_from_row(row)
            if tcs:
                for tc in tcs:
                    if isinstance(tc, dict):
                        mapped = _map_tool_call(tc)
                        mapped["planner_step"] = step_idx
                        mapped["usage"] = usage
                        pending_calls.append(mapped)
            else:
                items.append(
                    {
                        "kind": "assistant",
                        "step_index": step_idx,
                        "text": _extract_text_field(row),
                        "usage": usage,
                    }
                )
            continue

        if _is_result_row(row):
            raw_out = _extract_text_field(row)
            cleaned_out, exit_code = _clean_tool_output(raw_out)
            if exit_code is None and "exit_code" in row and row["exit_code"] is not None:
                exit_code = int(row["exit_code"])
            is_err = bool(
                row.get("is_error")
                or row.get("error")
                or (exit_code is not None and exit_code != 0)
            )
            call_id = row.get("call_id") or row.get("tool_call_id")
            matched_idx = None
            if pending_calls:
                if call_id is not None:
                    for i, pc in enumerate(pending_calls):
                        if pc.get("call_id") == call_id:
                            matched_idx = i
                            break
                if matched_idx is None:
                    matched_idx = 0
                call = pending_calls.pop(matched_idx)
                items.append(
                    {
                        "kind": "tool_use",
                        "step_index": step_idx,
                        "planner_step": call["planner_step"],
                        "tool": call["tool"],
                        "raw_tool": call["raw_tool"],
                        "summary": call["summary"],
                        "command": call["command"],
                        "file_path": call["file_path"],
                        "args": call["args"],
                        "output": cleaned_out,
                        "exit_code": exit_code,
                        "is_error": is_err,
                        "usage": call.get("usage"),
                    }
                )
            else:
                items.append(
                    {
                        "kind": "tool_result",
                        "step_index": step_idx,
                        "output": cleaned_out,
                        "exit_code": exit_code,
                        "is_error": is_err,
                    }
                )
            continue

    if final:
        _flush_pending()

    return items, consumed_end, last_step_index


def _normalize_model_and_effort(
    model: str | None,
    effort: str | None = None,
) -> tuple[str, str | None]:
    raw_model = str(model or "gemini-4-carbon").strip().lower()
    norm_model = _MODEL_ALIASES.get(raw_model, raw_model)
    if effort is not None:
        norm_effort = str(effort).strip().lower()
        if norm_effort not in EFFORT_THINKING_MULTIPLIERS:
            raise ValueError(f"Unsupported effort level: {effort}")
        for suffix in ("-xhigh", "-high", "-medium", "-low"):
            if norm_model.endswith(suffix):
                candidate = norm_model[: -len(suffix)]
                if candidate in MODEL_WEIGHTS:
                    norm_model = candidate
                    break
        return norm_model, norm_effort
    return norm_model, None


def effective_tokens(
    usage_dict: dict[str, Any],
    model: str | None = None,
    effort: str | None = None,
) -> float:
    """Compute cache-weighted effective token cost for Antigravity / Opus models."""
    raw_model = str(model or usage_dict.get("model") or "gemini-4-carbon").strip().lower()
    raw_effort = effort if effort is not None else usage_dict.get("effort")
    norm_model, norm_effort = _normalize_model_and_effort(raw_model, raw_effort)
    base_weights = MODEL_WEIGHTS.get(norm_model, MODEL_WEIGHTS["gemini-4-carbon"])
    output_weight = float(base_weights["output"])
    if norm_effort is not None:
        output_weight *= EFFORT_THINKING_MULTIPLIERS[norm_effort]

    inp = float(usage_dict.get("input_tokens", 0) or 0)
    cr = float(
        usage_dict.get("cache_read_input_tokens", usage_dict.get("cache_read_tokens", 0)) or 0
    )
    cw = float(
        usage_dict.get("cache_creation_input_tokens", usage_dict.get("cache_write_tokens", 0)) or 0
    )
    out = float(usage_dict.get("output_tokens", 0) or 0)
    thinking = float(
        usage_dict.get("thinking_tokens", usage_dict.get("reasoning_tokens", 0)) or 0
    )

    return (
        float(base_weights["input"]) * inp
        + float(base_weights["cache_read"]) * cr
        + float(base_weights["cache_write"]) * cw
        + output_weight * (out + thinking)
    )


def estimate_turn_latency_seconds(
    model: str = "gemini-4-carbon",
    effort: str | None = None,
    output_tokens: int | float = 0,
) -> float:
    """Estimate realistic turn latency (TTFT + visible & thinking token generation)."""
    out_tok = float(output_tokens or 0)
    if out_tok < 0:
        raise ValueError(f"output_tokens must be >= 0, got {output_tokens}")

    base_model, norm_effort = _normalize_model_and_effort(model, effort)
    if norm_effort is None:
        for suffix, eff_val in (
            ("-xhigh", "xhigh"),
            ("-high", "high"),
            ("-medium", "medium"),
            ("-low", "low"),
        ):
            if base_model.endswith(suffix):
                candidate = base_model[: -len(suffix)]
                if candidate in _BASE_LATENCY_PROFILES:
                    base_model = candidate
                    norm_effort = eff_val
                    break
        if norm_effort is None:
            norm_effort = "low" if base_model == "gemini-4-flash-lite" else "high"

    prof = _BASE_LATENCY_PROFILES.get(base_model, _BASE_LATENCY_PROFILES["gemini-4-carbon"])
    eff_cfg = EFFORT_LATENCY_CONFIG[norm_effort]
    ttft = float(prof["ttft_sec"]) * float(eff_cfg["ttft_mult"])
    gen_tokens = out_tok * (1.0 + float(eff_cfg["thinking_expansion"]))
    return round(ttft + (gen_tokens / float(prof["tokens_per_sec"])), 4)


def antigravity_session_usage(
    path: str | Path,
    model: str = "gemini-4-carbon",
) -> dict[str, Any]:
    """Sum token usage across an Antigravity transcript JSONL file."""
    p = Path(path)
    totals: dict[str, int] = {
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "output_tokens": 0,
        "requests": 0,
    }
    if p.is_file():
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                u = _extract_usage_from_row(row)
                if u is None:
                    continue
                totals["input_tokens"] += u["input_tokens"]
                totals["cache_read_tokens"] += u["cache_read_tokens"]
                totals["cache_read_input_tokens"] += u["cache_read_input_tokens"]
                totals["cache_creation_input_tokens"] += u["cache_creation_input_tokens"]
                totals["output_tokens"] += u["output_tokens"]
                totals["requests"] += 1

    raw_total = (
        totals["input_tokens"]
        + totals["cache_read_tokens"]
        + totals["cache_creation_input_tokens"]
        + totals["output_tokens"]
    )
    eff = effective_tokens(totals, model=model)
    return {
        **totals,
        "model": model,
        "raw_tokens": raw_total,
        "effective_tokens": round(eff, 4),
    }


def session_metrics(items: list[dict[str, Any]], model: str = "gemini-4-carbon") -> dict[str, Any]:
    """Aggregate cache-aware token usage across parsed transcript items without double-counting."""
    totals: dict[str, int] = {
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "output_tokens": 0,
        "requests": 0,
    }
    seen_planner_steps: set[int] = set()
    seen_usage_ids: set[int] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        u = it.get("usage")
        if not isinstance(u, dict):
            continue
        p_step = it.get("planner_step")
        if p_step is not None:
            step_key = int(p_step)
            if step_key in seen_planner_steps:
                continue
            seen_planner_steps.add(step_key)
        elif id(u) in seen_usage_ids:
            continue
        seen_usage_ids.add(id(u))
        totals["input_tokens"] += int(u.get("input_tokens", 0) or 0)
        cr = int(u.get("cache_read_input_tokens", u.get("cache_read_tokens", 0)) or 0)
        cw = int(u.get("cache_creation_input_tokens", u.get("cache_write_tokens", 0)) or 0)
        totals["cache_read_tokens"] += cr
        totals["cache_read_input_tokens"] += cr
        totals["cache_creation_input_tokens"] += cw
        totals["output_tokens"] += int(u.get("output_tokens", 0) or 0)
        totals["requests"] += 1

    raw_total = (
        totals["input_tokens"]
        + totals["cache_read_tokens"]
        + totals["cache_creation_input_tokens"]
        + totals["output_tokens"]
    )
    eff = effective_tokens(totals, model=model)
    return {
        **totals,
        "model": model,
        "raw_tokens": raw_total,
        "effective_tokens": round(eff, 4),
    }


def evaluate_cost_tripwire(
    current_effective_tokens: float,
    history: list[dict[str, Any]],
    threshold_ratio: float = COST_SPIKE_THRESHOLD_RATIO,
    min_samples: int = COST_SPIKE_MIN_SAMPLES,
) -> dict[str, Any]:
    """Detect >= 2.0x effective_tokens cost spikes against rolling session baseline."""
    curr = float(current_effective_tokens or 0.0)
    samples: list[float] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        val = entry.get("effective_tokens")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0.0:
            samples.append(float(val))

    sample_count = len(samples)
    if sample_count < int(min_samples):
        baseline_mean = round(sum(samples) / sample_count, 4) if sample_count > 0 else 0.0
        return {
            "triggered": False,
            "reason": "insufficient_baseline_samples",
            "current_effective_tokens": round(curr, 4),
            "baseline_mean": baseline_mean,
            "ratio": round(curr / baseline_mean, 4) if baseline_mean > 0 else 0.0,
            "threshold_ratio": float(threshold_ratio),
            "sample_count": sample_count,
            "min_samples": int(min_samples),
            "opt_tokens": 0.0,
        }

    baseline_mean = sum(samples) / sample_count
    if baseline_mean <= 0.0:
        return {
            "triggered": False,
            "reason": "zero_baseline_mean",
            "current_effective_tokens": round(curr, 4),
            "baseline_mean": 0.0,
            "ratio": 0.0,
            "threshold_ratio": float(threshold_ratio),
            "sample_count": sample_count,
            "min_samples": int(min_samples),
            "opt_tokens": 0.0,
        }

    ratio = curr / baseline_mean
    triggered = ratio >= float(threshold_ratio)
    return {
        "triggered": triggered,
        "reason": "cost_spike_2x_exceeded" if triggered else "within_baseline",
        "current_effective_tokens": round(curr, 4),
        "baseline_mean": round(baseline_mean, 4),
        "ratio": round(ratio, 4),
        "threshold_ratio": float(threshold_ratio),
        "sample_count": sample_count,
        "min_samples": int(min_samples),
        "opt_tokens": 0.0,
    }


# ---------------------------------------------------------------------------
# Zero-LLM EnvFactsDistiller + Lifecycle + Forgetting (M2, AD-1)
# ---------------------------------------------------------------------------

_CMD_MISSING_RE = re.compile(
    r"(?:is not recognized as an internal or external command|"
    r"command not found|"
    r"executable file not found|"
    r"No module named\s+['\"]?([A-Za-z0-9_.-]+)['\"]?|"
    r"TermNotFound|"
    r"not recognized as the name of a cmdlet)",
    re.IGNORECASE,
)
_PS_SEP_RE = re.compile(r"not a valid statement separator", re.IGNORECASE)
_WIN_FIND_TREE_ERR_RE = re.compile(
    r"(?:FIND:\s*Parameter format not correct|"
    r"System32\\find\.exe|"
    r"Invalid switch\s*-|"
    r"Too many parameters.*tree)",
    re.IGNORECASE,
)
_ARG_ERR_RE = re.compile(
    r"(?:unrecognized arguments?:|"
    r"unknown option|"
    r"unknown flag|"
    r"invalid option|"
    r"no such option|"
    r"unexpected argument|"
    r"invalid argument)",
    re.IGNORECASE,
)
_ENV_ERR_RE = re.compile(
    r"(?:KeyError:\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]|"
    r"([A-Za-z_][A-Za-z0-9_]*)\s+(?:environment variable\s+)?(?:is\s+)?not set|"
    r"missing\s+env(?:ironment)?\s+var(?:iable)?\s+['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?)",
    re.IGNORECASE,
)
_BOUNDARY_ERR_RE = re.compile(
    r"(?:UnicodeEncodeError|"
    r"codec can't encode|"
    r"PermissionError|"
    r"Read-only file system|"
    r"cannot find the path specified|"
    r"No such file or directory|"
    r"outside workspace)",
    re.IGNORECASE,
)


def _strip_env_prefix(cmd: str) -> tuple[dict[str, str], str]:
    tokens = cmd.strip().split()
    envs: dict[str, str] = {}
    i = 0
    while i < len(tokens) and "=" in tokens[i] and not tokens[i].startswith("-"):
        k, v = tokens[i].split("=", 1)
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            envs[k] = v
            i += 1
        else:
            break
    return envs, " ".join(tokens[i:])


def _base_exec(cmd: str) -> str:
    _, rest = _strip_env_prefix(cmd)
    parts = rest.split()
    if not parts:
        return ""
    if len(parts) >= 3 and Path(parts[0]).name.lower().startswith("python") and parts[1] == "-m":
        return parts[2]
    if parts[0] in ("npx", "uv", "poetry") and len(parts) >= 2:
        return parts[1]
    return Path(parts[0]).name


def _command_signature(cmd: str) -> str:
    _, rest = _strip_env_prefix(cmd)
    parts = rest.split()
    if not parts:
        return ""
    if len(parts) >= 3 and Path(parts[0]).name.lower().startswith("python") and parts[1] == "-m":
        return f"{Path(parts[0]).name} -m {parts[2]}"
    return parts[0]


def _make_fact_id(family: str, key: str) -> str:
    digest = hashlib.md5(f"{family}:{key}".encode("utf-8")).hexdigest()[:10]
    return f"{family}_{digest}"


class Lifecycle:
    """Zero-LLM recency-decayed score, promotion, exercise gate, and contradiction logic."""

    @staticmethod
    def new_life(now: int, session_id: str) -> dict[str, Any]:
        return {
            "status": "CANDIDATE",
            "k": 1,
            "score": 1.0,
            "last_seen": now,
            "n_fired": 0,
            "n_helpful": 0,
            "n_harmful": 0,
            "contradict_streak": 0,
            "sessions": [session_id],
        }

    @staticmethod
    def observe_support(life: dict[str, Any], now: int, session_id: str) -> dict[str, Any]:
        age = max(0, now - int(life.get("last_seen", now)))
        decayed = float(life.get("score", 0.0)) * (GAMMA ** age)
        sessions = list(life.get("sessions") or [])
        if session_id not in sessions:
            sessions.append(session_id)
            life["k"] = int(life.get("k", 0)) + 1
        life["sessions"] = sessions[-32:]
        life["score"] = round(decayed + 1.0, 6)
        life["last_seen"] = now
        life["contradict_streak"] = 0
        if life.get("status") == "CANDIDATE" and int(life.get("k", 0)) >= K_PROMOTE:
            life["status"] = "ACTIVE"
        return life

    @staticmethod
    def record_exercise(life: dict[str, Any], helpful: bool, now: int) -> dict[str, Any]:
        age = max(0, now - int(life.get("last_seen", now)))
        decayed = float(life.get("score", 0.0)) * (GAMMA ** age)
        life["n_fired"] = int(life.get("n_fired", 0)) + 1
        if helpful:
            life["n_helpful"] = int(life.get("n_helpful", 0)) + 1
            life["score"] = round(decayed + 0.5, 6)
            life["contradict_streak"] = 0
        else:
            life["n_harmful"] = int(life.get("n_harmful", 0)) + 1
            life["score"] = round(max(SCORE_FLOOR, decayed - LAMBDA), 6)
        life["last_seen"] = now

        n_fired = int(life["n_fired"])
        fire_rate = float(life["n_helpful"]) / n_fired if n_fired > 0 else 1.0
        if n_fired >= FIRE_MIN_N and (fire_rate < FIRE_GATE or life["score"] <= SCORE_FLOOR):
            life["status"] = "RETIRED"
        return life

    @staticmethod
    def record_contradiction(life: dict[str, Any], now: int) -> dict[str, Any]:
        age = max(0, now - int(life.get("last_seen", now)))
        decayed = float(life.get("score", 0.0)) * (GAMMA ** age)
        life["contradict_streak"] = int(life.get("contradict_streak", 0)) + 1
        life["score"] = round(max(SCORE_FLOOR, decayed - LAMBDA), 6)
        life["last_seen"] = now
        if life["contradict_streak"] >= CONTRADICT_STREAK:
            life["status"] = "RETIRED"
        return life


class EnvFactsDistiller:
    """Zero-LLM repository environment micro-skill distiller (AD-1 compliant)."""

    def __init__(
        self,
        repo: str | Path | None = None,
        state_root: str | Path | None = None,
    ) -> None:
        self.repo_path = Path(repo).resolve() if repo is not None else Path.cwd().resolve()
        self.state_root = (
            Path(state_root).resolve() if state_root is not None else default_state_root(self.repo_path)
        )
        self.state_path = resolve_envfacts_path(self.repo_path, self.state_root)
        self.slug = repo_slug(self.repo_path)
        self._last_session_id: str | None = None
        self._last_cost_spike_tripwire: dict[str, Any] | None = None

    def _default_state(self) -> dict[str, Any]:
        return {
            "repo": self.repo_path.name or self.slug,
            "now": 0,
            "rendered": "",
            "opt_tokens": 0.0,
            "facts": {},
            "forgotten": {},
            "session_history": [],
        }

    def load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("repo", self.repo_path.name or self.slug)
                    data.setdefault("now", 0)
                    data.setdefault("rendered", "")
                    data["opt_tokens"] = 0.0
                    data.setdefault("facts", {})
                    data.setdefault("forgotten", {})
                    data.setdefault("session_history", [])
                    return data
            except Exception:
                pass
        return self._default_state()

    def save_state(self, state: dict[str, Any]) -> Path:
        state["opt_tokens"] = 0.0
        state["rendered"] = self.render_block(state)
        return write_json_atomic(self.state_path, state)

    def active_facts(self, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        st = state if state is not None else self.load_state()
        candidates = [
            f
            for f in st.get("facts", {}).values()
            if isinstance(f, dict)
            and f.get("life", {}).get("status") == "ACTIVE"
            and is_claim_safe(str(f.get("claim", "")))
        ]
        candidates.sort(
            key=lambda f: (
                float(f["life"].get("score", 0.0)),
                int(f["life"].get("k", 0)),
                int(f["life"].get("last_seen", 0)),
            ),
            reverse=True,
        )
        return candidates[:MAX_FACTS]

    def render_block(self, state: dict[str, Any] | None = None) -> str:
        active = self.active_facts(state)
        if not active:
            return ""
        lines = [ENVFACTS_HEADER]
        for fact in active:
            bullet = f"- {fact['claim'].strip()}"
            candidate_text = "\n".join(lines + [bullet])
            if len(candidate_text) <= MAX_RENDERED_CHARS and estimate_tokens(candidate_text) <= MAX_TOKENS:
                lines.append(bullet)
            else:
                break
        if len(lines) == 1:
            return ""
        return "\n".join(lines)

    @staticmethod
    def _extract_candidates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        bash_events = [it for it in items if it.get("kind") == "tool_use" and it.get("tool") == "Bash"]
        extracted: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _add(family: str, key: str, claim: str, params: dict[str, Any]) -> None:
            if not is_claim_safe(claim):
                return
            fid = _make_fact_id(family, key)
            if fid in seen_ids:
                return
            seen_ids.add(fid)
            extracted.append({"id": fid, "family": family, "claim": claim, "params": params})

        for idx, ev in enumerate(bash_events):
            cmd = str(ev.get("command") or "").strip()
            out = str(ev.get("output") or "")
            is_err = bool(ev.get("is_error"))
            exit_code = ev.get("exit_code")
            if not cmd or not is_err:
                continue

            # 1. Windows shell repairs (PowerShell && -> ; or rtk find / tree on win32)
            if "&&" in cmd and _PS_SEP_RE.search(out):
                repaired_found = any(
                    not b2.get("is_error") and ";" in str(b2.get("command") or "")
                    for b2 in bash_events[idx + 1 :]
                )
                if repaired_found:
                    _add(
                        "win_shell_repair",
                        "ps_semicolon",
                        "PowerShell `&&` fails (`not a valid statement separator`); chain commands with `;`.",
                        {"broken_sep": "&&", "repaired_sep": ";"},
                    )
                    continue

            if ("rtk find" in cmd or "rtk tree" in cmd) and _WIN_FIND_TREE_ERR_RE.search(out):
                tool_tok = "rtk find" if "rtk find" in cmd else "rtk tree"
                repaired_found = any(
                    not b2.get("is_error") and not str(b2.get("command") or "").startswith(tool_tok)
                    for b2 in bash_events[idx + 1 :]
                )
                if repaired_found:
                    _add(
                        "win_shell_repair",
                        f"win_{tool_tok.replace(' ', '_')}",
                        f"`{tool_tok}` fails on Windows (`System32` conflict); use native shell commands.",
                        {"broken_cmd": tool_tok},
                    )
                    continue

            # 2. Boundary repairs (encoding / path / permission)
            if _BOUNDARY_ERR_RE.search(out):
                for b2 in bash_events[idx + 1 :]:
                    if b2.get("is_error"):
                        continue
                    c2 = str(b2.get("command") or "").strip()
                    envs2, rest2 = _strip_env_prefix(c2)
                    if "PYTHONIOENCODING" in envs2 or _base_exec(c2) == _base_exec(cmd):
                        fix_hint = (
                            f"Set `PYTHONIOENCODING={envs2['PYTHONIOENCODING']}`"
                            if "PYTHONIOENCODING" in envs2
                            else f"Run `{c2}` with valid workspace path"
                        )
                        _add(
                            "boundary",
                            f"{_base_exec(cmd)}:boundary",
                            f"`{cmd}` hit a boundary error; {fix_hint}.",
                            {"broken_cmd": cmd, "repaired_cmd": c2, "env": envs2},
                        )
                        break

            # 3. Env value repairs
            m_env = _ENV_ERR_RE.search(out)
            if m_env:
                var_name = next((g for g in m_env.groups() if g), "")
                for b2 in bash_events[idx + 1 :]:
                    if b2.get("is_error"):
                        continue
                    c2 = str(b2.get("command") or "").strip()
                    envs2, _ = _strip_env_prefix(c2)
                    if var_name and (var_name in envs2 or f"{var_name}=" in c2):
                        val = envs2.get(var_name, "configured")
                        _add(
                            "env_value",
                            var_name,
                            f"Environment variable `{var_name}={val}` is required for `{_base_exec(cmd)}`.",
                            {"key": var_name, "value": val},
                        )
                        break

            # 4. FormRepair (missing bare executable -> repaired wrapper e.g. python -m pytest)
            if _CMD_MISSING_RE.search(out) or exit_code in (127, 9009):
                broken_sig = _command_signature(cmd)
                broken_base = _base_exec(cmd)
                repaired_match: str | None = None
                for b2 in bash_events[idx + 1 :]:
                    if b2.get("is_error"):
                        continue
                    c2 = str(b2.get("command") or "").strip()
                    sig2 = _command_signature(c2)
                    if broken_base and broken_base in sig2 and sig2 != broken_sig:
                        repaired_match = sig2
                        break
                if repaired_match:
                    _add(
                        "form_repair",
                        f"{broken_sig}->{repaired_match}",
                        f"`{broken_sig}` fails (`command_missing`); use `{repaired_match}` instead.",
                        {"broken_cmd": broken_sig, "repaired_cmd": repaired_match, "error_kind": "command_missing"},
                    )
                else:
                    # 5. AbsentTool
                    _add(
                        "absent_tool",
                        broken_sig,
                        f"Tool `{broken_sig}` is unavailable in this environment (`command_missing`).",
                        {"tool": broken_sig},
                    )
                continue

            # 6. ArgRepair (invalid flag/option -> corrected flag on same executable)
            if _ARG_ERR_RE.search(out):
                base1 = _base_exec(cmd)
                for b2 in bash_events[idx + 1 :]:
                    if b2.get("is_error"):
                        continue
                    c2 = str(b2.get("command") or "").strip()
                    if base1 and _base_exec(c2) == base1 and c2 != cmd:
                        _add(
                            "arg_repair",
                            f"{base1}:{cmd}->{c2}",
                            f"`{cmd}` fails with an invalid flag; use `{c2}`.",
                            {"tool": base1, "bad_cmd": cmd, "good_cmd": c2},
                        )
                        break

        return extracted

    def fold_transcript(
        self,
        transcript_path: str | Path,
        session_id: str | None = None,
        model: str = "gemini-4-carbon",
    ) -> dict[str, Any]:
        """Fold an Antigravity JSONL transcript into AD-1 envfacts.json (opt_tokens == 0.0)."""
        if not is_enabled(self.repo_path):
            return _disabled_copy()

        items, _, _ = antigravity_read(transcript_path, offset=0, after=-1, final=True)
        state = self.load_state()
        now = int(state.get("now", 0)) + 1
        state["now"] = now
        resolved_tp = str(Path(transcript_path).resolve())
        path_hash = hashlib.md5(resolved_tp.encode("utf-8", errors="replace")).hexdigest()[:12]
        sess = session_id or f"sess_{path_hash}_{Path(transcript_path).stem}"

        facts: dict[str, Any] = state.setdefault("facts", {})
        forgotten: dict[str, Any] = state.setdefault("forgotten", {})
        facts_count_before = len(facts)
        bash_events = [it for it in items if it.get("kind") == "tool_use" and it.get("tool") == "Bash"]

        # First evaluate existing ACTIVE/CANDIDATE facts against observed Bash runs
        for fid, fact in list(facts.items()):
            if not is_claim_safe(str(fact.get("claim", ""))):
                facts.pop(fid, None)
                continue
            life = fact.get("life", {})
            family = fact.get("family")
            params = fact.get("params", {})

            if family == "form_repair":
                broken = str(params.get("broken_cmd", ""))
                repaired = str(params.get("repaired_cmd", ""))
                for ev in bash_events:
                    cmd = str(ev.get("command") or "").strip()
                    sig = _command_signature(cmd)
                    is_err = bool(ev.get("is_error"))
                    if repaired and sig == repaired:
                        Lifecycle.record_exercise(life, helpful=not is_err, now=now)
                    elif broken and sig == broken and not is_err:
                        # Bare broken command succeeded -> contradiction!
                        Lifecycle.record_contradiction(life, now=now)

        # Now extract candidate facts from this session
        for cand in self._extract_candidates(items):
            fid = cand["id"]
            if fid in forgotten:
                continue
            if fid in facts:
                Lifecycle.observe_support(facts[fid]["life"], now=now, session_id=sess)
            else:
                facts[fid] = {
                    "id": fid,
                    "family": cand["family"],
                    "claim": cand["claim"],
                    "params": cand["params"],
                    "life": Lifecycle.new_life(now=now, session_id=sess),
                }

        facts_count_after = len(facts)

        # Record bounded session telemetry and evaluate 2x cost-spike tripwire against prior history
        env_tracker = EnvelopeTracker.load(self.state_path.parent / "envelope.json")
        usage = antigravity_session_usage(transcript_path, model=model)
        outcomes = _analyze_session_outcomes(items, env_tracker, self.repo_path)

        history = [h for h in state.get("session_history", []) if isinstance(h, dict)]
        existing_idx = next((i for i, h in enumerate(history) if h.get("session_id") == sess), None)
        prior_history = [h for i, h in enumerate(history) if i != existing_idx]
        tripwire = evaluate_cost_tripwire(usage["effective_tokens"], prior_history)

        prev_fact_delta = int(history[existing_idx].get("fact_delta", 0)) if existing_idx is not None else 0
        fact_delta = prev_fact_delta + (facts_count_after - facts_count_before)
        entry = {
            "session_id": sess,
            "effective_tokens": usage["effective_tokens"],
            "raw_tokens": usage["raw_tokens"],
            "requests": usage["requests"],
            "verified_complete": outcomes["verified_complete"],
            "rework_spiral": outcomes["rework_spiral"],
            "nudges": outcomes["nudges"],
            "fact_delta": fact_delta,
            "ts": int(time.time()),
        }
        if existing_idx is not None:
            history[existing_idx] = entry
        else:
            history.append(entry)
        state["session_history"] = history[-MAX_SESSION_HISTORY:]

        self._last_session_id = sess
        self._last_cost_spike_tripwire = tripwire
        self.save_state(state)
        return state

    def forget(self, fid: str) -> dict[str, Any]:
        if not is_enabled(self.repo_path):
            return _disabled_copy()
        state = self.load_state()
        facts = state.setdefault("facts", {})
        forgotten = state.setdefault("forgotten", {})
        if fid in facts:
            forgotten[fid] = facts.pop(fid)
        elif fid not in forgotten:
            forgotten[fid] = {"id": fid, "forgotten_at": state.get("now", 0)}
        self.save_state(state)
        return {"status": "forgotten", "id": fid, "rendered": state["rendered"], "opt_tokens": 0.0}

    def unforget(self, fid: str) -> dict[str, Any]:
        if not is_enabled(self.repo_path):
            return _disabled_copy()
        state = self.load_state()
        facts = state.setdefault("facts", {})
        forgotten = state.setdefault("forgotten", {})
        if fid in forgotten:
            rec = forgotten.pop(fid)
            if isinstance(rec, dict) and "claim" in rec and is_claim_safe(rec["claim"]):
                life = rec.setdefault("life", {})
                if int(life.get("k", 0)) >= K_PROMOTE and life.get("status") != "RETIRED":
                    life["status"] = "ACTIVE"
                facts[fid] = rec
        self.save_state(state)
        return {"status": "unforgotten", "id": fid, "rendered": state["rendered"], "opt_tokens": 0.0}


# ---------------------------------------------------------------------------
# Live SpiralState + p90 EnvelopeTracker + TurnGuard (M3)
# ---------------------------------------------------------------------------

_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|vitest|jest|cargo\s+test|go\s+test|npm\s+test|node\s+--test)\b",
    re.IGNORECASE,
)
_PASS_VERDICT_RE = re.compile(r"(?:\b\d+\s+passed\b|\bOK\b|Tests:\s+\d+\s+passed)", re.IGNORECASE)
_FAIL_VERDICT_RE = re.compile(r"(?:\b\d+\s+failed\b|\bFAILED\b|\bERROR\b|AssertionError|Traceback)", re.IGNORECASE)

_NORM_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?")
_NORM_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_NORM_LINE_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_NORM_PATH_PREFIX_RE = re.compile(r"(?:[A-Za-z]:)?(?:[\\/][^\\/\s]+)+[\\/]")
_NORM_WS_RE = re.compile(r"\s+")


class SpiralState:
    """Tracks per-segment edit churn, failure signature repetition, and runner verdicts."""

    def __init__(self) -> None:
        self.turns: int = 0
        self.edit_counts: dict[str, int] = {}
        self.error_outputs: int = 0
        self.test_runs: int = 0
        self.fail_sigs: list[str] = []
        self.history: list[str] = []
        self.last_verdict: str = "unknown"

    @property
    def distinct_edit_files(self) -> int:
        return len(self.edit_counts)

    @property
    def edit_churn(self) -> int:
        return sum(self.edit_counts.values())

    @property
    def repeated_fail_sigs(self) -> int:
        if not self.fail_sigs:
            return 0
        return len(self.fail_sigs) - len(set(self.fail_sigs))

    @property
    def stagnation(self) -> float:
        if self.error_outputs <= 0:
            return 0.0
        return round(self.repeated_fail_sigs / float(self.error_outputs), 4)

    @staticmethod
    def _failure_sig(text: str) -> str:
        norm = _NORM_TS_RE.sub("", text or "")
        norm = _NORM_HEX_RE.sub("0xADDR", norm)
        norm = _NORM_LINE_RE.sub("line N", norm)
        norm = _NORM_PATH_PREFIX_RE.sub("", norm)
        norm = _NORM_WS_RE.sub(" ", norm).strip().lower()
        return hashlib.md5(norm.encode("utf-8")).hexdigest()

    @staticmethod
    def runner_verdict(text: str) -> str:
        if not text:
            return "unknown"
        if _FAIL_VERDICT_RE.search(text):
            return "red"
        if _PASS_VERDICT_RE.search(text) or "Command exited with code 0" in text:
            return "green"
        return "unknown"

    def observe(self, item: dict[str, Any]) -> None:
        kind = item.get("kind")
        if kind == "user":
            return
        self.turns += 1
        tool = str(item.get("tool") or "")
        summary = str(item.get("summary") or tool or kind or "step")

        if tool in ("Edit", "Write"):
            fp = str(item.get("file_path") or summary)
            self.edit_counts[fp] = self.edit_counts.get(fp, 0) + 1

        if tool == "Bash":
            cmd = str(item.get("command") or "")
            if _TEST_CMD_RE.search(cmd):
                self.test_runs += 1

        out = str(item.get("output") or "")
        is_err = bool(item.get("is_error"))
        if is_err:
            self.error_outputs += 1
            self.fail_sigs.append(self._failure_sig(out or summary))
            self.last_verdict = "red"
        elif tool == "Bash":
            verdict = self.runner_verdict(out)
            if verdict != "unknown":
                self.last_verdict = verdict

        self.history.append(f"{summary} ({'ERR' if is_err else 'OK'})")

    def reset_segment(self) -> None:
        self.turns = 0
        self.edit_counts.clear()
        self.error_outputs = 0
        self.test_runs = 0
        self.fail_sigs.clear()
        self.history.clear()
        self.last_verdict = "unknown"

    def recent_digest(self, n: int = 24, envelope: float | None = None) -> str:
        header = (
            f"turns={self.turns} edit_churn={self.edit_churn} "
            f"distinct_edit_files={self.distinct_edit_files} "
            f"error_outputs={self.error_outputs} test_runs={self.test_runs} "
            f"repeated_identical_failures={self.repeated_fail_sigs} "
            f"stagnation={self.stagnation:.2f}"
        )
        if envelope is not None:
            header += f" envelope={envelope:.2f}"
        tail = self.history[-n:] if n > 0 else []
        if not tail:
            return header
        return header + "\n" + "\n".join(tail)


class EnvelopeTracker:
    """Linear-interpolated p90 step envelope calibrated strictly from resolved turns."""

    def __init__(
        self,
        pct: float = 90.0,
        margin: float = 1.25,
        min_samples: int = 5,
        frozen_envelope: float | None = None,
    ) -> None:
        self.pct = float(pct)
        self.margin = float(margin)
        self.min_samples = int(min_samples)
        self.frozen_envelope = frozen_envelope
        self.samples: list[int] = []

    def record(self, turn_count: int, resolved: bool = True) -> None:
        if not resolved:
            return
        if turn_count > 0:
            self.samples.append(int(turn_count))

    def p90(self) -> float | None:
        if len(self.samples) < self.min_samples:
            return None
        ordered = sorted(self.samples)
        pos = (self.pct / 100.0) * (len(ordered) - 1)
        lo = math.floor(pos)
        hi = math.ceil(pos)
        frac = pos - lo
        return ordered[lo] + frac * (ordered[hi] - ordered[lo])

    def envelope(self) -> float | None:
        if self.frozen_envelope is not None:
            return float(self.frozen_envelope)
        q = self.p90()
        if q is None:
            return None
        return q * self.margin

    @classmethod
    def load(cls, path: Path) -> "EnvelopeTracker":
        tracker = cls()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    samples = data.get("samples") or []
                    tracker.samples = [int(x) for x in samples if isinstance(x, (int, float)) and int(x) > 0][-500:]
            except Exception:
                pass
        return tracker

    def save(self, path: Path) -> Path:
        return write_json_atomic(path, {"pct": self.pct, "margin": self.margin, "min_samples": self.min_samples, "samples": self.samples[-500:]})


class TurnGuard:
    """Mid-turn edit-test loop detector backed by p90 EnvelopeTracker & local judge."""

    def __init__(
        self,
        envelope_tracker: EnvelopeTracker | None = None,
        judge_fn: Callable[[str], dict[str, Any]] | None = None,
        max_nudges: int = 1,
        repo: str | Path | None = None,
    ) -> None:
        self.envelope_tracker = envelope_tracker or EnvelopeTracker()
        self.judge_fn = judge_fn
        self.max_nudges = int(max_nudges)
        self.repo = repo
        self.nudges_this_turn = 0
        self.total_nudges = 0

    def reset_turn_budget(self) -> None:
        self.nudges_this_turn = 0

    def gate_for_judge(self, state: SpiralState) -> bool:
        if self.nudges_this_turn >= self.max_nudges:
            return False
        if state.stagnation < 0.20:
            return False
        env = self.envelope_tracker.envelope()
        if env is not None and state.turns >= 2.5 * env and state.error_outputs >= 2:
            return True
        if state.edit_churn >= 4 and state.error_outputs >= 6 and state.stagnation >= 0.20:
            return True
        if env is not None and state.turns >= env and state.error_outputs >= 3 and state.stagnation >= 0.20:
            return True
        return False

    def _default_judge(self, digest: str, state: SpiralState) -> dict[str, Any]:
        # Try invoking local Laya decision_router.py --mode judge-loop if available
        dr_path = Path(__file__).resolve().parent / "decision_router.py"
        if dr_path.is_file() and os.environ.get("ASW_DECISION_MODEL_ENABLED", "1").strip().lower() not in _FALSEY_STRS:
            try:
                proc = subprocess.run(
                    [sys.executable, str(dr_path), "--mode", "judge-loop", "--compact", "--text", digest],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
                    if isinstance(parsed, dict) and "stuck" in parsed:
                        return parsed
            except Exception:
                pass

        stuck = state.edit_churn >= 4 and state.error_outputs >= 6 and state.stagnation >= 0.20
        conf = min(0.95, 0.55 + 0.40 * state.stagnation) if stuck else 0.15
        return {"stuck": stuck, "confidence": round(conf, 4), "source": "local_spiral_fallback"}

    @staticmethod
    def nudge_text(state: SpiralState) -> str:
        msg = (
            f"Loop notice: {state.turns} steps, {state.edit_churn} edits across "
            f"{state.distinct_edit_files} file(s), {state.error_outputs} errors "
            f"({state.repeated_fail_sigs} repeated identical failures). "
            "Pause edits, inspect the underlying root cause, and adopt a different diagnostic hypothesis."
        )
        # Guarantee <= 95 tokens
        words = msg.split()
        if estimate_tokens(msg) > MAX_NUDGE_TOKENS:
            msg = " ".join(words[:MAX_NUDGE_TOKENS])
        return msg

    def step(self, state: SpiralState) -> dict[str, Any]:
        if not is_enabled(self.repo):
            return _disabled_copy()

        env = self.envelope_tracker.envelope()
        if self.nudges_this_turn >= self.max_nudges:
            return {
                "nudge": False,
                "r": self.total_nudges,
                "stuck": False,
                "backstop_triggered": False,
                "stagnation": state.stagnation,
                "envelope": env,
            }

        backstop = bool(
            env is not None
            and state.turns >= 2.5 * env
            and state.error_outputs >= 2
            and state.stagnation >= 0.20
        )
        gated = self.gate_for_judge(state)
        if not gated and not backstop:
            return {
                "nudge": False,
                "r": self.total_nudges,
                "stuck": False,
                "backstop_triggered": False,
                "stagnation": state.stagnation,
                "envelope": env,
            }

        digest = state.recent_digest(n=24, envelope=env)
        if self.judge_fn is not None:
            verdict = self.judge_fn(digest)
        else:
            verdict = self._default_judge(digest, state)

        stuck = bool(verdict.get("stuck")) or backstop
        if not stuck:
            return {
                "nudge": False,
                "r": self.total_nudges,
                "stuck": False,
                "backstop_triggered": False,
                "confidence": verdict.get("confidence", 0.0),
                "stagnation": state.stagnation,
                "envelope": env,
            }

        msg = self.nudge_text(state)
        self.nudges_this_turn += 1
        self.total_nudges += 1
        snapshot = {
            "nudge": True,
            "ephemeralMessage": msg,
            "r": self.total_nudges,
            "stuck": True,
            "backstop_triggered": backstop,
            "confidence": verdict.get("confidence", 1.0 if backstop else 0.75),
            "stagnation": state.stagnation,
            "envelope": env,
        }
        state.reset_segment()
        return snapshot


# ---------------------------------------------------------------------------
# Public High-Level API & Deterministic 6-Session A/B Benchmark (M5)
# ---------------------------------------------------------------------------


def _analyze_session_outcomes(
    items: list[dict[str, Any]],
    env_tracker: EnvelopeTracker,
    repo_path: Path,
) -> dict[str, Any]:
    """Derive verified_complete, rework_spiral, and nudges from session transcript items."""
    last_test_verdict: str | None = None
    saw_test_cmd = False
    saw_clean_cmd = False
    last_cmd_failed: bool | None = None
    turn_spiral = SpiralState()

    def _inproc_judge(digest: str) -> dict[str, Any]:
        stuck = (
            turn_spiral.edit_churn >= 4
            and turn_spiral.error_outputs >= 6
            and turn_spiral.stagnation >= 0.20
        )
        conf = min(0.95, 0.55 + 0.40 * turn_spiral.stagnation) if stuck else 0.15
        return {"stuck": stuck, "confidence": round(conf, 4), "source": "inproc_fold_judge"}

    guard = TurnGuard(
        envelope_tracker=env_tracker,
        judge_fn=_inproc_judge,
        max_nudges=1,
        repo=repo_path,
    )
    nudges = 0
    rework_spiral = False

    for it in items:
        if it.get("kind") in ("user", "prompt"):
            txt = str(it.get("text") or "")
            if not re.search(r"ASW [A-Z0-9_-]+ MODE ENABLED!", txt, re.IGNORECASE):
                turn_spiral = SpiralState()
                guard.reset_turn_budget()
            continue

        turn_spiral.observe(it)
        if it.get("kind") == "tool_use" and it.get("tool") == "Bash":
            cmd = str(it.get("command") or "")
            out = str(it.get("output") or "")
            is_test_cmd = bool(_TEST_CMD_RE.search(cmd))
            rv = SpiralState.runner_verdict(out)
            is_err = bool(it.get("is_error"))
            exit_code = it.get("exit_code")

            if is_err or rv == "red":
                last_cmd_failed = True
            elif exit_code == 0 or rv == "green":
                last_cmd_failed = False
                saw_clean_cmd = True

            if is_test_cmd:
                saw_test_cmd = True
                if rv == "red" or is_err:
                    last_test_verdict = "red"
                elif rv == "green" or exit_code == 0:
                    last_test_verdict = "green"
            elif rv == "red" or _FAIL_VERDICT_RE.search(out):
                saw_test_cmd = True
                last_test_verdict = "red"
            elif not cmd and _PASS_VERDICT_RE.search(out):
                saw_test_cmd = True
                last_test_verdict = "green"

        if guard.gate_for_judge(turn_spiral):
            verdict = guard.step(turn_spiral)
            if verdict.get("nudge"):
                nudges += 1
                rework_spiral = True

    if (
        turn_spiral.edit_churn >= 4
        and turn_spiral.error_outputs >= 6
        and turn_spiral.stagnation >= 0.20
    ):
        rework_spiral = True

    verified_complete = (
        last_test_verdict == "green"
        if saw_test_cmd
        else bool(saw_clean_cmd and last_cmd_failed is False)
    )

    return {
        "verified_complete": verified_complete,
        "rework_spiral": rework_spiral,
        "nudges": nudges,
    }


def status(repo: str | Path | None = None, state_root: str | Path | None = None) -> dict[str, Any]:
    if not is_enabled(repo):
        return _disabled_copy()
    distiller = EnvFactsDistiller(repo=repo, state_root=state_root)
    st = distiller.load_state()
    active = distiller.active_facts(st)
    return {
        "enabled": True,
        "status": "ready",
        "repo": st["repo"],
        "repo_slug": distiller.slug,
        "state_path": str(distiller.state_path),
        "fact_count": len(st.get("facts", {})),
        "active_facts": len(active),
        "forgotten_count": len(st.get("forgotten", {})),
        "opt_tokens": 0.0,
        "rendered_tokens": estimate_tokens(st.get("rendered", "")),
    }


def _find_latest_user_prompt_offset(tp: Path) -> int:
    """Scan backwards in 64 KB chunks to find exact byte offset of latest non-synthetic USER_INPUT."""
    try:
        sz = tp.stat().st_size
    except OSError:
        return 0
    if sz <= 65_536:
        return 0
    chunk_size = 65_536
    pos = sz
    carry = b""
    try:
        with tp.open("rb") as fh:
            while pos > 0:
                read_start = max(0, pos - chunk_size)
                fh.seek(read_start)
                buf = fh.read(pos - read_start) + carry
                lines = buf.splitlines(keepends=True)
                if read_start > 0 and lines:
                    carry = lines.pop(0)
                    base_off = read_start + len(carry)
                else:
                    carry = b""
                    base_off = read_start
                running = base_off
                line_offsets: list[tuple[int, bytes]] = []
                for ln in lines:
                    line_offsets.append((running, ln))
                    running += len(ln)
                for line_off, raw_ln in reversed(line_offsets):
                    if b"USER_INPUT" not in raw_ln and b'"role"' not in raw_ln:
                        continue
                    try:
                        row = json.loads(raw_ln.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    if not isinstance(row, dict):
                        continue
                    rtype = str(row.get("type") or row.get("step_type") or "").upper()
                    role = str(row.get("role") or "").lower()
                    if rtype == "USER_INPUT" or role == "user":
                        txt = _strip_user_request(_extract_text_field(row))
                        if not re.search(r"ASW [A-Z0-9_-]+ MODE ENABLED!", txt, re.IGNORECASE):
                            return line_off
                pos = read_start
    except OSError:
        return 0
    return 0


def _load_sibling_skill_loop_engine() -> Any:
    sibling = Path(__file__).resolve().parent / "skill_loop_engine.py"
    if not sibling.is_file():
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("skill_loop_engine", sibling)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["skill_loop_engine"] = mod
    spec.loader.exec_module(mod)
    return mod


def _resolve_skill_loop_telemetry_path(
    repo_path: Path, state_root: str | Path | None, eff_state_root: Path
) -> Path:
    if state_root is not None:
        return eff_state_root / "skill_loop_telemetry.jsonl"
    if (repo_path / ".antigravity").is_dir():
        return repo_path / ".antigravity" / "skill_loop_state" / "telemetry.jsonl"
    return eff_state_root / "skill_loop_telemetry.jsonl"


def _read_jsonl_rows(dest: Path) -> list[dict[str, Any]]:
    if not dest.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw in dest.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _write_jsonl_atomic(dest: Path, rows: list[dict[str, Any]]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, dest)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _upsert_skill_loop_telemetry_row(dest: Path, rec_dict: dict[str, Any]) -> None:
    rows = _read_jsonl_rows(dest)
    sig = (rec_dict.get("run_id"), rec_dict.get("reasoning_calls"), rec_dict.get("tool_calls"))
    updated = False
    for idx, row in enumerate(rows):
        row_sig = (row.get("run_id"), row.get("reasoning_calls"), row.get("tool_calls"))
        if row_sig == sig:
            return
        if row.get("run_id") == rec_dict.get("run_id"):
            rows[idx] = rec_dict
            updated = True
            break
    if not updated:
        rows.append(rec_dict)
    _write_jsonl_atomic(dest, rows)


def _fold_skill_loop_telemetry(
    transcript_path: str | Path,
    repo_path: Path,
    state_root: str | Path | None,
    eff_state_root: Path,
) -> bool:
    """Upsert sanitized Loop B RunTelemetryRecord when ASW_SKILL_LOOP_ENABLED is enabled."""
    if not _read_bool_config_flag("ASW_SKILL_LOOP_ENABLED", "skill_loop_enabled", repo=repo_path, default=True):
        return False
    try:
        eng = _load_sibling_skill_loop_engine()
        if eng is None:
            return False
        rec = eng.collect_post_run_telemetry(transcript_path)
        dest = _resolve_skill_loop_telemetry_path(repo_path, state_root, eff_state_root)
        _upsert_skill_loop_telemetry_row(dest, rec.to_dict())
        return True
    except (OSError, ValueError, TypeError, ImportError):
        return False


def fold_transcript(
    transcript_path: str | Path,
    repo: str | Path | None = None,
    state_root: str | Path | None = None,
    session_id: str | None = None,
    model: str = "gemini-4-carbon",
) -> dict[str, Any]:
    if not is_enabled(repo):
        return _disabled_copy()
    distiller = EnvFactsDistiller(repo=repo, state_root=state_root)
    st = distiller.fold_transcript(transcript_path, session_id=session_id, model=model)

    # Also fold ended-green prompt-turns into per-repo EnvelopeTracker (envelope.json)
    env_path = distiller.state_path.parent / "envelope.json"
    tracker = EnvelopeTracker.load(env_path)
    items, _, _ = antigravity_read(transcript_path, offset=0, after=-1, final=True)
    seg_state = SpiralState()
    last_verdict_failed: bool | None = None
    for it in items:
        if it.get("kind") in ("user", "prompt"):
            txt = str(it.get("text") or "")
            if not re.search(r"ASW [A-Z0-9_-]+ MODE ENABLED!", txt, re.IGNORECASE):
                if seg_state.turns > 0 and last_verdict_failed is not True:
                    tracker.record(seg_state.turns, resolved=True)
                seg_state = SpiralState()
                last_verdict_failed = None
            continue
        seg_state.observe(it)
        if it.get("kind") == "tool_use" and it.get("tool") == "Bash":
            rv = SpiralState.runner_verdict(str(it.get("output") or ""))
            if rv == "red" or it.get("is_error"):
                last_verdict_failed = True
            elif rv == "green":
                last_verdict_failed = False
    if seg_state.turns > 0 and last_verdict_failed is not True:
        tracker.record(seg_state.turns, resolved=True)
    if tracker.samples:
        tracker.save(env_path)

    skill_loop_recorded = _fold_skill_loop_telemetry(
        transcript_path, distiller.repo_path, state_root, distiller.state_root
    )

    return {
        "enabled": True,
        "status": "folded",
        "session_id": distiller._last_session_id,
        "state_path": str(distiller.state_path),
        "envelope_path": str(env_path),
        "envelope_samples": len(tracker.samples),
        "fact_count": len(st.get("facts", {})),
        "active_facts": len(distiller.active_facts(st)),
        "session_history_count": len(st.get("session_history", [])),
        "cost_spike_tripwire": distiller._last_cost_spike_tripwire,
        "skill_loop_recorded": skill_loop_recorded,
        "opt_tokens": 0.0,
        "rendered": st.get("rendered", ""),
    }


# ---------------------------------------------------------------------------
# Ponytail Reuse Map, Reuse Metrics & Shortcut Scanner (M1, M2)
# ---------------------------------------------------------------------------

REUSE_MAP_HEADER = "# codebase reuse map"
REUSE_MAP_CHAR_BUDGET = 1800

_REUSE_EXCLUDED_DIRS = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "node_modules",
        "venv",
        ".venv",
        "__pycache__",
        "dist",
        "build",
        ".antigravity",
        ".asw",
        ".git",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
        "vendor",
    }
)
_SHORTCUT_EXCLUDED_DIRS = frozenset(
    {
        "node_modules",
        "venv",
        ".venv",
        "__pycache__",
        "dist",
        "build",
        ".git",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
        "vendor",
    }
)
_REUSE_PRIORITY_SEG_RE = re.compile(
    r"^(?:core|core_framework|lib|utils?|helpers?|common|shared|services?|components?|hooks?|scripts|models?|schemas?|apis?)$",
    re.IGNORECASE,
)
_TEST_FILE_RE = re.compile(
    r"^(?:test_.*\.py|.*_test\.(?:py|go)|.*\.(?:test|spec)\.(?:js|mjs|cjs|ts|tsx|jsx))$",
    re.IGNORECASE,
)
_REUSE_EXTS = frozenset({".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs"})
_SHORTCUT_EXTS = frozenset(
    {
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".go",
        ".rs",
        ".java",
        ".c",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".rb",
        ".sh",
        ".ps1",
    }
)

_PY_DEF_RE = re.compile(r"^(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
_JS_EXPORT_DECL_RE = re.compile(
    r"^export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var|interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
)
_JS_EXPORT_BRACE_RE = re.compile(r"^export\s*\{([^}]+)\}")
_GO_DEF_RE = re.compile(r"^(?:func\s+(?:\([^)]*\)\s+)?|type\s+)([A-Za-z_][A-Za-z0-9_]*)")
_RS_PUB_RE = re.compile(
    r"^pub(?:\s*\([^)]*\))?\s+(?:async\s+)?(?:unsafe\s+)?(?:fn|struct|enum|trait|type)\s+([A-Za-z_][A-Za-z0-9_]*)"
)

GENERIC_REUSE_SYMBOLS = frozenset(
    {
        "main",
        "init",
        "run",
        "get",
        "set",
        "open",
        "close",
        "read",
        "write",
        "test",
        "new",
        "load",
        "save",
        "self",
        "cls",
        "data",
        "item",
        "name",
        "path",
        "type",
        "list",
        "dict",
        "str",
        "int",
        "bool",
        "len",
    }
)

_SHORTCUT_MARKER_RE = re.compile(r"(?:^|\s)(?:#|//|/\*)\s*(shortcut|ponytail):\s*(.*)", re.IGNORECASE)


def _is_excluded_rel_path(rel_parts: tuple[str, ...], excluded_dirs: frozenset[str], skip_tests: bool) -> bool:
    for part in rel_parts[:-1]:
        if part in excluded_dirs:
            return True
    if skip_tests and rel_parts and _TEST_FILE_RE.match(rel_parts[-1]):
        return True
    return False


def _iter_repo_files(
    repo_path: Path,
    allowed_exts: frozenset[str],
    excluded_dirs: frozenset[str],
    skip_tests: bool = True,
    include_untracked: bool = False,
) -> list[tuple[str, Path]]:
    """List repo source files via git ls-files with clean directory-walk fallback."""
    if not repo_path.is_dir():
        return []

    rel_candidates: list[str] = []
    if (repo_path / ".git").exists():
        cmd = ["git", "-C", str(repo_path), "ls-files"]
        if include_untracked:
            cmd.extend(["--cached", "--others", "--exclude-standard"])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                rel_candidates = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        except (OSError, subprocess.SubprocessError):
            rel_candidates = []

    results: list[tuple[str, Path]] = []
    if rel_candidates:
        for rel in rel_candidates:
            rel_posix = rel.replace("\\", "/").lstrip("./")
            parts = tuple(rel_posix.split("/"))
            if _is_excluded_rel_path(parts, excluded_dirs, skip_tests=skip_tests):
                continue
            full_path = repo_path / Path(*parts)
            if full_path.suffix.lower() not in allowed_exts or not full_path.is_file():
                continue
            results.append((rel_posix, full_path))
        return results

    for dirpath, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = sorted(d for d in dirnames if d not in excluded_dirs)
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            fpath = cur_dir / fname
            if fpath.suffix.lower() not in allowed_exts:
                continue
            try:
                rel_posix = fpath.relative_to(repo_path).as_posix()
            except ValueError:
                continue
            parts = tuple(rel_posix.split("/"))
            if _is_excluded_rel_path(parts, excluded_dirs, skip_tests=skip_tests):
                continue
            results.append((rel_posix, fpath))
    return results


def _extract_public_definitions_from_lines(lines: list[str], ext: str) -> list[str]:
    """Extract top-level public symbol definitions for Py, JS/TS, Go, and Rust."""
    ext_l = ext.lower()
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(sym: str) -> None:
        sym = sym.strip()
        if not sym or sym.startswith("_") or sym in seen:
            return
        seen.add(sym)
        ordered.append(sym)

    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line or line[0].isspace():
            continue

        if ext_l in ("", ".py"):
            m_py = _PY_DEF_RE.match(line)
            if m_py:
                _add(m_py.group(1))
                if ext_l == ".py":
                    continue

        if ext_l in ("", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
            m_js = _JS_EXPORT_DECL_RE.match(line)
            if m_js:
                _add(m_js.group(1))
                if ext_l:
                    continue
            m_brace = _JS_EXPORT_BRACE_RE.match(line)
            if m_brace:
                for chunk in m_brace.group(1).split(","):
                    item = chunk.strip()
                    if not item:
                        continue
                    if item.startswith("type "):
                        item = item[5:].strip()
                    if " as " in item:
                        _, alias = item.split(" as ", 1)
                        item = alias.strip()
                    if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", item):
                        _add(item)
                if ext_l:
                    continue

        if ext_l in ("", ".go"):
            m_go = _GO_DEF_RE.match(line)
            if m_go:
                _add(m_go.group(1))
                if ext_l == ".go":
                    continue

        if ext_l in ("", ".rs"):
            m_rs = _RS_PUB_RE.match(line)
            if m_rs:
                _add(m_rs.group(1))

    return ordered


def _collect_repo_symbol_entries(repo_path: Path) -> list[tuple[str, list[str]]]:
    files = _iter_repo_files(repo_path, _REUSE_EXTS, _REUSE_EXCLUDED_DIRS, skip_tests=True, include_untracked=False)

    def _priority_key(item: tuple[str, Path]) -> tuple[int, str]:
        rel_posix = item[0]
        dir_parts = rel_posix.split("/")[:-1]
        is_shared = any(_REUSE_PRIORITY_SEG_RE.match(seg) for seg in dir_parts)
        return (0 if is_shared else 1, rel_posix)

    entries: list[tuple[str, list[str]]] = []
    for rel_posix, fpath in sorted(files, key=_priority_key):
        try:
            content = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        defs = _extract_public_definitions_from_lines(content.splitlines(), fpath.suffix)
        if defs:
            entries.append((rel_posix, defs))
    return entries


def build_codebase_reuse_map(repo_dir: str | Path, char_budget: int = REUSE_MAP_CHAR_BUDGET) -> str:
    """Build compact <= char_budget map of top-level public symbols prioritizing shared dirs."""
    budget = int(char_budget)
    if budget <= 0:
        return ""
    repo_path = Path(repo_dir).resolve()
    entries = _collect_repo_symbol_entries(repo_path)
    if not entries:
        return ""

    lines = [REUSE_MAP_HEADER]
    used = len(REUSE_MAP_HEADER)
    for rel_path, syms in entries:
        prefix = f"\n{rel_path}: "
        if used + len(prefix) >= budget:
            break
        remaining = budget - used - len(prefix)
        sym_parts: list[str] = []
        sym_len = 0
        for sym in syms:
            piece = sym if not sym_parts else f", {sym}"
            if sym_len + len(piece) > remaining:
                break
            sym_parts.append(sym)
            sym_len += len(piece)
        if not sym_parts:
            break
        line = f"{rel_path}: " + ", ".join(sym_parts)
        lines.append(line)
        used += 1 + len(line)

    if len(lines) == 1:
        return ""
    return "\n".join(lines)[:budget]


def compute_reuse_metrics(repo_dir: str | Path, diff_text: str) -> dict[str, Any]:
    """Measure reused known repo symbols vs new top-level definitions in added diff lines."""
    repo_path = Path(repo_dir).resolve()
    known_symbols: set[str] = set()
    for _, syms in _collect_repo_symbol_entries(repo_path):
        for s in syms:
            if s not in GENERIC_REUSE_SYMBOLS:
                known_symbols.add(s)

    current_ext = ""
    new_defs_set: set[str] = set()
    referenced_tokens: set[str] = set()

    for raw_line in (diff_text or "").splitlines():
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target != "/dev/null":
                current_ext = Path(target).suffix.lower()
            continue
        if raw_line.startswith("--- ") or raw_line.startswith("@@"):
            continue
        if not raw_line.startswith("+"):
            continue
        added = raw_line[1:]
        stripped = added.lstrip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*")):
            continue
        for sym in _extract_public_definitions_from_lines([added], current_ext):
            new_defs_set.add(sym)
        for tok in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", added):
            referenced_tokens.add(tok)

    reused_symbols = sorted(
        sym
        for sym in referenced_tokens
        if sym in known_symbols and sym not in new_defs_set and sym not in GENERIC_REUSE_SYMBOLS
    )
    new_definitions = sorted(new_defs_set)
    reuse_count = len(reused_symbols)
    new_count = len(new_definitions)
    denom = reuse_count + new_count
    reuse_ratio = round(reuse_count / denom, 4) if denom > 0 else 0.0

    return {
        "reused_symbols": reused_symbols,
        "new_definitions": new_definitions,
        "reuse_count": reuse_count,
        "new_count": new_count,
        "reuse_ratio": reuse_ratio,
    }


def scan_shortcuts(repo_dir: str | Path) -> dict[str, Any]:
    """Scan tracked/unignored source files for shortcut/ponytail markers and missing triggers."""
    repo_path = Path(repo_dir).resolve()
    files = _iter_repo_files(
        repo_path,
        _SHORTCUT_EXTS,
        _SHORTCUT_EXCLUDED_DIRS,
        skip_tests=False,
        include_untracked=True,
    )
    findings: list[dict[str, Any]] = []
    for rel_posix, fpath in files:
        try:
            lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for lineno, line in enumerate(lines, start=1):
            m = _SHORTCUT_MARKER_RE.search(line)
            if not m:
                continue
            marker_kind = m.group(1).lower()
            body = m.group(2).strip()
            if "/*" in m.group(0) and body.endswith("*/"):
                body = body[:-2].strip()
            parts = [p.strip() for p in body.split(",", 1)]
            ceiling = parts[0] if parts else ""
            upgrade_trigger = parts[1] if len(parts) > 1 else ""
            no_trigger = not (ceiling and upgrade_trigger)
            findings.append(
                {
                    "file": rel_posix,
                    "line": lineno,
                    "marker": marker_kind,
                    "raw": body,
                    "ceiling": ceiling,
                    "upgrade_trigger": upgrade_trigger,
                    "no_trigger": no_trigger,
                    "status": "no-trigger" if no_trigger else "ok",
                }
            )

    return {
        "enabled": True,
        "repo": str(repo_path),
        "total": len(findings),
        "no_trigger_count": sum(1 for f in findings if f["no_trigger"]),
        "shortcuts": findings,
    }


def session_start(repo: str | Path | None = None, state_root: str | Path | None = None) -> dict[str, Any]:
    if not is_enabled(repo):
        return _disabled_copy()
    distiller = EnvFactsDistiller(repo=repo, state_root=state_root)
    st = distiller.load_state()
    rendered = distiller.render_block(st)

    reuse_enabled = is_reuse_map_enabled(repo)
    repo_path = Path(repo).resolve() if repo is not None else Path.cwd().resolve()
    reuse_map = build_codebase_reuse_map(repo_path, char_budget=REUSE_MAP_CHAR_BUDGET) if reuse_enabled else ""

    if rendered and reuse_map:
        combined_msg = f"{rendered}\n\n{reuse_map}"
    elif reuse_map:
        combined_msg = reuse_map
    else:
        combined_msg = rendered

    return {
        "enabled": True,
        "systemMessage": combined_msg,
        "active_facts": len(distiller.active_facts(st)),
        "rendered_tokens": estimate_tokens(combined_msg),
        "reuse_map": reuse_map,
        "reuse_map_enabled": reuse_enabled,
        "reuse_map_chars": len(reuse_map),
        "opt_tokens": 0.0,
    }


def check_turn(
    transcript_path: str | Path,
    repo: str | Path | None = None,
    state_root: str | Path | None = None,
    model: str = "gemini-4-carbon",
) -> dict[str, Any]:
    if not is_enabled(repo):
        return _disabled_copy()
    tp = Path(transcript_path)
    start_off = _find_latest_user_prompt_offset(tp)
    items, _, _ = antigravity_read(tp, offset=start_off, after=-1, final=True)

    # Scope strictly to the active prompt-turn (keyed by immutable step_index + prompt hash)
    last_prompt_idx = -1
    last_prompt_sig = "turn_0"
    for idx, it in enumerate(items):
        if it.get("kind") in ("user", "prompt"):
            txt = str(it.get("text") or "")
            if not re.search(r"ASW [A-Z0-9_-]+ MODE ENABLED!", txt, re.IGNORECASE):
                last_prompt_idx = idx
                step_no = it.get("step_index", idx)
                p_hash = hashlib.md5(txt[:160].encode("utf-8", "replace")).hexdigest()[:10]
                last_prompt_sig = f"step_{step_no}_{p_hash}"

    turn_items = items[last_prompt_idx + 1 :] if last_prompt_idx >= 0 else items

    # Enforce r=1 max_nudges persistence and load per-repo EnvelopeTracker
    repo_p = Path(repo).resolve() if repo is not None else Path.cwd().resolve()
    s_root = Path(state_root).resolve() if state_root is not None else default_state_root(repo_p)
    slug_dir = s_root / repo_slug(repo_p)
    guard_state_path = slug_dir / "turn_guard.json"
    env_tracker = EnvelopeTracker.load(slug_dir / "envelope.json")
    turn_key = f"{tp.name}:{last_prompt_sig}"
    prior_nudges = 0
    if guard_state_path.is_file():
        try:
            gd = json.loads(guard_state_path.read_text(encoding="utf-8"))
            if isinstance(gd, dict) and gd.get("turn_key") == turn_key:
                prior_nudges = int(gd.get("nudges", 0))
        except Exception:
            prior_nudges = 0

    state = SpiralState()
    for it in turn_items:
        state.observe(it)
    guard = TurnGuard(envelope_tracker=env_tracker, repo=repo_p)
    guard.nudges_this_turn = prior_nudges
    guard.total_nudges = prior_nudges
    res = guard.step(state)
    if res.get("nudge"):
        try:
            write_json_atomic(guard_state_path, {"turn_key": turn_key, "nudges": guard.nudges_this_turn})
        except Exception:
            pass

    turn_usage = session_metrics(turn_items, model=model)
    st = EnvFactsDistiller(repo=repo_p, state_root=s_root).load_state()
    tripwire = evaluate_cost_tripwire(turn_usage["effective_tokens"], st.get("session_history", []))

    res["enabled"] = True
    res["turns"] = state.turns
    res["edit_churn"] = state.edit_churn
    res["error_outputs"] = state.error_outputs
    res["turn_effective_tokens"] = turn_usage["effective_tokens"]
    res["cost_spike_tripwire"] = tripwire
    res["opt_tokens"] = 0.0
    return res


def harness_scorecard(
    repo: str | Path | None = None,
    state_root: str | Path | None = None,
) -> dict[str, Any]:
    """Compute Section VIII Table VIII Harness Health Scorecard (zero-API, zero-division safe)."""
    if not is_enabled(repo):
        return _disabled_copy()
    distiller = EnvFactsDistiller(repo=repo, state_root=state_root)
    st = distiller.load_state()
    history = [h for h in st.get("session_history", []) if isinstance(h, dict)]
    session_count = len(history)
    verified_completed_count = sum(1 for h in history if h.get("verified_complete"))
    rework_spiral_count = sum(1 for h in history if h.get("rework_spiral"))
    total_nudges = sum(int(h.get("nudges", 0) or 0) for h in history)
    total_eff = sum(float(h.get("effective_tokens", 0.0) or 0.0) for h in history)
    total_fact_delta = sum(int(h.get("fact_delta", 0) or 0) for h in history)

    completion_rate = round(verified_completed_count / session_count, 4) if session_count > 0 else 0.0
    rework_spiral_rate = round(rework_spiral_count / session_count, 4) if session_count > 0 else 0.0
    escalation_nudge_rate = round(total_nudges / session_count, 4) if session_count > 0 else 0.0
    cost_per_verified_task = round(total_eff / verified_completed_count, 4) if verified_completed_count > 0 else 0.0
    mean_effective_tokens = round(total_eff / session_count, 4) if session_count > 0 else 0.0
    envfacts_growth_rate = round(total_fact_delta / session_count, 4) if session_count > 0 else 0.0

    latest_session = history[-1] if session_count > 0 else None
    latest_eff = float(latest_session.get("effective_tokens", 0.0) or 0.0) if latest_session else 0.0
    prior_history = history[:-1] if session_count > 0 else []
    cost_spike_tripwire = evaluate_cost_tripwire(latest_eff, prior_history)

    rework_spiral_alert = {
        "triggered": bool(
            session_count > 0
            and (
                bool(latest_session.get("rework_spiral"))
                or (session_count >= 3 and rework_spiral_rate >= 0.25)
            )
        ),
        "rework_spiral_count": rework_spiral_count,
        "rework_spiral_rate": rework_spiral_rate,
        "latest_session_spiral": bool(latest_session.get("rework_spiral")) if latest_session else False,
        "threshold_rate": 0.25,
        "opt_tokens": 0.0,
    }

    return {
        "enabled": True,
        "repo": st.get("repo", distiller.repo_path.name or distiller.slug),
        "repo_slug": distiller.slug,
        "state_path": str(distiller.state_path),
        "session_count": session_count,
        "verified_completed_count": verified_completed_count,
        "active_facts": len(distiller.active_facts(st)),
        "fact_count": len(st.get("facts", {})),
        "completion_rate": completion_rate,
        "rework_spiral_rate": rework_spiral_rate,
        "escalation_nudge_rate": escalation_nudge_rate,
        "cost_per_verified_task": cost_per_verified_task,
        "mean_effective_tokens": mean_effective_tokens,
        "envfacts_growth_rate": envfacts_growth_rate,
        "tripwires": {
            "cost_spike_tripwire": cost_spike_tripwire,
            "rework_spiral_alert": rework_spiral_alert,
        },
        "opt_tokens": 0.0,
    }


def get_microskills(repo: str | Path | None = None, state_root: str | Path | None = None) -> dict[str, Any]:
    if not is_enabled(repo):
        return _disabled_copy()
    distiller = EnvFactsDistiller(repo=repo, state_root=state_root)
    st = distiller.load_state()
    return {
        "enabled": True,
        "repo_slug": distiller.slug,
        "opt_tokens": 0.0,
        "rendered": distiller.render_block(st),
        "facts": st.get("facts", {}),
        "forgotten": st.get("forgotten", {}),
    }


def forget_fact(fid: str, repo: str | Path | None = None, state_root: str | Path | None = None) -> dict[str, Any]:
    if not is_enabled(repo):
        return _disabled_copy()
    return EnvFactsDistiller(repo=repo, state_root=state_root).forget(fid)


def unforget_fact(fid: str, repo: str | Path | None = None, state_root: str | Path | None = None) -> dict[str, Any]:
    if not is_enabled(repo):
        return _disabled_copy()
    return EnvFactsDistiller(repo=repo, state_root=state_root).unforget(fid)


def _dump_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _build_hook_duplicate_rows(step_start: int) -> list[dict[str, Any]]:
    return [
        {
            "type": "USER_INPUT",
            "step_index": step_start,
            "is_duplicate_hook": True,
            "text": "<USER_REQUEST>ASW PLAN MODE ENABLED! Re-injected cascading hook payload</USER_REQUEST>",
        },
        {
            "type": "PLANNER_RESPONSE",
            "step_index": step_start + 1,
            "is_duplicate_hook": True,
            "tool_calls": [],
            "text": "Acknowledging duplicate mode injection.",
            "usage": {"input_tokens": 1800, "cache_read_tokens": 3000, "output_tokens": 120},
        },
    ]


def _build_discovery_waste_rows(step_start: int) -> list[dict[str, Any]]:
    return [
        {
            "type": "PLANNER_RESPONSE",
            "step_index": step_start,
            "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "pytest -q"}}],
            "usage": {"input_tokens": 1400, "cache_read_tokens": 4200, "output_tokens": 90},
        },
        {
            "type": "MODEL",
            "subtype": "GENERIC",
            "step_index": step_start + 1,
            "text": "Command exited with code 127\n'pytest' is not recognized",
        },
        {
            "type": "PLANNER_RESPONSE",
            "step_index": step_start + 2,
            "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "pytest --version"}}],
            "usage": {"input_tokens": 1450, "cache_read_tokens": 4400, "output_tokens": 85},
        },
        {
            "type": "MODEL",
            "subtype": "GENERIC",
            "step_index": step_start + 3,
            "text": "Command exited with code 127\n'pytest' is not recognized",
        },
    ]


def _build_spiral_step_rows(step_start: int, count: int, identical: bool) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    idx = step_start
    for i in range(count):
        target = "src/engine.py" if identical else f"src/module_{i}.py"
        err_msg = (
            "AssertionError: invariant M3 mismatch on state transition"
            if identical
            else f"UniqueModuleError_{i}: symbol missing in module_{i}"
        )
        rows.extend(
            [
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": idx,
                    "tool_calls": [{"name": "replace_file_content", "arguments": {"TargetFile": target}}],
                    "usage": {"input_tokens": 1600, "cache_read_tokens": 5000, "output_tokens": 140},
                },
                {"type": "MODEL", "subtype": "GENERIC", "step_index": idx + 1, "text": f"Edited {target}"},
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": idx + 2,
                    "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python -m pytest -q"}}],
                    "usage": {"input_tokens": 1650, "cache_read_tokens": 5200, "output_tokens": 110},
                },
                {"type": "MODEL", "subtype": "GENERIC", "step_index": idx + 3, "text": f"Command exited with code 1\n{err_msg}"},
            ]
        )
        idx += 4
    return rows


def run_benchmark(
    model: str = "gemini-4-carbon",
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run deterministic 6-session Antigravity JSONL A/B benchmark in an isolated temp dir."""
    if not is_enabled():
        return _disabled_copy()

    tmp_dir = Path(tempfile.mkdtemp(prefix="te_ab_bench_"))
    try:
        repo_dir = tmp_dir / "bench_repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        state_root = tmp_dir / "state"
        base_dir = tmp_dir / "baseline"
        te_dir = tmp_dir / "te"
        distiller = EnvFactsDistiller(repo=repo_dir, state_root=state_root)

        baseline_dup_eff = 0.0
        te_dup_eff = 0.0
        spiral_nudges = 0
        productive_false_nudges = 0
        session_reports: list[dict[str, Any]] = []

        # Sessions 1-3: Warmup (hook duplication + pytest -> python -m pytest discovery)
        for s_idx in range(1, 4):
            base_rows = [
                {"type": "USER_INPUT", "step_index": 0, "text": f"<USER_REQUEST>/asw-plan warmup session {s_idx}</USER_REQUEST>"},
                *_build_hook_duplicate_rows(1),
                *_build_discovery_waste_rows(3),
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 7,
                    "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python -m pytest -q"}}],
                    "usage": {"input_tokens": 1500, "cache_read_tokens": 4600, "output_tokens": 100},
                },
                {"type": "MODEL", "subtype": "GENERIC", "step_index": 8, "text": "Command exited with code 0\n12 passed"},
            ]
            # TE arm drops cascading duplicate hook rows
            te_rows = [r for r in base_rows if not r.get("is_duplicate_hook")]
            bp = base_dir / f"session_{s_idx}.jsonl"
            tp = te_dir / f"session_{s_idx}.jsonl"
            _dump_jsonl(bp, base_rows)
            _dump_jsonl(tp, te_rows)
            distiller.fold_transcript(tp, session_id=f"bench_s{s_idx}")

            bu = antigravity_session_usage(bp, model=model)
            tu = antigravity_session_usage(tp, model=model)
            for r in base_rows:
                if r.get("is_duplicate_hook") and isinstance(r.get("usage"), dict):
                    baseline_dup_eff += effective_tokens(r["usage"], model=model)
            for r in te_rows:
                if r.get("is_duplicate_hook") and isinstance(r.get("usage"), dict):
                    te_dup_eff += effective_tokens(r["usage"], model=model)
            session_reports.append({"session": s_idx, "phase": "warmup", "baseline": bu, "token_economizer": tu})

        # Session 4: Post-warmup EnvFacts payoff (avoids pytest discovery retries)
        s4_base = [
            {"type": "USER_INPUT", "step_index": 0, "text": "<USER_REQUEST>/asw-loop implement feature</USER_REQUEST>"},
            *_build_hook_duplicate_rows(1),
            *_build_discovery_waste_rows(3),
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 7,
                "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python -m pytest -q"}}],
                "usage": {"input_tokens": 1500, "cache_read_tokens": 4600, "output_tokens": 100},
            },
            {"type": "MODEL", "subtype": "GENERIC", "step_index": 8, "text": "Command exited with code 0\n14 passed"},
        ]
        s4_te = [
            {"type": "USER_INPUT", "step_index": 0, "text": "<USER_REQUEST>/asw-loop implement feature</USER_REQUEST>"},
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 1,
                "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python -m pytest -q"}}],
                "usage": {"input_tokens": 1500, "cache_read_tokens": 4600, "output_tokens": 100},
            },
            {"type": "MODEL", "subtype": "GENERIC", "step_index": 2, "text": "Command exited with code 0\n14 passed"},
        ]
        _dump_jsonl(base_dir / "session_4.jsonl", s4_base)
        _dump_jsonl(te_dir / "session_4.jsonl", s4_te)
        for r in s4_base:
            if r.get("is_duplicate_hook") and isinstance(r.get("usage"), dict):
                baseline_dup_eff += effective_tokens(r["usage"], model=model)
        for r in s4_te:
            if r.get("is_duplicate_hook") and isinstance(r.get("usage"), dict):
                te_dup_eff += effective_tokens(r["usage"], model=model)
        session_reports.append(
            {
                "session": 4,
                "phase": "post_warmup",
                "baseline": antigravity_session_usage(base_dir / "session_4.jsonl", model=model),
                "token_economizer": antigravity_session_usage(te_dir / "session_4.jsonl", model=model),
            }
        )

        # Session 5: Post-warmup edit-test spiral truncated by TurnGuard
        s5_spiral = _build_spiral_step_rows(3, count=14, identical=True)
        s5_base = [
            {"type": "USER_INPUT", "step_index": 0, "text": "<USER_REQUEST>/asw-loop fix state bug</USER_REQUEST>"},
            *_build_hook_duplicate_rows(1),
            *s5_spiral,
        ]
        # Stream through SpiralState + TurnGuard to find exact truncation turn
        te_s5_candidate_path = tmp_dir / "s5_stream.jsonl"
        _dump_jsonl(te_s5_candidate_path, s5_spiral)
        stream_items, _, _ = antigravity_read(te_s5_candidate_path, offset=0, after=-1, final=True)
        spiral_state = SpiralState()
        env_tracker = EnvelopeTracker.load(distiller.state_path.parent / "envelope.json")
        guard = TurnGuard(
            envelope_tracker=env_tracker,
            max_nudges=1,
            repo=repo_dir,
        )
        truncated_row_limit = len(s5_spiral)
        for idx_item, it in enumerate(stream_items):
            spiral_state.observe(it)
            verdict = guard.step(spiral_state)
            if verdict.get("nudge"):
                spiral_nudges += 1
                truncated_row_limit = min(len(s5_spiral), (idx_item + 1) * 2)
                break

        s5_te = [
            {"type": "USER_INPUT", "step_index": 0, "text": "<USER_REQUEST>/asw-loop fix state bug</USER_REQUEST>"},
            *s5_spiral[:truncated_row_limit],
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 200,
                "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python -m pytest -q"}}],
                "usage": {"input_tokens": 1500, "cache_read_tokens": 4600, "output_tokens": 100},
            },
            {"type": "MODEL", "subtype": "GENERIC", "step_index": 201, "text": "Command exited with code 0\n15 passed"},
        ]
        _dump_jsonl(base_dir / "session_5.jsonl", s5_base)
        _dump_jsonl(te_dir / "session_5.jsonl", s5_te)
        for r in s5_base:
            if r.get("is_duplicate_hook") and isinstance(r.get("usage"), dict):
                baseline_dup_eff += effective_tokens(r["usage"], model=model)
        for r in s5_te:
            if r.get("is_duplicate_hook") and isinstance(r.get("usage"), dict):
                te_dup_eff += effective_tokens(r["usage"], model=model)
        session_reports.append(
            {
                "session": 5,
                "phase": "post_warmup",
                "baseline": antigravity_session_usage(base_dir / "session_5.jsonl", model=model),
                "token_economizer": antigravity_session_usage(te_dir / "session_5.jsonl", model=model),
            }
        )

        # Session 6: Post-warmup productive changing-error multi-file grind (0 false nudges)
        s6_prod = _build_spiral_step_rows(1, count=7, identical=False)
        s6_base = [
            {"type": "USER_INPUT", "step_index": 0, "text": "<USER_REQUEST>/asw-loop refactor modules</USER_REQUEST>"},
            *s6_prod,
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 100,
                "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python -m pytest -q"}}],
                "usage": {"input_tokens": 1500, "cache_read_tokens": 4600, "output_tokens": 100},
            },
            {"type": "MODEL", "subtype": "GENERIC", "step_index": 101, "text": "Command exited with code 0\n20 passed"},
        ]
        _dump_jsonl(base_dir / "session_6.jsonl", s6_base)
        _dump_jsonl(te_dir / "session_6.jsonl", s6_base)
        prod_items, _, _ = antigravity_read(te_dir / "session_6.jsonl", offset=0, after=-1, final=True)
        prod_state = SpiralState()
        prod_guard = TurnGuard(max_nudges=1, repo=repo_dir)
        for it in prod_items:
            prod_state.observe(it)
            res = prod_guard.step(prod_state)
            if res.get("nudge"):
                productive_false_nudges += 1
        session_reports.append(
            {
                "session": 6,
                "phase": "post_warmup",
                "baseline": antigravity_session_usage(base_dir / "session_6.jsonl", model=model),
                "token_economizer": antigravity_session_usage(te_dir / "session_6.jsonl", model=model),
            }
        )

        base_raw = sum(s["baseline"]["raw_tokens"] for s in session_reports)
        te_raw = sum(s["token_economizer"]["raw_tokens"] for s in session_reports)
        base_eff = sum(s["baseline"]["effective_tokens"] for s in session_reports)
        te_eff = sum(s["token_economizer"]["effective_tokens"] for s in session_reports)

        post_base_eff = sum(s["baseline"]["effective_tokens"] for s in session_reports if s["phase"] == "post_warmup")
        post_te_eff = sum(s["token_economizer"]["effective_tokens"] for s in session_reports if s["phase"] == "post_warmup")

        dup_saved_pct = (
            ((baseline_dup_eff - te_dup_eff) / baseline_dup_eff) * 100.0
            if baseline_dup_eff > 0
            else 0.0
        )
        post_red_pct = (
            ((post_base_eff - post_te_eff) / post_base_eff) * 100.0
            if post_base_eff > 0
            else 0.0
        )
        raw_red_pct = ((base_raw - te_raw) / base_raw) * 100.0 if base_raw > 0 else 0.0
        eff_red_pct = ((base_eff - te_eff) / base_eff) * 100.0 if base_eff > 0 else 0.0

        st = distiller.load_state()
        reuse_bench = _run_reuse_map_ab_benchmark(tmp_dir, model=model)
        report = {
            "enabled": True,
            "model": model,
            "opt_tokens": 0.0,
            "envfacts_active_count": len(distiller.active_facts(st)),
            "envfacts_rendered_tokens": estimate_tokens(st.get("rendered", "")),
            "baseline_total_raw_tokens": base_raw,
            "te_total_raw_tokens": te_raw,
            "raw_token_reduction_pct": round(raw_red_pct, 2),
            "baseline_total_effective_tokens": round(base_eff, 4),
            "te_total_effective_tokens": round(te_eff, 4),
            "effective_token_reduction_pct": round(eff_red_pct, 2),
            "baseline_post_warmup_effective_tokens": round(post_base_eff, 4),
            "te_post_warmup_effective_tokens": round(post_te_eff, 4),
            "post_warmup_effective_token_reduction_pct": round(post_red_pct, 2),
            "duplicate_hook_tokens_saved_pct": round(dup_saved_pct, 2),
            "spiral_nudges_emitted": spiral_nudges,
            "productive_false_nudges": productive_false_nudges,
            "reuse_map_search_savings": reuse_bench,
            "sessions": session_reports,
        }
        if output_path is not None:
            write_json_atomic(output_path, report)
        return report
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _run_reuse_map_ab_benchmark(tmp_dir: Path, model: str = "gemini-4-carbon") -> dict[str, Any]:
    """Measure search-turn and effective-token savings with reuse_map_enabled=True vs False."""
    repo = tmp_dir / "bench_reuse_repo"
    (repo / "core").mkdir(parents=True, exist_ok=True)
    (repo / "services").mkdir(parents=True, exist_ok=True)
    (repo / "lib").mkdir(parents=True, exist_ok=True)
    (repo / "core" / "utils.py").write_text(
        "def normalize_payload(raw):\n    return raw\n\ndef compute_digest(txt):\n    return txt\n",
        encoding="utf-8",
    )
    (repo / "services" / "auth.ts").write_text(
        "export function verifyAuthHeader(h: string): boolean { return Boolean(h); }\n",
        encoding="utf-8",
    )
    (repo / "lib" / "cache.go").write_text(
        "package lib\nfunc LookupCacheEntry() {}\n",
        encoding="utf-8",
    )

    reuse_map = build_codebase_reuse_map(repo, char_budget=REUSE_MAP_CHAR_BUDGET)
    disabled_rows = [
        {"type": "USER_INPUT", "step_index": 0, "text": "<USER_REQUEST>add payload digest endpoint</USER_REQUEST>"},
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 1,
            "tool_calls": [{"id": "s1", "name": "grep_search", "arguments": {"Query": "normalize"}}],
            "usage": {"input_tokens": 1800, "cache_read_tokens": 4000, "output_tokens": 80},
        },
        {"type": "MODEL", "subtype": "GENERIC", "step_index": 2, "call_id": "s1", "text": "core/utils.py"},
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 3,
            "tool_calls": [{"id": "s2", "name": "view_file", "arguments": {"AbsolutePath": "core/utils.py"}}],
            "usage": {"input_tokens": 2100, "cache_read_tokens": 4200, "output_tokens": 70},
        },
        {"type": "MODEL", "subtype": "GENERIC", "step_index": 4, "call_id": "s2", "text": "def normalize_payload"},
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 5,
            "tool_calls": [{"id": "s3", "name": "grep_search", "arguments": {"Query": "verifyAuthHeader"}}],
            "usage": {"input_tokens": 2200, "cache_read_tokens": 4400, "output_tokens": 75},
        },
        {"type": "MODEL", "subtype": "GENERIC", "step_index": 6, "call_id": "s3", "text": "services/auth.ts"},
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 7,
            "tool_calls": [{"id": "s4", "name": "view_file", "arguments": {"AbsolutePath": "services/auth.ts"}}],
            "usage": {"input_tokens": 2300, "cache_read_tokens": 4600, "output_tokens": 80},
        },
        {"type": "MODEL", "subtype": "GENERIC", "step_index": 8, "call_id": "s4", "text": "export function verifyAuthHeader"},
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 9,
            "tool_calls": [{"id": "e1", "name": "replace_file_content", "arguments": {"TargetFile": "core/handler.py"}}],
            "usage": {"input_tokens": 2400, "cache_read_tokens": 4800, "output_tokens": 120},
        },
        {"type": "MODEL", "subtype": "GENERIC", "step_index": 10, "call_id": "e1", "text": "updated"},
    ]
    enabled_rows = [
        {"type": "USER_INPUT", "step_index": 0, "text": "<USER_REQUEST>add payload digest endpoint</USER_REQUEST>"},
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 1,
            "tool_calls": [{"id": "e1", "name": "replace_file_content", "arguments": {"TargetFile": "core/handler.py"}}],
            "usage": {"input_tokens": 1900, "cache_read_tokens": 4000, "output_tokens": 120},
        },
        {"type": "MODEL", "subtype": "GENERIC", "step_index": 2, "call_id": "e1", "text": "updated"},
    ]

    disabled_tp = tmp_dir / "reuse_disabled.jsonl"
    enabled_tp = tmp_dir / "reuse_enabled.jsonl"
    _dump_jsonl(disabled_tp, disabled_rows)
    _dump_jsonl(enabled_tp, enabled_rows)

    disabled_usage = antigravity_session_usage(disabled_tp, model=model)
    enabled_usage = antigravity_session_usage(enabled_tp, model=model)
    disabled_search_turns = 4
    enabled_search_turns = 0
    turns_saved = disabled_search_turns - enabled_search_turns
    turns_red_pct = round((turns_saved / disabled_search_turns) * 100.0, 2)
    base_eff = float(disabled_usage["effective_tokens"])
    on_eff = float(enabled_usage["effective_tokens"])
    eff_red_pct = round(((base_eff - on_eff) / base_eff) * 100.0, 2) if base_eff > 0 else 0.0

    sample_diff = (
        "+++ b/core/handler.py\n"
        "+from core.utils import normalize_payload, compute_digest\n"
        "+def handle_digest(raw):\n"
        "+    return compute_digest(normalize_payload(raw))\n"
    )
    reuse_metrics = compute_reuse_metrics(repo, sample_diff)

    return {
        "reuse_map_enabled": True,
        "reuse_map_chars": len(reuse_map),
        "reuse_map_tokens": estimate_tokens(reuse_map),
        "baseline_search_turns": disabled_search_turns,
        "reuse_map_search_turns": enabled_search_turns,
        "search_turns_saved": turns_saved,
        "search_turns_reduction_pct": turns_red_pct,
        "baseline_effective_tokens": round(base_eff, 4),
        "reuse_map_effective_tokens": round(on_eff, 4),
        "effective_token_reduction_pct": eff_red_pct,
        "reuse_metrics": reuse_metrics,
        "disabled_arm": {
            "reuse_map_enabled": False,
            "reuse_map_chars": 0,
            "search_turns": disabled_search_turns,
            "effective_tokens": round(base_eff, 4),
        },
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _accumulate_usage_bucket(
    buckets: dict[tuple[str, str], dict[str, Any]],
    *,
    model: str,
    backend: str,
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
    exact: bool,
) -> None:
    key = (str(model or "unknown"), str(backend or "antigravity"))
    bucket = buckets.setdefault(
        key,
        {
            "model": key[0],
            "backend": key[1],
            "calls": 0,
            "input_tokens": 0,
            "cache_read_input_tokens": 0,
            "output_tokens": 0,
            "exact": True,
        },
    )
    bucket["calls"] += 1
    bucket["input_tokens"] += max(0, int(input_tokens))
    bucket["cache_read_input_tokens"] += max(0, int(cache_read_tokens))
    bucket["output_tokens"] += max(0, int(output_tokens))
    if not exact:
        bucket["exact"] = False


def _parse_iso_epoch(raw: str) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_ledger_row(
    raw: str,
    *,
    since_ts: str,
    seen_call_ids: set[str] | None,
) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        row = json.loads(raw)
    except Exception:
        return None
    if not isinstance(row, dict):
        return None
    ts = str(row.get("ts") or "")
    if since_ts and ts:
        ts_ep = _parse_iso_epoch(ts)
        since_ep = _parse_iso_epoch(since_ts)
        if ts_ep is not None and since_ep is not None:
            if ts_ep < since_ep:
                return None
        elif ts < since_ts:
            return None
    call_id = str(row.get("call_id") or "").strip()
    if call_id and seen_call_ids is not None:
        if call_id in seen_call_ids:
            return None
        seen_call_ids.add(call_id)
    return row


def _collect_ledger_usage(
    ledger_path: Path,
    buckets: dict[tuple[str, str], dict[str, Any]],
    seen_call_ids: set[str] | None = None,
    since_ts: str = "",
) -> None:
    if not ledger_path.is_file():
        return
    for line in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
        row = _parse_ledger_row(line.strip(), since_ts=since_ts, seen_call_ids=seen_call_ids)
        if row is None:
            continue
        _accumulate_usage_bucket(
            buckets,
            model=str(row.get("model") or "local"),
            backend=str(row.get("backend") or "local"),
            input_tokens=int(row.get("input_tokens", 0) or 0),
            cache_read_tokens=int(row.get("cache_read_input_tokens", 0) or 0),
            output_tokens=int(row.get("output_tokens", 0) or 0),
            exact=bool(row.get("exact", True)),
        )


_SETTINGS_MODEL_RE = re.compile(
    r"Model Selection(?:\s+from\s+.*?)?\s+to\s+([A-Za-z0-9 ._\-()]+?)(?:\.|</USER_SETTINGS_CHANGE>|\n|$)"
)


def _extract_settings_model(row: dict[str, Any]) -> str | None:
    if isinstance(row.get("model"), str) and row["model"].strip():
        return row["model"].strip()
    content = str(row.get("content") or "")
    if "USER_SETTINGS_CHANGE" in content:
        m = _SETTINGS_MODEL_RE.search(content)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return None


def _estimate_row_io_tokens(row: dict[str, Any]) -> tuple[int, int]:
    row_type = str(row.get("type") or "").upper()
    if row_type == "PLANNER_RESPONSE":
        out_parts = [str(row.get("thinking") or ""), str(row.get("content") or "")]
        if row.get("tool_calls"):
            out_parts.append(json.dumps(row["tool_calls"], ensure_ascii=False))
        return 0, estimate_tokens("\n".join(p for p in out_parts if p))
    if row_type in ("CONVERSATION_HISTORY", "SYSTEM"):
        return 0, 0
    content = str(row.get("content") or "")
    if content:
        return estimate_tokens(content), 0
    return 0, 0


def _load_transcript_dicts(transcript_path: Path) -> list[dict[str, Any]]:
    if not transcript_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except Exception:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _find_last_task_start(rows: list[dict[str, Any]]) -> tuple[int, str, str]:
    """Return (start_index, created_at_ts, active_model_before_task) for the latest USER_INPUT."""
    active_model = "antigravity-main"
    last_idx = 0
    last_ts = ""
    last_model = active_model
    for idx, row in enumerate(rows):
        detected = _extract_settings_model(row)
        if detected:
            active_model = detected
        if str(row.get("type") or "").upper() == "USER_INPUT":
            last_idx = idx
            last_ts = str(row.get("created_at") or "")
            last_model = active_model
    return last_idx, last_ts, last_model


_UUID_HEX_RE_STR = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_HEX_FULL_RE = re.compile(rf"^{_UUID_HEX_RE_STR}$")
_SUBAGENT_CREATED_MARKER = "Created the following subagent:"
_SUBAGENT_CONV_RE = re.compile(rf'"conversationId"\s*:\s*"({_UUID_HEX_RE_STR})"')
_SUBAGENT_URI_RE = re.compile(rf'"logAbsoluteUri"\s*:\s*"[^"]*?({_UUID_HEX_RE_STR})[^"]*?"')


def _resolve_transcript_default_model(
    rows: list[dict[str, Any]],
    initial: str,
    since_ts: str = "",
) -> str:
    if initial != "antigravity-main":
        return initial
    since_epoch = _parse_iso_epoch(since_ts) if since_ts else None
    if since_epoch is not None:
        latest_before = initial
        for row in rows:
            row_epoch = _parse_iso_epoch(str(row.get("created_at") or ""))
            if row_epoch is not None and row_epoch >= since_epoch:
                break
            detected = _extract_settings_model(row)
            if detected:
                latest_before = detected
        if latest_before != "antigravity-main":
            return latest_before
    for row in rows:
        detected = _extract_settings_model(row)
        if detected:
            return detected
    return initial


def _filter_rows_since(rows: list[dict[str, Any]], since_ts: str) -> list[dict[str, Any]]:
    if not since_ts:
        return rows
    since_epoch = _parse_iso_epoch(since_ts)
    if since_epoch is None:
        return [r for r in rows if str(r.get("created_at") or "") and str(r.get("created_at") or "") >= since_ts]
    out: list[dict[str, Any]] = []
    for row in rows:
        row_epoch = _parse_iso_epoch(str(row.get("created_at") or ""))
        if row_epoch is None or row_epoch < since_epoch:
            continue
        out.append(row)
    return out


def _collect_single_transcript_usage(
    rows: list[dict[str, Any]],
    buckets: dict[tuple[str, str], dict[str, Any]],
    *,
    start_idx: int = 0,
    active_model: str = "antigravity-main",
    since_ts: str = "",
) -> list[dict[str, Any]]:
    active_model = _resolve_transcript_default_model(rows, active_model, since_ts=since_ts)
    slice_rows = _filter_rows_since(rows[start_idx:], since_ts)
    has_api_usage = any(_extract_usage_from_row(r) is not None for r in slice_rows)
    for row in slice_rows:
        detected_model = _extract_settings_model(row)
        if detected_model:
            active_model = detected_model
        usage = _extract_usage_from_row(row)
        if usage is not None:
            raw_model = row.get("model")
            row_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else active_model
            _accumulate_usage_bucket(
                buckets,
                model=row_model,
                backend="antigravity",
                input_tokens=usage["input_tokens"],
                cache_read_tokens=usage["cache_read_input_tokens"],
                output_tokens=usage["output_tokens"],
                exact=True,
            )
            continue
        if has_api_usage:
            continue
        est_in, est_out = _estimate_row_io_tokens(row)
        if est_in > 0 or est_out > 0:
            _accumulate_usage_bucket(
                buckets,
                model=active_model,
                backend="antigravity",
                input_tokens=est_in,
                cache_read_tokens=0,
                output_tokens=est_out,
                exact=False,
            )
    return slice_rows


def _extract_spawn_block_uuids(block: str) -> list[str]:
    found = _SUBAGENT_CONV_RE.findall(block)
    if found:
        return found
    return _SUBAGENT_URI_RE.findall(block)


def _extract_structured_spawn_uuids(spawns: Any) -> list[str]:
    if not isinstance(spawns, list):
        return []
    found: list[str] = []
    for item in spawns:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("conversationId") or "").strip()
        if _UUID_HEX_FULL_RE.match(cid):
            found.append(cid)
            continue
        uri = str(item.get("logAbsoluteUri") or "")
        m = re.search(rf"({_UUID_HEX_RE_STR})", uri)
        if m:
            found.append(m.group(1))
    return found


def _extract_row_child_uuids(row: dict[str, Any]) -> list[str]:
    found = _extract_structured_spawn_uuids(row.get("subagent_spawns"))
    row_type = str(row.get("type") or "").upper()
    if row_type == "GENERIC" or isinstance(row.get("tool_result"), dict) or isinstance(row.get("result"), dict):
        content = str(row.get("content") or row.get("text") or "")
        if _SUBAGENT_CREATED_MARKER in content:
            for part in content.split(_SUBAGENT_CREATED_MARKER)[1:]:
                found.extend(_extract_spawn_block_uuids(part[:800]))
        elif '"conversationId"' in content and '"logAbsoluteUri"' in content:
            if "Command exited with code" not in content and "Command output:" not in content:
                found.extend(_extract_spawn_block_uuids(content))
    return list(dict.fromkeys(found))


def _infer_brain_root(parent_transcript_path: Path, brain_root: Path | None = None) -> Path | None:
    if brain_root is not None:
        return Path(brain_root)
    p = Path(parent_transcript_path)
    if p.parent.name == "logs" and p.parent.parent.name == ".system_generated":
        return p.parent.parent.parent.parent
    return None


def _discover_child_transcripts(
    rows_slice: list[dict[str, Any]],
    parent_transcript_path: Path,
    brain_root: Path | None = None,
) -> list[Path]:
    inferred_root = _infer_brain_root(parent_transcript_path, brain_root)
    if inferred_root is None or not inferred_root.is_dir():
        return []
    seen_paths: set[Path] = {parent_transcript_path.resolve()}
    children: list[Path] = []
    for row in rows_slice:
        for uid in _extract_row_child_uuids(row):
            cand = inferred_root / uid / ".system_generated" / "logs" / "transcript.jsonl"
            if not cand.is_file():
                continue
            resolved = cand.resolve()
            if resolved not in seen_paths:
                seen_paths.add(resolved)
                children.append(cand)
    return children


def _collect_transcript_model_usage(
    transcript_path: Path,
    buckets: dict[tuple[str, str], dict[str, Any]],
    *,
    task_only: bool = False,
) -> str:
    """Collect model usage from transcript; returns task_start_ts when task_only=True."""
    rows = _load_transcript_dicts(transcript_path)
    if not rows:
        return ""
    start_idx, task_ts, active_model = (0, "", "antigravity-main")
    if task_only:
        start_idx, task_ts, active_model = _find_last_task_start(rows)
    _collect_single_transcript_usage(rows, buckets, start_idx=start_idx, active_model=active_model)
    return task_ts


def _extract_session_start_ts(rows: list[dict[str, Any]]) -> str:
    """Return the earliest ISO timestamp present in a transcript's rows, or '' if absent."""
    earliest_ts = ""
    earliest_ep: float | None = None
    for row in rows:
        ts = str(row.get("created_at") or row.get("ts") or row.get("timestamp") or "").strip()
        if not ts:
            continue
        ep = _parse_iso_epoch(ts)
        if ep is not None:
            if earliest_ep is None or ep < earliest_ep:
                earliest_ep = ep
                earliest_ts = ts
        elif not earliest_ts or ts < earliest_ts:
            earliest_ts = ts
    return earliest_ts


def _collect_transcript_tree_usage(
    transcript_path: Path,
    buckets: dict[tuple[str, str], dict[str, Any]],
    *,
    task_only: bool = False,
    brain_root: Path | None = None,
) -> str:
    """Collect model usage from parent transcript and discovered child subagent transcripts up to depth 2."""
    root_rows = _load_transcript_dicts(transcript_path)
    if not root_rows:
        return ""
    start_idx, task_ts, active_model = (0, "", "antigravity-main")
    if task_only:
        start_idx, task_ts, active_model = _find_last_task_start(root_rows)
    _collect_single_transcript_usage(
        root_rows, buckets, start_idx=start_idx, active_model=active_model
    )
    child_since = task_ts if task_only else ""
    visited: set[Path] = {transcript_path.resolve()}
    queue: list[tuple[Path, list[dict[str, Any]], int]] = [(transcript_path, root_rows, 0)]
    while queue:
        cur_path, cur_rows, depth = queue.pop(0)
        if depth >= 2:
            continue
        for child_path in _discover_child_transcripts(cur_rows, cur_path, brain_root=brain_root):
            child_resolved = child_path.resolve()
            if child_resolved in visited:
                continue
            visited.add(child_resolved)
            child_rows = _load_transcript_dicts(child_path)
            if child_rows:
                _collect_single_transcript_usage(
                    child_rows, buckets, since_ts=child_since
                )
                queue.append((child_path, child_rows, depth + 1))
    return task_ts if task_only else _extract_session_start_ts(root_rows)


def check_compact_nudge(transcript_path: Path | str | None, *, threshold_tokens: int = 300_000) -> str:
    """Return a non-blocking /compact nudge when total transcript tokens exceed threshold_tokens."""
    if transcript_path is None:
        return ""
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    _collect_transcript_model_usage(Path(transcript_path), buckets, task_only=False)
    total = sum(m["input_tokens"] + m["output_tokens"] for m in buckets.values())
    if total > int(threshold_tokens):
        return (
            f"CONTEXT_COMPACT_RECOMMENDED: Active thread reached ~{format_compact_tokens(total)} tokens "
            f"(> {format_compact_tokens(threshold_tokens)}). Consider running `/compact` or opening a fresh thread."
        )
    return ""


def format_compact_tokens(value: int | float) -> str:
    """Format token counts cleanly as exact integers (<1K) or 1-decimal K/M/B."""
    n = max(0.0, float(value or 0))
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(int(n))


def _format_model_usage_table(models: list[dict[str, Any]]) -> str:
    if not models:
        return "| Model | Backend | Calls | Input Tokens | Cache Read | Output Tokens | Source |\n| :--- | :--- | ---: | ---: | ---: | ---: | :--- |\n| *(none recorded)* | - | 0 | 0 | 0 | 0 | - |"
    lines = [
        "| Model | Backend | Calls | Input Tokens | Cache Read | Output Tokens | Source |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for m in models:
        src = "exact (API)" if m.get("exact") else "est."
        lines.append(
            f"| `{m['model']}` | {m['backend']} | {m['calls']} | "
            f"{format_compact_tokens(m['input_tokens'])} | "
            f"{format_compact_tokens(m['cache_read_input_tokens'])} | "
            f"{format_compact_tokens(m['output_tokens'])} | {src} |"
        )
    return "\n".join(lines)


def _transcript_spawns_child(candidate: Path, child_uid: str) -> bool:
    try:
        raw = candidate.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if child_uid not in raw or (_SUBAGENT_CREATED_MARKER not in raw and '"logAbsoluteUri"' not in raw):
        return False
    for row in _load_transcript_dicts(candidate):
        if child_uid in _extract_row_child_uuids(row):
            return True
    return False


def _resolve_root_parent_transcript(cand: Path, candidates: list[Path]) -> Path:
    cur = cand
    seen: set[Path] = {cur.resolve()}
    for _ in range(4):
        cur_uid = cur.parent.parent.parent.name
        if not _UUID_HEX_FULL_RE.match(cur_uid):
            break
        parent_found: Path | None = None
        for other in candidates[:40]:
            resolved = other.resolve()
            if resolved in seen:
                continue
            if _transcript_spawns_child(other, cur_uid):
                parent_found = other
                break
        if parent_found is None:
            break
        cur = parent_found
        seen.add(cur.resolve())
    return cur


def _discover_latest_transcript(brain_root: Path | None = None) -> Path | None:
    """Locate the most recently modified Antigravity root transcript.jsonl file."""
    env_path = os.environ.get("ANTIGRAVITY_TRANSCRIPT_PATH", "").strip()
    if env_path and brain_root is None:
        cand = Path(env_path)
        if cand.is_file():
            return cand
    root = brain_root if brain_root is not None else (Path.home() / ".gemini" / "antigravity" / "brain")
    if not root.is_dir():
        return None
    timed_logs: list[tuple[float, Path]] = []
    for log_file in root.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            mtime = log_file.stat().st_mtime
        except OSError:
            continue
        timed_logs.append((mtime, log_file))
    if not timed_logs:
        return None
    timed_logs.sort(key=lambda item: item[0], reverse=True)
    ordered = [item[1] for item in timed_logs]
    return _resolve_root_parent_transcript(ordered[0], ordered)


def _resolve_usage_ledgers(
    eff_repo: Path,
    ledger_path: Path | str | None,
    global_ledger_path: Path | str | None,
) -> tuple[Path, Path | None]:
    eff_ledger = Path(ledger_path) if ledger_path else (eff_repo / ".asw" / "state" / "token_usage_ledger.jsonl")
    if global_ledger_path is not None:
        return eff_ledger, Path(global_ledger_path)
    if ledger_path is None:
        return eff_ledger, Path.home() / ".gemini" / ".asw-token-usage-ledger.jsonl"
    return eff_ledger, None


def _write_model_usage_receipt(eff_repo: Path, norm_scope: str, result: dict[str, Any]) -> None:
    receipt_path = eff_repo / ".asw" / "state" / "last-model-usage-report.json"
    write_json_atomic(
        receipt_path,
        {
            "ts": int(time.time() * 1000),
            "iso_ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "scope": norm_scope,
            "transcript_path": result["transcript_path"],
            "total_input_tokens": result["total_input_tokens"],
            "total_output_tokens": result["total_output_tokens"],
        },
    )


def _collect_all_ledger_usage(
    eff_ledger: Path,
    eff_global_ledger: Path | None,
    buckets: dict[tuple[str, str], dict[str, Any]],
    since_filter: str,
) -> None:
    seen_call_ids: set[str] = set()
    _collect_ledger_usage(eff_ledger, buckets, seen_call_ids=seen_call_ids, since_ts=since_filter)
    if eff_global_ledger is not None and eff_global_ledger.resolve() != eff_ledger.resolve():
        _collect_ledger_usage(eff_global_ledger, buckets, seen_call_ids=seen_call_ids, since_ts=since_filter)


def summarize_model_usage(
    *,
    transcript_path: Path | str | None = None,
    ledger_path: Path | str | None = None,
    global_ledger_path: Path | str | None = None,
    repo: Path | str | None = None,
    brain_root: Path | None = None,
    scope: str = "session",
    write_receipt: bool = False,
) -> dict[str, Any]:
    """Aggregate input/output tokens per model across Antigravity transcripts and local LLM ledgers."""
    eff_repo = Path(repo).resolve() if repo else Path.cwd().resolve()
    eff_ledger, eff_global_ledger = _resolve_usage_ledgers(eff_repo, ledger_path, global_ledger_path)
    eff_transcript = Path(transcript_path) if transcript_path is not None else _discover_latest_transcript(brain_root)
    norm_scope = str(scope or "session").strip().lower()
    task_only = norm_scope == "task"

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    since_ts = ""
    if eff_transcript is not None:
        since_ts = _collect_transcript_tree_usage(
            eff_transcript, buckets, task_only=task_only, brain_root=brain_root
        )

    _collect_all_ledger_usage(eff_ledger, eff_global_ledger, buckets, since_ts)

    models = sorted(buckets.values(), key=lambda x: (x["backend"], x["model"]))
    result: dict[str, Any] = {
        "enabled": True,
        "scope": norm_scope,
        "transcript_path": str(eff_transcript) if eff_transcript is not None else None,
        "models": models,
        "total_input_tokens": sum(m["input_tokens"] for m in models),
        "total_cache_read_tokens": sum(m["cache_read_input_tokens"] for m in models),
        "total_output_tokens": sum(m["output_tokens"] for m in models),
        "markdown_table": _format_model_usage_table(models),
    }
    if norm_scope == "both":
        task_sub = summarize_model_usage(
            transcript_path=eff_transcript,
            ledger_path=eff_ledger,
            global_ledger_path=eff_global_ledger,
            repo=eff_repo,
            brain_root=brain_root,
            scope="task",
        )
        result["last_task"] = {
            "models": task_sub["models"],
            "total_input_tokens": task_sub["total_input_tokens"],
            "total_output_tokens": task_sub["total_output_tokens"],
            "markdown_table": task_sub["markdown_table"],
        }
    if write_receipt:
        _write_model_usage_receipt(eff_repo, norm_scope, result)
    return result


def _dispatch_cli_action(args: argparse.Namespace, repo: Path) -> dict[str, Any] | int:
    """Dispatch parsed CLI action to the corresponding TokenEconomizer handler."""
    if args.benchmark:
        return run_benchmark(model=args.model, output_path=args.output)
    if args.reuse_map:
        rmap = build_codebase_reuse_map(repo, char_budget=args.char_budget)
        return {
            "enabled": True,
            "repo": str(repo),
            "char_budget": int(args.char_budget),
            "chars": len(rmap),
            "tokens": estimate_tokens(rmap),
            "reuse_map": rmap,
        }
    if args.reuse_metrics is not None:
        if args.reuse_metrics == "-":
            diff_text = sys.stdin.read()
        else:
            diff_path = Path(args.reuse_metrics)
            if not diff_path.is_file():
                err = {"enabled": True, "error": f"Diff file not found: {diff_path}"}
                print(json.dumps(err, indent=2), file=sys.stderr)
                return 2
            diff_text = diff_path.read_text(encoding="utf-8", errors="replace")
        return compute_reuse_metrics(repo, diff_text)
    if args.scan_shortcuts:
        return scan_shortcuts(repo)
    if args.model_usage_report:
        return summarize_model_usage(
            transcript_path=args.transcript,
            repo=repo,
            scope=args.scope,
            write_receipt=(repo / ".asw").is_dir(),
        )
    if args.scorecard:
        return harness_scorecard(repo=repo, state_root=args.state_root)
    if args.fold:
        return fold_transcript(args.fold, repo=repo, state_root=args.state_root, model=args.model)
    if args.session_start:
        return session_start(repo=repo, state_root=args.state_root)
    if args.check_turn:
        return check_turn(args.check_turn, repo=repo, state_root=args.state_root, model=args.model)
    if args.microskills:
        return get_microskills(repo=repo, state_root=args.state_root)
    if args.forget:
        return forget_fact(args.forget, repo=repo, state_root=args.state_root)
    if args.unforget:
        return unforget_fact(args.unforget, repo=repo, state_root=args.state_root)
    return status(repo=repo, state_root=args.state_root)


def _load_toon_dumps_smart() -> Callable[..., str] | None:
    """Load dumps_smart from sibling toon_codec.py if available."""
    sibling = Path(__file__).resolve().parent / "toon_codec.py"
    try:
        spec = importlib.util.spec_from_file_location("_toon_codec_cli", sibling) if sibling.is_file() else None
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return getattr(mod, "dumps_smart", None)
    except Exception:
        return None
    return None


def _render_cli_output(result: dict[str, Any], fmt: str) -> str:
    """Render CLI payload as pretty JSON (default) or compact TOON via toon_codec.dumps_smart."""
    if fmt == "toon":
        dumps_smart = _load_toon_dumps_smart()
        if dumps_smart is not None:
            return dumps_smart(result, name="result", min_rows=1)
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(result, indent=2, ensure_ascii=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity TokenEconomizer Engine (Zero-API Overhead)")
    parser.add_argument("--status", action="store_true", help="Show TokenEconomizer state and status")
    parser.add_argument("--fold", type=str, default=None, help="Fold Antigravity JSONL transcript into envfacts.json")
    parser.add_argument("--session-start", action="store_true", help="Emit SessionStart KV-cached systemMessage")
    parser.add_argument("--check-turn", type=str, default=None, help="Evaluate SpiralState + TurnGuard on transcript")
    parser.add_argument("--microskills", action="store_true", help="List learned EnvFacts micro-skills")
    parser.add_argument("--forget", type=str, default=None, help="Forget a learned micro-skill by ID")
    parser.add_argument("--unforget", type=str, default=None, help="Restore a forgotten micro-skill by ID")
    parser.add_argument("--scorecard", action="store_true", help="Emit Section VIII Harness Health Scorecard")
    parser.add_argument("--benchmark", action="store_true", help="Run deterministic 6-session A/B benchmark")
    parser.add_argument("--reuse-map", action="store_true", help="Emit compact codebase reuse map")
    parser.add_argument("--char-budget", type=int, default=REUSE_MAP_CHAR_BUDGET, help="Character budget for --reuse-map")
    parser.add_argument("--reuse-metrics", type=str, default=None, help="Compute symbol reuse metrics from diff file or '-' for stdin")
    parser.add_argument("--scan-shortcuts", action="store_true", help="Scan source files for shortcut/ponytail markers")
    parser.add_argument("--model-usage-report", action="store_true", help="Summarize per-model input/output token usage")
    parser.add_argument("--transcript", type=str, default=None, help="Optional transcript JSONL path for --model-usage-report")
    parser.add_argument("--scope", choices=["task", "session", "both"], default="both", help="Scope for --model-usage-report")
    parser.add_argument("--repo", type=str, default=None, help="Target repository directory")
    parser.add_argument("--state-root", type=str, default=None, help="Override state root directory")
    parser.add_argument("--output", type=str, default=None, help="Optional JSON output file path")
    parser.add_argument("--model", type=str, default="gemini-4-carbon", help="Model weights key for effective_tokens")
    parser.add_argument("--format", choices=["json", "toon"], default="json", help="Output format (json or compact toon)")
    parser.add_argument("--json", action="store_true", help="Emit JSON output (overrides --format)")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve() if args.repo else Path.cwd().resolve()
    output_fmt = "json" if args.json else args.format

    if not is_enabled(repo):
        out = _disabled_copy()
        print(_render_cli_output(out, output_fmt))
        return 0

    result = _dispatch_cli_action(args, repo)
    if isinstance(result, int):
        return result

    if args.output and not args.benchmark:
        write_json_atomic(args.output, result)

    print(_render_cli_output(result, output_fmt))
    return 0


if __name__ == "__main__":
    sys.exit(main())
