#!/usr/bin/env node

import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { redactSecrets, safeMode } from "./asw-redact.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const MAX_AUTO_CONTINUES = 3;
const ACTIVE_PLAN_WINDOW_MS = 6 * 60 * 60 * 1000; // 6 hours
const TELEMETRY_COMPLETE_WINDOW_MS = 30 * 60 * 1000; // 30 minutes
const IGNORED_PLAN_NAMES = new Set(["deferred-work.md"]);
const INACTIVE_PLAN_STATUSES = new Set([
  "done",
  "completed",
  "deferred",
  "archived",
  "cancelled",
  "canceled",
]);
const SKIP_COMPLETED_TELEMETRY_STATUSES = new Set([
  "deferred",
  "archived",
  "cancelled",
  "canceled",
  "draft",
  "ready-for-dev",
]);
const TERMINAL_STATE_STATUS_RE = /^(?:orchestration\s+complete|complete(?:d)?|done|cancell?ed|failed|aborted|stopped|expired)$/i;
const USER_WAITING_RE =
  /\?(?:["'`*_)\]]+)?\s*$|ask_question|chceš|mám pokračovat|\bwould you like\b|\bshould i\b|\bplease confirm\b|\bapprove\b|\bORCHESTRATION COMPLETE\b/i;
const PREMATURE_PROMISE_RE =
  /(?:^|[\r\n.!?:]\s*|,\s+)(?:spouštím|nyní\s+(?:opravím|implementuji|spustím|provedu|ověřím)|teď\s+(?:spustím|opravím|implementuji|provedu|ověřím)|čekám na dokončení|running tests\b|now i(?:'ll| will)\b|next i(?:'ll| will)\b|proceeding to\b)/i;
const QUOTA_EXHAUSTION_ERROR_RE =
  /\b(?:http(?:\/[0-9.]+)?\s+)?429(?:\s+too\s+many\s+requests)?\b|\btoo\s+many\s+requests\b|\bresource_exhausted\b|\binsufficient_quota\b|\bquota_exhausted\b|\byour\s+quota\s+has\s+reached\b|\bindividual\s+quota\s+reached\b|\bsubscription_limit_reached\b/i;

function activePlanNameForCheckpoint(cwd) {
  try {
    const stateInfo = readStartWorkState(cwd);
    if (stateInfo?.isFresh && !stateInfo.isTerminal && stateInfo.planName) {
      return stateInfo.planName;
    }
    const plansDir = join(cwd, ".asw", "plans");
    if (!existsSync(plansDir)) return "";
    const files = readdirSync(plansDir)
      .filter((f) => f.endsWith(".md") && !IGNORED_PLAN_NAMES.has(f.toLowerCase()))
      .map((f) => ({ name: f, fullPath: join(plansDir, f), mtimeMs: statSync(join(plansDir, f)).mtimeMs }))
      .sort((a, b) => b.mtimeMs - a.mtimeMs);
    for (const candidate of files) {
      const fm = extractFrontmatterStatus(readFileSync(candidate.fullPath, "utf8"));
      if (!INACTIVE_PLAN_STATUSES.has(fm)) return candidate.name;
    }
  } catch {
    return "";
  }
  return "";
}

function captureQuotaExhaustedCheckpoint(payload, cwd) {
  if (String(payload?.terminationReason ?? "").trim().toUpperCase() !== "ERROR") return;
  const rawErr = payload?.error ?? payload?.errorMessage ?? payload?.message ?? "";
  const errText = typeof rawErr === "string" ? rawErr : JSON.stringify(rawErr ?? "");
  if (!errText || !QUOTA_EXHAUSTION_ERROR_RE.test(errText)) return;
  const stateDir = join(cwd, ".asw", "state");
  const targetPath = join(stateDir, "quota-exhausted-checkpoint.json");
  const tmpPath = `${targetPath}.${process.pid}.${Date.now()}.tmp`;
  const checkpoint = {
    version: 1,
    ts: Date.now(),
    recorded_at: new Date().toISOString(),
    termination_reason: "ERROR",
    exhaustion_detected: true,
    critical_quota_detected: true,
    remaining_pct: 0,
    active_plan: activePlanNameForCheckpoint(cwd),
    error: redactSecrets(errText).slice(0, 500),
  };
  try {
    mkdirSync(stateDir, { recursive: true });
    writeFileSync(tmpPath, `${JSON.stringify(checkpoint, null, 2)}\n`, "utf8");
    renameSync(tmpPath, targetPath);
  } catch {
    try {
      unlinkSync(tmpPath);
    } catch {
      // fail-open
    }
  }
}

function pickFreshestCandidate(candidates, capabilityMarker = "") {
  let bestPath = null;
  let bestCap = -1;
  let bestMtimeMs = -1;
  for (const c of candidates) {
    if (!c || !existsSync(c)) continue;
    try {
      const st = statSync(c);
      const mtimeMs = Number.isFinite(st?.mtimeMs) ? st.mtimeMs : 0;
      let capRank = 2;
      if (capabilityMarker && Number.isFinite(st?.size) && st.size >= 8192) {
        try {
          capRank = readFileSync(c, "utf8").includes(capabilityMarker) ? 2 : 1;
        } catch {
          capRank = 1;
        }
      }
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

function foldTranscriptOnStop(payload, repoDir) {
  const envVal = String(process.env.ASW_TOKEN_ECONOMIZER_ENABLED ?? "").trim().toLowerCase();
  if (envVal === "0" || envVal === "false" || envVal === "no" || envVal === "off") return;
  const transcriptPath = payload?.transcriptPath;
  if (typeof transcriptPath !== "string" || !transcriptPath.trim() || !existsSync(transcriptPath)) return;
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
  const tePath = pickFreshestCandidate(candidates);
  if (!tePath) return;
  try {
    spawnSync(
      process.platform === "win32" ? "python" : "python3",
      [tePath, "--fold", transcriptPath, "--repo", repoDir, "--json"],
      { timeout: 1500, encoding: "utf8" }
    );
  } catch {
    // fail-open
  }
}

function resolveWorkspaceCwd(payload) {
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

function readPayload() {
  try {
    const raw = readFileSync(0, "utf8");
    return raw.trim() ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function extractFrontmatterStatus(content) {
  const clean = String(content ?? "").replace(/^\uFEFF/, "");
  const fmMatch = clean.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/);
  if (!fmMatch) return "";
  const statusMatch = fmMatch[1].match(/^[ \t]*status:[ \t]*(.+)$/im);
  if (!statusMatch) return "";
  let val = statusMatch[1].trim();
  if ((val.startsWith('"') && val.includes('"', 1)) || (val.startsWith("'") && val.includes("'", 1))) {
    const quote = val[0];
    val = val.slice(1, val.indexOf(quote, 1));
  } else {
    val = val.replace(/\s+#.*$/, "").replace(/^#.*$/, "");
  }
  return val.trim().replace(/^["']|["']$/g, "").trim().toLowerCase();
}

function readStartWorkState(cwd) {
  const stateDir = join(cwd, ".asw", "start-work");
  const guardFile = join(stateDir, ".stop-guard.json");
  if (existsSync(guardFile)) {
    try {
      const gst = statSync(guardFile);
      if (Date.now() - gst.mtimeMs > ACTIVE_PLAN_WINDOW_MS) {
        unlinkSync(guardFile);
      }
    } catch {
      // ignore cleanup errors
    }
  }

  const stateFile = join(stateDir, "state.json");
  if (!existsSync(stateFile)) return null;
  try {
    const st = statSync(stateFile);
    const parsed = JSON.parse(readFileSync(stateFile, "utf8"));
    const rawStatus = String(parsed?.status ?? "").trim();
    const statePlan = typeof parsed?.plan === "string" && parsed.plan.trim()
      ? basename(parsed.plan.trim())
      : "";
    return {
      isFresh: Date.now() - st.mtimeMs <= ACTIVE_PLAN_WINDOW_MS,
      isTerminal: TERMINAL_STATE_STATUS_RE.test(rawStatus),
      hasStatus: Boolean(rawStatus),
      planName: statePlan,
    };
  } catch {
    return null;
  }
}

function isPlanTerminalInState(stateInfo, candidateName) {
  if (!stateInfo || !stateInfo.isFresh) return false;
  if (!stateInfo.isTerminal) return false;
  return !stateInfo.planName || stateInfo.planName === candidateName;
}

function isStartWorkActiveForPlan(cwd, candidateName, frontmatterStatus, stateInfo = readStartWorkState(cwd)) {
  if (isPlanTerminalInState(stateInfo, candidateName)) {
    return false;
  }
  if (
    stateInfo &&
    stateInfo.isFresh &&
    stateInfo.hasStatus &&
    !stateInfo.isTerminal &&
    (!stateInfo.planName || stateInfo.planName === candidateName)
  ) {
    return true;
  }
  return frontmatterStatus === "in-progress";
}

function findUncheckedActivePlan(cwd) {
  try {
    const stateInfo = readStartWorkState(cwd);
    const plansDir = join(cwd, ".asw", "plans");
    if (!existsSync(plansDir)) return null;

    const files = readdirSync(plansDir)
      .filter((f) => f.endsWith(".md"))
      .map((f) => {
        const fullPath = join(plansDir, f);
        const st = statSync(fullPath);
        return { name: f, fullPath, mtimeMs: st.mtimeMs };
      })
      .sort((a, b) => b.mtimeMs - a.mtimeMs);

    const nowMs = Date.now();
    for (const candidate of files) {
      if (nowMs - candidate.mtimeMs > ACTIVE_PLAN_WINDOW_MS) break;
      if (IGNORED_PLAN_NAMES.has(candidate.name.toLowerCase())) continue;
      if (isPlanTerminalInState(stateInfo, candidate.name)) continue;

      const content = readFileSync(candidate.fullPath, "utf8");
      const frontmatterStatus = extractFrontmatterStatus(content);
      if (INACTIVE_PLAN_STATUSES.has(frontmatterStatus)) continue;

      // Only enforce continuation when at least one item is already checked (- [x]) or start-work is active
      // for this specific plan, so we don't force execution during a pure planning phase before user approval.
      const checkedMatches = content.match(/^[ \t]*-\s+\[[xX]\]\s+/gm) || [];
      const uncheckedMatches = content.match(/^[ \t]*-\s+\[ \]\s+.+$/gm) || [];
      const unresolvedTriageMatches = (content.match(/^[ \t]*-\s*\[(?:intent_gap|bad_plan|patch)\][^\r\n]*$/gim) || [])
        .filter((line) => !/\b(?:RESOLVED|REVERTED|DONE|FIXED)\b/i.test(line));
      const startWorkActive = isStartWorkActiveForPlan(cwd, candidate.name, frontmatterStatus, stateInfo);

      if ((uncheckedMatches.length > 0 || unresolvedTriageMatches.length > 0) && (checkedMatches.length > 0 || startWorkActive)) {
        const stateDir = join(cwd, ".asw", "start-work");
        const guardFile = join(stateDir, ".stop-guard.json");
        const signature = `${candidate.name}:${checkedMatches.length}:${uncheckedMatches.length}:${unresolvedTriageMatches.length}`;
        let guard = { signature: "", count: 0 };
        if (existsSync(guardFile)) {
          try {
            guard = JSON.parse(readFileSync(guardFile, "utf8"));
          } catch {
            guard = { signature: "", count: 0 };
          }
        }
        if (guard.signature === signature) {
          if (guard.count >= MAX_AUTO_CONTINUES) {
            return null; // Prevent infinite loop if genuinely waiting on user decision/blocker
          }
          guard.count += 1;
        } else {
          guard = { signature, count: 1 };
        }
        mkdirSync(stateDir, { recursive: true });
        writeFileSync(guardFile, JSON.stringify(guard, null, 2), "utf8");

        return {
          planName: candidate.name,
          uncheckedCount: uncheckedMatches.length,
          checkedCount: checkedMatches.length,
          unresolvedTriageCount: unresolvedTriageMatches.length,
          nextItem: uncheckedMatches.length > 0 ? uncheckedMatches[0].trim() : unresolvedTriageMatches[0].trim(),
        };
      }
    }
  } catch {
    return null;
  }
  return null;
}

function isTokenEconomizerActive() {
  const envVal = String(process.env.ASW_TOKEN_ECONOMIZER_ENABLED ?? "").trim().toLowerCase();
  return !(envVal === "0" || envVal === "false" || envVal === "no" || envVal === "off");
}

function listFreshCompletedPlanCandidates(cwd, nowMs) {
  const plansDir = join(cwd, ".asw", "plans");
  if (!existsSync(plansDir)) return [];
  return readdirSync(plansDir)
    .filter((f) => f.endsWith(".md") && !IGNORED_PLAN_NAMES.has(f.toLowerCase()))
    .map((f) => {
      const fullPath = join(plansDir, f);
      return { name: f, fullPath, mtimeMs: statSync(fullPath).mtimeMs };
    })
    .sort((a, b) => b.mtimeMs - a.mtimeMs)
    .filter((c) => nowMs - c.mtimeMs <= TELEMETRY_COMPLETE_WINDOW_MS);
}

function countCompletedItemsIfClean(content) {
  const frontmatterStatus = extractFrontmatterStatus(content);
  if (SKIP_COMPLETED_TELEMETRY_STATUSES.has(frontmatterStatus)) return 0;
  const checkedMatches = content.match(/^[ \t]*-\s+\[[xX]\]\s+/gm) || [];
  const uncheckedMatches = content.match(/^[ \t]*-\s+\[ \]\s+.+$/gm) || [];
  const unresolvedTriage = (content.match(/^[ \t]*-\s*\[(?:intent_gap|bad_plan|patch)\][^\r\n]*$/gim) || [])
    .filter((line) => !/\b(?:RESOLVED|REVERTED|DONE|FIXED)\b/i.test(line));
  if (checkedMatches.length > 0 && uncheckedMatches.length === 0 && unresolvedTriage.length === 0) {
    return checkedMatches.length;
  }
  return 0;
}

function isFreshModelUsageReceipt(cwd, planMtimeMs, nowMs) {
  const receiptPath = join(cwd, ".asw", "state", "last-model-usage-report.json");
  if (!existsSync(receiptPath)) return false;
  try {
    const st = statSync(receiptPath);
    const parsed = JSON.parse(readFileSync(receiptPath, "utf8"));
    if (String(parsed?.scope ?? "").trim().toLowerCase() !== "both") return false;
    const rawTs = Number(parsed?.ts);
    const receiptTsMs = Number.isFinite(rawTs) && rawTs > 0
      ? (rawTs > 1e11 ? rawTs : rawTs * 1000)
      : st.mtimeMs;
    return receiptTsMs >= Math.floor(planMtimeMs) && nowMs - receiptTsMs <= TELEMETRY_COMPLETE_WINDOW_MS;
  } catch {
    return false;
  }
}

function parseTranscriptLine(line) {
  if (!line) return null;
  try {
    const parsed = JSON.parse(line);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

function transcriptHasRenderedModelTable(payload) {
  const transcriptPath = payload?.transcriptPath;
  if (typeof transcriptPath !== "string" || !transcriptPath.trim() || !existsSync(transcriptPath)) {
    return false;
  }
  try {
    const rows = readFileSync(transcriptPath, "utf8")
      .split(/\r?\n/)
      .map(parseTranscriptLine)
      .filter(Boolean);
    let startIdx = 0;
    for (let i = rows.length - 1; i >= 0; i -= 1) {
      const rowType = String(rows[i].type ?? "").toUpperCase();
      const rowRole = String(rows[i].role ?? "").toUpperCase();
      if (rowType === "USER_INPUT" || rowRole === "USER_INPUT") {
        startIdx = i + 1;
        break;
      }
    }
    for (let i = startIdx; i < rows.length; i += 1) {
      if (String(rows[i].type ?? "").toUpperCase() !== "PLANNER_RESPONSE") continue;
      const body = String(rows[i].content ?? rows[i].text ?? "");
      if (body.includes("| Model | Backend | Calls |")) return true;
    }
    return false;
  } catch {
    return false;
  }
}

function isPlanTelemetrySatisfied(cwd, payload, planMtimeMs, nowMs) {
  return isFreshModelUsageReceipt(cwd, planMtimeMs, nowMs) || transcriptHasRenderedModelTable(payload);
}

function claimOneShotTelemetryGuard(cwd, signature, nowMs) {
  const stateDir = join(cwd, ".asw", "state");
  const guardPath = join(stateDir, ".telemetry-stop-guard.json");
  let guard = { seen: {} };
  if (existsSync(guardPath)) {
    try {
      const parsed = JSON.parse(readFileSync(guardPath, "utf8"));
      if (parsed && typeof parsed.seen === "object" && parsed.seen !== null) {
        guard = { seen: { ...parsed.seen } };
      }
    } catch {
      guard = { seen: {} };
    }
  }
  if (guard.seen[signature]) return false;
  guard.seen[signature] = nowMs;
  const tmpPath = `${guardPath}.${process.pid}.${nowMs}.tmp`;
  try {
    mkdirSync(stateDir, { recursive: true });
    writeFileSync(tmpPath, `${JSON.stringify(guard, null, 2)}\n`, "utf8");
    renameSync(tmpPath, guardPath);
    return true;
  } catch {
    try {
      unlinkSync(tmpPath);
    } catch {
      // fail-open
    }
    return false;
  }
}

function findCompletedPlanMissingTelemetry(cwd, payload) {
  if (!isTokenEconomizerActive()) return null;
  try {
    const nowMs = Date.now();
    for (const candidate of listFreshCompletedPlanCandidates(cwd, nowMs)) {
      const checkedCount = countCompletedItemsIfClean(readFileSync(candidate.fullPath, "utf8"));
      if (checkedCount === 0) continue;
      if (isPlanTelemetrySatisfied(cwd, payload, candidate.mtimeMs, nowMs)) {
        return null;
      }
      const signature = `${candidate.name}:${checkedCount}`;
      return claimOneShotTelemetryGuard(cwd, signature, nowMs) ? { planName: candidate.name } : null;
    }
  } catch {
    return null;
  }
  return null;
}

function isWatchdogEnabled() {
  const envVal = String(process.env.ASW_WATCHDOG_ENABLED ?? "").trim().toLowerCase();
  return !(envVal === "0" || envVal === "false" || envVal === "no" || envVal === "off");
}

function readLastPlannerResponseText(transcriptPath) {
  if (typeof transcriptPath !== "string" || !transcriptPath.trim() || !existsSync(transcriptPath)) {
    return "";
  }
  try {
    const rows = readFileSync(transcriptPath, "utf8")
      .split(/\r?\n/)
      .map(parseTranscriptLine)
      .filter(Boolean);
    for (let i = rows.length - 1; i >= 0; i -= 1) {
      if (String(rows[i].type ?? "").toUpperCase() !== "PLANNER_RESPONSE") continue;
      const body = rows[i].content ?? rows[i].text ?? "";
      return typeof body === "string" ? body : JSON.stringify(body);
    }
  } catch {
    return "";
  }
  return "";
}

function isUserWaitingText(text) {
  const trimmed = String(text ?? "").trim();
  return Boolean(trimmed && USER_WAITING_RE.test(trimmed));
}

function isPrematurePromiseText(text) {
  const trimmed = String(text ?? "").trim();
  if (!trimmed || isUserWaitingText(trimmed)) return false;
  return PREMATURE_PROMISE_RE.test(trimmed.slice(-400));
}

function sliceHash(text) {
  return createHash("sha256").update(String(text ?? "").slice(-500)).digest("hex").slice(0, 16);
}

function readWatchdogGuardRecord(guardPath, nowMs) {
  if (!existsSync(guardPath)) return { signature: "", count: 0, ts: nowMs };
  try {
    const st = statSync(guardPath);
    const parsed = JSON.parse(readFileSync(guardPath, "utf8"));
    const ts = Number.isFinite(Number(parsed?.ts)) ? Number(parsed.ts) : st.mtimeMs;
    if (nowMs - ts > ACTIVE_PLAN_WINDOW_MS) {
      return { signature: "", count: 0, ts: nowMs };
    }
    return {
      signature: String(parsed?.signature ?? ""),
      count: Number.isFinite(Number(parsed?.count)) ? Number(parsed.count) : 0,
      ts,
    };
  } catch {
    return { signature: "", count: 0, ts: nowMs };
  }
}

function claimWatchdogStopGuard(cwd, signature, nowMs = Date.now(), maxContinues = 2) {
  if (maxContinues <= 0) return false;
  const stateDir = join(cwd, ".asw", "state");
  const guardPath = join(stateDir, ".watchdog-stop-guard.json");
  const prev = readWatchdogGuardRecord(guardPath, nowMs);
  let nextCount = 1;
  if (prev.signature === signature) {
    if (prev.count >= maxContinues) return false;
    nextCount = prev.count + 1;
  }
  const nextGuard = { signature, count: nextCount, ts: nowMs };
  const tmpPath = `${guardPath}.${process.pid}.${nowMs}.tmp`;
  try {
    mkdirSync(stateDir, { recursive: true });
    writeFileSync(tmpPath, `${JSON.stringify(nextGuard, null, 2)}\n`, "utf8");
    renameSync(tmpPath, guardPath);
    return true;
  } catch {
    try {
      unlinkSync(tmpPath);
    } catch {
      // fail-open
    }
    return false;
  }
}

function resolveWatchdogScript(repoDir) {
  const candidates = [
    join(__dirname, "watchdog_check.py"),
    repoDir ? join(repoDir, ".antigravity", "scripts", "watchdog_check.py") : "",
    repoDir ? join(repoDir, "core_framework", "scripts", "watchdog_check.py") : "",
    join(__dirname, "..", "..", "..", "core_framework", "scripts", "watchdog_check.py"),
    join(__dirname, "..", "..", "..", ".antigravity", "scripts", "watchdog_check.py"),
    join(process.cwd(), ".antigravity", "scripts", "watchdog_check.py"),
    join(process.cwd(), "core_framework", "scripts", "watchdog_check.py"),
    join(homedir(), ".gemini", "scripts", "watchdog_check.py"),
    join(homedir(), ".gemini", ".antigravity", "scripts", "watchdog_check.py"),
  ].filter(Boolean);
  return pickFreshestCandidate(candidates);
}

function runWatchdogCheck(cwd) {
  const scriptPath = resolveWatchdogScript(cwd);
  if (!scriptPath) return null;
  try {
    const res = spawnSync(
      process.platform === "win32" ? "python" : "python3",
      [scriptPath, "--check", "--repo", cwd, "--json"],
      { timeout: 2000, encoding: "utf8" }
    );
    if (res.error || res.status !== 0 || !res.stdout) return null;
    const parsed = JSON.parse(res.stdout);
    const rawTargets = Array.isArray(parsed)
      ? parsed
      : parsed?.targets ?? parsed?.subagents ?? parsed?.results ?? [];
    return Array.isArray(rawTargets) ? rawTargets : null;
  } catch {
    return null;
  }
}

function readFreshActiveWave(cwd, nowMs) {
  const wavePath = join(cwd, ".asw", "state", "active-wave.json");
  if (!existsSync(wavePath)) return null;
  try {
    const st = statSync(wavePath);
    if (nowMs - st.mtimeMs > ACTIVE_PLAN_WINDOW_MS) return null;
    const parsed = JSON.parse(readFileSync(wavePath, "utf8"));
    if (!parsed || typeof parsed !== "object") return null;
    const waveStatus = String(parsed.status ?? "").trim().toLowerCase();
    if (waveStatus !== "in_progress" && waveStatus !== "active") return null;
    return parsed;
  } catch {
    return null;
  }
}

function targetLabel(target) {
  const raw = target?.target_id ?? target?.id ?? target?.subagent_id ?? target?.target ?? target?.name ?? "subagent";
  return String(raw).trim() || "subagent";
}

function targetState(target) {
  return String(target?.state ?? target?.status ?? "").trim();
}

function inspectActiveWaveLease(cwd, nowMs) {
  const wave = readFreshActiveWave(cwd, nowMs);
  if (!wave) return null;
  const waveId = String(wave.wave_id ?? wave.id ?? "unknown").trim() || "unknown";
  const phase = String(wave.phase ?? "unknown").trim() || "unknown";
  const hasSubagents = Array.isArray(wave.subagent_ids) && wave.subagent_ids.length > 0;
  let subStateSig = "none";
  let reason = `Watchdog Active-Wave Gate: Wave '${waveId}' (phase '${phase}') is still in_progress. Complete the wave, hand off the result, or mark it completed/waiting_on_user.`;

  if (hasSubagents) {
    const targets = runWatchdogCheck(cwd);
    if (!targets) return null;
    if (targets.some((t) => targetState(t) === "ACTIVE_WORKING")) return null;
    subStateSig = targets.map((t) => `${targetLabel(t)}=${targetState(t)}`).join(",") || "none";
    const actionable = targets.find((t) => {
      const st = targetState(t);
      return st === "COMPLETED_SILENT_HANDOFF" || st === "STALLED_NO_PROGRESS";
    });
    if (actionable) {
      const excerpt = redactSecrets(String(actionable.tail_excerpt ?? "")).replace(/\s+/g, " ").trim().slice(0, 200);
      reason = `Watchdog Active-Wave Gate: Wave '${waveId}' (phase '${phase}') target '${targetLabel(actionable)}' is ${targetState(actionable)}. Tail excerpt: "${excerpt}". Recover, hand off the result, or mark it completed/waiting_on_user.`;
    }
  }

  const sig = `wave:${waveId}:${phase}:${subStateSig}`;
  return claimWatchdogStopGuard(cwd, sig, nowMs, 2) ? { reason } : null;
}

function inspectWatchdogStopContinuation(cwd, payload) {
  if (!isWatchdogEnabled()) return null;
  const lastText = readLastPlannerResponseText(payload?.transcriptPath);
  if (isUserWaitingText(lastText)) return null;

  const nowMs = Date.now();
  const waveRecovery = inspectActiveWaveLease(cwd, nowMs);
  if (waveRecovery) return waveRecovery;

  const isIdleStop = payload?.fullyIdle === true || payload?.terminationReason === "NO_TOOL_CALL";
  if (!isIdleStop || !isPrematurePromiseText(lastText)) return null;
  if (!claimWatchdogStopGuard(cwd, `promise:${sliceHash(lastText)}`, nowMs, 2)) return null;
  return {
    reason:
      "Watchdog Premature-Stop Recovery: Last response ended with an interim action promise while fully idle without invoking the next tool. Execute the promised next step or deliver the final verified result now.",
  };
}

const payload = readPayload();
const cwd = resolveWorkspaceCwd(payload);

if (
  safeMode(payload) ||
  payload.fullyIdle === false ||
  payload.continuationActive === true ||
  (payload.terminationReason && payload.terminationReason !== "NO_TOOL_CALL")
) {
  if (!safeMode(payload) && payload.terminationReason === "ERROR") {
    captureQuotaExhaustedCheckpoint(payload, cwd);
  }
  // When fullyIdle === false, continuationActive === true, or terminationReason is USER_CANCELED/ERROR/MAX_INVOCATIONS,
  // never override termination or inject continuation.
  process.stdout.write(JSON.stringify({ decision: "" }));
} else {
  const unfinishedPlan = findUncheckedActivePlan(cwd);
  if (unfinishedPlan) {
    const gateLabel = unfinishedPlan.unresolvedTriageCount > 0 && unfinishedPlan.uncheckedCount === 0
      ? `BMAD Review Triage Gate: Active plan '.asw/plans/${unfinishedPlan.planName}' has ${unfinishedPlan.unresolvedTriageCount} unresolved [intent_gap]/[bad_plan]/[patch] finding(s) in Review Triage Log.`
      : `Zero-Unchecked-Plan Gate: Active plan '.asw/plans/${unfinishedPlan.planName}' still has ${unfinishedPlan.uncheckedCount} unchecked task(s) (${unfinishedPlan.checkedCount} completed).`;
    process.stdout.write(JSON.stringify({
      decision: "continue",
      reason: `${gateLabel} Next item: "${unfinishedPlan.nextItem}". Dispatch Gemini 4 Helium (High) to complete and verify remaining items or explicitly log a blocker.`,
    }));
  } else {
    if (payload.terminationReason === "NO_TOOL_CALL" || payload.fullyIdle === true) {
      foldTranscriptOnStop(payload, cwd);
    }
    const missingTelemetry = findCompletedPlanMissingTelemetry(cwd, payload);
    if (missingTelemetry) {
      process.stdout.write(JSON.stringify({
        decision: "continue",
        reason: `Mandatory Per-Model Token Telemetry Gate: Plan '.asw/plans/${missingTelemetry.planName}' completed without printing per-model token usage. Run 'python .antigravity/scripts/token_economizer.py --model-usage-report --scope both --repo .' and render the Markdown per-model token usage table directly in your final response.`,
      }));
    } else {
      const watchdogContinuation = inspectWatchdogStopContinuation(cwd, payload);
      if (watchdogContinuation) {
        process.stdout.write(JSON.stringify({
          decision: "continue",
          reason: watchdogContinuation.reason,
        }));
      } else {
        process.stdout.write(JSON.stringify({ decision: "" }));
      }
    }
  }
}
