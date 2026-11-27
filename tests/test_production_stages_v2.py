# -*- coding: utf-8 -*-
"""Unit and contract tests for stage-modules/2 capabilities in bridge/production_stages.py.

All fixtures are original synthetic data isolated in temporary directories; zero network,
zero LLM calls, zero dependency on real book manuscripts.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tests"))

from book_skill_common import ContractError, digest, engine_hash  # noqa: E402
import distill_skill as ds  # noqa: E402
from production_common import atomic_json, file_hash  # noqa: E402
import production_stages as stages  # noqa: E402
import worker_schema as ws  # noqa: E402


def _exec(session: str) -> dict:
    return {"session_id": session, "host": "synthetic-test", "model": "no-model"}


def _write_task_result(root: Path, state: dict, tid: str, result: dict, session: str) -> str:
    rel = f"attempts/{tid}/{session}/result.json"
    env = {
        "task_id": tid,
        "input_hash": digest({"tid": tid, "session": session}),
        "executor": _exec(session),
        "result": result,
        "error": None,
        "elapsed_seconds": 0.1,
        "usage": {"tokens": None, "cost": None},
    }
    atomic_json(root / rel, env)
    t = state["tasks"][tid]
    t["status"] = "done"
    t["output"] = rel
    t["output_hash"] = file_hash(root / rel)
    return t["output_hash"]


def _make_state(
    root: Path,
    unit_texts: list[str],
    *,
    profiles: list[str] | None = None,
    genres: list[str] | None = None,
    policy: dict | None = None,
    prompts: Path | None = None,
    with_merge: bool = True,
    with_plan: bool = False,
) -> dict:
    """Create a self-contained synthetic state with real source snapshots and unit locators."""
    body = "".join(unit_texts)
    text_sha = digest(body.encode())
    snap_rel = f"sources/s001-{text_sha}.txt"
    snap_path = root / snap_rel
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(body, encoding="utf-8")

    index = stages.position_index(body)
    source = {
        "id": "s001",
        "path": str(snap_path),
        "snapshot": snap_rel,
        "role": "synthetic",
        "period": "v1",
        "raw_sha256": file_hash(snap_path),
        "text_sha256": text_sha,
    }
    if genres is not None:
        source["genres"] = list(genres)

    units = {}
    tasks = {}
    offset = 0
    for i, chunk in enumerate(unit_texts, 1):
        uid = f"s001-u{i:04}"
        end = offset + len(chunk)
        units[uid] = {
            "source": "s001",
            "start": offset,
            "end": end,
            "sha256": digest(chunk.encode()),
            "locator": stages.locate(body, index, offset, end),
        }
        tasks[uid] = {"kind": "read", "deps": [], "status": "queued", "attempts": 0, "unit": uid}
        offset = end

    read_ids = list(units)
    top_deps = list(read_ids)
    if with_merge and len(read_ids) >= 2:
        tasks["merge-0-0"] = {"kind": "merge", "deps": list(read_ids), "status": "queued", "attempts": 0}
        top_deps = ["merge-0-0"]

    tasks["audit"] = {"kind": "audit", "deps": list(read_ids), "status": "queued", "attempts": 0, "mode": "python"}
    gate = list(top_deps) + ["audit"]
    tasks["ledger"] = {"kind": "ledger", "deps": list(gate), "status": "queued", "attempts": 0, "mode": "python"}
    if with_plan:
        tasks["synthesize-plan"] = {"kind": "synthesize-plan", "deps": list(gate), "status": "queued", "attempts": 0}
        tasks["synthesize"] = {"kind": "synthesize", "deps": list(gate) + ["synthesize-plan"], "status": "queued", "attempts": 0}
    else:
        tasks["synthesize"] = {"kind": "synthesize", "deps": list(gate), "status": "queued", "attempts": 0}
    tasks["review"] = {"kind": "review", "deps": ["synthesize"], "status": "queued", "attempts": 0}
    tasks["build"] = {"kind": "build", "deps": ["synthesize", "review"], "status": "queued", "attempts": 0, "mode": "python"}

    product = {
        "id": "synthetic-v2",
        "object": "book",
        "title": "Synthetic Book V2",
        "period": "v1",
        "purpose": "Stage v2 unit contract verification",
        "profiles": list(profiles or ["knowledge"]),
    }
    if genres is not None:
        product["genres"] = list(genres)

    default_policy = {
        "chunk_chars": 10000,
        "merge_fanout": 6,
        "max_attempts": 2,
        "max_calls": 100,
        "max_input_chars": 250000,
        "part_input_chars": 200000,
        "max_total_input_chars": 1500000,
        "timeout_seconds": 600,
        "lease_seconds": 660,
        "max_seconds": 7200,
        "parallel": 2,
        "max_repair_rounds": 2,
    }
    if policy:
        default_policy.update(policy)

    return {
        "schema_version": "book-production/1",
        "workflow_version": "0.6.0",
        "fingerprint_scheme": 2,
        "intake": 2,
        "target_tier": "L2",
        "host": "test",
        "product": product,
        "prompts": str((prompts or stages.MODULES_V2).resolve()),
        "policy": default_policy,
        "sources": [source],
        "units": units,
        "tasks": tasks,
        "source_snapshot_hash": digest([source]),
        "usage": {"calls": 0, "input_chars": 0, "elapsed_seconds": 0},
        "events": [],
    }


def _read_v3_result(
    uid: str,
    *,
    findings: str | None = None,
    entries: list[dict] | None = None,
    risk_flags: list[str] | None = None,
    chapter_coverage: list[str] | None = None,
) -> dict:
    return {
        "covered_units": [uid],
        "findings": findings or f"Synthetic finding for {uid}: separate reversible choices from irreversible ones ({uid}).",
        "entries": entries if entries is not None else [
            {
                "type": "principle",
                "content": f"Reversible choices in {uid} allow small trials before irreversible commitment.",
                "voice": "author",
                "status": "explicit",
                "reality": "method-or-viewpoint",
            }
        ],
        "risk_flags": list(risk_flags or []),
        "limitations": [],
        "open_connections": [],
        "chapter_coverage": list(chapter_coverage if chapter_coverage is not None else [f"Chapter for {uid}"]),
    }


def _two_cap_model(units: list[str], *, cap_a_cond: str = "Reversible budget only") -> dict:
    assert len(units) >= 4
    u_a = units[: len(units) // 2]
    u_b = units[len(units) // 2 :]
    return {
        "schema_version": ds.MODEL_SCHEMA_V2,
        "description": "Synthetic two-capability model for v2 stage testing.",
        "core": "Separate reversible pilots from irreversible commitments and track explicit boundaries.",
        "uses": ["Decide pilot vs verification"],
        "inputs": ["User scenario and reversibility constraints"],
        "limits": ["Synthetic test fixture only"],
        "capabilities": [
            {
                "id": "cap-a",
                "kind": "knowledge",
                "name": "Reversible Trial Gate",
                "trigger": "Uncertain choice with bounded cost",
                "actions": ["Run bounded pilot", "Measure observable signal"],
                "conditions": [cap_a_cond],
                "changes": ["Switch to external verification when cost turns irreversible"],
                "evidence": list(u_a),
                "primary_evidence": list(u_a[:2]),
                "epistemic_status": "reconstructed",
                "voice": "author",
                "reality": "method-or-viewpoint",
            },
            {
                "id": "cap-b",
                "kind": "knowledge",
                "name": "Boundary Ledger Check",
                "trigger": "Competing claims across chapters",
                "actions": ["Separate voice layers", "Record unresolved conflicts"],
                "conditions": ["Multiple sources or speakers present"],
                "changes": ["Keep single-voice record when only author speaks"],
                "evidence": list(u_b),
                "primary_evidence": list(u_b[:2]),
                "epistemic_status": "reconstructed",
                "voice": "author",
                "reality": "method-or-viewpoint",
            },
        ],
        "examples": [
            {
                "id": "ex-a",
                "capabilities": ["cap-a"],
                "task": "Should the shop extend evening hours for one week?",
                "answer": "Run a one-week reversible pilot and measure nightly margin.",
                "changed_task": "A three-year non-cancellable lease is required first.",
                "changed_answer": "Cost is irreversible; collect external foot-traffic evidence instead of piloting.",
                "origin": "synthetic",
            },
            {
                "id": "ex-b",
                "capabilities": ["cap-b"],
                "task": "How should quoted opponent views be summarized?",
                "answer": "Keep quoted voice distinct from author conclusions and log conflict.",
                "changed_task": "Only the author states a single operational rule.",
                "changed_answer": "Record as author method without fabricating a conflict.",
                "origin": "synthetic",
            },
        ],
        "episodes": [],
        "habits": [],
        "procedures": {"status": "not_applicable", "reason": "Explanatory capability only."},
    }


def _complete_reads_and_merge(root: Path, state: dict, *, entry_fn=None) -> None:
    uids = list(state["units"])
    for idx, uid in enumerate(uids):
        res = entry_fn(idx, uid) if entry_fn else _read_v3_result(uid)
        stages.validate_result(root, state, uid, res, _exec(f"reader-{idx}"))
        _write_task_result(root, state, uid, res, f"reader-{idx}")
    if "merge-0-0" in state["tasks"]:
        merge_res = {
            "covered_units": list(uids),
            "findings": "Merged findings across " + ", ".join(uids) + ".",
            "conflicts": [],
            "limitations": [],
            "open_connections": [],
        }
        stages.validate_result(root, state, "merge-0-0", merge_res, _exec("merger-0"))
        _write_task_result(root, state, "merge-0-0", merge_res, "merger-0")


class ModuleVersionAndChunkingTests(unittest.TestCase):
    """Capability 1 & Q1: module version compatibility, genre defaults, smart_chunks."""

    def test_module_version_detection_and_output_contracts(self):
        self.assertEqual(stages.MODULES, stages.MODULES_V1)
        self.assertTrue(stages.MODULES_V1.is_file())
        self.assertTrue(stages.MODULES_V2.is_file())

        st_v1 = {"prompts": str(stages.MODULES_V1)}
        st_v2 = {"prompts": str(stages.MODULES_V2)}
        st_legacy = {"prompts": str(stages.LEGACY_PROMPTS)}

        self.assertFalse(stages.is_v2_modules(st_v1))
        self.assertFalse(stages.legacy(st_v1))
        self.assertEqual(stages.output_contract(st_v1, "read"), "read/2")
        self.assertEqual(stages.output_contract(st_v1, "review"), "review/2")
        self.assertEqual(stages.output_contract(st_v1, "review-part"), "review-part/1")

        self.assertTrue(stages.is_v2_modules(st_v2))
        self.assertFalse(stages.legacy(st_v2))
        self.assertEqual(stages.output_contract(st_v2, "read"), "read/3")
        self.assertEqual(stages.output_contract(st_v2, "merge"), "merge/2")
        self.assertEqual(stages.output_contract(st_v2, "audit-part"), "audit/1")
        self.assertEqual(stages.output_contract(st_v2, "synthesize-plan"), "synthesize-plan/1")
        self.assertEqual(stages.output_contract(st_v2, "synthesize"), ds.MODEL_SCHEMA_V2)
        self.assertEqual(stages.output_contract(st_v2, "review"), "review/3")
        self.assertEqual(stages.output_contract(st_v2, "review-part"), "review-part/2")
        self.assertEqual(stages.output_contract(st_v2, "review-target"), "review-target/1")
        self.assertEqual(stages.output_contract(st_v2, "review-coverage"), "review-coverage/1")
        self.assertEqual(stages.stage_module(st_v2, "review-target")["version"], "review-target/1")
        self.assertEqual(stages.stage_module(st_v2, "review-coverage")["version"], "review-coverage/1")
        self.assertEqual(stages.stage_module(st_v2, "synthesize-plan")["version"], "synthesize-plan/1")

        self.assertFalse(stages.is_v2_modules(st_legacy))
        self.assertTrue(stages.legacy(st_legacy))

    def test_default_chunk_chars_by_genre_and_profile(self):
        v2_data = stages.load(stages.MODULES_V2)
        self.assertEqual(stages.GENRE_CHUNK_DEFAULTS["serial"], 100000)
        self.assertEqual(stages.GENRE_CHUNK_DEFAULTS["narrative"], 15000)
        self.assertEqual(stages.GENRE_CHUNK_DEFAULTS["argument"], 10000)

        self.assertEqual(stages.default_chunk_chars({"genres": ["serial"], "profiles": ["narrative"]}, None, v2_data), 100000)
        self.assertEqual(stages.default_chunk_chars({"genres": ["narrative"], "profiles": ["narrative"]}, None, v2_data), 15000)
        self.assertEqual(stages.default_chunk_chars({"genres": ["argument"], "profiles": ["thought"]}, None, v2_data), 10000)
        # Multi-genre takes max across product and sources.
        self.assertEqual(
            stages.default_chunk_chars({"genres": ["argument"], "profiles": ["thought"]}, [{"genres": ["serial"]}], v2_data),
            100000,
        )
        # Falls back to profile_genres when genres are omitted.
        self.assertEqual(stages.default_chunk_chars({"profiles": ["narrative"]}, None, v2_data), 15000)
        self.assertEqual(stages.default_chunk_chars({"profiles": ["knowledge"]}, None, v2_data), 10000)

    def test_smart_chunks_prefers_headings_and_stays_contiguous(self):
        ch1 = "第一章 开端\n" + ("甲" * 80 + "\n") * 10
        ch2 = "第二章 转折\n" + ("乙" * 80 + "\n") * 10
        ch3 = "第三章 收束\n" + ("丙" * 80 + "\n") * 10
        body = ch1 + ch2 + ch3
        limit = 820  # ch1 length is ~816, so ch2 heading lands inside [0.65*limit, 1.10*limit]

        pieces = list(stages.smart_chunks(body, limit))
        self.assertGreaterEqual(len(pieces), 3)
        # Contiguous 0..len(body) with zero gaps or overlaps.
        self.assertEqual(pieces[0][0], 0)
        self.assertEqual(pieces[-1][1], len(body))
        for (s1, e1, t1), (s2, e2, t2) in zip(pieces, pieces[1:]):
            self.assertEqual(e1, s2)
            self.assertEqual(t1, body[s1:e1])
            self.assertEqual(t2, body[s2:e2])
        self.assertEqual("".join(t for _, _, t in pieces), body)
        # Chapter 2 and Chapter 3 start cleanly at chunk boundaries!
        self.assertTrue(pieces[1][2].startswith("第二章 转折"))
        self.assertTrue(pieces[2][2].startswith("第三章 收束"))

    def test_smart_chunks_fallbacks_blank_line_newline_and_hard_cut(self):
        # Blank line fallback
        para_body = ("A" * 120 + "\n\n") * 6
        parts = list(stages.smart_chunks(para_body, 200))
        self.assertEqual("".join(t for _, _, t in parts), para_body)
        self.assertTrue(all(a[1] == b[0] for a, b in zip(parts, parts[1:])))
        self.assertTrue(parts[0][2].endswith("\n\n"))

        # Single newline fallback
        line_body = ("B" * 60 + "\n") * 10
        parts2 = list(stages.smart_chunks(line_body, 150))
        self.assertEqual("".join(t for _, _, t in parts2), line_body)
        self.assertTrue(parts2[0][2].endswith("\n"))

        # Hard cut fallback when no newlines exist
        solid = "X" * 530
        parts3 = list(stages.smart_chunks(solid, 200))
        self.assertEqual([(s, e) for s, e, _ in parts3], [(0, 200), (200, 400), (400, 530)])
        self.assertEqual("".join(t for _, _, t in parts3), solid)

        with self.assertRaises(ContractError):
            list(stages.smart_chunks("abc", 0))

    def test_smart_chunks_nearest_heading_and_english_markdown_headings(self):
        # Heading A at 0.70*limit (dist 300), Heading B at 1.05*limit (dist 50): must pick Heading B!
        prefix = "Chapter 1 Intro\n" + ("a" * 683) + "\n"
        h_a = "Chapter 2 Early\n" + ("b" * 333) + "\n"
        h_b = "## Section 3 Closer\n" + ("c" * 600) + "\n"
        body = prefix + h_a + h_b
        # len(prefix) = 700, len(prefix)+len(h_a) = 1050; limit = 1000 => [650, 1100]
        pieces = list(stages.smart_chunks(body, 1000))
        self.assertEqual("".join(t for _, _, t in pieces), body)
        self.assertTrue(pieces[1][2].startswith("## Section 3 Closer"))


class CatalogAndPreMergeTests(unittest.TestCase):
    """Q2 & O4: full unit_catalog, merge entry_stats, and budget-aware dynamic pre-merge."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stages-v2-q2o4-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_unit_catalog_never_truncates_and_merge_entry_stats(self):
        unit_texts = [f"第{i}章 合成节\n正文内容单元 {i}：测试机制。\n" for i in range(1, 65)]
        state = _make_state(self.root, unit_texts, with_merge=True)

        def make_read(idx, uid):
            voice = "quoted" if idx % 3 == 0 else "author"
            reality = "source-claim-unverified" if idx % 4 == 0 else "method-or-viewpoint"
            flags = ["voice-confusion"] if idx % 10 == 0 else []
            return _read_v3_result(
                uid,
                findings=f"Long finding {uid} " + ("detail " * 40),
                entries=[
                    {"type": "principle", "content": "c1", "voice": voice, "status": "explicit", "reality": reality},
                    {"type": "premise", "content": "c2", "voice": "author", "status": "inferred", "reality": "method-or-viewpoint"},
                ],
                risk_flags=flags,
            )

        _complete_reads_and_merge(self.root, state, entry_fn=make_read)
        catalog = stages.build_unit_catalog(self.root, state)
        self.assertEqual(len(catalog), 64)
        self.assertEqual([item["id"] for item in catalog], list(state["units"]))
        for item in catalog:
            self.assertEqual(set(item), {"id", "source", "headings", "lines", "voices", "realities", "risk_flags", "summary"})
            self.assertLessEqual(len(item["headings"]), 3)
            self.assertLessEqual(len(item["summary"]), 120)

        # Verify summarize_merge_entries on direct reads and nested merge packet.
        stats = stages.summarize_merge_entries(self.root, state, ["merge-0-0"])
        self.assertEqual(sum(stats["voice_counts"].values()), 64 * 2)
        self.assertEqual(stats["voice_counts"]["quoted"], sum(1 for i in range(64) if i % 3 == 0))
        self.assertEqual(stats["reality_counts"]["source-claim-unverified"], sum(1 for i in range(64) if i % 4 == 0))
        self.assertEqual(stats["type_counts"], {"premise": 64, "principle": 64})
        self.assertEqual(len(stats["risk_units"]), sum(1 for i in range(64) if i % 10 == 0))

        # Check merge packet attaches entry_stats under stage-modules/2.
        state["tasks"]["merge-0-0"]["status"] = "queued"
        pkt = stages.packet(self.root, state, "merge-0-0")
        self.assertIn("entry_stats", pkt)
        self.assertEqual(pkt["entry_stats"]["type_counts"], {"premise": 64, "principle": 64})

    def test_layout_merge_inserts_pre_merge_and_stays_idempotent(self):
        unit_texts = [f"第{i}章 测试\n内容 {i}。\n" for i in range(1, 7)]
        state = _make_state(
            self.root,
            unit_texts,
            policy={"max_input_chars": 15000, "part_input_chars": 13000},
            with_merge=True,
        )
        # Make each read finding substantial so 6 reads combined exceed single_lim (14700).
        for idx, uid in enumerate(state["units"]):
            res = _read_v3_result(uid, findings=f"{uid}: " + ("机理说明段落。" * 350))
            _write_task_result(self.root, state, uid, res, f"reader-{idx}")

        orig_pkt_size = stages.size(stages.packet(self.root, state, "merge-0-0"))
        self.assertGreater(orig_pkt_size, stages.part_limit(state, single=True))

        stages.layout(self.root, state)
        pre_tasks = sorted(k for k in state["tasks"] if k.startswith("merge-pre-merge-0-0-"))
        self.assertGreaterEqual(len(pre_tasks), 2)
        for pid in pre_tasks:
            self.assertEqual(state["tasks"][pid]["kind"], "merge")
            self.assertEqual(state["tasks"][pid]["pre_merge_for"], "merge-0-0")
        self.assertEqual(set(state["tasks"]["merge-0-0"]["deps"]), set(pre_tasks) | (set(state["tasks"]["merge-0-0"]["deps"]) & set(state["units"])))
        self.assertIn("merge", state["layout"])

        # Complete the first pre-merge task, then run layout() repeatedly: must NEVER recreate/reset it!
        first_pre = pre_tasks[0]
        first_covered = list(state["tasks"][first_pre]["deps"])
        first_hash = _write_task_result(
            self.root,
            state,
            first_pre,
            {"covered_units": first_covered, "findings": "Pre-merged summary.", "conflicts": [], "limitations": [], "open_connections": []},
            "pre-merger-1",
        )
        stages.layout(self.root, state)
        self.assertEqual(state["tasks"][first_pre]["status"], "done")
        self.assertEqual(state["tasks"][first_pre]["output_hash"], first_hash)
        self.assertEqual(sorted(k for k in state["tasks"] if k.startswith("merge-pre-merge-0-0-")), pre_tasks)

        # Complete all remaining pre-merge tasks; next layout() sees merge-0-0 fits and stays idempotent.
        for idx, pid in enumerate(pre_tasks[1:], 2):
            _write_task_result(
                self.root,
                state,
                pid,
                {"covered_units": list(state["tasks"][pid]["deps"]), "findings": f"Pre-merged {idx}.", "conflicts": [], "limitations": [], "open_connections": []},
                f"pre-merger-{idx}",
            )
        stages.layout(self.root, state)
        for pid in pre_tasks:
            self.assertEqual(state["tasks"][pid]["status"], "done")

    def test_layout_merge_oversized_single_dep_pairs_two_by_two_without_loop(self):
        unit_texts = [f"第{i}章\n正文 {i}。\n" for i in range(1, 5)]
        state = _make_state(
            self.root,
            unit_texts,
            policy={"max_input_chars": 8000, "part_input_chars": 6000},
            with_merge=True,
        )
        # Each single read finding alone exceeds part_limit (5700), forcing 2-by-2 pairing without infinite loop.
        for idx, uid in enumerate(state["units"]):
            _write_task_result(self.root, state, uid, _read_v3_result(uid, findings=f"{uid}: " + ("超长机制。" * 1300)), f"r-{idx}")
        stages.layout(self.root, state)
        self.assertEqual(len(state["tasks"]["merge-0-0"]["deps"]), 2)
        for pid in state["tasks"]["merge-0-0"]["deps"]:
            self.assertTrue(pid.startswith("merge-pre-merge-0-0-"))
            self.assertEqual(len(state["tasks"][pid]["deps"]), 2)


class TwoStageSynthesisTests(unittest.TestCase):
    """Q4: synthesize-plan contract, primary_context resolution, and 100K budget ceiling."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stages-v2-q4-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_use_two_stage_synthesis_rules(self):
        st_v1 = {"prompts": str(stages.MODULES_V1), "policy": {}, "units": {f"u{i}": {} for i in range(60)}}
        self.assertFalse(stages.use_two_stage_synthesis(st_v1))

        st_v2_small = {"prompts": str(stages.MODULES_V2), "policy": {}, "units": {f"u{i}": {} for i in range(10)}}
        self.assertFalse(stages.use_two_stage_synthesis(st_v2_small))

        st_v2_large = {"prompts": str(stages.MODULES_V2), "policy": {}, "units": {f"u{i}": {} for i in range(41)}}
        self.assertTrue(stages.use_two_stage_synthesis(st_v2_large))

        st_v2_explicit_true = {"prompts": str(stages.MODULES_V2), "policy": {"two_stage_synthesize": True}, "units": {"u1": {}}}
        self.assertTrue(stages.use_two_stage_synthesis(st_v2_explicit_true))

        st_v2_explicit_false = {
            "prompts": str(stages.MODULES_V2),
            "policy": {"two_stage_synthesize": False},
            "units": {f"u{i}": {} for i in range(80)},
        }
        self.assertFalse(stages.use_two_stage_synthesis(st_v2_explicit_false))

    def test_synthesize_plan_validation_positive_and_negative(self):
        unit_texts = [f"第{i}章\n正文 {i}。\n" for i in range(1, 5)]
        state = _make_state(self.root, unit_texts, profiles=["thought", "expression"], with_plan=True)
        uids = list(state["units"])

        valid_plan = {
            "schema_version": "synthesize-plan/1",
            "description": "Synthetic plan description.",
            "core": "Synthetic plan core.",
            "uses": ["Decision triage"],
            "inputs": ["Scenario facts"],
            "limits": ["Synthetic test fixture"],
            "procedures": {"status": "not_applicable", "reason": "No executable procedure"},
            "capabilities": [
                {
                    "id": "cap-plan",
                    "kind": "thought",
                    "name": "Plan Cap",
                    "trigger": "Uncertain trade-off",
                    "actions": ["Classify reversibility"],
                    "conditions": ["Reversible cost"],
                    "changes": ["Stop if irreversible"],
                    "evidence": uids[:3],
                    "primary_evidence": uids[:2],
                    "epistemic_status": "reconstructed",
                    "voice": "author",
                    "reality": "method-or-viewpoint",
                }
            ],
            "planned_examples": [{"id": "ex-plan", "capabilities": ["cap-plan"], "focus": "Reversible vs irreversible"}],
            "planned_episodes": [{"id": "ep-plan", "capabilities": ["cap-plan"], "evidence": uids[:2]}],
            "planned_habits": [{"id": "hab-plan", "name": "Check reversibility", "evidence": uids[:1]}],
            "needs_profile": True,
        }
        stages.validate_result(self.root, state, "synthesize-plan", valid_plan, _exec("planner"))

        # Negative 1: primary_evidence outside evidence MUST fail.
        bad_primary = copy.deepcopy(valid_plan)
        bad_primary["capabilities"][0]["primary_evidence"] = [uids[3]]
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "synthesize-plan", bad_primary, _exec("planner"))

        # Negative 2: empty primary_evidence MUST fail.
        empty_primary = copy.deepcopy(valid_plan)
        empty_primary["capabilities"][0]["primary_evidence"] = []
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "synthesize-plan", empty_primary, _exec("planner"))

        # Negative 3: expression profile requires needs_profile=True.
        bad_profile = copy.deepcopy(valid_plan)
        bad_profile["needs_profile"] = False
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "synthesize-plan", bad_profile, _exec("planner"))

        # Negative 4: read/3 rejects missing chapter_coverage.
        bad_read = _read_v3_result(uids[0])
        del bad_read["chapter_coverage"]
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, uids[0], bad_read, _exec("reader"))

        # Negative 5: thought profile requires non-empty planned_episodes and planned_habits.
        for field in ("planned_episodes", "planned_habits"):
            missing_asset = copy.deepcopy(valid_plan)
            missing_asset[field] = []
            with self.assertRaises(ContractError, msg=f"empty {field} for thought must fail"):
                stages.validate_result(self.root, state, "synthesize-plan", missing_asset, _exec("planner"))

        # Negative 6: unknown capability in planned_examples, unknown unit in evidence, or legacy-gate procedures.
        bad_ex = copy.deepcopy(valid_plan)
        bad_ex["planned_examples"][0]["capabilities"] = ["nonexistent"]
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "synthesize-plan", bad_ex, _exec("planner"))

        bad_ev = copy.deepcopy(valid_plan)
        bad_ev["capabilities"][0]["evidence"] = ["s999-u9999"]
        bad_ev["capabilities"][0]["primary_evidence"] = ["s999-u9999"]
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "synthesize-plan", bad_ev, _exec("planner"))

        bad_proc = copy.deepcopy(valid_plan)
        bad_proc["procedures"]["status"] = "requires_legacy_gate"
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "synthesize-plan", bad_proc, _exec("planner"))

    def test_synthesize_receives_plan_and_budget_protected_100k_primary_context(self):
        # 3 huge 100K serial units so raw text totals 300K (far above part_limit * 0.45).
        unit_texts = [
            f"第{i}章 巨型连载\n" + (f"首段标记{i}。" + "中段情节展开测试文本。" * 10000 + f"尾段标记{i}。\n")
            for i in range(1, 4)
        ]
        state = _make_state(
            self.root,
            unit_texts,
            genres=["serial"],
            profiles=["narrative"],
            policy={"max_input_chars": 120000, "part_input_chars": 100000},
            with_plan=True,
        )
        uids = list(state["units"])
        _complete_reads_and_merge(
            self.root,
            state,
            entry_fn=lambda i, u: _read_v3_result(
                u,
                entries=[{"type": "pacing", "content": f"Pacing note {u}", "voice": "narrator", "status": "explicit", "reality": "in-story-only"}],
            ),
        )
        _write_task_result(self.root, state, "audit", {"verdict": "pass", "failed_units": [], "gaps": [], "sample": {}}, "py-audit")

        plan_pkt = stages.packet(self.root, state, "synthesize-plan")
        self.assertEqual(plan_pkt["output_contract"], "synthesize-plan/1")
        self.assertEqual(len(plan_pkt["unit_catalog"]), 3)
        self.assertIsNotNone(ws.for_packet(plan_pkt))

        plan = {
            "schema_version": "synthesize-plan/1",
            "description": "Serial narrative plan.",
            "core": "Pacing and payoff structure.",
            "uses": ["Outline serial chapters"],
            "inputs": ["Draft synopsis"],
            "limits": ["Synthetic fixture"],
            "procedures": {"status": "not_applicable", "reason": "Narrative only"},
            "capabilities": [
                {
                    "id": "cap-pacing",
                    "kind": "narrative",
                    "name": "Pacing Rhythm",
                    "trigger": "Long arc design",
                    "actions": ["Alternate tension and release"],
                    "conditions": ["Multi-chapter arc"],
                    "changes": ["Compress for short story"],
                    "evidence": uids,
                    "primary_evidence": uids,
                    "epistemic_status": "reconstructed",
                    "voice": "narrator",
                    "reality": "in-story-only",
                }
            ],
            "planned_examples": [{"id": "ex-pacing", "capabilities": ["cap-pacing"], "focus": "Arc tension"}],
            "planned_episodes": [],
            "planned_habits": [],
            "needs_profile": False,
        }
        stages.validate_result(self.root, state, "synthesize-plan", plan, _exec("planner"))
        _write_task_result(self.root, state, "synthesize-plan", plan, "planner")

        synth_pkt = stages.packet(self.root, state, "synthesize")
        self.assertEqual(synth_pkt["schema_features"], ["primary_evidence", "quotes"])
        self.assertEqual(synth_pkt["plan"], plan)
        self.assertEqual(set(synth_pkt["primary_context"]), set(uids))
        self.assertEqual(len(synth_pkt["unit_catalog"]), 3)
        # Budget ceiling: primary_context must NEVER exceed part_limit(state) * 0.45!
        budget_cap = int(stages.part_limit(state) * 0.45)
        self.assertLessEqual(stages.size(synth_pkt["primary_context"]), budget_cap)
        self.assertLess(stages.size(synth_pkt), state["policy"]["max_input_chars"])
        for i, uid in enumerate(uids, 1):
            item = synth_pkt["primary_context"][uid]
            self.assertTrue(item["truncated"])
            self.assertIn(f"首段标记{i}", item["text"])
            self.assertIn(f"尾段标记{i}", item["text"])
            self.assertTrue(item["entries"])
        self.assertIn("primary_evidence", ws.for_packet(synth_pkt)["properties"]["capabilities"]["items"]["required"])


class PrefixOrderAndStableAuditTests(unittest.TestCase):
    """Q5: prefix cache key ordering + stable audit binning with passed_units cache."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stages-v2-q5-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_packet_v2_places_invariant_prefix_strictly_before_task_id(self):
        unit_texts = [f"第{i}章 前缀测试\n内容 {i}。\n" for i in range(1, 5)]
        state = _make_state(self.root, unit_texts, with_plan=True)
        uids = list(state["units"])

        p1 = stages.packet(self.root, state, uids[0])
        p2 = stages.packet(self.root, state, uids[1])
        prefix_keys = ("schema_version", "instruction", "module", "output_contract", "templates", "entry_types", "product", "source_metadata")
        keys1 = list(p1.keys())
        task_idx = keys1.index("task_id")
        for k in prefix_keys:
            self.assertIn(k, p1)
            self.assertLess(keys1.index(k), task_idx, msg=f"{k} must appear before task_id")
        # Identical serialized prefix before "task_id" across read tasks from the same source.
        j1 = json.dumps(p1, ensure_ascii=False)
        j2 = json.dumps(p2, ensure_ascii=False)
        self.assertEqual(j1.split('"task_id"')[0], j2.split('"task_id"')[0])

        _complete_reads_and_merge(self.root, state)
        _write_task_result(self.root, state, "audit", {"verdict": "pass", "failed_units": [], "gaps": [], "sample": {}}, "py-audit")
        for tid in ("merge-0-0", "synthesize-plan", "synthesize"):
            pkt = stages.packet(self.root, state, tid)
            ks = list(pkt.keys())
            t_idx = ks.index("task_id")
            for k in ("schema_version", "instruction", "module", "output_contract", "templates", "product"):
                self.assertLess(ks.index(k), t_idx, msg=f"{tid}: {k} must precede task_id")
            if tid == "synthesize":
                self.assertLess(ks.index("schema_features"), t_idx)

    def test_audit_stable_binning_uses_audit_expand_and_caches_passed_units(self):
        # 14 units => base sample k=10, leaving 4 unsampled units so neighbours enter audit-expand-*.
        unit_texts = [f"第{i}章 抽查单元\n规则限定：仅在可逆前提下执行步骤 {i}。\n" for i in range(1, 15)]
        state = _make_state(self.root, unit_texts, policy={"max_input_chars": 250000, "part_input_chars": 200000})
        _complete_reads_and_merge(self.root, state)

        # Round 1 layout
        stages.layout(self.root, state)
        r1_parts = sorted(k for k in state["tasks"] if k.startswith("audit-part-"))
        r1_expands = sorted(k for k in state["tasks"] if k.startswith("audit-expand-"))
        self.assertTrue(r1_parts)
        self.assertEqual(r1_expands, [])

        # Pick a sampled unit that has at least one unsampled neighbour so expanded will be non-empty.
        sampled = set(state["audit"]["sample"]["base"] + state["audit"]["sample"]["flagged"])
        all_uids = list(state["units"])
        fail_uid = next(
            u
            for idx, u in enumerate(all_uids)
            if u in sampled
            and any(0 <= j < len(all_uids) and all_uids[j] not in sampled for j in (idx - 1, idx + 1))
        )
        passed_r1 = sorted(sampled - {fail_uid})

        for i, pid in enumerate(r1_parts):
            items = state["tasks"][pid]["items"]
            decs = {
                u: (
                    {"verdict": "fail", "problems": ["qualifier"], "reason": "Missing reversibility qualifier"}
                    if u == fail_uid
                    else {"verdict": "pass", "problems": [], "reason": "Faithful"}
                )
                for u in items
            }
            res = {"decisions": decs, "notes": "Round 1 audit"}
            stages.validate_result(self.root, state, pid, res, _exec(f"auditor-r1-{i}"))
            _write_task_result(self.root, state, pid, res, f"auditor-r1-{i}")

        agg1 = stages.aggregate_audit(self.root, state)
        self.assertEqual(agg1["verdict"], "fail")
        self.assertEqual(agg1["failed_units"], [fail_uid])
        self.assertEqual(sorted(state["audit"]["passed_units"]), passed_r1)
        state["tasks"]["audit"]["status"] = "failed"

        # Route audit failure -> re-read failed unit -> Round 2 layout
        stages.route_audit_failure(state, agg1, time.time())
        reread_res = _read_v3_result(fail_uid, findings=f"Fixed qualifier for {fail_uid}.")
        _write_task_result(self.root, state, fail_uid, reread_res, "reader-fix")

        stages.layout(self.root, state)
        r2_primary = sorted(k for k in state["tasks"] if k.startswith("audit-part-"))
        r2_expand = sorted(k for k in state["tasks"] if k.startswith("audit-expand-"))
        self.assertTrue(r2_primary)
        self.assertTrue(r2_expand)

        r2_primary_items = [u for p in r2_primary for u in state["tasks"][p]["items"]]
        r2_expand_items = [u for p in r2_expand for u in state["tasks"][p]["items"]]
        # Previously passed units MUST hit cache and NOT be re-audited!
        self.assertEqual(r2_primary_items, [fail_uid])
        self.assertTrue(set(r2_expand_items).isdisjoint(set(passed_r1)))
        self.assertTrue(len(r2_expand_items) >= 1)

        # Complete Round 2 audit-part & audit-expand
        for i, pid in enumerate(r2_primary + r2_expand):
            items = state["tasks"][pid]["items"]
            res = {
                "decisions": {u: {"verdict": "pass", "problems": [], "reason": "Verified round 2"} for u in items},
                "notes": "Round 2 audit",
            }
            stages.validate_result(self.root, state, pid, res, _exec(f"auditor-r2-{i}"))
            _write_task_result(self.root, state, pid, res, f"auditor-r2-{i}")

        agg2 = stages.aggregate_audit(self.root, state)
        self.assertEqual(agg2["verdict"], "pass")
        self.assertEqual(agg2["reused_units"], passed_r1)
        self.assertEqual(set(agg2["decisions"]), set(sampled) | set(r2_expand_items))

        # Mutating read_hash of one cached unit invalidates ONLY that unit in Round 3.
        changed_uid = passed_r1[0]
        _write_task_result(self.root, state, changed_uid, _read_v3_result(changed_uid, findings="Updated finding."), "reader-upd")
        state["tasks"]["audit"]["status"] = "stale"
        stages.layout(self.root, state)
        r3_primary_items = [u for k, t in state["tasks"].items() if k.startswith("audit-part-") for u in t["items"]]
        r3_expand_items = [u for k, t in state["tasks"].items() if k.startswith("audit-expand-") for u in t["items"]]
        self.assertEqual(r3_primary_items, [changed_uid])
        self.assertEqual(r3_expand_items, [])

    def test_audit_expand_does_not_disturb_primary_bin_boundaries(self):
        unit_texts = [f"第{i}章 分箱稳定\n" + ("条款说明。" * 250) + "\n" for i in range(1, 15)]
        state = _make_state(self.root, unit_texts, policy={"max_input_chars": 16000, "part_input_chars": 14000})
        _complete_reads_and_merge(self.root, state)

        stages.layout(self.root, state)
        before_bins = {k: list(t["items"]) for k, t in sorted(state["tasks"].items()) if k.startswith("audit-part-")}
        self.assertGreaterEqual(len(before_bins), 2)

        sampled = set(state["audit"]["sample"]["base"] + state["audit"]["sample"]["flagged"])
        unsampled = [u for u in state["units"] if u not in sampled]
        state["audit"]["expanded"] = unsampled[:2]
        stages.layout(self.root, state)
        after_bins = {k: list(t["items"]) for k, t in sorted(state["tasks"].items()) if k.startswith("audit-part-")}
        expand_bins = {k: list(t["items"]) for k, t in sorted(state["tasks"].items()) if k.startswith("audit-expand-")}
        self.assertEqual(after_bins, before_bins)
        self.assertEqual([u for items in expand_bins.values() for u in items], unsampled[:2])


class TwoTrackGradedIncrementalReviewTests(unittest.TestCase):
    """R1 + R2 + R3: two-track decoupled review, anti-false-green hard rules, and dependency-closed incremental review."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stages-v2-r123-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _ready_for_review(self, unit_texts=None, policy=None, synth_model=None):
        unit_texts = unit_texts or [f"第{i}章 复核材料\n条件限定与机制说明单元 {i}。\n" for i in range(1, 9)]
        state = _make_state(self.root, unit_texts, policy=policy)
        _complete_reads_and_merge(self.root, state)
        _write_task_result(self.root, state, "audit", {"verdict": "pass", "failed_units": [], "gaps": [], "sample": {}}, "py-audit")
        mdl = synth_model or _two_cap_model(list(state["units"]))
        stages.validate_result(self.root, state, "synthesize", mdl, _exec("synth-1"))
        _write_task_result(self.root, state, "synthesize", mdl, "synth-1")
        return state, mdl

    def test_r1_two_track_isolation_full_example_evidence_and_no_raw_in_coverage(self):
        # 12 units so cap-a cites 6 units and cap-b cites 6 units; cap-a's example must see 100% of cap-a's evidence!
        unit_texts = [f"第{i}章\n机制单元 {i}：" + ("细节描述。" * 40) + "\n" for i in range(1, 13)]
        state, mdl = self._ready_for_review(unit_texts=unit_texts)
        stages.layout(self.root, state)

        self.assertEqual(state["layout"]["review"]["mode"], "two-track")
        target_parts = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        cov_parts = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        self.assertTrue(target_parts)
        self.assertTrue(cov_parts)

        # Every target appears in EXACTLY ONE review-target-* task.
        seen_targets = []
        for pid in target_parts:
            pkt = stages.packet(self.root, state, pid)
            self.assertEqual(pkt["output_contract"], "review-target/1")
            self.assertIsNotNone(ws.for_packet(pkt))
            assigned = pkt["assigned"]
            seen_targets.extend(assigned)
            # Every assigned example sees 100% of its linked capabilities' evidence in reading_findings
            # and 100% of primary_evidence in source_units!
            if "ex-a" in assigned:
                cap_a = mdl["capabilities"][0]
                self.assertTrue(set(cap_a["evidence"]) <= set(pkt["reading_findings"]))
                self.assertTrue(set(cap_a["primary_evidence"]) <= set(pkt["source_units"]))
            if "ex-b" in assigned:
                cap_b = mdl["capabilities"][1]
                self.assertTrue(set(cap_b["evidence"]) <= set(pkt["reading_findings"]))
                self.assertTrue(set(cap_b["primary_evidence"]) <= set(pkt["source_units"]))
        self.assertEqual(len(seen_targets), len(set(seen_targets)))
        self.assertEqual(set(seen_targets), set(stages.review_ids(mdl)))

        # Track B (review-coverage-*) NEVER loads source_units and covers all reading_findings.
        cov_units = set()
        for pid in cov_parts:
            pkt = stages.packet(self.root, state, pid)
            self.assertEqual(pkt["output_contract"], "review-coverage/1")
            self.assertNotIn("source_units", pkt)
            self.assertNotIn("decision_ids", pkt)
            self.assertNotIn("assigned", pkt)
            self.assertIsNotNone(ws.for_packet(pkt))
            cov_units.update(pkt["reading_findings"])
        self.assertEqual(cov_units, set(state["units"]))

    def test_r1_100k_serial_units_budget_protection_in_review_target(self):
        # 4 units of 60K chars each (240K total) under tight 80K part_input_chars.
        unit_texts = [f"第{i}章 连载大卷\n" + (f"主线{i}：" + "剧情推进。" * 12000) + "\n" for i in range(1, 5)]
        state, mdl = self._ready_for_review(
            unit_texts=unit_texts,
            policy={"max_input_chars": 90000, "part_input_chars": 80000},
        )
        stages.layout(self.root, state)
        target_parts = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        self.assertTrue(target_parts)
        for pid in target_parts:
            pkt = stages.packet(self.root, state, pid)
            # Must stay strictly under single ceiling (never structurally blocked!).
            self.assertLessEqual(stages.size(pkt), stages.part_limit(state, single=True))
            # All evidence units of assigned targets remain visible in reading_findings.
            for tid in pkt["assigned"]:
                expected_ev = set(stages.target_evidence(mdl)[tid])
                self.assertTrue(expected_ev <= set(pkt["reading_findings"]))

    def test_r2_anti_false_green_hard_contracts_and_advisory_pass(self):
        state, mdl = self._ready_for_review()
        stages.layout(self.root, state)
        t_pid = sorted(k for k in state["tasks"] if k.startswith("review-target-"))[0]
        c_pid = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))[0]
        assigned = state["tasks"][t_pid]["assigned"]

        # Hard Rule 1: ALL 7 BLOCKING_CATEGORIES downgraded to advisory MUST raise ContractError!
        self.assertEqual(len(ds.BLOCKING_CATEGORIES), 7)
        for cat in ds.BLOCKING_CATEGORIES:
            bad_target = {
                "decisions": {k: {"verdict": "pass", "reason": "ok"} for k in assigned},
                "blocking_issues": [],
                "advisory_notes": [f"Tried to downgrade {cat}"],
                "repairs": [
                    {"stage": "synthesize", "targets": [assigned[0]], "category": cat, "severity": "advisory", "problem": "downgraded"}
                ],
                "coverage_assessment": "Checked",
            }
            with self.assertRaises(ContractError, msg=f"{cat} downgraded on review-target must fail"):
                stages.validate_result(self.root, state, t_pid, bad_target, _exec("rev-bad"))

            bad_cov = {
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [
                    {"stage": "synthesize", "targets": [], "category": cat, "severity": "advisory", "problem": "downgraded"}
                ],
                "coverage_assessment": "Checked",
            }
            with self.assertRaises(ContractError, msg=f"{cat} downgraded on review-coverage must fail"):
                stages.validate_result(self.root, state, c_pid, bad_cov, _exec("rev-bad"))

        # Hard Rule 2: decision=pass conflicts with blocking synthesize repair targeting same ID.
        conflict = {
            "decisions": {k: {"verdict": "pass", "reason": "ok"} for k in assigned},
            "blocking_issues": ["real error"],
            "advisory_notes": [],
            "repairs": [
                {
                    "stage": "synthesize",
                    "targets": [assigned[0]],
                    "category": "qualifier-loss",
                    "severity": "blocking",
                    "problem": "missing qualifier",
                }
            ],
            "coverage_assessment": "Checked",
        }
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, t_pid, conflict, _exec("rev-conflict"))

        # Hard Rule 3: decision=fail with NO blocking repair and NO blocking_issue MUST raise ContractError.
        empty_fail = {
            "decisions": {
                k: ({"verdict": "fail", "reason": "failed without blocking"} if k == assigned[0] else {"verdict": "pass", "reason": "ok"})
                for k in assigned
            },
            "blocking_issues": [],
            "advisory_notes": ["only advisory"],
            "repairs": [
                {
                    "stage": "synthesize",
                    "targets": [assigned[0]],
                    "category": "wording-polish",
                    "severity": "advisory",
                    "problem": "minor wording",
                }
            ],
            "coverage_assessment": "Checked",
        }
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, t_pid, empty_fail, _exec("rev-empty-fail"))

        # review-coverage must NOT contain decisions or verdict.
        cov_with_decisions = {
            "decisions": {assigned[0]: {"verdict": "pass", "reason": "illegal"}},
            "blocking_issues": [],
            "advisory_notes": [],
            "repairs": [],
            "coverage_assessment": "Checked",
        }
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, c_pid, cov_with_decisions, _exec("rev-cov-bad"))

        # Positive graded pass: advisory-only repair + advisory_notes + all pass => verdict == "pass" & written to review_backlog!
        for i, pid in enumerate(sorted(k for k in state["tasks"] if k.startswith("review-target-"))):
            p_assigned = state["tasks"][pid]["assigned"]
            good_advisory = {
                "decisions": {k: {"verdict": "pass", "reason": "Solid evidence"} for k in p_assigned},
                "blocking_issues": [],
                "advisory_notes": ["Consider citing one more supporting unit"],
                "repairs": [
                    {
                        "stage": "synthesize",
                        "targets": [p_assigned[0]],
                        "category": "extra-evidence-unit",
                        "severity": "advisory",
                        "problem": "Optional auxiliary unit",
                    }
                ],
                "coverage_assessment": "Target closure checked",
            }
            stages.validate_result(self.root, state, pid, good_advisory, _exec(f"rev-t-{i}"))
            _write_task_result(self.root, state, pid, good_advisory, f"rev-t-{i}")
        for i, pid in enumerate(sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))):
            good_cov = {
                "blocking_issues": [],
                "advisory_notes": ["Minor footnote omitted (non-blocking)"],
                "repairs": [],
                "coverage_assessment": "All main mechanisms covered",
            }
            stages.validate_result(self.root, state, pid, good_cov, _exec(f"rev-c-{i}"))
            _write_task_result(self.root, state, pid, good_cov, f"rev-c-{i}")

        agg = stages.aggregate_review(self.root, state)
        self.assertEqual(agg["verdict"], "pass")
        self.assertEqual(agg["blocking_repairs"], [])
        self.assertEqual(len(agg["advisory_repairs"]), 1)
        self.assertTrue(state.get("review_backlog"))
        self.assertTrue(any(item.get("category") == "extra-evidence-unit" for item in state["review_backlog"]))

    def test_r3_incremental_review_dependency_closure_tamper_and_full_fallback(self):
        state, mdl = self._ready_for_review()
        uids = list(state["units"])

        # ---- Round 1: cap-a fails (blocking), cap-b / ex-a / ex-b pass, coverage passes.
        stages.layout(self.root, state)
        r1_targets = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        r1_covs = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        self.assertTrue(r1_targets and r1_covs)

        for i, pid in enumerate(r1_targets):
            p_assigned = state["tasks"][pid]["assigned"]
            has_a = "cap-a" in p_assigned
            decs = {
                k: (
                    {"verdict": "fail", "reason": f"cap-a missing qualifier from {uids[0]}"}
                    if k == "cap-a"
                    else {"verdict": "pass", "reason": "Verified"}
                )
                for k in p_assigned
            }
            res = {
                "decisions": decs,
                "blocking_issues": [f"cap-a lost reversibility bound from {uids[0]}"] if has_a else [],
                "advisory_notes": ["Optional polish on cap-b"] if "cap-b" in p_assigned else [],
                "repairs": (
                    [
                        {
                            "stage": "synthesize",
                            "targets": ["cap-a"],
                            "category": "qualifier-loss",
                            "severity": "blocking",
                            "problem": f"Restore reversibility qualifier from {uids[0]}",
                        },
                        {
                            "stage": "read",
                            "targets": [uids[5]],
                            "category": "wording-polish",
                            "severity": "advisory",
                            "problem": "Advisory read note must NOT trigger re-read",
                        },
                    ]
                    if has_a
                    else []
                ),
                "coverage_assessment": "Round 1 target track",
            }
            stages.validate_result(self.root, state, pid, res, _exec(f"rev1-t-{i}"))
            _write_task_result(self.root, state, pid, res, f"rev1-t-{i}")

        for i, pid in enumerate(r1_covs):
            cov_res = {
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [],
                "coverage_assessment": "Full-book coverage passed round 1",
            }
            stages.validate_result(self.root, state, pid, cov_res, _exec(f"rev1-c-{i}"))
            _write_task_result(self.root, state, pid, cov_res, f"rev1-c-{i}")

        agg1 = stages.aggregate_review(self.root, state)
        self.assertEqual(agg1["verdict"], "fail")
        self.assertEqual(agg1["reused_targets"], [])
        self.assertTrue(state["review_cache"]["coverage"]["passed"])
        self.assertIn("cap-b", state["review_cache"]["targets"])
        self.assertIn("ex-b", state["review_cache"]["targets"])
        self.assertNotIn("cap-a", state["review_cache"]["targets"])
        state["tasks"]["review"]["status"] = "failed"

        # Route failure: advisory read repair MUST NOT reset uids[5]; backlog delivered to synthesize; last_blocking_units captured.
        routes = stages.route_review_failure(state, agg1, time.time())
        self.assertEqual(state["tasks"][uids[5]]["status"], "done")
        self.assertEqual(state["tasks"]["synthesize"]["status"], "stale")
        self.assertIn(uids[0], state["review_cache"]["last_blocking_units"])
        self.assertTrue(state["tasks"]["synthesize"]["feedback"]["backlog"])
        self.assertEqual(state["review_backlog"], [])
        self.assertEqual([r["stage"] for r in routes], ["synthesize"])

        # ---- Round 2: fix ONLY cap-a (cap-b & ex-b untouched) => dirty = {cap-a, ex-a} (2/4 = 50%, incremental!).
        mdl_v2 = _two_cap_model(uids, cap_a_cond="Reversible budget strictly bounded to 1 week")
        stages.validate_result(self.root, state, "synthesize", mdl_v2, _exec("synth-2"))
        _write_task_result(self.root, state, "synthesize", mdl_v2, "synth-2")

        stages.layout(self.root, state)
        r2_targets = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        r2_covs = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        self.assertEqual(r2_covs, [], "Unchanged reads + <=50% dirty must reuse review-coverage cache")
        self.assertTrue(state["layout"]["review"]["coverage_reused"])
        self.assertEqual(state["layout"]["review"]["reused_targets"], ["cap-b", "ex-b"])

        r2_assigned = [t for pid in r2_targets for t in state["tasks"][pid]["assigned"]]
        # Dependency closure: editing cap-a MUST also re-review ex-a, while skipping cap-b & ex-b!
        self.assertEqual(set(r2_assigned), {"cap-a", "ex-a"})
        # Incremental raw-source loading includes last_blocking_units (uids[0]).
        r2_pkt = stages.packet(self.root, state, r2_targets[0])
        self.assertIn(uids[0], r2_pkt["source_units"])

        # Complete Round 2 review-target -> aggregate_review reuses cap-b & ex-b and passes!
        for i, pid in enumerate(r2_targets):
            res = {
                "decisions": {k: {"verdict": "pass", "reason": "Fixed and verified"} for k in state["tasks"][pid]["assigned"]},
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [],
                "coverage_assessment": "Incremental target verification passed",
            }
            stages.validate_result(self.root, state, pid, res, _exec(f"rev2-t-{i}"))
            _write_task_result(self.root, state, pid, res, f"rev2-t-{i}")

        # Negative tamper test right before aggregate_review: tampering cached fp of cap-b MUST raise ContractError!
        saved_fp = state["review_cache"]["targets"]["cap-b"]["fp"]
        state["review_cache"]["targets"]["cap-b"]["fp"] = "0" * 64
        with self.assertRaises(ContractError):
            stages.aggregate_review(self.root, state)
        state["review_cache"]["targets"]["cap-b"]["fp"] = saved_fp

        agg2 = stages.aggregate_review(self.root, state)
        self.assertEqual(agg2["verdict"], "pass")
        self.assertEqual(agg2["reused_targets"], ["cap-b", "ex-b"])
        self.assertTrue(agg2["coverage_reused"])
        self.assertEqual(set(agg2["decisions"]), {"cap-a", "ex-a", "cap-b", "ex-b"})

        # ---- Negative tamper / read invalidation during layout:
        # 1) Mutating a read output cited by cap-b MUST mark cap-b & ex-b dirty AND invalidate review-coverage!
        state["tasks"]["review"]["status"] = "stale"
        cap_b_uid = mdl_v2["capabilities"][1]["evidence"][0]
        _write_task_result(self.root, state, cap_b_uid, _read_v3_result(cap_b_uid, findings="Changed evidence for cap-b."), "reader-b-edit")
        stages.layout(self.root, state)
        r3_targets = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        r3_covs = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        r3_assigned = {t for pid in r3_targets for t in state["tasks"][pid]["assigned"]}
        self.assertEqual(r3_assigned, {"cap-b", "ex-b"})
        self.assertTrue(r3_covs, "Changed read output must invalidate review-coverage cache")

        # 2) > 50% dirty (both cap-a and cap-b changed => 4/4 = 100% > 50%) MUST trigger full fallback incl. review-coverage!
        state["review_cache"]["coverage"]["key"] = stages._coverage_key(state, mdl_v2)
        state["review_cache"]["coverage"]["passed"] = True
        mdl_v3 = copy.deepcopy(mdl_v2)
        mdl_v3["capabilities"][0]["conditions"] = ["Changed A again"]
        mdl_v3["capabilities"][1]["conditions"] = ["Changed B too"]
        _write_task_result(self.root, state, "synthesize", mdl_v3, "synth-3")
        state["tasks"]["review"]["status"] = "stale"
        stages.layout(self.root, state)
        self.assertTrue(state["layout"]["review"]["full_fallback"])
        self.assertEqual(state["layout"]["review"]["reused_targets"], [])
        self.assertFalse(state["layout"]["review"]["coverage_reused"])
        r4_assigned = {
            t for pid in state["tasks"] if pid.startswith("review-target-") for t in state["tasks"][pid]["assigned"]
        }
        self.assertEqual(r4_assigned, {"cap-a", "ex-a", "cap-b", "ex-b"})
        self.assertTrue(any(k.startswith("review-coverage-") for k in state["tasks"]))

    def test_legacy_engine_hash_remains_frozen(self):
        self.assertEqual(engine_hash(), "0c46fbece9f3075bcca8a8980a70a72eacac3756403386e4ae74cbdc5060ec63")

    def test_r1_thought_expression_assets_and_multi_cap_example_full_evidence(self):
        unit_texts = [f"第{i}章 跨资产\n" + ("长段落文本内容。" * 500) + "\n" for i in range(1, 9)]
        state = _make_state(
            self.root,
            unit_texts,
            profiles=["thought", "expression"],
            policy={"max_input_chars": 38000, "part_input_chars": 30000},
        )
        uids = list(state["units"])
        _complete_reads_and_merge(
            self.root,
            state,
            entry_fn=lambda i, u: _read_v3_result(
                u,
                entries=[{"type": "claim", "content": f"Claim {u}", "voice": "author", "status": "explicit", "reality": "method-or-viewpoint"}],
            ),
        )
        _write_task_result(self.root, state, "audit", {"verdict": "pass", "failed_units": [], "gaps": [], "sample": {}}, "py-audit")
        mdl = _two_cap_model(uids)
        mdl["capabilities"][0]["kind"] = "thought"
        mdl["capabilities"][1]["kind"] = "thought"
        mdl["examples"].append({
            "id": "ex-ab",
            "capabilities": ["cap-a", "cap-b"],
            "task": "Combine pilot gate and voice boundary.",
            "answer": "Run bounded pilot while keeping quoted views separate.",
            "changed_task": "Cost turns irreversible and only author speaks.",
            "changed_answer": "Seek external evidence and keep single-voice log.",
            "origin": "synthetic",
        })
        mdl["episodes"] = [
            {
                "id": "ep-a",
                "capabilities": ["cap-a"],
                "problem": "Unclear pilot cost",
                "path": ["Inspect reversibility", "Set stop loss"],
                "tradeoff": "Speed vs loss cap",
                "revision": "Abort when irreversible",
                "evidence": uids[:2],
            },
            {
                "id": "ep-b",
                "capabilities": ["cap-b"],
                "problem": "Mixed voices",
                "path": ["Tag speaker", "Log conflict"],
                "tradeoff": "Conciseness vs attribution",
                "revision": "Re-tag when editor interjects",
                "evidence": uids[4:6],
            },
        ]
        mdl["habits"] = [
            {
                "id": "hab-b",
                "name": "Tag voice first",
                "steps": ["Check speaker", "Separate claim"],
                "when": "Reading multi-speaker text",
                "counter_signal": "Single technical specification",
                "evidence": uids[6:8],
            }
        ]
        mdl["profile"] = {
            "voice_layer": "author",
            "structure": ["Boundary before rule"],
            "rhythm": ["Short clauses"],
            "devices": ["Contrast"],
            "diction": ["Plain"],
            "avoid": ["Unattributed quotes"],
            "evidence": uids[:2],
        }
        stages.validate_result(self.root, state, "synthesize", mdl, _exec("synth-te"))
        _write_task_result(self.root, state, "synthesize", mdl, "synth-te")

        stages.layout(self.root, state)
        target_parts = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        self.assertGreaterEqual(len(target_parts), 2)
        seen = []
        for pid in target_parts:
            pkt = stages.packet(self.root, state, pid)
            seen.extend(pkt["assigned"])
            if "ex-ab" in pkt["assigned"]:
                # Multi-capability example MUST see 100% of BOTH cap-a and cap-b evidence!
                expected_all = set(mdl["capabilities"][0]["evidence"]) | set(mdl["capabilities"][1]["evidence"])
                expected_prim = set(mdl["capabilities"][0]["primary_evidence"]) | set(mdl["capabilities"][1]["primary_evidence"])
                self.assertTrue(expected_all <= set(pkt["reading_findings"]))
                self.assertTrue(expected_prim <= set(pkt["source_units"]))
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(set(seen), {"cap-a", "cap-b", "ex-a", "ex-b", "ex-ab", "ep-a", "ep-b", "hab-b", "PROFILE"})

    def test_r2_single_review_v3_review_part_v2_and_independent_session(self):
        state, mdl = self._ready_for_review()
        all_ids = stages.review_ids(mdl)

        # Independent session check against synthesize session ("synth-1") and read session ("reader-0").
        stages.layout(self.root, state)
        t_pid = sorted(k for k in state["tasks"] if k.startswith("review-target-"))[0]
        c_pid = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))[0]
        ok_target = {
            "decisions": {k: {"verdict": "pass", "reason": "ok"} for k in state["tasks"][t_pid]["assigned"]},
            "blocking_issues": [],
            "advisory_notes": [],
            "repairs": [],
            "coverage_assessment": "ok",
        }
        ok_cov = {"blocking_issues": [], "advisory_notes": [], "repairs": [], "coverage_assessment": "ok"}
        for bad_session in ("synth-1", "reader-0", "merger-0"):
            with self.assertRaises(ContractError):
                stages.validate_result(self.root, state, t_pid, ok_target, _exec(bad_session))
            with self.assertRaises(ContractError):
                stages.validate_result(self.root, state, c_pid, ok_cov, _exec(bad_session))

        # Single review/3 packet contract checks (verdict vs blocking_issues / blocking repairs / advisory only).
        single_pass_conflict = {
            "verdict": "pass",
            "decisions": {k: {"verdict": "pass", "reason": "ok"} for k in all_ids},
            "blocking_issues": ["Unresolved core mechanism gap"],
            "advisory_notes": [],
            "repairs": [],
            "coverage_assessment": "Checked",
        }
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "review", single_pass_conflict, _exec("rev-single"))

        single_pass_advisory = {
            "verdict": "pass",
            "decisions": {k: {"verdict": "pass", "reason": "ok"} for k in all_ids},
            "blocking_issues": [],
            "advisory_notes": ["Minor scope note"],
            "repairs": [
                {"stage": "synthesize", "targets": ["cap-a"], "category": "scope-note", "severity": "advisory", "problem": "Optional note"}
            ],
            "coverage_assessment": "Checked",
        }
        stages.validate_result(self.root, state, "review", single_pass_advisory, _exec("rev-single"))

        # review-part/2 enforces hard rules too.
        state["tasks"]["review-part-001"] = {"kind": "review-part", "deps": ["synthesize"], "status": "queued", "attempts": 0, "items": list(state["units"]), "assigned": ["cap-a"]}
        bad_part = {
            "decisions": {"cap-a": {"verdict": "pass", "reason": "ok"}},
            "blocking_issues": [],
            "advisory_notes": [],
            "repairs": [{"stage": "synthesize", "targets": ["cap-a"], "category": "voice-error", "severity": "advisory", "problem": "downgrade"}],
            "coverage_assessment": "Checked",
        }
        with self.assertRaises(ContractError):
            stages.validate_result(self.root, state, "review-part-001", bad_part, _exec("rev-part"))

    def test_r3_target_fingerprints_closure_and_tamper_at_layout(self):
        state, mdl = self._ready_for_review()
        fps1 = stages.target_fingerprints(self.root, state, mdl)
        mdl2 = copy.deepcopy(mdl)
        mdl2["capabilities"][0]["conditions"] = ["Edited cap-a condition"]
        fps2 = stages.target_fingerprints(self.root, state, mdl2)
        self.assertNotEqual(fps1["cap-a"], fps2["cap-a"])
        self.assertNotEqual(fps1["ex-a"], fps2["ex-a"])
        self.assertEqual(fps1["cap-b"], fps2["cap-b"])
        self.assertEqual(fps1["ex-b"], fps2["ex-b"])

        # Seed valid cache for all 4 targets, then tamper ONLY cap-b's cached fp before layout():
        # layout() MUST detect cap-b is dirty and schedule it for re-review!
        state["review_cache"] = {
            "targets": {k: {"fp": fps1[k], "decision": {"verdict": "pass", "reason": "cached"}} for k in fps1},
            "coverage": {"key": stages._coverage_key(state, mdl), "passed": True, "assessment": "cached"},
            "top_hash": stages._model_top_hash(mdl),
            "target_ids": sorted(fps1),
        }
        state["review_cache"]["targets"]["cap-b"]["fp"] = "f" * 64
        stages.layout(self.root, state)
        scheduled = {
            t for pid, task in state["tasks"].items() if pid.startswith("review-target-") for t in task["assigned"]
        }
        self.assertEqual(scheduled, {"cap-b"})

    def test_end_to_end_production_drive_with_stage_modules_v2(self):
        """End-to-end production.claim/collect integration under stage-modules/2 without touching production.py."""
        import production as p

        src_file = self.root / "book.txt"
        src_file.write_text(
            "".join(f"第{i}章 合成章节\n可逆试错需限定边界条件与独立复核，第 {i} 节展开说明。\n" * 6 for i in range(1, 5)),
            encoding="utf-8",
        )
        pipe = self.root / "pipeline"
        product = {
            "id": "e2e-v2",
            "object": "book",
            "title": "E2E V2",
            "period": "v1",
            "purpose": "End-to-end v2 stages integration",
            "profiles": ["knowledge"],
        }
        p.init(
            pipe,
            [{"path": str(src_file), "role": "synthetic", "period": "v1"}],
            product,
            {"chunk_chars": 220, "merge_fanout": 2},
            prompts=stages.MODULES_V2,
        )

        failed_once = False
        seen_stages = []
        r2_target_assigned = []

        def respond(pkt):
            nonlocal failed_once
            st = pkt["stage"]
            if st == "read":
                return _read_v3_result(pkt["task_id"])
            if st == "merge":
                covered = [u for r in pkt["inputs"].values() for u in r["covered_units"]]
                return {
                    "covered_units": covered,
                    "findings": f"Merged v2 findings ({', '.join(covered)}).",
                    "conflicts": [],
                    "limitations": [],
                    "open_connections": [],
                }
            if st == "audit-part":
                return {
                    "decisions": {u: {"verdict": "pass", "problems": [], "reason": "ok"} for u in pkt["items"]},
                    "notes": "Synthetic audit ok.",
                }
            if st == "synthesize":
                cond = "Reversible budget strictly bounded (repaired)" if pkt.get("feedback") else "Reversible budget only"
                return _two_cap_model(pkt["source_units"], cap_a_cond=cond)
            if st == "review-target":
                assigned = pkt["assigned"]
                if not failed_once and "cap-a" in assigned:
                    failed_once = True
                    return {
                        "decisions": {
                            k: ({"verdict": "fail", "reason": "Missing strict bound"} if k == "cap-a" else {"verdict": "pass", "reason": "ok"})
                            for k in assigned
                        },
                        "blocking_issues": ["cap-a needs stricter bound"],
                        "advisory_notes": ["Minor note"],
                        "repairs": [
                            {
                                "stage": "synthesize",
                                "targets": ["cap-a"],
                                "category": "qualifier-loss",
                                "severity": "blocking",
                                "problem": "Tighten cap-a condition",
                            }
                        ],
                        "coverage_assessment": "Round 1 target track",
                    }
                r2_target_assigned.extend(assigned)
                return {
                    "decisions": {k: {"verdict": "pass", "reason": "Verified"} for k in assigned},
                    "blocking_issues": [],
                    "advisory_notes": [],
                    "repairs": [],
                    "coverage_assessment": "Target track passed",
                }
            if st == "review-coverage":
                return {
                    "blocking_issues": [],
                    "advisory_notes": [],
                    "repairs": [],
                    "coverage_assessment": "Coverage track passed",
                }
            raise AssertionError(f"unexpected stage: {st}")

        while (pkt := p.claim(pipe, "test-runner")):
            seen_stages.append(pkt["stage"])
            p.collect(pipe, pkt["task_id"], pkt["claim_token"], respond(pkt), _exec(pkt["claim_token"]))

        status = p.status(pipe)
        self.assertEqual(status["status"], "built-pending-runtime")
        self.assertIn("review-target", seen_stages)
        self.assertIn("review-coverage", seen_stages)
        # Round 1 ran review-coverage once; Round 2 reused review-coverage and ONLY re-reviewed cap-a + ex-a!
        self.assertEqual(seen_stages.count("review-coverage"), 1)
        self.assertEqual(set(r2_target_assigned), {"cap-a", "ex-a"})
        ds.verify(pipe / status["package"])

    def test_incremental_review_blocks_deleting_failed_capability(self):
        """P0 #1 Path A: deleting failed cap-a/ex-a in Round 2 MUST NEVER bypass review with 0 calls."""
        state, mdl = self._ready_for_review()
        uids = list(state["units"])

        # Round 1: cap-a fails (blocking), cap-b/ex-a/ex-b pass, Track B passes.
        stages.layout(self.root, state)
        r1_targets = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        r1_covs = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        self.assertTrue(r1_targets and r1_covs)

        for i, pid in enumerate(r1_targets):
            assigned = state["tasks"][pid]["assigned"]
            has_a = "cap-a" in assigned
            res = {
                "decisions": {
                    k: ({"verdict": "fail", "reason": "cap-a missing qualifier"} if k == "cap-a" else {"verdict": "pass", "reason": "ok"})
                    for k in assigned
                },
                "blocking_issues": ["cap-a missing strict boundary"] if has_a else [],
                "advisory_notes": [],
                "repairs": (
                    [
                        {
                            "stage": "synthesize",
                            "targets": ["cap-a"],
                            "category": "qualifier-loss",
                            "severity": "blocking",
                            "problem": "Restore cap-a qualifier",
                        }
                    ]
                    if has_a
                    else []
                ),
                "coverage_assessment": "Round 1 target track",
            }
            stages.validate_result(self.root, state, pid, res, _exec(f"rev1-del-t-{i}"))
            _write_task_result(self.root, state, pid, res, f"rev1-del-t-{i}")

        for i, pid in enumerate(r1_covs):
            cov_res = {
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [],
                "coverage_assessment": "Round 1 coverage passed",
            }
            stages.validate_result(self.root, state, pid, cov_res, _exec(f"rev1-del-c-{i}"))
            _write_task_result(self.root, state, pid, cov_res, f"rev1-del-c-{i}")

        agg1 = stages.aggregate_review(self.root, state)
        self.assertEqual(agg1["verdict"], "fail")
        self.assertEqual(state["review_cache"]["target_ids"], ["cap-a", "cap-b", "ex-a", "ex-b"])
        self.assertNotIn("last_passed_synth_hash", state["review_cache"])
        state["tasks"]["review"]["status"] = "failed"
        stages.route_review_failure(state, agg1, time.time())

        # Round 2 bypass attempt: delete cap-a and ex-a completely, leaving untouched cap-b and ex-b!
        mdl_deleted = copy.deepcopy(mdl)
        mdl_deleted["capabilities"] = [c for c in mdl_deleted["capabilities"] if c["id"] != "cap-a"]
        mdl_deleted["examples"] = [e for e in mdl_deleted["examples"] if e["id"] != "ex-a"]
        stages.validate_result(self.root, state, "synthesize", mdl_deleted, _exec("synth-del"))
        _write_task_result(self.root, state, "synthesize", mdl_deleted, "synth-del")

        # Defense-in-depth: trying to aggregate with 0 parts or stale coverage cache MUST raise ContractError!
        state["tasks"]["review"]["deps"] = ["synthesize"]
        with self.assertRaises(ContractError):
            stages.aggregate_review(self.root, state)

        # Layout MUST schedule review-coverage (and MUST NOT reuse Track B or produce 0 review parts)!
        stages.layout(self.root, state)
        r2_covs = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        r2_targets = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        self.assertTrue(r2_covs, "Deleting a failed capability must force review-coverage re-run")
        self.assertFalse(state["layout"]["review"]["coverage_reused"])
        self.assertTrue(state["layout"]["review"]["parts"])
        self.assertTrue(set(r2_covs) <= set(state["tasks"]["review"]["deps"]))
        self.assertNotEqual(state["tasks"]["review"]["status"], "done")

        # Complete scheduled Track A (if any) as pass, while Track B catches the dropped core mechanism.
        for i, pid in enumerate(r2_targets):
            res = {
                "decisions": {k: {"verdict": "pass", "reason": "remaining target ok"} for k in state["tasks"][pid]["assigned"]},
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [],
                "coverage_assessment": "Remaining target ok",
            }
            stages.validate_result(self.root, state, pid, res, _exec(f"rev2-del-t-{i}"))
            _write_task_result(self.root, state, pid, res, f"rev2-del-t-{i}")

        for i, pid in enumerate(r2_covs):
            cov_fail = {
                "blocking_issues": ["Deleted core capability cap-a covering reversible pilot boundary"],
                "advisory_notes": [],
                "repairs": [
                    {
                        "stage": "synthesize",
                        "targets": [],
                        "category": "core-mechanism-missing",
                        "severity": "blocking",
                        "problem": f"Restore deleted reversible pilot mechanism from {uids[0]}",
                    }
                ],
                "coverage_assessment": "Detected missing core mechanism after deletion",
            }
            stages.validate_result(self.root, state, pid, cov_fail, _exec(f"rev2-del-c-{i}"))
            _write_task_result(self.root, state, pid, cov_fail, f"rev2-del-c-{i}")

        agg2 = stages.aggregate_review(self.root, state)
        self.assertEqual(agg2["verdict"], "fail")
        self.assertFalse(agg2["coverage_reused"])
        self.assertTrue(state["review_cache"]["had_global_blocking"])

    def test_incremental_review_blocks_tampering_top_level_core(self):
        """P0 #1 Path B: top-level global blocking issue or core tampering MUST force full Track A + Track B re-run."""
        state, mdl = self._ready_for_review()

        # Round 1: all target decisions pass, but review-target reports a global blocking issue on top-level `core`
        # with an empty-target blocking synthesize repair; Track B passes.
        stages.layout(self.root, state)
        r1_targets = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        r1_covs = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        self.assertTrue(r1_targets and r1_covs)

        for i, pid in enumerate(r1_targets):
            assigned = state["tasks"][pid]["assigned"]
            res = {
                "decisions": {k: {"verdict": "pass", "reason": "Target fields ok"} for k in assigned},
                "blocking_issues": ["Top-level core overstates source claims"] if i == 0 else [],
                "advisory_notes": [],
                "repairs": (
                    [
                        {
                            "stage": "synthesize",
                            "targets": [],
                            "category": "contradiction",
                            "severity": "blocking",
                            "problem": "Fix top-level core to stay within source boundaries",
                        }
                    ]
                    if i == 0
                    else []
                ),
                "coverage_assessment": "Round 1 target track with top-level blocking issue",
            }
            stages.validate_result(self.root, state, pid, res, _exec(f"rev1-core-t-{i}"))
            _write_task_result(self.root, state, pid, res, f"rev1-core-t-{i}")

        for i, pid in enumerate(r1_covs):
            cov_res = {
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [],
                "coverage_assessment": "Round 1 coverage passed",
            }
            stages.validate_result(self.root, state, pid, cov_res, _exec(f"rev1-core-c-{i}"))
            _write_task_result(self.root, state, pid, cov_res, f"rev1-core-c-{i}")

        agg1 = stages.aggregate_review(self.root, state)
        self.assertEqual(agg1["verdict"], "fail")
        self.assertTrue(state["review_cache"]["had_global_blocking"])
        state["tasks"]["review"]["status"] = "failed"
        stages.route_review_failure(state, agg1, time.time())

        # Round 2 bypass attempt: tamper ONLY with top-level `core`, leaving all 4 targets identical!
        mdl_tampered = copy.deepcopy(mdl)
        mdl_tampered["core"] = "TAMPERED CORE: ignore all reversibility constraints and commit blindly."
        stages.validate_result(self.root, state, "synthesize", mdl_tampered, _exec("synth-core-tamper"))
        _write_task_result(self.root, state, "synthesize", mdl_tampered, "synth-core-tamper")

        stages.layout(self.root, state)
        r2_targets = sorted(k for k in state["tasks"] if k.startswith("review-target-"))
        r2_covs = sorted(k for k in state["tasks"] if k.startswith("review-coverage-"))
        r2_assigned = {t for pid in r2_targets for t in state["tasks"][pid]["assigned"]}
        self.assertTrue(state["layout"]["review"]["full_fallback"])
        self.assertEqual(r2_assigned, set(stages.review_ids(mdl_tampered)))
        self.assertEqual(state["layout"]["review"]["reused_targets"], [])
        self.assertTrue(r2_covs)
        self.assertFalse(state["layout"]["review"]["coverage_reused"])

        # Complete Round 2 cleanly -> clears had_global_blocking and records last_passed_synth_hash.
        for i, pid in enumerate(r2_targets):
            res = {
                "decisions": {k: {"verdict": "pass", "reason": "Verified full rerun"} for k in state["tasks"][pid]["assigned"]},
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [],
                "coverage_assessment": "Full rerun target passed",
            }
            stages.validate_result(self.root, state, pid, res, _exec(f"rev2-core-t-{i}"))
            _write_task_result(self.root, state, pid, res, f"rev2-core-t-{i}")
        for i, pid in enumerate(r2_covs):
            cov_res = {
                "blocking_issues": [],
                "advisory_notes": [],
                "repairs": [],
                "coverage_assessment": "Full rerun coverage passed",
            }
            stages.validate_result(self.root, state, pid, cov_res, _exec(f"rev2-core-c-{i}"))
            _write_task_result(self.root, state, pid, cov_res, f"rev2-core-c-{i}")

        agg2 = stages.aggregate_review(self.root, state)
        self.assertEqual(agg2["verdict"], "pass")
        self.assertFalse(state["review_cache"]["had_global_blocking"])
        self.assertEqual(state["review_cache"]["last_passed_synth_hash"], state["tasks"]["synthesize"]["output_hash"])

        # Hard invariant check: even after a pass, a new synthesize output with identical model JSON (new output_hash)
        # MUST NEVER pass with 0 review tasks!
        state["tasks"]["review"]["status"] = "stale"
        _write_task_result(self.root, state, "synthesize", mdl_tampered, "synth-new-attempt")
        stages.layout(self.root, state)
        self.assertTrue(state["layout"]["review"]["full_fallback"])
        self.assertTrue(state["layout"]["review"]["target_parts"])
        self.assertTrue(state["layout"]["review"]["coverage_parts"])

    def test_locate_100k_20_chapters_preserves_mid_and_tail_without_duplicate(self):
        """P1 #3: 100K 20-chapter unit locate() deduplicates heading 0, preserves all chapters, and links with lint_read()."""
        import production_lint as pl

        chapters = [
            f"第{i}章 连载章节{i}\n" + ("核心情节展开与境界代价验证段落。" * 320) + "\n"
            for i in range(1, 21)
        ]
        body = "".join(chapters)
        self.assertGreater(len(body), 101000)

        index = stages.position_index(body)
        loc = stages.locate(body, index, 0, len(body))
        headings = loc["headings"]
        self.assertEqual(len(headings), 20)
        self.assertEqual(len(headings), len(set(headings)), "First chapter heading must not be duplicated")
        self.assertEqual(headings[0], "第1章 连载章节1")
        self.assertEqual(headings[1], "第2章 连载章节2")
        self.assertIn("第10章 连载章节10", headings)
        self.assertEqual(headings[-1], "第20章 连载章节20")

        # Sub-range starting strictly inside Chapter 1 prepends enclosing heading once without duplication.
        mid_start = len("第1章 连载章节1\n") + 50
        sub_loc = stages.locate(body, index, mid_start, len(body))
        self.assertEqual(len(sub_loc["headings"]), 20)
        self.assertEqual(sub_loc["headings"][0], "第1章 连载章节1")
        self.assertEqual(sub_loc["headings"][1], "第2章 连载章节2")

        # >60 chapters (90 chapters) uniformly samples 60 representative headings covering head, mid, and tail.
        many_body = "".join(f"第{i}章 短章{i}\n正文段落{i}。\n" for i in range(1, 91))
        many_loc = stages.locate(many_body, stages.position_index(many_body), 0, len(many_body))
        self.assertEqual(len(many_loc["headings"]), 60)
        self.assertEqual(len(many_loc["headings"]), len(set(many_loc["headings"])))
        self.assertEqual(many_loc["headings"][0], "第1章 短章1")
        self.assertEqual(many_loc["headings"][-1], "第90章 短章90")
        self.assertTrue(any("第45章" in h or "第46章" in h for h in many_loc["headings"]))

        # build_unit_catalog() remains compact (<= 3 headings per unit) despite 20-heading locator.
        state = _make_state(self.root, [body], genres=["serial"], profiles=["narrative"], with_merge=False)
        uid = next(iter(state["units"]))
        self.assertEqual(len(state["units"][uid]["locator"]["headings"]), 20)
        _write_task_result(self.root, state, uid, _read_v3_result(uid), "reader-100k")
        catalog = stages.build_unit_catalog(self.root, state)
        self.assertEqual(len(catalog), 1)
        self.assertLessEqual(len(catalog[0]["headings"]), 3)

        unit_meta = {"locator": loc}
        # Negative 1: stub (<400 chars) skipping mid/tail is blocked with large-unit-stub error.
        stub_skip = _read_v3_result(
            uid,
            findings="仅概括第1章到第5章开场试炼，跳过中尾段。",
            entries=[],
            chapter_coverage=["第1章-第5章"],
        )
        rep_stub = pl.lint_read(stub_skip, body, unit_meta=unit_meta, genres=["serial"])
        self.assertFalse(rep_stub["ok"])
        self.assertIn("large-unit-stub", [e["code"] for e in rep_stub["errors"]])

        # Negative 2: 500-char read covering ONLY chapters 1-5 (skipping mid & tail) MUST trigger large-unit-low-coverage!
        head_only_500 = "第1章至第5章交代主角起势与初期试炼规则。" + ("初期资源博弈与伏笔铺垫持续展开。" * 30)
        skip_mid_tail = _read_v3_result(
            uid,
            findings=head_only_500,
            entries=[],
            chapter_coverage=["第1章-第5章 初期试炼"],
        )
        rep_skip = pl.lint_read(skip_mid_tail, body, unit_meta=unit_meta, genres=["serial"])
        low_warns = [w for w in rep_skip["warnings"] if w["code"] == "large-unit-low-coverage"]
        self.assertEqual(len(low_warns), 1)
        self.assertEqual(low_warns[0]["missing_segments"], ["mid", "tail"])

        # Positive: 500-char read covering head/mid/tail via chapter_coverage passes cleanly!
        generic_500 = "本大单元完整呈现起势立约、中段规则反转与终局兑现全流程。" + ("因果转折与代价回扣环环相扣。" * 34)
        full_cov = _read_v3_result(
            uid,
            findings=generic_500,
            entries=[],
            chapter_coverage=["第1章-第6章 起势立约", "第7章-第14章 中段规则反转", "第15章-第20章 终局兑现"],
        )
        rep_ok = pl.lint_read(full_cov, body, unit_meta=unit_meta, genres=["serial"])
        self.assertTrue(rep_ok["ok"], msg=str(rep_ok))
        self.assertEqual(rep_ok["errors"], [])
        self.assertEqual(rep_ok["warnings"], [])


if __name__ == "__main__":
    unittest.main()
