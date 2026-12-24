#!/usr/bin/env python3
"""Loopback-only GPU-first / CPU-fallback HTTP daemon for local Laya System 1 inference."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

DEFAULT_LAYA_HOST = "127.0.0.1"
DEFAULT_LAYA_PORT = 8766
LAYA_SERVICE_ID = "antigravity-laya-daemon"
DEFAULT_LOCK_COOLDOWN_SEC = 30.0


def _load_sibling_decision_router():
    """Import sibling decision_router module without circular failures."""
    sibling = Path(__file__).resolve().parent / "decision_router.py"
    if sibling.is_file():
        spec = importlib.util.spec_from_file_location("_laya_daemon_decision_router", str(sibling))
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    try:
        import decision_router
        return decision_router
    except ImportError:
        return None


def _check_torch_cuda_available() -> bool:
    """Return True only if PyTorch is installed and CUDA runtime is available."""
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _configure_cpu_torch(cpu_threads: int, flush_denormal: bool) -> None:
    """Tune CPU PyTorch threading and denormal handling when available."""
    try:
        import torch
        if flush_denormal:
            torch.set_flush_denormal(True)
        if cpu_threads > 0:
            torch.set_num_threads(cpu_threads)
    except Exception:
        pass


def _device_selection_result(
    device: str,
    reason: str,
    cpu_threads: int,
    flush_denormal: bool,
    max_loaded: int = 1,
    gpu_name: object = None,
) -> dict[str, object]:
    return {
        "device": device,
        "reason": reason,
        "cpu_threads": cpu_threads,
        "flush_denormal": flush_denormal,
        "max_loaded": max_loaded,
        "gpu_name": gpu_name,
    }


def _cfg_int(cfg: dict[str, object], key: str, default: int) -> int:
    val = cfg.get(key)
    return int(val) if val is not None else default


def _query_optimal_device(cfg: dict[str, object], nvidia_smi_output: str | None) -> dict[str, object]:
    dr = _load_sibling_decision_router()
    if dr is None or not hasattr(dr, "select_optimal_device"):
        return {"device": "cpu", "reason": "decision_router_unavailable", "max_loaded": 1, "gpu_name": None}
    min_free = _cfg_int(cfg, "min_free_vram_mib", 2048)
    min_total = _cfg_int(cfg, "min_total_vram_mib", 4096)
    return dr.select_optimal_device(
        min_free_vram_mib=min_free,
        min_total_vram_mib=min_total,
        nvidia_smi_output=nvidia_smi_output,
    )


def select_laya_runtime_device(
    config: dict[str, object] | None = None,
    *,
    cuda_available: bool | None = None,
    nvidia_smi_output: str | None = None,
) -> dict[str, object]:
    """Select 'cuda' only when VRAM, compute cap, prefer_gpu, and torch CUDA all pass; else 'cpu'."""
    cfg = config or {}
    cpu_threads = _cfg_int(cfg, "cpu_threads", os.cpu_count() or 12)
    flush_denormal = bool(cfg.get("flush_denormal", True))
    if not bool(cfg.get("prefer_gpu", True)):
        return _device_selection_result("cpu", "prefer_gpu_disabled", cpu_threads, flush_denormal)

    dev_info = _query_optimal_device(cfg, nvidia_smi_output)
    gpu_name = dev_info.get("gpu_name")
    if dev_info.get("device") != "cuda":
        reason = str(dev_info.get("reason") or "insufficient_vram_or_no_gpu")
        return _device_selection_result("cpu", reason, cpu_threads, flush_denormal, gpu_name=gpu_name)

    has_cuda = _check_torch_cuda_available() if cuda_available is None else bool(cuda_available)
    if not has_cuda:
        return _device_selection_result("cpu", "torch_cuda_unavailable", cpu_threads, flush_denormal, gpu_name=gpu_name)

    reason = str(dev_info.get("reason") or "sufficient_vram")
    max_loaded = _cfg_int(dev_info, "max_loaded", 1)
    return _device_selection_result("cuda", reason, cpu_threads, flush_denormal, max_loaded=max_loaded, gpu_name=gpu_name)


def resolve_local_laya_snapshot(preferred: str = "multilingual") -> tuple[str | None, str | None]:
    """Locate cached HuggingFace Laya snapshot on disk to avoid network checks."""
    hub_dir = Path.home() / ".cache" / "huggingface" / "hub" / "models--convaiinnovations--laya" / "snapshots"
    if not hub_dir.is_dir():
        return None, None
    snaps = sorted(hub_dir.iterdir())
    if preferred == "multilingual":
        for snap in snaps:
            if (snap / "multilingual" / "model.safetensors").is_file():
                return str(snap), "multilingual"
    for snap in snaps:
        if (snap / "model.safetensors").is_file():
            return str(snap), None
    return None, None


def _default_agent_factory(model_or_path: str, *, subfolder: str | None = None, device: str = "cpu") -> object:
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    import laya
    return laya.Agent(model_or_path, subfolder=subfolder, device=device)


def load_laya_agent_with_fallback(
    config: dict[str, object] | None = None,
    *,
    agent_factory: Callable[..., object] | None = None,
    cuda_available: bool | None = None,
    nvidia_smi_output: str | None = None,
) -> tuple[str, object, str]:
    """Load Laya Agent on selected device, automatically falling back to tuned CPU on CUDA errors."""
    cfg = config or {}
    sel = select_laya_runtime_device(cfg, cuda_available=cuda_available, nvidia_smi_output=nvidia_smi_output)
    pref = str(cfg.get("preferred_checkpoint", "multilingual") or "multilingual")
    fastload = bool(cfg.get("use_local_snapshot_fastload", True))
    snap_path, sub = resolve_local_laya_snapshot(pref) if fastload else (None, None)
    model_ref = snap_path or "convaiinnovations/laya"
    factory = agent_factory or _default_agent_factory

    if sel["device"] == "cuda":
        try:
            agent = factory(model_ref, subfolder=sub, device="cuda")
            return ("cuda", agent, "cuda_loaded")
        except Exception:
            _configure_cpu_torch(int(sel["cpu_threads"]), bool(sel["flush_denormal"]))
            agent = factory(model_ref, subfolder=sub, device="cpu")
            return ("cpu", agent, "cuda_load_failed_cpu_fallback")

    _configure_cpu_torch(int(sel["cpu_threads"]), bool(sel["flush_denormal"]))
    agent = factory(model_ref, subfolder=sub, device="cpu")
    return ("cpu", agent, str(sel["reason"]))


def _read_json_body(handler: BaseHTTPRequestHandler) -> dict[str, object] | None:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        return None
    raw = handler.rfile.read(length) if length > 0 else b"{}"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _run_predict_request(state: dict[str, Any], body: dict[str, object] | None) -> tuple[int, dict[str, object]]:
    if not state.get("ready") or state.get("agent") is None:
        return (503, {"error": "laya_daemon_warming_up", "ready": False})
    if not isinstance(body, dict) or not isinstance(body.get("questions"), dict) or not body["questions"]:
        return (400, {"error": "request body must include non-empty 'questions' dict"})
    text = body.get("state", body.get("text", ""))
    questions = body["questions"]
    agent: Any = state["agent"]
    lock: threading.Lock = state["lock"]
    try:
        with lock:
            result = agent.predict(text, questions)
        out = dict(result) if isinstance(result, dict) else {"result": result}
        out["device"] = state["device"]
        return (200, out)
    except Exception as exc:
        return (500, {"error": str(exc)})


def _make_laya_handler(state: dict[str, object], server_ref: LayaDaemonServer) -> type[BaseHTTPRequestHandler]:
    class _LayaHTTPHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, object]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": LAYA_SERVICE_ID,
                        "ready": bool(state.get("ready")),
                        "device": state.get("device"),
                        "device_reason": state.get("device_reason"),
                        "checkpoint": state.get("checkpoint"),
                        "error": state.get("error"),
                        "pid": os.getpid(),
                    },
                )
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            route = self.path.split("?", 1)[0]
            if route == "/shutdown":
                self._send_json(200, {"status": "stopping", "service": LAYA_SERVICE_ID})
                threading.Thread(target=server_ref.stop, daemon=True).start()
                return
            if route == "/predict":
                status_code, payload = _run_predict_request(state, _read_json_body(self))
                self._send_json(status_code, payload)
                return
            self._send_json(404, {"error": "not_found"})

        def log_message(self, format: str, *args: object) -> None:
            if bool(state.get("verbose_http", False)):
                super().log_message(format, *args)

    return _LayaHTTPHandler


class LayaDaemonServer:
    """Loopback HTTP server hosting a single preloaded Laya Agent instance."""

    def __init__(
        self,
        host: str = DEFAULT_LAYA_HOST,
        port: int = DEFAULT_LAYA_PORT,
        config: dict[str, object] | None = None,
        agent_loader: Callable[[], tuple[str, object, str]] | None = None,
    ) -> None:
        if host != DEFAULT_LAYA_HOST:
            raise ValueError(f"LayaDaemonServer must bind strictly to {DEFAULT_LAYA_HOST}, got {host!r}")
        cfg = dict(config or {})
        self._state: dict[str, Any] = {
            "host": host,
            "port": int(port),
            "config": cfg,
            "agent_loader": agent_loader,
            "ready": False,
            "device": "cpu",
            "device_reason": "initializing",
            "checkpoint": str(cfg.get("preferred_checkpoint", "multilingual") or "multilingual"),
            "agent": None,
            "error": None,
            "lock": threading.Lock(),
            "ready_event": threading.Event(),
            "httpd": None,
            "thread": None,
            "verbose_http": False,
        }

    def _load_agent_worker(self) -> None:
        ready_ev: threading.Event = self._state["ready_event"]
        loader = self._state.get("agent_loader")
        cfg: dict[str, object] = self._state["config"]
        try:
            if callable(loader):
                dev, agent, reason = loader()
            else:
                dev, agent, reason = load_laya_agent_with_fallback(cfg)
            self._state["device"] = dev
            self._state["agent"] = agent
            self._state["device_reason"] = reason
            self._state["ready"] = True
        except Exception as exc:
            self._state["error"] = str(exc)
            self._state["device_reason"] = "load_failed"
            self._state["ready"] = False
        finally:
            ready_ev.set()

    def start(self, *, background_load: bool = True) -> int:
        """Bind loopback socket immediately and load Laya model asynchronously or inline."""
        handler_cls = _make_laya_handler(self._state, self)
        httpd = ThreadingHTTPServer((str(self._state["host"]), int(self._state["port"])), handler_cls)
        httpd.daemon_threads = True
        self._state["httpd"] = httpd
        self._state["port"] = int(httpd.server_address[1])
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="laya-http")
        self._state["thread"] = srv_thread
        srv_thread.start()
        if background_load:
            threading.Thread(target=self._load_agent_worker, daemon=True, name="laya-loader").start()
        else:
            self._load_agent_worker()
        return int(self._state["port"])

    def wait_until_ready(self, timeout_sec: float = 25.0) -> bool:
        """Wait for initial Laya model load and return True if ready."""
        ready_ev: threading.Event = self._state["ready_event"]
        ready_ev.wait(timeout=timeout_sec)
        return bool(self._state.get("ready"))

    def stop(self) -> None:
        """Shut down HTTP server cleanly and release socket."""
        httpd = self._state.get("httpd")
        self._state["httpd"] = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass


def probe_laya_health(server_url: str, timeout: float = 0.20) -> dict[str, object] | None:
    """Return parsed /health JSON only when endpoint proves LAYA_SERVICE_ID identity."""
    url = f"{server_url.rstrip('/')}/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if int(getattr(resp, "status", 0)) != 200:
                return None
            parsed = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if not isinstance(parsed, dict) or parsed.get("service") != LAYA_SERVICE_ID:
        return None
    return parsed


def _parse_loopback_host_port(server_url: str) -> tuple[str, int] | None:
    parts = urllib.parse.urlsplit(server_url)
    host = (parts.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost"):
        return None
    port = parts.port or DEFAULT_LAYA_PORT
    return (DEFAULT_LAYA_HOST, int(port))


def _cooldown_lock_active(lock_path: Path, cooldown_sec: float) -> bool:
    if not lock_path.is_file():
        return False
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    started_at = float(data.get("started_at", 0.0) or 0.0)
    return (time.time() - started_at) < cooldown_sec


def _spawn_detached_daemon(cmd: list[str], spawner: Callable[..., object] | None) -> object:
    if spawner is not None:
        return spawner(cmd)
    if os.name == "nt":
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def _wait_for_daemon_ready(server_url: str, wait_ready_sec: float) -> tuple[bool, bool, object]:
    deadline = time.monotonic() + max(0.0, wait_ready_sec)
    last_health: dict[str, object] | None = None
    while True:
        last_health = probe_laya_health(server_url, timeout=0.25)
        if last_health is not None and bool(last_health.get("ready")):
            return (True, True, last_health.get("pid"))
        if time.monotonic() >= deadline:
            return (last_health is not None, False, last_health.get("pid") if last_health else None)
        time.sleep(0.20)


def _auto_start_block_reason(
    *,
    auto_start_enabled: bool,
    allow_in_pytest: bool,
) -> str | None:
    if not auto_start_enabled:
        return "autostart_disabled_config"
    env_flag = os.environ.get("ASW_LAYA_AUTOSTART", "1").strip().lower()
    if env_flag in ("0", "false", "no", "off"):
        return "autostart_disabled_env"
    if os.environ.get("PYTEST_CURRENT_TEST") and not allow_in_pytest:
        return "suppressed_in_pytest"
    return None


def _autostart_result(
    *,
    started: bool,
    ready: bool,
    reachable: bool,
    reason: str,
    pid: object,
    server_url: str,
) -> dict[str, object]:
    return {
        "started": started,
        "ready": ready,
        "reachable": reachable,
        "reason": reason,
        "pid": pid,
        "server_url": server_url,
    }


def _handle_already_running(server_url: str, health: dict[str, object], wait_ready_sec: float) -> dict[str, object]:
    ready = bool(health.get("ready"))
    if wait_ready_sec > 0.0 and not ready:
        _, ready, _ = _wait_for_daemon_ready(server_url, wait_ready_sec)
    return _autostart_result(
        started=False, ready=ready, reachable=True, reason="already_running", pid=health.get("pid"), server_url=server_url
    )


def _record_daemon_lock(
    lock_path: Path, pid: object, host: str, port: int, server_url: str
) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps(
            {"pid": pid, "host": host, "port": port, "server_url": server_url, "started_at": time.time()},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )


def ensure_daemon_running(
    server_url: str = f"http://{DEFAULT_LAYA_HOST}:{DEFAULT_LAYA_PORT}",
    *,
    state_file: Path | None = None,
    script_path: Path | None = None,
    allow_in_pytest: bool = False,
    spawner: Callable[..., object] | None = None,
    wait_ready_sec: float = 0.0,
    cooldown_sec: float = DEFAULT_LOCK_COOLDOWN_SEC,
    auto_start_enabled: bool = True,
) -> dict[str, object]:
    """Start detached single-instance Laya daemon once if offline and guards allow."""
    block_reason = _auto_start_block_reason(
        auto_start_enabled=auto_start_enabled, allow_in_pytest=allow_in_pytest
    )
    if block_reason is not None:
        return _autostart_result(
            started=False, ready=False, reachable=False, reason=block_reason, pid=None, server_url=server_url
        )

    health = probe_laya_health(server_url, timeout=0.20)
    if health is not None:
        return _handle_already_running(server_url, health, wait_ready_sec)

    hp = _parse_loopback_host_port(server_url)
    if hp is None:
        return _autostart_result(
            started=False, ready=False, reachable=False, reason="non_loopback_url_rejected", pid=None, server_url=server_url
        )

    lock_path = state_file or (Path.home() / ".gemini" / ".asw-laya-daemon.json")
    if _cooldown_lock_active(lock_path, cooldown_sec):
        return _autostart_result(
            started=False, ready=False, reachable=False, reason="cooldown_active", pid=None, server_url=server_url
        )

    daemon_script = script_path or Path(__file__).resolve()
    if not daemon_script.is_file():
        return _autostart_result(
            started=False, ready=False, reachable=False, reason="daemon_script_missing", pid=None, server_url=server_url
        )

    host, port = hp
    proc = _spawn_detached_daemon([sys.executable, str(daemon_script), "--host", host, "--port", str(port)], spawner)
    pid = getattr(proc, "pid", None)
    _record_daemon_lock(lock_path, pid, host, port, server_url)
    reachable, ready = _wait_for_daemon_ready(server_url, wait_ready_sec)[:2] if wait_ready_sec > 0.0 else (False, False)
    return _autostart_result(
        started=True, ready=ready, reachable=reachable, reason="spawned", pid=pid, server_url=server_url
    )


def _load_cli_decision_config() -> dict[str, object]:
    dr = _load_sibling_decision_router()
    if dr is not None and hasattr(dr, "load_decision_config"):
        cfg = dr.load_decision_config()
        if isinstance(cfg, dict):
            return cfg
    return {"prefer_gpu": True, "cpu_threads": 12, "flush_denormal": True, "preferred_checkpoint": "multilingual"}


def _serve_forever_cli(host: str, port: int, config: dict[str, object]) -> int:
    srv = LayaDaemonServer(host=host, port=port, config=config)
    srv.start(background_load=True)
    try:
        while srv._state.get("httpd") is not None:
            time.sleep(0.5)
    except KeyboardInterrupt:
        srv.stop()
    return 0


def _resolve_cli_target(host: str, port: int, server_url: str) -> tuple[str, str, int] | None:
    raw_url = server_url.strip()
    if not raw_url:
        return (f"http://{host}:{port}", host, int(port))
    parsed = urllib.parse.urlparse(raw_url)
    scheme = (parsed.scheme or "").lower()
    parsed_host = (parsed.hostname or "").strip().lower()
    try:
        parsed_port = parsed.port
    except ValueError:
        return None
    if scheme not in ("http", "https") or parsed_host not in ("127.0.0.1", "localhost"):
        return None
    resolved_port = int(parsed_port or DEFAULT_LAYA_PORT)
    return (f"{scheme}://{parsed_host}:{resolved_port}", DEFAULT_LAYA_HOST, resolved_port)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity Laya System 1 HTTP Daemon")
    parser.add_argument("--host", default=DEFAULT_LAYA_HOST, help="Loopback bind address (127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_LAYA_PORT, help="Loopback TCP port (default 8766)")
    parser.add_argument("--server-url", default="", help="Full loopback URL (overrides --host/--port)")
    parser.add_argument("--device", choices=["auto", "cpu", "cuda"], default="auto", help="Device selection override")
    parser.add_argument("--ensure-running", action="store_true", help="Ensure detached daemon is running on loopback")
    parser.add_argument("--wait-ready", type=float, default=0.0, help="Wait up to N seconds for daemon readiness")
    parser.add_argument("--shutdown", action="store_true", help="Send POST /shutdown to active daemon")
    args = parser.parse_args(argv)

    target = _resolve_cli_target(args.host, args.port, args.server_url)
    if target is None:
        print(json.dumps({"error": "non_loopback_url_rejected", "server_url": args.server_url}))
        return 1
    url, host, port = target
    if args.shutdown:
        req = urllib.request.Request(f"{url}/shutdown", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                print(resp.read().decode("utf-8"))
                return 0
        except Exception as exc:
            print(json.dumps({"error": str(exc)}))
            return 1

    if args.ensure_running:
        res = ensure_daemon_running(url, allow_in_pytest=False, wait_ready_sec=args.wait_ready)
        print(json.dumps(res, indent=2))
        return 0 if (res.get("ready") or res.get("started") or res.get("reachable")) else 1

    cfg = _load_cli_decision_config()
    if args.device == "cpu":
        cfg["prefer_gpu"] = False
    elif args.device == "cuda":
        cfg["prefer_gpu"] = True
    return _serve_forever_cli(host, port, cfg)


if __name__ == "__main__":
    sys.exit(main())
