# -*- coding: utf-8 -*-
"""worker_schema 各阶段结构化输出合同：包裹应答形状，且不给答题侧泄漏多余字段。"""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tests"))
from book_skill_common import ContractError, digest, tree_hashes  # noqa: E402
import distill_skill as ds  # noqa: E402
from production_common import VERSION, atomic_json  # noqa: E402
from support.production import model as sample_model  # noqa: E402
import worker_schema as ws  # noqa: E402


class WorkerSchemaStages(unittest.TestCase):
    def test_read_and_merge_require_observation_shape(self):
        for stage in ("read", "merge"):
            schema = ws.for_packet({"stage": stage})
            self.assertEqual(set(schema["properties"]),
                             {"covered_units", "findings", "limitations", "open_connections"})
            self.assertEqual(set(schema["required"]),
                             {"covered_units", "findings", "limitations", "open_connections"})
            self.assertFalse(schema["additionalProperties"])

    def test_answer_packet_schema_is_answer_only(self):
        schema = ws.for_packet({"conversation": [{"role": "user", "content": "synthetic"}]})
        self.assertEqual(set(schema["properties"]), {"answer"})
        self.assertFalse(schema["additionalProperties"])

    def test_review_packet_schema_is_dimensions_only(self):
        schema = ws.for_packet({"rubric": "synthetic", "answers": ["synthetic"]})
        self.assertEqual(set(schema["properties"]), {"dimensions", "hard_failures"})
        self.assertEqual(set(schema["properties"]["dimensions"]["properties"]),
                         {"fidelity", "application", "utility"})
        score = schema["properties"]["dimensions"]["properties"]["utility"]
        self.assertEqual(score["properties"]["score"]["minimum"], 0)
        self.assertEqual(score["properties"]["score"]["maximum"], 3)

    def test_unknown_packet_has_no_schema(self):
        self.assertIsNone(ws.for_packet({"stage": "bogus"}))
        self.assertIsNone(ws.for_packet({}))

    def test_read_v3_adds_chapter_coverage_while_read_v2_unchanged(self):
        v2 = ws.for_packet({"stage": "read", "output_contract": "read/2", "entry_types": ["principle", "other"]})
        self.assertNotIn("chapter_coverage", v2["properties"])
        self.assertEqual(set(v2["required"]),
                         {"covered_units", "findings", "limitations", "open_connections", "entries", "risk_flags"})

        v3 = ws.for_packet({"stage": "read", "output_contract": "read/3", "entry_types": ["principle", "other"]})
        self.assertEqual(set(v3["properties"]),
                         {"covered_units", "findings", "limitations", "open_connections", "entries", "risk_flags",
                          "chapter_coverage"})
        self.assertEqual(set(v3["required"]), set(v3["properties"]))
        self.assertEqual(v3["properties"]["chapter_coverage"], {"type": "array", "items": {"type": "string"}})
        self.assertFalse(v3["additionalProperties"])

    def test_synthesize_plan_v1_skeleton_schema(self):
        schema = ws.for_packet({"stage": "synthesize-plan", "output_contract": "synthesize-plan/1"})
        expected = {
            "schema_version", "description", "core", "uses", "inputs", "limits", "procedures",
            "capabilities", "planned_examples", "planned_episodes", "planned_habits", "needs_profile",
        }
        self.assertEqual(set(schema["properties"]), expected)
        self.assertEqual(set(schema["required"]), expected)
        self.assertEqual(schema["properties"]["schema_version"]["enum"], ["synthesize-plan/1"])
        self.assertEqual(schema["properties"]["needs_profile"], {"type": "boolean"})
        cap = schema["properties"]["capabilities"]["items"]
        self.assertIn("primary_evidence", cap["required"])
        self.assertEqual(cap["properties"]["primary_evidence"], {"type": "array", "items": {"type": "string"}})
        self.assertEqual(set(schema["properties"]["planned_examples"]["items"]["required"]),
                         {"id", "capabilities", "focus"})
        self.assertEqual(set(schema["properties"]["planned_episodes"]["items"]["required"]),
                         {"id", "capabilities", "evidence"})
        self.assertEqual(set(schema["properties"]["planned_habits"]["items"]["required"]),
                         {"id", "name", "evidence"})
        self.assertFalse(schema["additionalProperties"])

    def test_synthesize_detail_schema_features_and_v052_compatibility(self):
        base = ws.for_packet({
            "stage": "synthesize",
            "output_contract": "distilled-capability/2",
            "product": {"profiles": ["thought", "expression"]},
        })
        base_cap = base["properties"]["capabilities"]["items"]
        self.assertNotIn("primary_evidence", base_cap["properties"])
        self.assertNotIn("quotes", base_cap["properties"])
        self.assertNotIn("quotes", base["properties"]["episodes"]["items"]["properties"])
        self.assertNotIn("quotes", base["properties"]["habits"]["items"]["properties"])
        self.assertNotIn("quotes", base["properties"]["profile"]["properties"])

        detail = ws.for_packet({
            "stage": "synthesize-detail",
            "output_contract": "distilled-capability/2",
            "schema_features": ["primary_evidence", "quotes"],
            "product": {"profiles": ["thought", "expression"]},
        })
        cap = detail["properties"]["capabilities"]["items"]
        self.assertIn("primary_evidence", cap["required"])
        self.assertIn("quotes", cap["required"])
        quote_item = cap["properties"]["quotes"]["items"]
        self.assertEqual(set(quote_item["properties"]), {"unit", "text"})
        self.assertEqual(set(quote_item["required"]), {"unit", "text"})
        self.assertFalse(quote_item["additionalProperties"])
        self.assertIn("quotes", detail["properties"]["episodes"]["items"]["required"])
        self.assertIn("quotes", detail["properties"]["habits"]["items"]["required"])
        self.assertIn("quotes", detail["properties"]["profile"]["required"])

        only_primary = ws.for_packet({
            "stage": "synthesize-detail",
            "output_contract": "distilled-capability/2",
            "schema_features": ["primary_evidence"],
        })
        self.assertIn("primary_evidence", only_primary["properties"]["capabilities"]["items"]["required"])
        self.assertNotIn("quotes", only_primary["properties"]["capabilities"]["items"]["properties"])

    def test_review_v3_and_dual_track_schemas_preserve_legacy(self):
        legacy_model = {"capabilities": [{"id": "c1"}], "examples": [{"id": "e1"}]}

        legacy_v1 = ws.for_packet({"stage": "review", "inputs": {"synthesize": legacy_model}})
        self.assertEqual(set(legacy_v1["properties"]), {"verdict", "decisions", "issues", "coverage_assessment"})

        legacy_v2 = ws.for_packet({
            "stage": "review",
            "output_contract": "review/2",
            "inputs": {"synthesize": legacy_model},
        })
        self.assertEqual(set(legacy_v2["properties"]),
                         {"verdict", "decisions", "issues", "coverage_assessment", "repairs"})
        self.assertEqual(set(legacy_v2["properties"]["repairs"]["items"]["properties"]),
                         {"stage", "targets", "problem"})

        legacy_part = ws.for_packet({
            "stage": "review-part",
            "output_contract": "review-part/1",
            "decision_ids": ["c1"],
            "inputs": {"synthesize": legacy_model},
        })
        self.assertEqual(set(legacy_part["properties"]), {"decisions", "issues", "coverage_assessment", "repairs"})

        rev_v3 = ws.for_packet({
            "stage": "review",
            "output_contract": "review/3",
            "decision_ids": ["c1", "e1"],
        })
        self.assertEqual(set(rev_v3["properties"]),
                         {"verdict", "decisions", "blocking_issues", "advisory_notes", "repairs",
                          "coverage_assessment"})
        rep_item = rev_v3["properties"]["repairs"]["items"]
        self.assertEqual(set(rep_item["required"]), {"stage", "targets", "category", "severity", "problem"})
        self.assertEqual(rep_item["properties"]["category"]["enum"], list(ds.REPAIR_CATEGORIES))
        self.assertEqual(rep_item["properties"]["severity"]["enum"], list(ds.SEVERITIES))
        self.assertEqual(set(ds.BLOCKING_CATEGORIES) | set(ds.ADVISORY_CATEGORIES), set(ds.REPAIR_CATEGORIES))
        self.assertFalse(set(ds.BLOCKING_CATEGORIES) & set(ds.ADVISORY_CATEGORIES))

        rev_part_v2 = ws.for_packet({
            "stage": "review-part",
            "output_contract": "review-part/2",
            "decision_ids": ["c1"],
        })
        self.assertEqual(set(rev_part_v2["properties"]),
                         {"decisions", "blocking_issues", "advisory_notes", "repairs", "coverage_assessment"})

        target = ws.for_packet({
            "stage": "review-target",
            "output_contract": "review-target/1",
            "decision_ids": ["c1"],
        })
        self.assertEqual(set(target["properties"]),
                         {"decisions", "blocking_issues", "advisory_notes", "repairs", "coverage_assessment"})
        self.assertEqual(set(target["properties"]["decisions"]["required"]), {"c1"})
        self.assertEqual(target["properties"]["repairs"]["items"]["properties"]["category"]["enum"],
                         list(ds.REPAIR_CATEGORIES))

        coverage = ws.for_packet({
            "stage": "review-coverage",
            "output_contract": "review-coverage/1",
        })
        self.assertEqual(set(coverage["properties"]),
                         {"blocking_issues", "advisory_notes", "repairs", "coverage_assessment"})
        self.assertNotIn("decisions", coverage["properties"])
        self.assertNotIn("verdict", coverage["properties"])
        self.assertEqual(coverage["properties"]["repairs"]["items"]["properties"]["severity"]["enum"],
                         ["blocking", "advisory"])


class DistillSkillV06Contracts(unittest.TestCase):
    units = ["s001-u0001", "s001-u0002", "s001-u0003"]

    def _package_manifest(self, root, synthesis, product):
        sources = [{"id": "s001", "role": "synthetic", "period": "v1"}]
        atomic_json(root / "references/capabilities.json",
                    {"product": product, "sources": sources, "units": list(self.units), "model": synthesis})
        files = tree_hashes(root)
        build_id = digest(files)
        manifest = {
            "schema_version": ds.SCHEMA_V2,
            "version": VERSION,
            "build_id": build_id,
            "files": files,
            "product": product,
            "source_scope": sources,
            "dependencies": [],
            "acceptance": "trial-unverified",
            "profiles": product["profiles"],
            "inputs": synthesis["inputs"],
            "assets": sorted(p for p in files if p.startswith("references/") and p != "references/capabilities.json"),
        }
        atomic_json(root / "book-workflow-manifest.json", manifest)

    def test_validate_model_primary_evidence_and_quotes_positive_and_negative(self):
        data = sample_model(self.units, ("thought", "expression"))
        data["capabilities"][0]["evidence"] = ["s001-u0001", "s001-u0002"]
        data["capabilities"][0]["primary_evidence"] = ["s001-u0001"]
        data["capabilities"][0]["quotes"] = [{"unit": "s001-u0001", "text": "Conditions precede conclusions."}]
        data["episodes"][0]["quotes"] = [{"unit": "s001-u0001", "text": "Classify reversibility first."}]
        data["habits"][0]["quotes"] = []
        data["profile"]["quotes"] = [{"unit": "s001-u0001", "text": "Short sentence."}]
        ds.validate_model(data, self.units, ["thought", "expression"])

        bad_primary = copy.deepcopy(data)
        bad_primary["capabilities"][0]["primary_evidence"] = ["s001-u0003"]
        with self.assertRaisesRegex(ContractError, "primary_evidence: must be subset of evidence"):
            ds.validate_model(bad_primary, self.units, ["thought", "expression"])

        empty_primary = copy.deepcopy(data)
        empty_primary["capabilities"][0]["primary_evidence"] = []
        with self.assertRaises(ContractError):
            ds.validate_model(empty_primary, self.units, ["thought", "expression"])

        bad_cap_quote = copy.deepcopy(data)
        bad_cap_quote["capabilities"][0]["quotes"] = [{"unit": "s001-u0003", "text": "Out of capability evidence."}]
        with self.assertRaises(ContractError):
            ds.validate_model(bad_cap_quote, self.units, ["thought", "expression"])

        blank_quote_text = copy.deepcopy(data)
        blank_quote_text["capabilities"][0]["quotes"] = [{"unit": "s001-u0001", "text": "   "}]
        with self.assertRaises(ContractError):
            ds.validate_model(blank_quote_text, self.units, ["thought", "expression"])

        for asset_field in ("episodes", "habits"):
            bad_asset_quote = copy.deepcopy(data)
            bad_asset_quote[asset_field][0]["quotes"] = [{"unit": "s001-u0002", "text": "Not in asset evidence."}]
            with self.assertRaises(ContractError, msg=asset_field):
                ds.validate_model(bad_asset_quote, self.units, ["thought", "expression"])

        bad_profile_quote = copy.deepcopy(data)
        bad_profile_quote["profile"]["quotes"] = [{"unit": "s001-u0002", "text": "Not in profile evidence."}]
        with self.assertRaises(ContractError):
            ds.validate_model(bad_profile_quote, self.units, ["thought", "expression"])

    def test_render_v2_routing_table_sanitization_navigation_and_verify(self):
        data = sample_model(self.units, ("thought", "expression"))
        data["capabilities"][0]["name"] = "Conditional | Evidence\nCheck"
        data["capabilities"][0]["trigger"] = "Uncertain | reversible\nchoice"
        product = {
            "id": "synthetic-v06",
            "object": "book",
            "title": "Synthetic v0.6",
            "period": "v1",
            "purpose": "Routing table contract",
            "profiles": ["thought", "expression"],
        }
        with tempfile.TemporaryDirectory(prefix="distill-v06-") as d:
            root = Path(d)
            (root / "references").mkdir()
            ds._render_v2(root, data, product)
            self._package_manifest(root, data, product)
            ds.verify(root)
            skill_md = (root / "SKILL.md").read_text(encoding="utf-8")
            core_pos = skill_md.index("## 能力核心")
            route_pos = skill_md.index("## 能力路由")
            use_pos = skill_md.index("## 运用")
            self.assertLess(core_pos, route_pos)
            self.assertLess(route_pos, use_pos)
            self.assertIn("| 能力 | 触发条件 | 声音与边界 |", skill_md)
            expected_row = (
                "| `conditional` Conditional \\| Evidence Check | Uncertain \\| reversible choice | "
                f"author；{ds.REALITY_TEXT['method-or-viewpoint']} |"
            )
            self.assertIn(expected_row, skill_md)
            for ref in ("references/abilities.md", "references/examples.md", "references/episodes.md",
                        "references/habits.md", "references/PROFILE.md"):
                self.assertIn(ref, skill_md)

        # Knowledge-only package omits ungenerated optional asset links and still verifies.
        k_data = sample_model(self.units, ("knowledge",))
        k_product = {**product, "id": "synthetic-k", "profiles": ["knowledge"]}
        with tempfile.TemporaryDirectory(prefix="distill-k-") as d:
            root = Path(d)
            (root / "references").mkdir()
            ds._render_v2(root, k_data, k_product)
            self._package_manifest(root, k_data, k_product)
            ds.verify(root)
            skill_md = (root / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("## 能力路由", skill_md)
            self.assertIn("references/abilities.md", skill_md)
            self.assertIn("references/examples.md", skill_md)
            for optional_ref in ("references/episodes.md", "references/habits.md", "references/PROFILE.md"):
                self.assertNotIn(optional_ref, skill_md)

            # Backward compatibility: a pre-0.6.0 v2 package without "## 能力路由" still passes verify().
            legacy_skill = skill_md.split("## 能力路由")[0] + "## 运用" + skill_md.split("## 运用", 1)[1]
            (root / "SKILL.md").write_text(legacy_skill, encoding="utf-8")
            (root / "book-workflow-manifest.json").unlink()
            self._package_manifest(root, k_data, k_product)
            ds.verify(root)


if __name__ == "__main__":
    unittest.main()
