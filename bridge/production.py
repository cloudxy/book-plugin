"""Resumable source-to-Skill DAG. Native hosts claim/collect; command workers run it.

No model is bundled or trained. Hashes bind inputs, never prove comprehension.
State and source copies are private workspace data. L3 stays on the legacy route.
Cache keys bind task inputs and the pinned stage module, not scheduler source code.
"""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as futures_wait
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import threading
import time
import uuid

from book_skill_common import ContractError, digest, load_source, read_json, slug, text
from production_common import (VERSION, WorkerTimeout, atomic_json, classify_error, decode_result, error_line, file_hash,
                               locked, parse_reset_time, run_worker, strings)
from distill_skill import KINDS, build, verify
import production_lint
import production_stages as stages

SCHEMA = "book-production/1"
PROMPTS = stages.LEGACY_PROMPTS  # frozen 0.5.0 instructions, kept for runs pinned to them
MODULES_V1 = stages.MODULES_V1
MODULES_V2 = stages.MODULES_V2
MODULES = stages.MODULES_V2
TIERS = ("L1", "L2")
# Person material keeps its provenance apart: own account, own work, others' account, later interpretation.
PERSON_ROLES = ("self-account", "work", "others-account", "later-interpretation")
DEFAULT_POLICY = {"chunk_chars": 6000, "merge_fanout": 6, "max_attempts": 2, "max_calls": 100,
                  "max_input_chars": 250000, "part_input_chars": 200000, "max_total_input_chars": 1500000,
                  "timeout_seconds": 600, "lease_seconds": 660, "max_seconds": 7200, "parallel": 2,
                  "max_repair_rounds": 2, "max_transient_retries": 6, "backoff_seconds": 30, "backoff_max_seconds": 900}
OPTIONAL_POLICY_KEYS = frozenset({"stage_timeout_seconds", "two_stage_synthesize", "two_stage_synthesize_units", "host_max_input_chars"})
STAGE_TIMEOUTS = {
    "read": 600, "merge": 1200, "audit-part": 1200,
    "synthesize-plan": 1200, "synthesize": 1800,
    "review-part": 1500, "review-target": 1500, "review-coverage": 1200, "review": 1800,
}
# Hashes of the 0.5.0 scheduler/builder sources that used to be part of every cache key.
LEGACY_CODE = {"code": "f31e790eebc277317e4857cbd38c03d424cafc7f7f6e6e0fb5d859ecb7bee4fd",
               "builder": "9b7685933644023a399a4ddb946c39a39d65b314c5b280a11e542974cacead85"}
INTERVENTIONS = {"policy", "retry", "unblock", "accept-gaps", "held-out-feedback"}


def pv(policy, key):
    return policy.get(key, DEFAULT_POLICY.get(key))


def chunks(body, limit):
    """Complete, contiguous Unicode ranges; prefer paragraph boundaries."""
    start = 0
    while start < len(body):
        end = min(start + limit, len(body))
        if end < len(body):
            boundary = body.rfind("\n", start + limit // 2, end)
            if boundary >= 0:
                end = boundary + 1
        yield start, end, body[start:end]
        start = end


def task(kind, deps=(), **extra):
    return {"kind": kind, "deps": list(deps), "status": "queued", "attempts": 0, **extra}


def check_policy(policy):
    for key, value in policy.items():
        if key == "stage_timeout_seconds":
            if not isinstance(value, dict) or any(k not in STAGE_TIMEOUTS or type(v) is not int or v <= 0 for k, v in value.items()):
                raise ContractError("stage_timeout_seconds: known stages with positive integer seconds")
        elif key == "two_stage_synthesize":
            if value is not None and type(value) is not bool:
                raise ContractError("two_stage_synthesize must be boolean or null")
        elif key in {"two_stage_synthesize_units", "host_max_input_chars"}:
            if type(value) is not int or value <= 0:
                raise ContractError(f"{key} must be a positive integer")
        elif type(value) is not int or value <= 0:
            raise ContractError("policy values must be positive integers")
    if policy["chunk_chars"] < 200 or policy["merge_fanout"] < 2 or policy["lease_seconds"] <= policy["timeout_seconds"]:
        raise ContractError("chunk >=200, fanout >=2, lease must exceed worker timeout")


def stage_timeout(policy, kind):
    explicit = policy.get("stage_timeout_seconds", {}).get(kind)
    return explicit or max(policy["timeout_seconds"], STAGE_TIMEOUTS.get(kind, policy["timeout_seconds"]))


def auto_policy(product, sources, module_set, explicit_policy=None) -> dict:
    """Derive genre- and size-aware policy defaults without ever overriding explicit fields."""
    explicit = dict(explicit_policy or {})
    policy = dict(DEFAULT_POLICY)
    is_v2 = isinstance(module_set, dict) and module_set.get("schema_version") == stages.SCHEMA_V2

    if "chunk_chars" in explicit:
        chunk_chars = explicit["chunk_chars"]
    elif is_v2:
        chunk_chars = stages.default_chunk_chars(product, sources, module_set)
    else:
        chunk_chars = DEFAULT_POLICY["chunk_chars"]
    policy["chunk_chars"] = chunk_chars

    valid_chunk = type(chunk_chars) is int and chunk_chars > 0
    total_chars = 0
    for s in sources or ():
        try:
            body = load_source(Path(s["path"]))
            total_chars += len(body)
        except (ContractError, OSError, KeyError, TypeError):
            pass
    eff_chunk = chunk_chars if valid_chunk else DEFAULT_POLICY["chunk_chars"]
    est_units = max(1, (total_chars + eff_chunk - 1) // eff_chunk)

    if valid_chunk:
        if "max_input_chars" not in explicit:
            policy["max_input_chars"] = max(DEFAULT_POLICY["max_input_chars"], chunk_chars * 3)
        if "part_input_chars" not in explicit:
            policy["part_input_chars"] = max(DEFAULT_POLICY["part_input_chars"], int(chunk_chars * 2.2))
        if chunk_chars >= 20000:
            explicit_st = explicit.get("stage_timeout_seconds")
            has_explicit_read = isinstance(explicit_st, dict) and "read" in explicit_st
            if not has_explicit_read:
                read_timeout = min(3600, max(600, 600 + (chunk_chars // 10000) * 150))
                st_map = dict(explicit_st) if isinstance(explicit_st, dict) else {}
                st_map["read"] = read_timeout
                policy["stage_timeout_seconds"] = st_map
                if "lease_seconds" not in explicit:
                    policy["lease_seconds"] = max(
                        policy["lease_seconds"],
                        read_timeout + 300,
                        max(STAGE_TIMEOUTS.values()) + 300,
                    )

    if is_v2:
        if "max_attempts" not in explicit:
            policy["max_attempts"] = 3
        fanout = explicit.get("merge_fanout", policy["merge_fanout"])
        eff_fanout = fanout if (type(fanout) is int and fanout >= 2) else DEFAULT_POLICY["merge_fanout"]
        est_merges = 0
        level = est_units
        while level > eff_fanout:
            nodes = (level + eff_fanout - 1) // eff_fanout
            est_merges += nodes
            level = nodes
        est_audits = max(1, (min(est_units, max(10, (est_units + 9) // 10)) + 4) // 5)
        est_reviews = max(2, (est_units + 19) // 20 + 2)
        if "max_calls" not in explicit:
            policy["max_calls"] = max(
                DEFAULT_POLICY["max_calls"],
                int((est_units + est_merges + est_audits + est_reviews + 10) * 2.2),
            )
        if "max_total_input_chars" not in explicit:
            policy["max_total_input_chars"] = max(
                DEFAULT_POLICY["max_total_input_chars"],
                int(total_chars * 8 + est_units * 12000),
            )
        if "max_seconds" not in explicit:
            policy["max_seconds"] = max(
                DEFAULT_POLICY["max_seconds"],
                int(est_units * 180 + 7200),
            )

    for key, value in explicit.items():
        if key == "stage_timeout_seconds" and isinstance(value, dict) and isinstance(policy.get("stage_timeout_seconds"), dict):
            merged_st = dict(policy["stage_timeout_seconds"])
            merged_st.update(value)
            policy["stage_timeout_seconds"] = merged_st
        else:
            policy[key] = value

    if "lease_seconds" not in explicit and type(policy.get("timeout_seconds")) is int:
        if policy["lease_seconds"] <= policy["timeout_seconds"]:
            policy["lease_seconds"] = policy["timeout_seconds"] + 60
    return policy


def init(root, sources, product, policy=None, prompts=None, target_tier="L2", host="unspecified"):
    root = Path(root).resolve()
    if (root / "state.json").exists():
        raise ContractError("production already exists; use sync/resume")
    slug(product.get("id"))
    for key in ("title", "period", "purpose"):
        text(product.get(key), key)
    for key in ("edition", "translator"):
        if key in product:
            text(product[key], key)
    if product.get("object") not in {"book", "person"}:
        raise ContractError("object must be book/person")
    if not set(strings(product.get("profiles"), "profiles")) <= set(KINDS):
        raise ContractError("unknown content profile")
    if not set(product.get("genres", [])) <= set(stages.GENRES):
        raise ContractError("unknown genre template")
    if target_tier == "L3":
        raise ContractError("L3 formal acceptance stays on the legacy author/whole-book route")
    if target_tier not in TIERS:
        raise ContractError("target tier must be L1 or L2")
    prompts_path = Path(prompts or MODULES).resolve()
    module_set = stages.load(prompts_path)
    defaults = auto_policy(product, sources or [], module_set, policy)
    check_policy(defaults)
    if not sources:
        raise ContractError("actual sources required; research/download first")
    state = {"schema_version": SCHEMA, "workflow_version": VERSION, "fingerprint_scheme": 2, "intake": 2,
             "target_tier": target_tier, "host": host, "product": product,
             "prompts": str(prompts_path),
             "policy": defaults, "sources": [], "units": {}, "tasks": {}, "created_at": time.time(),
             "usage": {"calls": 0, "input_chars": 0, "elapsed_seconds": 0, "active_seconds": 0}, "events": []}
    for i, source in enumerate(sources, 1):
        path = Path(source["path"]).resolve()
        for field in ("role", "period"):
            text(source.get(field), f"source.{field}")
        if product["object"] == "person" and source["role"] not in PERSON_ROLES:
            raise ContractError(f"person sources need a role in {PERSON_ROLES}")
        for field in ("url", "access", "retrieved_at"):
            if field in source:
                text(source[field], f"source.{field}")
        if not set(source.get("genres", [])) <= set(stages.GENRES):
            raise ContractError("unknown source genre template")
        strings(source.get("declared_issues", []), "declared_issues", allow_empty=True)
        state["sources"].append({**source, "id": f"s{i:03}", "path": str(path)})
    with locked(root):
        _plan(root, state)
        state["events"].append({"type": "command", "name": "init", "time": time.time()})
        save(root, state)
    return state


def _leaf_merge_deps(tasks_map, deps, seen=None):
    seen = set() if seen is None else seen
    leaves = []
    for dep in deps:
        if dep in seen:
            continue
        seen.add(dep)
        t = tasks_map.get(dep)
        if t and dep.startswith("merge-pre-"):
            leaves.extend(_leaf_merge_deps(tasks_map, t["deps"], seen))
        else:
            leaves.append(dep)
    return leaves


def _plan(root, state):
    old = state["tasks"]
    tasks, units = {}, {}
    intake = state.get("intake") == 2
    chunker = stages.smart_chunks if stages.is_v2_modules(state) else chunks
    for source in state["sources"]:
        path = Path(source["path"])
        body = load_source(path)
        if not body.strip():
            raise ContractError("empty source")
        source["raw_sha256"] = file_hash(path)
        source["text_sha256"] = digest(body.encode())
        source["snapshot"] = f"sources/{source['id']}-{source['text_sha256']}.txt"
        snap = root / source["snapshot"]
        snap.parent.mkdir(parents=True, exist_ok=True)
        if not snap.exists():
            snap.write_text(body, encoding="utf-8")
        start, end = stages.body_range(body, source.get("body"))
        if intake:
            source["excluded"] = ([[0, start, "declared outside body"]] if start else []) + ([[end, len(body), "declared outside body"]] if end < len(body) else [])
            source["issues"] = source.get("declared_issues", []) + stages.source_issues(body[start:end])
        index = stages.position_index(body)
        for i, (a, b, value) in enumerate(chunker(body[start:end], state["policy"]["chunk_chars"]), 1):
            uid = f"{source['id']}-u{i:04}"
            units[uid] = {"source": source["id"], "start": start + a, "end": start + b, "sha256": digest(value.encode()),
                          "locator": stages.locate(body, index, start + a, start + b)}
            tasks[uid] = task("read", unit=uid)
    reads = list(tasks)
    level = list(reads)
    depth = 0
    while len(level) > state["policy"]["merge_fanout"]:
        next_level = []
        for i in range(0, len(level), state["policy"]["merge_fanout"]):
            mid = f"merge-{depth}-{i}"
            tasks[mid] = task("merge", level[i:i + state["policy"]["merge_fanout"]])
            next_level.append(mid)
        level = next_level
        depth += 1
    feature = stages.features(state)
    gate = list(level)
    if feature.get("audit"):
        tasks["audit"] = task("audit", reads, mode="python")
        gate.append("audit")
    if feature.get("ledger"):
        tasks["ledger"] = task("ledger", gate, mode="python")
    if state.get("target_tier", "L2") == "L2":
        if stages.use_two_stage_synthesis({**state, "units": units}):
            tasks["synthesize-plan"] = task("synthesize-plan", gate)
            tasks["synthesize"] = task("synthesize", ["synthesize-plan"] + gate)
        else:
            tasks["synthesize"] = task("synthesize", gate)
        tasks["review"] = task("review", ["synthesize"])
        tasks["build"] = task("build", ["synthesize", "review"], mode="python")
    reused = 0
    for tid, current in tasks.items():
        previous = old.get(tid)
        if previous and previous["deps"] == current["deps"]:
            tasks[tid] = previous
            reused += previous["status"] == "done"
    # Budget layout parts (parts, audit-expand, two-track review, merge-pre-*) survive a re-plan while inputs exist.
    dynamic_markers = ("-part-", "-expand-", "-target-", "-coverage-", "merge-pre-")
    while True:
        added = False
        for tid, prev in old.items():
            if tid not in tasks and any(m in tid for m in dynamic_markers) and set(prev["deps"]) <= set(tasks):
                tasks[tid] = prev
                added = True
        for tid, current in list(tasks.items()):
            prev = old.get(tid)
            if (prev and prev is not current and current["kind"] == "merge"
                    and any(d.startswith("merge-pre-") for d in prev["deps"])
                    and set(prev["deps"]) <= set(tasks)
                    and sorted(_leaf_merge_deps(tasks, prev["deps"])) == sorted(current["deps"])):
                tasks[tid] = prev
                reused += prev["status"] == "done"
                added = True
        if not added:
            break
    referenced = {d for t in tasks.values() for d in t["deps"]}
    while True:
        orphans = [tid for tid in tasks if tid.startswith("merge-pre-") and tid not in referenced]
        if not orphans:
            break
        for tid in orphans:
            del tasks[tid]
        referenced = {d for t in tasks.values() for d in t["deps"]}
    for name in ("review", "audit"):
        prev = old.get(name)
        if name in tasks and prev and prev.get("mode") == "python" and set(prev["deps"]) <= set(tasks):
            tasks[name] = prev
    state["units"], state["tasks"] = units, tasks
    state["source_snapshot_hash"] = digest(state["sources"])
    refresh(root, state)
    return reused


def legacy_fingerprint(root, state, tid):
    """The 0.5.0 cache key, used only to verify old done work before re-keying it."""
    t = state["tasks"][tid]
    prompts = stages.load(state.get("prompts", PROMPTS))
    inputs = {"kind": t["kind"], "product": state["product"], "deps": {d: state["tasks"][d].get("output_hash") for d in t["deps"]},
              "prompt": prompts.get(t["kind"]), "feedback": t.get("feedback"), "workflow": "0.5.0", **LEGACY_CODE}
    if t["kind"] == "read":
        unit = state["units"][tid]
        source = next(s for s in state["sources"] if s["id"] == unit["source"])
        inputs["unit"] = {k: unit[k] for k in ("source", "start", "end", "sha256")}
        inputs["source"] = {k: source[k] for k in ("id", "role", "period")}
    else:
        inputs["source_snapshot_hash"] = state["source_snapshot_hash"]
    return digest(inputs)


def migrate(root, state):
    if state.get("fingerprint_scheme") == 2:
        return state
    kept = dropped = 0
    for tid in stages_order(state["tasks"]):
        t = state["tasks"][tid]
        if not t.get("input_hash"):
            continue
        try:
            verified = t["input_hash"] == legacy_fingerprint(root, state, tid)
        except (ContractError, OSError, KeyError):
            verified = False
        if verified:
            t["input_hash"] = fingerprint(root, state, tid)
            kept += 1
        else:
            dropped += 1
    state["fingerprint_scheme"] = 2
    state.setdefault("target_tier", "L2")
    state.setdefault("events", []).append({"type": "migration", "from": "0.5.0 cache keys", "verified": kept,
                                           "unverified": dropped, "time": time.time()})
    return state


def stages_order(tasks):
    return dependency_order(tasks)


def read_state(root):
    state = read_json(Path(root) / "state.json")
    if state.get("schema_version") != SCHEMA:
        raise ContractError("unsupported production schema")
    return migrate(root, state)


def save(root, state):
    state["updated_at"] = time.time()
    atomic_json(Path(root) / "state.json", state)
    states = {key: sum(t["status"] == key for t in state["tasks"].values()) for key in ("queued", "running", "done", "failed", "stale", "blocked")}
    # The projection lives inside pipeline; never overwrite legacy PIPELINE_STATE.md.
    body = f"# Production state\n\n{state['product']['title']} — 目标档 {state.get('target_tier', 'L2')} — {states}\n\n"
    body += "已构建不等于已实测或已交付。实际状态见 state.json；原正式任务状态保持独立。\n"
    (Path(root) / "STATUS.md").write_text(body, encoding="utf-8")


def source_text(root, state, uid):
    return stages.source_text(root, state, uid)


def fingerprint(root, state, tid):
    t = state["tasks"][tid]
    module = stages.stage_module(state, t["kind"])
    inputs = {"scheme": 2, "kind": t["kind"], "product": state["product"], "target_tier": state.get("target_tier", "L2"),
              "deps": {d: state["tasks"][d].get("output_hash") for d in t["deps"]},
              "module": digest(module), "feedback": t.get("feedback")}
    for key in ("items", "assigned", "mode", "accepted_gaps"):
        if t.get(key) is not None:
            inputs[key] = t[key]
    for key in ("primary_items", "synth_hash", "item_hashes"):
        if t.get(key) is not None:
            inputs[key] = t[key]
    source = None
    if t["kind"] == "read":
        unit = state["units"][tid]
        source = next(s for s in state["sources"] if s["id"] == unit["source"])
        inputs["unit"] = {k: unit[k] for k in ("source", "start", "end", "sha256")}
        inputs["source"] = {k: source[k] for k in ("id", "role", "period", "genres") if k in source}
    else:
        inputs["source_snapshot_hash"] = state["source_snapshot_hash"]
    if "legacy_instruction" not in module and module.get("instruction"):
        inputs["templates"] = digest(stages.templates(state, source))
    if t["kind"] == "audit-part":
        inputs["sample_seed"] = state["source_snapshot_hash"]
    return digest(inputs)


def dependency_order(tasks):
    visited, active, result = set(), set(), []
    def visit(tid):
        if tid in active or tid not in tasks:
            raise ContractError("cyclic or missing task dependency")
        if tid in visited:
            return
        active.add(tid)
        for dep in tasks[tid]["deps"]:
            visit(dep)
        active.remove(tid)
        visited.add(tid)
        result.append(tid)
    for tid in tasks:
        visit(tid)
    return result


def refresh(root, state, keep=None):
    before = {k: v.get("key") for k, v in state.get("layout", {}).items()}
    try:
        stages.layout(root, state)
    except (ContractError, OSError, KeyError) as exc:
        state["layout_error"] = str(exc)
    else:
        state.pop("layout_error", None)
    for name, record in state.get("layout", {}).items():
        if record.get("key") != before.get(name):
            state["events"].append({"type": "layout", "stage": name, "mode": record.get("mode", "parts"),
                                    "parts": len(record.get("parts", [])), "time": time.time()})
    for tid in dependency_order(state["tasks"]):
        t = state["tasks"][tid]
        stale = t.get("input_hash") and t["input_hash"] != fingerprint(root, state, tid)
        if t["status"] == "done":
            path = Path(root) / t["output"]
            stale = stale or not path.exists() or file_hash(path) != t.get("output_hash")
            if t["kind"] == "build" and not stale:
                try:
                    verify(Path(root) / read_json(path)["result"]["package"])
                except (ContractError, OSError):
                    stale = True
        if any(state["tasks"][d]["status"] != "done" for d in t["deps"]):
            stale = stale or t["status"] in {"done", "running"}
        if stale:
            if t["status"] in {"done", "running"}:
                t["cause"] = "input-changed"
            t["status"] = "stale"
            for key in ("output_hash", "lease", "input_hash", "blocked", "not_before", "transient"):
                t.pop(key, None)
            t["attempts"] = 0  # new input version gets a new bounded attempt budget
        if t["status"] == "running" and t["lease"]["until"] < time.time() and t["lease"]["token"] != keep:
            t["status"] = "failed"
            t["error"] = "lease expired; attempt retained"
            t["error_class"] = "transient"
            t["transient"] = t.get("transient", 0) + 1
            t["cause"] = "retry-after-transient"
            t.pop("lease", None)


def check_sources(state):
    if any(file_hash(s["path"]) != s["raw_sha256"] for s in state["sources"]):
        raise ContractError("source changed; run sync to invalidate affected work")


def packet(root, state, tid):
    return stages.packet(root, state, tid)


def eligible(state, t, now):
    policy = state["policy"]
    if t["status"] not in {"queued", "stale", "failed"} or t.get("blocked"):
        return False
    if t.get("not_before", 0) > now:
        return False
    if t["attempts"] - t.get("transient", 0) >= policy["max_attempts"] or t.get("transient", 0) >= pv(policy, "max_transient_retries"):
        return False
    return all(state["tasks"][d]["status"] == "done" for d in t["deps"])


def python_task(t):
    return t["kind"] in {"build", "audit", "ledger"} or t.get("mode") == "python"


def _lease(state, t, owner, kind):
    now = time.time()
    timeout = stage_timeout(state["policy"], kind)
    return {"owner": owner, "token": uuid.uuid4().hex, "until": now + max(state["policy"]["lease_seconds"], timeout + 300),
            "started_at": now}


def _run_python(root, state, tid, owner):
    t = state["tasks"][tid]
    t["lease"] = _lease(state, t, owner, t["kind"])
    token = t["lease"]["token"]
    t.update(status="running", input_hash=fingerprint(root, state, tid))
    t["attempts"] += 1
    rel = f"attempts/{tid}/{token}/request.json"
    atomic_json(root / rel, {"task_id": tid, "stage": t["kind"], "deps": t["deps"], "input_hash": t["input_hash"], "executor": "python"})
    t["request"] = rel
    result, error = {}, None
    try:
        if t["kind"] == "build":
            result = build(root, state)
        elif t["kind"] == "audit":
            result = stages.aggregate_audit(root, state)
        elif t["kind"] == "ledger":
            result = stages.write_ledger(root, state)
        else:
            result = stages.aggregate_review(root, state)
    except (ContractError, OSError, KeyError) as exc:
        error = str(exc)
    return _complete(root, state, tid, token, result, {"session_id": f"python-{token}", "host": "python", "model": "none"}, error)


def run_python_tasks(root, state, owner):
    progressed = True
    while progressed:
        progressed = False
        now = time.time()
        for tid in dependency_order(state["tasks"]):
            t = state["tasks"][tid]
            if python_task(t) and eligible(state, t, now):
                _run_python(root, state, tid, owner)
                refresh(root, state)
                progressed = True
                break


def claim(root, owner, wanted=None):
    root = Path(root).resolve()
    with locked(root):
        state = read_state(root)
        check_sources(state)
        refresh(root, state)
        run_python_tasks(root, state, owner)
        now = time.time()
        cooldown = state.get("cooldown_until")
        if cooldown is not None:
            if cooldown > now:
                save(root, state)
                return None
            state.pop("cooldown_until", None)
            if (state.get("stop_reason") or "").startswith("quota limit reached"):
                state.pop("stop_reason", None)
        policy, usage = state["policy"], state["usage"]
        if sum(t["status"] == "running" for t in state["tasks"].values()) >= policy["parallel"]:
            save(root, state)
            return None
        for tid, t in state["tasks"].items():
            if wanted and wanted != tid:
                continue
            if python_task(t) or not eligible(state, t, now):
                continue
            p = packet(root, state, tid)
            size = len(json.dumps(p, ensure_ascii=False))
            ceiling = min(policy["max_input_chars"], state.get("host_limits", {}).get("max_input_chars") or policy.get("host_max_input_chars") or policy["max_input_chars"])
            if size > ceiling:
                t["blocked"] = {"class": "structural", "reason": f"packet {size} chars exceeds input ceiling {ceiling}; "
                                "reduce chunk_chars/merge_fanout or raise max_input_chars explicitly", "size": size}
                t["status"] = "blocked"
                state["events"].append({"type": "blocked", "task_id": tid, **t["blocked"], "time": now})
                continue
            active_secs = usage.get("active_seconds", usage["elapsed_seconds"])
            if usage["calls"] >= policy["max_calls"] or usage["input_chars"] + size > policy["max_total_input_chars"] or active_secs >= policy["max_seconds"]:
                state["stop_reason"] = "budget/context limit reached; checkpoint preserved"
                save(root, state)
                return None
            t["lease"] = _lease(state, t, owner, t["kind"])
            token = t["lease"]["token"]
            t.update(status="running", input_hash=fingerprint(root, state, tid), packet_chars=size)
            t["attempts"] += 1
            p.update(claim_token=token, input_hash=t["input_hash"], attempt=t["attempts"])
            rel = f"attempts/{tid}/{token}/request.json"
            atomic_json(root / rel, p, compact=stages.is_v2_modules(state))
            t["request"] = rel
            usage["calls"] += 1
            usage["input_chars"] += size
            state.pop("stop_reason", None)
            save(root, state)
            return p
        save(root, state)
        return None


def release(root, owner=None, task_id=None):
    """Gracefully release running leases and roll back the uncommitted attempt/usage counts."""
    root = Path(root).resolve()
    released_ids = []
    with locked(root):
        state = read_state(root)
        usage = state["usage"]
        now = time.time()
        for tid, t in state["tasks"].items():
            if t["status"] != "running":
                continue
            lease = t.get("lease") or {}
            if owner is not None and lease.get("owner") != owner:
                continue
            if task_id is not None and tid != task_id:
                continue
            was_retry = bool(t.get("output") or t.get("feedback") or t.get("attempts", 0) > 1)
            t["status"] = "stale" if was_retry else "queued"
            t["attempts"] = max(0, t.get("attempts", 1) - 1)
            size = t.pop("packet_chars", 0)
            if not python_task(t):
                usage["calls"] = max(0, usage.get("calls", 0) - 1)
                usage["input_chars"] = max(0, usage.get("input_chars", 0) - size)
            t.pop("lease", None)
            t.pop("input_hash", None)
            released_ids.append(tid)
        if released_ids:
            state["events"].append({"type": "release", "owner": owner, "tasks": released_ids, "time": now})
            save(root, state)
    return {"released": released_ids, "count": len(released_ids)}


def prune_requests(root) -> dict:
    """Replace superseded non-winning attempt request.json files with lightweight metadata stubs."""
    root = Path(root).resolve()
    with locked(root):
        state = read_state(root)
        keep_dirs = set()
        for tid, t in state["tasks"].items():
            if t.get("request"):
                keep_dirs.add((root / t["request"]).resolve().parent)
            if t.get("output"):
                keep_dirs.add((root / t["output"]).resolve().parent)
            if t.get("status") == "running" and t.get("lease", {}).get("token"):
                keep_dirs.add((root / "attempts" / tid / t["lease"]["token"]).resolve())
        pruned = kept = bytes_saved = 0
        attempts_dir = root / "attempts"
        if attempts_dir.is_dir():
            for req_path in sorted(attempts_dir.glob("*/*/request.json")):
                resolved = req_path.resolve()
                if resolved.parent in keep_dirs:
                    kept += 1
                    continue
                before_size = req_path.stat().st_size
                try:
                    data = read_json(req_path)
                except ContractError:
                    data = {}
                if isinstance(data, dict) and data.get("pruned") is True:
                    kept += 1
                    continue
                stub = {
                    "pruned": True,
                    "task_id": data.get("task_id") if isinstance(data, dict) else req_path.parent.parent.name,
                    "stage": data.get("stage") if isinstance(data, dict) else None,
                    "input_hash": data.get("input_hash") if isinstance(data, dict) else None,
                    "attempt": data.get("attempt") if isinstance(data, dict) else None,
                }
                atomic_json(req_path, stub, compact=True)
                after_size = req_path.stat().st_size
                bytes_saved += max(0, before_size - after_size)
                pruned += 1
        return {"pruned": pruned, "kept": kept, "bytes_saved": bytes_saved}


def validate_result(state, tid, result, executor, root):
    stages.validate_result(root, state, tid, result, executor)


def _backoff(state, t, now):
    policy = state["policy"]
    t["not_before"] = now + min(pv(policy, "backoff_max_seconds"), pv(policy, "backoff_seconds") * 2 ** max(0, t.get("transient", 1) - 1))


def _quota_reset_time(raw: str, now: float) -> float | None:
    reset_at = parse_reset_time(raw, now=now)
    if reset_at is not None:
        return reset_at
    # Handle host messages such as "Try again at 2099-01-01 12:00 UTC"
    normalized = re.sub(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*UTC\b", r"\1Z", raw, flags=re.I)
    if normalized != raw:
        return parse_reset_time(normalized, now=now)
    return None


def _run_lint_gate(root, state, tid, t, result):
    kind = t["kind"]
    if kind == "read":
        src, _ = stages.source_meta(state, tid)
        genres = stages.genres_for(state, src) if hasattr(stages, "genres_for") else list(stages.templates(state, src).get("genres", {}))
        return production_lint.lint_stage(
            "read",
            result,
            source_text=source_text(root, state, tid),
            unit_meta=state["units"].get(tid),
            genres=genres,
        )
    if kind == "merge":
        return production_lint.lint_stage(
            "merge",
            result,
            child_inputs={d: stages.output_of(root, state, d) for d in t["deps"] if state["tasks"].get(d, {}).get("output")},
        )
    if kind == "synthesize":
        return production_lint.lint_stage(
            "synthesize",
            result,
            state=state,
            source_loader=lambda uid: source_text(root, state, uid),
            read_results={
                uid: stages.output_of(root, state, uid)
                for uid in state["units"]
                if state["tasks"].get(uid, {}).get("status") == "done" and state["tasks"][uid].get("output")
            },
        )
    return {"ok": True, "errors": [], "warnings": []}


def _complete(root, state, tid, token, result, executor, error=None, usage=None, detail=""):
    t = state["tasks"][tid]
    now = time.time()
    is_py = python_task(t)
    orig_input_hash = t["input_hash"]
    lint_report = None
    if not error and not is_py:
        try:
            validate_result(state, tid, result, executor, root)
        except (ContractError, TypeError, KeyError, AttributeError) as exc:
            error = str(exc)
            detail = "contract"
    if not error and not is_py and stages.features(state).get("lint_gate") and t["kind"] in {"read", "merge", "synthesize"}:
        lint_report = _run_lint_gate(root, state, tid, t, result)
        if not lint_report["ok"]:
            error = production_lint.format_lint_feedback(lint_report)
            detail = "lint"
            t["feedback"] = {"origin": "lint", "problem": error, "errors": lint_report["errors"]}
            # Bind the new feedback hash so refresh() preserves status="failed" and bounded attempts until upstream deps change.
            t["input_hash"] = fingerprint(root, state, tid)
    raw_elapsed = max(0.0, now - t["lease"]["started_at"])
    cap = stage_timeout(state["policy"], t["kind"]) + 60
    active_elapsed = min(raw_elapsed, cap)
    rel = str(Path(t["request"]).with_name("result.json"))
    envelope = {"task_id": tid, "input_hash": orig_input_hash, "executor": executor, "result": result,
                "error": error, "elapsed_seconds": raw_elapsed, "usage": usage or {"tokens": None, "cost": None}}
    if lint_report and lint_report["ok"] and lint_report.get("warnings"):
        envelope["lint_warnings"] = lint_report["warnings"]
    atomic_json(root / rel, envelope)
    semantic_fail = t["kind"] in {"review", "audit"} and not error and result.get("verdict") == "fail"
    t.update(status="failed" if error or semantic_fail else "done", output=rel, output_hash=file_hash(root / rel))
    t.pop("lease")
    failure = None
    if error:
        if detail == "lint":
            failure = "lint"
        elif detail == "contract" or is_py:
            failure = "contract"
        elif detail == "timeout":
            failure = "timeout"
        else:
            failure = classify_error(error, detail)
        t["error"], t["error_class"] = error, failure
        t["cause"] = f"retry-after-{failure}"
        if failure == "quota":
            t["attempts"] = max(0, t["attempts"] - 1)
            combined = f"{error}\n{detail}"
            reset_at = _quota_reset_time(combined, now)
            if reset_at is not None:
                state["cooldown_until"] = reset_at
            state["stop_reason"] = f"quota limit reached: {error_line(combined)}"
        elif failure == "transient":
            t["transient"] = t.get("transient", 0) + 1
            _backoff(state, t, now)
        elif failure == "structural":
            _structural(state, tid, t, now)
    else:
        for key in ("error", "error_class"):
            t.pop(key, None)
    if not is_py:
        prev_active = state["usage"].get("active_seconds", state["usage"]["elapsed_seconds"])
        state["usage"]["elapsed_seconds"] += raw_elapsed
        state["usage"]["active_seconds"] = prev_active + active_elapsed
    state["events"].append({"type": "attempt", "task_id": tid, "kind": t["kind"], "status": t["status"],
                            "class": failure or ("semantic" if semantic_fail else None),
                            "cause": t.get("cause", "initial"), "attempt": t["attempts"], "elapsed_seconds": round(raw_elapsed, 3),
                            "host": executor.get("host"), "input_hash": orig_input_hash, "output": rel, "time": now})
    if semantic_fail:
        _semantic_failure(state, tid, t, result, now)
    return envelope


def _structural(state, tid, t, now):
    """Host rejected the input as too large: lower the learned ceiling so budget layout reshards."""
    can_reshard = (
        t["kind"] in {"review", "review-part", "review-target", "review-coverage", "audit-part"}
        or (t["kind"] == "merge" and stages.is_v2_modules(state) and len(t.get("deps", [])) > 2)
    )
    if can_reshard and t.get("packet_chars"):
        limits = state.setdefault("host_limits", {})
        limits["max_input_chars"] = min(limits.get("max_input_chars") or t["packet_chars"], t["packet_chars"] - 1)
        t["transient"] = t.get("transient", 0) + 1  # the unchanged input is not retried; layout replaces it
        state["events"].append({"type": "repair", "origin": "orchestration", "task_id": tid, "automatic": True,
                                "action": f"host input ceiling lowered to {limits['max_input_chars']}; {t['kind']} work resharded",
                                "time": now})
    else:
        t["blocked"] = {"class": "structural", "reason": "host rejected input size; reduce chunk_chars or merge_fanout explicitly"}
        t["status"] = "blocked"
        state["events"].append({"type": "blocked", "task_id": tid, **t["blocked"], "time": now})


def _semantic_failure(state, tid, t, result, now):
    origin = "review" if t["kind"] == "review" else "audit"
    if stages.repair_rounds(state, origin) >= pv(state["policy"], "max_repair_rounds"):
        if origin == "review":
            gaps = sorted(k for k, v in result.get("decisions", {}).items() if v.get("verdict") != "pass")
            for issue in result.get("blocking_issues", []):
                if issue not in gaps:
                    gaps.append(issue)
            if not gaps:
                gaps = list(result.get("issues", []))
        else:
            gaps = result.get("failed_units") or sorted(k for k, v in result.get("decisions", {}).items() if v.get("verdict") != "pass")
        t["blocked"] = {"class": "repair-budget", "reason": f"{origin} still failing after {stages.repair_rounds(state, origin)} repair rounds; "
                        "gaps isolated, not reported as complete", "gaps": gaps}
        t["status"] = "blocked"
        state["events"].append({"type": "blocked", "task_id": tid, **t["blocked"], "time": now})
        return
    routes = (stages.route_review_failure if origin == "review" else stages.route_audit_failure)(state, result, now)
    if origin == "review":
        state["tasks"]["synthesize"]["cause"] = "repair"
    for route in routes:
        for target in route.get("targets", []):
            if target in state["tasks"] and route["stage"] in {"read", "merge"}:
                state["tasks"][target]["cause"] = "repair"
    t["attempts"] = 0
    state["events"].append({"type": "repair", "origin": origin, "round": stages.repair_rounds(state, origin), "automatic": True,
                            "routes": routes, "time": now})


def collect(root, tid, token, result, executor, error=None, usage=None, detail=""):
    root = Path(root).resolve()
    with locked(root):
        state = read_state(root)
        check_sources(state)
        refresh(root, state, keep=token)
        t = state["tasks"].get(tid)
        if not t or t["status"] != "running" or t["lease"]["token"] != token:
            raise ContractError("stale/foreign lease; result cannot overwrite newer work")
        envelope = _complete(root, state, tid, token, result, executor, error, usage, detail)
        refresh(root, state)
        run_python_tasks(root, state, "collect")
        save(root, state)
        return envelope


def intervention(state, kind, reason, actor, **extra):
    state["events"].append({"type": "intervention", "kind": kind, "reason": text(reason, "reason"),
                            "actor": actor or "operator", **extra, "time": time.time()})


def blocked(state):
    return [{"task_id": tid, **t["blocked"]} for tid, t in state["tasks"].items() if t.get("blocked")]


def lifecycle(root, state):
    tasks = state["tasks"]
    tier = state.get("target_tier", "L2")
    done = lambda tid: tid in tasks and tasks[tid]["status"] == "done"
    stage = "queued"
    if any(t["kind"] in {"read", "synthesize-plan"} and t["status"] in {"done", "running"} for t in tasks.values()):
        stage = "reading"
    if tier == "L1":
        if done("ledger"):
            stage = "material-ready"
    elif done("build"):
        bid = read_json(Path(root) / tasks["build"]["output"])["result"]["build_id"]
        evals = [e for e in state.get("evaluations", []) if e["build_id"] == bid]
        stage = ("delivered" if any(d["build_id"] == bid for d in state.get("deliveries", []))
                 else "tested" if any(e["status"] == "passed" for e in evals)
                 else "test-failed" if evals and evals[-1]["status"] == "failed" else "built")
    elif done("review"):
        stage = "reviewed"
    elif done("synthesize"):
        stage = "reconstructed"
    policy = state["policy"]
    exhausted = [tid for tid, t in tasks.items() if t["status"] == "failed" and not t.get("blocked") and
                 (t["attempts"] - t.get("transient", 0) >= policy["max_attempts"] or t.get("transient", 0) >= pv(policy, "max_transient_retries"))]
    return {"stage": stage, "target_tier": tier, "blocked": blocked(state), "failed": exhausted,
            "stale": [tid for tid, t in tasks.items() if t["status"] == "stale"],
            "note": "built 不等于 tested；L1 材料不等于 Skill delivered"}


def forecast(root, state):
    policy, usage, tasks = state["policy"], state["usage"], state["tasks"]
    remaining = [tid for tid, t in tasks.items() if t["status"] != "done" and not python_task(t)]
    reads = sum(state["units"][tid]["end"] - state["units"][tid]["start"] + 3000 for tid in remaining if tasks[tid]["kind"] == "read")
    done_sizes = {}
    for t in tasks.values():
        if t.get("packet_chars"):
            done_sizes.setdefault(t["kind"], []).append(t["packet_chars"])
    others = sum(sum(done_sizes[tasks[tid]["kind"]]) / len(done_sizes[tasks[tid]["kind"]])
                 for tid in remaining if tasks[tid]["kind"] != "read" and done_sizes.get(tasks[tid]["kind"]))
    unknown = [tid for tid in remaining if tasks[tid]["kind"] != "read" and not done_sizes.get(tasks[tid]["kind"])]
    shortfall = []
    if len(remaining) > policy["max_calls"] - usage["calls"]:
        shortfall.append(f"max_calls: at least {len(remaining)} semantic calls remain, {policy['max_calls'] - usage['calls']} left")
    if reads + others > policy["max_total_input_chars"] - usage["input_chars"]:
        shortfall.append(f"max_total_input_chars: estimate {int(reads + others)} remaining, {policy['max_total_input_chars'] - usage['input_chars']} left")
    return {"remaining_semantic_tasks": len(remaining), "estimated_input_chars": int(reads + others),
            "unestimated_tasks": unknown[:10], "shortfall": shortfall,
            "note": "字符估计不是 token/费用；重试、返修与分批复核另增调用"}


def status(root):
    root = Path(root).resolve()
    with locked(root):
        state = read_state(root)
        try:
            check_sources(state)
        except (ContractError, OSError):
            return {"status": "stale-source", "next": "sync", "product": state["product"]}
        refresh(root, state)
        save(root, state)
        now = time.time()
        ready = [tid for tid, t in state["tasks"].items() if not python_task(t) and eligible(state, t, now)]
        waiting = sorted((t["not_before"], tid) for tid, t in state["tasks"].items() if t.get("not_before", 0) > now)
        life = lifecycle(root, state)
        label = {"built": "built-pending-runtime", "test-failed": "built-pending-runtime", "tested": "tested-trial",
                 "delivered": "delivered", "material-ready": "material-ready"}.get(life["stage"], "pending")
        if label == "pending" and life["blocked"] and not ready and not waiting:
            label = "blocked"
        result = {"status": label, "lifecycle": life, "product": state["product"], "ready": ready,
                  "backoff": [{"task_id": tid, "not_before": at} for at, tid in waiting], "usage": state["usage"],
                  "stop_reason": state.get("stop_reason"), "forecast": forecast(root, state),
                  "layout": {k: {x: v[x] for x in ("mode", "parts", "part_limit", "packet_chars") if x in v} for k, v in state.get("layout", {}).items()},
                  "tasks": {tid: {k: t[k] for k in ("kind", "status", "attempts")} for tid, t in state["tasks"].items()}}
        if state.get("cooldown_until") is not None:
            result["cooldown_until"] = state["cooldown_until"]
        if "build" in state["tasks"] and state["tasks"]["build"]["status"] == "done":
            result.update(read_json(root / state["tasks"]["build"]["output"])["result"])
        if state.get("layout_error"):
            result["layout_error"] = state["layout_error"]
        return result


def sync(root):
    with locked(root):
        state = read_state(root)
        before = sum(t["status"] == "done" for t in state["tasks"].values())
        reused = _plan(Path(root), state)
        after = sum(t["status"] == "done" for t in state["tasks"].values())
        state["events"].append({"type": "cache", "trigger": "sync", "reused": after, "invalidated": max(0, before - after),
                                "kept_at_plan": reused, "time": time.time()})
        save(root, state)
    return status(root)


def retry(root, tid, feedback, actor=None):
    with locked(root):
        state = read_state(root)
        if tid not in state["tasks"]:
            raise ContractError("unknown task")
        t = state["tasks"][tid]
        if t["status"] == "running":
            raise ContractError("task still leased; wait for expiry or worker completion")
        attempts = t["attempts"]
        if attempts - t.get("transient", 0) >= state["policy"]["max_attempts"]:
            raise ContractError("attempt budget exhausted; revise policy explicitly before more work")
        t["feedback"] = text(feedback, "feedback")
        t["status"] = "stale"
        t["cause"] = "manual-retry"
        for key in ("output_hash", "blocked", "not_before"):
            t.pop(key, None)
        refresh(root, state)
        t["attempts"] = attempts
        intervention(state, "retry", feedback, actor, task_id=tid)
        save(root, state)


def policy_set(root, changes, reason, actor=None):
    """Explicit, recorded policy change; consumed budget is never reset."""
    with locked(root):
        state = read_state(root)
        policy = dict(state["policy"])
        diff = {}
        for key, value in changes.items():
            if key not in DEFAULT_POLICY and key not in OPTIONAL_POLICY_KEYS:
                raise ContractError(f"unknown policy field: {key}")
            if key in {"chunk_chars", "merge_fanout"}:
                raise ContractError("chunking changes the reading plan; start a new production root")
            diff[key] = [policy.get(key), value]
            policy[key] = value
        check_policy({**DEFAULT_POLICY, **policy})
        state["policy"] = policy
        for t in state["tasks"].values():
            if t.get("blocked", {}).get("class") in {"structural", "repair-budget"}:
                t.pop("blocked")
                t["status"] = "failed" if t.get("output") else "queued"
        if "max_repair_rounds" in changes:
            for t in state["tasks"].values():
                if t["kind"] in {"review", "audit"} and t["status"] == "failed" and t.get("output"):
                    result = read_json(Path(root) / t["output"])["result"]
                    if result.get("verdict") == "fail":
                        _semantic_failure(state, t["kind"], t, result, time.time())
        state.pop("stop_reason", None)
        intervention(state, "policy", reason, actor, changes=diff)
        save(root, state)
    return status(root)


def unblock(root, tid, reason, actor=None, accept_gaps=False):
    with locked(root):
        state = read_state(root)
        t = state["tasks"].get(tid)
        if not t or not t.get("blocked"):
            raise ContractError("task is not blocked")
        if accept_gaps:
            if t["kind"] != "audit":
                raise ContractError("only sampled-audit gaps can be accepted; they become declared limits")
            t["accepted_gaps"] = sorted(set(t.get("accepted_gaps", [])) | set(t["blocked"].get("gaps", [])))
        t.pop("blocked")
        t["status"] = "stale"
        t["attempts"] = 0
        t.pop("input_hash", None)
        intervention(state, "accept-gaps" if accept_gaps else "unblock", reason, actor, task_id=tid)
        refresh(root, state)
        save(root, state)
    return status(root)


def fork(old_root, new_root, reuse_reads=True, prompts=None, policy=None) -> dict:
    """Create a new production root from an existing one, optionally reusing verified read units."""
    old_root = Path(old_root).resolve()
    new_root = Path(new_root).resolve()
    if (new_root / "state.json").exists():
        raise ContractError("fork target already exists")
    old_state = read_state(old_root)

    source_fields = ("role", "period", "url", "access", "retrieved_at", "genres", "declared_issues", "body")
    new_sources = []
    for src in old_state["sources"]:
        src_path = Path(src["path"])
        if src_path.is_file():
            resolved_path = str(src_path.resolve())
        elif src.get("snapshot") and (old_root / src["snapshot"]).is_file():
            resolved_path = str((old_root / src["snapshot"]).resolve())
        else:
            raise ContractError(f"source file missing for fork: {src['path']}")
        entry = {"path": resolved_path}
        for field in source_fields:
            if field in src:
                entry[field] = src[field]
        new_sources.append(entry)

    new_policy = dict(policy or {})
    if reuse_reads and "chunk_chars" not in new_policy:
        new_policy["chunk_chars"] = old_state["policy"]["chunk_chars"]

    init(
        new_root,
        new_sources,
        dict(old_state["product"]),
        policy=new_policy or None,
        prompts=prompts or MODULES_V2,
        target_tier=old_state.get("target_tier", "L2"),
        host=old_state.get("host", "unspecified"),
    )

    reused_reads = skipped_reads = skipped_legacy = 0
    with locked(new_root):
        new_state = read_state(new_root)
        if reuse_reads:
            old_src_by_id = {s["id"]: s for s in old_state["sources"]}
            old_done_by_key = {}
            for old_uid, old_unit in old_state["units"].items():
                old_task = old_state["tasks"].get(old_uid)
                if not old_task or old_task.get("status") != "done" or not old_task.get("output"):
                    continue
                out_path = old_root / old_task["output"]
                if not out_path.is_file():
                    continue
                if old_task.get("output_hash") and file_hash(out_path) != old_task["output_hash"]:
                    continue
                old_src = old_src_by_id.get(old_unit["source"])
                if not old_src or not old_src.get("text_sha256"):
                    continue
                key = (old_src["text_sha256"], old_unit["start"], old_unit["end"], old_unit["sha256"])
                old_done_by_key[key] = (old_uid, old_task, out_path)

            new_src_by_id = {s["id"]: s for s in new_state["sources"]}
            is_new_v2 = stages.is_v2_modules(new_state)
            is_new_legacy = stages.legacy(new_state)
            lint_enabled = bool(stages.features(new_state).get("lint_gate"))

            for uid, new_unit in new_state["units"].items():
                new_src = new_src_by_id[new_unit["source"]]
                key = (new_src["text_sha256"], new_unit["start"], new_unit["end"], new_unit["sha256"])
                hit = old_done_by_key.get(key)
                if not hit:
                    skipped_reads += 1
                    continue
                old_uid, old_task, out_path = hit
                try:
                    old_env = read_json(out_path)
                except ContractError:
                    skipped_reads += 1
                    continue
                old_res = dict(old_env.get("result") or {})
                old_exec = dict(old_env.get("executor") or {})
                old_res["covered_units"] = [uid]
                if not is_new_legacy and "entries" not in old_res:
                    skipped_legacy += 1
                    skipped_reads += 1
                    continue
                imported_v2 = False
                if is_new_v2 and "chapter_coverage" not in old_res:
                    old_res["chapter_coverage"] = []
                    imported_v2 = True
                try:
                    validate_result(new_state, uid, old_res, old_exec, new_root)
                except (ContractError, TypeError, KeyError, AttributeError):
                    skipped_reads += 1
                    continue
                if lint_enabled:
                    report = _run_lint_gate(new_root, new_state, uid, new_state["tasks"][uid], old_res)
                    if not report["ok"]:
                        skipped_reads += 1
                        continue
                token = f"fork-{uuid.uuid4().hex[:12]}"
                in_hash = fingerprint(new_root, new_state, uid)
                req_rel = f"attempts/{uid}/{token}/request.json"
                res_rel = f"attempts/{uid}/{token}/result.json"
                atomic_json(new_root / req_rel, {
                    "task_id": uid,
                    "stage": "read",
                    "input_hash": in_hash,
                    "imported_from": {"root": str(old_root), "task_id": old_uid},
                }, compact=True)
                env = {
                    "task_id": uid,
                    "input_hash": in_hash,
                    "executor": old_exec,
                    "result": old_res,
                    "error": None,
                    "elapsed_seconds": 0.0,
                    "usage": old_env.get("usage") or {"tokens": None, "cost": None},
                    "imported_from": {"root": str(old_root), "task_id": old_uid, "output": old_task["output"]},
                }
                if imported_v2:
                    env["imported_read_v2"] = True
                atomic_json(new_root / res_rel, env)
                new_state["tasks"][uid].update(
                    status="done",
                    attempts=1,
                    input_hash=in_hash,
                    request=req_rel,
                    output=res_rel,
                    output_hash=file_hash(new_root / res_rel),
                    cause="fork-reused",
                )
                reused_reads += 1
        else:
            skipped_reads = len(new_state["units"])

        refresh(new_root, new_state)
        new_state["events"].append({
            "type": "fork",
            "from": str(old_root),
            "reuse_reads": bool(reuse_reads),
            "reused_reads": reused_reads,
            "skipped_reads": skipped_reads,
            "skipped_legacy": skipped_legacy,
            "total_units": len(new_state["units"]),
            "time": time.time(),
        })
        save(new_root, new_state)

    return {
        "old_root": str(old_root),
        "new_root": str(new_root),
        "reused_reads": reused_reads,
        "skipped_reads": skipped_reads,
        "skipped_legacy": skipped_legacy,
        "total_units": len(new_state["units"]),
    }


def export_reading_notes(root, out_dir) -> dict:
    """Read-only export of L1/L2 reading notes for L3 author-persona reference; never modifies root."""
    root = Path(root).resolve()
    out_dir = Path(out_dir).resolve()
    state = read_state(root)

    units_dir = out_dir / "units"
    units_dir.mkdir(parents=True, exist_ok=True)

    has_overview = False
    overview_src = root / "l1" / "overview.md"
    if overview_src.is_file():
        shutil.copyfile(overview_src, out_dir / "overview.md")
        has_overview = True

    has_ledger = False
    ledger_src = root / "l1" / "ledger.json"
    if ledger_src.is_file():
        shutil.copyfile(ledger_src, out_dir / "ledger.json")
        has_ledger = True

    units_exported = 0
    for uid, unit in state["units"].items():
        t = state["tasks"].get(uid)
        if not t or t.get("status") != "done" or not t.get("output"):
            continue
        out_path = root / t["output"]
        if not out_path.is_file():
            continue
        res = read_json(out_path).get("result") or {}
        locator = unit.get("locator") or {}
        lines = [
            f"# {uid}",
            "",
            f"- source: `{unit['source']}`",
            f"- range: `[{unit['start']}, {unit['end']})`",
        ]
        if locator.get("lines"):
            lines.append(f"- lines: `{locator['lines'][0]}..{locator['lines'][1]}`")
        if locator.get("headings"):
            lines.append("- headings: " + " / ".join(str(h) for h in locator["headings"]))
        if locator.get("page") is not None:
            lines.append(f"- page: `{locator['page']}`")
        if locator.get("timecodes"):
            lines.append("- timecodes: " + " .. ".join(str(tc) for tc in locator["timecodes"]))
        if res.get("chapter_coverage"):
            lines += ["", "## Chapter Coverage"] + [f"- {c}" for c in res["chapter_coverage"]]
        lines += ["", "## Findings", "", str(res.get("findings") or "").strip() or "(empty)"]
        entries = res.get("entries") or []
        lines += ["", "## Entries"]
        if entries:
            for idx, entry in enumerate(entries, 1):
                if isinstance(entry, dict):
                    lines.append(
                        f"- [{idx}] ({entry.get('type', 'other')} | voice={entry.get('voice', '?')} | "
                        f"status={entry.get('status', '?')} | reality={entry.get('reality', '?')}) {entry.get('content', '')}"
                    )
        else:
            lines.append("- (none)")
        for field, heading in (("risk_flags", "Risk Flags"), ("limitations", "Limitations"), ("open_connections", "Open Connections")):
            items = res.get(field) or []
            lines += ["", f"## {heading}"]
            lines.extend(f"- {item}" for item in items) if items else lines.append("- (none)")
        (units_dir / f"{uid}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        units_exported += 1

    product = state["product"]
    readme = "\n".join([
        f"# 阅读笔记导出 — {product['title']} (`{product['id']}`)",
        "",
        "## 边界声明（重要）",
        "",
        "本目录为 0.6.0 试用产线只读导出的 L1/L2 阅读笔记，仅供 L3 正式作者分身工作流参考，**不构成 L3 正式验收通过**。",
        "L3 正式作者分身与整书验收仍须按原正式路线独立完成 `thinking_audit`、逐字锚点核验、独立语义复核、15 组实测与用户口吻审阅。",
        "",
        "## 导出清单",
        "",
        f"- 对象：`{product['object']}`；时期/版本：`{product['period']}`；目标档：`{state.get('target_tier', 'L2')}`",
        f"- 已导出阅读单元：`{units_exported} / {len(state['units'])}`（见 `units/<uid>.md`）",
        f"- L1 概览：`{'overview.md' if has_overview else '（无）'}`",
        f"- L1 阅读底账：`{'ledger.json' if has_ledger else '（无）'}`",
        "- 元数据：`manifest.json`",
        "",
    ])
    (out_dir / "README.md").write_text(readme, encoding="utf-8")

    manifest = {
        "schema_version": "reading-notes-export/1",
        "source_root": str(root),
        "product": product,
        "source_snapshot_hash": state.get("source_snapshot_hash"),
        "units_exported": units_exported,
        "units_total": len(state["units"]),
        "has_overview": has_overview,
        "has_ledger": has_ledger,
        "boundary_note": "Read-only L1/L2 reading notes export from 0.6.0 trial line; does not constitute L3 formal acceptance.",
    }
    atomic_json(out_dir / "manifest.json", manifest)
    return {**manifest, "out_dir": str(out_dir)}


def execute_one(root, command, owner, packet_obj=None):
    p = packet_obj if packet_obj is not None else claim(root, owner)
    if not p:
        return {"progressed": False, "quota": False}
    state = read_state(root)
    kind = p["stage"]
    executor = {"session_id": p["claim_token"], "host": "command", "model": "not-reported"}
    result, error, usage, detail = {}, None, None, ""
    log = Path(root) / state["tasks"][p["task_id"]]["request"]
    try:
        code, out, err, _ = run_worker(command, json.dumps(p, ensure_ascii=False), stage_timeout(state["policy"], kind), root)
        log.with_name("stdout.txt").write_text(out, encoding="utf-8")
        log.with_name("stderr.txt").write_text(err, encoding="utf-8")
        if code:
            detail = err
            raise ContractError(f"worker exited {code}: {error_line(err)}")
        response = decode_result(out)
        result, executor, usage = response["result"], response["executor"], response.get("usage")
    except WorkerTimeout as exc:
        error, detail = str(exc), "timeout"
    except (OSError, ContractError, KeyError) as exc:
        error = str(exc)
    quota_hit = bool(error and detail not in {"contract", "lint", "timeout"} and classify_error(error, detail) == "quota")
    try:
        collect(root, p["task_id"], p["claim_token"], result, executor, error, usage, detail)
    except ContractError as exc:
        # A newer claim owns the task (e.g. after sleep); keep the late result privately, continue the run.
        log.with_name("late-result.json").write_text(json.dumps({"error": str(exc), "result": result}, ensure_ascii=False), encoding="utf-8")
    return {"progressed": True, "quota": quota_hit}


def next_wakeup(roots):
    times = []
    for root in roots:
        state = read_state(root)
        for t in state["tasks"].values():
            if t.get("not_before", 0) > time.time() and t["status"] == "failed" and not t.get("blocked"):
                times.append(t["not_before"])
    return min(times) if times else None


def run(roots, command, parallel=2, wait=True):
    if not isinstance(command, list) or not command or any(not isinstance(s, str) for s in command):
        raise ContractError("worker command must be a JSON argv list; shell strings are not supported")
    if type(parallel) is not int or parallel < 1:
        raise ContractError("parallel must be positive")
    started = time.time()
    roots = [Path(root).resolve() for root in roots]
    owner = f"runner-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    stop_event = threading.Event()
    quota_tripped = threading.Event()
    prev_handlers = {}
    is_main = threading.current_thread() is threading.main_thread()
    if is_main:
        def _handle_stop(signum, frame):
            stop_event.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_stop)
    try:
        # Continuous backfill scheduler: launch newly ready tasks immediately upon FIRST_COMPLETED.
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            active = {}
            in_flight = {r: 0 for r in roots}
            rr_index = 0

            def _reap_done(done_futs):
                for fut in done_futs:
                    r = active.pop(fut)
                    in_flight[r] = max(0, in_flight[r] - 1)
                    res = fut.result()
                    if isinstance(res, dict) and res.get("quota"):
                        quota_tripped.set()

            while True:
                while len(active) < parallel and not quota_tripped.is_set() and not stop_event.is_set():
                    dispatched = False
                    for offset in range(len(roots)):
                        if len(active) >= parallel or quota_tripped.is_set() or stop_event.is_set():
                            break
                        idx = (rr_index + offset) % len(roots)
                        root = roots[idx]
                        root_cap = min(parallel, read_state(root)["policy"]["parallel"])
                        if in_flight[root] >= root_cap:
                            continue
                        pkt = claim(root, owner)
                        if pkt is None:
                            continue
                        fut = pool.submit(execute_one, root, command, owner, pkt)
                        active[fut] = root
                        in_flight[root] += 1
                        rr_index = (idx + 1) % len(roots)
                        dispatched = True
                    if not dispatched:
                        break

                if active:
                    if quota_tripped.is_set() or stop_event.is_set():
                        done, _ = futures_wait(list(active))
                        _reap_done(done)
                        break
                    done, _ = futures_wait(list(active), return_when=FIRST_COMPLETED)
                    _reap_done(done)
                    if quota_tripped.is_set() or stop_event.is_set():
                        if active:
                            rest_done, _ = futures_wait(list(active))
                            _reap_done(rest_done)
                        break
                    continue

                if quota_tripped.is_set() or stop_event.is_set():
                    break
                wake = next_wakeup(roots) if wait else None
                if wake is None or wake - time.time() > DEFAULT_POLICY["backoff_max_seconds"] * 2:
                    break
                delay = max(0.1, wake - time.time())
                if stop_event.wait(timeout=delay):
                    break
    finally:
        if is_main:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)
        for root in roots:
            try:
                release(root, owner=owner)
            except (ContractError, OSError):
                pass
    wall = time.time() - started
    now = time.time()
    quota_active = quota_tripped.is_set()
    for root in roots:
        with locked(root):
            state = read_state(root)
            if (state.get("cooldown_until") or 0) > now:
                quota_active = True
            state["events"].append({"type": "run", "owner": owner, "wall_seconds": round(wall, 3), "parallel": parallel,
                                    "roots": len(roots), "started": started, "time": now})
            save(root, state)
    return {"wall_seconds": wall, "runs": [status(root) for root in roots], "quota_paused": bool(quota_active)}


def parse_setting(item):
    key, sep, raw = item.partition("=")
    if not sep:
        raise ContractError("--set requires key=value")
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw
    return key, value


def _lint_fn_for(root):
    st = read_state(root)
    return production_lint.lint_stage if stages.features(st).get("lint_gate") else None


def _assisted_executor_factory(host: str, model: str, prefix: str):
    return lambda tid: {"host": host, "model": model, "session_id": f"{prefix}-{tid}-{uuid.uuid4().hex[:8]}"}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    subs = ap.add_subparsers(dest="command", required=True)
    p = subs.add_parser("init")
    p.add_argument("--root", type=Path, required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--source", action="append", type=Path)
    group.add_argument("--sources", type=Path, help="JSON list of {path, role, period, url?, access?, retrieved_at?, genres?, body?}")
    for key in ("id", "title", "period", "purpose"):
        p.add_argument(f"--{key}", required=True)
    p.add_argument("--object", choices=("book", "person"), default="book")
    p.add_argument("--profile", action="append", choices=KINDS, required=True)
    p.add_argument("--genre", action="append", choices=stages.GENRES, help="content template(s); default follows purpose")
    p.add_argument("--source-role", default="primary-text")
    p.add_argument("--edition")
    p.add_argument("--translator")
    p.add_argument("--body-start", help="first text of the declared body; earlier text is recorded as excluded")
    p.add_argument("--body-end", help="first text after the declared body")
    p.add_argument("--issue", action="append", default=[], help="declared OCR/missing-page/appendix/translator-note issue")
    p.add_argument("--target-tier", choices=TIERS, default="L2")
    p.add_argument("--host", choices=("command", "assisted", "unspecified"), default="unspecified")
    p.add_argument("--policy", type=Path)
    p.add_argument("--chunk-chars", type=int, help="override genre-default chunk_chars")
    p.add_argument("--prompts", type=Path, help="pinned stage module set (default production-modules-v2.json)")
    for name in ("status", "sync", "claim", "collect", "retry", "policy", "unblock", "metrics", "failures"):
        p = subs.add_parser(name)
        p.add_argument("--root", type=Path, required=True)
        if name == "claim":
            p.add_argument("--owner", required=True)
            p.add_argument("--task")
            p.add_argument("--batch", type=int, help="claim up to N ready tasks into host_ops batch directory")
            p.add_argument("--kind", action="append", help="filter batch claim by task stage kind (repeatable)")
            p.add_argument("--out-dir", type=Path, help="batch output directory (default <root>/host_ops)")
            p.add_argument("--format", choices=("prompt", "json"), default=None, dest="fmt",
                           help="batch prompt format (default: prompt; requires --batch)")
        if name == "collect":
            cgroup = p.add_mutually_exclusive_group(required=True)
            cgroup.add_argument("--response", type=Path)
            cgroup.add_argument("--dir", type=Path, dest="in_dir")
            p.add_argument("--check", action="store_true", help="validate without mutating state")
            p.add_argument("--executor-host", default="assisted")
            p.add_argument("--executor-model", default="not-reported")
            p.add_argument("--executor-session-prefix", default="assisted")
        if name in {"retry", "policy", "unblock"}:
            p.add_argument("--actor", default="operator")
        if name == "retry":
            p.add_argument("--task", required=True)
            p.add_argument("--feedback", required=True)
        if name == "policy":
            p.add_argument("--set", action="append", required=True, metavar="KEY=JSON")
            p.add_argument("--reason", required=True)
        if name == "unblock":
            p.add_argument("--task", required=True)
            p.add_argument("--reason", required=True)
            p.add_argument("--accept-gaps", action="store_true")
    p = subs.add_parser("refit")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--owner", required=True)
    p.add_argument("--check", action="store_true")
    p.add_argument("--executor-host", default="assisted")
    p.add_argument("--executor-model", default="not-reported")
    p.add_argument("--executor-session-prefix", default="assisted")
    p = subs.add_parser("release")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--owner")
    p.add_argument("--task")
    p = subs.add_parser("prune-requests")
    p.add_argument("--root", type=Path, required=True)
    p = subs.add_parser("fork")
    p.add_argument("--from", type=Path, required=True, dest="from_root")
    p.add_argument("--to", type=Path, required=True, dest="to_root")
    p.add_argument("--no-reuse-reads", action="store_true")
    p.add_argument("--prompts", type=Path)
    p.add_argument("--policy", type=Path)
    p = subs.add_parser("export-reading-notes")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p = subs.add_parser("run")
    p.add_argument("--root", action="append", type=Path, required=True)
    p.add_argument("--worker", type=Path, required=True, help="JSON file containing argv list")
    p.add_argument("--parallel", type=int, default=2)
    p.add_argument("--no-wait", action="store_true", help="exit instead of waiting for transient backoff")
    for name in ("evaluate", "cycle"):
        p = subs.add_parser(name)
        p.add_argument("--root", type=Path, required=True)
        p.add_argument("--suite", type=Path, required=True)
        p.add_argument("--source-context", type=Path, required=True)
        p.add_argument("--worker", type=Path, required=name == "cycle")
        p.add_argument("--loading", choices=("inline", "host"), default="inline")
        if name == "evaluate":
            p.add_argument("--parallel", type=int, default=1)
            p.add_argument("--allow-incomplete", action="store_true")
        if name == "cycle":
            p.add_argument("--max-rounds", type=int, default=2)
            p.add_argument("--parallel", type=int, default=2)
    p = subs.add_parser("attach")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--evaluation", type=Path, required=True)
    p = subs.add_parser("repair")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--evaluation", type=Path, required=True)
    p.add_argument("--use-held-out", action="store_true", help="feed held-out failures back; those cases stop counting as held-out")
    p = subs.add_parser("deliver")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--ws", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--replace", action="store_true")
    p = subs.add_parser("record")
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--regression", type=Path, help="captured make e2e output")
    p.add_argument("--portfolio", type=Path, help="exported portfolio directory")
    p.add_argument("--baseline", type=Path, help="serial/baseline production root with the same scope")
    args = ap.parse_args()
    try:
        if args.command == "init":
            product = {key: getattr(args, key) for key in ("id", "title", "object", "period", "purpose")}
            product["profiles"] = args.profile
            for key in ("edition", "translator"):
                if getattr(args, key):
                    product[key] = getattr(args, key)
            if args.genre:
                product["genres"] = args.genre
            body = {k: v for k, v in (("start_marker", args.body_start), ("end_marker", args.body_end)) if v}
            if args.sources:
                sources = read_json(args.sources)
                if not isinstance(sources, list) or not sources:
                    raise ContractError("--sources must be a nonempty JSON list")
                base = args.sources.parent
                sources = [{**s, "path": str((base / s["path"]).resolve())} for s in sources]
            else:
                sources = [{"path": str(p), "role": args.source_role, "period": args.period, "declared_issues": args.issue,
                            **({"body": body} if body else {})} for p in args.source]
            pol = read_json(args.policy) if args.policy else None
            if args.chunk_chars is not None:
                pol = dict(pol or {})
                pol["chunk_chars"] = args.chunk_chars
            init(args.root, sources, product, pol, args.prompts, args.target_tier, args.host)
            result = status(args.root)
        elif args.command == "status":
            result = status(args.root)
        elif args.command == "sync":
            result = sync(args.root)
        elif args.command == "claim":
            if args.batch is not None:
                import production_host_ops as host_ops
                result = host_ops.claim_batch(
                    sys.modules[__name__], args.root, args.owner,
                    count=args.batch, out_dir=args.out_dir, kinds=args.kind, fmt=args.fmt or "prompt",
                )
            else:
                if args.kind or args.out_dir is not None or args.fmt is not None:
                    raise ContractError("--kind, --out-dir and --format require --batch")
                result = claim(args.root, args.owner, args.task)
        elif args.command == "collect":
            if args.response is not None:
                response = read_json(args.response)
                if args.check:
                    import production_host_ops as host_ops
                    result = host_ops.check_response(
                        sys.modules[__name__], args.root, response["task_id"], response["result"],
                        response["executor"], lint_fn=_lint_fn_for(args.root),
                    )
                else:
                    result = collect(args.root, response["task_id"], response["claim_token"], response["result"], response["executor"],
                                     response.get("error"), usage=response.get("usage"))
            else:
                import production_host_ops as host_ops
                result = host_ops.collect_dir(
                    sys.modules[__name__], args.root, args.in_dir,
                    _assisted_executor_factory(args.executor_host, args.executor_model, args.executor_session_prefix),
                    check_only=args.check, lint_fn=_lint_fn_for(args.root),
                )
        elif args.command == "refit":
            import production_host_ops as host_ops
            result = host_ops.refit(
                sys.modules[__name__], args.root, args.out_dir, args.owner,
                _assisted_executor_factory(args.executor_host, args.executor_model, args.executor_session_prefix),
                check_only=args.check, lint_fn=_lint_fn_for(args.root),
            )
        elif args.command == "release":
            result = release(args.root, owner=args.owner, task_id=args.task)
        elif args.command == "prune-requests":
            result = prune_requests(args.root)
        elif args.command == "fork":
            result = fork(
                args.from_root, args.to_root,
                reuse_reads=not args.no_reuse_reads,
                prompts=args.prompts,
                policy=read_json(args.policy) if args.policy else None,
            )
        elif args.command == "export-reading-notes":
            result = export_reading_notes(args.root, args.out_dir)
        elif args.command == "retry":
            retry(args.root, args.task, args.feedback, args.actor)
            result = status(args.root)
        elif args.command == "policy":
            result = policy_set(args.root, dict(parse_setting(x) for x in args.set), args.reason, args.actor)
        elif args.command == "unblock":
            result = unblock(args.root, args.task, args.reason, args.actor, args.accept_gaps)
        elif args.command in {"metrics", "failures"}:
            import production_metrics as metrics
            result = metrics.metrics(args.root) if args.command == "metrics" else metrics.failures(args.root)
        elif args.command == "run":
            if args.parallel < 1:
                raise ContractError("parallel must be positive")
            result = run(args.root, read_json(args.worker), args.parallel, not args.no_wait)
        else:
            import production_loop as loop
            if args.command == "evaluate":
                result = loop.evaluate(args.root, args.suite, read_json(args.source_context),
                                       read_json(args.worker) if args.worker else None, args.loading,
                                       parallel=args.parallel, allow_incomplete=args.allow_incomplete)
            elif args.command == "cycle":
                result = loop.cycle(args.root, args.suite, read_json(args.source_context), read_json(args.worker),
                                    args.max_rounds, args.parallel, args.loading)
            elif args.command == "attach":
                result = loop.attach(args.root, args.evaluation)
            elif args.command == "repair":
                result = loop.repair_from_evaluation(args.root, args.evaluation, args.use_held_out)
            elif args.command == "deliver":
                result = loop.deliver(args.root, args.ws, args.out, args.replace)
            else:
                result = loop.record(args.root, args.regression, args.portfolio, args.baseline)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ContractError, OSError, KeyError, TypeError) as exc:
        ap.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
