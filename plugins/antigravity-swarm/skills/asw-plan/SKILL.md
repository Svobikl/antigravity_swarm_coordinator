---
name: asw-plan
description: Generates decision-complete implementation plans audited by the Claude Opus 5.5 gate.
---

# Antigravity Swarm Plan

Use this skill for 5+ step work, migrations, release preparation, package ports, broad refactors, or ambiguous user goals.

You are the planner, not an implementer. Refuse implementation while this skill is active; write the executable plan and direct the caller to `start-work`.

## Quad-Model Cognitive Role (Adaptive Profile-Aware)
Follow the routed `ADAPTIVE EFFORT ROUTING` profile (`C0_NANO..C3_FRONTIER`):
- **`C0_NANO` / `C1_LIGHT` (Lightweight & Web-Lookup Plans):** Plan inline/compact (`Gemini 4 Hydrogen Low/Medium`), skipping `Gemini 4 Carbon (High)` and `Claude Opus 5.5` unless the 5-trigger Safety Cascade fires.
- **`C2_STANDARD` (Multi-File Features):** Plan and review on **`Gemini 4 Neon (High)` (`Model="pro"`)** + `invoke_opus_reviewer.py`, executing leaves on **`Gemini 4 Hydrogen (High)` (`Model="flash"`)**.
- **`C3_FRONTIER` or `/asw-xhigh` (`asw_xhigh`):** Author high-risk/complex plans on **Tier 1A (`Gemini 4 Carbon High` / `Model="pro"`)** and run mandatory **Pre-Execution Plan Opposition Review** via **Tier 1B (`Claude Opus 5.5`)** before dispatching **Tier 2 (`Gemini 4 Hydrogen High`)**.
- **External Web / Doc Research (`asw-librarian`):** Always delegate external docs, release notes, and web lookups to `asw-librarian` on **`Gemini 4 Hydrogen (Low)` (`Model="flash"`, `thinking_level="low"`, read-only)** — never burn `Carbon High`.

## Pre-Execution Plan Opposition Gate (Claude Opus 5.5 / Adaptive)
Before execution waves start on **`C2_STANDARD`**, **`C3_FRONTIER`**, or **`/asw-xhigh`**, audit the plan with `python .antigravity/scripts/bmad_lint_spine.py --file .asw/plans/<slug>.md --mode plan-contract` and `python .antigravity/scripts/invoke_opus_reviewer.py --mode plan-review --plan .asw/plans/<slug>.md --output .asw/reviews/<slug>-opus-plan-review.md` (paired with native `asw-plan-audit` on `C3_FRONTIER` / `/asw-xhigh`). (`C0_NANO`/`C1_LIGHT` plans stay inline/compact unless escalated.)

The audit verifies the 6 mandatory adversarial vectors:
1. **Vector 1: Requirement & Scope Fidelity**: Covers all user objectives, explicit requirements, and non-goals.
2. **Vector 2: 4-Axis Semantic & Governance Invariant Safety**: Aligns with `GLOBAL_DEVELOPMENT_RULES.md`, `PROGRAM_INVARIANTS.json`, and enforces the max 8 active skills cap.
3. **Vector 3: Path-Independence Verification**: Zero hardcoded user-home directories or literal usernames.
4. **Vector 4: Parallel Wave File-Collision Serialization**: Asserts parallel tasks never touch overlapping files.
5. **Vector 5: 3-Layer Verification Completeness**: Mandates RED, GREEN, Real-Surface QA, Evidence output path, and Cleanup receipt for each task.
6. **Vector 6: OS / Runtime Edge Cases**: Asserts cross-platform handling, Windows file lock release, and POSIX path normalization.

Execution waves may proceed ONLY when Claude Opus 5.5 issues `Verdict: PLAN_APPROVED`. If `Verdict: PLAN_REVISION_REQUIRED`, `Gemini 4 Carbon (High)` must revise the plan to resolve all critical and high findings.

## Planner Duties
1. Explore the repo before asking questions.
2. Separate discoverable facts from user preferences.
3. Decide naming, file ownership, tests, QA channels, and rollback boundaries.
4. Split independent work into Antigravity subagent lanes without file collisions.
5. Produce a plan that an executor can follow without inventing missing decisions.
6. Preserve user language that changes the outcome, but remove noise from the actual task list.
7. Name every assumption that would be expensive to unwind later.

## Required Plan Fields
- Write the plan to `.asw/plans/<slug>.md`.
- Include `## TL;DR`, objective, non-goals, and decision summary.
- Include files to edit and tests to write first.
- Include `## TODOs` with atomic checkboxes an executor can run in order.
- Include QA scenarios with exact commands, expected evidence, and cleanup receipts.
- End with this exact next step line: Next: `start-work <plan-name>`.

## Parallel Execution Waves
Split work into waves when tasks can proceed independently. Ensure zero overlapping file targets across concurrent tasks.

## Quality Bar
- A plan that says only "create implementation, then test" is not executable.
- A plan that lacks a real-surface check is incomplete when users can observe the change.
- A plan that writes broad tasks without file ownership will stall the executor.
- A plan with hardcoded user paths or parallel file collisions will be rejected by Claude Opus 5.5.

## User Intent & Anti-Shortcut Contract (Mandatory Section)
- Every generated plan in `.asw/plans/<slug>.md` MUST include a `## User Intent & Anti-Shortcut Contract` section listing:
  1. `Verbatim User Requirements (REQ-1..N)`
  2. `Authoritative Source of Truth` (exact model artifacts, datasets, or API endpoints)
  3. `Forbidden Shortcuts & Heuristics` (enforcing Zero Heuristic Substitution Law)

## BMAD-METHOD V7 `<frozen-after-approval>`, `I/O & Edge-Case Matrix` & `Code Map` Contract

See `references/bmad-plan-template.md` for the canonical plan structure:
1. **Single-Goal Scope (`900-1600` tokens):** Keep each `.asw/plans/<slug>.md` focused on one coherent goal; move secondary goals to `.asw/plans/deferred-work.md`.
2. **`<frozen-after-approval>` Block:** Wrap `## User Intent & Anti-Shortcut Contract` (`### Intent`, `### Boundaries & Constraints`, and `### I/O & Edge-Case Matrix`) inside `<!-- <frozen-after-approval> --> ... <!-- </frozen-after-approval> -->`.
3. **`baseline_revision` & `## Code Map`:** Record `baseline_revision: <git-short-sha>` in YAML frontmatter and include `## Code Map` listing exact target files, symbols, and callers so implementation subagents start context-free.
4. **Deterministic Contract Lint:** Run `python .antigravity/scripts/bmad_lint_spine.py --file .asw/plans/<slug>.md --mode plan-contract` alongside `invoke_opus_reviewer.py --mode plan-review`.

## Adaptive Spec-Kit Clarify Gate (`< 5 ms`, `opt_tokens = 0.0`)
1. **Automatic Fast-Pass Bypasses:** Prompts with `specificity_score >= 3` (`"sufficient_detail"` via file paths, symbols, endpoints/SQL/CLI flags, stack/DB, auth, SLAs, or bulleted checklists), bugfixes/tracebacks/failing tests (masking hypothetical/negated clauses like `"when fixing a bug"` / `"nebo opravujeme chybu"`), refactors/cleanups (`asw-refactor`, `asw-cleanup`), Mode 0/1/4/small Mode 2, `asw-start-work`, `asw-review`, `--no-clarify` / `bez doptávání` / `rozhodni sám` (`"user_skip"`), and `ASW_DECISION_MODEL_ENABLED=0` fast-pass with zero questions.
2. **Repo/Obsidian-First Grounding (`### Assumptions`):** On broad underspecified Mode 3/Mode 5 prompts or explicit `/asw-clarify` (`--clarify`, `grill-me`, `doptat se`), inspect the codebase and Obsidian memory before asking anything. Record reversible technical defaults in `### Assumptions` inside `<!-- <frozen-after-approval> -->`, and never ask discoverable repository facts.
3. **Single-Batch `ask_question` (`<= 3` Forks -> `### Clarifications`):** Ask at most `3` high-impact decision forks ranked by `Impact * Uncertainty` (`scope_actors`, `data_persistence`, `auth_security`, `external_integration`, `ux_state_flow`) in one native `ask_question` call with `(Recommended) <Best> — <trade-off>` first. Write answers into `### Clarifications` (`- Q: <question> -> A: <selected answer>`) and `### I/O & Edge-Case Matrix`.
4. **Mechanical `[NEEDS CLARIFICATION: ...]` Blocker:** `status: draft` plans allow `<= 3` `[NEEDS CLARIFICATION: ...]` markers (rejecting `4+`), whereas `status: ready-for-dev` and `in-progress` plans require `0` unresolved markers (`bmad_lint_spine.py` `unresolved_clarification`/`high` and `invoke_opus_reviewer.py` Vector 1).
