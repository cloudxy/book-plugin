"""Acyclic persistence, schema, cache-key, and read-only query layer for production DAG.

This module sits below production_core / production_metrics / production_loop / batch_runner
so every state reader and metric aggregator can read state without creating import cycles.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import time

from book_skill_common import ContractError, digest, read_json, text
from production_common import (
    INTERVENTIONS,
    PYTHON_KINDS,
    atomic_json,
    atomic_text,
    dependency_order,
    file_hash,
)
import production_stages as stages

SCHEMA = "book-production/1"
PROMPTS = stages.LEGACY_PROMPTS  # frozen 0.5.0 instructions, kept for runs pinned to them
MODULES_V1 = stages.MODULES_V1
MODULES_V2 = stages.MODULES_V2
MODULES = stages.MODULES_V2
TIERS = ("L1", "L2")
# Person material keeps its provenance apart: own account, own work, others' account, later interpretation.
PERSON_ROLES = ("self-account", "work", "others-account", "later-interpretation")
DEFAULT_POLICY = {
    "chunk_chars": 6000,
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
    "max_transient_retries": 6,
    "backoff_seconds": 30,
    "backoff_max_seconds": 900,
}
OPTIONAL_POLICY_KEYS = frozenset({
    "stage_timeout_seconds",
    "two_stage_synthesize",
    "two_stage_synthesize_units",
    "host_max_input_chars",
})
STAGE_TIMEOUTS = {
    "read": 600,
    "merge": 1200,
    "audit-part": 1200,
    "synthesize-plan": 1200,
    "synthesize": 1800,
    "review-part": 1500,
    "review-target": 1500,
    "review-coverage": 1200,
    "review": 1800,
}
# Hashes of the 0.5.0 scheduler/builder sources that used to be part of every cache key.
LEGACY_CODE = {
    "code": "f31e790eebc277317e4857cbd38c03d424cafc7f7f6e6e0fb5d859ecb7bee4fd",
    "builder": "9b7685933644023a399a4ddb946c39a39d65b314c5b280a11e542974cacead85",
}
INLINE_EVENTS_LIMIT = 200


def pv(policy, key):
    return policy.get(key, DEFAULT_POLICY.get(key))


def task(kind, deps=(), **extra):
    return {"kind": kind, "deps": list(deps), "status": "queued", "attempts": 0, **extra}


def check_policy(policy):
    for key, value in policy.items():
        if key == "stage_timeout_seconds":
            if not isinstance(value, dict) or any(
                k not in STAGE_TIMEOUTS or type(v) is not int or v <= 0 for k, v in value.items()
            ):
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


def stages_order(tasks):
    return dependency_order(tasks)


def source_text(root, state, uid):
    return stages.source_text(root, state, uid)


def python_task(t):
    return t["kind"] in PYTHON_KINDS or t.get("mode") == "python"


def eligible(state, t, now):
    policy = state["policy"]
    if t["status"] not in {"queued", "stale", "failed"} or t.get("blocked"):
        return False
    if t.get("not_before", 0) > now:
        return False
    if (
        t["attempts"] - t.get("transient", 0) >= policy["max_attempts"]
        or t.get("transient", 0) >= pv(policy, "max_transient_retries")
    ):
        return False
    return all(state["tasks"][d]["status"] == "done" for d in t["deps"])


def fingerprint(root, state, tid):
    t = state["tasks"][tid]
    module = stages.stage_module(state, t["kind"])
    inputs = {
        "scheme": 2,
        "kind": t["kind"],
        "product": state["product"],
        "target_tier": state.get("target_tier", "L2"),
        "deps": {d: state["tasks"][d].get("output_hash") for d in t["deps"]},
        "module": digest(module),
        "feedback": t.get("feedback"),
    }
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


def legacy_fingerprint(root, state, tid):
    """The 0.5.0 cache key, used only to verify old done work before re-keying it."""
    t = state["tasks"][tid]
    prompts = stages.load(state.get("prompts", PROMPTS))
    inputs = {
        "kind": t["kind"],
        "product": state["product"],
        "deps": {d: state["tasks"][d].get("output_hash") for d in t["deps"]},
        "prompt": prompts.get(t["kind"]),
        "feedback": t.get("feedback"),
        "workflow": "0.5.0",
        **LEGACY_CODE,
    }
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
    state.setdefault("events", []).append({
        "type": "migration",
        "from": "0.5.0 cache keys",
        "verified": kept,
        "unverified": dropped,
        "time": time.time(),
    })
    return state


def _read_archived_events(root: Path, expected_count: int) -> list[dict]:
    archive = root / "events.jsonl"
    if not archive.is_file() or expected_count <= 0:
        return []
    items: list[dict] = []
    with archive.open("r", encoding="utf-8") as stream:
        for line in stream:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                val = json.loads(stripped)
            except ValueError as exc:
                raise ContractError(f"corrupt events archive {archive}: {exc}") from exc
            if isinstance(val, dict):
                items.append(val)
    return items[:expected_count] if len(items) > expected_count else items


def read_state(root):
    root = Path(root)
    state = read_json(root / "state.json")
    if state.get("schema_version") != SCHEMA:
        raise ContractError("unsupported production schema")
    archived_count = state.get("events_archived", 0)
    if isinstance(archived_count, int) and archived_count > 0:
        archived = _read_archived_events(root, archived_count)
        state["events"] = archived + list(state.get("events") or [])
    else:
        state.setdefault("events", [])
    return migrate(root, state)


def save(root, state):
    root = Path(root)
    state["updated_at"] = time.time()
    all_events = list(state.get("events") or [])
    prev_archived = state.get("events_archived", 0)
    if not isinstance(prev_archived, int) or prev_archived < 0:
        prev_archived = 0
    archive_path = root / "events.jsonl"

    persisted = dict(state)
    if len(all_events) > INLINE_EVENTS_LIMIT:
        new_archived = len(all_events) - INLINE_EVENTS_LIMIT
        if new_archived > prev_archived and (prev_archived == 0 or archive_path.is_file()):
            to_append = all_events[prev_archived:new_archived]
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            with archive_path.open("a", encoding="utf-8") as stream:
                for ev in to_append:
                    stream.write(json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        elif new_archived != prev_archived or not archive_path.is_file():
            payload = "".join(
                json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n"
                for ev in all_events[:new_archived]
            )
            atomic_text(archive_path, payload)
        persisted["events"] = all_events[new_archived:]
        persisted["events_archived"] = new_archived
        state["events_archived"] = new_archived
    else:
        if prev_archived:
            persisted.pop("events_archived", None)
            state.pop("events_archived", None)
            if archive_path.is_file():
                archive_path.unlink(missing_ok=True)
        persisted["events"] = all_events

    atomic_json(root / "state.json", persisted)
    states = {
        key: sum(t["status"] == key for t in state["tasks"].values())
        for key in ("queued", "running", "done", "failed", "stale", "blocked")
    }
    # The projection lives inside pipeline; never overwrite legacy PIPELINE_STATE.md.
    body = f"# Production state\n\n{state['product']['title']} — 目标档 {state.get('target_tier', 'L2')} — {states}\n\n"
    body += "已构建不等于已实测或已交付。实际状态见 state.json；原正式任务状态保持独立。\n"
    atomic_text(root / "STATUS.md", body)


def check_sources(state):
    if any(file_hash(s["path"]) != s["raw_sha256"] for s in state["sources"]):
        raise ContractError("source changed; run sync to invalidate affected work")


def intervention(state, kind, reason, actor, **extra):
    state["events"].append({
        "type": "intervention",
        "kind": kind,
        "reason": text(reason, "reason"),
        "actor": actor or "operator",
        **extra,
        "time": time.time(),
    })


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
        stage = (
            "delivered"
            if any(d["build_id"] == bid for d in state.get("deliveries", []))
            else "tested"
            if any(e["status"] == "passed" for e in evals)
            else "test-failed"
            if evals and evals[-1]["status"] == "failed"
            else "built"
        )
    elif done("review"):
        stage = "reviewed"
    elif done("synthesize"):
        stage = "reconstructed"
    policy = state["policy"]
    exhausted = [
        tid
        for tid, t in tasks.items()
        if t["status"] == "failed"
        and not t.get("blocked")
        and (
            t["attempts"] - t.get("transient", 0) >= policy["max_attempts"]
            or t.get("transient", 0) >= pv(policy, "max_transient_retries")
        )
    ]
    return {
        "stage": stage,
        "target_tier": tier,
        "blocked": blocked(state),
        "failed": exhausted,
        "stale": [tid for tid, t in tasks.items() if t["status"] == "stale"],
        "note": "built 不等于 tested；L1 材料不等于 Skill delivered",
    }


def forecast(root, state):
    policy, usage, tasks = state["policy"], state["usage"], state["tasks"]
    remaining = [tid for tid, t in tasks.items() if t["status"] != "done" and not python_task(t)]
    reads = sum(
        state["units"][tid]["end"] - state["units"][tid]["start"] + 3000
        for tid in remaining
        if tasks[tid]["kind"] == "read"
    )
    done_sizes: dict[str, list[int]] = {}
    for t in tasks.values():
        if t.get("packet_chars"):
            done_sizes.setdefault(t["kind"], []).append(t["packet_chars"])
    others = sum(
        sum(done_sizes[tasks[tid]["kind"]]) / len(done_sizes[tasks[tid]["kind"]])
        for tid in remaining
        if tasks[tid]["kind"] != "read" and done_sizes.get(tasks[tid]["kind"])
    )
    unknown = [tid for tid in remaining if tasks[tid]["kind"] != "read" and not done_sizes.get(tasks[tid]["kind"])]
    shortfall = []
    if len(remaining) > policy["max_calls"] - usage["calls"]:
        shortfall.append(
            f"max_calls: at least {len(remaining)} semantic calls remain, {policy['max_calls'] - usage['calls']} left"
        )
    if reads + others > policy["max_total_input_chars"] - usage["input_chars"]:
        shortfall.append(
            f"max_total_input_chars: estimate {int(reads + others)} remaining, {policy['max_total_input_chars'] - usage['input_chars']} left"
        )
    return {
        "remaining_semantic_tasks": len(remaining),
        "estimated_input_chars": int(reads + others),
        "unestimated_tasks": unknown[:10],
        "shortfall": shortfall,
        "note": "字符估计不是 token/费用；重试、返修与分批复核另增调用",
    }


def build_status_report(root: Path, state: dict, now: float | None = None) -> dict:
    root = Path(root)
    now = time.time() if now is None else now
    ready = [tid for tid, t in state["tasks"].items() if not python_task(t) and eligible(state, t, now)]
    waiting = sorted((t["not_before"], tid) for tid, t in state["tasks"].items() if t.get("not_before", 0) > now)
    life = lifecycle(root, state)
    label = {
        "built": "built-pending-runtime",
        "test-failed": "built-pending-runtime",
        "tested": "tested-trial",
        "delivered": "delivered",
        "material-ready": "material-ready",
    }.get(life["stage"], "pending")
    if label == "pending" and life["blocked"] and not ready and not waiting:
        label = "blocked"
    result = {
        "status": label,
        "lifecycle": life,
        "product": state["product"],
        "ready": ready,
        "backoff": [{"task_id": tid, "not_before": at} for at, tid in waiting],
        "usage": state["usage"],
        "stop_reason": state.get("stop_reason"),
        "forecast": forecast(root, state),
        "layout": {
            k: {x: v[x] for x in ("mode", "parts", "part_limit", "packet_chars") if x in v}
            for k, v in state.get("layout", {}).items()
        },
        "tasks": {
            tid: {k: t[k] for k in ("kind", "status", "attempts")}
            for tid, t in state["tasks"].items()
        },
    }
    if state.get("cooldown_until") is not None:
        result["cooldown_until"] = state["cooldown_until"]
    if "build" in state["tasks"] and state["tasks"]["build"]["status"] == "done":
        out_path = root / state["tasks"]["build"]["output"]
        if out_path.is_file():
            result.update(read_json(out_path)["result"])
    if state.get("layout_error"):
        result["layout_error"] = state["layout_error"]
    return result


def inspect_status(root) -> dict:
    """Pure read-only status query (CQS): never locks for writes, never mutates state.json or STATUS.md."""
    root = Path(root).resolve()
    state = copy.deepcopy(read_state(root))
    try:
        check_sources(state)
    except (ContractError, OSError):
        return {"status": "stale-source", "next": "sync", "product": state["product"]}
    now = time.time()
    for t in state["tasks"].values():
        if t["status"] == "running" and t.get("lease", {}).get("until", now + 1) < now:
            t["status"] = "failed"
            t["transient"] = t.get("transient", 0) + 1
            t.pop("lease", None)
    return build_status_report(root, state, now=now)


__all__ = [
    "DEFAULT_POLICY",
    "INLINE_EVENTS_LIMIT",
    "INTERVENTIONS",
    "LEGACY_CODE",
    "MODULES",
    "MODULES_V1",
    "MODULES_V2",
    "OPTIONAL_POLICY_KEYS",
    "PERSON_ROLES",
    "PROMPTS",
    "SCHEMA",
    "STAGE_TIMEOUTS",
    "TIERS",
    "blocked",
    "build_status_report",
    "check_policy",
    "check_sources",
    "dependency_order",
    "eligible",
    "fingerprint",
    "forecast",
    "inspect_status",
    "intervention",
    "legacy_fingerprint",
    "lifecycle",
    "migrate",
    "pv",
    "python_task",
    "read_state",
    "save",
    "source_text",
    "stage_timeout",
    "stages_order",
    "task",
]
