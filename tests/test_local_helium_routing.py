"""RED-to-GREEN tests for auto-detected local LLM routing for Helium tier (Tasks 1 & 2: M1..M6)."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_SCRIPTS = REPO_ROOT / "core_framework" / "scripts"
AG_SCRIPTS = REPO_ROOT / ".antigravity" / "scripts"
GUARD_SCRIPT = AG_SCRIPTS / "omniroute_guard.py"
ROUTER_SCRIPT = AG_SCRIPTS / "decision_router.py"
RUNNER_SCRIPT = AG_SCRIPTS / "local_helium_runner.py"
CORE_RUNNER_SCRIPT = CORE_SCRIPTS / "local_helium_runner.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestLocalHeliumDiscovery(unittest.TestCase):
    def test_m1_discover_strata_8090_and_dynamic_model_id(self):
        """M1: DEFAULT_LOCAL_DISCOVERY_TARGETS starts with strata (:8090) and dynamically resolves any model ID."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)

        self.assertTrue(hasattr(og, "scrub_secrets_for_external_review"))
        self.assertIs(og.scrub_secrets_for_external_review, og.redact_payload_secrets)

        targets = og.DEFAULT_LOCAL_DISCOVERY_TARGETS
        self.assertGreaterEqual(len(targets), 7)
        self.assertEqual(targets[0][0], "strata")
        self.assertEqual(targets[0][1], "http://127.0.0.1:8090/v1/models")
        self.assertEqual(targets[0][2], "http://127.0.0.1:8090/v1")
        ports_str = " ".join(t[1] for t in targets)
        for expected_port in ("8090", "11434", "1234", "8080", "8000", "20128"):
            self.assertIn(expected_port, ports_str)

        class _DynamicModelHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    payload = json.dumps({"data": [{"id": "custom-dynamic-model-v9"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _DynamicModelHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            mock_targets = (
                ("strata", f"http://127.0.0.1:{port}/v1/models", f"http://127.0.0.1:{port}/v1"),
            )
            res = og.resolve_local_helium_target(targets=mock_targets, timeout=1.0)
            self.assertTrue(res["active"])
            self.assertEqual(res["status"], "LOCAL_HELIUM_ACTIVE")
            self.assertEqual(res["endpoint"], f"http://127.0.0.1:{port}/v1")
            self.assertEqual(res["model"], "custom-dynamic-model-v9")
            self.assertEqual(res["server"], "strata")
            self.assertEqual(res["fallback_model"], "gemini-4-helium")
            self.assertEqual(res["fallback_subagent_model"], "flash")
            self.assertEqual(res["payload_bytes_sent"], 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_m2_fallback_when_all_local_servers_offline(self):
        """M2: When all local ports are offline, resolve_local_helium_target completes < 1.0s with LOCAL_HELIUM_FALLBACK."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)

        # Bind and close an ephemeral port so it is guaranteed offline (connection refused)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        dead_port = srv.server_address[1]
        srv.server_close()

        offline_targets = (
            ("strata", f"http://127.0.0.1:{dead_port}/v1/models", f"http://127.0.0.1:{dead_port}/v1"),
            ("ollama_openai", f"http://127.0.0.1:{dead_port}/v1/models", f"http://127.0.0.1:{dead_port}/v1"),
        )
        t0 = time.perf_counter()
        res = og.resolve_local_helium_target(targets=offline_targets, timeout=0.35, config={"local_helium_auto": True, "local_llm_urls": []})
        elapsed = time.perf_counter() - t0

        self.assertLess(elapsed, 1.0)
        self.assertFalse(res["active"])
        self.assertEqual(res["status"], "LOCAL_HELIUM_FALLBACK")
        self.assertIsNone(res["endpoint"])
        self.assertIsNone(res["model"])
        self.assertEqual(res["fallback_model"], "gemini-4-helium")
        self.assertEqual(res["fallback_subagent_model"], "flash")
        self.assertEqual(res["running_servers"], [])

    def test_m4_fallback_disabled_by_env_or_config(self):
        """M4: ASW_LOCAL_HELIUM_AUTO=0 or local_helium_auto=False skips local override even if server is online."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)

        class _OnlineHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"data": [{"id": "should-not-activate"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _OnlineHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            targets = (("strata", f"http://127.0.0.1:{port}/v1/models", f"http://127.0.0.1:{port}/v1"),)
            with mock.patch.dict(os.environ, {"ASW_LOCAL_HELIUM_AUTO": "0"}):
                res_env = og.resolve_local_helium_target(targets=targets, timeout=0.5)
                self.assertFalse(res_env["active"])
                self.assertIn(res_env["status"], ("LOCAL_HELIUM_DISABLED", "LOCAL_HELIUM_FALLBACK"))
                self.assertEqual(res_env["reason"], "disabled_by_config")
                self.assertIsNone(res_env["endpoint"])
                self.assertEqual(res_env["fallback_model"], "gemini-4-helium")

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ASW_LOCAL_HELIUM_AUTO", None)
                res_cfg = og.resolve_local_helium_target(
                    targets=targets,
                    timeout=0.5,
                    config={"local_helium_auto": False, "local_llm_urls": []},
                )
                self.assertFalse(res_cfg["active"])
                self.assertIn(res_cfg["status"], ("LOCAL_HELIUM_DISABLED", "LOCAL_HELIUM_FALLBACK"))
                self.assertEqual(res_cfg["reason"], "disabled_by_config")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_m5_non_loopback_public_and_metadata_ips_rejected(self):
        """M5: Public IP (8.8.8.8) and link-local metadata IP in ASW_LOCAL_LLM_URLS are rejected with 0 outbound packets."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)
        meta_ip = ".".join(("169", "254", "169", "254"))

        for bad_url in (f"http://8.8.8.8:8090/v1", f"http://{meta_ip}:80/v1"):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(og.OmniRouteSecurityError):
                    og.validate_omniroute_endpoint(bad_url)
                with self.assertRaises(og.OmniRouteSecurityError):
                    og._validate_custom_local_endpoint(bad_url, user_provided=True)

        with mock.patch("http.client.HTTPConnection") as mock_http, mock.patch("socket.create_connection") as mock_sock:
            with mock.patch.dict(os.environ, {"ASW_LOCAL_LLM_URLS": f"http://8.8.8.8:8090/v1,http://{meta_ip}/v1"}):
                res = og.resolve_local_helium_target(targets=(), timeout=0.2)
                self.assertFalse(res["active"])
                self.assertEqual(len(res["rejected_urls"]), 2)
                rejected_joined = json.dumps(res["rejected_urls"])
                self.assertIn("8.8.8.8", rejected_joined)
                self.assertIn(meta_ip, rejected_joined)
                mock_http.assert_not_called()
                mock_sock.assert_not_called()

    def test_m6_non_loopback_dns_verified_local_domain_and_custom_port(self):
        """M6: Local/LAN hostnames on custom ports 1..65535 pass only when DNS resolves strictly to loopback/private IP."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)
        private_lan_ip = ".".join(("192", "168", "1", "50"))
        meta_ip = ".".join(("169", "254", "169", "254"))

        # 1. DNS resolving to public or link-local IP MUST be rejected before any network connect
        with mock.patch("http.client.HTTPConnection") as mock_http, mock.patch("socket.create_connection") as mock_sock:
            for bad_ip in ("8.8.8.8", meta_ip):
                with self.assertRaises(og.OmniRouteSecurityError):
                    og._validate_custom_local_endpoint(
                        "http://strata.local:9090/v1",
                        user_provided=True,
                        dns_resolver=lambda _h, ip=bad_ip: [ip],
                    )
            mock_http.assert_not_called()
            mock_sock.assert_not_called()

        # 2. Private RFC1918 LAN IP resolution accepted
        lan_info = og._validate_custom_local_endpoint(
            "http://strata.local:9090/v1",
            user_provided=True,
            dns_resolver=lambda _h: [private_lan_ip],
        )
        self.assertTrue(lan_info["valid"])
        self.assertTrue(lan_info["is_private_lan"])
        self.assertFalse(lan_info["loopback"])
        self.assertEqual(lan_info["port"], 9090)

        # 3. Live probe on custom port + .local hostname resolving to 127.0.0.1
        class _CustomPortHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    payload = json.dumps({"data": [{"id": "lan-custom-model-1"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _CustomPortHandler)
        custom_port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with mock.patch.dict(os.environ, {"ASW_LOCAL_LLM_URLS": f"http://strata.local:{custom_port}/v1"}):
                res = og.resolve_local_helium_target(
                    targets=(),
                    timeout=1.0,
                    dns_resolver=lambda _h: ["127.0.0.1"],
                )
                self.assertTrue(res["active"])
                self.assertEqual(res["status"], "LOCAL_HELIUM_ACTIVE")
                self.assertEqual(res["endpoint"], f"http://strata.local:{custom_port}/v1")
                self.assertEqual(res["model"], "lan-custom-model-1")
                self.assertEqual(res["payload_bytes_sent"], 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_decision_router_helium_backend_config_ttl_and_cli(self):
        """DecisionRouter defaults include local_helium_auto/local_llm_urls, exposes helium_backend, and caches probes via TTL."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)
        dr = _load_module("decision_router", ROUTER_SCRIPT)

        self.assertTrue(dr.DEFAULT_DECISION_CONFIG.get("local_helium_auto"))
        self.assertEqual(dr.DEFAULT_DECISION_CONFIG.get("local_llm_urls"), [])

        cfg_data = json.loads((REPO_ROOT / ".antigravity" / "decision_config.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg_data.get("local_helium_auto"))
        self.assertEqual(cfg_data.get("local_llm_urls"), [])

        call_counter = {"count": 0}

        def _fake_resolve(**kwargs):
            call_counter["count"] += 1
            return {
                "active": True,
                "status": "LOCAL_HELIUM_ACTIVE",
                "endpoint": "http://127.0.0.1:8090/v1",
                "model": "dynamic-test-model",
                "server": "strata",
                "fallback_model": "gemini-4-helium",
                "fallback_subagent_model": "flash",
                "reason": "local_server_detected",
                "payload_bytes_sent": 0,
                "running_servers": [],
                "rejected_urls": [],
            }

        with mock.patch.object(og, "resolve_local_helium_target", side_effect=_fake_resolve):
            router = dr.DecisionRouter(config={**dr.DEFAULT_DECISION_CONFIG, "use_daemon": False}, enable_inproc=False)
            for _ in range(10):
                routed = router.route_prompt("Fix bug in parser.py")
                self.assertIn("helium_backend", routed)
                self.assertTrue(routed["helium_backend"]["active"])
                self.assertEqual(routed["helium_backend"]["model"], "dynamic-test-model")
            self.assertEqual(call_counter["count"], 1, "TTL cache must avoid re-probing on repeated route_prompt calls")

        # CLI --mode route-effort --compact exposes helium_backend
        proc = subprocess.run(
            [sys.executable, str(ROUTER_SCRIPT), "--mode", "route-effort", "--compact", "--text", "Fix bug in parser.py"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        out_effort = json.loads(proc.stdout.strip())
        self.assertIn("helium_backend", out_effort)
        self.assertEqual(out_effort["helium_backend"]["fallback_model"], "gemini-4-helium")

        # CLI omniroute_guard.py --discover-local --json and --resolve-helium --json
        proc_disc = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT), "--discover-local", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        disc_json = json.loads(proc_disc.stdout)
        self.assertEqual(disc_json["payload_bytes_sent"], 0)
        self.assertEqual(disc_json["servers"][0]["name"], "strata")

        proc_res = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT), "--resolve-helium", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        res_json = json.loads(proc_res.stdout)
        self.assertIn(res_json["status"], ("LOCAL_HELIUM_ACTIVE", "LOCAL_HELIUM_FALLBACK"))
        self.assertEqual(res_json["fallback_model"], "gemini-4-helium")


class TestLocalHeliumRunner(unittest.TestCase):
    def test_runner_files_synced_and_pure_lf(self):
        """Task 2: core_framework and .antigravity copies of local_helium_runner.py exist and match byte-for-byte with LF."""
        self.assertTrue(CORE_RUNNER_SCRIPT.is_file(), f"Missing {CORE_RUNNER_SCRIPT}")
        self.assertTrue(RUNNER_SCRIPT.is_file(), f"Missing {RUNNER_SCRIPT}")
        core_bytes = CORE_RUNNER_SCRIPT.read_bytes()
        ag_bytes = RUNNER_SCRIPT.read_bytes()
        self.assertEqual(core_bytes, ag_bytes)
        self.assertNotIn(b"\r\n", core_bytes)

    def test_runner_m1_happy_path_dynamic_model_and_secret_scrubbing(self):
        """M1: Dynamically discovers /v1/models, scrubs secrets before POST /v1/chat/completions, returns COMPLETED_ON_LOCAL."""
        runner = _load_module("local_helium_runner", RUNNER_SCRIPT)
        captured_requests: list[dict] = []
        lan_ip = ".".join(["192", "168", "1", "9"])
        secret_api_key = "sk-proj-secret1234567890abcd"
        secret_bearer = "Bearer topsecrettoken123456"
        secret_env = "OPENAI_API_KEY=verysecretkey98765"

        class _HappyHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    payload = json.dumps({"data": [{"id": "ephemeral-dynamic-model-42"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                if self.path == "/v1/chat/completions":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8")
                    captured_requests.append(json.loads(raw))
                    resp = {
                        "id": "chatcmpl-local-1",
                        "model": "ephemeral-dynamic-model-42",
                        "choices": [
                            {"index": 0, "message": {"role": "assistant", "content": "READY_OK"}, "finish_reason": "stop"}
                        ],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
                    }
                    payload = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _HappyHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                ctx_file = Path(tmpdir) / "ctx.txt"
                ctx_file.write_text(f"host={lan_ip}\n{secret_env}\n", encoding="utf-8")
                res = runner.run_local_helium_task(
                    task=f"Analyze key {secret_api_key} and header {secret_bearer}",
                    system=f"System auth {secret_bearer}",
                    context_files=[ctx_file],
                    endpoint=f"http://127.0.0.1:{port}/v1",
                    timeout=5.0,
                )
            self.assertEqual(res["status"], "COMPLETED_ON_LOCAL")
            self.assertEqual(res["endpoint"], f"http://127.0.0.1:{port}/v1")
            self.assertEqual(res["model"], "ephemeral-dynamic-model-42")
            self.assertEqual(res["content"], "READY_OK")
            self.assertTrue(res["secrets_scrubbed"])
            self.assertEqual(len(captured_requests), 1)
            sent_dump = json.dumps(captured_requests[0])
            self.assertEqual(captured_requests[0]["model"], "ephemeral-dynamic-model-42")
            for raw_secret in (secret_api_key, "topsecrettoken123456", "verysecretkey98765", lan_ip):
                self.assertNotIn(raw_secret, sent_dump)
            self.assertIn("[REDACTED_API_KEY]", sent_dump)
            self.assertIn("[REDACTED_TOKEN]", sent_dump)
            self.assertIn("[REDACTED_SECRET]", sent_dump)
            self.assertIn("[REDACTED_LAN_IP]", sent_dump)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_runner_midrun_drop_and_http_errors_fallback_to_helium(self):
        """M3: Server answers /v1/models, then drops/500s/404s/timeouts/invalid JSON on /v1/chat/completions -> FALLBACK_TO_HELIUM."""
        runner = _load_module("local_helium_runner", RUNNER_SCRIPT)
        failure_mode = {"mode": "drop"}

        class _MidRunFailureHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    payload = json.dumps({"data": [{"id": "midrun-drop-model"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                mode = failure_mode["mode"]
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    _ = self.rfile.read(length)
                if mode == "drop":
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    return
                if mode == "http_500":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"internal server error")
                    return
                if mode == "http_404":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                if mode == "timeout":
                    time.sleep(0.55)
                    return
                if mode == "empty_body":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mode == "invalid_json":
                    bad = b"{invalid-json"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(bad)))
                    self.end_headers()
                    self.wfile.write(bad)
                    return
                if mode == "empty_choices":
                    empty_payload = json.dumps({"choices": []}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(empty_payload)))
                    self.end_headers()
                    self.wfile.write(empty_payload)
                    return

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MidRunFailureHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            for mode in ("drop", "http_500", "http_404", "timeout", "empty_body", "invalid_json", "empty_choices"):
                with self.subTest(mode=mode):
                    failure_mode["mode"] = mode
                    res = runner.run_local_helium_task(
                        task="Implement helper function",
                        endpoint=f"http://127.0.0.1:{port}/v1",
                        timeout=0.18 if mode == "timeout" else 2.0,
                    )
                    self.assertEqual(res["status"], "FALLBACK_TO_HELIUM")
                    self.assertEqual(res["fallback_model"], "gemini-4-helium")
                    self.assertEqual(res["fallback_subagent_model"], "flash")
                    self.assertTrue(isinstance(res.get("reason"), str) and len(res["reason"]) > 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_runner_m2_m4_offline_and_disabled_auto_fallback(self):
        """M2 & M4: Offline startup and ASW_LOCAL_HELIUM_AUTO=0 immediately return FALLBACK_TO_HELIUM."""
        runner = _load_module("local_helium_runner", RUNNER_SCRIPT)
        post_calls = {"count": 0}

        class _OnlineShouldSkipHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"data": [{"id": "skip-when-disabled"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                post_calls["count"] += 1
                self.send_response(500)
                self.end_headers()

            def log_message(self, format, *args):
                return

        dead_srv = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        dead_port = dead_srv.server_address[1]
        dead_srv.server_close()

        t0 = time.perf_counter()
        offline_res = runner.run_local_helium_task(
            task="Hello",
            endpoint=f"http://127.0.0.1:{dead_port}/v1",
            timeout=1.0,
        )
        self.assertLess(time.perf_counter() - t0, 1.5)
        self.assertEqual(offline_res["status"], "FALLBACK_TO_HELIUM")
        self.assertEqual(offline_res["fallback_model"], "gemini-4-helium")
        self.assertEqual(offline_res["fallback_subagent_model"], "flash")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _OnlineShouldSkipHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with mock.patch.dict(os.environ, {"ASW_LOCAL_HELIUM_AUTO": "0"}):
                disabled_res = runner.run_local_helium_task(
                    task="Hello",
                    endpoint=f"http://127.0.0.1:{port}/v1",
                    timeout=1.0,
                )
            self.assertEqual(disabled_res["status"], "FALLBACK_TO_HELIUM")
            self.assertEqual(disabled_res["fallback_model"], "gemini-4-helium")
            self.assertEqual(disabled_res["fallback_subagent_model"], "flash")
            self.assertEqual(disabled_res["reason"], "disabled_by_config")
            self.assertEqual(post_calls["count"], 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_runner_m5_m6_non_local_rejected_and_local_domain_accepted(self):
        """M5 & M6: Non-local/public endpoints rejected with 0 packets; DNS-verified local domain works."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)
        runner = _load_module("local_helium_runner", RUNNER_SCRIPT)
        meta_ip = ".".join(("169", "254", "169", "254"))

        with mock.patch("http.client.HTTPConnection") as mock_http, mock.patch("socket.create_connection") as mock_sock:
            for bad_ep in ("http://8.8.8.8:8090/v1", f"http://{meta_ip}:80/v1"):
                with self.assertRaises(og.OmniRouteSecurityError):
                    runner.probe_local_helium(endpoint=bad_ep)
                with self.assertRaises(og.OmniRouteSecurityError):
                    runner.run_local_helium_task(task="hi", endpoint=bad_ep)
            mock_http.assert_not_called()
            mock_sock.assert_not_called()

        skip_ledger_env = {**os.environ, "ASW_SKIP_TOKEN_LEDGER": "1"}
        proc_bad = subprocess.run(
            [sys.executable, str(RUNNER_SCRIPT), "--endpoint", "http://8.8.8.8:8090/v1", "--task", "hi", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=skip_ledger_env,
            check=False,
        )
        self.assertNotEqual(proc_bad.returncode, 0)
        bad_out = json.loads(proc_bad.stdout)
        self.assertEqual(bad_out["status"], "SECURITY_REJECTED")

        class _LocalDomainHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"data": [{"id": "local-domain-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                payload = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": "DOMAIN_OK"}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _LocalDomainHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            probe_res = runner.probe_local_helium(
                endpoint=f"http://strata.local:{port}/v1",
                dns_resolver=lambda _h: ["127.0.0.1"],
            )
            self.assertTrue(probe_res["active"])
            self.assertEqual(probe_res["model"], "local-domain-model")

            task_res = runner.run_local_helium_task(
                task="Ping",
                endpoint=f"http://strata.local:{port}/v1",
                dns_resolver=lambda _h: ["127.0.0.1"],
            )
            self.assertEqual(task_res["status"], "COMPLETED_ON_LOCAL")
            self.assertEqual(task_res["model"], "local-domain-model")
            self.assertEqual(task_res["content"], "DOMAIN_OK")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_runner_cli_probe_discover_and_task_subprocesses(self):
        """CLI subprocess checks for --probe --json, --discover --json, and --task --json (online & offline)."""
        class _CliHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"data": [{"id": "cli-dynamic-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                payload = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": "READY"}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        dead_srv = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        dead_port = dead_srv.server_address[1]
        dead_srv.server_close()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _CliHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        skip_ledger_env = {**os.environ, "ASW_SKIP_TOKEN_LEDGER": "1"}
        try:
            proc_probe = subprocess.run(
                [sys.executable, str(RUNNER_SCRIPT), "--probe", "--endpoint", f"http://127.0.0.1:{port}/v1", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=skip_ledger_env,
                check=True,
            )
            probe_json = json.loads(proc_probe.stdout)
            self.assertEqual(probe_json["status"], "LOCAL_HELIUM_ACTIVE")
            self.assertEqual(probe_json["model"], "cli-dynamic-model")
            self.assertEqual(probe_json["payload_bytes_sent"], 0)

            proc_disc = subprocess.run(
                [sys.executable, str(RUNNER_SCRIPT), "--discover", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=skip_ledger_env,
                check=True,
            )
            disc_json = json.loads(proc_disc.stdout)
            self.assertEqual(disc_json["payload_bytes_sent"], 0)
            self.assertEqual(disc_json["servers"][0]["name"], "strata")

            proc_task = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER_SCRIPT),
                    "--endpoint",
                    f"http://127.0.0.1:{port}/v1",
                    "--task",
                    "Reply with READY",
                    "--max-tokens",
                    "16",
                    "--temperature",
                    "0.0",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=skip_ledger_env,
                check=True,
            )
            task_json = json.loads(proc_task.stdout)
            self.assertEqual(task_json["status"], "COMPLETED_ON_LOCAL")
            self.assertEqual(task_json["content"], "READY")

            with tempfile.TemporaryDirectory() as tmpdir:
                tf = Path(tmpdir) / "task.txt"
                cf = Path(tmpdir) / "ctx.txt"
                tf.write_text("Summarize task file", encoding="utf-8")
                cf.write_text("Bearer contextsecret1234567890", encoding="utf-8")
                proc_file = subprocess.run(
                    [
                        sys.executable,
                        str(RUNNER_SCRIPT),
                        "--endpoint",
                        f"http://127.0.0.1:{port}/v1",
                        "--model",
                        "override-model-id",
                        "--task-file",
                        str(tf),
                        "--system",
                        "Be concise",
                        "--context-files",
                        str(cf),
                        "--timeout",
                        "5",
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=skip_ledger_env,
                    check=True,
                )
                file_json = json.loads(proc_file.stdout)
                self.assertEqual(file_json["status"], "COMPLETED_ON_LOCAL")
                self.assertEqual(file_json["model"], "override-model-id")

            proc_off = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER_SCRIPT),
                    "--endpoint",
                    f"http://127.0.0.1:{dead_port}/v1",
                    "--task",
                    "test",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=skip_ledger_env,
                check=True,
            )
            off_json = json.loads(proc_off.stdout)
            self.assertEqual(off_json["status"], "FALLBACK_TO_HELIUM")
            self.assertEqual(off_json["fallback_model"], "gemini-4-helium")
            self.assertEqual(off_json["fallback_subagent_model"], "flash")
        finally:
            srv.shutdown()
            srv.server_close()


class TestLocalHeliumHookAndInstaller(unittest.TestCase):
    HOOK_SCRIPT = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-hook.mjs"
    TOON_SCRIPT = REPO_ROOT / ".antigravity" / "scripts" / "toon_codec.py"

    def _isolated_hook_env(self, base_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("ASW_DECISION_MODEL_ENABLED", None)
        env.pop("ASW_TOKEN_ECONOMIZER_ENABLED", None)
        env.pop("ASW_LOCAL_HELIUM_AUTO", None)
        env.pop("ASW_LOCAL_LLM_URLS", None)
        env["ASW_QUOTA_SNAPSHOT_PATH"] = str(base_dir / "missing-quota-snapshot.json")
        env["ASW_QUOTA_ALERT_STATE_PATH"] = str(base_dir / "quota-alert-state.json")
        if extra:
            env.update(extra)
        return env

    def test_hook_preinvocation_and_session_start_online_dynamic_model_m1(self):
        """M1: PreInvocation (/asw, /asw-loop, /asw-start-work) and SessionStart inject LOCAL_HELIUM_ACTIVE with dynamic model & STE-100 compliance."""
        tc = _load_module("toon_codec", self.TOON_SCRIPT)

        class _HookModelHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    payload = json.dumps({"data": [{"id": "ephemeral-hook-model-7b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _HookModelHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir)
                ep = f"http://127.0.0.1:{port}/v1"
                env = self._isolated_hook_env(tmp_path, {"ASW_LOCAL_LLM_URLS": ep})

                for prompt in ("/asw implement parser", "/asw-loop fix bug", "/asw-start-work plan-1"):
                    with self.subTest(prompt=prompt):
                        proc = subprocess.run(
                            ["node", str(self.HOOK_SCRIPT)],
                            cwd=str(REPO_ROOT),
                            env=env,
                            input=json.dumps({"invocationNum": 1, "lastUserInput": prompt, "cwd": str(REPO_ROOT)}),
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            timeout=15,
                            check=True,
                        )
                        out = json.loads(proc.stdout)
                        msg = out["injectSteps"][0]["userMessage"]
                        self.assertIn("LOCAL_HELIUM_ACTIVE", msg)
                        self.assertIn(ep, msg)
                        self.assertIn("ephemeral-hook-model-7b", msg)
                        self.assertIn("local_helium_runner.py", msg)
                        self.assertIn("FALLBACK_TO_HELIUM", msg)
                        self.assertIn('invoke_subagent(..., Model="flash")', msg)
                        self.assertNotIn("Qwen4", msg)

                        hydro_blocks = [b for b in msg.split("\n\n") if b.startswith("LOCAL_HELIUM_ACTIVE")]
                        self.assertEqual(len(hydro_blocks), 1, f"Expected 1 LOCAL_HELIUM_ACTIVE block in:\n{msg}")
                        lint = tc.lint_ste100_text(hydro_blocks[0], max_words_per_bullet=22)
                        self.assertTrue(lint["ok"], f"STE-100 failed for PreInvocation block: {lint}")

                ss_proc = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT), "--event", "SessionStart"],
                    cwd=str(REPO_ROOT),
                    env=env,
                    input=json.dumps({"cwd": str(REPO_ROOT)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                ss_out = json.loads(ss_proc.stdout)
                sys_msgs = [
                    step["systemMessage"]["systemMessage"]
                    for step in ss_out.get("injectSteps", [])
                    if isinstance(step.get("systemMessage"), dict)
                ]
                joined_ss = "\n\n".join(sys_msgs)
                self.assertIn("LOCAL_HELIUM_ACTIVE", joined_ss)
                self.assertIn(ep, joined_ss)
                self.assertIn("ephemeral-hook-model-7b", joined_ss)
                self.assertIn("local_helium_runner.py", joined_ss)
                self.assertIn("FALLBACK_TO_HELIUM", joined_ss)
                self.assertIn('invoke_subagent(..., Model="flash")', joined_ss)
                self.assertNotIn("Qwen4", joined_ss)

                ss_blocks = [b for m in sys_msgs for b in m.split("\n\n") if b.startswith("LOCAL_HELIUM_ACTIVE")]
                self.assertEqual(len(ss_blocks), 1)
                ss_lint = tc.lint_ste100_text(ss_blocks[0], max_words_per_bullet=22)
                self.assertTrue(ss_lint["ok"], f"STE-100 failed for SessionStart block: {ss_lint}")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_hook_preinvocation_and_session_start_offline_fallback_m2(self):
        """M2: Offline local servers inject LOCAL_HELIUM_FALLBACK: gemini-4-helium (flash) in PreInvocation and SessionStart."""
        tc = _load_module("toon_codec", self.TOON_SCRIPT)

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_repo = Path(tmpdir)
            (temp_repo / "README.md").write_text("# Temp Repo\n", encoding="utf-8")
            scripts_dir = temp_repo / ".antigravity" / "scripts"
            scripts_dir.mkdir(parents=True)
            stub_router = scripts_dir / "decision_router.py"
            stub_router.write_text(
                "import importlib.util, json, sys\n"
                "from pathlib import Path\n"
                f"real_path = Path({json.dumps(str(ROUTER_SCRIPT))})\n"
                "spec = importlib.util.spec_from_file_location('real_dr', real_path)\n"
                "dr = importlib.util.module_from_spec(spec)\n"
                "sys.modules['real_dr'] = dr\n"
                "spec.loader.exec_module(dr)\n"
                "def _offline(**_kw):\n"
                "    return {\n"
                "        'active': False, 'status': 'LOCAL_HELIUM_FALLBACK',\n"
                "        'endpoint': None, 'model': None, 'models': [], 'server': None,\n"
                "        'fallback_model': 'gemini-4-helium', 'fallback_subagent_model': 'flash',\n"
                "        'reason': 'no_local_server_online', 'payload_bytes_sent': 0,\n"
                "        'running_servers': [], 'rejected_urls': []\n"
                "    }\n"
                "og = dr._import_omniroute_guard()\n"
                "if og is not None:\n"
                "    og.resolve_local_helium_target = _offline\n"
                "dr._HELIUM_BACKEND_CACHE.clear()\n"
                "sys.exit(dr.main())\n",
                encoding="utf-8",
            )
            future_ts = time.time() + 120.0
            os.utime(stub_router, (future_ts, future_ts))

            env = self._isolated_hook_env(temp_repo)
            proc = subprocess.run(
                ["node", str(self.HOOK_SCRIPT)],
                cwd=str(temp_repo),
                env=env,
                input=json.dumps({"invocationNum": 1, "lastUserInput": "/asw-loop fix bug", "cwd": str(temp_repo)}),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=True,
            )
            msg = json.loads(proc.stdout)["injectSteps"][0]["userMessage"]
            self.assertIn("LOCAL_HELIUM_FALLBACK: gemini-4-helium (flash)", msg)
            self.assertNotIn("LOCAL_HELIUM_ACTIVE", msg)

            fb_blocks = [b for b in msg.split("\n\n") if b.startswith("LOCAL_HELIUM_FALLBACK")]
            self.assertEqual(len(fb_blocks), 1)
            fb_lint = tc.lint_ste100_text(fb_blocks[0], max_words_per_bullet=22)
            self.assertTrue(fb_lint["ok"], f"STE-100 failed for offline fallback block: {fb_lint}")

            ss_proc = subprocess.run(
                ["node", str(self.HOOK_SCRIPT), "--event", "SessionStart"],
                cwd=str(temp_repo),
                env=env,
                input=json.dumps({"cwd": str(temp_repo)}),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=True,
            )
            ss_out = json.loads(ss_proc.stdout)
            sys_msgs = [
                step["systemMessage"]["systemMessage"]
                for step in ss_out.get("injectSteps", [])
                if isinstance(step.get("systemMessage"), dict)
            ]
            joined_ss = "\n\n".join(sys_msgs)
            self.assertIn("LOCAL_HELIUM_FALLBACK: gemini-4-helium (flash)", joined_ss)
            self.assertNotIn("LOCAL_HELIUM_ACTIVE", joined_ss)

    def test_hook_disabled_by_auto_env_and_decision_model_m4(self):
        """M4: ASW_LOCAL_HELIUM_AUTO=0 and ASW_DECISION_MODEL_ENABLED=0 suppress LOCAL_HELIUM_ACTIVE even when online."""
        class _OnlineHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"data": [{"id": "should-never-activate"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _OnlineHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir)
                ep = f"http://127.0.0.1:{port}/v1"

                env_auto_off = self._isolated_hook_env(
                    tmp_path,
                    {"ASW_LOCAL_LLM_URLS": ep, "ASW_LOCAL_HELIUM_AUTO": "0"},
                )
                for prompt in ("/asw implement parser", "/asw-loop fix bug", "/asw-start-work plan-1"):
                    proc = subprocess.run(
                        ["node", str(self.HOOK_SCRIPT)],
                        cwd=str(REPO_ROOT),
                        env=env_auto_off,
                        input=json.dumps({"invocationNum": 1, "lastUserInput": prompt, "cwd": str(REPO_ROOT)}),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=15,
                        check=True,
                    )
                    self.assertNotIn("LOCAL_HELIUM_ACTIVE", proc.stdout)

                ss_auto_off = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT), "--event", "SessionStart"],
                    cwd=str(REPO_ROOT),
                    env=env_auto_off,
                    input=json.dumps({"cwd": str(REPO_ROOT)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                self.assertNotIn("LOCAL_HELIUM_ACTIVE", ss_auto_off.stdout)

                env_dm_off = self._isolated_hook_env(
                    tmp_path,
                    {"ASW_LOCAL_LLM_URLS": ep, "ASW_DECISION_MODEL_ENABLED": "0"},
                )
                proc_dm = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT)],
                    cwd=str(REPO_ROOT),
                    env=env_dm_off,
                    input=json.dumps({"invocationNum": 1, "lastUserInput": "/asw-loop fix bug", "cwd": str(REPO_ROOT)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                self.assertNotIn("LOCAL_HELIUM_ACTIVE", proc_dm.stdout)

                ss_dm_off = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT), "--event", "SessionStart"],
                    cwd=str(REPO_ROOT),
                    env=env_dm_off,
                    input=json.dumps({"cwd": str(REPO_ROOT)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                self.assertNotIn("LOCAL_HELIUM_ACTIVE", ss_dm_off.stdout)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_hook_capability_rank_prefers_resolve_helium_backend(self):
        """asw-hook.mjs picks global/core decision_router.py containing resolve_helium_backend over large older repo copy."""
        class _CapHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"data": [{"id": "cap-rank-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _CapHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                temp_repo = Path(tmpdir)
                scripts_dir = temp_repo / ".antigravity" / "scripts"
                scripts_dir.mkdir(parents=True)
                older_router = scripts_dir / "decision_router.py"
                padding = "# padding line for >=8192 capability gate\n" * 300
                older_router.write_text(
                    f"{padding}"
                    "def compute_effort_and_topology():\n    pass\n"
                    "import json\n"
                    "print(json.dumps({'enabled': True, 'status': 'enabled', 'execution_mode': 'mode_3', "
                    "'is_consultation': False, 'requires_gui_verification': False, "
                    "'selected_skills': [], 'auto_subskills': [], "
                    "'effort_routing': {'enabled': True, 'adaptive_enabled': True, 'profile': 'C1_LIGHT', "
                    "'topology': 'older_204_without_helium', 'executor_tier': 'Helium', "
                    "'effort_level': 'low', 'cli_effort_hint': '--effort low', "
                    "'planner_tier': 'inline_compact', 'reviewer_tier': 'Gemini 4 Neon (Low)', "
                    "'cod_budget_directive': 'Old copy.'}}))\n",
                    encoding="utf-8",
                )
                self.assertGreaterEqual(older_router.stat().st_size, 8192)
                future_ts = time.time() + 180.0
                os.utime(older_router, (future_ts, future_ts))

                env = self._isolated_hook_env(temp_repo, {"ASW_LOCAL_LLM_URLS": f"http://127.0.0.1:{port}/v1"})
                proc = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT)],
                    cwd=str(temp_repo),
                    env=env,
                    input=json.dumps({"invocationNum": 1, "lastUserInput": "/asw-loop fix bug", "cwd": str(temp_repo)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                msg = json.loads(proc.stdout)["injectSteps"][0]["userMessage"]
                self.assertNotIn("older_204_without_helium", msg)
                self.assertIn("LOCAL_HELIUM_ACTIVE", msg)
                self.assertIn("cap-rank-model", msg)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_installer_deploys_local_helium_runner_and_target_repo(self):
        """install.py deploys local_helium_runner.py globally and into --target-repo, and prunes stale legacy runner."""
        install_mod = _load_module("install_mod_lhr", REPO_ROOT / "install.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir) / "home"
            fake_target = Path(tmpdir) / "target_repo"
            stale_scripts = fake_home / ".gemini" / "scripts"
            stale_scripts.mkdir(parents=True)
            stale_runner = stale_scripts / ("local_" + "hydr" + "ogen_runner.py")
            stale_runner.write_text("# stale legacy runner\n", encoding="utf-8")
            summary = install_mod.run_install(
                repo_root=REPO_ROOT,
                home_dir=fake_home,
                target_repo=fake_target,
                skip_prompt=True,
                skip_skills=True,
                skip_plugin=True,
                skip_vault=True,
                skip_rtk=True,
                skip_chub=True,
                skip_rea=True,
                install_laya=False,
            )
            self.assertTrue(summary.get("local_helium_runner_installed"))
            self.assertFalse(stale_runner.exists(), "install.py must prune stale legacy runner from ~/.gemini/scripts")
            expected_bytes = RUNNER_SCRIPT.read_bytes().replace(b"\r\n", b"\n")
            global_runner = fake_home / ".gemini" / "scripts" / "local_helium_runner.py"
            ag_global_runner = fake_home / ".gemini" / ".antigravity" / "scripts" / "local_helium_runner.py"
            target_runner = fake_target / ".antigravity" / "scripts" / "local_helium_runner.py"
            for path in (global_runner, ag_global_runner, target_runner):
                self.assertTrue(path.is_file(), f"Missing deployed runner: {path}")
                self.assertEqual(path.read_bytes().replace(b"\r\n", b"\n"), expected_bytes)

    def test_m4_statusline_renders_gemini_helium_with_and_without_version(self):
        """M4: asw-statusline.mjs renders G-H badges for both 'Gemini 4 Helium (High)' and 'Gemini Helium (High)'."""
        status_script = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-statusline.mjs"
        for display_name, expected_badge in (
            ("Gemini 4 Helium (High)", "G-H (High) 4"),
            ("Gemini Helium (High)", "G-H (High)"),
        ):
            with self.subTest(display_name=display_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    env = dict(os.environ, FORCE_COLOR="0", NO_COLOR="1")
                    env["ASW_QUOTA_SNAPSHOT_PATH"] = str(Path(tmpdir) / "quota.json")
                    res = subprocess.run(
                        ["node", str(status_script)],
                        env=env,
                        input=json.dumps({
                            "model": {"display_name": display_name},
                            "context_window": {"used_percentage": 20, "context_window_size": 1000000},
                            "model_quota": [{"display_name": display_name, "remaining_percentage": 85}],
                        }),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=10,
                        check=True,
                    )
                    self.assertIn(expected_badge, res.stdout)
                    self.assertIn("G-H(H)", res.stdout)

    def test_m5_zero_legacy_model_leakage_and_mirror_parity(self):
        """M1..M5: Repo-wide scan finds zero legacy model refs, preserves mcp-builder chemistry XML, and keeps mirror parity."""
        import re

        forbidden_re = re.compile("hydr" + "ogen", re.IGNORECASE)
        excluded_rel = "core_framework/skills/mcp-builder/scripts/example_evaluation.xml"
        ls_proc = subprocess.run(
            ["git", "ls-files"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        leaks: list[str] = []
        for rel in ls_proc.stdout.splitlines():
            rel_posix = rel.replace("\\", "/")
            if rel_posix == excluded_rel or rel_posix.startswith(".asw/plans/") or rel_posix.startswith(".asw/reviews/"):
                continue
            p = REPO_ROOT / rel
            if not p.is_file():
                continue
            raw = p.read_text(encoding="utf-8", errors="ignore")
            if forbidden_re.search(raw):
                leaks.append(rel_posix)
        self.assertEqual(leaks, [], f"Legacy model references found in tracked files: {leaks}")

        mcp_xml = REPO_ROOT / excluded_rel
        self.assertTrue(mcp_xml.is_file())
        self.assertIn("hydr" + "ogen ion concentration", mcp_xml.read_text(encoding="utf-8"))

        # Verify byte-for-byte mirror parity across .antigravity and core_framework
        for sub in ("scripts", "rules", "agents"):
            ag_dir = REPO_ROOT / ".antigravity" / sub
            cf_dir = REPO_ROOT / "core_framework" / sub
            ag_files = sorted(f.name for f in ag_dir.iterdir() if f.is_file())
            cf_files = sorted(f.name for f in cf_dir.iterdir() if f.is_file())
            self.assertEqual(ag_files, cf_files, f"Mirror file list mismatch in {sub}")
            for fname in ag_files:
                ag_bytes = (ag_dir / fname).read_bytes()
                cf_bytes = (cf_dir / fname).read_bytes()
                self.assertNotIn(b"\r\n", ag_bytes, f"CRLF found in .antigravity/{sub}/{fname}")
                self.assertEqual(ag_bytes, cf_bytes, f"Mirror byte drift in {sub}/{fname}")

        self.assertEqual(
            (REPO_ROOT / ".antigravity" / "decision_config.json").read_bytes(),
            (REPO_ROOT / "core_framework" / "decision_config.json").read_bytes(),
        )
        plugin_agents = REPO_ROOT / "plugins" / "antigravity-swarm" / "agents"
        for fname in sorted(f.name for f in (REPO_ROOT / ".antigravity" / "agents").iterdir() if f.is_file()):
            self.assertEqual(
                (REPO_ROOT / ".antigravity" / "agents" / fname).read_bytes(),
                (plugin_agents / fname).read_bytes(),
                f"Plugin agent drift in {fname}",
            )

    def test_docs_skills_rules_and_readme_sync(self):
        """Coordinator skills, rules, GEMINI.md, and README document local-first Helium routing cleanly."""
        import re

        skill_paths = [
            REPO_ROOT / ".antigravity" / "skills" / "swarm-coordinator" / "SKILL.md",
            REPO_ROOT / "core_framework" / "skills" / "swarm-coordinator" / "SKILL.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "swarm-coordinator" / "SKILL.md",
        ]
        skill_bytes = [p.read_bytes() for p in skill_paths]
        for idx, raw in enumerate(skill_bytes):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {skill_paths[idx]}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {skill_paths[idx]}")
            self.assertEqual(raw, skill_bytes[0], f"swarm-coordinator SKILL.md drift at {skill_paths[idx]}")

        skill_txt = skill_bytes[0].decode("utf-8")
        m = re.match(r"^---\n(.*?)\n---\n", skill_txt, re.S)
        self.assertIsNotNone(m)
        desc = ""
        for line in m.group(1).splitlines():
            if line.strip().startswith("description:"):
                desc = line.split(":", 1)[1].strip().strip("\"'")
                break
        self.assertTrue(15 <= len(desc) <= 120, f"Invalid description length: {desc!r}")
        for marker in ("local_helium_runner.py", "FALLBACK_TO_HELIUM", 'Model="flash"'):
            self.assertIn(marker, skill_txt)
        self.assertNotIn("Qwen4", skill_txt)

        ag_rules = REPO_ROOT / ".antigravity" / "rules" / "GLOBAL_DEVELOPMENT_RULES.md"
        cf_rules = REPO_ROOT / "core_framework" / "rules" / "GLOBAL_DEVELOPMENT_RULES.md"
        ag_rules_raw = ag_rules.read_bytes()
        cf_rules_raw = cf_rules.read_bytes()
        self.assertNotIn(b"\r\n", ag_rules_raw)
        self.assertEqual(ag_rules_raw, cf_rules_raw)
        rules_txt = ag_rules_raw.decode("utf-8")
        for marker in ("local_helium_runner.py", "FALLBACK_TO_HELIUM", "ASW_LOCAL_HELIUM_AUTO=0"):
            self.assertIn(marker, rules_txt)
        self.assertNotIn("Qwen4", rules_txt)

        gemini_txt = (REPO_ROOT / "global_entrypoint" / "GEMINI.md").read_text(encoding="utf-8")
        for marker in ("local_helium_runner.py", "FALLBACK_TO_HELIUM", 'Model="flash"'):
            self.assertIn(marker, gemini_txt)
        self.assertNotIn("Qwen4", gemini_txt)

        readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("local_helium_runner.py", readme_txt)
        self.assertIn("test_local_helium_routing.py", readme_txt)


class TestLocalHeliumRemediationHardening(unittest.TestCase):
    HOOK_SCRIPT = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-hook.mjs"

    def test_p1_strict_rfc1918_ula_and_ssrf_special_ip_rejection(self):
        """P1: Reject 6to4 (2002:0808:0808::1), Teredo, 255.255.255.255, TEST-NET-1 (192.0.2.1), and CGNAT; accept RFC1918 + IPv6 ULA."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)
        forbidden_ips = (
            "http://[2002:0808:0808::1]:8090/v1",
            "http://[2001::1]:8090/v1",
            "http://255.255.255.255:8090/v1",
            "http://192.0.2.1:8090/v1",
            "http://100.64.0.1:8090/v1",
        )
        with mock.patch("http.client.HTTPConnection") as mock_http, mock.patch("socket.create_connection") as mock_sock:
            for bad_url in forbidden_ips:
                with self.subTest(bad_url=bad_url):
                    with self.assertRaises(og.OmniRouteSecurityError):
                        og._validate_custom_local_endpoint(bad_url, user_provided=True)
            for bad_dns_ip in ("2002:0808:0808::1", "255.255.255.255", "192.0.2.1", "100.64.0.1"):
                with self.subTest(bad_dns_ip=bad_dns_ip):
                    with self.assertRaises(og.OmniRouteSecurityError):
                        og._validate_custom_local_endpoint(
                            "http://strata.local:8090/v1",
                            user_provided=True,
                            dns_resolver=lambda _h, ip=bad_dns_ip: [ip],
                        )
            mock_http.assert_not_called()
            mock_sock.assert_not_called()

        rfc1918_10 = ".".join(("10", "0", "0", "5"))
        rfc1918_172 = ".".join(("172", "16", "5", "4"))
        for good_url in (
            f"http://{rfc1918_10}:8090/v1",
            f"http://{rfc1918_172}:8090/v1",
            f"http://[::ffff:{rfc1918_10}]:8090/v1",
            "http://[fd12:3456:789a::1]:8090/v1",
        ):
            with self.subTest(good_url=good_url):
                info = og._validate_custom_local_endpoint(good_url, user_provided=True)
                self.assertTrue(info["valid"])
                self.assertTrue(info["is_private_lan"])
                self.assertFalse(info["loopback"])

    def test_p2_decision_router_config_import_fallback_and_ttl_boundary(self):
        """P2 & D6: Covers load_decision_config() env overrides ('disabled'), _import_omniroute_guard sibling fallback, TTL exact boundary, and deepcopy."""
        import builtins

        dr = _load_module("decision_router", ROUTER_SCRIPT)

        for val, expected in (("0", False), ("disabled", False), ("false", False), ("1", True), ("true", True)):
            with self.subTest(env_auto=val):
                with mock.patch.dict(os.environ, {"ASW_LOCAL_HELIUM_AUTO": val}):
                    cfg = dr.load_decision_config()
                    self.assertIs(cfg["local_helium_auto"], expected)

        with mock.patch.dict(os.environ, {"ASW_LOCAL_LLM_URLS": "http://127.0.0.1:9001/v1, http://127.0.0.1:9002/v1"}):
            cfg_urls = dr.load_decision_config()
            self.assertEqual(cfg_urls["local_llm_urls"], ["http://127.0.0.1:9001/v1", "http://127.0.0.1:9002/v1"])

        # Sibling import fallback when direct 'import omniroute_guard' fails
        real_import = builtins.__import__

        def _fail_direct_og(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "omniroute_guard":
                raise ImportError("forced missing sys.path module")
            return real_import(name, globals, locals, fromlist, level)

        orig_og_mod = sys.modules.pop("omniroute_guard", None)
        try:
            with mock.patch("builtins.__import__", side_effect=_fail_direct_og):
                loaded_sibling = dr._import_omniroute_guard()
                self.assertIsNotNone(loaded_sibling)
                self.assertTrue(hasattr(loaded_sibling, "resolve_local_helium_target"))

                orig_is_file = Path.is_file

                def _missing_og_file(path_self: Path) -> bool:
                    if path_self.name == "omniroute_guard.py":
                        return False
                    return orig_is_file(path_self)

                sys.modules.pop("omniroute_guard", None)
                with mock.patch.object(Path, "is_file", _missing_og_file):
                    self.assertIsNone(dr._import_omniroute_guard())
                    dr._HELIUM_BACKEND_CACHE.clear()
                    with mock.patch.object(dr, "_import_omniroute_guard", return_value=None):
                        router_no_og = dr.DecisionRouter(
                            config={**dr.DEFAULT_DECISION_CONFIG, "use_daemon": False},
                            enable_inproc=False,
                        )
                        hb_unavail = router_no_og.resolve_helium_backend(force_refresh=True)
                        self.assertFalse(hb_unavail["active"])
                        self.assertEqual(hb_unavail["reason"], "omniroute_guard_unavailable")
        finally:
            if orig_og_mod is not None:
                sys.modules["omniroute_guard"] = orig_og_mod

        # Exact TTL boundary (< vs <=) and copy.deepcopy cache isolation
        og = _load_module("omniroute_guard", GUARD_SCRIPT)
        calls = {"count": 0}

        def _fake_target(**_kw):
            calls["count"] += 1
            return {
                "active": True,
                "status": "LOCAL_HELIUM_ACTIVE",
                "endpoint": "http://127.0.0.1:8090/v1",
                "model": f"model-call-{calls['count']}",
                "models": [f"model-call-{calls['count']}"],
                "server": "strata",
                "fallback_model": "gemini-4-helium",
                "fallback_subagent_model": "flash",
                "reason": "local_server_detected",
                "payload_bytes_sent": 0,
                "running_servers": [{"name": "strata"}],
                "rejected_urls": [],
            }

        dr._HELIUM_BACKEND_CACHE.clear()
        times = iter([100.0, 100.0 + dr._HELIUM_BACKEND_CACHE_TTL_SEC - 0.1, 100.0 + dr._HELIUM_BACKEND_CACHE_TTL_SEC])
        with (
            mock.patch.object(og, "resolve_local_helium_target", side_effect=_fake_target),
            mock.patch.object(dr.time, "monotonic", side_effect=lambda: next(times)),
        ):
            router = dr.DecisionRouter(
                config={**dr.DEFAULT_DECISION_CONFIG, "use_daemon": False},
                enable_inproc=False,
            )
            r1 = router.resolve_helium_backend()
            r1["running_servers"].append({"mutated": True})
            r2 = router.resolve_helium_backend()
            self.assertEqual(len(r2["running_servers"]), 1, "deepcopy must protect cached nested objects")
            self.assertEqual(calls["count"], 1)
            r3 = router.resolve_helium_backend()
            self.assertEqual(calls["count"], 2, "Exact TTL boundary (now - cached_ts == TTL) must expire cache")
            self.assertEqual(r3["model"], "model-call-2")

    def test_p2_session_start_and_preinvocation_with_token_economizer_disabled(self):
        """P2: SessionStart with TE=0 & no opt-in -> {}; TE=0 & ASW_LOCAL_HELIUM_AUTO=1 -> LOCAL_HELIUM_ACTIVE; PreInvocation emits independently of TE=0."""
        class _TeOffHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"data": [{"id": "ephemeral-te0-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _TeOffHandler)
        port = srv.server_address[1]
        th = Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir)
                ep = f"http://127.0.0.1:{port}/v1"
                base_env = dict(os.environ)
                base_env["ASW_QUOTA_SNAPSHOT_PATH"] = str(tmp_path / "missing-snap.json")
                base_env["ASW_QUOTA_ALERT_STATE_PATH"] = str(tmp_path / "alert-state.json")
                base_env["ASW_TOKEN_ECONOMIZER_ENABLED"] = "0"
                base_env["ASW_LOCAL_LLM_URLS"] = ep
                base_env.pop("ASW_LOCAL_HELIUM_AUTO", None)
                base_env.pop("ASW_DECISION_MODEL_ENABLED", None)

                # 1. TE=0 without explicit ASW_LOCAL_HELIUM_AUTO -> SessionStart returns {}
                ss_default = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT), "--event", "SessionStart"],
                    cwd=str(REPO_ROOT),
                    env=base_env,
                    input=json.dumps({"cwd": str(REPO_ROOT)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                self.assertEqual(json.loads(ss_default.stdout), {})

                # 2. TE=0 with explicit ASW_LOCAL_HELIUM_AUTO=1 -> SessionStart injects LOCAL_HELIUM_ACTIVE
                opt_in_env = {**base_env, "ASW_LOCAL_HELIUM_AUTO": "1"}
                ss_opt_in = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT), "--event", "SessionStart"],
                    cwd=str(REPO_ROOT),
                    env=opt_in_env,
                    input=json.dumps({"cwd": str(REPO_ROOT)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                ss_out = json.loads(ss_opt_in.stdout)
                msg_ss = ss_out["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("LOCAL_HELIUM_ACTIVE", msg_ss)
                self.assertIn("ephemeral-te0-model", msg_ss)

                # 3. PreInvocation emits LOCAL_HELIUM_ACTIVE even when TE=0
                pre_proc = subprocess.run(
                    ["node", str(self.HOOK_SCRIPT)],
                    cwd=str(REPO_ROOT),
                    env=base_env,
                    input=json.dumps({"invocationNum": 1, "lastUserInput": "/asw-loop fix bug", "cwd": str(REPO_ROOT)}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=True,
                )
                pre_msg = json.loads(pre_proc.stdout)["injectSteps"][0]["userMessage"]
                self.assertIn("LOCAL_HELIUM_ACTIVE", pre_msg)
                self.assertIn("ephemeral-te0-model", pre_msg)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_d3_d4_d7_d8_hardening_polish(self):
        """D3 (timeout clamp), D4 (/chat/completions probe norm), D7 (model token sanitize), D8 (install.py fallback keys)."""
        og = _load_module("omniroute_guard", GUARD_SCRIPT)
        runner = _load_module("local_helium_runner", RUNNER_SCRIPT)

        # D4: _models_probe_url strips /chat/completions
        self.assertEqual(og._models_probe_url("http://127.0.0.1:8090/v1/chat/completions"), "http://127.0.0.1:8090/v1/models")
        self.assertEqual(og._models_probe_url("http://127.0.0.1:8090/chat/completions"), "http://127.0.0.1:8090/v1/models")

        # D3: timeout <= 0 clamps POST timeout to >= 0.1
        recorded_timeouts: list[float] = []

        def _fake_post(_url, *, payload, timeout, host_header=None):
            recorded_timeouts.append(timeout)
            return 200, json.dumps({"choices": [{"message": {"content": "CLAMP_OK"}}]})

        with (
            mock.patch.object(og, "probe_custom_local_endpoint", return_value={"daemon_online": True, "models": ["m1"]}),
            mock.patch.object(runner, "_post_chat_completions", side_effect=_fake_post),
        ):
            res_zero = runner.run_local_helium_task(task="Hi", endpoint="http://127.0.0.1:8090/v1", timeout=0.0)
            res_neg = runner.run_local_helium_task(task="Hi", endpoint="http://127.0.0.1:8090/v1", timeout=-3.0)
        self.assertEqual(res_zero["status"], "COMPLETED_ON_LOCAL")
        self.assertEqual(res_neg["status"], "COMPLETED_ON_LOCAL")
        self.assertEqual(recorded_timeouts, [0.1, 0.1])

        # D7: asw-hook.mjs buildLocalHeliumDirective strips shell metacharacters & whitespace from untrusted model IDs
        js_probe = (
            f"import {{ buildLocalHeliumDirective }} from {json.dumps(self.HOOK_SCRIPT.resolve().as_uri())};"
            "console.log(buildLocalHeliumDirective({"
            "active: true, status: 'LOCAL_HELIUM_ACTIVE',"
            "endpoint: 'http://127.0.0.1:8090/v1',"
            "model: \"evil;rm -rf /`id`$(x)&|\\\\'\\\"\\n\""
            "}));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", js_probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=10,
        )
        for bad_char in (";", "&", "|", "`", "$", "'", "\\"):
            if bad_char == "|":
                # '|' appears once in template header "(endpoint=... | model=...)"
                self.assertEqual(proc.stdout.count("|"), 1)
            else:
                self.assertNotIn(bad_char, proc.stdout.split("\n")[0])

        # D8: install.py fallback config dict seeds local_helium_auto=True and local_llm_urls=[]
        install_mod = _load_module("install_mod_d8", REPO_ROOT / "install.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_repo = Path(tmpdir) / "empty_repo"
            fake_home = Path(tmpdir) / "fake_home"
            empty_repo.mkdir()
            fake_home.mkdir()
            install_mod.run_install(
                repo_root=empty_repo,
                home_dir=fake_home,
                skip_prompt=True,
                skip_skills=True,
                skip_plugin=True,
                skip_vault=True,
                skip_rtk=True,
                skip_chub=True,
                skip_rea=True,
                install_laya=False,
            )
            seeded_cfg = json.loads((fake_home / ".gemini" / "decision_config.json").read_text(encoding="utf-8"))
            self.assertTrue(seeded_cfg.get("local_helium_auto"))
            self.assertEqual(seeded_cfg.get("local_llm_urls"), [])

    def test_hook_emits_local_helium_in_consultation_and_resolves_runner_path(self) -> None:
        import threading

        class _ConsultHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps({"data": [{"id": "qwen4-35b-a3b"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ConsultHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                empty_proj = root / "empty_proj"
                empty_proj.mkdir()
                fake_home = root / "fake_home"
                global_scripts = fake_home / ".gemini" / "scripts"
                global_scripts.mkdir(parents=True)
                global_runner = global_scripts / "local_helium_runner.py"
                global_runner.write_text("# stub runner\n", encoding="utf-8")

                env = dict(os.environ)
                env["HOME"] = str(fake_home)
                env["USERPROFILE"] = str(fake_home)
                env["ASW_LOCAL_LLM_URLS"] = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                env["ASW_LOCAL_HELIUM_AUTO"] = "1"
                hook_path = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-hook.mjs"
                payload = {
                    "cwd": str(empty_proj),
                    "conversationId": f"consult-{root.name}",
                    "invocationNum": 1,
                    "prompt": "/asw zda bychom dosahli break-even pointu a pri kolika uzivatelich?",
                }
                proc = subprocess.run(
                    ["node", str(hook_path)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=15,
                    check=True,
                )
                out = json.loads(proc.stdout)
                msg = str(out["injectSteps"][0]["userMessage"])
                self.assertIn("LOCAL_HELIUM_ACTIVE", msg)
                self.assertIn(str(global_runner), msg)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_negative_backfill_preserves_existing_and_handles_missing_dir(self) -> None:
        scripts_dir = str(REPO_ROOT / ".antigravity" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import memory_manager

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self.assertFalse(memory_manager.ensure_project_antigravity(root / "nonexistent_dir"))
            proj = root / "existing_proj"
            (proj / ".antigravity" / "scripts").mkdir(parents=True)
            (proj / ".antigravity" / "rules").mkdir(parents=True)
            (proj / ".antigravity" / "scripts" / "memory_manager.py").write_text("# custom\n", encoding="utf-8")
            (proj / ".antigravity" / "rules" / "GLOBAL_DEVELOPMENT_RULES.md").write_text("# existing\n", encoding="utf-8")

            ok = memory_manager.ensure_project_antigravity(proj)
            self.assertTrue(ok)
            self.assertTrue((proj / ".antigravity" / "scripts" / "local_helium_runner.py").is_file())
            self.assertTrue((proj / ".antigravity" / "scripts" / "decision_router.py").is_file())
            self.assertEqual((proj / ".antigravity" / "scripts" / "memory_manager.py").read_text(encoding="utf-8"), "# custom\n")

    def test_local_helium_active_dynamically_rewrites_loop_directive_no_cloud_flash_conflict(self) -> None:
        """When LOCAL_HELIUM_ACTIVE is online, asw-hook.mjs rewrites LOOP/START_WORK step 2 to local_helium_runner.py."""
        hook_uri = (REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-hook.mjs").resolve().as_uri()
        probe = (
            f"import {{ applyLocalHeliumDirectiveOverride }} from {json.dumps(hook_uri)};"
            "const sample = ["
            "'- Implement minimal GREEN code on Gemini 4 Helium (High) (Model=\"flash\").',"
            "'  2. Call `invoke_subagent(TypeName=\"asw-implementer\", Role=\"ASW Leaf Implementer\", Model=\"flash\", ...)` for context-free RED-to-GREEN coding from `{plan_file}` and `## Code Map`.',"
            "'- Dispatch Gemini 4 Helium (High) (Model=\"flash\") for coding/TDD, Gemini 4 Neon (High) (Model=\"pro\") for debugging/QA, Claude Opus 5.5 for opposition review.'"
            "].join('\\n');"
            "const active = applyLocalHeliumDirectiveOverride(sample, {active: true, status: 'LOCAL_HELIUM_ACTIVE', endpoint: 'http://127.0.0.1:8090/v1', model: 'qwen4-35b-a3b'}, '');"
            "const fallback = applyLocalHeliumDirectiveOverride(sample, {active: false, status: 'LOCAL_HELIUM_FALLBACK'}, '');"
            "console.log(JSON.stringify({active, fallback, sample}));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["fallback"], data["sample"])
        self.assertIn("qwen4-35b-a3b", data["active"])
        self.assertIn("local_helium_runner.py", data["active"])
        self.assertIn("--task-file", data["active"])
        self.assertNotIn('2. Call `invoke_subagent(TypeName="asw-implementer"', data["active"])
        self.assertNotIn('Implement minimal GREEN code on Gemini 4 Helium (High) (Model="flash").', data["active"])


if __name__ == "__main__":
    unittest.main()
