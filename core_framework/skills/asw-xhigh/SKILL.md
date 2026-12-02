---
name: asw-xhigh
description: Legacy full-High/xhigh escape hatch locking C3_FRONTIER, Carbon High, and Opus 5.5 on any task.
---

# Antigravity Swarm Legacy Full-High / xhigh Escape Hatch (`/asw-xhigh`)

Use `/asw-xhigh` (or `asw-xhigh`, `/asw_xhigh`, `asw_xhigh`, `swarmwork-xhigh`, `swarmwork_xhigh`, `asw xhigh`, `--xhigh`) whenever you want to bypass adaptive 4-profile effort routing (`C0_NANO..C3_FRONTIER`) and lock the legacy static all-High/xhigh Quad-Model Swarm on every prompt—even simple edits or documentation tweaks.

## Behavior Lock

1. **Forced Profile & Effort:** Locks `profile="C3_FRONTIER"`, `topology="full_quad_frontier"`, `effort_level="xhigh"` (`--effort xhigh`), `adaptive_bypassed=True`, and `override_reason="asw_xhigh_legacy_full_high"`.
2. **Hook Signal:** `asw-hook.mjs` detects `XHIGH` on both `/asw-xhigh` and `/asw_xhigh` and emits `ASW LOOP MODE ENABLED!` alongside `FULL-HIGH/XHIGH LOCKED (asw_xhigh)` and full Quad-Model escalation (`Gemini 4 Carbon (High)` planner, `Gemini 4 Hydrogen (High)` executor, `Gemini 4 Neon (High) + Claude Opus 5.5` opposition review).
3. **Standard `/asw` vs. `/asw-xhigh`:** Standard `/asw` uses automatic difficulty-aware 4-profile routing (`C0_NANO..C3_FRONTIER`) with 5-trigger upward Safety Cascade. Use `/asw-xhigh` (or `asw_xhigh`) for one-command max-rigor execution, or set `ASW_ADAPTIVE_EFFORT_ENABLED=0` / `"adaptive_effort_enabled": false` in `decision_config.json` to disable adaptive routing globally.
4. **3-Layer & BMAD Gates:** Enforces `<frozen-after-approval>`, `## Code Map`, RED-to-GREEN TDD, `STING` mutation gate (`>= 0.75`), Floor Guard, and Layer 3 Real-Surface QA.
