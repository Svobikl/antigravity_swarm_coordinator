#!/usr/bin/env node

import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { homedir } from "node:os";
import { join, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { redactSecrets, safeMode } from "./asw-redact.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const SYNTHETIC_MODE_RE = /ASW\s+(?:[A-Z0-9_-]+\s+MODE|CONSULTATION\s*\/\s*MODE\s+1)\s+ENABLED!|ASW\s+SPEC-KIT\s+CLARIFY\s+GATE|ASW\s+REFERENCE-PRODUCT\s+RECON\s+GATE|ADAPTIVE\s+EFFORT\s+ROUTING\s+\(Profile:/i;

function pythonBin() {
  return process.platform === "win32" ? "python" : "python3";
}

function resolveWorkspaceDir(payload) {
  const candidates = [
    payload?.cwd,
    Array.isArray(payload?.workspacePaths) ? payload.workspacePaths[0] : undefined,
    Array.isArray(payload?.workspaceUris) ? payload.workspaceUris[0] : undefined,
  ];
  for (const raw of candidates) {
    if (typeof raw === "string" && raw.trim()) {
      try {
        if (raw.startsWith("file://")) {
          return fileURLToPath(raw);
        }
        return raw.trim();
      } catch {
        // continue
      }
    }
  }
  return process.cwd();
}

function isTokenEconomizerEnabled(repoDir) {
  const envVal = process.env.ASW_TOKEN_ECONOMIZER_ENABLED;
  if (envVal !== undefined) {
    const s = String(envVal).trim().toLowerCase();
    if (s === "0" || s === "false" || s === "no" || s === "off") return false;
    if (s === "1" || s === "true" || s === "yes" || s === "on") return true;
  }
  const configPaths = [
    repoDir ? join(repoDir, ".antigravity", "decision_config.json") : "",
    join(process.cwd(), ".antigravity", "decision_config.json"),
    join(homedir(), ".gemini", "decision_config.json"),
    join(homedir(), ".gemini", ".antigravity", "decision_config.json"),
  ].filter(Boolean);
  for (const cp of configPaths) {
    if (existsSync(cp)) {
      try {
        const parsed = JSON.parse(readFileSync(cp, "utf8"));
        if (typeof parsed?.token_economizer_enabled === "boolean") {
          return parsed.token_economizer_enabled;
        }
      } catch {
        // continue
      }
    }
  }
  return true;
}

function scriptCapabilityRank(filePath, fileSize, capabilityMarkers = []) {
  const markers = Array.isArray(capabilityMarkers)
    ? capabilityMarkers.filter(Boolean)
    : capabilityMarkers
      ? [String(capabilityMarkers)]
      : [];
  if (markers.length === 0) return 2;
  const topRank = markers.length + 1;
  if (!Number.isFinite(fileSize) || fileSize < 8192) {
    return topRank;
  }
  try {
    const content = readFileSync(filePath, "utf8");
    for (let i = markers.length - 1; i >= 0; i -= 1) {
      if (content.includes(markers[i])) {
        return i + 2;
      }
    }
    return 1;
  } catch {
    return 1;
  }
}

function pickFreshestCandidate(candidates, capabilityMarkers = []) {
  let bestPath = null;
  let bestCap = -1;
  let bestMtimeMs = -1;
  for (const c of candidates) {
    if (!c || !existsSync(c)) continue;
    try {
      const st = statSync(c);
      const mtimeMs = Number.isFinite(st?.mtimeMs) ? st.mtimeMs : 0;
      const capRank = scriptCapabilityRank(c, st?.size, capabilityMarkers);
      if (bestPath === null || capRank > bestCap || (capRank === bestCap && mtimeMs > bestMtimeMs)) {
        bestPath = c;
        bestCap = capRank;
        bestMtimeMs = mtimeMs;
      }
    } catch {
      if (bestPath === null) {
        bestPath = c;
        bestCap = 0;
        bestMtimeMs = 0;
      }
    }
  }
  return bestPath;
}

function resolveTokenEconomizer(repoDir) {
  const candidates = [
    repoDir ? join(repoDir, ".antigravity", "scripts", "token_economizer.py") : "",
    repoDir ? join(repoDir, "core_framework", "scripts", "token_economizer.py") : "",
    join(__dirname, "..", "..", "..", "core_framework", "scripts", "token_economizer.py"),
    join(__dirname, "..", "..", "..", ".antigravity", "scripts", "token_economizer.py"),
    join(process.cwd(), ".antigravity", "scripts", "token_economizer.py"),
    join(process.cwd(), "core_framework", "scripts", "token_economizer.py"),
    join(homedir(), ".gemini", "scripts", "token_economizer.py"),
    join(homedir(), ".gemini", ".antigravity", "scripts", "token_economizer.py"),
  ].filter(Boolean);
  return pickFreshestCandidate(candidates);
}

function isSessionStartEvent(payload) {
  const idx = process.argv.indexOf("--event");
  const argEvent = idx >= 0 ? String(process.argv[idx + 1] ?? "") : "";
  const ev = argEvent || String(payload?.hookEventName ?? payload?.event ?? "");
  return ev.trim().toLowerCase() === "sessionstart";
}

function querySessionStartEnvFacts(repoDir) {
  if (!isTokenEconomizerEnabled(repoDir)) return "";
  const tePath = resolveTokenEconomizer(repoDir);
  if (!tePath) return "";
  try {
    const res = spawnSync(
      pythonBin(),
      [tePath, "--session-start", "--repo", repoDir, "--json"],
      { timeout: 1500, encoding: "utf8" }
    );
    if (res.status === 0 && res.stdout) {
      const parsed = JSON.parse(res.stdout);
      if (parsed?.enabled === false || parsed?.status === "disabled") return "";
      const rendered = String(parsed?.systemMessage ?? parsed?.rendered ?? "").trim();
      return rendered;
    }
  } catch {
    return "";
  }
  return "";
}

function queryTurnGuardNudge(transcriptPath, repoDir) {
  if (!isTokenEconomizerEnabled(repoDir)) return "";
  if (typeof transcriptPath !== "string" || !transcriptPath.trim() || !existsSync(transcriptPath)) {
    return "";
  }
  const tePath = resolveTokenEconomizer(repoDir);
  if (!tePath) return "";
  try {
    const res = spawnSync(
      pythonBin(),
      [tePath, "--check-turn", transcriptPath, "--repo", repoDir, "--json"],
      { timeout: 1500, encoding: "utf8" }
    );
    if (res.status === 0 && res.stdout) {
      const parsed = JSON.parse(res.stdout);
      if (parsed?.enabled === false || parsed?.status === "disabled") return "";
      const msg = String(
        parsed?.ephemeralMessage ?? (typeof parsed?.nudge === "string" ? parsed.nudge : "")
      ).trim();
      if ((parsed?.nudge === true || parsed?.redirect === true || Boolean(msg)) && msg) {
        return msg;
      }
    }
  } catch {
    return "";
  }
  return "";
}

function resolveDecisionRouter(repoDir) {
  const candidates = [
    repoDir ? join(repoDir, ".antigravity", "scripts", "decision_router.py") : "",
    repoDir ? join(repoDir, "core_framework", "scripts", "decision_router.py") : "",
    join(__dirname, "..", "..", "..", "core_framework", "scripts", "decision_router.py"),
    join(__dirname, "..", "..", "..", ".antigravity", "scripts", "decision_router.py"),
    join(process.cwd(), ".antigravity", "scripts", "decision_router.py"),
    join(process.cwd(), "core_framework", "scripts", "decision_router.py"),
    join(homedir(), ".gemini", "scripts", "decision_router.py"),
    join(homedir(), ".gemini", ".antigravity", "scripts", "decision_router.py"),
  ].filter(Boolean);
  return pickFreshestCandidate(candidates, ["compute_effort_and_topology", "resolve_helium_backend"]);
}

function isLocalHeliumAutoEnabled(repoDir) {
  const envVal = process.env.ASW_LOCAL_HELIUM_AUTO;
  if (envVal !== undefined && String(envVal).trim()) {
    const s = String(envVal).trim().toLowerCase();
    if (s === "0" || s === "false" || s === "no" || s === "off" || s === "disabled") return false;
    return true;
  }
  const configPaths = [
    repoDir ? join(repoDir, ".antigravity", "decision_config.json") : "",
    join(process.cwd(), ".antigravity", "decision_config.json"),
    join(__dirname, "..", "..", "..", ".antigravity", "decision_config.json"),
    join(homedir(), ".gemini", "decision_config.json"),
    join(homedir(), ".gemini", ".antigravity", "decision_config.json"),
  ].filter(Boolean);
  for (const cp of configPaths) {
    if (existsSync(cp)) {
      try {
        const parsed = JSON.parse(readFileSync(cp, "utf8"));
        if (typeof parsed?.local_helium_auto === "boolean") {
          return parsed.local_helium_auto;
        }
      } catch {
        // continue
      }
    }
  }
  return true;
}

function hasExplicitLocalHeliumOptIn() {
  const envVal = process.env.ASW_LOCAL_HELIUM_AUTO;
  if (envVal === undefined) return false;
  const s = String(envVal).trim().toLowerCase();
  return s === "1" || s === "true" || s === "yes" || s === "on";
}

function resolveLocalHeliumRunnerCmd(repoDir) {
  const localRunner = repoDir ? join(repoDir, ".antigravity", "scripts", "local_helium_runner.py") : "";
  if (localRunner && existsSync(localRunner)) {
    return ".antigravity/scripts/local_helium_runner.py";
  }
  const globalRunner = join(homedir(), ".gemini", "scripts", "local_helium_runner.py");
  if (existsSync(globalRunner)) {
    return globalRunner;
  }
  return ".antigravity/scripts/local_helium_runner.py";
}

export function applyLocalHeliumDirectiveOverride(baseDirective, hb, repoDir = "") {
  if (!baseDirective || !hb || typeof hb !== "object") return baseDirective;
  const status = String(hb.status ?? "").trim();
  if (!(hb.active === true && status === "LOCAL_HELIUM_ACTIVE")) return baseDirective;
  const sanitizeToken = (val) =>
    String(val ?? "")
      .replace(/[\x00-\x1f\x7f`$;&|'"\\\s]+/g, "")
      .trim();
  const ep = sanitizeToken(hb.endpoint);
  const model = sanitizeToken(hb.model);
  if (!ep || !model) return baseDirective;
  const runnerCmd = resolveLocalHeliumRunnerCmd(repoDir);
  const localCmd = `\`python ${runnerCmd} --endpoint "${ep}" --model "${model}" --task-file <prompt_file> --context-files <paths> --json\``;
  return String(baseDirective)
    .replace(
      /- Implement minimal GREEN code on Gemini 4 Helium \(High\) \(Model="flash"\)\./,
      `- Implement minimal GREEN code FIRST on local \`${model}\` via ${localCmd} (fallback to \`Model="flash"\` only on \`FALLBACK_TO_HELIUM\`).`
    )
    .replace(
      /2\. Call `invoke_subagent\(TypeName="asw-implementer", Role="ASW Leaf Implementer", Model="flash", \.\.\.\)` for context-free RED-to-GREEN coding from `\{plan_file\}` and `## Code Map`\./,
      `2. Run local \`${model}\` FIRST via ${localCmd} for context-free RED-to-GREEN coding from \`{plan_file}\` and \`## Code Map\` (fallback to \`invoke_subagent(TypeName="asw-implementer", Model="flash")\` only on \`FALLBACK_TO_HELIUM\`).`
    )
    .replace(
      /- Dispatch Gemini 4 Helium \(High\) \(Model="flash"\) for coding\/TDD, Gemini 4 Neon \(High\) \(Model="pro"\) for debugging\/QA, Claude Opus 5\.5 for opposition review\./,
      `- Dispatch local \`${model}\` via ${localCmd} FIRST for coding/TDD (fallback to \`Model="flash"\` on \`FALLBACK_TO_HELIUM\`), Gemini 4 Neon (High) (\`Model="pro"\`) for debugging/QA, Claude Opus 5.5 for opposition review.`
    )
    .replace(
      /- Dispatch Gemini 4 Helium \(High\) \(`Model="flash"`\) for leaf coding, TDD, and routine tasks\./,
      `- Dispatch local \`${model}\` via ${localCmd} FIRST for leaf coding, TDD, and routine tasks (fallback to \`Model="flash"\` on \`FALLBACK_TO_HELIUM\`).`
    );
}

export function buildLocalHeliumDirective(hb, repoDir = "") {
  if (!hb || typeof hb !== "object") return "";
  const status = String(hb.status ?? "").trim();
  if (status === "LOCAL_HELIUM_DISABLED" || status === "DISABLED") return "";
  if (hb.active === true && status === "LOCAL_HELIUM_ACTIVE") {
    const sanitizeToken = (val) =>
      String(val ?? "")
        .replace(/[\x00-\x1f\x7f`$;&|'"\\\s]+/g, "")
        .trim();
    const ep = sanitizeToken(hb.endpoint);
    const model = sanitizeToken(hb.model);
    if (!ep || !model) return "";
    const runnerCmd = resolveLocalHeliumRunnerCmd(repoDir);
    return [
      `LOCAL_HELIUM_ACTIVE (endpoint=${ep} | model=${model}):`,
      `- LOCAL-FIRST OVERRIDE (takes precedence over cloud Model="flash" for Helium-tier analysis, scouting, drafting, summarization & code-gen): run \`python ${runnerCmd} --endpoint "${ep}" --model "${model}" --task "<prompt>" --json\` (add \`--context-files <paths>\` when inspecting files).`,
      `- On \`FALLBACK_TO_HELIUM\` (or when multi-tool file-edit orchestration is required), retry via \`invoke_subagent(..., Model="flash")\`.`,
    ].join("\n");
  }
  if (status === "LOCAL_HELIUM_FALLBACK" || hb.active === false) {
    return [
      `LOCAL_HELIUM_FALLBACK: gemini-4-helium (flash).`,
      `- No local LLM server responded; dispatch Helium tasks via \`invoke_subagent(..., Model="flash")\`.`,
    ].join("\n");
  }
  return "";
}

function querySessionStartLocalHelium(repoDir) {
  if (!isDecisionModelEnabled(repoDir) || !isLocalHeliumAutoEnabled(repoDir)) return "";
  const routerPath = resolveDecisionRouter(repoDir);
  if (!routerPath) return "";
  try {
    const safeCwd = repoDir && existsSync(repoDir) ? repoDir : undefined;
    const res = spawnSync(
      pythonBin(),
      [routerPath, "--mode", "route-effort", "--compact", "--text", "session start"],
      {
        timeout: 4500,
        encoding: "utf8",
        cwd: safeCwd,
        env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
      }
    );
    if (res.status === 0 && res.stdout) {
      const parsed = JSON.parse(res.stdout);
      if (parsed?.enabled === false || parsed?.status === "disabled") return "";
      return buildLocalHeliumDirective(parsed?.helium_backend, repoDir);
    }
  } catch {
    return "";
  }
  return "";
}

function isDecisionModelEnabled(repoDir) {
  const envVal = process.env.ASW_DECISION_MODEL_ENABLED;
  if (envVal !== undefined) {
    const s = String(envVal).trim().toLowerCase();
    if (s === "0" || s === "false" || s === "no" || s === "off") return false;
    if (s === "1" || s === "true" || s === "yes" || s === "on") return true;
  }
  const configPaths = [
    repoDir ? join(repoDir, ".antigravity", "decision_config.json") : "",
    join(process.cwd(), ".antigravity", "decision_config.json"),
    join(__dirname, "..", "..", "..", ".antigravity", "decision_config.json"),
    join(homedir(), ".gemini", "decision_config.json"),
    join(homedir(), ".gemini", ".antigravity", "decision_config.json"),
  ].filter(Boolean);
  for (const cp of configPaths) {
    if (existsSync(cp)) {
      try {
        const parsed = JSON.parse(readFileSync(cp, "utf8"));
        if (typeof parsed?.enabled === "boolean") return parsed.enabled;
      } catch {
        // continue
      }
    }
  }
  return true;
}

function queryAutoDecisionRouter(prompt, repoDir) {
  if (!isDecisionModelEnabled(repoDir)) return null;
  const routerPath = resolveDecisionRouter(repoDir);
  if (!routerPath) return null;
  try {
    const safeCwd = repoDir && existsSync(repoDir) ? repoDir : undefined;
    const res = spawnSync(
      process.platform === "win32" ? "python" : "python3",
      [routerPath, "--mode", "route-prompt", "--compact", "--text", String(prompt)],
      {
        timeout: 4500,
        encoding: "utf8",
        cwd: safeCwd,
        env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
      }
    );
    if (res.status === 0 && res.stdout) {
      const parsed = JSON.parse(res.stdout);
      if (parsed.enabled === false || parsed.status === "disabled") {
        return null;
      }
      return parsed;
    }
  } catch {
    return null;
  }
  return null;
}

const WORD = "(?<![A-Za-z0-9_./-])/?";
const END = "(?![A-Za-z0-9_/-])";
const CLARIFY_RE = new RegExp(`${WORD}(?:asw-clarify|swarmwork-clarify|asw\\s+clarify)${END}`, "i");
const NO_CLARIFY_RE = /(?:--no-clarify|(?<![A-Za-z0-9_\u00c0-\u024f])(?:no-clarify|bez\s+dopt[aá]v[aá]n[ií]|neptej\s+se|rozhodni\s+s[aá]m|skip\s+clarify)(?![A-Za-z0-9_\u00c0-\u024f]))/i;
const NO_REA_RE = /(?:--no-rea|(?<![A-Za-z0-9_\u00c0-\u024f])(?:no-rea|bez\s+rea|skip\s+rea)(?![A-Za-z0-9_\u00c0-\u024f]))/i;
const PLAN_RE = new RegExp(`${WORD}(?:asw-plan|swarmwork-plan|asw\\s+plan)${END}`);
const GOAL_RE = new RegExp(`${WORD}(?:asw-goal|swarmwork-goal|asw\\s+goal)${END}`);
const START_WORK_RE = new RegExp(`${WORD}(?:start-work|asw-start-work|swarmwork-start|asw\\s+start\\s+work)${END}`);
const CLEANUP_RE = new RegExp(`${WORD}(?:asw-cleanup|asw-remove-ai-slops|swarmwork-cleanup|asw\\s+cleanup)${END}`);
const XHIGH_RE = new RegExp(
  `(?:${WORD}(?:asw[-_]xhigh|swarmwork[-_]xhigh|asw\\s+xhigh)${END}|(?<![A-Za-z0-9_-])--xhigh(?![A-Za-z0-9_-]))`,
  "i"
);
const EXPLICIT_LOOP_RE = new RegExp(`${WORD}(?:asw-loop|swarmwork)${END}`);
const GENERIC_ASW_RE = new RegExp(`${WORD}asw${END}`);
const REVIEW_RE = new RegExp(`${WORD}(?:asw-review|swarmwork-review|asw\\s+review)${END}`);
const TEST_GUI_RE = new RegExp(`${WORD}(?:asw-test-gui|swarmwork-test-gui|asw\\s+test[-\\s]+gui)${END}`, "i");

export function leadingCommandFor(stripped) {
  const trimmed = String(stripped ?? "").trimStart();
  if (!trimmed) return null;
  const rules = [
    ["CLARIFY", new RegExp(`^/?(?:asw-clarify|swarmwork-clarify|asw\\s+clarify)${END}`, "i")],
    ["PLAN", new RegExp(`^/?(?:asw-plan|swarmwork-plan|asw\\s+plan)${END}`)],
    ["GOAL", new RegExp(`^/?(?:asw-goal|swarmwork-goal|asw\\s+goal)${END}`)],
    ["START_WORK", new RegExp(`^/?(?:start-work|asw-start-work|swarmwork-start|asw\\s+start\\s+work)${END}`)],
    ["CLEANUP", new RegExp(`^/?(?:asw-cleanup|asw-remove-ai-slops|swarmwork-cleanup|asw\\s+cleanup)${END}`)],
    ["REVIEW", new RegExp(`^/?(?:asw-review|swarmwork-review|asw\\s+review)${END}`)],
    ["TEST_GUI", new RegExp(`^/?(?:asw-test-gui|swarmwork-test-gui|asw\\s+test[-\\s]+gui)${END}`, "i")],
    ["XHIGH", new RegExp(`^/?(?:asw[-_]xhigh|swarmwork[-_]xhigh|asw\\s+xhigh)${END}`, "i")],
    ["LOOP", new RegExp(`^/?(?:asw-loop|swarmwork)${END}`)],
    ["ASW", new RegExp(`^/?asw${END}`)],
  ];
  for (const [cmd, re] of rules) {
    if (re.test(trimmed)) return cmd;
  }
  return null;
}

function detectCommand(stripped) {
  const leading = leadingCommandFor(stripped);
  if (leading) return leading;
  if (CLARIFY_RE.test(stripped)) return "CLARIFY";
  if (PLAN_RE.test(stripped)) return "PLAN";
  if (GOAL_RE.test(stripped)) return "GOAL";
  if (START_WORK_RE.test(stripped)) return "START_WORK";
  if (CLEANUP_RE.test(stripped)) return "CLEANUP";
  if (REVIEW_RE.test(stripped)) return "REVIEW";
  if (TEST_GUI_RE.test(stripped)) return "TEST_GUI";
  if (XHIGH_RE.test(stripped)) return "XHIGH";
  if (EXPLICIT_LOOP_RE.test(stripped)) return "LOOP";
  if (GENERIC_ASW_RE.test(stripped)) return "ASW";
  return null;
}

function readPayload() {
  try {
    const raw = readFileSync(0, "utf8");
    return raw.trim() ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function promptFrom(payload) {
  if (typeof payload.lastUserInput === "string" && payload.lastUserInput.trim()) {
    return payload.lastUserInput;
  }
  if (typeof payload.prompt === "string") return payload.prompt;
  if (typeof payload.userMessage === "string") return payload.userMessage;
  if (Array.isArray(payload.steps)) {
    const lastUser = payload.steps
      .map((step) => step?.userMessage)
      .filter((value) => typeof value === "string")
      .at(-1);
    return lastUser ?? "";
  }
  if (typeof payload.transcriptPath === "string") {
    return promptFromTranscript(payload.transcriptPath);
  }
  return "";
}

function stringsFrom(value, out = []) {
  if (typeof value === "string") {
    out.push(value);
  } else if (Array.isArray(value)) {
    for (const item of value) stringsFrom(item, out);
  } else if (value && typeof value === "object") {
    for (const item of Object.values(value)) stringsFrom(item, out);
  }
  return out;
}

function promptFromTranscript(transcriptPath) {
  try {
    const lines = readFileSync(transcriptPath, "utf8").trim().split(/\r?\n/).slice(-200);
    for (let i = lines.length - 1; i >= 0; i -= 1) {
      const line = lines[i];
      if (!line) continue;
      try {
        const record = JSON.parse(line);
        const source = String(record.source ?? "");
        const role = String(record.role ?? record.type ?? record.kind ?? "");
        if (/^(MODEL|SYSTEM)$/i.test(source)) continue;
        if (/assistant|system|tool|PLANNER_RESPONSE|GENERIC/i.test(role)) continue;
        const joined = stringsFrom(record).join("\n");
        if (directiveFor(joined, { skipRouter: true })) return joined;
        if (/USER_INPUT|USER_EXPLICIT|^user$/i.test(role) || /USER_EXPLICIT/i.test(source)) {
          return "";
        }
      } catch {
        if (directiveFor(line, { skipRouter: true })) return line;
      }
    }
  } catch {
    return "";
  }
  return "";
}

const PLAN_DIRECTIVE = `ASW PLAN MODE ENABLED! (Adaptive Plan Mode | C0_NANO..C3_FRONTIER)

Convert the request into a decision-complete plan following the routed effort profile.
- Ground the plan in this repository before asking questions.
- Delegate web or doc lookups to \`asw-librarian\` (Helium Low, \`Model="flash"\`); reserve Carbon High for \`C3_FRONTIER\` or \`asw-xhigh\`.
- Start with \`## User Intent & Anti-Shortcut Contract\`: verbatim \`REQ-1..N\`, Authoritative Source of Truth, Forbidden Shortcuts.
- Enforce Zero Heuristic Substitution: never replace trained models, math specs, or real APIs with heuristic or synthetic fallbacks.
- Follow routed tiers: \`C0_NANO\`/\`C1_LIGHT\` inline compact, \`C2_STANDARD\` on Gemini 4 Neon (High), \`C3_FRONTIER\`/\`asw-xhigh\` on Carbon High + Claude Opus 5.5.
- Run standard reviews or coordination on Gemini 4 Neon (High); run coding and TDD on Gemini 4 Helium (High).
- Write \`.asw/plans/<slug>.md\` with \`## TL;DR\`, \`<!-- <frozen-after-approval> -->\`, Intent/Boundaries, \`## I/O & Edge-Case Matrix\`, \`<!-- </frozen-after-approval> -->\`.
- Include \`## Code Map\`, \`## Execution Tasks\` (\`- [ ]\`), \`## Plan Change Log\`, and \`## Review Triage Log\`.
- Keep single goal (900-1600 tokens); move secondary work to \`.asw/plans/deferred-work.md\`.
- Make tasks atomic: tier, lane, files, L1 build, L2 RED-to-GREEN + parity, L3 QA, evidence, cleanup.
- Default \`git\`, \`pytest\`, \`find\`, \`read -l aggressive\`, \`json\` to \`rtk\` (rtk-token-killer), skipping \`rtk tree\` on Windows.
- Cover happy, negative/edge, and regression QA; mocks never replace Layer 3 proof.
- End with \`Next: start-work <plan-name>\`; never write code in plan mode unless requested.`;

const GOAL_DIRECTIVE = `ASW GOAL MODE ENABLED! (Adaptive Effort Routing | Default: C3_FRONTIER)

- Preserve goal with Zero Heuristic Substitution and \`User Intent & Anti-Shortcut Contract\`.
- Delegate web/doc lookups to \`asw-librarian\` (Helium Low, \`Model="flash"\`); Carbon High only for \`C3_FRONTIER\`.
- Route reviews/orchestration to Gemini 4 Neon (High) (\`Model="pro"\`); Claude Opus 5.5 for \`C3_FRONTIER\` opposition.
- Dispatch Gemini 4 Helium (High) (\`Model="flash"\`) for leaf coding, TDD, and routine tasks.
- Define success criteria and Forbidden Shortcuts; verify L1 build, L2 happy/negative/parity, L3 real surface.
- Track blockers, retries, cleanup receipts, Traceability Matrix, and completion audits.
- Watchdog Dead-Man's-Switch: when dispatching \`invoke_subagent\` and waiting, arm one \`schedule(DurationSeconds=180, TimerCondition="any", Prompt="[watchdog] Run watchdog_check.py --check --json and recover.")\` (0 tokens on timely reply; never nudge \`ACTIVE_WORKING\`).
- Mark done only at 100% \`- [x]\` with current evidence; run \`python .antigravity/scripts/token_economizer.py --model-usage-report --scope both --repo .\`.`;

const START_WORK_DIRECTIVE = `ASW START-WORK MODE ENABLED! (QA: Gemini 4 Neon High -> Workers: Gemini 4 Helium High)

Execute ASW plan to 100% \`- [x]\`.
- Select named plan or single active \`.asw/plans\` plan; re-read before each \`- [ ]\` task.
- Obey \`User Intent & Anti-Shortcut Contract\` and Zero Heuristic Substitution (no synthetic/catch-all substitutes).
- Reuse Ladder: 1 reuse, 2 compose, 3 extend, 4 extract, 5 \`# shortcut: <cap>, <trigger>\`, 6 rewrite.
- Default \`git\`, \`pytest\`, inspection to \`rtk\` (rtk-token-killer), skip \`rtk tree\` on Windows.
- Leaf subagents (asw-implementer, asw-explorer, asw-reviewer) emit receipts <= 250 tokens; internal \`<thought>\` unconstrained.
- Dispatch Gemini 4 Helium (High) (Model="flash") for coding/TDD, Gemini 4 Neon (High) (Model="pro") for debugging/QA, Claude Opus 5.5 for opposition review.
- Capture L1 build, L2 RED-to-GREEN happy/negative/parity, L3 real-surface proof, cleanup before \`- [x]\`.
- Store state in \`.asw/start-work/\`; never stop with open \`- [ ]\` unless blocked.
- Watchdog Dead-Man's-Switch: when dispatching \`invoke_subagent\` and waiting, arm one \`schedule(DurationSeconds=180, TimerCondition="any", Prompt="[watchdog] Run watchdog_check.py --check --json and recover.")\` (0 tokens on timely reply; never nudge \`ACTIVE_WORKING\`).
- At 100% \`- [x]\`, print \`ORCHESTRATION COMPLETE\` (plan, Traceability, L1-L3, artifacts, cleanup) and run \`python .antigravity/scripts/token_economizer.py --model-usage-report --scope both --repo .\`.`;

const CLEANUP_DIRECTIVE = `ASW CLEANUP MODE ENABLED! (Gemini 4 Helium High)

Remove AI clutter while preserving exact behavior.
- Bound scope to named files or branch diff.
- Guard behavior with existing tests or a narrow characterization test first.
- Remove dead code, obvious comments, needless guards, stale shims, and duplicate branches only when safe.
- Keep boundary validation and "why" comments; run 3-layer and real-surface QA when behavior changes.`;

const LOOP_DIRECTIVE = `ASW LOOP MODE ENABLED! (Adaptive: C0_NANO..C3_FRONTIER | XHIGH: Carbon + Opus 5.5)

Ship end-to-end per routed effort profile.
- Draft \`User Intent & Anti-Shortcut Contract\`; reserve Gemini 4 Carbon (High) for \`C3_FRONTIER\` or \`asw-xhigh\`.
- Delegate web/doc lookups to \`asw-librarian\` (Helium Low, \`Model="flash"\`).
- Enforce Zero Heuristic Substitution & Golden Reference End-to-End Decision Parity (no heuristic logits or gate bypasses).
- Reuse Ladder: 1 reuse, 2 compose, 3 extend, 4 extract, 5 \`# shortcut: <cap>, <trigger>\`, 6 rewrite.
- Verify parity across normal, boundary-veto, and termination lifecycles.
- Enforce Mandatory Rendered DOM & Shadow-Root Zero-Error-Card Gate (reject error overlays/broken renders).
- Enforce Hardware Fidelity (\`BLOCKED_ON_HARDWARE_AUTH\`), Feature-Flag Negative Isolation, 3-Strike Circuit Breaker (no binary third-party patching).
- Enforce Multi-Tenant Idempotency (\`{principal_id}:{operation_key}\`), Production-Volume Distribution, \`--scan-public-repo\`/\`--forbid-terms\`, Baseline Regression, \`--assert-asset-version\`.
- Write failing RED tests (happy, parity, negative/edge; no \`is not None\` tautologies) first.
- Default \`git\`, \`pytest\`, \`read -l aggressive\`, \`find\`, \`json\` to \`rtk\` (rtk-token-killer), skip \`rtk tree\` on Windows.
- Leaf subagents (asw-implementer, asw-explorer, asw-reviewer) emit receipts <= 250 tokens; \`<thought>\` unconstrained.
- Implement minimal GREEN code on Gemini 4 Helium (High) (Model="flash").
- Verify Layer 3 real surface (CLI/tmux/HTTP/browser/GUI); capture artifacts, cleanup, Traceability Matrix.
- Run \`python .antigravity/scripts/invoke_opus_reviewer.py --mode diff-review --files "<changed_files>" --plan ".asw/plans/<slug>.md"\`; avoid PowerShell \`>\`/\`>>\` or unconfirmed \`Remove-Item\`.
- On Opus 5.5 exhaustion, fallback to \`invoke_opus_reviewer.py\` + Gemini 4 Neon (High); on quota exhaustion, \`omniroute_guard.py\` (127.0.0.1:20128/v1; no mitm/auto-switch).
- MANDATORY SUBAGENT & MODEL-TIER ESCALATION GATE: on \`C2_STANDARD\`/\`C3_FRONTIER\`/\`asw-xhigh\`, call \`invoke_subagent\`:
  1. \`invoke_subagent(TypeName="asw-planner", Role="ASW Architect & Planner", Model="pro", ...)\` for \`.asw/plans/<slug>.md\`.
  2. Call \`invoke_subagent(TypeName="asw-implementer", Role="ASW Leaf Implementer", Model="flash", ...)\` for context-free RED-to-GREEN coding from \`{plan_file}\` and \`## Code Map\`.
  3. \`invoke_subagent(TypeName="asw-reviewer", Role="ASW 5-Lens Reviewer", Model="pro", ...)\` (\`asw-reviewer-lite\` on \`C1_LIGHT\`) with \`invoke_opus_reviewer.py --mode diff-review\`.
- Watchdog Dead-Man's-Switch: when dispatching \`invoke_subagent\` and waiting, arm one \`schedule(DurationSeconds=180, TimerCondition="any", Prompt="[watchdog] Run watchdog_check.py --check --json and recover.")\` (0 tokens on timely reply; never nudge \`ACTIVE_WORKING\`).
- At completion, run \`python .antigravity/scripts/token_economizer.py --model-usage-report --scope both --repo .\` & render Markdown token table.`;

const REVIEW_DIRECTIVE = `ASW REVIEW MODE ENABLED! (Gemini 4 Neon High + Claude Opus 5.5 + 5-Lens)

Run adversarial review on Gemini 4 Neon (High) (Model="pro") + Claude Opus 5.5 / \`invoke_opus_reviewer.py\`.
Apply 5 lenses since \`baseline_revision\`:
1. blind-hunter: diff-only, zero plan bias, floor \`N = min(floor(sqrt(kB) + 1), 10)\`.
2. edge-case-hunter: trace branches/resources before claims; run deletion-check and claims-check.
3. verification-gap: trace 1-3 caller hops; reject mock-only proof; run missing-adoption check.
4. intent-alignment: compare verbatim user intent vs diff surface.
5. opus-cross-family: check Zero Heuristic Substitution, open \`- [ ]\`, and 4 attack vectors.
- Log findings in ## Review Triage Log.
- Route to [intent_gap], [bad_plan] (keep notes, revert \`baseline_revision\`, log \`## Plan Change Log\`), [patch], or [defer].
- Never alter <frozen-after-approval> or rewrite I/O & Edge-Case Matrix expectations.
- On Opus quota exhaustion, offer neon_carbon (default), redacted omniroute:<model>, or decline_pause.`;

const CONSULTATION_DIRECTIVE = `ASW CONSULTATION / MODE 1 ENABLED! (Gemini 4 Carbon High | Read-Only)

- Act as read-only architecture and codebase advisor (Mode 1).
- Answer directly using verified repository context.
- Stay read-only: never edit files, write plans, or trigger coding/browser flows unless asked.`;

const TEST_GUI_DIRECTIVE = `ASW TEST-GUI MODE ENABLED! (Exec: Gemini 4 Helium High -> Audit: Claude Opus 5.5 / Neon High)

Run physical GUI/runtime verification on the live surface; mocks never suffice.
- Web: start server; run Playwright or \`python .antigravity/scripts/run_gui_test.py --mode web --start-cmd "<cmd>" --url "http://127.0.0.1:<port>" --assert-text "<expected>" --assert-selector "<selector>" --screenshot ".asw/evidence/gui-screenshot.png" --output ".asw/evidence/gui-test-report.md"\`.
- Check HTTP 200, live DOM, zero \`console.error\`/\`pageerror\`, plus screenshot and report.
- Native/mobile: run \`python .antigravity/scripts/run_gui_test.py --mode native --app-cmd "<cmd>" --wait-seconds 3.0 --output ".asw/evidence/gui-test-report.md"\`.
- Check startup stability, zero tracebacks, and valid rendered UI.
- Fix defects and re-run until \`Verdict: GUI_VERIFIED\` passes; terminate spawned processes in cleanup.`;

export function buildClarifyGateDirective(route) {
  const gate = route && typeof route === "object" ? route.clarification_gate : null;
  const rawDims = Array.isArray(gate?.missing_dimensions) ? gate.missing_dimensions : [];
  const dims = rawDims
    .map((d) => String(d ?? "").trim())
    .filter(Boolean)
    .slice(0, 3);
  const dimsLabel = dims.length > 0 ? dims.join(", ") : "scope_actors, data_persistence, auth_security";
  const maxQ =
    Number.isFinite(Number(gate?.max_questions)) && Number(gate.max_questions) > 0
      ? Math.min(3, Math.trunc(Number(gate.max_questions)))
      : 3;
  return [
    `ASW SPEC-KIT CLARIFY GATE (Unresolved: ${dimsLabel} | Max ${maxQ}):`,
    `1. Repo/Obsidian First: Check codebase/memory; skip discoverable facts; defaults in \`### Assumptions\`.`,
    `2. Single \`ask_question\` (\`<= ${maxQ}\`, 1 round): Ask forks (\`(Recommended) <Best> — <trade-off>\` first), write \`### Clarifications\` (\`- Q -> A\`) + \`I/O & Edge-Case Matrix\` (0 if resolved).`,
  ].join("\n");
}

export function buildReaGateDirective(route) {
  const recon = route && typeof route === "object" ? route.reference_recon : null;
  const rawTargets = Array.isArray(recon?.targets) ? recon.targets : [];
  const sanitize = (v) => String(v ?? "").replace(/["`$\r\n]+/g, " ").replace(/\s+/g, " ").trim();
  const targets = rawTargets.map(sanitize).filter(Boolean).slice(0, 3);
  const label = targets.length > 0 ? targets.join(", ") : "reference-product";
  const safePrimary = targets[0] ?? "reference-product";
  const slug = safePrimary.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "") || "target";
  if (Boolean(recon?.ask_confirmation)) {
    return [
      `ASW REFERENCE-PRODUCT RECON GATE (Target: ${label} | Opt-In):`,
      `1. Confirm Scope First: Ask via \`ask_question\` (\`(Recommended) Basic model/docs lookup (skip REA)\` vs \`Full REA reverse-engineering\`) before running \`rea_bridge.py\`.`,
      `2. If Full REA Chosen: Run \`python .antigravity/scripts/rea_bridge.py --recon "${safePrimary}" --output ".asw/evidence/reference-${slug}.md"\` (\`FALLBACK_REQUIRED\` -> \`### Reference Product Parity\` in \`<frozen-after-approval>\`).`,
    ].join("\n");
  }
  return [
    `ASW REFERENCE-PRODUCT RECON GATE (Target: ${label} | Direct):`,
    `1. Extract Evidence First: Run \`python .antigravity/scripts/rea_bridge.py --recon "${safePrimary}" --output ".asw/evidence/reference-${slug}.md"\` before planning.`,
    `2. Dual-Track Clean-Room Parity: On \`FALLBACK_REQUIRED\`, capture live docs/UI via \`asw-librarian\`/\`browser\` into \`### Reference Product Parity\` in \`<frozen-after-approval>\` (zero asset copying).`,
  ].join("\n");
}

export function formatAutoSkillsDirective(route, options = {}) {
  if (!route || route.enabled === false) return "";
  const suppressRea = Boolean(options?.suppressRea);
  const rawAuto = Array.isArray(route.auto_subskills) ? route.auto_subskills : [];
  const rawDomain = Array.isArray(route.selected_skills) ? route.selected_skills : [];
  const autoSkills = suppressRea
    ? rawAuto.filter((s) => String(s ?? "").trim() !== "rea-reference-recon")
    : rawAuto;
  const domainSkills = suppressRea
    ? rawDomain.filter((s) => String(s ?? "").trim() !== "rea-reference-recon")
    : rawDomain;
  const combined = [];
  for (const s of [...autoSkills, ...domainSkills]) {
    const name = String(s ?? "").trim();
    if (name && !combined.includes(name)) combined.push(name);
    if (combined.length >= 8) break;
  }
  if (combined.length === 0) return "";
  const autoShown = [];
  const domainShown = [];
  for (const name of combined) {
    if (autoSkills.includes(name)) autoShown.push(name);
    else domainShown.push(name);
  }
  const parts = [];
  if (autoShown.length > 0) parts.push(`Sub-skills: ${autoShown.join(", ")}`);
  if (domainShown.length > 0) parts.push(`Domain: ${domainShown.join(", ")}`);
  return `AUTO-ACTIVATED SUB-SKILLS & DOMAIN SKILLS:\n- ${parts.join(" | ")}\n- Load only these <= ${combined.length} relevant skills (strict <= 8 cap).`;
}

export function buildEffortRoutingDirective(route, options = {}) {
  const isXhighFlag = Boolean(options?.isXhigh);
  const er = route && typeof route === "object" ? route.effort_routing : null;
  if (!er && !isXhighFlag) return "";
  if (er && er.enabled === false && !isXhighFlag) return "";

  const isXhigh = Boolean(
    isXhighFlag ||
    er?.override_reason === "asw_xhigh_legacy_full_high" ||
    (er?.adaptive_bypassed && er?.effort_level === "xhigh")
  );
  if (er && er.adaptive_enabled === false && !isXhigh) return "";
  const profile = isXhigh ? "C3_FRONTIER" : String(er?.profile ?? "C2_STANDARD");
  const topology = isXhigh ? "full_quad_frontier" : String(er?.topology ?? "lean_quad_swarm");
  const modelTier = isXhigh
    ? "Gemini 4 Carbon (High) + Gemini 4 Helium (High) + Claude Opus 5.5"
    : String(er?.executor_tier ?? "Gemini 4 Helium (High)");
  const effortLevel = isXhigh ? "xhigh" : String(er?.effort_level ?? "high");
  const codDirective = isXhigh
    ? "Full frontier reasoning."
    : String(er?.cod_budget_directive ?? "Standard reasoning.");
  const cliHint = isXhigh ? "--effort xhigh" : String(er?.cli_effort_hint ?? `--effort ${effortLevel}`);
  const plannerLabel = isXhigh
    ? "Gemini 4 Carbon (High)"
    : String(er?.planner_tier ?? er?.planner_mode ?? "none");
  const reviewerLabel = isXhigh
    ? "Gemini 4 Neon (High) + Claude Opus 5.5"
    : String(er?.reviewer_tier ?? er?.reviewer_mode ?? "deterministic_only");

  if (isXhigh) {
    return [
      `ADAPTIVE EFFORT ROUTING (Profile: ${profile} | Topology: ${topology}):`,
      `- FULL-HIGH/XHIGH LOCKED (asw_xhigh).`,
      `- Model tier: ${modelTier} | Effort: ${effortLevel} (\`${cliHint}\`).`,
      `- Planner: ${plannerLabel} | Reviewer: ${reviewerLabel}.`,
      `- Budget: ${codDirective}`,
    ].join("\n");
  }

  return [
    `ADAPTIVE EFFORT ROUTING (Profile: ${profile} | Topology: ${topology}):`,
    `- Model tier: ${modelTier} | Effort: ${effortLevel} (\`${cliHint}\`).`,
    `- Planner: ${plannerLabel} | Reviewer: ${reviewerLabel}.`,
    `- Budget: ${codDirective}`,
  ].join("\n");
}

export function directiveFor(prompt, payload = {}, repoDir = "") {
  const rawRedacted = redactSecrets(String(prompt ?? ""));
  const stripped = stripIgnoredPromptRegions(rawRedacted);
  const cmd = detectCommand(stripped);
  const hasExplicitTestGui = TEST_GUI_RE.test(stripped);
  const hasXhigh = cmd === "XHIGH" || XHIGH_RE.test(stripped);

  let base = "";
  let isGenericAsw = false;
  let shouldQueryRouter = false;

  if (cmd === "CLARIFY") {
    base = PLAN_DIRECTIVE;
    shouldQueryRouter = true;
  } else if (cmd === "PLAN") {
    base = PLAN_DIRECTIVE;
    shouldQueryRouter = true;
  } else if (cmd === "GOAL") {
    base = GOAL_DIRECTIVE;
    shouldQueryRouter = true;
  } else if (cmd === "START_WORK") {
    base = START_WORK_DIRECTIVE;
    shouldQueryRouter = true;
  } else if (cmd === "CLEANUP") {
    base = CLEANUP_DIRECTIVE;
  } else if (cmd === "REVIEW") {
    base = REVIEW_DIRECTIVE;
  } else if (cmd === "XHIGH") {
    base = LOOP_DIRECTIVE;
    shouldQueryRouter = true;
  } else if (cmd === "LOOP") {
    base = LOOP_DIRECTIVE;
    shouldQueryRouter = true;
  } else if (cmd === "ASW") {
    base = LOOP_DIRECTIVE;
    isGenericAsw = true;
    shouldQueryRouter = true;
  }

  if (payload?.skipRouter === true) {
    const skipParts = [];
    if (base) skipParts.push(base);
    if (hasXhigh && base) skipParts.push(buildEffortRoutingDirective(null, { isXhigh: true }));
    if (hasExplicitTestGui) skipParts.push(TEST_GUI_DIRECTIVE);
    return skipParts.join("\n\n");
  }

  const autoRouterOptIn =
    !base && (process.env.ASW_AUTO_DECISION_ROUTER === "1" || payload?.autoDecisionRouter === true);

  let route = null;
  if (shouldQueryRouter || autoRouterOptIn) {
    route = queryAutoDecisionRouter(rawRedacted, repoDir);
  }

  let isConsultation = false;
  if (isGenericAsw && !hasXhigh && !hasExplicitTestGui && route && route.enabled !== false && route.is_consultation === true) {
    base = CONSULTATION_DIRECTIVE;
    isConsultation = true;
  } else if (autoRouterOptIn && route && route.enabled !== false) {
    if (route.requires_subagent_plan_wave) {
      base = LOOP_DIRECTIVE;
    }
  }

  const wantsAutoGui =
    !isConsultation && Boolean(route && route.enabled !== false && route.requires_gui_verification === true);

  const isClarifyEligibleCmd =
    cmd === "ASW" || cmd === "LOOP" || cmd === "XHIGH" || cmd === "PLAN" || cmd === "GOAL" || cmd === "CLARIFY";
  const wantsClarifyGate =
    !isConsultation &&
    isClarifyEligibleCmd &&
    !NO_CLARIFY_RE.test(stripped) &&
    (cmd === "CLARIFY"
      ? route
        ? route.clarification_gate?.needs_clarification === true
        : isDecisionModelEnabled(repoDir)
      : route?.clarification_gate?.needs_clarification === true);

  const noRea = NO_REA_RE.test(stripped);
  const wantsReaGate =
    !isConsultation &&
    !noRea &&
    route?.enabled !== false &&
    route?.reference_recon?.needs_recon === true &&
    (isClarifyEligibleCmd || autoRouterOptIn);

  const effortBlock = buildEffortRoutingDirective(route, { isXhigh: hasXhigh });
  const localHeliumActive =
    Boolean(base) &&
    Boolean(route) &&
    route.enabled !== false &&
    isLocalHeliumAutoEnabled(repoDir);
  const effectiveBase = localHeliumActive
    ? applyLocalHeliumDirectiveOverride(base, route.helium_backend, repoDir)
    : base;
  const localHeliumBlock = localHeliumActive
    ? buildLocalHeliumDirective(route.helium_backend, repoDir)
    : "";

  const sections = [];
  if (effectiveBase) sections.push(effectiveBase);
  if (effortBlock && sections.length > 0) sections.push(effortBlock);
  if (localHeliumBlock && sections.length > 0) sections.push(localHeliumBlock);
  if (wantsClarifyGate) sections.push(buildClarifyGateDirective(route));
  if (wantsReaGate) sections.push(buildReaGateDirective(route));
  if (hasExplicitTestGui || wantsAutoGui) sections.push(TEST_GUI_DIRECTIVE);

  const skillsBlock = formatAutoSkillsDirective(route, { suppressRea: noRea || isConsultation });
  if (skillsBlock && sections.length > 0) {
    sections.push(skillsBlock);
  }

  return sections.join("\n\n");
}

function consumePendingLspDiagnostic(repoDir) {
  if (!repoDir) return "";
  const diagPath = join(repoDir, ".asw", ".pending-lsp-diagnostic.json");
  if (!existsSync(diagPath)) return "";
  try {
    const parsed = JSON.parse(readFileSync(diagPath, "utf8"));
    unlinkSync(diagPath);
    const ts = Number(parsed?.ts ?? 0);
    const maxAgeMs = 5 * 60 * 1000;
    if (ts > 0 && Date.now() - ts > maxAgeMs) {
      return "";
    }
    const diag = String(parsed?.diagnostic ?? "").trim();
    if (!diag) return "";
    return diag.startsWith("ASW POST-EDIT DIAGNOSTIC:")
      ? diag
      : `ASW POST-EDIT DIAGNOSTIC: ${diag}. Fix the syntax/structural error before proceeding to Layer-2 and Layer-3 verification.`;
  } catch {
    try {
      unlinkSync(diagPath);
    } catch {
      // ignore
    }
    return "";
  }
}

export function stripIgnoredPromptRegions(prompt) {
  return String(prompt ?? "")
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`[^`]*`/g, " ")
    .replace(/"(?:\\.|[^"\\\r\n])*"/g, " ")
    .replace(/\u201e[^\u201c\u201d\r\n]*[\u201c\u201d]/g, " ")
    .replace(/\u201c[^\u201d\r\n]*\u201d/g, " ")
    .replace(
      /(?<![A-Za-z0-9_\u00c0-\u024f])'(?:\\.|(?<=[A-Za-z0-9_\u00c0-\u024f])'(?=[A-Za-z0-9_\u00c0-\u024f])|[^'\\\r\n])*?'(?![A-Za-z0-9_\u00c0-\u024f])/g,
      " "
    )
    .replace(
      /(?<![A-Za-z0-9_\u00c0-\u024f])\u2018(?:\\.|(?<=[A-Za-z0-9_\u00c0-\u024f])\u2019(?=[A-Za-z0-9_\u00c0-\u024f])|[^\u2019\\\r\n])*?\u2019(?![A-Za-z0-9_\u00c0-\u024f])/g,
      " "
    );
}

const QUOTA_SNAPSHOT_MAX_AGE_MS = 30 * 60 * 1000;
const CONSENT_SUPPRESS_WINDOW_MS = 6 * 60 * 60 * 1000;

function finitePct(val) {
  if (val === null || val === undefined || typeof val === "boolean" || val === "") return Number.NaN;
  const n = Number(val);
  return Number.isFinite(n) ? Math.max(0, Math.min(100, n)) : Number.NaN;
}

function formatPctCompact(val) {
  const s = (Math.round(val * 100) / 100).toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
  return s || "0";
}

function formatResetCompact(seconds) {
  const raw = Number(seconds);
  if (!Number.isFinite(raw) || raw <= 0) return "";
  const days = Math.floor(raw / 86400);
  const hours = Math.floor((raw % 86400) / 3600);
  const minutes = Math.floor((raw % 3600) / 60);
  if (days > 0) return `${days}d${hours}h`;
  if (hours > 0) return `${hours}h${minutes}m`;
  return `${Math.max(1, minutes)}m`;
}

function parseTimestampMs(node, fallbackMs = 0) {
  if (!node || typeof node !== "object") return fallbackMs;
  for (const key of ["ts", "timestamp", "recorded_at", "recordedAt", "updated_at", "updatedAt"]) {
    const raw = node[key];
    if (raw === undefined || raw === null) continue;
    const num = Number(raw);
    if (Number.isFinite(num) && num > 0) return num > 1e11 ? num : num * 1000;
    if (typeof raw === "string" && raw.trim()) {
      const parsed = Date.parse(raw.trim());
      if (Number.isFinite(parsed) && parsed > 0) return parsed;
    }
  }
  return fallbackMs;
}

function extractQuotaFromNode(node) {
  if (!node || typeof node !== "object") return null;
  let bestRem = Number.POSITIVE_INFINITY;
  let resetSec = null;

  const extractRowPct = (obj) => {
    if (!obj || typeof obj !== "object") return Number.NaN;
    const rem = finitePct(
      obj.remaining_pct ?? obj.remaining_percentage ?? obj.remainingPercentage ?? obj.remaining_percent ?? obj.remainingPercent
    );
    const used = finitePct(obj.used_pct ?? obj.used_percentage ?? obj.usedPercentage ?? obj.percentage);
    return Number.isFinite(rem) ? rem : Number.isFinite(used) ? Math.max(0, Math.min(100, 100 - used)) : Number.NaN;
  };

  const extractRowReset = (obj) => {
    if (!obj || typeof obj !== "object") return null;
    const r = Number(obj.refreshes_in_seconds ?? obj.refreshesInSeconds ?? obj.reset_in_seconds ?? obj.resetSeconds);
    return Number.isFinite(r) && r > 0 ? r : null;
  };

  const checkObj = (obj) => {
    const resolved = extractRowPct(obj);
    if (Number.isFinite(resolved) && resolved < bestRem) bestRem = resolved;
    const r = extractRowReset(obj);
    if (resetSec === null && r !== null) resetSec = r;
  };

  const usage = node.usage ?? node.model_usage ?? node.modelUsage ?? {};
  const rowArrays = [
    node.model_quota,
    node.modelQuota,
    node.model_quotas,
    node.modelQuotas,
    usage?.model_quota,
    usage?.modelQuota,
    usage?.model_quotas,
    usage?.modelQuotas,
    usage?.models,
  ];

  const rawActiveModel =
    node.modelName ??
    (typeof node.model === "string"
      ? node.model
      : (node.model?.id ?? node.model?.display_name ?? node.model?.displayName ?? node.model?.name ?? ""));
  const normModelKey = (val) => String(val ?? "").trim().toLowerCase().replace(/[_-]+/g, " ").replace(/\s+/g, " ");
  const activeKey = normModelKey(rawActiveModel);

  if (activeKey) {
    let matchedBest = Number.POSITIVE_INFINITY;
    let matchedReset = null;
    for (const arr of rowArrays) {
      if (!Array.isArray(arr)) continue;
      for (const row of arr) {
        if (!row || typeof row !== "object") continue;
        const candidates = [row.id, row.model, row.modelName, row.display_name, row.displayName, row.name]
          .map(normModelKey)
          .filter(Boolean);
        const isMatch = candidates.some((c) => c === activeKey || c.includes(activeKey) || activeKey.includes(c));
        if (!isMatch) continue;
        const resolved = extractRowPct(row);
        if (Number.isFinite(resolved) && resolved < matchedBest) matchedBest = resolved;
        const r = extractRowReset(row);
        if (matchedReset === null && r !== null) matchedReset = r;
      }
    }
    if (Number.isFinite(matchedBest)) {
      return { remainingPct: Math.round(matchedBest * 100) / 100, resetInSeconds: matchedReset };
    }
  }

  checkObj(node);
  for (const arr of rowArrays) {
    if (Array.isArray(arr)) {
      for (const row of arr) checkObj(row);
    }
  }
  const quotaObj = node.quota ?? node.quotas;
  if (quotaObj && typeof quotaObj === "object") {
    for (const k of ["five_hour", "fiveHour", "5h", "weekly", "one_week", "1w"]) {
      checkObj(quotaObj[k]);
    }
  }
  if (!Number.isFinite(bestRem)) return null;
  return { remainingPct: Math.round(bestRem * 100) / 100, resetInSeconds: resetSec };
}

function readFreshQuotaFile(filePath, nowMs) {
  if (!filePath || !existsSync(filePath)) return null;
  try {
    const st = statSync(filePath);
    const parsed = JSON.parse(readFileSync(filePath, "utf8"));
    const tsMs = parseTimestampMs(parsed, st.mtimeMs);
    if (tsMs > 0 && nowMs - tsMs > QUOTA_SNAPSHOT_MAX_AGE_MS) return null;
    const extracted = extractQuotaFromNode(parsed);
    if (!extracted) return null;
    return { ...extracted, tsMs };
  } catch {
    return null;
  }
}

function hasRecordedConsent(repoDir, payload, eventTsMs) {
  if (!repoDir) return false;
  const consentPath = join(repoDir, ".asw", "state", "omniroute_consent.json");
  if (!existsSync(consentPath)) return false;
  try {
    const store = JSON.parse(readFileSync(consentPath, "utf8"));
    const tasks = store?.tasks;
    if (!tasks || typeof tasks !== "object") return false;
    const nowMs = Date.now();
    const candidateIds = [
      payload?.taskId,
      payload?.task_id,
      payload?.conversationId,
      payload?.sessionId,
      "current-task",
    ]
      .filter((v) => typeof v === "string" && v.trim())
      .map((v) => v.trim());
    for (const tid of candidateIds) {
      const rec = tasks[tid];
      if (!rec || typeof rec !== "object") continue;
      if (!["decline_preserve_privacy", "approve_local_only", "approve_free_cloud"].includes(rec.decision)) continue;
      const recMs = parseTimestampMs(rec, 0);
      if (recMs <= 0 || nowMs - recMs <= CONSENT_SUPPRESS_WINDOW_MS || recMs >= eventTsMs) {
        return true;
      }
    }
  } catch {
    return false;
  }
  return false;
}

function checkAndMarkAlertShown(alertPath, dedupKey, nowMs) {
  let state = { entries: {} };
  if (existsSync(alertPath)) {
    try {
      const parsed = JSON.parse(readFileSync(alertPath, "utf8"));
      if (parsed && typeof parsed.entries === "object") state = parsed;
    } catch {
      state = { entries: {} };
    }
  }
  const freshEntries = {};
  for (const [k, ts] of Object.entries(state.entries || {})) {
    if (Number.isFinite(Number(ts)) && nowMs - Number(ts) <= QUOTA_SNAPSHOT_MAX_AGE_MS) {
      freshEntries[k] = Number(ts);
    }
  }
  if (freshEntries[dedupKey]) return true;
  freshEntries[dedupKey] = nowMs;
  const tmpPath = `${alertPath}.${process.pid}.${nowMs}.tmp`;
  try {
    mkdirSync(dirname(alertPath), { recursive: true });
    writeFileSync(tmpPath, `${JSON.stringify({ entries: freshEntries }, null, 2)}\n`, "utf8");
    renameSync(tmpPath, alertPath);
  } catch {
    try {
      unlinkSync(tmpPath);
    } catch {
      // fail-open
    }
  }
  return false;
}

const CZECH_DIACRITIC_RE = /[ěščřžůďťňĚŠČŘŽŮĎŤŇ]/;
const CZECH_KEYWORD_RE =
  /(?<![A-Za-z0-9_\u00c0-\u024f])(?:oprav|vytvo[řr]|p[řr]idej|zkontroluj|spus[ťt]|ud[ěe]lej|kv[óo]ta|úkol|chybu|p[řr]ihl[áa][šs]en[íi]|pros[íi]m|m[ůu][žz]e[šs]|nechci|pou[žz]ij)(?![A-Za-z0-9_\u00c0-\u024f])/i;

function detectPromptLanguage(promptText, payload = {}) {
  const explicit = String(payload?.lang ?? payload?.locale ?? process.env.ASW_UI_LANG ?? "")
    .trim()
    .toLowerCase();
  if (explicit && explicit !== "auto") {
    if (/^(?:cs|cz|czech)(?:[-_]|$)/.test(explicit)) return "cs";
    if (/^(?:en|english)(?:[-_]|$)/.test(explicit)) return "en";
  }
  const text = String(promptText ?? "").trim();
  if (text && (CZECH_DIACRITIC_RE.test(text) || CZECH_KEYWORD_RE.test(text))) {
    return "cs";
  }
  return "en";
}

function buildCriticalQuotaSystemStep(quotaInfo, lang = "en") {
  const remStr = formatPctCompact(quotaInfo.remainingPct);
  const thrStr = formatPctCompact(quotaInfo.thresholdPct);
  const resetStr = formatResetCompact(quotaInfo.resetInSeconds);
  const isCzech = lang === "cs";
  const resetSuffix = resetStr ? (isCzech ? `, reset za ${resetStr}` : `, resets in ${resetStr}`) : "";
  const userMarkdown = isCzech
    ? `Vaše kvóta dosáhla kritického minima (zbývá ${remStr}%${resetSuffix}). Vyberte lokální model, vlastní IP/URL, OmniRoute free model, nebo uložte checkpoint.`
    : `Your quota has reached a critical minimum (${remStr}% remaining${resetSuffix}). Choose a local model, custom IP/URL, OmniRoute free model, or save checkpoint.`;
  const checkLangFlag = isCzech ? " --lang cs" : "";
  const startPhrase = isCzech
    ? "Vaše kvóta dosáhla kritického minima"
    : "Your quota has reached a critical minimum";
  const systemText = [
    `CRITICAL QUOTA MINIMUM (${remStr}% <= ${thrStr}%):`,
    `- Run \`python .antigravity/scripts/omniroute_guard.py --discover-local --json\` and \`python .antigravity/scripts/omniroute_guard.py --check --remaining-pct ${remStr}${checkLangFlag} --json\` immediately.`,
    `- Present \`ask_question\` in the user's task language (default English) before heavy subagents.`,
    `- Start with "${startPhrase}" and offer local, custom IP/URL, free model, or checkpoint; never auto-switch.`,
  ].join("\n");
  return {
    systemMessage: {
      systemMessage: systemText,
      metadata: {
        user_markdown: userMarkdown,
        language: lang,
        critical_quota_detected: true,
        remaining_pct: quotaInfo.remainingPct,
        threshold_pct: quotaInfo.thresholdPct,
        reset_in_seconds: quotaInfo.resetInSeconds ?? null,
      },
    },
  };
}

function evaluateProactiveCriticalQuota(payload, repoDir, promptText = "") {
  if (safeMode(payload)) return null;
  const guardEnv = String(process.env.ASW_CRITICAL_QUOTA_GUARD_ENABLED ?? "").trim().toLowerCase();
  if (guardEnv === "0" || guardEnv === "false" || guardEnv === "no" || guardEnv === "off") return null;

  const envThr = finitePct(process.env.ASW_CRITICAL_QUOTA_PCT);
  const thresholdPct = Number.isFinite(envThr) ? envThr : 3.0;
  const nowMs = Date.now();
  const snapPath =
    String(process.env.ASW_QUOTA_SNAPSHOT_PATH ?? "").trim() || join(homedir(), ".gemini", ".asw-quota-snapshot.json");

  let telemetry = extractQuotaFromNode(payload);
  let eventTsMs = nowMs;
  if (!telemetry) {
    const envRem = finitePct(process.env.ASW_QUOTA_REMAINING_PCT);
    if (Number.isFinite(envRem)) {
      telemetry = { remainingPct: envRem, resetInSeconds: null };
    }
  }
  if (!telemetry) {
    const snapInfo = readFreshQuotaFile(snapPath, nowMs);
    const ckptPath = repoDir ? join(repoDir, ".asw", "state", "quota-exhausted-checkpoint.json") : "";
    const ckptInfo = readFreshQuotaFile(ckptPath, nowMs);
    if (snapInfo && ckptInfo) {
      telemetry = ckptInfo.tsMs >= snapInfo.tsMs ? ckptInfo : snapInfo;
      eventTsMs = telemetry.tsMs;
    } else if (snapInfo || ckptInfo) {
      telemetry = snapInfo || ckptInfo;
      eventTsMs = telemetry.tsMs;
    }
  }

  if (!telemetry || telemetry.remainingPct > thresholdPct) return null;
  if (hasRecordedConsent(repoDir, payload, eventTsMs)) return null;

  const alertPath =
    String(process.env.ASW_QUOTA_ALERT_STATE_PATH ?? "").trim() ||
    join(dirname(snapPath), ".asw-quota-alert-state.json");
  const convKey = String(payload?.conversationId ?? payload?.sessionId ?? payload?.threadId ?? repoDir ?? "default");
  const bucket = telemetry.remainingPct <= 0 ? "0" : telemetry.remainingPct <= 1 ? "1" : "3";
  if (checkAndMarkAlertShown(alertPath, `${convKey}:${bucket}`, nowMs)) return null;

  const lang = detectPromptLanguage(promptText, payload);
  return buildCriticalQuotaSystemStep({ ...telemetry, thresholdPct }, lang);
}

function evaluatePendingRsiProposal(payload, repoDir, promptText = "") {
  if (safeMode(payload)) return null;
  const roots = [repoDir, join(__dirname, "..", "..", "..")].filter(Boolean);
  const seen = new Set();
  let pendingPlan = null;
  for (const root of roots) {
    const plansDir = join(root, ".asw", "plans");
    if (!existsSync(plansDir)) continue;
    try {
      const files = readdirSync(plansDir)
        .filter((f) => /^rsi-\d{4}-\d{2}-\d{2}-sota\.md$/i.test(f))
        .sort()
        .reverse();
      for (const fname of files) {
        const full = join(plansDir, fname);
        if (seen.has(full)) continue;
        seen.add(full);
        const raw = readFileSync(full, "utf8").slice(0, 800);
        if (/^status:\s*draft\b/im.test(raw)) {
          pendingPlan = { slug: fname.replace(/\.md$/i, ""), path: full, root };
          break;
        }
      }
      if (pendingPlan) break;
    } catch {
      // fail-open
    }
  }
  if (!pendingPlan) return null;

  const nowMs = Date.now();
  const alertPath = join(homedir(), ".gemini", ".asw-rsi-alert-state.json");
  const convKey = String(payload?.conversationId ?? payload?.sessionId ?? payload?.threadId ?? repoDir ?? "default");
  if (checkAndMarkAlertShown(alertPath, `rsi:${convKey}:${pendingPlan.slug}`, nowMs)) return null;

  const lang = detectPromptLanguage(promptText, payload);
  const isCzech = lang === "cs";
  const userMarkdown = isCzech
    ? `Nový SOTA RSI návrh čeká na schválení (\`${pendingPlan.slug}\`). Napiš \`start-work ${pendingPlan.slug}\` pro jeho nasazení, nebo jej odmítni.`
    : `New SOTA RSI proposal awaiting your approval (\`${pendingPlan.slug}\`). Run \`start-work ${pendingPlan.slug}\` to implement it, or dismiss.`;
  const systemText = [
    `PENDING HUMAN-GATED RSI SOTA PROPOSAL (${pendingPlan.slug}):`,
    `- A biweekly SOTA research proposal is waiting at \`${pendingPlan.path}\` (status: draft).`,
    `- Briefly inform the user in their language and ask if they want to run \`start-work ${pendingPlan.slug}\` or skip it.`,
  ].join("\n");

  return {
    systemMessage: {
      systemMessage: systemText,
      metadata: {
        user_markdown: userMarkdown,
        rsi_proposal_pending: true,
        slug: pendingPlan.slug,
        plan_path: pendingPlan.path,
      },
    },
  };
}


const isMain =
  Boolean(process.argv[1]) &&
  (resolve(process.argv[1]) === fileURLToPath(import.meta.url) ||
    process.argv[1].endsWith("asw-hook.mjs"));

if (isMain) {
  const payload = readPayload();
  const repoDir = resolveWorkspaceDir(payload);

  if (isSessionStartEvent(payload)) {
    if (safeMode(payload)) {
      process.stdout.write("{}");
    } else {
      const teEnabled = isTokenEconomizerEnabled(repoDir);
      const steps = [];
      if (teEnabled) {
        const rendered = querySessionStartEnvFacts(repoDir);
        if (rendered) {
          steps.push({ systemMessage: { systemMessage: rendered } });
        }
      }
      if (teEnabled || hasExplicitLocalHeliumOptIn()) {
        const localHelium = querySessionStartLocalHelium(repoDir);
        if (localHelium) {
          steps.push({ systemMessage: { systemMessage: localHelium } });
        }
      }
      process.stdout.write(steps.length > 0 ? JSON.stringify({ injectSteps: steps }) : "{}");
    }
  } else {
    const rawPrompt = promptFrom(payload);
    const isSyntheticCascade = SYNTHETIC_MODE_RE.test(rawPrompt);
    const isSubsequentStep = Number(payload.invocationNum) > 1;
    const directive =
      safeMode(payload) || isSubsequentStep || isSyntheticCascade ? "" : directiveFor(rawPrompt, payload, repoDir);
    const pendingLspMsg = safeMode(payload) ? "" : consumePendingLspDiagnostic(repoDir);
    const quotaStep = evaluateProactiveCriticalQuota(payload, repoDir, rawPrompt);
    const rsiStep = isSubsequentStep ? null : evaluatePendingRsiProposal(payload, repoDir, rawPrompt);

    const injectSteps = [];
    if (directive) {
      injectSteps.push({ userMessage: directive });
    }
    if (quotaStep) {
      injectSteps.push(quotaStep);
    }
    if (rsiStep) {
      injectSteps.push(rsiStep);
    }
    const ephParts = [];
    if (pendingLspMsg) ephParts.push(pendingLspMsg);
    if (!directive && !safeMode(payload) && Number(payload.invocationNum) >= 1 && payload.transcriptPath) {
      const nudge = queryTurnGuardNudge(payload.transcriptPath, repoDir);
      if (nudge) ephParts.push(nudge);
    }
    if (ephParts.length > 0) {
      injectSteps.push({ ephemeralMessage: ephParts.join("\n\n") });
    }
    process.stdout.write(injectSteps.length > 0 ? JSON.stringify({ injectSteps }) : "{}");
  }
}
