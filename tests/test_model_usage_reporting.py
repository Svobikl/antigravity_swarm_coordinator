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
    import local_hydrogen_runner as lhr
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
            "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Hydrogen (Medium)</USER_SETTINGS_CHANGE>",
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
    import local_hydrogen_runner as lhr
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
            "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Hydrogen (Medium)</USER_SETTINGS_CHANGE>\nHello world",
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
    assert entry["model"] == "Gemini 4 Hydrogen (Medium)"
    assert entry["backend"] == "antigravity"
    assert entry["exact"] is False
    assert entry["input_tokens"] > 0
    assert entry["output_tokens"] > 0


def test_auto_discover_latest_transcript_when_omitted(tmp_path: Path) -> None:
    import os
    import time
    import token_economizer as te
    import local_hydrogen_runner as lhr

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
            "content": "<USER_SETTINGS_CHANGE>Model Selection to Gemini 4 Hydrogen (Medium)</USER_SETTINGS_CHANGE>\nOld task " + ("a" * 4000),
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
        "local_hydrogen_runner.py",
        "FALLBACK_TO_HYDROGEN",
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

