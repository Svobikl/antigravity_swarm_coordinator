#!/usr/bin/env python3
"""Cross-platform stdlib-only post-install/update self-test suite for Antigravity Swarm."""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CORE_RUNTIME_SCRIPTS: tuple[str, ...] = (
    "decision_router.py",
    "laya_daemon.py",
    "token_economizer.py",
    "toon_codec.py",
    "omniroute_guard.py",
    "local_helium_runner.py",
    "skill_loop_engine.py",
    "memory_manager.py",
    "invoke_opus_reviewer.py",
    "bmad_lint_spine.py",
    "rsi_research_scout.py",
    "sync_harness_experience.py",
    "validate_agent_setup.py",
    "ast_metrics_bridge.py",
    "watchdog_check.py",
    "swarm_selftest.py",
)


def _extract_hook_commands(node: object) -> list[str]:
    """Recursively collect command strings from a hooks.json structure."""
    commands: list[str] = []
    if isinstance(node, dict):
        cmd = node.get("command")
        if isinstance(cmd, str):
            commands.append(cmd)
        for val in node.values():
            commands.extend(_extract_hook_commands(val))
    elif isinstance(node, list):
        for item in node:
            commands.extend(_extract_hook_commands(item))
    return commands


def _load_script_module(repo_root: Path, home_dir: Path, filename: str):
    """Import a script module from home_dir/.gemini/scripts or repo fallback without polluting sys.modules."""
    candidates = (
        home_dir / ".gemini" / "scripts" / filename,
        repo_root / "core_framework" / "scripts" / filename,
        repo_root / ".antigravity" / "scripts" / filename,
    )
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        raise FileNotFoundError(f"Script not found in home or repo: {filename}")
    mod_name = f"_swarm_selftest_{target.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, str(target))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec for {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class SwarmSelfTest(unittest.TestCase):
    """Fast, offline behavioral self-tests covering core ASW runtime contracts."""

    repo_root: Path = Path(".")
    home_dir: Path = Path.home()

    def _import_script(self, filename: str):
        return _load_script_module(self.repo_root, self.home_dir, filename)

    def test_global_runtime_scripts_present(self) -> None:
        scripts_dir = self.home_dir / ".gemini" / "scripts"
        missing = [
            name
            for name in CORE_RUNTIME_SCRIPTS
            if not (scripts_dir / name).is_file() or (scripts_dir / name).stat().st_size == 0
        ]
        self.assertEqual(missing, [], f"Missing or empty global runtime scripts in {scripts_dir}: {missing}")

    def test_script_mirror_parity(self) -> None:
        core_dir = self.repo_root / "core_framework" / "scripts"
        ag_dir = self.repo_root / ".antigravity" / "scripts"
        if not (core_dir.is_dir() and ag_dir.is_dir()):
            return
        core_names = {p.name for p in core_dir.glob("*.py")}
        ag_names = {p.name for p in ag_dir.glob("*.py")}
        self.assertEqual(core_names, ag_names, "Script .py filename sets differ between core_framework and .antigravity")
        drifted = [
            name
            for name in sorted(core_names)
            if (core_dir / name).read_bytes().replace(b"\r\n", b"\n")
            != (ag_dir / name).read_bytes().replace(b"\r\n", b"\n")
        ]
        self.assertEqual(drifted, [], f"Script mirror parity mismatch (LF-normalized): {drifted}")

    def test_decision_config_and_laya_contract(self) -> None:
        cfg_path = self.home_dir / ".gemini" / "decision_config.json"
        if cfg_path.is_file():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            server_url = str(cfg.get("server_url", ""))
            self.assertIn("8766", server_url)
            self.assertNotIn("8765", server_url)

        ld = self._import_script("laya_daemon.py")
        self.assertEqual(ld.DEFAULT_LAYA_PORT, 8766)
        service_id = getattr(ld, "LAYA_DAEMON_SERVICE_ID", getattr(ld, "LAYA_SERVICE_ID", None))
        self.assertEqual(service_id, "antigravity-laya-daemon")
        resolved = ld._resolve_cli_target("127.0.0.1", 8766, "http://127.0.0.1:8766")
        self.assertEqual(resolved, ("http://127.0.0.1:8766", "127.0.0.1", 8766))
        self.assertIsNone(ld._resolve_cli_target("127.0.0.1", 8766, "http://198.51.100.50:8766"))

    def test_decision_router_skill_routing_and_override(self) -> None:
        dr = self._import_script("decision_router.py")
        router = dr.DecisionRouter(
            enable_inproc=False,
            config={"enabled": True, "use_daemon": False, "auto_start_daemon": False},
        )
        decision = router.route_prompt(
            "Implement FastAPI OAuth2 endpoint with pytest and PostgreSQL",
            repo_path=self.repo_root,
        )
        selected = decision.get("selected_skills", [])
        self.assertIsInstance(selected, list)
        self.assertLessEqual(len(selected), 8)

        base_consult: dict[str, object] = {
            "choice": "mode_1",
            "execution_mode": "mode_1",
            "recommended_command": "asw-consultation",
            "is_consultation": True,
            "recommended_tier": "carbon_plan_research",
            "answer_confidence": 0.6,
            "probabilities": {"mode_1": 0.6},
            "auto_subskills": [],
            "selected_skills": [],
            "requires_gui_verification": False,
        }
        fake_laya = {
            "answers": {
                "execution_mode": {
                    "choice": "mode_3",
                    "answer_confidence": 0.92,
                    "probabilities": {"mode_3": 0.92},
                },
                "requires_gui_verification": {"noul": 0.1},
            },
            "routing": {"model": "multilingual"},
        }
        with mock.patch.object(router, "_post_laya_predict", return_value=fake_laya):
            overridden = router._enrich_with_laya("Build a multi-step feature", base_consult)
        self.assertEqual(overridden["choice"], "mode_3")
        self.assertNotEqual(overridden["recommended_command"], "asw-consultation")
        self.assertEqual(overridden["recommended_command"], "asw-plan")
        self.assertFalse(overridden["is_consultation"])

    def test_toon_codec_roundtrip_and_compression(self) -> None:
        tc = self._import_script("toon_codec.py")
        payload = [
            {
                "agent_id": f"worker-{i:02d}",
                "model": "gemini-4-helium" if i % 2 == 0 else "gemini-4-neon",
                "input_tokens": 1200 + i * 100,
                "cache_read": 6400 + i * 250,
                "output_tokens": 180 + i * 10,
                "effective_tokens": 1500 + i * 75,
            }
            for i in range(8)
        ]
        encoded = tc.dumps_smart(payload, name="model_usage", min_rows=3)
        decode_fn = getattr(tc, "loads", tc.decode_toon)
        self.assertEqual(decode_fn(encoded), payload)
        compact_json = json.dumps(payload, separators=(",", ":"))
        self.assertLess(len(encoded.encode("utf-8")), len(compact_json.encode("utf-8")))

    def test_skill_loop_engine_safety_guards(self) -> None:
        sle = self._import_script("skill_loop_engine.py")
        deltas = sle._benchmark_deltas(
            {
                "before_mean_effective_tokens": 0,
                "after_mean_effective_tokens": 0,
                "static_skill_header_tokens": 0,
                "selective_skill_header_tokens": 0,
            },
            {"before_accuracy": 0.0, "after_accuracy": 0.0},
            {
                "before_false_positive_rate": 0.0,
                "after_false_positive_rate": 0.0,
                "before_pass_rate": 0.0,
                "after_pass_rate": 0.0,
            },
        )
        self.assertEqual(deltas["effective_token_reduction_pct"], 0.0)
        self.assertEqual(deltas["skill_header_token_reduction_pct"], 0.0)

    def test_memory_and_sync_guards(self) -> None:
        mm = self._import_script("memory_manager.py")
        she = self._import_script("sync_harness_experience.py")
        prev_env = os.environ.pop("ASW_TOKEN_ECONOMIZER_ENABLED", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg_file = Path(tmp) / ".antigravity" / "decision_config.json"
                cfg_file.parent.mkdir(parents=True, exist_ok=True)
                cfg_file.write_text('{"token_economizer_enabled": "false"}\n', encoding="utf-8")
                self.assertFalse(mm._is_token_economizer_enabled(Path(tmp)))
                cfg_file.write_text('{"token_economizer_enabled": "true"}\n', encoding="utf-8")
                self.assertTrue(mm._is_token_economizer_enabled(Path(tmp)))
        finally:
            if prev_env is not None:
                os.environ["ASW_TOKEN_ECONOMIZER_ENABLED"] = prev_env

        win_path = r"D:\workspace\new_dir\file.py"
        entry = mm._build_lesson_entry("demo cue", "", f"failed on {win_path}", f"fix {win_path}", "structural_invariant", "gemini")
        md_first = mm._upsert_lesson_markdown("# Lessons\n", entry)
        md_second = mm._upsert_lesson_markdown(md_first, entry)
        self.assertIn(win_path, md_second)
        merged = she._merge_task_into_note(
            "---\nupdated: 2026-01-01\n---\n## Tasks\n\n### task-1\nold\n",
            "task-1",
            f"### task-1\n- path: `{win_path}`\n",
            "proj",
            "general",
            "2026-01-02",
        )
        self.assertIn(win_path, merged)

    def test_omniroute_local_consent_contract(self) -> None:
        og = self._import_script("omniroute_guard.py")
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "omniroute_consent.json"
            with self.assertRaises(ValueError):
                og.record_consent_decision(
                    "selftest-cloud-reject",
                    "approve_local_only",
                    selected_model="deepseek-r1",
                    state_path=state_path,
                )
            receipt = og.record_consent_decision(
                "selftest-local-accept",
                "approve_local_only",
                selected_model="ollama/qwen2.5-coder:7b",
                local_endpoint="http://127.0.0.1:11434/v1",
                state_path=state_path,
            )
            self.assertEqual(receipt["decision"], "approve_local_only")
            self.assertTrue(receipt["reroute_allowed"])
            self.assertEqual(receipt["endpoint"], "http://127.0.0.1:11434/v1")

    def test_bmad_and_program_state_fail_closed(self) -> None:
        bmad = self._import_script("bmad_lint_spine.py")
        fm, body, offset = bmad.split_frontmatter("---\r\ntitle: test\r\n---\r\nbody\r\n")
        self.assertEqual(fm, "title: test")
        self.assertEqual(body, "body\n")
        self.assertEqual(offset, 3)

        lint_res = bmad.lint_plan_contract(
            "---\ntitle: test\nstatus: ready-for-dev\n---\nMissing contract\n",
            name="selftest_plan.md",
        )
        self.assertFalse(lint_res["ok"])
        self.assertGreater(lint_res["total_findings"], 0)

    def test_plugin_hooks_valid(self) -> None:
        plugin_dir = self.repo_root / "plugins" / "antigravity-swarm"
        for rel in ("hooks.json", "hooks/hooks.json"):
            hooks_file = plugin_dir / rel
            self.assertTrue(hooks_file.is_file(), f"Missing hooks manifest: {hooks_file}")
            parsed = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict)
            for cmd in _extract_hook_commands(parsed):
                for mjs_rel in re.findall(r"[^\s\"']+\.mjs", cmd):
                    target = (hooks_file.parent / mjs_rel).resolve()
                    self.assertTrue(target.is_file(), f"Missing hook script {mjs_rel} referenced by {hooks_file}")

        node_bin = shutil.which("node")
        if node_bin:
            for script_name in ("asw-hook.mjs", "asw-stop-check.mjs", "asw-statusline.mjs"):
                script_path = plugin_dir / "scripts" / script_name
                res = subprocess.run(
                    [node_bin, "--check", str(script_path)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(res.returncode, 0, f"node --check failed for {script_path}: {res.stderr}")

    def test_watchdog_liveness_and_lease_contract(self) -> None:
        wd = self._import_script("watchdog_check.py")
        self.assertTrue(wd.detect_user_waiting_text("Would you like me to commit and push?"))
        self.assertFalse(wd.detect_premature_promise_text("Would you like me to commit and push?"))
        self.assertTrue(wd.detect_premature_promise_text("Nyní spustím testy a ověřím opravu."))
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            lease = wd.start_wave_lease(repo, wave_id="w-selftest", phase="implementing")
            self.assertIn(lease["status"], ("active", "in_progress"))
            loaded = wd.read_wave_lease(repo)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["wave_id"], "w-selftest")
            done = wd.complete_wave_lease(repo, status="completed")
            self.assertEqual(done["status"], "completed")


def _format_failure_summary(test: unittest.TestCase, trace: str) -> str:
    name = getattr(test, "_testMethodName", str(test))
    lines = [ln.strip() for ln in trace.strip().splitlines() if ln.strip()]
    detail = lines[-1] if lines else "failed"
    return f"{name}: {detail}"


def run_selftest(repo_root: Path, home_dir: Path) -> dict[str, object]:
    """Execute the SwarmSelfTest suite against repo_root and home_dir without mutating user state."""
    resolved_repo = Path(repo_root).expanduser().resolve()
    resolved_home = Path(home_dir).expanduser().resolve()
    bound_cls = type(
        "_BoundSwarmSelfTest",
        (SwarmSelfTest,),
        {"repo_root": resolved_repo, "home_dir": resolved_home},
    )
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromTestCase(bound_cls)
    checks = [getattr(t, "_testMethodName", str(t)) for t in suite]
    runner = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0)
    result = runner.run(suite)
    failures = [_format_failure_summary(t, err) for t, err in list(result.failures) + list(result.errors)]
    failed = len(failures)
    passed = bool(result.wasSuccessful() and result.testsRun > 0 and failed == 0)
    return {
        "passed": passed,
        "total": int(result.testsRun),
        "failed": failed,
        "failures": failures,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity Swarm Coordinator self-test suite.")
    default_repo = Path.cwd() if (Path.cwd() / "plugins").is_dir() else Path(__file__).resolve().parents[2]
    parser.add_argument("--repo", type=Path, default=default_repo, help="Coordinator repository root")
    parser.add_argument("--home-dir", type=Path, default=Path.home(), help="Home directory containing ~/.gemini")
    parser.add_argument("--json", action="store_true", help="Print JSON result")
    args = parser.parse_args(argv)

    report = run_selftest(args.repo, args.home_dir)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        total = report["total"]
        failed = report["failed"]
        print(f"swarm_selftest: {status} ({int(total) - int(failed)}/{total} checks passed)")
        for item in report["failures"]:
            print(f"  - {item}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
