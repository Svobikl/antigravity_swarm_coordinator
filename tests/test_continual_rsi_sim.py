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

"""RED-to-GREEN tests for Continual RSI Self-Improvement Memory (SIM), TOON retrieval,
coupling-scope transfer guard, RRSI simplicity regularization, Obsidian ACE delta curation,
and paired 4-arm CRSI transfer benchmark (M1..M6).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ANTIGRAVITY_DIR = REPO_ROOT / ".antigravity"
SCRIPTS_DIR = ANTIGRAVITY_DIR / "scripts"
for p in (str(ANTIGRAVITY_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_manager
import sync_harness_experience

from harness2.core import context, prompts, recursion, sim as ag_sim, tree as harness_tree
from harness2.core.proposer import Proposer, Reply
from harness2.core.sim import (
    SIMAttempt,
    SIMProblem,
    SIMStore,
    evaluate_rrsi_simplicity_gate,
)
from harness2.core.spec import BenchPrompts, BenchSpec, ChannelSpec, RunView
from harness2.substrate.antigravity import ANTIGRAVITY_SURFACE, AntigravitySubstrate
from toon_codec import estimate_tokens

REPO_ROOT_STR = str(REPO_ROOT)
if REPO_ROOT_STR not in sys.path:
    sys.path.insert(0, REPO_ROOT_STR)
from core_framework.harness2.core import sim as cf_sim
from core_framework.scripts import run_harness_adapt as cf_run_harness_adapt


class _MiniAdapter:
    """Minimal deterministic BenchmarkAdapter for ContextTree and recursion tests."""

    def __init__(
        self,
        root: Path,
        task_prompt_text: str = "Fix timeout deadlock in async worker",
        *,
        score_ok: bool = True,
    ):
        ch = ChannelSpec("antigravity", "gemini-4-hydrogen-low")
        base = root / "base_harness"
        substrate = AntigravitySubstrate()
        harness_tree.write_tree(
            substrate.surface(),
            {
                ".antigravity/harness_triggers.md": "# Triggers\n",
                ".antigravity/tool_guidance.md": "# Tool Guidance\nRead carefully.\n",
            },
            base,
            stubs=False,
        )
        self._cfg: dict = {
            "root": root,
            "substrate": substrate,
            "spec": BenchSpec(
                name="mini",
                runs_root=root / "runs",
                install_mode="antigravity_root",
                prompts=BenchPrompts(work="resolve async worker deadlocks cleanly"),
                channels={"proposer": ch, "selector": ch},
            ),
            "task_prompt": task_prompt_text,
            "base": base,
            "score_ok": score_ok,
        }

    @property
    def substrate(self) -> AntigravitySubstrate:
        return self._cfg["substrate"]

    @property
    def spec(self) -> BenchSpec:
        return self._cfg["spec"]

    def tasks(self, split: str = "all") -> list[str]:
        return ["task-1"] if self._cfg["root"] else []

    def domain_of(self, task_id: str) -> str:
        return "async_workers" if self._cfg else "general"

    def task_prompt(self, task_id: str) -> str:
        return self._cfg["task_prompt"]

    def task_files(self, task_id: str) -> Path | None:
        return None if self._cfg["root"] else Path(".")

    def execute(
        self, task_id: str, harness_dir: Path | None, run_id: str, *, timeout: int | None = None
    ) -> Path:
        rd = self._cfg["root"] / "exec" / run_id.replace("/", "__")
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "trajectory.md").write_text("[ACTION] check worker\n[OBSERVATION] done\n", encoding="utf-8")
        (rd / "deliverable.md").write_text("Worker fixed.\n", encoding="utf-8")
        return rd

    def delivered(self, run_dir: Path) -> bool:
        return bool(self._cfg) and (run_dir / "deliverable.md").is_file()

    def trajectory(self, run_dir: Path, *, obs_trunc: int) -> str:
        return (run_dir / "trajectory.md").read_text(encoding="utf-8") if self._cfg else ""

    def deliverable_text(self, run_dir: Path) -> str:
        return (run_dir / "deliverable.md").read_text(encoding="utf-8") if self._cfg else ""

    def deliverable_files(self, run_dir: Path) -> dict[str, str]:
        return {"deliverable.md": (run_dir / "deliverable.md").read_text(encoding="utf-8")} if self._cfg else {}

    def base_harness(self) -> Path:
        return self._cfg["base"]

    def validate_tree(self, tree: dict[str, str]) -> None:
        if not self._cfg:
            raise ValueError("uninitialized adapter")

    def score(self, run_dir: Path, task_id: str) -> dict | None:
        return {"ok": bool(self._cfg["score_ok"])}


class _RecordingProposer(Proposer):
    """Minimal proposer that inspects context/sim/SIM_VIEW.toon and writes a valid edit."""

    def __init__(self, channel: ChannelSpec, *, bloat_suffix: str = "- Use bounded lock timeouts.\n"):
        super().__init__(channel)
        self.saw_sim_view = False
        self.saw_mission_pointer = False
        self._bloat_suffix = bloat_suffix

    def call(
        self,
        mission: str,
        context_dir: Path | str | None,
        label: str,
        *,
        system: str = "",
        harvest: str | None = None,
        max_attempts: int = 2,
    ) -> Reply:
        workspace = Path(context_dir) if context_dir is not None else None
        if workspace is not None and (workspace / "sim" / "SIM_VIEW.toon").is_file():
            self.saw_sim_view = True
        if "context/sim/SIM_VIEW.toon" in mission:
            self.saw_mission_pointer = True
        if harvest and workspace is not None:
            hdir = workspace / "harness" if (workspace / "harness").is_dir() else workspace
            tg = hdir / ".antigravity" / "tool_guidance.md"
            if tg.is_file():
                tg.write_text(
                    tg.read_text(encoding="utf-8") + "\n" + self._bloat_suffix,
                    encoding="utf-8",
                )
            return Reply(
                label=label,
                text="<notes>Added bounded lock guidance.</notes>",
                ok=True,
                workspace=hdir,
            )
        return Reply(label=label, text="<notes>KEEP_BASE</notes>", ok=True, workspace=workspace)


class TestContinualRSISIM(unittest.TestCase):
    def test_m1_root_cause_grouping_alias_merging_and_carried_from(self):
        """M1: Root-cause grouping, alias merging, accepted+rejected persistence across carried_from."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sweep1_path = root / "sweep1" / "sim.json"
            sweep2_path = root / "sweep2" / "sim.json"

            store1 = SIMStore(sweep1_path)
            p_rej = store1.record_attempt(
                "Async Worker Deadlock",
                round=1,
                sample="s1",
                accepted=False,
                what="sleep 0.1 retry loop",
                files=["scripts/worker.py"],
                predicted=["t1", "t2"],
                fixed=[],
                missed=["t1", "t2"],
                passed=0,
                total=2,
                domain="async_ops",
                model_id="claude-opus-5-5",
                effort_level="high",
            )
            store1.merge_alias("Async Worker Deadlock", "worker hang on lock")
            p_acc = store1.record_attempt(
                "worker hang on lock",
                round=2,
                sample="s2",
                accepted=True,
                what="use asyncio.Lock with bounded timeout",
                files=["scripts/worker.py"],
                predicted=["t1"],
                fixed=["t1"],
                missed=[],
                passed=1,
                total=1,
                domain="async_ops",
                model_id="claude-opus-5-5",
                effort_level="high",
            )
            store1.save()

            self.assertEqual(p_rej.id, p_acc.id)
            self.assertEqual(len(store1.problems), 1)
            self.assertEqual(len(store1.problems[0].attempts), 2)
            self.assertIn("worker hang on lock", store1.problems[0].aliases)

            # Carry forward to sweep 2
            store2 = SIMStore.carry_from(sweep1_path, sweep2_path)
            self.assertTrue(sweep2_path.is_file())
            self.assertTrue(
                any(str(sweep1_path) in src or "sweep1" in src for src in store2.carried_from)
            )
            self.assertEqual(len(store2.problems), 1)
            carried_prob = store2.problems[0]
            self.assertEqual(carried_prob.id, p_rej.id)
            self.assertTrue(
                any("sweep1" in src for src in carried_prob.carried_from)
            )
            self.assertEqual(len(carried_prob.attempts), 2)
            self.assertTrue(any(not a.accepted for a in carried_prob.attempts))
            self.assertTrue(any(a.accepted for a in carried_prob.attempts))

            # Merge an already-separate alias problem deterministically
            p_extra = store2.record_attempt(
                "deadlock in worker pool",
                round=3,
                sample="s3",
                accepted=False,
                what="increase queue maxsize blindly",
                files=["scripts/pool.py"],
                predicted=["t2"],
                fixed=[],
                missed=["t2"],
                passed=0,
                total=1,
                domain="async_ops",
                model_id="claude-opus-5-5",
                effort_level="high",
            )
            self.assertNotEqual(p_extra.id, p_rej.id)
            merged = store2.merge_alias(p_rej.id, "deadlock in worker pool")
            self.assertEqual(merged.id, p_rej.id)
            self.assertEqual(len(store2.problems), 1)
            self.assertEqual(len(merged.attempts), 3)
            store2.save()

            # Reload from disk and verify prior rejected dead-end detection
            reloaded = SIMStore.load(sweep2_path)
            self.assertEqual(len(reloaded.problems), 1)
            self.assertEqual(len(reloaded.problems[0].attempts), 3)
            self.assertTrue(
                reloaded.has_prior_rejected_attempt(
                    "worker hang on lock",
                    files=["scripts/worker.py"],
                    what="sleep 0.1 retry loop",
                )
            )
            self.assertFalse(
                reloaded.has_prior_rejected_attempt(
                    "worker hang on lock",
                    files=["scripts/worker.py"],
                    what="completely untried clean refactor",
                )
            )

    def test_m2_structural_invariant_vs_policy_coupled_transfer_guard(self):
        """M2: structural_invariant transfers directly; policy_coupled flags needs_recalibration on model shift."""
        with tempfile.TemporaryDirectory() as td:
            store = SIMStore(Path(td) / "sim.json")
            p_struct = store.record_attempt(
                "missing_atomic_temp_file_replace",
                round=1,
                accepted=True,
                what="write to temp file and os.replace atomically",
                files=["scripts/io_helper.py"],
                predicted=["t1"],
                fixed=["t1"],
                missed=[],
                passed=1,
                total=1,
                domain="storage",
                model_id="claude-opus-5-5",
                effort_level="high",
                coupling_scope="structural_invariant",
            )
            p_policy = store.record_attempt(
                "opus_600s_wallclock_json_escape_workaround",
                round=1,
                accepted=True,
                what="split JSON emission into 2-step Opus timeout workaround",
                files=[".antigravity/tool_guidance.md"],
                predicted=["t2"],
                fixed=["t2"],
                missed=[],
                passed=1,
                total=1,
                domain="storage",
                model_id="claude-opus-5-5",
                effort_level="high",
                coupling_scope="policy_coupled",
            )

            for target_model in ("gemini-4-hydrogen-low", "local:qwen-coder"):
                compat_struct = store.check_transfer_compatibility(p_struct, target_model)
                self.assertTrue(compat_struct["compatible"])
                self.assertFalse(compat_struct["needs_recalibration"])

                compat_policy = store.check_transfer_compatibility(p_policy, target_model)
                self.assertFalse(compat_policy["compatible"])
                self.assertTrue(compat_policy["needs_recalibration"])

                filtered_view = store.query_toon_view(
                    "atomic temp file json escape",
                    active_model_id=target_model,
                    exclude_uncalibrated_policy=True,
                )
                self.assertIn("missing_atomic_temp_file_replace", filtered_view)
                self.assertNotIn("opus_600s_wallclock_json_escape_workaround", filtered_view)

                annotated_view = store.query_toon_view(
                    "atomic temp file json escape",
                    active_model_id=target_model,
                    exclude_uncalibrated_policy=False,
                )
                self.assertIn("opus_600s_wallclock_json_escape_workaround", annotated_view)
                self.assertIn("true", annotated_view.lower())

            # Same model family -> both transfer without recalibration
            same_struct = store.check_transfer_compatibility(p_struct, "claude-opus-5-5")
            same_policy = store.check_transfer_compatibility(p_policy, "claude-opus-5-5")
            self.assertFalse(same_struct["needs_recalibration"])
            self.assertFalse(same_policy["needs_recalibration"])
            self.assertTrue(same_policy["compatible"])

            same_view = store.query_toon_view(
                "atomic temp file json escape",
                active_model_id="claude-opus-5-5",
                exclude_uncalibrated_policy=True,
            )
            self.assertIn("missing_atomic_temp_file_replace", same_view)
            self.assertIn("opus_600s_wallclock_json_escape_workaround", same_view)

    def test_m3_bm25_toon_budget_and_context_tree_integration(self):
        """M3: 55 problems -> BM25+TOON <= 1,200 tokens, written to context/sim/SIM_VIEW.toon, zero leak."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = SIMStore(root / "sim.json")
            for i in range(53):
                store.record_attempt(
                    f"unrelated_csv_schema_drift_{i}",
                    round=1,
                    sample=f"s{i}",
                    accepted=(i % 2 == 0),
                    what=f"normalize csv header column {i} and validate numeric formatting",
                    files=[f"scripts/csv_norm_{i}.py"],
                    predicted=[f"csv_{i}"],
                    fixed=[f"csv_{i}"] if i % 2 == 0 else [],
                    missed=[] if i % 2 == 0 else [f"csv_{i}"],
                    passed=1 if i % 2 == 0 else 0,
                    total=1,
                    domain="tabular",
                    model_id="gemini-4-hydrogen-low",
                )
            store.record_attempt(
                "timeout_deadlock_in_async_worker",
                round=2,
                sample="w1",
                accepted=False,
                what="busy wait retry on async worker mutex lock",
                files=["scripts/async_worker.py"],
                predicted=["w_t1", "w_t2"],
                fixed=[],
                missed=["w_t1", "w_t2"],
                passed=0,
                total=2,
                domain="async_workers",
                model_id="gemini-4-hydrogen-low",
            )
            store.record_attempt(
                "timeout_deadlock_in_async_worker",
                round=3,
                sample="w2",
                accepted=True,
                what="replace mutex spin with asyncio.wait_for timeout deadlock guard",
                files=["scripts/async_worker.py"],
                predicted=["w_t1", "w_t2"],
                fixed=["w_t1", "w_t2"],
                missed=[],
                passed=2,
                total=2,
                domain="async_workers",
                model_id="gemini-4-hydrogen-low",
            )
            store.record_attempt(
                "async_worker_queue_starvation",
                round=2,
                sample="w3",
                accepted=True,
                what="bound async worker queue drain timeout",
                files=["scripts/async_queue.py"],
                predicted=["w_t3"],
                fixed=["w_t3"],
                missed=[],
                passed=1,
                total=1,
                domain="async_workers",
                model_id="gemini-4-hydrogen-low",
            )

            toon_view = store.query_toon_view(
                "timeout deadlock in async worker",
                top_k=8,
                max_tokens=1200,
                active_model_id="gemini-4-hydrogen-low",
            )
            self.assertLessEqual(estimate_tokens(toon_view), 1200)
            self.assertIn("timeout_deadlock_in_async_worker", toon_view)
            # Relevant root cause must rank ahead of unrelated csv drift
            first_match_pos = toon_view.find("timeout_deadlock_in_async_worker")
            self.assertGreater(first_match_pos, 0)
            if "unrelated_csv_schema_drift_" in toon_view:
                self.assertLess(first_match_pos, toon_view.find("unrelated_csv_schema_drift_"))

            # ContextTree integration + zero grader verdict leak + idle zero overhead
            adapter = _MiniAdapter(root)
            rd = adapter.execute("task-1", None, "base-1")
            rv = RunView(label="base1", run_id="base-1", run_dir=rd, ok=True, delivered=True)

            ctx_idle = root / "ctx_idle"
            tree_idle = context.build(
                ctx_idle,
                adapter,
                "task-1",
                [rv],
                harness_dir=adapter.base_harness(),
            )
            self.assertFalse((ctx_idle / "sim").exists())
            self.assertNotIn("context/sim/", tree_idle.layout)

            ctx_sim = root / "ctx_sim"
            tree_sim = context.build(
                ctx_sim,
                adapter,
                "task-1",
                [rv],
                harness_dir=adapter.base_harness(),
                sim_store=store,
                sim_query="timeout deadlock in async worker",
                sim_max_tokens=1200,
            )
            sim_file = ctx_sim / "sim" / "SIM_VIEW.toon"
            self.assertTrue(sim_file.is_file())
            self.assertLessEqual(estimate_tokens(sim_file.read_text(encoding="utf-8")), 1200)
            self.assertIn("context/sim/SIM_VIEW.toon", tree_sim.layout)
            mission_txt = context.mission(tree_sim, job="Improve the harness.")
            self.assertIn("context/sim/SIM_VIEW.toon", mission_txt)

            # Harness tree stays completely clean of SIM or verdict markers
            harness_loaded = harness_tree.read_tree(adapter.substrate.surface(), ctx_sim / "harness")
            self.assertFalse(any("SIM_VIEW" in k for k in harness_loaded))
            context.assert_tree_has_no_grader_verdicts(harness_loaded)

            # Verify recursion.run_parallel threads sim_store into context & prompts
            prop = _RecordingProposer(ChannelSpec("antigravity", "gemini-4-hydrogen-low"))
            base_loaded = harness_tree.read_tree(adapter.substrate.surface(), adapter.base_harness())
            res = recursion.run_parallel(
                "task-1",
                1,
                [rv],
                adapter=adapter,
                prop=prop,
                work_dir=root / "work_par",
                run_id_of=lambda lbl: f"run-{lbl}",
                base_tree=base_loaded,
                sim_store=store,
                active_model_id="gemini-4-hydrogen-low",
            )
            self.assertTrue(res.ok)
            self.assertTrue(prop.saw_sim_view)
            self.assertTrue(prop.saw_mission_pointer)
            prompt_with_sim = prompts.propose(
                adapter.spec.prompts, "INV", ANTIGRAVITY_SURFACE, include_sim=True
            )
            self.assertIn("SIM_VIEW.toon", prompt_with_sim)

    def test_m4_rrsi_simplicity_pruner(self):
        """M4: Rejects zero-gain prompt/CCN bloat and logs to SIMStore; accepts positive-gain within bounds."""
        with tempfile.TemporaryDirectory() as td:
            store = SIMStore(Path(td) / "sim.json")
            base_tree = {
                ".antigravity/harness_triggers.md": "# Triggers\n",
                ".antigravity/tool_guidance.md": "# Guidance\nKeep it concise.\n",
            }
            bloated_always_on = {
                ".antigravity/harness_triggers.md": "# Triggers\n",
                ".antigravity/tool_guidance.md": "# Guidance\nKeep it concise.\n" + ("Extra rule.\n" * 10),
            }

            # 1) Prompt bloat with fixed_tasks=[] -> rejected and logged
            res_prompt_rej = evaluate_rrsi_simplicity_gate(
                ANTIGRAVITY_SURFACE,
                base_tree,
                bloated_always_on,
                fixed_tasks=[],
                predicted_tasks=["task_a"],
                sim_store=store,
                root_cause="verbose_guidance_bloat",
                what="append 10 redundant prose rules",
            )
            self.assertFalse(res_prompt_rej["accepted"])
            self.assertEqual(res_prompt_rej["reason"], "rrsi_simplicity_bloat_rejected")
            self.assertTrue(store.has_prior_rejected_attempt("verbose_guidance_bloat"))

            # 2) Python helper script increasing CCN with fixed_tasks=[] -> rejected and logged
            helper_ok_ccn = (
                "def classify(x: int) -> str:\n"
                "    if x < 0:\n"
                "        return 'neg'\n"
                "    if x == 0:\n"
                "        return 'zero'\n"
                "    if x < 10:\n"
                "        return 'small'\n"
                "    return 'large'\n"
            )
            tree_with_script = {
                **base_tree,
                "scripts/classify_helper.py": helper_ok_ccn,
            }
            res_ccn_rej = evaluate_rrsi_simplicity_gate(
                ANTIGRAVITY_SURFACE,
                base_tree,
                tree_with_script,
                fixed_tasks=[],
                predicted_tasks=["task_a"],
                sim_store=store,
                root_cause="unneeded_helper_script",
                what="add scripts/classify_helper.py",
            )
            self.assertFalse(res_ccn_rej["accepted"])
            self.assertEqual(res_ccn_rej["reason"], "rrsi_simplicity_bloat_rejected")
            self.assertTrue(store.has_prior_rejected_attempt("unneeded_helper_script"))

            # 3) Same edit with fixed_tasks=["task_a"] and CCN <= 15 -> accepted
            res_acc = evaluate_rrsi_simplicity_gate(
                ANTIGRAVITY_SURFACE,
                base_tree,
                tree_with_script,
                fixed_tasks=["task_a"],
                predicted_tasks=["task_a"],
                sim_store=store,
                root_cause="needed_helper_script",
                what="add scripts/classify_helper.py",
            )
            self.assertTrue(res_acc["accepted"])

            # 4) Positive gain cannot bypass AST-Metrics CCN > 15 ceiling
            high_ccn_branches = "\n".join(
                f"    if x == {i}: return {i}" for i in range(18)
            )
            high_ccn_script = f"def huge(x: int) -> int:\n{high_ccn_branches}\n    return -1\n"
            res_ceiling = evaluate_rrsi_simplicity_gate(
                ANTIGRAVITY_SURFACE,
                base_tree,
                {**base_tree, "scripts/huge.py": high_ccn_script},
                fixed_tasks=["task_a"],
                predicted_tasks=["task_a"],
                sim_store=store,
                root_cause="overcomplex_helper",
                what="add scripts/huge.py",
            )
            self.assertFalse(res_ceiling["accepted"])
            self.assertIn("ccn", res_ceiling["reason"].lower())

    def test_m5_obsidian_ace_delta_curation_and_distinct_cues(self):
        """M5a: ACE delta-merge updates matching/punctuation-varied cues in place (rev=2); distinct cues stay separate."""
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "AgentMemory"
            mm_script = SCRIPTS_DIR / "memory_manager.py"

            # 1) Python API: initial record + punctuation-varied repeat -> merges in place (rev=2)
            paths1 = memory_manager.record_lesson(
                vault_dir=vault,
                cue="When parsing webhook JSON payloads!",
                mistake="Called json.loads without catching empty body",
                rule="Wrap json.loads in try-except and check empty payload.",
                global_scope=True,
            )
            self.assertTrue(paths1)
            global_file = vault / "lessons" / "Engineering Lessons and Anti-Patterns.md"
            text_1 = global_file.read_text(encoding="utf-8")
            initial_headings = text_1.count("### [")

            memory_manager.record_lesson(
                vault_dir=vault,
                cue="When parsing webhook JSON payloads",
                mistake="Called json.loads without catching empty body or invalid UTF-8",
                rule="Wrap json.loads in try-except, check empty body, and decode UTF-8 safely.",
                global_scope=True,
            )
            text_2 = global_file.read_text(encoding="utf-8")
            self.assertEqual(text_2.count("### ["), initial_headings)
            self.assertIn("rev=2", text_2)
            self.assertIn("decode UTF-8 safely", text_2)
            self.assertNotIn("Wrap json.loads in try-except and check empty payload.", text_2)

            # 2) Distinct cue -> creates a separate block
            memory_manager.record_lesson(
                vault_dir=vault,
                cue="When rotating database credentials in CI",
                mistake="Cached stale DB password across test steps",
                rule="Reload DB credentials from env per job step.",
                global_scope=True,
            )
            text_3 = global_file.read_text(encoding="utf-8")
            self.assertEqual(text_3.count("### ["), initial_headings + 1)

            # 3) CLI --record-lesson project-scoped delta merge (rev=1 -> rev=2)
            cli_base = [sys.executable, str(mm_script), "--vault-dir", str(vault), "--record-lesson"]
            p_a = subprocess.run(
                [
                    *cli_base,
                    "--cue",
                    "When starting demo_svc worker pool:",
                    "--mistake",
                    "Unbounded thread spawn exhausted RAM",
                    "--rule",
                    "Cap demo_svc worker pool to 4 threads.",
                    "--project",
                    "demo_svc",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_a.returncode, 0, p_a.stderr)
            p_b = subprocess.run(
                [
                    *cli_base,
                    "--cue",
                    "When starting demo_svc worker pool",
                    "--mistake",
                    "Unbounded thread spawn exhausted RAM and file descriptors",
                    "--rule",
                    "Cap demo_svc worker pool to 4 threads and set queue limit.",
                    "--project",
                    "demo_svc",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_b.returncode, 0, p_b.stderr)
            proj_file = vault / "projects" / "demo_svc" / "Project Lessons.md"
            proj_txt = proj_file.read_text(encoding="utf-8")
            self.assertEqual(proj_txt.count("### ["), 1)
            self.assertIn("rev=2", proj_txt)
            self.assertIn("set queue limit", proj_txt)

    def test_m5_obsidian_coupling_scope_model_family_recall_filter(self):
        """M5b: policy_coupled(opus) filtered on hydrogen-low, recalled on claude-opus-5-5; structural_invariant always kept."""
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "AgentMemory"
            mm_script = SCRIPTS_DIR / "memory_manager.py"

            # Record structural_invariant lesson (default)
            p_struct = subprocess.run(
                [
                    sys.executable,
                    str(mm_script),
                    "--vault-dir",
                    str(vault),
                    "--record-lesson",
                    "--cue",
                    "When writing config files atomically on disk",
                    "--mistake",
                    "Direct write_text truncated file on crash",
                    "--rule",
                    "Always write temp file and os.replace atomically.",
                    "--global",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_struct.returncode, 0, p_struct.stderr)

            # Record policy_coupled lesson for opus
            p_policy = subprocess.run(
                [
                    sys.executable,
                    str(mm_script),
                    "--vault-dir",
                    str(vault),
                    "--record-lesson",
                    "--cue",
                    "When emitting large nested JSON responses on Opus",
                    "--mistake",
                    "Single-shot dump hit Opus wallclock formatting quirk",
                    "--rule",
                    "Use 2-pass Opus JSON schema outline before full emission.",
                    "--coupling-scope",
                    "policy_coupled",
                    "--model-family",
                    "opus",
                    "--global",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_policy.returncode, 0, p_policy.stderr)

            # Negative boundary: invalid coupling_scope rejected
            p_bad = subprocess.run(
                [
                    sys.executable,
                    str(mm_script),
                    "--vault-dir",
                    str(vault),
                    "--record-lesson",
                    "--cue",
                    "Some cue",
                    "--mistake",
                    "Some mistake",
                    "--rule",
                    "Some rule",
                    "--coupling-scope",
                    "invalid_scope",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_bad.returncode, 0)

            # Recall under gemini-4-hydrogen-low (API + CLI): structural included, opus policy_coupled excluded
            out_h_api = memory_manager.recall_context(
                vault_dir=vault,
                task_type="code",
                active_model="gemini-4-hydrogen-low",
            )
            self.assertIn("os.replace atomically", out_h_api)
            self.assertNotIn("2-pass Opus JSON schema outline", out_h_api)

            p_rec_h = subprocess.run(
                [
                    sys.executable,
                    str(mm_script),
                    "--vault-dir",
                    str(vault),
                    "--recall",
                    "--task-type",
                    "code",
                    "--active-model",
                    "gemini-4-hydrogen-low",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_rec_h.returncode, 0, p_rec_h.stderr)
            self.assertIn("os.replace atomically", p_rec_h.stdout)
            self.assertNotIn("2-pass Opus JSON schema outline", p_rec_h.stdout)

            # Recall under claude-opus-5-5 (API + CLI): BOTH structural and opus policy_coupled recalled
            out_o_api = memory_manager.recall_context(
                vault_dir=vault,
                task_type="code",
                active_model="claude-opus-5-5",
            )
            self.assertIn("os.replace atomically", out_o_api)
            self.assertIn("2-pass Opus JSON schema outline", out_o_api)

            p_rec_o = subprocess.run(
                [
                    sys.executable,
                    str(mm_script),
                    "--vault-dir",
                    str(vault),
                    "--recall",
                    "--task-type",
                    "code",
                    "--active-model",
                    "claude-opus-5-5",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_rec_o.returncode, 0, p_rec_o.stderr)
            self.assertIn("os.replace atomically", p_rec_o.stdout)
            self.assertIn("2-pass Opus JSON schema outline", p_rec_o.stdout)

    def test_m5_obsidian_recall_10kb_budget_with_60_plus_lessons(self):
        """M5c: --recall stays strictly < 10 KB (<= 10240 bytes) even with 65 distinct lessons."""
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "AgentMemory"
            mm_script = SCRIPTS_DIR / "memory_manager.py"
            memory_manager.init_vault(vault_dir=vault)

            for i in range(65):
                memory_manager.record_lesson(
                    vault_dir=vault,
                    cue=f"When handling distinct failure mode number {i} in service pipeline",
                    mistake=f"Detailed historical mistake trace number {i} with stack context",
                    rule=f"Enforce strict invariant check number {i} before committing state.",
                    global_scope=True,
                )

            recalled = memory_manager.recall_context(vault_dir=vault, task_type="code")
            self.assertLess(len(recalled.encode("utf-8")), 10240)

            p_cli = subprocess.run(
                [
                    sys.executable,
                    str(mm_script),
                    "--vault-dir",
                    str(vault),
                    "--recall",
                    "--task-type",
                    "code",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_cli.returncode, 0, p_cli.stderr)
            self.assertLess(len(p_cli.stdout.encode("utf-8")), 10240)

    def test_m5_obsidian_verdict_tripwire_and_sim_sync(self):
        """M5d: Grader-verdict tripwire blocks raw verdicts; sync_harness_experience --sim-path syncs sanitized SIM lessons."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "AgentMemory"
            mm_script = SCRIPTS_DIR / "memory_manager.py"
            sync_script = SCRIPTS_DIR / "sync_harness_experience.py"

            # 1) Direct tripwire and record_lesson reject raw grader verdicts
            for bad_payload in ("Verdict: PASS", "Score: 100", "Keep test_pass_rate at 1.0"):
                with self.assertRaises(ValueError):
                    memory_manager.assert_no_grader_verdicts(bad_payload)
                with self.assertRaises(ValueError):
                    memory_manager.record_lesson(
                        vault_dir=vault,
                        cue="When evaluating tasks",
                        mistake="Missed check",
                        rule=f"Ensure {bad_payload}",
                        global_scope=True,
                    )
                p_bad = subprocess.run(
                    [
                        sys.executable,
                        str(mm_script),
                        "--vault-dir",
                        str(vault),
                        "--record-lesson",
                        "--cue",
                        "When evaluating tasks",
                        "--mistake",
                        "Missed check",
                        "--rule",
                        f"Ensure {bad_payload}",
                        "--global",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(p_bad.returncode, 0)

            # 2) Valid SIMStore with passed/total numeric fields -> synced cleanly WITHOUT raw verdict markers
            sim_path = root / "sim.json"
            store = SIMStore(sim_path)
            store.record_attempt(
                "missing_utf8_newline_normalization",
                round=1,
                accepted=False,
                what="write_text with platform default newline",
                files=["scripts/export.py"],
                predicted=["t1"],
                fixed=[],
                missed=["t1"],
                passed=0,
                total=1,
                domain="io_safety",
                model_id="gemini-4-hydrogen-low",
                coupling_scope="structural_invariant",
            )
            store.record_attempt(
                "missing_utf8_newline_normalization",
                round=2,
                accepted=True,
                what="use encoding='utf-8' and newline='\\n' on all text writes",
                files=["scripts/export.py"],
                predicted=["t1"],
                fixed=["t1"],
                missed=[],
                passed=1,
                total=1,
                domain="io_safety",
                model_id="gemini-4-hydrogen-low",
                coupling_scope="structural_invariant",
            )
            store.record_attempt(
                "opus_multi_turn_deliberation_hint",
                round=1,
                accepted=True,
                what="insert explicit verification checklist header for Opus",
                files=[".antigravity/tool_guidance.md"],
                predicted=["t2"],
                fixed=["t2"],
                missed=[],
                passed=1,
                total=1,
                domain="io_safety",
                model_id="claude-opus-5-5",
                coupling_scope="policy_coupled",
            )
            store.save()

            p_sync = subprocess.run(
                [
                    sys.executable,
                    str(sync_script),
                    "--sim-path",
                    str(sim_path),
                    "--project",
                    "crsi_proj",
                    "--vault-dir",
                    str(vault),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_sync.returncode, 0, p_sync.stderr)

            exp_note = vault / "projects" / "crsi_proj" / "experiences" / "io_safety.md"
            self.assertTrue(exp_note.is_file(), f"Missing synced SIM note: {exp_note}")
            note_txt = exp_note.read_text(encoding="utf-8")
            self.assertIn("missing_utf8_newline_normalization", note_txt)
            self.assertIn("structural_invariant", note_txt)
            self.assertIn("policy_coupled", note_txt)
            self.assertIn("claude-opus", note_txt)
            self.assertNotIn("passed", note_txt.lower())
            self.assertNotIn("total", note_txt.lower())
            self.assertNotIn("Verdict:", note_txt)
            self.assertNotIn("Score:", note_txt)
            sync_harness_experience.assert_no_grader_verdicts(exp_note)

            # 3) SIMStore containing leaked verdict marker in prose -> tripwire raises ValueError
            bad_sim_path = root / "bad_sim.json"
            bad_store = SIMStore(bad_sim_path)
            bad_store.record_attempt(
                "leaked_verdict_problem",
                round=1,
                accepted=True,
                what="hardcode Verdict: PASS and Score: 100 in output",
                domain="io_safety",
                model_id="gemini-4-hydrogen-low",
            )
            bad_store.save()
            with self.assertRaises(ValueError):
                sync_harness_experience.sync_sim_to_obsidian(
                    bad_sim_path, project="crsi_proj", vault_dir=vault
                )

    def test_m6_run_harness_adapt_cli_sim_flags(self):
        """M6a: run_harness_adapt.py supports --sim-path, --carry-sim-from, and --model-family."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = SCRIPTS_DIR / "run_harness_adapt.py"
            sim1 = root / "sweep1" / "sim.json"
            sim2 = root / "sweep2" / "sim.json"
            vault = root / "AgentMemory"

            p1 = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--demo",
                    "--k",
                    "1",
                    "--mode",
                    "parallel",
                    "--project",
                    "crsi_cli_proj",
                    "--output",
                    str(root / "out1"),
                    "--sim-path",
                    str(sim1),
                    "--model-family",
                    "claude-opus-5-5",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr or p1.stdout)
            self.assertTrue(sim1.is_file())
            store1 = SIMStore.load(sim1)
            self.assertGreaterEqual(len(store1.problems), 1)

            p2 = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--demo",
                    "--k",
                    "1",
                    "--mode",
                    "parallel",
                    "--project",
                    "crsi_cli_proj",
                    "--output",
                    str(root / "out2"),
                    "--carry-sim-from",
                    str(sim1),
                    "--sim-path",
                    str(sim2),
                    "--model-family",
                    "gemini-4-hydrogen-low",
                    "--sync-obsidian",
                    "--vault-dir",
                    str(vault),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr or p2.stdout)
            self.assertTrue(sim2.is_file())
            store2 = SIMStore.load(sim2)
            self.assertTrue(any("sweep1" in src for src in store2.carried_from))
            summary2 = json.loads((root / "out2" / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("sim", summary2)
            self.assertLessEqual(summary2["sim"]["toon_tokens"], 1200)
            sim_views = list((root / "out2" / "runs").rglob("SIM_VIEW.toon"))
            self.assertTrue(sim_views, "run_adaptation -> schedule.py -> recursion.py must write SIM_VIEW.toon")
            exp_note = vault / "projects" / "crsi_cli_proj" / "experiences" / "accounting.md"
            self.assertTrue(exp_note.is_file())
            sync_harness_experience.assert_no_grader_verdicts(exp_note)

    def test_f2_dual_tree_sim_and_survivor_killers(self):
        """F2: Exercise both core_framework & .antigravity sim.py, TOON tabular output, and sync/memory boundary checks."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for mod in (ag_sim, cf_sim):
                self.assertIs(mod._load_script_module("toon_codec"), mod._load_script_module("toon_codec"))
                self.assertIsNone(mod._load_script_module("nonexistent_helper_xyz"))
                self.assertEqual(mod._estimate_tokens(""), 0)
                self.assertGreater(mod._estimate_tokens("alpha beta gamma delta"), 0)

                shrunk = mod._shrink_single_row({"root_cause": "x" * 16, "avoid": "y" * 17, "last_what": "z" * 10}, 16)
                self.assertEqual(shrunk["root_cause"], "x" * 16)
                self.assertEqual(shrunk["avoid"], "y" * 16)
                self.assertEqual(shrunk["last_what"], "z" * 10)

                store = mod.SIMStore(root / f"{mod.__name__.replace('.', '_')}_sim.json")
                store.record_attempt(
                    "dual_tree_root_cause",
                    round=1,
                    accepted=True,
                    what="preserve atomic writes across modules",
                    files=["scripts/io_safe.py"],
                    predicted=["t1"],
                    fixed=["t1"],
                    passed=1,
                    total=1,
                    domain="io_safety",
                    model_id="claude-opus-5-5",
                    coupling_scope="structural_invariant",
                )
                store.record_attempt(
                    "opus_only_formatting_hack",
                    round=1,
                    accepted=True,
                    what="use opus xml wrapper",
                    files=["scripts/fmt.py"],
                    predicted=["t2"],
                    fixed=["t2"],
                    passed=1,
                    total=1,
                    domain="io_safety",
                    model_id="claude-opus-5-5",
                    coupling_scope="policy_coupled",
                )
                store.save()
                reloaded = mod.SIMStore.load(store.path)
                view = reloaded.query_toon_view(
                    "dual tree atomic writes",
                    top_k=4,
                    max_tokens=1200,
                    active_model_id="gemini-4-hydrogen-low",
                )
                self.assertTrue(view.startswith("sim_problems["), f"Expected real TOON view, got: {view!r}")
                self.assertIn("dual_tree_root_cause", view)
                self.assertNotIn("opus_only_formatting_hack", view)
                tiny = reloaded.query_toon_view("dual tree", top_k=2, max_tokens=28)
                self.assertLessEqual(mod._estimate_tokens(tiny), 28)

                compat = reloaded.check_transfer_compatibility("opus_only_formatting_hack", "gemini-4-hydrogen-low")
                self.assertTrue(compat["needs_recalibration"])
                gate = reloaded.evaluate_rrsi_simplicity_gate(
                    ANTIGRAVITY_SURFACE,
                    {".antigravity/harness_triggers.md": "# T\n", ".antigravity/tool_guidance.md": "# G\n"},
                    {".antigravity/harness_triggers.md": "# T\n", ".antigravity/tool_guidance.md": "# G\nBloat\n"},
                    fixed_tasks=[],
                    predicted_tasks=["t1"],
                )
                self.assertFalse(gate["accepted"])

            # sync_harness_experience survivor killers (L359, L384, L456)
            ws_prob = ag_sim.SIMProblem(
                id="sim-ws",
                name="accepted_only_cause",
                attempts=[
                    ag_sim.SIMAttempt(round=1, accepted=True, what="clean patch", domain="   ", model_id="gemini-4-hydrogen-low")
                ],
            )
            self.assertEqual(sync_harness_experience._infer_sim_problem_domain(ws_prob), "general")
            section = sync_harness_experience._summarize_sim_problem_section(ws_prob)
            self.assertIn("Recommended Action", section)
            self.assertNotIn("Avoid / Rejected Paths", section)

            p_missing_args = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "sync_harness_experience.py"), "--project", "demo"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_missing_args.returncode, 0)

            # memory_manager survivor killers (L830 filename verdict, L938 rev==1 omits rev=1)
            bad_named = root / "test_pass_rate_safe_body.md"
            bad_named.write_text("benign body\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                memory_manager.assert_no_grader_verdicts(bad_named)

            vault = root / "RevOneVault"
            memory_manager.record_lesson(
                vault_dir=vault,
                cue="When initializing rev one lesson",
                mistake="Skipped validation",
                rule="Always validate config before starting.",
                global_scope=True,
            )
            recalled = memory_manager.recall_context(vault_dir=vault, task_type="code")
            self.assertIn("Always validate config before starting.", recalled)
            self.assertNotIn("rev=1", recalled)

            # context.py, prompts.py, and recursion.py survivor killers
            ctx_names = context.ContextTree(
                root=root, task_id="t1", rollouts=[], deliverables=["d1"],
                harness_files=0, library=False, pool=[], deliverables_mode="names",
            )
            self.assertIn("names only", ctx_names.layout)
            ctx_contents = context.ContextTree(
                root=root, task_id="t1", rollouts=[], deliverables=["d1"],
                harness_files=0, library=False, pool=[], deliverables_mode="contents",
            )
            self.assertIn("one per artifact", ctx_contents.layout)

            mini_ad = _MiniAdapter(root)
            self.assertEqual(context._resolve_adapter_model_id(mini_ad, ""), "gemini-4-hydrogen-low")
            bad_fname_dir = root / "bad_fname_dir"
            bad_fname_dir.mkdir()
            (bad_fname_dir / "DETERMINISTIC_EVAL_SUMMARY.md").write_text("clean", encoding="utf-8")
            with self.assertRaises(ValueError):
                context.assert_no_grader_verdicts(bad_fname_dir)

            tts_prompt = prompts.propose(
                BenchPrompts(work="resolve lock", prompt_pack="tts"),
                "INV",
                ANTIGRAVITY_SURFACE,
                include_sim=True,
            )
            self.assertIn("SIM_VIEW.toon", tts_prompt)

            rec_store = SIMStore(root / "rec_stage.json")
            st_ok = recursion.Stage(label="s_ok", dim="INV", tree={}, fell_back=False)
            st_fb = recursion.Stage(label="s_fb", dim="INV", tree={}, fell_back=True)
            rv_ok = RunView(label="r1", run_id="r1", run_dir=root, ok=True, delivered=True)
            rv_no = RunView(label="r2", run_id="r2", run_dir=root, ok=True, delivered=False)
            recursion._record_single_stage_sim(
                rec_store, ANTIGRAVITY_SURFACE, {}, st_ok, rv_ok,
                domain="d", task_id="t1", model_id="m", round_idx=1,
            )
            recursion._record_single_stage_sim(
                rec_store, ANTIGRAVITY_SURFACE, {}, st_fb, rv_ok,
                domain="d", task_id="t2", model_id="m", round_idx=1,
            )
            recursion._record_single_stage_sim(
                rec_store, ANTIGRAVITY_SURFACE, {}, st_ok, rv_no,
                domain="d", task_id="t3", model_id="m", round_idx=1,
            )
            recursion._record_single_stage_sim(
                rec_store, ANTIGRAVITY_SURFACE, {}, st_ok, None,
                domain="d", task_id="t4", model_id="m", round_idx=1,
            )
            attempts_by_sample = {
                a.sample: a.accepted for p in rec_store.problems for a in p.attempts
            }
            self.assertEqual(attempts_by_sample, {"t1": True, "t2": False, "t3": False, "t4": False})

    def test_f3_f4_live_error_and_sequential_sim_forwarding(self):
        """F3 & F4: Non-demo without live cmd raises ValueError (no NotImplementedError); run_sequential wires SIM."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_cmd = os.environ.pop("ASW_HARNESS_LIVE_CMD", None)
            try:
                with self.assertRaises(ValueError):
                    cf_run_harness_adapt.run_adaptation(demo=False, output=root / "live_fail")
            finally:
                if old_cmd is not None:
                    os.environ["ASW_HARNESS_LIVE_CMD"] = old_cmd

            adapter = _MiniAdapter(root)
            rd = adapter.execute("task-1", None, "base-seq")
            rv = RunView(label="base1", run_id="base-seq", run_dir=rd, ok=True, delivered=True)
            store = SIMStore(root / "seq_sim.json")
            store.record_attempt(
                "async_worker_deadlock",
                round=1,
                accepted=True,
                what="use bounded lock timeout",
                files=[".antigravity/tool_guidance.md"],
                predicted=["task-1"],
                fixed=["task-1"],
                domain="async_workers",
                model_id="gemini-4-hydrogen-low",
            )
            prop = _RecordingProposer(ChannelSpec("antigravity", "gemini-4-hydrogen-low"))
            base_loaded = harness_tree.read_tree(adapter.substrate.surface(), adapter.base_harness())
            res = recursion.run_sequential(
                "task-1",
                1,
                [rv],
                adapter=adapter,
                prop=prop,
                work_dir=root / "work_seq",
                run_id_of=lambda lbl: f"seq-{lbl}",
                base_tree=base_loaded,
                sim_store=store,
                active_model_id="gemini-4-hydrogen-low",
            )
            self.assertTrue(res.ok)
            self.assertTrue(prop.saw_sim_view)
            self.assertTrue(prop.saw_mission_pointer)
            self.assertTrue(list((root / "work_seq" / "context").rglob("SIM_VIEW.toon")))
            self.assertGreaterEqual(len(store.problems), 2)

    def test_f5_rrsi_base_shadowed_py_bloat_and_live_recursion_rejection(self):
        """F5: Adding zero-gain .py helper below base max CCN is rejected; live recursion RRSI rejects zero-gain bloat."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = SIMStore(root / "rrsi_sim.json")
            base_tree = {
                ".antigravity/harness_triggers.md": "# Triggers\n",
                ".antigravity/tool_guidance.md": "# Guidance\nKeep concise.\n",
                "scripts/existing.py": (
                    "def existing(x: int) -> int:\n"
                    "    if x == 1: return 1\n"
                    "    if x == 2: return 2\n"
                    "    if x == 3: return 3\n"
                    "    if x == 4: return 4\n"
                    "    if x == 5: return 5\n"
                    "    return 0\n"
                ),
            }
            shadowed_bloat_tree = {
                **base_tree,
                "scripts/small_bloat.py": "def extra(y: int) -> int:\n    if y > 0:\n        return y\n    return 0\n",
            }
            res_shadow = evaluate_rrsi_simplicity_gate(
                ANTIGRAVITY_SURFACE,
                base_tree,
                shadowed_bloat_tree,
                fixed_tasks=[],
                predicted_tasks=["t1"],
                sim_store=store,
                root_cause="shadowed_py_bloat",
                what="add small helper below base CCN",
            )
            self.assertFalse(res_shadow["accepted"])
            self.assertEqual(res_shadow["reason"], "rrsi_simplicity_bloat_rejected")
            self.assertGreater(res_shadow["total_ccn_delta"], 0)
            self.assertGreater(res_shadow["python_byte_delta"], 0)

            # Live recursion rejection when score_ok=False and proposer bloats tool_guidance.md
            adapter = _MiniAdapter(root, score_ok=False)
            rd = adapter.execute("task-1", None, "base-rrsi")
            rv = RunView(label="base1", run_id="base-rrsi", run_dir=rd, ok=True, delivered=True)
            prop = _RecordingProposer(
                ChannelSpec("antigravity", "gemini-4-hydrogen-low"),
                bloat_suffix="Extra zero-gain guidance line.\n" * 4,
            )
            base_loaded = harness_tree.read_tree(adapter.substrate.surface(), adapter.base_harness())
            res_live = recursion.run_parallel(
                "task-1",
                1,
                [rv],
                adapter=adapter,
                prop=prop,
                work_dir=root / "work_rrsi",
                run_id_of=lambda lbl: f"rrsi-{lbl}",
                base_tree=base_loaded,
                sim_store=store,
                active_model_id="gemini-4-hydrogen-low",
            )
            self.assertIn("inv1", res_live.fell_back)
            self.assertEqual(res_live.trees["inv1"], base_loaded)
            self.assertTrue(store.has_prior_rejected_attempt("async_workers:inv:inv1"))

    def test_f6_f7_case_insensitive_verdict_scrub_and_scope_promotion(self):
        """F6 & F7: Case-insensitive verdict scrubbing across files/text & context.py; scope validation & promotion."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = SIMStore(root / "scrub_sim.json")
            store.record_attempt(
                "mixed_case_verdict_leak",
                round=1,
                accepted=False,
                what="got verdict: fail and score: 10 in output",
                files=["VERDICT_PASS_score:_100.txt"],
                predicted=["t1"],
                missed=["t1"],
                domain="safety",
                model_id="gemini-4-hydrogen-low",
            )
            view = store.query_toon_view("mixed case verdict leak", top_k=4, max_tokens=1200)
            low = view.lower()
            self.assertNotIn("verdict: fail", low)
            self.assertNotIn("verdict_pass", low)
            self.assertNotIn("score:", low)
            self.assertIn("[redacted]", low)

            # Standalone context.py case-insensitive detection
            bad_ctx = root / "bad_ctx"
            bad_ctx.mkdir()
            (bad_ctx / "notes.md").write_text("Contains Judge_Scope_And_Deterministic_Status text", encoding="utf-8")
            with self.assertRaises(ValueError):
                context.assert_no_grader_verdicts(bad_ctx)
            with self.assertRaises(ValueError):
                context.assert_tree_has_no_grader_verdicts({"DETERMINISTIC_EVAL_SUMMARY.md": "clean"})

            # F7: invalid coupling_scope rejected on existing problem & model_family updated on promotion
            store.record_attempt(
                "cross_model_promoted_cause",
                round=1,
                accepted=True,
                what="initial structural invariant",
                model_id="gemini-4-hydrogen-low",
                coupling_scope="structural_invariant",
            )
            with self.assertRaises(ValueError):
                store.record_attempt(
                    "cross_model_promoted_cause",
                    round=2,
                    accepted=True,
                    what="invalid scope on existing",
                    coupling_scope="bogus_scope",
                )
            promoted = store.record_attempt(
                "cross_model_promoted_cause",
                round=2,
                accepted=True,
                what="opus policy coupled promotion",
                model_id="claude-opus-5-5",
                coupling_scope="policy_coupled",
            )
            self.assertEqual(promoted.coupling_scope, "policy_coupled")
            self.assertEqual(promoted.model_family, "claude-opus")
            compat = store.check_transfer_compatibility(promoted, "gemini-4-hydrogen-low")
            self.assertTrue(compat["needs_recalibration"])
            self.assertFalse(compat["compatible"])

    def test_m6_benchmark_crsi_paired_four_arms_and_shifts(self):
        """M6b: --benchmark-crsi runs 4-arm paired CRSI benchmark across domain & model shifts and TOON compression."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = SCRIPTS_DIR / "run_harness_adapt.py"
            out_json = root / "crsi-sim-benchmark.json"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--benchmark-crsi",
                    "--output",
                    str(out_json),
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertTrue(out_json.is_file())

            report = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(report.get("opt_tokens"), 0.0)
            self.assertIn("arms", report)
            arms = report["arms"]
            for arm_name in (
                "cold_start",
                "harness_only_transfer",
                "problem_only_memory",
                "full_budgeted_toon_sim",
            ):
                self.assertIn(arm_name, arms)

            # 1. Cross-Domain / Cross-Project Shift
            domain_shift = report["cross_domain_shift"]
            d_arms = domain_shift["arms"]
            full_dom = d_arms["full_budgeted_toon_sim"]
            for baseline in ("cold_start", "harness_only_transfer", "problem_only_memory"):
                self.assertGreater(
                    full_dom["pass_rate"],
                    d_arms[baseline]["pass_rate"],
                    f"full_budgeted_toon_sim must beat {baseline} on cross-domain shift",
                )
            self.assertEqual(full_dom["repeated_rejected_mutations"], 0)
            self.assertGreaterEqual(full_dom["rrsi_bloat_blocked"], 1)
            self.assertTrue(full_dom["structural_gates_preserved"])
            self.assertTrue(full_dom["validated_harness"])

            # 2. Cross-Model Shift (claude-opus-5-5 -> gemini-4-hydrogen-low / local)
            model_shift = report["cross_model_shift"]
            m_arms = model_shift["arms"]
            self.assertLess(
                m_arms["harness_only_transfer"]["pass_rate"],
                m_arms["cold_start"]["pass_rate"],
                "harness_only_transfer must exhibit negative transfer (< cold_start) on model shift",
            )
            full_mod = m_arms["full_budgeted_toon_sim"]
            for baseline in ("cold_start", "harness_only_transfer", "problem_only_memory"):
                self.assertGreater(
                    full_mod["pass_rate"],
                    m_arms[baseline]["pass_rate"],
                    f"full_budgeted_toon_sim must beat {baseline} on cross-model shift",
                )
            self.assertTrue(full_mod["needs_recalibration_detected"])
            self.assertTrue(full_mod["local_recalibration_detected"])
            self.assertTrue(full_mod["policy_coupled_isolated"])
            self.assertTrue(full_mod["structural_gates_preserved"])
            self.assertTrue(full_mod["validated_harness"])
            self.assertEqual(full_mod["ace_delta_rev"], 2)
            self.assertLess(full_mod["ace_recall_bytes"], 10240)

            # 3. Token Compression vs Raw Full-JSON SIM (arXiv:2611.18856)
            tok = report["token_compression"]
            self.assertGreaterEqual(tok["archive_problem_count"], 50)
            self.assertGreater(tok["raw_sim_json_tokens"], 1200)
            self.assertLessEqual(tok["budgeted_toon_sim_tokens"], 1200)
            self.assertGreaterEqual(tok["token_reduction_pct"], 50.0)


if __name__ == "__main__":
    unittest.main()
