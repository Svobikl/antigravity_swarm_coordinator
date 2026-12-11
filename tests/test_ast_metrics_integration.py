import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_PATH = REPO_ROOT / ".antigravity" / "scripts" / "ast_metrics_bridge.py"
MIRROR_BRIDGE_PATH = REPO_ROOT / "core_framework" / "scripts" / "ast_metrics_bridge.py"


def _load_bridge():
    if not BRIDGE_PATH.exists():
        raise ImportError(f"Missing bridge script: {BRIDGE_PATH}")
    spec = importlib.util.spec_from_file_location("ast_metrics_bridge", BRIDGE_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load spec for {BRIDGE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test Runner"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )


def _git_commit_all(repo_dir: Path, message: str) -> str:
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_dir, check=True, capture_output=True, text=True)
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _make_spaghetti_python(fn_name: str, branches: int) -> str:
    lines = [f"def {fn_name}(x: int) -> int:", "    total = 0"]
    for idx in range(branches):
        lines.append(f"    if x == {idx}:")
        lines.append(f"        total += {idx + 1}")
    lines.append("    return total")
    return "\n".join(lines) + "\n"


def _make_god_class_python(cls_name: str) -> str:
    return (
        f"class {cls_name}:\n"
        "    def __init__(self):\n"
        "        self.db = 1\n"
        "        self.mailer = 2\n"
        "        self.cache = 3\n"
        "        self.metrics = 4\n"
        "\n"
        "    def read_db(self):\n"
        "        return self.db\n"
        "\n"
        "    def send_mail(self):\n"
        "        return self.mailer\n"
        "\n"
        "    def get_cache(self):\n"
        "        return self.cache\n"
        "\n"
        "    def flush_metrics(self):\n"
        "        return self.metrics\n"
    )


class TestAstMetricsGatingAndDiscovery(unittest.TestCase):
    def test_m4_profile_gating_skips_light_profiles_in_zero_ms(self):
        bridge = _load_bridge()
        for profile in ("C0_NANO", "C1_LIGHT", "c1_light"):
            eligible, reason = bridge.should_run_ast_metrics(["src/app.py"], profile=profile)
            self.assertFalse(eligible)
            self.assertEqual(reason, "skipped_light_profile")

        forced, reason_forced = bridge.should_run_ast_metrics(["src/app.py"], profile="C1_LIGHT", force=True)
        self.assertTrue(forced)
        self.assertEqual(reason_forced, "eligible")

    def test_m4_non_code_files_and_excluded_dirs_skipped(self):
        bridge = _load_bridge()
        for profile in ("C2_STANDARD", "C3_FRONTIER", None):
            eligible, reason = bridge.should_run_ast_metrics(
                ["README.md", "package.json", "logo.svg", "pyproject.toml", "config.yaml"],
                profile=profile,
            )
            self.assertFalse(eligible)
            self.assertEqual(reason, "skipped_no_code_files")

        excluded_only, excluded_reason = bridge.should_run_ast_metrics(
            ["node_modules/pkg/index.js", ".venv/lib/site.py", ".git/hooks/pre.py", "__pycache__/x.py"],
            profile="C2_STANDARD",
        )
        self.assertFalse(excluded_only)
        self.assertEqual(excluded_reason, "skipped_no_code_files")

    def test_m4_supported_extensions_eligible(self):
        bridge = _load_bridge()
        samples = [
            "a.py",
            "b.ts",
            "c.js",
            "d.mjs",
            "e.go",
            "f.rs",
            "g.php",
            "h.java",
            "i.cs",
            "j.cpp",
            "node_modules/skip.js",
        ]
        eligible, reason = bridge.should_run_ast_metrics(samples, profile="C2_STANDARD")
        self.assertTrue(eligible)
        self.assertEqual(reason, "eligible")
        filtered = bridge.filter_eligible_code_files(samples)
        self.assertEqual(len(filtered), 10)
        self.assertNotIn("node_modules/skip.js", filtered)


class TestAstMetricsParsingAndMathFallback(unittest.TestCase):
    def test_m6_parse_ast_metrics_json_v044_payload(self):
        bridge = _load_bridge()
        payload = {
            "concernedFiles": [
                {
                    "path": "src/service.py",
                    "complexity": {"cyclomatic": 9},
                    "volume": {
                        "loc": 80,
                        "lloc": 55,
                        "cloc": 10,
                        "halsteadVolume": 412.5,
                        "halsteadDifficulty": 11.2,
                        "halsteadEffort": 4620.0,
                        "halsteadBugs": 0.14,
                    },
                    "maintainability": {"mi": 64.5, "miwoc": 56.0, "micw": 8.5},
                    "lcom4": 2,
                    "classes": [{"name": "OrderService", "lcom4": 2}],
                    "coupling": {"afferent": 3, "efferent": 1, "instability": 0.25},
                    "functions": [
                        {"name": "create_order", "complexity": {"cyclomatic": 5}, "lloc": 20, "mi": 68.0, "line": 10},
                        {"name": "cancel_order", "complexity": {"cyclomatic": 4}, "lloc": 15, "mi": 72.0, "line": 35},
                    ],
                }
            ]
        }
        parsed = bridge.parse_ast_metrics_json(payload, workdir=Path("/tmp/repo"))
        self.assertEqual(parsed["backend"], "ast-metrics")
        self.assertIn("src/service.py", parsed["files"])
        f = parsed["files"]["src/service.py"]
        self.assertEqual(f["complexity"]["cyclomatic"], 9)
        self.assertAlmostEqual(f["volume"]["halstead_volume"], 412.5)
        self.assertAlmostEqual(f["volume"]["halstead_difficulty"], 11.2)
        self.assertAlmostEqual(f["volume"]["halstead_effort"], 4620.0)
        self.assertAlmostEqual(f["volume"]["halstead_bugs"], 0.14)
        self.assertAlmostEqual(f["maintainability"]["mi"], 64.5)
        self.assertEqual(f["lcom4"], 2)
        self.assertEqual(f["coupling"]["afferent"], 3)
        self.assertEqual(f["coupling"]["efferent"], 1)
        self.assertAlmostEqual(f["coupling"]["instability"], 0.25)
        self.assertEqual(len(f["functions"]), 2)
        self.assertEqual(f["functions"][0]["cyclomatic"], 5)

    def test_m6_python_exact_mccabe_halstead_mi_lcom4_coupling(self):
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_a = root / "mod_a.py"
            mod_b = root / "mod_b.py"
            mod_a.write_text(
                "import mod_b\n"
                "import json\n\n"
                "async def complex_flow(items, flag):\n"
                "    acc = 0\n"
                "    for x in items:\n"
                "        if x > 0 and flag:\n"
                "            acc += x\n"
                "        elif x < 0 or not flag:\n"
                "            acc -= 1\n"
                "    vals = [y for y in items if y > 2 if y < 10]\n"
                "    try:\n"
                "        z = 1 if acc > 0 else 0\n"
                "    except Exception:\n"
                "        z = 0\n"
                "    match z:\n"
                "        case 1:\n"
                "            return acc\n"
                "        case _:\n"
                "            return len(vals)\n\n"
                "class CohesiveBox:\n"
                "    def __init__(self):\n"
                "        self.items = []\n"
                "    def add(self, v):\n"
                "        self.items.append(v)\n"
                "    def count(self):\n"
                "        return len(self.items)\n",
                encoding="utf-8",
            )
            mod_b.write_text(_make_god_class_python("GodHub"), encoding="utf-8")

            report = bridge.analyze_with_python_math_fallback(["mod_a.py", "mod_b.py"], workdir=root)
            self.assertEqual(report["backend"], "python-math-fallback")
            fa = report["files"]["mod_a.py"]
            fb = report["files"]["mod_b.py"]

            # McCabe CCN for complex_flow:
            # 1 base + for(1) + if(1) + and(1) + elif(1) + or(1) + 2 comp ifs(2) + IfExp(1) + except(1) + 2 match_case(2) = 12
            fn_map = {fn["name"]: fn for fn in fa["functions"]}
            self.assertEqual(fn_map["complex_flow"]["cyclomatic"], 12)

            # Halstead & SEI MI sanity + exact formula check on function
            vol = fa["volume"]["halstead_volume"]
            self.assertGreater(vol, 50.0)
            self.assertAlmostEqual(fa["volume"]["halstead_bugs"], vol / 3000.0, places=3)
            self.assertGreater(fa["volume"]["halstead_effort"], vol)

            fn_mi = fn_map["complex_flow"]["mi"]
            self.assertGreater(fn_mi, 0.0)
            self.assertLessEqual(fn_mi, 100.0)

            # LCOM4: CohesiveBox == 1, GodHub == 4
            self.assertEqual(fa["lcom4"], 1)
            self.assertEqual(fb["lcom4"], 4)

            # Coupling: mod_a imports mod_b + json (Ce=2, Ca=0, I=1.0); mod_b imports nothing (Ca=1, Ce=0, I=0.0)
            self.assertEqual(fa["coupling"]["efferent"], 2)
            self.assertEqual(fa["coupling"]["afferent"], 0)
            self.assertAlmostEqual(fa["coupling"]["instability"], 1.0)
            self.assertEqual(fb["coupling"]["afferent"], 1)
            self.assertEqual(fb["coupling"]["efferent"], 0)
            self.assertAlmostEqual(fb["coupling"]["instability"], 0.0)

    def test_m6_exact_halstead_and_sei_mi_formula_verification(self):
        bridge = _load_bridge()
        # Simple isolated function so we can assert exact SEI MI bounds
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "simple.py"
            f.write_text("x = 1 + 2\ny = x * 3\n", encoding="utf-8")
            report = bridge.analyze_with_python_math_fallback(["simple.py"], workdir=root)
            m = report["files"]["simple.py"]
            v = m["volume"]["halstead_volume"]
            ccn = m["complexity"]["cyclomatic"]
            lloc = m["volume"]["lloc"]
            expected_mi = max(
                0.0,
                min(
                    100.0,
                    (171.0 - 5.2 * math.log(max(v, 1.0)) - 0.23 * ccn - 16.2 * math.log(max(lloc, 1)))
                    * 100.0
                    / 171.0,
                ),
            )
            self.assertAlmostEqual(m["maintainability"]["mi"], round(expected_mi, 2), places=1)

    def test_m6_typescript_and_go_fallback_analysis(self):
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ts_file = root / "worker.ts"
            ts_file.write_text(
                "import { helper } from './helper';\n\n"
                "export function evaluate(a: number, b: boolean): number {\n"
                "    if (a > 0 && b) {\n"
                "        return helper(a);\n"
                "    } else if (a < 0 || !b) {\n"
                "        return a > -5 ? 1 : 0;\n"
                "    }\n"
                "    return 0;\n"
                "}\n\n"
                "class SplitService {\n"
                "    stepOne() { return this.alpha; }\n"
                "    stepTwo() { return this.beta; }\n"
                "    stepThree() { return this.gamma; }\n"
                "    stepFour() { return this.delta; }\n"
                "}\n",
                encoding="utf-8",
            )
            helper_ts = root / "helper.ts"
            helper_ts.write_text("export function helper(n: number): number { return n + 1; }\n", encoding="utf-8")
            go_file = root / "main.go"
            go_file.write_text(
                'package main\nfunc route(x int) int {\n    for i := 0; i < x; i++ {\n        if i > 2 { return i }\n    }\n    return 0\n}\n',
                encoding="utf-8",
            )
            report = bridge.analyze_with_python_math_fallback(
                ["worker.ts", "helper.ts", "main.go"], workdir=root
            )
            ts_metrics = report["files"]["worker.ts"]
            ts_fns = {fn["name"]: fn for fn in ts_metrics["functions"]}
            # evaluate: 1 + if(1) + &&(1) + if(1) + ||(1) + ternary?(1) = 6
            self.assertEqual(ts_fns["evaluate"]["cyclomatic"], 6)
            self.assertEqual(ts_metrics["lcom4"], 4)
            self.assertEqual(report["files"]["helper.ts"]["coupling"]["afferent"], 1)
            go_fns = {fn["name"]: fn for fn in report["files"]["main.go"]["functions"]}
            self.assertEqual(go_fns["route"]["cyclomatic"], 3)

    def test_m6_cli_runner_parses_report_and_cleans_temp_file(self):
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            sample_payload = {
                "concernedFiles": [
                    {
                        "path": "app.py",
                        "complexity": {"cyclomatic": 1},
                        "volume": {"loc": 2, "lloc": 2, "cloc": 0, "halsteadVolume": 12.0},
                        "maintainability": {"mi": 88.0, "miwoc": 88.0, "micw": 0.0},
                        "lcom4": 0,
                        "coupling": {"afferent": 0, "efferent": 0, "instability": 0.0},
                        "functions": [{"name": "ok", "complexity": {"cyclomatic": 1}, "lloc": 2, "mi": 88.0}],
                    }
                ]
            }
            captured_report_paths = []

            def fake_run(cmd, **kwargs):
                for arg in cmd:
                    if str(arg).startswith("--report-json="):
                        rp = Path(str(arg).split("=", 1)[1])
                        captured_report_paths.append(rp)
                        rp.write_text(json.dumps(sample_payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch("subprocess.run", side_effect=fake_run):
                parsed = bridge.analyze_with_ast_metrics_cli(
                    ["app.py"], workdir=root, binary_path="/usr/bin/ast-metrics"
                )
            self.assertEqual(parsed["backend"], "ast-metrics")
            self.assertEqual(parsed["files"]["app.py"]["complexity"]["cyclomatic"], 1)
            self.assertEqual(len(captured_report_paths), 1)
            self.assertFalse(captured_report_paths[0].exists())


class TestAstMetricsDiffScopedRatchet(unittest.TestCase):
    def test_m1_clean_new_code_passes_and_emits_toon(self):
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            base_rev = _git_commit_all(root, "initial")

            (root / "clean_mod.py").write_text(
                "def add_one(x: int) -> int:\n    return x + 1\n\ndef add_two(x: int) -> int:\n    return x + 2\n",
                encoding="utf-8",
            )
            res = bridge.audit_ast_metrics_ratchet(
                ["clean_mod.py"],
                workdir=root,
                baseline_revision=base_rev,
                profile="C2_STANDARD",
                binary=None,
            )
            self.assertTrue(res["passed"])
            self.assertFalse(res["skipped"])
            self.assertEqual(res["violations"], [])
            self.assertTrue(bool(res["toon_summary"]))

    def test_m2_new_spaghetti_or_god_class_or_low_mi_fails(self):
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            base_rev = _git_commit_all(root, "initial")

            # 1) CCN = 19 > 15
            (root / "spaghetti.py").write_text(_make_spaghetti_python("spaghetti_fn", 18), encoding="utf-8")
            res_ccn = bridge.audit_ast_metrics_ratchet(
                ["spaghetti.py"], workdir=root, baseline_revision=base_rev, profile="C3_FRONTIER", binary=None
            )
            self.assertFalse(res_ccn["passed"])
            ccn_v = [v for v in res_ccn["violations"] if v["metric"] == "cyclomatic"]
            self.assertGreaterEqual(len(ccn_v), 1)
            self.assertEqual(ccn_v[0]["symbol"], "spaghetti_fn")
            self.assertEqual(ccn_v[0]["current_value"], 19)
            self.assertEqual(ccn_v[0]["threshold"], 15)

            # 2) LCOM4 = 4 > 3
            (root / "god.py").write_text(_make_god_class_python("GodClass"), encoding="utf-8")
            res_lcom = bridge.audit_ast_metrics_ratchet(
                ["god.py"], workdir=root, baseline_revision=base_rev, profile="C2_STANDARD", binary=None
            )
            self.assertFalse(res_lcom["passed"])
            lcom_v = [v for v in res_lcom["violations"] if v["metric"] == "lcom4"]
            self.assertEqual(len(lcom_v), 1)
            self.assertEqual(lcom_v[0]["symbol"], "GodClass")
            self.assertEqual(lcom_v[0]["current_value"], 4)

            # 3) Dense unmaintainable file MI < 40.0
            dense_lines = ["def dense_blob(v0):"] + [
                f"    v{i + 1} = (v{i} * {i + 3} + {i + 7}) % 97" for i in range(95)
            ] + ["    return v95\n"]
            (root / "dense.py").write_text("\n".join(dense_lines), encoding="utf-8")
            res_mi = bridge.audit_ast_metrics_ratchet(
                ["dense.py"], workdir=root, baseline_revision=base_rev, profile="C2_STANDARD", binary=None
            )
            self.assertFalse(res_mi["passed"])
            mi_v = [v for v in res_mi["violations"] if v["metric"] == "maintainability_index"]
            self.assertEqual(len(mi_v), 1)
            self.assertLess(mi_v[0]["current_value"], 40.0)

    def test_m3_legacy_debt_ratchet_passes_non_worsening_and_fails_worsening(self):
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            legacy_file = root / "legacy.py"
            # Commit legacy function with CCN = 22 (1 + 21 branches)
            legacy_file.write_text(_make_spaghetti_python("legacy_fn", 21), encoding="utf-8")
            base_rev = _git_commit_all(root, "legacy baseline")

            # Edit A: reduce legacy_fn to CCN = 20 (1 + 19) and add clean helper CCN = 4 (1 + 3)
            edit_a = _make_spaghetti_python("legacy_fn", 19) + "\n" + _make_spaghetti_python("helper_fn", 3)
            legacy_file.write_text(edit_a, encoding="utf-8")
            res_pass = bridge.audit_ast_metrics_ratchet(
                ["legacy.py"], workdir=root, baseline_revision=base_rev, profile="C2_STANDARD", binary=None
            )
            self.assertTrue(res_pass["passed"], f"Expected ratchet pass, got violations: {res_pass['violations']}")
            self.assertGreaterEqual(res_pass["ratchet_exempted_count"], 1)

            # Edit B1: worsen legacy_fn to CCN = 25 (1 + 24)
            legacy_file.write_text(_make_spaghetti_python("legacy_fn", 24), encoding="utf-8")
            res_fail_worse = bridge.audit_ast_metrics_ratchet(
                ["legacy.py"], workdir=root, baseline_revision=base_rev, profile="C2_STANDARD", binary=None
            )
            self.assertFalse(res_fail_worse["passed"])
            self.assertEqual(res_fail_worse["violations"][0]["symbol"], "legacy_fn")
            self.assertEqual(res_fail_worse["violations"][0]["baseline_value"], 22)
            self.assertEqual(res_fail_worse["violations"][0]["current_value"], 25)

            # Edit B2: keep legacy_fn at 22, add brand-new violating function CCN = 18 (1 + 17)
            edit_b2 = _make_spaghetti_python("legacy_fn", 21) + "\n" + _make_spaghetti_python("new_spaghetti", 17)
            legacy_file.write_text(edit_b2, encoding="utf-8")
            res_fail_new = bridge.audit_ast_metrics_ratchet(
                ["legacy.py"], workdir=root, baseline_revision=base_rev, profile="C2_STANDARD", binary=None
            )
            self.assertFalse(res_fail_new["passed"])
            self.assertEqual(res_fail_new["violations"][0]["symbol"], "new_spaghetti")

    def test_cli_execution_and_lf_mirror_parity(self):
        self.assertTrue(BRIDGE_PATH.exists())
        self.assertTrue(MIRROR_BRIDGE_PATH.exists())
        self.assertEqual(BRIDGE_PATH.read_bytes(), MIRROR_BRIDGE_PATH.read_bytes())
        self.assertNotIn(b"\r\n", BRIDGE_PATH.read_bytes())

        proc = subprocess.run(
            [
                sys.executable,
                str(BRIDGE_PATH),
                "--files",
                "core_framework/scripts/ast_metrics_bridge.py",
                "--profile",
                "C2_STANDARD",
                "--json",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["passed"])
        self.assertIn("toon_summary", payload)

    def test_f3_f5_f7_f8_functionless_cpp_traversal_and_qualified_methods(self):
        bridge = _load_bridge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # F7: .. traversal and out-of-workdir absolute paths are rejected; leading '-' gets './' prefix
            outside = root.parent / "escape.py"
            filtered = bridge.filter_eligible_code_files(
                ["../escape.py", "sub/../../escape.py", str(outside), "-flag.py", "ok.c", "ok.h"],
                workdir=root,
            )
            self.assertEqual(filtered, ["-flag.py", "ok.c", "ok.h"])

            # F5: --cpp-extensions passed to CLI & .c/.h files analyzed
            (root / "ok.c").write_text("int add(int a, int b) { if (a > 0) return a + b; return b; }\n", encoding="utf-8")
            (root / "ok.h").write_text("int add(int a, int b);\n", encoding="utf-8")
            captured_cmds = []

            def fake_cpp_run(cmd, **kwargs):
                captured_cmds.append([str(c) for c in cmd])
                for arg in cmd:
                    if str(arg).startswith("--report-json="):
                        rp = Path(str(arg).split("=", 1)[1])
                        rp.write_text(
                            json.dumps(
                                {
                                    "concernedFiles": [
                                        {"path": "ok.c", "complexity": {}, "maintainability": {}, "volume": {}},
                                        {"path": "ok.h", "complexity": {}, "maintainability": {}, "volume": {}},
                                    ]
                                }
                            ),
                            encoding="utf-8",
                        )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            (root / "-flag.py").write_text("x = 1\n", encoding="utf-8")
            with mock.patch("subprocess.run", side_effect=fake_cpp_run):
                cli_res = bridge.analyze_with_ast_metrics_cli(
                    ["-flag.py", "ok.c", "ok.h"], workdir=root, binary_path="/usr/bin/ast-metrics"
                )
            self.assertEqual(len(captured_cmds), 1)
            self.assertIn("--cpp-extensions=.c,.cc,.cxx,.h,.hpp", captured_cmds[0])
            self.assertIn("--typescript-extensions=.mjs,.cjs,.js,.jsx", captured_cmds[0])
            self.assertIn("./-flag.py", captured_cmds[0])
            self.assertIn("ok.c", cli_res["files"])
            self.assertIn("ok.h", cli_res["files"])

            # F3: Functionless low-MI / high-branch module must NOT stay mi=100.0 / ccn=1 when CLI omits metrics
            dense_lines = ["v0 = 1"] + [f"v{i + 1} = (v{i} * {i + 3} + {i + 7}) % 97" for i in range(95)]
            (root / "script_no_fn.py").write_text("\n".join(dense_lines) + "\n", encoding="utf-8")
            branch_lines = ["x = 0"] + [f"if x == {i}:\n    x += 1" for i in range(18)]
            (root / "branch_no_fn.py").write_text("\n".join(branch_lines) + "\n", encoding="utf-8")

            def fake_empty_cli(cmd, **kwargs):
                for arg in cmd:
                    if str(arg).startswith("--report-json="):
                        rp = Path(str(arg).split("=", 1)[1])
                        rp.write_text(
                            json.dumps(
                                {
                                    "concernedFiles": [
                                        {"path": "script_no_fn.py", "complexity": {}, "maintainability": {}, "volume": {}},
                                        {"path": "branch_no_fn.py", "complexity": {}, "maintainability": {}, "volume": {}},
                                    ]
                                }
                            ),
                            encoding="utf-8",
                        )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch("subprocess.run", side_effect=fake_empty_cli):
                res_fnless = bridge.audit_ast_metrics_ratchet(
                    ["script_no_fn.py", "branch_no_fn.py"],
                    workdir=root,
                    baseline_revision="HEAD",
                    profile="C2_STANDARD",
                    binary="/usr/bin/ast-metrics",
                )
            self.assertFalse(res_fnless["passed"])
            rules = {(v["file"], v["metric"]) for v in res_fnless["violations"]}
            self.assertIn(("script_no_fn.py", "maintainability_index"), rules)
            self.assertIn(("branch_no_fn.py", "cyclomatic"), rules)

            # F8: Two classes in the same file with identically named methods do not collide
            _init_git_repo(root)
            two_cls = (
                "class Alpha:\n"
                + "\n".join(f"    {ln}" for ln in _make_spaghetti_python("run", 16).splitlines())
                + "\nclass Beta:\n"
                + "    def run(self, x: int) -> int:\n        return x + 1\n"
            )
            (root / "two_cls.py").write_text(two_cls, encoding="utf-8")
            base_rev = _git_commit_all(root, "two classes")
            # Worsen Beta.run to CCN=18 while keeping Alpha.run at CCN=17 -> Beta.run must fail as new violation, not exempted by Alpha.run
            two_cls_worse = (
                "class Alpha:\n"
                + "\n".join(f"    {ln}" for ln in _make_spaghetti_python("run", 16).splitlines())
                + "\nclass Beta:\n"
                + "\n".join(f"    {ln}" for ln in _make_spaghetti_python("run", 17).splitlines())
                + "\n"
            )
            (root / "two_cls.py").write_text(two_cls_worse, encoding="utf-8")
            res_cls = bridge.audit_ast_metrics_ratchet(
                ["two_cls.py"], workdir=root, baseline_revision=base_rev, profile="C2_STANDARD", binary=None
            )
            self.assertFalse(res_cls["passed"])
            self.assertEqual([v["symbol"] for v in res_cls["violations"]], ["Beta.run"])


class TestAstMetricsInstaller(unittest.TestCase):
    def _load_installer(self):
        install_path = REPO_ROOT / "install.py"
        spec = importlib.util.spec_from_file_location("installer_ast_metrics_test", install_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load {install_path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_m5_pinned_version_and_sha256_digests(self):
        mod = self._load_installer()
        self.assertEqual(mod.AST_METRICS_VERSION, "v0.44.0")
        expected_digests = {
            "Windows_x86_64.exe": "0e9abc1a24a4548a0ff8504951717243990da16816efc902fe6b96fe453cacdd",
            "Darwin_arm64": "ae7dcf246928c1995c584b920c2fbee4048455f44fa17701369fbdfdcb1adb72",
            "Darwin_x86_64": "bc7e5a46d1abc9cdba4034fdd309404f3905baba9cbd5ee1a249359bf2d327e6",
            "Linux_arm64": "e90b26be012daa743956e47094a87b2145e23a3004c1737f8d71d317c8e2e6d1",
            "Linux_x86_64": "b1f412033425385fd4496910882d51de4192686840bda379b63be95180e2e401",
        }
        self.assertEqual(mod.AST_METRICS_SHA256, expected_digests)

    def test_m5_ensure_ast_metrics_installed_valid_and_tampered_sha256(self):
        import hashlib

        mod = self._load_installer()
        valid_bytes = b"#!/bin/sh\necho ast-metrics v0.44.0\n"
        valid_sha = hashlib.sha256(valid_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home_ok"
            fake_home.mkdir(parents=True)
            with mock.patch.dict(mod.AST_METRICS_SHA256, {"Linux_x86_64": valid_sha}):
                res_ok = mod.ensure_ast_metrics_installed(
                    home_dir=fake_home,
                    attempt_install=True,
                    downloader=lambda _url: valid_bytes,
                    system_name="Linux",
                    machine_name="x86_64",
                )
            dest_ok = fake_home / ".local" / "bin" / "ast-metrics"
            self.assertTrue(res_ok["installed"], f"Expected installed=True, got {res_ok}")
            self.assertTrue(res_ok["sha256_verified"])
            self.assertTrue(dest_ok.is_file())
            self.assertEqual(dest_ok.read_bytes(), valid_bytes)

            # Negative case: tampered bytes against real pinned SHA-256
            fake_home_bad = Path(tmp) / "home_bad"
            fake_home_bad.mkdir(parents=True)
            res_bad = mod.ensure_ast_metrics_installed(
                home_dir=fake_home_bad,
                attempt_install=True,
                downloader=lambda _url: b"tampered-ast-metrics-binary",
                system_name="Windows",
                machine_name="AMD64",
            )
            dest_bad = fake_home_bad / ".local" / "bin" / "ast-metrics.exe"
            self.assertFalse(res_bad["installed"])
            self.assertFalse(res_bad["sha256_verified"])
            self.assertEqual(res_bad["error"], "sha256_mismatch")
            self.assertFalse(dest_bad.exists())

    def test_m5_skip_ast_metrics_deploys_bridge_without_download(self):
        mod = self._load_installer()
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home_skip"
            fake_home.mkdir(parents=True)
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
                summary = mod.run_install(
                    repo_root=REPO_ROOT,
                    home_dir=fake_home,
                    skip_prompt=True,
                    skip_skills=True,
                    skip_plugin=True,
                    skip_vault=True,
                    skip_rtk=True,
                    skip_chub=True,
                    skip_rea=True,
                    skip_ast_metrics=True,
                    install_laya=False,
                )
            self.assertTrue(summary.get("ast_metrics_bridge_installed"))
            self.assertFalse(summary.get("ast_metrics_installed"))
            deployed_bridge = fake_home / ".gemini" / "scripts" / "ast_metrics_bridge.py"
            ag_deployed_bridge = fake_home / ".gemini" / ".antigravity" / "scripts" / "ast_metrics_bridge.py"
            self.assertTrue(deployed_bridge.is_file())
            self.assertTrue(ag_deployed_bridge.is_file())
            self.assertEqual(deployed_bridge.read_bytes(), BRIDGE_PATH.read_bytes())
            self.assertEqual(ag_deployed_bridge.read_bytes(), BRIDGE_PATH.read_bytes())
            self.assertFalse((fake_home / ".local" / "bin" / "ast-metrics").exists())
            self.assertFalse((fake_home / ".local" / "bin" / "ast-metrics.exe").exists())

        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "install.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--skip-ast-metrics", proc.stdout)

    def test_f4_darwin_and_unsupported_platform_asset_mapping(self):
        mod = self._load_installer()
        self.assertEqual(mod._resolve_ast_metrics_asset("Darwin", "arm64"), ("Darwin_arm64", "ast-metrics"))
        self.assertEqual(mod._resolve_ast_metrics_asset("Darwin", "x86_64"), ("Darwin_x86_64", "ast-metrics"))
        self.assertEqual(mod._resolve_ast_metrics_asset("Windows", "arm64"), (None, "ast-metrics.exe"))
        self.assertEqual(mod._resolve_ast_metrics_asset("Plan9", "mips"), (None, "ast-metrics"))

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home_unsupported"
            fake_home.mkdir(parents=True)
            res = mod.ensure_ast_metrics_installed(
                home_dir=fake_home,
                attempt_install=True,
                system_name="Plan9",
                machine_name="mips",
            )
            self.assertFalse(res["installed"])
            self.assertEqual(res["error"], "unsupported_platform")


class TestAstMetricsOpusReviewerIntegration(unittest.TestCase):
    INVOKE_PATH = REPO_ROOT / ".antigravity" / "scripts" / "invoke_opus_reviewer.py"

    def _load_reviewer(self):
        spec = importlib.util.spec_from_file_location("invoke_opus_reviewer_ast_test", self.INVOKE_PATH)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load {self.INVOKE_PATH}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_opus_cli_ast_metrics_standalone_clean_and_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            base_rev = _git_commit_all(root, "initial")

            (root / "clean_mod.py").write_text(
                "def mul(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8"
            )
            proc_ok = subprocess.run(
                [
                    sys.executable,
                    str(self.INVOKE_PATH),
                    "--ast-metrics",
                    "--files",
                    "clean_mod.py",
                    "--workdir",
                    str(root),
                    "--baseline-revision",
                    base_rev,
                    "--json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            data_ok = json.loads(proc_ok.stdout)
            self.assertTrue(data_ok["passed"])

            (root / "bad_mod.py").write_text(
                _make_spaghetti_python("bad_fn", 18) + "\n" + _make_god_class_python("BadGodClass"),
                encoding="utf-8",
            )
            proc_bad = subprocess.run(
                [
                    sys.executable,
                    str(self.INVOKE_PATH),
                    "--ast-metrics",
                    "--files",
                    "bad_mod.py",
                    "--workdir",
                    str(root),
                    "--baseline-revision",
                    base_rev,
                    "--json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc_bad.returncode, 1, proc_bad.stdout + proc_bad.stderr)
            data_bad = json.loads(proc_bad.stdout)
            self.assertFalse(data_bad["passed"])
            metrics_hit = {v["metric"] for v in data_bad["violations"]}
            self.assertIn("cyclomatic", metrics_hit)
            self.assertIn("lcom4", metrics_hit)

    def test_opus_audit_diff_c2_c3_blocks_spaghetti_passes_clean_and_skips_c1_light(self):
        reviewer = self._load_reviewer()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "legacy.py").write_text(_make_spaghetti_python("legacy_fn", 21), encoding="utf-8")
            base_rev = _git_commit_all(root, "baseline legacy")

            plan_file = root / "plan.md"
            plan_file.write_text(
                f"---\ntitle: AST Test\nstatus: in-progress\nbaseline_revision: \"{base_rev}\"\n---\n"
                "## Execution Tasks\n- [x] **Task 1**: Update module\n  - Files: `src/mod.py`\n",
                encoding="utf-8",
            )
            ev_dir = root / "ev"
            ev_dir.mkdir()
            (ev_dir / "qa.txt").write_text(
                "RED phase failed\nGREEN phase passed\nNegative test passed\n", encoding="utf-8"
            )

            # 1) C2_STANDARD blocks new spaghetti function CCN = 19 > 15
            (root / "src").mkdir()
            spag_code = _make_spaghetti_python("spag_fn", 18)
            (root / "src" / "spag.py").write_text(spag_code, encoding="utf-8")
            diff_spag = (
                "diff --git a/src/spag.py b/src/spag.py\n"
                "--- /dev/null\n"
                "+++ b/src/spag.py\n"
                "@@ -0,0 +1,2 @@\n"
                + "\n".join(f"+{ln}" for ln in spag_code.splitlines())
                + "\ndiff --git a/tests/test_spag.py b/tests/test_spag.py\n"
                "--- /dev/null\n"
                "+++ b/tests/test_spag.py\n"
                "@@ -0,0 +1,3 @@\n"
                "+def test_spag_negative():\n"
                "+    assert spag_fn(-1) == 0\n"
            )
            v_c2_bad, _f_c2_bad, rep_c2_bad = reviewer.audit_diff(
                plan_path=plan_file,
                diff_path=None,
                evidence_dir=ev_dir,
                diff_content_override=diff_spag,
                workdir=root,
                initial_profile="C2_STANDARD",
            )
            self.assertEqual(v_c2_bad, "ASW REJECTED")
            self.assertIn("AST-Metrics", rep_c2_bad)

            # 2) C3_FRONTIER passes non-worsening edit to legacy.py (CCN 22 -> 20) + clean helper
            leg_edit = _make_spaghetti_python("legacy_fn", 19) + "\n" + _make_spaghetti_python("helper", 3)
            (root / "legacy.py").write_text(leg_edit, encoding="utf-8")
            diff_leg = (
                "diff --git a/legacy.py b/legacy.py\n"
                "--- a/legacy.py\n"
                "+++ b/legacy.py\n"
                "@@ -1,2 +1,4 @@\n"
                "+def helper(x: int) -> int:\n"
                "+    return x + 1\n"
                "diff --git a/tests/test_leg.py b/tests/test_leg.py\n"
                "--- /dev/null\n"
                "+++ b/tests/test_leg.py\n"
                "@@ -0,0 +1,3 @@\n"
                "+def test_leg_negative():\n"
                "+    assert helper(-1) == 0\n"
            )
            v_c3_ok, _f_c3_ok, rep_c3_ok = reviewer.audit_diff(
                plan_path=plan_file,
                diff_path=None,
                evidence_dir=ev_dir,
                diff_content_override=diff_leg,
                workdir=root,
                initial_profile="C3_FRONTIER",
            )
            self.assertEqual(v_c3_ok, "ASW APPROVED", rep_c3_ok)
            self.assertIn("AST-Metrics", rep_c3_ok)

            # 3) C1_LIGHT and C0_NANO skip ast-metrics per A3
            for light_prof in ("C1_LIGHT", "C0_NANO"):
                v_light, _f_light, _rep_light = reviewer.audit_diff(
                    plan_path=plan_file,
                    diff_path=None,
                    evidence_dir=ev_dir,
                    diff_content_override=diff_spag,
                    workdir=root,
                    initial_profile=light_prof,
                )
                self.assertEqual(v_light, "ASW APPROVED", f"{light_prof} must skip ast-metrics")

    def test_f4_cascade_escalation_and_non_head_baseline_revision(self):
        reviewer = self._load_reviewer()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "core").mkdir()
            # rev1: clean auth_spaghetti.py (CCN=1)
            (root / "core" / "auth_spaghetti.py").write_text("def verify(x: int) -> int:\n    return x\n", encoding="utf-8")
            rev1 = _git_commit_all(root, "rev1 clean")
            # rev2 (HEAD): already has spaghetti CCN=19 committed!
            spag_code = _make_spaghetti_python("verify", 18)
            (root / "core" / "auth_spaghetti.py").write_text(spag_code, encoding="utf-8")
            rev2 = _git_commit_all(root, "rev2 spaghetti committed")
            self.assertNotEqual(rev1, rev2)

            plan_file = root / "plan.md"
            plan_file.write_text(
                f"---\ntitle: Cascade + Baseline Test\nstatus: in-progress\nbaseline_revision: \"{rev2}\"\n---\n"
                "## Execution Tasks\n- [x] **Task 1**: Auth change\n  - Files: `core/auth_spaghetti.py`\n",
                encoding="utf-8",
            )
            ev_dir = root / "ev"
            ev_dir.mkdir()
            (ev_dir / "qa.txt").write_text("RED phase failed\nGREEN phase passed\nNegative test passed\n", encoding="utf-8")

            diff_auth = (
                "diff --git a/core/auth_spaghetti.py b/core/auth_spaghetti.py\n"
                "--- a/core/auth_spaghetti.py\n"
                "+++ b/core/auth_spaghetti.py\n"
                "@@ -1,2 +1,4 @@\n"
                + "\n".join(f"+{ln}" for ln in spag_code.splitlines())
                + "\ndiff --git a/tests/test_auth_spag.py b/tests/test_auth_spag.py\n"
                "--- /dev/null\n"
                "+++ b/tests/test_auth_spag.py\n"
                "@@ -0,0 +1,3 @@\n"
                "+def test_auth_spag_negative():\n"
                "+    assert verify(-1) == 0\n"
            )

            # A) C1_LIGHT cascades to C3_FRONTIER (auth path) -> AST-Metrics runs; compared against rev1 it REJECTS!
            verdict_casc, findings_casc, report_casc = reviewer.audit_diff(
                plan_path=plan_file,
                diff_path=None,
                evidence_dir=ev_dir,
                diff_content_override=diff_auth,
                workdir=root,
                initial_profile="C1_LIGHT",
                baseline_revision=rev1,
            )
            self.assertEqual(verdict_casc, "ASW REJECTED")
            self.assertIn("ESCALATED -> C3_FRONTIER", report_casc)
            self.assertIn("AST-Metrics", report_casc)
            self.assertTrue(any("AST_CCN_RATCHET" in f["message"] or "AST_CCN_MAX" in f["message"] for f in findings_casc))

            # B) Same file compared against HEAD (rev2 where CCN=19 already existed) -> exempted (ASW APPROVED)
            verdict_head, _findings_head, report_head = reviewer.audit_diff(
                plan_path=plan_file,
                diff_path=None,
                evidence_dir=ev_dir,
                diff_content_override=diff_auth,
                workdir=root,
                initial_profile="C1_LIGHT",
                baseline_revision=rev2,
            )
            self.assertEqual(verdict_head, "ASW APPROVED", report_head)


if __name__ == "__main__":
    unittest.main()
