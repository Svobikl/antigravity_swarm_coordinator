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

"""Optimizer-level Self-Improvement Memory (SIM), coupling guard, TOON retrieval, and RRSI pruner.

Implements root-cause-grouped cross-sweep memory (`arXiv:2611.18856v2`),
`structural_invariant` vs `policy_coupled` transfer compatibility checks,
BM25 + TOON budgeted views (`<= 1,200` tokens, `0` idle overhead), and
RRSI simplicity regularization (`arXiv:2609.24972`).
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import math
import os
import re
import tempfile
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import tree as harness_tree
from .tree import SurfaceSpec

VALID_COUPLING_SCOPES = frozenset({"structural_invariant", "policy_coupled"})

_EFFORT_SUFFIX_RE = re.compile(r"(?:[-:](?:low|medium|high|xhigh))+$", re.IGNORECASE)
_CLAUDE_TIER_RE = re.compile(r"^(claude-[a-z]+)(?:-\d+(?:[.-]\d+)*)?$", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9]+")
_VERDICT_MARKERS = (
    "deterministic_eval_summary",
    "deterministic_eval_result",
    "judge_scope_and_deterministic_status",
    "Judge findings on the rendered result",
    '"passed_count"',
    '"pass_rate"',
    '"test_pass_rate"',
    "Verdict: PASS",
    "Verdict: FAIL",
    "verdict_pass",
    "verdict_fail",
    "Score: 100",
    "Score:",
    "test_pass_rate",
    "passed_count",
    "pass_rate",
    "judge_findings",
)
_VERDICT_RE = re.compile(
    "|".join(re.escape(m) for m in sorted(_VERDICT_MARKERS, key=len, reverse=True)),
    re.IGNORECASE,
)
_SCRIPT_CACHE: dict[str, Any] = {}


def _load_script_module(name: str) -> Any | None:
    """Dynamically load a sibling script module from `<root>/scripts/`."""
    if name in _SCRIPT_CACHE:
        return _SCRIPT_CACHE[name]
    script_path = Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    if not script_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(f"_sim_{name}", script_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _SCRIPT_CACHE[name] = mod
    return mod


def _estimate_tokens(text: str) -> int:
    """Estimate token count via toon_codec/token_economizer with safe fallback."""
    mod = _load_script_module("toon_codec")
    fn = getattr(mod, "estimate_tokens", None) if mod is not None else None
    if callable(fn):
        return int(fn(text))
    if not text:
        return 0
    return max(len(text.split()), (len(text) + 3) // 4)


def _dumps_smart(data: Any, *, name: str = "sim_problems", min_rows: int = 1) -> str:
    """Encode tabular data via toon_codec.dumps_smart with compact JSON fallback."""
    mod = _load_script_module("toon_codec")
    fn = getattr(mod, "dumps_smart", None) if mod is not None else None
    if callable(fn):
        return str(fn(data, name=name, min_rows=min_rows))
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _python_file_ccn(rel_path: str, source: str) -> int:
    """Measure max McCabe CCN of a Python file via ast_metrics_bridge or AST fallback."""
    mod = _load_script_module("ast_metrics_bridge")
    fn = getattr(mod, "_analyze_python_source", None) if mod is not None else None
    if callable(fn):
        record, _ = fn(source, rel_path)
        return int(record.get("complexity", {}).get("cyclomatic", 1))
    return _fallback_python_max_ccn(source)


def _fallback_python_max_ccn(source: str) -> int:
    """Compute max function CCN offline when ast_metrics_bridge is unavailable."""
    try:
        parsed = ast.parse(source)
    except SyntaxError:
        return 1
    branch_types = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)
    best = 1
    for node in ast.walk(parsed):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ccn = 1 + sum(1 for sub in ast.walk(node) if isinstance(sub, branch_types))
            best = max(best, ccn)
    return best


def normalize_root_cause(text: str) -> str:
    """Canonical lowercase underscore key for deterministic root-cause grouping."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")
    return cleaned or "unknown_root_cause"


def deterministic_problem_id(root_cause: str) -> str:
    """Derive a stable problem ID from the normalized root cause."""
    norm = normalize_root_cause(root_cause)
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]
    prefix = norm[:28].rstrip("_") or "cause"
    return f"sim-{prefix}-{digest}"


def infer_model_family(model_id: str) -> str:
    """Normalize a concrete model ID into its canonical transfer family."""
    raw = str(model_id or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("local/"):
        raw = "local:" + raw.split("/", 1)[1]
    elif "/" in raw and not raw.startswith("local:"):
        raw = raw.split("/", 1)[1]
    raw = _EFFORT_SUFFIX_RE.sub("", raw)
    claude_match = _CLAUDE_TIER_RE.match(raw)
    if claude_match:
        return claude_match.group(1)
    return raw


def _validate_coupling_scope(scope: str) -> str:
    norm = str(scope or "structural_invariant").strip()
    if norm not in VALID_COUPLING_SCOPES:
        raise ValueError(
            f"invalid coupling_scope {norm!r}; expected one of {sorted(VALID_COUPLING_SCOPES)}"
        )
    return norm


def _sanitize_sim_text(text: str) -> str:
    """Scrub raw grader-verdict markers case-insensitively from SIM strings."""
    return _VERDICT_RE.sub("[redacted]", str(text or ""))


def _norm_files(files: Sequence[str] | None) -> list[str]:
    if not files:
        return []
    return sorted({str(f).replace("\\", "/").strip() for f in files if str(f).strip()})


def _norm_what(what: str) -> str:
    return " ".join(str(what or "").lower().split())


@dataclass
class SIMAttempt:
    """Single adaptation attempt under a root-cause entry."""

    round: int = 0
    sample: str = ""
    accepted: bool = False
    what: str = ""
    files: list[str] = field(default_factory=list)
    predicted: list[str] = field(default_factory=list)
    fixed: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    passed: int = 0
    total: int = 0
    domain: str = ""
    model_id: str = ""
    model_family: str = ""
    effort_level: str = ""
    reason: str = ""

    def __post_init__(self) -> None:
        self.files = [str(f).replace("\\", "/") for f in self.files]
        self.predicted = [str(x) for x in self.predicted]
        self.fixed = [str(x) for x in self.fixed]
        self.missed = [str(x) for x in self.missed]
        if not self.model_family and self.model_id:
            self.model_family = infer_model_family(self.model_id)

    def to_dict(self) -> dict[str, Any]:
        """Serialize attempt to a JSON-compatible dictionary."""
        return {
            "round": int(self.round),
            "sample": str(self.sample),
            "accepted": bool(self.accepted),
            "what": str(self.what),
            "files": list(self.files),
            "predicted": list(self.predicted),
            "fixed": list(self.fixed),
            "missed": list(self.missed),
            "passed": int(self.passed),
            "total": int(self.total),
            "domain": str(self.domain),
            "model_id": str(self.model_id),
            "model_family": str(self.model_family),
            "effort_level": str(self.effort_level),
            "reason": str(self.reason),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SIMAttempt:
        """Deserialize attempt from a mapping."""
        return cls(
            round=int(raw.get("round", 0)),
            sample=str(raw.get("sample", "")),
            accepted=bool(raw.get("accepted", False)),
            what=str(raw.get("what", "")),
            files=list(raw.get("files") or []),
            predicted=list(raw.get("predicted") or []),
            fixed=list(raw.get("fixed") or []),
            missed=list(raw.get("missed") or []),
            passed=int(raw.get("passed", 0)),
            total=int(raw.get("total", 0)),
            domain=str(raw.get("domain", "")),
            model_id=str(raw.get("model_id", "")),
            model_family=str(raw.get("model_family", "")),
            effort_level=str(raw.get("effort_level", "")),
            reason=str(raw.get("reason", "")),
        )


@dataclass
class SIMProblem:
    """Root-cause-grouped ledger entry m_i = (c_i, [(a_ij, o_ij, p_ij)]_j)."""

    id: str
    name: str
    opened_round: int = 0
    aliases: list[str] = field(default_factory=list)
    coupling_scope: str = "structural_invariant"
    model_family: str = ""
    carried_from: list[str] = field(default_factory=list)
    attempts: list[SIMAttempt] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.coupling_scope = _validate_coupling_scope(self.coupling_scope)
        self.aliases = _dedupe_strings(self.aliases)
        self.carried_from = _dedupe_strings(self.carried_from)

    def to_dict(self) -> dict[str, Any]:
        """Serialize problem and attempts to a JSON-compatible dictionary."""
        return {
            "id": self.id,
            "name": self.name,
            "opened_round": int(self.opened_round),
            "aliases": list(self.aliases),
            "coupling_scope": self.coupling_scope,
            "model_family": self.model_family,
            "carried_from": list(self.carried_from),
            "attempts": [a.to_dict() for a in self.attempts],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SIMProblem:
        """Deserialize problem entry from a mapping."""
        attempts = [SIMAttempt.from_dict(a) for a in (raw.get("attempts") or []) if isinstance(a, Mapping)]
        name = str(raw.get("name", "unknown_root_cause"))
        pid = str(raw.get("id") or deterministic_problem_id(name))
        return cls(
            id=pid,
            name=name,
            opened_round=int(raw.get("opened_round", 0)),
            aliases=list(raw.get("aliases") or []),
            coupling_scope=str(raw.get("coupling_scope", "structural_invariant")),
            model_family=str(raw.get("model_family", "")),
            carried_from=list(raw.get("carried_from") or []),
            attempts=attempts,
        )


def _dedupe_strings(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _attempt_signature(a: SIMAttempt) -> tuple[Any, ...]:
    return (
        a.round,
        a.sample,
        a.accepted,
        _norm_what(a.what),
        tuple(_norm_files(a.files)),
        a.model_id,
    )


def _merge_problem_records(target: SIMProblem, source: SIMProblem) -> None:
    """Merge `source` problem aliases, provenance, and unique attempts into `target`."""
    target.opened_round = min(target.opened_round, source.opened_round)
    target.aliases = _dedupe_strings([*target.aliases, source.name, *source.aliases])
    target.carried_from = _dedupe_strings([*target.carried_from, *source.carried_from])
    if source.coupling_scope == "policy_coupled":
        target.coupling_scope = "policy_coupled"
        if source.model_family:
            target.model_family = source.model_family
    elif not target.model_family and source.model_family:
        target.model_family = source.model_family
    seen_sigs = {_attempt_signature(a) for a in target.attempts}
    for attempt in source.attempts:
        sig = _attempt_signature(attempt)
        if sig not in seen_sigs:
            target.attempts.append(attempt)
            seen_sigs.add(sig)


def _problem_matches_key(problem: SIMProblem, key: str) -> bool:
    if problem.id == key:
        return True
    norm_key = normalize_root_cause(key)
    if normalize_root_cause(problem.name) == norm_key:
        return True
    return any(normalize_root_cause(alias) == norm_key for alias in problem.aliases)


def _source_model_family(problem: SIMProblem) -> str:
    if problem.model_family:
        return infer_model_family(problem.model_family)
    for attempt in reversed(problem.attempts):
        if attempt.model_family or attempt.model_id:
            return infer_model_family(attempt.model_family or attempt.model_id)
    return ""


def _bm25_tokens(text: str) -> list[str]:
    return _WORD_RE.findall(str(text or "").lower())


def _problem_search_text(problem: SIMProblem) -> str:
    parts = [problem.name, *problem.aliases, problem.coupling_scope]
    for a in problem.attempts[-6:]:
        parts.extend([a.what, a.domain, *a.files])
    return " ".join(_sanitize_sim_text(p) for p in parts if p)


def _score_bm25_corpus(problems: Sequence[SIMProblem], query: str) -> list[float]:
    """Compute Okapi BM25 scores for `query` across `problems`."""
    if not problems:
        return []
    q_terms = _bm25_tokens(query)
    if not q_terms:
        return [0.0 for _ in problems]
    docs = [_bm25_tokens(_problem_search_text(p)) for p in problems]
    n_docs = len(docs)
    avgdl = sum(len(d) for d in docs) / max(n_docs, 1)
    df: Counter[str] = Counter()
    tfs = [Counter(d) for d in docs]
    for tf in tfs:
        for term in tf:
            df[term] += 1
    return [_bm25_doc_score(q_terms, tf, len(doc), n_docs, avgdl, df) for doc, tf in zip(docs, tfs)]


def _bm25_doc_score(
    q_terms: Sequence[str],
    tf: Counter[str],
    doc_len: int,
    n_docs: int,
    avgdl: float,
    df: Counter[str],
) -> float:
    k1 = 1.5
    b = 0.75
    norm_len = doc_len / max(avgdl, 1.0)
    score = 0.0
    for term in q_terms:
        freq = tf.get(term, 0)
        if freq == 0:
            continue
        idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
        denom = freq + k1 * (1.0 - b + b * norm_len)
        score += idf * (freq * (k1 + 1.0)) / max(denom, 1e-9)
    return score


def _summarize_avoid(problem: SIMProblem) -> str:
    rejected = [a for a in problem.attempts if not a.accepted]
    if not rejected:
        return ""
    last = rejected[-1]
    files = ",".join(_sanitize_sim_text(f) for f in last.files[:2])
    what = _sanitize_sim_text(last.what)[:44]
    return f"{files}: {what}" if files else what


def _problem_to_toon_row(problem: SIMProblem, compat: Mapping[str, Any], score: float) -> dict[str, Any]:
    last_what = _sanitize_sim_text(problem.attempts[-1].what) if problem.attempts else ""
    acc = sum(1 for a in problem.attempts if a.accepted)
    rej = sum(1 for a in problem.attempts if not a.accepted)
    return {
        "id": _sanitize_sim_text(problem.id),
        "root_cause": _sanitize_sim_text(problem.name)[:72],
        "scope": _sanitize_sim_text(problem.coupling_scope),
        "recal": bool(compat.get("needs_recalibration", False)),
        "acc": acc,
        "rej": rej,
        "last_what": last_what[:64],
        "avoid": _summarize_avoid(problem)[:56],
        "bm25": round(float(score), 3),
    }


def _shrink_single_row(row: dict[str, Any], limit: int) -> dict[str, Any]:
    """Trim longest string columns in a single TOON row until within `limit`."""
    trimmed = dict(row)
    for col in ("last_what", "avoid", "root_cause"):
        val = str(trimmed.get(col, ""))
        if len(val) > limit:
            trimmed[col] = val[:limit]
    return trimmed


def _fit_toon_budget(rows: list[dict[str, Any]], max_tokens: int) -> str:
    """Drop lowest-ranked rows or trim text until TOON view fits `max_tokens`."""
    if not rows:
        return "sim_problems[0]{id,root_cause,scope,recal,acc,rej,last_what,avoid,bm25}:"
    working = [dict(r) for r in rows]
    while len(working) > 1:
        encoded = _dumps_smart(working, name="sim_problems", min_rows=1)
        if _estimate_tokens(encoded) <= max_tokens:
            return encoded
        working.pop()
    for limit in (48, 28, 16, 8):
        encoded = _dumps_smart(working, name="sim_problems", min_rows=1)
        if _estimate_tokens(encoded) <= max_tokens:
            return encoded
        working[0] = _shrink_single_row(working[0], limit)
    encoded = _dumps_smart(working, name="sim_problems", min_rows=1)
    return encoded if _estimate_tokens(encoded) <= max_tokens else ""


def _tree_python_metrics(tree: Mapping[str, str]) -> tuple[int, int, int]:
    """Return (max_ccn, total_ccn, total_python_bytes) across `.py` files in `tree`."""
    max_ccn = 0
    total_ccn = 0
    total_bytes = 0
    for rel, body in sorted(tree.items()):
        if str(rel).endswith(".py"):
            src = str(body)
            ccn = _python_file_ccn(str(rel), src)
            max_ccn = max(max_ccn, ccn)
            total_ccn += ccn
            total_bytes += len(src.encode("utf-8"))
    return max_ccn, total_ccn, total_bytes


def _changed_files(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    all_keys = sorted(set(before) | set(after))
    return [k for k in all_keys if before.get(k) != after.get(k)]


def _rrsi_verdict(
    *,
    cand_always_chars: int,
    cap: int,
    cand_ccn: int,
    max_ccn: int,
    bloat_increased: bool,
    has_fix: bool,
) -> tuple[bool, str]:
    if cand_always_chars > cap:
        return False, "rrsi_always_on_cap_exceeded"
    if cand_ccn > max_ccn:
        return False, "rrsi_ast_ccn_ceiling_exceeded"
    if bloat_increased and not has_fix:
        return False, "rrsi_simplicity_bloat_rejected"
    if bloat_increased:
        return True, "rrsi_positive_gain_accepted"
    return True, "rrsi_no_bloat"


def _log_rrsi_attempt(
    sim_store: SIMStore,
    root_cause: str,
    base_tree: Mapping[str, str],
    candidate_tree: Mapping[str, str],
    *,
    accepted: bool,
    reason: str,
    net_fixed: list[str],
    predicted_tasks: Sequence[str],
    missed_tasks: Sequence[str],
    meta: Mapping[str, Any],
) -> None:
    """Persist an RRSI gate outcome to SIMStore."""
    missed = list(missed_tasks or predicted_tasks) if not accepted else list(missed_tasks)
    sim_store.record_attempt(
        root_cause,
        round=int(meta["round_idx"]),
        sample=str(meta["sample"]),
        accepted=accepted,
        what=str(meta["what"]) or reason,
        files=_changed_files(base_tree, candidate_tree),
        predicted=list(predicted_tasks),
        fixed=net_fixed,
        missed=missed,
        passed=len(net_fixed),
        total=max(len(predicted_tasks), len(net_fixed)),
        domain=str(meta["domain"]),
        model_id=str(meta["model_id"]),
        effort_level=str(meta["effort_level"]),
        coupling_scope=str(meta["coupling_scope"]),
        reason=reason,
    )


def evaluate_rrsi_simplicity_gate(
    surface: SurfaceSpec,
    base_tree: Mapping[str, str],
    candidate_tree: Mapping[str, str],
    *,
    fixed_tasks: Sequence[str] = (),
    predicted_tasks: Sequence[str] = (),
    missed_tasks: Sequence[str] = (),
    sim_store: SIMStore | None = None,
    root_cause: str = "rrsi_complexity_check",
    what: str = "",
    round_idx: int = 0,
    sample: str = "",
    domain: str = "",
    model_id: str = "",
    effort_level: str = "",
    coupling_scope: str = "structural_invariant",
    max_ccn: int = 15,
    always_on_max: int | None = None,
    log_accepted: bool = False,
) -> dict[str, Any]:
    """Enforce RRSI non-bloat regularization on a candidate harness tree."""
    base_always = harness_tree.always_on_text(surface, dict(base_tree))
    cand_always = harness_tree.always_on_text(surface, dict(candidate_tree))
    always_byte_delta = len(cand_always.encode("utf-8")) - len(base_always.encode("utf-8"))
    base_ccn, base_total_ccn, base_py_bytes = _tree_python_metrics(base_tree)
    cand_ccn, cand_total_ccn, cand_py_bytes = _tree_python_metrics(candidate_tree)
    total_ccn_delta = cand_total_ccn - base_total_ccn
    py_byte_delta = cand_py_bytes - base_py_bytes
    net_fixed = [str(t) for t in fixed_tasks if str(t).strip()]
    cap = surface.always_on_max if always_on_max is None else always_on_max

    accepted, reason = _rrsi_verdict(
        cand_always_chars=len(cand_always),
        cap=cap,
        cand_ccn=cand_ccn,
        max_ccn=max_ccn,
        bloat_increased=(
            always_byte_delta > 0
            or (cand_ccn - base_ccn) > 0
            or total_ccn_delta > 0
            or py_byte_delta > 0
        ),
        has_fix=bool(net_fixed),
    )
    if sim_store is not None and (not accepted or log_accepted):
        _log_rrsi_attempt(
            sim_store,
            root_cause,
            base_tree,
            candidate_tree,
            accepted=accepted,
            reason=reason,
            net_fixed=net_fixed,
            predicted_tasks=predicted_tasks,
            missed_tasks=missed_tasks,
            meta={
                "round_idx": round_idx,
                "sample": sample,
                "what": what,
                "domain": domain,
                "model_id": model_id,
                "effort_level": effort_level,
                "coupling_scope": coupling_scope,
            },
        )
    return {
        "accepted": accepted,
        "reason": reason,
        "always_on_byte_delta": always_byte_delta,
        "base_max_ccn": base_ccn,
        "candidate_max_ccn": cand_ccn,
        "ccn_delta": cand_ccn - base_ccn,
        "total_ccn_delta": total_ccn_delta,
        "python_byte_delta": py_byte_delta,
        "fixed_count": len(net_fixed),
    }


def _build_transfer_compat_dict(
    prob: SIMProblem, src_fam: str, act_fam: str
) -> dict[str, Any]:
    """Compute transfer compatibility verdict for structural vs policy-coupled entries."""
    if prob.coupling_scope == "structural_invariant":
        return {
            "problem_id": prob.id,
            "coupling_scope": prob.coupling_scope,
            "source_model_family": src_fam,
            "active_model_family": act_fam,
            "compatible": True,
            "needs_recalibration": False,
            "reason": "structural_invariant",
        }
    same_family = bool(src_fam and act_fam and src_fam == act_fam)
    needs_recal = not same_family and bool(act_fam or src_fam)
    return {
        "problem_id": prob.id,
        "coupling_scope": prob.coupling_scope,
        "source_model_family": src_fam,
        "active_model_family": act_fam,
        "compatible": not needs_recal,
        "needs_recalibration": needs_recal,
        "reason": "same_model_family" if same_family else "model_family_mismatch",
    }


def _resolve_sim_file(path: Path | str) -> Path:
    p = Path(path)
    return (p / "sim.json") if p.is_dir() else p


def _atomic_write_text(dest: Path, text: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".sim_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, dest)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def normalize_paper_id(paper_id: str) -> str:
    """Normalize an arXiv or canonical paper ID by stripping URL prefix and version suffix."""
    raw = str(paper_id or "").strip()
    if "/abs/" in raw:
        raw = raw.rsplit("/abs/", 1)[-1]
    raw = raw.strip().rstrip("/")
    return re.sub(r"v\d+$", "", raw, flags=re.IGNORECASE)


class SIMStore:
    """Persistent root-cause-grouped Self-Improvement Memory across sweeps."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        problems: Sequence[SIMProblem] = (),
        carried_from: Sequence[str] = (),
        seen_paper_ids: Sequence[str] = (),
        external_research: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.path: Path | None = _resolve_sim_file(path) if path is not None else None
        self.problems: list[SIMProblem] = list(problems)
        self.carried_from: list[str] = _dedupe_strings(carried_from)
        self.seen_paper_ids: list[str] = _dedupe_strings(
            [normalize_paper_id(pid) for pid in seen_paper_ids if normalize_paper_id(pid)]
        )
        self.external_research: dict[str, dict[str, Any]] = {
            normalize_paper_id(k): dict(v)
            for k, v in (external_research or {}).items()
            if normalize_paper_id(k) and isinstance(v, Mapping)
        }
        self._lock = threading.RLock()

    def has_seen_paper(self, paper_id: str) -> bool:
        """Return True if `paper_id` (ignoring arXiv version suffix) was already recorded."""
        norm = normalize_paper_id(paper_id)
        if not norm:
            return False
        with self._lock:
            return norm in self.seen_paper_ids or norm in self.external_research

    def mark_paper_seen(
        self,
        paper_id: str,
        *,
        title: str = "",
        url: str = "",
        status: str = "evaluated",
        provenance: str = "external_research",
    ) -> str:
        """Record an external research paper in SIMStore for deduplication across runs."""
        norm = normalize_paper_id(paper_id)
        if not norm:
            raise ValueError("paper_id must be non-empty")
        with self._lock:
            if norm not in self.seen_paper_ids:
                self.seen_paper_ids.append(norm)
            self.external_research[norm] = {
                "paper_id": norm,
                "title": str(title).strip(),
                "url": str(url).strip(),
                "status": str(status).strip() or "evaluated",
                "provenance": str(provenance).strip() or "external_research",
            }
            return norm

    def _find_problem(self, key: str) -> SIMProblem | None:
        for problem in self.problems:
            if _problem_matches_key(problem, key):
                return problem
        return None

    def _find_or_create_problem(
        self,
        root_cause: str,
        *,
        opened_round: int = 0,
        coupling_scope: str = "structural_invariant",
        model_family: str = "",
        aliases: Sequence[str] = (),
    ) -> SIMProblem:
        scope = _validate_coupling_scope(coupling_scope)
        family = infer_model_family(model_family)
        existing = self._find_problem(root_cause)
        if existing is not None:
            if aliases:
                existing.aliases = _dedupe_strings([*existing.aliases, *aliases])
            if scope == "policy_coupled":
                existing.coupling_scope = "policy_coupled"
                if family:
                    existing.model_family = family
            elif not existing.model_family and family:
                existing.model_family = family
            return existing

        prob = SIMProblem(
            id=deterministic_problem_id(root_cause),
            name=str(root_cause).strip() or "unknown_root_cause",
            opened_round=int(opened_round),
            aliases=[a for a in aliases if normalize_root_cause(a) != normalize_root_cause(root_cause)],
            coupling_scope=scope,
            model_family=family,
        )
        self.problems.append(prob)
        return prob

    def merge_alias(self, canonical_or_id: str, alias: str) -> SIMProblem:
        """Bind `alias` to `canonical_or_id` and merge any separate problem matching `alias`."""
        with self._lock:
            target = self._find_or_create_problem(canonical_or_id)
            alias_prob = self._find_problem(alias)
            if alias_prob is not None and alias_prob is not target:
                _merge_problem_records(target, alias_prob)
                self.problems = [p for p in self.problems if p is not alias_prob]
            elif normalize_root_cause(alias) != normalize_root_cause(target.name):
                target.aliases = _dedupe_strings([*target.aliases, alias])
            return target

    def record_attempt(
        self,
        root_cause: str,
        *,
        round: int = 0,
        sample: str = "",
        accepted: bool = False,
        what: str = "",
        files: Sequence[str] = (),
        predicted: Sequence[str] = (),
        fixed: Sequence[str] = (),
        missed: Sequence[str] = (),
        passed: int = 0,
        total: int = 0,
        domain: str = "",
        model_id: str = "",
        model_family: str = "",
        effort_level: str = "",
        coupling_scope: str = "structural_invariant",
        aliases: Sequence[str] = (),
        reason: str = "",
    ) -> SIMProblem:
        """Record an accepted or rejected adaptation attempt under `root_cause`."""
        with self._lock:
            family = infer_model_family(model_family or model_id)
            prob = self._find_or_create_problem(
                root_cause,
                opened_round=round,
                coupling_scope=coupling_scope,
                model_family=family,
                aliases=aliases,
            )
            attempt = SIMAttempt(
                round=round,
                sample=sample,
                accepted=accepted,
                what=what,
                files=list(files),
                predicted=list(predicted),
                fixed=list(fixed),
                missed=list(missed),
                passed=passed,
                total=total,
                domain=domain,
                model_id=model_id,
                model_family=family,
                effort_level=effort_level,
                reason=reason,
            )
            prob.attempts.append(attempt)
            return prob

    def has_prior_rejected_attempt(
        self,
        root_cause: str,
        files: Sequence[str] | None = None,
        what: str | None = None,
    ) -> bool:
        """Return True when a prior rejected attempt matches `(root_cause, files, what)`."""
        prob = self._find_problem(root_cause)
        if prob is None:
            return False
        want_files = _norm_files(files) if files is not None else None
        want_what = _norm_what(what) if what is not None else None
        for attempt in prob.attempts:
            if attempt.accepted:
                continue
            if want_files is not None and _norm_files(attempt.files) != want_files:
                continue
            if want_what is not None and _norm_what(attempt.what) != want_what:
                continue
            return True
        return False

    def check_transfer_compatibility(
        self,
        problem_or_key: SIMProblem | str,
        active_model_id: str = "",
        *,
        active_model_family: str = "",
    ) -> dict[str, Any]:
        """Evaluate whether a SIM entry transfers directly to `active_model_id`."""
        prob = (
            problem_or_key
            if isinstance(problem_or_key, SIMProblem)
            else self._find_problem(problem_or_key)
        )
        if prob is None:
            raise KeyError(f"unknown SIM problem: {problem_or_key!r}")
        src_fam = _source_model_family(prob)
        act_fam = infer_model_family(active_model_family or active_model_id)
        return _build_transfer_compat_dict(prob, src_fam, act_fam)

    def query_problems(
        self,
        query: str,
        *,
        top_k: int = 8,
        active_model_id: str = "",
        active_model_family: str = "",
        exclude_uncalibrated_policy: bool = True,
    ) -> list[dict[str, Any]]:
        """Rank SIM problems via BM25 and apply coupling-scope compatibility checks."""
        if not self.problems:
            return []
        scores = _score_bm25_corpus(self.problems, query)
        ranked: list[tuple[float, int, str, SIMProblem, dict[str, Any]]] = []
        for prob, score in zip(self.problems, scores):
            compat = self.check_transfer_compatibility(
                prob, active_model_id, active_model_family=active_model_family
            )
            if exclude_uncalibrated_policy and compat["needs_recalibration"]:
                continue
            ranked.append((score, len(prob.attempts), prob.id, prob, compat))
        ranked.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return [
            {"problem": prob, "score": score, "compatibility": compat}
            for score, _, _, prob, compat in ranked[: max(1, int(top_k))]
        ]

    def query_toon_view(
        self,
        query: str,
        *,
        top_k: int = 8,
        max_tokens: int = 1200,
        active_model_id: str = "",
        active_model_family: str = "",
        exclude_uncalibrated_policy: bool = True,
    ) -> str:
        """Project top-K BM25 SIM problems into compact TOON within `max_tokens`."""
        hits = self.query_problems(
            query,
            top_k=top_k,
            active_model_id=active_model_id,
            active_model_family=active_model_family,
            exclude_uncalibrated_policy=exclude_uncalibrated_policy,
        )
        rows = [_problem_to_toon_row(h["problem"], h["compatibility"], h["score"]) for h in hits]
        return _fit_toon_budget(rows, max_tokens)

    def evaluate_rrsi_simplicity_gate(
        self,
        surface: SurfaceSpec,
        base_tree: Mapping[str, str],
        candidate_tree: Mapping[str, str],
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delegate RRSI simplicity evaluation while logging rejections into this store."""
        return evaluate_rrsi_simplicity_gate(
            surface, base_tree, candidate_tree, sim_store=self, **kwargs
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize entire SIMStore to a JSON-compatible dictionary."""
        return {
            "version": 1,
            "carried_from": list(self.carried_from),
            "seen_paper_ids": list(self.seen_paper_ids),
            "external_research": {k: dict(v) for k, v in self.external_research.items()},
            "problems": [p.to_dict() for p in self.problems],
        }

    def save(self, path: Path | str | None = None) -> Path:
        """Atomically persist SIMStore as JSON to disk."""
        with self._lock:
            dest = _resolve_sim_file(path) if path is not None else self.path
            if dest is None:
                raise ValueError("SIMStore.save requires a path")
            self.path = dest
            payload = json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"
            _atomic_write_text(dest, payload)
            return dest

    @classmethod
    def load(cls, path: Path | str) -> SIMStore:
        """Load SIMStore from disk (or initialize an empty store if missing)."""
        resolved = _resolve_sim_file(path)
        if not resolved.is_file():
            return cls(resolved)
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        problems = [
            SIMProblem.from_dict(entry)
            for entry in (raw.get("problems") or [])
            if isinstance(entry, Mapping)
        ]
        return cls(
            resolved,
            problems=problems,
            carried_from=list(raw.get("carried_from") or []),
            seen_paper_ids=list(raw.get("seen_paper_ids") or []),
            external_research=raw.get("external_research") or {},
        )

    @classmethod
    def carry_from(cls, source_path: Path | str, dest_path: Path | str) -> SIMStore:
        """Carry root-cause problems and attempts from a prior sweep into a new sweep."""
        src_file = _resolve_sim_file(source_path)
        src_store = cls.load(src_file)
        dst_file = _resolve_sim_file(dest_path)
        dst_store = cls.load(dst_file) if dst_file.is_file() else cls(dst_file)
        src_marker = str(src_file)
        dst_store.carried_from = _dedupe_strings(
            [*dst_store.carried_from, *src_store.carried_from, src_marker]
        )
        dst_store.seen_paper_ids = _dedupe_strings(
            [*dst_store.seen_paper_ids, *src_store.seen_paper_ids]
        )
        for pid, meta in src_store.external_research.items():
            dst_store.external_research.setdefault(pid, dict(meta))
        for prob in src_store.problems:
            carried_copy = SIMProblem.from_dict(prob.to_dict())
            carried_copy.carried_from = _dedupe_strings([*carried_copy.carried_from, src_marker])
            existing = dst_store._find_problem(carried_copy.id) or dst_store._find_problem(carried_copy.name)
            if existing is None:
                dst_store.problems.append(carried_copy)
            else:
                _merge_problem_records(existing, carried_copy)
        dst_store.save(dst_file)
        return dst_store


__all__ = [
    "SIMAttempt",
    "SIMProblem",
    "SIMStore",
    "VALID_COUPLING_SCOPES",
    "deterministic_problem_id",
    "evaluate_rrsi_simplicity_gate",
    "infer_model_family",
    "normalize_root_cause",
]
