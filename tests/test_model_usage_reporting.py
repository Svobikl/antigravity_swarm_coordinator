"""Tests for per-model and local/cloud token usage reporting."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / ".antigravity" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_local_runner_records_usage_and_economizer_summarizes(tmp_path: Path) -> None:
    import local_helium_runner as lhr
    import token_economizer as te

    ledger_path = tmp_path / ".asw" / "state" / "token_usage_ledger.jsonl"
    lhr.record_token_usage(
        model="qwen4-35b-a3b",
        endpoint="http://127.0.0.1:8090/v1",
        usage={"prompt_tokens": 120, "completion_tokens": 45},
        ledger_path=ledger_path,
    )
    lhr.record_token_usage(
        model="qwen4-35b-a3b",
        endpoint="http://127.0.0.1:8090/v1",
        usage={"prompt_tokens": 80, "completion_tokens": 15},
        ledger_path=ledger_path,
    )

    transcript = tmp_path / "transcript.jsonl"
    rows = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Helium (Medium)</USER_SETTINGS_CHANGE>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-neon-high",
            "usage": {"input_tokens": 500, "cache_read_input_tokens": 200, "output_tokens": 90},
        },
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    summary = te.summarize_model_usage(
        transcript_path=transcript,
        ledger_path=ledger_path,
        repo=tmp_path,
    )
    by_key = {(m["model"], m["backend"]): m for m in summary["models"]}

    assert ("qwen4-35b-a3b", "local") in by_key
    local_entry = by_key[("qwen4-35b-a3b", "local")]
    assert local_entry["input_tokens"] == 200
    assert local_entry["output_tokens"] == 60
    assert local_entry["calls"] == 2
    assert local_entry["exact"] is True

    assert ("gemini-4-neon-high", "antigravity") in by_key
    cloud_entry = by_key[("gemini-4-neon-high", "antigravity")]
    assert cloud_entry["input_tokens"] == 500
    assert cloud_entry["output_tokens"] == 90
    assert "| Model |" in summary["markdown_table"]
    assert "qwen4-35b-a3b" in summary["markdown_table"]


def test_summarize_model_usage_empty_sources(tmp_path: Path) -> None:
    import token_economizer as te

    summary = te.summarize_model_usage(
        transcript_path=tmp_path / "missing.jsonl",
        ledger_path=tmp_path / "missing_ledger.jsonl",
        repo=tmp_path,
    )
    assert summary["models"] == []
    assert summary["total_input_tokens"] == 0
    assert summary["total_output_tokens"] == 0


def test_negative_malformed_ledger_and_invalid_usage(tmp_path: Path) -> None:
    import local_helium_runner as lhr
    import token_economizer as te

    ledger_path = tmp_path / ".asw" / "state" / "token_usage_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text("{corrupt-json\n\n[]\n", encoding="utf-8")

    # Missing usage falls back to deterministic char/4 estimation with exact=False
    lhr.record_token_usage(
        model="local-est",
        endpoint="http://127.0.0.1:8090/v1",
        usage=None,
        ledger_path=ledger_path,
        prompt_chars=40,
        output_chars=16,
    )
    summary = te.summarize_model_usage(
        transcript_path=tmp_path / "missing.jsonl",
        ledger_path=ledger_path,
        repo=tmp_path,
    )
    assert len(summary["models"]) == 1
    assert summary["models"][0]["exact"] is False
    assert summary["models"][0]["input_tokens"] == 10
    assert summary["models"][0]["output_tokens"] == 4


def test_transcript_estimation_without_raw_usage(tmp_path: Path) -> None:
    import token_economizer as te

    transcript = tmp_path / "transcript_no_usage.jsonl"
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Helium (Medium)</USER_SETTINGS_CHANGE>\nHello world",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "thinking": "Let me think about this carefully.",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo hi"}}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "RUN_COMMAND",
            "content": "hi\n",
        },
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    summary = te.summarize_model_usage(
        transcript_path=transcript,
        ledger_path=tmp_path / "missing_ledger.jsonl",
        repo=tmp_path,
    )
    assert len(summary["models"]) == 1
    entry = summary["models"][0]
    assert entry["model"] == "Gemini 4 Helium (Medium)"
    assert entry["backend"] == "antigravity"
    assert entry["exact"] is False
    assert entry["input_tokens"] > 0
    assert entry["output_tokens"] > 0


def test_auto_discover_latest_transcript_when_omitted(tmp_path: Path) -> None:
    import os
    import time
    import token_economizer as te
    import local_helium_runner as lhr

    brain = tmp_path / "brain"
    old_log = brain / "conv-old" / ".system_generated" / "logs" / "transcript.jsonl"
    new_log = brain / "conv-new" / ".system_generated" / "logs" / "transcript.jsonl"
    old_log.parent.mkdir(parents=True)
    new_log.parent.mkdir(parents=True)

    old_log.write_text(
        json.dumps({"type": "USER_INPUT", "content": "<USER_SETTINGS_CHANGE>Model Selection to OldModel</USER_SETTINGS_CHANGE>\nhi"}) + "\n",
        encoding="utf-8",
    )
    new_log.write_text(
        json.dumps({"type": "USER_INPUT", "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Neon (Medium)</USER_SETTINGS_CHANGE>\nhello"}) + "\n",
        encoding="utf-8",
    )
    now = time.time()
    os.utime(old_log, (now - 100, now - 100))
    os.utime(new_log, (now, now))

    ledger_path = tmp_path / ".asw" / "state" / "token_usage_ledger.jsonl"
    lhr.record_token_usage(
        model="qwen3.8-27b",
        endpoint="http://127.0.0.1:8090/v1",
        usage={"prompt_tokens": 50, "completion_tokens": 25},
        ledger_path=ledger_path,
    )

    summary = te.summarize_model_usage(
        transcript_path=None,
        ledger_path=ledger_path,
        repo=tmp_path,
        brain_root=brain,
    )
    by_key = {(m["model"], m["backend"]): m for m in summary["models"]}
    assert ("Gemini 4 Neon (Medium)", "antigravity") in by_key
    assert ("qwen3.8-27b", "local") in by_key
    assert ("OldModel", "antigravity") not in by_key
    assert summary["transcript_path"] == str(new_log)


def test_negative_auto_discover_missing_brain_root(tmp_path: Path) -> None:
    import token_economizer as te

    summary = te.summarize_model_usage(
        transcript_path=None,
        ledger_path=tmp_path / "missing.jsonl",
        repo=tmp_path,
        brain_root=tmp_path / "nonexistent_brain",
    )
    assert summary["transcript_path"] is None
    assert summary["models"] == []


def test_dedup_across_repo_and_global_ledger(tmp_path: Path) -> None:
    import token_economizer as te

    repo_ledger = tmp_path / ".asw" / "state" / "token_usage_ledger.jsonl"
    global_ledger = tmp_path / "global_ledger.jsonl"
    repo_ledger.parent.mkdir(parents=True, exist_ok=True)

    c1 = {
        "call_id": "call-1",
        "backend": "local",
        "model": "qwen3.8-27b",
        "input_tokens": 197,
        "output_tokens": 2810,
        "exact": True,
    }
    c2 = {
        "call_id": "call-2",
        "backend": "local",
        "model": "qwen3.8-27b",
        "input_tokens": 210,
        "output_tokens": 1710,
        "exact": True,
    }
    repo_ledger.write_text(json.dumps(c1) + "\n", encoding="utf-8")
    global_ledger.write_text(json.dumps(c1) + "\n" + json.dumps(c2) + "\n", encoding="utf-8")

    summary = te.summarize_model_usage(
        transcript_path=tmp_path / "missing.jsonl",
        ledger_path=repo_ledger,
        global_ledger_path=global_ledger,
        repo=tmp_path,
    )
    assert len(summary["models"]) == 1
    m = summary["models"][0]
    assert m["calls"] == 2
    assert m["input_tokens"] == 407
    assert m["output_tokens"] == 4520


def test_format_compact_tokens_k_m_b_and_negative(tmp_path: Path) -> None:
    import token_economizer as te

    assert te.format_compact_tokens(-5) == "0"
    assert te.format_compact_tokens(0) == "0"
    assert te.format_compact_tokens(197) == "197"
    assert te.format_compact_tokens(2810) == "2.8K"
    assert te.format_compact_tokens(240500) == "240.5K"
    assert te.format_compact_tokens(32500000) == "32.5M"
    assert te.format_compact_tokens(1240000000) == "1.2B"

    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "call_id": "fmt-1",
                "backend": "local",
                "model": "qwen3.8-27b",
                "input_tokens": 240500,
                "cache_read_input_tokens": 32500000,
                "output_tokens": 2810,
                "exact": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    summary = te.summarize_model_usage(
        transcript_path=tmp_path / "missing.jsonl",
        ledger_path=ledger,
        repo=tmp_path,
    )
    assert "240.5K" in summary["markdown_table"]
    assert "32.5M" in summary["markdown_table"]
    assert "2.8K" in summary["markdown_table"]


def test_scope_task_vs_session_and_compact_nudge_300k(tmp_path: Path) -> None:
    import token_economizer as te

    transcript = tmp_path / "t.jsonl"
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-12-16T10:00:00Z",
            "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Helium (Medium)</USER_SETTINGS_CHANGE>\nOld task " + ("a" * 4000),
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-16T10:00:05Z",
            "content": "Old answer " + ("b" * 4000),
        },
        {
            "step_index": 2,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-12-17T09:00:00Z",
            "content": "New tiny task",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-17T09:00:02Z",
            "content": "Short reply",
        },
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps({"call_id": "old-1", "ts": "2026-12-16T10:00:02Z", "backend": "local", "model": "qwen3.8-27b", "input_tokens": 500, "output_tokens": 500, "exact": True})
        + "\n"
        + json.dumps({"call_id": "new-1", "ts": "2026-12-17T09:00:01Z", "backend": "local", "model": "qwen3.8-27b", "input_tokens": 20, "output_tokens": 10, "exact": True})
        + "\n",
        encoding="utf-8",
    )

    task_res = te.summarize_model_usage(transcript_path=transcript, ledger_path=ledger, repo=tmp_path, scope="task")
    sess_res = te.summarize_model_usage(transcript_path=transcript, ledger_path=ledger, repo=tmp_path, scope="session")
    assert task_res["total_input_tokens"] < sess_res["total_input_tokens"]
    local_task = next(m for m in task_res["models"] if m["backend"] == "local")
    assert local_task["calls"] == 1
    assert local_task["input_tokens"] == 20

    # Compact nudge: silent below 300K, active above 300K
    assert te.check_compact_nudge(transcript, threshold_tokens=300_000) == ""
    nudge = te.check_compact_nudge(transcript, threshold_tokens=100)
    assert "/compact" in nudge


def test_gemini_md_budget_and_invariants() -> None:
    gemini_path = REPO_ROOT / "global_entrypoint" / "GEMINI.md"
    raw = gemini_path.read_text(encoding="utf-8")
    assert len(raw.encode("utf-8")) <= 6500, f"GEMINI.md too large: {len(raw.encode('utf-8'))} bytes"
    for required in (
        "Zero Heuristic Substitution",
        "local_helium_runner.py",
        "FALLBACK_TO_HELIUM",
        "Golden Reference & End-to-End Decision Parity Gate",
        "Mandatory Rendered DOM & Shadow-Root Zero-Error-Card Gate",
        "BLOCKED_ON_HARDWARE_AUTH",
    ):
        assert required in raw


def test_slim_global_skills_installer_option(tmp_path: Path) -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    import install as install_mod

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    res = install_mod.run_install(
        repo_root=REPO_ROOT,
        home_dir=fake_home,
        skip_prompt=True,
        skip_skills=False,
        slim_global_skills=True,
        skip_plugin=True,
        skip_vault=True,
        skip_rtk=True,
        skip_chub=True,
        skip_rea=True,
        skip_ast_metrics=True,
        install_laya=False,
    )
    assert res["skills_installed"] <= 30
    assert res["skills_archived_to_library"] > 100
    assert (fake_home / ".gemini" / "config" / "skills" / "swarm-coordinator" / "SKILL.md").is_file()
    assert (fake_home / ".gemini" / "skill-library").is_dir()


def _load_script_module(name: str, path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_m1_subagent_transcript_aggregation_and_scopes(tmp_path: Path) -> None:
    """M1: Parent + child + grandchild transcripts aggregate accurately across session/task/both without double-counting."""
    ag_te = _load_script_module("ag_te_m1", REPO_ROOT / ".antigravity" / "scripts" / "token_economizer.py")
    core_te = _load_script_module("core_te_m1", REPO_ROOT / "core_framework" / "scripts" / "token_economizer.py")

    brain = tmp_path / "brain"
    parent_id = "11111111-1111-1111-1111-111111111111"
    child1_id = "22222222-2222-2222-2222-222222222222"
    child2_id = "33333333-3333-3333-3333-333333333333"
    grand_id = "44444444-4444-4444-4444-444444444444"

    def _tx_path(uid: str) -> Path:
        p = brain / uid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    parent_tx = _tx_path(parent_id)
    child1_tx = _tx_path(child1_id)
    child2_tx = _tx_path(child2_id)
    grand_tx = _tx_path(grand_id)

    parent_rows = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T10:00:00Z", "content": "Old task"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T10:00:05Z",
            "model": "gemini-4-carbon-medium",
            "input_tokens": 100,
            "cache_read_tokens": 50,
            "output_tokens": 20,
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "created_at": "2026-12-23T10:00:10Z",
            "content": (
                "Created the following subagent:\n"
                + json.dumps({"conversationId": child1_id, "logAbsoluteUri": f"file:///C:/brain/{child1_id}/.system_generated/logs/transcript.jsonl"})
            ),
        },
        {"step_index": 3, "type": "USER_INPUT", "created_at": "2026-12-23T11:00:00Z", "content": "Current task"},
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T11:00:05Z",
            "model": "gemini-4-carbon-medium",
            "input_tokens": 300,
            "cache_read_tokens": 1000,
            "output_tokens": 40,
            "tool_calls": [{"name": "send_message", "args": {"Recipient": child2_id, "Message": "ping"}}],
        },
        {
            "step_index": 5,
            "type": "GENERIC",
            "created_at": "2026-12-23T11:00:10Z",
            "content": (
                "Created the following subagent:\n"
                + json.dumps({"conversationId": child2_id, "logAbsoluteUri": (brain / child2_id / ".system_generated" / "logs" / "transcript.jsonl").as_uri()})
            ),
        },
        {
            "step_index": 6,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-23T11:01:00Z",
            "content": f"<SYSTEM_MESSAGE>\n[Message] sender={child2_id} content=done\n</SYSTEM_MESSAGE>",
        },
    ]
    child1_rows = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T10:00:15Z",
            "model": "gemini-4-helium-tiered-high",
            "input_tokens": 500,
            "cache_read_tokens": 200,
            "output_tokens": 80,
        },
    ]
    child2_rows = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T10:30:00Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 999,
            "cache_read_tokens": 0,
            "output_tokens": 99,
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T11:00:20Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 700,
            "cache_read_tokens": 300,
            "output_tokens": 60,
            "tool_calls": [{"name": "send_message", "args": {"Recipient": parent_id, "Message": "cycle check"}}],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "created_at": "2026-12-23T11:00:25Z",
            "content": (
                "Created the following subagent:\n"
                + json.dumps({"conversationId": grand_id, "logAbsoluteUri": (brain / grand_id / ".system_generated" / "logs" / "transcript.jsonl").as_uri()})
            ),
        },
    ]
    grand_rows = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T11:00:30Z",
            "model": "gemini-4-helium-tiered-xhigh",
            "input_tokens": 250,
            "cache_read_tokens": 100,
            "output_tokens": 30,
        },
    ]

    for p, rows in ((parent_tx, parent_rows), (child1_tx, child1_rows), (child2_tx, child2_rows), (grand_tx, grand_rows)):
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    for te in (ag_te, core_te):
        both = te.summarize_model_usage(
            transcript_path=parent_tx,
            ledger_path=tmp_path / "missing_ledger.jsonl",
            repo=tmp_path,
            scope="both",
        )
        sess_by_model = {m["model"]: m for m in both["models"]}
        assert sess_by_model["gemini-4-carbon-medium"]["input_tokens"] == 400
        assert sess_by_model["gemini-4-carbon-medium"]["output_tokens"] == 60
        assert sess_by_model["gemini-4-carbon-medium"]["calls"] == 2
        assert sess_by_model["gemini-4-helium-tiered-high"]["input_tokens"] == 500
        # child2 mentioned 3 times in parent (Recipient, conversationId, sender=) -> counted ONCE!
        assert sess_by_model["gemini-4-neon-high"]["input_tokens"] == 1699
        assert sess_by_model["gemini-4-neon-high"]["calls"] == 2
        assert sess_by_model["gemini-4-helium-tiered-xhigh"]["input_tokens"] == 250
        assert all(m["exact"] is True for m in both["models"])

        task_by_model = {m["model"]: m for m in both["last_task"]["models"]}
        assert "gemini-4-helium-tiered-high" not in task_by_model
        assert task_by_model["gemini-4-carbon-medium"]["input_tokens"] == 300
        assert task_by_model["gemini-4-neon-high"]["input_tokens"] == 700
        assert task_by_model["gemini-4-neon-high"]["output_tokens"] == 60
        assert task_by_model["gemini-4-neon-high"]["calls"] == 1
        assert task_by_model["gemini-4-helium-tiered-xhigh"]["input_tokens"] == 250


def test_m2_exact_api_no_generic_inflation_and_receipt_writing(tmp_path: Path) -> None:
    """M2: Mixed PLANNER_RESPONSE + GENERIC/USER_INPUT uses exact API counters only; legacy falls back to est.; receipt gated cleanly."""
    import subprocess

    ag_te = _load_script_module("ag_te_m2", REPO_ROOT / ".antigravity" / "scripts" / "token_economizer.py")
    core_te = _load_script_module("core_te_m2", REPO_ROOT / "core_framework" / "scripts" / "token_economizer.py")

    tx_exact = tmp_path / "exact_tx.jsonl"
    tx_exact_rows = [
        {"step_index": 0, "type": "USER_INPUT", "content": "Huge prompt " + ("P" * 2000)},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "input_tokens": 111,
            "cache_read_tokens": 400,
            "output_tokens": 22,
        },
        {"step_index": 2, "type": "GENERIC", "content": "Massive tool output " + ("G" * 8000)},
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-carbon-medium",
            "input_tokens": 222,
            "cache_read_tokens": 600,
            "output_tokens": 33,
        },
    ]
    tx_exact.write_text("\n".join(json.dumps(r) for r in tx_exact_rows) + "\n", encoding="utf-8")

    tx_legacy = tmp_path / "legacy_tx.jsonl"
    tx_legacy_rows = [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Helium (High)</USER_SETTINGS_CHANGE>\nHi"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Legacy reply without API usage."},
        {"step_index": 2, "type": "GENERIC", "content": "Tool stdout " + ("Z" * 400)},
    ]
    tx_legacy.write_text("\n".join(json.dumps(r) for r in tx_legacy_rows) + "\n", encoding="utf-8")

    asw_repo = tmp_path / "asw_repo"
    (asw_repo / ".asw").mkdir(parents=True)
    plain_repo = tmp_path / "plain_repo"
    plain_repo.mkdir()

    for te in (ag_te, core_te):
        exact_res = te.summarize_model_usage(
            transcript_path=tx_exact,
            ledger_path=tmp_path / "none.jsonl",
            repo=asw_repo,
            scope="session",
        )
        assert len(exact_res["models"]) == 1
        entry = exact_res["models"][0]
        assert entry["model"] == "gemini-4-carbon-medium"
        assert entry["input_tokens"] == 333
        assert entry["cache_read_input_tokens"] == 1000
        assert entry["output_tokens"] == 55
        assert entry["calls"] == 2
        assert entry["exact"] is True
        assert "exact (API)" in exact_res["markdown_table"]
        assert not (asw_repo / ".asw" / "state" / "last-model-usage-report.json").exists()

        legacy_res = te.summarize_model_usage(
            transcript_path=tx_legacy,
            ledger_path=tmp_path / "none.jsonl",
            repo=asw_repo,
            scope="session",
        )
        assert len(legacy_res["models"]) == 1
        assert legacy_res["models"][0]["exact"] is False
        assert "est." in legacy_res["markdown_table"]

    # write_receipt=True writes atomic receipt
    ag_te.summarize_model_usage(
        transcript_path=tx_exact,
        ledger_path=tmp_path / "none.jsonl",
        repo=asw_repo,
        scope="both",
        write_receipt=True,
    )
    receipt_file = asw_repo / ".asw" / "state" / "last-model-usage-report.json"
    assert receipt_file.is_file()
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["scope"] == "both"
    assert receipt["total_input_tokens"] == 333
    assert receipt["total_output_tokens"] == 55
    assert isinstance(receipt["ts"], int) and receipt["ts"] > 0
    assert receipt["iso_ts"]

    # CLI --model-usage-report writes receipt for ASW repo, skips non-ASW repo
    import os

    receipt_file.unlink()
    fake_home = tmp_path / "cli_home"
    fake_home.mkdir()
    cli_env = {**os.environ, "HOME": str(fake_home), "USERPROFILE": str(fake_home)}
    proc_asw = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / ".antigravity" / "scripts" / "token_economizer.py"),
            "--model-usage-report",
            "--transcript",
            str(tx_exact),
            "--scope",
            "both",
            "--repo",
            str(asw_repo),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=True,
    )
    cli_out = json.loads(proc_asw.stdout)
    assert cli_out["total_input_tokens"] == 333
    assert receipt_file.is_file()

    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / ".antigravity" / "scripts" / "token_economizer.py"),
            "--model-usage-report",
            "--transcript",
            str(tx_exact),
            "--scope",
            "session",
            "--repo",
            str(plain_repo),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=True,
    )
    assert not (plain_repo / ".asw").exists()


def test_m3_local_helium_ledger_isolation_and_env_override(tmp_path: Path, monkeypatch) -> None:
    """M3: record_token_usage isolates repo/global ledgers under pytest or ASW_SKIP_TOKEN_LEDGER=1, honors ASW_TOKEN_USAGE_LEDGER."""
    ag_lhr = _load_script_module("ag_lhr_m3", REPO_ROOT / ".antigravity" / "scripts" / "local_helium_runner.py")
    core_lhr = _load_script_module("core_lhr_m3", REPO_ROOT / "core_framework" / "scripts" / "local_helium_runner.py")

    fake_cwd = tmp_path / "cwd_repo"
    fake_cwd.mkdir()
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.chdir(fake_cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    repo_ledger = fake_cwd / ".asw" / "state" / "token_usage_ledger.jsonl"
    global_ledger = fake_home / ".gemini" / ".asw-token-usage-ledger.jsonl"

    for lhr in (ag_lhr, core_lhr):
        # 1. Under PYTEST_CURRENT_TEST and no explicit ledger -> zero disk writes
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_m3_local_helium_ledger_isolation_and_env_override")
        monkeypatch.delenv("ASW_TOKEN_USAGE_LEDGER", raising=False)
        monkeypatch.delenv("ASW_SKIP_TOKEN_LEDGER", raising=False)
        ret = lhr.record_token_usage(
            model="synthetic-pytest-model",
            endpoint="http://127.0.0.1:8090/v1",
            usage={"prompt_tokens": 10, "completion_tokens": 5},
        )
        assert ret == repo_ledger
        assert not repo_ledger.exists()
        assert not global_ledger.exists()

        # 2. Under ASW_SKIP_TOKEN_LEDGER=1 without PYTEST_CURRENT_TEST -> zero disk writes
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setenv("ASW_SKIP_TOKEN_LEDGER", "1")
        lhr.record_token_usage(
            model="synthetic-skip-model",
            endpoint="http://127.0.0.1:8090/v1",
            usage={"prompt_tokens": 10, "completion_tokens": 5},
        )
        assert not repo_ledger.exists()
        assert not global_ledger.exists()

        # 3. ASW_TOKEN_USAGE_LEDGER overrides skip and records to isolated file only (not global)
        env_ledger = tmp_path / "isolated_env_ledger.jsonl"
        monkeypatch.setenv("ASW_TOKEN_USAGE_LEDGER", str(env_ledger))
        out_path = lhr.record_token_usage(
            model="env-isolated-model",
            endpoint="http://127.0.0.1:8090/v1",
            usage={"prompt_tokens": 15, "completion_tokens": 7},
        )
        assert out_path == env_ledger
        assert env_ledger.is_file()
        assert "env-isolated-model" in env_ledger.read_text(encoding="utf-8")
        assert not repo_ledger.exists()
        assert not global_ledger.exists()
        env_ledger.unlink()

        # 4. Explicit ledger_path overrides skip and records to explicit path only
        explicit = tmp_path / "explicit_ledger.jsonl"
        monkeypatch.delenv("ASW_TOKEN_USAGE_LEDGER", raising=False)
        out_exp = lhr.record_token_usage(
            model="explicit-model",
            endpoint="http://127.0.0.1:8090/v1",
            usage={"prompt_tokens": 20, "completion_tokens": 9},
            ledger_path=explicit,
        )
        assert out_exp == explicit
        assert explicit.is_file()
        assert not repo_ledger.exists()
        assert not global_ledger.exists()
        explicit.unlink()

        # 5. Normal production mode (no skip flags, no explicit ledger) writes repo + global
        monkeypatch.delenv("ASW_SKIP_TOKEN_LEDGER", raising=False)
        out_prod = lhr.record_token_usage(
            model="prod-local-model",
            endpoint="http://127.0.0.1:8090/v1",
            usage={"prompt_tokens": 30, "completion_tokens": 11},
        )
        assert out_prod == repo_ledger
        assert repo_ledger.is_file()
        assert global_ledger.is_file()
        assert "prod-local-model" in repo_ledger.read_text(encoding="utf-8")
        assert "prod-local-model" in global_ledger.read_text(encoding="utf-8")
        repo_ledger.unlink()
        global_ledger.unlink()


def test_m4_stop_hook_completed_plan_telemetry_gate(tmp_path: Path) -> None:
    """M4: asw-stop-check.mjs enforces 1-shot Mandatory Per-Model Token Telemetry Gate on freshly completed plans."""
    import os
    import subprocess
    import time

    stop_script = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-stop-check.mjs"

    def _run_stop(ws: Path, transcript: Path | None = None, extra_env: dict[str, str] | None = None) -> dict:
        payload: dict[str, object] = {
            "cwd": str(ws),
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
        }
        if transcript is not None:
            payload["transcriptPath"] = str(transcript)
        env = dict(os.environ)
        env.pop("ASW_TOKEN_ECONOMIZER_ENABLED", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            ["node", str(stop_script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=True,
        )
        return json.loads(proc.stdout)

    # Test 1 & 2: Missing telemetry on freshly completed plan -> 1-shot continue, 2nd call -> ""
    ws1 = tmp_path / "ws1"
    (ws1 / ".asw" / "plans").mkdir(parents=True)
    (ws1 / ".asw" / "plans" / "demo.md").write_text(
        "---\nstatus: completed\n---\n# Demo\n- [x] Task 1\n- [x] Task 2\n",
        encoding="utf-8",
    )
    tx1 = ws1 / "tx1.jsonl"
    tx1.write_text(
        json.dumps({"type": "USER_INPUT", "content": "finish demo"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "All done without table."}) + "\n",
        encoding="utf-8",
    )
    out1 = _run_stop(ws1, transcript=tx1)
    assert out1["decision"] == "continue"
    assert "Mandatory Per-Model Token Telemetry Gate:" in out1["reason"]
    assert "--model-usage-report --scope both --repo ." in out1["reason"]
    assert (ws1 / ".asw" / "state" / ".telemetry-stop-guard.json").is_file()

    out2 = _run_stop(ws1, transcript=tx1)
    assert out2 == {"decision": ""}

    # Test 3: Satisfied via .asw/state/last-model-usage-report.json receipt -> "" immediately
    ws2 = tmp_path / "ws2"
    (ws2 / ".asw" / "plans").mkdir(parents=True)
    (ws2 / ".asw" / "state").mkdir(parents=True)
    plan2 = ws2 / ".asw" / "plans" / "demo2.md"
    plan2.write_text("---\nstatus: completed\n---\n# Demo 2\n- [x] Task 1\n", encoding="utf-8")
    plan2_mtime_ms = int(plan2.stat().st_mtime * 1000)
    (ws2 / ".asw" / "state" / "last-model-usage-report.json").write_text(
        json.dumps({"ts": plan2_mtime_ms + 500, "scope": "both"}),
        encoding="utf-8",
    )
    assert _run_stop(ws2) == {"decision": ""}

    # Test 4: Satisfied via rendered Markdown table in transcriptPath after latest USER_INPUT
    ws3 = tmp_path / "ws3"
    (ws3 / ".asw" / "plans").mkdir(parents=True)
    (ws3 / ".asw" / "plans" / "demo3.md").write_text(
        "---\nstatus: completed\n---\n# Demo 3\n- [x] Task 1\n",
        encoding="utf-8",
    )
    tx3_old_only = ws3 / "tx3_old.jsonl"
    tx3_old_only.write_text(
        json.dumps({"type": "USER_INPUT", "content": "old task"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "| Model | Backend | Calls |\n| --- | --- | --- |"}) + "\n"
        + json.dumps({"type": "USER_INPUT", "content": "new task"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "forgot table"}) + "\n",
        encoding="utf-8",
    )
    # Table before latest USER_INPUT does NOT satisfy current turn
    out3_miss = _run_stop(ws3, transcript=tx3_old_only)
    assert out3_miss["decision"] == "continue"

    ws4 = tmp_path / "ws4"
    (ws4 / ".asw" / "plans").mkdir(parents=True)
    (ws4 / ".asw" / "plans" / "demo4.md").write_text(
        "---\nstatus: completed\n---\n# Demo 4\n- [x] Task 1\n",
        encoding="utf-8",
    )
    tx4_ok = ws4 / "tx4_ok.jsonl"
    tx4_ok.write_text(
        json.dumps({"type": "USER_INPUT", "content": "finish demo4"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "| Model | Backend | Calls |\n| gemini-4 | antigravity | 1 |"}) + "\n",
        encoding="utf-8",
    )
    assert _run_stop(ws4, transcript=tx4_ok) == {"decision": ""}

    # Test 5: Non-interference (done with unchecked > 0, deferred-work.md, > 30m old, and disabled env)
    ws5 = tmp_path / "ws5"
    (ws5 / ".asw" / "plans").mkdir(parents=True)
    (ws5 / ".asw" / "plans" / "done_leftover.md").write_text(
        "---\nstatus: done\n---\n- [x] Done\n- [ ] Leftover\n",
        encoding="utf-8",
    )
    (ws5 / ".asw" / "plans" / "deferred-work.md").write_text(
        "# Deferred\n- [x] Item 1\n",
        encoding="utf-8",
    )
    old_plan = ws5 / ".asw" / "plans" / "old_completed.md"
    old_plan.write_text("---\nstatus: completed\n---\n- [x] Old\n", encoding="utf-8")
    forty_min_ago = time.time() - (40 * 60)
    os.utime(old_plan, (forty_min_ago, forty_min_ago))
    assert _run_stop(ws5) == {"decision": ""}

    # Disabled ASW_TOKEN_ECONOMIZER_ENABLED=0 skips telemetry gate
    assert _run_stop(ws3, transcript=tx3_old_only, extra_env={"ASW_TOKEN_ECONOMIZER_ENABLED": "0"}) == {"decision": ""}

    # F3 Negative 1: GENERIC row containing "| Model | Backend | Calls |" must NOT satisfy Stop gate
    ws_gen = tmp_path / "ws_gen"
    (ws_gen / ".asw" / "plans").mkdir(parents=True)
    (ws_gen / ".asw" / "plans" / "gen_demo.md").write_text(
        "---\nstatus: completed\n---\n# Gen\n- [x] Task 1\n",
        encoding="utf-8",
    )
    tx_gen = ws_gen / "tx_gen.jsonl"
    tx_gen.write_text(
        json.dumps({"type": "USER_INPUT", "content": "finish gen"}) + "\n"
        + json.dumps({"type": "GENERIC", "content": json.dumps({"markdown_table": "| Model | Backend | Calls |\n| a | b | 1 |"})}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "Done without printing table."}) + "\n",
        encoding="utf-8",
    )
    out_gen = _run_stop(ws_gen, transcript=tx_gen)
    assert out_gen["decision"] == "continue"

    # F3 Negative 2: Wrong-scope ("task") receipt or stale receipt (ts < planMtimeMs) must NOT satisfy Stop gate
    ws_bad_rcpt = tmp_path / "ws_bad_rcpt"
    (ws_bad_rcpt / ".asw" / "plans").mkdir(parents=True)
    (ws_bad_rcpt / ".asw" / "state").mkdir(parents=True)
    bad_plan = ws_bad_rcpt / ".asw" / "plans" / "bad_rcpt.md"
    bad_plan.write_text("---\nstatus: completed\n---\n# Bad Receipt\n- [x] Task 1\n", encoding="utf-8")
    bad_plan_ms = int(bad_plan.stat().st_mtime * 1000)
    receipt_p = ws_bad_rcpt / ".asw" / "state" / "last-model-usage-report.json"
    receipt_p.write_text(json.dumps({"ts": bad_plan_ms + 500, "scope": "task"}), encoding="utf-8")
    assert _run_stop(ws_bad_rcpt)["decision"] == "continue"

    ws_stale_rcpt = tmp_path / "ws_stale_rcpt"
    (ws_stale_rcpt / ".asw" / "plans").mkdir(parents=True)
    (ws_stale_rcpt / ".asw" / "state").mkdir(parents=True)
    stale_plan = ws_stale_rcpt / ".asw" / "plans" / "stale_rcpt.md"
    stale_plan.write_text("---\nstatus: completed\n---\n# Stale Receipt\n- [x] Task 1\n", encoding="utf-8")
    stale_plan_ms = int(stale_plan.stat().st_mtime * 1000)
    (ws_stale_rcpt / ".asw" / "state" / "last-model-usage-report.json").write_text(
        json.dumps({"ts": stale_plan_ms - 1000, "scope": "both"}),
        encoding="utf-8",
    )
    assert _run_stop(ws_stale_rcpt)["decision"] == "continue"

    # F6: Fail-open when .asw/state is unwritable (file blocking directory creation) -> never infinite loop
    ws_ro = tmp_path / "ws_ro"
    (ws_ro / ".asw" / "plans").mkdir(parents=True)
    (ws_ro / ".asw" / "plans" / "ro_plan.md").write_text(
        "---\nstatus: completed\n---\n- [x] Task 1\n",
        encoding="utf-8",
    )
    (ws_ro / ".asw" / "state").write_text("not-a-directory", encoding="utf-8")
    assert _run_stop(ws_ro) == {"decision": ""}


def test_f2_f4_f5_f7_strict_downward_subagents_root_discovery_model_switch_and_iso_epoch(tmp_path: Path) -> None:
    """F2/F4/F5/F7: Strict 8-4-4-4-12 downward child discovery, root parent resolution, pre-since_ts model switch, and ISO epoch boundary."""
    import os
    import time

    ag_te = _load_script_module("ag_te_f2457", REPO_ROOT / ".antigravity" / "scripts" / "token_economizer.py")
    core_te = _load_script_module("core_te_f2457", REPO_ROOT / "core_framework" / "scripts" / "token_economizer.py")

    brain = tmp_path / "brain"
    parent_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    child_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    unrelated_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    bad_dash_id = "------------------------------------"

    def _tx(uid: str) -> Path:
        p = brain / uid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    parent_tx = _tx(parent_id)
    child_tx = _tx(child_id)
    unrelated_tx = _tx(unrelated_id)
    _tx(bad_dash_id).write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "model": "bad-dash-model", "input_tokens": 9999, "output_tokens": 999}) + "\n",
        encoding="utf-8",
    )

    # Parent created child in turn 1, and in turn 2 lists brain/unrelated in GENERIC ls output (must NOT ingest unrelated)
    parent_rows = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-23T10:00:00Z", "content": "Turn 1"},
        {
            "step_index": 1,
            "type": "GENERIC",
            "created_at": "2026-12-23T10:00:05Z",
            "content": (
                "Created the following subagent:\n"
                + json.dumps({"conversationId": child_id, "logAbsoluteUri": child_tx.as_uri()})
            ),
        },
        {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-23T18:54:21.500Z", "content": "Turn 2"},
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T18:54:21.500Z",
            "model": "gemini-4-carbon-medium",
            "input_tokens": 100,
            "cache_read_tokens": 0,
            "output_tokens": 10,
        },
        {
            "step_index": 4,
            "type": "GENERIC",
            "created_at": "2026-12-23T18:54:22Z",
            "content": (
                f"Command exited with code 0\n"
                f"brain/{unrelated_id}/.system_generated/logs/transcript.jsonl\n"
                f"brain/{bad_dash_id}/.system_generated/logs/transcript.jsonl\n"
            ),
        },
    ]
    # Child has SYSTEM_MESSAGE sender=parent (must NOT walk up!), model switch old-helium -> new-neon before since_ts,
    # fractional-second older row, missing created_at row, exact-boundary row, and +01:00 offset row.
    child_rows = [
        {
            "step_index": 0,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-23T10:00:06Z",
            "content": f"<SYSTEM_MESSAGE>\n[Message] sender={parent_id} content=hi\n</SYSTEM_MESSAGE>",
        },
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "created_at": "2026-12-23T10:00:07Z",
            "content": "<USER_SETTINGS_CHANGE>Model Selection to old-helium</USER_SETTINGS_CHANGE>",
        },
        {
            "step_index": 2,
            "type": "USER_INPUT",
            "created_at": "2026-12-23T10:15:00Z",
            "content": "<USER_SETTINGS_CHANGE>Model Selection to new-neon</USER_SETTINGS_CHANGE>",
        },
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T18:54:21Z",
            "input_tokens": 555,
            "output_tokens": 55,
        },
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "input_tokens": 444,
            "output_tokens": 44,
        },
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T18:54:21.500Z",
            "input_tokens": 200,
            "cache_read_tokens": 0,
            "output_tokens": 20,
        },
        {
            "step_index": 6,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T19:54:22+01:00",
            "input_tokens": 300,
            "cache_read_tokens": 0,
            "output_tokens": 30,
        },
    ]
    unrelated_rows = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-23T18:54:25Z",
            "model": "unrelated-leak-model",
            "input_tokens": 88888,
            "output_tokens": 8888,
        },
    ]

    parent_tx.write_text("\n".join(json.dumps(r) for r in parent_rows) + "\n", encoding="utf-8")
    child_tx.write_text("\n".join(json.dumps(r) for r in child_rows) + "\n", encoding="utf-8")
    unrelated_tx.write_text("\n".join(json.dumps(r) for r in unrelated_rows) + "\n", encoding="utf-8")

    # Make child_tx newest in brain to verify _discover_latest_transcript resolves UP to parent_tx
    now = time.time()
    os.utime(unrelated_tx, (now - 100, now - 100))
    os.utime(parent_tx, (now - 10, now - 10))
    os.utime(child_tx, (now, now))

    for te in (ag_te, core_te):
        # F2: Scanning directly from child_tx must NOT walk up into parent_tx via sender=
        child_only = te.summarize_model_usage(
            transcript_path=child_tx,
            ledger_path=tmp_path / "none.jsonl",
            repo=tmp_path,
            scope="session",
        )
        child_models = {m["model"] for m in child_only["models"]}
        assert "gemini-4-carbon-medium" not in child_models
        assert "unrelated-leak-model" not in child_models

        # F2: _discover_latest_transcript resolves newest child_tx up to root parent_tx
        discovered = te._discover_latest_transcript(brain_root=brain)
        assert discovered is not None and discovered.resolve() == parent_tx.resolve()

        # F2/F4/F5/F7: Full parent aggregation across task scope
        both = te.summarize_model_usage(
            transcript_path=None,
            ledger_path=tmp_path / "none.jsonl",
            repo=tmp_path,
            brain_root=brain,
            scope="both",
        )
        sess_models = {m["model"]: m for m in both["models"]}
        assert "unrelated-leak-model" not in sess_models
        assert "bad-dash-model" not in sess_models
        assert "gemini-4-carbon-medium" in sess_models
        assert "new-neon" in sess_models

        task_models = {m["model"]: m for m in both["last_task"]["models"]}
        # F4: Child switched old-helium -> new-neon before since_ts (18:54:21.500Z)
        assert "old-helium" not in task_models
        assert "new-neon" in task_models
        # F5: Excluded 18:54:21Z (555) and missing created_at (444); included exact 18:54:21.500Z (200) and +01:00 (300)
        assert task_models["new-neon"]["input_tokens"] == 500
        assert task_models["new-neon"]["output_tokens"] == 50
        assert task_models["new-neon"]["calls"] == 2

        # Kill STING L3132 & L3146 survivors directly
        assert te._resolve_transcript_default_model(child_rows, "preserved-explicit", since_ts="2026-12-23T18:54:21.500Z") == "preserved-explicit"
        filtered_eq = te._filter_rows_since(
            [{"created_at": "2026-12-23T18:54:21.500Z", "id": 1}],
            "2026-12-23T18:54:21.500Z",
        )
        assert len(filtered_eq) == 1



def test_m5_completion_telemetry_directives_rules_and_skills() -> None:
    """M5: asw-hook.mjs, GEMINI.md, GLOBAL_DEVELOPMENT_RULES.md, and ASW skills mandate completion telemetry with LF BOM-free mirror parity."""
    import os
    import subprocess

    hook_script = REPO_ROOT / "plugins" / "antigravity-swarm" / "scripts" / "asw-hook.mjs"
    env = dict(os.environ)
    env.pop("ASW_DECISION_MODEL_ENABLED", None)

    for prompt in (
        "/asw implement parser fix",
        "/asw-loop fix parser",
        "/asw-goal ship feature",
        "/asw-start-work my-plan",
    ):
        proc = subprocess.run(
            ["node", str(hook_script)],
            cwd=str(REPO_ROOT),
            input=json.dumps({"invocationNum": 1, "lastUserInput": prompt, "cwd": str(REPO_ROOT)}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=True,
        )
        msg = json.loads(proc.stdout)["injectSteps"][0]["userMessage"]
        assert "--model-usage-report --scope both --repo ." in msg, f"Hook output for {prompt!r} missing telemetry flag"

    gemini_path = REPO_ROOT / "global_entrypoint" / "GEMINI.md"
    gemini_bytes = gemini_path.read_bytes()
    assert not gemini_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in gemini_bytes
    assert len(gemini_bytes) <= 6500
    gemini_txt = gemini_bytes.decode("utf-8")
    assert "--model-usage-report --scope both --repo ." in gemini_txt
    assert "Markdown" in gemini_txt

    mirror_groups = [
        [
            REPO_ROOT / ".antigravity" / "rules" / "GLOBAL_DEVELOPMENT_RULES.md",
            REPO_ROOT / "core_framework" / "rules" / "GLOBAL_DEVELOPMENT_RULES.md",
        ],
        [
            REPO_ROOT / "core_framework" / "skills" / "asw" / "SKILL.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "asw" / "SKILL.md",
        ],
        [
            REPO_ROOT / "core_framework" / "skills" / "asw-loop" / "SKILL.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "asw-loop" / "SKILL.md",
        ],
        [
            REPO_ROOT / "core_framework" / "skills" / "asw-loop" / "references" / "bmad-steps.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "asw-loop" / "references" / "bmad-steps.md",
        ],
        [
            REPO_ROOT / "core_framework" / "skills" / "asw-start-work" / "SKILL.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "asw-start-work" / "SKILL.md",
        ],
        [
            REPO_ROOT / "core_framework" / "skills" / "asw-goal" / "SKILL.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "asw-goal" / "SKILL.md",
        ],
        [
            REPO_ROOT / "core_framework" / "skills" / "swarm-coordinator" / "SKILL.md",
            REPO_ROOT / ".antigravity" / "skills" / "swarm-coordinator" / "SKILL.md",
            REPO_ROOT / "plugins" / "antigravity-swarm" / "skills" / "swarm-coordinator" / "SKILL.md",
        ],
    ]
    for group in mirror_groups:
        ref_raw: bytes | None = None
        for path in group:
            assert path.is_file(), f"Missing file: {path}"
            raw = path.read_bytes()
            assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
            assert b"\r" not in raw, f"CRLF found in {path}"
            if ref_raw is None:
                ref_raw = raw
            else:
                assert raw == ref_raw, f"Mirror out of sync: {path} != {group[0]}"
            txt = raw.decode("utf-8")
            assert "--model-usage-report --scope both --repo ." in txt, f"{path} missing --model-usage-report --scope both --repo ."
            assert "Markdown" in txt, f"{path} missing Markdown token table requirement"


def test_session_scope_excludes_stale_local_ledger_rows_and_tracks_cached_tokens(tmp_path: Path) -> None:
    """Session scope must filter out stale pre-session local ledger rows and preserve cached_tokens."""
    te_mod = _load_script_module("core_te_session_scope", REPO_ROOT / "core_framework" / "scripts" / "token_economizer.py")
    lhr_mod = _load_script_module("core_lhr_cached", REPO_ROOT / "core_framework" / "scripts" / "local_helium_runner.py")

    tx = tmp_path / "transcript.jsonl"
    tx.write_text(
        "\n".join(
            [
                json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-24T10:00:00Z", "content": "start"}),
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-24T10:00:05Z",
                        "model": "gemini-4-neon-medium",
                        "input_tokens": 500,
                        "cache_read_tokens": 200,
                        "output_tokens": 50,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    ledger = tmp_path / "token_usage_ledger.jsonl"
    stale_row = {
        "call_id": "stale-1",
        "ts": "2026-12-17T07:58:00Z",
        "backend": "local",
        "model": "qwen3.8-27b",
        "endpoint": "http://127.0.0.1:8090/v1",
        "input_tokens": 28,
        "output_tokens": 2,
        "exact": True,
    }
    ledger.write_text(json.dumps(stale_row) + "\n", encoding="utf-8")

    # Record a live in-session local call with prompt_tokens_details.cached_tokens
    lhr_mod.record_token_usage(
        model="qwen4-35b-a3b",
        endpoint="http://127.0.0.1:8090/v1",
        usage={
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "prompt_tokens_details": {"cached_tokens": 80},
        },
        ledger_path=ledger,
    )

    rep = te_mod.summarize_model_usage(
        transcript_path=tx,
        ledger_path=ledger,
        global_ledger_path=ledger,
        scope="both",
    )
    session_models = {m["model"]: m for m in rep["models"]}
    assert "qwen3.8-27b" not in session_models, "Stale pre-session local row leaked into session table!"
    assert "qwen4-35b-a3b" in session_models
    assert session_models["qwen4-35b-a3b"]["input_tokens"] == 120
    assert session_models["qwen4-35b-a3b"]["cache_read_input_tokens"] == 80
    assert session_models["qwen4-35b-a3b"]["output_tokens"] == 45




