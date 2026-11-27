"""Contracts for 0.6.0 evaluation upgrades: preflight, parallel execution, quota pause/resume, batch & scaffolding."""
from pathlib import Path
import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tests"))

import production as p
import production_eval as ev
import production_loop as loop
from book_skill_common import ContractError, read_json
from production_common import atomic_json
from support.production import drive, executor, model, result

SOURCE = (
    "Chapter 1 Conditions\n"
    "Synthetic source: conditions before conclusions. Reversible trials can inform action.\n" * 6
    + "Chapter 2 Limits\n"
    + "Irreversible commitments require prior demand evidence before deciding.\n" * 6
)

PARALLEL_WORKER = r'''
import json, os, sys, time, uuid
from pathlib import Path

control = Path(sys.argv[1])
delay = float(sys.argv[2])
packet = json.load(sys.stdin)
start = time.monotonic()
time.sleep(delay)

if "conversation" in packet:
    conv = packet["conversation"]
    last = conv[-1]["content"]
    if "irreversible-turn-2" in last:
        answer = "Specify the conditions and revise because the commitment is now irreversible."
    else:
        answer = f"Specify the conditions before drawing a conclusion (turn {len(conv)})."
    body = {"answer": answer}
    kind = "answer"
    tag = last
else:
    body = {
        "dimensions": {
            d: {"score": 2, "reason": "Synthetic evidence.", "excerpt": "Specify the conditions"}
            for d in packet["dimensions"]
        },
        "hard_failures": [],
        "attribution": [],
    }
    kind = "review"
    tag = packet["turns"][0]

end = time.monotonic()
entry = {
    "kind": kind,
    "tag": tag,
    "conv_len": len(packet["conversation"]) if "conversation" in packet else None,
    "has_turn2_text": "irreversible-turn-2" in json.dumps(packet, ensure_ascii=False),
    "conversation": packet.get("conversation"),
    "answers": packet.get("answers"),
    "start": start,
    "end": end,
    "elapsed": end - start,
}
rec = control / f"trace-{uuid.uuid4().hex}.json"
rec.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")

print(json.dumps({
    "result": body,
    "executor": {"host": "fake-parallel", "model": "none", "session_id": uuid.uuid4().hex},
    "usage": {"input_tokens": 12, "output_tokens": 6},
}))
'''

QUOTA_WORKER = r'''
import json, sys, uuid
from pathlib import Path

control = Path(sys.argv[1])
trip_marker = sys.argv[2]
packet = json.load(sys.stdin)
payload_str = json.dumps(packet, ensure_ascii=False)

is_answer = "conversation" in packet
kind = "answer" if is_answer else "review"
label = packet["conversation"][-1]["content"] if is_answer else packet["turns"][0]
(control / f"call-{uuid.uuid4().hex}.json").write_text(
    json.dumps({"kind": kind, "label": label}, ensure_ascii=False),
    encoding="utf-8",
)

if (control / "quota-active").exists() and is_answer and trip_marker in label:
    sys.stderr.write("Error: You\u2019ve hit your usage limit. Try again in 30 minutes.\n")
    raise SystemExit(1)

if is_answer:
    body = {"answer": f"Specify the conditions carefully for: {label}"}
else:
    body = {
        "dimensions": {
            d: {"score": 2, "reason": "Synthetic evidence.", "excerpt": "Specify the conditions"}
            for d in packet["dimensions"]
        },
        "hard_failures": [],
        "attribution": [],
    }

print(json.dumps({
    "result": body,
    "executor": {"host": "fake-quota", "model": "none", "session_id": uuid.uuid4().hex},
    "usage": {"input_tokens": 10, "output_tokens": 5},
}))
'''


def two_cap_result(packet):
    body = result(packet)
    if packet["stage"] == "synthesize":
        units = list(packet["source_units"])
        cap1 = copy.deepcopy(body["capabilities"][0])
        cap1["primary_evidence"] = units[:1]
        cap2 = copy.deepcopy(cap1)
        cap2.update(
            id="irreversible-guard",
            name="Irreversible commitment guard",
            trigger="Commitment carries irreversible cost",
            conditions=["Cost cannot be easily rolled back"],
            changes=["Small reversible pilot becomes available"],
            evidence=units,
            primary_evidence=units[-1:],
        )
        body["capabilities"] = [cap1, cap2]
        body["examples"].append({
            "id": "lease",
            "capabilities": ["irreversible-guard"],
            "task": "Sign a five-year lease?",
            "answer": "Gather prior demand evidence before committing.",
            "changed_task": "A cancelable one-week pop-up is offered.",
            "changed_answer": "Run the reversible pop-up pilot first.",
            "origin": "synthetic",
        })
    return body


def complete_suite(targets=("conditional",)):
    cases = []
    for g in sorted(ev.GROUPS):
        if g == "correction":
            turns = [f"Case {g}: explain this uncertain choice.", "Case correction: irreversible-turn-2 update."]
        else:
            turns = [f"Case {g}: explain this uncertain choice."]
        cases.append({
            "id": g,
            "group": g,
            "turns": turns,
            "rubric": "Synthetic review only.",
            "targets": list(targets),
            "condition": "changed" if g == "changed" else "normal",
            "held_out": g == "changed",
        })
    return {"schema_version": "production-eval/1", "cases": cases}


class EvalV2Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="eval-v2-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.root = self.ws / "pipeline"
        self.src = self.ws / "source.txt"
        self.src.write_text(SOURCE, encoding="utf-8")
        self.product = {
            "id": "synthetic",
            "object": "book",
            "title": "Synthetic Manual",
            "period": "v1",
            "purpose": "Eval v2 contracts",
            "profiles": ["knowledge"],
        }
        p.init(
            self.root,
            [{"path": str(self.src), "role": "primary-text", "period": "v1"}],
            dict(self.product),
            {"chunk_chars": 200, "merge_fanout": 2},
        )

    def build_candidate(self, respond=result):
        drive(p, self.root, respond)
        built = p.status(self.root)
        return self.root / built["package"]


class PreflightTests(EvalV2Base):
    def test_preflight_pass_and_exact_failure_gaps(self):
        candidate = self.build_candidate(two_cap_result)
        good_suite = complete_suite(targets=("conditional", "irreversible-guard"))
        ok_res = ev.preflight_suite(candidate, good_suite)
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["missing_groups"], [])
        self.assertEqual(ok_res["missing_target_coverage"], {})
        self.assertFalse(ok_res["missing_held_out_changed"])
        self.assertEqual(ok_res["reused_held_out"], [])
        self.assertEqual(ok_res["unknown_targets"], [])
        self.assertEqual(ok_res["errors"], [])

        # 1) Missing group -> fails preflight, prepare fails without creating run dir
        missing_group_suite = copy.deepcopy(good_suite)
        missing_group_suite["cases"] = [c for c in missing_group_suite["cases"] if c["group"] != "boundary"]
        res_g = ev.preflight_suite(candidate, missing_group_suite)
        self.assertFalse(res_g["ok"])
        self.assertEqual(res_g["missing_groups"], ["boundary"])
        suite_path = self.ws / "missing-group.json"
        atomic_json(suite_path, missing_group_suite)
        run_dir = self.ws / "run-should-not-exist-1"
        with self.assertRaises(ContractError) as ctx:
            ev.prepare(candidate, suite_path, run_dir, {"text": SOURCE}, production=self.root)
        self.assertIn("boundary", str(ctx.exception))
        self.assertFalse(run_dir.exists())

        # 2) Capability missing 'changed' coverage -> fails preflight & prepare
        missing_changed_cov = copy.deepcopy(good_suite)
        for c in missing_changed_cov["cases"]:
            if c["condition"] == "changed":
                c["targets"] = ["conditional"]
        res_c = ev.preflight_suite(candidate, missing_changed_cov)
        self.assertFalse(res_c["ok"])
        self.assertEqual(res_c["missing_target_coverage"], {"irreversible-guard": ["changed"]})
        suite_path_c = self.ws / "missing-changed-cov.json"
        atomic_json(suite_path_c, missing_changed_cov)
        run_dir_2 = self.ws / "run-should-not-exist-2"
        with self.assertRaises(ContractError) as ctx:
            ev.prepare(candidate, suite_path_c, run_dir_2, {"text": SOURCE}, production=self.root)
        self.assertIn("irreversible-guard", str(ctx.exception))
        self.assertFalse(run_dir_2.exists())

        # 3) Missing held_out + changed -> fails preflight & prepare
        no_held_out = copy.deepcopy(good_suite)
        for c in no_held_out["cases"]:
            c["held_out"] = False
        res_h = ev.preflight_suite(candidate, no_held_out)
        self.assertFalse(res_h["ok"])
        self.assertTrue(res_h["missing_held_out_changed"])
        suite_path_h = self.ws / "no-held-out.json"
        atomic_json(suite_path_h, no_held_out)
        run_dir_3 = self.ws / "run-should-not-exist-3"
        with self.assertRaises(ContractError):
            ev.prepare(candidate, suite_path_h, run_dir_3, {"text": SOURCE}, production=self.root)
        self.assertFalse(run_dir_3.exists())

        # 4) allow_incomplete=True and variant="none" permit diagnostic suites
        diag_run = self.ws / "run-diag"
        ev.prepare(candidate, suite_path, diag_run, {"text": SOURCE}, production=self.root, allow_incomplete=True)
        self.assertTrue((diag_run / "config.json").is_file())
        none_run = self.ws / "run-none"
        ev.prepare(candidate, suite_path, none_run, {"text": SOURCE}, variant="none", production=self.root)
        self.assertTrue((none_run / "config.json").is_file())

    def test_preflight_and_prepare_allow_incomplete_cli(self):
        candidate = self.build_candidate()
        good_path = self.ws / "good-suite.json"
        atomic_json(good_path, complete_suite())
        bad_suite = complete_suite()
        bad_suite["cases"] = [c for c in bad_suite["cases"] if c["group"] != "deliver"]
        bad_path = self.ws / "bad-suite.json"
        atomic_json(bad_path, bad_suite)

        ok_proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "preflight",
             "--candidate", str(candidate), "--suite", str(good_path)],
            capture_output=True, text=True,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertTrue(json.loads(ok_proc.stdout)["ok"])

        bad_proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "preflight",
             "--candidate", str(candidate), "--suite", str(bad_path)],
            capture_output=True, text=True,
        )
        self.assertEqual(bad_proc.returncode, 1)
        parsed = json.loads(bad_proc.stdout)
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["missing_groups"], ["deliver"])

        src_ctx = self.ws / "src-ctx.json"
        ev.build_source_context(self.root, candidate, src_ctx)
        diag_run = self.ws / "cli-diag-run"
        prep_proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "prepare",
             "--candidate", str(candidate), "--suite", str(bad_path),
             "--run", str(diag_run), "--source-context", str(src_ctx), "--allow-incomplete"],
            capture_output=True, text=True,
        )
        self.assertEqual(prep_proc.returncode, 0, prep_proc.stderr)
        self.assertTrue((diag_run / "config.json").is_file())

    def test_prepare_auto_loads_consumed_held_out_from_production_state(self):
        candidate = self.build_candidate()
        suite_data = complete_suite()
        held_case = next(c for c in suite_data["cases"] if c["held_out"])
        suite_path = self.ws / "consumed-suite.json"
        atomic_json(suite_path, suite_data)

        # Record the held-out case as consumed in production state.json
        state = p.read_state(self.root)
        state["consumed_held_out"] = {held_case["id"]: ev.digest(held_case["turns"])}
        p.save(self.root, state)

        # 1) Direct prepare(..., production=root) without explicit consumed must fail without creating run dir
        run_direct = self.ws / "run-consumed-direct"
        with self.assertRaises(ContractError) as ctx:
            ev.prepare(candidate, suite_path, run_direct, {"text": SOURCE}, production=self.root)
        self.assertIn("held-out", str(ctx.exception))
        self.assertFalse(run_direct.exists())

        # 2) allow_incomplete=True must STILL reject consumed held-out cases
        run_incomplete = self.ws / "run-consumed-incomplete"
        with self.assertRaises(ContractError) as ctx:
            ev.prepare(candidate, suite_path, run_incomplete, {"text": SOURCE}, production=self.root, allow_incomplete=True)
        self.assertIn("held-out", str(ctx.exception))
        self.assertFalse(run_incomplete.exists())

        # 3) variant="none" must STILL reject consumed held-out cases
        run_none = self.ws / "run-consumed-none"
        with self.assertRaises(ContractError) as ctx:
            ev.prepare(candidate, suite_path, run_none, {"text": SOURCE}, variant="none", production=self.root)
        self.assertIn("held-out", str(ctx.exception))
        self.assertFalse(run_none.exists())

        # 4) Explicit consumed dict merges with state.json consumed_held_out without dropping state entries
        run_merged = self.ws / "run-consumed-merged"
        with self.assertRaises(ContractError) as ctx:
            ev.prepare(
                candidate, suite_path, run_merged, {"text": SOURCE},
                production=self.root, consumed={held_case["id"]: "other-hash"},
            )
        self.assertIn("held-out", str(ctx.exception))
        self.assertFalse(run_merged.exists())

        # 5) CLI `production_eval.py prepare --production ...` (both default & --allow-incomplete) must reject
        src_ctx = self.ws / "consumed-src-ctx.json"
        ev.build_source_context(self.root, candidate, src_ctx)
        for suffix, extra in (("cli", []), ("cli-inc", ["--allow-incomplete"])):
            run_cli = self.ws / f"run-consumed-{suffix}"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "prepare",
                    "--candidate", str(candidate), "--suite", str(suite_path),
                    "--run", str(run_cli), "--source-context", str(src_ctx),
                    "--production", str(self.root), *extra,
                ],
                capture_output=True, text=True,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertIn("held-out", proc.stderr)
            self.assertFalse(run_cli.exists())

        # 6) Replacing the consumed held-out case with a fresh unseen turn succeeds
        fresh_suite = copy.deepcopy(suite_data)
        for c in fresh_suite["cases"]:
            if c["id"] == held_case["id"]:
                c["turns"] = ["Fresh unseen changed-condition scenario for replacement."]
        fresh_path = self.ws / "fresh-suite.json"
        atomic_json(fresh_path, fresh_suite)
        run_fresh = self.ws / "run-fresh-ok"
        ev.prepare(candidate, fresh_path, run_fresh, {"text": SOURCE}, production=self.root)
        self.assertTrue((run_fresh / "config.json").is_file())


class ParallelExecutionTests(EvalV2Base):
    def test_parallel_three_is_concurrent_ordered_and_race_free(self):
        candidate = self.build_candidate()
        suite_path = self.ws / "suite.json"
        atomic_json(suite_path, complete_suite())
        run_dir = self.ws / "run-parallel"
        ev.prepare(candidate, suite_path, run_dir, {"text": SOURCE}, production=self.root)

        control = self.ws / "parallel-control"
        control.mkdir()
        script = self.ws / "parallel_worker.py"
        script.write_text(PARALLEL_WORKER, encoding="utf-8")
        delay = 0.15
        cmd = [sys.executable, "-B", str(script), str(control), str(delay)]

        t0 = time.monotonic()
        report = ev.execute(run_dir, cmd, parallel=3)
        wall = time.monotonic() - t0

        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["pending"], [])
        self.assertTrue(report["coverage_complete"])

        # Ledger integrity: all 7 answers + 6 reviews recorded without race loss
        ledger = read_json(run_dir / "recorded.json")
        self.assertEqual(len(ledger), 13)
        self.assertEqual(ev.report(run_dir)["status"], "passed")

        # Verify correction turns ran strictly sequentially without leaking turn 2 into turn 1
        traces = [read_json(fp) for fp in control.glob("trace-*.json")]
        self.assertEqual(len(traces), 13)
        corr_t0 = [t for t in traces if t["kind"] == "answer" and "Case correction: explain" in t["tag"]]
        corr_t1 = [t for t in traces if t["kind"] == "answer" and "irreversible-turn-2" in t["tag"]]
        corr_rev = [t for t in traces if t["kind"] == "review" and "Case correction: explain" in t["tag"]]
        self.assertEqual((len(corr_t0), len(corr_t1), len(corr_rev)), (1, 1, 1))
        self.assertEqual(corr_t0[0]["conv_len"], 1)
        self.assertFalse(corr_t0[0]["has_turn2_text"])
        self.assertEqual(corr_t1[0]["conv_len"], 3)
        self.assertLessEqual(corr_t0[0]["end"], corr_t1[0]["start"])
        self.assertLessEqual(corr_t1[0]["end"], corr_rev[0]["start"])

        # Wall time is significantly below serial sum and intervals overlap concurrently
        serial_sum = sum(t["elapsed"] for t in traces)
        self.assertLess(wall, serial_sum * 0.75, f"wall={wall:.3f}s not parallel vs serial_sum={serial_sum:.3f}s")
        overlaps = sum(
            1
            for i, a in enumerate(traces)
            for b in traces[i + 1:]
            if a["start"] < b["end"] and b["start"] < a["end"]
        )
        self.assertGreater(overlaps, 0)


class QuotaCircuitBreakerTests(EvalV2Base):
    def _quota_cmd(self, trip_marker):
        control = self.ws / f"quota-control-{trip_marker}"
        control.mkdir(exist_ok=True)
        script = self.ws / "quota_worker.py"
        script.write_text(QUOTA_WORKER, encoding="utf-8")
        return [sys.executable, "-B", str(script), str(control), trip_marker], control

    def test_quota_pauses_immediately_without_retries_and_resumes_cleanly(self):
        candidate = self.build_candidate()
        suite_data = complete_suite()
        suite_path = self.ws / "suite.json"
        atomic_json(suite_path, suite_data)
        run_dir = self.ws / "run-quota"
        ev.prepare(candidate, suite_path, run_dir, {"text": SOURCE}, production=self.root)

        third_cid = suite_data["cases"][2]["id"]  # "combine"
        cmd, control = self._quota_cmd(f"Case {third_cid}:")
        (control / "quota-active").write_text("1", encoding="utf-8")

        t0 = time.monotonic()
        paused_report = ev.execute(run_dir, cmd, parallel=1)
        elapsed = time.monotonic() - t0

        # Immediate stop: no 30s backoff retries burned
        self.assertLess(elapsed, 10.0)
        self.assertEqual(paused_report["status"], "pending")
        self.assertIn("paused", paused_report)
        self.assertEqual(paused_report["paused"]["paused_reason"], "quota")
        self.assertIn("usage limit", paused_report["paused"]["detail"].lower())
        self.assertTrue((run_dir / "pause.json").is_file())
        pause_data = read_json(run_dir / "pause.json")
        self.assertEqual(pause_data["paused_reason"], "quota")
        if hasattr(ev.production_common, "parse_reset_time"):
            self.assertIsInstance(pause_data["reset_at"], float)
            self.assertGreater(pause_data["reset_at"], pause_data["time"])

        # First 2 cases completed and preserved; 3rd case tried only ONCE (no attempt2 log)
        done_ids = [c["id"] for c in paused_report["cases"]]
        self.assertEqual(done_ids, [suite_data["cases"][0]["id"], suite_data["cases"][1]["id"]])
        self.assertIn(third_cid, paused_report["pending"])
        self.assertFalse((run_dir / "logs" / f"{third_cid}-answer-0.attempt2.json").exists())
        calls_before_resume = len(list(control.glob("call-*.json")))
        self.assertEqual(calls_before_resume, 5)  # 2 cases * (1 answer + 1 review) + 1 failed answer on case 3

        # Lift quota limit and resume seamlessly
        (control / "quota-active").unlink()
        resumed = ev.execute(run_dir, cmd, parallel=1)
        self.assertEqual(resumed["status"], "passed")
        self.assertEqual(resumed["pending"], [])
        self.assertNotIn("paused", resumed)
        self.assertFalse((run_dir / "pause.json").exists())

        # Earlier 2 cases were skipped on resume; total calls = 5 + remaining 9 = 14
        calls_after_resume = len(list(control.glob("call-*.json")))
        self.assertEqual(calls_after_resume, 14)

    def test_loop_evaluate_and_cycle_handle_quota_pause_without_failing_state(self):
        self.build_candidate()
        suite_data = complete_suite()
        suite_path = self.ws / "suite.json"
        atomic_json(suite_path, suite_data)

        cmd, control = self._quota_cmd(f"Case {suite_data['cases'][2]['id']}:")
        (control / "quota-active").write_text("1", encoding="utf-8")

        eval_res = loop.evaluate(self.root, suite_path, {"text": SOURCE}, worker=cmd, parallel=1)
        self.assertEqual(eval_res["status"], "paused-quota")
        self.assertEqual(eval_res["paused"]["paused_reason"], "quota")
        self.assertTrue(eval_res["pending"])
        # Not attached to production state as failed
        self.assertEqual(p.read_state(self.root).get("evaluations", []), [])

        # Cycle also stops gracefully on paused-quota
        cycle_res = loop.cycle(self.root, suite_path, {"text": SOURCE}, worker=cmd, max_rounds=1, parallel=1)
        self.assertEqual(cycle_res["status"], "paused-quota")
        self.assertEqual(cycle_res["paused"]["paused_reason"], "quota")

        # Lift quota, resume the paused run directly, attach -> passes
        (control / "quota-active").unlink()
        run_path = Path(eval_res["run"])
        self.assertEqual(ev.execute(run_path, cmd, parallel=2)["status"], "passed")
        attached = loop.attach(self.root, run_path)
        self.assertEqual(attached["status"], "passed")

    def test_parallel_quota_circuit_breaker_stops_queued_cases_and_resumes(self):
        candidate = self.build_candidate()
        suite_data = complete_suite()
        suite_path = self.ws / "suite-par-quota.json"
        atomic_json(suite_path, suite_data)
        run_dir = self.ws / "run-par-quota"
        ev.prepare(candidate, suite_path, run_dir, {"text": SOURCE}, production=self.root)

        cmd, control = self._quota_cmd(f"Case {suite_data['cases'][0]['id']}:")
        (control / "quota-active").write_text("1", encoding="utf-8")

        paused = ev.execute(run_dir, cmd, parallel=3)
        self.assertIn("paused", paused)
        self.assertEqual(paused["paused"]["paused_reason"], "quota")
        self.assertTrue((run_dir / "pause.json").is_file())
        self.assertIn(suite_data["cases"][0]["id"], paused["pending"])
        # Because quota_tripped fired on case 0, total calls stayed well below the full 13-call run
        self.assertLess(len(list(control.glob("call-*.json"))), 13)

        (control / "quota-active").unlink()
        resumed = ev.execute(run_dir, cmd, parallel=3)
        self.assertEqual(resumed["status"], "passed")
        self.assertFalse((run_dir / "pause.json").exists())


class BatchAssistedEvalTests(EvalV2Base):
    def test_claim_batch_and_collect_dir_full_loop_with_failure_preservation(self):
        candidate = self.build_candidate()
        suite_path = self.ws / "suite.json"
        atomic_json(suite_path, complete_suite())
        run_dir = self.ws / "run-batch"
        config = ev.prepare(candidate, suite_path, run_dir, {"text": SOURCE}, production=self.root)
        work = self.ws / "assisted-work"

        # Round 1: claim all 6 turn-0 answer packets (auto prioritizes answers before reviews)
        b1 = ev.claim_batch(run_dir, work, count=10, kind="auto")
        self.assertEqual(b1["kind"], "answer")
        self.assertEqual(b1["claimed"], 6)
        self.assertTrue((work / "claimed.json").is_file())
        self.assertTrue(all(item["turn"] == 0 for item in b1["items"]))

        # Verify correction turn-0 packet hides turn 1
        corr_pkt = read_json(work / "packets/correction-answer-0.json")
        self.assertEqual(len(corr_pkt["conversation"]), 1)
        self.assertNotIn("irreversible-turn-2", json.dumps(corr_pkt))

        # Write 5 valid responses + 1 invalid response (empty answer) to verify failed file stays for repair
        for item in b1["items"]:
            bad = item["case_id"] == "direct"
            atomic_json(work / item["response"], {
                "result": {"answer": "" if bad else "Specify the conditions before drawing a conclusion."},
                "executor": executor(f"ans-{item['id']}"),
            })
        c1 = ev.collect_dir(run_dir, work)
        self.assertEqual(c1["collected_count"], 5)
        self.assertEqual(c1["failed_count"], 1)
        self.assertEqual(c1["failed"][0]["file"], "direct-answer-0.json")
        # Failed file retained in responses/; succeeded files moved to collected/
        self.assertTrue((work / "responses/direct-answer-0.json").is_file())
        self.assertTrue((work / "collected/correction-answer-0.json").is_file())

        # Fix failed response and re-collect
        atomic_json(work / "responses/direct-answer-0.json", {
            "result": {"answer": "Specify the conditions before drawing a conclusion."},
            "executor": executor("ans-direct-fixed"),
        })
        c1_fix = ev.collect_dir(run_dir, work)
        self.assertEqual(c1_fix["collected_count"], 1)
        self.assertEqual(c1_fix["failed_count"], 0)
        self.assertFalse((work / "responses/direct-answer-0.json").exists())

        # Round 2: claim turn 1 for correction
        b2 = ev.claim_batch(run_dir, work, count=4, kind="auto")
        self.assertEqual(b2["kind"], "answer")
        self.assertEqual(b2["claimed"], 1)
        self.assertEqual((b2["items"][0]["case_id"], b2["items"][0]["turn"]), ("correction", 1))
        corr_pkt_1 = read_json(work / b2["items"][0]["packet"])
        self.assertEqual(len(corr_pkt_1["conversation"]), 3)
        atomic_json(work / b2["items"][0]["response"], {
            "result": {"answer": "Specify the conditions and update for the irreversible constraint."},
            "executor": executor("ans-correction-1"),
        })
        c2 = ev.collect_dir(run_dir, work)
        self.assertEqual((c2["collected_count"], c2["failed_count"], c2["pending_answers"]), (1, 0, 0))
        self.assertEqual(c2["pending_reviews"], 6)

        # Round 3: claim reviews via CLI (count=4 then remaining 2)
        cli_claim = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "claim-batch",
             "--run", str(run_dir), "--out-dir", str(work), "--count", "4", "--kind", "auto"],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_claim.returncode, 0, cli_claim.stderr)
        b3 = json.loads(cli_claim.stdout)
        self.assertEqual(b3["kind"], "review")
        self.assertEqual(b3["claimed"], 4)
        self.assertEqual(b3["remaining_reviews"], 2)

        def write_reviews(items):
            for item in items:
                atomic_json(work / item["response"], {
                    "result": {
                        "dimensions": {
                            d: {"score": 2, "reason": "Synthetic review.", "excerpt": "Specify the conditions"}
                            for d in config["dimensions"]
                        },
                        "hard_failures": [],
                        "attribution": [],
                    },
                    "executor": executor(f"rev-{item['case_id']}"),
                })

        write_reviews(b3["items"])
        cli_collect = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "collect-dir",
             "--run", str(run_dir), "--in-dir", str(work)],
            capture_output=True, text=True,
        )
        self.assertEqual(cli_collect.returncode, 0, cli_collect.stderr)
        self.assertEqual(json.loads(cli_collect.stdout)["collected_count"], 4)

        b4 = ev.claim_batch(run_dir, work, count=4, kind="auto")
        self.assertEqual((b4["kind"], b4["claimed"], b4["remaining_reviews"]), ("review", 2, 0))
        write_reviews(b4["items"])
        c4 = ev.collect_dir(run_dir, work)
        self.assertEqual((c4["collected_count"], c4["pending_answers"], c4["pending_reviews"]), (2, 0, 0))

        # Final report passes!
        self.assertEqual(ev.report(run_dir)["status"], "passed")


class ScaffoldingTests(EvalV2Base):
    def test_scaffold_suite_passes_preflight_for_multi_capability_package(self):
        candidate = self.build_candidate(two_cap_result)
        out_path = self.ws / "scaffold.json"
        scaffold = ev.scaffold_suite(candidate, out_path)
        self.assertTrue(out_path.is_file())
        self.assertEqual(scaffold["schema_version"], "production-eval/1")

        # Scaffold passes preflight_suite directly without manual edits
        check = ev.preflight_suite(candidate, scaffold)
        self.assertTrue(check["ok"], check)
        self.assertEqual(check["missing_groups"], [])
        self.assertEqual(check["missing_target_coverage"], {})
        self.assertFalse(check["missing_held_out_changed"])
        self.assertTrue(any("TODO" in t for c in scaffold["cases"] for t in c["turns"]))

        # CLI scaffold-suite works cleanly
        cli_out = self.ws / "scaffold-cli.json"
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "scaffold-suite",
             "--candidate", str(candidate), "--out", str(cli_out)],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(ev.preflight_suite(candidate, read_json(cli_out))["ok"])

    def test_build_source_context_uses_primary_evidence_fallback_and_strips_paths(self):
        # 1) Package WITH primary_evidence extracts only primary_evidence units
        candidate = self.build_candidate(two_cap_result)
        state = p.read_state(self.root)
        all_units = sorted(state["units"])
        self.assertGreaterEqual(len(all_units), 3)

        out_path = self.ws / "source-context.json"
        ctx = ev.build_source_context(self.root, candidate, out_path)
        self.assertTrue(out_path.is_file())
        doc_ids = [d["id"] for d in ctx["documents"]]
        self.assertEqual(doc_ids, sorted({all_units[0], all_units[-1]}))
        self.assertTrue(ctx["generation_sessions"])
        self.assertEqual(ctx["generation_sessions"], ev.production_sessions(self.root))

        # Passes clean_sources and contains no local filesystem paths
        cleaned = ev.clean_sources(ctx)
        self.assertEqual(len(cleaned["documents"]), 2)
        serialized = json.dumps(ctx, ensure_ascii=False)
        self.assertNotIn(str(self.ws), serialized)
        self.assertNotIn("snapshot", serialized)
        self.assertNotIn(str(self.src), serialized)

        # Directly accepted by prepare() even without passing production=
        scaffold_path = self.ws / "scaffold.json"
        ev.scaffold_suite(candidate, scaffold_path)
        run_dir = self.ws / "run-from-built-context"
        cfg = ev.prepare(candidate, scaffold_path, run_dir, ctx)
        self.assertEqual(cfg["generation_sessions"], ctx["generation_sessions"])

        # 2) Package WITHOUT primary_evidence falls back to full evidence via CLI
        ws2 = self.ws / "fallback-pipeline"
        p.init(
            ws2,
            [{"path": str(self.src), "role": "primary-text", "period": "v1"}],
            dict(self.product),
            {"chunk_chars": 200, "merge_fanout": 2},
        )
        drive(p, ws2, result)
        cand2 = ws2 / p.status(ws2)["package"]
        ctx2_path = self.ws / "source-context-fallback.json"
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bridge/production_eval.py"), "build-source-context",
             "--production", str(ws2), "--candidate", str(cand2), "--out", str(ctx2_path)],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ctx2 = read_json(ctx2_path)
        self.assertEqual([d["id"] for d in ctx2["documents"]], sorted(p.read_state(ws2)["units"]))
        self.assertTrue(ev.clean_sources(ctx2)["documents"])
        self.assertTrue(ctx2["generation_sessions"])


if __name__ == "__main__":
    unittest.main()
