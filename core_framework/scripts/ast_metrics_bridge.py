#!/usr/bin/env python3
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

"""AST-Metrics CLI bridge, exact mathematical Python fallback, and diff-scoped ratchet."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
import importlib.util
import io
import json
import keyword
import math
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import tokenize
from collections import Counter, deque
from pathlib import Path
from typing import Any, Callable, Sequence

SUPPORTED_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".go",
        ".php",
        ".rs",
        ".java",
        ".cs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".h",
        ".hpp",
    }
)

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        ".git",
        "__pycache__",
        ".pytest_cache",
        "dist",
        "build",
        ".tox",
    }
)

_LIGHT_PROFILES: frozenset[str] = frozenset({"C0_NANO", "C1_LIGHT"})
_AUTO_BINARY: object = object()

_EXTENSION_LANGUAGE_MAP: dict[str, str] = {
    ".py": "python",
    ".go": "go",
    ".php": "php",
    ".rs": "rust",
    ".java": "java",
    ".cs": "csharp",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".c": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".h": "c",
    ".hpp": "cpp",
}

_C_KEYWORDS: frozenset[str] = frozenset(
    {
        "abstract",
        "as",
        "async",
        "await",
        "bool",
        "break",
        "case",
        "catch",
        "class",
        "const",
        "continue",
        "default",
        "defer",
        "do",
        "else",
        "enum",
        "export",
        "extends",
        "false",
        "final",
        "finally",
        "fn",
        "for",
        "from",
        "func",
        "function",
        "go",
        "if",
        "impl",
        "implements",
        "import",
        "in",
        "interface",
        "let",
        "match",
        "mut",
        "namespace",
        "new",
        "null",
        "package",
        "private",
        "protected",
        "pub",
        "public",
        "return",
        "select",
        "static",
        "struct",
        "switch",
        "throw",
        "trait",
        "true",
        "try",
        "type",
        "typeof",
        "use",
        "var",
        "void",
        "while",
    }
)

_C_DECISION_TOKENS: frozenset[str] = frozenset(
    {"if", "elif", "elsif", "for", "while", "case", "catch", "except", "&&", "||", "?"}
)
_C_CONTROL_PREFIXES: frozenset[str] = frozenset(
    {"if", "for", "while", "switch", "catch", "return", "throw", "new", "typeof"}
)
_SKIPPED_PY_TOKENS: frozenset[int] = frozenset(
    {
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.COMMENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
)

_C_TOKEN_RE = re.compile(
    r"(?P<BLOCK_COMMENT>/\*[\s\S]*?\*/)"
    r"|(?P<LINE_COMMENT>//[^\n]*)"
    r"|(?P<STR>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"
    r"|(?P<NUM>\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b)"
    r"|(?P<IDENT>[A-Za-z_$][A-Za-z0-9_$]*)"
    r"|(?P<OP>===|!==|==|!=|<=|>=|&&|\|\||=>|->|::|\?\.|\?\?|\+\+|--|[+\-*/%=<>!?:;,.(){}\[\]&|^~])"
)
_PHP_TOKEN_RE = re.compile(
    r"(?P<BLOCK_COMMENT>/\*[\s\S]*?\*/)"
    r"|(?P<LINE_COMMENT>(?://|#)[^\n]*)"
    r"|(?P<STR>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
    r"|(?P<NUM>\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b)"
    r"|(?P<IDENT>[A-Za-z_$][A-Za-z0-9_$]*)"
    r"|(?P<OP>===|!==|==|!=|<=|>=|&&|\|\||=>|->|::|\?\?|\+\+|--|[+\-*/%=<>!?:;,.(){}\[\]&|^~])"
)
_C_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|require\s*\(\s*|include(?:_once)?\s*\(?\s*|#include\s+)["'<]([^"'>]+)["'>]"""
)
_GO_IMPORT_RE = re.compile(r'^\s*(?:import\s+)?"([^"]+)"', re.MULTILINE)
_RUST_USE_RE = re.compile(r"^\s*(?:pub\s+)?use\s+([A-Za-z0-9_:]+)", re.MULTILINE)


def _load_toon_dumps_smart() -> Callable[..., str]:
    """Dynamically load dumps_smart from sibling toon_codec.py with compact JSON fallback."""
    sibling = Path(__file__).resolve().parent / "toon_codec.py"
    if sibling.exists():
        fn = _import_dumps_smart(sibling)
        if fn is not None:
            return fn
    return lambda data, name="items", min_rows=3: json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _import_dumps_smart(sibling: Path) -> Callable[..., str] | None:
    try:
        spec = importlib.util.spec_from_file_location("_toon_codec_for_ast_metrics", sibling)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fn = getattr(mod, "dumps_smart", None)
        return fn if callable(fn) else None
    except Exception:
        return None


dumps_smart = _load_toon_dumps_smart()


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _strip_dot_slash(raw: str) -> str:
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _is_unsafe_rel_path(raw_path: str, workdir: Path | None) -> bool:
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return True
    parts = [part for part in norm.split("/") if part]
    if ".." in parts:
        return True
    if workdir is not None and Path(raw_path).is_absolute():
        try:
            Path(raw_path).resolve().relative_to(workdir.resolve())
        except ValueError:
            return True
    return False


def _normalize_rel_path(path: str | Path, workdir: Path | None = None) -> str:
    """Return a clean POSIX path relative to workdir when possible."""
    raw = str(path).replace("\\", "/").strip()
    if workdir is None or not Path(path).is_absolute():
        return _strip_dot_slash(raw) or raw
    try:
        return Path(path).resolve().relative_to(workdir.resolve()).as_posix()
    except ValueError:
        return raw


def _is_excluded_path(path: str | Path) -> bool:
    parts = [part for part in str(path).replace("\\", "/").split("/") if part]
    return any(part in EXCLUDED_DIR_NAMES for part in parts)


def filter_eligible_code_files(
    files: Sequence[str | Path],
    workdir: Path | None = None,
) -> list[str]:
    """Filter input paths to unique, non-excluded source files with supported extensions."""
    seen: set[str] = set()
    eligible: list[str] = []
    for item in files:
        raw_str = str(item).strip()
        if _is_unsafe_rel_path(raw_str, workdir):
            continue
        norm = _normalize_rel_path(item, workdir=workdir)
        if not norm or norm in seen or _is_excluded_path(norm) or _is_unsafe_rel_path(norm, workdir):
            continue
        if Path(norm).suffix.lower() not in SUPPORTED_CODE_EXTENSIONS:
            continue
        seen.add(norm)
        eligible.append(norm)
    return eligible


def should_run_ast_metrics(
    files: Sequence[str | Path],
    profile: str | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Decide whether AST-Metrics should execute for the given profile and file list."""
    profile_norm = (profile or "").strip().upper()
    if not force and profile_norm in _LIGHT_PROFILES:
        return False, "skipped_light_profile"
    if not filter_eligible_code_files(files):
        return False, "skipped_no_code_files"
    return True, "eligible"


def discover_ast_metrics_binary(home_dir: Path | None = None) -> str | None:
    """Locate the installed ast-metrics binary in ~/.local/bin or system PATH."""
    system_home = Path.home().resolve()
    active_home = home_dir.resolve() if home_dir is not None else system_home
    exe_name = "ast-metrics.exe" if os.name == "nt" else "ast-metrics"

    local_bin = active_home / ".local" / "bin" / exe_name
    if local_bin.is_file():
        return str(local_bin)

    if home_dir is None or active_home == system_home:
        found = shutil.which("ast-metrics")
        if found and Path(found).is_file():
            return str(Path(found))
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _normalize_cli_function(fn_raw: dict[str, Any]) -> dict[str, Any]:
    comp = _as_dict(fn_raw.get("complexity"))
    vol = _as_dict(fn_raw.get("volume"))
    maint = _as_dict(fn_raw.get("maintainability"))
    ccn = _safe_int(comp.get("cyclomatic", fn_raw.get("cyclomatic", fn_raw.get("ccn", 1))), 1)
    lloc = _safe_int(vol.get("lloc", fn_raw.get("lloc", fn_raw.get("loc", 1))), 1)
    mi = round(_safe_float(maint.get("mi", fn_raw.get("mi", 100.0)), 100.0), 2)
    line = _safe_int(fn_raw.get("line", fn_raw.get("startLine", 1)), 1)
    name = str(fn_raw.get("name") or fn_raw.get("shortName") or fn_raw.get("qualifiedName") or "anonymous")
    return {"name": name, "cyclomatic": max(1, ccn), "lloc": max(0, lloc), "mi": mi, "line": max(1, line)}


def _normalize_single_cli_class(cls_raw: dict[str, Any]) -> dict[str, Any]:
    cohesion = _as_dict(cls_raw.get("cohesion"))
    cls_lcom = _safe_int(cls_raw.get("lcom4", cohesion.get("lcom4", 0)), 0)
    return {
        "name": str(cls_raw.get("name") or "AnonymousClass"),
        "lcom4": max(0, cls_lcom),
        "methods": _safe_int(cls_raw.get("methods", 0), 0),
    }


def _normalize_cli_classes(file_raw: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    raw_classes = file_raw.get("classes")
    classes_out = [_normalize_single_cli_class(c) for c in raw_classes if isinstance(c, dict)] if isinstance(raw_classes, list) else []
    file_lcom = _safe_int(file_raw.get("lcom4", file_raw.get("lcom", 0)), 0)
    return classes_out, max(file_lcom, max((c["lcom4"] for c in classes_out), default=0))


def _normalize_cli_volume(vol_raw: dict[str, Any]) -> dict[str, Any]:
    hal_vol = round(_safe_float(vol_raw.get("halsteadVolume", vol_raw.get("halstead_volume", 0.0))), 4)
    bugs_raw = vol_raw.get("halsteadBugs", vol_raw.get("halstead_bugs"))
    hal_bugs = round(_safe_float(bugs_raw), 4) if bugs_raw is not None else round(hal_vol / 3000.0, 4)
    return {
        "loc": _safe_int(vol_raw.get("loc", 0), 0),
        "lloc": _safe_int(vol_raw.get("lloc", 0), 0),
        "cloc": _safe_int(vol_raw.get("cloc", 0), 0),
        "halstead_volume": hal_vol,
        "halstead_difficulty": round(_safe_float(vol_raw.get("halsteadDifficulty", vol_raw.get("halstead_difficulty", 0.0))), 4),
        "halstead_effort": round(_safe_float(vol_raw.get("halsteadEffort", vol_raw.get("halstead_effort", 0.0))), 4),
        "halstead_bugs": hal_bugs,
    }


def _normalize_cli_coupling(coup_raw: dict[str, Any]) -> dict[str, Any]:
    afferent = max(0, _safe_int(coup_raw.get("afferent", 0), 0))
    efferent = max(0, _safe_int(coup_raw.get("efferent", 0), 0))
    total = afferent + efferent
    instab = _safe_float(coup_raw.get("instability", (efferent / total) if total > 0 else 0.0))
    return {"afferent": afferent, "efferent": efferent, "instability": round(instab, 4)}


def _normalize_cli_maintainability(entry: dict[str, Any]) -> dict[str, float]:
    maint = _as_dict(entry.get("maintainability"))
    mi_raw = maint.get("mi", maint.get("maintainabilityIndex", entry.get("maintainabilityIndex", 100.0)))
    mi_val = round(_safe_float(mi_raw, 100.0), 2)
    miwoc_raw = maint.get("miwoc", maint.get("maintainabilityIndexWithoutComments", mi_val))
    miwoc_val = round(_safe_float(miwoc_raw, mi_val), 2)
    micw_raw = maint.get("micw", maint.get("commentWeight", 0.0))
    micw_val = round(_safe_float(micw_raw, 0.0), 2)
    return {"mi": mi_val, "miwoc": miwoc_val, "micw": micw_val}


def _extract_cli_functions(entry: dict[str, Any]) -> list[dict[str, Any]]:
    raw_fns = entry.get("functions")
    return [_normalize_cli_function(fn) for fn in raw_fns if isinstance(fn, dict)] if isinstance(raw_fns, list) else []


def _normalize_cli_file(entry: dict[str, Any], workdir: Path | None) -> dict[str, Any]:
    raw_path = entry.get("path") or entry.get("relativePath") or entry.get("file") or entry.get("name") or ""
    norm_path = _normalize_rel_path(str(raw_path), workdir=workdir)
    functions = _extract_cli_functions(entry)
    fallback_ccn = max((f["cyclomatic"] for f in functions), default=1)
    ccn = max(1, _safe_int(_as_dict(entry.get("complexity")).get("cyclomatic", entry.get("cyclomatic", fallback_ccn)), fallback_ccn))
    classes_out, file_lcom = _normalize_cli_classes(entry)
    lang = str(entry.get("language") or _EXTENSION_LANGUAGE_MAP.get(Path(norm_path).suffix.lower(), "unknown"))
    vol = _normalize_cli_volume(_as_dict(entry.get("volume")))
    mi = _normalize_cli_maintainability(entry)
    coup = _normalize_cli_coupling(_as_dict(entry.get("coupling")))
    return _build_file_record(norm_path, lang, ccn, vol, mi, classes_out, functions) | {"lcom4": file_lcom, "coupling": coup}


def _empty_report_summary() -> dict[str, Any]:
    return {
        "files_analyzed": 0,
        "functions_analyzed": 0,
        "classes_analyzed": 0,
        "max_ccn": 0,
        "min_mi": 100.0,
        "max_lcom4": 0,
        "avg_instability": 0.0,
    }


def _compute_report_summary(files_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not files_map:
        return _empty_report_summary()
    all_fns = [fn for f in files_map.values() for fn in f.get("functions", [])]
    all_classes = [c for f in files_map.values() for c in f.get("classes", [])]
    ccns = [fn["cyclomatic"] for fn in all_fns] + [f["complexity"]["cyclomatic"] for f in files_map.values()]
    instabilities = [f["coupling"]["instability"] for f in files_map.values()]
    return {
        "files_analyzed": len(files_map),
        "functions_analyzed": len(all_fns),
        "classes_analyzed": len(all_classes),
        "max_ccn": max(ccns, default=0),
        "min_mi": round(min((f["maintainability"]["mi"] for f in files_map.values()), default=100.0), 2),
        "max_lcom4": max((f["lcom4"] for f in files_map.values()), default=0),
        "avg_instability": round(sum(instabilities) / len(instabilities), 4),
    }


def parse_ast_metrics_json(
    report_dict: dict[str, Any],
    workdir: Path | None = None,
) -> dict[str, Any]:
    """Normalize raw `ast-metrics analyze --report-json` JSON into canonical form."""
    raw_files = report_dict.get("concernedFiles")
    if not isinstance(raw_files, list):
        raw_files = report_dict.get("files") if isinstance(report_dict.get("files"), list) else []
    files_map: dict[str, dict[str, Any]] = {}
    for entry in raw_files:
        if isinstance(entry, dict):
            norm = _normalize_cli_file(entry, workdir=workdir)
            if norm["path"]:
                files_map[norm["path"]] = norm
    return {"backend": "ast-metrics", "files": files_map, "summary": _compute_report_summary(files_map)}


def _exec_ast_metrics_subprocess(cmd: list[str], base_dir: Path, timeout_sec: int) -> None:
    proc = subprocess.run(
        cmd,
        cwd=base_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=timeout_sec,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"ast-metrics failed: {detail}")


def _run_cli_report_cmd(
    resolved_bin: str,
    eligible: Sequence[str],
    base_dir: Path,
    timeout_sec: int,
) -> dict[str, Any]:
    fd, tmp_name = tempfile.mkstemp(prefix="ast_metrics_", suffix=".json")
    os.close(fd)
    report_path = Path(tmp_name)
    try:
        safe_targets = [f"./{f}" if f.startswith("-") else f for f in eligible]
        cmd = [
            resolved_bin,
            "analyze",
            f"--report-json={report_path}",
            "--report-summary=false",
            "--typescript-extensions=.mjs,.cjs,.js,.jsx",
            "--cpp-extensions=.c,.cc,.cxx,.h,.hpp",
            *safe_targets,
        ]
        _exec_ast_metrics_subprocess(cmd, base_dir, timeout_sec)
        if not report_path.exists():
            raise RuntimeError("ast-metrics exited 0 without creating report JSON")
        return json.loads(report_path.read_text(encoding="utf-8", errors="replace"))
    finally:
        report_path.unlink(missing_ok=True)


def _enrich_volume_fields(vol: dict[str, Any], fb_vol: dict[str, Any]) -> None:
    for key in ("loc", "lloc", "cloc", "halstead_volume", "halstead_difficulty", "halstead_effort", "halstead_bugs"):
        if not vol.get(key) and fb_vol.get(key):
            vol[key] = fb_vol[key]


def _enrich_functionless_metrics(record: dict[str, Any], fallback_rec: dict[str, Any]) -> None:
    fb_ccn = fallback_rec["complexity"]["cyclomatic"]
    if record["complexity"]["cyclomatic"] <= 1 < fb_ccn:
        record["complexity"]["cyclomatic"] = fb_ccn
    fb_mi = fallback_rec["maintainability"]["mi"]
    if record["maintainability"]["mi"] >= 99.99 and fb_mi < 99.99:
        record["maintainability"]["mi"] = fb_mi
        record["maintainability"]["miwoc"] = fallback_rec["maintainability"]["miwoc"]
    _enrich_volume_fields(record["volume"], fallback_rec["volume"])


def _enrich_single_cli_record(record: dict[str, Any], full_path: Path, rel_path: str) -> None:
    if (record["functions"] and record["classes"]) or not full_path.is_file():
        return
    fallback_rec, _ = _analyze_single_file(full_path, rel_path)
    if not record["functions"] and fallback_rec["functions"]:
        record["functions"] = fallback_rec["functions"]
        record["complexity"]["cyclomatic"] = fallback_rec["complexity"]["cyclomatic"]
        record["maintainability"]["mi"] = fallback_rec["maintainability"]["mi"]
        record["maintainability"]["miwoc"] = fallback_rec["maintainability"]["miwoc"]
    elif not record["functions"]:
        _enrich_functionless_metrics(record, fallback_rec)
    if not record["classes"] and fallback_rec["classes"]:
        record["classes"] = fallback_rec["classes"]
        record["lcom4"] = fallback_rec["lcom4"]


def _enrich_cli_report_symbols(parsed: dict[str, Any], base_dir: Path) -> None:
    files_map = parsed.get("files", {})
    for rel_path, record in files_map.items():
        _enrich_single_cli_record(record, base_dir / rel_path, rel_path)
    parsed["summary"] = _compute_report_summary(files_map)


def analyze_with_ast_metrics_cli(
    files: Sequence[str | Path],
    workdir: Path | str,
    binary_path: str | None = None,
    timeout_sec: int = 60,
) -> dict[str, Any]:
    """Execute `ast-metrics analyze --report-json` on target files."""
    base_dir = Path(workdir).resolve()
    resolved_bin = binary_path or discover_ast_metrics_binary()
    if not resolved_bin:
        raise FileNotFoundError("ast-metrics binary not found")
    eligible = filter_eligible_code_files(files, workdir=base_dir)
    if not eligible:
        return {"backend": "ast-metrics", "files": {}, "summary": _empty_report_summary()}
    payload = _run_cli_report_cmd(resolved_bin, eligible, base_dir, timeout_sec)
    parsed = parse_ast_metrics_json(payload, workdir=base_dir)
    _enrich_cli_report_symbols(parsed, base_dir)
    return parsed


def _compute_halstead(operators: Sequence[str], operands: Sequence[str]) -> dict[str, float]:
    """Compute exact Halstead Volume, Difficulty, Effort, and Bugs from token sequences."""
    n1, n2 = len(operators), len(operands)
    total_n = n1 + n2
    if total_n == 0:
        return {"volume": 0.0, "difficulty": 0.0, "effort": 0.0, "bugs": 0.0}
    eta1, eta2 = len(Counter(operators)), len(Counter(operands))
    volume = total_n * math.log2(max(eta1 + eta2, 2))
    difficulty = (eta1 / 2.0) * (n2 / max(eta2, 1))
    return {
        "volume": round(volume, 4),
        "difficulty": round(difficulty, 4),
        "effort": round(difficulty * volume, 4),
        "bugs": round(volume / 3000.0, 4),
    }


def _compute_sei_mi(volume: float, ccn: int, lloc: int, cloc: int = 0, loc: int = 0) -> dict[str, float]:
    """Compute exact normalized SEI Maintainability Index (0..100)."""
    raw_mi = 171.0 - 5.2 * math.log(max(volume, 1.0)) - 0.23 * ccn - 16.2 * math.log(max(lloc, 1))
    mi_norm = max(0.0, min(100.0, raw_mi * 100.0 / 171.0))
    micw = 50.0 * math.sin(math.sqrt(2.4 * (cloc / max(loc, 1)))) if (loc > 0 and cloc > 0) else 0.0
    return {"mi": round(mi_norm, 2), "miwoc": round(mi_norm, 2), "micw": round(micw, 2)}


def _bfs_component_visit(start: str, adj: dict[str, set[str]], visited: set[str]) -> None:
    queue: deque[str] = deque([start])
    visited.add(start)
    while queue:
        cur = queue.popleft()
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)


def _connected_components_bfs(nodes: Sequence[str], adj: dict[str, set[str]]) -> int:
    """Return the exact number of connected components in an undirected graph via BFS."""
    visited: set[str] = set()
    components = 0
    for start in nodes:
        if start not in visited:
            components += 1
            _bfs_component_visit(start, adj, visited)
    return components


def _iter_python_scope_nodes(root: ast.AST) -> list[ast.AST]:
    """Collect AST nodes inside root without descending into nested function/class definitions."""
    nodes: list[ast.AST] = []
    stack: deque[ast.AST] = deque([root])
    while stack:
        cur = stack.popleft()
        nodes.append(cur)
        for child in ast.iter_child_nodes(cur):
            if child is not root and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.append(child)
    return nodes


def _python_node_ccn_weight(node: ast.AST) -> int:
    if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.match_case)):
        return 1
    if isinstance(node, ast.BoolOp):
        return max(0, len(node.values) - 1)
    if isinstance(node, ast.comprehension):
        return len(node.ifs)
    return 0


def _python_ast_ccn(root: ast.AST) -> int:
    """Compute exact McCabe Cyclomatic Complexity for a Python function or module scope."""
    return 1 + sum(_python_node_ccn_weight(n) for n in _iter_python_scope_nodes(root))


def _tokenize_python_source(source: str) -> tuple[list[tuple[int, str, int, int]], int]:
    """Tokenize Python source into code tokens `(tok_type, text, start_line, end_line)` and comment line count."""
    tokens: list[tuple[int, str, int, int]] = []
    comment_lines: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                comment_lines.add(tok.start[0])
            elif tok.type not in _SKIPPED_PY_TOKENS:
                tokens.append((tok.type, tok.string, tok.start[0], tok.end[0]))
    except (tokenize.TokenError, IndentationError):
        pass
    return tokens, len(comment_lines)


def _split_py_halstead_tokens(tokens: Sequence[tuple[int, str, int, int]]) -> tuple[list[str], list[str], int]:
    ops: list[str] = []
    operands: list[str] = []
    lines: set[int] = set()
    for tok_type, text, start_line, _ in tokens:
        lines.add(start_line)
        if tok_type == tokenize.OP or (tok_type == tokenize.NAME and keyword.iskeyword(text)):
            ops.append(text)
        elif tok_type in (tokenize.NAME, tokenize.NUMBER, tokenize.STRING):
            operands.append(text)
    return ops, operands, len(lines)


def _is_non_empty_instance_method(node: ast.AST) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    if node.name in ("__init__", "__new__", "__del__"):
        return False
    if any(isinstance(d, ast.Name) and d.id in ("staticmethod", "classmethod") for d in node.decorator_list):
        return False
    return any(
        not isinstance(stmt, ast.Pass) and not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
        for stmt in node.body
    )


def _collect_self_usage(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, method_names: set[str]) -> tuple[set[str], set[str]]:
    attrs: set[str] = set()
    calls: set[str] = set()
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id == "self":
            target = calls if sub.attr in method_names else attrs
            target.add(sub.attr)
    return attrs, calls


def _link_shared_attrs(names: Sequence[str], method_attrs: dict[str, set[str]], adj: dict[str, set[str]]) -> None:
    for idx, left in enumerate(names):
        for right in names[idx + 1 :]:
            if method_attrs[left] & method_attrs[right]:
                adj[left].add(right)
                adj[right].add(left)


def _extract_python_lcom4_for_class(cls_node: ast.ClassDef) -> dict[str, Any]:
    """Compute exact Hitz & Montazeri LCOM4 connected components for a Python class."""
    methods = [n for n in cls_node.body if _is_non_empty_instance_method(n)]
    names = [m.name for m in methods]
    name_set = set(names)
    adj: dict[str, set[str]] = {name: set() for name in names}
    method_attrs: dict[str, set[str]] = {}
    for m in methods:
        attrs, calls = _collect_self_usage(m, name_set)
        method_attrs[m.name] = attrs
        for callee in calls:
            if callee != m.name:
                adj[m.name].add(callee)
                adj[callee].add(m.name)
    _link_shared_attrs(names, method_attrs, adj)
    return {"name": cls_node.name, "lcom4": _connected_components_bfs(names, adj), "methods": len(names)}


def _build_python_fn_entry(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    py_tokens: Sequence[tuple[int, str, int, int]],
    class_name: str | None = None,
) -> dict[str, Any]:
    start = getattr(node, "lineno", 1)
    end = getattr(node, "end_lineno", start) or start
    fn_toks = [t for t in py_tokens if start <= t[2] <= end]
    ops, operands, lloc = _split_py_halstead_tokens(fn_toks)
    hal = _compute_halstead(ops, operands)
    ccn = _python_ast_ccn(node)
    qual_name = f"{class_name}.{node.name}" if class_name else node.name
    return {
        "name": qual_name,
        "cyclomatic": ccn,
        "lloc": lloc,
        "mi": _compute_sei_mi(hal["volume"], ccn, max(lloc, 1))["mi"],
        "line": start,
    }


def _collect_py_functions(
    node: ast.AST,
    py_tokens: Sequence[tuple[int, str, int, int]],
    class_name: str | None,
    out: list[dict[str, Any]],
) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            _collect_py_functions(child, py_tokens, child.name, out)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(_build_python_fn_entry(child, py_tokens, class_name=class_name))
            _collect_py_functions(child, py_tokens, None, out)
        else:
            _collect_py_functions(child, py_tokens, class_name, out)


def _extract_python_functions(tree: ast.AST, py_tokens: Sequence[tuple[int, str, int, int]]) -> list[dict[str, Any]]:
    fns: list[dict[str, Any]] = []
    _collect_py_functions(tree, py_tokens, None, fns)
    fns.sort(key=lambda item: (item["line"], item["name"]))
    return fns


def _resolve_relative_py_import(rel_path: str, level: int, module: str | None) -> str:
    parent_parts = list(Path(rel_path).parent.parts)
    base_parts = parent_parts[: max(0, len(parent_parts) - max(0, level - 1))]
    mod_parts = module.split(".") if module else []
    return ".".join(p for p in (*base_parts, *mod_parts) if p)


def _extract_python_imports(tree: ast.AST, rel_path: str) -> set[str]:
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                resolved = _resolve_relative_py_import(rel_path, node.level, node.module)
                if resolved:
                    targets.add(resolved)
            elif node.module:
                targets.add(node.module)
    return targets


def _aggregate_file_mi(
    functions: Sequence[dict[str, Any]],
    hal_vol: float,
    file_ccn: int,
    lloc: int,
    cloc: int,
    loc: int,
) -> dict[str, float]:
    base_mi = _compute_sei_mi(hal_vol, file_ccn, max(lloc, 1), cloc=cloc, loc=loc)
    if not functions:
        return base_mi
    avg_mi = round(sum(f["mi"] for f in functions) / len(functions), 2)
    return {"mi": avg_mi, "miwoc": avg_mi, "micw": base_mi["micw"]}


def _build_volume_dict(loc: int, lloc: int, cloc: int, hal: dict[str, float]) -> dict[str, Any]:
    return {
        "loc": loc,
        "lloc": lloc,
        "cloc": cloc,
        "halstead_volume": hal["volume"],
        "halstead_difficulty": hal["difficulty"],
        "halstead_effort": hal["effort"],
        "halstead_bugs": hal["bugs"],
    }


def _build_file_record(
    rel_path: str,
    language: str,
    ccn: int,
    volume: dict[str, Any],
    mi_info: dict[str, float],
    classes: list[dict[str, Any]],
    functions: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "path": rel_path,
        "language": language,
        "complexity": {"cyclomatic": max(1, ccn)},
        "volume": volume,
        "maintainability": mi_info,
        "lcom4": max((c["lcom4"] for c in classes), default=0),
        "classes": classes,
        "coupling": {"afferent": 0, "efferent": 0, "instability": 0.0},
        "functions": functions,
    }


def _analyze_python_source(source: str, rel_path: str) -> tuple[dict[str, Any], set[str]]:
    loc = len(source.splitlines())
    py_tokens, cloc = _tokenize_python_source(source)
    ops, operands, lloc = _split_py_halstead_tokens(py_tokens)
    hal = _compute_halstead(ops, operands)
    vol = _build_volume_dict(loc, lloc, cloc, hal)

    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return _build_file_record(rel_path, "python", 1, vol, _compute_sei_mi(hal["volume"], 1, max(lloc, 1), cloc, loc), [], []), set()

    functions = _extract_python_functions(tree, py_tokens)
    classes = [_extract_python_lcom4_for_class(n) for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    file_ccn = max((f["cyclomatic"] for f in functions), default=_python_ast_ccn(tree))
    mi_info = _aggregate_file_mi(functions, hal["volume"], file_ccn, lloc, cloc, loc)
    return _build_file_record(rel_path, "python", file_ccn, vol, mi_info, classes, functions), _extract_python_imports(tree, rel_path)


def _classify_c_token(kind: str, text: str, start_line: int) -> tuple[str, str, int]:
    if kind == "IDENT":
        return ("OP" if text in _C_KEYWORDS else "IDENT"), text, start_line
    if kind in ("STR", "NUM"):
        return "OPERAND", text, start_line
    return "OP", text, start_line


def _tokenize_c_like(source: str, allow_hash: bool = False) -> tuple[list[tuple[str, str, int]], int]:
    """Tokenize C-family/TS/JS/Go/Rust/PHP source into `(kind, text, line)` and comment line count."""
    pattern = _PHP_TOKEN_RE if allow_hash else _C_TOKEN_RE
    tokens: list[tuple[str, str, int]] = []
    comment_lines: set[int] = set()
    for match in pattern.finditer(source):
        kind = match.lastgroup or ""
        text = match.group(0)
        start_line = source.count("\n", 0, match.start()) + 1
        if kind in ("BLOCK_COMMENT", "LINE_COMMENT"):
            comment_lines.update(range(start_line, start_line + text.count("\n") + 1))
        else:
            tokens.append(_classify_c_token(kind, text, start_line))
    return tokens, len(comment_lines)


def _split_c_halstead_tokens(tokens: Sequence[tuple[str, str, int]]) -> tuple[list[str], list[str], int]:
    ops = [text for kind, text, _ in tokens if kind == "OP"]
    operands = [text for kind, text, _ in tokens if kind != "OP"]
    lines = {line for _, _, line in tokens}
    return ops, operands, len(lines)


def _find_matching_pair(tokens: Sequence[tuple[str, str, int]], open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    for idx in range(open_idx, len(tokens)):
        text = tokens[idx][1]
        depth += 1 if text == open_ch else (-1 if text == close_ch else 0)
        if depth == 0:
            return idx
    return len(tokens) - 1


def _find_body_brace_after_paren(tokens: Sequence[tuple[str, str, int]], close_paren_idx: int) -> int | None:
    for idx in range(close_paren_idx + 1, min(len(tokens), close_paren_idx + 16)):
        if tokens[idx][1] == "{":
            return idx
        if tokens[idx][1] in (";", "="):
            return None
    return None


def _parse_keyword_function(tokens: Sequence[tuple[str, str, int]], idx: int) -> tuple[str, int, int, int] | None:
    cursor = idx + 1
    if cursor < len(tokens) and tokens[idx][1] == "func" and tokens[cursor][1] == "(":
        cursor = _find_matching_pair(tokens, cursor, "(", ")") + 1
    if cursor + 1 >= len(tokens) or tokens[cursor][0] != "IDENT" or tokens[cursor + 1][1] != "(":
        return None
    close_p = _find_matching_pair(tokens, cursor + 1, "(", ")")
    brace_open = _find_body_brace_after_paren(tokens, close_p)
    if brace_open is None:
        return None
    return tokens[cursor][1], tokens[cursor][2], brace_open, _find_matching_pair(tokens, brace_open, "{", "}")


def _parse_class_method(tokens: Sequence[tuple[str, str, int]], idx: int) -> tuple[str, int, int, int] | None:
    if idx + 1 >= len(tokens) or tokens[idx + 1][1] != "(":
        return None
    close_p = _find_matching_pair(tokens, idx + 1, "(", ")")
    brace_open = _find_body_brace_after_paren(tokens, close_p)
    if brace_open is None:
        return None
    return tokens[idx][1], tokens[idx][2], brace_open, _find_matching_pair(tokens, brace_open, "{", "}")


def _parse_arrow_function(tokens: Sequence[tuple[str, str, int]], idx: int) -> tuple[str, int, int, int] | None:
    if idx + 2 >= len(tokens) or tokens[idx + 1][1] != "=":
        return None
    cursor = idx + 2 + (1 if tokens[idx + 2][1] == "async" else 0)
    if cursor >= len(tokens) or tokens[cursor][1] != "(":
        return None
    close_p = _find_matching_pair(tokens, cursor, "(", ")")
    if close_p + 2 < len(tokens) and tokens[close_p + 1][1] == "=>" and tokens[close_p + 2][1] == "{":
        b_open = close_p + 2
        return tokens[idx][1], tokens[idx][2], b_open, _find_matching_pair(tokens, b_open, "{", "}")
    return None


def _parse_method_or_arrow(
    tokens: Sequence[tuple[str, str, int]],
    idx: int,
    inside_class: bool,
) -> tuple[str, int, int, int] | None:
    if tokens[idx][0] != "IDENT" or tokens[idx][1] in _C_CONTROL_PREFIXES:
        return None
    if inside_class:
        method = _parse_class_method(tokens, idx)
        if method is not None:
            return method
    return _parse_arrow_function(tokens, idx)


def _try_parse_c_class(tokens: Sequence[tuple[str, str, int]], idx: int) -> tuple[str, int, int] | None:
    if tokens[idx][1] not in ("class", "struct") or idx + 1 >= len(tokens) or tokens[idx + 1][0] != "IDENT":
        return None
    brace_idx = next((j for j in range(idx + 2, min(len(tokens), idx + 12)) if tokens[j][1] == "{"), None)
    if brace_idx is None:
        return None
    return tokens[idx + 1][1], brace_idx, _find_matching_pair(tokens, brace_idx, "{", "}")


def _try_parse_c_function(
    tokens: Sequence[tuple[str, str, int]],
    idx: int,
    enclosing: str | None,
) -> tuple[str, int, int, int, str | None] | None:
    parsed = (
        _parse_keyword_function(tokens, idx)
        if tokens[idx][1] in ("function", "func", "fn")
        else _parse_method_or_arrow(tokens, idx, enclosing is not None)
    )
    return (*parsed, enclosing) if parsed is not None else None


def _step_c_token(
    tokens: Sequence[tuple[str, str, int]],
    idx: int,
    classes: list[tuple[str, int, int]],
    functions: list[tuple[str, int, int, int, str | None]],
) -> int:
    cls = _try_parse_c_class(tokens, idx)
    if cls is not None:
        classes.append(cls)
        return cls[1] + 1
    enclosing = next((c[0] for c in classes if c[1] < idx < c[2]), None)
    fn = _try_parse_c_function(tokens, idx, enclosing)
    if fn is not None:
        functions.append(fn)
        return fn[3] + 1
    return idx + 1


def _extract_c_classes_and_functions(
    tokens: Sequence[tuple[str, str, int]],
) -> tuple[list[tuple[str, int, int]], list[tuple[str, int, int, int, str | None]]]:
    classes: list[tuple[str, int, int]] = []
    functions: list[tuple[str, int, int, int, str | None]] = []
    idx = 0
    while idx < len(tokens):
        idx = _step_c_token(tokens, idx, classes, functions)
    return classes, functions


def _collect_c_method_attrs(
    m_name: str,
    b_start: int,
    b_end: int,
    tokens: Sequence[tuple[str, str, int]],
    name_set: set[str],
    adj: dict[str, set[str]],
) -> set[str]:
    attrs: set[str] = set()
    for k in range(b_start + 1, b_end - 1):
        if tokens[k][1] in ("this", "self") and tokens[k + 1][1] in (".", "->") and tokens[k + 2][0] == "IDENT":
            member = tokens[k + 2][1]
            if member in name_set and member != m_name:
                adj[m_name].add(member)
                adj[member].add(m_name)
            else:
                attrs.add(member)
    return attrs


def _compute_c_class_lcom4(
    cls_name: str,
    cls_methods: Sequence[tuple[str, int, int, int, str | None]],
    tokens: Sequence[tuple[str, str, int]],
) -> dict[str, Any]:
    methods = [m for m in cls_methods if m[0] not in ("constructor", cls_name) and m[3] - m[2] > 1]
    names = [m[0] for m in methods]
    adj: dict[str, set[str]] = {n: set() for n in names}
    method_attrs = {m[0]: _collect_c_method_attrs(m[0], m[2], m[3], tokens, set(names), adj) for m in methods}
    _link_shared_attrs(names, method_attrs, adj)
    return {"name": cls_name, "lcom4": _connected_components_bfs(names, adj), "methods": len(names)}


def _extract_c_imports(source: str, rel_path: str) -> set[str]:
    targets: set[str] = set()
    parent = Path(rel_path).parent.as_posix()
    for rx in (_C_IMPORT_RE, _GO_IMPORT_RE, _RUST_USE_RE):
        for match in rx.finditer(source):
            raw = match.group(1).strip()
            if raw.startswith("."):
                targets.add(posixpath.normpath(f"{parent}/{raw}" if parent not in ("", ".") else raw))
            elif raw:
                targets.add(raw.split("::")[0])
    return targets


def _build_generic_fn_entry(
    fn_info: tuple[str, int, int, int, str | None],
    c_tokens: Sequence[tuple[str, str, int]],
) -> dict[str, Any]:
    fn_name, fn_line, b_start, b_end, enclosing = fn_info
    body = c_tokens[b_start : b_end + 1]
    fn_ccn = 1 + sum(1 for t in body if t[1] in _C_DECISION_TOKENS)
    fn_ops, fn_operands, fn_lloc = _split_c_halstead_tokens(body)
    fn_hal = _compute_halstead(fn_ops, fn_operands)
    qual_name = f"{enclosing}.{fn_name}" if enclosing else fn_name
    return {
        "name": qual_name,
        "cyclomatic": fn_ccn,
        "lloc": fn_lloc,
        "mi": _compute_sei_mi(fn_hal["volume"], fn_ccn, max(fn_lloc, 1))["mi"],
        "line": fn_line,
    }


def _analyze_generic_source(source: str, rel_path: str, language: str) -> tuple[dict[str, Any], set[str]]:
    loc = len(source.splitlines())
    c_tokens, cloc = _tokenize_c_like(source, allow_hash=(language == "php"))
    ops, operands, lloc = _split_c_halstead_tokens(c_tokens)
    hal = _compute_halstead(ops, operands)
    vol = _build_volume_dict(loc, lloc, cloc, hal)

    raw_classes, raw_functions = _extract_c_classes_and_functions(c_tokens)
    functions = [_build_generic_fn_entry(fn_info, c_tokens) for fn_info in raw_functions]
    classes = [_compute_c_class_lcom4(n, [f for f in raw_functions if f[4] == n], c_tokens) for n, _, _ in raw_classes]
    file_ccn = max((f["cyclomatic"] for f in functions), default=1 + sum(1 for t in c_tokens if t[1] in _C_DECISION_TOKENS))
    mi_info = _aggregate_file_mi(functions, hal["volume"], file_ccn, lloc, cloc, loc)
    return _build_file_record(rel_path, language, file_ccn, vol, mi_info, classes, functions), _extract_c_imports(source, rel_path)


def _module_candidates(rel_path: str) -> set[str]:
    p = Path(rel_path)
    no_ext = p.with_suffix("").as_posix()
    candidates = {no_ext, no_ext.replace("/", "."), p.stem, p.as_posix()}
    if p.stem == "__init__" and p.parent.as_posix() != ".":
        candidates.add(p.parent.as_posix().replace("/", "."))
        candidates.add(p.parent.as_posix())
    return candidates


def _count_afferent_edges(files_map: dict[str, dict[str, Any]], raw_imports: dict[str, set[str]]) -> Counter[str]:
    candidates_by_file = {path: _module_candidates(path) for path in files_map}
    afferent_counts: Counter[str] = Counter()
    for src_path, imports in raw_imports.items():
        for dst_path, dst_cands in candidates_by_file.items():
            if src_path != dst_path and any(imp.rstrip("/") in dst_cands for imp in imports):
                afferent_counts[dst_path] += 1
    return afferent_counts


def _apply_coupling_metrics(files_map: dict[str, dict[str, Any]], raw_imports: dict[str, set[str]]) -> None:
    """Compute exact Robert C. Martin Ca, Ce, and Instability I = Ce / (Ca + Ce)."""
    afferent_counts = _count_afferent_edges(files_map, raw_imports)
    for path, record in files_map.items():
        ca = afferent_counts[path]
        ce = len(raw_imports.get(path, set()))
        total = ca + ce
        record["coupling"] = {"afferent": ca, "efferent": ce, "instability": round(ce / total, 4) if total > 0 else 0.0}


def _analyze_single_file(full_path: Path, rel_path: str) -> tuple[dict[str, Any], set[str]]:
    source = full_path.read_text(encoding="utf-8", errors="replace")
    lang = _EXTENSION_LANGUAGE_MAP.get(full_path.suffix.lower(), "unknown")
    return _analyze_python_source(source, rel_path) if lang == "python" else _analyze_generic_source(source, rel_path, lang)


def analyze_with_python_math_fallback(
    files: Sequence[str | Path],
    workdir: Path | str | None = None,
) -> dict[str, Any]:
    """Analyze code files offline using exact McCabe, Halstead, SEI MI, LCOM4, and Coupling math."""
    base_dir = Path(workdir).resolve() if workdir is not None else Path.cwd().resolve()
    files_map: dict[str, dict[str, Any]] = {}
    raw_imports: dict[str, set[str]] = {}
    for rel_path in filter_eligible_code_files(files, workdir=base_dir):
        full_path = base_dir / rel_path
        if full_path.is_file():
            record, imports = _analyze_single_file(full_path, rel_path)
            files_map[rel_path] = record
            raw_imports[rel_path] = imports
    _apply_coupling_metrics(files_map, raw_imports)
    return {"backend": "python-math-fallback", "files": files_map, "summary": _compute_report_summary(files_map)}


def _git_show_file(workdir: Path, baseline_revision: str, rel_path: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "show", f"{baseline_revision}:{rel_path}"],
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=15,
        )
        return proc.stdout if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _fetch_git_baseline_sources(rel_paths: Sequence[str], workdir: Path, baseline_revision: str) -> dict[str, str]:
    """Retrieve baseline file contents via `git show <baseline_revision>:<path>`."""
    if not baseline_revision.strip():
        return {}
    sources: dict[str, str] = {}
    for rel_path in rel_paths:
        content = _git_show_file(workdir, baseline_revision, rel_path)
        if content is not None:
            sources[rel_path] = content
    return sources


def _analyze_baseline_sources(baseline_sources: dict[str, str], binary_path: str | None) -> dict[str, dict[str, Any]]:
    if not baseline_sources:
        return {}
    tmp_dir = Path(tempfile.mkdtemp(prefix="ast_metrics_base_"))
    try:
        for rel_path, content in baseline_sources.items():
            dest = tmp_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8", newline="\n")
        return _run_analysis_backend(list(baseline_sources.keys()), tmp_dir, binary_path=binary_path).get("files", {})
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _run_analysis_backend(files: Sequence[str], workdir: Path, binary_path: str | None) -> dict[str, Any]:
    if binary_path:
        try:
            return analyze_with_ast_metrics_cli(files, workdir=workdir, binary_path=binary_path)
        except Exception:
            pass
    return analyze_with_python_math_fallback(files, workdir=workdir)


def _make_violation(
    rule_id: str,
    rel_path: str,
    symbol: str,
    metric: str,
    baseline_value: Any,
    current_value: Any,
    threshold: Any,
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "file": rel_path,
        "symbol": symbol,
        "metric": metric,
        "baseline_value": baseline_value,
        "current_value": current_value,
        "threshold": threshold,
    }


def _evaluate_fn_ratchet(
    rel_path: str,
    fn_name: str,
    cur_ccn: int,
    base_fns: dict[str, int],
    has_base: bool,
    max_ccn: int,
) -> tuple[dict[str, Any] | None, int]:
    if cur_ccn <= max_ccn:
        return None, 0
    if not has_base:
        return _make_violation("AST_CCN_MAX", rel_path, fn_name, "cyclomatic", None, cur_ccn, max_ccn), 0
    if fn_name not in base_fns:
        return _make_violation("AST_CCN_NEW_FUNCTION", rel_path, fn_name, "cyclomatic", None, cur_ccn, max_ccn), 0
    if cur_ccn > base_fns[fn_name]:
        return _make_violation("AST_CCN_RATCHET", rel_path, fn_name, "cyclomatic", base_fns[fn_name], cur_ccn, max_ccn), 0
    return None, 1


def _ratchet_file_functions(
    rel_path: str,
    cur_file: dict[str, Any],
    base_file: dict[str, Any] | None,
    max_ccn: int,
) -> tuple[list[dict[str, Any]], int]:
    cur_fns = cur_file.get("functions", [])
    if not cur_fns:
        base_map = {"<module>": base_file["complexity"]["cyclomatic"]} if base_file else {}
        v, ex = _evaluate_fn_ratchet(rel_path, "<module>", cur_file["complexity"]["cyclomatic"], base_map, base_file is not None, max_ccn)
        return ([v] if v is not None else []), ex
    violations: list[dict[str, Any]] = []
    exempted = 0
    base_fns = {fn["name"]: fn["cyclomatic"] for fn in base_file.get("functions", [])} if base_file else {}
    for fn in cur_fns:
        v, ex = _evaluate_fn_ratchet(rel_path, fn["name"], fn["cyclomatic"], base_fns, base_file is not None, max_ccn)
        if v is not None:
            violations.append(v)
        exempted += ex
    return violations, exempted


def _ratchet_file_mi(
    rel_path: str,
    cur_file: dict[str, Any],
    base_file: dict[str, Any] | None,
    min_mi: float,
) -> tuple[list[dict[str, Any]], int]:
    cur_mi = cur_file["maintainability"]["mi"]
    if cur_mi >= min_mi:
        return [], 0
    if base_file is None:
        return [_make_violation("AST_MI_MIN", rel_path, "<file>", "maintainability_index", None, cur_mi, min_mi)], 0
    base_mi = base_file["maintainability"]["mi"]
    if cur_mi < base_mi - 1.0:
        return [_make_violation("AST_MI_RATCHET", rel_path, "<file>", "maintainability_index", base_mi, cur_mi, min_mi)], 0
    return [], 1


def _evaluate_cls_lcom4(
    rel_path: str,
    cls_name: str,
    cur_lcom4: int,
    base_cls: dict[str, int],
    has_base: bool,
    max_lcom4: int,
) -> tuple[dict[str, Any] | None, int]:
    if cur_lcom4 <= max_lcom4:
        return None, 0
    if not has_base or cls_name not in base_cls:
        rule = "AST_LCOM4_MAX" if not has_base else "AST_LCOM4_NEW_CLASS"
        return _make_violation(rule, rel_path, cls_name, "lcom4", None, cur_lcom4, max_lcom4), 0
    if cur_lcom4 > base_cls[cls_name]:
        return _make_violation("AST_LCOM4_RATCHET", rel_path, cls_name, "lcom4", base_cls[cls_name], cur_lcom4, max_lcom4), 0
    return None, 1


def _ratchet_file_level_lcom4(
    rel_path: str,
    cur_file: dict[str, Any],
    base_file: dict[str, Any] | None,
    max_lcom4: int,
) -> tuple[list[dict[str, Any]], int]:
    if cur_file["lcom4"] <= max_lcom4:
        return [], 0
    base_lcom = base_file["lcom4"] if base_file else None
    if base_lcom is None or cur_file["lcom4"] > base_lcom:
        return [_make_violation("AST_LCOM4_MAX", rel_path, "<file>", "lcom4", base_lcom, cur_file["lcom4"], max_lcom4)], 0
    return [], 1


def _ratchet_file_lcom4(
    rel_path: str,
    cur_file: dict[str, Any],
    base_file: dict[str, Any] | None,
    max_lcom4: int,
) -> tuple[list[dict[str, Any]], int]:
    cur_classes = cur_file.get("classes", [])
    if not cur_classes:
        return _ratchet_file_level_lcom4(rel_path, cur_file, base_file, max_lcom4)
    base_cls = {c["name"]: c["lcom4"] for c in base_file.get("classes", [])} if base_file else {}
    violations: list[dict[str, Any]] = []
    exempted = 0
    for cls in cur_classes:
        v, ex = _evaluate_cls_lcom4(rel_path, cls["name"], cls["lcom4"], base_cls, base_file is not None, max_lcom4)
        if v is not None:
            violations.append(v)
        exempted += ex
    return violations, exempted


def _project_report_to_toon(report: dict[str, Any]) -> str:
    files_map = report.get("files", {})
    if not files_map:
        return ""
    rows = [
        {
            "file": f["path"],
            "ccn": f["complexity"]["cyclomatic"],
            "mi": f["maintainability"]["mi"],
            "lcom4": f["lcom4"],
            "ca": f["coupling"]["afferent"],
            "ce": f["coupling"]["efferent"],
            "instability": f["coupling"]["instability"],
            "lloc": f["volume"]["lloc"],
            "funcs": len(f["functions"]),
        }
        for _, f in sorted(files_map.items())
    ]
    return dumps_smart(rows, name="ast_metrics", min_rows=1)


def _skipped_ratchet_result(
    reason: str,
    profile: str | None,
    baseline_revision: str,
    max_ccn: int,
    min_mi: float,
    max_lcom4: int,
) -> dict[str, Any]:
    return {
        "passed": True,
        "skipped": True,
        "reason": reason,
        "backend": "skipped",
        "profile": profile,
        "baseline_revision": baseline_revision,
        "thresholds": {"max_ccn": max_ccn, "min_mi": min_mi, "max_lcom4": max_lcom4},
        "ratchet_exempted_count": 0,
        "violations": [],
        "summary": _empty_report_summary(),
        "files": {},
        "toon_summary": "",
    }


def _evaluate_all_ratchets(
    cur_files: dict[str, dict[str, Any]],
    base_files: dict[str, dict[str, Any]],
    max_ccn: int,
    min_mi: float,
    max_lcom4: int,
) -> tuple[list[dict[str, Any]], int]:
    violations: list[dict[str, Any]] = []
    exempted_total = 0
    for rel_path, cur_file in sorted(cur_files.items()):
        base_file = base_files.get(rel_path)
        fn_v, fn_ex = _ratchet_file_functions(rel_path, cur_file, base_file, max_ccn)
        mi_v, mi_ex = _ratchet_file_mi(rel_path, cur_file, base_file, min_mi)
        lc_v, lc_ex = _ratchet_file_lcom4(rel_path, cur_file, base_file, max_lcom4)
        violations.extend([*fn_v, *mi_v, *lc_v])
        exempted_total += fn_ex + mi_ex + lc_ex
    return violations, exempted_total


def _build_ratchet_report(
    cur_report: dict[str, Any],
    violations: list[dict[str, Any]],
    exempted: int,
    meta: dict[str, Any],
) -> dict[str, Any]:
    cur_files = cur_report.get("files", {})
    return {
        "passed": len(violations) == 0,
        "skipped": False,
        "reason": "analyzed",
        "backend": cur_report.get("backend", "python-math-fallback"),
        **meta,
        "ratchet_exempted_count": exempted,
        "violations": violations,
        "summary": cur_report.get("summary", _compute_report_summary(cur_files)),
        "files": cur_files,
        "toon_summary": _project_report_to_toon(cur_report),
    }


def _resolve_code_files_and_binary(
    files: Sequence[str | Path],
    workdir: Path | str | None,
    binary: str | None | object,
) -> tuple[Path, list[str], str | None]:
    base_dir = Path(workdir).resolve() if workdir is not None else Path.cwd().resolve()
    code_files = [f for f in filter_eligible_code_files(files, workdir=base_dir) if (base_dir / f).is_file()]
    bin_path = discover_ast_metrics_binary() if binary is _AUTO_BINARY else (str(binary) if binary else None)
    return base_dir, code_files, bin_path


def audit_ast_metrics_ratchet(
    files: Sequence[str | Path],
    workdir: Path | str | None = None,
    baseline_revision: str = "HEAD",
    profile: str | None = None,
    force: bool = False,
    max_ccn: int = 15,
    min_mi: float = 40.0,
    max_lcom4: int = 3,
    binary: str | None | object = _AUTO_BINARY,
) -> dict[str, Any]:
    """Run profile-gated, diff-scoped AST-Metrics ratchet audit against baseline_revision."""
    eligible, reason = should_run_ast_metrics(files, profile=profile, force=force)
    if not eligible:
        return _skipped_ratchet_result(reason, profile, baseline_revision, max_ccn, min_mi, max_lcom4)
    base_dir, code_files, bin_path = _resolve_code_files_and_binary(files, workdir, binary)
    if not code_files:
        return _skipped_ratchet_result("skipped_no_existing_code_files", profile, baseline_revision, max_ccn, min_mi, max_lcom4)
    cur_report = _run_analysis_backend(code_files, base_dir, binary_path=bin_path)
    cur_files = cur_report.get("files", {})
    base_files = _analyze_baseline_sources(_fetch_git_baseline_sources(list(cur_files.keys()), base_dir, baseline_revision), bin_path)
    violations, exempted = _evaluate_all_ratchets(cur_files, base_files, max_ccn, min_mi, max_lcom4)
    meta = {"profile": profile, "baseline_revision": baseline_revision, "thresholds": {"max_ccn": max_ccn, "min_mi": min_mi, "max_lcom4": max_lcom4}}
    return _build_ratchet_report(cur_report, violations, exempted, meta)


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AST-Metrics bridge & diff-scoped ratchet gate.")
    parser.add_argument("--files", required=True, help="Comma-separated list of file paths to analyze.")
    parser.add_argument("--workdir", type=Path, help="Repository working directory.")
    parser.add_argument("--baseline-revision", default="HEAD", help="Git revision for ratchet baseline.")
    parser.add_argument("--profile", default=None, help="Swarm effort profile (e.g. C1_LIGHT, C2_STANDARD).")
    parser.add_argument("--force", action="store_true", help="Force execution even on light profiles.")
    parser.add_argument("--max-ccn", type=int, default=15, help="Maximum allowed function Cyclomatic Complexity.")
    parser.add_argument("--min-mi", type=float, default=40.0, help="Minimum allowed Maintainability Index.")
    parser.add_argument("--max-lcom4", type=int, default=3, help="Maximum allowed class LCOM4.")
    parser.add_argument("--format", choices=["toon", "json"], default="toon", help="Default summary output format.")
    parser.add_argument("--json", action="store_true", help="Emit full machine-readable JSON result.")
    return parser


def _configure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass


def _emit_cli_output(args: argparse.Namespace, result: dict[str, Any]) -> None:
    if args.json or args.format == "json":
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write((result.get("toon_summary") or f"status=skipped reason={result.get('reason')}") + "\n")


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdout()
    args = _build_cli_parser().parse_args(argv)
    file_list = [f.strip() for f in args.files.split(",") if f.strip()]
    result = audit_ast_metrics_ratchet(
        files=file_list,
        workdir=args.workdir,
        baseline_revision=args.baseline_revision,
        profile=args.profile,
        force=args.force,
        max_ccn=args.max_ccn,
        min_mi=args.min_mi,
        max_lcom4=args.max_lcom4,
    )
    _emit_cli_output(args, result)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
