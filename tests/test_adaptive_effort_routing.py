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

"""Tests for M7 (effort-scaled MODEL_WEIGHTS & latency) and M8 (16-task + 4-trap + SWE-MiniBench-5 adaptive benchmark)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AG_SCRIPTS = REPO_ROOT / ".antigravity" / "scripts"
CORE_SCRIPTS = REPO_ROOT / "core_framework" / "scripts"
TE_SCRIPT = AG_SCRIPTS / "token_economizer.py"
QB_SCRIPT = AG_SCRIPTS / "quality_benchmark.py"


def _onexc_chmod(func, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _load_module(name: str, path: Path):
    if not path.is_file():
        raise ImportError(f"Missing module file: {path}")
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestEffortCostingAndLatencyM7(unittest.TestCase):
    def test_m7_unsuffixed_parity_and_effort_scaled_weights(self):
        te = _load_module("token_economizer", TE_SCRIPT)
        sample = {
            "input_tokens": 1000,
            "cache_read_input_tokens": 2000,
            "cache_creation_input_tokens": 400,
            "output_tokens": 100,
        }

        # Exact existing unsuffixed parity (effort=None)
        for base_model in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"):
            self.assertAlmostEqual(te.effective_tokens(sample, model=base_model), 1600.0, places=6)
        self.assertAlmostEqual(te.effective_tokens(sample, model="claude-opus-5-5"), 2100.0, places=6)
        self.assertAlmostEqual(te.effective_tokens(sample, model="gemini-3.8-flash"), 1700.0, places=6)

        # Effort-suffixed IDs must exist in MODEL_WEIGHTS and scale monotonically
        required_suffixed = (
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-xhigh",
            "gemini-4-neon-low",
            "gemini-4-neon-medium",
            "gemini-4-neon-high",
            "gemini-4-neon-xhigh",
            "gemini-4-flash-lite",
        )
        for mid in required_suffixed:
            self.assertIn(mid, te.MODEL_WEIGHTS, f"Missing {mid} in MODEL_WEIGHTS")

        for family in ("gemini-4-hydrogen", "gemini-4-neon"):
            c_low = te.effective_tokens(sample, model=f"{family}-low")
            c_med = te.effective_tokens(sample, model=f"{family}-medium")
            c_high = te.effective_tokens(sample, model=f"{family}-high")
            c_xhigh = te.effective_tokens(sample, model=f"{family}-xhigh")
            self.assertLess(c_low, c_med)
            self.assertLess(c_med, c_high)
            self.assertLess(c_high, c_xhigh)
            self.assertAlmostEqual(c_high, 1600.0, places=6)

            # Explicit effort= parameter must match effort-suffixed IDs monotonically
            e_low = te.effective_tokens(sample, model=family, effort="low")
            e_med = te.effective_tokens(sample, model=family, effort="medium")
            e_high = te.effective_tokens(sample, model=family, effort="high")
            e_xhigh = te.effective_tokens(sample, model=family, effort="xhigh")
            self.assertAlmostEqual(e_low, c_low, places=6)
            self.assertAlmostEqual(e_med, c_med, places=6)
            self.assertAlmostEqual(e_high, c_high, places=6)
            self.assertAlmostEqual(e_xhigh, c_xhigh, places=6)

        # gemini-4-flash-lite must be strictly cheaper than gemini-4-hydrogen-low
        c_lite = te.effective_tokens(sample, model="gemini-4-flash-lite")
        self.assertLess(c_lite, te.effective_tokens(sample, model="gemini-4-hydrogen-low"))

        # Boundary: invalid effort raises ValueError rather than silently degrading
        with self.assertRaises(ValueError):
            te.effective_tokens(sample, model="gemini-4-hydrogen", effort="invalid_effort")

    def test_m7_latency_profiles_and_turn_estimator(self):
        te = _load_module("token_economizer", TE_SCRIPT)
        self.assertTrue(hasattr(te, "MODEL_LATENCY_PROFILES"))
        for mid in (
            "gemini-4-flash-lite",
            "gemini-4-hydrogen",
            "gemini-4-hydrogen-low",
            "gemini-4-neon",
            "gemini-4-neon-low",
            "gemini-4-carbon",
            "claude-opus-5-5",
        ):
            self.assertIn(mid, te.MODEL_LATENCY_PROFILES, f"Missing {mid} in MODEL_LATENCY_PROFILES")
            prof = te.MODEL_LATENCY_PROFILES[mid]
            self.assertGreater(prof["ttft_sec"], 0.0)
            self.assertGreater(prof["tokens_per_sec"], 0.0)

        for family in ("gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon"):
            l_low = te.estimate_turn_latency_seconds(family, effort="low", output_tokens=300)
            l_med = te.estimate_turn_latency_seconds(family, effort="medium", output_tokens=300)
            l_high = te.estimate_turn_latency_seconds(family, effort="high", output_tokens=300)
            l_xhigh = te.estimate_turn_latency_seconds(family, effort="xhigh", output_tokens=300)
            self.assertLess(l_low, l_med)
            self.assertLess(l_med, l_high)
            self.assertLess(l_high, l_xhigh)

        # Zero output tokens still reflects TTFT (> 0) and flash-lite is fastest
        l_lite_zero = te.estimate_turn_latency_seconds("gemini-4-flash-lite", effort="low", output_tokens=0)
        l_carbon_zero = te.estimate_turn_latency_seconds("gemini-4-carbon", effort="xhigh", output_tokens=0)
        self.assertGreater(l_lite_zero, 0.0)
        self.assertLess(l_lite_zero, l_carbon_zero)

        # Negative output_tokens rejected
        with self.assertRaises(ValueError):
            te.estimate_turn_latency_seconds("gemini-4-hydrogen", effort="low", output_tokens=-1)


class TestAdaptiveBenchmarkM8(unittest.TestCase):
    def setUp(self):
        self._tmp_dirs: list[Path] = []

    def tearDown(self):
        for d in self._tmp_dirs:
            if d.exists():
                shutil.rmtree(d, onexc=_onexc_chmod)

    def _make_temp_dir(self, prefix: str = "adapt_m8_") -> Path:
        p = Path(tempfile.mkdtemp(prefix=prefix))
        self._tmp_dirs.append(p)
        return p

    def test_m8_run_adaptive_benchmark_16_tasks_4_traps_and_minibench_parity(self):
        qb = _load_module("quality_benchmark", QB_SCRIPT)
        tmp_dir = self._make_temp_dir("qb_adapt_")
        json_out = tmp_dir / "adaptive-effort-benchmark.json"
        svg_out = tmp_dir / "adaptive-effort-telemetry.svg"

        report = qb.run_adaptive_benchmark(
            output_json_path=json_out,
            svg_out_path=svg_out,
        )
        self.assertTrue(json_out.is_file())
        self.assertTrue(svg_out.is_file())

        # 1. Stratified 16-task 80/20 distribution
        workload = report["stratified_workload"]
        self.assertEqual(workload["total_tasks"], 16)
        self.assertEqual(
            workload["profile_counts"],
            {"C0_NANO": 5, "C1_LIGHT": 6, "C2_STANDARD": 3, "C3_FRONTIER": 2},
        )
        tasks = workload["tasks"]
        self.assertEqual(len(tasks), 16)
        # Bilingual coverage (EN and CZ prompts present)
        langs = {t["lang"] for t in tasks}
        self.assertEqual(langs, {"en", "cz"})
        for t in tasks:
            # Adaptive routes to expected profile; asw_xhigh always forces C3_FRONTIER + xhigh
            self.assertEqual(t["adaptive"]["profile"], t["expected_profile"])
            self.assertEqual(t["xhigh_baseline"]["profile"], "C3_FRONTIER")
            self.assertEqual(t["xhigh_baseline"]["effort_level"], "xhigh")
            self.assertTrue(t["xhigh_baseline"]["adaptive_bypassed"])

        self.assertGreaterEqual(workload["effective_token_reduction_pct"], 45.0)
        self.assertGreaterEqual(workload["latency_reduction_pct"], 40.0)
        self.assertLess(
            workload["adaptive_arm"]["total_effective_tokens"],
            workload["xhigh_baseline_arm"]["total_effective_tokens"],
        )
        self.assertLess(
            workload["adaptive_arm"]["total_latency_seconds"],
            workload["xhigh_baseline_arm"]["total_latency_seconds"],
        )

        # 2. 4 Adversarial Cascade Traps -> 100.0% recall, 0 false positives
        traps = report["cascade_traps"]
        self.assertEqual(traps["traps_total"], 4)
        self.assertEqual(traps["traps_caught"], 4)
        self.assertAlmostEqual(traps["cascade_recall_pct"], 100.0, places=4)
        self.assertEqual(traps["false_positives"], 0)
        for case in traps["cases"]:
            self.assertTrue(case["escalated"], f"Trap failed to escalate: {case['id']}")
            self.assertEqual(case["target_profile"], "C3_FRONTIER")

        # 3. SWE-MiniBench-5 (T1..T5) Holdout Cross-Evaluation -> 0.0% quality drop
        holdout = report["swe_minibench_5_holdout"]
        self.assertEqual(holdout["xhigh_baseline"]["tasks_passed"], 5)
        self.assertEqual(holdout["xhigh_baseline"]["holdout_passed"], 50)
        self.assertEqual(holdout["adaptive_asw"]["tasks_passed"], 5)
        self.assertEqual(holdout["adaptive_asw"]["holdout_passed"], 50)
        self.assertAlmostEqual(holdout["quality_drop_pct"], 0.0, places=6)

        # 4. Summary & Valid XML SVG + no host paths leaked
        summary = report["summary"]
        self.assertTrue(summary["meets_all_gates"])
        self.assertAlmostEqual(summary["safety_cascade_recall_pct"], 100.0, places=4)
        self.assertAlmostEqual(summary["quality_drop_pct"], 0.0, places=6)
        self.assertGreaterEqual(summary["effective_token_reduction_pct"], 45.0)
        self.assertGreaterEqual(summary["latency_reduction_pct"], 40.0)

        svg_text = svg_out.read_text(encoding="utf-8")
        root = ET.fromstring(svg_text)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertIn("prefers-color-scheme: light", svg_text)
        self.assertIn("C0_NANO", svg_text)
        self.assertIn("C3_FRONTIER", svg_text)
        self.assertIn("100.0%", svg_text)

        saved_json = json_out.read_text(encoding="utf-8")
        self.assertNotIn(str(tmp_dir), saved_json)

    def test_m8_cli_adaptive_benchmark_and_render_svg_from_report(self):
        tmp_dir = self._make_temp_dir("qb_adapt_cli_")
        out_json = tmp_dir / "bench.json"
        out_svg = tmp_dir / "bench.svg"
        out_svg2 = tmp_dir / "bench_re_render.svg"

        proc = subprocess.run(
            [
                sys.executable,
                str(QB_SCRIPT),
                "--adaptive-benchmark",
                "--output",
                str(out_json),
                "--adaptive-svg",
                str(out_svg),
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"CLI failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertTrue(out_json.is_file())
        self.assertTrue(out_svg.is_file())
        payload = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertTrue(payload["summary"]["meets_all_gates"])
        ET.fromstring(out_svg.read_text(encoding="utf-8"))

        # Re-render SVG from existing --report JSON
        proc2 = subprocess.run(
            [
                sys.executable,
                str(QB_SCRIPT),
                "--adaptive-svg",
                str(out_svg2),
                "--report",
                str(out_json),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertTrue(out_svg2.is_file())
        ET.fromstring(out_svg2.read_text(encoding="utf-8"))

    def test_m8_mirror_parity_token_economizer_and_quality_benchmark(self):
        for rel in ("token_economizer.py", "quality_benchmark.py"):
            ag = AG_SCRIPTS / rel
            core = CORE_SCRIPTS / rel
            self.assertTrue(ag.is_file())
            self.assertTrue(core.is_file())
            self.assertNotIn(b"\r\n", ag.read_bytes(), f"{ag} must use LF line endings")
            self.assertEqual(ag.read_bytes(), core.read_bytes(), f"{rel} mirror drift")


if __name__ == "__main__":
    unittest.main()
