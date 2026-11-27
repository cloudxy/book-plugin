# -*- coding: utf-8 -*-
"""L3 评测覆盖预检（eval_preflight.py）合同测试。

使用临时目录合成最小合法 book-skill/2 包，零外部依赖地验证 15 组、保留组、
author_targets 正/变覆盖、未知 target、批量缺口收集与 diagnostic 模式边界。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
PREFLIGHT_CLI = ROOT / "bridge" / "eval_preflight.py"
FIXTURE_V2 = ROOT / "tests/fixtures/persona-book"
FIXTURE_V1 = ROOT / "tests/fixtures/thinking-book"
SOURCE = ROOT / "tests/fixtures/thinking-source.md"

sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tests"))

from book_skill_common import AUTHOR_DIMENSIONS, DIMENSIONS  # noqa: E402
from build_book_skill import build_candidate  # noqa: E402
from eval_preflight import preflight  # noqa: E402
from support.contracts import approve_source  # noqa: E402


class EvalPreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-eval-preflight-test-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.book = self.ws / "books/persona-book"
        shutil.copytree(FIXTURE_V2, self.book)
        approve_source(
            self.book,
            SOURCE,
            reviewer="synthetic-preflight-reviewer",
            rationale="SIMULATED CONTRACT ORACLE, NOT REAL SOURCE REVIEW",
        )
        self.candidate = build_candidate(self.book, SOURCE, self.ws)

    def _full_suite_data(self):
        targets = ["H-conditions", "P-assess", "S-conditions"]
        cases = [
            {
                "id": f"C{i:02}",
                "group": f"C{i:02}",
                "prompt": f"synthetic fixture user input {i}",
                "rubric": ["Synthetic oracle, not real task or score"],
                "held_out": f"C{i:02}" in {"C02", "C03", "C05", "C13", "C14"},
                "expected_dimensions": list(DIMENSIONS + AUTHOR_DIMENSIONS),
                "author_targets": list(targets),
                "author_condition": "normal" if i % 2 else "changed",
            }
            for i in range(1, 16)
        ]
        return {"schema_version": "book-eval/2", "cases": cases}

    def _write_suite(self, data, name="suite.yaml"):
        path = self.ws / name
        path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return path

    def _run_cli(self, candidate, suite_path, mode=None):
        cmd = [sys.executable, "-B", str(PREFLIGHT_CLI),
               "--candidate", str(candidate), "--suite", str(suite_path)]
        if mode is not None:
            cmd.extend(["--mode", mode])
        return subprocess.run(cmd, text=True, capture_output=True)

    def test_complete_v2_suite_passes_preflight_and_cli(self):
        suite_path = self._write_suite(self._full_suite_data())
        report = preflight(self.candidate, suite_path, mode="acceptance")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["schema_version"], "book-skill/2")
        self.assertEqual(report["rules_version"], "book-eval/2")
        self.assertEqual(report["mode"], "acceptance")
        self.assertEqual(report["planned_cases"], 15)
        self.assertEqual(report["missing_groups"], [])
        self.assertEqual(report["missing_held_out"], [])
        self.assertEqual(report["unknown_targets"], [])
        self.assertEqual(report["missing_target_coverage"], {})
        self.assertEqual(report["errors"], [])

        proc = self._run_cli(self.candidate, suite_path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cli_report = json.loads(proc.stdout)
        self.assertEqual(cli_report, report)

    def test_missing_one_group_fails_with_exact_group_name(self):
        data = self._full_suite_data()
        data["cases"] = [c for c in data["cases"] if c["group"] != "C15"]
        suite_path = self._write_suite(data)

        report = preflight(self.candidate, suite_path, mode="acceptance")
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing_groups"], ["C15"])
        self.assertEqual(report["missing_held_out"], [])
        self.assertEqual(report["unknown_targets"], [])
        self.assertEqual(report["missing_target_coverage"], {})
        self.assertEqual(report["errors"], [])

        proc = self._run_cli(self.candidate, suite_path)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["missing_groups"], ["C15"])

    def test_missing_one_held_out_group_fails_with_exact_group(self):
        data = self._full_suite_data()
        for case in data["cases"]:
            if case["group"] == "C05":
                case["held_out"] = False
        suite_path = self._write_suite(data)

        report = preflight(self.candidate, suite_path, mode="acceptance")
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing_groups"], [])
        self.assertEqual(report["missing_held_out"], ["C05"])
        self.assertEqual(report["unknown_targets"], [])
        self.assertEqual(report["missing_target_coverage"], {})

        proc = self._run_cli(self.candidate, suite_path)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["missing_held_out"], ["C05"])

    def test_target_with_normal_only_fails_and_reports_missing_changed(self):
        data = self._full_suite_data()
        for case in data["cases"]:
            if case["author_condition"] == "changed":
                case["author_targets"] = [t for t in case["author_targets"] if t != "S-conditions"]
        suite_path = self._write_suite(data)

        report = preflight(self.candidate, suite_path, mode="acceptance")
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing_target_coverage"], {"S-conditions": ["changed"]})
        self.assertEqual(report["missing_groups"], [])
        self.assertEqual(report["missing_held_out"], [])
        self.assertEqual(report["unknown_targets"], [])

        proc = self._run_cli(self.candidate, suite_path)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["missing_target_coverage"], {"S-conditions": ["changed"]})

    def test_unknown_author_target_fails(self):
        data = self._full_suite_data()
        data["cases"][0]["author_targets"].append("Z-nonexistent")
        suite_path = self._write_suite(data)

        report = preflight(self.candidate, suite_path, mode="acceptance")
        self.assertFalse(report["ok"])
        self.assertEqual(report["unknown_targets"], ["Z-nonexistent"])

        proc = self._run_cli(self.candidate, suite_path)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["unknown_targets"], ["Z-nonexistent"])

    def test_collects_all_gaps_in_single_pass(self):
        data = self._full_suite_data()
        # Drop C14 (removes both a group and a required held_out group)
        data["cases"] = [c for c in data["cases"] if c["group"] != "C14"]
        # Add unknown target and remove P-assess from all changed cases
        data["cases"][0]["author_targets"].append("X-bogus")
        for case in data["cases"]:
            if case["author_condition"] == "changed":
                case["author_targets"] = [t for t in case["author_targets"] if t != "P-assess"]
        suite_path = self._write_suite(data)

        report = preflight(self.candidate, suite_path, mode="acceptance")
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing_groups"], ["C14"])
        self.assertEqual(report["missing_held_out"], ["C14"])
        self.assertEqual(report["unknown_targets"], ["X-bogus"])
        self.assertEqual(report["missing_target_coverage"], {"P-assess": ["changed"]})

    def test_diagnostic_mode_allows_incomplete_suite_but_checks_structure_and_targets(self):
        partial = {
            "schema_version": "book-eval/2",
            "cases": [
                {
                    "id": "C01",
                    "group": "C01",
                    "prompt": "diagnostic prompt",
                    "rubric": ["Synthetic rubric"],
                    "held_out": False,
                    "author_targets": ["H-conditions"],
                    "author_condition": "normal",
                }
            ],
        }
        suite_path = self._write_suite(partial, name="diag-ok.yaml")
        report = preflight(self.candidate, suite_path, mode="diagnostic")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["planned_cases"], 1)
        self.assertEqual(report["missing_groups"], [])
        self.assertEqual(report["missing_held_out"], [])
        self.assertEqual(report["missing_target_coverage"], {})
        self.assertEqual(report["unknown_targets"], [])

        proc = self._run_cli(self.candidate, suite_path, mode="diagnostic")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # Diagnostic mode still rejects unknown author_targets
        bad_target = copy.deepcopy(partial)
        bad_target["cases"][0]["author_targets"].append("U-unknown")
        bad_target_path = self._write_suite(bad_target, name="diag-bad-target.yaml")
        bad_report = preflight(self.candidate, bad_target_path, mode="diagnostic")
        self.assertFalse(bad_report["ok"])
        self.assertEqual(bad_report["unknown_targets"], ["U-unknown"])
        self.assertEqual(self._run_cli(self.candidate, bad_target_path, mode="diagnostic").returncode, 1)

        # Diagnostic mode still rejects contract/schema mismatches
        bad_schema = copy.deepcopy(partial)
        bad_schema["schema_version"] = "book-eval/1"
        bad_schema_path = self._write_suite(bad_schema, name="diag-bad-schema.yaml")
        schema_report = preflight(self.candidate, bad_schema_path, mode="diagnostic")
        self.assertFalse(schema_report["ok"])
        self.assertTrue(schema_report["errors"])
        self.assertEqual(self._run_cli(self.candidate, bad_schema_path, mode="diagnostic").returncode, 1)

    def test_v1_package_preflight_checks_groups_and_held_out(self):
        v1_ws = self.ws / "v1"
        v1_book = v1_ws / "books/thinking-book"
        shutil.copytree(FIXTURE_V1, v1_book)
        approve_source(
            v1_book,
            SOURCE,
            reviewer="synthetic-v1-reviewer",
            rationale="SIMULATED V1 CONTRACT ORACLE",
        )
        v1_candidate = build_candidate(v1_book, SOURCE, v1_ws)
        v1_suite = {
            "schema_version": "book-eval/1",
            "cases": [
                {
                    "id": f"C{i:02}",
                    "group": f"C{i:02}",
                    "prompt": f"v1 prompt {i}",
                    "rubric": ["Synthetic rubric"],
                    "held_out": f"C{i:02}" in {"C02", "C03", "C05", "C13", "C14"},
                }
                for i in range(1, 16)
            ],
        }
        suite_path = self._write_suite(v1_suite, name="v1-suite.yaml")
        report = preflight(v1_candidate, suite_path, mode="acceptance")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["schema_version"], "book-skill/1")
        self.assertEqual(report["rules_version"], "book-eval/1")
        self.assertEqual(report["unknown_targets"], [])
        self.assertEqual(report["missing_target_coverage"], {})


if __name__ == "__main__":
    unittest.main()
