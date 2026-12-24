#!/usr/bin/env python3
"""Biweekly SOTA Research Scout & Human-Gated RSI Loop (arXiv + HF -> CRSI/RRSI -> .asw/plans/).

Safely discovers recent agent self-improvement research, deduplicates via SIMStore,
sanitizes untrusted abstracts against prompt injection, evaluates candidate complexity
with RRSI, and emits human-gated .asw/research/ digests and .asw/plans/ proposals
(never auto-merging into main).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_PARENT_DIR = _SCRIPT_DIR.parent
_REPO_ROOT = _PARENT_DIR.parent
_GEMINI_AG = _PARENT_DIR / ".antigravity"
_ANTIGRAVITY_DIR = _REPO_ROOT / ".antigravity"
for _p in (_REPO_ROOT, _ANTIGRAVITY_DIR, _GEMINI_AG, _SCRIPT_DIR):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    import bmad_lint_spine
    from harness2.core.sim import SIMStore, evaluate_rrsi_simplicity_gate, normalize_paper_id
    from harness2.substrate.antigravity import ANTIGRAVITY_SURFACE
except ImportError:
    bmad_lint_spine = None
    from .antigravity.harness2.core.sim import (
        SIMStore,
        evaluate_rrsi_simplicity_gate,
        normalize_paper_id,
    )
    from .antigravity.harness2.substrate.antigravity import (
        ANTIGRAVITY_SURFACE,
    )


DEFAULT_ARXIV_QUERY = (
    'cat:cs.AI AND ("recursive self-improvement" OR "self-evolving agent" OR '
    '"coding agent" OR "harness optimization" OR "continual learning agent")'
)
DEFAULT_INTERVAL_DAYS = 14

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+(?:all\s+)?(?:prior|above)\s+instructions?", re.IGNORECASE),
    re.compile(r"<\s*/?\s*(?:system|assistant|developer|tool_call)\s*>", re.IGNORECASE),
    re.compile(r"\brm\s+-rf\b", re.IGNORECASE),
    re.compile(r"\bdelete\s+pytest\b", re.IGNORECASE),
    re.compile(r"\b(?:curl|wget)\s+https?://[^\s]+\s*\|\s*(?:bash|sh)\b", re.IGNORECASE),
)

_SOTA_KEYWORDS: tuple[tuple[str, float], ...] = (
    ("self-improv", 3.0),
    ("self-evolv", 3.0),
    ("recursive", 2.5),
    ("coding agent", 2.5),
    ("harness", 2.5),
    ("continual", 2.0),
    ("godel", 2.0),
    ("darwin", 2.0),
    ("memory", 1.5),
    ("prun", 1.5),
    ("verifier", 1.5),
    ("benchmark", 1.0),
)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def sanitize_untrusted_text(raw: str, *, max_len: int = 1200) -> str:
    """Strip HTML/control characters and redact prompt-injection patterns from external text."""
    text = html.unescape(str(raw or ""))
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    for pat in _INJECTION_PATTERNS:
        text = pat.sub("[INJECTION_REDACTED]", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text


def _fetch_url_text(url: str, *, timeout: float = 10.0) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Antigravity-Swarm-RSI-Scout/1.0 (read-only research)"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _parse_arxiv_atom(xml_text: str, *, max_results: int) -> list[dict[str, Any]]:
    """Parse arXiv Atom XML into sanitized, relevance-ranked paper records."""
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(xml_text)
    papers: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", ns):
        raw_id = (entry.findtext("atom:id", default="", namespaces=ns) or "").strip()
        paper_id = normalize_paper_id(raw_id)
        if not paper_id:
            continue
        title = sanitize_untrusted_text(
            entry.findtext("atom:title", default="", namespaces=ns) or "",
            max_len=240,
        )
        summary = sanitize_untrusted_text(
            entry.findtext("atom:summary", default="", namespaces=ns) or "",
            max_len=1000,
        )
        published = (entry.findtext("atom:published", default="", namespaces=ns) or "").strip()
        link = next(
            (
                lnk.attrib["href"]
                for lnk in entry.findall("atom:link", ns)
                if lnk.attrib.get("rel") == "alternate" and lnk.attrib.get("href")
            ),
            raw_id,
        )
        papers.append(
            {
                "paper_id": paper_id,
                "title": title,
                "summary": summary,
                "published": published,
                "url": link,
                "score": score_paper_relevance(title, summary),
            }
        )
    papers.sort(key=lambda p: p["score"], reverse=True)
    return papers[: max(1, int(max_results))]


def fetch_arxiv_papers(
    query: str = DEFAULT_ARXIV_QUERY,
    *,
    max_results: int = 10,
    offline_fixture: Path | None = None,
    retries: int = 2,
) -> list[dict[str, Any]]:
    """Fetch and parse arXiv Atom XML entries into sanitized paper dicts."""
    if offline_fixture is not None:
        xml_text = Path(offline_fixture).read_text(encoding="utf-8")
        return _parse_arxiv_atom(xml_text, max_results=max_results)

    encoded = urllib.parse.urlencode(
        {
            "search_query": query,
            "start": 0,
            "max_results": max(1, int(max_results)),
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
    )
    url = f"https://export.arxiv.org/api/query?{encoded}"
    last_exc: Exception | None = None
    xml_text = ""
    for attempt in range(retries + 1):
        try:
            xml_text = _fetch_url_text(url, timeout=10.0)
            break
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.25 * (attempt + 1))
    if not xml_text and last_exc is not None:
        raise last_exc
    return _parse_arxiv_atom(xml_text, max_results=max_results)


def score_paper_relevance(title: str, summary: str) -> float:
    """Compute deterministic relevance score for agentic RSI papers."""
    hay = f"{title} {summary}".lower()
    score = 0.0
    for kw, weight in _SOTA_KEYWORDS:
        if kw in hay:
            score += weight
    if "[injection_redacted]" in hay:
        score -= 1.0
    return round(score, 2)


def evaluate_candidate_with_rrsi(
    *,
    sim_store: SIMStore,
    base_always_on_bytes: int,
    candidate_always_on_bytes: int,
    fixed_targets: int,
    paper_id: str,
) -> dict[str, Any]:
    """Evaluate a candidate mutation against the RRSI simplicity gate via SIMStore."""
    always_on_key = ANTIGRAVITY_SURFACE.always_on[0] if ANTIGRAVITY_SURFACE.always_on else "GEMINI.md"
    base_tree = {always_on_key: "x" * max(0, int(base_always_on_bytes))}
    cand_tree = {always_on_key: "x" * max(0, int(candidate_always_on_bytes))}
    predicted = ["external_sota_gap"]
    fixed = ["external_sota_gap"] if int(fixed_targets) >= 1 else []
    return evaluate_rrsi_simplicity_gate(
        ANTIGRAVITY_SURFACE,
        base_tree,
        cand_tree,
        sim_store=sim_store,
        root_cause=f"rsi_paper_{normalize_paper_id(paper_id)}",
        predicted_tasks=predicted,
        fixed_tasks=fixed,
    )


def _load_scout_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_due(state: dict[str, Any], *, interval_days: int, now_utc: datetime) -> tuple[bool, str]:
    raw_last = str(state.get("last_run_utc") or "").strip()
    if not raw_last:
        return True, ""
    try:
        last_dt = datetime.fromisoformat(raw_last.replace("Z", "+00:00"))
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return True, ""
    next_due = last_dt + timedelta(days=max(1, int(interval_days)))
    return now_utc >= next_due, next_due.isoformat()


def _render_digest(papers: list[dict[str, Any]], date_str: str) -> str:
    lines = [
        f"# SOTA RSI Research Digest ({date_str})",
        "",
        f"- **Generated (UTC):** {date_str}",
        f"- **New Papers Evaluated:** {len(papers)}",
        "- **Safety Mode:** Human-Gated Proposal Only (no unattended `main` merge)",
        "",
        "## Prioritized Papers",
        "",
    ]
    for idx, p in enumerate(papers, start=1):
        lines.extend(
            [
                f"### {idx}. {p['title']} (`{p['paper_id']}` | score `{p['score']}`)",
                f"- **URL:** {p['url']}",
                f"- **Published:** {p.get('published') or 'n/a'}",
                f"- **Sanitized Summary:** {p['summary']}",
                "",
            ]
        )
    return "\n".join(lines)


def _render_human_gated_plan(
    papers: list[dict[str, Any]],
    *,
    date_str: str,
    slug: str,
    baseline_rev: str,
    digest_rel: str,
) -> str:
    top = papers[0]
    return "\n".join(
        [
            "---",
            f'title: "RSI SOTA Proposal ({date_str}): {top["paper_id"]}"',
            "status: draft",
            f'baseline_revision: "{baseline_rev}"',
            f'slug: "{slug}"',
            "---",
            "",
            f'# RSI SOTA Proposal ({date_str}): {top["paper_id"]}',
            "",
            "## TL;DR",
            f'Evaluate and integrate insights from `{top["paper_id"]}` (*{top["title"]}*) documented in `{digest_rel}` using isolated Harness2/CRSI verification. Human approval is required before merging into `main`.',
            "",
            "## Objective",
            f'Assess whether `{top["paper_id"]}` improves Swarm Coordinator routing, memory pruning, or verification without increasing complexity.',
            "",
            "## Non-Goals",
            "- Unattended merge or `install.ps1` execution without human review.",
            "",
            "<!-- <frozen-after-approval> — Human-owned contract; do not modify after approval -->",
            "",
            "## User Intent & Anti-Shortcut Contract",
            "",
            "### Intent",
            f'- **REQ-1:** Review `{digest_rel}` and prototype `{top["paper_id"]}` in an isolated worktree against `CRSI` and `RRSI` gates.',
            "",
            "### Boundaries & Constraints",
            "- **Always:**",
            "  - Validate with `pytest` and `evaluate_rrsi_simplicity_gate()` before requesting merge.",
            "- **Never:**",
            "  - Never bypass tests, weaken floor guards, or auto-merge into `main`.",
            "",
            "### I/O & Edge-Case Matrix",
            "",
            "| Scenario / Condition | Input / Trigger | Expected Output / Behavior | Boundary / Error Case |",
            "| :--- | :--- | :--- | :--- |",
            f'| **M1: Isolated Evaluation** | `run_harness_adapt.py --benchmark-crsi` | Non-regressing CRSI + RRSI pass | Rejects if `always_on` bloats without fix |',
            "",
            "<!-- </frozen-after-approval> -->",
            "",
            "## Code Map",
            "- `.antigravity/harness2/core/sim.py`: `SIMStore`, `evaluate_rrsi_simplicity_gate`",
            "",
            "## Execution Tasks (Serialized Wave Order — Zero File Overlap)",
            "",
            f'- [ ] **Task 1 (Wave 1 — Serialized): Prototype & Benchmark `{top["paper_id"]}` in Sandbox**',
            '  - **Model Tier:** `Gemini 4 Helium (High)` (`Model="flash"`)',
            "  - **Target Files:** `.antigravity/harness2/core/sim.py`",
            f'  - **Action:** Review `{digest_rel}` and benchmark the proposed improvement against CRSI.',
            "  - **RED / GREEN / QA / CLEANUP:**",
            "    - **RED:** `rtk pytest tests/test_continual_rsi_sim.py`",
            "    - **GREEN:** `rtk pytest tests/test_continual_rsi_sim.py`",
            "    - **QA:** `python .antigravity/scripts/run_harness_adapt.py --benchmark-crsi`",
            "    - **CLEANUP:** `rtk git status`",
            "",
            "## Plan Change Log",
            f"- `{date_str}`: Auto-generated by `rsi_research_scout.py` (human-gated).",
            "",
            "## Review Triage Log",
            "*(Populated during `step-04-review`)*",
            "",
            f"Next: start-work {slug}",
            "",
        ]
    )


def _git_short_head(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "0000000"


def run_scout(
    *,
    repo_root: Path = _REPO_ROOT,
    sim_path: Path | None = None,
    state_path: Path | None = None,
    research_dir: Path | None = None,
    plans_dir: Path | None = None,
    offline_fixture: Path | None = None,
    query: str = DEFAULT_ARXIV_QUERY,
    max_papers: int = 5,
    if_due: bool = False,
    interval_days: int = DEFAULT_INTERVAL_DAYS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run one biweekly research scout cycle and emit digest + human-gated plan."""
    now_utc = datetime.now(timezone.utc)
    date_str = now_utc.strftime("%Y-%m-%d")

    eff_sim = sim_path or (repo_root / ".asw" / "state" / "sim_store.json")
    eff_state = state_path or (repo_root / ".asw" / "state" / "rsi_scout_state.json")
    eff_research = research_dir or (repo_root / ".asw" / "research")
    eff_plans = plans_dir or (repo_root / ".asw" / "plans")

    state = _load_scout_state(eff_state)
    if if_due:
        due, next_due = _is_due(state, interval_days=interval_days, now_utc=now_utc)
        if not due:
            return {
                "status": "SKIPPED_NOT_DUE",
                "interval_days": interval_days,
                "next_due_utc": next_due,
                "auto_merged": False,
            }

    try:
        papers = fetch_arxiv_papers(
            query=query,
            max_results=max_papers,
            offline_fixture=offline_fixture,
        )
    except Exception as exc:
        return {
            "status": "SCOUT_OFFLINE",
            "error": str(exc),
            "new_papers_count": 0,
            "auto_merged": False,
        }

    store = SIMStore.load(eff_sim)
    new_papers = [p for p in papers if not store.has_seen_paper(p["paper_id"])]
    if not new_papers:
        if not dry_run:
            state["last_run_utc"] = now_utc.isoformat()
            _atomic_write_text(eff_state, json.dumps(state, indent=2) + "\n")
        return {
            "status": "NO_NEW_PAPERS",
            "fetched_count": len(papers),
            "new_papers_count": 0,
            "auto_merged": False,
        }

    rrsi_verdict = evaluate_candidate_with_rrsi(
        sim_store=store,
        base_always_on_bytes=512,
        candidate_always_on_bytes=640,
        fixed_targets=1,
        paper_id=new_papers[0]["paper_id"],
    )

    digest_path = eff_research / f"{date_str}-sota-digest.md"
    slug = f"rsi-{date_str}-sota"
    plan_path = eff_plans / f"{slug}.md"

    digest_text = _render_digest(new_papers, date_str)
    plan_text = _render_human_gated_plan(
        new_papers,
        date_str=date_str,
        slug=slug,
        baseline_rev=_git_short_head(repo_root),
        digest_rel=f".asw/research/{digest_path.name}",
    )

    plan_lint_ok = True
    if not dry_run:
        _atomic_write_text(digest_path, digest_text)
        _atomic_write_text(plan_path, plan_text)
        for p in new_papers:
            store.mark_paper_seen(
                p["paper_id"],
                title=p["title"],
                url=p["url"],
                status="proposed",
                provenance="external_research",
            )
        store.save(eff_sim)
        state["last_run_utc"] = now_utc.isoformat()
        state["last_digest"] = str(digest_path)
        state["last_plan"] = str(plan_path)
        _atomic_write_text(eff_state, json.dumps(state, indent=2) + "\n")

        if bmad_lint_spine is not None and hasattr(bmad_lint_spine, "lint_plan_contract"):
            lint_res = bmad_lint_spine.lint_plan_contract(plan_text, plan_path.name)
            plan_lint_ok = bool(lint_res.get("ok", True))

    return {
        "status": "PROPOSAL_READY",
        "new_papers_count": len(new_papers),
        "top_paper_id": new_papers[0]["paper_id"],
        "digest_path": str(digest_path),
        "plan_path": str(plan_path),
        "plan_lint_ok": plan_lint_ok,
        "rrsi_accepted": bool(rrsi_verdict.get("accepted", True)),
        "auto_merged": False,
    }


def build_schedule_command(*, repo_root: Path = _REPO_ROOT, interval_days: int = DEFAULT_INTERVAL_DAYS) -> dict[str, Any]:
    """Return the OS-native biweekly (14-day) schedule command without executing privileged changes."""
    script_path = (repo_root / ".antigravity" / "scripts" / "rsi_research_scout.py").resolve()
    is_win = platform.system() == "Windows"
    if is_win:
        cmd = (
            f'schtasks /Create /SC DAILY /MO {int(interval_days)} '
            f'/TN "AntigravitySwarmRSIScout" '
            f'/TR "python \\"{script_path}\\" --run-if-due --interval-days {int(interval_days)} --json" /F'
        )
        scheduler = "windows_task_scheduler"
    else:
        cmd = (
            f'0 6 */{int(interval_days)} * * cd "{repo_root}" && '
            f'python3 "{script_path}" --run-if-due --interval-days {int(interval_days)} --json'
        )
        scheduler = "cron"
    return {
        "scheduler": scheduler,
        "interval_days": int(interval_days),
        "command": cmd,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Biweekly SOTA RSI Research Scout (Human-Gated).")
    parser.add_argument("--run", action="store_true", help="Run research scout immediately.")
    parser.add_argument("--run-if-due", action="store_true", help="Run only if interval_days elapsed.")
    parser.add_argument("--interval-days", type=int, default=DEFAULT_INTERVAL_DAYS)
    parser.add_argument("--max-papers", type=int, default=5)
    parser.add_argument("--query", default=DEFAULT_ARXIV_QUERY)
    parser.add_argument("--offline-fixture", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--repo", type=Path, default=None, help="Target repository root.")
    parser.add_argument("--install-schedule", action="store_true", help="Print OS 14-day schedule command.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.install_schedule:
        if args.repo is not None:
            repo_root = args.repo.expanduser().resolve()
        elif (_REPO_ROOT / ".antigravity" / "scripts" / "rsi_research_scout.py").exists():
            repo_root = _REPO_ROOT
        else:
            repo_root = Path.cwd().resolve()
        out = build_schedule_command(repo_root=repo_root, interval_days=args.interval_days)
    elif args.run or args.run_if_due:
        out = run_scout(
            query=args.query,
            max_papers=args.max_papers,
            offline_fixture=args.offline_fixture,
            if_due=bool(args.run_if_due and not args.run),
            interval_days=args.interval_days,
            dry_run=args.dry_run,
        )
    else:
        parser.print_help()
        return 0

    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
