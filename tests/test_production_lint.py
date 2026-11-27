# -*- coding: utf-8 -*-
"""Deterministic Q3 pre-collection lint contracts (bridge/production_lint.py).

All test texts are original synthetic fixtures; zero network, stdlib unittest only.
Every rule has both positive (pass) and negative (block/warn) coverage.
"""
from __future__ import annotations

import copy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
import production_lint as pl  # noqa: E402


def _codes(items: list[dict]) -> list[str]:
    return [d["code"] for d in items]


def _make_read_result(**overrides) -> dict:
    base = {
        "covered_units": ["s001-u0001"],
        "findings": "本单元提出在资源紧张时应先核对存量与边界条件，再确定阶段重点，不可盲目扩张。[s001-u0001]",
        "entries": [
            {
                "type": "method",
                "content": "决策前先盘点现有资源并列出可逆试探条件，避免一次性投入超额成本。",
                "voice": "author",
                "status": "explicit",
                "reality": "method-or-viewpoint",
            }
        ],
        "limitations": [],
        "open_connections": [],
        "risk_flags": [],
    }
    base.update(overrides)
    return base


def _make_synth_model(**overrides) -> dict:
    base = {
        "schema_version": "distilled-capability/2",
        "description": "合成测试能力模型：检验条件与边界后再行动。",
        "core": "核心机制为先核对约束，再做阶段判断。",
        "uses": ["检验方案前提"],
        "limits": ["仅用于合成测试"],
        "inputs": ["待评估方案与当前约束"],
        "procedures": {"status": "not_applicable", "reason": "无可执行程序"},
        "capabilities": [
            {
                "id": "check-bounds",
                "name": "核对边界与存量",
                "kind": "thought",
                "epistemic_status": "explicit",
                "voice": "author",
                "reality": "method-or-viewpoint",
                "trigger": "面对资源紧张或目标冲突的方案时",
                "actions": ["按「先立约、再计价、后兑现」顺序逐项核对边界条件。"],
                "conditions": ["存在明确资源约束"],
                "changes": ["约束放宽时重新排序优先级"],
                "evidence": ["s001-u0001"],
            }
        ],
        "examples": [
            {
                "id": "ex-bounds",
                "origin": "synthetic",
                "capabilities": ["check-bounds"],
                "task": "某虚构团队计划同时上线三个项目。",
                "answer": "团队负责人回应「这是一段完全虚构的场景对白文字，用来演示应用过程且超过二十个字」。原文「虚构案例中的台词」不作为原书出处。",
                "changed_task": "预算翻倍且工期充裕。",
                "changed_answer": "此时可并行推进，但仍保留阶段复核点。",
            }
        ],
        "episodes": [
            {
                "id": "ep-bounds",
                "capabilities": ["check-bounds"],
                "problem": "资源不足以覆盖全部诉求。",
                "path": ["先查明存量", "再压缩非核心分支"],
                "tradeoff": "舍弃短期铺摊子，保住关键节点。",
                "revision": "补给到位后再恢复次要支线。",
                "evidence": ["s001-u0001"],
            }
        ],
        "habits": [
            {
                "id": "habit-audit",
                "name": "先核存量再定目标",
                "when": "提出扩张计划前",
                "steps": ["盘点真实余量", "确认可退出的底线"],
                "counter_signal": "已有充足冗余且试错成本极低",
                "evidence": ["s001-u0001"],
            }
        ],
        "profile": {
            "voice_layer": "author",
            "structure": ["先摆事实约束，后给判断路径"],
            "rhythm": ["短句定界，长句展析"],
            "devices": ["条件对照"],
            "diction": ["克制平实"],
            "avoid": ["空泛口号"],
            "evidence": ["s001-u0001"],
        },
    }
    base.update(overrides)
    return base


class TestReadLint(unittest.TestCase):
    def test_clean_read_passes_and_normal_chinese_not_flagged_as_placeholder(self):
        result = _make_read_result(
            findings="作者强调宏观战略与局部策略必须配套，绝不可忽略基层执行的现实阻力与简略汇报的失真。[s001-u0001]",
            entries=[
                {
                    "type": "method",
                    "content": "分析战略与策略衔接时，不要忽略外部变量（如 AUTODO 或 OTBD 等无关标识词）。",
                    "voice": "author",
                    "status": "explicit",
                    "reality": "method-or-viewpoint",
                }
            ],
        )
        rep = pl.lint_read(result, "这是一段用于单元测试的原创合成原文，讨论战略与策略的衔接。")
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["warnings"], [])

    def test_placeholder_markers_blocked_across_fields(self):
        cases = [
            ("findings", "本段总结了前两节要点，其余内容待续。"),
            ("findings", "本段分析未完待续，请后续补齐。"),
            ("findings", "此处核心机制 TODO 需要后续补充。"),
            ("findings", "具体边界条件 TBD 尚未完成。"),
            ("findings", "此处引文位置 FIXME 核对。"),
            ("findings", "其余三条推论（略）。"),
            ("findings", "中间过程[略]，结论同前。"),
            ("findings", "补充材料(略)。"),
            ("findings", "次要条款【略】。"),
        ]
        for field, bad_text in cases:
            with self.subTest(bad_text=bad_text):
                rep = pl.lint_read(_make_read_result(**{field: bad_text}), "合成原文。")
                self.assertFalse(rep["ok"])
                self.assertIn("placeholder", _codes(rep["errors"]))

        # Entries, limitations, open_connections
        rep_entry = pl.lint_read(
            _make_read_result(
                entries=[{"type": "method", "content": "具体步骤 TODO 待写。", "voice": "author", "status": "explicit", "reality": "method-or-viewpoint"}]
            ),
            "合成原文。",
        )
        self.assertFalse(rep_entry["ok"])
        self.assertEqual(rep_entry["errors"][0]["code"], "placeholder")
        self.assertEqual(rep_entry["errors"][0]["target"], "entries[0].content")

        rep_lim = pl.lint_read(_make_read_result(limitations=["后半段待续"]), "合成原文。")
        self.assertFalse(rep_lim["ok"])
        self.assertEqual(rep_lim["errors"][0]["target"], "limitations[0]")

        rep_open = pl.lint_read(_make_read_result(open_connections=["相关线索[略]"]), "合成原文。")
        self.assertFalse(rep_open["ok"])
        self.assertEqual(rep_open["errors"][0]["target"], "open_connections[0]")

    def test_truncated_findings_blocked_and_valid_endings_pass(self):
        # Negative: Chinese mid-sentence truncation (bare & with trailing unit ref)
        bad_bare = "本单元完整梳理了资源分配的三项约束条件，但分析到最后一条时突然被截断在半"
        rep1 = pl.lint_read(_make_read_result(findings=bad_bare), "合成原文。")
        self.assertFalse(rep1["ok"])
        self.assertIn("truncated-findings", _codes(rep1["errors"]))

        bad_with_ref = "本单元完整梳理了资源分配的三项约束条件，但分析到最后一条时突然被截断[s001-u0001]"
        rep2 = pl.lint_read(_make_read_result(findings=bad_with_ref), "合成原文。")
        self.assertFalse(rep2["ok"])
        self.assertIn("truncated-findings", _codes(rep2["errors"]))

        bad_en = "This synthetic unit analyzes the constraint framework and cuts off right before"
        rep3 = pl.lint_read(_make_read_result(findings=bad_en), "Synthetic source text.")
        self.assertFalse(rep3["ok"])
        self.assertIn("truncated-findings", _codes(rep3["errors"]))

        # Positive: valid endings with unit refs, English punctuation, numbering, or short text
        valid_findings = [
            "本单元梳理了三项约束条件并给出核查顺序。[s001-u0001]",
            "本单元梳理了三项约束条件并给出核查顺序。（s001-u0001）",
            "本单元梳理了三项约束条件并给出核查顺序。(s001-u0001)",
            "本单元梳理了三项约束条件并给出核查顺序。[s001-u0001][s001-u0002]",
            "本单元以核心原则收束：「先查存量，后定方案」",
            "This synthetic unit verifies boundary conditions before any commitment.",
            "本单元核心结论对应约束清单的最终编号参见附录 A",
            "本单元核心结论对应约束清单的最终编号参见表 3",
            "短结论无标点",
        ]
        for text in valid_findings:
            with self.subTest(text=text):
                rep = pl.lint_read(_make_read_result(findings=text), "合成原文。")
                self.assertTrue(rep["ok"], msg=f"unexpected errors for {text!r}: {rep['errors']}")

    def test_large_unit_stub_and_low_coverage(self):
        big_source = "合成长篇章节正文，用于检验十万字级大单元的防中段跳过闸门。" * 1600  # > 40,000 chars
        self.assertGreaterEqual(len(big_source), 40000)

        # Negative: < 400 chars triggers large-unit-stub error
        stub_res = _make_read_result(
            findings="本大单元讲述主角踏上历练之路并完成首次突破的故事概要。",
            entries=[],
        )
        rep_stub = pl.lint_read(stub_res, big_source, genres=["serial"])
        self.assertFalse(rep_stub["ok"])
        self.assertIn("large-unit-stub", _codes(rep_stub["errors"]))

        # Positive: noise/blank declaration in limitations exempts stub check
        noise_res = _make_read_result(
            findings="本单元均为目录索引与扫描空白噪声，无正文情节可提取。",
            entries=[],
            limitations=["本单元为纯目录与空白噪声页，无可提取内容。"],
        )
        rep_noise = pl.lint_read(noise_res, big_source, genres=["serial"])
        self.assertTrue(rep_noise["ok"])
        self.assertEqual(rep_noise["errors"], [])

        # Warning: >= 4 headings, 400 <= total_len < 800, zero heading coverage traces
        meta = {
            "locator": {
                "headings": [
                    "第一章 山门初试",
                    "第二章 药田争执",
                    "第三章 秘境探幽",
                    "第四章 演武对决",
                    "第五章 破境远行",
                ]
            }
        }
        generic_500 = "本大单元延续了连载推进机制，主角在多轮冲突中逐步积累筹码并化解危机。" * 15  # ~495 chars
        rep_low = pl.lint_read(_make_read_result(findings=generic_500, entries=[]), big_source, unit_meta=meta, genres=["serial"])
        self.assertTrue(rep_low["ok"])
        self.assertIn("large-unit-low-coverage", _codes(rep_low["warnings"]))

        # Positive: 400 <= total_len < 800 WITH chapter coverage trace (including range form) -> no warning
        covered_500 = "第1章起于山门初试，经第3章秘境探幽转折，最终在第5章完成阶段收束。" + ("细节展开与代价兑现环环相扣。" * 35)
        rep_cov = pl.lint_read(_make_read_result(findings=covered_500, entries=[]), big_source, unit_meta=meta, genres=["serial"])
        self.assertTrue(rep_cov["ok"])
        self.assertNotIn("large-unit-low-coverage", _codes(rep_cov["warnings"]))

        range_500 = "第1-5章连续推进宗门试炼与境界突破线，伏笔逐步兑现。" + ("细节展开与代价兑现环环相扣。" * 35)
        rep_range = pl.lint_read(_make_read_result(findings=range_500, entries=[]), big_source, unit_meta=meta, genres=["serial"])
        self.assertTrue(rep_range["ok"])
        self.assertNotIn("large-unit-low-coverage", _codes(rep_range["warnings"]))

        # Positive: normal long summary (>= 800 chars) passes cleanly with no error or warning
        long_900 = "本大单元详细记录了多线推进与资源交换代价，各阶段伏笔在结尾统一兑现。" * 30  # ~960 chars
        rep_long = pl.lint_read(_make_read_result(findings=long_900, entries=[]), big_source, unit_meta=meta, genres=["serial"])
        self.assertTrue(rep_long["ok"])
        self.assertEqual(rep_long["errors"], [])
        self.assertEqual(rep_long["warnings"], [])

    def test_duplicate_entry_warning(self):
        e1 = {"type": "method", "content": "先查约束再立方案。", "voice": "author", "status": "explicit", "reality": "method-or-viewpoint"}
        e2 = {"type": "method", "content": "先查约束再立方案。", "voice": "author", "status": "explicit", "reality": "method-or-viewpoint"}
        e3 = {"type": "claim", "content": "先查约束再立方案。", "voice": "author", "status": "explicit", "reality": "method-or-viewpoint"}

        rep_dup = pl.lint_read(_make_read_result(entries=[e1, e2]), "合成原文。")
        self.assertTrue(rep_dup["ok"])
        self.assertEqual(_codes(rep_dup["warnings"]), ["duplicate-entry"])

        rep_diff_type = pl.lint_read(_make_read_result(entries=[e1, e3]), "合成原文。")
        self.assertTrue(rep_diff_type["ok"])
        self.assertEqual(rep_diff_type["warnings"], [])

    def test_chapter_coverage_placeholders_blocked_and_large_unit_recognition(self):
        # Negative 1: placeholders in read/3 chapter_coverage MUST be blocked with code=="placeholder".
        rep_unfin = pl.lint_read(
            _make_read_result(chapter_coverage=["第一章 山门初试", "中段未完待续"]),
            "合成原文。",
        )
        self.assertFalse(rep_unfin["ok"])
        self.assertEqual(rep_unfin["errors"][0]["code"], "placeholder")
        self.assertEqual(rep_unfin["errors"][0]["target"], "chapter_coverage[1]")

        rep_omit = pl.lint_read(
            _make_read_result(chapter_coverage=["其余章节（略）"]),
            "合成原文。",
        )
        self.assertFalse(rep_omit["ok"])
        self.assertEqual(rep_omit["errors"][0]["code"], "placeholder")
        self.assertEqual(rep_omit["errors"][0]["target"], "chapter_coverage[0]")

        # Large-unit coverage detection consumes chapter_coverage (head/mid/tail).
        big_source = "合成长篇章节正文，用于检验大单元通过 chapter_coverage 覆盖首中尾的闸门识别。" * 1400
        self.assertGreaterEqual(len(big_source), 40000)
        meta = {
            "locator": {
                "headings": [
                    "第一章 山门初试",
                    "第二章 药田争执",
                    "第三章 秘境探幽",
                    "第四章 演武对决",
                    "第五章 破境远行",
                ]
            }
        }
        generic_500 = "本大单元延续了连载推进机制，主角在多轮冲突中逐步积累筹码并化解危机。" * 15  # ~495 chars

        # Negative 2: chapter_coverage only mentions head chapter -> warns with missing mid/tail.
        rep_head_only = pl.lint_read(
            _make_read_result(findings=generic_500, entries=[], chapter_coverage=["第一章 山门初试"]),
            big_source,
            unit_meta=meta,
            genres=["serial"],
        )
        self.assertTrue(rep_head_only["ok"])
        low_warns = [w for w in rep_head_only["warnings"] if w["code"] == "large-unit-low-coverage"]
        self.assertEqual(len(low_warns), 1)
        self.assertEqual(low_warns[0]["missing_segments"], ["mid", "tail"])

        # Positive 1: explicit head/mid/tail entries in chapter_coverage clear the warning.
        rep_cov_list = pl.lint_read(
            _make_read_result(
                findings=generic_500,
                entries=[],
                chapter_coverage=["第一章 山门初试", "第三章 秘境探幽", "第五章 破境远行"],
            ),
            big_source,
            unit_meta=meta,
            genres=["serial"],
        )
        self.assertTrue(rep_cov_list["ok"])
        self.assertEqual(rep_cov_list["warnings"], [])

        # Positive 2: range notation "第1章-第5章" in chapter_coverage covers head/mid/tail cleanly.
        rep_cov_range = pl.lint_read(
            _make_read_result(
                findings=generic_500,
                entries=[],
                chapter_coverage=["第1章-第5章 宗门试炼全段"],
            ),
            big_source,
            unit_meta=meta,
            genres=["serial"],
        )
        self.assertTrue(rep_cov_range["ok"])
        self.assertEqual(rep_cov_range["warnings"], [])


class TestMergeLint(unittest.TestCase):
    def _children(self, findings_len_each: int = 500, **overrides) -> dict:
        unit_text = "合成下级发现段落，陈述边界检验原则与阶段演化记录。"
        block = (unit_text * (findings_len_each // len(unit_text) + 1))[:findings_len_each] + "。"
        c1 = {
            "covered_units": ["s001-u0001", "s001-u0002"],
            "findings": block + "[s001-u0001][s001-u0002]",
            "conflicts": ["前段主张谨慎试探，后段强调速决。"],
            "limitations": ["部分统计口径未说明。"],
            "open_connections": ["第三章埋下的账目线索待接续。"],
        }
        c2 = {
            "covered_units": ["s001-u0003", "s001-u0004"],
            "findings": block + "[s001-u0003][s001-u0004]",
            "conflicts": [],
            "limitations": [],
            "open_connections": [],
        }
        c1.update(overrides)
        return {"m1": c1, "m2": c2}

    def test_clean_merge_passes(self):
        children = self._children(findings_len_each=2500)
        merged = {
            "covered_units": ["s001-u0001", "s001-u0002", "s001-u0003", "s001-u0004"],
            "findings": ("综合四单元可得：先核边界再推演，并保留前后张力与未闭合线索。" * 25) + "[s001-u0001][s001-u0002][s001-u0003][s001-u0004]",
            "conflicts": ["前段主张谨慎试探，后段强调速决。"],
            "limitations": ["部分统计口径未说明。"],
            "open_connections": ["第三章埋下的账目线索待接续。"],
        }
        rep = pl.lint_merge(merged, child_inputs=children)
        self.assertTrue(rep["ok"], msg=str(rep))
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["warnings"], [])

    def test_merge_placeholder_and_truncation_blocked(self):
        merged = {
            "covered_units": ["s001-u0001", "s001-u0002"],
            "findings": "合并结果在总结到一半时突然失去句末标点且混入 TODO 占位符并截断",
            "conflicts": ["冲突详情待续。"],
            "limitations": [],
            "open_connections": [],
        }
        rep = pl.lint_merge(merged)
        self.assertFalse(rep["ok"])
        codes = _codes(rep["errors"])
        self.assertIn("placeholder", codes)
        self.assertIn("truncated-findings", codes)

    def test_dropped_child_lists_blocked_and_closed_open_connections_downgraded(self):
        children = self._children(findings_len_each=500)
        base_merged = {
            "covered_units": ["s001-u0001", "s001-u0002", "s001-u0003", "s001-u0004"],
            "findings": "综合四个单元梳理了制度约束与策略分歧。[s001-u0001][s001-u0002][s001-u0003][s001-u0004]",
            "conflicts": ["保留冲突。"],
            "limitations": ["保留局限。"],
            "open_connections": ["保留未闭合线索。"],
        }

        # Dropping conflicts -> error
        m_no_conf = dict(base_merged, conflicts=[])
        rep = pl.lint_merge(m_no_conf, child_inputs=children)
        self.assertFalse(rep["ok"])
        self.assertIn("dropped-child-list", _codes(rep["errors"]))
        self.assertEqual(rep["errors"][0]["target"], "conflicts")

        # Dropping limitations -> error
        m_no_lim = dict(base_merged, limitations=[])
        rep = pl.lint_merge(m_no_lim, child_inputs=children)
        self.assertFalse(rep["ok"])
        self.assertIn("dropped-child-list", _codes(rep["errors"]))
        self.assertEqual(rep["errors"][0]["target"], "limitations")

        # Dropping open_connections without closure note -> error
        m_no_open = dict(base_merged, open_connections=[])
        rep = pl.lint_merge(m_no_open, child_inputs=children)
        self.assertFalse(rep["ok"])
        self.assertIn("dropped-child-list", _codes(rep["errors"]))
        self.assertEqual(rep["errors"][0]["target"], "open_connections")

        # Dropping open_connections WITH explicit closure note in findings -> downgraded to warning
        m_closed_open = dict(
            base_merged,
            open_connections=[],
            findings="综合四个单元梳理了制度约束，前文账目线索已在本层闭合。[s001-u0001][s001-u0002][s001-u0003][s001-u0004]",
        )
        rep_warn = pl.lint_merge(m_closed_open, child_inputs=children)
        self.assertTrue(rep_warn["ok"])
        self.assertEqual(_codes(rep_warn["warnings"]), ["dropped-child-list"])
        self.assertEqual(rep_warn["warnings"][0]["target"], "open_connections")

    def test_missing_covered_units_threshold(self):
        # 5 covered units -> allowed missing = max(2, 5 // 20) = 2
        covered = [f"s001-u{i:04d}" for i in range(1, 6)]
        # Missing 3 (> 2) -> error
        bad = {
            "covered_units": covered,
            "findings": "合并结果仅提及前两个单元的结论，其余被遗漏。[s001-u0001][s001-u0002]",
            "conflicts": [],
            "limitations": [],
            "open_connections": [],
        }
        rep_bad = pl.lint_merge(bad)
        self.assertFalse(rep_bad["ok"])
        self.assertIn("missing-covered-units", _codes(rep_bad["errors"]))
        self.assertEqual(rep_bad["errors"][0]["missing_units"], ["s001-u0003", "s001-u0004", "s001-u0005"])

        # Missing 2 (<= 2) -> pass
        ok = dict(bad, findings="合并结果覆盖主要单元并说明边界。[s001-u0001][s001-u0002][s001-u0003]")
        self.assertTrue(pl.lint_merge(ok)["ok"])

    def test_severe_undercompression(self):
        children = self._children(findings_len_each=2500)  # total child_chars > 5000 >= 4000
        too_short = {
            "covered_units": ["s001-u0001", "s001-u0002", "s001-u0003", "s001-u0004"],
            "findings": "极短浓缩摘要，忽略绝大多数下级细节。[s001-u0001][s001-u0002][s001-u0003][s001-u0004]",
            "conflicts": ["保留冲突。"],
            "limitations": ["保留局限。"],
            "open_connections": ["保留线索。"],
        }
        rep = pl.lint_merge(too_short, child_inputs=children)
        self.assertFalse(rep["ok"])
        self.assertIn("severe-undercompression", _codes(rep["errors"]))

        # When child_chars < 4000, short merged findings should NOT trigger severe-undercompression
        small_children = self._children(findings_len_each=1000)  # ~2050 chars < 4000
        rep_small = pl.lint_merge(too_short, child_inputs=small_children)
        self.assertTrue(rep_small["ok"], msg=str(rep_small))


class TestSynthesisLint(unittest.TestCase):
    def setUp(self):
        self.sources = {
            "s001-u0001": "凡事必先查清实存底数，再定可行指标。若不核对边界而轻许诺言，后必生变。",
            "s001-u0002": "甲曾指出「先查存量再定指标」乃成事之基，切忌临阵改口。另有「外层原话含『内层真实子句』且完整记录」见于此段。",
            "s001-u0003": "补给线一旦拉长，原有调度次序就会失效，此时应当回撤至稳固节点重整。",
        }
        self.state = {"units": {uid: {"source": "s001"} for uid in self.sources}}

    def _loader(self, calls: list[str] | None = None):
        def load(uid: str) -> str:
            if calls is not None:
                calls.append(uid)
            return self.sources[uid]
        return load

    def test_clean_synthesis_passes_with_concept_labels_and_fictional_examples(self):
        calls: list[str] = []
        model = _make_synth_model()
        # Add a verified explicit quote on capability and nested verified quote in free text
        model["capabilities"][0]["quotes"] = [{"unit": "s001-u0001", "text": "先查清 实存底数，再定可行指标"}]
        # Examples also contain a quote verbatim from s001-u0003 (not in capability evidence) — MUST be skipped!
        model["examples"][0]["answer"] += " 示范对白提到「补给线一旦拉长，原有调度次序就会失效」仅用于演示。"

        rep = pl.lint_synthesis(model, self.state, self._loader(calls))
        self.assertTrue(rep["ok"], msg=str(rep))
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["warnings"], [])

    def test_placeholder_caught_across_synthesis_fields(self):
        model = _make_synth_model(core="核心框架待续。")
        model["examples"][0]["changed_answer"] = "此处变化推演 TODO 补充。"
        rep = pl.lint_synthesis(model, self.state, self._loader())
        self.assertFalse(rep["ok"])
        targets = [e["target"] for e in rep["errors"] if e["code"] == "placeholder"]
        self.assertIn("core", targets)
        self.assertIn("examples[ex-bounds].changed_answer", targets)

    def test_duplicate_evidence_and_primary_evidence_hygiene(self):
        # Duplicate in capability.evidence, primary_evidence, episode, habit, profile
        model = _make_synth_model()
        model["capabilities"][0]["evidence"] = ["s001-u0001", "s001-u0001"]
        model["capabilities"][0]["primary_evidence"] = ["s001-u0001", "s001-u0001"]
        model["episodes"][0]["evidence"] = ["s001-u0001", "s001-u0001"]
        model["habits"][0]["evidence"] = ["s001-u0001", "s001-u0001"]
        model["profile"]["evidence"] = ["s001-u0001", "s001-u0001"]
        rep = pl.lint_synthesis(model, self.state, self._loader())
        self.assertFalse(rep["ok"])
        dup_targets = [(e["target"], e["field"]) for e in rep["errors"] if e["code"] == "duplicate-evidence"]
        self.assertEqual(
            dup_targets,
            [
                ("check-bounds", "evidence"),
                ("check-bounds", "primary_evidence"),
                ("ep-bounds", "evidence"),
                ("habit-audit", "evidence"),
                ("PROFILE", "evidence"),
            ],
        )

        # Invalid primary_evidence: empty list
        model2 = _make_synth_model()
        model2["capabilities"][0]["primary_evidence"] = []
        rep2 = pl.lint_synthesis(model2, self.state, self._loader())
        self.assertFalse(rep2["ok"])
        self.assertIn("invalid-primary-evidence", _codes(rep2["errors"]))

        # Invalid primary_evidence: not a subset of evidence
        model3 = _make_synth_model()
        model3["capabilities"][0]["primary_evidence"] = ["s001-u0002"]
        rep3 = pl.lint_synthesis(model3, self.state, self._loader())
        self.assertFalse(rep3["ok"])
        self.assertIn("invalid-primary-evidence", _codes(rep3["errors"]))

        # Valid primary_evidence: non-empty subset -> passes
        model4 = _make_synth_model()
        model4["capabilities"][0]["evidence"] = ["s001-u0001", "s001-u0002"]
        model4["capabilities"][0]["primary_evidence"] = ["s001-u0001"]
        rep4 = pl.lint_synthesis(model4, self.state, self._loader())
        self.assertTrue(rep4["ok"], msg=str(rep4))

    def test_evidence_bloat_warning_and_mitigation(self):
        units = {f"s001-u{i:04d}": {"source": "s001"} for i in range(1, 26)}  # 25 units (>= 20)
        state_25 = {"units": units}
        sources_25 = {uid: f"第 {uid} 单元合成原文内容。" for uid in units}

        # 8/25 = 32% > 30% without primary_evidence -> warning
        model_bloat = _make_synth_model()
        model_bloat["capabilities"][0]["evidence"] = [f"s001-u{i:04d}" for i in range(1, 9)]
        rep = pl.lint_synthesis(model_bloat, state_25, sources_25.__getitem__)
        self.assertTrue(rep["ok"])
        self.assertIn("evidence-bloat", _codes(rep["warnings"]))

        # Same 8/25 WITH concise primary_evidence (<= 15) -> no warning
        model_ok = copy.deepcopy(model_bloat)
        model_ok["capabilities"][0]["primary_evidence"] = ["s001-u0001", "s001-u0002"]
        rep_ok = pl.lint_synthesis(model_ok, state_25, sources_25.__getitem__)
        self.assertTrue(rep_ok["ok"])
        self.assertNotIn("evidence-bloat", _codes(rep_ok["warnings"]))

        # Large primary_evidence (> 15) still warns
        model_big_pe = _make_synth_model()
        model_big_pe["capabilities"][0]["evidence"] = [f"s001-u{i:04d}" for i in range(1, 21)]
        model_big_pe["capabilities"][0]["primary_evidence"] = [f"s001-u{i:04d}" for i in range(1, 17)]
        rep_big_pe = pl.lint_synthesis(model_big_pe, state_25, sources_25.__getitem__)
        self.assertIn("evidence-bloat", _codes(rep_big_pe["warnings"]))

    def test_explicit_quotes_hit_misanchor_fabricated_and_not_in_evidence(self):
        # 1. unit not in evidence
        m1 = _make_synth_model()
        m1["capabilities"][0]["quotes"] = [{"unit": "s001-u0002", "text": "先查存量再定指标"}]
        rep1 = pl.lint_synthesis(m1, self.state, self._loader())
        self.assertFalse(rep1["ok"])
        self.assertEqual(rep1["errors"][0]["code"], "quote-unit-not-in-evidence")

        # 2. misanchored-quote (unit IS in evidence, but quote actually lives in s001-u0003)
        m2 = _make_synth_model()
        m2["capabilities"][0]["quotes"] = [{"unit": "s001-u0001", "text": "补给线一旦拉长，原有调度次序就会失效"}]
        rep2 = pl.lint_synthesis(m2, self.state, self._loader())
        self.assertFalse(rep2["ok"])
        self.assertEqual(rep2["errors"][0]["code"], "misanchored-quote")
        self.assertEqual(rep2["errors"][0]["actual_units"], ["s001-u0003"])

        # 3. fabricated-quote (not anywhere in book)
        m3 = _make_synth_model()
        m3["profile"]["quotes"] = [{"unit": "s001-u0001", "text": "全书根本没有出现过的虚构格言"}]
        rep3 = pl.lint_synthesis(m3, self.state, self._loader())
        self.assertFalse(rep3["ok"])
        self.assertEqual(rep3["errors"][0]["code"], "fabricated-quote")
        self.assertEqual(rep3["errors"][0]["target"], "PROFILE")

    def test_free_text_provable_misanchor_nested_quotes_and_explicit_fabricated(self):
        # Nested quote parser directly (including mismatched/unclosed inner quote recovery)
        spans = pl.extract_quotes("前文「外层原话含『内层真实子句』且完整记录」后文“另一段”")
        self.assertEqual([s[2] for s in spans], ["外层原话含『内层真实子句』且完整记录", "内层真实子句", "另一段"])
        recovered = pl.extract_quotes("「外层含未闭“引号但仍闭合」接着「后段正常引文」")
        self.assertEqual([s[2] for s in recovered], ["外层含未闭“引号但仍闭合", "后段正常引文"])

        # 1. Provable misanchor in free text (cites u0001, quote verbatim in u0002)
        m_mis = _make_synth_model()
        m_mis["capabilities"][0]["actions"] = ["执行时应牢记「先查存量再定指标」这一要求。"]
        rep_mis = pl.lint_synthesis(m_mis, self.state, self._loader())
        self.assertFalse(rep_mis["ok"])
        self.assertEqual(_codes(rep_mis["errors"]), ["provable-misanchor"])
        self.assertEqual(rep_mis["errors"][0]["quote"], "先查存量再定指标")
        self.assertEqual(rep_mis["errors"][0]["actual_units"], ["s001-u0002"])

        # 1b. Short non-verbatim outer wrapper containing a provable-misanchor inner quote
        m_inner_mis = _make_synth_model()
        m_inner_mis["capabilities"][0]["actions"] = ["提示「围绕『先查存量再定指标』展开」的策略。"]
        rep_inner_mis = pl.lint_synthesis(m_inner_mis, self.state, self._loader())
        self.assertFalse(rep_inner_mis["ok"])
        self.assertEqual(_codes(rep_inner_mis["errors"]), ["provable-misanchor"])
        self.assertEqual(rep_inner_mis["errors"][0]["quote"], "先查存量再定指标")
        self.assertEqual(rep_inner_mis["errors"][0]["actual_units"], ["s001-u0002"])

        # 2. Nested quote verified when citing the right unit -> passes
        m_nested_ok = _make_synth_model()
        m_nested_ok["capabilities"][0]["evidence"] = ["s001-u0002"]
        m_nested_ok["capabilities"][0]["actions"] = ["参考「外层原话含『内层真实子句』且完整记录」处理。"]
        calls: list[str] = []
        rep_nested_ok = pl.lint_synthesis(m_nested_ok, self.state, self._loader(calls))
        self.assertTrue(rep_nested_ok["ok"], msg=str(rep_nested_ok))
        # Lazy I/O check: only cited unit u0002 (and u0001 for episode/habit/profile if quoted) loaded; u0003 never loaded!
        self.assertNotIn("s001-u0003", calls)

        # 3. Nested quote misanchored when citing wrong unit -> single provable-misanchor with full outer quote
        m_nested_bad = _make_synth_model()
        m_nested_bad["capabilities"][0]["evidence"] = ["s001-u0001"]
        m_nested_bad["capabilities"][0]["actions"] = ["参考「外层原话含『内层真实子句』且完整记录」处理。"]
        rep_nested_bad = pl.lint_synthesis(m_nested_bad, self.state, self._loader())
        self.assertFalse(rep_nested_bad["ok"])
        self.assertEqual(_codes(rep_nested_bad["errors"]), ["provable-misanchor"])
        self.assertEqual(rep_nested_bad["errors"][0]["quote"], "外层原话含『内层真实子句』且完整记录")
        self.assertEqual(rep_nested_bad["errors"][0]["actual_units"], ["s001-u0002"])

        # 4. Explicit quote prefix + fabricated short quote -> unverified-explicit-quote
        for phrase in ("原文「完全编造的虚假原句」说明存在风险。", "原文中写道：「完全编造的虚假原句」", "书中称「完全编造的虚假原句」"):
            with self.subTest(phrase=phrase):
                m_exp = _make_synth_model()
                m_exp["episodes"][0]["problem"] = phrase
                rep_exp = pl.lint_synthesis(m_exp, self.state, self._loader())
                self.assertFalse(rep_exp["ok"])
                self.assertEqual(_codes(rep_exp["errors"]), ["unverified-explicit-quote"])
                self.assertEqual(rep_exp["errors"][0]["target"], "ep-bounds")

        # 5. Long fabricated quote (>= 20 chars) without explicit prefix -> unverified-explicit-quote
        m_long = _make_synth_model()
        m_long["habits"][0]["when"] = "出现「这是一段超过二十个字的疑似伪造原句而且全书找不到出处」时启动。"
        rep_long = pl.lint_synthesis(m_long, self.state, self._loader())
        self.assertFalse(rep_long["ok"])
        self.assertEqual(_codes(rep_long["errors"]), ["unverified-explicit-quote"])
        self.assertEqual(rep_long["errors"][0]["target"], "habit-audit")

        # 6. Concept label 6-19 chars without explicit prefix -> NEVER flagged (zero false positive)
        m_label = _make_synth_model()
        m_label["capabilities"][0]["actions"] = ["始终遵循「先立约、再计价、后兑现」的三步流程。"]
        rep_label = pl.lint_synthesis(m_label, self.state, self._loader())
        self.assertTrue(rep_label["ok"], msg=str(rep_label))
        self.assertEqual(rep_label["warnings"], [])

    def test_voice_mismatch_warning_positive_and_negative(self):
        model = _make_synth_model()
        model["capabilities"][0]["evidence"] = ["s001-u0001", "s001-u0002"]

        # Negative (warning): cap voice=author, all cited units have entries strictly in {character, narrator, quoted}
        rr_conflict = {
            "s001-u0001": {"entries": [{"type": "claim", "content": "人物甲自述。", "voice": "character"}]},
            "s001-u0002": {"entries": [{"type": "claim", "content": "旁白转述。", "voice": "narrator"},
                                        {"type": "claim", "content": "引述他人。", "voice": "quoted"}]},
        }
        rep_warn = pl.lint_synthesis(model, self.state, self._loader(), read_results=rr_conflict)
        self.assertTrue(rep_warn["ok"])
        self.assertEqual(_codes(rep_warn["warnings"]), ["voice-mismatch"])

        # Positive: at least one entry has voice=author -> no warning
        rr_mixed = copy.deepcopy(rr_conflict)
        rr_mixed["s001-u0002"]["entries"].append({"type": "method", "content": "作者直述。", "voice": "author"})
        rep_ok = pl.lint_synthesis(model, self.state, self._loader(), read_results=rr_mixed)
        self.assertEqual(rep_ok["warnings"], [])

        # Positive: one cited unit has empty entries -> no warning
        rr_empty = {
            "s001-u0001": {"entries": [{"type": "claim", "content": "人物甲自述。", "voice": "character"}]},
            "s001-u0002": {"entries": []},
        }
        rep_empty = pl.lint_synthesis(model, self.state, self._loader(), read_results=rr_empty)
        self.assertEqual(rep_empty["warnings"], [])

        # Positive: capability voice != author -> no warning
        model_char = copy.deepcopy(model)
        model_char["capabilities"][0]["voice"] = "character"
        rep_char = pl.lint_synthesis(model_char, self.state, self._loader(), read_results=rr_conflict)
        self.assertEqual(rep_char["warnings"], [])


class TestLintStageAndFeedback(unittest.TestCase):
    def test_lint_stage_dispatch_and_unknown_stage(self):
        rep_read = pl.lint_stage("read", _make_read_result(findings="含占位符 TODO 的阅读结果。"), source_text="合成原文。")
        self.assertFalse(rep_read["ok"])
        self.assertEqual(rep_read["errors"][0]["stage"], "read")

        rep_merge = pl.lint_stage("merge", {"covered_units": ["s001-u0001"], "findings": "合并结果待续。"})
        self.assertFalse(rep_merge["ok"])
        self.assertEqual(rep_merge["errors"][0]["stage"], "merge")

        sources = {"s001-u0001": "第一单元原文。", "s001-u0002": "第二单元包含「关键原句超过六字」的记录。"}
        state = {"units": {u: {} for u in sources}}
        model = _make_synth_model()
        model["capabilities"][0]["actions"] = ["引用「关键原句超过六字」作为依据。"]

        rep_synth = pl.lint_stage("synthesize", model, state=state, source_loader=sources.__getitem__)
        self.assertFalse(rep_synth["ok"])
        self.assertEqual(rep_synth["errors"][0]["stage"], "synthesize")
        self.assertEqual(rep_synth["errors"][0]["code"], "provable-misanchor")

        rep_detail = pl.lint_stage("synthesize-detail", model, state=state, source_loader=sources.__getitem__)
        self.assertFalse(rep_detail["ok"])
        self.assertEqual(rep_detail["errors"][0]["stage"], "synthesize-detail")
        self.assertEqual(rep_detail["errors"][0]["code"], "provable-misanchor")

        rep_unknown = pl.lint_stage("review", {"verdict": "pass"})
        self.assertEqual(rep_unknown, {"ok": True, "errors": [], "warnings": []})

    def test_format_lint_feedback(self):
        self.assertEqual(pl.format_lint_feedback({"ok": True, "errors": [], "warnings": []}), "")

        report = {
            "ok": False,
            "errors": [
                {
                    "code": "provable-misanchor",
                    "stage": "synthesize",
                    "target": "check-bounds",
                    "message": "引文错挂单元",
                    "quote": "先查存量再定指标",
                    "actual_units": ["s001-u0002"],
                }
            ],
            "warnings": [
                {
                    "code": "voice-mismatch",
                    "stage": "synthesize",
                    "target": "check-bounds",
                    "message": "声音层冲突",
                }
            ],
        }
        feedback = pl.format_lint_feedback(report)
        self.assertIn("provable-misanchor", feedback)
        self.assertIn("check-bounds", feedback)
        self.assertIn("先查存量再定指标", feedback)
        self.assertIn("s001-u0002", feedback)
        self.assertIn("voice-mismatch", feedback)

        warn_only = pl.format_lint_feedback({"ok": True, "errors": [], "warnings": report["warnings"]})
        self.assertIn("通过", warn_only)
        self.assertIn("voice-mismatch", warn_only)


if __name__ == "__main__":
    unittest.main()
