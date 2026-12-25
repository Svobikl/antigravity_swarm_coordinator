#!/usr/bin/env python3
"""Model-agnostic OpenAI-compatible local Helium runner with mid-run fallback.

Discovers or validates loopback/local OpenAI-compatible LLM endpoints via
omniroute_guard, scrubs secrets before dispatch, executes bounded chat
completions, and emits structured FALLBACK_TO_HELIUM JSON on startup offline,
opt-out, or any mid-run connection/HTTP/timeout/parse failure.
"""
from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import os
import socket
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any


def _import_omniroute_guard() -> Any:
    existing = sys.modules.get("omniroute_guard")
    if existing is not None:
        return existing
    sibling = Path(__file__).resolve().parent / "omniroute_guard.py"
    if not sibling.is_file():
        raise ImportError(f"Missing sibling omniroute_guard.py at {sibling}")
    spec = importlib.util.spec_from_file_location("omniroute_guard", str(sibling))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load omniroute_guard from {sibling}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["omniroute_guard"] = mod
    spec.loader.exec_module(mod)
    return mod


def _is_auto_enabled(og: Any, config: dict[str, Any] | None = None) -> bool:
    env_auto = os.environ.get("ASW_LOCAL_HELIUM_AUTO")
    if env_auto is not None and env_auto.strip():
        return env_auto.strip().lower() not in ("0", "false", "no", "off", "disabled")
    cfg = og._load_local_helium_config() if config is None else config
    return bool(cfg.get("local_helium_auto", True))


def _fallback_result(
    *,
    reason: str,
    endpoint: str | None = None,
    model: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "status": "FALLBACK_TO_HELIUM",
        "fallback_model": "gemini-4-helium",
        "fallback_subagent_model": "flash",
        "endpoint": endpoint,
        "model": model,
        "reason": reason,
    }
    if error:
        res["error"] = error
    return res


def _chat_completions_url(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url.strip())
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        target_path = path
    elif not path:
        target_path = "/v1/chat/completions"
    else:
        target_path = f"{path}/chat/completions"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, target_path, "", ""))


def _extract_completion_content(parsed: Any) -> str | None:
    if not isinstance(parsed, dict):
        return None
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    msg = first.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content
    legacy_text = first.get("text")
    if isinstance(legacy_text, str) and legacy_text.strip():
        return legacy_text
    return None


def discover_local_helium(*, timeout: float = 0.35) -> dict[str, Any]:
    """Run zero-payload discovery across standard local OpenAI-compatible ports."""
    og = _import_omniroute_guard()
    return og.discover_local_model_endpoints(timeout=timeout)


def probe_local_helium(
    *,
    endpoint: str | None = None,
    timeout: float = 0.35,
    dns_resolver: Any | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Probe an explicit local/LAN endpoint or auto-discover active local Helium target."""
    og = _import_omniroute_guard()
    if endpoint is not None:
        validated = og._validate_custom_local_endpoint(
            endpoint,
            user_provided=True,
            dns_resolver=dns_resolver,
        )
        if not _is_auto_enabled(og, config=config):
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
        probe_res = og.probe_custom_local_endpoint(
            str(validated["endpoint"]),
            user_provided=True,
            timeout=timeout,
            dns_resolver=dns_resolver,
        )
        base_url = og._normalize_openai_base_url(str(probe_res["endpoint"]))
        online = bool(probe_res.get("daemon_online"))
        models = list(probe_res.get("models") or [])
        active = online and len(models) > 0
        return {
            "active": active,
            "status": "LOCAL_HELIUM_ACTIVE" if active else "LOCAL_HELIUM_FALLBACK",
            "endpoint": base_url if active else None,
            "model": models[0] if active else None,
            "models": models,
            "server": "custom" if active else None,
            "fallback_model": "gemini-4-helium",
            "fallback_subagent_model": "flash",
            "reason": "local_server_detected" if active else ("no_models_loaded" if online else "no_local_server_online"),
            "payload_bytes_sent": 0,
            "running_servers": [
                {
                    "name": "custom",
                    "probe_url": probe_res.get("probe_url"),
                    "endpoint": base_url,
                    "online": online,
                    "models": models,
                }
            ] if online else [],
            "rejected_urls": [],
        }

    return og.resolve_local_helium_target(
        timeout=timeout,
        dns_resolver=dns_resolver,
        config=config,
    )


def _build_scrubbed_user_prompt(
    og: Any,
    task: str,
    context_files: list[str | Path] | tuple[str | Path, ...] | None,
) -> str:
    scrubbed_task = og.scrub_secrets_for_external_review(task)
    if not context_files:
        return scrubbed_task

    chunks: list[str] = [scrubbed_task]
    for raw_path in context_files:
        p = Path(raw_path)
        if not p.is_file():
            raise FileNotFoundError(f"Context file not found: {p}")
        raw_text = p.read_text(encoding="utf-8", errors="replace")
        scrubbed_ctx = og.scrub_secrets_for_external_review(raw_text)
        chunks.append(f"\n--- Context: {p.name} ---\n{scrubbed_ctx}")
    return "\n".join(chunks)


def _post_chat_completions(
    connect_url: str,
    *,
    payload: dict[str, Any],
    timeout: float,
    host_header: str | None = None,
) -> tuple[int, str]:
    parsed = urllib.parse.urlsplit(connect_url)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or ""
    if not host:
        raise ValueError(f"Missing host in chat completion URL: {connect_url}")
    port = parsed.port
    path = parsed.path or "/v1/chat/completions"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Content-Length": str(len(body_bytes)),
    }
    if host_header:
        headers["Host"] = host_header

    conn: http.client.HTTPConnection | None = None
    try:
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port=port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
        conn.request("POST", path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw_resp = resp.read(2_097_152).decode("utf-8", errors="replace")
        return resp.status, raw_resp
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _resolve_explicit_target(
    og: Any,
    *,
    validated_explicit: dict[str, Any],
    resolved_model: str | None,
    eff_probe_timeout: float,
    dns_resolver: Any | None,
) -> tuple[str | None, str | None, dict[str, Any] | None, dict[str, Any] | None]:
    base_url = og._normalize_openai_base_url(str(validated_explicit["endpoint"]))
    if resolved_model is not None:
        return base_url, resolved_model, validated_explicit, None
    probe = og.probe_custom_local_endpoint(
        str(validated_explicit["endpoint"]),
        user_provided=True,
        timeout=eff_probe_timeout,
        dns_resolver=dns_resolver,
    )
    if not probe.get("daemon_online"):
        return None, None, None, _fallback_result(reason="no_local_server_online", endpoint=base_url, model=None)
    models = list(probe.get("models") or [])
    if not models:
        return None, None, None, _fallback_result(reason="no_models_loaded", endpoint=base_url, model=None)
    return base_url, str(models[0]), validated_explicit, None


def _resolve_auto_target(
    og: Any,
    *,
    resolved_model: str | None,
    eff_probe_timeout: float,
    dns_resolver: Any | None,
    config: dict[str, Any] | None,
) -> tuple[str | None, str | None, dict[str, Any] | None, dict[str, Any] | None]:
    resolved = og.resolve_local_helium_target(
        timeout=eff_probe_timeout,
        dns_resolver=dns_resolver,
        config=config,
    )
    if not resolved.get("active") or not resolved.get("endpoint"):
        err = _fallback_result(
            reason=str(resolved.get("reason") or "no_local_server_online"),
            endpoint=None,
            model=None,
        )
        return None, None, None, err
    base_url = str(resolved["endpoint"])
    if resolved_model is None:
        cand_model = resolved.get("model")
        if not isinstance(cand_model, str) or not cand_model.strip():
            return None, None, None, _fallback_result(reason="no_models_loaded", endpoint=base_url, model=None)
        resolved_model = cand_model.strip()
    validated_target = og._validate_custom_local_endpoint(
        base_url,
        user_provided=True,
        dns_resolver=dns_resolver,
    )
    return base_url, resolved_model, validated_target, None


def _execute_local_completion_request(
    og: Any,
    *,
    base_url: str,
    resolved_model: str,
    validated_target: dict[str, Any],
    user_prompt: str,
    scrubbed_system: str,
    max_tokens: int,
    temperature: float,
    eff_post_timeout: float,
) -> tuple[str | None, float, dict[str, Any] | None]:
    chat_url = _chat_completions_url(base_url)
    connect_url, host_header = og._build_pinned_probe_request(chat_url, validated_target)

    messages: list[dict[str, str]] = []
    if scrubbed_system:
        messages.append({"role": "system", "content": scrubbed_system})
    messages.append({"role": "user", "content": user_prompt})

    request_payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": float(temperature),
        "stream": False,
    }

    t0 = time.perf_counter()
    try:
        status_code, raw_body = _post_chat_completions(
            connect_url,
            payload=request_payload,
            timeout=eff_post_timeout,
            host_header=host_header,
        )
    except (TimeoutError, socket.timeout) as exc:
        return None, 0.0, _fallback_result(
            reason="timeout",
            endpoint=base_url,
            model=resolved_model,
            error=str(exc),
        )
    except (http.client.HTTPException, OSError, UnicodeDecodeError, ValueError) as exc:
        return None, 0.0, _fallback_result(
            reason="connection_error",
            endpoint=base_url,
            model=resolved_model,
            error=str(exc),
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if status_code < 200 or status_code >= 300:
        return None, elapsed_ms, _fallback_result(
            reason=f"http_{status_code}",
            endpoint=base_url,
            model=resolved_model,
            error=raw_body[:240] if raw_body else f"HTTP {status_code}",
        )
    return raw_body, elapsed_ms, None


def _parse_and_record_local_completion(
    *,
    base_url: str,
    resolved_model: str,
    raw_body: str | None,
    elapsed_ms: float,
    user_prompt: str,
) -> dict[str, Any]:
    if not raw_body or not raw_body.strip():
        return _fallback_result(
            reason="empty_response",
            endpoint=base_url,
            model=resolved_model,
            error="Empty response body from local endpoint.",
        )

    try:
        parsed_json = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        return _fallback_result(
            reason="invalid_json",
            endpoint=base_url,
            model=resolved_model,
            error=str(exc),
        )

    content = _extract_completion_content(parsed_json)
    if content is None:
        return _fallback_result(
            reason="empty_or_invalid_choices",
            endpoint=base_url,
            model=resolved_model,
            error="Missing valid message content in local completion response.",
        )

    result: dict[str, Any] = {
        "status": "COMPLETED_ON_LOCAL",
        "endpoint": base_url,
        "model": resolved_model,
        "content": content,
        "secrets_scrubbed": True,
        "elapsed_ms": elapsed_ms,
    }
    if isinstance(parsed_json, dict) and isinstance(parsed_json.get("usage"), dict):
        result["usage"] = parsed_json["usage"]
    record_token_usage(
        model=resolved_model,
        endpoint=base_url,
        usage=result.get("usage"),
        prompt_chars=len(user_prompt),
        output_chars=len(content),
    )
    return result


def _compute_effective_timeouts(timeout: float, probe_timeout: float) -> tuple[float, float]:
    eff_post_timeout = max(0.1, float(timeout))
    eff_probe_timeout = min(float(probe_timeout), eff_post_timeout) if float(timeout) > 0 else float(probe_timeout)
    if eff_probe_timeout <= 0:
        eff_probe_timeout = 0.35
    return eff_post_timeout, eff_probe_timeout


def _resolve_target_endpoint_and_model(
    og: Any,
    *,
    endpoint: str | None,
    validated_explicit: dict[str, Any] | None,
    model: str | None,
    eff_probe_timeout: float,
    dns_resolver: Any | None,
    config: dict[str, Any] | None,
) -> tuple[str | None, str | None, dict[str, Any] | None, dict[str, Any] | None]:
    resolved_model: str | None = model.strip() if isinstance(model, str) and model.strip() else None
    if endpoint is not None and validated_explicit is not None:
        base_url, resolved_model, validated_target, target_err = _resolve_explicit_target(
            og,
            validated_explicit=validated_explicit,
            resolved_model=resolved_model,
            eff_probe_timeout=eff_probe_timeout,
            dns_resolver=dns_resolver,
        )
    else:
        base_url, resolved_model, validated_target, target_err = _resolve_auto_target(
            og,
            resolved_model=resolved_model,
            eff_probe_timeout=eff_probe_timeout,
            dns_resolver=dns_resolver,
            config=config,
        )
    if target_err is not None:
        return None, None, None, target_err
    if not base_url or not resolved_model or validated_target is None:
        return None, None, None, _fallback_result(reason="no_local_server_online", endpoint=base_url, model=resolved_model)
    return base_url, resolved_model, validated_target, None


def run_local_helium_task(
    task: str,
    *,
    system: str | None = None,
    context_files: list[str | Path] | tuple[str | Path, ...] | None = None,
    endpoint: str | None = None,
    model: str | None = None,
    timeout: float = 30.0,
    probe_timeout: float = 0.35,
    max_tokens: int = 2048,
    temperature: float = 0.2,
    dns_resolver: Any | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a secret-scrubbed task on a local OpenAI-compatible LLM with mid-run fallback."""
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a non-empty string.")

    og = _import_omniroute_guard()
    validated_explicit = (
        og._validate_custom_local_endpoint(endpoint, user_provided=True, dns_resolver=dns_resolver)
        if endpoint is not None
        else None
    )
    if not _is_auto_enabled(og, config=config):
        return _fallback_result(reason="disabled_by_config", endpoint=None, model=None)

    user_prompt = _build_scrubbed_user_prompt(og, task, context_files)
    scrubbed_system = og.scrub_secrets_for_external_review(system) if system else ""
    eff_post_timeout, eff_probe_timeout = _compute_effective_timeouts(timeout, probe_timeout)

    base_url, resolved_model, validated_target, target_err = _resolve_target_endpoint_and_model(
        og,
        endpoint=endpoint,
        validated_explicit=validated_explicit,
        model=model,
        eff_probe_timeout=eff_probe_timeout,
        dns_resolver=dns_resolver,
        config=config,
    )
    if target_err is not None or not base_url or not resolved_model or validated_target is None:
        return target_err or _fallback_result(reason="no_local_server_online", endpoint=base_url, model=resolved_model)

    raw_body, elapsed_ms, exec_err = _execute_local_completion_request(
        og,
        base_url=base_url,
        resolved_model=resolved_model,
        validated_target=validated_target,
        user_prompt=user_prompt,
        scrubbed_system=scrubbed_system,
        max_tokens=max_tokens,
        temperature=temperature,
        eff_post_timeout=eff_post_timeout,
    )
    if exec_err is not None:
        return exec_err

    return _parse_and_record_local_completion(
        base_url=base_url,
        resolved_model=resolved_model,
        raw_body=raw_body,
        elapsed_ms=elapsed_ms,
        user_prompt=user_prompt,
    )


def _should_skip_default_ledger(ledger_path: Path | None, env_ledger: str) -> bool:
    if ledger_path is not None or env_ledger:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return os.environ.get("ASW_SKIP_TOKEN_LEDGER", "").strip().lower() in ("1", "true", "yes")


def _append_global_token_ledger(line: str) -> None:
    global_dest = Path.home() / ".gemini" / ".asw-token-usage-ledger.jsonl"
    try:
        global_dest.parent.mkdir(parents=True, exist_ok=True)
        with global_dest.open("a", encoding="utf-8") as ghandle:
            ghandle.write(line)
    except OSError:
        pass


def _compute_usage_counts(
    usage: dict[str, Any] | None, prompt_chars: int, output_chars: int
) -> tuple[int, int, bool]:
    has_exact = isinstance(usage, dict) and any(
        k in usage for k in ("prompt_tokens", "input_tokens", "completion_tokens", "output_tokens")
    )
    if has_exact and isinstance(usage, dict):
        inp = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
        out = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
        return inp, out, True
    return max(0, prompt_chars // 4), max(0, output_chars // 4), False


def _extract_cached_tokens(usage: dict[str, Any] | None) -> int:
    if not isinstance(usage, dict):
        return 0
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        return max(0, int(details.get("cached_tokens") or 0))
    for key in ("cache_read_input_tokens", "cached_tokens"):
        if usage.get(key) is not None:
            return max(0, int(usage.get(key) or 0))
    return 0


def record_token_usage(
    *,
    model: str,
    endpoint: str,
    usage: dict[str, Any] | None,
    ledger_path: Path | None = None,
    prompt_chars: int = 0,
    output_chars: int = 0,
) -> Path:
    """Append one local LLM token-usage record to repo and global ledgers."""
    import uuid

    default_dest = Path.cwd() / ".asw" / "state" / "token_usage_ledger.jsonl"
    env_ledger = os.environ.get("ASW_TOKEN_USAGE_LEDGER", "").strip()
    if _should_skip_default_ledger(ledger_path, env_ledger):
        return default_dest

    dest = ledger_path or (Path(env_ledger) if env_ledger else default_dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    inp, out, has_exact = _compute_usage_counts(usage, prompt_chars, output_chars)
    cached = _extract_cached_tokens(usage)
    entry = {
        "call_id": uuid.uuid4().hex,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "backend": "local",
        "model": str(model or "local"),
        "endpoint": str(endpoint or ""),
        "input_tokens": inp,
        "cache_read_input_tokens": cached,
        "output_tokens": out,
        "exact": bool(has_exact),
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with dest.open("a", encoding="utf-8") as handle:
        handle.write(line)
    if ledger_path is None and not env_ledger:
        _append_global_token_ledger(line)
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Model-agnostic OpenAI-compatible local Helium runner with mid-run fallback."
    )
    parser.add_argument("--probe", action="store_true", help="Probe active local Helium target with 0 payload bytes.")
    parser.add_argument("--discover", action="store_true", help="Discover all standard local LLM servers with 0 payload bytes.")
    parser.add_argument("--task", default=None, help="Task prompt string to run on local Helium model.")
    parser.add_argument("--task-file", type=Path, default=None, help="Path to UTF-8 file containing task prompt.")
    parser.add_argument("--system", default=None, help="Optional system prompt.")
    parser.add_argument(
        "--context-files",
        nargs="+",
        action="extend",
        default=None,
        help="Optional context file paths to scrub and attach to the prompt.",
    )
    parser.add_argument("--endpoint", default=None, help="Explicit loopback or local/LAN OpenAI-compatible base URL.")
    parser.add_argument("--model", default=None, help="Optional model ID override (defaults to /v1/models first entry).")
    parser.add_argument("--timeout", type=float, default=30.0, help="Request timeout in seconds (default: 30.0).")
    parser.add_argument("--max-tokens", type=int, default=2048, help="Max completion tokens (default: 2048).")
    parser.add_argument("--temperature", type=float, default=0.2, help="Sampling temperature (default: 0.2).")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args(argv)

    og = _import_omniroute_guard()
    try:
        if args.discover:
            res = discover_local_helium(timeout=min(float(args.timeout), 1.0) if args.timeout > 0 else 0.35)
            print(json.dumps(res, indent=2))
            return 0

        if args.probe:
            probe_to = min(float(args.timeout), 1.0) if args.timeout > 0 else 0.35
            res = probe_local_helium(endpoint=args.endpoint, timeout=probe_to)
            print(json.dumps(res, indent=2))
            return 0

        task_parts: list[str] = []
        if args.task_file is not None:
            if not args.task_file.is_file():
                raise FileNotFoundError(f"Task file not found: {args.task_file}")
            task_parts.append(args.task_file.read_text(encoding="utf-8", errors="replace"))
        if args.task is not None and args.task.strip():
            task_parts.append(args.task)

        combined_task = "\n\n".join(part for part in task_parts if part.strip())
        if not combined_task.strip():
            parser.print_help()
            return 1

        res = run_local_helium_task(
            combined_task,
            system=args.system,
            context_files=args.context_files,
            endpoint=args.endpoint,
            model=args.model,
            timeout=args.timeout,
            max_tokens=args.max_tokens,
            temperature=args.temperature,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        elif res["status"] == "COMPLETED_ON_LOCAL":
            print(res["content"])
        else:
            print(json.dumps(res, indent=2))
        return 0
    except (og.OmniRouteSecurityError, FileNotFoundError, ValueError) as exc:
        err_payload = {
            "ok": False,
            "status": "SECURITY_REJECTED" if isinstance(exc, og.OmniRouteSecurityError) else "ERROR",
            "error": str(exc),
        }
        print(json.dumps(err_payload, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
