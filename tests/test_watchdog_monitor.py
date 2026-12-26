"""Unit, boundary, negative, and CLI tests for core_framework/scripts/watchdog_check.py."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import http.server
import importlib.util
import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG_PATH = REPO_ROOT / "core_framework" / "scripts" / "watchdog_check.py"
TOON_PATH = REPO_ROOT / "core_framework" / "scripts" / "toon_codec.py"


def _load_watchdog():
    spec = importlib.util.spec_from_file_location("watchdog_check", WATCHDOG_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_toon():
    spec = importlib.util.spec_from_file_location("toon_codec_for_test", TOON_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_transcript(path: Path, rows: list[dict[str, Any]], mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_constants_and_user_waiting_patterns_cz_en():
    wd = _load_watchdog()
    assert wd.STATE_ACTIVE_WORKING == "ACTIVE_WORKING"
    assert wd.STATE_COMPLETED_SILENT_HANDOFF == "COMPLETED_SILENT_HANDOFF"
    assert wd.STATE_STALLED_NO_PROGRESS == "STALLED_NO_PROGRESS"
    assert wd.STATE_WAITING_ON_USER == "WAITING_ON_USER"
    assert wd.DEFAULT_ACTIVE_WINDOW_SEC == 60.0
    assert wd.DEFAULT_STALL_SECONDS == 180.0
    assert wd.DEFAULT_MAX_NUDGES == 2
    assert wd.DEFAULT_LEASE_TTL_SEC == 6 * 3600

    waiting_cases = [
        "Mám pokračovat s nasazením?",
        "Chceš upravit i testy",
        "Would you like me to commit this",
        "Should I run the migration",
        "Please confirm before deleting the file",
        "Please approve the deployment plan",
        "Using ask_question for scope clarification",
        "ORCHESTRATION COMPLETE",
    ]
    for sample in waiting_cases:
        assert wd.detect_user_waiting_text(sample) is True, sample

    non_waiting_cases = [
        "",
        "   ",
        "Fixed ?query=1 in router. Running pytest now.",
        "All 12 tests passed and approved.",
        "Nyní spustím testy a opravím chybu.",
        "Running tests now.",
    ]
    for sample in non_waiting_cases:
        assert wd.detect_user_waiting_text(sample) is False, sample


def test_premature_promise_vs_user_waiting_cz_en():
    wd = _load_watchdog()
    promise_cases = [
        "Spouštím testy...",
        "Nyní opravím parser v modulu.",
        "Nyní implementuji kontrolu.",
        "Čekám na dokončení subagenta.",
        "Teď spustím pytest.",
        "Running tests now.",
        "Now I will edit the handler.",
        "Next I'll verify the endpoint.",
        "Starting the verification suite...",
        "Implementing the watchdog helper now.",
        "Checking the transcript logs...",
    ]
    for sample in promise_cases:
        assert wd.detect_premature_promise_text(sample) is True, sample

    non_promise_cases = [
        "",
        "Should I start running tests?",
        "Chceš, abych spustil testy?",
        "Would you like me to continue implementing this?",
        "Finished implementing the feature. All 10 tests passed.",
        "Done running tests; zero failures observed.",
        "Implemented watchdog module.\nAll tests verified and complete.",
    ]
    for sample in non_promise_cases:
        assert wd.detect_premature_promise_text(sample) is False, sample


def test_count_repeated_trailing_errors_and_stuck_detector():
    wd = _load_watchdog()
    err_row = lambda msg: {"type": "TOOL_RESULT", "tool": "run_command", "is_error": True, "output": msg}
    call_row = {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]}

    rows = [
        err_row("Created At: 2026-12-26T10:00:00Z\nError: module missing"),
        call_row,
        err_row("Created At: 2026-12-26T10:00:05Z\nError: module missing"),
        call_row,
        err_row("Created At: 2026-12-26T10:00:10Z\nError: module missing"),
    ]
    assert wd.count_repeated_trailing_errors(rows) == 3

    mixed_rows = [
        err_row("Error: first failure"),
        err_row("Error: second failure"),
        err_row("Error: second failure"),
    ]
    assert wd.count_repeated_trailing_errors(mixed_rows) == 2

    recovered_rows = rows + [{"type": "TOOL_RESULT", "is_error": False, "output": "Command exited with code 0\nok"}]
    assert wd.count_repeated_trailing_errors(recovered_rows) == 0

    final_planner_rows = rows + [{"type": "PLANNER_RESPONSE", "text": "Stopped retrying."}]
    assert wd.count_repeated_trailing_errors(final_planner_rows) == 0


def test_inspect_active_working_and_waiting_on_user(tmp_path: Path):
    wd = _load_watchdog()
    now = 1_760_000_000.0
    tp = tmp_path / "transcript.jsonl"

    _write_transcript(
        tp,
        [
            {"type": "USER_INPUT", "text": "Run tests"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
        ],
        mtime=now - 15.0,
    )
    active = wd.inspect_transcript_liveness(tp, now_ts=now)
    assert active["status"] == wd.STATE_ACTIVE_WORKING
    assert active["recommended_action"] == "wait_with_backoff"
    assert active["next_timer_sec"] == 240
    assert active["needs_action"] is False

    _write_transcript(
        tp,
        [{"type": "PLANNER_RESPONSE", "text": "Mám pokračovat s úpravou?"}],
        mtime=now - 5.0,
    )
    waiting = wd.inspect_transcript_liveness(tp, now_ts=now)
    assert waiting["status"] == wd.STATE_WAITING_ON_USER
    assert waiting["recommended_action"] == "do_not_interrupt"
    assert waiting["needs_action"] is False

    running_override = wd.inspect_transcript_liveness(
        tp, now_ts=now, conv_state={"run_state": "RUN_STATE_RUNNING", "update_time": "2026-12-26T10:00:00Z"}
    )
    assert running_override["status"] == wd.STATE_ACTIVE_WORKING
    assert running_override["next_timer_sec"] == 240

    _write_transcript(
        tp,
        [
            {"type": "PLANNER_RESPONSE", "text": "Should I proceed?"},
            {"type": "USER_INPUT", "text": "Yes, proceed."},
        ],
        mtime=now - 5.0,
    )
    after_reply = wd.inspect_transcript_liveness(tp, now_ts=now)
    assert after_reply["status"] == wd.STATE_ACTIVE_WORKING


def test_inspect_silent_handoff(tmp_path: Path):
    wd = _load_watchdog()
    now = 1_760_000_000.0
    tp = tmp_path / "transcript.jsonl"

    _write_transcript(
        tp,
        [{"type": "PLANNER_RESPONSE", "text": "Nyní spustím pytest na celý balík."}],
        mtime=now - 2.0,
    )
    handoff = wd.inspect_transcript_liveness(tp, now_ts=now)
    assert handoff["status"] == wd.STATE_COMPLETED_SILENT_HANDOFF
    assert handoff["recommended_action"] == "extract_and_continue"
    assert handoff["needs_action"] is True

    _write_transcript(
        tp,
        [{"type": "PLANNER_RESPONSE", "text": "Subagent finished 8/8 checks cleanly."}],
        mtime=now - 2.0,
    )
    sub_handoff = wd.inspect_transcript_liveness(
        tp, now_ts=now, conv_state={"run_state": "RUN_STATE_IDLE"}, is_subagent=True
    )
    assert sub_handoff["status"] == wd.STATE_COMPLETED_SILENT_HANDOFF
    assert sub_handoff["recommended_action"] == "extract_and_continue"


def test_inspect_stalled_and_nudge_breaker(tmp_path: Path):
    wd = _load_watchdog()
    now = 1_760_000_000.0
    tp = tmp_path / "transcript.jsonl"

    _write_transcript(
        tp,
        [{"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]}],
        mtime=now - 240.0,
    )
    stalled_idle = wd.inspect_transcript_liveness(tp, now_ts=now, nudge_count=0, max_nudges=2)
    assert stalled_idle["status"] == wd.STATE_STALLED_NO_PROGRESS
    assert stalled_idle["recommended_action"] == "nudge_once"
    assert stalled_idle["needs_action"] is True

    _write_transcript(
        tp,
        [
            {"type": "TOOL_RESULT", "is_error": True, "output": "Error: boom"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
            {"type": "TOOL_RESULT", "is_error": True, "output": "Error: boom"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
            {"type": "TOOL_RESULT", "is_error": True, "output": "Error: boom"},
        ],
        mtime=now - 5.0,
    )
    stalled_err = wd.inspect_transcript_liveness(tp, now_ts=now, nudge_count=1, max_nudges=2)
    assert stalled_err["status"] == wd.STATE_STALLED_NO_PROGRESS
    assert stalled_err["recommended_action"] == "nudge_once"

    escalated = wd.inspect_transcript_liveness(tp, now_ts=now, nudge_count=2, max_nudges=2)
    assert escalated["status"] == wd.STATE_STALLED_NO_PROGRESS
    assert escalated["recommended_action"] == "escalate_or_takeover"


def test_wave_lease_lifecycle_ttl_and_errors(tmp_path: Path):
    wd = _load_watchdog()
    assert wd.read_wave_lease(tmp_path) is None

    started = wd.start_wave_lease(
        tmp_path, wave_id="wave-alpha", phase="implementing", subagent_ids=["u1", "u2", "u1"], note="init"
    )
    assert started["wave_id"] == "wave-alpha"
    assert started["subagent_ids"] == ["u1", "u2"]
    assert started["nudge_count"] == 0
    assert started["status"] == "active"

    updated = wd.update_wave_lease(tmp_path, phase="reviewing", nudge_increment=1, note="nudge 1")
    assert updated["phase"] == "reviewing"
    assert updated["nudge_count"] == 1
    assert updated["note"] == "nudge 1"

    completed = wd.complete_wave_lease(tmp_path, status="completed", note="all green")
    assert completed["status"] == "completed"
    assert "completed_at" in completed

    loaded = wd.read_wave_lease(tmp_path)
    assert loaded is not None and loaded["status"] == "completed"

    # No lingering temp files from atomic writes
    state_dir = tmp_path / ".asw" / "state"
    assert [p.name for p in state_dir.iterdir()] == ["active-wave.json"]

    # TTL expiry check
    stale_data = dict(loaded)
    stale_data["updated_ts"] = time.time() - 7200.0
    stale_data["updated_at"] = "2020-01-01T00:00:00Z"
    (state_dir / "active-wave.json").write_text(json.dumps(stale_data), encoding="utf-8")
    assert wd.read_wave_lease(tmp_path, ttl_sec=60.0) is None

    # Corrupt JSON returns None
    (state_dir / "active-wave.json").write_text("{bad json", encoding="utf-8")
    assert wd.read_wave_lease(tmp_path) is None

    # Invalid completion status & missing lease update
    try:
        wd.complete_wave_lease(tmp_path, status="bogus")
        raise AssertionError("Expected ValueError for invalid completion status")
    except ValueError:
        pass
    try:
        wd.update_wave_lease(tmp_path / "missing_repo", phase="x")
        raise AssertionError("Expected FileNotFoundError for missing lease")
    except FileNotFoundError:
        pass


def _make_mock_conv_handler(captured: dict[str, Any]):
    class _MockHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            captured["path"] = self.path
            captured["csrf"] = self.headers.get("x-antigravity-csrf-token")
            captured["proto"] = self.headers.get("Connect-Protocol-Version")
            captured["body"] = json.loads(raw)
            state = "RUN_STATE_IDLE" if captured["body"].get("conversationId") == "conv-idle" else "RUN_STATE_RUNNING"
            payload = json.dumps({"runState": state, "updateTime": "2026-12-26T10:05:00Z"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            return

    return _MockHandler


def test_query_conversation_state_loopback_http(monkeypatch):
    wd = _load_watchdog()
    captured: dict[str, Any] = {}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_mock_conv_handler(captured))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-tok-123")
        res_run = wd.query_conversation_state("conv-run")
        assert res_run == {"run_state": "RUN_STATE_RUNNING", "update_time": "2026-12-26T10:05:00Z"}
        assert captured["path"] == "/product.v1.ConversationService/GetConversation"
        assert captured["csrf"] == "csrf-tok-123"
        assert captured["proto"] == "1"
        assert captured["body"] == {"conversationId": "conv-run"}

        res_idle = wd.query_conversation_state("conv-idle", ls_address=f"localhost:{port}", csrf_token="t2")
        assert res_idle == {"run_state": "RUN_STATE_IDLE", "update_time": "2026-12-26T10:05:00Z"}
    finally:
        server.shutdown()
        server.server_close()


def test_query_conversation_state_rejects_non_loopback_zero_packets(monkeypatch):
    wd = _load_watchdog()
    called = False

    def _forbid_urlopen(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("urlopen must not be called for non-loopback address")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)
    for bad_addr in (
        "198.51.100.42:8080",
        "example.com:8080",
        "https://127.0.0.1:443",
        "127.0.0.1:8080/extra",
        "user@127.0.0.1:8080",
    ):
        assert wd.query_conversation_state("conv-1", ls_address=bad_addr) is None
        assert called is False


def _run_wd_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(WATCHDOG_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _setup_secret_subagent_fixture(tmp_path: Path) -> tuple[Path, Path, str]:
    repo = tmp_path / "repo"
    brain = tmp_path / "brain"
    uid = "11111111-2222-3333-4444-555555555555"
    sub_log = brain / uid / ".system_generated" / "logs" / "transcript.jsonl"
    secret_text = (
        "Implemented connector with sk-testkey1234567890, "
        "Bearer tok_abcdef123456, "
        "ghp_TestGitHubToken12345, "
        "AIzaTestGoogleApiKey12345. "
        "Now I will run verification."
    )
    _write_transcript(sub_log, [{"type": "PLANNER_RESPONSE", "text": secret_text}])
    start_proc = _run_wd_cli("--repo", str(repo), "--start-wave", "--wave-id", "w-cli", "--subagents", uid, "--json")
    assert start_proc.returncode == 0, start_proc.stderr
    assert json.loads(start_proc.stdout)["wave_id"] == "w-cli"
    return repo, brain, uid


def test_cli_check_json_and_secret_redaction(tmp_path: Path):
    repo, brain, _ = _setup_secret_subagent_fixture(tmp_path)
    check_json = _run_wd_cli("--repo", str(repo), "--brain-root", str(brain), "--check", "--format", "json")
    assert check_json.returncode == 0, check_json.stderr
    payload = json.loads(check_json.stdout)
    assert payload["status"] == "COMPLETED_SILENT_HANDOFF"
    assert payload["needs_action"] is True
    assert payload["recommended_action"] == "extract_and_continue"
    excerpt = payload["targets"][0]["tail_excerpt"]
    assert len(excerpt) <= 400
    for leaked in ("sk-testkey", "tok_abcdef", "ghp_TestGitHub", "AIzaTestGoogle"):
        assert leaked not in excerpt
    for marker in ("[REDACTED_KEY]", "Bearer [REDACTED_TOKEN]", "[REDACTED_GH_TOKEN]", "[REDACTED_GOOGLE_KEY]"):
        assert marker in excerpt


def test_cli_check_toon_roundtrip(tmp_path: Path):
    repo, brain, _ = _setup_secret_subagent_fixture(tmp_path)
    check_toon = _run_wd_cli("--repo", str(repo), "--brain-root", str(brain), "--check", "--format", "toon")
    assert check_toon.returncode == 0, check_toon.stderr
    assert check_toon.stdout.startswith("# TOON-OBJECT\n")
    toon = _load_toon()
    assert toon.decode_toon(check_toon.stdout)["status"] == "COMPLETED_SILENT_HANDOFF"


def test_cli_toon_fallback_when_codec_absent(tmp_path: Path, monkeypatch):
    wd = _load_watchdog()
    monkeypatch.setattr(wd, "_load_encode_toon", lambda: None)
    rendered = wd._format_output({"status": "ACTIVE_WORKING", "targets": []}, "toon")
    assert json.loads(rendered)["status"] == "ACTIVE_WORKING"


def _run_stop_hook(cwd: Path, payload: dict) -> dict:
    hook = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-stop-check.mjs"
    proc = subprocess.run(
        ["node", str(hook)],
        input=json.dumps({**payload, "cwd": str(cwd)}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    return json.loads(proc.stdout)


def test_stop_hook_premature_promise_and_max2_circuit_breaker(tmp_path: Path):
    tx = tmp_path / "transcript.jsonl"
    _write_transcript(
        tx,
        [{"type": "PLANNER_RESPONSE", "content": "Dokončil jsem editaci, nyní spustím testy a ověřím opravu."}],
    )
    base_payload = {
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "continuationActive": False,
        "transcriptPath": str(tx),
    }
    r1 = _run_stop_hook(tmp_path, base_payload)
    r2 = _run_stop_hook(tmp_path, base_payload)
    r3 = _run_stop_hook(tmp_path, base_payload)
    assert r1["decision"] == "continue"
    assert "Premature-Stop" in r1["reason"]
    assert r2["decision"] == "continue"
    assert r3["decision"] == "", "Max-2 circuit breaker must prevent infinite Stop loops"


def test_stop_hook_user_waiting_never_interrupts(tmp_path: Path):
    tx = tmp_path / "transcript.jsonl"
    _write_transcript(
        tx,
        [{"type": "PLANNER_RESPONSE", "content": "Opravy jsou hotové. Chceš abych je commitnul a pushnul?"}],
    )
    out = _run_stop_hook(
        tmp_path,
        {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(tx),
        },
    )
    assert out["decision"] == ""


def test_stop_hook_active_wave_and_hook_dead_mans_switch(tmp_path: Path):
    wd = _load_watchdog()
    wd.start_wave_lease(tmp_path, wave_id="w-e2e", phase="implementing")
    tx = tmp_path / "transcript.jsonl"
    _write_transcript(tx, [{"type": "PLANNER_RESPONSE", "content": "Finished file edit cleanly."}])
    out = _run_stop_hook(
        tmp_path,
        {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(tx),
        },
    )
    assert out["decision"] == "continue"
    assert "w-e2e" in out["reason"]

    # Layer 2: verify asw-hook.mjs emits Watchdog Dead-Man's-Switch directive on /asw-loop
    hook = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-hook.mjs"
    res = subprocess.run(
        ["node", str(hook)],
        input=json.dumps({"cwd": str(tmp_path), "prompt": "/asw-loop implement feature", "skipRouter": True}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    injected = str(json.loads(res.stdout)["injectSteps"][0]["userMessage"])
    assert "Watchdog Dead-Man's-Switch" in injected
    assert "watchdog_check.py" in injected

