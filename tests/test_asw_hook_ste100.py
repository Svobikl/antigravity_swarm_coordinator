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

"""RED-to-GREEN verification suite for ASD-STE100 compressed directives in asw-hook.mjs (M7)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AG_SCRIPTS = REPO_ROOT / ".antigravity" / "scripts"
TOON_SCRIPT = AG_SCRIPTS / "toon_codec.py"
HOOK_SCRIPT = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-hook.mjs"
BASELINE_PATH = REPO_ROOT / ".asw" / "evidence" / "token-compression-baseline.json"

if str(AG_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(AG_SCRIPTS))

import toon_codec as tc  # noqa: E402

EXPECTED_DIRECTIVE_HEADERS = {
    "PLAN_DIRECTIVE": "ASW PLAN MODE ENABLED!",
    "GOAL_DIRECTIVE": "ASW GOAL MODE ENABLED!",
    "START_WORK_DIRECTIVE": "ASW START-WORK MODE ENABLED!",
    "CLEANUP_DIRECTIVE": "ASW CLEANUP MODE ENABLED!",
    "LOOP_DIRECTIVE": "ASW LOOP MODE ENABLED!",
    "REVIEW_DIRECTIVE": "ASW REVIEW MODE ENABLED!",
    "CONSULTATION_DIRECTIVE": "ASW CONSULTATION / MODE 1 ENABLED!",
    "TEST_GUI_DIRECTIVE": "ASW TEST-GUI MODE ENABLED!",
}

MANDATORY_TERMS = (
    "Zero Heuristic Substitution",
    "User Intent & Anti-Shortcut Contract",
    "Golden Reference",
    "Enforce Mandatory Rendered DOM",
    "Shadow-Root",
    "BLOCKED_ON_HARDWARE_AUTH",
    "3-Strike",
    "--scan-public-repo",
    "--assert-asset-version",
    "MANDATORY SUBAGENT & MODEL-TIER ESCALATION GATE",
    "invoke_subagent",
    "asw-planner",
    "asw-implementer",
    "asw-reviewer",
    "Gemini 4 Carbon",
    "Gemini 4 Neon",
    "Gemini 4 Helium",
    "Claude Opus 5.5",
    "rtk",
    "rtk-token-killer",
    "RED-to-GREEN",
    "<= 250",
    "<frozen-after-approval>",
    "I/O & Edge-Case Matrix",
    "## Review Triage Log",
    "blind-hunter",
    "edge-case-hunter",
    "verification-gap",
    "intent-alignment",
    "opus-cross-family",
)

FORBIDDEN_TERMS_GLOBAL = (
    "Argon",
    "Hydr" + "ogen",
    "Custom element doesn't exist",
    "Unhandled Runtime Error",
    "Verdict: GUI_FAILED",
)


class TestAswHookSte100(unittest.TestCase):
    def test_negative_ste100_linter_rejects_fillers_and_long_sentences(self):
        """Negative check: lint_ste100_text rejects filler phrases and >22 prose-word sentences."""
        for filler in ("In order to finish, run tests.", "Please note that rules apply.", "Make sure to check logs."):
            res = tc.lint_ste100_text(filler, max_words_per_bullet=22)
            self.assertFalse(res["ok"], f"Expected filler rejection for: {filler}")
            self.assertTrue(any(v["category"] == "banned_filler" for v in res["violations"]))

        long_line = "- " + " ".join(f"token{i}" for i in range(23)) + "."
        res_long = tc.lint_ste100_text(long_line, max_words_per_bullet=22)
        self.assertFalse(res_long["ok"])
        self.assertEqual(res_long["violations"][0]["category"], "sentence_too_long")
        self.assertEqual(res_long["max_prose_words_seen"], 23)

    def test_hook_directives_pass_ste100_cli_with_zero_violations(self):
        """CLI --lint-ste100 must exit 0 with ok=True and 0 violations across all 8 directives."""
        proc = subprocess.run(
            [sys.executable, str(TOON_SCRIPT), "--lint-ste100", str(HOOK_SCRIPT), "--max-words", "22", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"STE-100 lint failed:\n{proc.stdout}\n{proc.stderr}")
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["total_violations"], 0)
        self.assertEqual(report["directive_count"], 8)
        self.assertLessEqual(report["max_prose_words_seen"], 22)
        for name in EXPECTED_DIRECTIVE_HEADERS:
            self.assertIn(name, report["directives"])
            self.assertTrue(report["directives"][name]["ok"], f"{name} failed STE-100: {report['directives'][name]}")

    def test_hook_directives_achieve_at_least_30_percent_token_reduction(self):
        """Sum of estimate_tokens across the 8 static directives must cut >= 30.0% vs 3548 baseline."""
        baseline_tokens = 3548
        if BASELINE_PATH.is_file():
            baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(int(baseline["hook_directives_before"]["total_est_tokens"]), baseline_tokens)

        source = HOOK_SCRIPT.read_text(encoding="utf-8")
        directives = tc._extract_mjs_directives(source)
        self.assertEqual(set(directives.keys()), set(EXPECTED_DIRECTIVE_HEADERS.keys()))

        after_tokens = sum(tc.estimate_tokens(text) for text in directives.values())
        saved_pct = ((baseline_tokens - after_tokens) / baseline_tokens) * 100.0
        self.assertGreaterEqual(
            saved_pct,
            30.0,
            f"Expected >= 30.0% token reduction vs {baseline_tokens}, got {after_tokens} ({saved_pct:.2f}%)",
        )
        self.assertLessEqual(after_tokens, 2480)

    def test_all_headers_mandatory_terms_and_forbidden_terms_enforced(self):
        """100% gate/header preservation and forbidden-term exclusion across asw-hook.mjs."""
        source = HOOK_SCRIPT.read_text(encoding="utf-8")
        directives = tc._extract_mjs_directives(source)
        self.assertEqual(set(directives.keys()), set(EXPECTED_DIRECTIVE_HEADERS.keys()))

        for name, header in EXPECTED_DIRECTIVE_HEADERS.items():
            self.assertIn(header, directives[name], f"{name} missing exact header {header!r}")

        for term in MANDATORY_TERMS:
            self.assertIn(term, source, f"asw-hook.mjs missing mandatory term {term!r}")

        for forbidden in FORBIDDEN_TERMS_GLOBAL:
            self.assertNotIn(forbidden, source, f"asw-hook.mjs must not contain forbidden term {forbidden!r}")

        self.assertNotIn("RED-to-GREEN", directives["CONSULTATION_DIRECTIVE"])

    def test_node_syntax_and_routing_behavior_preserved(self):
        """node --check passes and all 8 command routes emit their expected directive headers."""
        chk = subprocess.run(["node", "--check", str(HOOK_SCRIPT)], capture_output=True, text=True, timeout=10)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        prompts = [
            ("/asw-plan Build API", "ASW PLAN MODE ENABLED!"),
            ("/asw-goal Ship feature", "ASW GOAL MODE ENABLED!"),
            ("/asw-start-work my-plan", "ASW START-WORK MODE ENABLED!"),
            ("/asw-cleanup src/app.py", "ASW CLEANUP MODE ENABLED!"),
            ("/asw-loop Fix parser", "ASW LOOP MODE ENABLED!"),
            ("/asw-review", "ASW REVIEW MODE ENABLED!"),
            ("/asw How does caching work?", "ASW CONSULTATION / MODE 1 ENABLED!"),
            ("asw-test-gui verify localhost", "ASW TEST-GUI MODE ENABLED!"),
        ]
        for prompt, expected_header in prompts:
            proc = subprocess.run(
                ["node", str(HOOK_SCRIPT)],
                input=json.dumps({"invocationNum": 1, "lastUserInput": prompt, "cwd": str(REPO_ROOT)}),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            msg = json.loads(proc.stdout)["injectSteps"][0]["userMessage"]
            self.assertIn(expected_header, msg)

    def _run_hook(self, prompt: str, extra_env: dict[str, str] | None = None) -> dict[str, object]:
        env = dict(os.environ)
        env.pop("ASW_DECISION_MODEL_ENABLED", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            ["node", str(HOOK_SCRIPT)],
            input=json.dumps({"invocationNum": 1, "lastUserInput": prompt, "cwd": str(REPO_ROOT)}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_m4_reference_product_recon_gate_positive(self):
        """M4: Figurative analogies inject Opt-In ask_question gate; explicit REA/artifacts inject Direct gate."""
        opt_in_prompts = (
            ("/asw chci aby to vypadalo a fungovalo jako Raycast", "reference-raycast.md"),
            ("/asw-plan tato funkcionalita by měla být podobná Notion", "reference-notion.md"),
            ("/asw build a command palette like Linear", "reference-linear.md"),
        )
        for prompt, expected_out_file in opt_in_prompts:
            with self.subTest(prompt=prompt, mode="opt_in"):
                data = self._run_hook(prompt)
                msg = data["injectSteps"][0]["userMessage"]
                self.assertIn("ASW REFERENCE-PRODUCT RECON GATE", msg)
                self.assertIn("AUTO-ACTIVATED SUB-SKILLS & DOMAIN SKILLS:", msg)
                self.assertLess(
                    msg.index("ASW REFERENCE-PRODUCT RECON GATE"),
                    msg.index("AUTO-ACTIVATED SUB-SKILLS & DOMAIN SKILLS:"),
                )

                skills_idx = msg.index("AUTO-ACTIVATED SUB-SKILLS & DOMAIN SKILLS:")
                skills_block = msg[skills_idx:]
                self.assertIn("rea-reference-recon", skills_block)

                gate_blocks = [
                    p for p in msg.split("\n\n") if p.startswith("ASW REFERENCE-PRODUCT RECON GATE")
                ]
                self.assertEqual(len(gate_blocks), 1, f"Expected single gate block in:\n{msg}")
                gate_block = gate_blocks[0]

                for required in (
                    "Opt-In",
                    "ask_question",
                    "(Recommended)",
                    "rea_bridge.py --recon",
                    f'--output ".asw/evidence/{expected_out_file}"',
                    "FALLBACK_REQUIRED",
                    "### Reference Product Parity",
                    "<frozen-after-approval>",
                ):
                    self.assertIn(required, gate_block)

                self.assertLessEqual(
                    len(gate_block.split()),
                    55,
                    f"Gate block exceeded 55 words ({len(gate_block.split())}):\n{gate_block}",
                )
                lint = tc.lint_ste100_text(gate_block, max_words_per_bullet=22)
                self.assertTrue(lint["ok"], f"Gate block failed STE-100 lint: {lint}")

        direct_prompts = (
            ('/asw Analyzuj "/Applications/Slack.app" přes rea', "reference-applications-slack-app.md"),
            ("/asw-plan vytvoř editor jako Notion --with-rea", "reference-notion.md"),
        )
        for prompt, expected_out_file in direct_prompts:
            with self.subTest(prompt=prompt, mode="direct"):
                data = self._run_hook(prompt)
                msg = data["injectSteps"][0]["userMessage"]
                gate_blocks = [
                    p for p in msg.split("\n\n") if p.startswith("ASW REFERENCE-PRODUCT RECON GATE")
                ]
                self.assertEqual(len(gate_blocks), 1, f"Expected single gate block in:\n{msg}")
                gate_block = gate_blocks[0]
                self.assertIn("Direct", gate_block)
                self.assertNotIn("ask_question", gate_block)
                self.assertIn(f'--output ".asw/evidence/{expected_out_file}"', gate_block)
                self.assertLessEqual(len(gate_block.split()), 55)
                lint = tc.lint_ste100_text(gate_block, max_words_per_bullet=22)
                self.assertTrue(lint["ok"], f"Direct gate block failed STE-100 lint: {lint}")

    def test_m5_reference_product_recon_gate_negative_and_bypasses(self):
        """M5: Non-reference, consultation, --no-rea, disabled router, and synthetic cascade never inject REA gate."""
        # 1. False-positive analogy ("jako např. int nebo string")
        msg_fp = self._run_hook("/asw přidej parametr jako např. int nebo string")["injectSteps"][0]["userMessage"]
        self.assertNotIn("ASW REFERENCE-PRODUCT RECON GATE", msg_fp)
        self.assertNotIn("rea-reference-recon", msg_fp)

        # 2. Consultation questions ("/asw Jak funguje REA?" and "/asw Jak funguje rea-agents?")
        for consult_prompt in ("/asw Jak funguje REA?", "/asw Jak funguje rea-agents?"):
            msg_consult = self._run_hook(consult_prompt)["injectSteps"][0]["userMessage"]
            self.assertIn("ASW CONSULTATION / MODE 1 ENABLED!", msg_consult)
            self.assertNotIn("ASW REFERENCE-PRODUCT RECON GATE", msg_consult)
            self.assertNotIn("rea-reference-recon", msg_consult)

        # 3. Explicit --no-rea bypass
        msg_no_rea = self._run_hook("/asw-plan vytvoř editor jako Notion --no-rea")["injectSteps"][0]["userMessage"]
        self.assertIn("ASW PLAN MODE ENABLED!", msg_no_rea)
        self.assertNotIn("ASW REFERENCE-PRODUCT RECON GATE", msg_no_rea)
        self.assertNotIn("rea-reference-recon", msg_no_rea)

        # 4. Router disabled via ASW_DECISION_MODEL_ENABLED=0
        msg_disabled = self._run_hook(
            "/asw vytvoř editor jako Notion",
            extra_env={"ASW_DECISION_MODEL_ENABLED": "0"},
        )["injectSteps"][0]["userMessage"]
        self.assertNotIn("ASW REFERENCE-PRODUCT RECON GATE", msg_disabled)

        # 5. Synthetic cascading guard
        synthetic_out = self._run_hook("ASW REFERENCE-PRODUCT RECON GATE (Target: Raycast): ...")
        self.assertEqual(synthetic_out, {})

    def test_m5_xhigh_and_adaptive_effort_hook_injection_ste100(self):
        """M5: asw_xhigh variants emit LOOP_DIRECTIVE + FULL-HIGH/XHIGH LOCKED (asw_xhigh); adaptive routing respects STE-100 and toggle=0."""
        xhigh_variants = (
            "asw_xhigh fix typo in README",
            "/asw_xhigh fix typo in README",
            "asw-xhigh fix typo in README",
            "/asw-xhigh fix typo in README",
            "swarmwork_xhigh fix typo in README",
            "swarmwork-xhigh fix typo in README",
            "asw xhigh fix typo in README",
            "/asw fix typo in README --xhigh",
        )
        for prompt in xhigh_variants:
            with self.subTest(xhigh_prompt=prompt):
                data = self._run_hook(prompt)
                msg = data["injectSteps"][0]["userMessage"]
                self.assertIn("ASW LOOP MODE ENABLED!", msg)
                self.assertIn("FULL-HIGH/XHIGH LOCKED (asw_xhigh)", msg)
                self.assertIn("full_quad_frontier", msg)
                self.assertIn("xhigh", msg)
                self.assertIn("--effort xhigh", msg)

                effort_blocks = [p for p in msg.split("\n\n") if p.startswith("ADAPTIVE EFFORT ROUTING")]
                self.assertEqual(len(effort_blocks), 1)
                lint = tc.lint_ste100_text(effort_blocks[0], max_words_per_bullet=22)
                self.assertTrue(lint["ok"], f"XHIGH effort block failed STE-100: {lint}")

        # Standard /asw trivial edit emits C0_NANO + solo_fast + STE-100 compliant effort block
        nano_data = self._run_hook("/asw Fix typo in README")
        nano_msg = nano_data["injectSteps"][0]["userMessage"]
        self.assertIn("ASW LOOP MODE ENABLED!", nano_msg)
        self.assertNotIn("FULL-HIGH/XHIGH LOCKED", nano_msg)
        self.assertIn("C0_NANO", nano_msg)
        self.assertIn("solo_fast", nano_msg)
        self.assertIn("Gemini 4 Helium (Low)", nano_msg)
        self.assertIn("--effort low", nano_msg)
        nano_blocks = [p for p in nano_msg.split("\n\n") if p.startswith("ADAPTIVE EFFORT ROUTING")]
        self.assertEqual(len(nano_blocks), 1)
        nano_lint = tc.lint_ste100_text(nano_blocks[0], max_words_per_bullet=22)
        self.assertTrue(nano_lint["ok"], f"Nano effort block failed STE-100: {nano_lint}")

        # Quoted asw_xhigh in consultation question stays consultation without XHIGH lock
        quoted_msg = self._run_hook('/asw explain what "asw_xhigh" does?')["injectSteps"][0]["userMessage"]
        self.assertIn("ASW CONSULTATION / MODE 1 ENABLED!", quoted_msg)
        self.assertNotIn("FULL-HIGH/XHIGH LOCKED", quoted_msg)

        # Toggle isolation: ASW_ADAPTIVE_EFFORT_ENABLED=0 suppresses adaptive effort block
        off_msg = self._run_hook("/asw Fix typo in README", extra_env={"ASW_ADAPTIVE_EFFORT_ENABLED": "0"})["injectSteps"][0]["userMessage"]
        self.assertIn("ASW LOOP MODE ENABLED!", off_msg)
        self.assertNotIn("ADAPTIVE EFFORT ROUTING", off_msg)

    def test_m1_m2_freshness_aware_decision_router_resolution(self):
        """M1/M2/D1/D4: asw-hook.mjs picks freshest capable decision_router.py (stale or large legacy repo copy yields; fresh capable stub wins) with isolated quota paths."""
        import tempfile
        import time

        core_router = REPO_ROOT / "core_framework" / "scripts" / "decision_router.py"
        core_mtime = core_router.stat().st_mtime

        def _iso_env(base_dir: Path) -> dict[str, str]:
            env = dict(os.environ)
            env.pop("ASW_DECISION_MODEL_ENABLED", None)
            env["ASW_QUOTA_SNAPSHOT_PATH"] = str(base_dir / "missing-quota-snapshot.json")
            env["ASW_QUOTA_ALERT_STATE_PATH"] = str(base_dir / "quota-alert-state.json")
            return env

        # M1: Temp repo with older .antigravity/scripts/decision_router.py lacking effort_routing
        with tempfile.TemporaryDirectory() as tmp_old:
            temp_repo = Path(tmp_old)
            stale_dir = temp_repo / ".antigravity" / "scripts"
            stale_dir.mkdir(parents=True)
            stale_router = stale_dir / "decision_router.py"
            stale_router.write_text(
                "import json, sys\n"
                "print(json.dumps({'enabled': True, 'status': 'enabled', 'execution_mode': 'mode_3', "
                "'recommended_tier': 'carbon_plan_research', 'requires_subagent_plan_wave': True, "
                "'selected_skills': [], 'auto_subskills': []}))\n",
                encoding="utf-8",
            )
            older_ts = core_mtime - 60.0
            os.utime(stale_router, (older_ts, older_ts))

            proc = subprocess.run(
                ["node", str(HOOK_SCRIPT)],
                cwd=str(temp_repo),
                env=_iso_env(temp_repo),
                input=json.dumps({
                    "invocationNum": 1,
                    "cwd": str(temp_repo),
                    "lastUserInput": "/asw-plan find info on QLoRA and write simple overview",
                }),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            msg = json.loads(proc.stdout)["injectSteps"][0]["userMessage"]
            self.assertIn("ADAPTIVE EFFORT ROUTING", msg)
            self.assertIn("Profile: C1_LIGHT", msg)

        # D1: Freshly cloned legacy full decision_router.py (size >= 8192, lacking compute_effort_and_topology, newer mtime) yields to capable router
        with tempfile.TemporaryDirectory() as tmp_clone:
            temp_repo = Path(tmp_clone)
            clone_dir = temp_repo / ".antigravity" / "scripts"
            clone_dir.mkdir(parents=True)
            legacy_router = clone_dir / "decision_router.py"
            legacy_padding = "# legacy padding\n" * 600
            legacy_router.write_text(
                f"{legacy_padding}import json\n"
                "print(json.dumps({'enabled': True, 'status': 'enabled', 'execution_mode': 'mode_3', "
                "'recommended_tier': 'carbon_plan_research', 'requires_subagent_plan_wave': True, "
                "'selected_skills': [], 'auto_subskills': []}))\n",
                encoding="utf-8",
            )
            self.assertGreaterEqual(legacy_router.stat().st_size, 8192)
            future_ts = max(time.time(), core_mtime) + 60.0
            os.utime(legacy_router, (future_ts, future_ts))

            proc = subprocess.run(
                ["node", str(HOOK_SCRIPT)],
                cwd=str(temp_repo),
                env=_iso_env(temp_repo),
                input=json.dumps({
                    "invocationNum": 1,
                    "cwd": str(temp_repo),
                    "lastUserInput": "/asw-plan find info on QLoRA and write simple overview",
                }),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            msg = json.loads(proc.stdout)["injectSteps"][0]["userMessage"]
            self.assertIn("ADAPTIVE EFFORT ROUTING", msg)
            self.assertIn("Profile: C1_LIGHT", msg)

        # M2: Temp repo with fresher stub .antigravity/scripts/decision_router.py (mtime +60s in future)
        with tempfile.TemporaryDirectory() as tmp_new:
            temp_repo = Path(tmp_new)
            fresh_dir = temp_repo / ".antigravity" / "scripts"
            fresh_dir.mkdir(parents=True)
            fresh_router = fresh_dir / "decision_router.py"
            fresh_router.write_text(
                "import json\n"
                "print(json.dumps({'enabled': True, 'status': 'enabled', 'execution_mode': 'mode_3', "
                "'is_consultation': False, 'requires_gui_verification': False, "
                "'selected_skills': [], 'auto_subskills': [], "
                "'effort_routing': {'enabled': True, 'adaptive_enabled': True, 'profile': 'C1_LIGHT', "
                "'topology': 'fresh_repo_stub_marker', 'executor_tier': 'Fresh Stub Tier', "
                "'effort_level': 'low', 'cli_effort_hint': '--effort low', "
                "'planner_tier': 'inline_compact', 'reviewer_tier': 'Gemini 4 Neon (Low)', "
                "'cod_budget_directive': 'Custom fresh stub marker.'}}))\n",
                encoding="utf-8",
            )
            future_ts = max(time.time(), core_mtime) + 60.0
            os.utime(fresh_router, (future_ts, future_ts))

            proc = subprocess.run(
                ["node", str(HOOK_SCRIPT)],
                cwd=str(temp_repo),
                env=_iso_env(temp_repo),
                input=json.dumps({
                    "invocationNum": 1,
                    "cwd": str(temp_repo),
                    "lastUserInput": "/asw-plan find info on QLoRA and write simple overview",
                }),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            msg = json.loads(proc.stdout)["injectSteps"][0]["userMessage"]
            self.assertIn("fresh_repo_stub_marker", msg)
            self.assertIn("Fresh Stub Tier", msg)

    def test_d5_stop_check_freshest_token_economizer_resolution(self):
        """D3/D5: asw-stop-check.mjs foldTranscriptOnStop skips stale repo token_economizer.py and prefers fresher core/repo candidates."""
        import tempfile
        import time

        stop_script = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-stop-check.mjs"
        real_te = REPO_ROOT / ".antigravity" / "scripts" / "token_economizer.py"
        real_mtime = real_te.stat().st_mtime

        # 1. Stale repo copy (mtime older than real token_economizer.py) is skipped in favor of real fresher script
        with tempfile.TemporaryDirectory() as tmp_old:
            temp_repo = Path(tmp_old)
            stale_dir = temp_repo / ".antigravity" / "scripts"
            stale_dir.mkdir(parents=True)
            stale_te = stale_dir / "token_economizer.py"
            stale_marker = temp_repo / "stale_ran.txt"
            stale_te.write_text(
                f"from pathlib import Path\nPath({json.dumps(str(stale_marker))}).write_text('stale', encoding='utf-8')\n",
                encoding="utf-8",
            )
            older_ts = real_mtime - 60.0
            os.utime(stale_te, (older_ts, older_ts))

            tp = temp_repo / "transcript.jsonl"
            tp.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "step_index": 0, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python -m pytest -q"}}]}) + "\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                ["node", str(stop_script)],
                cwd=str(temp_repo),
                input=json.dumps({
                    "fullyIdle": True,
                    "terminationReason": "NO_TOOL_CALL",
                    "cwd": str(temp_repo),
                    "transcriptPath": str(tp),
                }),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), {"decision": ""})
            self.assertFalse(stale_marker.exists(), "Stale repo token_economizer.py must NOT run when fresher candidate exists")
            self.assertTrue((temp_repo / ".antigravity" / "token_economizer_state").is_dir())

        # 2. Fresher repoDir/core_framework/scripts/token_economizer.py (D3 symmetric candidate, mtime +60s) wins
        with tempfile.TemporaryDirectory() as tmp_new:
            temp_repo = Path(tmp_new)
            core_dir = temp_repo / "core_framework" / "scripts"
            core_dir.mkdir(parents=True)
            fresh_te = core_dir / "token_economizer.py"
            fresh_marker = temp_repo / "fresh_core_ran.txt"
            fresh_te.write_text(
                f"from pathlib import Path\nPath({json.dumps(str(fresh_marker))}).write_text('fresh', encoding='utf-8')\n",
                encoding="utf-8",
            )
            future_ts = max(time.time(), real_mtime) + 60.0
            os.utime(fresh_te, (future_ts, future_ts))

            tp = temp_repo / "transcript.jsonl"
            tp.write_text("{}\n", encoding="utf-8")
            proc = subprocess.run(
                ["node", str(stop_script)],
                cwd=str(temp_repo),
                input=json.dumps({
                    "fullyIdle": True,
                    "terminationReason": "NO_TOOL_CALL",
                    "cwd": str(temp_repo),
                    "transcriptPath": str(tp),
                }),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(fresh_marker.is_file(), "Fresher repoDir/core_framework/scripts/token_economizer.py must win")

    def test_m5_adaptive_plan_directive_and_helium_low_librarian(self):
        """M5: /asw-plan on C1_LIGHT skips static Carbon High mandate, delegates web/doc lookup to asw-librarian (Helium Low / flash), and /asw-xhigh + /asw_xhigh lock C3_FRONTIER/xhigh."""
        plan_msg = self._run_hook("/asw-plan find info on QLoRA and write simple overview")["injectSteps"][0]["userMessage"]
        self.assertIn("ASW PLAN MODE ENABLED!", plan_msg)
        self.assertNotIn("Convert the user request into a decision-complete plan on Gemini 4 Carbon (High)", plan_msg)
        self.assertIn("asw-librarian", plan_msg)
        self.assertIn("Helium Low", plan_msg)
        self.assertIn('Model="flash"', plan_msg)
        self.assertIn("ADAPTIVE EFFORT ROUTING (Profile: C1_LIGHT", plan_msg)

        for cmd in ("/asw-xhigh fix typo in README", "/asw_xhigh fix typo in README"):
            with self.subTest(cmd=cmd):
                xh_msg = self._run_hook(cmd)["injectSteps"][0]["userMessage"]
                self.assertIn("Profile: C3_FRONTIER", xh_msg)
                self.assertIn("xhigh", xh_msg)
                self.assertIn("FULL-HIGH/XHIGH LOCKED", xh_msg)


if __name__ == "__main__":
    unittest.main()
