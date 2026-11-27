# -*- coding: utf-8 -*-
"""Unit tests for 0.6.0 common fault-tolerance, stage-modules/2, and graded prompt rules."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))

from book_skill_common import json_bytes, read_json  # noqa: E402
from distill_skill import ADVISORY_CATEGORIES, BLOCKING_CATEGORIES  # noqa: E402
import production_common as common  # noqa: E402
import production_host_ops as ops  # noqa: E402

MODULES_V1 = ROOT / "skills/book-workflow/references/production-modules.json"
MODULES_V2 = ROOT / "skills/book-workflow/references/production-modules-v2.json"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class ErrorClassificationTests(unittest.TestCase):
    def test_version_bumped_to_0_6_0(self):
        self.assertEqual(common.VERSION, "0.6.0")

    def test_quota_classification_quotes_and_variants(self):
        quota_samples = [
            "You've hit your usage limit. Try again in 2h 30m.",
            "You\u2019ve hit your usage limit. Resets at 2026-11-26T15:00:00Z",
            "ERROR: quota exceeded for current billing period",
            "Account is out of quota",
            "Your credit balance is too low to access the API",
            "{\"error\": {\"code\": \"insufficient_quota\"}}",
            "Reached billing hard limit for organization",
            "Your plan resets at 2026-11-26T15:00:00Z",
            "Limit resets in 45 minutes",
            "Allocation reset on 2026-12-01",
        ]
        for msg in quota_samples:
            with self.subTest(msg=msg):
                self.assertEqual(common.classify_error(msg), "quota")
                self.assertEqual(common.classify_error("worker exited 1", msg), "quota")

    def test_error_priority_structural_over_quota_over_transient_over_worker(self):
        # Structural beats quota and transient.
        self.assertEqual(
            common.classify_error("input_too_large: quota exceeded and 429 overloaded"),
            "structural",
        )
        self.assertEqual(
            common.classify_error("worker exited 1", "maximum context length exceeded (resets in 10m)"),
            "structural",
        )
        # Quota beats transient (e.g. HTTP 429 with insufficient_quota / usage limit).
        self.assertEqual(
            common.classify_error("HTTP 429 rate limit", "You\u2019ve hit your usage limit"),
            "quota",
        )
        self.assertEqual(
            common.classify_error("429 too many requests: insufficient_quota"),
            "quota",
        )
        # Transient errors do NOT falsely match quota.
        for msg in (
            "HTTP 429 rate limit exceeded",
            "503 Service Unavailable - overloaded",
            "connection reset by peer",
            "ECONNRESET during stream",
            "Selected model is at capacity",
            "worker timed out waiting for response",
        ):
            with self.subTest(msg=msg):
                self.assertEqual(common.classify_error(msg), "transient")

        # Ordinary errors stay "worker".
        for msg in (
            "JSONDecodeError: unexpected token",
            "ValueError: invalid capability schema",
            "worker exited 2 with unknown failure",
        ):
            with self.subTest(msg=msg):
                self.assertEqual(common.classify_error(msg), "worker")

    def test_error_line_respects_priority(self):
        stderr = "\n".join([
            "starting worker",
            "ERROR: You\u2019ve hit your usage limit. Resets in 2h.",
            "HTTP 429 retry failed",
            "trailing noise",
        ])
        self.assertIn("usage limit", common.error_line(stderr))

        stderr_struct = "\n".join([
            "ERROR: context_length_exceeded for prompt",
            "You've hit your usage limit",
            "503 overloaded",
        ])
        self.assertIn("context_length_exceeded", common.error_line(stderr_struct))

        stderr_trans = "\n".join([
            "initializing",
            "connection reset by peer",
            "exiting with code 1",
        ])
        self.assertEqual(common.error_line(stderr_trans), "connection reset by peer")
        self.assertEqual(common.error_line("line1\nplain worker error\n"), "plain worker error")
        self.assertEqual(common.error_line(""), "")


class ParseResetTimeTests(unittest.TestCase):
    def test_relative_durations(self):
        base = 1700000000.0
        cases = [
            ("You've hit your usage limit. Try again in 2h 30m.", base + 2 * 3600 + 30 * 60),
            ("Resets in 2h30m", base + 2 * 3600 + 30 * 60),
            ("Try again in 45 minutes", base + 45 * 60),
            ("Available in 300 seconds", base + 300),
            ("Please retry after 120s", base + 120),
            ("Retry-After: 120", base + 120),
            ("Limit resets in 1d 2h 15m", base + 86400 + 7200 + 900),
            ("Wait for 1.5 hours before retrying", base + 5400),
            ("[2026-11-26T10:00:00Z] You\u2019ve hit your usage limit. Try again in 2h 30m.", base + 9000),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                parsed = common.parse_reset_time(text, now=base)
                self.assertIsNotNone(parsed)
                self.assertAlmostEqual(parsed, expected, places=3)

    def test_iso_timestamps(self):
        expected_utc = datetime(2026, 11, 26, 15, 0, 0, tzinfo=timezone.utc).timestamp()
        cases = [
            ("Resets at 2026-11-26T15:00:00Z", expected_utc),
            ("2026-11-26T15:00:00Z", expected_utc),
            ("Quota resets at 2026-11-26T23:00:00+08:00", expected_utc),
            ("2026-11-26T10:00:00-05:00", expected_utc),
            ("[2026-11-26T10:00:00Z] ERROR: quota exceeded, resets at 2026-11-26T15:00:00Z", expected_utc),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                parsed = common.parse_reset_time(text, now=1700000000.0)
                self.assertIsNotNone(parsed)
                self.assertAlmostEqual(parsed, expected, places=3)

    def test_unparseable_returns_none_without_raising(self):
        for bad in (
            "",
            "   ",
            None,
            12345,
            "plain error without timestamp",
            "failed in 3 attempts",
            "completed in 200ms",
            "invalid date 2026-99-99T99:99:99Z",
            "in 0 seconds",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(common.parse_reset_time(bad, now=1700000000.0))


class RunWorkerProcessGroupTests(unittest.TestCase):
    def test_run_worker_success(self):
        with tempfile.TemporaryDirectory(prefix="worker-ok-") as tmp:
            code, out, err, elapsed = common.run_worker(
                [sys.executable, "-c", "import sys; data = sys.stdin.read(); sys.stdout.write(data.upper())"],
                "hello",
                timeout=10,
                cwd=tmp,
                poll=2,
            )
            self.assertEqual(code, 0)
            self.assertEqual(out, "HELLO")
            self.assertEqual(err, "")
            self.assertGreaterEqual(elapsed, 0.0)

    def test_run_worker_timeout_kills_grandchild_process_group(self):
        with tempfile.TemporaryDirectory(prefix="worker-pg-") as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            # Parent spawns a grandchild that traps SIGTERM so we prove SIGKILL cleans up the whole group.
            grandchild_script = (
                "import signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(60)"
            )
            parent_script = (
                "import pathlib, subprocess, sys, time; "
                f"p = subprocess.Popen([sys.executable, '-c', {grandchild_script!r}]); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8'); "
                "time.sleep(60)"
            )
            with self.assertRaises(common.WorkerTimeout):
                common.run_worker(
                    [sys.executable, "-c", parent_script],
                    "",
                    timeout=0.6,
                    cwd=tmp,
                    poll=0.2,
                )
            self.assertTrue(pid_file.is_file(), "grandchild pid file should have been created before timeout")
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Allow brief OS reaping window after SIGKILL.
            deadline = time.monotonic() + 2.0
            while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(_pid_alive(grandchild_pid), f"orphan grandchild {grandchild_pid} still alive after timeout")


class AtomicJsonCompactTests(unittest.TestCase):
    def test_atomic_json_compact_vs_pretty(self):
        payload = {
            "zeta": [{"id": f"u{i:04}", "text": "中文内容与合成测试数据", "tags": ["a", "b", "c"]} for i in range(40)],
            "alpha": {"nested": {"flag": True, "count": 42}},
        }
        with tempfile.TemporaryDirectory(prefix="atomic-compact-") as tmp:
            pretty_path = Path(tmp) / "pretty.json"
            compact_path = Path(tmp) / "compact.json"
            common.atomic_json(pretty_path, payload)
            common.atomic_json(compact_path, payload, compact=True)

            # Default compact=False remains byte-identical to json_bytes.
            self.assertEqual(pretty_path.read_bytes(), json_bytes(payload))

            compact_raw = compact_path.read_text(encoding="utf-8")
            self.assertEqual(read_json(compact_path), payload)
            self.assertIn("中文内容与合成测试数据", compact_raw)
            self.assertNotIn("\n", compact_raw)
            self.assertNotIn(": ", compact_raw)
            self.assertLess(compact_path.stat().st_size, pretty_path.stat().st_size * 0.75)
            # Keys must be sorted.
            self.assertLess(compact_raw.index('"alpha"'), compact_raw.index('"zeta"'))


class ProductionModulesV2Tests(unittest.TestCase):
    def test_v1_modules_remained_frozen(self):
        v1 = read_json(MODULES_V1)
        self.assertEqual(v1["schema_version"], "stage-modules/1")
        self.assertEqual(v1["version"], "0.5.2-modules-1")

    def test_v2_modules_complete_structure_and_contracts(self):
        v1 = read_json(MODULES_V1)
        v2 = read_json(MODULES_V2)

        self.assertEqual(v2["schema_version"], "stage-modules/2")
        self.assertEqual(v2["version"], "0.6.0-modules-1")
        self.assertEqual(
            v2["features"],
            {
                "audit": True,
                "ledger": True,
                "two_stage_synthesize": True,
                "two_track_review": True,
                "graded_review": True,
                "incremental_review": True,
                "lint_gate": True,
            },
        )
        self.assertEqual(
            v2["genre_chunk_defaults"],
            {
                "argument": 10000,
                "science": 10000,
                "poetry": 10000,
                "narrative": 15000,
                "serial": 100000,
            },
        )
        self.assertEqual(v2["genre_chunk_defaults"]["serial"], 100000)

        # Profiles, genres, person_voices, profile_genres preserved completely.
        for key in ("profiles", "genres", "person_voices", "profile_genres"):
            self.assertEqual(v2[key], v1[key])
        self.assertEqual(set(v2["genres"]), {"argument", "narrative", "serial", "poetry", "science"})

        expected_versions = {
            "read": "read/3",
            "merge": "merge/2",
            "audit-part": "audit/1",
            "synthesize-plan": "synthesize-plan/1",
            "synthesize": "synthesize/3",
            "review": "review/3",
            "review-part": "review-part/2",
            "review-target": "review-target/1",
            "review-coverage": "review-coverage/1",
            "audit": "audit-aggregate/1",
            "ledger": "ledger/1",
            "build": "build/2",
        }
        modules = v2["modules"]
        self.assertEqual(len(modules), 12)
        self.assertEqual(set(modules), set(expected_versions))

        contract_keys = {
            "inputs",
            "outputs",
            "source_range",
            "depends_on",
            "executor",
            "tools",
            "budget",
            "failure_return",
        }
        script_modules = {"audit", "ledger", "build"}
        for name, expected_ver in expected_versions.items():
            with self.subTest(module=name):
                mod = modules[name]
                self.assertEqual(mod["version"], expected_ver)
                self.assertIn(mod["mainline"], {"distill", "orchestrate"})
                self.assertEqual(set(mod["contract"]), contract_keys)
                self.assertIsInstance(mod["examples"], list)
                self.assertIsInstance(mod["failure_handling"], list)
                if name in script_modules:
                    self.assertIsNone(mod["instruction"])
                else:
                    self.assertIsInstance(mod["instruction"], str)
                    self.assertTrue(mod["instruction"].strip())
                    self.assertGreaterEqual(len(mod["examples"]), 1)
                    for ex in mod["examples"]:
                        self.assertEqual(set(ex), {"situation", "good", "bad", "why"})
                        self.assertTrue(all(isinstance(ex[k], str) and ex[k].strip() for k in ex))

        # Key 0.6.0 semantic clauses present in instructions.
        self.assertIn("chapter_coverage", modules["read"]["instruction"])
        self.assertIn("merge-pre-", modules["merge"]["instruction"])
        self.assertIn("primary_evidence", modules["synthesize-plan"]["instruction"])
        self.assertIn("primary_evidence", modules["synthesize"]["instruction"])
        self.assertIn("quotes", modules["synthesize"]["instruction"])
        for rev_name in ("review", "review-part", "review-target", "review-coverage"):
            instr = modules[rev_name]["instruction"]
            for cat in BLOCKING_CATEGORIES + ADVISORY_CATEGORIES:
                self.assertIn(cat, instr, f"{rev_name} missing category {cat}")
        self.assertIn("decisions", modules["review-coverage"]["instruction"])


class HostOpsGradedPromptTests(unittest.TestCase):
    def test_format_prompt_graded_review_rules_for_v2_contracts(self):
        for stage, contract in (
            ("review-target", "review-target/1"),
            ("review-coverage", "review-coverage/1"),
            ("review", "review/3"),
            ("review-part", "review-part/2"),
        ):
            with self.subTest(stage=stage, contract=contract):
                packet = {
                    "task_id": f"{stage}-001",
                    "stage": stage,
                    "output_contract": contract,
                    "attempt": 1,
                    "instruction": "执行 0.6.0 分级复核。",
                    "product": {"id": "demo", "title": "Demo"},
                    "decision_ids": ["cap-a"],
                    "assigned": ["cap-a"],
                }
                prompt = ops.format_prompt(packet, include_schema=True)
                self.assertIn("blocking_issues", prompt)
                self.assertIn("advisory_notes", prompt)
                self.assertIn("category", prompt)
                self.assertIn("severity", prompt)
                for cat in BLOCKING_CATEGORIES:
                    self.assertIn(cat, prompt)
                for cat in ADVISORY_CATEGORIES:
                    self.assertIn(cat, prompt)

    def test_format_prompt_preserves_v1_rules_for_legacy_review(self):
        packet = {
            "task_id": "review-001",
            "stage": "review",
            "output_contract": "review/2",
            "attempt": 1,
            "instruction": "执行 0.5.2 复核。",
            "product": {"id": "demo", "title": "Demo"},
            "decision_ids": ["cap-a"],
        }
        prompt = ops.format_prompt(packet, include_schema=False)
        self.assertIn("issues 只登记实质性错误", prompt)
        self.assertNotIn("blocking_issues", prompt)
        self.assertNotIn("wording-polish", prompt)

    def test_format_prompt_renders_primary_context(self):
        packet = {
            "task_id": "synthesize-detail",
            "stage": "synthesize-detail",
            "output_contract": "distilled-capability/2",
            "attempt": 1,
            "instruction": "基于骨架与回源原文生成细化能力。",
            "product": {"id": "demo", "title": "Demo", "profiles": ["knowledge"]},
            "plan": {"schema_version": "synthesize-plan/1", "core": "合成核心"},
            "primary_context": {
                "s001-u0001": "回源原文第一段：仅在资源可逆时允许小步试错。",
                "s001-u0005": "回源原文第二段：不可逆投入须先取得外部证据。",
            },
        }
        prompt = ops.format_prompt(packet, include_schema=False)
        self.assertIn("## plan", prompt)
        self.assertIn("## primary_context", prompt)
        self.assertIn("### 原文单元 s001-u0001\n<<<材料正文开始>>>", prompt)
        self.assertIn("仅在资源可逆时允许小步试错。", prompt)


if __name__ == "__main__":
    unittest.main()
