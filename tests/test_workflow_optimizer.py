# -*- coding: utf-8 -*-
"""workflow_optimizer.propose 的有界实验合同：候选永不自动采纳，坏候选必须拒。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
import workflow_optimizer as opt  # noqa: E402
from book_skill_common import ContractError, read_json, write_json  # noqa: E402

FAKE_WORKER = r"""# -*- coding: utf-8 -*-
import json, sys
control = json.loads(open(sys.argv[1], encoding="utf-8").read())
sys.stdin.read()                      # 消费 packet，内容不进结果
print(json.dumps({"result": control}))
"""


class OptimizerPropose(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-optimizer-test-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.base = self.ws / "prompts.json"
        write_json(self.base, {"read": "read-instruction", "merge": "merge-instruction",
                               "synthesize": "synthesize-instruction", "review": "review-instruction"})
        self.feedback = self.ws / "feedback.json"
        write_json(self.feedback, {"failures": [{"task": "read-01", "reason": "synthetic observation"}]})
        self.worker = self.ws / "fake_worker.py"
        self.worker.write_text(FAKE_WORKER, encoding="utf-8")

    def propose(self, stage, instruction=""):
        control = self.ws / "control.json"
        write_json(control, {"stage": stage, "instruction": instruction, "rationale": "synthetic failure link"})
        return opt.propose(self.base, self.feedback, [sys.executable, "-B", str(self.worker), str(control)],
                           self.ws / "experiment")

    def test_stage_none_keeps_prompts_unchanged(self):
        result = self.propose("none")
        self.assertEqual(result["status"], "candidate-not-adopted")
        self.assertEqual(result["stage"], "none")
        self.assertEqual(read_json(self.base),
                         {"read": "read-instruction", "merge": "merge-instruction",
                          "synthesize": "synthesize-instruction", "review": "review-instruction"})
        experiment = read_json(self.ws / "experiment" / "experiment.json")
        self.assertEqual(experiment["base_sha256"], experiment["candidate_sha256"])

    def test_valid_stage_rewrites_only_that_stage(self):
        result = self.propose("read", "revised read instruction")
        self.assertEqual(result["stage"], "read")
        prompts = read_json(self.ws / "experiment" / "prompts.json")
        self.assertEqual(prompts["read"], "revised read instruction")
        self.assertEqual(prompts["synthesize"], "synthesize-instruction")
        self.assertNotEqual(read_json(self.ws / "experiment" / "experiment.json")["base_sha256"],
                            read_json(self.ws / "experiment" / "experiment.json")["candidate_sha256"])

    def test_unknown_stage_is_rejected(self):
        with self.assertRaises(ContractError):
            self.propose("bogus")

    def test_existing_experiment_directory_is_preserved(self):
        (self.ws / "experiment").mkdir()
        with self.assertRaises(ContractError):
            self.propose("read")
        self.assertEqual(list((self.ws / "experiment").iterdir()), [])



class ModuleCandidates(unittest.TestCase):
    """阶段模块候选：一次只改一个模块的一处，版本打候选标记，源文件不变。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-optimizer-modules-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.base = self.ws / "modules.json"
        import production_stages as stages
        write_json(self.base, read_json(stages.MODULES_V1))
        self.feedback = self.ws / "feedback.json"
        write_json(self.feedback, {"recurring": [{"stage": "read", "class": "repair:review", "products": ["a", "b"]}]})
        self.worker = self.ws / "fake_worker.py"
        self.worker.write_text(FAKE_WORKER, encoding="utf-8")

    def propose(self, control, name="experiment"):
        path = self.ws / f"{name}.json"
        write_json(path, control)
        return opt.propose(self.base, self.feedback, [sys.executable, "-B", str(self.worker), str(path)], self.ws / name)

    def test_example_candidate_tags_only_that_module(self):
        example = {"situation": "synthetic", "good": "g", "bad": "b", "why": "w"}
        result = self.propose({"stage": "read", "change": "example", "instruction": "", "example": example,
                               "failure_handling": None, "rationale": "recurring qualifier loss in two books"})
        candidate = read_json(Path(result["modules"]))
        base = read_json(self.base)
        self.assertEqual(candidate["modules"]["read"]["examples"][-1], example)
        self.assertTrue(candidate["modules"]["read"]["version"].startswith("read/2+cand-"))
        self.assertEqual(candidate["modules"]["synthesize"], base["modules"]["synthesize"])
        self.assertEqual(read_json(self.base), base)

    def test_candidate_must_target_one_editable_module(self):
        for control in ({"stage": "build", "change": "instruction", "instruction": "x", "example": None, "failure_handling": None, "rationale": "r"},
                        {"stage": "read", "change": "everything", "instruction": "x", "example": None, "failure_handling": None, "rationale": "r"}):
            with self.assertRaises(ContractError):
                self.propose(control, name=control["stage"] + control["change"])


class ExperienceLedger(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-experience-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.ledger = self.ws / "experience.json"
        self.modules = self.ws / "candidate.json"
        write_json(self.modules, {"schema_version": "stage-modules/1", "version": "cand"})
        opt.experience_add(self.ledger, "keep-qualifiers", "read", "Copy limiting conditions into entry content",
                           ["argument genre"], ["purely narrative scenes"], ["book-a", "book-b"], self.modules)

    def comparison(self, **changes):
        from book_skill_common import digest
        data = {"split": "held-out-source", "product": "book-c", "quality_nonregression": True,
                "candidate_modules_sha256": digest(read_json(self.modules)), **changes}
        path = self.ws / "comparison.json"
        write_json(path, data)
        return path

    def test_global_scope_needs_untuned_held_out_book(self):
        for changes, reason in (({"split": "development"}, "held-out"), ({"product": "book-a"}, "tuning"),
                                ({"quality_nonregression": False}, "regressed"), ({"candidate_modules_sha256": "x"}, "different modules")):
            outcome = opt.experience_promote(self.ledger, "keep-qualifiers", self.comparison(**changes))
            self.assertEqual(outcome["scope"], "book")
            self.assertTrue(any(reason in r for r in outcome["reasons"]), outcome)
        outcome = opt.experience_promote(self.ledger, "keep-qualifiers", self.comparison())
        self.assertEqual((outcome["status"], outcome["scope"]), ("validated", "global"))

    def test_new_entries_cannot_start_global(self):
        with self.assertRaises(ContractError):
            opt.experience_add(self.ledger, "other", "read", "rule", ["c"], [], ["book-a"], self.modules, scope="global")


class PooledFailures(unittest.TestCase):
    def test_only_cross_book_problems_become_workflow_candidates(self):
        import production as p
        sys.path.insert(0, str(ROOT / "tests"))
        from support.production import drive, result
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            roots = []
            for name in ("book-a", "book-b"):
                src = ws / f"{name}.txt"
                src.write_text("Synthetic conditions before conclusions.\n" * 12)
                root = ws / name
                p.init(root, [{"path": str(src), "role": "x", "period": "v1"}],
                       {"id": name, "object": "book", "title": name, "period": "v1", "purpose": "t", "profiles": ["knowledge"]},
                       {"chunk_chars": 200, "merge_fanout": 2})
                first = p.claim(root, "t")
                p.collect(root, first["task_id"], first["claim_token"], {}, {"host": "h", "model": "m", "session_id": "s"},
                          error="worker exited 1", detail="Selected model is at capacity")
                if name == "book-a":
                    p.policy_set(root, {"max_calls": 90}, "single-book adjustment")
                roots.append(root)
            pooled = opt.pooled_failures(roots)
            self.assertIn(("read", "transient"), {(r["stage"], r["class"]) for r in pooled["recurring"]})
            self.assertIn(("orchestration", "intervention:policy"), {(r["stage"], r["class"]) for r in pooled["single_product"]})


class ModuleV2Candidates(unittest.TestCase):
    """0.6.0 stage-modules/2 单模块单处候选修订合同。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-optimizer-modules-v2-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.base = self.ws / "production-modules-v2.json"
        write_json(
            self.base,
            {
                "schema_version": "stage-modules/2",
                "version": "0.6.0-modules-2",
                "modules": {
                    "read": {
                        "version": "read/3",
                        "contract": {"outputs": "read/3"},
                        "instruction": "read v3 instruction",
                        "examples": [],
                        "failure_handling": [],
                    },
                    "synthesize-plan": {
                        "version": "synthesize-plan/1",
                        "contract": {"outputs": "synthesize-plan/1"},
                        "instruction": "plan v1 instruction",
                        "examples": [],
                        "failure_handling": [],
                    },
                    "review-target": {
                        "version": "review-target/1",
                        "contract": {"outputs": "review-target/1"},
                        "instruction": "review-target v1 instruction",
                        "examples": [],
                        "failure_handling": [],
                    },
                    "review-coverage": {
                        "version": "review-coverage/1",
                        "contract": {"outputs": "review-coverage/1"},
                        "instruction": "review-coverage v1 instruction",
                        "examples": [],
                        "failure_handling": [],
                    },
                    "build": {
                        "version": "build/2",
                        "contract": {"outputs": "distilled-skill"},
                        "instruction": None,
                        "examples": [],
                        "failure_handling": [],
                    },
                },
            },
        )
        self.feedback = self.ws / "feedback.json"
        write_json(
            self.feedback,
            {"recurring": [{"stage": "review-target", "class": "lint", "products": ["book-a", "book-b"]}]},
        )
        self.worker = self.ws / "fake_worker.py"
        self.worker.write_text(FAKE_WORKER, encoding="utf-8")

    def propose(self, control, name="experiment"):
        path = self.ws / f"{name}.json"
        write_json(path, control)
        return opt.propose(self.base, self.feedback, [sys.executable, "-B", str(self.worker), str(path)], self.ws / name)

    def test_v2_instruction_revision_tags_only_target_and_increments_version(self):
        result = self.propose(
            {
                "stage": "review-target",
                "change": "instruction",
                "instruction": "review-target v1 revised instruction",
                "example": None,
                "failure_handling": None,
                "rationale": "recurring lint rejections in review-target across two books",
            },
            name="v2-instr",
        )
        self.assertEqual(result["status"], "candidate-not-adopted")
        self.assertEqual((result["stage"], result["change"]), ("review-target", "instruction"))
        candidate = read_json(Path(result["modules"]))
        base = read_json(self.base)
        self.assertEqual(candidate["schema_version"], "stage-modules/2")
        self.assertEqual(candidate["modules"]["review-target"]["instruction"], "review-target v1 revised instruction")
        mod_ver = candidate["modules"]["review-target"]["version"]
        self.assertTrue(mod_ver.startswith("review-target/1+cand-"), mod_ver)
        tag = mod_ver.split("+cand-", 1)[1]
        self.assertEqual(candidate["version"], f"0.6.0-modules-2+cand-{tag}")
        for untouched in ("read", "synthesize-plan", "review-coverage", "build"):
            self.assertEqual(candidate["modules"][untouched], base["modules"][untouched])
        self.assertEqual(read_json(self.base), base)

    def test_v2_example_and_failure_handling_and_rejects_non_editable(self):
        rule = {"signal": "missing primary_evidence", "action": "split evidence before emitting plan"}
        plan_res = self.propose(
            {
                "stage": "synthesize-plan",
                "change": "failure_handling",
                "instruction": "",
                "example": None,
                "failure_handling": rule,
                "rationale": "recurring plan validation failures",
            },
            name="v2-plan",
        )
        plan_cand = read_json(Path(plan_res["modules"]))
        self.assertEqual(plan_cand["modules"]["synthesize-plan"]["failure_handling"][-1], rule)
        self.assertTrue(plan_cand["modules"]["synthesize-plan"]["version"].startswith("synthesize-plan/1+cand-"))

        example = {"situation": "chapter spans boundary", "good": "record full chapter", "bad": "drop ending", "why": "coverage"}
        read_res = self.propose(
            {
                "stage": "read",
                "change": "example",
                "instruction": "",
                "example": example,
                "failure_handling": None,
                "rationale": "chapter_coverage omission in read/3",
            },
            name="v2-read",
        )
        read_cand = read_json(Path(read_res["modules"]))
        self.assertEqual(read_cand["modules"]["read"]["examples"][-1], example)
        self.assertTrue(read_cand["modules"]["read"]["version"].startswith("read/3+cand-"))

        with self.assertRaises(ContractError):
            self.propose(
                {
                    "stage": "build",
                    "change": "instruction",
                    "instruction": "x",
                    "example": None,
                    "failure_handling": None,
                    "rationale": "r",
                },
                name="v2-bad-build",
            )


class ProductionMetricsV06(unittest.TestCase):
    """0.6.0 产线度量、失败归类与对照合同。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-metrics-v06-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.src = self.ws / "source.txt"
        self.src.write_text("Synthetic source: conditions before conclusions. Reversible trials inform action.\n" * 12,
                            encoding="utf-8")

    def _init_run(self, name, profiles=None, tier="L2", product_id="book-v06", title=None):
        import production as p

        root = self.ws / name
        p.init(
            root,
            [{"path": str(self.src), "role": "primary-text", "period": "v1"}],
            {
                "id": product_id,
                "object": "book",
                "title": title or f"Title {name}",
                "period": "v1",
                "purpose": "metrics v06 test",
                "profiles": profiles or ["knowledge"],
            },
            {"chunk_chars": 200, "merge_fanout": 2},
            target_tier=tier,
        )
        return root

    def _inject_v06_state(self, root, *, elapsed=1800.4, active=124.6, extra_events=None, backlog=None):
        import production as p

        state = p.read_state(root)
        state["usage"]["elapsed_seconds"] = elapsed
        if active is not None:
            state["usage"]["active_seconds"] = active
        else:
            state["usage"].pop("active_seconds", None)
        if backlog is not None:
            state["review_backlog"] = backlog
        state["tasks"].update(
            {
                "merge-pre-0": {"kind": "merge-pre", "deps": [], "status": "done", "attempts": 1},
                "audit-expand-001": {"kind": "audit-expand", "deps": [], "status": "done", "attempts": 1},
                "synthesize-plan": {"kind": "synthesize-plan", "deps": [], "status": "done", "attempts": 2},
                "review-target-001": {"kind": "review-target", "deps": [], "status": "done", "attempts": 1},
                "review-target-002": {"kind": "review-target", "deps": [], "status": "done", "attempts": 2},
                "review-coverage": {"kind": "review-coverage", "deps": [], "status": "done", "attempts": 1},
                "review": {"kind": "review", "deps": ["review-target-001", "review-target-002", "review-coverage"],
                           "status": "done", "attempts": 1, "mode": "python"},
            }
        )
        state["events"].extend(
            [
                {"type": "attempt", "task_id": "merge-pre-0", "kind": "merge-pre", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 3.0, "host": "fake-cli", "time": 100.0},
                {"type": "attempt", "task_id": "audit-expand-001", "kind": "audit-expand", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 4.0, "host": "fake-cli", "time": 101.0},
                {"type": "attempt", "task_id": "synthesize-plan", "kind": "synthesize-plan", "status": "failed",
                 "class": "quota", "cause": "initial", "attempt": 1, "elapsed_seconds": 5.0, "host": "fake-cli", "time": 102.0},
                {"type": "attempt", "task_id": "synthesize-plan", "kind": "synthesize-plan", "status": "done", "class": None,
                 "cause": "retry-after-quota", "attempt": 2, "elapsed_seconds": 6.0, "host": "fake-cli", "time": 103.0},
                {"type": "attempt", "task_id": "review-target-001", "kind": "review-target", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 4.0, "host": "fake-cli", "time": 104.0},
                {"type": "attempt", "task_id": "review-target-002", "kind": "review-target", "status": "failed",
                 "class": "lint", "cause": "initial", "attempt": 1, "elapsed_seconds": 4.0, "host": "fake-cli", "time": 105.0},
                {"type": "attempt", "task_id": "review-target-002", "kind": "review-target", "status": "done", "class": None,
                 "cause": "retry-after-lint", "attempt": 2, "elapsed_seconds": 4.5, "host": "fake-cli", "time": 106.0},
                {"type": "attempt", "task_id": "review-coverage", "kind": "review-coverage", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 3.5, "host": "fake-cli", "time": 107.0},
                {"type": "attempt", "task_id": "review", "kind": "review", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 0.1, "host": "python", "time": 108.0},
                {"type": "attempt", "task_id": "audit", "kind": "audit", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 0.1, "host": "python", "time": 109.0},
                {"type": "attempt", "task_id": "ledger", "kind": "ledger", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 0.1, "host": "python", "time": 110.0},
                {"type": "attempt", "task_id": "build", "kind": "build", "status": "done", "class": None,
                 "cause": "initial", "attempt": 1, "elapsed_seconds": 0.1, "host": "python", "time": 111.0},
                *(extra_events or []),
            ]
        )
        p.save(root, state)

    def test_metrics_and_failures_cover_v06_stages_and_counters(self):
        import production_metrics as metrics

        root = self._init_run("run-v06")
        self._inject_v06_state(
            root,
            elapsed=1800.4,
            active=124.6,
            extra_events=[
                {"type": "quota", "stage": "synthesize-plan", "reason": "host quota exhausted", "time": 112.0},
                {"type": "lint", "stage": "review-coverage", "reason": "placeholder marker", "time": 113.0},
            ],
            backlog=[{"target": "cap-1", "note": "advisory polish"}, {"target": "cap-2", "note": "advisory example"}],
        )
        m = metrics.metrics(root)
        self.assertEqual(m["task_seconds"], 1800.4)
        self.assertEqual(m["active_task_seconds"], 124.6)
        self.assertEqual(m["quota_pauses"], 2)
        self.assertEqual(m["lint_rejections"], 2)
        self.assertEqual(m["review_backlog"], 2)
        self.assertEqual(m["stage_first_pass"]["synthesize-plan"], {"tasks": 1, "first_pass": 0, "rate": 0.0})
        self.assertEqual(m["stage_first_pass"]["review-target"], {"tasks": 2, "first_pass": 1, "rate": 0.5})
        self.assertEqual(m["stage_first_pass"]["review-coverage"], {"tasks": 1, "first_pass": 1, "rate": 1.0})
        self.assertEqual(m["stage_first_pass"]["merge-pre"], {"tasks": 1, "first_pass": 1, "rate": 1.0})
        self.assertEqual(m["stage_first_pass"]["audit-expand"], {"tasks": 1, "first_pass": 1, "rate": 1.0})
        for script_stage in ("build", "audit", "ledger", "review"):
            self.assertNotIn(script_stage, m["stage_first_pass"])
        self.assertEqual(m["failure_classes"].get("quota"), 1)
        self.assertEqual(m["failure_classes"].get("lint"), 1)

        f = metrics.failures(root)
        by_pair = {(row["stage"], row["class"]): row["count"] for row in f["by_stage"]}
        self.assertEqual(by_pair.get(("synthesize-plan", "quota")), 2)
        self.assertEqual(by_pair.get(("review-target", "lint")), 1)
        self.assertEqual(by_pair.get(("review-coverage", "lint")), 1)

        root_b = self._init_run("run-v06-b", product_id="book-v06-b")
        self._inject_v06_state(root_b, elapsed=50.0, active=45.0)
        pooled = opt.pooled_failures([root, root_b])
        recurring = {(r["stage"], r["class"]) for r in pooled["recurring"]}
        self.assertIn(("review-target", "lint"), recurring)
        self.assertIn(("synthesize-plan", "quota"), recurring)

    def test_active_task_seconds_fallback_and_zero_preservation(self):
        import production_metrics as metrics

        root_fallback = self._init_run("run-fallback")
        self._inject_v06_state(root_fallback, elapsed=92.34, active=None, backlog=None)
        m_fb = metrics.metrics(root_fallback)
        self.assertEqual(m_fb["task_seconds"], 92.3)
        self.assertEqual(m_fb["active_task_seconds"], 92.3)
        self.assertEqual(m_fb["review_backlog"], 0)

        root_zero = self._init_run("run-zero")
        self._inject_v06_state(root_zero, elapsed=92.34, active=0, backlog=[])
        m_zero = metrics.metrics(root_zero)
        self.assertEqual(m_zero["task_seconds"], 92.3)
        self.assertEqual(m_zero["active_task_seconds"], 0)

    def test_metrics_compare_includes_v06_keys_and_rejects_mismatched_scope(self):
        import production_metrics as metrics

        baseline = self._init_run("base")
        self._inject_v06_state(
            baseline,
            elapsed=900.0,
            active=210.5,
            extra_events=[{"type": "quota", "stage": "read", "reason": "pause", "time": 120.0}],
            backlog=[{"target": "c1", "note": "a1"}, {"target": "c2", "note": "a2"}],
        )
        candidate = self._init_run("cand")
        self._inject_v06_state(
            candidate,
            elapsed=400.0,
            active=150.2,
            extra_events=[],
            backlog=[{"target": "c1", "note": "a1"}],
        )
        compared = metrics.compare(baseline, candidate)
        self.assertEqual(compared["status"], "observation-only")
        for key in ("active_task_seconds", "quota_pauses", "lint_rejections", "review_backlog"):
            self.assertIn(key, compared["baseline"])
            self.assertIn(key, compared["candidate"])
        self.assertEqual(compared["baseline"]["active_task_seconds"], 210.5)
        self.assertEqual(compared["candidate"]["active_task_seconds"], 150.2)
        self.assertEqual(compared["baseline"]["quota_pauses"], 2)
        self.assertEqual(compared["candidate"]["quota_pauses"], 1)
        self.assertEqual(compared["baseline"]["lint_rejections"], 1)
        self.assertEqual(compared["candidate"]["lint_rejections"], 1)
        self.assertEqual(compared["baseline"]["review_backlog"], 2)
        self.assertEqual(compared["candidate"]["review_backlog"], 1)

        different_scope = self._init_run("diff-scope", profiles=["thought"])
        with self.assertRaises(ContractError):
            metrics.compare(baseline, different_scope)

        different_tier = self._init_run("diff-tier", tier="L1")
        with self.assertRaises(ContractError):
            metrics.compare(baseline, different_tier)

    def test_optimizer_compare_excludes_python_tasks_and_checks_v2_semantic_stages(self):
        import production as p
        import production_eval as ev
        sys.path.insert(0, str(ROOT / "tests"))
        from support.production import drive, executor

        def build_and_eval(name):
            root = self._init_run(name, title="Shared Title")
            drive(p, root)
            built = p.status(root)
            suite = {
                "schema_version": "production-eval/1",
                "cases": [
                    {
                        "id": g,
                        "group": g,
                        "turns": ["Explain this uncertain choice."] + (["The choice is now irreversible."] if g == "correction" else []),
                        "rubric": "Synthetic review only.",
                        "targets": ["conditional"],
                        "condition": "changed" if g == "changed" else "normal",
                        "held_out": g == "changed",
                    }
                    for g in sorted(ev.GROUPS)
                ],
            }
            suite_path = self.ws / f"{name}-suite.json"
            write_json(suite_path, suite)
            ev_run = self.ws / f"{name}-eval"
            cfg = ev.prepare(root / built["package"], suite_path, ev_run, {"text": self.src.read_text(encoding="utf-8")},
                             production=root)
            for case in suite["cases"]:
                for turn_idx in range(len(case["turns"])):
                    ev.collect_answer(ev_run, case["id"], turn_idx,
                                      {"result": {"answer": "Specify the conditions first."}, "executor": executor(f"a-{name}-{case['id']}-{turn_idx}")})
                dims = {d: {"score": 2, "reason": "r", "excerpt": "Specify the conditions"} for d in cfg["dimensions"]}
                ev.collect_review(ev_run, case["id"],
                                  {"result": {"dimensions": dims, "hard_failures": [], "attribution": []},
                                   "executor": executor(f"r-{name}-{case['id']}")})
            return root, ev_run

        base_root, base_eval = build_and_eval("opt-base")
        cand_root, cand_eval = build_and_eval("opt-cand")

        # Add v2 semantic stage (same host/model as baseline) and deterministic python script stage on candidate
        cand_state = p.read_state(cand_root)
        rt_out = "attempts/review-target-001/t1/result.json"
        write_json(cand_root / rt_out, {"task_id": "review-target-001", "executor": executor("rt1"), "result": {}})
        py_out = "attempts/synth-assemble/t1/result.json"
        write_json(cand_root / py_out, {"task_id": "synth-assemble", "executor": {"host": "python", "model": "none", "session_id": "py1"}, "result": {}})
        cand_state["tasks"]["review-target-001"] = {"kind": "review-target", "deps": [], "status": "done", "attempts": 1, "output": rt_out}
        cand_state["tasks"]["synth-assemble"] = {"kind": "synthesize", "deps": [], "status": "done", "attempts": 1, "mode": "python", "output": py_out}
        cand_state["usage"]["active_seconds"] = 42.5
        cand_state["review_backlog"] = [{"target": "cap-1", "note": "advisory"}]
        p.save(cand_root, cand_state)

        compared = opt.compare(base_root, cand_root, base_eval, cand_eval, "development")
        self.assertTrue(compared["quality_nonregression"])
        self.assertEqual(compared["productivity"]["candidate"]["active_task_seconds"], 42.5)
        self.assertEqual(compared["productivity"]["candidate"]["review_backlog"], 1)

        # Changing executor model on the new v2 semantic stage must fail same-condition comparison
        write_json(cand_root / rt_out, {"task_id": "review-target-001", "executor": {"host": "synthetic-test", "model": "other-model", "session_id": "rt1"}, "result": {}})
        with self.assertRaises(ContractError):
            opt.compare(base_root, cand_root, base_eval, cand_eval, "development")


if __name__ == "__main__":
    unittest.main()
