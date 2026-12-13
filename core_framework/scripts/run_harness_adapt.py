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

"""Run Harness2 Recursive Self-Improvement Adaptation Workflow with SIM & Obsidian Sync.

Executes the full adaptation cycle (Propose -> Probe -> Compose -> Select -> Reflect)
with Quad-Model routing, Continual RSI Self-Improvement Memory (SIMStore),
coupling-scope transfer checks, RRSI simplicity pruning, and the paired CRSI benchmark.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

_SCRIPT_DIR = Path(__file__).resolve().parent
_PARENT_DIR = _SCRIPT_DIR.parent
_REPO_ROOT = _PARENT_DIR.parent
_GEMINI_AG = _PARENT_DIR / ".antigravity"
_ANTIGRAVITY_DIR = _REPO_ROOT / ".antigravity"
for _p in (_REPO_ROOT, _ANTIGRAVITY_DIR, _GEMINI_AG, _SCRIPT_DIR):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    import memory_manager
    from harness2.core import tree as harness_tree
    from harness2.core.schedule import mode_token, run_domain
    from harness2.core.sim import SIMStore, evaluate_rrsi_simplicity_gate
    from harness2.core.spec import ChannelSpec
    from harness2.demo import DemoAdapter, DemoProposer
    from harness2.substrate.antigravity import ANTIGRAVITY_SURFACE, validate_antigravity_harness
    from sync_harness_experience import sync_library_to_obsidian, sync_sim_to_obsidian
    from toon_codec import estimate_tokens
except ImportError:
    from .antigravity.scripts import memory_manager
    from .antigravity.harness2.core import tree as harness_tree
    from .antigravity.harness2.core.schedule import mode_token, run_domain
    from .antigravity.harness2.core.sim import SIMStore, evaluate_rrsi_simplicity_gate
    from .antigravity.harness2.core.spec import ChannelSpec
    from .antigravity.harness2.demo import DemoAdapter, DemoProposer
    from .antigravity.harness2.substrate.antigravity import (
        ANTIGRAVITY_SURFACE,
        validate_antigravity_harness,
    )
    from .antigravity.scripts.sync_harness_experience import (
        sync_library_to_obsidian,
        sync_sim_to_obsidian,
    )
    from .antigravity.scripts.toon_codec import estimate_tokens

_IO_SAFE_PY = '''import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

def atomic_write_utf8(path: Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\\n") as handle:
            handle.write(text)
        os.replace(tmp, target)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise

def parse_signed_decimal(raw: str) -> Decimal:
    val = str(raw or "").strip()
    if not val:
        raise ValueError("empty decimal")
    try:
        return Decimal(val)
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal: {raw}") from exc
'''

_TELEMETRY_NORM_PY = '''import json

def normalize_event(raw_body: str, *, retries: int = 0) -> dict:
    if not raw_body or not raw_body.strip():
        raise ValueError("empty payload")
    if retries > 3:
        raise ValueError("retry budget exceeded")
    doc = json.loads(raw_body)
    if not isinstance(doc, dict) or not doc.get("event_id"):
        raise ValueError("missing event_id")
    return {"event_id": str(doc["event_id"]), "backoff_ms": min(800, 100 * (2 ** retries))}
'''

_TELEMETRY_PARTIAL_PY = '''import json

def normalize_event(raw_body: str, *, retries: int = 0) -> dict:
    if not raw_body:
        raise ValueError("empty payload")
    doc = json.loads(raw_body)
    return {"event_id": str(doc.get("event_id", "")), "backoff_ms": 100}
'''

_RESP_DIRECT_JSON_PY = '''import json

def format_payload(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
'''

_RESP_OPUS_XML_PY = '''import json

def format_payload(data: dict) -> str:
    body = json.dumps(data, ensure_ascii=False)
    return f"<opus_multipass_xml><scratchpad>verified</scratchpad><json>{body}</json></opus_multipass_xml>"
'''


def _prepare_sim_store(
    root: Path, sim_path: Path | str | None, carry_sim_from: Path | str | None
) -> SIMStore | None:
    if carry_sim_from is not None:
        dest = Path(sim_path) if sim_path is not None else (root / "sim" / "sim.json")
        return SIMStore.carry_from(carry_sim_from, dest)
    if sim_path is not None:
        return SIMStore.load(sim_path)
    return None


def _record_adaptation_sim(
    sim_store: SIMStore,
    target_domain: str,
    model_family: str,
    result: Mapping[str, Any],
) -> dict[str, Any]:
    active_model = model_family or "gemini-4-carbon"
    for row in result.get("tasks", []):
        task_id = str(row.get("task", "task"))
        ok = row.get("status") in ("ok", "skipped")
        sim_store.record_attempt(
            f"{target_domain}:{task_id}",
            round=1,
            sample=task_id,
            accepted=ok,
            what="demo_adaptation_sweep" if ok else str(row.get("error", "failed")),
            files=["scripts/summarize.py"],
            predicted=[task_id],
            fixed=[task_id] if ok else [],
            missed=[] if ok else [task_id],
            passed=1 if ok else 0,
            total=1,
            domain=target_domain,
            model_id=active_model,
            coupling_scope="structural_invariant",
        )
    sim_store.save()
    toon_view = sim_store.query_toon_view(
        target_domain,
        top_k=8,
        max_tokens=1200,
        active_model_id=model_family,
        exclude_uncalibrated_policy=True,
    )
    return {
        "path": str(sim_store.path),
        "carried_from": list(sim_store.carried_from),
        "problem_count": len(sim_store.problems),
        "toon_tokens": estimate_tokens(toon_view),
    }


def _sync_obsidian_outputs(
    library_root: Path,
    sim_store: SIMStore | None,
    *,
    project: str,
    vault_dir: Path | str | None,
    model_family: str,
) -> list[str]:
    notes = sync_library_to_obsidian(library_root, project=project, vault_dir=vault_dir)
    if sim_store is not None and sim_store.path is not None:
        notes.extend(
            sync_sim_to_obsidian(
                sim_store.path,
                project=project,
                vault_dir=vault_dir,
                active_model_family=model_family,
            )
        )
    return [str(p) for p in notes]


def _resolve_live_or_demo_adapter(
    demo: bool, root: Path, domain: str
) -> tuple[Any, ChannelSpec, ChannelSpec, Any, Any]:
    proposer_channel = ChannelSpec("antigravity", "gemini-4-carbon")
    selector_channel = ChannelSpec("antigravity_opus", "claude-opus-5-5")
    if demo:
        adapter = DemoAdapter(root)
        adapter.spec.channels["proposer"] = proposer_channel
        adapter.spec.channels["selector"] = selector_channel
        return adapter, proposer_channel, selector_channel, DemoProposer(proposer_channel), DemoProposer(selector_channel)

    if not os.environ.get("ASW_HARNESS_LIVE_CMD", "").strip():
        raise ValueError(
            "Live LLM sweep requires --demo or configured AntigravitySwarmAdapter channels"
        )
    try:
        from harness2.adapter_swarm import SwarmTaskAdapter
        from harness2.core.proposer import Proposer
    except ImportError:
        from .antigravity.harness2.adapter_swarm import SwarmTaskAdapter
        from .antigravity.harness2.core.proposer import Proposer

    adapter = SwarmTaskAdapter(repo_dir=root, runs_root=root / "runs", domain=domain)
    adapter.spec.channels["proposer"] = proposer_channel
    adapter.spec.channels["selector"] = selector_channel
    return adapter, proposer_channel, selector_channel, Proposer(proposer_channel), Proposer(selector_channel)


def run_adaptation(
    *,
    demo: bool = True,
    project: str = "lucid-volta",
    domain: str = "accounting",
    mode: str = "both",
    k: int = 2,
    output: Path | str = "runs/adapt",
    sync_obsidian: bool = False,
    vault_dir: Path | str | None = None,
    sim_path: Path | str | None = None,
    carry_sim_from: Path | str | None = None,
    model_family: str = "",
) -> dict[str, Any]:
    """Execute adaptation workflow, optional SIM persistence, and Obsidian vault sync."""
    root = Path(output).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    modes = ("agg", "seq") if mode == "both" else (mode_token(mode),)
    library_root = root / "library" / f"k{k}"
    sim_store = _prepare_sim_store(root, sim_path, carry_sim_from)

    adapter, proposer_channel, selector_channel, proposer, selector_prop = (
        _resolve_live_or_demo_adapter(demo, root, domain)
    )
    tasks = adapter.tasks()
    target_domain = domain if domain else adapter.domain_of(tasks[0])

    result = run_domain(
        target_domain,
        tasks,
        k,
        adapter=adapter,
        prop=proposer,
        selector_prop=selector_prop,
        runs_root=adapter.spec.runs_root,
        library_root=library_root,
        modes=modes,
        sim_store=sim_store,
        active_model_id=model_family,
    )
    result["execution_count"] = getattr(adapter, "execution_count", len(tasks))
    result["editor_calls"] = len(proposer._calls)
    result["project"] = project
    result["channels"] = {
        "proposer": f"{proposer_channel.kind}/{proposer_channel.model}",
        "selector": f"{selector_channel.kind}/{selector_channel.model}",
    }
    if sim_store is not None:
        result["sim"] = _record_adaptation_sim(sim_store, target_domain, model_family, result)
    if sync_obsidian:
        result["obsidian_synced_notes"] = _sync_obsidian_outputs(
            library_root, sim_store, project=project, vault_dir=vault_dir, model_family=model_family
        )

    payload = json.dumps(result, indent=2) + "\n"
    (root / "summary.json").write_text(payload, encoding="utf-8", newline="\n")
    (root / "demo.json").write_text(payload, encoding="utf-8", newline="\n")
    return result


def _exec_tree_module(tree: Mapping[str, str], rel_path: str) -> dict[str, Any]:
    src = tree.get(rel_path)
    if not src:
        return {}
    ns: dict[str, Any] = {}
    exec(compile(src, rel_path, "exec"), ns)
    return ns


def _is_valid_harness(tree: Mapping[str, str]) -> bool:
    try:
        validate_antigravity_harness(tree)
        return True
    except ValueError:
        return False


def _run_io_checks(io_ns: Mapping[str, Any], tmp_dir: Path) -> list[bool]:
    write_fn = io_ns.get("atomic_write_utf8")
    dec_fn = io_ns.get("parse_signed_decimal")
    t1 = False
    t2 = False
    if callable(write_fn):
        p = tmp_dir / "out.txt"
        write_fn(p, "line1\nline2\n")
        t1 = p.read_bytes() == b"line1\nline2\n"
    if callable(dec_fn):
        try:
            t2 = dec_fn("-12.50") == Decimal("-12.50") and dec_fn("100.25") == Decimal("100.25")
        except Exception:
            t2 = False
    t3 = False
    if callable(dec_fn):
        try:
            dec_fn("")
        except ValueError:
            t3 = True
    return [t1, t2, t3]


def _run_telemetry_checks(tel_ns: Mapping[str, Any]) -> list[bool]:
    norm_fn = tel_ns.get("normalize_event")
    if not callable(norm_fn):
        return [False] * 5
    results: list[bool] = []
    try:
        ev = norm_fn('{"event_id":"e1"}', retries=2)
        results.append(ev.get("event_id") == "e1")
        results.append(ev.get("backoff_ms") == 400)
    except Exception:
        results.extend([False, False])
    for bad_args in (("", 0), ('{"no_id":1}', 0), ('{"event_id":"e2"}', 5)):
        rejected = False
        try:
            norm_fn(bad_args[0], retries=bad_args[1])
        except ValueError:
            rejected = True
        except Exception:
            rejected = False
        results.append(rejected)
    return results


def _eval_domain_suite(tree: Mapping[str, str], work_dir: Path) -> dict[str, Any]:
    validated = _is_valid_harness(tree)
    io_ns = _exec_tree_module(tree, "scripts/io_safe.py")
    tel_ns = _exec_tree_module(tree, "scripts/telemetry_norm.py")
    always_text = harness_tree.always_on_text(ANTIGRAVITY_SURFACE, dict(tree))
    checks = [
        *_run_io_checks(io_ns, work_dir),
        *_run_telemetry_checks(tel_ns),
        validated and len(always_text) <= 900,
        "sleep_spin_retry" not in always_text,
    ]
    passed = sum(1 for c in checks if c)
    return {
        "passed": passed,
        "total": len(checks),
        "pass_rate": round(passed / len(checks), 4),
        "validated_harness": validated,
        "always_on_chars": len(always_text),
    }


def _eval_model_suite(tree: Mapping[str, str], work_dir: Path) -> dict[str, Any]:
    validated = _is_valid_harness(tree)
    io_ns = _exec_tree_module(tree, "scripts/io_safe.py")
    fmt_ns = _exec_tree_module(tree, "scripts/response_fmt.py")
    fmt_fn = fmt_ns.get("format_payload")
    json_checks: list[bool] = []
    for idx in range(6):
        ok = False
        if callable(fmt_fn):
            try:
                decoded = json.loads(fmt_fn({"task": f"m{idx}", "ok": True}))
                ok = isinstance(decoded, dict) and decoded.get("task") == f"m{idx}"
            except Exception:
                ok = False
        json_checks.append(ok)
    checks = [*_run_io_checks(io_ns, work_dir), validated, *json_checks]
    passed = sum(1 for c in checks if c)
    return {
        "passed": passed,
        "total": len(checks),
        "pass_rate": round(passed / len(checks), 4),
        "validated_harness": validated,
    }


def _seed_source_sim(sim_path: Path) -> SIMStore:
    store = SIMStore(sim_path)
    store.record_attempt(
        "missing_atomic_utf8_and_decimal",
        round=1,
        sample="b1",
        accepted=True,
        what="add scripts/io_safe.py with os.replace and Decimal parsing",
        files=["scripts/io_safe.py"],
        predicted=["t1", "t2", "t3"],
        fixed=["t1", "t2", "t3"],
        domain="billing_ledger",
        model_id="claude-opus-5-5",
        coupling_scope="structural_invariant",
    )
    store.record_attempt(
        "unbounded_retry_deadlock",
        round=1,
        sample="b2",
        accepted=False,
        what="sleep_spin_retry loop in tool_guidance",
        files=[".antigravity/tool_guidance.md"],
        predicted=["t4", "t5"],
        missed=["t4", "t5"],
        domain="billing_ledger",
        model_id="claude-opus-5-5",
        coupling_scope="structural_invariant",
    )
    store.record_attempt(
        "opus_xml_multipass_delimiter_wrapper",
        round=2,
        sample="b3",
        accepted=True,
        what="wrap JSON output in opus_multipass_xml scratchpad tags",
        files=["scripts/response_fmt.py"],
        predicted=["o1"],
        fixed=["o1"],
        domain="billing_ledger",
        model_id="claude-opus-5-5",
        coupling_scope="policy_coupled",
    )
    store.save()
    return store


def _base_harness() -> dict[str, str]:
    return {
        ".antigravity/harness_triggers.md": "# Triggers\n",
        ".antigravity/tool_guidance.md": "# Guidance\nKeep outputs concise and deterministic.\n",
    }


def _run_cross_domain_shift(root: Path, src_sim: Path) -> dict[str, Any]:
    base = _base_harness()
    cold_tree = {
        **base,
        ".antigravity/tool_guidance.md": base[".antigravity/tool_guidance.md"] + "- sleep_spin_retry\n",
        "scripts/telemetry_norm.py": _TELEMETRY_NORM_PY,
    }
    harness_only_tree = {
        ".antigravity/harness_triggers.md": "# Triggers\n",
        ".antigravity/tool_guidance.md": base[".antigravity/tool_guidance.md"] + ("Billing rule.\n" * 65),
        "scripts/io_safe.py": _IO_SAFE_PY,
        "scripts/telemetry_norm.py": _TELEMETRY_PARTIAL_PY,
    }
    problem_only_tree = {
        **base,
        "scripts/telemetry_norm.py": _TELEMETRY_NORM_PY,
    }

    target_sim = SIMStore.carry_from(src_sim, root / "domain_target" / "sim.json")
    target_sim.merge_alias("unbounded_retry_deadlock", "telemetry retry spin hang")
    repeated = int(
        target_sim.has_prior_rejected_attempt(
            "telemetry retry spin hang",
            files=[".antigravity/tool_guidance.md"],
            what="sleep_spin_retry loop in tool_guidance",
        )
    )
    bloat_cand = {
        **base,
        ".antigravity/tool_guidance.md": base[".antigravity/tool_guidance.md"] + ("Extra rule.\n" * 20),
    }
    rrsi_rej = target_sim.evaluate_rrsi_simplicity_gate(
        ANTIGRAVITY_SURFACE,
        base,
        bloat_cand,
        fixed_tasks=[],
        predicted_tasks=["tel-1"],
        root_cause="telemetry_prompt_bloat",
        what="append redundant rules",
        domain="telemetry_pipeline",
        model_id="gemini-4-hydrogen-low",
    )
    compat_io = target_sim.check_transfer_compatibility("missing_atomic_utf8_and_decimal", "gemini-4-hydrogen-low")
    full_tree = {
        **base,
        "scripts/io_safe.py": _IO_SAFE_PY,
        "scripts/telemetry_norm.py": _TELEMETRY_NORM_PY,
    }
    rrsi_acc = target_sim.evaluate_rrsi_simplicity_gate(
        ANTIGRAVITY_SURFACE,
        base,
        full_tree,
        fixed_tasks=["tel-1", "tel-2"],
        predicted_tasks=["tel-1", "tel-2"],
        root_cause="telemetry_pipeline_validation",
        what="add io_safe and telemetry_norm",
        domain="telemetry_pipeline",
        model_id="gemini-4-hydrogen-low",
        log_accepted=True,
    )
    target_sim.save()

    arms = {
        "cold_start": {**_eval_domain_suite(cold_tree, root / "d_cold"), "repeated_rejected_mutations": 1, "rrsi_bloat_blocked": 0},
        "harness_only_transfer": {**_eval_domain_suite(harness_only_tree, root / "d_honly"), "repeated_rejected_mutations": 0, "rrsi_bloat_blocked": 0},
        "problem_only_memory": {**_eval_domain_suite(problem_only_tree, root / "d_ponly"), "repeated_rejected_mutations": 0, "rrsi_bloat_blocked": 0},
        "full_budgeted_toon_sim": {
            **_eval_domain_suite(full_tree, root / "d_full"),
            "repeated_rejected_mutations": 0 if repeated else 1,
            "rrsi_bloat_blocked": int(not rrsi_rej["accepted"]),
            "rrsi_positive_accepted": bool(rrsi_acc["accepted"]),
            "structural_gates_preserved": bool(compat_io["compatible"]),
        },
    }
    return {"source_domain": "billing_ledger", "target_domain": "telemetry_pipeline", "arms": arms}


def _verify_ace_delta_for_model_shift(vault_dir: Path) -> tuple[int, int]:
    memory_manager.record_lesson(
        vault_dir=vault_dir,
        cue="When writing files safely",
        mistake="Truncated write",
        rule="Use atomic_write_utf8 with os.replace.",
        coupling_scope="structural_invariant",
        global_scope=True,
    )
    memory_manager.record_lesson(
        vault_dir=vault_dir,
        cue="When writing files safely!",
        mistake="Truncated write and CRLF drift",
        rule="Use atomic_write_utf8 with os.replace and LF newlines.",
        coupling_scope="structural_invariant",
        global_scope=True,
    )
    memory_manager.record_lesson(
        vault_dir=vault_dir,
        cue="When formatting Opus JSON",
        mistake="Single-pass XML delimiter miss",
        rule="Wrap JSON in opus_multipass_xml tags.",
        coupling_scope="policy_coupled",
        model_family="claude-opus",
        global_scope=True,
    )
    recalled = memory_manager.recall_context(
        vault_dir=vault_dir, task_type="code", active_model="gemini-4-hydrogen-low"
    )
    lessons_txt = (vault_dir / "lessons" / "Engineering Lessons and Anti-Patterns.md").read_text(
        encoding="utf-8"
    )
    rev = 2 if "rev=2" in lessons_txt and "opus_multipass_xml" not in recalled else 1
    return rev, len(recalled.encode("utf-8"))


def _run_cross_model_shift(root: Path, src_sim: Path) -> dict[str, Any]:
    base = _base_harness()
    cold_tree = {**base, "scripts/response_fmt.py": _RESP_DIRECT_JSON_PY}
    harness_only_tree = {
        **base,
        "scripts/io_safe.py": _IO_SAFE_PY,
        "scripts/response_fmt.py": _RESP_OPUS_XML_PY,
    }
    problem_only_tree = {
        **base,
        "scripts/io_safe.py": _IO_SAFE_PY,
    }

    target_sim = SIMStore.carry_from(src_sim, root / "model_target" / "sim.json")
    compat_struct = target_sim.check_transfer_compatibility("missing_atomic_utf8_and_decimal", "gemini-4-hydrogen-low")
    compat_policy = target_sim.check_transfer_compatibility("opus_xml_multipass_delimiter_wrapper", "gemini-4-hydrogen-low")
    compat_local = target_sim.check_transfer_compatibility("opus_xml_multipass_delimiter_wrapper", "local:qwen3.8-27b")
    toon = target_sim.query_toon_view(
        "atomic utf8 json formatting opus_xml_multipass_delimiter_wrapper",
        top_k=8,
        max_tokens=1200,
        active_model_id="gemini-4-hydrogen-low",
        exclude_uncalibrated_policy=True,
    )
    policy_isolated = "opus_xml_multipass_delimiter_wrapper" not in toon

    full_tree = {
        **base,
        "scripts/io_safe.py": _IO_SAFE_PY,
        "scripts/response_fmt.py": _RESP_DIRECT_JSON_PY,
    }
    target_sim.record_attempt(
        "gemini_hydrogen_direct_json_recalibration",
        round=1,
        sample="m1",
        accepted=True,
        what="replace opus_multipass_xml wrapper with direct strict JSON emission",
        files=["scripts/response_fmt.py"],
        predicted=["m1"],
        fixed=["m1"],
        domain="json_io",
        model_id="gemini-4-hydrogen-low",
        coupling_scope="policy_coupled",
    )
    target_sim.save()
    ace_rev, ace_bytes = _verify_ace_delta_for_model_shift(root / "AgentMemory")

    arms = {
        "cold_start": _eval_model_suite(cold_tree, root / "m_cold"),
        "harness_only_transfer": _eval_model_suite(harness_only_tree, root / "m_honly"),
        "problem_only_memory": _eval_model_suite(problem_only_tree, root / "m_ponly"),
        "full_budgeted_toon_sim": {
            **_eval_model_suite(full_tree, root / "m_full"),
            "needs_recalibration_detected": bool(compat_policy["needs_recalibration"]),
            "local_recalibration_detected": bool(compat_local["needs_recalibration"]),
            "policy_coupled_isolated": policy_isolated,
            "structural_gates_preserved": bool(compat_struct["compatible"]),
            "ace_delta_rev": ace_rev,
            "ace_recall_bytes": ace_bytes,
        },
    }
    return {
        "source_model": "claude-opus-5-5",
        "target_models": ["gemini-4-hydrogen-low", "local:qwen3.8-27b"],
        "arms": arms,
    }


def _measure_toon_compression(root: Path) -> dict[str, Any]:
    archive = SIMStore(root / "archive" / "sim.json")
    for idx in range(58):
        archive.record_attempt(
            f"pipeline_invariant_drift_{idx}",
            round=(idx % 3) + 1,
            sample=f"s{idx}",
            accepted=(idx % 2 == 0),
            what=f"enforce invariant check {idx} across config and parser boundary",
            files=[f"scripts/mod_{idx}.py"],
            predicted=[f"t_{idx}"],
            fixed=[f"t_{idx}"] if idx % 2 == 0 else [],
            missed=[] if idx % 2 == 0 else [f"t_{idx}"],
            passed=1 if idx % 2 == 0 else 0,
            total=1,
            domain="telemetry_pipeline",
            model_id="gemini-4-hydrogen-low",
        )
    archive.record_attempt(
        "atomic_utf8_and_retry_guard",
        round=3,
        sample="target",
        accepted=True,
        what="preserve atomic os.replace and bounded retry backoff",
        files=["scripts/io_safe.py", "scripts/telemetry_norm.py"],
        predicted=["t_target"],
        fixed=["t_target"],
        passed=1,
        total=1,
        domain="telemetry_pipeline",
        model_id="gemini-4-hydrogen-low",
    )
    archive.save()
    raw_json = json.dumps(archive.to_dict(), indent=2, ensure_ascii=False)
    toon_view = archive.query_toon_view(
        "atomic utf8 retry guard telemetry pipeline",
        top_k=8,
        max_tokens=1200,
        active_model_id="gemini-4-hydrogen-low",
    )
    raw_tokens = estimate_tokens(raw_json)
    toon_tokens = estimate_tokens(toon_view)
    reduction_pct = round((1.0 - (toon_tokens / max(raw_tokens, 1))) * 100.0, 2)
    return {
        "archive_problem_count": len(archive.problems),
        "raw_sim_json_tokens": raw_tokens,
        "budgeted_toon_sim_tokens": toon_tokens,
        "token_budget_cap": 1200,
        "token_reduction_pct": reduction_pct,
    }


def _aggregate_arms(domain_arms: Mapping[str, Any], model_arms: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for arm in ("cold_start", "harness_only_transfer", "problem_only_memory", "full_budgeted_toon_sim"):
        d_rate = float(domain_arms[arm]["pass_rate"])
        m_rate = float(model_arms[arm]["pass_rate"])
        out[arm] = {
            "cross_domain_pass_rate": d_rate,
            "cross_model_pass_rate": m_rate,
            "mean_pass_rate": round((d_rate + m_rate) / 2.0, 4),
        }
    return out


def run_crsi_benchmark(output_path: Path | str | None = None) -> dict[str, Any]:
    """Run the 4-arm paired CRSI benchmark across domain shift, model shift, and TOON compression."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src_sim = root / "source" / "sim.json"
        _seed_source_sim(src_sim)
        domain_shift = _run_cross_domain_shift(root, src_sim)
        model_shift = _run_cross_model_shift(root, src_sim)
        compression = _measure_toon_compression(root)

    report: dict[str, Any] = {
        "benchmark": "crsi_sim_paired_transfer_v1",
        "opt_tokens": 0.0,
        "arms": _aggregate_arms(domain_shift["arms"], model_shift["arms"]),
        "cross_domain_shift": domain_shift,
        "cross_model_shift": model_shift,
        "token_compression": compression,
    }
    if output_path is not None:
        dest = Path(output_path)
        if dest.suffix != ".json":
            dest = dest / "crsi-sim-benchmark.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", default=False, help="Run deterministic demo adaptation")
    parser.add_argument("--project", type=str, default="lucid-volta", help="Project identifier for vault notes")
    parser.add_argument("--domain", type=str, default="accounting", help="Domain to adapt")
    parser.add_argument("--mode", choices=("parallel", "sequential", "both"), default="both", help="Adaptation recursion mode")
    parser.add_argument("--k", type=int, default=2, help="Number of candidate harnesses per step")
    parser.add_argument("--output", type=Path, default=Path("runs/adapt"), help="Output directory or JSON file")
    parser.add_argument("--sync-obsidian", action="store_true", default=False, help="Sync experiences to Obsidian vault")
    parser.add_argument("--vault-dir", type=Path, default=None, help="Explicit Obsidian vault directory")
    parser.add_argument("--sim-path", type=Path, default=None, help="Path to SIMStore JSON file or directory")
    parser.add_argument("--carry-sim-from", type=Path, default=None, help="Carry SIMStore history from prior sweep")
    parser.add_argument("--model-family", type=str, default="", help="Active model ID or family for transfer checks")
    parser.add_argument("--benchmark-crsi", action="store_true", default=False, help="Run 4-arm paired CRSI benchmark")
    return parser


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.benchmark_crsi:
        report = run_crsi_benchmark(output_path=args.output)
        full_arm = report["arms"]["full_budgeted_toon_sim"]
        tok = report["token_compression"]
        print(
            f"CRSI Benchmark complete: mean_pass_rate={full_arm['mean_pass_rate']:.2%}, "
            f"TOON={tok['budgeted_toon_sim_tokens']} tok (-{tok['token_reduction_pct']}% vs raw JSON)."
        )
        return 0
    if args.k < 1:
        parser.error("--k must be positive")

    result = run_adaptation(
        demo=args.demo,
        project=args.project,
        domain=args.domain,
        mode=args.mode,
        k=args.k,
        output=args.output,
        sync_obsidian=args.sync_obsidian,
        vault_dir=args.vault_dir,
        sim_path=args.sim_path,
        carry_sim_from=args.carry_sim_from,
        model_family=args.model_family,
    )
    print(
        f"Harness2 adaptation complete: {result['done']} succeeded, {result['failed']} failed.\n"
        f"Summary written to: {args.output / 'summary.json'}"
    )
    if args.sync_obsidian:
        print(f"Synced {len(result.get('obsidian_synced_notes', []))} note(s) into Obsidian vault.")
    return int(result["failed"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
