#!/usr/bin/env python3
"""System 1 Local Decision Model (Laya) Integration for Autonomous Routing & Triage.

Provides sub-40ms bounded routing decisions (Mode 0-5 classification, Quad-Model tier
routing, UI verification detection, active skill budget selection, and review triage)
using the local NandhaKishorM/laya engine or zero-latency (< 5ms) calibrated bilingual (CZ/EN) fallback.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


DEFAULT_DECISION_CONFIG: dict[str, object] = {
    "enabled": True,
    "prefer_gpu": True,
    "min_free_vram_mib": 2048,
    "min_total_vram_mib": 4096,
    "cpu_threads": 12,
    "flush_denormal": True,
    "preferred_checkpoint": "multilingual",
    "compact_question_schema": True,
    "use_local_snapshot_fastload": True,
    "use_daemon": True,
    "auto_start_daemon": True,
    "server_url": "http://127.0.0.1:8766",
    "daemon_timeout_sec": 1.8,
    "adaptive_effort_enabled": True,
    "local_helium_auto": True,
    "local_llm_urls": [],
}


def get_decision_config_path(target_dir: Path | None = None) -> Path:
    """Resolve the path for decision_config.json."""
    if target_dir:
        return target_dir / "decision_config.json"
    workspace_cfg = Path.cwd() / ".antigravity" / "decision_config.json"
    if workspace_cfg.parent.is_dir():
        return workspace_cfg
    global_cfg = Path.home() / ".gemini" / "decision_config.json"
    return global_cfg


def load_decision_config() -> dict[str, object]:
    """Load decision configuration from disk and environment variables."""
    cfg = dict(DEFAULT_DECISION_CONFIG)
    # Layered merge: global defaults first, then workspace overrides.
    candidates = [
        Path.home() / ".gemini" / ".antigravity" / "decision_config.json",
        Path.home() / ".gemini" / "decision_config.json",
        Path(__file__).resolve().parent.parent / "decision_config.json",
        Path.cwd() / ".antigravity" / "decision_config.json",
    ]
    seen: set[Path] = set()
    for c in candidates:
        try:
            resolved = c.resolve()
        except Exception:
            resolved = c
        if resolved in seen:
            continue
        seen.add(resolved)
        if c.is_file():
            try:
                data = json.loads(c.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cfg.update(data)
            except Exception:
                pass

    env_val = os.environ.get("ASW_DECISION_MODEL_ENABLED")
    if env_val is not None:
        s = env_val.strip().lower()
        if s in ("0", "false", "no", "off"):
            cfg["enabled"] = False
        elif s in ("1", "true", "yes", "on"):
            cfg["enabled"] = True

    adaptive_env = os.environ.get("ASW_ADAPTIVE_EFFORT_ENABLED")
    if adaptive_env is not None:
        s = adaptive_env.strip().lower()
        if s in ("0", "false", "no", "off"):
            cfg["adaptive_effort_enabled"] = False
        elif s in ("1", "true", "yes", "on"):
            cfg["adaptive_effort_enabled"] = True

    helium_env = os.environ.get("ASW_LOCAL_HELIUM_AUTO")
    if helium_env is not None and helium_env.strip():
        s = helium_env.strip().lower()
        if s in ("0", "false", "no", "off", "disabled"):
            cfg["local_helium_auto"] = False
        elif s in ("1", "true", "yes", "on"):
            cfg["local_helium_auto"] = True

    urls_env = os.environ.get("ASW_LOCAL_LLM_URLS")
    if urls_env is not None:
        cfg["local_llm_urls"] = [u.strip() for u in re.split(r"[,;]+", urls_env) if u.strip()]

    return cfg


def save_decision_config(updates: dict[str, object], target_path: Path | None = None) -> Path:
    """Save updates to decision_config.json."""
    cfg = load_decision_config()
    cfg.update(updates)
    dest = target_path or get_decision_config_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(cfg, indent=2) + "\n"
    dest.write_text(rendered, encoding="utf-8", newline="\n")
    gemini_cfg = Path.home() / ".gemini" / "decision_config.json"
    if dest != gemini_cfg and gemini_cfg.parent.is_dir():
        try:
            gemini_cfg.write_text(rendered, encoding="utf-8", newline="\n")
        except Exception:
            pass
    return dest


def select_optimal_device(
    *,
    min_free_vram_mib: int = 2048,
    min_total_vram_mib: int = 4096,
    min_compute_cap: float = 7.0,
    nvidia_smi_output: str | None = None,
) -> dict[str, object]:
    """Inspect GPU hardware to select 'cuda' vs 'cpu'.

    Selects 'cuda' ONLY when:
      1. free_vram_mib >= min_free_vram_mib (2048 MiB)
      2. total_vram_mib >= min_total_vram_mib (4096 MiB)
      3. compute_cap >= min_compute_cap (7.0, Volta/Turing/Ampere/Ada/Blackwell)

    On GPUs like GTX 1060 3GB (Pascal compute 6.1, ~600 MiB free, 3072 MiB total),
    automatically selects 'cpu' (max_loaded=1) to prevent CUDA OOM or PCIe thrashing.
    """
    raw_csv = nvidia_smi_output
    if raw_csv is None:
        if platform.system() == "Darwin":
            return {
                "device": "cpu",
                "max_loaded": 1,
                "gpu_name": None,
                "total_vram_mib": None,
                "free_vram_mib": None,
                "compute_cap": None,
                "reason": "darwin_no_nvidia_cuda",
            }
        try:
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,memory.free,compute_cap",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if res.returncode == 0:
                raw_csv = res.stdout.strip()
        except Exception:
            raw_csv = None

    if not raw_csv or not raw_csv.strip():
        return {
            "device": "cpu",
            "max_loaded": 1,
            "gpu_name": None,
            "total_vram_mib": None,
            "free_vram_mib": None,
            "compute_cap": None,
            "reason": "no_cuda_or_smi_failed",
        }

    first_line = raw_csv.strip().splitlines()[0]
    parts = [p.strip() for p in first_line.split(",")]
    if len(parts) < 4:
        return {
            "device": "cpu",
            "max_loaded": 1,
            "gpu_name": parts[0] if parts else None,
            "total_vram_mib": None,
            "free_vram_mib": None,
            "compute_cap": None,
            "reason": "unrecognized_smi_format",
        }

    gpu_name = parts[0]
    try:
        total_vram = int(float(parts[1]))
        free_vram = int(float(parts[2]))
        compute_cap = float(parts[3])
    except (ValueError, IndexError):
        return {
            "device": "cpu",
            "max_loaded": 1,
            "gpu_name": gpu_name,
            "total_vram_mib": None,
            "free_vram_mib": None,
            "compute_cap": None,
            "reason": "unrecognized_smi_numbers",
        }

    is_sufficient = (
        free_vram >= min_free_vram_mib
        and total_vram >= min_total_vram_mib
        and compute_cap >= min_compute_cap
    )

    if is_sufficient:
        max_loaded = 2 if total_vram >= 16384 else 1
        return {
            "device": "cuda",
            "max_loaded": max_loaded,
            "gpu_name": gpu_name,
            "total_vram_mib": total_vram,
            "free_vram_mib": free_vram,
            "compute_cap": compute_cap,
            "reason": "sufficient_vram",
        }
    else:
        return {
            "device": "cpu",
            "max_loaded": 1,
            "gpu_name": gpu_name,
            "total_vram_mib": total_vram,
            "free_vram_mib": free_vram,
            "compute_cap": compute_cap,
            "reason": "insufficient_vram_or_pascal_fp16",
        }


LEGACY_SKILL_CATALOG_KEYWORDS: dict[str, list[str]] = {
    "fastapi-pro": ["fastapi", "uvicorn", "pydantic", "rest api", "endpoint"],
    "playwright-skill": ["playwright", "browser", "e2e", "gui", "web test"],
    "quant-analyst": ["quant", "alpha", "trading", "sharpe", "backtest", "portfolio"],
    "risk-metrics-calculation": ["risk", "var", "cvar", "drawdown", "volatility"],
    "frontend-design": ["frontend", "css", "html", "design", "layout", "vzhled"],
    "react-patterns": ["react", "component", "hook", "jsx", "tsx", "state"],
    "postgres-best-practices": ["postgres", "postgresql", "sql", "migration", "index"],
    "sql-pro": ["sql", "query", "database", "databáze", "schema"],
    "docker-expert": ["docker", "container", "dockerfile", "compose"],
    "odoo-module-developer": ["odoo", "erp", "module", "qweb"],
    "obs-memory": ["obsidian", "vault", "memory", "paměť", "note"],
    "agent-memory": ["agent-memory", "episodic", "recall", "zkušenosti"],
    "ui-ux-designer": ["ui", "ux", "dashboard", "graf", "prohlížeč", "rozhraní"],
    "asw-test-gui": ["asw-test-gui", "gui test", "screen test", "native app"],
    "test-driven-development": ["tdd", "test", "red green", "unit test", "testy"],
    "rtk-token-killer": ["rtk", "token", "cli proxy", "git status", "pytest"],
    "software-architect": ["architect", "architecture", "design", "architektura"],
    "compliance-maintainability-reviewer": ["review", "lint", "compliance", "revize"],
    "opposition-reviewer": ["opus", "opposition", "adversarial", "falsify"],
    "systematic-debugging": ["debug", "crash", "chyba", "hang", "bug", "traceback"],
    "python-pro": ["python", "pytest", "asyncio", "pydantic"],
    "typescript-pro": ["typescript", "ts", "node", "npm"],
    "context-hub": [
        "context-hub", "context hub", "chub", "annotate",
        "stripe", "openai", "anthropic", "supabase", "cloudflare",
        "webhook", "oauth", "graphql", "rest api", "rest client",
        "endpoint", "third-party", "external api", "library docs",
        "api docs", "api", "sdk", "aws",
    ],
    "omniroute": ["omniroute", "free model", "free models", "subscription exhausted", "quota fallback", "došla subscription", "free modely", "vyčerpaná kvóta", "20128"],
}

CORE_SKILL_CATALOG_KEYWORDS: dict[str, list[str]] = {
    "fastapi-pro": ["fastapi", "uvicorn", "pydantic", "rest api", "endpoint", "endpoints"],
    "playwright-skill": ["playwright", "browser", "e2e", "gui", "web test", "web tests", "prohlížeč", "prohlížeči"],
    "quant-analyst": ["quant", "quantitative", "kvantitativní", "alpha", "trading", "sharpe", "backtest", "backtesting", "portfolio"],
    "risk-metrics-calculation": ["risk", "risk metrics", "var", "cvar", "drawdown", "drawdownu", "volatility", "volatilita", "riziko"],
    "frontend-design": ["frontend", "css", "html", "tailwind", "scss", "sass", "layout", "vzhled", "design"],
    "react-patterns": ["react", "jsx", "tsx", "usestate", "useeffect", "redux", "nextjs", "next.js", "component", "components", "hook", "hooks", "komponenta", "komponenty", "state"],
    "postgres-best-practices": ["postgres", "postgresql", "pgvector", "psycopg", "asyncpg", "alembic", "psql", "sql", "migration", "migrations", "migrace", "index", "indexes", "vacuum"],
    "sql-pro": ["sql", "query", "queries", "database", "databáze", "databázi", "schema", "cte", "dotaz", "dotazy"],
    "docker-expert": ["docker", "container", "containers", "kontejner", "kontejnery", "dockerfile", "docker compose", "compose"],
    "odoo-module-developer": ["odoo", "erp", "qweb", "ir.model", "module"],
    "obs-memory": ["obsidian", "vault", "paměť", "paměti", "wikilink", "memory", "note", "notes", "poznámka", "poznámky"],
    "agent-memory": ["agent-memory", "episodic", "recall", "zkušenosti"],
    "ui-ux-designer": ["ui", "ux", "dashboard", "dashboardu", "graf", "grafy", "prohlížeč", "prohlížeči", "rozhraní", "wireframe", "usability"],
    "asw-test-gui": ["asw-test-gui", "gui test", "screen test", "native app"],
    "test-driven-development": ["tdd", "test", "tests", "testing", "red green", "unit test", "unit tests", "testy", "testů", "otestuj"],
    "rtk-token-killer": ["rtk", "rtk-token-killer", "cli proxy", "token reduction", "token killer", "token"],
    "software-architect": ["architect", "architecture", "architektura", "architekturu", "design"],
    "compliance-maintainability-reviewer": ["review", "lint", "linter", "compliance", "revize", "revizi"],
    "opposition-reviewer": ["opus", "opposition", "adversarial", "falsify"],
    "systematic-debugging": ["debug", "debugging", "crash", "pád", "chyba", "chybu", "chyby", "chyb", "hang", "bug", "bugs", "traceback", "ladění"],
    "python-pro": ["python", "pythonu", "pytest", "asyncio", "pydantic"],
    "typescript-pro": ["typescript", "ts", "node", "nodejs", "npm"],
    "context-hub": [
        "context-hub", "context hub", "chub", "annotate",
        "stripe", "openai", "anthropic", "supabase", "cloudflare",
        "webhook", "oauth", "graphql", "rest api", "rest client",
        "endpoint", "third-party", "external api", "library docs",
        "api docs", "sdk docs", "api", "sdk", "aws",
    ],
    "rust-pro": ["rust", "rustu", "cargo", "tokio", "serde", "crate", "crates", "rustc", "clippy", "rustlang", "borrow checker"],
    "golang-pro": ["golang", "go", "goroutine", "goroutines", "go.mod", "go test", "go build", "gopath", "gin-gonic", "go-chi"],
    "cpp-pro": ["c++", "cpp", "cmake", "raii", "std::", "clang", "g++", "msvc", "c++20", "c++23", "c++17", "vcpkg", "conan"],
    "kubernetes-architect": ["kubernetes", "k8s", "helm", "kubectl", "helm chart", "ingress", "argocd", "gitops", "kustomize", "statefulset", "pod", "pods"],
    "terraform-skill": ["terraform", "tfstate", "tfvars", "hcl", "iac", "infrastructure as code", "opentofu", "terraform plan", "terraform apply"],
    "security-auditor": ["security", "vulnerability", "vulnerabilities", "owasp", "cve", "devsecops", "xss", "csrf", "sqli", "sql injection", "penetration", "hardening", "security audit", "bezpečnost", "bezpečnostní", "zranitelnost", "zranitelnosti"],
    "polars": ["polars", "lazyframe", "parquet", "scan_parquet", "pl.dataframe", "dataframe", "dataframes"],
    "pptx-official": ["pptx", "powerpoint", "powerpointu", "pitch deck", "slide deck", "slide", "slides", "prezentace", "prezentaci", "slidy", "slidů"],
    "gdpr-data-handling": ["gdpr", "pii", "anonymization", "anonymize", "anonymizaci", "anonymizace", "osobní údaje", "osobních údajů", "data retention", "dsr", "subject access", "consent", "privacy", "soukromí", "ochrana dat"],
    "omniroute": ["omniroute", "free model", "free models", "subscription exhausted", "quota fallback", "došla subscription", "free modely", "vyčerpaná kvóta", "20128"],
    "rea-reference-recon": ["rea-reference-recon", "rea-agents", "morluto/rea", "reverse-engineer-anything", "app.asar"],
}

SKILL_NEGATIVE_EXAMPLES: dict[str, dict[str, list[str]]] = {
    "react-patterns": {
        "strong_anchors": ["react", "jsx", "tsx", "usestate", "useeffect", "redux", "nextjs", "next.js"],
        "negative_terms": [
            "state machine", "finite state", "stavový automat", "stavový", "automat",
            "state.json", "git", "parser", "parseru", "cli", "daemon", "stop hook",
            "pretooluse", "posttooluse", "webhook", "bash", "python", "pythonu",
            "harness", "skill", "skills", "agent", "token", "tokens", "llm", "meta-skill",
            "compact index", "compact indexes", "state inspection", "reusable components",
        ],
        "ambiguous_only_suppress": ["state", "hook", "hooks", "component", "components", "komponenta", "komponenty"],
    },
    "postgres-best-practices": {
        "strong_anchors": ["postgres", "postgresql", "pgvector", "psycopg", "asyncpg", "alembic", "psql", "sql"],
        "negative_terms": [
            "inverted index", "document search", "full-text search", "bm25",
            "tfidf", "tf-idf", "vector index", "faiss", "hnsw",
            "list index", "array index", "index.html", "index.ts", "index.js", "python",
            "compact index", "compact indexes", "skill index", "memory index", "vault index",
        ],
        "ambiguous_only_suppress": ["index", "indexes", "migration", "migrations", "migrace"],
    },
    "risk-metrics-calculation": {
        "strong_anchors": [
            "value at risk", "portfolio var", "historical var", "parametric var",
            "cvar", "sharpe", "sortino", "drawdown", "drawdownu", "tail risk", "risk metrics",
        ],
        "negative_terms": [
            "low-risk", "low risk", "high-risk", "high risk", "higher-risk", "higher risk",
            "residual risk", "blast radius", "refactor", "harness", "migration risk",
            "javascript", "js", "js config", "const", "let", "es6", "variable", "variables",
        ],
        "ambiguous_only_suppress": ["risk", "riziko", "volatility", "volatilita", "var"],
    },
    "sql-pro": {
        "strong_anchors": ["sql", "select ", "create table", "alter table", "cte", "window function", "postgres", "postgresql", "sqlite", "mysql"],
        "negative_terms": [
            "json schema", "pydantic schema", "yaml schema", "cli query",
            "search query", "bm25 query", "graphify query", "obsidian",
        ],
        "ambiguous_only_suppress": ["query", "queries", "schema", "dotaz", "dotazy", "database", "databáze", "databázi"],
    },
    "context-hub": {
        "strong_anchors": [
            "context-hub", "context hub", "chub", "annotate",
            "stripe", "openai", "anthropic", "supabase", "cloudflare",
            "webhook", "oauth", "graphql", "third-party", "external api",
            "library docs", "api docs", "sdk docs",
        ],
        "negative_terms": [
            "local", "src/", "src/api", "routes.py", ".py",
            "refactor", "internal", "fastapi", "terraform", "hcl",
        ],
        "ambiguous_only_suppress": ["api", "sdk", "rest api", "rest client", "endpoint", "aws"],
    },
    "golang-pro": {
        "strong_anchors": ["golang", "goroutine", "goroutines", "go.mod", "go build", "gopath", "gin-gonic", "go-chi"],
        "negative_terms": [
            "go to", "to go", "go back", "go ahead", "go live", "go-live",
            "go through", "go wrong", "go down", "go up", "go on", "go out",
            "go for", "let's go", "lets go", "go check", "goal",
            "go test the", "go test this", "go test it",
        ],
        "ambiguous_only_suppress": ["go", "go test"],
        "require_cue_only_for": ["go"],
        "require_cue_if_only_ambiguous": [
            "cli", "grpc", "microservice", "concurrency", "worker",
            "server", "http", "struct", "channel", "channels",
        ],
    },
    "frontend-design": {
        "strong_anchors": ["frontend", "css", "html", "tailwind", "scss", "sass", "layout", "vzhled"],
        "negative_terms": [
            "system design", "api design", "architecture", "architektura", "architekturu",
            "backend", "backendu", "database", "databáze", "microservice", "cli", "schema",
            "pptx", "powerpoint", "powerpointu", "prezentaci", "prezentace",
        ],
        "ambiguous_only_suppress": ["design"],
    },
    "odoo-module-developer": {
        "strong_anchors": ["odoo", "erp", "qweb", "ir.model"],
        "negative_terms": [
            "python", "typescript", "rust", "golang", "c++", "react",
            "fastapi", "terraform", "hcl", "auth", "node", "npm", "pytest",
        ],
        "ambiguous_only_suppress": ["module"],
    },
    "obs-memory": {
        "strong_anchors": ["obsidian", "vault", "wikilink"],
        "negative_terms": [
            "memory leak", "memory safety", "únik paměti", "alokace paměti", "v paměti",
            "ram", "vram", "heap", "malloc",
            "valgrind", "oom", "out of memory", "buffer", "release note", "release notes",
        ],
        "ambiguous_only_suppress": ["memory", "note", "notes", "paměť", "paměti", "poznámka", "poznámky"],
    },
    "rtk-token-killer": {
        "strong_anchors": ["rtk", "rtk-token-killer", "cli proxy", "token reduction", "token killer"],
        "negative_terms": [
            "jwt", "oauth", "bearer", "csrf", "auth", "authentication",
            "session token", "api key", "refresh token", "access token",
            "commit", "branch",
        ],
        "ambiguous_only_suppress": ["token", "git status"],
    },
    "kubernetes-architect": {
        "strong_anchors": ["kubernetes", "k8s", "helm", "kubectl", "helm chart", "ingress", "argocd", "gitops", "kustomize", "statefulset"],
        "negative_terms": ["pod linux", "pod linuxem", "pod windows", "pod macos", "pod pythonem", "pod tlakem"],
        "ambiguous_only_suppress": ["pod", "pods"],
    },
    "polars": {
        "strong_anchors": ["polars", "lazyframe", "scan_parquet", "pl.dataframe"],
        "negative_terms": ["pandas", "pd.dataframe", "matplotlib", "seaborn"],
        "ambiguous_only_suppress": ["dataframe", "dataframes", "parquet"],
    },
    "pptx-official": {
        "strong_anchors": ["pptx", "powerpoint", "powerpointu", "pitch deck", "slide deck", "prezentace", "prezentaci", "slidy", "slidů"],
        "negative_terms": ["carousel", "slider", "css", "swiper", "frontend"],
        "ambiguous_only_suppress": ["slide", "slides"],
    },
    "gdpr-data-handling": {
        "strong_anchors": ["gdpr", "pii", "anonymization", "anonymize", "anonymizaci", "anonymizace", "osobní údaje", "osobních údajů", "data retention", "dsr", "subject access"],
        "negative_terms": ["private repo", "private key", "private method"],
        "ambiguous_only_suppress": ["consent", "privacy"],
    },
    "omniroute": {
        "strong_anchors": [
            "omniroute", "free model", "free models", "subscription exhausted",
            "quota fallback", "došla subscription", "free modely", "vyčerpaná kvóta", "20128",
        ],
        "negative_terms": [
            "subscription management", "billing", "stripe", "invoice", "freemium",
            "free tier pricing", "free memory", "memory leak", "free()",
        ],
        "ambiguous_only_suppress": ["quota", "subscription"],
    },
}

_WORD_CHAR_RE = re.compile(r"[a-z0-9_\u00c0-\u024f]")
_COMPILED_TERM_PATTERNS: dict[str, re.Pattern[str]] = {}


def _compile_term_pattern(term: str) -> re.Pattern[str]:
    cached = _COMPILED_TERM_PATTERNS.get(term)
    if cached is not None:
        return cached
    prefix = r"(?<![a-z0-9_\u00c0-\u024f])" if term and _WORD_CHAR_RE.match(term[0]) else ""
    if term.endswith("+"):
        suffix = r"(?![a-z_])"
    elif term.endswith(":"):
        suffix = ""
    elif term and _WORD_CHAR_RE.match(term[-1]):
        suffix = r"(?![a-z0-9_\u00c0-\u024f])"
    else:
        suffix = ""
    pat = re.compile(f"{prefix}{re.escape(term)}{suffix}")
    _COMPILED_TERM_PATTERNS[term] = pat
    return pat


def _matches_term(term: str, lower_text: str) -> bool:
    return _compile_term_pattern(term).search(lower_text) is not None


def _legacy_select_skills(text: str, max_skills: int = 8) -> list[str]:
    """Exact snapshot of the legacy substring skill selector for before-vs-after benchmarking."""
    max_skills = min(max(max_skills, 1), 8)
    if not text or not isinstance(text, str) or not text.strip():
        return CORE_FALLBACK_SKILLS[: min(4, max_skills)]

    lower = text.lower()
    scored: list[tuple[str, int]] = []
    for skill_name, keywords in LEGACY_SKILL_CATALOG_KEYWORDS.items():
        if skill_name == "context-hub":
            matches = sum(
                1
                for kw in keywords
                if (
                    re.search(rf"\b{re.escape(kw)}s?\b", lower)
                    if len(kw) <= 3
                    else kw in lower
                )
            )
        else:
            matches = sum(1 for kw in keywords if kw in lower)
        if matches > 0:
            scored.append((skill_name, matches))

    scored.sort(key=lambda x: x[1], reverse=True)
    selected = [s[0] for s in scored[:max_skills]]
    if not selected:
        return CORE_FALLBACK_SKILLS[: min(4, max_skills)]
    return selected

CORE_FALLBACK_SKILLS = [
    "swarm-coordinator",
    "skill-router",
    "implementation-developer",
    "validator-build-test-agent",
]

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_DOUBLE_QUOTE_RE = re.compile(r'"(?:\\.|[^"\\\r\n])*"')
_CZ_QUOTE_RE = re.compile(r"\u201e[^\u201c\u201d\r\n]*[\u201c\u201d]")
_CURLY_DOUBLE_QUOTE_RE = re.compile(r"\u201c[^\u201d\r\n]*\u201d")
_SINGLE_QUOTE_RE = re.compile(
    r"(?<![A-Za-z0-9_\u00c0-\u024f])'(?:\\.|(?<=[A-Za-z0-9_\u00c0-\u024f])'(?=[A-Za-z0-9_\u00c0-\u024f])|[^'\\\r\n])*?'(?![A-Za-z0-9_\u00c0-\u024f])"
)
_CURLY_SINGLE_QUOTE_RE = re.compile(
    r"(?<![A-Za-z0-9_\u00c0-\u024f])\u2018(?:\\.|(?<=[A-Za-z0-9_\u00c0-\u024f])\u2019(?=[A-Za-z0-9_\u00c0-\u024f])|[^\u2019\\\r\n])*?\u2019(?![A-Za-z0-9_\u00c0-\u024f])"
)

_PATH_OR_FILE_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|\b[A-Za-z0-9_-]+\.[A-Za-z0-9]{1,6}\b)"
)

_XHIGH_CMD_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_./-])/?(?:asw[-_]xhigh|swarmwork[-_]xhigh|asw\s+xhigh)(?![A-Za-z0-9_/-])"
    r"|(?<![A-Za-z0-9_-])--xhigh(?![A-Za-z0-9_-]))",
    re.IGNORECASE,
)
_LEADING_SLASH_CMD_RE = re.compile(
    r"^\s*/?(asw[-_]xhigh|swarmwork[-_]xhigh|asw\s+xhigh|asw-plan|asw-clarify|asw-test-gui|asw-start-work|start-work|asw-review|asw-goal|asw-cleanup|asw-loop|asw)(?![A-Za-z0-9_/-])",
    re.IGNORECASE,
)
_ANY_SLASH_CMD_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])/(asw[-_]xhigh|swarmwork[-_]xhigh|asw\s+xhigh|asw-plan|asw-clarify|asw-test-gui|asw-start-work|start-work|asw-review|asw-goal|asw-cleanup|asw-loop|asw)(?![A-Za-z0-9_/-])",
    re.IGNORECASE,
)
_TEST_GUI_MODIFIER_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])/?(?:asw-test-gui|swarmwork-test-gui)(?![A-Za-z0-9_/-])",
    re.IGNORECASE,
)

_QUESTION_START_PATTERNS = (
    r"^\s*co\s+d[eě]l[aá]\b",
    r"^\s*co\s+je\b",
    r"^\s*co\s+znamen[aá]\b",
    r"^\s*jak\s+funguj[eí]\b",
    r"^\s*vysv[eě]tli\b",
    r"^\s*kde\s+je\b",
    r"^\s*pro[cč]\b",
    r"^\s*nen[ií]\s+to\s+[sš]koda\b",
    r"^\s*pou[zž][ií]v[aá]\b",
    r"^\s*m[uů][zž]u\b",
    r"^\s*je\s+lep[sš][ií]\b",
    r"^\s*what\s+is\b",
    r"^\s*what\s+are\b",
    r"^\s*how\s+does\b",
    r"^\s*how\s+do\b",
    r"^\s*explain\b",
    r"^\s*where\s+is\b",
    r"^\s*tell\s+me\b",
    r"^\s*why\b",
    r"^\s*does\b",
    r"^\s*is\s+it\b",
    r"^\s*can\s+i\b",
    r"^\s*should\s+i\b",
)

_STRONG_ACTION_VERBS = (
    "implement", "build", "add", "create", "design", "architect", "orchestrate", "refactor", "integrate",
    "develop", "write", "fix", "repair", "patch", "modify", "update", "edit",
    "verify", "split", "extract", "rename", "clean", "cleanup", "remove", "delete",
    "improve", "enhance", "polish", "deploy", "setup", "configure", "migrate",
    "port", "solve", "resolve", "generate", "scaffold", "animate", "convert",
    "redraw", "render",
    "uprav", "upravit", "přidej", "pridej", "přidat", "pridat",
    "vytvoř", "vytvor", "vytvořit", "vytvorit", "implementuj", "implementovat",
    "postav", "postavit", "oprav", "opravit", "integruj", "integrovat",
    "změň", "zmen", "změnit", "zmenit", "otestuj", "otestovat",
    "navrhni", "navrhnout", "ověř", "over", "ověřit", "overit",
    "zkontroluj", "zkontrolovat", "vyladit", "vyřeš", "vyres", "vyřešit", "vyresit",
    "rozděl", "rozdel", "rozdělit", "rozdelit", "přejmenuj", "prejmenuj",
    "přejmenovat", "prejmenovat", "refaktoruj", "refaktorovat",
    "vyčisti", "vycisti", "vyčistit", "vycistit", "ukliď", "uklid", "uklidit",
    "smaž", "smaz", "smazat", "odstraň", "odstran", "odstranit",
    "vylepši", "vylepsi", "vylepšit", "vylepsit", "nastav", "nastavit",
    "nakonfiguruj", "migruj", "napiš", "napis", "napsat", "udělej", "udelej",
    "přepiš", "prepis", "vygeneruj", "extrahuj",
)

_SOFT_ACTION_VERBS = ("test", "tests", "make", "change", "check", "debug", "diagnose", "ladit", "laď", "lad")

_LIVE_GUI_KEYWORDS = (
    "ui", "gui", "frontend", "frontendu", "react", "nextjs", "next.js",
    "vue", "svelte", "tailwind", "flutter", "electron", "pyqt", "pyqt5",
    "pyqt6", "pyside", "pyside6", "tkinter", "wpf", "tauri", "swiftui",
    "playwright", "angular", "shadcn", "html", "css",
    "dashboard", "dashboardu", "graf", "grafy", "grafů", "chart", "charts",
    "browser", "prohlížeč", "prohlížeči", "prohlížeče",
    "rozhraní", "obrazovka", "obrazovku", "obrazovky", "obrazovce",
    "aplikace s okny", "aplikaci s okny", "okenní aplikace", "okenní aplikaci",
    "webová aplikace", "webovou aplikaci", "webové aplikace", "webové aplikaci",
    "webových aplikací", "web app", "webapp", "web page", "webpage", "website",
    "webové stránky", "webovou stránku", "stránka", "stránku", "stránky",
    "komponenta", "komponentu", "komponenty", "vzhled", "vzhledu", "screen", "view",
)

_VISUAL_DOC_KEYWORDS = (
    "svg", "mermaid", "architecture diagram", "diagram", "diagramy",
    "ilustrace", "illustration", "banner", "logo", "badge", "badges",
    "infographic", "infografika", "wireframe",
)

_README_VISUAL_CUES = (
    "vylepši", "vylepsi", "improve", "enhance", "polish", "visual", "vizuální",
    "vzhled", "svg", "diagram", "mermaid", "badge", "banner", "logo",
    "grafika", "grafiku", "ikony", "icons",
)

_DEBUG_TRIGGER_TERMS = (
    "crash", "hang", "bug", "bugs", "traceback", "tracebackem", "tracebacku",
    "stacktrace", "stack trace", "segfault", "deadlock", "debug", "debugging", "diagnose",
    "padá", "pada", "spadne", "zamrzá", "zamrza", "zamrzne", "visí",
    "chyba", "chybu", "chyby", "chyb", "pád", "pády", "nefunguje",
    "ladit", "vyladit", "asw-debug",
)

_CRASH_SYMPTOM_TERMS = (
    "crash", "hang", "traceback", "tracebackem", "tracebacku", "stacktrace", "stack trace",
    "segfault", "deadlock", "padá", "pada", "spadne", "zamrzá", "zamrza", "zamrzne",
    "nefunguje", "pád", "pády",
)

_REFACTOR_TRIGGER_TERMS = (
    "refactor", "refaktor", "refaktoruj", "refaktorovat",
    "split", "rozděl", "rozdel", "rozdělit", "rozdelit",
    "rename", "přejmenuj", "prejmenuj", "přejmenovat", "prejmenovat",
    "restructure", "reorganize", "extract helper", "extract function",
    "rozčleň", "rozclen", "asw-refactor",
)

_CLEANUP_TRIGGER_TERMS = (
    "cleanup", "clean up", "clean-up", "dead code", "dead-code",
    "unused code", "unused imports", "ai slop", "slop",
    "vyčisti", "vycisti", "vyčistit", "vycistit", "ukliď", "uklid", "uklidit",
    "mrtvý kód", "mrtvy kod", "zbytečný kód", "zbytecny kod",
    "nepoužívaný kód", "nepoužívané importy", "remove-ai-slops", "asw-cleanup",
)


def _strip_quoted_spans(text: str) -> str:
    """Strip quoted spans (EN/CZ/curly) while preserving contractions (don't, isn't, can't) and backticks."""
    if not text or not isinstance(text, str):
        return ""
    cleaned = _DOUBLE_QUOTE_RE.sub(" ", text)
    cleaned = _CZ_QUOTE_RE.sub(" ", cleaned)
    cleaned = _CURLY_DOUBLE_QUOTE_RE.sub(" ", cleaned)
    cleaned = _SINGLE_QUOTE_RE.sub(" ", cleaned)
    cleaned = _CURLY_SINGLE_QUOTE_RE.sub(" ", cleaned)
    return cleaned


def _strip_ignored_regions(text: str) -> str:
    """Strip fenced code, backticks, and quoted spans while preserving contractions (don't, isn't, can't)."""
    if not text or not isinstance(text, str):
        return ""
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    return _strip_quoted_spans(cleaned)


_HYPOTHETICAL_CLAUSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:(?<=^)|(?<=[\s,;.(]))"
        r"(?:když|kdyz|pokud|jestliže|jestlize|jestli|kdyby|jakmile|v\s+případě|v\s+pripade|pro\s+případ|pro\s+pripad)"
        r"\s+(?:se\s+)?(?:oprav\w*|lad\w*|(?:řeš\w*|res(?:i[a-z]*|en[a-z]*|uj[a-z]*|te\b))\s+(?:chyb\w*|bug\w*|pád\w*|pad\w*|problém\w*|problem\w*)|debug\w*|bugfix\w*|jde\s+o\s+(?:oprav\w*|chyb\w*|bug\w*|pád\w*))(?:(?!\b(?:tak|pak|potom)\b)[^,;.!?\n])*",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?<=^)|(?<=[\s,;.(]))"
        r"(?:when|whenever|if|while|suppose|assuming|in\s+case(?:\s+of)?)"
        r"\s+(?:(?:we(?:'re|\s+are)?|you(?:'re|\s+are)?|it(?:'s|\s+is))\s+)?"
        r"(?:(?:fix(?:ing)?|debug(?:ging)?|repair(?:ing)?|resolv(?:e|ing)|handl(?:e|ing))\s+(?:a\s+|an\s+|the\s+)?(?:bug\w*|error\w*|crash\w*|issue\w*|traceback\w*|defect\w*|failure\w*)|(?:a\s+)?(?:bugfix\w*|bug\s+fix\w*|debugging|hotfix\w*))[^,;.!?\n]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?<=^)|(?<=[\s,;.(]))"
        r"(?:nebo|anebo|případně|pripadne|například|naprikad|např\.?|třeba|treba)"
        r"\s+(?:když\s+|pokud\s+)?(?:opravujeme|ladíme|řešíme|oprav\w*\s+chyb\w*|bugfix\w*|chyb\w*\s+v\s+kódu|při\s+oprav\w*)[^,;.!?\n]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?<=^)|(?<=[\s,;.(]))"
        r"(?:or|for\s+example|e\.g\.|such\s+as)"
        r"\s+(?:(?:when|if)\s+)?(?:fixing|debugging|repairing|solving|bugfix\w*|bug\s+fix\w*)[^,;.!?\n]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?<=^)|(?<=[\s,;.(]))"
        r"(?:without|instead\s+of|rather\s+than|not\s+for|bypass(?:ing)?|skip(?:ping)?|mask(?:ing)?)"
        r"\s+(?:when\s+)?(?:fixing|debugging|bugfix\w*|bug\s+fix\w*|bugs?|crashes?|tracebacks?)[^,;.!?\n]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?<=^)|(?<=[\s,;.(]))"
        r"(?:bez|místo|misto|nikoli|nikoliv|ne\s+pro)"
        r"\s+(?:oprav\w*|lad\w*|bugfix\w*|chyb\w*|pád\w*)[^,;.!?\n]*",
        re.IGNORECASE,
    ),
)

_NO_CLARIFY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])--no[-_]clarify(?![A-Za-z0-9_-])"
    r"|\b(?:skip[- ]clarify|no[- ]clarify|don't clarify|do not clarify|without clarification|decide yourself|your call)\b"
    r"|\b(?:bez\s+dopt[aá]v[aá]n[ií]|bez\s+up[rř]es[nň]ov[aá]n[ií]|bez\s+ot[aá]zek|rozhodni\s+s[aá]m|vyber\s+s[aá]m)\b)",
    re.IGNORECASE,
)
_FORCE_CLARIFY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])--clarify(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_./-])/?asw-clarify(?![A-Za-z0-9_/-])"
    r"|\b(?:grill[- ]me|clarify\s+first|ask\s+me\s+questions|doptat\s+se|doptej\s+se|dopt[aá]vej\s+se)\b)",
    re.IGNORECASE,
)

_SPEC_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,6}"
    r"|\b[A-Za-z0-9_-]+\.(?:py|ts|tsx|js|jsx|mjs|go|rs|cpp|h|cs|java|rb|sql|json|yaml|yml|toml|md|html|css)\b)"
)
_SPEC_SYMBOL_RE = re.compile(
    r"(?:\b[a-z]+_[a-z0-9_]+\b|\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b|\b[A-Za-z_][A-Za-z0-9_]*\(\))"
)
_SPEC_ENDPOINT_SQL_CLI_RE = re.compile(
    r"(?:\b(?:GET|POST|PUT|PATCH|DELETE)\s+/[A-Za-z0-9_./{}-]+"
    r"|\b(?:SELECT|INSERT\s+INTO|ALTER\s+TABLE|CREATE\s+TABLE)\b"
    r"|(?<![A-Za-z0-9_-])--(?!clarify\b|no[-_]clarify\b)[a-z][a-z0-9-]{2,}\b)"
)
_SPEC_STACK_DB_RE = re.compile(
    r"\b(?:postgres|postgresql|mysql|sqlite|redis|mongodb|dynamodb|sqlalchemy|alembic|prisma|"
    r"fastapi|django|flask|express|nextjs|react|vue|svelte|docker|kubernetes|terraform|"
    r"kafka|graphql|grpc|playwright|pytest|pydantic|stripe)\b",
    re.IGNORECASE,
)
_SPEC_AUTH_RE = re.compile(
    r"\b(?:jwt|oauth2?|oidc|saml|rbac|abac|bearer|api[- ]key|hmac|mfa|totp|mtls|webauthn|passkey|csrf)\b",
    re.IGNORECASE,
)
_SPEC_NUMERIC_SLA_RE = re.compile(
    r"(?:\bp(?:50|95|99)\b|\b\d+(?:\.\d+)?\s*(?:ms|sec|min|req/s|req/min|rps|qps|mb|gb|kb|mib|gib|%|rows|retries)\b|[<>]=?\s*\d+)",
    re.IGNORECASE,
)
_SPEC_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\S+", re.MULTILINE)

_BUGFIX_BYPASS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:failing\s+test|traceback|assertionerror|stack\s*trace|http\s*500|status\s*500|error\s*500)\b", re.IGNORECASE),
    re.compile(r"\b(?:chyba\s*500|selh[aá]v[aá]\s+test|pad[aá]\s+(?:test|worker)|oprav\w*\s+chyb\w*|fix\s+(?:a\s+|the\s+)?bug)\b", re.IGNORECASE),
)

_CLARIFY_DIMENSIONS: tuple[tuple[str, float, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "scope_actors",
        5.0,
        re.compile(r"\b(?:portal|port[aá]l|platform|platforma|multi-region|billing|fakturac|p[rř]edplatn|admin|tenant)\w*", re.IGNORECASE),
        re.compile(r"\b(?:roles?|tenant|admin|non-goal|out of scope|single-user|b2b|b2c)\b", re.IGNORECASE),
    ),
    (
        "data_persistence",
        4.2,
        re.compile(r"\b(?:billing|fakturac|p[rř]edplatn|sync|synchroniza|export|cache|database|datab[aá]z|data|storage|portal|port[aá]l)\w*", re.IGNORECASE),
        _SPEC_STACK_DB_RE,
    ),
    (
        "auth_security",
        4.0,
        re.compile(r"\b(?:portal|port[aá]l|billing|fakturac|pay|auth|admin|api|user|customer|z[aá]kazn|multi-region)\w*", re.IGNORECASE),
        _SPEC_AUTH_RE,
    ),
    (
        "external_integration",
        3.5,
        re.compile(r"\b(?:billing|fakturac|p[rř]edplatn|pay|webhook|notif|email|sync|synchroniza|stripe|external|api|integrat)\w*", re.IGNORECASE),
        re.compile(r"\b(?:stripe|twilio|sendgrid|webhook|oauth2?|grpc|graphql)\b", re.IGNORECASE),
    ),
    (
        "ux_state_flow",
        3.2,
        re.compile(r"\b(?:portal|port[aá]l|ui|ux|dashboard|screen|form|flow|notif|react|frontend|page|str[aá]n)\w*", re.IGNORECASE),
        re.compile(r"\b(?:loading|empty state|error state|modal|redirect|state machine|wireframe)\b", re.IGNORECASE),
    ),
)


def _strip_hypothetical_clauses(text: str) -> str:
    """Mask hypothetical, example, or negated bugfix/debug clauses before debug detection."""
    if not text or not isinstance(text, str):
        return ""
    if not text.strip():
        return text
    cleaned = text
    for pat in _HYPOTHETICAL_CLAUSE_PATTERNS:
        cleaned = pat.sub(" ", cleaned)
    return cleaned


def _compute_specificity_score(prompt: str) -> int:
    """Compute a deterministic 0..7 technical specificity score for a prompt."""
    if not prompt or not isinstance(prompt, str) or not prompt.strip():
        return 0
    body = _LEADING_SLASH_CMD_RE.sub(" ", prompt.strip(), count=1)
    score = 0
    for pat in (
        _SPEC_FILE_PATH_RE,
        _SPEC_SYMBOL_RE,
        _SPEC_ENDPOINT_SQL_CLI_RE,
        _SPEC_STACK_DB_RE,
        _SPEC_AUTH_RE,
        _SPEC_NUMERIC_SLA_RE,
    ):
        if pat.search(body):
            score += 1
    if len(_SPEC_BULLET_LINE_RE.findall(body)) >= 2:
        score += 1
    return score


def _rank_missing_dimensions(prompt: str) -> list[str]:
    """Rank top 1..3 missing specification dimensions by Impact * Uncertainty."""
    scored: list[tuple[float, int, str, float]] = []
    for idx, (dim, base_impact, domain_re, resolved_re) in enumerate(_CLARIFY_DIMENSIONS):
        impact = base_impact + (1.0 if domain_re.search(prompt) else 0.0)
        uncertainty = 0.15 if resolved_re.search(prompt) else 1.0
        scored.append((-(impact * uncertainty), idx, dim, uncertainty))
    scored.sort(key=lambda item: (item[0], item[1]))
    dims = [dim for _, _, dim, unc in scored if unc > 0.2][:3]
    if not dims:
        dims = [dim for _, _, dim, _ in scored[:3]]
    return dims


def assess_clarification_need(
    prompt: str,
    *,
    execution_mode: str = "mode_3",
    recommended_command: str = "asw-loop",
    is_consultation: bool = False,
    auto_subskills: list[str] | None = None,
    enabled: bool = True,
) -> dict[str, object]:
    """Zero-LLM (<5ms) selective Spec-Kit clarify gate with Impact * Uncertainty ranking."""
    if not enabled:
        return {
            "needs_clarification": False,
            "bypass_reason": "disabled",
            "specificity_score": 0,
            "ambiguity_score": 0.0,
            "missing_dimensions": [],
            "max_questions": 0,
        }

    raw = prompt if isinstance(prompt, str) else ""
    trimmed = raw.strip()
    if not trimmed:
        return {
            "needs_clarification": False,
            "bypass_reason": "read_only" if (is_consultation or execution_mode == "mode_1") else "operational_or_restore",
            "specificity_score": 0,
            "ambiguity_score": 0.0,
            "missing_dimensions": [],
            "max_questions": 0,
        }

    stripped = _strip_ignored_regions(trimmed)
    hyp_stripped = _strip_hypothetical_clauses(stripped)
    lower_hyp = hyp_stripped.lower()
    specificity_score = _compute_specificity_score(trimmed)
    ambiguity_score = round(max(0.0, min(1.0, (3 - min(3, specificity_score)) / 3.0)), 4)

    def _bypass(reason: str) -> dict[str, object]:
        return {
            "needs_clarification": False,
            "bypass_reason": reason,
            "specificity_score": specificity_score,
            "ambiguity_score": ambiguity_score,
            "missing_dimensions": [],
            "max_questions": 0,
        }

    if _NO_CLARIFY_RE.search(stripped):
        return _bypass("user_skip")

    if recommended_command == "asw-clarify" or _FORCE_CLARIFY_RE.search(stripped):
        return {
            "needs_clarification": True,
            "bypass_reason": "user_forced",
            "specificity_score": specificity_score,
            "ambiguity_score": round(max(0.2, ambiguity_score), 4),
            "missing_dimensions": _rank_missing_dimensions(trimmed),
            "max_questions": 3,
        }

    if is_consultation or execution_mode == "mode_1":
        return _bypass("read_only")

    if execution_mode in ("mode_0", "mode_4"):
        return _bypass("operational_or_restore")

    if recommended_command == "asw-start-work":
        return _bypass("executing_approved_plan")

    if recommended_command == "asw-review":
        return _bypass("review_only")

    auto_set = set(auto_subskills or [])
    if recommended_command == "asw-cleanup" or "asw-refactor" in auto_set or "asw-cleanup" in auto_set:
        return _bypass("behavior_preserving")

    if "asw-debug" in auto_set or any(pat.search(lower_hyp) for pat in _BUGFIX_BYPASS_PATTERNS):
        return _bypass("bugfix_or_debug")

    if execution_mode == "mode_2":
        return _bypass("small_clear_change")

    if specificity_score >= 3:
        return _bypass("sufficient_detail")

    return {
        "needs_clarification": True,
        "bypass_reason": None,
        "specificity_score": specificity_score,
        "ambiguity_score": ambiguity_score,
        "missing_dimensions": _rank_missing_dimensions(trimmed),
        "max_questions": 3,
    }


_NO_REA_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:--no-rea|no-rea|bez\s+rea|skip\s+rea)(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

_REA_EXPLICIT_RE = re.compile(
    r"(?:\brea-agents\b|\bmorluto/rea\b|\brea\b"
    r"|\breverse[- ]engineer\w*"
    r"|\breverzn[íi]\w*\s+in[zž]en\w*"
    r"|\bdekompil\w*)",
    re.IGNORECASE,
)

_HTTPS_URL_RE = re.compile(r"https?://[^\s\"'<>`]+")

_REA_ARTIFACT_PATH_RE = re.compile(
    r"(?:/Applications/[A-Za-z0-9_ .-]+\.app\b"
    r"|(?:[A-Za-z0-9_.-]+[/\\])+[A-Za-z0-9_ .-]+\.app(?![A-Za-z0-9_/-])"
    r"|(?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_ .-]+\.asar\b"
    r"|(?<![:/\\A-Za-z0-9_.-])[A-Z][A-Za-z0-9_-]*\.app(?![A-Za-z0-9_/-]))"
)

_TARGET_CAPTURE = (
    r"(?P<target>(?:https?://[^\s\"'<>`]+"
    r"|/Applications/[A-Za-z0-9_ .-]+\.app"
    r"|(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_ .-]+\.asar"
    r"|[A-Za-z0-9_\u00c0-\u024f./-]+(?:\s+[A-Za-z0-9_\u00c0-\u024f./-]+){0,3}))"
)

_REA_ANALOGY_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = (
    # Czech patterns
    (
        re.compile(
            rf"\b(?:fungoval[aoiy]?|fungovat|funguje|vypadal[aoiy]?|vypadat|vypad[aá]|choval[aoiy]?|chovat|chov[aá]|p[uů]sobil[aoiy]?|pracoval[aoiy]?)\s+(?:podobn[eě]\s+|stejn[eě]\s+|p[rř]esn[eě]\s+)?jako\s+(?:(?:v|ve|u|m[aá])\s+)?{_TARGET_CAPTURE}",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        re.compile(
            rf"\b(?:funkcionalit\w*|funkc\w*|ui|ux|rozhran\w*|aplikac\w*|syst[eé]m\w*|modul\w*|editor\w*|dashboard\w*|vyhled[aá]v[aá]n\w*|onboarding\w*|palette|menu|workflow)\s+(?:by\s+m[eě]l[aoiy]?\s+b[yý]t\s+|m[aá]\s+b[yý]t\s+|je\s+)?podobn(?:[áéýěo]|ou)\s+(?:jako\s+(?:(?:v|ve|u|m[aá])\s+)?)?{_TARGET_CAPTURE}",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        re.compile(
            rf"\b(?:ve\s+stylu|inspirovan[éýááo]|klon|kopie|podle\s+vzoru)\s+{_TARGET_CAPTURE}",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        re.compile(
            rf"\b(?:chci|ud[eě]lej|vytvo[rř]|postav|navrhni|implementuj)\s+[^.!?\n]{{0,45}}?\bjako\s+(?:(?:v|ve|u|m[aá])\s+)?{_TARGET_CAPTURE}",
            re.IGNORECASE,
        ),
        True,
    ),
    # English patterns
    (
        re.compile(
            rf"\b(?:work|works|working|look|looks|looking|behave|behaves|behaving|feel|feels|act|acts)\s+(?:just\s+|very\s+|similar\s+)?like\s+(?:in\s+)?{_TARGET_CAPTURE}",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        re.compile(
            rf"\b(?:similar\s+to|inspired\s+by|modeled\s+(?:on|after)|clone\s+of|in\s+the\s+style\s+of|just\s+like\s+in)\s+{_TARGET_CAPTURE}",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        re.compile(
            rf"\b(?:palette|ui|ux|layout|editor|dashboard|menu|workflow|search|onboarding|sidebar|modal|shortcut|shortcuts|command\s+palette|feature|app|interface)\s+like\s+(?:in\s+)?{_TARGET_CAPTURE}",
            re.IGNORECASE,
        ),
        True,
    ),
)

_REA_EXPLICIT_VERB_TARGET_RE = re.compile(
    rf"\b(?:analyzuj|analyze|inspect|prozkoumej|reverse[- ]engineer\w*|dekompil\w*)\s+{_TARGET_CAPTURE}",
    re.IGNORECASE,
)

_REJECT_VERB_PREFIX_RE = re.compile(
    r"(?:\b(?:ulo[zž]|exportuj|form[aá]tuj|vra[tť]|vrac[ií]|spus[tť]|p[rř]ihlas|serializuj)\w*(?:\s+[A-Za-z\u00c0-\u024f0-9_.-]+){0,2}\s+jako"
    r"|\b(?:save|export|format|run|return|serialize)\w*(?:\s+[A-Za-z0-9_.-]+){0,2}\s+as"
    r"|\bas\s+well\s+as)\s*$",
    re.IGNORECASE,
)

_TARGET_CLAUSE_BREAKS = frozenset({
    "a", "and", "or", "nebo", "ale", "but", "s", "se", "with", "pro", "for",
    "na", "in", "on", "at", "to", "do", "z", "ze", "od", "aby", "že", "kde",
    "kdy", "který", "která", "které", "ktery", "ktera", "ktere", "which",
    "that", "where", "when", "while", "before", "after", "because", "protože",
    "protoze", "tak", "pak", "jako", "like", "using", "přes", "pres", "via",
    "without", "bez", "ne", "not", "instead", "místo", "misto",
})

_CZ_STOP_TARGETS = frozenset({
    "například", "naprikad", "např", "napr", "třeba", "treba",
    "jsou", "je", "byl", "byla", "bylo", "bude", "budou", "být", "byt",
    "včera", "vcera", "dříve", "drive", "předtím", "predtim",
    "obvykle", "vždy", "vzdy", "ted", "teď", "tady", "zde",
    "tohle", "toto", "ten", "ta", "to", "ty", "ti", "ostatní", "ostatni",
    "minulý", "minuly", "minulém", "minulem", "minulá", "minula", "minulé", "minule",
    "předchozí", "predchozi", "předchozím", "predchozim",
    "soubor", "souboru", "soubory", "modul", "modulu", "moduly",
    "funkce", "funkci", "metoda", "metodu", "třída", "trida", "třídu", "tridu",
    "parametr", "parametru", "argument", "argumentu",
    "proměnná", "promenna", "proměnné", "promenne",
    "hodnota", "hodnoty", "hodnotu", "typ", "typu", "pole",
    "seznam", "seznamu", "slovník", "slovnik", "slovníku", "slovniku",
    "tabulka", "tabulky", "tabulku", "sloupec", "sloupce",
    "chyba", "chybu", "chyby", "bug", "pád", "pad", "pádu", "padu",
    "test", "testy", "testů", "testu",
    "root", "admin", "uživatel", "uzivatel", "uživatele", "uzivatele",
    "klient", "klienta", "server", "serveru", "daemon", "worker",
    "commitu", "commit", "verzi", "verze", "kódu", "kodu", "kód", "kod",
})

_EN_STOP_TARGETS = frozenset({
    "this", "that", "it", "these", "those", "usual", "before", "yesterday",
    "expected", "intended", "normal", "always", "example", "such", "well",
    "a", "an", "the",
    "bug", "error", "crash", "issue", "leak", "race", "problem", "timeout",
    "charm", "pro", "boss", "user", "admin", "root", "daemon", "service",
    "function", "method", "class", "file", "module", "table", "column",
    "dict", "list", "array", "string", "integer", "boolean", "number",
    "null", "none", "true", "false",
    "commit", "branch", "code", "output", "input", "result", "config",
    "src", "tests", "lib", "dist", "build",
})

_FORMAT_AND_TYPE_STOP_TARGETS = frozenset({
    "int", "str", "string", "float", "bool", "boolean", "dict", "list",
    "json", "jsonl", "yaml", "yml", "toml", "xml", "csv", "tsv", "sql",
    "html", "css", "svg", "png", "jpg", "jpeg", "webp", "pdf", "docx",
    "xlsx", "pptx", "md", "txt", "py", "ts", "tsx", "js", "jsx", "mjs",
    "rs", "go", "cpp", "null", "none", "true", "false", "utf-8", "utf8", "ascii",
})

_ALL_STOP_TARGETS = _CZ_STOP_TARGETS | _EN_STOP_TARGETS | _FORMAT_AND_TYPE_STOP_TARGETS


def _clean_reference_target(raw: str, *, require_cap: bool = False) -> str | None:
    """Clean and validate an extracted reference-product target, rejecting grammatical/code false positives."""
    cand = raw.strip().strip(".,!?;:()[]\"'`")
    if not cand:
        return None
    if cand.startswith(("http://", "https://", "/Applications/")) or cand.lower().endswith((".app", ".asar")):
        return cand

    raw_tokens = cand.split()
    if not raw_tokens:
        return None

    first_low = raw_tokens[0].strip(".,!?;:()[]\"'`").lower().rstrip(".")
    if first_low in ("a", "an", "the"):
        if len(raw_tokens) < 2:
            return None
        second_clean = raw_tokens[1].strip(".,!?;:()[]\"'`")
        if not second_clean:
            return None
        second_low = second_clean.lower().rstrip(".")
        if (
            second_low in _ALL_STOP_TARGETS
            or second_low in _TARGET_CLAUSE_BREAKS
            or (not second_clean[0].isupper() and not second_low.endswith((".app", ".asar")))
        ):
            return None
        raw_tokens = raw_tokens[1:]

    kept: list[str] = []
    first_is_upper = raw_tokens[0].strip(".,!?;:()[]\"'`")[:1].isupper()
    for idx, tok in enumerate(raw_tokens):
        t_clean = tok.strip(".,!?;:()[]\"'`")
        if not t_clean:
            break
        t_low = t_clean.lower().rstrip(".")
        if idx == 0:
            if t_low in _ALL_STOP_TARGETS or t_low in _TARGET_CLAUSE_BREAKS:
                return None
            if require_cap and not t_clean[0].isupper():
                return None
            kept.append(t_clean)
        else:
            if t_low in _TARGET_CLAUSE_BREAKS or t_low in _FORMAT_AND_TYPE_STOP_TARGETS:
                break
            if not t_clean[0].isupper():
                break
            if not first_is_upper:
                break
            kept.append(t_clean)

    joined = " ".join(kept)
    if not joined:
        return None
    if "/" in joined and not joined.startswith("/Applications/"):
        return None
    if "." in joined:
        ext = joined.rsplit(".", 1)[-1].lower()
        if ext in _FORMAT_AND_TYPE_STOP_TARGETS and ext not in ("app", "asar"):
            return None
    if joined.lower().rstrip(".") in _ALL_STOP_TARGETS:
        return None
    return joined


def detect_reference_product_intent(
    prompt: str,
    *,
    execution_mode: str = "mode_3",
    recommended_command: str = "asw-loop",
    is_consultation: bool = False,
    auto_subskills: list[str] | None = None,
    enabled: bool = True,
) -> dict[str, object]:
    """Zero-LLM (<2ms) detector for explicit REA cues and bilingual reference-product analogies."""
    if not enabled:
        return {"needs_recon": False, "ask_confirmation": False, "targets": [], "reason": "disabled"}

    raw = prompt if isinstance(prompt, str) else ""
    trimmed = raw.strip()
    if not trimmed:
        if is_consultation or execution_mode in ("mode_0", "mode_1", "mode_4"):
            return {"needs_recon": False, "ask_confirmation": False, "targets": [], "reason": "non_implementation_mode"}
        return {"needs_recon": False, "ask_confirmation": False, "targets": [], "reason": None}

    no_fenced = _FENCED_CODE_RE.sub(" ", trimmed)
    stripped = _strip_ignored_regions(trimmed)

    if _NO_REA_RE.search(stripped):
        return {"needs_recon": False, "ask_confirmation": False, "targets": [], "reason": "user_skip"}

    if is_consultation or execution_mode in ("mode_0", "mode_1", "mode_4"):
        return {"needs_recon": False, "ask_confirmation": False, "targets": [], "reason": "non_implementation_mode"}

    auto_set = set(auto_subskills or [])
    if (
        recommended_command in ("asw-cleanup", "asw-refactor", "asw-review", "asw-start-work")
        or "asw-cleanup" in auto_set
        or "asw-refactor" in auto_set
    ):
        return {"needs_recon": False, "ask_confirmation": False, "targets": [], "reason": "maintenance_or_review"}

    no_code = _INLINE_CODE_RE.sub(" ", no_fenced)
    url_masked_no_code = _HTTPS_URL_RE.sub(" ", no_code)
    url_masked_stripped = _HTTPS_URL_RE.sub(" ", stripped)
    has_explicit_rea = _REA_EXPLICIT_RE.search(stripped) is not None
    if has_explicit_rea:
        artifact_matches = [m.strip() for m in _REA_ARTIFACT_PATH_RE.findall(url_masked_no_code) if m.strip()]
    else:
        artifact_matches = []
        for m in _REA_ARTIFACT_PATH_RE.findall(url_masked_no_code):
            item = m.strip()
            if item and not item.lower().endswith(".asar"):
                artifact_matches.append(item)
        for m in _REA_ARTIFACT_PATH_RE.findall(url_masked_stripped):
            item = m.strip()
            if item and item.lower().endswith(".asar") and item not in artifact_matches:
                artifact_matches.append(item)

    analogy_targets: list[str] = []
    for pat, require_cap in _REA_ANALOGY_PATTERNS:
        for match in pat.finditer(stripped):
            prefix_ctx = stripped[max(0, match.start() - 32) : match.start("target")]
            if _REJECT_VERB_PREFIX_RE.search(prefix_ctx):
                continue
            cleaned_target = _clean_reference_target(match.group("target"), require_cap=require_cap)
            if cleaned_target and cleaned_target not in analogy_targets:
                analogy_targets.append(cleaned_target)

    if has_explicit_rea or artifact_matches:
        targets: list[str] = []
        for item in artifact_matches:
            if item not in targets:
                targets.append(item)
        if has_explicit_rea:
            for url in _HTTPS_URL_RE.findall(no_fenced):
                u_clean = url.rstrip(".,!?;:)")
                if u_clean not in targets:
                    targets.append(u_clean)
        for item in analogy_targets:
            if item not in targets:
                targets.append(item)
        if not targets and has_explicit_rea:
            for match in _REA_EXPLICIT_VERB_TARGET_RE.finditer(stripped):
                cleaned_target = _clean_reference_target(match.group("target"), require_cap=True)
                if cleaned_target and cleaned_target.lower() not in ("rea", "rea-agents") and cleaned_target not in targets:
                    targets.append(cleaned_target)
        return {
            "needs_recon": True,
            "ask_confirmation": False,
            "targets": targets,
            "reason": "explicit_rea_or_artifact",
        }

    if analogy_targets:
        return {
            "needs_recon": True,
            "ask_confirmation": True,
            "targets": analogy_targets,
            "reason": "reference_product_analogy",
        }

    return {"needs_recon": False, "ask_confirmation": False, "targets": [], "reason": None}


_EFFORT_FLAG_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])--effort|/effort)\s*(?:=|\s)\s*(low|medium|high|xhigh)\b",
    re.IGNORECASE,
)
_LOW_THINKING_RE = re.compile(
    r"\b(?:low\s+thinking|minimal\s+thinking|fast\s+mode|n[ií]zk[eé]\s+thinking|rychle|jen\s+rychle)\b",
    re.IGNORECASE,
)
_HIGH_THINKING_RE = re.compile(
    r"\b(?:deep\s+research|think\s+hard|think\s+deeply|hlubok[aá]\s+anal[yý]za|po[rř][aá]dn[eě]\s+promysli)\b",
    re.IGNORECASE,
)
_CARBON_OVERRIDE_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:use\s+carbon|carbon\s+tier|carbon\s+model|on\s+carbon|na\s+carbon|pou[zž]ij\s+carbon|carbon)"
    r"(?![A-Za-z0-9_./-])"
    r"(?!\s+(?:footprint|emissions|tax|neutral|fiber|steel|monoxide|dioxide))",
    re.IGNORECASE,
)
_ULTRATHINK_RE = re.compile(
    r"\b(?:ultrathink|ultra\s+think|max\s+thinking|maximum\s+effort)\b",
    re.IGNORECASE,
)
_OVERRIDE_CLEANUP_RE = re.compile(
    r"(?:(?:--effort|/effort)\s*(?:=|\s)\s*(?:low|medium|high|xhigh)|"
    r"--xhigh|/?(?:asw[-_]xhigh|swarmwork[-_]xhigh|asw\s+xhigh)|"
    r"--no[-_]clarify|--clarify|--no[-_]rea|--with[-_]rea|"
    r"low\s+thinking|minimal\s+thinking|fast\s+mode|rychle|jen\s+rychle|"
    r"deep\s+research|think\s+hard|think\s+deeply|ultrathink|ultra\s+think|max\s+thinking|maximum\s+effort|"
    r"(?<![A-Za-z0-9_./-])(?:use\s+carbon|pou[zž]ij\s+carbon|carbon)(?![A-Za-z0-9_./-])"
    r"(?!\s+(?:footprint|emissions|tax|neutral|fiber|steel|monoxide|dioxide)))",
    re.IGNORECASE,
)

_SAFETY_TRIGGER_SPLIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "auth_crypto_secrets",
        re.compile(
            r"\b(?:auth|authentication|authorization|oauth2?|oidc|jwt|rbac|abac|saml|"
            r"secret|secrets|api\s+key|credential|credentials|password|crypto|cryptograph\w*|"
            r"encrypt\w*|decrypt\w*|cipher|hmac|signature|tls|mtls|ssl|csrf|xss|sqli|"
            r"sql\s+injection|autentizac\w*|[sš]ifrov\w*|opr[aá]vn[eě]n\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "concurrency_race_deadlock",
        re.compile(
            r"\b(?:concurren\w*|race\s+condition|data\s+race|deadlock|"
            r"async\s+lock|asyncio\s+lock|mutex|semaphore|thread\s+safe\w*|atomic|"
            r"lock\s+free|livelock|soub[eě]h\w*|uv[aá]znut[ií])\b",
            re.IGNORECASE,
        ),
    ),
    (
        "financial_quant_ml_math",
        re.compile(
            r"\b(?:financial|fintech|quant|quantitative|sharpe|sortino|cvar|"
            r"drawdown|backtest\w*|portfolio|trading|order\s+execution|payment|billing|"
            r"invoice|ledger|idempoten\w*|stripe|gradient|backprop\w*|loss\s+function|"
            r"stochastic|kalman|eigen\w*|pricing\s+model|ml\s+math|finan[cč]n\w*|"
            r"kvantitativn\w*|platb\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "destructive_migration",
        re.compile(
            r"\b(?:destructive\s+migration|drop\s+table|truncate\s+table|drop\s+column|"
            r"irreversible\s+migration|production\s+(?:db|database)\s+migration|"
            r"schema\s+wipe|destruktivn[ií]\s+migrac\w*)\b",
            re.IGNORECASE,
        ),
    ),
)
_SAFETY_VAR_RE = re.compile(r"\bVaR\b")
_SAFETY_RACE_RE = re.compile(r"\brace\b", re.IGNORECASE)

_NANO_MECHANICAL_RE = re.compile(
    r"\b(?:typo|typos|p[rř]eklep\w*|rename\s+(?:var(?:iable)?|symbol|param(?:eter)?|field|arg)|"
    r"p[rř]ejmenuj\s+(?:prom[eě]nn\w*|parametr)|docstring|comment\s+only|"
    r"whitespace|indent(?:ation)?|formatting|badge|readme\s+typo|fix\s+typo)\b",
    re.IGNORECASE,
)
_READ_ONLY_SUMMARY_RE = re.compile(
    r"^\s*(?:summarize|summary|explain|describe|inspect|show|list|read|what\s+is|what\s+does|how\s+does|where\s+is|"
    r"shr[nň]|vysv[eě]tli|popi[sš]|uk[aá][zž]|co\s+d[eě]l[aá]|jak\s+funguje)\b",
    re.IGNORECASE,
)
_NAMED_DOC_REF_RE = re.compile(r"\b(?:README|CHANGELOG|LICENSE|Dockerfile|Makefile)\b")
_DOMAIN_LAYER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("db", re.compile(r"\b(?:postgres|postgresql|mysql|sqlite|redis|mongodb|database|datab[aá]z\w*|schema|sql|migration|migrace|alembic|prisma|table|tabulk\w*)\b", re.IGNORECASE)),
    ("api", re.compile(r"\b(?:api|endpoint|rest|graphql|grpc|fastapi|django|flask|express|router|webhook|backend|server|gateway|route)\b", re.IGNORECASE)),
    ("ui", re.compile(r"\b(?:ui|frontend|react|vue|svelte|nextjs|html|css|tailwind|dashboard|modal|form|component|playwright|browser|chart|graf)\b", re.IGNORECASE)),
    ("infra", re.compile(r"\b(?:docker|kubernetes|k8s|helm|terraform|iac|ci/cd|pipeline|deploy\w*|nginx|distributed|event-sourced|microservice\w*)\b", re.IGNORECASE)),
    ("testing_e2e", re.compile(r"\b(?:e2e|end-to-end|integration\s+test\w*|playwright|benchmark\w*)\b", re.IGNORECASE)),
)
_ARCH_SCALE_RE = re.compile(
    r"\b(?:architect\w*|distributed|event[- ]sourced|multi[- ]region|orchestrate|consensus|migration|platform|microservices?)\b",
    re.IGNORECASE,
)


def _detect_safety_triggers(stripped: str, *, execution_mode: str = "mode_3") -> list[str]:
    triggers: list[str] = []
    scan_split = re.sub(r"[_/.-]+", " ", stripped)
    for label, pat in _SAFETY_TRIGGER_SPLIT_PATTERNS:
        if pat.search(scan_split):
            triggers.append(label)
    if "financial_quant_ml_math" not in triggers and _SAFETY_VAR_RE.search(stripped):
        triggers.append("financial_quant_ml_math")
    if "concurrency_race_deadlock" not in triggers and _SAFETY_RACE_RE.search(stripped):
        triggers.append("concurrency_race_deadlock")
    if execution_mode == "mode_5" or re.search(r"\bmode\s*5\b|\blong[- ]horizon\b", stripped, re.IGNORECASE):
        triggers.append("mode_5_long_horizon")
    return triggers


def _build_profile_payload(
    *,
    profile: str,
    effort_level: str,
    difficulty_score: float,
    is_read_only: bool,
    is_mechanical_edit: bool,
    adaptive_enabled: bool,
    adaptive_bypassed: bool,
    override_reason: str | None,
    safety_triggers: list[str],
    safety_floor_applied: bool,
    laya_blended: bool,
) -> dict[str, object]:
    if profile == "C0_NANO":
        topology = "solo_fast"
        planner_mode = "none"
        planner_tier: str | None = None
        planner_effort: str | None = None
        executor_tier = "Gemini 4 Helium (Low)"
        executor_model = "flash_lite" if is_read_only else "flash"
        executor_effort = "low"
        reviewer_mode = "deterministic_only"
        reviewer_agent: str | None = None
        reviewer_tier: str | None = None
        reviewer_effort: str | None = None
        reviewer_script: str | None = None
        skips_carbon = True
        skips_opus = True
        tab_per_wave = False
        cod_budget = "low"
        cod_directive = "CoD low (<=5 words/step)."
    elif profile == "C1_LIGHT":
        topology = "exec_plus_light_opponent"
        planner_mode = "inline_compact"
        planner_tier = None
        planner_effort = None
        executor_effort = effort_level if effort_level in ("low", "medium") else "low"
        executor_tier = "Gemini 4 Helium (Medium)" if executor_effort == "medium" else "Gemini 4 Helium (Low)"
        executor_model = "flash"
        reviewer_mode = "light_opponent"
        reviewer_agent = "asw-reviewer-lite"
        reviewer_tier = "Gemini 4 Neon (Low)"
        reviewer_effort = "low"
        reviewer_script = None
        skips_carbon = True
        skips_opus = True
        tab_per_wave = False
        cod_budget = "medium"
        cod_directive = "CoD medium (concise steps)."
    elif profile == "C2_STANDARD":
        topology = "lean_quad_swarm"
        planner_mode = "subagent_plan"
        planner_tier = "Gemini 4 Neon (High)"
        planner_effort = "high"
        executor_effort = effort_level if effort_level in ("low", "medium", "high") else "medium"
        if executor_effort == "high":
            executor_tier = "Gemini 4 Helium (High)"
        elif executor_effort == "low":
            executor_tier = "Gemini 4 Helium (Low)"
        else:
            executor_tier = "Gemini 4 Helium (Medium)"
        executor_model = "flash"
        reviewer_mode = "neon_plus_deterministic_opus"
        reviewer_agent = "asw-reviewer"
        reviewer_tier = "Gemini 4 Neon (High)"
        reviewer_effort = "high"
        reviewer_script = "invoke_opus_reviewer.py"
        skips_carbon = True
        skips_opus = False
        tab_per_wave = True
        cod_budget = "standard"
        cod_directive = "TAB per-wave effort."
    else:  # C3_FRONTIER
        topology = "full_quad_frontier"
        planner_mode = "subagent_plan"
        planner_tier = "Gemini 4 Carbon (High)"
        planner_effort = "xhigh" if effort_level == "xhigh" else "high"
        executor_effort = effort_level if effort_level in ("high", "xhigh") else "high"
        executor_tier = "Gemini 4 Helium (High)"
        executor_model = "flash"
        reviewer_mode = "full_quad_opposition"
        reviewer_agent = "asw-opposition-reviewer"
        reviewer_tier = "Gemini 4 Neon (High) + Claude Opus 5.5"
        reviewer_effort = "xhigh" if effort_level == "xhigh" else "high"
        reviewer_script = "invoke_opus_reviewer.py"
        skips_carbon = False
        skips_opus = False
        tab_per_wave = True
        cod_budget = "full"
        cod_directive = "Full frontier reasoning."

    return {
        "enabled": True,
        "status": "enabled",
        "profile": profile,
        "topology": topology,
        "difficulty_score": round(float(difficulty_score), 4),
        "effort_level": effort_level,
        "planner_mode": planner_mode,
        "planner_tier": planner_tier,
        "planner_effort": planner_effort,
        "executor_tier": executor_tier,
        "executor_model": executor_model,
        "executor_effort": executor_effort,
        "reviewer_mode": reviewer_mode,
        "reviewer_agent": reviewer_agent,
        "reviewer_tier": reviewer_tier,
        "reviewer_effort": reviewer_effort,
        "reviewer_script": reviewer_script,
        "skips_carbon": skips_carbon,
        "skips_opus": skips_opus,
        "tab_per_wave_effort": tab_per_wave,
        "cod_budget": cod_budget,
        "cod_budget_directive": cod_directive,
        "cli_effort_hint": f"--effort {effort_level}",
        "is_read_only": is_read_only,
        "is_mechanical_edit": is_mechanical_edit,
        "adaptive_enabled": adaptive_enabled,
        "adaptive_bypassed": adaptive_bypassed,
        "override_reason": override_reason,
        "safety_triggers": safety_triggers,
        "safety_floor_applied": safety_floor_applied,
        "laya_blended": laya_blended,
    }


def _resolve_adaptive_effort_flag(config: dict[str, object] | None = None) -> bool:
    env_val = os.environ.get("ASW_ADAPTIVE_EFFORT_ENABLED")
    if env_val is not None:
        s = env_val.strip().lower()
        if s in ("0", "false", "no", "off"):
            return False
        if s in ("1", "true", "yes", "on"):
            return True
    cfg = config if config is not None else load_decision_config()
    return bool(cfg.get("adaptive_effort_enabled", True))


def compute_effort_and_topology(
    prompt: str,
    *,
    execution_mode: str = "mode_3",
    recommended_command: str = "asw-loop",
    is_consultation: bool = False,
    auto_subskills: list[str] | None = None,
    selected_skills: list[str] | None = None,
    requires_gui_verification: bool = False,
    laya_score: float | None = None,
    laya_noul: float | None = None,
    laya_active: bool = False,
    adaptive_effort_enabled: bool | None = None,
    router_enabled: bool = True,
) -> dict[str, object]:
    """Compute difficulty-aware effort profile (C0_NANO..C3_FRONTIER), topology, and model/effort hints."""
    if not router_enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "profile": "disabled",
            "topology": "disabled",
            "difficulty_score": 0.0,
            "effort_level": "disabled",
            "planner_mode": "disabled",
            "planner_tier": None,
            "executor_tier": "disabled",
            "executor_model": "disabled",
            "executor_effort": "disabled",
            "reviewer_mode": "disabled",
            "reviewer_agent": None,
            "reviewer_tier": None,
            "reviewer_effort": None,
            "adaptive_enabled": False,
            "adaptive_bypassed": False,
            "override_reason": "decision_router_disabled",
            "safety_triggers": [],
            "safety_floor_applied": False,
            "laya_blended": False,
        }

    if adaptive_effort_enabled is None:
        adaptive_flag = _resolve_adaptive_effort_flag()
    else:
        adaptive_flag = bool(adaptive_effort_enabled)

    raw = prompt if isinstance(prompt, str) else ""
    trimmed = raw.strip()
    stripped = _strip_ignored_regions(trimmed)

    is_xhigh_escape = bool(stripped and _XHIGH_CMD_RE.search(stripped))
    if is_xhigh_escape:
        return _build_profile_payload(
            profile="C3_FRONTIER",
            effort_level="xhigh",
            difficulty_score=1.0,
            is_read_only=False,
            is_mechanical_edit=False,
            adaptive_enabled=adaptive_flag,
            adaptive_bypassed=True,
            override_reason="asw_xhigh_legacy_full_high",
            safety_triggers=_detect_safety_triggers(stripped, execution_mode=execution_mode),
            safety_floor_applied=False,
            laya_blended=False,
        )

    if not adaptive_flag:
        return _build_profile_payload(
            profile="C3_FRONTIER",
            effort_level="high",
            difficulty_score=1.0,
            is_read_only=False,
            is_mechanical_edit=False,
            adaptive_enabled=False,
            adaptive_bypassed=True,
            override_reason="adaptive_effort_disabled_static_high",
            safety_triggers=_detect_safety_triggers(stripped, execution_mode=execution_mode),
            safety_floor_applied=False,
            laya_blended=False,
        )

    body = _LEADING_SLASH_CMD_RE.sub(" ", stripped, count=1).strip() if stripped else ""
    clean_body = _OVERRIDE_CLEANUP_RE.sub(" ", body).strip()
    clean_lower = " ".join(clean_body.lower().split())
    words = clean_lower.split()
    word_count = len(words)

    file_refs = set(m.lower() for m in _SPEC_FILE_PATH_RE.findall(clean_body))
    existing_stems = {Path(ref).stem.lower() for ref in file_refs} | {Path(ref).name.lower() for ref in file_refs}
    for doc_ref in _NAMED_DOC_REF_RE.findall(clean_body):
        doc_low = doc_ref.lower()
        if doc_low not in existing_stems:
            file_refs.add(doc_low)
            existing_stems.add(doc_low)
    file_count = len(file_refs)

    domains_matched = [name for name, pat in _DOMAIN_LAYER_PATTERNS if pat.search(clean_lower)]
    domain_count = len(domains_matched)

    safety_triggers = _detect_safety_triggers(stripped, execution_mode=execution_mode)

    is_read_only_text = bool(
        is_consultation
        or (
            clean_lower
            and _READ_ONLY_SUMMARY_RE.search(clean_lower)
            and domain_count == 0
            and not _has_action_verb(clean_body, include_soft=False)
        )
    )
    is_mechanical_edit = bool(
        not is_read_only_text
        and not safety_triggers
        and clean_lower
        and _NANO_MECHANICAL_RE.search(clean_lower)
        and domain_count == 0
        and file_count <= 1
        and word_count <= 18
        and not requires_gui_verification
    )

    if not trimmed:
        structural_score = 0.08
        is_read_only_text = True
    elif is_read_only_text:
        structural_score = 0.08 + (0.03 if file_count >= 1 else 0.0) + (0.03 if word_count > 12 else 0.0)
    elif execution_mode == "mode_0":
        structural_score = 0.12
    elif is_mechanical_edit:
        structural_score = 0.15 + (0.02 if file_count == 1 else 0.0)
    else:
        structural_score = 0.26
        if file_count == 1:
            structural_score += 0.04
        elif file_count == 2:
            structural_score += 0.09
        elif file_count == 3:
            structural_score += 0.15
        elif file_count >= 4:
            structural_score += 0.20

        if domain_count == 1:
            structural_score += 0.06
        elif domain_count == 2:
            structural_score += 0.16
        elif domain_count == 3:
            structural_score += 0.24
        elif domain_count >= 4:
            structural_score += 0.30

        if execution_mode == "mode_3":
            if domain_count >= 2:
                structural_score += 0.10
            elif domain_count == 0 and file_count <= 2 and word_count <= 16:
                structural_score += 0.05
            else:
                structural_score += 0.08

        if requires_gui_verification and domain_count >= 2:
            structural_score += 0.06
        elif requires_gui_verification:
            structural_score += 0.04

        if word_count > 40:
            structural_score += 0.07
        elif word_count > 25:
            structural_score += 0.05
        elif word_count > 15:
            structural_score += 0.03

        arch_hits = len(_ARCH_SCALE_RE.findall(clean_lower))
        if arch_hits > 0:
            structural_score += min(0.14, 0.05 * arch_hits)

    difficulty_score = max(0.0, min(1.0, structural_score))
    laya_blended = False
    if laya_active and (laya_score is not None or laya_noul is not None):
        if execution_mode in ("mode_3", "mode_5"):
            mode_signal = 0.50 + 0.48 * min(1.0, max(0.0, float(laya_score))) if laya_score is not None else None
        elif execution_mode in ("mode_0", "mode_1"):
            mode_signal = 0.12
        else:
            mode_signal = 0.35
        noul_val = min(1.0, max(0.0, float(laya_noul))) if laya_noul is not None else None
        if mode_signal is not None and noul_val is not None:
            laya_complexity = 0.65 * mode_signal + 0.35 * noul_val
        elif mode_signal is not None:
            laya_complexity = mode_signal
        else:
            laya_complexity = noul_val if noul_val is not None else difficulty_score
        difficulty_score = max(0.0, min(1.0, 0.70 * difficulty_score + 0.30 * laya_complexity))
        laya_blended = True

    if safety_triggers:
        difficulty_score = max(difficulty_score, 0.85)

    if difficulty_score < 0.22:
        profile = "C0_NANO"
        effort_level = "low"
    elif difficulty_score < 0.50:
        profile = "C1_LIGHT"
        effort_level = "low" if difficulty_score < 0.35 else "medium"
    elif difficulty_score < 0.78:
        profile = "C2_STANDARD"
        effort_level = "medium" if difficulty_score < 0.68 else "high"
    else:
        profile = "C3_FRONTIER"
        effort_level = "high"

    # Parse user effort / thinking overrides
    requested_effort: str | None = None
    override_reason: str | None = None
    flag_match = _EFFORT_FLAG_RE.search(stripped)
    if flag_match:
        requested_effort = flag_match.group(1).lower()
        override_reason = f"user_effort_{requested_effort}"
    elif _ULTRATHINK_RE.search(stripped):
        requested_effort = "xhigh"
        override_reason = "user_frontier_override"
    elif _CARBON_OVERRIDE_RE.search(stripped) or _HIGH_THINKING_RE.search(stripped):
        requested_effort = "high"
        override_reason = "user_high_thinking_override"
    elif _LOW_THINKING_RE.search(stripped):
        requested_effort = "low"
        override_reason = "user_low_thinking_override"

    safety_floor_applied = False
    if requested_effort is not None:
        if requested_effort in ("low", "medium") and safety_triggers:
            safety_floor_applied = True
            profile = "C3_FRONTIER"
            effort_level = "high"
            override_reason = "safety_floor_blocked_downgrade"
        elif requested_effort == "xhigh":
            profile = "C3_FRONTIER"
            effort_level = "xhigh"
        elif requested_effort == "high":
            profile = "C3_FRONTIER"
            effort_level = "high"
        elif requested_effort == "medium":
            if profile == "C0_NANO":
                profile = "C1_LIGHT"
            elif profile == "C3_FRONTIER":
                profile = "C2_STANDARD"
            effort_level = "medium"
        elif requested_effort == "low":
            if profile in ("C2_STANDARD", "C3_FRONTIER"):
                profile = "C1_LIGHT"
            effort_level = "low"

    return _build_profile_payload(
        profile=profile,
        effort_level=effort_level,
        difficulty_score=difficulty_score,
        is_read_only=is_read_only_text,
        is_mechanical_edit=is_mechanical_edit,
        adaptive_enabled=True,
        adaptive_bypassed=False,
        override_reason=override_reason,
        safety_triggers=safety_triggers,
        safety_floor_applied=safety_floor_applied,
        laya_blended=laya_blended,
    )


def _is_question_framed(stripped_text: str) -> bool:
    lower = stripped_text.strip().lower()
    if not lower:
        return False
    return lower.endswith("?") or any(re.search(pat, lower) for pat in _QUESTION_START_PATTERNS)


def _has_action_verb(stripped_text: str, *, include_soft: bool = True) -> bool:
    masked = _PATH_OR_FILE_RE.sub(" ", stripped_text).lower()
    if any(_matches_term(v, masked) for v in _STRONG_ACTION_VERBS):
        return True
    if include_soft and any(_matches_term(v, masked) for v in _SOFT_ACTION_VERBS):
        return True
    return False


def _is_read_only_question(stripped_text: str) -> bool:
    if not _is_question_framed(stripped_text):
        return False
    return not _has_action_verb(stripped_text, include_soft=False)


def _detect_gui_intent(
    text: str,
    *,
    has_action_verb: bool | None = None,
    is_question_only: bool | None = None,
    force_action_context: bool = False,
) -> dict[str, object]:
    """Detect bilingual UI/GUI app intent vs non-live visual docs (README/SVG), gated on action intent."""
    stripped = _strip_ignored_regions(text)
    lower = stripped.lower()
    if is_question_only is None:
        is_question_only = _is_read_only_question(stripped)
    if has_action_verb is None:
        has_action_verb = _has_action_verb(stripped, include_soft=not _is_question_framed(stripped))

    has_test_gui_mod = _TEST_GUI_MODIFIER_RE.search(stripped) is not None
    has_live_kw = any(_matches_term(kw, lower) for kw in _LIVE_GUI_KEYWORDS)
    has_visual_kw = any(_matches_term(kw, lower) for kw in _VISUAL_DOC_KEYWORDS) or (
        _matches_term("readme", lower) and any(_matches_term(cue, lower) for cue in _README_VISUAL_CUES)
    )

    if is_question_only and not has_test_gui_mod:
        return {
            "has_gui_keywords": has_live_kw,
            "is_live_gui_app": False,
            "is_visual_doc": False,
            "requires_gui_verification": False,
        }

    can_trigger = bool(has_action_verb or force_action_context or has_test_gui_mod)
    is_live_gui_app = bool((has_live_kw and can_trigger) or has_test_gui_mod)
    is_visual_doc = bool(has_visual_kw and can_trigger and not is_live_gui_app)
    return {
        "has_gui_keywords": has_live_kw,
        "is_live_gui_app": is_live_gui_app,
        "is_visual_doc": is_visual_doc,
        "requires_gui_verification": is_live_gui_app,
    }


def select_auto_subskills(prompt: str, *, force_action_context: bool = False) -> list[str]:
    """Zero-LLM sub-skill selector for asw-ui-ux, asw-test-gui, asw-debug, asw-refactor, asw-cleanup."""
    if not prompt or not isinstance(prompt, str):
        return []
    stripped = _strip_ignored_regions(prompt)
    lower = stripped.lower()
    is_q_framed = _is_question_framed(stripped)
    is_q_only = _is_read_only_question(stripped)
    has_action = _has_action_verb(stripped, include_soft=not is_q_framed)
    has_test_gui_mod = _TEST_GUI_MODIFIER_RE.search(stripped) is not None

    if is_q_only and not has_test_gui_mod:
        return []

    subskills: list[str] = []
    gui_info = _detect_gui_intent(
        stripped,
        has_action_verb=has_action,
        is_question_only=is_q_only,
        force_action_context=force_action_context,
    )
    if gui_info["is_live_gui_app"]:
        subskills.extend(["asw-ui-ux", "asw-test-gui"])
    elif gui_info["is_visual_doc"]:
        subskills.append("asw-ui-ux")

    debug_stripped = _strip_hypothetical_clauses(stripped)
    debug_lower = debug_stripped.lower()
    debug_is_q_framed = _is_question_framed(debug_stripped)
    has_crash_symptom = (not debug_is_q_framed) and any(_matches_term(t, debug_lower) for t in _CRASH_SYMPTOM_TERMS)
    has_debug_term = any(_matches_term(t, debug_lower) for t in _DEBUG_TRIGGER_TERMS)
    if has_debug_term and (has_action or force_action_context or has_crash_symptom):
        subskills.append("asw-debug")

    if any(_matches_term(t, lower) for t in _REFACTOR_TRIGGER_TERMS) and (
        has_action or force_action_context or not is_q_framed
    ):
        subskills.append("asw-refactor")

    if any(_matches_term(t, lower) for t in _CLEANUP_TRIGGER_TERMS) and (
        has_action or force_action_context or not is_q_framed
    ):
        subskills.append("asw-cleanup")

    rea_info = detect_reference_product_intent(
        prompt,
        is_consultation=(is_q_only and not force_action_context),
        auto_subskills=subskills,
    )
    if rea_info["needs_recon"]:
        subskills.append("rea-reference-recon")

    deduped: list[str] = []
    for s in subskills:
        if s not in deduped:
            deduped.append(s)
    return deduped[:8]


_HELIUM_BACKEND_CACHE_TTL_SEC = 2.0
_HELIUM_BACKEND_CACHE: dict[str, object] = {}
_HELIUM_BACKEND_CACHE_LOCK = threading.Lock()


def _import_omniroute_guard() -> object | None:
    try:
        import omniroute_guard
        return omniroute_guard
    except ImportError:
        sibling = Path(__file__).resolve().parent / "omniroute_guard.py"
        if not sibling.is_file():
            return None
        import importlib.util
        spec = importlib.util.spec_from_file_location("omniroute_guard", str(sibling))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["omniroute_guard"] = mod
        spec.loader.exec_module(mod)
        return mod


def _load_skill_loop_registry(repo_path: Path | str | None = None) -> dict[str, dict[str, object]] | None:
    """Load optional sidecar skill_registry.json fail-open for utility reranking."""
    base_dir = Path(repo_path) if repo_path is not None else Path.cwd()
    reg_path = base_dir / ".antigravity" / "skill_loop_state" / "skill_registry.json"
    if not reg_path.is_file():
        return None
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _apply_skill_loop_priors(
    candidates: list[tuple[str, float]],
    repo_path: Path | str | None = None,
) -> list[tuple[str, float]]:
    """Filter deprecated skills and add bounded measured_utility delta [-0.35, 0.35]."""
    if not candidates:
        return candidates
    registry = _load_skill_loop_registry(repo_path)
    if not registry:
        return candidates
    adjusted: list[tuple[str, float]] = []
    for skill_name, raw_score in candidates:
        entry = registry.get(skill_name)
        if not isinstance(entry, dict):
            adjusted.append((skill_name, float(raw_score)))
            continue
        if str(entry.get("status") or "active").lower() == "deprecated":
            continue
        try:
            util = float(entry.get("measured_utility", 0.0) or 0.0)
        except (TypeError, ValueError):
            util = 0.0
        if not math.isfinite(util):
            util = 0.0
        delta = max(-0.35, min(0.35, util))
        adjusted.append((skill_name, float(raw_score) + delta))
    return adjusted


_LAYA_DAEMON_SERVICE_ID = "antigravity-laya-daemon"


def _import_laya_daemon():
    try:
        import laya_daemon
        return laya_daemon
    except ImportError:
        sibling = Path(__file__).resolve().parent / "laya_daemon.py"
        if not sibling.is_file():
            return None
        import importlib.util
        spec = importlib.util.spec_from_file_location("laya_daemon", str(sibling))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["laya_daemon"] = mod
        spec.loader.exec_module(mod)
        return mod


def _is_loopback_port_listening(server_url: str, timeout: float = 0.025) -> bool:
    """Fast loopback TCP check to avoid 1.8s Windows SYN-retry stalls on closed ports."""
    if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
        return True
    parsed = urllib.parse.urlsplit(server_url)
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost"):
        return True
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_laya_daemon_health(server_url: str, timeout: float = 0.15) -> dict[str, object] | None:
    """Verify endpoint returns 200 OK with exact Laya daemon service identity."""
    if not _is_loopback_port_listening(server_url):
        return None
    req = urllib.request.Request(f"{server_url.rstrip('/')}/health", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if int(getattr(resp, "status", 0)) != 200:
                return None
            parsed = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if not isinstance(parsed, dict) or parsed.get("service") != _LAYA_DAEMON_SERVICE_ID:
        return None
    return parsed


def _extract_laya_skill_noul(answers: object, q_key: str) -> float | None:
    if not isinstance(answers, dict):
        return None
    entry = answers.get(q_key)
    if not isinstance(entry, dict) or "noul" not in entry:
        return None
    try:
        val = float(entry["noul"])
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, val)) if math.isfinite(val) else None


class DecisionRouter:
    """System 1 decision router evaluating developer prompts, diffs, and findings."""

    def __init__(
        self,
        server_url: str | None = None,
        enable_inproc: bool | None = None,
        config: dict[str, object] | None = None,
    ):
        self.config = config if config is not None else load_decision_config()
        self.enabled = bool(self.config.get("enabled", True))
        self._daemon_configured = bool(
            server_url
            or os.environ.get("LAYA_SERVER_URL")
            or self.config.get("use_daemon", False)
        )
        self._auto_start_daemon = bool(self.config.get("auto_start_daemon", True))
        self.server_url = (
            server_url
            or os.environ.get("LAYA_SERVER_URL")
            or str(self.config.get("server_url") or "http://127.0.0.1:8766")
        )
        if enable_inproc is None:
            self.enable_inproc = os.environ.get("LAYA_ENABLE_INPROC", "0").lower() in ("1", "true")
        else:
            self.enable_inproc = enable_inproc

        self._laya_router = None
        if not self.enabled:
            self.device_info: dict[str, object] = {
                "device": "disabled",
                "max_loaded": 0,
                "gpu_name": None,
                "total_vram_mib": None,
                "free_vram_mib": None,
                "compute_cap": None,
                "reason": "decision_model_disabled",
            }
        else:
            self.device_info = select_optimal_device()
            self._init_inproc_if_enabled()

    @staticmethod
    def _resolve_local_laya_snapshot(preferred: str = "multilingual") -> tuple[str | None, str | None]:
        """Find cached HuggingFace snapshot on disk to bypass HTTP Hub check (12.4s -> 2.48s)."""
        hub_dir = Path.home() / ".cache" / "huggingface" / "hub" / "models--convaiinnovations--laya" / "snapshots"
        if not hub_dir.is_dir():
            return None, None
        snaps = list(hub_dir.iterdir())
        if preferred == "multilingual":
            for s in snaps:
                if (s / "multilingual" / "model.safetensors").is_file():
                    return str(s), "multilingual"
        for s in snaps:
            if (s / "model.safetensors").is_file():
                return str(s), None
        return None, None

    def _init_inproc_if_enabled(self) -> None:
        if not self.enabled or not self.enable_inproc:
            return
        try:
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            import torch  # type: ignore
            import laya  # type: ignore

            dev = str(self.device_info.get("device", "cpu"))
            if dev == "cpu":
                if bool(self.config.get("flush_denormal", True)):
                    torch.set_flush_denormal(True)
                threads = int(self.config.get("cpu_threads", os.cpu_count() or 12))
                if threads > 0:
                    torch.set_num_threads(threads)

            if bool(self.config.get("use_local_snapshot_fastload", True)):
                pref = str(self.config.get("preferred_checkpoint", "multilingual"))
                snap_path, sub = self._resolve_local_laya_snapshot(pref)
                if snap_path is not None:
                    self._laya_router = laya.Agent(snap_path, subfolder=sub, device=dev)
                    return

            max_l = int(self.device_info.get("max_loaded", 1))
            self._laya_router = laya.Router(device=dev, max_loaded=max_l)
        except Exception:
            self._laya_router = None

    def ensure_laya_daemon_started(
        self,
        *,
        allow_in_pytest: bool = False,
        state_file: Path | None = None,
        spawner: object = None,
    ) -> dict[str, object]:
        """Lazily spawn detached local Laya daemon when enabled, configured, and unlocked."""
        if not self.enabled or not self._daemon_configured or not self._auto_start_daemon:
            return {
                "started": False,
                "ready": False,
                "reachable": False,
                "reason": "autostart_disabled_config",
                "pid": None,
                "server_url": self.server_url,
            }
        ld = _import_laya_daemon()
        if ld is None or not hasattr(ld, "ensure_daemon_running"):
            return {
                "started": False,
                "ready": False,
                "reachable": False,
                "reason": "laya_daemon_module_unavailable",
                "pid": None,
                "server_url": self.server_url,
            }
        return ld.ensure_daemon_running(
            self.server_url,
            state_file=state_file,
            allow_in_pytest=allow_in_pytest,
            spawner=spawner,
            auto_start_enabled=self._auto_start_daemon,
        )

    def _maybe_autostart_daemon(self) -> None:
        if self._daemon_configured and self._auto_start_daemon:
            self.ensure_laya_daemon_started()

    def _is_laya_daemon_ready(self) -> bool:
        if not self.enabled or not self._daemon_configured:
            return False
        timeout = min(0.25, float(self.config.get("daemon_timeout_sec", 0.65)))
        health = _probe_laya_daemon_health(self.server_url, timeout=timeout)
        return bool(health is not None and health.get("ready", True))

    def preflight(self) -> dict[str, object]:
        """Check availability of GPU device, Laya SDK, and local Laya HTTP daemon."""
        if not self.enabled:
            return {
                "enabled": False,
                "status": "disabled",
                "backend": "disabled",
                "laya_sdk_installed": False,
                "laya_server_reachable": False,
                "device_info": self.device_info,
            }
        sdk_installed = False
        try:
            import laya

            sdk_installed = True
        except ImportError:
            sdk_installed = False

        self._maybe_autostart_daemon()
        timeout = min(0.35, float(self.config.get("daemon_timeout_sec", 0.65)))
        health = _probe_laya_daemon_health(self.server_url, timeout=timeout)
        server_reachable = bool(health is not None and health.get("ready", True))

        if server_reachable:
            backend = "laya_daemon"
        elif self._laya_router is not None:
            backend = "laya_inproc"
        else:
            backend = "system1_calibrated_fallback"

        return {
            "device_info": self.device_info,
            "laya_sdk_installed": sdk_installed,
            "laya_server_reachable": server_reachable,
            "active_backend": backend,
            "daemon_health": health,
            "helium_backend": self.resolve_helium_backend(),
        }

    def resolve_helium_backend(self, *, force_refresh: bool = False) -> dict[str, object]:
        """Resolve active local Helium LLM endpoint or native Gemini 4 Helium fallback with short TTL cache."""
        if not self.enabled:
            return {
                "active": False,
                "status": "DISABLED",
                "endpoint": None,
                "model": None,
                "models": [],
                "server": None,
                "fallback_model": "gemini-4-helium",
                "fallback_subagent_model": "flash",
                "reason": "decision_router_disabled",
                "payload_bytes_sent": 0,
                "running_servers": [],
                "rejected_urls": [],
            }

        raw_urls = self.config.get("local_llm_urls")
        cfg_urls = (
            tuple(str(u).strip() for u in raw_urls if str(u).strip())
            if isinstance(raw_urls, (list, tuple))
            else ()
        )
        og = _import_omniroute_guard()
        resolve_fn = getattr(og, "resolve_local_helium_target", None) if og is not None else None
        cache_key: tuple[object, ...] = (
            os.environ.get("ASW_LOCAL_HELIUM_AUTO"),
            os.environ.get("ASW_LOCAL_LLM_URLS"),
            bool(self.config.get("local_helium_auto", True)),
            cfg_urls,
            id(resolve_fn),
        )
        now = time.monotonic()
        if not force_refresh:
            with _HELIUM_BACKEND_CACHE_LOCK:
                cached = _HELIUM_BACKEND_CACHE.get("entry")
                if isinstance(cached, tuple) and len(cached) == 3:
                    cached_key, cached_ts, cached_val = cached
                    if cached_key == cache_key and (now - cached_ts) < _HELIUM_BACKEND_CACHE_TTL_SEC and isinstance(cached_val, dict):
                        return copy.deepcopy(cached_val)

        if callable(resolve_fn):
            res = resolve_fn(config=self.config)
        else:
            res = {
                "active": False,
                "status": "LOCAL_HELIUM_FALLBACK",
                "endpoint": None,
                "model": None,
                "models": [],
                "server": None,
                "fallback_model": "gemini-4-helium",
                "fallback_subagent_model": "flash",
                "reason": "omniroute_guard_unavailable",
                "payload_bytes_sent": 0,
                "running_servers": [],
                "rejected_urls": [],
            }
        with _HELIUM_BACKEND_CACHE_LOCK:
            _HELIUM_BACKEND_CACHE["entry"] = (cache_key, now, copy.deepcopy(res))
        return copy.deepcopy(res)

    def select_auto_subskills(self, prompt: str, *, force_action_context: bool = False) -> list[str]:
        """Select zero-LLM auto sub-skills (asw-ui-ux, asw-test-gui, asw-debug, asw-refactor, asw-cleanup)."""
        if not self.enabled:
            return []
        return select_auto_subskills(prompt, force_action_context=force_action_context)

    def assess_clarification_need(
        self,
        prompt: str,
        *,
        execution_mode: str = "mode_3",
        recommended_command: str = "asw-loop",
        is_consultation: bool = False,
        auto_subskills: list[str] | None = None,
    ) -> dict[str, object]:
        """Assess whether a prompt requires a selective Spec-Kit clarification gate."""
        return assess_clarification_need(
            prompt,
            execution_mode=execution_mode,
            recommended_command=recommended_command,
            is_consultation=is_consultation,
            auto_subskills=auto_subskills,
            enabled=self.enabled,
        )

    def detect_reference_product_intent(
        self,
        prompt: str,
        *,
        execution_mode: str = "mode_3",
        recommended_command: str = "asw-loop",
        is_consultation: bool = False,
        auto_subskills: list[str] | None = None,
    ) -> dict[str, object]:
        """Detect explicit REA cues or reference-product analogies for recon gating."""
        return detect_reference_product_intent(
            prompt,
            execution_mode=execution_mode,
            recommended_command=recommended_command,
            is_consultation=is_consultation,
            auto_subskills=auto_subskills,
            enabled=self.enabled,
        )

    def _is_adaptive_effort_enabled(self) -> bool:
        return _resolve_adaptive_effort_flag(self.config)

    def route_prompt(self, prompt: str, *, repo_path: Path | str | None = None) -> dict[str, object]:
        """Route a user prompt into Mode 0-5, Quad-Model Tier, GUI gate, and subagent requirements."""
        if not self.enabled:
            return {
                "enabled": False,
                "status": "disabled",
                "backend": "disabled",
                "requires_gui_verification": False,
                "requires_subagent_plan_wave": False,
                "auto_subskills": [],
                "selected_skills": [],
                "opt_tokens": 0.0,
                "choice": "disabled",
                "score": 0.0,
                "noul": 0.0,
                "probabilities": {},
                "answer_confidence": 0.0,
                "execution_mode": "disabled",
                "recommended_mode": "disabled",
                "recommended_command": "disabled",
                "is_consultation": False,
                "recommended_tier": "disabled",
                "clarification_gate": assess_clarification_need(prompt, enabled=False),
                "reference_recon": detect_reference_product_intent(prompt, enabled=False),
                "effort_routing": compute_effort_and_topology(prompt, router_enabled=False),
                "helium_backend": self.resolve_helium_backend(),
                "device_info": self.device_info,
            }

        self._maybe_autostart_daemon()

        if not prompt or not isinstance(prompt, str) or not prompt.strip():
            return self._build_decision(
                choice="mode_1",
                execution_mode="mode_1",
                recommended_command="asw-consultation",
                is_consultation=True,
                recommended_tier="carbon_plan_research",
                requires_gui_verification=False,
                requires_subagent_plan_wave=False,
                answer_confidence=0.5,
                noul=0.1,
                auto_subskills=[],
                prompt_for_skills="",
            )

        trimmed = prompt.strip()
        stripped = _strip_ignored_regions(trimmed)
        has_xhigh = _XHIGH_CMD_RE.search(stripped) is not None

        # M1: Leading command priority + quoted command immunity (ignoring path substrings like foo/asw/bar)
        leading_match = _LEADING_SLASH_CMD_RE.match(stripped)
        slash_match = leading_match or _ANY_SLASH_CMD_RE.search(stripped)
        if slash_match:
            cmd = slash_match.group(1).lower()
            body = stripped[slash_match.end():].strip() if leading_match else stripped
            eval_text = body if body else stripped
            has_test_gui_mod = _TEST_GUI_MODIFIER_RE.search(stripped) is not None
            is_q_only = _is_read_only_question(eval_text)

            if "plan" in cmd:
                gui_info = _detect_gui_intent(eval_text, force_action_context=not is_q_only)
                auto_subskills = select_auto_subskills(eval_text, force_action_context=not is_q_only)
                return self._build_decision(
                    choice="mode_3",
                    execution_mode="mode_3",
                    recommended_command="asw-plan",
                    is_consultation=False,
                    recommended_tier="carbon_plan_research",
                    requires_gui_verification=bool(gui_info["requires_gui_verification"]) or has_test_gui_mod,
                    requires_subagent_plan_wave=True,
                    answer_confidence=1.0,
                    noul=0.2,
                    auto_subskills=auto_subskills,
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            elif "clarify" in cmd:
                gui_info = _detect_gui_intent(eval_text, force_action_context=not is_q_only)
                auto_subskills = select_auto_subskills(eval_text, force_action_context=not is_q_only)
                req_gui = bool(gui_info["requires_gui_verification"]) or has_test_gui_mod
                return self._build_decision(
                    choice="mode_3",
                    execution_mode="mode_3",
                    recommended_command="asw-clarify",
                    is_consultation=False,
                    recommended_tier="carbon_plan_research",
                    requires_gui_verification=req_gui,
                    requires_subagent_plan_wave=True,
                    answer_confidence=1.0,
                    noul=0.85 if req_gui else 0.2,
                    auto_subskills=auto_subskills,
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            elif "test-gui" in cmd:
                auto_subskills = select_auto_subskills(eval_text, force_action_context=True)
                for req_skill in ("asw-ui-ux", "asw-test-gui"):
                    if req_skill not in auto_subskills:
                        auto_subskills.append(req_skill)
                return self._build_decision(
                    choice="mode_3",
                    execution_mode="mode_3",
                    recommended_command="asw-test-gui",
                    is_consultation=False,
                    recommended_tier="helium_implement_tdd",
                    requires_gui_verification=True,
                    requires_subagent_plan_wave=True,
                    answer_confidence=1.0,
                    noul=0.9,
                    auto_subskills=auto_subskills[:8],
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            elif "start-work" in cmd:
                gui_info = _detect_gui_intent(eval_text, force_action_context=True)
                auto_subskills = select_auto_subskills(eval_text, force_action_context=True)
                return self._build_decision(
                    choice="mode_3",
                    execution_mode="mode_3",
                    recommended_command="asw-start-work",
                    is_consultation=False,
                    recommended_tier="helium_implement_tdd",
                    requires_gui_verification=bool(gui_info["requires_gui_verification"]) or has_test_gui_mod,
                    requires_subagent_plan_wave=True,
                    answer_confidence=1.0,
                    noul=0.2,
                    auto_subskills=auto_subskills,
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            elif "review" in cmd:
                return self._build_decision(
                    choice="mode_2",
                    execution_mode="mode_2",
                    recommended_command="asw-review",
                    is_consultation=False,
                    recommended_tier="neon_qa_review",
                    requires_gui_verification=False,
                    requires_subagent_plan_wave=False,
                    answer_confidence=1.0,
                    noul=0.1,
                    auto_subskills=[],
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            elif "goal" in cmd:
                gui_info = _detect_gui_intent(eval_text, force_action_context=not is_q_only)
                auto_subskills = select_auto_subskills(eval_text, force_action_context=not is_q_only)
                return self._build_decision(
                    choice="mode_5",
                    execution_mode="mode_5",
                    recommended_command="asw-goal",
                    is_consultation=False,
                    recommended_tier="carbon_plan_research",
                    requires_gui_verification=bool(gui_info["requires_gui_verification"]) or has_test_gui_mod,
                    requires_subagent_plan_wave=True,
                    answer_confidence=1.0,
                    noul=0.1,
                    auto_subskills=auto_subskills,
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            elif "cleanup" in cmd:
                auto_subskills = select_auto_subskills(eval_text, force_action_context=True)
                if "asw-cleanup" not in auto_subskills:
                    auto_subskills = ["asw-cleanup", *auto_subskills]
                return self._build_decision(
                    choice="mode_2",
                    execution_mode="mode_2",
                    recommended_command="asw-cleanup",
                    is_consultation=False,
                    recommended_tier="helium_implement_tdd",
                    requires_gui_verification=False,
                    requires_subagent_plan_wave=False,
                    answer_confidence=1.0,
                    noul=0.1,
                    auto_subskills=auto_subskills[:8],
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            elif "xhigh" in cmd:
                gui_info = _detect_gui_intent(eval_text, force_action_context=True)
                auto_subskills = select_auto_subskills(eval_text, force_action_context=True)
                req_gui = bool(gui_info["requires_gui_verification"]) or has_test_gui_mod
                if req_gui and "asw-test-gui" not in auto_subskills:
                    auto_subskills = [*auto_subskills, "asw-test-gui"]
                return self._build_decision(
                    choice="mode_3",
                    execution_mode="mode_3",
                    recommended_command="asw-loop",
                    is_consultation=False,
                    recommended_tier="carbon_plan_research",
                    requires_gui_verification=req_gui,
                    requires_subagent_plan_wave=True,
                    answer_confidence=1.0,
                    noul=0.85 if req_gui else 0.3,
                    auto_subskills=auto_subskills[:8],
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )
            else:  # asw / asw-loop
                if cmd == "asw" and is_q_only and not has_test_gui_mod and not has_xhigh:
                    return self._build_decision(
                        choice="mode_1",
                        execution_mode="mode_1",
                        recommended_command="asw-consultation",
                        is_consultation=True,
                        recommended_tier="carbon_plan_research",
                        requires_gui_verification=False,
                        requires_subagent_plan_wave=False,
                        answer_confidence=1.0,
                        noul=0.15,
                        auto_subskills=[],
                        prompt_for_skills=trimmed,
                        repo_path=repo_path,
                    )

                gui_info = _detect_gui_intent(eval_text, force_action_context=has_xhigh)
                auto_subskills = select_auto_subskills(eval_text, force_action_context=has_xhigh)
                req_gui = bool(gui_info["requires_gui_verification"]) or has_test_gui_mod
                if req_gui and "asw-test-gui" not in auto_subskills:
                    auto_subskills = [*auto_subskills, "asw-test-gui"]
                return self._build_decision(
                    choice="mode_3",
                    execution_mode="mode_3",
                    recommended_command="asw-loop",
                    is_consultation=False,
                    recommended_tier="carbon_plan_research",
                    requires_gui_verification=req_gui,
                    requires_subagent_plan_wave=True,
                    answer_confidence=1.0,
                    noul=0.85 if req_gui else 0.3,
                    auto_subskills=auto_subskills[:8],
                    prompt_for_skills=trimmed,
                    repo_path=repo_path,
                )

        if has_xhigh:
            has_test_gui_mod = _TEST_GUI_MODIFIER_RE.search(stripped) is not None
            gui_info = _detect_gui_intent(stripped, force_action_context=True)
            auto_subskills = select_auto_subskills(stripped, force_action_context=True)
            req_gui = bool(gui_info["requires_gui_verification"]) or has_test_gui_mod
            if req_gui and "asw-test-gui" not in auto_subskills:
                auto_subskills = [*auto_subskills, "asw-test-gui"]
            return self._build_decision(
                choice="mode_3",
                execution_mode="mode_3",
                recommended_command="asw-loop",
                is_consultation=False,
                recommended_tier="carbon_plan_research",
                requires_gui_verification=req_gui,
                requires_subagent_plan_wave=True,
                answer_confidence=1.0,
                noul=0.85 if req_gui else 0.3,
                auto_subskills=auto_subskills[:8],
                prompt_for_skills=trimmed,
                repo_path=repo_path,
            )

        # M2: Implicit multi-step / UI feature prompts & Mode 1 consultation (Bilingual CZ / EN)
        lower = stripped.lower()
        is_q_framed = _is_question_framed(stripped)
        is_q_only = _is_read_only_question(stripped)
        has_action = _has_action_verb(stripped, include_soft=not is_q_framed)
        has_test_gui_mod = _TEST_GUI_MODIFIER_RE.search(stripped) is not None

        gui_info = _detect_gui_intent(
            stripped,
            has_action_verb=has_action,
            is_question_only=is_q_only,
        )
        has_gui = bool(gui_info["requires_gui_verification"])
        auto_subskills = select_auto_subskills(stripped)

        if is_q_only and not has_test_gui_mod:
            return self._build_decision(
                choice="mode_1",
                execution_mode="mode_1",
                recommended_command="asw-consultation",
                is_consultation=True,
                recommended_tier="carbon_plan_research",
                requires_gui_verification=False,
                requires_subagent_plan_wave=False,
                answer_confidence=0.90,
                noul=0.15,
                auto_subskills=[],
                prompt_for_skills=trimmed,
                repo_path=repo_path,
            )

        # Mode 4: Emergency rollback / restore / revert prompts (unless paired with engineering/feature creation verbs)
        engineering_feature_verbs = [
            "implement", "build", "add", "create", "design", "refactor", "integrate", "develop", "test", "write",
            "vytvoř", "přidej", "implementuj", "navrhni", "postav", "integruj", "uprav", "otestuj",
        ]
        has_engineering_verb = any(_matches_term(v, lower) for v in engineering_feature_verbs)
        mode4_patterns = [
            r"\brollback\b",
            r"\bemergency\s+restore\b",
            r"\brevert\s+production\b",
            r"\bnouzová\s+obnova\b",
        ]
        if any(re.search(pat, lower) for pat in mode4_patterns) and not has_engineering_verb:
            base_decision = self._build_decision(
                choice="mode_4",
                execution_mode="mode_4",
                recommended_command="asw-loop",
                is_consultation=False,
                recommended_tier="helium_implement_tdd",
                requires_gui_verification=False,
                requires_subagent_plan_wave=False,
                answer_confidence=0.95,
                noul=0.15,
                auto_subskills=auto_subskills,
                prompt_for_skills=trimmed,
                repo_path=repo_path,
            )
            return self._enrich_with_laya(trimmed, base_decision)

        # Mode 0: Fast operational build / test / run / lint commands (without code-change/fix/creation verbs or GUI design)
        code_change_verbs = [
            "fix", "repair", "patch", "modify", "update", "refactor",
            "add", "implement", "create", "integrate", "develop", "design", "verify",
            "oprav", "uprav", "změň", "přidej", "vytvoř", "implementuj", "postav", "integruj", "navrhni", "ověř",
        ]
        has_code_change_verb = any(_matches_term(v, lower) for v in code_change_verbs)
        mode0_patterns = [
            r"\brun\s+(?:pytest|unit\s+tests|tests?|lint(?:er)?|build)\b",
            r"\bbuild\s+(?:debug|release|project|app)\b",
            r"\bcmake\s+--build\b",
            r"\bnpm\s+(?:test|run\s+(?:build|lint|test))\b",
            r"\bpytest\b",
            r"\bspusť\s+testy\b",
            r"\bzkompiluj\b",
        ]
        if any(re.search(pat, lower) for pat in mode0_patterns) and not has_code_change_verb and not has_gui:
            base_decision = self._build_decision(
                choice="mode_0",
                execution_mode="mode_0",
                recommended_command="asw-loop",
                is_consultation=False,
                recommended_tier="helium_implement_tdd",
                requires_gui_verification=False,
                requires_subagent_plan_wave=False,
                answer_confidence=0.92,
                noul=0.1,
                auto_subskills=[],
                prompt_for_skills=trimmed,
                repo_path=repo_path,
            )
            return self._enrich_with_laya(trimmed, base_decision)

        # Feature / action verbs (CZ & EN)
        has_feature_verb = _has_action_verb(stripped, include_soft=False)
        has_reference_recon = "rea-reference-recon" in auto_subskills

        is_multi_step = has_feature_verb and (
            "," in lower or " a " in lower or " and " in lower or has_gui or has_reference_recon or len(lower.split()) > 7
        )

        if is_multi_step or (has_gui and has_feature_verb):
            noul = 0.85 if has_gui else 0.70
            base_decision = self._build_decision(
                choice="mode_3",
                execution_mode="mode_3",
                recommended_command="asw-loop",
                is_consultation=False,
                recommended_tier="carbon_plan_research",
                requires_gui_verification=has_gui,
                requires_subagent_plan_wave=True,
                answer_confidence=0.92,
                noul=noul,
                auto_subskills=auto_subskills,
                prompt_for_skills=trimmed,
                repo_path=repo_path,
            )
            return self._enrich_with_laya(trimmed, base_decision)

        # Default fallback
        if has_feature_verb or bool(auto_subskills):
            base_decision = self._build_decision(
                choice="mode_2",
                execution_mode="mode_2",
                recommended_command="asw-loop",
                is_consultation=False,
                recommended_tier="helium_implement_tdd",
                requires_gui_verification=has_gui,
                requires_subagent_plan_wave=False,
                answer_confidence=0.80,
                noul=0.4,
                auto_subskills=auto_subskills,
                prompt_for_skills=trimmed,
                repo_path=repo_path,
            )
            return self._enrich_with_laya(trimmed, base_decision)

        base_decision = self._build_decision(
            choice="mode_1",
            execution_mode="mode_1",
            recommended_command="asw-consultation",
            is_consultation=True,
            recommended_tier="carbon_plan_research",
            requires_gui_verification=False,
            requires_subagent_plan_wave=False,
            answer_confidence=0.75,
            noul=0.2,
            auto_subskills=[],
            prompt_for_skills=trimmed,
        )
        return self._enrich_with_laya(trimmed, base_decision)

    def _laya_questions_schema(self) -> dict[str, dict[str, object]]:
        if bool(self.config.get("compact_question_schema", True)):
            return {
                "execution_mode": {
                    "type": "choice",
                    "instructions": "Mode:",
                    "criteria": {
                        "mode_0": "build/run",
                        "mode_1": "explain/research",
                        "mode_2": "small fix",
                        "mode_3": "multi-step feature/UI",
                        "mode_4": "rollback",
                        "mode_5": "long program",
                    },
                },
            }
        return {
            "execution_mode": {
                "type": "choice",
                "instructions": "Select the development execution mode for this software engineering request.",
                "criteria": {
                    "mode_0": "Fast operational build, test, or run command",
                    "mode_1": "Read-only investigation, explanation, or research analysis",
                    "mode_2": "Small single-file bugfix or minor change",
                    "mode_3": "Complex multi-step feature delivery requiring plan and subagents",
                    "mode_4": "Emergency production rollback or restore",
                    "mode_5": "Long-horizon autonomous research program",
                },
            },
            "requires_gui_verification": {
                "type": "noul",
                "instructions": "Does this request touch UI, frontend, dashboard, or browser rendering?",
            },
            "requires_subagent_plan_wave": {
                "type": "noul",
                "instructions": "Is this a multi-step engineering change that requires a plan and subagent waves?",
            },
        }

    def _post_laya_predict(self, payload_obj: dict[str, object]) -> dict[str, object] | None:
        if not self._daemon_configured or not _is_loopback_port_listening(self.server_url):
            return None
        try:
            timeout = float(self.config.get("daemon_timeout_sec", 0.65))
            payload = json.dumps(payload_obj).encode("utf-8")
            req = urllib.request.Request(
                f"{self.server_url.rstrip('/')}/predict",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if int(getattr(resp, "status", 0)) != 200:
                    return None
                parsed = json.loads(resp.read().decode("utf-8"))
                return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def _enrich_with_laya(self, prompt: str, base_decision: dict[str, object]) -> dict[str, object]:
        """Enrich or score via live Laya daemon or in-proc Laya Router when active."""
        raw: dict[str, object] | None = None
        backend_name = ""
        schema = self._laya_questions_schema()

        if self._laya_router is not None:
            try:
                res = self._laya_router.predict(prompt, schema)
                if isinstance(res, dict):
                    raw = res
                    backend_name = "laya_inproc"
            except Exception:
                raw = None
        else:
            parsed = self._post_laya_predict({"text": prompt, "state": prompt, "questions": schema})
            if parsed is not None:
                raw = parsed
                backend_name = "laya_daemon"

        if not raw:
            return base_decision

        try:
            answers = raw.get("answers", {})
            mode_ans = answers.get("execution_mode", {}) if isinstance(answers, dict) else {}
            gui_ans = answers.get("requires_gui_verification", {}) if isinstance(answers, dict) else {}
            if isinstance(mode_ans, dict) and "choice" in mode_ans:
                choice = str(mode_ans["choice"])
                conf = float(mode_ans.get("answer_confidence", base_decision["answer_confidence"]))
                probs = mode_ans.get("probabilities", base_decision["probabilities"])
                has_gui_noul = isinstance(gui_ans, dict) and "noul" in gui_ans and gui_ans["noul"] is not None
                gui_noul = float(gui_ans["noul"]) if has_gui_noul else None
                base_decision["backend"] = backend_name
                base_decision["laya_routing"] = raw.get("routing")
                override_threshold = 0.96 if base_decision["choice"] in ("mode_0", "mode_4") else 0.70
                if conf >= override_threshold:
                    prev_choice = base_decision.get("choice")
                    base_decision["choice"] = choice
                    base_decision["execution_mode"] = choice
                    base_decision["recommended_mode"] = choice
                    base_decision["is_consultation"] = choice == "mode_1"
                    if choice == "mode_1":
                        base_decision["recommended_command"] = "asw-consultation"
                        if isinstance(base_decision.get("selected_skills"), list):
                            base_decision["selected_skills"] = [
                                s
                                for s in base_decision["selected_skills"]
                                if s not in ("implementation-developer", "validator-build-test-agent", "rea-reference-recon")
                            ]
                    elif prev_choice == "mode_1" or base_decision.get("recommended_command") == "asw-consultation":
                        _laya_non_consult_cmds = {
                            "mode_3": "asw-plan",
                            "mode_5": "asw-plan",
                            "mode_4": "asw-debug",
                            "mode_0": "asw-loop",
                            "mode_2": "asw-loop",
                        }
                        base_decision["recommended_command"] = _laya_non_consult_cmds.get(choice, "asw-loop")
                    base_decision["recommended_tier"] = (
                        "carbon_plan_research"
                        if choice in ("mode_1", "mode_3", "mode_5")
                        else "helium_implement_tdd"
                    )
                    base_decision["score"] = round(conf, 4)
                    base_decision["answer_confidence"] = round(conf, 4)
                    base_decision["probabilities"] = probs
                    if gui_noul is not None:
                        base_decision["noul"] = round(gui_noul, 4)
                        if not base_decision.get("is_consultation") and gui_noul >= 0.75:
                            base_decision["requires_gui_verification"] = True
                    base_decision["requires_subagent_plan_wave"] = choice in ("mode_3", "mode_5")
                    if choice == "mode_1" and isinstance(base_decision.get("auto_subskills"), list):
                        base_decision["auto_subskills"] = [
                            s for s in base_decision["auto_subskills"] if s != "rea-reference-recon"
                        ]
                    base_decision["clarification_gate"] = self.assess_clarification_need(
                        prompt,
                        execution_mode=choice,
                        recommended_command=str(base_decision.get("recommended_command", "asw-loop")),
                        is_consultation=bool(base_decision.get("is_consultation", False)),
                        auto_subskills=base_decision.get("auto_subskills") if isinstance(base_decision.get("auto_subskills"), list) else [],
                    )
                    base_decision["reference_recon"] = self.detect_reference_product_intent(
                        prompt,
                        execution_mode=choice,
                        recommended_command=str(base_decision.get("recommended_command", "asw-loop")),
                        is_consultation=bool(base_decision.get("is_consultation", False)),
                        auto_subskills=base_decision.get("auto_subskills") if isinstance(base_decision.get("auto_subskills"), list) else [],
                    )
                    if not bool(base_decision["reference_recon"].get("needs_recon")):
                        if isinstance(base_decision.get("auto_subskills"), list):
                            base_decision["auto_subskills"] = [
                                s for s in base_decision["auto_subskills"] if s != "rea-reference-recon"
                            ]
                        if isinstance(base_decision.get("selected_skills"), list):
                            base_decision["selected_skills"] = [
                                s for s in base_decision["selected_skills"] if s != "rea-reference-recon"
                            ]
                    base_decision["effort_routing"] = compute_effort_and_topology(
                        prompt,
                        execution_mode=choice,
                        recommended_command=str(base_decision.get("recommended_command", "asw-loop")),
                        is_consultation=bool(base_decision.get("is_consultation", False)),
                        auto_subskills=base_decision.get("auto_subskills") if isinstance(base_decision.get("auto_subskills"), list) else [],
                        selected_skills=base_decision.get("selected_skills") if isinstance(base_decision.get("selected_skills"), list) else [],
                        requires_gui_verification=bool(base_decision.get("requires_gui_verification", False)),
                        laya_score=conf,
                        laya_noul=gui_noul,
                        laya_active=True,
                        adaptive_effort_enabled=self._is_adaptive_effort_enabled(),
                        router_enabled=self.enabled,
                    )
        except Exception:
            pass
        return base_decision

    def _query_laya_skill_noul(
        self, prompt: str, questions: dict[str, dict[str, object]]
    ) -> dict[str, object] | None:
        if self._laya_router is not None:
            try:
                raw = self._laya_router.predict(prompt, questions)
                return raw.get("answers") if isinstance(raw, dict) and isinstance(raw.get("answers"), dict) else None
            except Exception:
                return None
        if not self._is_laya_daemon_ready():
            return None
        try:
            timeout = float(self.config.get("daemon_timeout_sec", 0.65))
            payload = json.dumps({"text": prompt, "state": prompt, "questions": questions}).encode("utf-8")
            req = urllib.request.Request(
                f"{self.server_url.rstrip('/')}/predict",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if int(getattr(resp, "status", 0)) != 200:
                    return None
                raw = json.loads(resp.read().decode("utf-8"))
                return raw.get("answers") if isinstance(raw, dict) and isinstance(raw.get("answers"), dict) else None
        except Exception:
            return None

    def _rerank_skills_with_laya(
        self,
        prompt: str,
        scored: list[tuple[str, float]],
        strong_matched: set[str],
    ) -> list[tuple[str, float]]:
        if not scored or (self._laya_router is None and not self._daemon_configured):
            return scored
        top_candidates = sorted(scored, key=lambda x: x[1], reverse=True)[:8]
        key_by_skill: dict[str, str] = {}
        questions: dict[str, dict[str, object]] = {}
        for skill_name, _ in top_candidates:
            q_key = f"skill_{skill_name.replace('-', '_')}"
            key_by_skill[skill_name] = q_key
            kws = ", ".join(CORE_SKILL_CATALOG_KEYWORDS.get(skill_name, [])[:5])
            questions[q_key] = {
                "type": "noul",
                "instructions": f"Relevant to {skill_name} ({kws})?",
            }
        answers = self._query_laya_skill_noul(prompt, questions)
        if not answers:
            return scored
        reranked: list[tuple[str, float]] = []
        for skill_name, base_score in scored:
            q_key = key_by_skill.get(skill_name)
            noul = _extract_laya_skill_noul(answers, q_key) if q_key else None
            if noul is None:
                reranked.append((skill_name, float(base_score)))
            elif noul < 0.25 and skill_name not in strong_matched:
                continue
            else:
                reranked.append((skill_name, float(base_score) + (noul - 0.35) * 1.5))
        return reranked

    def select_skills(
        self, prompt: str, max_skills: int = 8, *, repo_path: Path | str | None = None
    ) -> list[str]:
        """Select up to max_skills (capped at 8) relevant skills using word-boundary + negative-example disambiguation."""
        if not self.enabled:
            return []
        max_skills = min(max(max_skills, 1), 8)
        if not prompt or not isinstance(prompt, str) or not prompt.strip():
            return CORE_FALLBACK_SKILLS[: min(4, max_skills)]

        lower = _strip_quoted_spans(prompt).lower()
        scored: list[tuple[str, float]] = []
        strong_matched: set[str] = set()

        for skill_name, keywords in CORE_SKILL_CATALOG_KEYWORDS.items():
            matched = [kw for kw in keywords if _matches_term(kw, lower)]
            if not matched:
                continue

            score = len(matched)
            neg_rule = SKILL_NEGATIVE_EXAMPLES.get(skill_name)
            has_strong = False
            if neg_rule:
                strong_anchors = set(neg_rule.get("strong_anchors", []))
                ambiguous_set = set(neg_rule.get("ambiguous_only_suppress", []))
                negative_terms = neg_rule.get("negative_terms", [])
                cue_terms = neg_rule.get("require_cue_if_only_ambiguous", [])

                has_strong = any(kw in strong_anchors for kw in matched)
                only_ambiguous = bool(ambiguous_set) and all(kw in ambiguous_set for kw in matched)

                if not has_strong:
                    neg_hits = sum(1 for neg in negative_terms if _matches_term(neg, lower))
                    if neg_hits > 0 and (only_ambiguous or not strong_anchors):
                        continue
                    cue_targets = set(neg_rule.get("require_cue_only_for", ambiguous_set))
                    only_cue_target = bool(cue_targets) and all(kw in cue_targets for kw in matched)
                    if only_cue_target and cue_terms and not any(_matches_term(c, lower) for c in cue_terms):
                        continue
                else:
                    # Strong domain anchors earn an extra disambiguation weight above generic hits
                    strong_matched.add(skill_name)
                    score += sum(1 for kw in matched if kw in strong_anchors)

            scored.append((skill_name, float(score)))

        ranked = _apply_skill_loop_priors(scored, repo_path=repo_path)
        ranked = self._rerank_skills_with_laya(prompt, ranked, strong_matched)
        ranked.sort(key=lambda x: x[1], reverse=True)
        selected = [s[0] for s in ranked[:max_skills]]

        if not selected:
            return CORE_FALLBACK_SKILLS[: min(4, max_skills)]

        return selected

    def triage_finding(self, finding_text: str) -> dict[str, object]:
        """Triage a review finding into [patch], [bad_plan], or [defer] with severity."""
        if not self.enabled:
            return {
                "route": "[defer]",
                "severity_score": 0,
                "enabled": False,
                "status": "disabled",
                "explanation": "Decision router disabled",
            }

        if not finding_text or not isinstance(finding_text, str):
            return {
                "route": "[defer]",
                "severity_score": 1,
                "explanation": "Empty or invalid finding text",
            }

        lower = finding_text.lower()

        # Defect keywords indicating broken caller, contracts, or severe regressions
        defect_keywords = [
            "still called", "attributeerror", "deleted function", "missing adoption",
            "caller hop", "broken verification", "contract violation", "syntaxerror",
            "crash", "regression", "unresolved import", "chyba", "pád",
        ]
        is_defect = any(kw in lower for kw in defect_keywords)

        # Defer keywords indicating minor docs, formatting, or future ideas
        defer_keywords = [
            "out-of-scope", "typo", "formatting", "cosmetic", "future", "polish",
            "minor suggestion", "documentation only", "footer", "překlep", "kosmetick",
        ]
        is_defer = any(kw in lower for kw in defer_keywords)

        if is_defect:
            route = "[bad_plan]" if "contract violation" in lower or "frozen" in lower else "[patch]"
            return {
                "route": route,
                "severity_score": 5 if route == "[bad_plan]" else 4,
                "explanation": "Critical runtime or reference defect requiring code patch",
            }
        elif is_defer:
            return {
                "route": "[defer]",
                "severity_score": 1,
                "explanation": "Non-blocking documentation or cosmetic enhancement routed to deferred work",
            }
        else:
            return {
                "route": "[patch]",
                "severity_score": 3,
                "explanation": "Standard review item routed for verification and patch",
            }

    def classify_lesson_scope(self, cue: str, rule: str, project: str | None = None) -> dict[str, object]:
        """Classify whether an engineering lesson is project-scoped or global.

        Uses Laya noul/choice if active, or calibrated universal-vs-project heuristics.
        """
        if not project or not project.strip():
            return {"scope": "global", "confidence": 1.0, "reason": "no_project_specified"}

        p_norm = project.strip().lower()
        combined = f"{cue} {rule}".lower()

        if self._laya_router is not None:
            try:
                schema = {
                    "is_project_specific": {
                        "type": "noul",
                        "instructions": f"Does this lesson apply exclusively to project '{project}' rather than universal software engineering?",
                    }
                }
                res = self._laya_router.predict(f"Project: {project}\nCue: {cue}\nRule: {rule}", schema)
                noul = float(res.get("answers", {}).get("is_project_specific", {}).get("noul", 0.5))
                scope = "project" if noul >= 0.5 else "global"
                return {
                    "scope": scope,
                    "confidence": round(noul if scope == "project" else (1.0 - noul), 4),
                    "reason": "laya_noul_classification",
                }
            except Exception:
                pass

        has_proj_name = p_norm in combined
        has_proj_paths = bool(re.search(
            r"(?:services/|components/|models/|src/|api/|database/|migrations/|\.py|\.ts|\.tsx|\.sql|alembic|fastapi|docker-compose|endpoint)",
            combined,
        ))

        universal_keywords = [
            "utf-8", "bom", "encoding", "subprocess", "timeout", "tempfile",
            "json.loads", "yaml frontmatter", "try-except", "jaccard",
            "mock.patch", "pytest tmp_path", "windows and linux", "cross-platform",
        ]
        has_universal = any(kw in combined for kw in universal_keywords)

        if has_proj_name or (has_proj_paths and not has_universal):
            return {
                "scope": "project",
                "confidence": 0.90,
                "reason": f"project_specific_references_to_{p_norm}",
            }

        if has_universal and not has_proj_name:
            return {
                "scope": "global",
                "confidence": 0.85,
                "reason": "universal_engineering_rule",
            }

        return {
            "scope": "project",
            "confidence": 0.75,
            "reason": "scoped_to_active_project_by_default",
        }

    def _query_laya_loop_head(self, digest: str) -> tuple[str, float | None]:
        """Query local Laya in-proc or daemon head for unproductive loop score."""
        schema = {
            "is_trajectory_stuck_in_unproductive_loop": {
                "type": "noul",
                "instructions": "Is the trajectory stuck in an unproductive repeated-failure loop?",
            }
        }
        if self._laya_router is not None:
            try:
                raw = self._laya_router.predict(digest, schema)
                if isinstance(raw, dict):
                    ans = raw.get("answers", {}).get("is_trajectory_stuck_in_unproductive_loop", {})
                    if isinstance(ans, dict) and "noul" in ans:
                        return "laya_inproc", float(ans["noul"])
            except Exception:
                pass
        if self._daemon_configured and _is_loopback_port_listening(self.server_url):
            try:
                timeout = float(self.config.get("daemon_timeout_sec", 0.65))
                payload = json.dumps({"text": digest, "questions": schema}).encode("utf-8")
                req = urllib.request.Request(
                    f"{self.server_url.rstrip('/')}/predict",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if resp.status == 200:
                        raw = json.loads(resp.read().decode("utf-8"))
                        ans = raw.get("answers", {}).get("is_trajectory_stuck_in_unproductive_loop", {})
                        if isinstance(ans, dict) and "noul" in ans:
                            return "laya_daemon", float(ans["noul"])
            except Exception:
                pass
        return "system1_calibrated_fallback", None

    def judge_loop_digest(self, digest: str) -> dict[str, object]:
        """Local System 1 stuck-loop judge (M3) evaluating trajectory telemetry digests."""
        if not self.enabled:
            return {
                "enabled": False,
                "status": "disabled",
                "backend": "disabled",
                "stuck": None,
                "confidence": 0.0,
                "reason": "decision_model_disabled",
            }

        raw = digest if isinstance(digest, str) else ""

        def _parse_int(key: str) -> tuple[int, bool]:
            m = re.search(rf"\b{key}\s*[:=]\s*(\d+)", raw, re.IGNORECASE)
            return (int(m.group(1)), True) if m else (0, False)

        def _parse_float(key: str) -> tuple[float | None, bool]:
            m = re.search(rf"\b{key}\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", raw, re.IGNORECASE)
            return (float(m.group(1)), True) if m else (None, False)

        turns, _ = _parse_int("turns")
        edit_churn, _ = _parse_int("edit_churn")
        distinct_edit_files, _ = _parse_int("distinct_edit_files")
        error_outputs, _ = _parse_int("error_outputs")
        test_runs, _ = _parse_int("test_runs")
        repeated_identical_failures, has_rep_hdr = _parse_int("repeated_identical_failures")
        stagnation_val, has_stag_hdr = _parse_float("stagnation")
        repo_context, _ = _parse_float("repo_context")

        err_hashes = re.findall(r"\[err#([A-Za-z0-9_.-]+)\]", raw)
        if not has_rep_hdr and err_hashes:
            counts: dict[str, int] = {}
            for h in err_hashes:
                counts[h] = counts.get(h, 0) + 1
            repeated_identical_failures = sum(c - 1 for c in counts.values())
        if not has_stag_hdr:
            if err_hashes:
                counts_s: dict[str, int] = {}
                for h in err_hashes:
                    counts_s[h] = counts_s.get(h, 0) + 1
                stagnation = sum(c - 1 for c in counts_s.values()) / len(err_hashes)
            else:
                stagnation = 0.0
        else:
            stagnation = float(stagnation_val or 0.0)
        stagnation = max(0.0, min(1.0, stagnation))

        telemetry: dict[str, object] = {
            "turns": turns,
            "edit_churn": edit_churn,
            "distinct_edit_files": distinct_edit_files,
            "error_outputs": error_outputs,
            "test_runs": test_runs,
            "repeated_identical_failures": repeated_identical_failures,
            "stagnation": round(stagnation, 4),
            "err_marker_count": len(err_hashes),
            "unique_err_hashes": len(set(err_hashes)),
        }
        if repo_context is not None:
            telemetry["repo_context"] = round(repo_context, 4)

        backend, laya_noul = self._query_laya_loop_head(raw)

        stuck: bool | None
        if not raw.strip() or (turns == 0 and error_outputs == 0 and not err_hashes):
            stuck = None
            confidence = 0.25
            reason = "ambiguous_early_or_mixed"
        elif (stagnation == 0.0 or repeated_identical_failures == 0) and (
            error_outputs >= 2 or turns >= 12 or len(err_hashes) >= 2
        ):
            stuck = False
            prod_conf = 0.82 + 0.02 * min(distinct_edit_files, 5) + (
                0.03 if stagnation == 0.0 and repeated_identical_failures == 0 else 0.0
            )
            if laya_noul is not None:
                prod_conf = 0.80 * prod_conf + 0.20 * max(0.80, 1.0 - laya_noul)
            confidence = round(min(0.95, max(0.80, prod_conf)), 4)
            reason = "productive_changing_failures"
        elif (
            turns >= 12
            and (edit_churn >= 4 or distinct_edit_files >= 3)
            and error_outputs >= 5
            and repeated_identical_failures >= 2
            and stagnation >= 0.20
        ):
            stag_term = min(1.0, max(0.0, (stagnation - 0.20) / 0.65))
            rep_term = min(1.0, max(0.0, (repeated_identical_failures - 2) / 5.0))
            churn_term = min(1.0, max(0.0, (max(edit_churn, distinct_edit_files) - 3) / 6.0))
            ctx_bonus = 0.02 if (repo_context is not None and repo_context >= 1.0) else 0.0
            raw_conf = 0.72 + 0.24 * (0.50 * stag_term + 0.30 * rep_term + 0.20 * churn_term) + ctx_bonus
            if laya_noul is not None:
                raw_conf = 0.80 * raw_conf + 0.20 * max(0.72, min(0.96, laya_noul))
            stuck = True
            confidence = round(min(0.96, max(0.72, raw_conf)), 4)
            reason = "stagnant_repeated_failure_loop"
        else:
            borderline = 0.35 + 0.15 * min(1.0, stagnation) + 0.10 * min(1.0, repeated_identical_failures / 3.0)
            stuck = None
            confidence = round(min(0.65, max(0.25, borderline)), 4)
            reason = "ambiguous_early_or_mixed"

        out: dict[str, object] = {
            "enabled": True,
            "status": "enabled",
            "backend": backend,
            "stuck": stuck,
            "confidence": confidence,
            "reason": reason,
            "telemetry": telemetry,
            "device_info": self.device_info,
        }
        if laya_noul is not None:
            out["laya_noul"] = round(laya_noul, 4)
        return out

    def predict(self, text: str, context: dict | None = None) -> dict[str, object]:
        """Unified entrypoint matching Laya's predict contract."""
        return self.route_prompt(text)

    def _build_decision(
        self,
        *,
        choice: str,
        execution_mode: str,
        recommended_tier: str,
        requires_gui_verification: bool,
        requires_subagent_plan_wave: bool,
        answer_confidence: float,
        noul: float,
        recommended_command: str = "asw-loop",
        is_consultation: bool = False,
        auto_subskills: list[str] | None = None,
        prompt_for_skills: str | None = None,
        repo_path: Path | str | None = None,
    ) -> dict[str, object]:
        all_modes = ["mode_0", "mode_1", "mode_2", "mode_3", "mode_4", "mode_5"]
        probs = {m: 0.05 for m in all_modes}
        probs[execution_mode] = round(answer_confidence, 2)
        remaining = max(0.0, 1.0 - answer_confidence)
        for m in all_modes:
            if m != execution_mode:
                probs[m] = round(remaining / 5.0, 3)

        deduped_auto: list[str] = []
        for s in auto_subskills or []:
            if s and s not in deduped_auto:
                deduped_auto.append(s)
        deduped_auto = deduped_auto[:8]

        reference_recon = self.detect_reference_product_intent(
            prompt_for_skills or "",
            execution_mode=execution_mode,
            recommended_command=recommended_command,
            is_consultation=is_consultation,
            auto_subskills=deduped_auto,
        )
        if not reference_recon["needs_recon"] and "rea-reference-recon" in deduped_auto:
            deduped_auto = [s for s in deduped_auto if s != "rea-reference-recon"]

        remaining_slots = max(0, 8 - len(deduped_auto))
        if remaining_slots > 0 and prompt_for_skills is not None:
            domain_candidates = self.select_skills(prompt_for_skills, max_skills=8, repo_path=repo_path)
            excluded = (
                {"implementation-developer", "validator-build-test-agent"}
                if (is_consultation or execution_mode == "mode_1")
                else set()
            )
            if not bool(reference_recon.get("needs_recon")):
                excluded = excluded | {"rea-reference-recon"}
            selected_skills = [
                s for s in domain_candidates if s not in deduped_auto and s not in excluded
            ][:remaining_slots]
        else:
            selected_skills = []

        clarification_gate = self.assess_clarification_need(
            prompt_for_skills or "",
            execution_mode=execution_mode,
            recommended_command=recommended_command,
            is_consultation=is_consultation,
            auto_subskills=deduped_auto,
        )

        effort_routing = compute_effort_and_topology(
            prompt_for_skills or "",
            execution_mode=execution_mode,
            recommended_command=recommended_command,
            is_consultation=is_consultation,
            auto_subskills=deduped_auto,
            selected_skills=selected_skills,
            requires_gui_verification=requires_gui_verification,
            adaptive_effort_enabled=self._is_adaptive_effort_enabled(),
            router_enabled=self.enabled,
        )

        return {
            "enabled": True,
            "status": "enabled",
            "choice": choice,
            "score": answer_confidence,
            "noul": noul,
            "probabilities": probs,
            "answer_confidence": answer_confidence,
            "execution_mode": execution_mode,
            "recommended_mode": execution_mode,
            "recommended_command": recommended_command,
            "is_consultation": is_consultation,
            "recommended_tier": recommended_tier,
            "requires_gui_verification": requires_gui_verification,
            "requires_subagent_plan_wave": requires_subagent_plan_wave,
            "auto_subskills": deduped_auto,
            "selected_skills": selected_skills,
            "clarification_gate": clarification_gate,
            "reference_recon": reference_recon,
            "effort_routing": effort_routing,
            "helium_backend": self.resolve_helium_backend(),
            "opt_tokens": 0.0,
            "device_info": self.device_info,
            "backend": "system1_calibrated_fallback",
        }


BENCHMARK_ROUTING_PROMPTS: list[dict[str, object]] = [
    # 18 English engineering/quant/ops/docs prompts
    {
        "id": "EN-01",
        "lang": "en",
        "prompt": "Build Python backend and run unit tests suite quickly with invariant checks",
        "expected_skills": ["python-pro", "test-driven-development"],
        "forbidden_skills": ["ui-ux-designer", "typescript-pro", "risk-metrics-calculation"],
    },
    {
        "id": "EN-02",
        "lang": "en",
        "prompt": "Write Python state machine for git log parser",
        "expected_skills": ["python-pro"],
        "forbidden_skills": ["react-patterns"],
    },
    {
        "id": "EN-03",
        "lang": "en",
        "prompt": "Build Python inverted index for document search",
        "expected_skills": ["python-pro"],
        "forbidden_skills": ["postgres-best-practices"],
    },
    {
        "id": "EN-04",
        "lang": "en",
        "prompt": "Refactor local Python src/api/routes.py validation handler",
        "expected_skills": ["python-pro"],
        "forbidden_skills": ["context-hub"],
    },
    {
        "id": "EN-05",
        "lang": "en",
        "prompt": "Fetch Stripe SDK API docs with chub",
        "expected_skills": ["context-hub"],
        "forbidden_skills": ["ui-ux-designer"],
    },
    {
        "id": "EN-06",
        "lang": "en",
        "prompt": "Implement Rust async Tokio TCP server with serde",
        "expected_skills": ["rust-pro"],
        "forbidden_skills": ["typescript-pro", "ui-ux-designer"],
    },
    {
        "id": "EN-07",
        "lang": "en",
        "prompt": "Write Go concurrency worker with goroutines",
        "expected_skills": ["golang-pro"],
        "forbidden_skills": ["react-patterns"],
    },
    {
        "id": "EN-08",
        "lang": "en",
        "prompt": "We want to go to production after goal check and run Python pytest",
        "expected_skills": ["python-pro"],
        "forbidden_skills": ["golang-pro", "rtk-token-killer"],
    },
    {
        "id": "EN-09",
        "lang": "en",
        "prompt": "Optimize C++20 CMake build with RAII memory safety",
        "expected_skills": ["cpp-pro"],
        "forbidden_skills": ["obs-memory", "ui-ux-designer"],
    },
    {
        "id": "EN-10",
        "lang": "en",
        "prompt": "Configure Kubernetes Helm chart and Ingress pods",
        "expected_skills": ["kubernetes-architect"],
        "forbidden_skills": ["typescript-pro"],
    },
    {
        "id": "EN-11",
        "lang": "en",
        "prompt": "Provision enterprise cloud VPC using Terraform HCL modules",
        "expected_skills": ["terraform-skill"],
        "forbidden_skills": ["odoo-module-developer"],
    },
    {
        "id": "EN-12",
        "lang": "en",
        "prompt": "Perform OWASP security vulnerability audit for XSS and CSRF",
        "expected_skills": ["security-auditor"],
        "forbidden_skills": ["ui-ux-designer"],
    },
    {
        "id": "EN-13",
        "lang": "en",
        "prompt": "Build fast Parquet ETL pipeline using Polars LazyFrame",
        "expected_skills": ["polars"],
        "forbidden_skills": ["ui-ux-designer"],
    },
    {
        "id": "EN-14",
        "lang": "en",
        "prompt": "Create executive PowerPoint pitch deck slides in pptx",
        "expected_skills": ["pptx-official"],
        "forbidden_skills": ["react-patterns", "frontend-design"],
    },
    {
        "id": "EN-15",
        "lang": "en",
        "prompt": "Implement GDPR PII anonymization and data retention policy",
        "expected_skills": ["gdpr-data-handling"],
        "forbidden_skills": ["typescript-pro"],
    },
    {
        "id": "EN-16",
        "lang": "en",
        "prompt": "Tune Postgres SQL migration and composite index for query performance",
        "expected_skills": ["postgres-best-practices", "sql-pro"],
        "forbidden_skills": ["react-patterns"],
    },
    {
        "id": "EN-17",
        "lang": "en",
        "prompt": "Calculate portfolio Sharpe ratio, CVaR drawdown and volatility backtest",
        "expected_skills": ["quant-analyst", "risk-metrics-calculation"],
        "forbidden_skills": ["ui-ux-designer"],
    },
    {
        "id": "EN-18",
        "lang": "en",
        "prompt": "Fix JWT token validation and debug traceback crash in FastAPI",
        "expected_skills": ["fastapi-pro", "systematic-debugging"],
        "forbidden_skills": ["rtk-token-killer", "typescript-pro"],
    },
    # 12 Czech engineering/quant/ops/docs prompts
    {
        "id": "CZ-01",
        "lang": "cz",
        "prompt": "Uprav výpočet marže, přidej graf na dashboard a otestuj UI v prohlížeči",
        "expected_skills": ["ui-ux-designer", "playwright-skill", "test-driven-development"],
        "forbidden_skills": ["typescript-pro"],
    },
    {
        "id": "CZ-02",
        "lang": "cz",
        "prompt": "Optimalizuj SQL dotaz v PostgreSQL databázi a vytvoř migrace",
        "expected_skills": ["postgres-best-practices", "sql-pro"],
        "forbidden_skills": ["react-patterns"],
    },
    {
        "id": "CZ-03",
        "lang": "cz",
        "prompt": "Napiš Python asyncio skript a přidej unit testy s pytest",
        "expected_skills": ["python-pro", "test-driven-development"],
        "forbidden_skills": ["rtk-token-killer", "typescript-pro"],
    },
    {
        "id": "CZ-04",
        "lang": "cz",
        "prompt": "Vytvoř Docker container a Dockerfile pro nasazení aplikace",
        "expected_skills": ["docker-expert"],
        "forbidden_skills": ["ui-ux-designer"],
    },
    {
        "id": "CZ-05",
        "lang": "cz",
        "prompt": "Navrhni architekturu backendu a udělej revizi kódu",
        "expected_skills": ["software-architect", "compliance-maintainability-reviewer"],
        "forbidden_skills": ["frontend-design", "ui-ux-designer"],
    },
    {
        "id": "CZ-06",
        "lang": "cz",
        "prompt": "Ulož poznámky do Obsidian vault paměti",
        "expected_skills": ["obs-memory"],
        "forbidden_skills": ["typescript-pro"],
    },
    {
        "id": "CZ-07",
        "lang": "cz",
        "prompt": "Otestuj aplikaci pod Linuxem pomocí Python testů",
        "expected_skills": ["python-pro", "test-driven-development"],
        "forbidden_skills": ["kubernetes-architect", "typescript-pro"],
    },
    {
        "id": "CZ-08",
        "lang": "cz",
        "prompt": "Oprav chybu a pád v Rust Tokio službě",
        "expected_skills": ["systematic-debugging", "rust-pro"],
        "forbidden_skills": ["ui-ux-designer"],
    },
    {
        "id": "CZ-09",
        "lang": "cz",
        "prompt": "Připrav firemní prezentaci a slidy v PowerPointu (pptx)",
        "expected_skills": ["pptx-official"],
        "forbidden_skills": ["frontend-design"],
    },
    {
        "id": "CZ-10",
        "lang": "cz",
        "prompt": "Implementuj anonymizaci osobních údajů podle GDPR",
        "expected_skills": ["gdpr-data-handling"],
        "forbidden_skills": ["typescript-pro"],
    },
    {
        "id": "CZ-11",
        "lang": "cz",
        "prompt": "Proveď bezpečnostní audit zranitelností OWASP a CSRF",
        "expected_skills": ["security-auditor"],
        "forbidden_skills": ["ui-ux-designer"],
    },
    {
        "id": "CZ-12",
        "lang": "cz",
        "prompt": "Spočítej kvantitativní portfolio backtest a riziko drawdownu",
        "expected_skills": ["quant-analyst", "risk-metrics-calculation"],
        "forbidden_skills": ["ui-ux-designer"],
    },
]


def _evaluate_router_predictions(
    cases: list[dict[str, object]],
    predictor: object,
) -> dict[str, object]:
    """Compute genuine precision, recall, F1, and false-positive metrics from live predictions."""
    total_precision = 0.0
    total_recall = 0.0
    total_matched = 0
    total_predicted = 0
    total_expected = 0
    total_unexpected = 0
    polluted_prompts = 0
    forbidden_hits = 0
    forbidden_prompts = 0

    for case in cases:
        prompt = str(case["prompt"])
        expected = set(case["expected_skills"])  # type: ignore[arg-type]
        forbidden = set(case["forbidden_skills"])  # type: ignore[arg-type]
        predicted = list(predictor(prompt))  # type: ignore[operator]
        pred_set = set(predicted)

        matched = len(pred_set & expected)
        unexpected = len(pred_set - expected)
        forb_hit = len(pred_set & forbidden)

        p = (matched / len(pred_set)) if pred_set else (1.0 if not expected else 0.0)
        r = (matched / len(expected)) if expected else 1.0

        total_precision += p
        total_recall += r
        total_matched += matched
        total_predicted += len(pred_set)
        total_expected += len(expected)
        total_unexpected += unexpected
        if unexpected > 0:
            polluted_prompts += 1
        if forb_hit > 0:
            forbidden_hits += forb_hit
            forbidden_prompts += 1

    n = len(cases) or 1
    precision_at_k = round(total_precision / n, 4)
    recall_at_k = round(total_recall / n, 4)
    f1 = (
        round((2.0 * precision_at_k * recall_at_k) / (precision_at_k + recall_at_k), 4)
        if (precision_at_k + recall_at_k) > 0
        else 0.0
    )
    unexpected_prediction_rate = round(total_unexpected / total_predicted, 4) if total_predicted > 0 else 0.0
    prompt_pollution_rate = round(polluted_prompts / n, 4)
    forbidden_leak_rate = round(forbidden_prompts / n, 4)

    return {
        "precision_at_k": precision_at_k,
        "recall_at_k": recall_at_k,
        "f1": f1,
        "false_positive_rate": unexpected_prediction_rate,
        "unexpected_prediction_rate": unexpected_prediction_rate,
        "prompt_pollution_rate": prompt_pollution_rate,
        "forbidden_hits": forbidden_hits,
        "forbidden_leak_rate": forbidden_leak_rate,
        "matched_expected": total_matched,
        "total_predicted": total_predicted,
        "total_expected": total_expected,
    }


def benchmark_skill_routing(router: DecisionRouter | None = None, max_skills: int = 8) -> dict[str, object]:
    """Run live before-vs-after skill routing benchmark across 30 bilingual (18 EN + 12 CZ) prompts."""
    active_router = (
        router
        if (router is not None and router.enabled)
        else DecisionRouter(config={"enabled": True, "use_daemon": False}, enable_inproc=False)
    )

    legacy_metrics = _evaluate_router_predictions(
        BENCHMARK_ROUTING_PROMPTS,
        lambda txt: _legacy_select_skills(txt, max_skills=max_skills),
    )
    upgraded_metrics = _evaluate_router_predictions(
        BENCHMARK_ROUTING_PROMPTS,
        lambda txt: active_router.select_skills(txt, max_skills=max_skills),
    )

    per_prompt: list[dict[str, object]] = []
    for case in BENCHMARK_ROUTING_PROMPTS:
        prompt_text = str(case["prompt"])
        leg_pred = _legacy_select_skills(prompt_text, max_skills=max_skills)
        upg_pred = active_router.select_skills(prompt_text, max_skills=max_skills)
        forbidden = set(case["forbidden_skills"])  # type: ignore[arg-type]
        per_prompt.append(
            {
                "id": case["id"],
                "lang": case["lang"],
                "prompt": prompt_text,
                "expected_skills": case["expected_skills"],
                "forbidden_skills": case["forbidden_skills"],
                "legacy_predicted": leg_pred,
                "upgraded_predicted": upg_pred,
                "legacy_forbidden_leaks": sorted(set(leg_pred) & forbidden),
                "upgraded_forbidden_leaks": sorted(set(upg_pred) & forbidden),
            }
        )

    en_count = sum(1 for c in BENCHMARK_ROUTING_PROMPTS if c["lang"] == "en")
    cz_count = sum(1 for c in BENCHMARK_ROUTING_PROMPTS if c["lang"] == "cz")

    legacy_vocab = set(LEGACY_SKILL_CATALOG_KEYWORDS.keys())
    shared_cases = [
        c for c in BENCHMARK_ROUTING_PROMPTS
        if set(c["expected_skills"]).issubset(legacy_vocab)  # type: ignore[arg-type]
    ]
    shared_legacy = _evaluate_router_predictions(
        shared_cases,
        lambda txt: _legacy_select_skills(txt, max_skills=max_skills),
    )
    shared_upgraded = _evaluate_router_predictions(
        shared_cases,
        lambda txt: active_router.select_skills(txt, max_skills=max_skills),
    )

    return {
        "prompt_count": len(BENCHMARK_ROUTING_PROMPTS),
        "en_count": en_count,
        "cz_count": cz_count,
        "max_skills": max_skills,
        "opt_tokens": 0.0,
        "legacy": legacy_metrics,
        "upgraded": upgraded_metrics,
        "delta": {
            "precision_at_k": round(upgraded_metrics["precision_at_k"] - legacy_metrics["precision_at_k"], 4),  # type: ignore[operator]
            "recall_at_k": round(upgraded_metrics["recall_at_k"] - legacy_metrics["recall_at_k"], 4),  # type: ignore[operator]
            "f1": round(upgraded_metrics["f1"] - legacy_metrics["f1"], 4),  # type: ignore[operator]
            "false_positive_rate": round(upgraded_metrics["false_positive_rate"] - legacy_metrics["false_positive_rate"], 4),  # type: ignore[operator]
            "prompt_pollution_rate": round(upgraded_metrics["prompt_pollution_rate"] - legacy_metrics["prompt_pollution_rate"], 4),  # type: ignore[operator]
            "forbidden_hits": int(upgraded_metrics["forbidden_hits"]) - int(legacy_metrics["forbidden_hits"]),  # type: ignore[arg-type]
        },
        "shared_legacy_domain_subset": {
            "prompt_count": len(shared_cases),
            "legacy": shared_legacy,
            "upgraded": shared_upgraded,
            "delta": {
                "precision_at_k": round(shared_upgraded["precision_at_k"] - shared_legacy["precision_at_k"], 4),  # type: ignore[operator]
                "recall_at_k": round(shared_upgraded["recall_at_k"] - shared_legacy["recall_at_k"], 4),  # type: ignore[operator]
                "f1": round(shared_upgraded["f1"] - shared_legacy["f1"], 4),  # type: ignore[operator]
                "false_positive_rate": round(shared_upgraded["false_positive_rate"] - shared_legacy["false_positive_rate"], 4),  # type: ignore[operator]
                "prompt_pollution_rate": round(shared_upgraded["prompt_pollution_rate"] - shared_legacy["prompt_pollution_rate"], 4),  # type: ignore[operator]
                "forbidden_hits": int(shared_upgraded["forbidden_hits"]) - int(shared_legacy["forbidden_hits"]),  # type: ignore[arg-type]
            },
        },
        "per_prompt": per_prompt,
    }


def _resolve_cli_repo_dir(repo_arg: str | None) -> Path:
    return Path(repo_arg) if repo_arg else Path.cwd()


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="System 1 Decision Router (Laya + Calibrated Fallback)")
    parser.add_argument(
        "--mode",
        choices=["preflight", "predict", "route-prompt", "route-effort", "select-skills", "triage-finding", "classify-scope", "judge-loop"],
        default="route-prompt",
    )
    parser.add_argument("--text", "--prompt", dest="text", type=str, default="", help="Input prompt or finding text")
    parser.add_argument("--json", type=str, default=None, help="JSON input payload")
    parser.add_argument("--max-skills", type=int, default=8, help="Maximum skills to return")
    parser.add_argument("--format", choices=["json", "text"], default="json")
    parser.add_argument("--compact", action="store_true", help="Output single-line deterministic JSON omitting volatile metrics for KV-cache stability")
    parser.add_argument("--enable", action="store_true", help="Enable System 1 Decision Router in config")
    parser.add_argument("--disable", action="store_true", help="Disable System 1 Decision Router in config")
    parser.add_argument("--status", action="store_true", help="Show current Decision Router status and configuration")
    parser.add_argument("--device-info", action="store_true", help="Print GPU/CPU device selection analysis")
    parser.add_argument("--preflight", action="store_true", help="Shorthand for --mode preflight")
    parser.add_argument("--benchmark-routing", action="store_true", help="Run 30-prompt bilingual skill routing benchmark (legacy vs upgraded)")
    parser.add_argument("--cue", type=str, default="", help="Lesson cue for scope classification")
    parser.add_argument("--rule", type=str, default="", help="Lesson rule for scope classification")
    parser.add_argument("--project", type=str, default=None, help="Project name for scope classification")
    parser.add_argument("--repo", type=str, default=None, help="Repository path for sidecar skill loop priors")
    args = parser.parse_args(argv)
    if args.preflight:
        args.mode = "preflight"

    if args.benchmark_routing:
        bench = benchmark_skill_routing(max_skills=args.max_skills)
        if args.compact:
            print(json.dumps(bench, separators=(",", ":"), sort_keys=True, ensure_ascii=False))
        else:
            print(json.dumps(bench, indent=2, ensure_ascii=False))
        return 0

    if args.disable:
        p = save_decision_config({"enabled": False})
        res = {
            "enabled": False,
            "status": "disabled",
            "config_path": str(p),
            "message": "Decision model disabled successfully",
        }
        if args.compact:
            print(json.dumps(res, separators=(",", ":"), sort_keys=True))
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.enable:
        p = save_decision_config({"enabled": True})
        res = {
            "enabled": True,
            "status": "enabled",
            "config_path": str(p),
            "message": "Decision model enabled successfully",
        }
        if args.compact:
            print(json.dumps(res, separators=(",", ":"), sort_keys=True))
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.status:
        cfg = load_decision_config()
        if args.compact:
            print(json.dumps(cfg, separators=(",", ":"), sort_keys=True))
        else:
            print(json.dumps(cfg, indent=2))
        return 0

    if args.device_info:
        dev_info = select_optimal_device()
        if args.compact and isinstance(dev_info, dict):
            dev_info = {k: v for k, v in dev_info.items() if k != "free_vram_mib"}
            print(json.dumps(dev_info, separators=(",", ":"), sort_keys=True))
        else:
            print(json.dumps(dev_info, indent=2))
        return 0

    raw_input_text = args.text
    if args.json:
        try:
            parsed = json.loads(args.json)
            if isinstance(parsed, dict):
                raw_input_text = parsed.get("text", parsed.get("prompt", parsed.get("finding", raw_input_text)))
            elif isinstance(parsed, str):
                raw_input_text = parsed
        except Exception as e:
            err = {"error": f"Malformed JSON input: {e}", "exit_code": 1}
            print(json.dumps(err))
            return 1

    router = DecisionRouter()
    repo_dir = _resolve_cli_repo_dir(args.repo)

    if args.mode == "preflight":
        out = router.preflight()
    elif args.mode == "route-prompt":
        out = router.route_prompt(raw_input_text, repo_path=repo_dir)
    elif args.mode == "route-effort":
        routed = router.route_prompt(raw_input_text, repo_path=repo_dir)
        er = routed.get("effort_routing")
        out = dict(er) if isinstance(er, dict) else {}
        out.setdefault("execution_mode", routed.get("execution_mode"))
        out.setdefault("recommended_command", routed.get("recommended_command"))
        out.setdefault("is_consultation", routed.get("is_consultation"))
        out.setdefault("recommended_tier", routed.get("recommended_tier"))
        out.setdefault("backend", routed.get("backend"))
        out.setdefault("helium_backend", routed.get("helium_backend"))
        out.setdefault("device_info", routed.get("device_info"))
    elif args.mode == "select-skills":
        out = {"selected_skills": router.select_skills(raw_input_text, max_skills=args.max_skills, repo_path=repo_dir)}
    elif args.mode == "triage-finding":
        out = router.triage_finding(raw_input_text)
    elif args.mode == "classify-scope":
        out = router.classify_lesson_scope(args.cue or raw_input_text, args.rule or "", project=args.project)
    elif args.mode == "judge-loop":
        out = router.judge_loop_digest(raw_input_text)
    else:  # predict
        out = router.predict(raw_input_text)

    # Stabilize device_info if compact requested (omit volatile free_vram_mib)
    if args.compact and isinstance(out, dict):
        out = dict(out)
        if isinstance(out.get("device_info"), dict):
            out["device_info"] = {
                k: v for k, v in out["device_info"].items() if k != "free_vram_mib"
            }
        print(json.dumps(out, separators=(",", ":"), sort_keys=True, ensure_ascii=False))
    elif args.format == "json":
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(out)

    return 0


if __name__ == "__main__":
    sys.exit(main())
