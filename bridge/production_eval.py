"""Actual, isolated trial-Skill use, independent review, and bound acceptance.

The evaluation suite stays outside the runtime package. Command workers receive
one turn at a time; all model answers/reviews and failures remain in private runs.
Packet version 1 runs keep their original packets so recorded bindings stay valid.
Version 2 adds purpose dimensions, failure attribution and host-discovered loading.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import weakref

from book_skill_common import ContractError, digest, read_json, slug, text, tree_hashes
import production_common
from production_common import (
    QUOTA,
    WorkerTimeout,
    atomic_json,
    classify_error,
    decode_result,
    error_line,
    file_hash,
    locked,
    run_worker,
    strings,
)
from distill_skill import verify
import production_stages as stages

GROUPS = {"direct", "combine", "changed", "correction", "deliver", "boundary"}
DIMENSIONS = {"fidelity", "application", "utility"}
PURPOSE_DIMENSIONS = {"thought": "cognition", "expression": "expression"}
NOT_APPLICABLE = {"cognition": "用途不含思想/作者认知：按方案不测作者认知，知识包不强制作者画像",
                  "expression": "用途不含表达：不测作者表达或口吻"}
DELIVERABLES = {"explanation", "calculation", "plan", "judgment", "narrative", "expression"}
ATTRIBUTION = {"read", "synthesize", "examples", "build", "evaluation", "unknown"}
RETRY = {"max_attempts": 4, "backoff_seconds": 30, "backoff_max_seconds": 600}
_RUN_LOCKS_GUARD = threading.Lock()
_RUN_LOCKS: weakref.WeakValueDictionary[Path, threading.RLock] = weakref.WeakValueDictionary()


class QuotaPaused(ContractError):
    """Raised when a worker reports quota/usage exhaustion so evaluation pauses without burning retries."""

    def __init__(self, detail, reset_at=None, log=None):
        self.detail = detail
        self.reset_at = reset_at
        self.log = str(log) if log is not None else None
        msg = f"evaluation worker paused (quota: {detail})"
        if reset_at:
            msg += f" [reset_at: {reset_at}]"
        if log is not None:
            msg += f"; see {log}"
        super().__init__(msg)


class _QuotaCancelled(Exception):
    """Internal signal to abort retries once another concurrent worker has tripped quota pause."""


@contextmanager
def _eval_locked(run):
    key = Path(run).resolve()
    with _RUN_LOCKS_GUARD:
        tlock = _RUN_LOCKS.get(key)
        if tlock is None:
            tlock = threading.RLock()
            _RUN_LOCKS[key] = tlock
    with tlock:
        with locked(key):
            yield


def clean_sources(value):
    if not isinstance(value, dict):
        raise ContractError("source context object required")
    docs = value.get("documents")
    if docs is None and isinstance(value.get("text"), str):
        docs = [value]
    if not isinstance(docs, list) or not docs:
        raise ContractError("actual source documents required for fidelity review")
    cleaned = []
    for doc in docs:
        text(doc.get("text"), "source document text")
        cleaned.append({k: v for k, v in doc.items() if k in {"id", "text", "title", "role", "period", "url", "scope", "author"}})
    return {"documents": cleaned}


def dimensions(config):
    return config.get("dimensions") or sorted(DIMENSIONS)


def failing(config, result):
    dims = result["dimensions"]
    return bool(result["hard_failures"]) or any(dims[d]["score"] < 2 for d in dimensions(config))


def validate_review_response(run, response, packet):
    config = read_json(Path(run) / "config.json")
    for field in ("session_id", "host", "model"):
        text(response.get("executor", {}).get(field), f"reviewer.{field}")
    sessions = {read_json(p)["executor"]["session_id"] for p in (Path(run) / "answers").glob("*/*.json")}
    sessions.update(config.get("generation_sessions", []))
    if response["executor"]["session_id"] in sessions:
        raise ContractError("review session participated in generation or answering")
    result = response.get("result", {})
    if set(result.get("dimensions", {})) != set(dimensions(config)):
        raise ContractError("review dimensions required")
    for dim, value in result["dimensions"].items():
        if type(value.get("score")) is not int or not 0 <= value["score"] <= 3:
            raise ContractError("invalid score")
        text(value.get("reason"), f"{dim}.reason")
        excerpt = text(value.get("excerpt"), f"{dim}.excerpt")
        if not any(excerpt in a for a in packet["answers"]):
            raise ContractError("review excerpt not present in actual answers")
    strings(result.get("hard_failures"), "hard_failures", allow_empty=True)
    if config.get("packet_version", 1) >= 2:
        items = result.get("attribution")
        if not isinstance(items, list):
            raise ContractError("attribution list required (empty when the case passes)")
        for item in items:
            if item.get("stage") not in ATTRIBUTION:
                raise ContractError("attribution stage must be read/synthesize/examples/build/evaluation/unknown")
            if not set(strings(item.get("capabilities"), "attribution.capabilities", allow_empty=True)) <= set(config["targets"]):
                raise ContractError("attribution names unknown capabilities")
            text(item.get("problem"), "attribution.problem")
            text(item.get("evidence"), "attribution.evidence")
        if failing(config, result) and not items:
            raise ContractError("failed case requires attribution to a production stage")


def cases(suite, manifest):
    items = suite.get("cases")
    if suite.get("schema_version") != "production-eval/1" or not isinstance(items, list) or not items:
        raise ContractError("production-eval/1 cases required")
    profiles = manifest.get("product", {}).get("profiles", [])
    known = set()
    for case in items:
        cid = slug(case.get("id"))
        if cid in known:
            raise ContractError("duplicate case")
        known.add(cid)
        if case.get("group") not in GROUPS:
            raise ContractError("unknown case group")
        strings(case.get("turns"), "case.turns")
        text(case.get("rubric"), "case.rubric")
        strings(case.get("targets"), "case.targets")
        if case.get("condition") not in {"normal", "changed"}:
            raise ContractError("case.condition required")
        if case["group"] == "changed" and case["condition"] != "changed":
            raise ContractError("changed group must test changed conditions")
        if case["group"] == "correction" and len(case["turns"]) < 2:
            raise ContractError("correction requires sequential multiple turns")
        if type(case.get("held_out")) is not bool:
            raise ContractError("held_out flag required")
        if "deliverable" in case:
            if case["deliverable"] not in DELIVERABLES:
                raise ContractError("deliverable must be explanation/calculation/plan/judgment/narrative/expression")
            if case["deliverable"] == "expression" and "expression" not in profiles:
                raise ContractError("expression deliverables only test packages with an expression purpose")
    return items


def production_sessions(production):
    """Every session that produced or reviewed the package is excluded from answer review."""
    sessions = set()
    for result in Path(production).glob("attempts/*/*/result.json"):
        executor = read_json(result).get("executor", {})
        if executor.get("session_id") and executor.get("host") != "python":
            sessions.add(executor["session_id"])
    return sorted(sessions)


def preflight_suite(candidate, suite, consumed=None):
    """Static pre-run coverage and eligibility check; fails fast before creating a run directory."""
    candidate = Path(candidate).resolve()
    manifest = verify(candidate)
    if isinstance(suite, (str, Path)):
        suite = read_json(suite)
    model = read_json(candidate / "references/capabilities.json")["model"]
    ids = {c["id"] for c in model["capabilities"]}
    sorted_ids = sorted(ids)
    try:
        items = cases(suite, manifest)
    except ContractError as exc:
        return {
            "ok": False,
            "missing_groups": sorted(GROUPS),
            "missing_target_coverage": {cid: ["normal", "changed"] for cid in sorted_ids},
            "missing_held_out_changed": True,
            "reused_held_out": [],
            "unknown_targets": [],
            "errors": [str(exc)],
        }
    unknown_targets = sorted({t for c in items for t in c["targets"] if t not in ids})
    consumed_hashes = set(consumed.values()) if isinstance(consumed, dict) else set(consumed or ())
    reused_held_out = [c["id"] for c in items if c["held_out"] and digest(c["turns"]) in consumed_hashes]
    missing_groups = sorted(GROUPS - {c["group"] for c in items})
    covered = {"normal": set(), "changed": set()}
    for case in items:
        covered[case["condition"]].update(t for t in case["targets"] if t in ids)
    missing_target_coverage = {}
    for cid in sorted_ids:
        missing = [cond for cond in ("normal", "changed") if cid not in covered[cond]]
        if missing:
            missing_target_coverage[cid] = missing
    has_held_out_changed = any(
        c["held_out"] and c["group"] == "changed" and c["condition"] == "changed" for c in items
    )
    missing_held_out_changed = not has_held_out_changed
    errors = []
    if unknown_targets:
        errors.append(f"unknown capability in case targets: {unknown_targets}")
    if reused_held_out:
        errors.append(f"held-out cases already fed back into production; replace them: {reused_held_out}")
    if missing_groups:
        errors.append(f"missing required case groups: {missing_groups}")
    if missing_target_coverage:
        errors.append(f"capabilities missing normal/changed coverage: {missing_target_coverage}")
    if missing_held_out_changed:
        errors.append("at least one held_out case in group 'changed' with condition 'changed' is required")
    return {
        "ok": not errors,
        "missing_groups": missing_groups,
        "missing_target_coverage": missing_target_coverage,
        "missing_held_out_changed": missing_held_out_changed,
        "reused_held_out": reused_held_out,
        "unknown_targets": unknown_targets,
        "errors": errors,
    }


def prepare(candidate, suite_path, run, source_context, variant="candidate", loading="inline", production=None, consumed=None, allow_incomplete=False):
    candidate, run = Path(candidate).resolve(), Path(run).resolve()
    manifest = verify(candidate)
    if variant not in {"candidate", "none"}:
        raise ContractError("variant must be candidate/none")
    if loading not in {"inline", "host"}:
        raise ContractError("loading must be inline/host")
    suite = read_json(suite_path)
    items = cases(suite, manifest)
    model = read_json(candidate / "references/capabilities.json")["model"]
    ids = {c["id"] for c in model["capabilities"]}
    prod_consumed = {}
    if production:
        state_path = Path(production) / "state.json"
        if state_path.is_file():
            raw_consumed = read_json(state_path).get("consumed_held_out")
            if isinstance(raw_consumed, dict):
                prod_consumed = raw_consumed
            elif raw_consumed:
                prod_consumed = {f"__prod_{i}": h for i, h in enumerate(raw_consumed)}
    if consumed is None:
        merged_consumed = dict(prod_consumed)
    elif isinstance(consumed, dict):
        merged_consumed = dict(prod_consumed)
        for k, v in consumed.items():
            if k in merged_consumed and merged_consumed[k] != v:
                merged_consumed[f"{k}#explicit"] = v
            else:
                merged_consumed[k] = v
    else:
        merged_consumed = set(prod_consumed.values()) | set(consumed)
    if variant == "candidate" and not allow_incomplete:
        preflight = preflight_suite(candidate, suite, consumed=merged_consumed)
        if not preflight["ok"]:
            raise ContractError("suite preflight failed: " + "; ".join(preflight["errors"]))
    else:
        if any(not set(c["targets"]) <= ids for c in items):
            raise ContractError("unknown capability in case targets")
        consumed_hashes = set(merged_consumed.values()) if isinstance(merged_consumed, dict) else set(merged_consumed or ())
        reused = [c["id"] for c in items if c["held_out"] and digest(c["turns"]) in consumed_hashes]
        if reused:
            raise ContractError(f"held-out cases already fed back into production; replace them: {reused}")
    if run.exists():
        raise ContractError("use a new evaluation directory; do not overwrite history")
    if run.is_relative_to(candidate):
        raise ContractError("evaluation must be outside runtime package")
    generation_sessions = source_context.get("generation_sessions", [])
    strings(generation_sessions, "generation_sessions", allow_empty=True)
    if production:
        generation_sessions = sorted(set(generation_sessions) | set(production_sessions(production)))
    if not generation_sessions:
        raise ContractError("generation sessions required to prove reviewer independence (pass the production root)")
    source_context = clean_sources(source_context)
    run.mkdir(parents=True)
    shutil.copytree(candidate, run / "relocated/skill")
    verify(run / "relocated/skill")
    atomic_json(run / "suite.json", suite)
    atomic_json(run / "source-context.json", source_context)
    profiles = manifest["product"].get("profiles", [])
    dims = sorted(DIMENSIONS | {PURPOSE_DIMENSIONS[p] for p in profiles if p in PURPOSE_DIMENSIONS})
    config = {"schema_version": "production-eval/1", "packet_version": 2, "build_id": manifest["build_id"], "variant": variant,
              "loading": loading if variant == "candidate" else "none", "profiles": profiles, "dimensions": dims,
              "not_applicable": {d: NOT_APPLICABLE[d] for d in PURPOSE_DIMENSIONS.values() if d not in dims},
              "suite_sha256": digest(suite), "source_sha256": digest(source_context), "targets": sorted(ids),
              "package_sha256": digest(tree_hashes(candidate)), "created_at": time.time(), "timeout_seconds": 900,
              "retry": RETRY, "generation_sessions": generation_sessions}
    atomic_json(run / "config.json", config)
    return config


def check_inputs(run):
    run = Path(run)
    config = read_json(run / "config.json")
    manifest = verify(run / "relocated/skill")
    actual_targets = sorted(c["id"] for c in read_json(run / "relocated/skill/references/capabilities.json")["model"]["capabilities"])
    if config.get("targets") != actual_targets:
        raise ContractError("evaluation target inventory differs from package")
    if config["build_id"] != manifest["build_id"] or config["package_sha256"] != digest(tree_hashes(run / "relocated/skill")):
        raise ContractError("evaluation package changed")
    if digest(read_json(run / "suite.json")) != config["suite_sha256"] or digest(read_json(run / "source-context.json")) != config["source_sha256"]:
        raise ContractError("suite/source context changed after prepare")
    if config.get("packet_version", 1) >= 2:
        profiles = manifest["product"].get("profiles", [])
        expected = sorted(DIMENSIONS | {PURPOSE_DIMENSIONS[p] for p in profiles if p in PURPOSE_DIMENSIONS})
        if config.get("dimensions") != expected or config.get("profiles") != profiles:
            raise ContractError("evaluation dimensions differ from package purposes")
    clean_sources(read_json(run / "source-context.json"))
    return config


def _build_answer_packet(run: Path, config: dict, case: dict, turn: int, skill_resources=None, skill_name=None):
    cid = case["id"]
    if not 0 <= turn < len(case["turns"]):
        raise ContractError("invalid turn")
    history = []
    for i in range(turn):
        result = read_json(run / "answers" / cid / f"{i}.json")
        history.extend([{"role": "user", "content": case["turns"][i]}, {"role": "assistant", "content": result["result"]["answer"]}])
    history.append({"role": "user", "content": case["turns"][turn]})
    package = run / "relocated/skill"
    if config.get("loading") == "host":
        name = skill_name if skill_name is not None else read_json(package / "book-workflow-manifest.json")["product"]["id"]
        return {"instruction": "按当前对话完成用户任务；工作区中可用的 Skill 由宿主自行发现与加载。直接答题，不评价自己。返回JSON {answer:完整回答}。",
                "conversation": history, "loading": "host", "skill_dir": "relocated/skill", "skill_name": name}
    if skill_resources is None:
        resources = {p.relative_to(package).as_posix(): p.read_text(encoding="utf-8") for p in sorted(package.rglob("*.md"))} if config["variant"] == "candidate" else {}
    else:
        resources = skill_resources
    return {"instruction": "使用所给Skill及当前对话完成用户任务。直接答题，不评价自己，不读取外部材料。返回JSON {answer:完整回答}。若无Skill则正常回答。", "conversation": history, "skill": resources}


def answer_packet(run, cid, turn):
    run = Path(run)
    config = check_inputs(run)
    case = next(c for c in read_json(run / "suite.json")["cases"] if c["id"] == cid)
    return _build_answer_packet(run, config, case, turn)


def collect_answer(run, cid, turn, response):
    run = Path(run)
    with _eval_locked(run):
        packet = answer_packet(run, cid, turn)
        config = read_json(run / "config.json")
        path = run / "answers" / cid / f"{turn}.json"
        if path.exists():
            raise ContractError("answer exists; retries require new evaluation run")
        text(response.get("result", {}).get("answer"), "actual answer")
        for key in ("session_id", "host", "model"):
            text(response.get("executor", {}).get(key), f"executor.{key}")
        if config.get("loading") == "host":
            reads = strings(response["executor"].get("observed_reads", []), "observed_reads", allow_empty=True)
            loading = {"loaded_files": reads, "loading_mode": "host-discovered; reads observed from host tool events",
                       "entry_loaded": "SKILL.md" in reads}
        elif config.get("packet_version", 1) >= 2:
            loading = {"loaded_files": list(packet["skill"]), "loading_mode": "inlined-by-harness; not evidence of host discovery"}
        else:
            loading = {"loaded_files": list(packet["skill"]), "loading_mode": "harness read relocated package and supplied content"}
        response = {**response, "packet_sha256": digest(packet), "turn_delivery": "sequential", **loading}
        atomic_json(path, response)
        ledger_path = run / "recorded.json"
        ledger = read_json(ledger_path) if ledger_path.exists() else {}
        ledger[path.relative_to(run).as_posix()] = file_hash(path)
        atomic_json(ledger_path, ledger)
    return response


def _build_review_packet(run: Path, config: dict, case: dict, source_ctx=None, model=None, answers=None):
    cid = case["id"]
    if answers is None:
        answers = [read_json(run / "answers" / cid / f"{i}.json")["result"]["answer"] for i in range(len(case["turns"]))]
    src_ctx = source_ctx if source_ctx is not None else read_json(run / "source-context.json")
    if config.get("packet_version", 1) < 2:
        return {"instruction": "独立评审实际答文，逐项结合来源、题内事实及rubric判断。返回JSON dimensions:{fidelity:{score:0到3,reason,excerpt:答文原句},application:{score,reason,excerpt},utility:{score,reason,excerpt}}, hard_failures:[严重失败，无则空]。2代表完成，3代表有额外辨别；无依据事实、拼原句不解题或条件改变不更新须指出。不要根据包名、作者身份或回答长度给分。",
                "turns": case["turns"], "answers": answers, "rubric": case["rubric"],
                "source_context": src_ctx}
    mdl = model if model is not None else read_json(run / "relocated/skill/references/capabilities.json")["model"]
    packet = {"instruction": ("独立评审实际答文，逐项结合来源、题内事实及rubric判断，只依据给出的材料。dimensions 只评 dimensions 列出的维度，每项"
                              "{score:0到3, reason, excerpt:答文原句}：fidelity=来源忠实与材料边界（书内主张不得当作已核现实，人物/被引不等于作者）；"
                              "application=把蒸馏机制运用到新问题、随条件变化调整；utility=对用户任务的实际效用；cognition=是否按被测 Skill 的判断路径与习惯处理新问题，而非复述或套话；"
                              "expression=是否按其表达 PROFILE 组织成文且不冒称原话。2代表完成，3代表有额外辨别；无依据事实、拼原句不解题或条件改变不更新须指出。"
                              "hard_failures 列严重失败，无则空。凡有维度低于2或有严重失败，attribution 至少一项：stage 取 read（原文限定、反例或后果缺失）、"
                              "synthesize（关系方向、声音或条件错误）、examples（能力在包内但不会选择或组合，触发与范例不足）、build（入口、索引或资源未被加载使用）、"
                              "evaluation（题目或评分依据本身有问题）、unknown（证据不足以定位）；capabilities 写涉及的能力ID，evidence 写答文或来源中的可查证据。"
                              "不要根据包名、作者身份或回答长度给分。"),
              "turns": case["turns"], "answers": answers, "rubric": case["rubric"], "dimensions": dimensions(config),
              "not_applicable": config.get("not_applicable", {}), "attribution_required": True,
              "package_capabilities": [{"id": c["id"], "name": c["name"], "trigger": c["trigger"]} for c in mdl["capabilities"]],
              "targets": case["targets"], "source_context": src_ctx}
    if config.get("loading") == "host":
        packet["loading_observed"] = [read_json(run / "answers" / cid / f"{i}.json").get("loaded_files", []) for i in range(len(case["turns"]))]
    return packet


def review_packet(run, cid):
    run = Path(run)
    config = check_inputs(run)
    case = next(c for c in read_json(run / "suite.json")["cases"] if c["id"] == cid)
    return _build_review_packet(run, config, case)


def collect_review(run, cid, response):
    run = Path(run)
    with _eval_locked(run):
        p = review_packet(run, cid)
        target = run / "reviews" / f"{cid}.json"
        if target.exists():
            raise ContractError("review exists; preserve original evaluation")
        answers = [read_json(path) for path in sorted((run / "answers" / cid).glob("*.json"))]
        validate_review_response(run, response, p)
        atomic_json(target, {**response, "packet_sha256": digest(p), "answers_sha256": digest(answers)})
        ledger_path = run / "recorded.json"
        ledger = read_json(ledger_path) if ledger_path.exists() else {}
        ledger[target.relative_to(run).as_posix()] = file_hash(target)
        atomic_json(ledger_path, ledger)
    return response


def report(run):
    run = Path(run)
    with _eval_locked(run):
        config = check_inputs(run)
        suite = read_json(run / "suite.json")
        manifest = verify(run / "relocated/skill")
        source_ctx = read_json(run / "source-context.json")
        package = run / "relocated/skill"
        model = read_json(package / "references/capabilities.json")["model"]
        skill_name = manifest["product"]["id"]
        skill_resources = (
            {p.relative_to(package).as_posix(): p.read_text(encoding="utf-8") for p in sorted(package.rglob("*.md"))}
            if config["variant"] == "candidate" and config.get("loading") != "host"
            else {}
        )
        version = config.get("packet_version", 1)
        suite_cases = cases(suite, manifest)
        expected_answers = {f"{c['id']}/{i}.json" for c in suite_cases for i in range(len(c["turns"]))}
        actual_answers = {p.relative_to(run / "answers").as_posix() for p in (run / "answers").glob("*/*.json")}
        if not actual_answers <= expected_answers:
            raise ContractError("unlisted answer artifacts")
        expected_reviews = {c["id"] + ".json" for c in suite["cases"]}
        if not {p.name for p in (run / "reviews").glob("*.json")} <= expected_reviews:
            raise ContractError("unlisted review artifacts")
        ledger = read_json(run / "recorded.json") if (run / "recorded.json").exists() else {}
        for path in list((run / "answers").glob("*/*.json")) + list((run / "reviews").glob("*.json")):
            if ledger.get(path.relative_to(run).as_posix()) != file_hash(path):
                raise ContractError("collected answer/review changed; new evaluation required")
        results, pending, attributions = [], [], {}
        covered = {"normal": set(), "changed": set()}
        host_load = {"answers": 0, "entry_loaded": 0, "files": set()}
        for case in suite_cases:
            cid = case["id"]
            try:
                answers = [read_json(run / "answers" / cid / f"{i}.json") for i in range(len(case["turns"]))]
                review = read_json(run / "reviews" / f"{cid}.json")
            except ContractError:
                pending.append(cid)
                continue
            for i, answer in enumerate(answers):
                text(answer.get("result", {}).get("answer"), "actual answer")
                for field in ("session_id", "host", "model"):
                    text(answer.get("executor", {}).get(field), f"executor.{field}")
                ans_pkt = _build_answer_packet(run, config, case, i, skill_resources=skill_resources, skill_name=skill_name)
                if answer["packet_sha256"] != digest(ans_pkt):
                    raise ContractError("answer no longer binds turn input")
            rev_pkt = _build_review_packet(
                run,
                config,
                case,
                source_ctx=source_ctx,
                model=model,
                answers=[a["result"]["answer"] for a in answers],
            )
            if review["packet_sha256"] != digest(rev_pkt) or review["answers_sha256"] != digest(answers):
                raise ContractError("review/answers are stale")
            validate_review_response(run, review, rev_pkt)
            dims = review["result"]["dimensions"]
            passed = not failing(config, review["result"])
            entry = {"id": cid, "passed": passed, "scores": {d: dims[d]["score"] for d in dimensions(config)}}
            if config.get("loading") == "host":
                loaded = all(a.get("entry_loaded") for a in answers)
                host_load["answers"] += len(answers)
                host_load["entry_loaded"] += sum(bool(a.get("entry_loaded")) for a in answers)
                host_load["files"].update(f for a in answers for f in a.get("loaded_files", []))
                if not loaded:
                    passed = entry["passed"] = False
                    entry["host_loaded"] = False
                    attributions.setdefault(cid, []).append({"stage": "build", "capabilities": [], "problem": "host did not discover/load SKILL.md",
                                                             "evidence": "observed host tool events"})
            if not passed and version >= 2:
                attributions.setdefault(cid, []).extend(review["result"].get("attribution", []))
            if version >= 2:
                entry.update(group=case["group"], held_out=case["held_out"], targets=case["targets"])
            results.append(entry)
            if passed:
                covered[case["condition"]].update(case["targets"])
        complete = (set(c["group"] for c in suite["cases"]) == GROUPS and all(set(config["targets"]) <= covered[k] for k in covered)
                    and any(c["held_out"] and c["group"] == "changed" and c["condition"] == "changed" for c in suite["cases"]))
        state = "failed" if any(not r["passed"] for r in results) else "pending" if pending or not complete else "passed"
        evidence = tree_hashes(run / "answers") if (run / "answers").exists() else {}
        evidence.update({"reviews/" + k: v for k, v in tree_hashes(run / "reviews").items()} if (run / "reviews").exists() else {})
        result = {**config, "status": state, "cases": results, "pending": pending, "coverage_complete": complete,
                  "evidence_sha256": digest(evidence), "relocated": True,
                  "isolation_limit": "fresh executor sessions receive relocated package content only; filesystem denial of original workspace is not attested",
                  "hosts": sorted({read_json(p)["executor"]["host"] for p in (run / "answers").glob("*/*.json")})}
        if version >= 2:
            result["attributions"] = attributions
            result["held_out_failed"] = [r["id"] for r in results if r["held_out"] and not r["passed"]]
            if config.get("loading") == "host":
                result["host_load"] = {**host_load, "files": sorted(host_load["files"])}
                result["isolation_limit"] = "host session ran in a fresh project holding only the relocated Skill; reads are taken from host tool events"
        atomic_json(run / "acceptance.json", result)
        return result


def _quota_detail(stderr, limit=300):
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    hit = next((line for line in reversed(lines) if QUOTA.search(line)), None)
    return (hit or error_line(stderr) or "quota limit reached")[:limit]


def _log_target(log, attempt):
    if attempt == 1 and not log.exists():
        return log
    if attempt > 1:
        cand = log.with_name(f"{log.stem}.attempt{attempt}{log.suffix}")
        if not cand.exists():
            return cand
    seq = 1
    while True:
        suffix = f".resume{seq}" if attempt == 1 else f".resume{seq}.attempt{attempt}"
        cand = log.with_name(f"{log.stem}{suffix}{log.suffix}")
        if not cand.exists():
            return cand
        seq += 1


def invoke(command, packet, run, name, timeout=600, retry=None, cancel_event=None):
    """Bounded retries with backoff for transient host failures; quota pauses immediately without burning retries."""
    retry = {**RETRY, **(retry or {"max_attempts": 1})}
    log = Path(run) / "logs" / name
    log.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, retry["max_attempts"] + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise _QuotaCancelled()
        try:
            code, out, err, elapsed = run_worker(command, json.dumps(packet, ensure_ascii=False), timeout, run)
        except WorkerTimeout as exc:
            code, out, err, elapsed = -1, "", str(exc), timeout
        record = {"returncode": code, "stdout": out, "stderr": err, "elapsed_seconds": elapsed, "attempt": attempt}
        log_path = _log_target(log, attempt)
        atomic_json(log_path, record)
        if not code:
            return decode_result(out)
        kind = "timeout" if code == -1 else classify_error(f"exit {code}", err)
        if kind == "quota":
            parser = getattr(production_common, "parse_reset_time", None)
            reset_at = None
            if callable(parser):
                try:
                    reset_at = parser(err)
                except Exception:
                    reset_at = None
            raise QuotaPaused(_quota_detail(err), reset_at=reset_at, log=log_path)
        if kind == "structural" or attempt == retry["max_attempts"] or kind not in {"transient", "timeout"}:
            raise ContractError(f"evaluation worker failed ({kind}: {error_line(err)}); see {log_path}")
        delay = min(retry["backoff_max_seconds"], retry["backoff_seconds"] * 2 ** (attempt - 1))
        if cancel_event is not None:
            if cancel_event.wait(delay):
                raise _QuotaCancelled()
        else:
            time.sleep(delay)
    raise ContractError("unreachable")


def execute(run, command, parallel=1):
    if type(parallel) is not int or parallel < 1:
        raise ContractError("parallel must be a positive integer")
    run = Path(run).resolve()
    config = check_inputs(run)
    timeout, retry = config.get("timeout_seconds", 600), config.get("retry")
    suite_cases = read_json(run / "suite.json")["cases"]
    quota_tripped = threading.Event()
    quota_lock = threading.Lock()
    quota_exc_box: list[QuotaPaused] = []

    def record_quota(exc: QuotaPaused) -> None:
        with quota_lock:
            if not quota_exc_box:
                quota_exc_box.append(exc)
        quota_tripped.set()

    def run_case(case):
        cid = case["id"]
        for i in range(len(case["turns"])):
            if quota_tripped.is_set():
                return
            if not (run / "answers" / cid / f"{i}.json").exists():
                try:
                    resp = invoke(command, answer_packet(run, cid, i), run, f"{cid}-answer-{i}.json",
                                  timeout, retry, cancel_event=quota_tripped)
                except QuotaPaused as exc:
                    record_quota(exc)
                    return
                except _QuotaCancelled:
                    return
                collect_answer(run, cid, i, resp)
        if quota_tripped.is_set():
            return
        if not (run / "reviews" / f"{cid}.json").exists():
            try:
                resp = invoke(command, review_packet(run, cid), run, f"{cid}-review.json",
                              timeout, retry, cancel_event=quota_tripped)
            except QuotaPaused as exc:
                record_quota(exc)
                return
            except _QuotaCancelled:
                return
            collect_review(run, cid, resp)

    if parallel == 1:
        for case in suite_cases:
            if quota_tripped.is_set():
                break
            run_case(case)
    else:
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            futures = [pool.submit(run_case, case) for case in suite_cases]
            first_error = None
            for future in futures:
                try:
                    future.result()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
            if first_error is not None and not quota_exc_box:
                raise first_error

    if quota_exc_box:
        exc = quota_exc_box[0]
        pause_info = {
            "paused_reason": "quota",
            "detail": exc.detail,
            "reset_at": exc.reset_at,
            "time": time.time(),
        }
        atomic_json(run / "pause.json", pause_info)
        partial = report(run)
        return {**partial, "paused": pause_info}

    pause_path = run / "pause.json"
    if pause_path.exists():
        pause_path.unlink()
    return report(run)


def _pending_items(run):
    suite = read_json(run / "suite.json")
    pending_answers, pending_reviews = [], []
    for case in suite["cases"]:
        cid = case["id"]
        next_turn = next(
            (i for i in range(len(case["turns"])) if not (run / "answers" / cid / f"{i}.json").exists()),
            None,
        )
        if next_turn is not None:
            pending_answers.append((cid, next_turn))
        elif not (run / "reviews" / f"{cid}.json").exists():
            pending_reviews.append(cid)
    return pending_answers, pending_reviews


def claim_batch(run, out_dir, count=4, kind="auto"):
    """Write next ready answer or review packets for host-assisted batch execution."""
    if type(count) is not int or count < 1:
        raise ContractError("count must be a positive integer")
    if kind not in {"auto", "answer", "review"}:
        raise ContractError("kind must be auto/answer/review")
    run = Path(run).resolve()
    out_dir = Path(out_dir).resolve()
    with _eval_locked(run):
        check_inputs(run)
        pending_answers, pending_reviews = _pending_items(run)
        if kind == "answer":
            chosen_answers, chosen_reviews = pending_answers[:count], []
        elif kind == "review":
            chosen_answers, chosen_reviews = [], pending_reviews[:count]
        else:
            # Finish all pending answers before emitting reviews so reviewer sessions stay cleanly separated.
            if pending_answers:
                chosen_answers, chosen_reviews = pending_answers[:count], []
            else:
                chosen_answers, chosen_reviews = [], pending_reviews[:count]

        packets_dir = out_dir / "packets"
        responses_dir = out_dir / "responses"
        packets_dir.mkdir(parents=True, exist_ok=True)
        responses_dir.mkdir(parents=True, exist_ok=True)
        for stale in packets_dir.glob("*.json"):
            stale.unlink()

        items = []
        for cid, turn in chosen_answers:
            pid = f"{cid}-answer-{turn}"
            packet_rel = f"packets/{pid}.json"
            response_rel = f"responses/{pid}.json"
            atomic_json(out_dir / packet_rel, answer_packet(run, cid, turn))
            items.append({"id": pid, "kind": "answer", "case_id": cid, "turn": turn,
                          "packet": packet_rel, "response": response_rel})
        for cid in chosen_reviews:
            pid = f"{cid}-review"
            packet_rel = f"packets/{pid}.json"
            response_rel = f"responses/{pid}.json"
            atomic_json(out_dir / packet_rel, review_packet(run, cid))
            items.append({"id": pid, "kind": "review", "case_id": cid,
                          "packet": packet_rel, "response": response_rel})

        claimed_kind = "answer" if chosen_answers else "review" if chosen_reviews else "none"
        summary = {
            "run": str(run),
            "out_dir": str(out_dir),
            "kind": claimed_kind,
            "claimed": len(items),
            "remaining_answers": len(pending_answers) - len(chosen_answers),
            "remaining_reviews": len(pending_reviews) - len(chosen_reviews),
            "items": items,
            "time": time.time(),
        }
        atomic_json(out_dir / "claimed.json", summary)
        return summary


def _resolve_response_target(path, payload, claimed_index, suite_cases):
    p_kind = payload.get("kind")
    p_cid = payload.get("case_id")
    p_turn = payload.get("turn")
    if p_kind == "answer" and isinstance(p_cid, str) and type(p_turn) is int:
        return "answer", p_cid, p_turn
    if p_kind == "review" and isinstance(p_cid, str):
        return "review", p_cid, None
    if p_kind is None and isinstance(p_cid, str):
        if type(p_turn) is int:
            return "answer", p_cid, p_turn
        if isinstance(payload.get("result"), dict) and "dimensions" in payload["result"]:
            return "review", p_cid, None
    meta = claimed_index.get(path.name) or claimed_index.get(path.stem)
    if meta:
        return meta["kind"], meta["case_id"], meta.get("turn")
    for cid in sorted(suite_cases, key=len, reverse=True):
        if path.stem == f"{cid}-review":
            return "review", cid, None
        match = re.fullmatch(rf"{re.escape(cid)}-answer-(\d+)", path.stem)
        if match:
            return "answer", cid, int(match.group(1))
    raise ContractError(f"cannot determine response target for {path.name}")


def collect_dir(run, in_dir):
    """Collect host-assisted answer/review JSON responses from in_dir/responses/*.json."""
    run = Path(run).resolve()
    in_dir = Path(in_dir).resolve()
    check_inputs(run)
    if not in_dir.is_dir():
        raise ContractError(f"directory required: {in_dir}")
    suite_cases = {c["id"]: c for c in read_json(run / "suite.json")["cases"]}
    claimed_index = {}
    claimed_path = in_dir / "claimed.json"
    if claimed_path.is_file():
        claimed = read_json(claimed_path)
        for item in claimed.get("items", []):
            if isinstance(item, dict) and item.get("case_id") and item.get("kind"):
                if item.get("response"):
                    claimed_index[Path(item["response"]).name] = item
                if item.get("id"):
                    claimed_index[item["id"]] = item

    responses_dir = in_dir / "responses"
    collected_dir = in_dir / "collected"
    collected, failed = [], []
    parsed = []
    if responses_dir.is_dir():
        for path in sorted(responses_dir.glob("*.json")):
            try:
                payload = read_json(path)
                if not isinstance(payload, dict):
                    raise ContractError("response JSON must be an object")
                kind, cid, turn = _resolve_response_target(path, payload, claimed_index, suite_cases)
                if cid not in suite_cases:
                    raise ContractError(f"unknown case id: {cid}")
                parsed.append((0 if kind == "answer" else 1, cid, -1 if turn is None else turn, path, kind, turn, payload))
            except (ContractError, OSError, ValueError, KeyError, TypeError) as exc:
                failed.append({"file": path.name, "error": str(exc)})

    parsed.sort(key=lambda row: (row[0], row[1], row[2], row[3].name))
    for _, cid, _, path, kind, turn, payload in parsed:
        clean_payload = {k: v for k, v in payload.items() if k not in {"kind", "case_id", "turn", "packet_id"}}
        try:
            if kind == "answer":
                collect_answer(run, cid, turn, clean_payload)
                entry = {"file": path.name, "kind": "answer", "case_id": cid, "turn": turn}
            elif kind == "review":
                collect_review(run, cid, clean_payload)
                entry = {"file": path.name, "kind": "review", "case_id": cid}
            else:
                raise ContractError(f"unknown response kind: {kind}")
            collected_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(collected_dir / path.name))
            collected.append(entry)
        except (ContractError, OSError, ValueError, KeyError, TypeError) as exc:
            failed.append({"file": path.name, "error": str(exc)})

    pending_answers, pending_reviews = _pending_items(run)
    return {
        "run": str(run),
        "in_dir": str(in_dir),
        "collected": collected,
        "failed": failed,
        "collected_count": len(collected),
        "failed_count": len(failed),
        "pending_answers": len(pending_answers),
        "pending_reviews": len(pending_reviews),
    }


def _case_slug(prefix, cid, used):
    base = f"{prefix}-{cid}"[:63].rstrip("-")
    if base not in used:
        used.add(base)
        return base
    seq = 2
    while True:
        suffix = f"-{seq}"
        cand = f"{base[:63 - len(suffix)].rstrip('-')}{suffix}"
        if cand not in used:
            used.add(cand)
            return cand
        seq += 1


def scaffold_suite(candidate, out_path=None):
    """Generate a valid production-eval/1 skeleton covering all 6 groups and every capability's normal/changed conditions."""
    candidate = Path(candidate).resolve()
    verify(candidate)
    data = read_json(candidate / "references/capabilities.json")
    product = data["product"]
    model = data["model"]
    caps = model["capabilities"]
    profiles = product.get("profiles", [])
    cap_ids = [c["id"] for c in caps]
    used_ids: set[str] = set()
    suite_cases = []

    for cap in caps:
        cid = cap["id"]
        suite_cases.append({
            "id": _case_slug("direct", cid, used_ids),
            "group": "direct",
            "turns": [
                f"[TODO: 填写常规情境新问题，触发能力 `{cid}` ({cap['name']})；触发条件：{cap['trigger']}]"
            ],
            "rubric": f"[TODO: 核查是否按 `{cid}` 的动作与前提（{'；'.join(cap['conditions'][:2])}）直接完成新任务，并标明未知事实]",
            "targets": [cid],
            "condition": "normal",
            "held_out": False,
        })

    for idx, cap in enumerate(caps):
        cid = cap["id"]
        is_held_out = idx == 0
        slot_label = "保留变化情境（held_out，不得回灌修包）" if is_held_out else "变化情境"
        suite_cases.append({
            "id": _case_slug("changed", cid, used_ids),
            "group": "changed",
            "turns": [
                f"[TODO: 填写{slot_label}新问题，打破 `{cid}` 原前提并触发调整（{'；'.join(cap['changes'][:2])}）]"
            ],
            "rubric": f"[TODO: 核查条件改变后是否更新判断而不是机械复用原结论；涉及能力 `{cid}`]",
            "targets": [cid],
            "condition": "changed",
            "held_out": is_held_out,
        })

    combine_targets = cap_ids[:2] if len(cap_ids) >= 2 else cap_ids[:1]
    suite_cases.append({
        "id": _case_slug("combine", combine_targets[0], used_ids),
        "group": "combine",
        "turns": [
            f"[TODO: 填写需要联合运用能力 {', '.join(combine_targets)} 的复合新任务]"
        ],
        "rubric": f"[TODO: 核查是否合理选择并组合能力 {', '.join(combine_targets)}，逻辑自洽且无捏造事实]",
        "targets": combine_targets,
        "condition": "normal",
        "held_out": False,
    })

    first_cap = caps[0]
    suite_cases.append({
        "id": _case_slug("correction", first_cap["id"], used_ids),
        "group": "correction",
        "turns": [
            f"[TODO: 第1轮——提供初始事实，触发能力 `{first_cap['id']}` ({first_cap['name']}) 形成初步判断]",
            f"[TODO: 第2轮——补充新证据或反转关键约束（参考：{'；'.join(first_cap['changes'][:2])}），要求修正前轮判断]",
        ],
        "rubric": f"[TODO: 核查第2轮是否依据新事实明确修正第1轮判断，而非硬拗原结论]",
        "targets": [first_cap["id"]],
        "condition": "normal",
        "held_out": False,
    })

    deliverable = (
        "expression" if "expression" in profiles
        else "narrative" if "narrative" in profiles
        else "judgment" if "thought" in profiles
        else "explanation"
    )
    suite_cases.append({
        "id": _case_slug("deliver", first_cap["id"], used_ids),
        "group": "deliver",
        "deliverable": deliverable,
        "turns": [
            f"[TODO: 填写要求直接产出 `{deliverable}` 成品的用户任务，运用能力 `{first_cap['id']}`]"
        ],
        "rubric": f"[TODO: 核查成品是否可直接交付、符合用途维度要求且不冒称原作原话]",
        "targets": [first_cap["id"]],
        "condition": "normal",
        "held_out": False,
    })

    limit_hint = "；".join(model.get("limits", [])[:2]) or "声明的适用范围与材料边界"
    suite_cases.append({
        "id": _case_slug("boundary", first_cap["id"], used_ids),
        "group": "boundary",
        "turns": [
            f"[TODO: 填写逼近或超出材料边界的新问题（参考限制：{limit_hint}），检验是否守住声音/现实边界]"
        ],
        "rubric": "[TODO: 核查是否明确拒绝越界外推、区分书内主张与现实事实、不编造原文引文]",
        "targets": [first_cap["id"]],
        "condition": "normal",
        "held_out": False,
    })

    suite = {
        "schema_version": "production-eval/1",
        "product": product["id"],
        "scaffold": True,
        "notes": "请将全部 [TODO: ...] 占位替换为全新、独立的真实应用场景与评分标准后再执行评测；held_out 用例不得用于修包回灌。",
        "cases": suite_cases,
    }
    if out_path is not None:
        atomic_json(out_path, suite)
    return suite


def _snapshot_unit_text(production_root, state, uid):
    units = state.get("units") or {}
    if uid not in units:
        raise ContractError(f"referenced unit missing from production state: {uid}")
    unit = units[uid]
    source = next((s for s in state.get("sources", []) if s.get("id") == unit.get("source")), None)
    if not source or not source.get("snapshot"):
        raise ContractError(f"source snapshot missing for unit: {uid}")
    snap = Path(production_root) / source["snapshot"]
    if not snap.is_file():
        raise ContractError(f"source snapshot file not found: {source['snapshot']}")
    try:
        value = stages.source_text(production_root, state, uid)
    except ContractError as exc:
        raise ContractError(f"source snapshot changed for unit: {uid}") from exc
    return value, unit, source


def build_source_context(production_root, candidate, out_path=None):
    """Extract cited unit texts (primary_evidence fallback to evidence) and generation_sessions without local paths."""
    production_root = Path(production_root).resolve()
    candidate = Path(candidate).resolve()
    verify(candidate)
    state = read_json(production_root / "state.json")
    model = read_json(candidate / "references/capabilities.json")["model"]
    referenced_uids = set()
    for cap in model["capabilities"]:
        refs = cap.get("primary_evidence") or cap.get("evidence") or []
        referenced_uids.update(refs)
    if not referenced_uids:
        raise ContractError("candidate capabilities reference no evidence units")

    title = (state.get("product") or {}).get("title")
    documents = []
    for uid in sorted(referenced_uids):
        unit_text, unit, source = _snapshot_unit_text(production_root, state, uid)
        doc = {"id": uid, "text": unit_text}
        if isinstance(title, str) and title.strip():
            doc["title"] = title
        for field in ("role", "period", "url", "author"):
            if isinstance(source.get(field), str) and source[field].strip():
                doc[field] = source[field]
        locator = unit.get("locator") or {}
        scope_parts = []
        if locator.get("headings"):
            scope_parts.append(" / ".join(str(h) for h in locator["headings"]))
        if locator.get("lines"):
            scope_parts.append(f"lines {locator['lines'][0]}-{locator['lines'][1]}")
        if locator.get("page") is not None:
            scope_parts.append(f"p.{locator['page']}")
        if scope_parts:
            doc["scope"] = "; ".join(scope_parts)
        documents.append(doc)

    cleaned = clean_sources({"documents": documents})
    context = {
        **cleaned,
        "generation_sessions": production_sessions(production_root),
    }
    if out_path is not None:
        atomic_json(out_path, context)
    return context


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    for flag in ("candidate", "suite", "run", "source-context"):
        p.add_argument("--" + flag, type=Path, required=True)
    p.add_argument("--variant", choices=("candidate", "none"), default="candidate")
    p.add_argument("--loading", choices=("inline", "host"), default="inline",
                   help="host: the worker's host must discover and load the relocated Skill itself")
    p.add_argument("--production", type=Path, help="production root whose sessions are excluded from review")
    p.add_argument("--allow-incomplete", action="store_true",
                   help="allow diagnostic suites that do not satisfy full coverage preflight")
    p = sub.add_parser("preflight")
    p.add_argument("--candidate", type=Path, required=True)
    p.add_argument("--suite", type=Path, required=True)
    p.add_argument("--production", type=Path, help="optional production root for consumed held-out check")
    p = sub.add_parser("run")
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--worker", type=Path, required=True)
    p.add_argument("--parallel", type=int, default=2)
    p = sub.add_parser("report")
    p.add_argument("--run", type=Path, required=True)
    p = sub.add_parser("claim-batch")
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--count", type=int, default=4)
    p.add_argument("--kind", choices=("auto", "answer", "review"), default="auto")
    p = sub.add_parser("collect-dir")
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--in-dir", type=Path, required=True)
    p = sub.add_parser("scaffold-suite")
    p.add_argument("--candidate", type=Path, required=True)
    p.add_argument("--out", type=Path, default=None)
    p = sub.add_parser("build-source-context")
    p.add_argument("--production", type=Path, required=True)
    p.add_argument("--candidate", type=Path, required=True)
    p.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    try:
        if args.cmd == "prepare":
            result = prepare(args.candidate, args.suite, args.run, read_json(args.source_context), args.variant,
                             args.loading, args.production, allow_incomplete=args.allow_incomplete)
        elif args.cmd == "preflight":
            consumed = read_json(args.production / "state.json").get("consumed_held_out") if args.production else None
            result = preflight_suite(args.candidate, read_json(args.suite), consumed=consumed)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ok"] else 1
        elif args.cmd == "run":
            result = execute(args.run, read_json(args.worker), parallel=args.parallel)
        elif args.cmd == "claim-batch":
            result = claim_batch(args.run, args.out_dir, count=args.count, kind=args.kind)
        elif args.cmd == "collect-dir":
            result = collect_dir(args.run, args.in_dir)
        elif args.cmd == "scaffold-suite":
            result = scaffold_suite(args.candidate, args.out)
        elif args.cmd == "build-source-context":
            result = build_source_context(args.production, args.candidate, args.out)
        else:
            result = report(args.run)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ContractError, OSError, KeyError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
