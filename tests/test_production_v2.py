# -*- coding: utf-8 -*-
"""End-to-end 0.6.0 production orchestrator contracts (Q1/Q3/Q4, R1-R3, O1-O6, E4).

All fixtures are synthetic, isolated in temporary directories, zero network, zero LLM calls.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tests"))

from book_skill_common import ContractError, engine_hash, read_json  # noqa: E402
import distill_skill as ds  # noqa: E402
import production as p  # noqa: E402
from production_common import atomic_json  # noqa: E402
import production_metrics as metrics  # noqa: E402
import production_stages as stages  # noqa: E402
from support.production import drive, executor, legacy_result, model, result  # noqa: E402

SOURCE = (
    "Synthetic source: conditions before conclusions. Reversible trials inform action.\n"
    "Irreversible commitments require external verification before committing.\n"
) * 6

BACKFILL_WORKER = r'''
import json, sys, time, uuid
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from support.production import result

control = Path(sys.argv[2])
packet = json.load(sys.stdin)
tid = packet["task_id"]
start = time.monotonic()
if tid == "s001-u0001":
    time.sleep(0.85)
elif packet["stage"] == "read":
    time.sleep(0.05)
end = time.monotonic()
(control / f"timing-{tid}-{uuid.uuid4().hex[:6]}.json").write_text(
    json.dumps({"task_id": tid, "stage": packet["stage"], "start": start, "end": end}),
    encoding="utf-8",
)
print(json.dumps({
    "result": result(packet),
    "executor": {"host": "fake-backfill", "model": "none", "session_id": uuid.uuid4().hex},
    "usage": {"input_tokens": 10, "output_tokens": 5},
}))
'''

QUOTA_WORKER = r'''
import json, sys, uuid
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from support.production import result

control = Path(sys.argv[2])
packet = json.load(sys.stdin)
calls_file = control / f"call-{uuid.uuid4().hex}.json"
calls_file.write_text(json.dumps({"task_id": packet["task_id"], "stage": packet["stage"]}), encoding="utf-8")

if (control / "quota-active").exists():
    sys.stderr.write("Error: You've hit your usage limit. Try again at 2099-01-01 12:00 UTC\n")
    raise SystemExit(1)

print(json.dumps({
    "result": result(packet),
    "executor": {"host": "fake-quota", "model": "none", "session_id": uuid.uuid4().hex},
    "usage": {"input_tokens": 10, "output_tokens": 5},
}))
'''


def _two_cap_model(units: list[str], *, cap_a_cond: str = "Reversible budget only") -> dict:
    assert len(units) >= 2
    mid = max(1, len(units) // 2)
    u_a = units[:mid]
    u_b = units[mid:] or units[:1]
    return {
        "schema_version": ds.MODEL_SCHEMA_V2,
        "description": "Use for reversible vs irreversible decisions.",
        "core": "Separate reversible trials from irreversible commitments and track explicit conditions.",
        "uses": ["Decide trial vs verification"],
        "inputs": ["Scenario facts and reversibility boundary"],
        "limits": ["Synthetic test fixture only"],
        "capabilities": [
            {
                "id": "cap-a",
                "kind": "knowledge",
                "name": "Reversible Trial",
                "trigger": "Uncertain choice with bounded reversible cost",
                "actions": ["State prediction", "Run bounded pilot"],
                "conditions": [cap_a_cond],
                "changes": ["Switch to external evidence if cost turns irreversible"],
                "evidence": list(u_a),
                "primary_evidence": list(u_a[:1]),
                "epistemic_status": "reconstructed",
                "voice": "author",
                "reality": "method-or-viewpoint",
            },
            {
                "id": "cap-b",
                "kind": "knowledge",
                "name": "Voice Separation",
                "trigger": "Multiple competing claims appear across chapters",
                "actions": ["Keep quoted voices distinct from author claims"],
                "conditions": ["Competing voices exist"],
                "changes": ["Single voice needs no conflict ledger"],
                "evidence": list(u_b),
                "primary_evidence": list(u_b[:1]),
                "epistemic_status": "reconstructed",
                "voice": "author",
                "reality": "method-or-viewpoint",
            },
        ],
        "examples": [
            {
                "id": "ex-a",
                "capabilities": ["cap-a"],
                "task": "Try evening hours for one week?",
                "answer": "Run a one-week reversible pilot and measure nightly margin.",
                "changed_task": "A three-year non-cancellable lease is required.",
                "changed_answer": "Cost is irreversible; collect external demand evidence first.",
                "origin": "synthetic",
            },
            {
                "id": "ex-b",
                "capabilities": ["cap-b"],
                "task": "Summarize an opponent quote in chapter two.",
                "answer": "Label it quoted voice rather than author thesis.",
                "changed_task": "Only the author states a direct rule.",
                "changed_answer": "Record it as author method without inventing a conflict.",
                "origin": "synthetic",
            },
        ],
        "episodes": [],
        "habits": [],
        "procedures": {"status": "not_applicable", "reason": "Explanatory capability only."},
    }


class V2TestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="production-v2-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.src = self.ws / "source.txt"
        self.src.write_text(SOURCE, encoding="utf-8")

    def _product(self, pid="book-v2", genres=None, profiles=None):
        prod = {
            "id": pid,
            "object": "book",
            "title": f"Title {pid}",
            "period": "v1",
            "purpose": "0.6.0 contract verification",
            "profiles": list(profiles or ["knowledge"]),
        }
        if genres is not None:
            prod["genres"] = list(genres)
        return prod

    def _sources(self, path=None):
        return [{"path": str(path or self.src), "role": "primary-text", "period": "v1"}]


class ChunkingAndAutoPolicyTests(V2TestBase):
    def test_genre_defaults_serial_100k_scaling_and_explicit_override(self):
        # 1. serial -> chunk_chars=100000, max_input>=300000, part_input>=220000, read timeout>=2000, lease>read_timeout
        serial_root = self.ws / "serial"
        p.init(serial_root, self._sources(), self._product("serial-book", genres=["serial"]))
        pol = p.read_state(serial_root)["policy"]
        self.assertEqual(pol["chunk_chars"], 100000)
        self.assertGreaterEqual(pol["max_input_chars"], 300000)
        self.assertGreaterEqual(pol["part_input_chars"], 220000)
        read_to = p.stage_timeout(pol, "read")
        self.assertGreaterEqual(read_to, 2000)
        self.assertGreater(pol["lease_seconds"], read_to)
        self.assertEqual(pol["max_attempts"], 3)

        # 2. narrative -> 15000; argument / science / poetry -> 10000
        for genre, expected in (("narrative", 15000), ("argument", 10000), ("science", 10000), ("poetry", 10000)):
            r = self.ws / f"genre-{genre}"
            p.init(r, self._sources(), self._product(f"g-{genre}", genres=[genre]))
            self.assertEqual(p.read_state(r)["policy"]["chunk_chars"], expected, genre)

        # 3. Explicit override is never clobbered
        ov_root = self.ws / "override"
        p.init(ov_root, self._sources(), self._product("ov-book", genres=["serial"]),
               policy={"chunk_chars": 500, "max_attempts": 1, "max_calls": 42})
        ov_pol = p.read_state(ov_root)["policy"]
        self.assertEqual(ov_pol["chunk_chars"], 500)
        self.assertEqual(ov_pol["max_attempts"], 1)
        self.assertEqual(ov_pol["max_calls"], 42)

        # 4. policy_set accepts new 0.6.0 optional keys and rejects invalid ones
        p.policy_set(
            ov_root,
            {
                "two_stage_synthesize": True,
                "two_stage_synthesize_units": 12,
                "host_max_input_chars": 180000,
                "stage_timeout_seconds": {"review-target": 1600, "synthesize-plan": 1300},
            },
            "configure v2 policy keys",
        )
        updated = p.read_state(ov_root)["policy"]
        self.assertTrue(updated["two_stage_synthesize"])
        self.assertEqual(updated["two_stage_synthesize_units"], 12)
        self.assertEqual(updated["host_max_input_chars"], 180000)
        self.assertEqual(updated["stage_timeout_seconds"]["review-target"], 1600)
        with self.assertRaises(ContractError):
            p.policy_set(ov_root, {"two_stage_synthesize": "yes"}, "invalid bool")
        with self.assertRaises(ContractError):
            p.policy_set(ov_root, {"two_stage_synthesize_units": 0}, "invalid threshold")

    def test_v2_uses_smart_chunks_heading_boundaries_while_v1_preserves_chunks(self):
        chap_src = self.ws / "chapters.txt"
        ch1 = "第一章 起点\n" + "这是第一章关于可逆试错边界的合成正文句子。\n" * 10
        ch2 = "第二章 转折\n" + "这是第二章关于不可逆承诺须先取证的合成正文。\n" * 10
        chap_src.write_text(ch1 + ch2, encoding="utf-8")

        limit = int(len(ch1) * 1.05)  # ch2 heading sits right at ~95% of limit (within [0.65, 1.10])
        v2_root = self.ws / "v2-smart"
        p.init(v2_root, self._sources(chap_src), self._product("smart-v2"), policy={"chunk_chars": limit})
        v2_state = p.read_state(v2_root)
        v2_u1 = p.source_text(v2_root, v2_state, "s001-u0001")
        v2_u2 = p.source_text(v2_root, v2_state, "s001-u0002")
        self.assertEqual(v2_u1, ch1)
        self.assertTrue(v2_u2.startswith("第二章 转折\n"))

        v1_root = self.ws / "v1-plain"
        p.init(v1_root, self._sources(chap_src), self._product("plain-v1"), policy={"chunk_chars": limit}, prompts=p.MODULES_V1)
        v1_state = p.read_state(v1_root)
        v1_u1 = p.source_text(v1_root, v1_state, "s001-u0001")
        # Plain chunks() splits past the heading rather than cleanly before "第二章"
        self.assertIn("第二章 转折", v1_u1)


class LintGateTests(V2TestBase):
    def test_lint_gate_blocks_read_merge_synthesize_red_before_green_and_counts_once(self):
        root = self.ws / "lint-run"
        p.init(root, self._sources(), self._product("lint-book"), policy={"chunk_chars": 200, "merge_fanout": 2})

        # --- 1. RED on read: placeholder "未完待续" rejected with lint feedback, no double-counting
        pkt = p.claim(root, "worker")
        tid = pkt["task_id"]
        bad_read = result(pkt)
        bad_read["findings"] = "本单元提出可逆试错前提，后半段未完待续。"
        env = p.collect(root, tid, pkt["claim_token"], bad_read, executor("r-bad"))
        self.assertIsNotNone(env["error"])
        st = p.read_state(root)
        self.assertEqual(st["tasks"][tid]["status"], "failed")
        self.assertEqual(st["tasks"][tid]["error_class"], "lint")
        self.assertEqual(st["tasks"][tid]["feedback"]["origin"], "lint")
        self.assertEqual(metrics.metrics(root)["lint_rejections"], 1)

        # Next claim carries lint feedback; truncated findings also rejected
        pkt2 = p.claim(root, "worker", wanted=tid)
        self.assertIsNotNone(pkt2)
        self.assertEqual(pkt2["feedback"]["origin"], "lint")
        self.assertEqual(pkt2["attempt"], 2)
        trunc_read = result(pkt2)
        trunc_read["findings"] = "这是一段超过二十个汉字但是在句子正中间突然截断没有标点结尾的测试发现内容"
        env2 = p.collect(root, tid, pkt2["claim_token"], trunc_read, executor("r-trunc"))
        self.assertIsNotNone(env2["error"])
        self.assertEqual(metrics.metrics(root)["lint_rejections"], 2)

        # GREEN on read: fix and resubmit
        pkt3 = p.claim(root, "worker", wanted=tid)
        self.assertEqual(pkt3["attempt"], 3)
        env3 = p.collect(root, tid, pkt3["claim_token"], result(pkt3), executor("r-ok"))
        self.assertIsNone(env3["error"])
        self.assertEqual(p.read_state(root)["tasks"][tid]["status"], "done")

        # Complete remaining reads so merge becomes claimable
        while True:
            st = p.read_state(root)
            if all(st["tasks"][u]["status"] == "done" for u in st["units"]):
                break
            r_pkt = p.claim(root, "worker")
            p.collect(root, r_pkt["task_id"], r_pkt["claim_token"], result(r_pkt), executor(r_pkt["claim_token"]))

        # --- 2. RED on merge: silently dropping non-empty child limitations rejected
        m_pkt = None
        while (cand := p.claim(root, "worker")):
            if cand["stage"] == "merge":
                m_pkt = cand
                break
            p.collect(root, cand["task_id"], cand["claim_token"], result(cand), executor(cand["claim_token"]))
        self.assertIsNotNone(m_pkt)
        bad_merge = result(m_pkt)
        bad_merge["limitations"] = []  # children have ["Synthetic fixture only"]
        m_env = p.collect(root, m_pkt["task_id"], m_pkt["claim_token"], bad_merge, executor("m-bad"))
        self.assertIsNotNone(m_env["error"])
        self.assertEqual(p.read_state(root)["tasks"][m_pkt["task_id"]]["error_class"], "lint")
        self.assertEqual(metrics.metrics(root)["lint_rejections"], 3)

        # GREEN on merge
        m_pkt2 = p.claim(root, "worker", wanted=m_pkt["task_id"])
        self.assertEqual(m_pkt2["feedback"]["origin"], "lint")
        m_env2 = p.collect(root, m_pkt2["task_id"], m_pkt2["claim_token"], result(m_pkt2), executor("m-ok"))
        self.assertIsNone(m_env2["error"])

        # Advance to synthesize
        s_pkt = None
        while (cand := p.claim(root, "worker")):
            if cand["stage"] == "synthesize":
                s_pkt = cand
                break
            p.collect(root, cand["task_id"], cand["claim_token"], result(cand), executor(cand["claim_token"]))
        self.assertIsNotNone(s_pkt)

        # --- 3. RED on synthesize: explicit fabricated quote rejected
        bad_synth = result(s_pkt)
        bad_synth["capabilities"][0]["quotes"] = [
            {"unit": s_pkt["source_units"][0], "text": "这是一句原文里绝对不存在的编造引文内容"}
        ]
        s_env = p.collect(root, s_pkt["task_id"], s_pkt["claim_token"], bad_synth, executor("s-bad"))
        self.assertIsNotNone(s_env["error"])
        self.assertEqual(p.read_state(root)["tasks"]["synthesize"]["status"], "failed")
        self.assertEqual(p.read_state(root)["tasks"]["synthesize"]["error_class"], "lint")
        self.assertEqual(metrics.metrics(root)["lint_rejections"], 4)

        # GREEN on synthesize & finish pipeline
        s_pkt2 = p.claim(root, "worker", wanted="synthesize")
        self.assertEqual(s_pkt2["feedback"]["origin"], "lint")
        s_env2 = p.collect(root, s_pkt2["task_id"], s_pkt2["claim_token"], result(s_pkt2), executor("s-ok"))
        self.assertIsNone(s_env2["error"])

        drive(p, root)
        self.assertEqual(p.status(root)["status"], "built-pending-runtime")
        self.assertEqual(metrics.metrics(root)["lint_rejections"], 4)


class TwoStageSynthesisAndTwoTrackReviewTests(V2TestBase):
    def test_two_stage_synthesis_with_primary_context_end_to_end(self):
        big_src = self.ws / "big.txt"
        big_src.write_text(
            "".join(
                f"第{i}章 章节{i}\n第{i}章核心论述：可逆试错在边界内可行，不可逆投入须先查外部证据。\n" * 6
                for i in range(1, 8)
            ),
            encoding="utf-8",
        )
        root = self.ws / "two-stage"
        p.init(
            root,
            self._sources(big_src),
            self._product("big-book", profiles=["thought"]),
            policy={"chunk_chars": 200, "merge_fanout": 3, "two_stage_synthesize_units": 4},
        )
        st0 = p.read_state(root)
        self.assertGreater(len(st0["units"]), 4)
        self.assertIn("synthesize-plan", st0["tasks"])
        self.assertIn("synthesize-plan", st0["tasks"]["synthesize"]["deps"])

        seen_synth_packet = None
        seen_stages = []
        while (pkt := p.claim(root, "worker")):
            seen_stages.append(pkt["stage"])
            if pkt["stage"] == "synthesize":
                seen_synth_packet = pkt
            p.collect(root, pkt["task_id"], pkt["claim_token"], result(pkt), executor(pkt["claim_token"]))

        self.assertIn("synthesize-plan", seen_stages)
        self.assertIsNotNone(seen_synth_packet)
        self.assertIn("plan", seen_synth_packet)
        self.assertIn("primary_context", seen_synth_packet)
        primary_uid = seen_synth_packet["plan"]["capabilities"][0]["primary_evidence"][0]
        self.assertIn(primary_uid, seen_synth_packet["primary_context"])
        self.assertIn("可逆试错", seen_synth_packet["primary_context"][primary_uid]["text"])

        final = p.status(root)
        self.assertEqual(final["status"], "built-pending-runtime")
        ds.verify(root / final["package"])

    def test_two_track_graded_review_advisory_backlog_and_incremental_convergence(self):
        root = self.ws / "two-track"
        p.init(root, self._sources(), self._product("review-book"), policy={"chunk_chars": 200, "merge_fanout": 2})

        # Advance to review-target while tracking all stages seen across the entire run
        seen_stages = []
        while (pkt := p.claim(root, "worker")):
            seen_stages.append(pkt["stage"])
            if pkt["stage"] == "review-target":
                break
            body = _two_cap_model(pkt["source_units"]) if pkt["stage"] == "synthesize" else result(pkt)
            p.collect(root, pkt["task_id"], pkt["claim_token"], body, executor(pkt["claim_token"]))
        self.assertEqual(pkt["stage"], "review-target")

        # RED 1: Attempting to downgrade a blocking category (voice-error) to advisory is rejected!
        downgraded = {
            "decisions": {k: {"verdict": "pass", "reason": "ok"} for k in pkt["assigned"]},
            "blocking_issues": [],
            "advisory_notes": ["trying to downgrade"],
            "repairs": [{
                "stage": "synthesize",
                "targets": [pkt["assigned"][0]],
                "category": "voice-error",
                "severity": "advisory",
                "problem": "downgraded voice error",
            }],
            "coverage_assessment": "bad downgrade",
        }
        bad_env = p.collect(root, pkt["task_id"], pkt["claim_token"], downgraded, executor("rev-bad-grade"))
        self.assertIsNotNone(bad_env["error"])
        self.assertIn("blocking", bad_env["error"])

        # Now run Round 1 with blocking failure on cap-a + advisory note on cap-b, then Round 2 incremental pass with advisory note
        r1_failed = False
        r2_targets = []

        def respond(cur):
            nonlocal r1_failed
            st = cur["stage"]
            if st == "synthesize":
                cond = "Reversible budget strictly bounded" if cur.get("feedback") else "Reversible budget only"
                return _two_cap_model(cur["source_units"], cap_a_cond=cond)
            if st == "review-target":
                assigned = cur["assigned"]
                if not r1_failed and "cap-a" in assigned:
                    r1_failed = True
                    return {
                        "decisions": {
                            k: ({"verdict": "fail", "reason": "cap-a missing bound"} if k == "cap-a" else {"verdict": "pass", "reason": "verified"})
                            for k in assigned
                        },
                        "blocking_issues": ["cap-a misses strict reversibility bound"],
                        "advisory_notes": ["Minor polish note"],
                        "repairs": [{
                            "stage": "synthesize",
                            "targets": ["cap-a"],
                            "category": "qualifier-loss",
                            "severity": "blocking",
                            "problem": "tighten cap-a condition",
                        }],
                        "coverage_assessment": "Round 1 target track",
                    }
                r2_targets.extend(assigned)
                return {
                    "decisions": {k: {"verdict": "pass", "reason": "verified"} for k in assigned},
                    "blocking_issues": [],
                    "advisory_notes": ["Optional wording polish on cap-a"],
                    "repairs": [{
                        "stage": "synthesize",
                        "targets": ["cap-a"] if "cap-a" in assigned else [assigned[0]],
                        "category": "wording-polish",
                        "severity": "advisory",
                        "problem": "optional wording polish",
                    }],
                    "coverage_assessment": "Round 2 advisory-only pass",
                }
            if st == "review-coverage":
                return {
                    "blocking_issues": [],
                    "advisory_notes": ["Advisory coverage suggestion"],
                    "repairs": [],
                    "coverage_assessment": "Full coverage ok",
                }
            return result(cur)

        while (cur := p.claim(root, "worker")):
            seen_stages.append(cur["stage"])
            p.collect(root, cur["task_id"], cur["claim_token"], respond(cur), executor(cur["claim_token"]))

        final = p.status(root)
        self.assertEqual(final["status"], "built-pending-runtime")
        state = p.read_state(root)
        self.assertEqual(state["tasks"]["review"]["mode"], "python")
        # Round 1 ran review-coverage once; Round 2 reused review-coverage cache and ONLY re-reviewed cap-a + ex-a!
        self.assertEqual(seen_stages.count("review-coverage"), 1)
        self.assertEqual(set(r2_targets), {"cap-a", "ex-a"})
        # Advisory notes did NOT block pass and landed in review_backlog!
        self.assertTrue(state.get("review_backlog"))
        self.assertGreaterEqual(metrics.metrics(root)["review_backlog"], 1)


class SchedulingAndStabilityTests(V2TestBase):
    def test_o1_continuous_backfill_launches_third_task_before_slow_task_finishes(self):
        root = self.ws / "backfill"
        p.init(root, self._sources(), self._product("backfill"), policy={"chunk_chars": 200, "merge_fanout": 2, "parallel": 2})
        self.assertGreaterEqual(len(p.read_state(root)["units"]), 3)

        control = self.ws / "backfill-ctrl"
        control.mkdir()
        script = self.ws / "backfill_worker.py"
        script.write_text(BACKFILL_WORKER, encoding="utf-8")
        cmd = [sys.executable, "-B", str(script), str(ROOT / "tests"), str(control)]

        outcome = p.run([root], cmd, parallel=2)
        self.assertFalse(outcome["quota_paused"])
        self.assertEqual(outcome["runs"][0]["status"], "built-pending-runtime")

        timings = {
            data["task_id"]: data
            for fp in control.glob("timing-*.json")
            for data in [read_json(fp)]
        }
        self.assertIn("s001-u0001", timings)
        self.assertIn("s001-u0002", timings)
        self.assertIn("s001-u0003", timings)
        # Task 3 started BEFORE slow Task 1 finished (proves FIRST_COMPLETED continuous backfill, not round barrier!)
        self.assertLess(timings["s001-u0003"]["start"], timings["s001-u0001"]["end"])

    def test_o2_quota_circuit_breaker_preserves_attempts_and_resumes_cleanly(self):
        root = self.ws / "quota-run"
        p.init(root, self._sources(), self._product("quota-book"), policy={"chunk_chars": 200, "merge_fanout": 2, "parallel": 1})

        control = self.ws / "quota-ctrl"
        control.mkdir()
        (control / "quota-active").write_text("1", encoding="utf-8")
        script = self.ws / "quota_worker.py"
        script.write_text(QUOTA_WORKER, encoding="utf-8")
        cmd = [sys.executable, "-B", str(script), str(ROOT / "tests"), str(control)]

        t0 = time.monotonic()
        paused = p.run([root], cmd, parallel=1)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 8.0)
        self.assertTrue(paused["quota_paused"])
        self.assertEqual(len(list(control.glob("call-*.json"))), 1)

        st = p.read_state(root)
        t1 = st["tasks"]["s001-u0001"]
        self.assertEqual(t1["status"], "failed")
        self.assertEqual(t1["error_class"], "quota")
        self.assertEqual(t1["attempts"], 0)  # attempts NOT burned!
        self.assertEqual(t1.get("transient", 0), 0)
        self.assertIn("quota limit reached", st.get("stop_reason", ""))
        self.assertIsInstance(st.get("cooldown_until"), float)
        self.assertGreater(st["cooldown_until"], time.time())
        # Status exposes cooldown_until, claim returns None while in cooldown, metrics counts exactly once
        st_view = p.status(root)
        self.assertEqual(st_view["cooldown_until"], st["cooldown_until"])
        self.assertIsNone(p.claim(root, "worker"))
        self.assertEqual(metrics.metrics(root)["quota_pauses"], 1)

        # Lift quota and expire cooldown -> resumes and completes cleanly!
        (control / "quota-active").unlink()
        st = p.read_state(root)
        st["cooldown_until"] = time.time() - 1
        p.save(root, st)

        resumed = p.run([root], cmd, parallel=2)
        self.assertFalse(resumed["quota_paused"])
        self.assertEqual(resumed["runs"][0]["status"], "built-pending-runtime")
        self.assertNotIn("cooldown_until", p.read_state(root))
        self.assertEqual(metrics.metrics(root)["quota_pauses"], 1)

    def test_o3_release_rolls_back_lease_attempts_and_usage(self):
        root = self.ws / "release-run"
        p.init(root, self._sources(), self._product("release-book"), policy={"chunk_chars": 200, "merge_fanout": 2, "parallel": 2})

        pkt1 = p.claim(root, "owner-a")
        pkt2 = p.claim(root, "owner-b")
        self.assertIsNotNone(pkt1)
        self.assertIsNotNone(pkt2)
        mid_state = p.read_state(root)
        self.assertEqual(mid_state["usage"]["calls"], 2)
        self.assertGreater(mid_state["usage"]["input_chars"], 0)

        rel_a = p.release(root, owner="owner-a")
        self.assertEqual(rel_a["released"], [pkt1["task_id"]])
        after_a = p.read_state(root)
        self.assertEqual(after_a["tasks"][pkt1["task_id"]]["status"], "queued")
        self.assertEqual(after_a["tasks"][pkt1["task_id"]]["attempts"], 0)
        self.assertNotIn("lease", after_a["tasks"][pkt1["task_id"]])
        self.assertEqual(after_a["tasks"][pkt2["task_id"]]["status"], "running")
        self.assertEqual(after_a["usage"]["calls"], 1)

        rel_b = p.release(root, task_id=pkt2["task_id"])
        self.assertEqual(rel_b["released"], [pkt2["task_id"]])
        after_b = p.read_state(root)
        self.assertEqual(after_b["usage"]["calls"], 0)
        self.assertEqual(after_b["usage"]["input_chars"], 0)
        self.assertTrue(any(e.get("type") == "release" for e in after_b["events"]))

        # Reclaimable immediately at attempt=1
        reclaimed = p.claim(root, "owner-c", wanted=pkt1["task_id"])
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["attempt"], 1)

    def test_o4_active_seconds_immune_to_overnight_machine_sleep(self):
        root = self.ws / "sleep-run"
        p.init(root, self._sources(), self._product("sleep-book"),
               policy={"chunk_chars": 200, "merge_fanout": 2, "max_seconds": 3000})

        pkt = p.claim(root, "worker")
        st = p.read_state(root)
        # Simulate machine lid closed for 100,000 seconds (~27 hours)
        st["tasks"][pkt["task_id"]]["lease"]["started_at"] = time.time() - 100000
        p.save(root, st)

        p.collect(root, pkt["task_id"], pkt["claim_token"], result(pkt), executor("w1"))
        after = p.read_state(root)
        self.assertGreaterEqual(after["usage"]["elapsed_seconds"], 99000)
        cap = p.stage_timeout(after["policy"], "read") + 60
        self.assertLessEqual(after["usage"]["active_seconds"], cap)
        self.assertLess(metrics.metrics(root)["active_task_seconds"], 1000)

        # Next claim STILL succeeds because budget checks active_seconds (<= 660 < 3000), not wall elapsed_seconds!
        nxt = p.claim(root, "worker")
        self.assertIsNotNone(nxt)

    def test_o6_compact_request_json_and_prune_requests_preserves_winners_and_results(self):
        root = self.ws / "prune-run"
        p.init(root, self._sources(), self._product("prune-book"), policy={"chunk_chars": 200, "merge_fanout": 2})

        pkt1 = p.claim(root, "worker")
        tid = pkt1["task_id"]
        req1_path = root / p.read_state(root)["tasks"][tid]["request"]
        raw_req1 = req1_path.read_text(encoding="utf-8")
        # Compact JSON has no pretty-printed indentation newlines
        self.assertNotIn("\n  ", raw_req1)

        # Fail attempt 1 (lint error) so attempt 2 creates a second winning directory
        bad = result(pkt1)
        bad["findings"] = "包含未完成占位符 TODO。"
        p.collect(root, tid, pkt1["claim_token"], bad, executor("fail-1"))
        res1_path = req1_path.with_name("result.json")
        res1_bytes = res1_path.read_bytes()

        drive(p, root)
        self.assertEqual(p.status(root)["status"], "built-pending-runtime")
        win_req_path = root / p.read_state(root)["tasks"][tid]["request"]
        win_req_bytes = win_req_path.read_bytes()

        pruned = p.prune_requests(root)
        self.assertGreaterEqual(pruned["pruned"], 1)
        self.assertGreater(pruned["bytes_saved"], 0)
        # Failed request replaced with compact stub; failed result.json and winning request untouched
        stub = read_json(req1_path)
        self.assertTrue(stub["pruned"])
        self.assertEqual(stub["task_id"], tid)
        self.assertEqual(res1_path.read_bytes(), res1_bytes)
        self.assertEqual(win_req_path.read_bytes(), win_req_bytes)
        self.assertEqual(p.status(root)["status"], "built-pending-runtime")

        # Second prune is idempotent
        pruned2 = p.prune_requests(root)
        self.assertEqual(pruned2["pruned"], 0)
        self.assertEqual(pruned2["bytes_saved"], 0)

    def test_v2_structural_merge_resharding_and_sync_preserves_dynamic_tasks(self):
        big_src = self.ws / "merge-reshard.txt"
        big_src.write_text(SOURCE * 2, encoding="utf-8")
        root = self.ws / "merge-reshard"
        p.init(
            root,
            self._sources(big_src),
            self._product("reshard-book"),
            policy={"chunk_chars": 200, "merge_fanout": 4},
        )
        # Complete all reads directly so merge-0-0 (4 deps > 2) stays queued and claimable
        for uid in list(p.read_state(root)["units"]):
            pkt = p.claim(root, "worker", wanted=uid)
            self.assertIsNotNone(pkt)
            p.collect(root, pkt["task_id"], pkt["claim_token"], result(pkt), executor(pkt["claim_token"]))

        m_pkt = p.claim(root, "worker", wanted="merge-0-0")
        self.assertIsNotNone(m_pkt)
        self.assertGreater(len(p.read_state(root)["tasks"]["merge-0-0"]["deps"]), 2)
        p.collect(
            root,
            m_pkt["task_id"],
            m_pkt["claim_token"],
            {},
            executor("m-too-large"),
            error="worker exited 1",
            detail='{"error": {"code": "input_too_large"}}',
        )
        st = p.read_state(root)
        pre_tasks = [k for k in st["tasks"] if k.startswith("merge-pre-merge-0-0-")]
        self.assertGreaterEqual(len(pre_tasks), 1)
        # Complete one pre-merge and call sync(): pre-merge and split parent must survive re-plan!
        pre_pkt = p.claim(root, "worker", wanted=pre_tasks[0])
        self.assertIsNotNone(pre_pkt)
        p.collect(root, pre_pkt["task_id"], pre_pkt["claim_token"], result(pre_pkt), executor("pre-ok"))
        p.sync(root)
        st_after = p.read_state(root)
        self.assertIn(pre_tasks[0], st_after["tasks"])
        self.assertEqual(st_after["tasks"][pre_tasks[0]]["status"], "done")
        self.assertIn(pre_tasks[0], st_after["tasks"]["merge-0-0"]["deps"])


class HostOpsCLIAndAssetReuseTests(V2TestBase):
    def _cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production.py"), *map(str, args)],
            capture_output=True,
            text=True,
        )

    def test_o5_host_assisted_cli_batch_check_collect_refit_release_and_prune(self):
        root = self.ws / "cli-root"
        ops_dir = self.ws / "host-ops"
        init_proc = self._cli(
            "init", "--root", root, "--source", self.src,
            "--id", "cli-book", "--title", "CLI Book", "--period", "v1",
            "--purpose", "CLI test", "--profile", "knowledge", "--chunk-chars", "200",
        )
        self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
        self.assertEqual(p.read_state(root)["policy"]["chunk_chars"], 200)

        # claim --batch 2 --kind read --format prompt
        claim_proc = self._cli(
            "claim", "--root", root, "--owner", "host", "--batch", "2",
            "--kind", "read", "--out-dir", ops_dir, "--format", "prompt",
        )
        self.assertEqual(claim_proc.returncode, 0, claim_proc.stderr)
        claimed = json.loads(claim_proc.stdout)
        self.assertEqual(claimed["count"], 2)
        t1, t2 = claimed["claimed"][0]["tid"], claimed["claimed"][1]["tid"]
        r1, r2 = Path(claimed["claimed"][0]["result"]), Path(claimed["claimed"][1]["result"])

        pkt1 = p.packet(root, p.read_state(root), t1)
        pkt2 = p.packet(root, p.read_state(root), t2)
        bad1 = result(pkt1)
        bad1["findings"] = "存在未完待续占位符。"
        atomic_json(r1, bad1)
        atomic_json(r2, result(pkt2))

        # collect --response --check (zero side-effects!)
        single_resp = self.ws / "single-resp.json"
        atomic_json(single_resp, {
            "task_id": t1,
            "claim_token": claimed["claimed"][0]["token"],
            "result": bad1,
            "executor": executor("chk-1"),
        })
        snap = (root / "state.json").read_bytes()
        chk_single = self._cli("collect", "--root", root, "--response", single_resp, "--check")
        self.assertEqual(chk_single.returncode, 0, chk_single.stderr)
        self.assertFalse(json.loads(chk_single.stdout)["ok"])
        self.assertEqual((root / "state.json").read_bytes(), snap)

        # collect --dir --check (zero side-effects!)
        chk_dir = self._cli("collect", "--root", root, "--dir", ops_dir, "--check")
        self.assertEqual(chk_dir.returncode, 0, chk_dir.stderr)
        chk_dir_data = json.loads(chk_dir.stdout)
        self.assertTrue(chk_dir_data["check_only"])
        self.assertEqual([x["tid"] for x in chk_dir_data["failed"]], [t1])
        self.assertEqual((root / "state.json").read_bytes(), snap)

        # collect --dir (real): collects t2, preserves t1 for in-place fix
        col_dir = self._cli("collect", "--root", root, "--dir", ops_dir)
        self.assertEqual(col_dir.returncode, 0, col_dir.stderr)
        col_data = json.loads(col_dir.stdout)
        self.assertEqual([x["tid"] for x in col_data["collected"]], [t2])
        self.assertEqual([x["tid"] for x in col_data["failed"]], [t1])

        # Fix t1, expire its lease, and recover via `refit` CLI!
        atomic_json(r1, result(pkt1))
        st = p.read_state(root)
        st["tasks"][t1]["lease"]["until"] = time.time() - 10
        p.save(root, st)
        refit_proc = self._cli("refit", "--root", root, "--out-dir", ops_dir, "--owner", "host")
        self.assertEqual(refit_proc.returncode, 0, refit_proc.stderr)
        refit_data = json.loads(refit_proc.stdout)
        self.assertEqual([x["tid"] for x in refit_data["reclaimed"]], [t1])
        self.assertEqual([x["tid"] for x in refit_data["collect"]["collected"]], [t1])
        self.assertEqual(p.read_state(root)["tasks"][t1]["status"], "done")

        # Claim another task and release via CLI
        c_next = p.claim(root, "cli-rel-owner")
        self.assertIsNotNone(c_next)
        rel_proc = self._cli("release", "--root", root, "--owner", "cli-rel-owner")
        self.assertEqual(rel_proc.returncode, 0, rel_proc.stderr)
        self.assertEqual(json.loads(rel_proc.stdout)["released"], [c_next["task_id"]])

        # prune-requests CLI
        prune_proc = self._cli("prune-requests", "--root", root)
        self.assertEqual(prune_proc.returncode, 0, prune_proc.stderr)
        self.assertIn("bytes_saved", json.loads(prune_proc.stdout))

    def test_claim_cli_rejects_batch_only_flags_without_batch(self):
        root = self.ws / "cli-claim-guard"
        p.init(root, self._sources(), self._product("claim-guard"), policy={"chunk_chars": 200, "merge_fanout": 2})

        for extra in (
            ("--kind", "read"),
            ("--out-dir", self.ws / "unexpected-ops"),
            ("--format", "json"),
            ("--format", "prompt"),
        ):
            proc = self._cli("claim", "--root", root, "--owner", "host", *extra)
            self.assertNotEqual(proc.returncode, 0, f"expected failure for {extra}: {proc.stdout}")
            self.assertIn("--batch", proc.stderr)
        # No task was claimed and no out-dir was created
        self.assertEqual(p.read_state(root)["usage"]["calls"], 0)
        self.assertFalse((self.ws / "unexpected-ops").exists())

        # Normal single claim without batch-only flags still works
        ok_proc = self._cli("claim", "--root", root, "--owner", "host")
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertIn("task_id", json.loads(ok_proc.stdout))

    def test_e4_fork_reuses_v1_reads_and_refuses_changed_source_or_legacy_read_v1(self):
        # 1. Completed 0.5.2 v1 pipeline -> fork to 0.6.0 v2 reuses all matching read units
        v1_root = self.ws / "old-v1"
        p.init(v1_root, self._sources(), self._product("fork-book"),
               policy={"chunk_chars": 200, "merge_fanout": 2}, prompts=p.MODULES_V1)
        drive(p, v1_root)
        self.assertEqual(p.status(v1_root)["status"], "built-pending-runtime")

        v2_root = self.ws / "new-v2"
        forked = p.fork(v1_root, v2_root, reuse_reads=True)
        total = len(p.read_state(v1_root)["units"])
        self.assertEqual(forked["reused_reads"], total)
        self.assertEqual(forked["skipped_reads"], 0)
        # Driving v2_root skips ALL read stages!
        seen = drive(p, v2_root)
        self.assertNotIn("read", seen)
        self.assertIn("review-target", seen)
        self.assertEqual(p.status(v2_root)["status"], "built-pending-runtime")
        # Check imported_read_v2 marker persisted on reused result
        u1_out = read_json(v2_root / p.read_state(v2_root)["tasks"]["s001-u0001"]["output"])
        self.assertTrue(u1_out.get("imported_read_v2"))

        # 2. RED: Modified source file must NOT falsely reuse reads
        self.src.write_text(SOURCE + "New appended paragraph changing text_sha256.\n", encoding="utf-8")
        v2_changed = self.ws / "new-v2-changed"
        forked_changed = p.fork(v1_root, v2_changed, reuse_reads=True)
        self.assertEqual(forked_changed["reused_reads"], 0)
        self.assertEqual(forked_changed["skipped_reads"], forked_changed["total_units"])

        # 3. RED: 0.5.0 legacy read/1 (no entries) must NOT fabricate entries when forked to v2
        legacy_src = self.ws / "legacy.txt"
        legacy_src.write_text(SOURCE, encoding="utf-8")
        leg_root = self.ws / "old-legacy"
        p.init(leg_root, self._sources(legacy_src), self._product("legacy-fork"),
               policy={"chunk_chars": 200, "merge_fanout": 2}, prompts=p.PROMPTS)
        drive(p, leg_root, legacy_result)
        self.assertEqual(p.status(leg_root)["status"], "built-pending-runtime")

        leg_fork = self.ws / "legacy-to-v2"
        fork_leg = p.fork(leg_root, leg_fork, reuse_reads=True)
        self.assertEqual(fork_leg["reused_reads"], 0)
        self.assertEqual(fork_leg["skipped_legacy"], fork_leg["total_units"])

    def test_e4_export_reading_notes_is_read_only_and_declares_l3_boundary(self):
        root = self.ws / "export-src"
        p.init(root, self._sources(), self._product("export-book"), policy={"chunk_chars": 200, "merge_fanout": 2})
        drive(p, root)
        self.assertEqual(p.status(root)["status"], "built-pending-runtime")

        before_state = (root / "state.json").read_bytes()
        out_dir = self.ws / "l3-notes"
        proc = self._cli("export-reading-notes", "--root", root, "--out-dir", out_dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        exported = json.loads(proc.stdout)

        # Pure read-only: root/state.json untouched
        self.assertEqual((root / "state.json").read_bytes(), before_state)
        self.assertEqual(exported["schema_version"], "reading-notes-export/1")
        self.assertEqual(exported["units_exported"], exported["units_total"])
        self.assertTrue(exported["has_overview"])
        self.assertTrue(exported["has_ledger"])

        self.assertTrue((out_dir / "manifest.json").is_file())
        self.assertTrue((out_dir / "overview.md").is_file())
        self.assertTrue((out_dir / "ledger.json").is_file())
        readme = (out_dir / "README.md").read_text(encoding="utf-8")
        self.assertIn("不构成 L3 正式验收通过", readme)
        self.assertIn("thinking_audit", readme)
        for uid in p.read_state(root)["units"]:
            note = (out_dir / "units" / f"{uid}.md").read_text(encoding="utf-8")
            self.assertIn(f"# {uid}", note)
            self.assertIn("## Findings", note)
            self.assertIn("## Entries", note)

    def test_legacy_engine_hash_and_v1_modules_unchanged(self):
        self.assertEqual(
            engine_hash(),
            "0c46fbece9f3075bcca8a8980a70a72eacac3756403386e4ae74cbdc5060ec63",
        )
        v1 = read_json(p.MODULES_V1)
        self.assertEqual(v1["schema_version"], "stage-modules/1")


if __name__ == "__main__":
    unittest.main()
