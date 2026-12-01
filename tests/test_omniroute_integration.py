"""RED-to-GREEN integration tests for OmniRoute Skill #202, Consent & Security Guard (M3, M4, M5)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_SCRIPTS = REPO_ROOT / "core_framework" / "scripts"
AG_SCRIPTS = REPO_ROOT / ".antigravity" / "scripts"
GUARD_SCRIPT = AG_SCRIPTS / "omniroute_guard.py"
CORE_GUARD_SCRIPT = CORE_SCRIPTS / "omniroute_guard.py"


def _load_guard():
    if not GUARD_SCRIPT.is_file():
        raise ImportError(f"Missing {GUARD_SCRIPT}")
    spec = importlib.util.spec_from_file_location("omniroute_guard", GUARD_SCRIPT)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load {GUARD_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["omniroute_guard"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestOmniRouteIntegration(unittest.TestCase):
    def test_m3_detect_subscription_exhaustion_positives_and_negatives(self):
        """M3: detect_subscription_exhaustion matches real quota/429 errors and env flags, rejects normal prose."""
        og = _load_guard()

        positive_inputs = [
            "HTTP 429 Too Many Requests from upstream",
            "RESOURCE_EXHAUSTED: quota exceeded for project",
            "Error: insufficient_quota for current billing period",
            "Your credit balance is too low to access the API",
            "upstream returned quota_exhausted",
            "subscription_limit_reached for tier",
            {"error": {"code": "RESOURCE_EXHAUSTED", "message": "quota"}},
        ]
        for sample in positive_inputs:
            with self.subTest(sample=sample):
                self.assertTrue(og.detect_subscription_exhaustion(sample))

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_SUBSCRIPTION_EXHAUSTED": "1"}):
            self.assertTrue(og.detect_subscription_exhaustion("normal status check"))
            self.assertTrue(og.detect_subscription_exhaustion(None))

        negative_inputs = [
            "Let's add subscription management",
            "HTTP 200 OK",
            "Configure quota schema for billing dashboard",
            "User asked about subscription pricing tiers",
            "",
            "   ",
        ]
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_SUBSCRIPTION_EXHAUSTED": "0"}, clear=False):
            for sample in negative_inputs:
                with self.subTest(sample=sample):
                    self.assertFalse(og.detect_subscription_exhaustion(sample))

    def test_m4_validate_omniroute_endpoint_loopback_only_and_security_bans(self):
        """M4: validate_omniroute_endpoint allows loopback only and rejects remote http, relays, tunnels, and MITM."""
        og = _load_guard()

        valid_urls = [
            "http://127.0.0.1:20128/v1",
            "http://localhost:20128/v1",
            "http://[::1]:20128/v1",
            "http://127.0.0.1:31000/v1",
            "http://localhost:11434/v1",
            "http://[::1]:29999/v1",
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                res = og.validate_omniroute_endpoint(url)
                self.assertTrue(res["valid"])
                self.assertTrue(res["loopback"])

        lan_host_1 = ".".join(("192", "168", "1", "50"))
        lan_host_2 = ".".join(("10", "0", "0", "5"))
        rejected_urls = [
            "http://cloud.omniroute.online/v1",
            "https://cloud.omniroute.online/v1",
            f"http://{lan_host_1}:20128/v1",
            f"http://{lan_host_2}:20128/v1",
            "https://demo-tunnel.trycloudflare.com/v1",
            "http://0.0.0.0:20128/v1",
            "http://127.0.0.1.evil.com:20128/v1",
            "file:///etc/passwd",
            "ftp://127.0.0.1:20128/v1",
        ]
        for bad_url in rejected_urls:
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(og.OmniRouteSecurityError):
                    og.validate_omniroute_endpoint(bad_url)

        bad_configs = [
            {"configType": "mitm"},
            {"mitm": True},
            {"wreq_js": True},
            {"wreq-js": True},
            {"tls_spoofing": True},
            {"CORS_ORIGIN": "*"},
            {"nested": {"relay_url": "https://relay.omniroute.online/v1"}},
            {"tunnel": "https://abc.trycloudflare.com"},
        ]
        for bad_cfg in bad_configs:
            with self.subTest(bad_cfg=bad_cfg):
                with self.assertRaises(og.OmniRouteSecurityError):
                    og.validate_omniroute_endpoint("http://127.0.0.1:20128/v1", config=bad_cfg)

    def test_m4_zero_payload_models_probe_online_and_offline(self):
        """M4: probe_local_omniroute_models executes read-only GET /v1/models with 0 payload bytes."""
        og = _load_guard()
        observed_requests: list[tuple[str, int]] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                content_len = int(self.headers.get("Content-Length") or "0")
                observed_requests.append((self.path, content_len))
                if self.path == "/v1/models":
                    body = json.dumps({"data": [{"id": "ollama/qwen2.5-coder:7b"}, {"id": "qwen3-coder-plus"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            probe_ok = og.probe_local_omniroute_models(f"http://127.0.0.1:{port}/v1", timeout=2.0)
            self.assertTrue(probe_ok["daemon_online"])
            self.assertEqual(probe_ok["payload_bytes_sent"], 0)
            self.assertEqual(probe_ok["models"], ["ollama/qwen2.5-coder:7b", "qwen3-coder-plus"])
            self.assertEqual(observed_requests, [("/v1/models", 0)])
        finally:
            srv.shutdown()
            srv.server_close()

        # Offline fallback on closed loopback port
        probe_off = og.probe_local_omniroute_models(f"http://127.0.0.1:{port}/v1", timeout=0.3)
        self.assertFalse(probe_off["daemon_online"])
        self.assertEqual(probe_off["payload_bytes_sent"], 0)
        self.assertIn("qwen3-coder-plus", probe_off["models"])
        self.assertIn("deepseek-r1", probe_off["models"])

    def test_m4_consent_invariant_never_auto_switches_and_scopes_decisions(self):
        """M4: evaluate_omniroute_fallback never auto-switches without task-scoped consent and persists decline/approve."""
        og = _load_guard()

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / ".asw" / "state" / "omniroute_consent.json"

            # Even with auto_switch=True and config auto_switch_free_models=True, MUST NOT auto-switch
            res = og.evaluate_omniroute_fallback(
                "task-alpha",
                signal="RESOURCE_EXHAUSTED 429",
                auto_switch=True,
                config={"auto_switch_free_models": True, "auto_switch": True},
                state_path=state_path,
            )
            self.assertFalse(res["auto_switched"])
            self.assertFalse(res["reroute_allowed"])
            self.assertEqual(res["status"], "AWAITING_USER_CONSENT")
            self.assertEqual(res["external_tokens_sent"], 0)
            self.assertTrue(res["exhaustion_detected"])

            prompt = res["consent_prompt"]
            option_ids = [o["id"] for o in prompt["options"]]
            self.assertEqual(
                option_ids,
                ["decline_preserve_privacy", "approve_local_only", "approve_free_cloud"],
            )
            free_opt = prompt["options"][2]
            for m in ("qwen3-coder-plus", "deepseek-r1", "kimi-k2-thinking", "gemini-flash"):
                self.assertIn(m, free_opt["models"])

            with self.assertRaises(og.ConsentRequiredError):
                og.evaluate_omniroute_fallback(
                    "task-alpha",
                    signal="429",
                    auto_switch=True,
                    strict=True,
                    state_path=state_path,
                )

            # 1. Decline preserves privacy: external_tokens_sent=0, checkpoint_saved=True, reroute_allowed=False
            dec_decline = og.record_consent_decision(
                "task-alpha",
                "decline_preserve_privacy",
                state_path=state_path,
            )
            self.assertEqual(dec_decline["external_tokens_sent"], 0)
            self.assertTrue(dec_decline["checkpoint_saved"])
            self.assertFalse(dec_decline["reroute_allowed"])

            after_decline = og.evaluate_omniroute_fallback(
                "task-alpha",
                signal="429",
                auto_switch=True,
                state_path=state_path,
            )
            self.assertFalse(after_decline["auto_switched"])
            self.assertFalse(after_decline["reroute_allowed"])
            self.assertEqual(after_decline["status"], "USER_DECLINED")
            self.assertEqual(after_decline["external_tokens_sent"], 0)

            # 2. Task scoping: approving task-beta must NOT unlock task-gamma
            dec_local = og.record_consent_decision(
                "task-beta",
                "approve_local_only",
                selected_model="ollama/qwen2.5-coder:7b",
                state_path=state_path,
            )
            self.assertEqual(dec_local["privacy_tier"], "local_only")
            self.assertEqual(dec_local["external_tokens_sent"], 0)
            self.assertEqual(dec_local["scope"], "current-task")

            gamma_res = og.evaluate_omniroute_fallback(
                "task-gamma",
                signal="429",
                auto_switch=True,
                state_path=state_path,
            )
            self.assertFalse(gamma_res["auto_switched"])
            self.assertEqual(gamma_res["status"], "AWAITING_USER_CONSENT")

            # 3. Free cloud approval scoped to task-delta
            dec_cloud = og.record_consent_decision(
                "task-delta",
                "approve_free_cloud",
                selected_model="qwen3-coder-plus",
                state_path=state_path,
            )
            self.assertEqual(dec_cloud["privacy_tier"], "free_cloud")
            self.assertEqual(dec_cloud["selected_model"], "qwen3-coder-plus")
            self.assertEqual(dec_cloud["scope"], "current-task")

            delta_res = og.evaluate_omniroute_fallback(
                "task-delta",
                signal="429",
                state_path=state_path,
            )
            self.assertFalse(delta_res["auto_switched"])
            self.assertTrue(delta_res["reroute_allowed"])
            self.assertEqual(delta_res["status"], "CONSENT_APPROVED")
            self.assertEqual(delta_res["selected_model"], "qwen3-coder-plus")

    def test_m4_opus_exhaustion_prompt_and_secret_redaction(self):
        """M4/M8: build_opus_exhaustion_prompt returns 3-way choice and redact_payload_secrets scrubs credentials."""
        og = _load_guard()

        opus_prompt = og.build_opus_exhaustion_prompt(task_id="review-42")
        self.assertEqual(opus_prompt["recommended_default"], "neon_carbon")
        ids = [opt["id"] for opt in opus_prompt["options"]]
        self.assertEqual(ids, ["neon_carbon", "omniroute:<model>", "decline_pause"])
        self.assertEqual(opus_prompt["options"][0]["external_tokens_sent"], 0)
        self.assertTrue(opus_prompt["options"][1]["requires_secret_redaction"])
        self.assertTrue(opus_prompt["options"][2]["checkpoint_saved"])

        raw_sk = "sk-" + "proj-" + ("a" * 24)
        raw_ghp = "ghp_" + ("b" * 24)
        raw_lan = ".".join(("192", "168", "10", "42"))
        sample = (
            f"OPENAI_API_KEY={raw_sk}\n"
            f"token: {raw_ghp}\n"
            f"host=http://{raw_lan}:8080\n"
            f"local=http://127.0.0.1:20128/v1\n"
        )
        redacted = og.redact_payload_secrets(sample)
        self.assertNotIn(raw_sk, redacted)
        self.assertNotIn(raw_ghp, redacted)
        self.assertNotIn(raw_lan, redacted)
        self.assertIn("127.0.0.1:20128", redacted)

    def test_m4_security_check_cli_catches_weak_env_and_cors_wildcard(self):
        """M4: --security-check passes on strong local config and fails on weak secrets, CORS_ORIGIN=*, or mitm."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            good_env = tmp_path / ".env.good"
            good_env.write_text(
                "STORAGE_ENCRYPTION_KEY=9a8f7c6e5d4b3a291817161514131211\n"
                "JWT_SECRET=f1e2d3c4b5a697887766554433221100\n"
                "API_KEY_SECRET=a1b2c3d4e5f60718293a4b5c6d7e8f90\n"
                "CORS_ORIGIN=http://127.0.0.1:20128\n",
                encoding="utf-8",
            )
            good_proc = subprocess.run(
                [sys.executable, str(GUARD_SCRIPT), "--security-check", "--env-file", str(good_env), "--json"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(good_proc.returncode, 0, good_proc.stdout + good_proc.stderr)
            good_json = json.loads(good_proc.stdout)
            self.assertTrue(good_json["ok"])

            bad_env = tmp_path / ".env.bad"
            bad_env.write_text(
                "STORAGE_ENCRYPTION_KEY=changeme\n"
                "JWT_SECRET=12345\n"
                "CORS_ORIGIN=*\n",
                encoding="utf-8",
            )
            bad_proc = subprocess.run(
                [sys.executable, str(GUARD_SCRIPT), "--security-check", "--env-file", str(bad_env), "--json"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(bad_proc.returncode, 1)
            bad_json = json.loads(bad_proc.stdout)
            self.assertFalse(bad_json["ok"])
            self.assertGreaterEqual(len(bad_json["violations"]), 3)

    def test_m5_omniroute_skill_202_mirrors_frontmatter_and_router(self):
        """M5: Skill #202 SKILL.md, mirror scripts, and DecisionRouter omniroute routing match contract."""
        skill_paths = [
            REPO_ROOT / "core_framework" / "skills" / "omniroute" / "SKILL.md",
            REPO_ROOT / ".antigravity" / "skills" / "omniroute" / "SKILL.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "omniroute" / "SKILL.md",
        ]
        contents: list[bytes] = []
        for sp in skill_paths:
            self.assertTrue(sp.is_file(), f"Missing skill file: {sp}")
            raw = sp.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {sp}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {sp}")
            contents.append(raw)
        self.assertEqual(contents[0], contents[1])
        self.assertEqual(contents[0], contents[2])

        txt = contents[0].decode("utf-8")
        m = re.match(r"^---\n(.*?)\n---\n", txt, re.S)
        self.assertIsNotNone(m)
        fm = m.group(1)
        self.assertIn("name: omniroute", fm)
        desc_line = [ln for ln in fm.splitlines() if ln.startswith("description:")][0]
        desc = desc_line.split(":", 1)[1].strip()
        self.assertTrue(15 <= len(desc) <= 97, f"Description length out of 15..97 range: {len(desc)}")

        for required in (
            "127.0.0.1:20128/v1",
            "omniroute --mcp",
            "decline",
            "neon_carbon",
            "mitm",
            "wreq-js",
            "CORS_ORIGIN=*",
            "http://cloud.omniroute.online/v1",
        ):
            self.assertIn(required, txt)

        self.assertTrue(GUARD_SCRIPT.is_file())
        self.assertTrue(CORE_GUARD_SCRIPT.is_file())
        self.assertEqual(GUARD_SCRIPT.read_bytes(), CORE_GUARD_SCRIPT.read_bytes())

        # Router selects omniroute on quota/omniroute prompts and avoids false positives on normal prompts
        import importlib

        if str(AG_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(AG_SCRIPTS))
        decision_router = importlib.import_module("decision_router")

        router = decision_router.DecisionRouter()
        for p in (
            "Subscription exhausted 429, configure omniroute free models fallback",
            "Došla subscription, zapni free modely přes omniroute",
        ):
            skills = router.select_skills(p, max_skills=8)
            self.assertIn("omniroute", skills)

        unrelated = router.select_skills("Let's add subscription management and billing CRUD endpoints in FastAPI", max_skills=8)
        self.assertNotIn("omniroute", unrelated)

    def test_m4_discover_local_model_endpoints_and_custom_local_url(self):
        """M4: Auto-discovery probes local servers with 0 payload; custom local URL allows private LAN/loopback only."""
        og = _load_guard()
        seen_paths: list[tuple[str, int]] = []

        class _LocalLLMHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                cl = int(self.headers.get("Content-Length") or "0")
                seen_paths.append((self.path, cl))
                if self.path == "/api/tags":
                    body = json.dumps({"models": [{"name": "qwen2.5-coder:7b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/v1/models":
                    body = json.dumps({"data": [{"id": "local/llama-3.1-8b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _LocalLLMHandler)
        port = srv.server_address[1]
        t = Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            custom_targets = (
                ("ollama", f"http://127.0.0.1:{port}/api/tags", f"http://127.0.0.1:{port}/v1"),
                ("lmstudio", f"http://127.0.0.1:{port}/v1/models", f"http://127.0.0.1:{port}/v1"),
            )
            disc = og.discover_local_model_endpoints(timeout=1.0, targets=custom_targets)
            self.assertEqual(disc["payload_bytes_sent"], 0)
            self.assertEqual(len(disc["running_servers"]), 2)
            self.assertIn("qwen2.5-coder:7b", disc["models"])
            self.assertIn("local/llama-3.1-8b", disc["models"])
            self.assertTrue(all(cl == 0 for _, cl in seen_paths))

            # Custom loopback URL succeeds and probes models with 0 payload bytes
            custom_ok = og.probe_custom_local_endpoint(f"http://127.0.0.1:{port}/v1", user_provided=True, timeout=1.0)
            self.assertTrue(custom_ok["valid"])
            self.assertTrue(custom_ok["daemon_online"])
            self.assertEqual(custom_ok["payload_bytes_sent"], 0)
            self.assertIn("local/llama-3.1-8b", custom_ok["models"])
        finally:
            srv.shutdown()
            srv.server_close()

        # Private RFC1918 LAN IP (constructed dynamically) is allowed ONLY when user_provided=True
        lan_ip = ".".join(("192", "168", "50", "12"))
        lan_probe = og.probe_custom_local_endpoint(f"http://{lan_ip}:11434/v1", user_provided=True, timeout=0.2)
        self.assertTrue(lan_probe["valid"])
        self.assertTrue(lan_probe["is_private_lan"])
        self.assertEqual(lan_probe["payload_bytes_sent"], 0)

        # Must reject user_provided=False, public plaintext http://, 169.254.169.254 link-local, and cloud relays
        with self.assertRaises(og.OmniRouteSecurityError):
            og.probe_custom_local_endpoint(f"http://{lan_ip}:11434/v1", user_provided=False)
        for bad_custom in (
            "http://cloud.omniroute.online/v1",
            "http://example.com:11434/v1",
            "http://169.254.169.254/latest/meta-data",
            "https://tunnel.trycloudflare.com/v1",
        ):
            with self.subTest(bad_custom=bad_custom):
                with self.assertRaises(og.OmniRouteSecurityError):
                    og.probe_custom_local_endpoint(bad_custom, user_provided=True)

        # Custom URL persisted ONLY in .asw/state/omniroute_consent.json
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / ".asw" / "state" / "omniroute_consent.json"
            rec = og.record_consent_decision(
                "task-custom-lan",
                "approve_local_only",
                selected_model="ollama/qwen2.5-coder:7b",
                endpoint=f"http://{lan_ip}:11434/v1",
                user_provided_endpoint=True,
                state_path=state_path,
            )
            self.assertEqual(rec["endpoint"], f"http://{lan_ip}:11434/v1")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["tasks"]["task-custom-lan"]["endpoint"], f"http://{lan_ip}:11434/v1")

        # Prompts advertise both auto-detected local model and custom IP/URL entry
        cp = og.build_consent_prompt("task-local-ui")
        local_opt_txt = json.dumps(cp)
        self.assertIn("Select auto-detected local model", local_opt_txt)
        self.assertIn("Enter custom IP address / URL for local model", local_opt_txt)

        op = og.build_opus_exhaustion_prompt("review-local-ui")
        opus_opt_txt = json.dumps(op)
        self.assertIn("Select auto-detected local model", opus_opt_txt)
        self.assertIn("Enter custom IP address / URL for local model", opus_opt_txt)

        # CLI --discover-local and --custom-local-url smoke check
        cli_disc = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT), "--discover-local", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(cli_disc.returncode, 0, cli_disc.stderr)
        self.assertEqual(json.loads(cli_disc.stdout)["payload_bytes_sent"], 0)

        cli_bad_custom = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT), "--custom-local-url", "http://169.254.169.254/v1", "--json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(cli_bad_custom.returncode, 1)

        # CLI --custom-local-url with --record-consent MUST fail non-zero when --decision is omitted
        cli_missing_dec = subprocess.run(
            [
                sys.executable,
                str(GUARD_SCRIPT),
                "--custom-local-url",
                "http://127.0.0.1:20128/v1",
                "--record-consent",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(cli_missing_dec.returncode, 1)
        self.assertIn("--decision is required", cli_missing_dec.stdout)

    def test_m4_tampered_stored_consent_endpoint_rejected(self):
        """M4: evaluate_omniroute_fallback re-validates stored receipt endpoint and rejects tampered URLs."""
        og = _load_guard()
        lan_ip = ".".join(("192", "168", "50", "12"))

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / ".asw" / "state" / "omniroute_consent.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            tampered_cases = [
                ("task-tamper-cloud-remote", "approve_free_cloud", "qwen3-coder-plus", "http://cloud.omniroute.online/v1"),
                ("task-tamper-cloud-lan", "approve_free_cloud", "qwen3-coder-plus", f"http://{lan_ip}:20128/v1"),
                ("task-tamper-local-linklocal", "approve_local_only", "ollama/qwen2.5-coder:7b", "http://169.254.169.254/v1"),
                ("task-tamper-local-public", "approve_local_only", "ollama/qwen2.5-coder:7b", "https://tunnel.trycloudflare.com/v1"),
                ("task-tamper-missing-ep", "approve_free_cloud", "qwen3-coder-plus", ""),
            ]
            store = {
                "tasks": {
                    tid: {
                        "task_id": tid,
                        "decision": dec,
                        "scope": "current-task",
                        "privacy_tier": "local_only" if dec == "approve_local_only" else "free_cloud",
                        "selected_model": model,
                        "endpoint": bad_ep,
                        "reroute_allowed": True,
                    }
                    for tid, dec, model, bad_ep in tampered_cases
                }
            }
            state_path.write_text(json.dumps(store, indent=2), encoding="utf-8", newline="\n")

            for tid, _, _, _ in tampered_cases:
                with self.subTest(tid=tid):
                    res = og.evaluate_omniroute_fallback(
                        tid,
                        signal="RESOURCE_EXHAUSTED 429",
                        auto_switch=True,
                        state_path=state_path,
                    )
                    self.assertFalse(res["auto_switched"])
                    self.assertFalse(res["reroute_allowed"])
                    self.assertEqual(res["status"], "AWAITING_USER_CONSENT")
                    with self.assertRaises(og.ConsentRequiredError):
                        og.evaluate_omniroute_fallback(
                            tid,
                            signal="429",
                            strict=True,
                            state_path=state_path,
                        )

    def test_m6_critical_quota_minimum_detection_and_localized_prompt(self):
        """M6: <=3% critical quota detection across payload shapes, stale ignoring, and localized prompt."""
        import time

        og = _load_guard()
        self.assertEqual(og.DEFAULT_CRITICAL_QUOTA_PCT, 3.0)

        # Antigravity UI exhaustion strings match, normal prose does not
        self.assertTrue(og.detect_subscription_exhaustion("Your quota has reached the limit for this model."))
        self.assertTrue(og.detect_subscription_exhaustion("Individual quota reached: please wait for reset."))
        self.assertFalse(og.detect_subscription_exhaustion("Configure quota schema for billing dashboard"))

        # Multi-shape quota telemetry extraction
        critical_shapes = [
            {"model_quota": [{"display_name": "Gemini 4 Carbon", "remaining_percentage": 2.5, "refreshes_in_seconds": 5400}]},
            {"modelQuota": [{"model": "Gemini 4 Neon", "used_percentage": 97.5}]},
            {"usage": {"models": [{"name": "G-H", "remainingPercentage": 3.0, "reset_in_seconds": 1800}]}},
            {"quota": {"five_hour": {"used_percentage": 98.0, "reset_in_seconds": 1800}, "weekly": {"used_percentage": 40.0}}},
            {"quota": {"5h": {"used_percentage": 50.0}, "1w": {"used_percentage": 97.0}}},
            {"remaining_pct": 0.0, "ts": int(time.time() * 1000)},
        ]
        for shape in critical_shapes:
            with self.subTest(shape=shape):
                tel = og.evaluate_quota_telemetry(shape)
                self.assertTrue(tel["has_telemetry"])
                self.assertTrue(tel["is_critical"])
                self.assertFalse(tel["stale"])
                self.assertLessEqual(tel["remaining_pct"], 3.0)

        # Non-critical > 3.0% and boundary 3.1%
        for ok_shape in (
            {"model_quota": [{"display_name": "Gemini 4 Hydrogen", "remaining_percentage": 15.0}]},
            {"model_quota": [{"display_name": "Gemini 4 Hydrogen", "remaining_percentage": 3.1}]},
            {"quota": {"five_hour": {"used_percentage": 85.0}}},
        ):
            with self.subTest(ok_shape=ok_shape):
                tel = og.evaluate_quota_telemetry(ok_shape)
                self.assertTrue(tel["has_telemetry"])
                self.assertFalse(tel["is_critical"])

        # Env var overrides: ASW_CRITICAL_QUOTA_PCT and ASW_QUOTA_REMAINING_PCT
        with mock.patch.dict(os.environ, {"ASW_CRITICAL_QUOTA_PCT": "5.0", "ASW_QUOTA_REMAINING_PCT": "4.5"}):
            tel_env = og.evaluate_quota_telemetry(None)
            self.assertTrue(tel_env["is_critical"])
            self.assertEqual(tel_env["remaining_pct"], 4.5)
            self.assertEqual(tel_env["critical_threshold_pct"], 5.0)

        # Stale snapshot (> 1800s old) must be ignored
        stale_snap = {
            "ts": int((time.time() - 2000) * 1000),
            "remaining_pct": 1.0,
        }
        tel_stale = og.evaluate_quota_telemetry(stale_snap)
        self.assertTrue(tel_stale["stale"])
        self.assertFalse(tel_stale["is_critical"])
        self.assertIsNone(tel_stale["remaining_pct"])

        # evaluate_omniroute_fallback + build_consent_prompt critical quota behavior
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / ".asw" / "state" / "omniroute_consent.json"
            snap_path = tmp_path / "quota-snap.json"
            snap_path.write_text(
                json.dumps({
                    "ts": int(time.time() * 1000),
                    "remaining_pct": 2.5,
                    "reset_in_seconds": 3600,
                    "model": "G-C (High) 4",
                }),
                encoding="utf-8",
            )

            # Default / English prompt: 100% pure English ("Your quota has reached a critical minimum...")
            res = og.evaluate_omniroute_fallback(
                "task-crit-1",
                quota_snapshot=snap_path,
                auto_switch=True,
                state_path=state_path,
            )
            self.assertFalse(res["auto_switched"])
            self.assertFalse(res["reroute_allowed"])
            self.assertEqual(res["status"], "AWAITING_USER_CONSENT")
            self.assertTrue(res["critical_quota_detected"])
            self.assertEqual(res["trigger_reason"], "critical_quota_minimum")
            self.assertEqual(res["language"], "en")
            prompt = res["consent_prompt"]
            self.assertEqual(prompt["language"], "en")
            self.assertTrue(prompt["question"].startswith("Your quota has reached a critical minimum"))
            self.assertIn("2.5% remaining", prompt["question"])
            opt_ids = [o["id"] for o in prompt["options"]]
            self.assertEqual(opt_ids, ["decline_preserve_privacy", "approve_local_only", "approve_free_cloud"])
            prompt_json = json.dumps(prompt)
            self.assertNotIn("Vaše kvóta", prompt_json)
            self.assertNotIn("zbývá", prompt_json)
            self.assertIn("Select auto-detected local model", prompt_json)
            self.assertIn("Enter custom IP address / URL for local model", prompt_json)

            # Czech prompt auto-detection + --lang cs localization
            res_cs = og.evaluate_omniroute_fallback(
                "task-crit-cs",
                quota_snapshot=snap_path,
                user_prompt="Oprav chybu v přihlášení",
                state_path=state_path,
            )
            self.assertEqual(res_cs["language"], "cs")
            self.assertTrue(res_cs["consent_prompt"]["question"].startswith("Vaše kvóta dosáhla kritického minima"))
            self.assertIn("2.5%", res_cs["consent_prompt"]["question"])

            # Non-Czech European prompt falls back to pure English (never Czech)
            res_es = og.evaluate_omniroute_fallback(
                "task-crit-es",
                quota_snapshot=snap_path,
                user_prompt="Arregla el error de autenticación",
                state_path=state_path,
            )
            self.assertEqual(res_es["language"], "en")
            self.assertTrue(res_es["consent_prompt"]["question"].startswith("Your quota has reached a critical minimum"))
            self.assertNotIn("Vaše kvóta", json.dumps(res_es))

            # CLI --check --remaining-pct 2.5 --json (default English)
            cli_crit = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--check",
                    "--remaining-pct",
                    "2.5",
                    "--state-path",
                    str(state_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(cli_crit.returncode, 0, cli_crit.stdout + cli_crit.stderr)
            cli_data = json.loads(cli_crit.stdout)
            self.assertFalse(cli_data["auto_switched"])
            self.assertTrue(cli_data["critical_quota_detected"])
            self.assertEqual(cli_data["trigger_reason"], "critical_quota_minimum")
            self.assertEqual(cli_data["language"], "en")
            self.assertTrue(cli_data["consent_prompt"]["question"].startswith("Your quota has reached a critical minimum"))
            self.assertNotIn("Vaše kvóta", cli_crit.stdout)

            # CLI --check --remaining-pct 2.5 --lang cs --json
            cli_crit_cs = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--check",
                    "--remaining-pct",
                    "2.5",
                    "--lang",
                    "cs",
                    "--state-path",
                    str(state_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(cli_crit_cs.returncode, 0, cli_crit_cs.stdout + cli_crit_cs.stderr)
            cli_cs_data = json.loads(cli_crit_cs.stdout)
            self.assertEqual(cli_cs_data["language"], "cs")
            self.assertTrue(cli_cs_data["consent_prompt"]["question"].startswith("Vaše kvóta dosáhla kritického minima"))

            # CLI --check --quota-snapshot <path> --json
            cli_snap = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--check",
                    "--quota-snapshot",
                    str(snap_path),
                    "--state-path",
                    str(state_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(cli_snap.returncode, 0, cli_snap.stdout + cli_snap.stderr)
            self.assertTrue(json.loads(cli_snap.stdout)["critical_quota_detected"])

            # Negative CLI: --remaining-pct 25.0 -> critical_quota_detected=False
            cli_ok = subprocess.run(
                [
                    sys.executable,
                    str(GUARD_SCRIPT),
                    "--check",
                    "--remaining-pct",
                    "25.0",
                    "--state-path",
                    str(state_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(cli_ok.returncode, 0, cli_ok.stdout + cli_ok.stderr)
            ok_data = json.loads(cli_ok.stdout)
            self.assertFalse(ok_data["critical_quota_detected"])
            self.assertEqual(ok_data["trigger_reason"], "subscription_exhausted")

    def test_m6_statusline_snapshot_hook_preinvocation_and_stop_capture(self):
        """M6: Statusline writes atomic snapshot, PreInvocation warns on invocationNum >= 1, Stop captures 429."""
        import time

        scripts_dir = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts"
        status_script = scripts_dir / "asw-statusline.mjs"
        hook_script = scripts_dir / "asw-hook.mjs"
        stop_script = scripts_dir / "asw-stop-check.mjs"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_dir = tmp_path / "ws"
            (ws_dir / ".asw" / "plans").mkdir(parents=True)
            (ws_dir / ".asw" / "plans" / "active.md").write_text(
                "---\nstatus: in-progress\n---\n- [x] Step 1\n- [ ] Step 2\n",
                encoding="utf-8",
            )
            snap_path = tmp_path / "snap" / "quota-snapshot.json"
            alert_path = tmp_path / "snap" / "alert-state.json"

            base_env = dict(os.environ)
            base_env["FORCE_COLOR"] = "0"
            base_env["NO_COLOR"] = "1"
            base_env["ASW_QUOTA_SNAPSHOT_PATH"] = str(snap_path)
            base_env["ASW_QUOTA_ALERT_STATE_PATH"] = str(alert_path)
            base_env.pop("ASW_CRITICAL_QUOTA_PCT", None)
            base_env.pop("ASW_QUOTA_REMAINING_PCT", None)

            # 1. Statusline renders and persists secret-free snapshot atomically
            raw_secret = "sk-ant-secret1234567890abcdef"
            sl_payload = {
                "model": {"display_name": f"Gemini 4 Carbon (High) {raw_secret}"},
                "context_window": {"used_percentage": 40, "context_window_size": 1000000},
                "model_quota": [
                    {
                        "display_name": "Gemini 4 Carbon (High)",
                        "remaining_percentage": 2.5,
                        "refreshes_in_seconds": 3600,
                    }
                ],
            }
            sl_res = subprocess.run(
                ["node", str(status_script)],
                input=json.dumps(sl_payload),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(sl_res.returncode, 0, sl_res.stderr)
            self.assertIn("G-C (High) 4", sl_res.stdout)
            self.assertTrue(snap_path.is_file(), "asw-statusline.mjs must persist quota snapshot")
            snap_text = snap_path.read_text(encoding="utf-8")
            self.assertNotIn(raw_secret, snap_text)
            snap_json = json.loads(snap_text)
            self.assertEqual(snap_json["remaining_pct"], 2.5)
            self.assertEqual(snap_json["reset_in_seconds"], 3600)

            # 2. PreInvocation on invocationNum=2 (>1) detects <=3% snapshot and injects English systemMessage + user_markdown
            hook_turn2 = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-1",
                    "cwd": str(ws_dir),
                    "lastUserInput": "continue implementation",
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(hook_turn2.returncode, 0, hook_turn2.stderr)
            turn2_out = json.loads(hook_turn2.stdout)
            steps2 = turn2_out.get("injectSteps", [])
            self.assertTrue(any("systemMessage" in s for s in steps2), f"Expected systemMessage in {turn2_out}")
            sys_obj2 = next(s["systemMessage"] for s in steps2 if "systemMessage" in s)
            self.assertIn("omniroute_guard.py --discover-local", sys_obj2["systemMessage"])
            self.assertIn("Present `ask_question` in the user's task language (default English)", sys_obj2["systemMessage"])
            self.assertIn("Your quota has reached a critical minimum", sys_obj2["systemMessage"])
            self.assertNotIn("Vaše kvóta", sys_obj2["systemMessage"])
            user_md2 = sys_obj2.get("metadata", {}).get("user_markdown", "")
            self.assertTrue(user_md2.startswith("Your quota has reached a critical minimum"), f"Got: {user_md2}")
            self.assertIn("2.5% remaining", user_md2)
            self.assertNotIn("Vaše kvóta", user_md2)
            self.assertEqual(sys_obj2.get("metadata", {}).get("language"), "en")

            # 2b. Czech task prompt triggers Czech user_markdown + --lang cs guidance
            hook_turn2_cs = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-1-cs",
                    "cwd": str(ws_dir),
                    "lastUserInput": "Oprav chybu v přihlášení",
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(hook_turn2_cs.returncode, 0, hook_turn2_cs.stderr)
            sys_obj_cs = next(
                s["systemMessage"] for s in json.loads(hook_turn2_cs.stdout).get("injectSteps", []) if "systemMessage" in s
            )
            self.assertEqual(sys_obj_cs["metadata"]["language"], "cs")
            self.assertTrue(sys_obj_cs["metadata"]["user_markdown"].startswith("Vaše kvóta dosáhla kritického minima"))
            self.assertIn("--lang cs", sys_obj_cs["systemMessage"])

            # 3. Same conversationId + same bucket suppresses duplicate alert on turn 3
            hook_turn3 = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 3,
                    "conversationId": "conv-1",
                    "cwd": str(ws_dir),
                    "lastUserInput": "next step",
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(hook_turn3.returncode, 0, hook_turn3.stderr)
            self.assertEqual(json.loads(hook_turn3.stdout), {})

            # 4. PreInvocation on invocationNum=1 with new conversationId emits userMessage + systemMessage
            hook_turn1 = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 1,
                    "conversationId": "conv-2",
                    "cwd": str(ws_dir),
                    "lastUserInput": "/asw-loop fix bug",
                    "skipRouter": True,
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(hook_turn1.returncode, 0, hook_turn1.stderr)
            turn1_out = json.loads(hook_turn1.stdout)
            steps1 = turn1_out.get("injectSteps", [])
            self.assertIn("userMessage", steps1[0])
            self.assertTrue(any("systemMessage" in s for s in steps1))

            # 5. safeMode suppresses critical quota injection
            hook_safe = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-safe",
                    "safeMode": True,
                    "cwd": str(ws_dir),
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(hook_safe.returncode, 0)
            self.assertEqual(json.loads(hook_safe.stdout), {})

            # 6. Recorded task consent suppresses critical alert for subsequent conversations
            og = _load_guard()
            og.record_consent_decision(
                "conv-consented",
                "decline_preserve_privacy",
                state_path=ws_dir / ".asw" / "state" / "omniroute_consent.json",
            )
            hook_consented = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-consented",
                    "taskId": "conv-consented",
                    "cwd": str(ws_dir),
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(hook_consented.returncode, 0)
            self.assertEqual(json.loads(hook_consented.stdout), {})

            # 7. Stale snapshot (> 30 min old) and healthy snapshot (15%) do not alert
            snap_path.write_text(
                json.dumps({"ts": int((time.time() - 2000) * 1000), "remaining_pct": 1.0}),
                encoding="utf-8",
            )
            hook_stale = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({"invocationNum": 2, "conversationId": "conv-stale", "cwd": str(ws_dir)}),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(json.loads(hook_stale.stdout), {})

            snap_path.write_text(
                json.dumps({"ts": int(time.time() * 1000), "remaining_pct": 15.0}),
                encoding="utf-8",
            )
            hook_ok = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({"invocationNum": 2, "conversationId": "conv-healthy", "cwd": str(ws_dir)}),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(json.loads(hook_ok.stdout), {})

            # 8. asw-stop-check.mjs: ERROR non-quota must NOT write quota checkpoint
            ckpt_file = ws_dir / ".asw" / "state" / "quota-exhausted-checkpoint.json"
            stop_non_quota = subprocess.run(
                ["node", str(stop_script)],
                input=json.dumps({
                    "cwd": str(ws_dir),
                    "fullyIdle": True,
                    "terminationReason": "ERROR",
                    "error": "Socket hang up",
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(stop_non_quota.returncode, 0)
            self.assertEqual(json.loads(stop_non_quota.stdout), {"decision": ""})
            self.assertFalse(ckpt_file.exists())

            # 9. asw-stop-check.mjs: ERROR with quota exhaustion writes checkpoint and still outputs {"decision": ""}
            stop_quota = subprocess.run(
                ["node", str(stop_script)],
                input=json.dumps({
                    "cwd": str(ws_dir),
                    "fullyIdle": True,
                    "terminationReason": "ERROR",
                    "error": "Your quota has reached 0% (429 RESOURCE_EXHAUSTED)",
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(stop_quota.returncode, 0, stop_quota.stderr)
            self.assertEqual(json.loads(stop_quota.stdout), {"decision": ""})
            self.assertTrue(ckpt_file.is_file(), "Stop hook must write quota-exhausted-checkpoint.json on 429")
            ckpt_data = json.loads(ckpt_file.read_text(encoding="utf-8"))
            self.assertTrue(ckpt_data["exhaustion_detected"])
            self.assertTrue(ckpt_data["critical_quota_detected"])
            self.assertEqual(ckpt_data["remaining_pct"], 0)
            self.assertEqual(ckpt_data["active_plan"], "active.md")

            # 10. Next PreInvocation picks up quota-exhausted-checkpoint.json (even when snapshot file is absent)
            snap_path.unlink()
            hook_after_429 = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-after-429",
                    "cwd": str(ws_dir),
                }),
                env=base_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(hook_after_429.returncode, 0, hook_after_429.stderr)
            after_out = json.loads(hook_after_429.stdout)
            after_steps = after_out.get("injectSteps", [])
            self.assertTrue(any("systemMessage" in s for s in after_steps), f"Expected systemMessage after 429 checkpoint: {after_out}")

    def test_p3_d1_unicode_czech_keyword_lang_metadata_and_active_model_quota(self):
        """P3 & D1: Unicode Czech boundary ('úkol: zálohuj databázi'), cs-cz env/lang parity, English fallback language='en', and active model quota priority."""
        import time

        og = _load_guard()
        scripts_dir = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts"
        hook_script = scripts_dir / "asw-hook.mjs"

        # P3b: omniroute_guard cs-cz / cs_cz normalization and English fallback metadata alignment
        for locale_tag in ("cs-cz", "cs_cz", "cs-CZ", "cz"):
            self.assertEqual(og.detect_prompt_language(lang=locale_tag), "cs")
            with mock.patch.dict(os.environ, {"ASW_UI_LANG": locale_tag}):
                self.assertEqual(og.detect_prompt_language("Continue task"), "cs")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_dir = tmp_path / "ws"
            ws_dir.mkdir(parents=True)
            state_path = tmp_path / "consent.json"
            snap_path = tmp_path / "quota-snapshot.json"
            alert_path = tmp_path / "alert-state.json"

            # Non-CS/EN explicit lang="es" renders English text AND reports language="en"
            consent_es = og.build_consent_prompt(
                "t-es",
                remaining_pct=2.0,
                critical_quota_detected=True,
                lang="es",
            )
            self.assertEqual(consent_es["language"], "en")
            self.assertTrue(consent_es["question"].startswith("Your quota has reached a critical minimum"))

            eval_es = og.evaluate_omniroute_fallback("t-es", remaining_pct=2.0, lang="es", state_path=state_path)
            self.assertEqual(eval_es["language"], "en")
            self.assertEqual(eval_es["consent_prompt"]["language"], "en")

            # P3a: Unicode boundary in asw-hook.mjs detects 'úkol: zálohuj databázi' as Czech
            snap_path.write_text(
                json.dumps({"ts": int(time.time() * 1000), "remaining_pct": 2.0, "reset_in_seconds": 600}),
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["ASW_QUOTA_SNAPSHOT_PATH"] = str(snap_path)
            env["ASW_QUOTA_ALERT_STATE_PATH"] = str(alert_path)
            env.pop("ASW_UI_LANG", None)

            proc_ukol = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-ukol",
                    "cwd": str(ws_dir),
                    "lastUserInput": "úkol: zálohuj databázi",
                }),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(proc_ukol.returncode, 0, proc_ukol.stderr)
            sys_ukol = next(s["systemMessage"] for s in json.loads(proc_ukol.stdout)["injectSteps"] if "systemMessage" in s)
            self.assertEqual(sys_ukol["metadata"]["language"], "cs")
            self.assertTrue(sys_ukol["metadata"]["user_markdown"].startswith("Vaše kvóta dosáhla kritického minima"))

            # D1: Direct multi-model PreInvocation payload prefers active payload.modelName over lower unrelated model rows
            snap_path.unlink()
            proc_d1_ok = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-d1-ok",
                    "cwd": str(ws_dir),
                    "modelName": "gemini-4-carbon",
                    "model_quota": [
                        {"id": "gemini-4-carbon", "remaining_percentage": 42.0},
                        {"id": "claude-opus-5-5", "remaining_percentage": 1.5},
                    ],
                }),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(proc_d1_ok.returncode, 0, proc_d1_ok.stderr)
            self.assertEqual(json.loads(proc_d1_ok.stdout), {})

            proc_d1_crit = subprocess.run(
                ["node", str(hook_script)],
                input=json.dumps({
                    "invocationNum": 2,
                    "conversationId": "conv-d1-crit",
                    "cwd": str(ws_dir),
                    "modelName": "gemini-4-carbon",
                    "model_quota": [
                        {"id": "gemini-4-carbon", "remaining_percentage": 2.0},
                        {"id": "gemini-4-hydrogen", "remaining_percentage": 85.0},
                    ],
                }),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(proc_d1_crit.returncode, 0, proc_d1_crit.stderr)
            steps_d1 = json.loads(proc_d1_crit.stdout).get("injectSteps", [])
            self.assertTrue(any("systemMessage" in s for s in steps_d1))
            sys_d1 = next(s["systemMessage"] for s in steps_d1 if "systemMessage" in s)
            self.assertEqual(sys_d1["metadata"]["remaining_pct"], 2.0)


if __name__ == "__main__":
    unittest.main()
