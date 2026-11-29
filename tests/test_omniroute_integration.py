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


if __name__ == "__main__":
    unittest.main()
