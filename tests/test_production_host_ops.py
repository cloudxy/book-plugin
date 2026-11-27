# -*- coding: utf-8 -*-
"""Synthetic unit and integration contracts for bridge/production_host_ops.py."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tests"))

from book_skill_common import ContractError, read_json  # noqa: E402
from production_common import atomic_json  # noqa: E402
import production as p  # noqa: E402
import production_host_ops as ops  # noqa: E402
import worker_schema as ws  # noqa: E402
from support.production import executor, model, result  # noqa: E402

SOURCE = (
    "Synthetic source chapter: separate observation from explanation before acting.\n"
    "Reversible small experiments reduce uncertainty without irreversible commitment.\n"
) * 6


class ReflowAndReadingPlanTests(unittest.TestCase):
    def test_reflow_preserves_short_lines_and_all_non_newline_chars(self):
        short = "第一句。第二句！第三句？"
        self.assertEqual(ops.reflow(short, width=100), short)

        long_cn = "这是第一句合成文本。这是第二句合成文本！这是第三句合成文本？这是第四句合成文本。"
        wrapped = ops.reflow(long_cn, width=20)
        lines = wrapped.split("\n")
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(len(line) <= 20 for line in lines))
        self.assertEqual(wrapped.replace("\n", ""), long_cn.replace("\n", ""))

    def test_reflow_never_breaks_closing_quotes(self):
        raw = (
            "他说：「第一句带句号。」接着又说：『第二句带问号？』"
            "旁白补充：“第三句带叹号！”注记：《第四句书名号。》（第五句括号。）结尾。"
        )
        wrapped = ops.reflow(raw, width=16)
        lines = wrapped.split("\n")
        self.assertGreater(len(lines), 2)
        self.assertEqual(wrapped.replace("\n", ""), raw.replace("\n", ""))
        for line in lines:
            self.assertFalse(line[0] in "」』”》）", f"closing quote orphaned at start of line: {line!r}")
        for pair in ("。」", "？』", "！”", "。》", "。）"):
            self.assertIn(pair, wrapped)

    def test_reflow_english_sentences_and_decimals(self):
        raw = 'Version 0.6.0 shipped. Check ops.py carefully! "Is it safe?" Yes, very safe.'
        wrapped = ops.reflow(raw, width=30)
        lines = wrapped.split("\n")
        self.assertGreater(len(lines), 1)
        self.assertEqual(wrapped.replace("\n", ""), raw.replace("\n", ""))
        self.assertIn("0.6.0", wrapped)
        self.assertIn("ops.py", wrapped)
        self.assertIn('"Is it safe?"', wrapped)

    def test_reflow_fallbacks_and_invalid_width(self):
        clauses = "第一子句，第二子句，第三子句；第四子句：第五子句。"
        wrapped = ops.reflow(clauses, width=10)
        self.assertEqual(wrapped.replace("\n", ""), clauses.replace("\n", ""))
        self.assertTrue(all(len(line) <= 10 for line in wrapped.split("\n")))

        unpunctuated = "「" + "甲" * 25 + "。」"
        hard = ops.reflow(unpunctuated, width=10)
        self.assertEqual(hard.replace("\n", ""), unpunctuated.replace("\n", ""))
        self.assertIn("。」", hard)
        for line in hard.split("\n"):
            self.assertFalse(line[0] in "」』”》）", f"closing quote orphaned: {line!r}")

        with self.assertRaises(ContractError):
            ops.reflow("abc", width=0)

    def test_reading_plan_text_path_sections_and_chunks(self):
        doc = "\n".join([
            "# 任务包",
            "## 任务指令 instruction",
            "按要求处理材料。",
            "## 材料 source_unit 正文",
            "<<<材料正文开始>>>",
            "## 原文内部标题不应计入提示节索引",
            "A" * 18,
            "B" * 18,
            "<<<材料正文结束>>>",
            "## 输出要求",
            "C" * 30,
        ])
        plan = ops.reading_plan(doc, limit=25)
        self.assertEqual(plan["lines"], 11)
        self.assertEqual(plan["chars"], len(doc))
        self.assertEqual(plan["maxlen"], 30)
        self.assertEqual(
            plan["sections"],
            [
                {"heading": "任务指令 instruction", "line": 2},
                {"heading": "材料 source_unit 正文", "line": 4},
                {"heading": "输出要求", "line": 10},
            ],
        )
        chunks = plan["chunks"]
        self.assertGreater(len(chunks), 2)
        self.assertEqual(chunks[0]["offset"], 1)
        self.assertEqual(sum(c["limit"] for c in chunks), 11)
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["offset"] + a["limit"], b["offset"])
        # Single overlong line (30 chars > limit 25) gets its own 1-line chunk.
        self.assertEqual(chunks[-1], {"offset": 11, "limit": 1, "chars": 30})

        with tempfile.TemporaryDirectory(prefix="host-ops-plan-") as tmp:
            fp = Path(tmp) / "prompt.txt"
            fp.write_text(doc, encoding="utf-8")
            self.assertEqual(ops.reading_plan(fp, limit=25), plan)
            self.assertEqual(ops.reading_plan(str(fp), limit=25), plan)

    def test_render_merge_inputs_multiline_blocks(self):
        long_findings = "这是合成合并发现。" * 250  # 2250 chars > 1500
        rendered = ops.render_merge_inputs({
            "merge-0-0": {
                "covered_units": ["s001-u0001", "s001-u0002"],
                "findings": long_findings,
                "conflicts": ["观点甲与观点乙条件不同。"],
                "limitations": [],
                "open_connections": ["与后续章节衔接。"],
            }
        })
        self.assertIn("### 下级结果 merge-0-0", rendered)
        self.assertIn("covered_units（2 个）：s001-u0001、s001-u0002", rendered)
        self.assertIn("- 观点甲与观点乙条件不同。", rendered)
        self.assertIn("limitations（0 条）：\n（无）", rendered)
        self.assertIn("- 与后续章节衔接。", rendered)
        self.assertTrue(all(len(line) <= 1500 for line in rendered.splitlines()))


class FormatPromptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="host-ops-prompt-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.root = self.ws / "pipeline"
        self.src = self.ws / "source.txt"
        self.src.write_text(SOURCE, encoding="utf-8")
        product = {
            "id": "synthetic",
            "object": "book",
            "title": "Synthetic Book",
            "period": "v1",
            "purpose": "Prompt contract tests",
            "profiles": ["knowledge"],
        }
        p.init(
            self.root,
            [{"path": str(self.src), "role": "primary-text", "period": "v1"}],
            product,
            {"chunk_chars": 200, "merge_fanout": 2, "parallel": 2},
        )

    def test_prefix_cache_ordering_and_identical_stable_prefix(self):
        pkt1 = p.claim(self.root, "host")
        pkt2 = p.claim(self.root, "host")
        self.assertIsNotNone(pkt1)
        self.assertIsNotNone(pkt2)

        text1 = ops.format_prompt(pkt1, include_schema=True)
        text2 = ops.format_prompt(pkt2, include_schema=True)

        markers = [
            "## 任务指令 instruction",
            "## 模块合同/合成范例/失败处理",
            "## 模板 templates",
            "## entry_types",
            "## product",
            "## source_metadata",
            "## 输出要求与 JSON 硬规则",
            "## response_schema",
            "## 任务元信息",
            "## 材料 source_unit 元数据",
            "## 材料 source_unit 正文",
            "<<<材料正文开始>>>",
            "<<<材料正文结束>>>",
        ]
        positions = [text1.index(m) for m in markers]
        self.assertEqual(positions, sorted(positions))

        # Everything up to the variable "## 任务元信息" section must be identical across units.
        prefix1 = text1[:text1.index("## 任务元信息")]
        prefix2 = text2[:text2.index("## 任务元信息")]
        self.assertEqual(prefix1, prefix2)

        # Embedded response_schema matches worker_schema.for_packet verbatim.
        schema_start = text1.index("## response_schema\n") + len("## response_schema\n")
        schema_end = text1.index("\n\n## 任务元信息")
        embedded = json.loads(text1[schema_start:schema_end])
        self.assertEqual(embedded, ws.for_packet(pkt1))

        # Raw source unit text preserved verbatim.
        self.assertIn(f"<<<材料正文开始>>>\n{pkt1['source_unit']['text']}\n<<<材料正文结束>>>", text1)

        # include_schema=False omits response_schema.
        no_schema = ops.format_prompt(pkt1, include_schema=False)
        self.assertNotIn("## response_schema", no_schema)

    def test_strips_local_paths_without_modifying_source_text(self):
        raw_body = "第一行含字面文本 /Users/example/original-quote.txt 不得改动。\n第二行保留换行。"
        packet = {
            "task_id": "s001-u0001",
            "stage": "read",
            "output_contract": "read/2",
            "attempt": 2,
            "instruction": "阅读并提取。",
            "entry_types": ["claim", "other"],
            "product": {"id": "demo", "title": "Demo"},
            "source_metadata": {
                "id": "s001",
                "role": "primary-text",
                "path": "/Users/secret/private/book.txt",
                "snapshot": "sources/s001-abc.txt",
            },
            "sources": [
                {"id": "s001", "path": "/Users/secret/private/book.txt", "role": "primary-text"},
            ],
            "feedback": {"origin": "audit", "problem": "补全限定条件"},
            "unit_catalog": [{"id": "s001-u0001", "heading": "第一章"}],
            "source_unit": {
                "id": "s001-u0001",
                "path": "/Users/secret/private/book.txt",
                "text": raw_body,
            },
        }
        formatted = ops.format_prompt(packet)
        self.assertNotIn("/Users/secret/private/book.txt", formatted)
        self.assertNotIn("sources/s001-abc.txt", formatted)
        self.assertIn(f"<<<材料正文开始>>>\n{raw_body}\n<<<材料正文结束>>>", formatted)
        self.assertIn("## unit_catalog", formatted)
        self.assertIn("### 返修反馈 feedback", formatted)

    def test_format_prompt_merge_and_review_rendering(self):
        merge_pkt = {
            "task_id": "merge-0-0",
            "stage": "merge",
            "output_contract": "merge/2",
            "attempt": 1,
            "instruction": "合并下级发现。",
            "product": {"id": "demo", "title": "Demo"},
            "inputs": {
                "s001-u0001": {
                    "covered_units": ["s001-u0001"],
                    "findings": "第一单元发现。" * 300,
                    "conflicts": [],
                    "limitations": ["合成限制"],
                    "open_connections": [],
                },
            },
        }
        m_text = ops.format_prompt(merge_pkt, include_schema=True)
        self.assertIn("### 下级结果 s001-u0001", m_text)
        self.assertIn("## response_schema", m_text)
        self.assertLess(m_text.index("## response_schema"), m_text.index("## 任务元信息"))
        self.assertLess(m_text.index("## 任务元信息"), m_text.index("## inputs"))
        # Reflow prevented a 2000+ char single line inside inputs.
        inputs_body = m_text[m_text.index("## inputs"):]
        self.assertTrue(all(len(line) <= 1500 for line in inputs_body.splitlines()))

        synth_model = model(["s001-u0001"], profiles=("knowledge",), v2=True)
        review_pkt = {
            "task_id": "review-part-001",
            "stage": "review-part",
            "output_contract": "review-part/1",
            "attempt": 1,
            "instruction": "独立复核。",
            "product": {"id": "demo", "title": "Demo"},
            "inputs": {"synthesize": synth_model},
            "sources": [{"id": "s001", "role": "primary-text", "path": "/Users/secret/x.txt"}],
            "source_units": {"s001-u0001": "原文第一行\n原文第二行"},
            "reading_findings": {
                "s001-u0001": {
                    "covered_units": ["s001-u0001"],
                    "findings": "单元阅读发现。",
                    "limitations": [],
                    "open_connections": [],
                }
            },
            "decision_ids": ["conditional", "shop"],
            "assigned": ["conditional", "shop"],
        }
        r_text = ops.format_prompt(review_pkt, include_schema=True)
        self.assertNotIn("/Users/secret/x.txt", r_text)
        self.assertIn("### 原文单元 s001-u0001\n<<<材料正文开始>>>\n原文第一行\n原文第二行\n<<<材料正文结束>>>", r_text)
        self.assertIn("### 下级结果 s001-u0001", r_text)
        self.assertIn("## assigned", r_text)

    def test_format_prompt_renders_primary_context_dict_and_str_multiline(self):
        long_sentence = "这是核心证据原文的长句内容，用于验证自动换行排版。" * 100  # 2300 chars > 1500
        synth_dict_pkt = {
            "task_id": "synthesize",
            "stage": "synthesize",
            "output_contract": "distilled-capability/2",
            "attempt": 1,
            "instruction": "按规划综合能力。",
            "product": {"id": "demo", "title": "Demo"},
            "primary_context": {
                "s001-u0001": {
                    "locator": {"headings": ["第一章 起点", "第一节 边界"], "lines": [1, 42], "page": 3},
                    "findings": "第一单元核心发现。" * 200,
                    "entries": [{"type": "claim", "summary": "先检查可逆性再行动"}],
                    "text": "第一行原文。\n第二行原文。\n" + long_sentence,
                    "truncated": True,
                },
            },
        }
        rendered = ops.format_prompt(synth_dict_pkt, include_schema=False)
        pc_section = rendered[rendered.index("## primary_context"):]
        self.assertIn("### 原文单元 s001-u0001", pc_section)
        self.assertIn("第一章 起点 / 第一节 边界", pc_section)
        self.assertIn("lines 1-42", pc_section)
        self.assertIn("p.3", pc_section)
        self.assertIn("- truncated: true", pc_section)
        self.assertIn("<<<材料正文开始>>>\n第一行原文。\n第二行原文。", pc_section)
        self.assertIn("<<<材料正文结束>>>", pc_section)
        # Must NOT dump raw text as single-line JSON with escaped \n
        self.assertNotIn(r"\n", pc_section)
        self.assertTrue(all(len(line) <= 1500 for line in pc_section.splitlines()))

        # Also supports dict[uid, str] primary_context cleanly
        synth_str_pkt = {
            "task_id": "synthesize",
            "stage": "synthesize",
            "output_contract": "distilled-capability/2",
            "attempt": 1,
            "instruction": "按规划综合能力。",
            "product": {"id": "demo", "title": "Demo"},
            "primary_context": {
                "s001-u0002": "字符串正文第一行。\n字符串正文第二行。\n" + long_sentence,
            },
        }
        str_rendered = ops.format_prompt(synth_str_pkt, include_schema=False)
        str_pc = str_rendered[str_rendered.index("## primary_context"):]
        self.assertIn("### 原文单元 s001-u0002\n<<<材料正文开始>>>\n字符串正文第一行。\n字符串正文第二行。", str_pc)
        self.assertIn("<<<材料正文结束>>>", str_pc)
        self.assertNotIn(r"\n", str_pc)
        self.assertTrue(all(len(line) <= 1500 for line in str_pc.splitlines()))


class AssemblePartsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="host-ops-parts-")
        self.addCleanup(self.temp.cleanup)
        self.resp = Path(self.temp.name) / "responses"
        self.resp.mkdir()

    def test_no_done_returns_none_without_writing_json(self):
        (self.resp / "merge-0-0.findings-1.txt").write_text("第一段发现。", encoding="utf-8")
        res = ops.assemble_parts("merge-0-0", "merge", self.resp, dep_results={"u1": {"covered_units": ["u1"]}})
        self.assertIsNone(res)
        self.assertFalse((self.resp / "merge-0-0.json").exists())

    def test_assemble_merge_numeric_order_union_and_fallback(self):
        (self.resp / "merge-0-0.findings-10.txt").write_text("第十段。", encoding="utf-8")
        (self.resp / "merge-0-0.findings-2.txt").write_text("第二段。", encoding="utf-8")
        (self.resp / "merge-0-0.findings-1.txt").write_text("第一段。", encoding="utf-8")
        (self.resp / "merge-0-0.conflicts.txt").write_text("冲突甲。\n\n冲突乙。\n", encoding="utf-8")
        (self.resp / "merge-0-0.limitations.txt").write_text("限制甲。\n   \n限制乙。", encoding="utf-8")
        (self.resp / "merge-0-0.done").write_text("ok\n", encoding="utf-8")

        deps = {
            "s001-u0002": {"covered_units": ["s001-u0002", "s001-u0003"]},
            "s001-u0001": {"covered_units": ["s001-u0001", "s001-u0002"]},
        }
        assembled = ops.assemble_parts("merge-0-0", "merge", self.resp, dep_results=deps)
        self.assertIsNotNone(assembled)
        self.assertEqual(assembled["covered_units"], ["s001-u0001", "s001-u0002", "s001-u0003"])
        self.assertEqual(assembled["findings"], "第一段。\n\n第二段。\n\n第十段。")
        self.assertEqual(assembled["conflicts"], ["冲突甲。", "冲突乙。"])
        self.assertEqual(assembled["limitations"], ["限制甲。", "限制乙。"])
        self.assertEqual(assembled["open_connections"], [])
        self.assertEqual(read_json(self.resp / "merge-0-0.json"), assembled)

        # Fallback to <tid>.covered_units.json when dep_results is omitted.
        atomic_json(self.resp / "merge-0-0.covered_units.json", ["s001-u0002", "s001-u0001"])
        assembled_fb = ops.assemble_parts("merge-0-0", "merge", self.resp, dep_results=None)
        self.assertEqual(assembled_fb["covered_units"], ["s001-u0001", "s001-u0002"])

        # Archive moves all parts + .done, leaving assembled JSON untouched.
        archived = ops.archive_parts("merge-0-0", self.resp)
        self.assertIn("merge-0-0.done", archived)
        self.assertIn("merge-0-0.findings-10.txt", archived)
        self.assertTrue((self.resp / "merge-0-0.json").is_file())
        self.assertFalse((self.resp / "merge-0-0.done").exists())
        self.assertTrue((self.resp / "_parts" / "merge-0-0" / "merge-0-0.findings-1.txt").is_file())

    def test_assemble_merge_missing_or_corrupt_raises(self):
        (self.resp / "merge-0-1.done").write_text("", encoding="utf-8")
        with self.assertRaises(ContractError):
            ops.assemble_parts("merge-0-1", "merge", self.resp, dep_results={"u1": {"covered_units": ["u1"]}})

        (self.resp / "merge-0-1.findings-abc.txt").write_text("bad", encoding="utf-8")
        with self.assertRaises(ContractError):
            ops.assemble_parts("merge-0-1", "merge", self.resp, dep_results={"u1": {"covered_units": ["u1"]}})

        (self.resp / "merge-0-1.findings-abc.txt").unlink()
        (self.resp / "merge-0-1.findings-1.txt").write_text("合法内容。", encoding="utf-8")
        # Neither dep_results nor covered_units.json
        with self.assertRaises(ContractError):
            ops.assemble_parts("merge-0-1", "merge", self.resp, dep_results=None)

    def test_assemble_synthesize_parts_and_negative_cases(self):
        full = model(["s001-u0001"], profiles=("thought", "expression"), v2=True)
        main = {k: full[k] for k in ops.SYNTH_MAIN_KEYS}
        cap1 = dict(full["capabilities"][0], id="cap-one")
        cap2 = dict(full["capabilities"][0], id="cap-two")

        atomic_json(self.resp / "synthesize.main.json", main)
        atomic_json(self.resp / "synthesize.capabilities-2.json", [cap2])
        atomic_json(self.resp / "synthesize.capabilities-1.json", [cap1])
        atomic_json(self.resp / "synthesize.examples.json", full["examples"])
        atomic_json(self.resp / "synthesize.episodes.json", full["episodes"])
        atomic_json(self.resp / "synthesize.habits.json", full["habits"])
        atomic_json(self.resp / "synthesize.profile.json", full["profile"])
        (self.resp / "synthesize.done").write_text("done", encoding="utf-8")

        assembled = ops.assemble_parts("synthesize", "synthesize", self.resp)
        self.assertEqual(assembled["schema_version"], "distilled-capability/2")
        self.assertEqual([c["id"] for c in assembled["capabilities"]], ["cap-one", "cap-two"])
        self.assertEqual(assembled["profile"], full["profile"])
        self.assertEqual(read_json(self.resp / "synthesize.json"), assembled)

        # synthesize-detail works with empty profile omitted.
        (self.resp / "synthesize.profile.json").write_text("{}", encoding="utf-8")
        detail = ops.assemble_parts("synthesize", "synthesize-detail", self.resp)
        self.assertNotIn("profile", detail)

        # Missing main.json must raise ContractError.
        (self.resp / "synthesize.main.json").unlink()
        with self.assertRaises(ContractError):
            ops.assemble_parts("synthesize", "synthesize", self.resp)

        # Main missing core field must raise ContractError.
        bad_main = dict(main)
        bad_main.pop("procedures")
        atomic_json(self.resp / "synthesize.main.json", bad_main)
        with self.assertRaises(ContractError):
            ops.assemble_parts("synthesize", "synthesize", self.resp)

        # Restore main, corrupt capabilities array (dict instead of list) -> must raise.
        atomic_json(self.resp / "synthesize.main.json", main)
        atomic_json(self.resp / "synthesize.capabilities-1.json", {"id": "not-a-list"})
        with self.assertRaises(ContractError):
            ops.assemble_parts("synthesize", "synthesize", self.resp)

        # Array element missing id -> must raise.
        atomic_json(self.resp / "synthesize.capabilities-1.json", [{"name": "missing-id"}])
        with self.assertRaises(ContractError):
            ops.assemble_parts("synthesize", "synthesize", self.resp)

        # Restore capabilities, delete examples -> missing core part must raise.
        atomic_json(self.resp / "synthesize.capabilities-1.json", [cap1])
        (self.resp / "synthesize.examples.json").unlink()
        with self.assertRaises(ContractError):
            ops.assemble_parts("synthesize", "synthesize", self.resp)

        # write_output=False assembles in memory without creating <tid>.json
        atomic_json(self.resp / "synthesize.examples.json", full["examples"])
        (self.resp / "synthesize.json").unlink()
        mem_synth = ops.assemble_parts("synthesize", "synthesize", self.resp, write_output=False)
        self.assertIsNotNone(mem_synth)
        self.assertEqual(mem_synth["schema_version"], "distilled-capability/2")
        self.assertFalse((self.resp / "synthesize.json").exists())


class BatchHostOpsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="host-ops-int-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.root = self.ws / "pipeline"
        self.ops_dir = self.root / "host_ops"
        self.src = self.ws / "source.txt"
        # 3 read units -> merge-0-0 covers u0001+u0002, merge-0-2 covers u0003.
        self.src.write_text(SOURCE, encoding="utf-8")
        product = {
            "id": "synthetic",
            "object": "book",
            "title": "Synthetic Book",
            "period": "v1",
            "purpose": "Host ops integration tests",
            "profiles": ["knowledge"],
        }
        p.init(
            self.root,
            [{"path": str(self.src), "role": "primary-text", "period": "v1"}],
            product,
            {"chunk_chars": 200, "merge_fanout": 2, "parallel": 2},
        )
        self.state0 = p.read_state(self.root)
        self.assertGreaterEqual(len(self.state0["units"]), 3)

    def _valid_read(self, tid: str) -> dict:
        pkt = p.packet(self.root, p.read_state(self.root), tid)
        return result(pkt)

    def test_claim_batch_kinds_filter_zero_usage_pollution_and_compact_summary(self):
        # Request merge before any merge is ready: zero usage pollution!
        empty = ops.claim_batch(p, self.root, "host", count=2, out_dir=self.ops_dir, kinds=["merge"])
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["claimed"], [])
        st = p.read_state(self.root)
        self.assertEqual(st["usage"]["calls"], 0)
        self.assertEqual(st["usage"]["input_chars"], 0)
        self.assertTrue(all(t["attempts"] == 0 and t["status"] == "queued" for t in st["tasks"].values()))

        # Complete u0001 and u0002 so merge-0-0 AND u0003 (read) are BOTH ready at the same time.
        for uid in ("s001-u0001", "s001-u0002"):
            pkt = p.claim(self.root, "setup", wanted=uid)
            p.collect(self.root, uid, pkt["claim_token"], result(pkt), executor(uid))

        before = p.read_state(self.root)
        calls_before = before["usage"]["calls"]
        chars_before = before["usage"]["input_chars"]

        # Filter kinds=["merge"]: must skip s001-u0003 without touching its status, attempts, or usage!
        got = ops.claim_batch(p, self.root, "host", count=2, out_dir=self.ops_dir, kinds=["merge"], fmt="prompt")
        self.assertEqual(got["count"], 1)
        item = got["claimed"][0]
        self.assertEqual(item["tid"], "merge-0-0")
        self.assertEqual(item["stage"], "merge")
        for key in ("tid", "stage", "token", "prompt", "result", "plan_chunks"):
            self.assertIn(key, item)
        self.assertTrue(Path(item["prompt"]).is_file())
        self.assertIsInstance(item["plan_chunks"], list)
        self.assertGreaterEqual(len(item["plan_chunks"]), 1)
        # Compact summary must NOT leak prompt body or raw source text.
        summary_json = json.dumps(got, ensure_ascii=False)
        self.assertNotIn("Synthetic source chapter", summary_json)
        self.assertNotIn("## 任务指令", summary_json)

        after = p.read_state(self.root)
        self.assertEqual(after["tasks"]["s001-u0003"]["status"], "queued")
        self.assertEqual(after["tasks"]["s001-u0003"]["attempts"], 0)
        self.assertEqual(after["usage"]["calls"], calls_before + 1)
        self.assertEqual(after["usage"]["input_chars"], chars_before + after["tasks"]["merge-0-0"]["packet_chars"])

        # fmt="json" writes a JSON packet file.
        got_json = ops.claim_batch(p, self.root, "host", count=1, out_dir=self.ops_dir, kinds=["read"], fmt="json")
        self.assertEqual(got_json["count"], 1)
        jpath = Path(got_json["claimed"][0]["prompt"])
        self.assertEqual(jpath.suffix, ".json")
        self.assertEqual(read_json(jpath)["task_id"], got_json["claimed"][0]["tid"])

    def test_check_response_zero_side_effects(self):
        claimed = ops.claim_batch(p, self.root, "host", count=1, out_dir=self.ops_dir)
        tid = claimed["claimed"][0]["tid"]
        state_file = self.root / "state.json"
        snap_before = state_file.read_bytes()

        # Contract failure does not mutate state or consume attempts/lease.
        bad = {"covered_units": ["wrong-unit"], "findings": "", "entries": [], "risk_flags": [], "limitations": [], "open_connections": []}
        chk_bad = ops.check_response(p, self.root, tid, bad, executor("chk"))
        self.assertFalse(chk_bad["ok"])
        self.assertEqual(chk_bad["stage"], "read")
        self.assertIsNotNone(chk_bad["contract_error"])
        self.assertEqual(state_file.read_bytes(), snap_before)

        # Lint failure with valid contract still marks ok=False and leaves state untouched.
        good = self._valid_read(tid)
        chk_lint_fail = ops.check_response(
            p, self.root, tid, good, executor("chk"),
            lint_fn=lambda stage, res, pkt: {"ok": False, "errors": [f"{stage}: placeholder found"]},
        )
        self.assertFalse(chk_lint_fail["ok"])
        self.assertIsNone(chk_lint_fail["contract_error"])
        self.assertEqual(chk_lint_fail["lint"]["errors"], ["read: placeholder found"])
        self.assertEqual(state_file.read_bytes(), snap_before)

        # Passing lint + valid contract returns ok=True and leaves state untouched.
        chk_ok = ops.check_response(
            p, self.root, tid, good, executor("chk"),
            lint_fn=lambda stage, res, pkt: {"ok": True, "errors": []},
        )
        self.assertTrue(chk_ok["ok"])
        self.assertIsNone(chk_ok["contract_error"])
        self.assertEqual(state_file.read_bytes(), snap_before)

        # Stage dispatcher signature (stage, result, **kwargs) receives source_text/unit_meta context.
        seen_kwargs: dict = {}

        def dispatch_lint(stage, res, **kwargs):
            seen_kwargs.update(stage=stage, **kwargs)
            return {"ok": bool(kwargs.get("source_text")), "errors": [], "warnings": []}

        chk_kw = ops.check_response(p, self.root, tid, good, executor("chk"), lint_fn=dispatch_lint)
        self.assertTrue(chk_kw["ok"])
        self.assertEqual(seen_kwargs["stage"], "read")
        self.assertIn("Synthetic source chapter", seen_kwargs["source_text"])
        self.assertEqual(state_file.read_bytes(), snap_before)

    def test_collect_dir_check_only_repair_and_multifile_merge(self):
        claimed = ops.claim_batch(p, self.root, "host", count=2, out_dir=self.ops_dir)
        self.assertEqual(claimed["count"], 2)
        t1, t2 = claimed["claimed"][0]["tid"], claimed["claimed"][1]["tid"]
        r1 = Path(claimed["claimed"][0]["result"])
        r2 = Path(claimed["claimed"][1]["result"])

        atomic_json(r1, self._valid_read(t1))
        bad_t2 = self._valid_read(t2)
        bad_t2["findings"] = "包含未完成占位符 TODO"
        atomic_json(r2, bad_t2)

        def lint_no_todo(stage, res, pkt):
            return {"ok": "TODO" not in json.dumps(res, ensure_ascii=False), "errors": ["placeholder TODO"]} \
                if "TODO" in json.dumps(res, ensure_ascii=False) else {"ok": True, "errors": []}

        # check_only=True reports pass/fail without collecting or deleting files.
        dry = ops.collect_dir(p, self.root, self.ops_dir, lambda tid: executor(tid), check_only=True, lint_fn=lint_no_todo)
        self.assertTrue(dry["check_only"])
        self.assertEqual(dry["collected"], [])
        self.assertEqual([x["tid"] for x in dry["failed"]], [t2])
        self.assertTrue(r1.is_file() and r2.is_file())
        self.assertEqual(p.read_state(self.root)["tasks"][t1]["status"], "running")

        # Real collect: t1 succeeds & cleans up; t2 fails lint -> file preserved & attempt NOT burned!
        run1 = ops.collect_dir(p, self.root, self.ops_dir, lambda tid: executor(tid), check_only=False, lint_fn=lint_no_todo)
        self.assertEqual([x["tid"] for x in run1["collected"]], [t1])
        self.assertEqual([x["tid"] for x in run1["failed"]], [t2])
        self.assertFalse(r1.exists())
        self.assertTrue(r2.is_file())
        st1 = p.read_state(self.root)
        self.assertEqual(st1["tasks"][t1]["status"], "done")
        self.assertEqual(st1["tasks"][t2]["status"], "running")
        self.assertEqual(st1["tasks"][t2]["attempts"], 1)
        self.assertEqual(run1["remaining"], [t2])

        # Repair t2 in place under the same lease -> succeeds without a 2nd attempt!
        atomic_json(r2, self._valid_read(t2))
        run2 = ops.collect_dir(p, self.root, self.ops_dir, lambda tid: executor(tid), check_only=False, lint_fn=lint_no_todo)
        self.assertEqual([x["tid"] for x in run2["collected"]], [t2])
        self.assertEqual(run2["failed"], [])
        self.assertEqual(run2["remaining"], [])
        self.assertFalse(r2.exists())
        st2 = p.read_state(self.root)
        self.assertEqual(st2["tasks"][t2]["status"], "done")
        self.assertEqual(st2["tasks"][t2]["attempts"], 1)

        # Now merge-0-0 is ready: claim it and deliver via multi-file parts + .done!
        m_claim = ops.claim_batch(p, self.root, "host", count=1, out_dir=self.ops_dir, kinds=["merge"])
        self.assertEqual(m_claim["claimed"][0]["tid"], "merge-0-0")
        resp_dir = self.ops_dir / "responses"
        (resp_dir / "merge-0-0.findings-1.txt").write_text("合并第一部分发现。", encoding="utf-8")
        (resp_dir / "merge-0-0.findings-2.txt").write_text("合并第二部分发现。", encoding="utf-8")
        (resp_dir / "merge-0-0.limitations.txt").write_text("合成测试限制。", encoding="utf-8")
        (resp_dir / "merge-0-0.done").write_text("done\n", encoding="utf-8")

        # check_only=True with .done parts must assemble in memory with ZERO disk writes!
        state_before = (self.root / "state.json").read_bytes()
        files_before = sorted(fp.name for fp in resp_dir.iterdir())
        m_dry = ops.collect_dir(p, self.root, self.ops_dir, executor("merge-dry"), check_only=True)
        self.assertTrue(m_dry["check_only"])
        self.assertEqual(m_dry["collected"], [])
        self.assertEqual(m_dry["failed"], [])
        self.assertEqual([(x["tid"], x["ok"]) for x in m_dry["checked"]], [("merge-0-0", True)])
        self.assertFalse((resp_dir / "merge-0-0.json").exists())
        self.assertEqual(sorted(fp.name for fp in resp_dir.iterdir()), files_before)
        self.assertEqual((self.root / "state.json").read_bytes(), state_before)

        # refit(..., check_only=True) with .done parts also performs zero disk writes!
        refit_dry = ops.refit(p, self.root, self.ops_dir, "host", executor("merge-refit-dry"), check_only=True)
        self.assertTrue(refit_dry["check_only"])
        self.assertFalse((resp_dir / "merge-0-0.json").exists())
        self.assertEqual(sorted(fp.name for fp in resp_dir.iterdir()), files_before)
        self.assertEqual((self.root / "state.json").read_bytes(), state_before)

        m_col = ops.collect_dir(p, self.root, self.ops_dir, executor("merge-exec"), check_only=False)
        self.assertEqual([x["tid"] for x in m_col["collected"]], ["merge-0-0"])
        self.assertIn("merge-0-0.done", m_col["collected"][0]["archived_parts"])
        self.assertFalse((resp_dir / "merge-0-0.json").exists())
        self.assertTrue((resp_dir / "_parts" / "merge-0-0" / "merge-0-0.findings-1.txt").is_file())
        self.assertEqual(p.read_state(self.root)["tasks"]["merge-0-0"]["status"], "done")

        # Bad JSON in a response file is preserved and does not burn attempts.
        c3 = ops.claim_batch(p, self.root, "host", count=1, out_dir=self.ops_dir, kinds=["read"])
        t3 = c3["claimed"][0]["tid"]
        r3 = Path(c3["claimed"][0]["result"])
        r3.write_text("{not valid json", encoding="utf-8")
        bad_json_res = ops.collect_dir(p, self.root, self.ops_dir, executor(t3), check_only=False)
        self.assertEqual(bad_json_res["collected"], [])
        self.assertEqual(bad_json_res["failed"][0]["reason"], "invalid_json")
        self.assertTrue(r3.is_file())
        self.assertEqual(p.read_state(self.root)["tasks"][t3]["status"], "running")
        self.assertEqual(p.read_state(self.root)["tasks"][t3]["attempts"], 1)

    def test_refit_reclaims_expired_leases_and_handles_parallel_cap(self):
        claimed = ops.claim_batch(p, self.root, "host", count=2, out_dir=self.ops_dir)
        t1, t2 = claimed["claimed"][0]["tid"], claimed["claimed"][1]["tid"]
        r1 = Path(claimed["claimed"][0]["result"])
        r2 = Path(claimed["claimed"][1]["result"])

        good1 = self._valid_read(t1)
        good1["findings"] = "SENTINEL-EXISTING-RESPONSE-DO-NOT-REGENERATE。"
        atomic_json(r1, good1)
        atomic_json(r2, {"covered_units": ["wrong"], "findings": ""})  # invalid contract

        # Simulate machine sleep past both leases.
        state = p.read_state(self.root)
        past = time.time() - 30
        state["tasks"][t1]["lease"]["until"] = past
        state["tasks"][t2]["lease"]["until"] = past
        p.save(self.root, state)

        # check_only=True must not mutate state.json.
        snap = (self.root / "state.json").read_bytes()
        dry = ops.refit(p, self.root, self.ops_dir, "host", lambda tid: executor(tid), check_only=True)
        self.assertTrue(dry["check_only"])
        self.assertEqual(set(dry["expired"]), {t1, t2})
        self.assertEqual((self.root / "state.json").read_bytes(), snap)

        # Real refit: reclaims & collects t1 (preserving existing sentinel response); does NOT waste a reclaim on bad t2!
        res = ops.refit(p, self.root, self.ops_dir, "host", lambda tid: executor(tid), check_only=False)
        self.assertEqual([x["tid"] for x in res["reclaimed"]], [t1])
        self.assertEqual([x["tid"] for x in res["collect"]["collected"]], [t1])
        self.assertEqual([x["tid"] for x in res["collect"]["failed"]], [t2])
        st = p.read_state(self.root)
        self.assertEqual(st["tasks"][t1]["status"], "done")
        saved_out = read_json(self.root / st["tasks"][t1]["output"])["result"]
        self.assertEqual(saved_out["findings"], "SENTINEL-EXISTING-RESPONSE-DO-NOT-REGENERATE。")
        # Bad t2 was NOT re-claimed (still attempts==1 from initial claim, transient==1 from lease expiry).
        self.assertEqual(st["tasks"][t2]["status"], "failed")
        self.assertEqual(st["tasks"][t2]["attempts"], 1)
        self.assertTrue(r2.is_file())

        # Claim BOTH t2 (failed) and t3 (queued) while parallel=2, write valid responses for both,
        # expire both leases, then lower parallel=1 to verify multi-pass refit collects both!
        c_both = ops.claim_batch(p, self.root, "host", count=2, out_dir=self.ops_dir, kinds=["read"])
        self.assertEqual(c_both["count"], 2)
        t_a, t_b = c_both["claimed"][0]["tid"], c_both["claimed"][1]["tid"]
        self.assertNotEqual(t_a, t_b)
        atomic_json(Path(c_both["claimed"][0]["result"]), self._valid_read(t_a))
        atomic_json(Path(c_both["claimed"][1]["result"]), self._valid_read(t_b))
        st_exp = p.read_state(self.root)
        st_exp["tasks"][t_a]["lease"]["until"] = time.time() - 30
        st_exp["tasks"][t_b]["lease"]["until"] = time.time() - 30
        p.save(self.root, st_exp)
        p.policy_set(self.root, {"parallel": 1}, "test multi-pass refit with parallel=1", actor="test")

        res2 = ops.refit(p, self.root, self.ops_dir, "host", lambda tid: executor(tid), check_only=False)
        self.assertEqual(sorted(x["tid"] for x in res2["reclaimed"]), sorted([t_a, t_b]))
        self.assertEqual(sorted(x["tid"] for x in res2["collect"]["collected"]), sorted([t_a, t_b]))
        self.assertEqual(res2["collect"]["remaining"], [])
        st_final = p.read_state(self.root)
        self.assertEqual(st_final["tasks"][t_a]["status"], "done")
        self.assertEqual(st_final["tasks"][t_b]["status"], "done")


if __name__ == "__main__":
    unittest.main()
