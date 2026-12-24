"""Unit and regression tests covering Wave 1 bug fixes and swarm integrity scripts."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "core_framework" / "scripts"
PLUGIN_SCRIPTS_DIR = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts"


def _load_module(path: Path, mod_name: str) -> ModuleType:
    assert path.is_file(), f"Missing module: {path}"
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _require_node() -> str:
    node_bin = shutil.which("node")
    assert node_bin, "node executable is required on PATH"
    return node_bin


class _FakeLayaRouter:
    """Deterministic in-proc Laya router double for testing _enrich_with_laya."""

    def __init__(self, choice: str, confidence: float, gui_noul: float = 0.1):
        self.choice = choice
        self.confidence = confidence
        self.gui_noul = gui_noul

    def predict(self, _prompt: str, _questions: dict[str, dict[str, object]]) -> dict[str, object]:
        return {
            "model": "fake-laya",
            "answers": {
                "execution_mode": {
                    "type": "choice",
                    "choice": self.choice,
                    "answer_confidence": self.confidence,
                    "probabilities": {self.choice: self.confidence},
                },
                "requires_gui_verification": {
                    "type": "noul",
                    "noul": self.gui_noul,
                    "confidence": self.gui_noul,
                },
            },
        }


# ---------------------------------------------------------------------------
# 1. laya_daemon.py --server-url CLI parsing
# ---------------------------------------------------------------------------


def test_laya_daemon_server_url_cli_loopback_and_rejection(capsys):
    laya_daemon = _load_module(SCRIPTS_DIR / "laya_daemon.py", "laya_daemon_ut")

    resolved = laya_daemon._resolve_cli_target("127.0.0.1", 8766, "http://localhost:9123")
    assert resolved == ("http://localhost:9123", "127.0.0.1", 9123)

    resolved_https = laya_daemon._resolve_cli_target("127.0.0.1", 8766, "https://127.0.0.1:9443")
    assert resolved_https == ("https://127.0.0.1:9443", "127.0.0.1", 9443)

    # Empty --server-url falls back to --host/--port
    assert laya_daemon._resolve_cli_target("127.0.0.1", 8899, "") == ("http://127.0.0.1:8899", "127.0.0.1", 8899)

    # Negative: non-loopback or bad scheme rejected by _resolve_cli_target and main()
    for bad_url in ("http://198.51.100.5:8766", "http://example.com:8766", "ftp://127.0.0.1:8766"):
        assert laya_daemon._resolve_cli_target("127.0.0.1", 8766, bad_url) is None
        rc = laya_daemon.main(["--server-url", bad_url, "--shutdown"])
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["error"] == "non_loopback_url_rejected"
        assert out["server_url"] == bad_url

    # Happy CLI end-to-end: --server-url overrides default host/port on --shutdown
    received_paths: list[str] = []

    class _ShutdownHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            received_paths.append(self.path)
            body = b'{"shutdown": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ShutdownHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    try:
        rc = laya_daemon.main(["--host", "127.0.0.1", "--port", "8766", "--server-url", f"http://127.0.0.1:{port}", "--shutdown"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"shutdown": True}
        assert received_paths == ["/shutdown"]
    finally:
        t.join(timeout=2.0)
        srv.server_close()


# ---------------------------------------------------------------------------
# 2. decision_router.py _enrich_with_laya mode_1 -> mode_3 command override
# ---------------------------------------------------------------------------


def test_decision_router_enrich_with_laya_overrides_consultation_command():
    dr = _load_module(SCRIPTS_DIR / "decision_router.py", "decision_router_ut")
    router = dr.DecisionRouter(
        enable_inproc=False,
        config={"enabled": True, "use_daemon": False, "auto_start_daemon": False},
    )
    router._laya_router = _FakeLayaRouter(choice="mode_3", confidence=0.92, gui_noul=0.1)

    base = {
        "choice": "mode_1",
        "execution_mode": "mode_1",
        "recommended_mode": "mode_1",
        "is_consultation": True,
        "recommended_command": "asw-consultation",
        "recommended_tier": "carbon_plan_research",
        "answer_confidence": 0.62,
        "score": 0.62,
        "probabilities": {"mode_1": 0.62, "mode_3": 0.38},
        "selected_skills": ["implementation-developer"],
        "auto_subskills": [],
    }
    enriched = router._enrich_with_laya("Implement end-to-end authentication flow", dict(base))
    assert enriched["choice"] == "mode_3"
    assert enriched["execution_mode"] == "mode_3"
    assert enriched["is_consultation"] is False
    assert enriched["recommended_command"] == "asw-plan"
    assert enriched["requires_subagent_plan_wave"] is True

    # Negative/edge: below override threshold (< 0.70) keeps mode_1 and asw-consultation
    router._laya_router = _FakeLayaRouter(choice="mode_3", confidence=0.55)
    kept = router._enrich_with_laya("Explain the architecture", dict(base))
    assert kept["choice"] == "mode_1"
    assert kept["is_consultation"] is True
    assert kept["recommended_command"] == "asw-consultation"


# ---------------------------------------------------------------------------
# 3. omniroute_guard.py approve_local_only
# ---------------------------------------------------------------------------


def test_omniroute_guard_approve_local_only_accepts_local_endpoint_and_rejects_cloud(tmp_path: Path):
    og = _load_module(SCRIPTS_DIR / "omniroute_guard.py", "omniroute_guard_ut")
    consent_file = tmp_path / ".asw" / "state" / "omniroute_consent.json"

    receipt = og.record_consent_decision(
        "task-local-1",
        "approve_local_only",
        selected_model="qwen3.8-27b",
        local_endpoint="http://127.0.0.1:8090/v1",
        state_path=consent_file,
    )
    assert receipt["decision"] == "approve_local_only"
    assert receipt["selected_model"] == "qwen3.8-27b"
    assert receipt["endpoint"] == "http://127.0.0.1:8090/v1"
    assert receipt["reroute_allowed"] is True
    assert receipt["privacy_tier"] == "local_only"
    assert consent_file.is_file()

    # Negative: cloud/free model ID without local endpoint must raise ValueError
    with pytest.raises(ValueError, match="approve_local_only"):
        og.record_consent_decision(
            "task-cloud-reject",
            "approve_local_only",
            selected_model="openrouter/free-model",
            state_path=consent_file,
        )

    # Negative: cloud prefix rejected even when a local endpoint is supplied
    with pytest.raises(ValueError, match="approve_local_only"):
        og.record_consent_decision(
            "task-cloud-reject-2",
            "approve_local_only",
            selected_model="openrouter/free-model",
            local_endpoint="http://127.0.0.1:8090/v1",
            state_path=consent_file,
        )

    # Negative: non-loopback custom local endpoint blocked by security guard
    with pytest.raises(og.OmniRouteSecurityError):
        og.record_consent_decision(
            "task-remote-reject",
            "approve_local_only",
            selected_model="qwen3.8-27b",
            local_endpoint="http://8.8.8.8:8090/v1",
            state_path=consent_file,
        )


# ---------------------------------------------------------------------------
# 4. asw-hook.mjs, asw-statusline.mjs, asw-redact.mjs via node
# ---------------------------------------------------------------------------


def test_node_mjs_hook_statusline_and_redact(tmp_path: Path):
    node_bin = _require_node()
    hook_path = PLUGIN_SCRIPTS_DIR / "asw-hook.mjs"
    statusline_path = PLUGIN_SCRIPTS_DIR / "asw-statusline.mjs"
    redact_path = PLUGIN_SCRIPTS_DIR / "asw-redact.mjs"

    # 4a. asw-hook.mjs detects /asw-test-gui even when not at start of prompt
    hook_payload = json.dumps({
        "prompt": "Please inspect the dashboard and run /asw-test-gui on http://127.0.0.1:3000",
        "cwd": str(tmp_path),
        "skipRouter": True,
    })
    res_hook = subprocess.run(
        [node_bin, str(hook_path)],
        input=hook_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert res_hook.returncode == 0, res_hook.stderr
    hook_out = json.loads(res_hook.stdout)
    steps = hook_out.get("injectSteps", [])
    assert len(steps) >= 1
    assert "ASW TEST-GUI MODE ENABLED!" in steps[0]["userMessage"]

    # Negative: /asw-test-gui inside backticks is ignored
    hook_ignored = subprocess.run(
        [node_bin, str(hook_path)],
        input=json.dumps({
            "prompt": "Document what `/asw-test-gui` does in README.md",
            "cwd": str(tmp_path),
            "skipRouter": True,
        }),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert hook_ignored.returncode == 0
    assert json.loads(hook_ignored.stdout) == {}

    # 4b. asw-statusline.mjs matches hyphenated "gemini-4-helium" against "Gemini 4 Helium"
    snap_path = tmp_path / "quota-snapshot.json"
    status_payload = json.dumps({
        "model": {"id": "gemini-4-helium"},
        "model_quotas": [
            {"model": "Gemini 4 Helium", "remaining_percentage": 42.5},
            {"model": "Claude Opus 5.5", "remaining_percentage": 5.0},
        ],
    })
    env = {
        **dict(**__import__("os").environ),
        "ASW_QUOTA_SNAPSHOT_PATH": str(snap_path),
        "FORCE_COLOR": "0",
    }
    res_status = subprocess.run(
        [node_bin, str(statusline_path)],
        input=status_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=10,
        check=False,
    )
    assert res_status.returncode == 0, res_status.stderr
    assert "[✨ASW v" in res_status.stdout
    assert snap_path.is_file()
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    # Matched Gemini 4 Helium (42.5%), NOT Claude Opus 5.5 (5.0%)
    assert snap["remaining_pct"] == 42.5

    # Negative: malformed JSON on stdin degrades gracefully
    res_bad = subprocess.run(
        [node_bin, str(statusline_path)],
        input="{not-json",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=10,
        check=False,
    )
    assert res_bad.returncode == 0
    assert "status unavailable" in res_bad.stdout

    # 4c. asw-redact.mjs redacts API keys, tokens, and Bearer secrets while preserving normal text
    redact_url = redact_path.as_uri()
    js_driver = (
        f"import {{ redactSecrets }} from {json.dumps(redact_url)};\n"
        "const input = 'normal prefix sk-proj-abcd1234567890efgh Bearer eyJhbGciOiJIUzI1NiJ9.payload "
        "ghp_1234567890abcdef123456 api_key=super_secret_val normal suffix';\n"
        "process.stdout.write(redactSecrets(input));\n"
    )
    res_redact = subprocess.run(
        [node_bin, "--input-type=module", "-e", js_driver],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert res_redact.returncode == 0, res_redact.stderr
    redacted = res_redact.stdout
    assert "sk-proj-abcd1234567890efgh" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9.payload" not in redacted
    assert "ghp_1234567890abcdef123456" not in redacted
    assert "super_secret_val" not in redacted
    assert "Bearer [REDACTED_TOKEN]" in redacted
    assert "[REDACTED_TOKEN]" in redacted
    assert "api_key=[REDACTED]" in redacted
    assert redacted.startswith("normal prefix ")
    assert redacted.endswith(" normal suffix")


# ---------------------------------------------------------------------------
# 5. skill_loop_engine.py _benchmark_deltas and unknown skill_id ops
# ---------------------------------------------------------------------------


def test_skill_loop_engine_zero_baseline_and_unknown_skill_ops(tmp_path: Path):
    sle = _load_module(SCRIPTS_DIR / "skill_loop_engine.py", "skill_loop_engine_ut")

    zero_train = {
        "before_mean_effective_tokens": 0,
        "after_mean_effective_tokens": 0,
        "static_skill_header_tokens": 0,
        "selective_skill_header_tokens": 0,
    }
    domain_res = {"before_accuracy": 0.8, "after_accuracy": 0.85}
    neg_res = {
        "before_false_positive_rate": 0.10,
        "after_false_positive_rate": 0.05,
        "before_pass_rate": 0.90,
        "after_pass_rate": 0.95,
    }
    deltas = sle._benchmark_deltas(zero_train, domain_res, neg_res)
    assert deltas["effective_token_reduction_pct"] == 0.0
    assert deltas["skill_header_token_reduction_pct"] == 0.0
    assert deltas["heldout_accuracy_delta_pp"] == 5.0

    # Positive baseline computes exact reduction percentage
    pos_train = {
        "before_mean_effective_tokens": 200,
        "after_mean_effective_tokens": 150,
        "static_skill_header_tokens": 100,
        "selective_skill_header_tokens": 25,
    }
    pos_deltas = sle._benchmark_deltas(pos_train, domain_res, neg_res)
    assert pos_deltas["effective_token_reduction_pct"] == 25.0
    assert pos_deltas["skill_header_token_reduction_pct"] == 75.0

    store = sle.SkillEvolutionStore(tmp_path / "skill_state")
    for op in ("DEPRECATE", "ADD", "REPLACE", "COMPRESS"):
        res = store.apply_operation(
            op,
            skill_id="nonexistent-skill-xyz",
            root_cause="verification_failure",
            payload={"trigger_description": "Run deterministic pytest unit tests safely."},
        )
        assert res["applied"] is True
        assert res["operation_applied"] == op
        assert store.get_skill("nonexistent-skill-xyz") is None


# ---------------------------------------------------------------------------
# 6. memory_manager.py _is_token_economizer_enabled
# ---------------------------------------------------------------------------


def test_memory_manager_token_economizer_enabled_parses_string_false_and_gemini_antigravity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mm = _load_module(SCRIPTS_DIR / "memory_manager.py", "memory_manager_ut")

    monkeypatch.delenv("ASW_TOKEN_ECONOMIZER_ENABLED", raising=False)
    fake_home = tmp_path / "home"
    cfg_path = fake_home / ".gemini" / ".antigravity" / "decision_config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"token_economizer_enabled": "false"}), encoding="utf-8")

    empty_proj = tmp_path / "proj"
    empty_proj.mkdir()
    empty_cwd = tmp_path / "cwd"
    empty_cwd.mkdir()

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.chdir(empty_cwd)
    assert mm._is_token_economizer_enabled(empty_proj) is False

    # String "true" / "1" re-enables, string "0" / "no" disables
    cfg_path.write_text(json.dumps({"token_economizer_enabled": "true"}), encoding="utf-8")
    assert mm._is_token_economizer_enabled(empty_proj) is True

    cfg_path.write_text(json.dumps({"token_economizer_enabled": "no"}), encoding="utf-8")
    assert mm._is_token_economizer_enabled(empty_proj) is False

    # Missing config defaults to True
    cfg_path.unlink()
    assert mm._is_token_economizer_enabled(empty_proj) is True


# ---------------------------------------------------------------------------
# 7. sync_harness_experience.py Windows backslashes + domain sanitization
# ---------------------------------------------------------------------------


def test_sync_harness_experience_windows_backslashes_and_domain_sanitization(tmp_path: Path):
    she = _load_module(SCRIPTS_DIR / "sync_harness_experience.py", "sync_harness_experience_ut")

    vault = tmp_path / "vault"
    exp_dir = tmp_path / "harnesses" / "task-win-1"
    exp_dir.mkdir(parents=True)
    exp_file = exp_dir / "EXPERIENCE.md"
    win_path = r"D:\workspace\new_dir\test.py"
    exp_file.write_text(
        "\n".join([
            "# task-win-1",
            "- adopted: `patch-win`",
            "",
            "## Why this was chosen",
            f"Updated {win_path} and group \\1 \\g<0>",
            "",
            f"- **cue**: File {win_path}",
            f"- **lesson**: Always quote {win_path} on Windows",
            f"- **evidence**: pytest {win_path}",
            "- **confidence**: high",
        ]),
        encoding="utf-8",
    )

    # First write creates note with sanitized domain filename
    note_path = she.sync_experience_file(exp_file, project="demo-proj", vault_dir=vault, domain="web/api\\v1")
    assert note_path.name == "web_api_v1.md"
    assert note_path.parent == vault / "projects" / "demo-proj" / "experiences"

    # Second write triggers re.sub upsert on existing task_id with Windows backslashes
    note_path_2 = she.sync_experience_file(exp_file, project="demo-proj", vault_dir=vault, domain="web/api\\v1")
    assert note_path_2 == note_path

    # Third write with a different task_id triggers "## Tasks" re.sub append branch
    exp_dir_2 = tmp_path / "harnesses" / "task-win-2"
    exp_dir_2.mkdir(parents=True)
    exp_file_2 = exp_dir_2 / "EXPERIENCE.md"
    exp_file_2.write_text(
        exp_file.read_text(encoding="utf-8").replace("task-win-1", "task-win-2"),
        encoding="utf-8",
    )
    she.sync_experience_file(exp_file_2, project="demo-proj", vault_dir=vault, domain="web/api\\v1")

    content = note_path.read_text(encoding="utf-8")
    assert win_path in content
    assert "### task-win-1" in content
    assert "### task-win-2" in content


# ---------------------------------------------------------------------------
# 8. rsi_research_scout.py --install-schedule --repo <tmp> --json
# ---------------------------------------------------------------------------


def test_rsi_research_scout_install_schedule_uses_provided_repo(tmp_path: Path, capsys):
    scout = _load_module(SCRIPTS_DIR / "rsi_research_scout.py", "rsi_research_scout_ut")
    custom_repo = tmp_path / "custom-target-repo"
    custom_repo.mkdir()

    rc = scout.main(["--install-schedule", "--repo", str(custom_repo), "--interval-days", "7", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    expected_script = str((custom_repo.resolve() / ".antigravity" / "scripts" / "rsi_research_scout.py").resolve())
    assert expected_script in out["command"]
    assert out["interval_days"] == 7
    assert "--interval-days 7" in out["command"]


# ---------------------------------------------------------------------------
# 9. bmad_lint_spine.py split_frontmatter CRLF vs LF
# ---------------------------------------------------------------------------


def test_bmad_lint_spine_split_frontmatter_crlf_matches_lf():
    bls = _load_module(SCRIPTS_DIR / "bmad_lint_spine.py", "bmad_lint_spine_ut")

    lf_doc = "---\ntitle: Demo Plan\nstatus: approved\n---\n\n# Body\nLine 2\n"
    crlf_doc = lf_doc.replace("\n", "\r\n")

    assert bls.split_frontmatter(crlf_doc) == bls.split_frontmatter(lf_doc)
    fm, body, offset = bls.split_frontmatter(crlf_doc)
    assert bls.parse_frontmatter_dict(fm) == {"title": "Demo Plan", "status": "approved"}
    assert body.startswith("\n# Body")
    assert offset == 4

    # Negative: document without frontmatter returns empty frontmatter and normalized LF body
    plain_crlf = "# Heading\r\nNo frontmatter\r\n"
    assert bls.split_frontmatter(plain_crlf) == ("", "# Heading\nNo frontmatter\n", 0)


# ---------------------------------------------------------------------------
# 10. validate_program_state.py fails closed without program_dir
# ---------------------------------------------------------------------------


def test_validate_program_state_fails_closed_on_empty_repo(tmp_path: Path, capsys):
    vps = _load_module(SCRIPTS_DIR / "validate_program_state.py", "validate_program_state_ut")
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()

    for flag in ("--strict-completion", "--check-invariants"):
        with mock.patch.object(sys, "argv", ["validate_program_state.py", "--root", str(empty_repo), flag]):
            rc = vps.main()
        assert rc == 1
        captured = capsys.readouterr().out
        assert "Program State & Semantic Validation: FAIL" in captured
        assert "requires an existing program directory" in captured

    # Contrast: without strict/semantic flags on empty repo, exits 0
    with mock.patch.object(sys, "argv", ["validate_program_state.py", "--root", str(empty_repo)]):
        rc_plain = vps.main()
    assert rc_plain == 0


# ---------------------------------------------------------------------------
# 11. run_invariant_audit.py malformed JSON + unapproved override before approved
# ---------------------------------------------------------------------------


def test_run_invariant_audit_malformed_json_and_unapproved_override_order(tmp_path: Path, capsys):
    ria = _load_module(SCRIPTS_DIR / "run_invariant_audit.py", "run_invariant_audit_ut")

    # 11a. Malformed JSON exits cleanly with code 1
    bad_dir = tmp_path / "bad_prog"
    bad_dir.mkdir()
    (bad_dir / "PROGRAM_INVARIANTS.json").write_text("{not valid json", encoding="utf-8")
    with mock.patch.object(sys, "argv", ["run_invariant_audit.py", "--program-dir", str(bad_dir)]):
        rc_bad = ria.main()
    assert rc_bad == 1
    assert "Error loading invariants" in capsys.readouterr().out

    # 11b. Unapproved override followed by approved override on user_locked invariant still fails
    prog_dir = tmp_path / "locked_prog"
    prog_dir.mkdir()
    (prog_dir / "PROGRAM_INVARIANTS.json").write_text(
        json.dumps({
            "program_id": "test-prog",
            "version": "1.0.0",
            "created_at": "2026-01-01T00:00:00Z",
            "source_hash": "abc123def4567890",
            "invariants": {
                "safety": {
                    "max_drawdown": {
                        "value": 0.1,
                        "type": "float",
                        "user_locked": True,
                    }
                }
            },
        }),
        encoding="utf-8",
    )
    (prog_dir / "INVARIANT_OVERRIDES.json").write_text(
        json.dumps({
            "program_id": "test-prog",
            "overrides": [
                {
                    "override_id": "ov-1",
                    "invariant_id": "safety.max_drawdown",
                    "old_value": 0.1,
                    "new_value": 0.2,
                    "override_type": "GOVERNED_EXPERIMENT",
                    "reason": "sneaky change",
                    "evidence_path": "none.md",
                    "user_approved": False,
                },
                {
                    "override_id": "ov-2",
                    "invariant_id": "safety.max_drawdown",
                    "old_value": 0.2,
                    "new_value": 0.15,
                    "override_type": "FORMAL_PLAN_REVISION",
                    "reason": "later approved",
                    "evidence_path": "approved.md",
                    "user_approved": True,
                },
            ],
        }),
        encoding="utf-8",
    )
    with mock.patch.object(sys, "argv", ["run_invariant_audit.py", "--program-dir", str(prog_dir)]):
        rc_unapproved = ria.main()
    assert rc_unapproved == 1
    out = capsys.readouterr().out
    assert "User-locked invariant was overridden without human approval!" in out

    # Happy path: only approved override passes
    (prog_dir / "INVARIANT_OVERRIDES.json").write_text(
        json.dumps({
            "program_id": "test-prog",
            "overrides": [
                {
                    "override_id": "ov-2",
                    "invariant_id": "safety.max_drawdown",
                    "old_value": 0.1,
                    "new_value": 0.15,
                    "override_type": "FORMAL_PLAN_REVISION",
                    "reason": "approved by human",
                    "evidence_path": "approved.md",
                    "user_approved": True,
                }
            ],
        }),
        encoding="utf-8",
    )
    with mock.patch.object(sys, "argv", ["run_invariant_audit.py", "--program-dir", str(prog_dir)]):
        rc_ok = ria.main()
    assert rc_ok == 0


# ---------------------------------------------------------------------------
# 12. run_report_consistency_audit.py external --program-dir isolation
# ---------------------------------------------------------------------------


def test_run_report_consistency_audit_external_program_dir_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rrca = _load_module(SCRIPTS_DIR / "run_report_consistency_audit.py", "run_report_consistency_audit_ut")

    fake_repo = tmp_path / "repo"
    bad_ws_reports = fake_repo / ".agent-workspace" / "reports"
    bad_ws_reports.mkdir(parents=True)
    # Contradictory report inside REPO_ROOT/.agent-workspace/reports (accuracy=0.50 vs accuracy >= 0.90)
    (bad_ws_reports / "contradiction.md").write_text("accuracy = 0.50\nWe guarantee accuracy >= 0.90\n", encoding="utf-8")

    ext_prog = tmp_path / "external_program"
    ext_prog.mkdir()
    (ext_prog / "clean_report.md").write_text("# Clean Report\nEverything consistent.\n", encoding="utf-8")

    monkeypatch.setattr(rrca, "REPO_ROOT", fake_repo)

    # External --program-dir must NOT pick up fake_repo/.agent-workspace/reports/contradiction.md
    with mock.patch.object(sys, "argv", ["run_report_consistency_audit.py", "--program-dir", str(ext_prog)]):
        assert rrca.main() == 0

    # Contrast: internal --program-dir inside fake_repo DOES scan fake_repo/.agent-workspace/reports and fails
    internal_prog = fake_repo / "docs" / "agentic" / "mode5"
    internal_prog.mkdir(parents=True)
    with mock.patch.object(sys, "argv", ["run_report_consistency_audit.py", "--program-dir", str(internal_prog)]):
        assert rrca.main() == 1


# ---------------------------------------------------------------------------
# 13. validate_agent_setup.py
# ---------------------------------------------------------------------------


def test_validate_agent_setup_minimal_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vas = _load_module(SCRIPTS_DIR / "validate_agent_setup.py", "validate_agent_setup_ut")

    root = tmp_path / "agent_repo"
    root.mkdir()
    (root / "GEMINI.md").write_text("# Gemini Instructions\n", encoding="utf-8")
    rules = root / ".antigravity" / "rules" / "GLOBAL_DEVELOPMENT_RULES.md"
    rules.parent.mkdir(parents=True)
    rules.write_text("# Rules\nMode 5 long-horizon support.\n", encoding="utf-8")

    for skill in vas.REQUIRED_SKILLS:
        s_md = root / ".antigravity" / "skills" / skill / "SKILL.md"
        s_md.parent.mkdir(parents=True)
        s_md.write_text(f"---\nname: {skill}\n---\n", encoding="utf-8")

    monkeypatch.setattr(vas, "ROOT", root)
    assert vas.main() == 0

    # Negative: stray root .tmp artifact causes FAIL (exit 1)
    (root / "stray.tmp").write_text("junk", encoding="utf-8")
    assert vas.main() == 1


# ---------------------------------------------------------------------------
# 14. swarm_selftest.py on an isolated install.py run
# ---------------------------------------------------------------------------


def test_swarm_selftest_isolated_install(tmp_path: Path):
    selftest_path = SCRIPTS_DIR / "swarm_selftest.py"
    assert selftest_path.is_file(), "core_framework/scripts/swarm_selftest.py must exist"

    install_py = REPO_ROOT / "install.py"
    assert install_py.is_file()

    iso_home = tmp_path / "home"
    iso_repo = tmp_path / "target_repo"
    iso_vault = tmp_path / "vault"
    iso_home.mkdir()
    iso_repo.mkdir()

    install_res = subprocess.run(
        [
            sys.executable,
            str(install_py),
            "--home-dir",
            str(iso_home),
            "--target-repo",
            str(iso_repo),
            "--vault-dir",
            str(iso_vault),
            "--skip-rtk",
            "--skip-chub",
            "--skip-rea",
            "--skip-ast-metrics",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert install_res.returncode == 0, install_res.stderr or install_res.stdout

    selftest_mod = _load_module(selftest_path, "swarm_selftest_ut")
    result = selftest_mod.run_selftest(repo_root=REPO_ROOT, home_dir=iso_home)
    if isinstance(result, dict):
        assert result.get("passed") is True, result
    else:
        assert getattr(result, "passed", None) is True, result
