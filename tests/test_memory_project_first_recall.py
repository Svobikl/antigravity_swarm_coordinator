import hashlib
import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_SCRIPTS = REPO_ROOT / "core_framework" / "scripts"
CANONICAL_MM = CORE_SCRIPTS / "memory_manager.py"
REPO_COPY_MM = REPO_ROOT / ".antigravity" / "scripts" / "memory_manager.py"

if str(CORE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(CORE_SCRIPTS))

memory_manager = importlib.import_module("memory_manager")


def _seed_bloated_global_prefs(vault_dir: Path, count: int = 180) -> Path:
    """Write 20 KB+ of global coding preferences to stress Tier-3 budget isolation."""
    coding_f = vault_dir / "domains" / "Coding and Architecture Preferences.md"
    filler = [
        f"\n### [2026-01-{(i % 28) + 1:02d}] Global Rule {i:03d}\n"
        f"- Always enforce deterministic formatting guideline number {i:03d} across modules and configs.\n"
        for i in range(count)
    ]
    coding_f.write_text(
        coding_f.read_text(encoding="utf-8") + "".join(filler),
        encoding="utf-8",
        newline="\n",
    )
    return coding_f


class TestMemoryProjectFirstRecall(unittest.TestCase):
    """Regression suite for AD-1 (project-first tiered recall) & AD-2 (clean README + plan ADR sync)."""

    def test_m1_oversized_global_prefs_project_first_tiered_recall(self):
        """M1: 12KB+ global prefs must not crowd out Tier-1 active project memory; output <= 9800B."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            vault_dir = tmp_path / "AgentMemory"
            proj_dir = tmp_path / "apollo_engine"
            (proj_dir / "src").mkdir(parents=True)
            (proj_dir / "src" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            (proj_dir / "README.md").write_text(
                "# Apollo Engine\n\nDeterministic tensor streaming engine for edge inference.\n",
                encoding="utf-8",
            )

            memory_manager.init_vault(vault_dir=vault_dir)
            coding_f = _seed_bloated_global_prefs(vault_dir, count=110)
            self.assertGreater(len(coding_f.read_bytes()), 12000)

            memory_manager.record_preference(
                vault_dir=vault_dir,
                category="profile",
                topic="Org Identity",
                preference="Apollo Labs s.r.o. — Edge Tensor Systems.",
            )
            memory_manager.index_project(proj_dir, vault_dir=vault_dir)
            memory_manager.update_project_note(
                vault_dir=vault_dir,
                project="apollo_engine",
                section="decision",
                title="ADR-001 Older Cache Layout",
                content="Use flat LRU segment table for initial tensor blocks.",
            )
            memory_manager.update_project_note(
                vault_dir=vault_dir,
                project="apollo_engine",
                section="decision",
                title="ADR-002 Latest Zero-Copy Ring",
                content="Switch tensor staging buffer to lock-free zero-copy ring buffer.",
            )
            memory_manager.record_lesson(
                vault_dir=vault_dir,
                cue="When resizing apollo_engine tensor ring capacity",
                mistake="Resized active ring without draining in-flight DMA descriptors",
                rule="Always drain apollo_engine DMA queue before reallocating ring slots",
                project="apollo_engine",
            )

            recalled = memory_manager.recall_context(
                vault_dir=vault_dir,
                project_path=proj_dir,
                task_type="code",
            )
            encoded_len = len(recalled.encode("utf-8"))
            self.assertLessEqual(encoded_len, 9800, f"Recall exceeded 9800 B: {encoded_len}")
            self.assertIn("Deterministic tensor streaming engine", recalled)
            self.assertIn("ADR-002 Latest Zero-Copy Ring", recalled)
            self.assertIn("Always drain apollo_engine DMA queue", recalled)
            self.assertIn("src/core.py", recalled)

            self.assertLess(
                recalled.index("ADR-002 Latest Zero-Copy Ring"),
                recalled.index("ADR-001 Older Cache Layout"),
            )
            pos_overview = recalled.index("Deterministic tensor streaming engine")
            pos_decisions = recalled.index("ADR-002 Latest Zero-Copy Ring")
            pos_coding = recalled.index("Coding & Architecture Preferences")
            self.assertLess(pos_overview, pos_coding)
            self.assertLess(pos_decisions, pos_coding)

            pos_tier3_start = recalled.find("## 3A.")
            if pos_tier3_start == -1:
                pos_tier3_start = recalled.index("Coding & Architecture Preferences")
            tier3_bytes = len(recalled[pos_tier3_start:].encode("utf-8"))
            self.assertLessEqual(tier3_bytes, int(9800 * 0.25) + 64)
            self.assertEqual(recalled.count("Always drain apollo_engine DMA queue"), 1)
            self.assertNotIn("Mistake / User Correction", recalled)

    def test_m2_clean_readme_summary_skips_badges_html_blockquote_and_sentence_cuts(self):
        """M2: _extract_clean_readme_summary skips badges/HTML/tables/fences, strips >, cuts cleanly <= 480 chars."""
        self.assertTrue(hasattr(memory_manager, "_extract_clean_readme_summary"))
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            proj_a = tmp_path / "proj_a"
            proj_a.mkdir()
            long_prose = (
                "> **NovaStream Engine** delivers deterministic low-latency inference across heterogeneous GPU clusters "
                "with zero-copy memory mapping and automatic checkpoint recovery. "
                "It achieves sub-millisecond routing across 128 concurrent worker shards under sustained load. "
                "Furthermore, every pipeline stage validates cryptographic checksums before committing state transitions "
                "to durable storage across distributed availability zones and cold-tier archival replicas "
                "while maintaining strict backward compatibility for downstream SDK consumers and CLI operators."
            )
            readme_a = (
                "# NovaStream\n### *Subtitle Heading*\n\n"
                "[![Build](https://img.shields.io/badge/build-passing-green.svg)](https://example.com)\n"
                "![Coverage](https://img.shields.io/badge/cov-99%25-blue.svg)\n\n"
                "<p align=\"center\">\n  <img src=\"logo.png\" width=\"200\"/>\n</p>\n\n"
                "---\n\n> [!IMPORTANT]\n> Internal benchmark note.\n\n"
                "| Metric | Value |\n| :--- | :--- |\n| P99 | 2ms |\n\n"
                "```python\nprint('ignore code fence')\n```\n\n"
                f"{long_prose}\n"
            )
            (proj_a / "README.md").write_text(readme_a, encoding="utf-8")

            summary_a = memory_manager._extract_clean_readme_summary(proj_a)
            self.assertNotIn("img.shields.io", summary_a)
            self.assertNotIn("[![", summary_a)
            self.assertNotIn("<p align", summary_a)
            self.assertNotIn("[!IMPORTANT]", summary_a)
            self.assertNotIn("ignore code fence", summary_a)
            self.assertFalse(summary_a.startswith(">"))
            self.assertIn("NovaStream Engine", summary_a)
            self.assertLessEqual(len(summary_a), 480)
            self.assertTrue(summary_a.endswith("."))

            proj_b = tmp_path / "proj_b"
            proj_b.mkdir()
            single_long_sentence = " ".join(["hyperconverged"] + ["subsystem"] * 60) + "."
            (proj_b / "README.md").write_text(f"# ProjB\n\n{single_long_sentence}\n", encoding="utf-8")
            summary_b = memory_manager._extract_clean_readme_summary(proj_b)
            self.assertLessEqual(len(summary_b), 480)
            self.assertTrue(summary_b.startswith("hyperconverged "))
            self.assertEqual(summary_b.removesuffix("...").split()[-1], "subsystem")

    def test_m3_sync_plan_decisions_filtering_sanitization_and_idempotency(self):
        """M3: sync_plan_decisions preserves manual ADRs, skips draft/deferred, sanitizes verdicts, and is idempotent."""
        self.assertTrue(hasattr(memory_manager, "sync_plan_decisions"))
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            vault_dir = tmp_path / "AgentMemory"
            proj_dir = tmp_path / "hyperion_app"
            plans_dir = proj_dir / ".asw" / "plans"
            plans_dir.mkdir(parents=True)
            (proj_dir / "README.md").write_text(
                "# Hyperion App\n\n[![Badge](https://img.shields.io/badge/ok-green.svg)](x)\n\n"
                "Distributed workflow scheduler with deterministic replay.\n",
                encoding="utf-8",
            )

            memory_manager.init_vault(vault_dir=vault_dir)
            proj_vault = vault_dir / "projects" / "hyperion_app"
            proj_vault.mkdir(parents=True)
            manual_adr = (
                "### [2026-10-01] Manual ADR-000 Database Selection\n"
                "Selected PostgreSQL 16 with WAL archiving for durable job state.\n"
            )
            (proj_vault / "Decision Ledger.md").write_text(
                "---\ntags: [adr, project/hyperion_app]\ntype: adr\n---\n\n"
                "# hyperion_app — Decision Ledger (ADRs)\n\n"
                f"## Architectural Decisions\n\n{manual_adr}",
                encoding="utf-8",
                newline="\n",
            )
            home_f = vault_dir / "Home.md"
            home_f.write_text(
                home_f.read_text(encoding="utf-8")
                + "\n- [[projects/hyperion_app/hyperion_app|hyperion_app]] — [![Badge](old)]\n"
                + "- [[projects/unrelated_proj/unrelated_proj|unrelated_proj]] — Keep untouched summary.\n",
                encoding="utf-8",
                newline="\n",
            )

            (plans_dir / "scheduler-sharding.md").write_text(
                "---\ntitle: \"Partitioned Scheduler Sharding\"\nstatus: ready-for-dev\n"
                "slug: scheduler-sharding\ncreated_at: 2026-12-01\n---\n\n## TL;DR\n"
                "Partition job queues by tenant hash to eliminate lock contention.\n"
                "Verdict: PASS on synthetic bench.\nScore: 100 / 100\n\n"
                "### AD-1 — Consistent Hash Ring\n- **Rule**: Route tenant jobs via 256-vnode ring.\n"
                "- **Note**: \"pass_rate\": 1.0\n",
                encoding="utf-8",
            )
            (plans_dir / "legacy-retry-fix.md").write_text(
                "\ufeff# Implementation Plan: Exponential Retry Backoff\n\n"
                "> **Goal:** Replace fixed 1s sleep with jittered exponential backoff up to 60s.\n",
                encoding="utf-8",
            )
            (plans_dir / "deferred-work.md").write_text("# Deferred Work Ledger\nPending items.\n", encoding="utf-8")
            (plans_dir / "_internal_note.md").write_text("# Internal Note\nShould skip.\n", encoding="utf-8")
            (plans_dir / "draft-idea.md").write_text(
                "---\ntitle: \"Unapproved Draft Idea\"\nstatus: draft\nslug: draft-idea\n---\n\n## TL;DR\nSkip.\n",
                encoding="utf-8",
            )
            (plans_dir / "draft-only-plan.md").write_text(
                "---\ntitle: \"Draft Plan Only\"\nstatus: draft-plan-only\nslug: draft-only-plan\n---\n\n## TL;DR\nSkip.\n",
                encoding="utf-8",
            )
            (plans_dir / "rejected-plan.md").write_text(
                "---\ntitle: \"Rejected Approach\"\nstatus: rejected\nslug: rejected-plan\n---\n\n## TL;DR\nSkip.\n",
                encoding="utf-8",
            )

            memory_manager.index_project(proj_dir, vault_dir=vault_dir)
            home_after = home_f.read_text(encoding="utf-8")
            self.assertIn("Distributed workflow scheduler", home_after)
            self.assertNotIn("[![Badge](old)]", home_after)
            self.assertIn("Keep untouched summary.", home_after)

            ledger_txt = (proj_vault / "Decision Ledger.md").read_text(encoding="utf-8")
            self.assertIn("Manual ADR-000 Database Selection", ledger_txt)
            self.assertIn("Selected PostgreSQL 16 with WAL archiving", ledger_txt)
            self.assertIn("<!-- plan-slug: scheduler-sharding -->", ledger_txt)
            self.assertIn("<!-- plan-slug: legacy-retry-fix -->", ledger_txt)
            self.assertIn("Exponential Retry Backoff", ledger_txt)
            for skipped_marker in ("Deferred Work Ledger", "Internal Note", "Unapproved Draft Idea", "Draft Plan Only", "Rejected Approach"):
                self.assertNotIn(skipped_marker, ledger_txt)

            memory_manager.assert_no_grader_verdicts(proj_vault / "Decision Ledger.md")

            res2 = memory_manager.sync_plan_decisions(proj_dir, vault_dir=vault_dir)
            self.assertEqual(res2.get("added"), 0)
            self.assertEqual(res2.get("updated"), 0)
            ledger_txt2 = (proj_vault / "Decision Ledger.md").read_text(encoding="utf-8")
            self.assertEqual(ledger_txt2.count("<!-- plan-slug: scheduler-sharding -->"), 1)
            self.assertEqual(ledger_txt2.count("<!-- plan-slug: legacy-retry-fix -->"), 1)

            p_cli = subprocess.run(
                [
                    sys.executable, str(CANONICAL_MM), "--sync-plan-decisions",
                    "--project-path", str(proj_dir), "--vault-dir", str(vault_dir),
                ],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(p_cli.returncode, 0, p_cli.stderr)
            self.assertEqual(json.loads(p_cli.stdout).get("added"), 0)

    def test_m4_tight_budget_malformed_edges_and_v2_cache_invalidation(self):
        """M4: Empty .asw/plans, binary-ish README, --max-tokens 1200 (4800B), and v2: cache key invalidation."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            vault_dir = tmp_path / "AgentMemory"
            proj_dir = tmp_path / "edge_proj"
            (proj_dir / ".asw" / "plans").mkdir(parents=True)
            (proj_dir / "README.md").write_bytes(b"\x00\x01\x02\xff\xfe\x00\x07\x08")

            memory_manager.init_vault(vault_dir=vault_dir)
            idx_res = memory_manager.index_project(proj_dir, vault_dir=vault_dir)
            self.assertEqual(idx_res["project"], "edge_proj")
            overview_txt = (vault_dir / "projects" / "edge_proj" / "edge_proj.md").read_text(encoding="utf-8")
            self.assertIn("No README summary extracted.", overview_txt)

            _seed_bloated_global_prefs(vault_dir, count=140)
            memory_manager.update_project_note(
                vault_dir=vault_dir, project="edge_proj", section="decision",
                title="ADR-999 Critical Tight Budget ADR",
                content="Always keep checkpoint snapshots atomic.",
            )

            cache_dir = vault_dir / ".asw" / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = cache_dir / "recall_cache.json"
            cache_file.write_text(json.dumps({"edge_proj:code:None:5:False:1200::deadbeef": "STALE_PRE_V2_OUTPUT"}), encoding="utf-8")

            v2_key = memory_manager._build_recall_cache_key("edge_proj", "code", None, 5, False, 1200, None, "deadbeef")
            self.assertTrue(v2_key.startswith("v2:"))

            recalled = memory_manager.recall_context(
                vault_dir=vault_dir, project_path=proj_dir, task_type="code",
                max_tokens=1200, session_cache=True,
            )
            self.assertLessEqual(len(recalled.encode("utf-8")), 4800)
            self.assertNotEqual(recalled, "STALE_PRE_V2_OUTPUT")
            self.assertIn("edge_proj", recalled)
            self.assertIn("ADR-999 Critical Tight Budget ADR", recalled)
            persisted = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertTrue(any(k.startswith("v2:") for k in persisted.keys()))


class TestMemoryQualityAntiRegressionGuardrails(unittest.TestCase):
    """Durable anti-regression guardrails protecting detail retention & extraction across harness updates."""

    def test_detail_fidelity_round_trip_under_20kb_global_prefs_and_reindexing(self):
        """Concrete custom notes, manual ADRs, AD-1/AD-2 numbers, and lessons survive repeated re-indexing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            vault_dir = tmp_path / "AgentMemory"
            proj_dir = tmp_path / "forge_kernel"
            (proj_dir / "engine").mkdir(parents=True)
            (proj_dir / ".asw" / "plans").mkdir(parents=True)
            (proj_dir / "engine" / "kv_pack.py").write_text("SLOT_CAP = 16384\n", encoding="utf-8")
            (proj_dir / "README.md").write_text(
                "# Forge Kernel\n\n[![CI](https://img.shields.io/badge/ci-ok-green)](x)\n\n"
                "Compresses 16384-slot KV tensors by 33.82x with 0.125s seam fade recovery.\n",
                encoding="utf-8",
            )
            (proj_dir / ".asw" / "plans" / "kv-compress.md").write_text(
                "---\ntitle: \"KV Tensor Compression Contract\"\nstatus: ready-for-dev\n"
                "slug: kv-compress\ncreated_at: 2026-12-20\n---\n\n## TL;DR\n"
                "Enforce 33.82x compression ratio with 0.125s boundary fades.\n\n"
                "### AD-1 — Exact Frame Alignment\n- **Rule**: Pin seam_fade_sec=0.125 across 16384-slot chunks.\n"
                "### AD-2 — Atomic Snapshot Swap\n- **Rule**: Replace manifest via os.replace after CRC32C verify.\n",
                encoding="utf-8",
            )

            memory_manager.init_vault(vault_dir=vault_dir)
            coding_f = _seed_bloated_global_prefs(vault_dir, count=190)
            self.assertGreater(len(coding_f.read_bytes()), 20000)

            memory_manager.index_project(proj_dir, vault_dir=vault_dir)
            overview_f = vault_dir / "projects" / "forge_kernel" / "forge_kernel.md"
            overview_f.write_text(
                overview_f.read_text(encoding="utf-8") + "- Custom Invariant: P99_LATENCY_BUDGET_MS=14.5\n",
                encoding="utf-8",
                newline="\n",
            )
            memory_manager.update_project_note(
                vault_dir=vault_dir, project="forge_kernel", section="decision",
                title="Manual ADR-777 Lock-Free Ring",
                content="Keep WAL segment size fixed at 67108864 bytes.",
            )
            memory_manager.record_lesson(
                vault_dir=vault_dir,
                cue="When compacting forge_kernel 16384-slot KV tensors",
                mistake="Truncated trailing CRC32C footer bytes",
                rule="Always preserve 4-byte CRC32C footer on forge_kernel slot compaction",
                project="forge_kernel",
            )

            # Re-index twice to ensure zero loss of custom notes, manual ADRs, or synced plans
            memory_manager.index_project(proj_dir, vault_dir=vault_dir)
            memory_manager.index_project(proj_dir, vault_dir=vault_dir)

            p_cli = subprocess.run(
                [
                    sys.executable, str(CANONICAL_MM), "--recall",
                    "--project-path", str(proj_dir), "--task-type", "code", "--vault-dir", str(vault_dir),
                ],
                capture_output=True, text=True, check=True, timeout=20,
            )
            out = p_cli.stdout
            self.assertLess(len(out.encode("utf-8")), 10000)
            for token in (
                "33.82x",
                "P99_LATENCY_BUDGET_MS=14.5",
                "Manual ADR-777 Lock-Free Ring",
                "seam_fade_sec=0.125",
                "Always preserve 4-byte CRC32C footer",
                "engine/kv_pack.py",
            ):
                self.assertIn(token, out, f"Lost critical detail token {token!r} after re-indexing")

    def test_budget_floor_ratchet_and_cross_project_isolation(self):
        """Tier-1 stays before global prefs across tight budgets (1200/1500/2450) with zero cross-project Tier-1 leak."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            vault_dir = tmp_path / "AgentMemory"
            proj_alpha = tmp_path / "alpha_vault"
            proj_beta = tmp_path / "beta_runtime"
            proj_alpha.mkdir()
            proj_beta.mkdir()
            (proj_alpha / "README.md").write_text("# Alpha\n\nAlphaSecretOverviewMarker.\n", encoding="utf-8")
            (proj_beta / "README.md").write_text("# Beta\n\nBetaPrimaryOverviewMarker.\n", encoding="utf-8")

            memory_manager.init_vault(vault_dir=vault_dir)
            _seed_bloated_global_prefs(vault_dir, count=150)
            memory_manager.index_project(proj_alpha, vault_dir=vault_dir)
            memory_manager.index_project(proj_beta, vault_dir=vault_dir)
            memory_manager.update_project_note(
                vault_dir=vault_dir, project="alpha_vault", section="decision",
                title="ADR-ALPHA-ONLY", content="AlphaPrivateDecisionToken should never appear in beta Tier 1.",
            )
            memory_manager.update_project_note(
                vault_dir=vault_dir, project="beta_runtime", section="decision",
                title="ADR-BETA-PRIMARY", content="BetaRequiredDecisionToken must survive tight budgets.",
            )
            memory_manager.record_lesson(
                vault_dir=vault_dir,
                cue="When initializing beta_runtime worker pools",
                mistake="Allocated unbounded threads",
                rule="Cap beta_runtime pool workers at 8",
                project="beta_runtime",
            )

            for tok_budget in (1200, 1500, 2450):
                recalled = memory_manager.recall_context(
                    vault_dir=vault_dir, project_path=proj_beta, task_type="code", max_tokens=tok_budget,
                )
                byte_len = len(recalled.encode("utf-8"))
                self.assertLessEqual(byte_len, min(tok_budget * 4, 9800))
                self.assertLess(byte_len, 10000)
                self.assertIn("BetaPrimaryOverviewMarker", recalled)
                self.assertIn("BetaRequiredDecisionToken", recalled)
                self.assertIn("Cap beta_runtime pool workers at 8", recalled)
                self.assertNotIn("AlphaSecretOverviewMarker", recalled)
                self.assertNotIn("AlphaPrivateDecisionToken", recalled)
                self.assertLess(
                    recalled.index("BetaRequiredDecisionToken"),
                    recalled.index("Coding & Architecture Preferences"),
                )

    def test_v2_cache_invalidation_on_project_note_edits(self):
        """Editing Decision Ledger.md, Project Lessons.md, or <project>.md immediately invalidates v2: recall cache."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            vault_dir = tmp_path / "AgentMemory"
            proj_dir = tmp_path / "cache_fresh_proj"
            proj_dir.mkdir()
            (proj_dir / "README.md").write_text("# CacheFresh\n\nInitial overview summary.\n", encoding="utf-8")

            memory_manager.init_vault(vault_dir=vault_dir)
            memory_manager.index_project(proj_dir, vault_dir=vault_dir)

            r0 = memory_manager.recall_context(
                vault_dir=vault_dir, project_path=proj_dir, task_type="code", session_cache=True,
            )
            self.assertIn("Initial overview summary.", r0)

            memory_manager.update_project_note(
                vault_dir=vault_dir, project="cache_fresh_proj", section="decision",
                title="ADR-LIVE-1", content="CacheBustDecisionTokenV1",
            )
            r1 = memory_manager.recall_context(
                vault_dir=vault_dir, project_path=proj_dir, task_type="code", session_cache=True,
            )
            self.assertIn("CacheBustDecisionTokenV1", r1)

            memory_manager.record_lesson(
                vault_dir=vault_dir,
                cue="When refreshing cache_fresh_proj worker leases",
                mistake="Skipped lease jitter",
                rule="Enforce CacheBustLessonTokenV2 on lease renewal",
                project="cache_fresh_proj",
            )
            r2 = memory_manager.recall_context(
                vault_dir=vault_dir, project_path=proj_dir, task_type="code", session_cache=True,
            )
            self.assertIn("CacheBustLessonTokenV2", r2)

            overview_f = vault_dir / "projects" / "cache_fresh_proj" / "cache_fresh_proj.md"
            overview_f.write_text(
                overview_f.read_text(encoding="utf-8") + "\n- CacheBustOverviewTokenV3\n",
                encoding="utf-8",
                newline="\n",
            )
            r3 = memory_manager.recall_context(
                vault_dir=vault_dir, project_path=proj_dir, task_type="code", session_cache=True,
            )
            self.assertIn("CacheBustOverviewTokenV3", r3)

    def test_canonical_and_repo_copy_sha256_parity(self):
        """Canonical core_framework/scripts/memory_manager.py and .antigravity/scripts/memory_manager.py stay identical."""
        self.assertTrue(CANONICAL_MM.is_file())
        self.assertTrue(REPO_COPY_MM.is_file())
        h_canon = hashlib.sha256(CANONICAL_MM.read_bytes()).hexdigest()
        h_repo = hashlib.sha256(REPO_COPY_MM.read_bytes()).hexdigest()
        self.assertEqual(h_canon, h_repo, "Canonical memory_manager.py and .antigravity copy have drifted!")


if __name__ == "__main__":
    unittest.main()
