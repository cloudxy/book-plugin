"""Stage modules of the production DAG: contracts, packets, result checks, layout, repair routing.

A run pins the module set named in state["prompts"]. Flat 0.5.0 instruction files
stay valid for runs started with them; kinds they lack use the bundled module set.
stage-modules/1 preserves the 0.5.2 contract; stage-modules/2 activates 0.6.0
capabilities (smart chunking, unit catalog, pre-merge budgeting, two-stage synthesis,
prefix-stable packets, stable audit caching, two-track graded incremental review).
Packets carry only the task's dependency closure. Oversized review/audit work is
split by budget into independent parts and aggregated by script, never truncated.
"""
from __future__ import annotations

import bisect
from collections import OrderedDict
import json
import math
from pathlib import Path
import re
import threading

from book_skill_common import ContractError, digest, read_json, slug, text
from production_common import (
    MODULE_SCHEMAS,
    PYTHON_KINDS,
    atomic_json,
    atomic_text,
    dependency_order,
    strings,
)
from distill_skill import (
    ADVISORY_CATEGORIES,
    BLOCKING_CATEGORIES,
    KINDS,
    MODEL_SCHEMA,
    MODEL_SCHEMA_V2,
    REALITY,
    REPAIR_CATEGORIES,
    SEVERITIES,
    VOICES,
    validate_model,
)

REFERENCES = Path(__file__).resolve().parents[1] / "skills/book-workflow/references"
LEGACY_PROMPTS = REFERENCES / "production-prompts.json"
MODULES_V1 = REFERENCES / "production-modules.json"
MODULES_V2 = REFERENCES / "production-modules-v2.json"
MODULES = MODULES_V1
SCHEMA_V1 = "stage-modules/1"
SCHEMA_V2 = "stage-modules/2"
GENRES = ("argument", "narrative", "serial", "poetry", "science")
GENRE_CHUNK_DEFAULTS = {
    "argument": 10000,
    "science": 10000,
    "poetry": 10000,
    "narrative": 15000,
    "serial": 100000,
}
OUTPUT = {
    "read": "read/2",
    "merge": "merge/2",
    "audit-part": "audit/1",
    "synthesize": MODEL_SCHEMA_V2,
    "review": "review/2",
    "review-part": "review-part/1",
}
OUTPUT_V2 = {
    "read": "read/3",
    "merge": "merge/2",
    "audit-part": "audit/1",
    "synthesize-plan": "synthesize-plan/1",
    "synthesize": MODEL_SCHEMA_V2,
    "review": "review/3",
    "review-part": "review-part/2",
    "review-target": "review-target/1",
    "review-coverage": "review-coverage/1",
}
AUDIT_PROBLEMS = ("faithfulness", "qualifier", "voice", "purpose", "omission")
RISK_FLAGS = ("numbers-units", "causal-extrapolation", "cross-unit", "voice-confusion")
ENTRY_STATUS = ("explicit", "inferred", "unresolved")
REPAIR_STAGES = ("read", "merge", "synthesize")
DEFAULT_PART_CHARS = 200000
_UNIT_ID_RE = re.compile(r"s\d{3}-u\d{4}")
_CACHE_LOCK = threading.RLock()
_CACHE: OrderedDict = OrderedDict()
_SNAPSHOT_LOCK = threading.RLock()
_SNAPSHOT_CACHE: OrderedDict = OrderedDict()
_SNAPSHOT_CACHE_MAX = 8


def load(path):
    path = Path(path)
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
            return hit
    data = read_json(path)
    with _CACHE_LOCK:
        _CACHE[key] = data
        _CACHE.move_to_end(key)
        while len(_CACHE) > 32:
            _CACHE.popitem(last=False)
    return data


def module_data(state):
    return load(state.get("prompts") or MODULES_V1)


def is_v2_modules(state) -> bool:
    return module_data(state).get("schema_version") == SCHEMA_V2


def legacy(state) -> bool:
    return module_data(state).get("schema_version") not in MODULE_SCHEMAS


def bundled(v2: bool = False):
    return load(MODULES_V2 if v2 else MODULES_V1)


def features(state):
    return {} if legacy(state) else module_data(state).get("features", {})


def stage_module(state, kind):
    """The exact module a task runs with; its digest is part of the task cache key."""
    data = module_data(state)
    schema = data.get("schema_version")
    if schema in MODULE_SCHEMAS:
        mods = data.get("modules", {})
        if kind in mods:
            return mods[kind]
        return bundled(v2=(schema == SCHEMA_V2))["modules"][kind]
    if kind in data:
        return {"legacy_instruction": data[kind]}
    if kind == "build":
        return {"legacy_instruction": None}  # frozen 0.5.0 build contract
    return bundled()["modules"][kind]


def output_contract(state, kind) -> str:
    if is_v2_modules(state):
        return OUTPUT_V2[kind]
    return OUTPUT[kind]


def use_two_stage_synthesis(state) -> bool:
    if not features(state).get("two_stage_synthesize"):
        return False
    explicit = state.get("policy", {}).get("two_stage_synthesize")
    if isinstance(explicit, bool):
        return explicit
    threshold = state.get("policy", {}).get("two_stage_synthesize_units", 40)
    return len(state.get("units", {})) > threshold


def genres_for(state, source=None):
    product = state["product"]
    chosen = (source or {}).get("genres") or product.get("genres")
    if not chosen:
        mapping = (bundled() if legacy(state) else module_data(state))["profile_genres"]
        chosen = sorted({g for p in product["profiles"] for g in mapping.get(p, [])})
    return chosen


def default_chunk_chars(product: dict, sources: list[dict] | None = None, module_set: dict | None = None) -> int:
    genres = set(product.get("genres") or ())
    for src in sources or ():
        genres.update(src.get("genres") or ())
    if not genres:
        mapping = (module_set or {}).get("profile_genres") or bundled(v2=True)["profile_genres"]
        for prof in product.get("profiles") or ():
            genres.update(mapping.get(prof, ()))
    defaults = (module_set or {}).get("genre_chunk_defaults") or GENRE_CHUNK_DEFAULTS
    if not genres:
        return int(defaults.get("argument", GENRE_CHUNK_DEFAULTS["argument"]))
    return max(int(defaults.get(g, GENRE_CHUNK_DEFAULTS.get(g, 10000))) for g in genres)


def templates(state, source=None):
    data = bundled() if legacy(state) else module_data(state)
    product = state["product"]
    result = {
        "profiles": {k: data["profiles"][k] for k in product["profiles"]},
        "genres": {g: data["genres"][g] for g in genres_for(state, source)},
    }
    if product["object"] == "person":
        result["person_voices"] = data["person_voices"]
    return result


def entry_types(state, source=None):
    data = bundled() if legacy(state) else module_data(state)
    return {o for g in genres_for(state, source) for o in data["genres"][g]["objects"]} | {"other"}


# ---- intake: body boundary, issues, smart chunking and positions that map back to chapter/page/timecode

HEADING = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+\S.*|第[0-9一二三四五六七八九十百千零〇两]+[章节回卷篇部集讲].*|卷[0-9一二三四五六七八九十百千零〇]+.*"
    r"|(?:Chapter|CHAPTER|Part|PART|Book|BOOK)[ \t]+[0-9IVXLCivxlc]+\b.*)$",
    re.M,
)
PAGE = re.compile(r"\[(?:p\.?|page|页)[ \t]*(\d+)\]|^[ \t]*[-—][ \t]*(\d+)[ \t]*[-—][ \t]*$", re.I | re.M)
TIMECODE = re.compile(r"(?<!\d)(\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2})(?!\d)")


def smart_chunks(body: str, limit: int):
    """Complete, contiguous Unicode ranges; prefer heading boundaries, then blank lines, then newlines."""
    if limit <= 0:
        raise ContractError("chunk limit must be positive")
    n = len(body)
    start = 0
    while start < n:
        if start + limit >= n:
            yield start, n, body[start:n]
            break
        end = None
        lo = max(start + 1, start + int(limit * 0.65))
        hi = min(n, start + int(limit * 1.10))
        if lo < hi:
            target = start + limit
            nl = body.find("\n", hi)
            scan_end = n if nl < 0 else min(n, nl + 1)
            candidates = [m.start() for m in HEADING.finditer(body, lo, scan_end) if lo <= m.start() <= hi and start < m.start() < n]
            if candidates:
                end = min(candidates, key=lambda pos: (abs(pos - target), pos))
        if end is None:
            idx = body.rfind("\n\n", start + limit // 2, start + limit)
            if idx > start:
                end = idx + 2
        if end is None:
            idx = body.rfind("\n", start + limit // 2, start + limit)
            if idx > start:
                end = idx + 1
        if end is None:
            end = start + limit
        yield start, end, body[start:end]
        start = end


def body_range(body, boundary):
    if not boundary:
        return 0, len(body)
    start = boundary.get("start", 0)
    end = boundary.get("end", len(body))
    if boundary.get("start_marker"):
        start = body.find(boundary["start_marker"])
        if start < 0:
            raise ContractError("body start marker not found")
    if boundary.get("end_marker"):
        end = body.find(boundary["end_marker"], start)
        if end < 0:
            raise ContractError("body end marker not found")
    if not 0 <= start < end <= len(body):
        raise ContractError("empty or invalid declared body range")
    return start, end


def position_index(body):
    headings = [(m.start(), m.group(0).strip()[:80]) for m in HEADING.finditer(body)]
    pages = [(m.start(), int(m.group(1) or m.group(2))) for m in PAGE.finditer(body)]
    feeds = [i for i, ch in enumerate(body) if ch == "\f"]
    return {"headings": headings, "pages": pages, "feeds": feeds, "newlines": [i for i, ch in enumerate(body) if ch == "\n"]}


def locate(body, index, start, end):
    """Automatic position reference; exact quotations stay optional."""
    lines = index["newlines"]
    result = {"lines": [bisect.bisect_left(lines, start) + 1, bisect.bisect_left(lines, max(start, end - 1)) + 1]}
    heads = index["headings"]
    before = bisect.bisect_right([p for p, _ in heads], start) - 1
    inside = [h for p, h in heads if start <= p < end]
    prefix = [heads[before][1]] if before >= 0 and heads[before][0] < start else []
    if len(inside) <= 60:
        sampled = inside
    else:
        sampled = [inside[(i * (len(inside) - 1)) // 59] for i in range(60)]
    if prefix or sampled:
        result["headings"] = prefix + sampled
    marks = index["pages"]
    i = bisect.bisect_right([p for p, _ in marks], start) - 1
    if i >= 0:
        result["page"] = marks[i][1]
    elif index["feeds"]:
        result["page"] = bisect.bisect_left(index["feeds"], start) + 1
    codes = TIMECODE.findall(body[start:end])
    if codes:
        result["timecodes"] = [codes[0], codes[-1]]
    return result


def source_issues(body):
    found = []
    if "\ufffd" in body:
        found.append(f"replacement characters: {body.count(chr(0xfffd))} (possible OCR/encoding loss)")
    controls = sum(1 for ch in body if ord(ch) < 32 and ch not in "\n\r\t\f")
    if controls:
        found.append(f"control characters: {controls}")
    return found


# ---- packets, catalog, entry stats and primary-context回源

def compact(result):
    return {k: result[k] for k in ("covered_units", "findings", "conflicts", "limitations", "open_connections") if k in result}


def output_of(root, state, tid):
    return read_json(Path(root) / state["tasks"][tid]["output"])["result"]


def source_meta(state, uid):
    unit = state["units"][uid]
    source = next(s for s in state["sources"] if s["id"] == unit["source"])
    return source, {k: v for k, v in source.items() if k not in {"path", "snapshot"}}


def _read_snapshot_cached(snap_path: Path) -> str:
    snap_path = Path(snap_path)
    st = snap_path.stat()
    key = (str(snap_path.resolve()), st.st_mtime_ns, st.st_size, st.st_ino)
    with _SNAPSHOT_LOCK:
        hit = _SNAPSHOT_CACHE.get(key)
        if hit is not None:
            _SNAPSHOT_CACHE.move_to_end(key)
            return hit
    body = snap_path.read_text(encoding="utf-8")
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE[key] = body
        _SNAPSHOT_CACHE.move_to_end(key)
        while len(_SNAPSHOT_CACHE) > _SNAPSHOT_CACHE_MAX:
            _SNAPSHOT_CACHE.popitem(last=False)
    return body


def source_text(root, state, uid):
    unit = state["units"][uid]
    source = next(s for s in state["sources"] if s["id"] == unit["source"])
    body = _read_snapshot_cached(Path(root) / source["snapshot"])
    value = body[unit["start"]:unit["end"]]
    if digest(value.encode()) != unit["sha256"]:
        raise ContractError("source snapshot changed")
    return value


def review_ids(model):
    ids = [c["id"] for c in model["capabilities"]] + [e["id"] for e in model["examples"]]
    if model.get("schema_version") == MODEL_SCHEMA_V2:
        ids += [x["id"] for x in model.get("episodes", [])] + [x["id"] for x in model.get("habits", [])]
        ids += ["PROFILE"] if model.get("profile") else []
    return ids


def target_evidence(model):
    caps = {c["id"]: list(c["evidence"]) for c in model["capabilities"]}
    out = dict(caps)
    for e in model["examples"]:
        out[e["id"]] = sorted({u for c in e["capabilities"] for u in caps.get(c, [])})
    if model.get("schema_version") == MODEL_SCHEMA_V2:
        for x in model.get("episodes", []) + model.get("habits", []):
            out[x["id"]] = list(x["evidence"])
        if model.get("profile"):
            out["PROFILE"] = list(model["profile"]["evidence"])
    return out


def _target_unit_sets(model):
    """Per-target full evidence and primary evidence (examples/episodes inherit 100% of linked capabilities)."""
    caps_all = {c["id"]: list(c["evidence"]) for c in model["capabilities"]}
    caps_prim = {c["id"]: list(c.get("primary_evidence") or c["evidence"]) for c in model["capabilities"]}
    all_ev = dict(caps_all)
    prim_ev = dict(caps_prim)
    for e in model["examples"]:
        all_ev[e["id"]] = sorted({u for cid in e["capabilities"] for u in caps_all.get(cid, [])})
        prim_ev[e["id"]] = sorted({u for cid in e["capabilities"] for u in caps_prim.get(cid, [])})
    if model.get("schema_version") == MODEL_SCHEMA_V2:
        for ep in model.get("episodes", []):
            all_ev[ep["id"]] = sorted(set(ep["evidence"]) | {u for cid in ep["capabilities"] for u in caps_all.get(cid, [])})
            prim_ev[ep["id"]] = sorted(set(ep["evidence"]) | {u for cid in ep["capabilities"] for u in caps_prim.get(cid, [])})
        for h in model.get("habits", []):
            all_ev[h["id"]] = list(h["evidence"])
            prim_ev[h["id"]] = list(h["evidence"])
        if model.get("profile"):
            all_ev["PROFILE"] = list(model["profile"]["evidence"])
            prim_ev["PROFILE"] = list(model["profile"]["evidence"])
    return all_ev, prim_ev


def cited_units(model):
    return sorted({u for units in target_evidence(model).values() for u in units})


def audit_summary(root, state):
    t = state["tasks"].get("audit")
    if not t or t["status"] != "done":
        return None
    result = output_of(root, state, "audit")
    return {k: result.get(k) for k in ("verdict", "failed_units", "gaps", "sample")}


def build_unit_catalog(root, state) -> list[dict]:
    """Compact catalog covering every unit in state['units']; never drops or truncates units."""
    catalog = []
    for uid, unit in state["units"].items():
        locator = unit.get("locator") or {}
        read_res = output_of(root, state, uid) if _done(state, uid, root) else {}
        voices: dict[str, int] = {}
        realities: dict[str, int] = {}
        for entry in read_res.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            voice = entry.get("voice")
            if voice:
                voices[voice] = voices.get(voice, 0) + 1
            reality = entry.get("reality")
            if reality:
                realities[reality] = realities.get(reality, 0) + 1
        summary = re.sub(r"\s+", " ", read_res.get("findings") or "").strip()[:120]
        catalog.append({
            "id": uid,
            "source": unit["source"],
            "headings": list(locator.get("headings") or [])[:3],
            "lines": locator.get("lines"),
            "voices": dict(sorted(voices.items())),
            "realities": dict(sorted(realities.items())),
            "risk_flags": list(read_res.get("risk_flags") or []),
            "summary": summary,
        })
    return catalog


def summarize_merge_entries(root, state, dep_tids) -> dict:
    """Aggregate voice/reality/type counts and risk units from underlying read entries."""
    covered = []
    seen = set()
    for dep in dep_tids:
        if _done(state, dep, root):
            res = output_of(root, state, dep)
            for uid in res.get("covered_units", []):
                if uid not in seen:
                    seen.add(uid)
                    covered.append(uid)
        elif dep in state["units"] and dep not in seen:
            seen.add(dep)
            covered.append(dep)
    voice_counts: dict[str, int] = {}
    reality_counts: dict[str, int] = {}
    type_counts: dict[str, int] = {}
    risk_units = []
    for uid in covered:
        if not _done(state, uid, root):
            continue
        res = output_of(root, state, uid)
        for entry in res.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            v = entry.get("voice")
            if v:
                voice_counts[v] = voice_counts.get(v, 0) + 1
            r = entry.get("reality")
            if r:
                reality_counts[r] = reality_counts.get(r, 0) + 1
            et = entry.get("type")
            if et:
                type_counts[et] = type_counts.get(et, 0) + 1
        if res.get("risk_flags"):
            risk_units.append(uid)
    return {
        "voice_counts": dict(sorted(voice_counts.items())),
        "reality_counts": dict(sorted(reality_counts.items())),
        "type_counts": dict(sorted(type_counts.items())),
        "risk_units": risk_units,
    }


def _head_tail_excerpt(raw: str, limit: int) -> tuple[str, bool]:
    if limit <= 0:
        return "", bool(raw)
    if len(raw) <= limit:
        return raw, False
    marker = "\n...[excerpt truncated]...\n"
    if limit <= len(marker) + 20:
        return raw[:limit], True
    usable = limit - len(marker)
    head = usable // 2
    tail = usable - head
    return raw[:head] + marker + raw[len(raw) - tail:], True


def _build_primary_context(root, state, plan: dict) -> dict:
    """Resolve primary_evidence units from plan with strict head/tail budget ceiling."""
    primary_uids = []
    seen = set()
    for cap in plan.get("capabilities", []):
        for uid in cap.get("primary_evidence") or cap.get("evidence") or []:
            if uid in state["units"] and uid not in seen:
                seen.add(uid)
                primary_uids.append(uid)
    if not primary_uids:
        return {}
    total_budget = max(256, int(part_limit(state) * 0.45))
    remaining = total_budget - 2
    ctx = {}
    for idx, uid in enumerate(primary_uids):
        left = len(primary_uids) - idx
        slot = max(0, remaining // left)
        read_res = output_of(root, state, uid) if _done(state, uid, root) else {}
        entries = list(read_res.get("entries") or [])
        findings = read_res.get("findings") or ""
        locator = state["units"][uid].get("locator")
        raw = source_text(root, state, uid)

        # Ensure metadata (locator + findings + entries) fits within the per-unit slot.
        base_item = {"locator": locator, "findings": findings, "entries": entries, "text": "", "truncated": False}
        while entries and size(uid) + size(base_item) + 16 > slot:
            entries = entries[: max(0, len(entries) // 2)]
            base_item["entries"] = entries
        if size(uid) + size(base_item) + 16 > slot and findings:
            keep = max(0, slot - (size(uid) + size({**base_item, "findings": ""}) + 24))
            findings = findings[:keep]
            base_item["findings"] = findings

        meta_size = size(uid) + size(base_item) + 4
        text_cap = max(0, slot - meta_size - 16)
        excerpt, truncated = _head_tail_excerpt(raw, text_cap)
        item = {"locator": locator, "findings": findings, "entries": entries, "text": excerpt, "truncated": truncated}
        while excerpt and size(uid) + size(item) + 4 > slot:
            excess = (size(uid) + size(item) + 4) - slot
            text_cap = max(0, len(excerpt) - max(excess, 32))
            excerpt, truncated = _head_tail_excerpt(raw, text_cap)
            item["text"] = excerpt
            item["truncated"] = truncated
        ctx[uid] = item
        remaining = max(0, remaining - (size(uid) + size(item) + 4))
    return ctx


def _legacy_packet(root, state, tid, prompt):
    t = state["tasks"][tid]
    data = {
        "schema_version": "book-production/1",
        "task_id": tid,
        "stage": t["kind"],
        "instruction": prompt,
        "product": state["product"],
        "feedback": t.get("feedback"),
        "inputs": {},
    }
    for dep in (["synthesize"] if t["kind"] == "review" else t["deps"]):
        data["inputs"][dep] = output_of(root, state, dep)
    if t["kind"] == "read":
        data["source_unit"] = {"id": tid, **state["units"][tid], "text": source_text(root, state, tid)}
        data["source_metadata"] = source_meta(state, tid)[1]
    elif t["kind"] == "review":
        model = data["inputs"]["synthesize"]
        uids = sorted({u for c in model["capabilities"] for u in c["evidence"]})
        data["source_units"] = {uid: source_text(root, state, uid) for uid in uids}
        data["sources"] = [{k: v for k, v in s.items() if k not in {"path", "snapshot"}} for s in state["sources"]]
        data["reading_findings"] = {uid: output_of(root, state, uid) for uid in state["units"]}
    elif t["kind"] == "synthesize":
        data["source_units"] = list(state["units"])
        data["output_schema"] = MODEL_SCHEMA
    return data


def _packet_v2(root, state, tid, t, kind, module):
    """Assemble v2 packet with invariant prefix keys strictly before variable payload."""
    source, meta = (source_meta(state, tid) if kind == "read" else (None, None))
    # --- invariant prefix (stable across tasks of same stage/source for prompt prefix caching)
    data = {
        "schema_version": "book-production/1",
        "instruction": module["instruction"],
        "module": {k: module[k] for k in ("version", "contract", "examples", "failure_handling")},
        "output_contract": output_contract(state, kind),
        "templates": templates(state, source) if kind == "read" else templates(state),
    }
    if kind == "read":
        data["entry_types"] = sorted(entry_types(state, source))
    data["product"] = state["product"]
    if kind == "read":
        data["source_metadata"] = meta
    if kind == "synthesize":
        data["schema_features"] = ["primary_evidence", "quotes"]

    # --- variable payload
    data["task_id"] = tid
    data["stage"] = kind
    data["feedback"] = t.get("feedback")

    if kind == "read":
        data["source_unit"] = {"id": tid, **state["units"][tid], "text": source_text(root, state, tid)}
        data["inputs"] = {}
    elif kind == "merge":
        data["inputs"] = {dep: compact(output_of(root, state, dep)) for dep in t["deps"]}
        data["entry_stats"] = summarize_merge_entries(root, state, t["deps"])
    elif kind == "audit-part":
        data["inputs"] = {}
        data["items"] = {
            uid: {
                "text": source_text(root, state, uid),
                "locator": state["units"][uid].get("locator"),
                "reading": output_of(root, state, uid),
            }
            for uid in t["items"]
        }
    elif kind == "synthesize-plan":
        data["inputs"] = {dep: compact(output_of(root, state, dep)) for dep in t["deps"] if dep != "audit"}
        data["unit_catalog"] = build_unit_catalog(root, state)
        data["source_units"] = list(state["units"])
        data["audit"] = audit_summary(root, state)
    elif kind == "synthesize":
        data["inputs"] = {
            dep: compact(output_of(root, state, dep))
            for dep in t["deps"]
            if dep not in {"audit", "synthesize-plan"}
        }
        has_plan = "synthesize-plan" in t["deps"] and _done(state, "synthesize-plan", root)
        plan = output_of(root, state, "synthesize-plan") if has_plan else None
        if plan is not None:
            data["plan"] = plan
        data["unit_catalog"] = build_unit_catalog(root, state)
        if plan is not None:
            data["primary_context"] = _build_primary_context(root, state, plan)
        data["source_units"] = list(state["units"])
        data["audit"] = audit_summary(root, state)
        data["output_schema"] = MODEL_SCHEMA_V2
    elif kind in {"review", "review-part"}:
        model = output_of(root, state, "synthesize")
        data["inputs"] = {"synthesize": model}
        data["sources"] = [{k: v for k, v in s.items() if k not in {"path", "snapshot"}} for s in state["sources"]]
        cited = set(cited_units(model))
        units = list(state["units"]) if kind == "review" else t["items"]
        data["source_units"] = {uid: source_text(root, state, uid) for uid in units if uid in cited}
        data["reading_findings"] = {uid: compact(output_of(root, state, uid)) for uid in units}
        data["decision_ids"] = review_ids(model) if kind == "review" else t["assigned"]
        if kind == "review-part":
            data["assigned"] = t["assigned"]
        data["audit"] = audit_summary(root, state)
    elif kind == "review-target":
        model = output_of(root, state, "synthesize")
        data["inputs"] = {"synthesize": model}
        data["sources"] = [{k: v for k, v in s.items() if k not in {"path", "snapshot"}} for s in state["sources"]]
        finding_uids = list(t.get("items") or [])
        primary_uids = list(t.get("primary_items") if t.get("primary_items") is not None else finding_uids)
        data["source_units"] = {}
        data["reading_findings"] = {uid: compact(output_of(root, state, uid)) for uid in finding_uids}
        data["decision_ids"] = list(t["assigned"])
        data["assigned"] = list(t["assigned"])
        data["audit"] = audit_summary(root, state)
        # Budget-protected raw source loading for primary_items (protects 100K serial units).
        if primary_uids:
            raw_map = {uid: source_text(root, state, uid) for uid in primary_uids}
            ceiling = part_limit(state, single=True)
            overhead = size(data)
            if overhead + size(raw_map) <= ceiling:
                data["source_units"] = raw_map
            else:
                avail = max(0, ceiling - overhead - 32)
                remaining = avail
                fitted = {}
                for idx, uid in enumerate(primary_uids):
                    left = len(primary_uids) - idx
                    slot = max(0, remaining // left)
                    raw = raw_map[uid]
                    cap = max(0, slot - size(uid) - 16)
                    excerpt, _ = _head_tail_excerpt(raw, cap)
                    while excerpt and size(uid) + size(excerpt) + 8 > slot:
                        excess = (size(uid) + size(excerpt) + 8) - slot
                        cap = max(0, len(excerpt) - max(excess, 32))
                        excerpt, _ = _head_tail_excerpt(raw, cap)
                    fitted[uid] = excerpt
                    remaining = max(0, remaining - (size(uid) + size(excerpt) + 8))
                data["source_units"] = fitted
    elif kind == "review-coverage":
        model = output_of(root, state, "synthesize")
        data["inputs"] = {"synthesize": model}
        data["sources"] = [{k: v for k, v in s.items() if k not in {"path", "snapshot"}} for s in state["sources"]]
        units = list(t.get("items") if t.get("items") is not None else state["units"])
        data["reading_findings"] = {uid: compact(output_of(root, state, uid)) for uid in units}
        data["audit"] = audit_summary(root, state)
    return data


def packet(root, state, tid):
    t = state["tasks"][tid]
    kind = t["kind"]
    module = stage_module(state, kind)
    if "legacy_instruction" in module:
        return _legacy_packet(root, state, tid, module["legacy_instruction"] or "")
    if is_v2_modules(state):
        return _packet_v2(root, state, tid, t, kind, module)
    data = {
        "schema_version": "book-production/1",
        "task_id": tid,
        "stage": kind,
        "instruction": module["instruction"],
        "module": {k: module[k] for k in ("version", "contract", "examples", "failure_handling")},
        "output_contract": OUTPUT[kind],
        "product": state["product"],
        "feedback": t.get("feedback"),
        "inputs": {},
    }
    if kind == "read":
        source, meta = source_meta(state, tid)
        data["templates"] = templates(state, source)
        data["source_unit"] = {"id": tid, **state["units"][tid], "text": source_text(root, state, tid)}
        data["source_metadata"] = meta
        data["entry_types"] = sorted(entry_types(state, source))
        return data
    data["templates"] = templates(state)
    if kind == "merge":
        data["inputs"] = {dep: compact(output_of(root, state, dep)) for dep in t["deps"]}
    elif kind == "audit-part":
        data["items"] = {
            uid: {
                "text": source_text(root, state, uid),
                "locator": state["units"][uid].get("locator"),
                "reading": output_of(root, state, uid),
            }
            for uid in t["items"]
        }
    elif kind == "synthesize":
        data["inputs"] = {dep: compact(output_of(root, state, dep)) for dep in t["deps"] if dep != "audit"}
        data["source_units"] = list(state["units"])
        data["audit"] = audit_summary(root, state)
        data["output_schema"] = MODEL_SCHEMA if legacy(state) else MODEL_SCHEMA_V2
        if legacy(state):
            data["output_contract"] = MODEL_SCHEMA
    elif kind in {"review", "review-part"}:
        model = output_of(root, state, "synthesize")
        data["inputs"] = {"synthesize": model}
        data["sources"] = [{k: v for k, v in s.items() if k not in {"path", "snapshot"}} for s in state["sources"]]
        cited = set(cited_units(model))
        units = list(state["units"]) if kind == "review" else t["items"]
        data["reading_findings"] = {uid: compact(output_of(root, state, uid)) for uid in units}
        data["source_units"] = {uid: source_text(root, state, uid) for uid in units if uid in cited}
        data["decision_ids"] = review_ids(model) if kind == "review" else t["assigned"]
        data["audit"] = audit_summary(root, state)
        if kind == "review-part":
            data["assigned"] = t["assigned"]
    return data


# ---- result contracts

def _executor(executor):
    for field in ("session_id", "host", "model"):
        text(executor.get(field), f"executor.{field}")


def _generator_sessions(root, state, kinds=("read", "merge", "synthesize-plan", "synthesize"), only=None):
    sessions = set()
    for tid, t in state["tasks"].items():
        if t["status"] == "done" and t["kind"] in kinds and (only is None or tid in only):
            sessions.add(read_json(Path(root) / t["output"])["executor"]["session_id"])
    return sessions


def _repairs(state, model, value):
    strings([r.get("problem") for r in value] or ["-"], "repairs.problem")
    caps = set(review_ids(model)) if model else set()
    merges = {tid for tid, t in state["tasks"].items() if t["kind"] == "merge"}
    for item in value:
        stage = item.get("stage")
        if stage not in REPAIR_STAGES:
            raise ContractError("repair stage must be read/merge/synthesize")
        targets = strings(item.get("targets"), "repairs.targets", allow_empty=True)
        allowed = {"read": set(state["units"]), "merge": merges, "synthesize": caps}[stage]
        if not set(targets) <= allowed:
            raise ContractError(f"repair targets unknown for {stage}")


def _repairs_v2(state, model, value):
    caps = set(review_ids(model)) if model else set()
    merges = {tid for tid, t in state["tasks"].items() if t["kind"] == "merge"}
    units = set(state["units"])
    for item in value:
        if not isinstance(item, dict):
            raise ContractError("repair item must be an object")
        text(item.get("problem"), "repairs.problem")
        stage = item.get("stage")
        if stage not in REPAIR_STAGES:
            raise ContractError("repair stage must be read/merge/synthesize")
        targets = strings(item.get("targets"), "repairs.targets", allow_empty=True)
        allowed = {"read": units, "merge": merges, "synthesize": caps}[stage]
        if not set(targets) <= allowed:
            raise ContractError(f"repair targets unknown for {stage}")
        category = item.get("category")
        if category not in REPAIR_CATEGORIES:
            raise ContractError(f"unknown repair category: {category!r}")
        severity = item.get("severity")
        if severity not in SEVERITIES:
            raise ContractError(f"unknown repair severity: {severity!r}")
        if category in BLOCKING_CATEGORIES and severity != "blocking":
            raise ContractError(f"blocking repair category {category!r} cannot be downgraded to advisory")


def _validate_synthesize_plan(state, result):
    if result.get("schema_version") != "synthesize-plan/1":
        raise ContractError("synthesize-plan must use synthesize-plan/1")
    for field in ("description", "core"):
        text(result.get(field), field)
    for field in ("uses", "inputs", "limits"):
        strings(result.get(field), field)
    procedures = result.get("procedures")
    if not isinstance(procedures, dict):
        raise ContractError("procedures object required")
    text(procedures.get("reason"), "procedures.reason")
    if procedures.get("status") != "not_applicable":
        raise ContractError("executable procedures must use the existing cangjie/four-gate route")

    unit_ids = set(state["units"])
    profiles = set(state["product"].get("profiles") or ())
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, list) or not capabilities:
        raise ContractError("synthesize-plan requires non-empty capabilities")
    cap_ids = set()
    for cap in capabilities:
        if not isinstance(cap, dict):
            raise ContractError("capability plan must be an object")
        cid = slug(cap.get("id"))
        if cid in cap_ids:
            raise ContractError(f"duplicate capability id: {cid}")
        cap_ids.add(cid)
        if cap.get("kind") not in KINDS or cap.get("epistemic_status") not in {"explicit", "reconstructed"}:
            raise ContractError(f"{cid}: unsupported kind or unresolved capability")
        for field in ("name", "trigger"):
            text(cap.get(field), f"{cid}.{field}")
        for field in ("actions", "conditions", "changes", "evidence"):
            strings(cap.get(field), f"{cid}.{field}")
        if not set(cap["evidence"]) <= unit_ids:
            raise ContractError(f"{cid}: unknown source units")
        primary = strings(cap.get("primary_evidence"), f"{cid}.primary_evidence")
        if not set(primary) <= set(cap["evidence"]):
            raise ContractError(f"{cid}.primary_evidence: must be subset of evidence")
        if cap.get("voice") not in VOICES:
            raise ContractError(f"{cid}: voice attribution required")
        if cap.get("reality") not in REALITY:
            raise ContractError(f"{cid}: reality boundary required")

    taken = set(cap_ids)
    planned_examples = result.get("planned_examples")
    if not isinstance(planned_examples, list) or not planned_examples:
        raise ContractError("planned_examples list required")
    for item in planned_examples:
        if not isinstance(item, dict):
            raise ContractError("planned_examples item must be an object")
        eid = slug(item.get("id"))
        if eid in taken:
            raise ContractError(f"duplicate planned_example id: {eid}")
        taken.add(eid)
        refs = strings(item.get("capabilities"), f"{eid}.capabilities")
        if not set(refs) <= cap_ids:
            raise ContractError(f"{eid}: unknown capability")
        text(item.get("focus"), f"{eid}.focus")

    planned_episodes = result.get("planned_episodes")
    planned_habits = result.get("planned_habits")
    if not isinstance(planned_episodes, list) or not isinstance(planned_habits, list):
        raise ContractError("planned_episodes and planned_habits lists required")
    if "thought" in profiles and (not planned_episodes or not planned_habits):
        raise ContractError("thought purpose requires planned_episodes and planned_habits")
    for item in planned_episodes:
        if not isinstance(item, dict):
            raise ContractError("planned_episodes item must be an object")
        eid = slug(item.get("id"))
        if eid in taken:
            raise ContractError(f"duplicate planned_episode id: {eid}")
        taken.add(eid)
        refs = strings(item.get("capabilities"), f"{eid}.capabilities")
        if not set(refs) <= cap_ids:
            raise ContractError(f"{eid}: unknown capability")
        ev = strings(item.get("evidence"), f"{eid}.evidence")
        if not set(ev) <= unit_ids:
            raise ContractError(f"{eid}: unknown source units")
    for item in planned_habits:
        if not isinstance(item, dict):
            raise ContractError("planned_habits item must be an object")
        hid = slug(item.get("id"))
        if hid in taken:
            raise ContractError(f"duplicate planned_habit id: {hid}")
        taken.add(hid)
        text(item.get("name"), f"{hid}.name")
        ev = strings(item.get("evidence"), f"{hid}.evidence")
        if not set(ev) <= unit_ids:
            raise ContractError(f"{hid}: unknown source units")

    needs_profile = result.get("needs_profile")
    if not isinstance(needs_profile, bool):
        raise ContractError("needs_profile must be a boolean")
    if "expression" in profiles and not needs_profile:
        raise ContractError("expression purpose requires needs_profile=True")


def _validate_graded_review(root, state, tid, t, kind, result, executor):
    if executor["session_id"] in _generator_sessions(root, state):
        raise ContractError("review session must be independent of all generators")
    model = output_of(root, state, "synthesize")
    blocking_issues = strings(result.get("blocking_issues"), "blocking_issues", allow_empty=True)
    strings(result.get("advisory_notes"), "advisory_notes", allow_empty=True)
    text(result.get("coverage_assessment"), "coverage_assessment")
    repairs = result.get("repairs")
    if not isinstance(repairs, list):
        raise ContractError("repairs list required (empty when nothing to repair)")
    _repairs_v2(state, model, repairs)
    blocking_repairs = [r for r in repairs if r["severity"] == "blocking"]

    if kind == "review-coverage":
        if "decisions" in result or "verdict" in result:
            raise ContractError("review-coverage must not include decisions or verdict")
        return

    expected = set(review_ids(model)) if kind == "review" else set(t["assigned"])
    decisions = result.get("decisions", {})
    if not isinstance(decisions, dict) or set(decisions) != expected:
        raise ContractError("review must cover each capability and example")
    for key, value in decisions.items():
        if not isinstance(value, dict) or value.get("verdict") not in {"pass", "fail"}:
            raise ContractError(f"invalid review verdict: {key}")
        text(value.get("reason"), f"{key}.reason")
        if value["verdict"] == "pass":
            if any(r["stage"] == "synthesize" and key in r["targets"] for r in blocking_repairs):
                raise ContractError(f"pass decision for {key} conflicts with blocking repair")
        elif value["verdict"] == "fail":
            if not blocking_repairs and not blocking_issues:
                raise ContractError(f"fail decision for {key} requires a blocking repair or blocking_issue")

    if kind == "review":
        failing = (
            bool(blocking_issues)
            or any(v["verdict"] != "pass" for v in decisions.values())
            or bool(blocking_repairs)
        )
        if result.get("verdict") not in {"pass", "fail"} or (result["verdict"] == "pass" and failing):
            raise ContractError("review aggregate conflicts with decisions")


def validate_result(root, state, tid, result, executor):
    t = state["tasks"][tid]
    kind = t["kind"]
    _executor(executor)
    module = stage_module(state, kind)
    old = "legacy_instruction" in module
    if kind in {"read", "merge"}:
        strings(result.get("covered_units"), "covered_units")
        expected = {tid} if kind == "read" else set()
        if kind == "merge":
            for dep in t["deps"]:
                expected.update(output_of(root, state, dep)["covered_units"])
        if set(result["covered_units"]) != expected:
            raise ContractError("reading/merge must account for every assigned unit")
        text(result.get("findings"), "findings")
        strings(result.get("limitations"), "limitations", allow_empty=True)
        strings(result.get("open_connections"), "open_connections", allow_empty=True)
        if old:
            return
        if kind == "merge":
            strings(result.get("conflicts"), "conflicts", allow_empty=True)
            return
        allowed = entry_types(state, source_meta(state, tid)[0])
        entries = result.get("entries")
        if not isinstance(entries, list):
            raise ContractError("typed entries list required (may be empty)")
        for entry in entries:
            if entry.get("type") not in allowed:
                raise ContractError(f"entry type not in selected templates: {entry.get('type')}")
            text(entry.get("content"), "entry.content")
            if entry.get("voice") not in VOICES or entry.get("status") not in ENTRY_STATUS or entry.get("reality") not in REALITY:
                raise ContractError("entry voice/status/reality required")
        if not set(strings(result.get("risk_flags"), "risk_flags", allow_empty=True)) <= set(RISK_FLAGS):
            raise ContractError("unknown risk flag")
        if is_v2_modules(state):
            strings(result.get("chapter_coverage"), "chapter_coverage", allow_empty=True)
    elif kind == "audit-part":
        if executor["session_id"] in _generator_sessions(root, state, ("read",), set(t["items"])):
            raise ContractError("audit session must be independent of the sampled readers")
        decisions = result.get("decisions", {})
        if set(decisions) != set(t["items"]):
            raise ContractError("audit must decide every sampled unit")
        for uid, value in decisions.items():
            if value.get("verdict") not in {"pass", "fail"}:
                raise ContractError(f"invalid audit verdict: {uid}")
            text(value.get("reason"), f"{uid}.reason")
            problems = strings(value.get("problems"), f"{uid}.problems", allow_empty=value["verdict"] == "pass")
            if not set(problems) <= set(AUDIT_PROBLEMS):
                raise ContractError("unknown audit problem")
        text(result.get("notes"), "notes")
    elif kind == "synthesize-plan":
        _validate_synthesize_plan(state, result)
    elif kind == "synthesize":
        expected = MODEL_SCHEMA if old or legacy(state) else MODEL_SCHEMA_V2
        if result.get("schema_version") != expected:
            raise ContractError(f"synthesis must use {expected}")
        validate_model(result, state["units"], state["product"]["profiles"])
    elif kind in {"review", "review-part", "review-target", "review-coverage"}:
        if features(state).get("graded_review") or kind in {"review-target", "review-coverage"}:
            _validate_graded_review(root, state, tid, t, kind, result, executor)
            return
        if executor["session_id"] in _generator_sessions(root, state):
            raise ContractError("review session must be independent of all generators")
        model = output_of(root, state, "synthesize")
        expected = set(review_ids(model)) if kind == "review" else set(t["assigned"])
        decisions = result.get("decisions", {})
        if set(decisions) != expected:
            raise ContractError("review must cover each capability and example")
        for key, value in decisions.items():
            if value.get("verdict") not in {"pass", "fail"}:
                raise ContractError(f"invalid review verdict: {key}")
            text(value.get("reason"), f"{key}.reason")
        strings(result.get("issues"), "issues", allow_empty=True)
        text(result.get("coverage_assessment"), "coverage_assessment")
        if not old:
            if not isinstance(result.get("repairs"), list):
                raise ContractError("repairs list required (empty when nothing to repair)")
            _repairs(state, model, result["repairs"])
        if kind == "review":
            failing = result["issues"] or any(v["verdict"] != "pass" for v in decisions.values()) or result.get("repairs")
            if result.get("verdict") not in {"pass", "fail"} or (result["verdict"] == "pass" and failing):
                raise ContractError("review aggregate conflicts with decisions")


# ---- budget layout: split oversized merge/review/audit work into independent parts

def part_limit(state, single=False):
    policy = state["policy"]
    limits = [policy.get("max_input_chars", 250000)]
    if not single:
        limits.append(policy.get("part_input_chars", DEFAULT_PART_CHARS))
    host = state.get("host_limits", {}).get("max_input_chars") or policy.get("host_max_input_chars")
    if host:
        limits.append(host)
    return int(min(limits) * (0.98 if single else 0.95))


def size(value):
    return len(json.dumps(value, ensure_ascii=False))


def _pack(order, cost, base, limit):
    parts, current, used = [], [], base
    for uid in order:
        if current and used + cost[uid] > limit:
            parts.append(current)
            current, used = [], base
        current.append(uid)
        used += cost[uid]
    if current:
        parts.append(current)
    return parts


def _apply(state, stage, parts, stage_deps, mode, extra=None):
    tasks = state["tasks"]
    prefix = f"{stage}-part-"
    wanted = {}
    for i, spec in enumerate(parts, 1):
        wanted[f"{prefix}{i:03}"] = spec
    for pid, spec in wanted.items():
        current = tasks.get(pid)
        if not (
            current
            and current["deps"] == spec["deps"]
            and current.get("items") == spec["items"]
            and current.get("assigned") == spec.get("assigned")
        ):
            tasks[pid] = {
                "kind": f"{stage}-part",
                "deps": spec["deps"],
                "status": "queued",
                "attempts": 0,
                "items": spec["items"],
                **({"assigned": spec["assigned"]} if "assigned" in spec else {}),
            }
    for pid in [k for k in tasks if k.startswith(prefix) and k not in wanted]:
        del tasks[pid]
    t = tasks[stage]
    if t["deps"] != stage_deps or t.get("mode", "model") != mode:
        keep = {k: t[k] for k in ("accepted_gaps",) if k in t}
        tasks[stage] = {"kind": stage, "deps": stage_deps, "status": "queued", "attempts": 0, "mode": mode, **keep, **(extra or {})}


def layout(root, state):
    if is_v2_modules(state):
        _layout_merge(root, state)
    if features(state).get("audit"):
        if is_v2_modules(state):
            _layout_audit_v2(root, state)
        else:
            _layout_audit(root, state)
    if "review" in state["tasks"]:
        if features(state).get("two_track_review"):
            _layout_review_v2(root, state)
        else:
            _layout_review(root, state)


def _done(state, tid, root):
    t = state["tasks"].get(tid)
    return bool(t and t["status"] == "done" and t.get("output") and (Path(root) / t["output"]).exists())


def _layout_merge(root, state):
    """Budget-aware dynamic pre-merge: split oversized merge fan-in into merge-pre-* subtasks."""
    tasks = state["tasks"]
    single_lim = part_limit(state, single=True)
    part_lim = part_limit(state)
    changed = False
    created_parts = list(state.get("layout", {}).get("merge", {}).get("parts", []))
    splits = dict(state.get("layout", {}).get("merge", {}).get("splits", {}))

    for _ in range(8):
        step_changed = False
        for tid in dependency_order(tasks):
            t = tasks[tid]
            if t["kind"] != "merge" or t["status"] in {"done", "running"} or len(t["deps"]) <= 2:
                continue
            if any(not _done(state, d, root) for d in t["deps"]):
                continue
            pkt_chars = size(packet(root, state, tid))
            if pkt_chars <= single_lim:
                continue

            deps = list(t["deps"])
            probe_tasks = dict(tasks)
            probe_tasks[tid] = {**t, "deps": []}
            base = size(packet(root, {**state, "tasks": probe_tasks}, tid))
            cost = {d: size(d) + size(compact(output_of(root, state, d))) + 12 for d in deps}
            groups = _pack(deps, cost, base, part_lim)
            if len(groups) < 2:
                mid = max(1, len(deps) // 2)
                groups = [deps[:mid], deps[mid:]]
            elif all(len(g) == 1 for g in groups):
                # Even individual deps exceed part_lim; pair 2-by-2 so fan-in strictly shrinks without looping.
                groups = [deps[i : i + 2] for i in range(0, len(deps), 2)]

            new_deps = []
            prefix = f"merge-pre-{tid}-"
            # Reuse any already-created merge-pre-* task with identical deps (never recreate done pre-merges).
            existing_by_deps = {
                tuple(v["deps"]): k
                for k, v in tasks.items()
                if k.startswith(prefix) and v.get("kind") == "merge"
            }
            next_idx = 1
            for group in groups:
                if len(group) == 1:
                    new_deps.append(group[0])
                    continue
                key_deps = tuple(group)
                if key_deps in existing_by_deps:
                    pid = existing_by_deps[key_deps]
                else:
                    while f"{prefix}{next_idx:02}" in tasks:
                        next_idx += 1
                    pid = f"{prefix}{next_idx:02}"
                    next_idx += 1
                    tasks[pid] = {
                        "kind": "merge",
                        "deps": list(group),
                        "status": "queued",
                        "attempts": 0,
                        "pre_merge_for": tid,
                    }
                if pid not in created_parts:
                    created_parts.append(pid)
                new_deps.append(pid)

            if new_deps != t["deps"]:
                t["deps"] = new_deps
                if t.get("blocked"):
                    t.pop("blocked", None)
                    t["status"] = "queued"
                splits[tid] = {"deps": new_deps, "packet_chars": pkt_chars}
                changed = True
                step_changed = True
        if not step_changed:
            break

    if changed:
        key = digest({"parts": created_parts, "splits": splits, "part_limit": part_lim})
        state.setdefault("layout", {})["merge"] = {
            "key": key,
            "mode": "pre-merge",
            "parts": created_parts,
            "splits": splits,
            "part_limit": part_lim,
        }


def target_fingerprints(root, state, model) -> dict[str, str]:
    """Dependency-closed content fingerprints for incremental review targets."""
    tasks = state["tasks"]
    mod_hash = digest(stage_module(state, "review-target"))
    fps: dict[str, str] = {}
    for c in model["capabilities"]:
        fps[c["id"]] = digest({
            "obj": c,
            "reads": {u: tasks[u].get("output_hash") for u in c["evidence"]},
            "mod": mod_hash,
        })
    for e in model["examples"]:
        fps[e["id"]] = digest({
            "obj": e,
            "caps": {cid: fps[cid] for cid in e["capabilities"]},
            "mod": mod_hash,
        })
    if model.get("schema_version") == MODEL_SCHEMA_V2:
        for ep in model.get("episodes", []):
            fps[ep["id"]] = digest({
                "obj": ep,
                "caps": {cid: fps[cid] for cid in ep["capabilities"]},
                "reads": {u: tasks[u].get("output_hash") for u in ep["evidence"]},
                "mod": mod_hash,
            })
        for h in model.get("habits", []):
            fps[h["id"]] = digest({
                "obj": h,
                "reads": {u: tasks[u].get("output_hash") for u in h["evidence"]},
                "mod": mod_hash,
            })
        if model.get("profile"):
            fps["PROFILE"] = digest({
                "obj": model["profile"],
                "reads": {u: tasks[u].get("output_hash") for u in model["profile"]["evidence"]},
                "mod": mod_hash,
            })
    return fps


def _model_top_hash(model: dict) -> str:
    """Hash top-level model fields and sorted review target IDs for anti-bypass checks."""
    return digest({
        "description": model.get("description"),
        "core": model.get("core"),
        "uses": model.get("uses"),
        "inputs": model.get("inputs"),
        "limits": model.get("limits"),
        "procedures": model.get("procedures"),
        "profile": model.get("profile"),
        "target_ids": sorted(review_ids(model)),
    })


def _coverage_key(state, model=None, root=None) -> str:
    tasks = state["tasks"]
    if model is None:
        synth = tasks.get("synthesize") or {}
        if synth.get("status") == "done" and synth.get("output"):
            out_path = Path(root) / synth["output"] if root is not None else Path(synth["output"])
            if out_path.is_file():
                try:
                    model = read_json(out_path).get("result")
                except (ContractError, OSError, KeyError, AttributeError):
                    model = None
    payload = {
        "reads": {u: tasks[u].get("output_hash") for u in state["units"]},
        "mod": digest(stage_module(state, "review-coverage")),
    }
    if isinstance(model, dict):
        payload["top_hash"] = _model_top_hash(model)
        payload["target_ids"] = sorted(review_ids(model))
    return digest(payload)


def _layout_review_v2(root, state):
    """Two-track decoupled + dependency-closed incremental review layout (R1 + R3)."""
    tasks = state["tasks"]
    if not _done(state, "synthesize", root):
        return
    if any(not _done(state, u, root) for u in state["units"]):
        return
    reads = {u: tasks[u].get("output_hash") for u in state["units"]}
    model = output_of(root, state, "synthesize")
    all_ids = review_ids(model)
    cur_top_hash = _model_top_hash(model)
    cache = state.get("review_cache", {})
    prev_ids = set(
        cache.get("target_ids")
        if cache.get("target_ids") is not None
        else (cache.get("last_evidence") or cache.get("targets") or {})
    )
    deleted_ids = sorted(prev_ids - set(all_ids))
    top_changed = bool(cache.get("top_hash") and cache["top_hash"] != cur_top_hash)
    had_global_blocking = bool(cache.get("had_global_blocking"))
    synth_hash = tasks["synthesize"].get("output_hash")
    key = digest({
        "v": 2,
        "synthesize": synth_hash,
        "reads": reads,
        "part": part_limit(state),
        "single": part_limit(state, True),
        "modules": [digest(stage_module(state, k)) for k in ("review-target", "review-coverage")],
        "cache_targets": {k: v.get("fp") for k, v in cache.get("targets", {}).items()},
        "cache_coverage": {k: cache.get("coverage", {}).get(k) for k in ("key", "passed")},
        "last_blocking_units": sorted(cache.get("last_blocking_units", [])),
        "top_hash": cur_top_hash,
        "cache_top_hash": cache.get("top_hash"),
        "deleted_ids": deleted_ids,
        "had_global_blocking": had_global_blocking,
        "last_passed_synth_hash": cache.get("last_passed_synth_hash"),
    })
    record = state.setdefault("layout", {}).get("review")
    if record and record.get("key") == key and all(p in tasks for p in record.get("parts", [])):
        return
    if tasks["review"]["status"] == "done":
        return

    fps = target_fingerprints(root, state, model)
    all_ev, prim_ev = _target_unit_sets(model)

    cache = state.setdefault("review_cache", {})
    cached_targets = cache.setdefault("targets", {})
    cached_coverage = cache.setdefault("coverage", {})
    incremental = bool(features(state).get("incremental_review"))
    if incremental and cached_targets:
        dirty_set = {
            tid
            for tid in all_ids
            if tid not in cached_targets
            or cached_targets[tid].get("fp") != fps[tid]
            or cached_targets[tid].get("decision", {}).get("verdict") != "pass"
        }
    else:
        dirty_set = set(all_ids)
    full_fallback = (
        (not incremental)
        or (not cached_targets)
        or top_changed
        or had_global_blocking
        or (len(all_ids) > 0 and len(dirty_set) > 0.5 * len(all_ids))
    )
    cov_key = _coverage_key(state, model)
    need_coverage = (
        full_fallback
        or bool(deleted_ids)
        or (not cached_coverage.get("passed"))
        or (cached_coverage.get("key") != cov_key)
    )
    # Hard invariant: a changed synthesis output can NEVER pass with zero review tasks.
    if not dirty_set and not need_coverage and synth_hash != cache.get("last_passed_synth_hash"):
        full_fallback = True
        need_coverage = True
    if full_fallback:
        dirty_set = set(all_ids)
        need_coverage = True
    is_incremental_round = incremental and not full_fallback and bool(cached_targets)

    # Track A: capability-closure clusters (every dirty target belongs to exactly one cluster).
    cap_ids = [c["id"] for c in model["capabilities"]]
    clusters_by_cap = {cid: ([cid] if cid in dirty_set else []) for cid in cap_ids}
    for e in model["examples"]:
        eid = e["id"]
        if eid not in dirty_set:
            continue
        anchor = next((c for c in e["capabilities"] if c in dirty_set and c in clusters_by_cap), e["capabilities"][0])
        clusters_by_cap[anchor].append(eid)
    if model.get("schema_version") == MODEL_SCHEMA_V2:
        for ep in model.get("episodes", []):
            epid = ep["id"]
            if epid not in dirty_set:
                continue
            anchor = next((c for c in ep["capabilities"] if c in dirty_set and c in clusters_by_cap), ep["capabilities"][0])
            clusters_by_cap[anchor].append(epid)

    clusters = [members for members in clusters_by_cap.values() if members]
    if model.get("schema_version") == MODEL_SCHEMA_V2:
        for h in model.get("habits", []):
            if h["id"] in dirty_set:
                clusters.append([h["id"]])
        if model.get("profile") and "PROFILE" in dirty_set:
            clusters.append(["PROFILE"])

    unit_order = list(state["units"])
    unit_rank = {u: i for i, u in enumerate(unit_order)}
    finding_cost = {}
    raw_cost = {}

    def _f_cost(uid):
        if uid not in finding_cost:
            finding_cost[uid] = size(uid) + size(compact(output_of(root, state, uid))) + 8
        return finding_cost[uid]

    def _r_cost(uid):
        if uid not in raw_cost:
            raw_cost[uid] = size(uid) + size(source_text(root, state, uid)) + 8
        return raw_cost[uid]

    last_ev = cache.get("last_evidence", {})
    prev_reads = cache.get("read_hashes", {})
    last_blocking = set(cache.get("last_blocking_units", []))

    def _cluster_units(assigned):
        f_set = {u for tid in assigned for u in all_ev.get(tid, []) if u in unit_rank}
        p_set = {u for tid in assigned for u in prim_ev.get(tid, []) if u in unit_rank}
        f_list = sorted(f_set, key=unit_rank.__getitem__)
        p_list = sorted(p_set, key=unit_rank.__getitem__)
        if is_incremental_round:
            added = {
                u
                for tid in assigned
                for u in all_ev.get(tid, [])
                if u in unit_rank and u not in set(last_ev.get(tid, []))
            }
            changed_reads = {u for u in f_list if tasks[u].get("output_hash") != prev_reads.get(u)}
            inc = [u for u in f_list if u in (added | changed_reads | last_blocking)]
            p_list = inc if inc else (p_list[:2] if p_list else f_list[:2])
        return f_list, p_list

    # Measure Track A base packet overhead.
    probe = dict(tasks)
    probe["review-target-000"] = {
        "kind": "review-target",
        "deps": ["synthesize"],
        "status": "queued",
        "attempts": 0,
        "items": [],
        "primary_items": [],
        "assigned": all_ids,
    }
    target_base = size(packet(root, {**state, "tasks": probe}, "review-target-000"))
    limit = part_limit(state)

    # Greedily pack clusters into Track A parts within part_limit, with 100K budget protection.
    buckets = []
    cur_assigned, cur_f, cur_p = [], set(), set()
    for cl in clusters:
        cl_f, cl_p = _cluster_units(cl)
        cand_f = cur_f | set(cl_f)
        cand_p = cur_p | set(cl_p)
        cand_size = target_base + sum(_f_cost(u) for u in cand_f) + sum(_r_cost(u) for u in cand_p)
        if cur_assigned and cand_size > limit:
            buckets.append((cur_assigned, sorted(cur_f, key=unit_rank.__getitem__), sorted(cur_p, key=unit_rank.__getitem__)))
            cur_assigned, cur_f, cur_p = list(cl), set(cl_f), set(cl_p)
        else:
            cur_assigned.extend(cl)
            cur_f = cand_f
            cur_p = cand_p
    if cur_assigned:
        buckets.append((cur_assigned, sorted(cur_f, key=unit_rank.__getitem__), sorted(cur_p, key=unit_rank.__getitem__)))

    target_specs = {}
    for i, (assigned, f_list, p_list) in enumerate(buckets, 1):
        # 100K budget protection: keep all evidence in reading_findings; fit high-priority primary raw texts within limit.
        f_total = sum(_f_cost(u) for u in f_list)
        fitted_p = []
        used = target_base + f_total
        for u in p_list:
            rc = _r_cost(u)
            if used + rc <= limit:
                fitted_p.append(u)
                used += rc
        if not fitted_p and p_list:
            # Even one primary unit exceeds limit; keep top unit and let packet() excerpt it safely within budget.
            fitted_p = p_list[:1]
        items = sorted(set(f_list) | set(fitted_p), key=unit_rank.__getitem__)
        pid = f"review-target-{i:03}"
        target_specs[pid] = {
            "kind": "review-target",
            "deps": ["synthesize"] + items,
            "items": items,
            "primary_items": fitted_p,
            "assigned": assigned,
        }

    # Track B: full-book reading_findings coverage (never loads source_units); skipped when cache is valid.
    coverage_specs = {}
    if need_coverage:
        probe_cov = dict(tasks)
        probe_cov["review-coverage-000"] = {
            "kind": "review-coverage",
            "deps": ["synthesize"],
            "status": "queued",
            "attempts": 0,
            "items": [],
        }
        cov_base = size(packet(root, {**state, "tasks": probe_cov}, "review-coverage-000"))
        cov_cost = {u: _f_cost(u) for u in unit_order}
        cov_groups = _pack(unit_order, cov_cost, cov_base, limit) or [[]]
        for i, items in enumerate(cov_groups, 1):
            pid = f"review-coverage-{i:03}"
            coverage_specs[pid] = {
                "kind": "review-coverage",
                "deps": ["synthesize"] + items,
                "items": items,
            }

    if not target_specs and not coverage_specs and synth_hash != cache.get("last_passed_synth_hash"):
        raise ContractError("review layout produced zero tasks for unverified synthesis")

    # Reconcile tasks idempotently.
    wanted = {**target_specs, **coverage_specs}
    for pid, spec in wanted.items():
        current = tasks.get(pid)
        spec_read_hashes = {u: tasks[u].get("output_hash") for u in spec["items"]}
        if not (
            current
            and current.get("kind") == spec["kind"]
            and current["deps"] == spec["deps"]
            and current.get("items") == spec["items"]
            and current.get("assigned") == spec.get("assigned")
            and current.get("primary_items") == spec.get("primary_items")
            and current.get("synth_hash") == synth_hash
            and current.get("item_hashes") == spec_read_hashes
        ):
            tasks[pid] = {
                "kind": spec["kind"],
                "deps": spec["deps"],
                "status": "queued",
                "attempts": 0,
                "items": spec["items"],
                "synth_hash": synth_hash,
                "item_hashes": spec_read_hashes,
                **({"assigned": spec["assigned"]} if "assigned" in spec else {}),
                **({"primary_items": spec["primary_items"]} if "primary_items" in spec else {}),
            }
    for pid in [k for k in tasks if k.startswith(("review-part-", "review-target-", "review-coverage-")) and k not in wanted]:
        del tasks[pid]

    target_names = list(target_specs)
    coverage_names = list(coverage_specs)
    stage_deps = (target_names + coverage_names) or ["synthesize"]
    rev = tasks["review"]
    if rev["deps"] != stage_deps or rev.get("mode", "model") != "python" or rev.get("status") == "failed":
        tasks["review"] = {"kind": "review", "deps": stage_deps, "status": "queued", "attempts": 0, "mode": "python"}

    state["layout"]["review"] = {
        "key": key,
        "mode": "two-track",
        "parts": target_names + coverage_names,
        "target_parts": target_names,
        "coverage_parts": coverage_names,
        "reused_targets": sorted(set(all_ids) - dirty_set),
        "coverage_reused": not need_coverage,
        "full_fallback": full_fallback,
        "part_limit": limit,
    }


def _layout_review(root, state):
    tasks = state["tasks"]
    if not _done(state, "synthesize", root):
        return  # keep the current layout; dependency status makes parts stale
    reads = {u: tasks[u].get("output_hash") for u in state["units"]}
    key = digest({
        "synthesize": tasks["synthesize"].get("output_hash"),
        "reads": reads,
        "single": part_limit(state, True),
        "part": part_limit(state),
        "modules": [digest(stage_module(state, k)) for k in ("review", "review-part")],
    })
    record = state.setdefault("layout", {}).get("review")
    if record and record.get("key") == key and all(p in tasks for p in record.get("parts", [])):
        return
    if tasks["review"]["status"] == "done" or any(not _done(state, u, root) for u in state["units"]):
        return  # never re-layout a completed stage; refresh decides whether it is stale
    model = output_of(root, state, "synthesize")
    single = packet(root, state, "review")
    if size(single) <= part_limit(state, True):
        _apply(state, "review", [], ["synthesize"], "model")
        state["layout"]["review"] = {"key": key, "mode": "single", "parts": [], "packet_chars": size(single)}
        return
    cited = set(cited_units(model))
    cost = {}
    for uid in state["units"]:
        cost[uid] = size(uid) * 2 + size(compact(output_of(root, state, uid))) + 8
        if uid in cited:
            cost[uid] += size(source_text(root, state, uid)) + size(uid) + 4
    probe = dict(tasks)
    base_task = {
        "kind": "review-part",
        "deps": ["synthesize"],
        "status": "queued",
        "attempts": 0,
        "items": [],
        "assigned": review_ids(model),
    }
    probe["review-part-000"] = base_task
    base = size(packet(root, {**state, "tasks": probe}, "review-part-000"))
    groups = _pack(list(state["units"]), cost, base, part_limit(state))
    evidence = target_evidence(model)
    parts = []
    for items in groups:
        members = set(items)
        assigned = [c["id"] for c in model["capabilities"] if members & set(evidence[c["id"]])]
        parts.append({"deps": ["synthesize"] + items, "items": items, "assigned": assigned})
    for target in review_ids(model):
        if any(target == c["id"] for c in model["capabilities"]):
            continue
        units = evidence.get(target) or []
        home = next((p for p in parts if set(p["items"]) & set(units)), parts[-1])
        home["assigned"].append(target)
    for cap in model["capabilities"]:
        if not any(cap["id"] in p["assigned"] for p in parts):
            parts[-1]["assigned"].append(cap["id"])
    _apply(state, "review", parts, [f"review-part-{i:03}" for i in range(1, len(parts) + 1)], "python")
    state["layout"]["review"] = {
        "key": key,
        "mode": "parts",
        "parts": [f"review-part-{i:03}" for i in range(1, len(parts) + 1)],
        "packet_chars": size(single),
        "part_limit": part_limit(state),
    }


def select_sample(root, state):
    """Stratified, seeded selection the extractor cannot steer; plus risk flags and repair expansions."""
    units = list(state["units"])
    n = len(units)
    k = min(n, max(10, math.ceil(0.1 * n)))
    seed = state["source_snapshot_hash"]
    strata = {}
    by_source = {}
    for uid in units:
        by_source.setdefault(state["units"][uid]["source"], []).append(uid)
    for source, members in by_source.items():
        for i, uid in enumerate(members):
            strata.setdefault((source, int(10 * i / len(members))), []).append(uid)
    queues = [sorted(v, key=lambda u: digest(seed + u)) for _, v in sorted(strata.items())]
    base = []
    while len(base) < k:
        for queue in queues:
            if queue and len(base) < k:
                base.append(queue.pop(0))
    flagged = [u for u in units if u not in base and output_of(root, state, u).get("risk_flags")]
    flagged = sorted(flagged, key=lambda u: digest(seed + u))[: math.ceil(k / 2)]
    expanded = [u for u in state.get("audit", {}).get("expanded", []) if u not in base and u not in flagged]
    return {
        "rule": "stratified by source and position decile, seeded by source snapshot; size min(N, max(10, ceil(0.1*N))); "
        "plus up to ceil(k/2) risk-flagged units; plus failed units and neighbours after repair",
        "N": n,
        "k": k,
        "seed": seed,
        "base": sorted(base),
        "flagged": flagged,
        "expanded": expanded,
    }


def _audit_unit_cached(state, uid, mod_hash) -> bool:
    entry = state.get("audit", {}).get("passed_units", {}).get(uid)
    if not isinstance(entry, dict):
        return False
    return (
        entry.get("read_hash") == state["tasks"][uid].get("output_hash")
        and entry.get("module_hash") == mod_hash
        and isinstance(entry.get("decision"), dict)
        and entry["decision"].get("verdict") == "pass"
    )


def _layout_audit_v2(root, state):
    """Stable-bin audit layout with passed-unit cache and isolated audit-expand-* bins."""
    tasks = state["tasks"]
    reads = [u for u in state["units"]]
    if any(not _done(state, u, root) for u in reads):
        return
    mod_hash = digest(stage_module(state, "audit-part"))
    passed_units = state.setdefault("audit", {}).setdefault("passed_units", {})
    passed_keys = {u: (v.get("read_hash"), v.get("module_hash")) for u, v in passed_units.items()}
    key = digest({
        "v": 2,
        "reads": {u: tasks[u].get("output_hash") for u in reads},
        "part": part_limit(state),
        "expanded": state.get("audit", {}).get("expanded", []),
        "passed": passed_keys,
        "module": mod_hash,
    })
    record = state.setdefault("layout", {}).get("audit")
    if record and record.get("key") == key and all(p in tasks for p in record.get("parts", [])):
        return
    if tasks["audit"]["status"] == "done":
        return

    sample = select_sample(root, state)
    primary_order = [u for u in sample["base"] + sample["flagged"] if not _audit_unit_cached(state, u, mod_hash)]
    expand_order = [u for u in sample["expanded"] if not _audit_unit_cached(state, u, mod_hash)]

    all_pending = primary_order + expand_order
    cost = {u: size(source_text(root, state, u)) + size(output_of(root, state, u)) + size(u) * 2 + 64 for u in all_pending}
    probe = dict(tasks)
    probe["audit-part-000"] = {"kind": "audit-part", "deps": [], "status": "queued", "attempts": 0, "items": []}
    base = size(packet(root, {**state, "tasks": probe}, "audit-part-000"))
    limit = part_limit(state)

    primary_groups = _pack(primary_order, cost, base, limit) if primary_order else []
    expand_groups = _pack(expand_order, cost, base, limit) if expand_order else []

    wanted = {}
    primary_names = []
    for i, items in enumerate(primary_groups, 1):
        pid = f"audit-part-{i:03}"
        primary_names.append(pid)
        wanted[pid] = {"deps": items, "items": items}
    expand_names = []
    for i, items in enumerate(expand_groups, 1):
        pid = f"audit-expand-{i:03}"
        expand_names.append(pid)
        wanted[pid] = {"deps": items, "items": items}

    for pid, spec in wanted.items():
        current = tasks.get(pid)
        spec_read_hashes = {u: tasks[u].get("output_hash") for u in spec["items"]}
        if not (
            current
            and current["deps"] == spec["deps"]
            and current.get("items") == spec["items"]
            and current.get("item_hashes") == spec_read_hashes
        ):
            tasks[pid] = {
                "kind": "audit-part",
                "deps": spec["deps"],
                "status": "queued",
                "attempts": 0,
                "items": spec["items"],
                "item_hashes": spec_read_hashes,
            }
    for pid in [k for k in tasks if k.startswith(("audit-part-", "audit-expand-")) and k not in wanted]:
        del tasks[pid]

    names = primary_names + expand_names
    t = tasks["audit"]
    if t["deps"] != names or t.get("mode", "model") != "python" or t.get("status") == "failed":
        keep = {k: t[k] for k in ("accepted_gaps",) if k in t}
        tasks["audit"] = {"kind": "audit", "deps": names, "status": "queued", "attempts": 0, "mode": "python", **keep}

    state.setdefault("audit", {})["sample"] = sample
    state["layout"]["audit"] = {
        "key": key,
        "mode": "stable-parts",
        "parts": names,
        "primary_parts": primary_names,
        "expand_parts": expand_names,
        "part_limit": limit,
    }


def _layout_audit(root, state):
    tasks = state["tasks"]
    reads = [u for u in state["units"]]
    if any(not _done(state, u, root) for u in reads):
        return
    key = digest({
        "reads": {u: tasks[u].get("output_hash") for u in reads},
        "part": part_limit(state),
        "expanded": state.get("audit", {}).get("expanded", []),
        "module": digest(stage_module(state, "audit-part")),
    })
    record = state.setdefault("layout", {}).get("audit")
    if record and record.get("key") == key and all(p in tasks for p in record.get("parts", [])):
        return
    if tasks["audit"]["status"] == "done":
        return
    sample = select_sample(root, state)
    order = sample["base"] + sample["flagged"] + sample["expanded"]
    cost = {u: size(source_text(root, state, u)) + size(output_of(root, state, u)) + size(u) * 2 + 64 for u in order}
    probe = dict(tasks)
    probe["audit-part-000"] = {"kind": "audit-part", "deps": [], "status": "queued", "attempts": 0, "items": []}
    base = size(packet(root, {**state, "tasks": probe}, "audit-part-000"))
    groups = _pack(order, cost, base, part_limit(state))
    parts = [{"deps": items, "items": items} for items in groups]
    names = [f"audit-part-{i:03}" for i in range(1, len(parts) + 1)]
    _apply(state, "audit", parts, names, "python")
    state.setdefault("audit", {})["sample"] = sample
    state["layout"]["audit"] = {"key": key, "parts": names, "part_limit": part_limit(state)}


# ---- deterministic aggregation and L1 materials

def aggregate_review(root, state):
    if features(state).get("two_track_review") or features(state).get("graded_review"):
        return _aggregate_review_v2(root, state)
    model = output_of(root, state, "synthesize")
    parts = state["tasks"]["review"]["deps"]
    decisions, issues, repairs, coverage = {}, [], [], []
    for pid in parts:
        result = output_of(root, state, pid)
        for key, value in result["decisions"].items():
            current = decisions.setdefault(key, {"verdict": "pass", "reasons": []})
            current["reasons"].append(f"[{pid}] {value['reason']}")
            if value["verdict"] == "fail":
                current["verdict"] = "fail"
        issues += [f"[{pid}] {v}" for v in result["issues"]]
        repairs += [r for r in result.get("repairs", []) if r not in repairs]
        coverage.append(f"[{pid}] {result['coverage_assessment']}")
    missing = set(review_ids(model)) - set(decisions)
    if missing:
        raise ContractError(f"review parts left targets undecided: {sorted(missing)}")
    final = {k: {"verdict": v["verdict"], "reason": "；".join(v["reasons"])} for k, v in decisions.items()}
    verdict = "pass" if not issues and not repairs and all(v["verdict"] == "pass" for v in final.values()) else "fail"
    return {
        "verdict": verdict,
        "decisions": final,
        "issues": issues,
        "repairs": repairs,
        "coverage_assessment": "\n".join(coverage),
        "parts": parts,
        "aggregation": "script: any part fail => fail",
    }


def _aggregate_review_v2(root, state):
    model = output_of(root, state, "synthesize")
    all_ids = review_ids(model)
    fps = target_fingerprints(root, state, model)
    tasks = state["tasks"]
    parts = [
        pid
        for pid in tasks["review"]["deps"]
        if pid in tasks and tasks[pid]["kind"] in {"review-target", "review-coverage", "review-part"}
    ]
    target_parts = [pid for pid in parts if tasks[pid]["kind"] in {"review-target", "review-part"}]
    coverage_parts = [pid for pid in parts if tasks[pid]["kind"] == "review-coverage"]

    decisions = {}
    blocking_issues = []
    advisory_notes = []
    repairs = []
    coverage_notes = []
    cov_blocking = False

    for pid in target_parts:
        result = output_of(root, state, pid)
        for key, value in result["decisions"].items():
            current = decisions.setdefault(key, {"verdict": "pass", "reasons": []})
            current["reasons"].append(f"[{pid}] {value['reason']}")
            if value["verdict"] == "fail":
                current["verdict"] = "fail"
        blocking_issues += [f"[{pid}] {v}" for v in result.get("blocking_issues", [])]
        advisory_notes += [f"[{pid}] {v}" for v in result.get("advisory_notes", [])]
        repairs += [r for r in result.get("repairs", []) if r not in repairs]
        coverage_notes.append(f"[{pid}] {result['coverage_assessment']}")

    for pid in coverage_parts:
        result = output_of(root, state, pid)
        b_iss = result.get("blocking_issues", [])
        b_rep = [r for r in result.get("repairs", []) if r.get("severity") == "blocking"]
        if b_iss or b_rep:
            cov_blocking = True
        blocking_issues += [f"[{pid}] {v}" for v in b_iss]
        advisory_notes += [f"[{pid}] {v}" for v in result.get("advisory_notes", [])]
        repairs += [r for r in result.get("repairs", []) if r not in repairs]
        coverage_notes.append(f"[{pid}] {result['coverage_assessment']}")

    # Reuse cached decisions for targets not re-run, with strict fingerprint tamper check.
    synth_hash = tasks["synthesize"].get("output_hash")
    cache = state.setdefault("review_cache", {})
    cached_targets = cache.setdefault("targets", {})
    cached_coverage = cache.setdefault("coverage", {})
    if not parts and synth_hash != cache.get("last_passed_synth_hash"):
        raise ContractError("cannot pass changed synthesis without running any review part")
    reused_targets = []
    for tid in all_ids:
        if tid in decisions:
            continue
        entry = cached_targets.get(tid)
        if not entry:
            raise ContractError(f"review parts left target undecided: {tid}")
        if entry.get("fp") != fps[tid]:
            raise ContractError(f"cached review fingerprint mismatch for {tid}")
        dec = entry.get("decision")
        if not isinstance(dec, dict) or dec.get("verdict") != "pass":
            raise ContractError(f"cannot reuse non-pass cached review decision for {tid}")
        decisions[tid] = {"verdict": "pass", "reasons": [f"[cached] {dec['reason']}"]}
        reused_targets.append(tid)

    # Verify or reuse coverage cache when two-track review skipped Track B.
    cov_key = _coverage_key(state, model)
    coverage_reused = False
    if features(state).get("two_track_review") and not coverage_parts:
        if cached_coverage.get("passed") is not True or cached_coverage.get("key") != cov_key:
            raise ContractError("review-coverage cache missing or fingerprint mismatch")
        coverage_reused = True
        if cached_coverage.get("assessment"):
            coverage_notes.append(f"[cached-coverage] {cached_coverage['assessment']}")

    if cache.get("had_global_blocking") and (
        reused_targets or not target_parts or (features(state).get("two_track_review") and not coverage_parts)
    ):
        raise ContractError("previous round had global blocking issue; full review required")

    final = {k: {"verdict": v["verdict"], "reason": "；".join(v["reasons"])} for k, v in decisions.items()}
    blocking_repairs = [r for r in repairs if r.get("severity") == "blocking"]
    advisory_repairs = [r for r in repairs if r.get("severity") == "advisory"]

    backlog = state.setdefault("review_backlog", [])
    for r in advisory_repairs:
        entry = {"type": "repair", **r}
        if entry not in backlog:
            backlog.append(entry)
    for note in advisory_notes:
        entry = {"type": "note", "note": note}
        if entry not in backlog:
            backlog.append(entry)

    verdict = (
        "pass"
        if not blocking_issues and not blocking_repairs and all(v["verdict"] == "pass" for v in final.values())
        else "fail"
    )

    # Persist verified cache entries for subsequent incremental rounds.
    blocking_synth_targets = {tid for r in blocking_repairs if r.get("stage") == "synthesize" for tid in r.get("targets", [])}
    for tid in all_ids:
        if final[tid]["verdict"] == "pass" and tid not in blocking_synth_targets:
            cached_targets[tid] = {"fp": fps[tid], "decision": final[tid]}
        else:
            cached_targets.pop(tid, None)
    for old_tid in [k for k in cached_targets if k not in fps]:
        cached_targets.pop(old_tid, None)
    all_ev, _ = _target_unit_sets(model)
    cache["last_evidence"] = {tid: list(all_ev.get(tid, [])) for tid in all_ids}
    cache["read_hashes"] = {u: tasks[u].get("output_hash") for u in state["units"]}
    cache["top_hash"] = _model_top_hash(model)
    cache["target_ids"] = sorted(all_ids)
    cache["last_synth_hash"] = synth_hash
    failed_targets = {tid for tid, v in final.items() if v["verdict"] != "pass"}
    unattached_blocking = bool(
        (blocking_issues and not failed_targets)
        or any(not r.get("targets") for r in blocking_repairs)
        or cov_blocking
    )
    cache["had_global_blocking"] = False if verdict == "pass" else unattached_blocking
    if verdict == "pass":
        cache["last_passed_synth_hash"] = synth_hash
    if coverage_parts:
        cov_text = "\n".join(n for n in coverage_notes if any(n.startswith(f"[{p}]") for p in coverage_parts))
        cache["coverage"] = {"key": cov_key, "passed": not cov_blocking, "assessment": cov_text}

    return {
        "verdict": verdict,
        "decisions": final,
        "blocking_issues": blocking_issues,
        "advisory_notes": advisory_notes,
        "repairs": repairs,
        "blocking_repairs": blocking_repairs,
        "advisory_repairs": advisory_repairs,
        "coverage_assessment": "\n".join(coverage_notes) or "reused cached coverage",
        "parts": parts,
        "reused_targets": sorted(reused_targets),
        "coverage_reused": coverage_reused,
        "aggregation": "script: two-track graded review; any blocking issue/repair or target fail => fail",
    }


def aggregate_audit(root, state):
    t = state["tasks"]["audit"]
    if not is_v2_modules(state):
        decisions = {}
        for pid in t["deps"]:
            decisions.update(output_of(root, state, pid)["decisions"])
        failed = sorted(u for u, v in decisions.items() if v["verdict"] == "fail")
        accepted = set(t.get("accepted_gaps", []))
        gaps = [u for u in failed if u in accepted]
        open_failures = [u for u in failed if u not in accepted]
        verdict = "fail" if open_failures else "pass-with-gaps" if gaps else "pass"
        return {
            "verdict": verdict,
            "failed_units": open_failures,
            "gaps": gaps,
            "decisions": decisions,
            "sample": state.get("audit", {}).get("sample"),
            "parts": t["deps"],
        }

    mod_hash = digest(stage_module(state, "audit-part"))
    audit_state = state.setdefault("audit", {})
    passed_units = audit_state.setdefault("passed_units", {})
    sample = audit_state.get("sample") or {}
    expected_units = sample.get("base", []) + sample.get("flagged", []) + sample.get("expanded", [])
    decisions = {}
    reused_units = []
    for uid in expected_units:
        if _audit_unit_cached(state, uid, mod_hash):
            decisions[uid] = passed_units[uid]["decision"]
            reused_units.append(uid)
    for pid in t["deps"]:
        part_decisions = output_of(root, state, pid)["decisions"]
        for uid, dec in part_decisions.items():
            decisions[uid] = dec
            if uid in reused_units:
                reused_units.remove(uid)
            if dec.get("verdict") == "pass":
                passed_units[uid] = {
                    "read_hash": state["tasks"][uid].get("output_hash"),
                    "module_hash": mod_hash,
                    "decision": dec,
                    "part": pid,
                }
            else:
                passed_units.pop(uid, None)
    missing = set(expected_units) - set(decisions)
    if missing:
        raise ContractError(f"audit parts left sampled units undecided: {sorted(missing)}")
    failed = sorted(u for u, v in decisions.items() if v["verdict"] == "fail")
    accepted = set(t.get("accepted_gaps", []))
    gaps = [u for u in failed if u in accepted]
    open_failures = [u for u in failed if u not in accepted]
    verdict = "fail" if open_failures else "pass-with-gaps" if gaps else "pass"
    return {
        "verdict": verdict,
        "failed_units": open_failures,
        "gaps": gaps,
        "decisions": decisions,
        "sample": sample,
        "parts": t["deps"],
        "reused_units": sorted(reused_units),
    }


def write_ledger(root, state):
    root = Path(root)
    tasks = state["tasks"]
    out = root / "l1"
    top = [d for d in tasks["ledger"]["deps"] if d != "audit"]
    overview = ["# Overview（L1 内部材料，不是 Skill）\n"] + [f"## {d}\n\n{output_of(root, state, d)['findings']}" for d in top]
    entries = []
    units = []
    for uid, unit in state["units"].items():
        result = output_of(root, state, uid)
        for i, entry in enumerate(result.get("entries", []), 1):
            entries.append({"id": f"{uid}-e{i:03}", "unit": uid, "locator": unit.get("locator"), **entry})
        units.append({
            "id": uid,
            **{k: unit[k] for k in ("source", "start", "end", "sha256")},
            "locator": unit.get("locator"),
            "read_output_sha256": tasks[uid].get("output_hash"),
            "entries": len(result.get("entries", [])),
            "limitations": result.get("limitations", []),
        })
    excluded = [{"source": s["id"], "ranges": s.get("excluded", [])} for s in state["sources"]]
    ledger = {
        "schema_version": "reading-ledger/1",
        "units": units,
        "excluded": excluded,
        "issues": {s["id"]: s.get("issues", []) for s in state["sources"]},
        "audit": output_of(root, state, "audit") if "audit" in tasks else None,
        "note": "底账记录全部声明正文的实际阅读任务；哈希只绑定内容和位置，不证明理解。",
    }
    out.mkdir(parents=True, exist_ok=True)
    atomic_json(out / "ledger.json", ledger)
    atomic_text(out / "overview.md", "\n\n".join(overview) + "\n")
    atomic_text(out / "entries.jsonl", "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    return {
        "ledger": "l1/ledger.json",
        "overview": "l1/overview.md",
        "entries": "l1/entries.jsonl",
        "units": len(units),
        "typed_entries": len(entries),
        "tier": "L1-material (not a Skill)",
    }


# ---- failure attribution: route a failure to the smallest stage that can repair it

def reset(task):
    task["status"] = "stale"
    task["attempts"] = 0
    for key in ("output_hash", "input_hash", "lease", "not_before", "blocked", "transient", "error"):
        task.pop(key, None)


def repair_rounds(state, origin):
    return state.get("repairs", {}).get(origin, 0)


def route_review_failure(state, result, now):
    """Review repairs go to read/merge/synthesize; synthesis always receives the review."""
    tasks = state["tasks"]
    graded = bool(features(state).get("graded_review"))
    repairs = result.get("repairs") or []
    active_repairs = [r for r in repairs if r.get("severity") == "blocking"] if graded else repairs
    routes = []
    blocking_units = set()
    for item in active_repairs:
        stage, targets = item["stage"], item.get("targets", [])
        if stage == "read":
            blocking_units.update(x for x in targets if x in state["units"])
        if stage == "synthesize":
            continue
        valid = [x for x in targets if x in tasks and tasks[x]["kind"] == stage]
        for tid in valid:
            fb = {"origin": "review", "problem": item["problem"]}
            if graded:
                fb.update(category=item.get("category"), severity=item.get("severity"))
            tasks[tid]["feedback"] = fb
            reset(tasks[tid])
        if valid:
            routes.append({"stage": stage, "targets": valid, "problem": item["problem"]})

    synth = tasks["synthesize"]
    if legacy(state) and "legacy_instruction" in stage_module(state, "synthesize"):
        synth["feedback"] = result
    elif graded:
        for item in active_repairs:
            for uid in _UNIT_ID_RE.findall(item.get("problem", "")):
                if uid in state["units"]:
                    blocking_units.add(uid)
        for iss in result.get("blocking_issues", result.get("issues", [])):
            for uid in _UNIT_ID_RE.findall(iss):
                if uid in state["units"]:
                    blocking_units.add(uid)
        state.setdefault("review_cache", {})["last_blocking_units"] = sorted(blocking_units)
        backlog = list(state.get("review_backlog") or [])
        synth["feedback"] = {
            "origin": "review",
            "blocking_issues": list(result.get("blocking_issues", result.get("issues", []))),
            "failed": {k: v for k, v in result.get("decisions", {}).items() if v["verdict"] != "pass"},
            "repairs": [r for r in active_repairs if r["stage"] == "synthesize"],
            "backlog": backlog,
        }
        if backlog:
            state["review_backlog"] = []
    else:
        synth["feedback"] = {
            "origin": "review",
            "issues": result.get("issues", []),
            "failed": {k: v for k, v in result.get("decisions", {}).items() if v["verdict"] != "pass"},
            "repairs": [r for r in repairs if r["stage"] == "synthesize"],
        }
    reset(synth)
    # In two-stage synthesis, propagate structural/coverage/upstream repairs to synthesize-plan so the
    # synthesis pass is not locked to a broken plan or stale primary_context.
    if "synthesize-plan" in tasks:
        upstream_repaired = any(r["stage"] in {"read", "merge"} for r in routes)
        structural_plan_issue = (
            upstream_repaired
            or bool(result.get("blocking_issues"))
            or bool(result.get("issues"))
            or any(
                r.get("category") in {"core-mechanism-missing", "voice-error", "reality-error", "contradiction"}
                or not r.get("targets")
                for r in active_repairs
            )
        )
        if structural_plan_issue:
            plan_task = tasks["synthesize-plan"]
            plan_task["feedback"] = synth["feedback"]
            reset(plan_task)
            plan_task["cause"] = "repair"
    routes.append({"stage": "synthesize", "targets": [k for k, v in result.get("decisions", {}).items() if v["verdict"] != "pass"]})
    state.setdefault("repairs", {})["review"] = repair_rounds(state, "review") + 1
    return routes


def route_audit_failure(state, result, now):
    tasks = state["tasks"]
    failed = result["failed_units"]
    for uid in failed:
        decision = result["decisions"][uid]
        tasks[uid]["feedback"] = {"origin": "audit", "problems": decision["problems"], "problem": decision["reason"]}
        reset(tasks[uid])
    units = list(state["units"])
    expanded = state.setdefault("audit", {}).setdefault("expanded", [])
    for uid in failed:
        i = units.index(uid)
        for j in (i - 1, i, i + 1):
            if 0 <= j < len(units) and state["units"][units[j]]["source"] == state["units"][uid]["source"] and units[j] not in expanded:
                expanded.append(units[j])
    state.setdefault("repairs", {})["audit"] = repair_rounds(state, "audit") + 1
    return [{"stage": "read", "targets": failed, "problem": "independent sampled audit failed; neighbours added to the next sample"}]
