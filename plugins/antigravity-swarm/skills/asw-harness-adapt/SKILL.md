---
name: asw-harness-adapt
description: Executes Harness2 recursive Propose-Probe-Compose-Select-Reflect adaptation sweeps.
---

# ASW Harness² Adaptation Engine

## Purpose
Execute Harness² recursive self-improvement sweeps across Antigravity and Claude Code agent architectures. Coordinate the Quad-Model Cross-Family Cognitive Architecture, run closed-loop adaptation sweeps (`Propose -> Probe -> Compose -> Select -> Reflect`), persist cross-sweep Self-Improvement Memory (`SIMStore`), and sync verified transferable lessons into the Obsidian Knowledge Vault without grader verdict leakage.

## Quad-Model Cognitive Routing Matrix
Every Harness² adaptation cycle enforces strict cross-family cognitive separation of duties:

| Tier | Role | Assigned Model | Substrate / Channel |
|---|---|---|---|
| **Tier 1A** | Proposer & Synthesizer | **`Gemini 4 Carbon (High)`** (`Model="pro"`) | `antigravity/gemini-4-carbon` |
| **Tier 1B** | Blind Candidate Selector & Reflector | **`Claude Opus 5.5`** (Native Antigravity) | `antigravity_opus/claude-opus-5-5` |
| **Tier 1C** | Reviewer, Auditor & Remaining Tasks | **`Gemini 4 Neon (High)`** (`Model="pro"`) | `antigravity/gemini-4-neon` |
| **Tier 2** | Bounded Probe Executor & Test Runner | **`Gemini 4 Helium (High)`** (`Model="flash"`) | `opencode` / `antigravity` executor |

### Cognitive Separation Invariant
The primary proposer (`Gemini 4 Carbon High`) MUST NEVER grade or select its own candidate proposals. Blind selection is owned by `Claude Opus 5.5` evaluating anonymized deliverables and trajectories to prevent self-confirmation bias.

## 5-Phase Adaptation Lifecycle
1. **Propose (Tier 1A - Gemini 4 Carbon High)**:
   - Proposes candidate harness mutations across three invariant-preserving vectors:
     - `INV`: Invariant-hardening adaptations (governance rules, budget tripwires, shell safety).
     - `DOM`: Domain-specialized skill prompts and toolchains.
     - `COMPOSE`: Harmonized multi-component merges.
2. **Probe (Tier 2 - Gemini 4 Helium High)**:
   - Rolls out candidate harnesses in isolated ephemeral workspaces/worktrees.
   - Captures full observable trajectories and deliverables.
3. **Compose (Tier 1A - Gemini 4 Carbon High)**:
   - Performs cross-candidate pairwise and multi-way synthesis on promising candidates.
4. **Select (Tier 1B - Claude Opus 5.5)**:
   - Evaluates anonymized candidate deliverables and trajectories against task requirements.
   - Selects winning configuration (`<why>...</why>`) and records choice.
5. **Reflect (Tier 1A + 1B)**:
   - Generates transferable lesson (`cue`, `lesson`, `evidence`, `confidence`) stored in `EXPERIENCE.md`.
   - Tripwire validation ensures zero grader verdict leaks (`assert_no_grader_verdicts`).

## Continual RSI & Budgeted `TOON-SIM` Memory
- **Persistent Root-Cause Ledger (`SIMStore`)**: Groups both accepted AND rejected mutations by canonical root-cause (`aliases`), tracking pre-registered `predicted` targets vs `fixed`/`missed` outcomes across sweeps (`--sim-path`, `--carry-sim-from`) so rejected dead-ends are never repeated.
- **Coupling-Scope Transfer Guard (`--model-family`)**: Tags entries as `structural_invariant` (transfers across models) vs `policy_coupled` (scoped to `model_family`; flags `needs_recalibration=True` and excludes stale model hacks on cross-model shifts such as `claude-opus-5-5 -> gemini-4-helium-low / local`).
- **Budgeted `BM25 + TOON` Retrieval (`<= 1,200` tokens)**: Projects top-$K$ relevant `SIM` entries into `context/sim/SIM_VIEW.toon` (`opt_tokens = 0.0`) exclusively for `Proposer`/`Selector` turns, keeping `context/harness/` and idle `/asw` turns at `0` extra tokens.
- **`RRSI` Simplicity Pruner**: `evaluate_rrsi_simplicity_gate()` rejects candidate trees that grow `always_on` bytes or `ast_metrics_bridge` `CCN` without fixing `>= 1` predicted failure, logging rejections to `SIMStore`.

## Continual Experience Sync to Obsidian Knowledge Vault
Continual adaptation knowledge is synchronized into persistent long-term memory with `ACE` root-cause delta merging:
- **Path-Independent Resolution**: The Obsidian Vault root is dynamically discovered via `resolve_obsidian_vault()` honoring `OBSIDIAN_VAULT_PATH` or defaulting to `Path.home() / "Documents" / "AgentMemory"`. Hardcoded user paths are strictly prohibited.
- **Target Note**: `<vault>/projects/<project>/experiences/<domain>.md` (and `<vault>/lessons/Engineering Lessons and Anti-Patterns.md` via `ACE` delta curation within `< 10 KB` recall).
- **Tripwire Gate**: Sync refuses any file that contains raw grader verdicts (`Score:`, `Verdict: PASS/FAIL`, `test_pass_rate`).

## Canonical Tooling & Scripts
- Adaptation CLI with SIM Carry-Over & Model-Family Provenance:
  ```bash
  python .antigravity/scripts/run_harness_adapt.py --demo --project <project> --output <dir> --sim-path <sim.json> --carry-sim-from <prev_sim.json> --model-family <model> --sync-obsidian
  ```
- Paired 4-Arm CRSI Benchmark CLI:
  ```bash
  python .antigravity/scripts/run_harness_adapt.py --benchmark-crsi --output docs/crsi-sim-benchmark.json
  ```
- Standalone Experience & SIM Sync CLI:
  ```bash
  python .antigravity/scripts/sync_harness_experience.py --library <library_dir> --sim-path <sim.json> --model-family <model> --project <project>
  ```
- Biweekly SOTA Research Scout (14-Day Human-Gated Proposal Loop):
  ```bash
  python .antigravity/scripts/rsi_research_scout.py --run-if-due --interval-days 14 --max-papers 5 --json
  ```

## 4-Loop Closed-Loop Skill & Meta-Skill Evolution (`skill_loop_engine.py`)
Compose closed-loop skill maintenance atop `decision_router.py` and `token_economizer.py::fold_transcript` while keeping `PROTECTED_CORE_FILES` immutable and `routine_llm_calls == 0`:
- **Loop A (`GuardedDecisionGraph`):** Content-addressed (`SHA-256`) decision nodes (`pre_review_gate`, `selective_skill_retrieve`) with `0` LLM calls; drift or guard failure returns `RETURN_TO_REASONING_MODEL`.
- **Loop B (`collect_post_run_telemetry`):** Executed inside `fold_transcript` (`ASW_SKILL_LOOP_ENABLED`), extracting sanitized `RunTelemetryRecord` (`skills_loaded`/`used`/`ignored`, `Branch2Skill` retry-repair pairs, secret/injection firewall) and gating `<= 500`-token reflection to failures/regressions/corrections under `5%` overhead.
- **Loop C (`SkillEvolutionStore`):** 15-field sidecar registry (`skill_registry.json`), 10 canonical root-cause classes, 9 atomic snapshot-backed operations (`CREATE..ROLLBACK`), Jaccard dedup, rejected-patch memory, hash-chained `audit_log.jsonl`, and automatic rollback on regression.
- **Loop D (`MetaSkillRegistry` & `GEPA`):** 9 versioned meta-skills evaluated every `25` runs using `NetSavings`/`ExpectedROI`, `< 5%` rolling overhead guard, and 8-objective Pareto selection (`<= 1` low-risk auto-promotion/cycle; high-risk staged):
  ```bash
  python .antigravity/scripts/skill_loop_engine.py --status
  ```
