"""Resumable source-to-Skill DAG public facade & CLI.

No model is bundled or trained. Hashes bind inputs, never prove comprehension.
State and source copies are private workspace data. L3 stays on the legacy route.
Cache keys bind task inputs and the pinned stage module, not scheduler source code.

Core persistence lives in production_store.py and DAG scheduling in production_core.py,
keeping the entire bridge/ module graph strictly acyclic while preserving the full
public `production` API for callers and tests.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import uuid

from book_skill_common import ContractError, digest, load_source, read_json, slug, text
from distill_skill import KINDS, build, verify
from production_common import (
    VERSION,
    StaleLeaseError,
    WorkerCancelled,
    WorkerTimeout,
    atomic_json,
    atomic_text,
    classify_error,
    decode_result,
    dependency_order,
    error_line,
    file_hash,
    locked,
    parse_reset_time,
    run_worker,
    strings,
)
import production_core
from production_core import (
    DEFAULT_POLICY,
    INTERVENTIONS,
    LEGACY_CODE,
    MODULES,
    MODULES_V1,
    MODULES_V2,
    OPTIONAL_POLICY_KEYS,
    PERSON_ROLES,
    PROMPTS,
    SCHEMA,
    STAGE_TIMEOUTS,
    TIERS,
    auto_policy,
    blocked,
    build_status_report,
    check_policy,
    check_sources,
    chunks,
    claim,
    collect,
    eligible,
    execute_one,
    export_reading_notes,
    fingerprint,
    forecast,
    fork,
    init,
    inspect_status,
    intervention,
    legacy_fingerprint,
    lifecycle,
    migrate,
    next_wakeup,
    packet,
    policy_set,
    prune_requests,
    pv,
    python_task,
    read_state,
    refresh,
    release,
    retry,
    run,
    run_python_tasks,
    save,
    source_text,
    stage_timeout,
    stages_order,
    status,
    sync,
    task,
    unblock,
    validate_result,
)
import production_host_ops as host_ops
import production_lint
import production_loop as loop
import production_metrics as metrics
import production_stages as stages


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
        if name == "status":
            p.add_argument("--read-only", action="store_true", help="pure read-only inspection without locking or saving state")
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
            p.add_argument("--strict", action="store_true", help="exit 1 if any checked or collected item failed")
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
    p.add_argument("--strict", action="store_true", help="exit 1 if refit check or collect reports failures")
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
    exit_code = 0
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
                sources = [
                    {"path": str(p), "role": args.source_role, "period": args.period, "declared_issues": args.issue,
                     **({"body": body} if body else {})}
                    for p in args.source
                ]
            pol = read_json(args.policy) if args.policy else None
            if args.chunk_chars is not None:
                pol = dict(pol or {})
                pol["chunk_chars"] = args.chunk_chars
            init(args.root, sources, product, pol, args.prompts, args.target_tier, args.host)
            result = status(args.root)
        elif args.command == "status":
            result = inspect_status(args.root) if args.read_only else status(args.root)
        elif args.command == "sync":
            result = sync(args.root)
        elif args.command == "claim":
            if args.batch is not None:
                result = host_ops.claim_batch(
                    production_core, args.root, args.owner,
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
                    result = host_ops.check_response(
                        production_core, args.root, response["task_id"], response["result"],
                        response["executor"], lint_fn=_lint_fn_for(args.root),
                    )
                    if args.strict and not result.get("ok"):
                        exit_code = 1
                else:
                    result = collect(
                        args.root, response["task_id"], response["claim_token"], response["result"], response["executor"],
                        response.get("error"), usage=response.get("usage"),
                    )
            else:
                result = host_ops.collect_dir(
                    production_core, args.root, args.in_dir,
                    _assisted_executor_factory(args.executor_host, args.executor_model, args.executor_session_prefix),
                    check_only=args.check, lint_fn=_lint_fn_for(args.root),
                )
                if args.strict and result.get("failed"):
                    exit_code = 1
        elif args.command == "refit":
            result = host_ops.refit(
                production_core, args.root, args.out_dir, args.owner,
                _assisted_executor_factory(args.executor_host, args.executor_model, args.executor_session_prefix),
                check_only=args.check, lint_fn=_lint_fn_for(args.root),
            )
            if args.strict and (result.get("collect", {}).get("failed") or result.get("not_reclaimed")):
                exit_code = 1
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
            result = metrics.metrics(args.root) if args.command == "metrics" else metrics.failures(args.root)
        elif args.command == "run":
            if args.parallel < 1:
                raise ContractError("parallel must be positive")
            result = run(args.root, read_json(args.worker), args.parallel, not args.no_wait)
        elif args.command == "evaluate":
            result = loop.evaluate(
                args.root, args.suite, read_json(args.source_context),
                read_json(args.worker) if args.worker else None, args.loading,
                parallel=args.parallel, allow_incomplete=args.allow_incomplete,
            )
        elif args.command == "cycle":
            result = loop.cycle(
                args.root, args.suite, read_json(args.source_context), read_json(args.worker),
                args.max_rounds, args.parallel, args.loading,
            )
        elif args.command == "attach":
            result = loop.attach(args.root, args.evaluation)
        elif args.command == "repair":
            result = loop.repair_from_evaluation(args.root, args.evaluation, args.use_held_out)
        elif args.command == "deliver":
            result = loop.deliver(args.root, args.ws, args.out, args.replace)
        else:
            result = loop.record(args.root, args.regression, args.portfolio, args.baseline)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return exit_code
    except (ContractError, OSError, KeyError, TypeError) as exc:
        ap.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
