"""Deterministic pre-collection quality lint gates (Q3) for the production pipeline.

Zero LLM calls, zero network, designed for zero false positives:
- read: placeholder guard, sentence-end truncation, large-unit stub/low-coverage, duplicate entries
- merge: placeholder guard, truncation, child list preservation, covered-unit citation, undercompression
- synthesize / synthesize-detail: placeholder guard, evidence hygiene, explicit & free-text quote/misanchor verification, voice-layer mismatch warning
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable

from book_skill_common import ContractError, qnorm, read_json
from production_common import SYNTH_KINDS
import production_stages as stages

# Placeholder markers: never match bare "略" (avoids false positives on 战略/策略/忽略/简略).
_PLACEHOLDER_RE = re.compile(
    r"未完待续|待续|(?<![A-Za-z])(?:TODO|TBD|FIXME)(?![A-Za-z])"
    r"|（\s*略\s*）|\(\s*略\s*\)|\[\s*略\s*\]|【\s*略\s*】"
)

_UNIT_ID_PART = r"s\d{3}-u\d{4}"
_UNIT_ID_RE = re.compile(_UNIT_ID_PART)
_UNIT_ID_FULL_RE = re.compile(rf"^{_UNIT_ID_PART}$")

_TRAILING_UNIT_REF_RE = re.compile(
    r"(?:\s*(?:"
    rf"\[(?:\s*{_UNIT_ID_PART}(?:\s*[,，、;；~～\-—]\s*{_UNIT_ID_PART})*\s*)\]"
    rf"|（(?:\s*(?:见\s*)?{_UNIT_ID_PART}(?:\s*[,，、;；~～\-—]\s*{_UNIT_ID_PART})*\s*)）"
    rf"|\((?:\s*(?:see\s+|见\s*)?{_UNIT_ID_PART}(?:\s*[,，、;；~～\-—]\s*{_UNIT_ID_PART})*\s*)\)"
    r"))+\s*$"
)

_END_PUNCT = set("。！？；：」』”》）】.!?;:)\"'")
_END_NUMBERING_RE = re.compile(
    r"(?:[0-9]|(?<![A-Za-z])[A-Z]{1,6}|[A-Za-z0-9]+[-_./][A-Za-z0-9]+)$"
)

_EMPTY_OR_NOISE_RE = re.compile(
    r"空白|噪声|噪音|乱码|无可提取|无实质内容|无有效内容|无正文|仅目录|仅为目录|纯目录"
    r"|版权页|无内容|残缺无法读取|blank|empty|noise|garbled|unextractable|no extractable"
    r"|no substantive|boilerplate|table of contents only",
    re.I,
)

_OPEN_CONN_CLOSED_RE = re.compile(
    r"闭合|已接读|已闭环|已收束|已回应|已兑现|已解决|解决|伏笔已收|悬念已揭|\b(?:resolved|closed)\b",
    re.I,
)

_CN_CHAPTER_RE = re.compile(r"^第([0-9一二三四五六七八九十百千零〇两]+)([章节回卷篇部集讲])(.*)$")
_CN_VOLUME_RE = re.compile(r"^卷([0-9一二三四五六七八九十百千零〇两]+)(.*)$")
_EN_CHAPTER_RE = re.compile(r"^(Chapter|Part|Book)[ \t]+([0-9IVXLC]+)\b(.*)$", re.I)
_CN_CHAPTER_RANGE_RE = re.compile(
    r"第([0-9一二三四五六七八九十百千零〇两]+)([章节回卷篇部集讲])?\s*[-~～—至到]\s*第?([0-9一二三四五六七八九十百千零〇两]+)([章节回卷篇部集讲])"
)

_OPEN_TO_CLOSE = {"「": "」", "『": "』", "“": "”"}
_CLOSE_TO_OPEN = {v: k for k, v in _OPEN_TO_CLOSE.items()}

_EXPLICIT_QUOTE_PREFIX_RE = re.compile(
    r"(?:原文(?:中|里)?|原话|原句|书中(?:写|称|说|云|曰|载|道|指出)|原著(?:写|称|说|载)|逐字引用?|直接引用?)"
    r"(?:写道|说道|称|写|说|云|曰|载|道|指出|记|为|是|如|作)?\s*[:：，,]?\s*$"
)

_NON_AUTHOR_VOICES = frozenset({"character", "narrator", "quoted"})

_SYNTH_SKIP_KEYS = frozenset({
    "id", "kind", "epistemic_status", "voice", "reality", "voice_layer",
    "evidence", "primary_evidence", "quotes", "capabilities",
})

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_INT_TO_CN_DIGIT = "零一二三四五六七八九"


def _diag(code: str, stage: str, message: str, target: str | None = None, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "stage": stage, "target": target, "message": message}
    item.update(extra)
    return item


def _report(errors: list[dict[str, Any]], warnings: list[dict[str, Any]]) -> dict[str, Any]:
    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}


def _check_placeholder_text(text: Any, stage: str, target: str, errors: list[dict[str, Any]]) -> None:
    if not isinstance(text, str) or not text:
        return
    match = _PLACEHOLDER_RE.search(text)
    if match:
        marker = match.group(0)
        errors.append(
            _diag(
                "placeholder",
                stage,
                f"字段 {target} 含有未完成占位符「{marker}」",
                target=target,
                marker=marker,
            )
        )


def _check_placeholder_list(items: Any, stage: str, field: str, errors: list[dict[str, Any]]) -> None:
    if not isinstance(items, list):
        return
    for i, item in enumerate(items):
        _check_placeholder_text(item, stage, f"{field}[{i}]", errors)


def _walk_placeholders(value: Any, stage: str, path: str, errors: list[dict[str, Any]]) -> None:
    if isinstance(value, str):
        _check_placeholder_text(value, stage, path, errors)
    elif isinstance(value, dict):
        for k, v in value.items():
            child_path = f"{path}.{k}" if path else str(k)
            _walk_placeholders(v, stage, child_path, errors)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                label = item["id"]
            else:
                label = str(i)
            child_path = f"{path}[{label}]" if path else f"[{label}]"
            _walk_placeholders(item, stage, child_path, errors)


def _check_truncated_findings(findings: Any, stage: str, errors: list[dict[str, Any]]) -> None:
    if not isinstance(findings, str) or not findings.strip():
        return
    tail = _TRAILING_UNIT_REF_RE.sub("", findings.rstrip()).rstrip()
    if len(tail) < 20:
        return
    if tail[-1] in _END_PUNCT or _END_NUMBERING_RE.search(tail):
        return
    errors.append(
        _diag(
            "truncated-findings",
            stage,
            f"findings 疑似在句中截断，末尾片段：「{tail[-16:]}」",
            target="findings",
        )
    )


def _cn_to_int(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    if not token or any(ch not in _CN_DIGITS and ch not in _CN_UNITS for ch in token):
        return None
    if not any(ch in _CN_UNITS for ch in token):
        val = 0
        for ch in token:
            val = val * 10 + _CN_DIGITS[ch]
        return val
    total = 0
    num = 0
    for ch in token:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
        else:
            unit = _CN_UNITS[ch]
            if num == 0 and unit == 10 and total == 0:
                num = 1
            total += num * unit
            num = 0
    return total + num


def _int_to_cn(n: int) -> str | None:
    if n <= 0 or n >= 10000:
        return None
    units = [(1000, "千"), (100, "百"), (10, "十"), (1, "")]
    parts: list[str] = []
    zero_pending = False
    rem = n
    for value, label in units:
        digit = rem // value
        rem %= value
        if digit:
            if zero_pending and parts:
                parts.append("零")
            zero_pending = False
            if value == 10 and digit == 1 and not parts:
                parts.append("十")
            else:
                parts.append(_INT_TO_CN_DIGIT[digit] + label)
        elif parts:
            zero_pending = True
    return "".join(parts)


def _declares_empty_or_noise(limitations: Any) -> bool:
    if not isinstance(limitations, list):
        return False
    joined = "\n".join(x for x in limitations if isinstance(x, str))
    return bool(_EMPTY_OR_NOISE_RE.search(joined))


def _extract_chapter_ranges(text: str) -> list[tuple[int, int, str]]:
    ranges: list[tuple[int, int, str]] = []
    for m in _CN_CHAPTER_RANGE_RE.finditer(text):
        lo = _cn_to_int(m.group(1))
        u1 = m.group(2)
        hi = _cn_to_int(m.group(3))
        u2 = m.group(4)
        if lo is not None and hi is not None and lo <= hi and (not u1 or u1 == u2):
            ranges.append((lo, hi, u2))
    return ranges


def _heading_traced(heading: str, combined: str, combined_lower: str, ranges: list[tuple[int, int, str]]) -> bool:
    clean = re.sub(r"^#+\s*", "", heading.strip())
    if not clean:
        return False
    if len(clean) >= 2 and clean in combined:
        return True
    m = _CN_CHAPTER_RE.match(clean)
    if m:
        raw_num, unit_char, rest = m.group(1), m.group(2), m.group(3)
        if f"第{raw_num}{unit_char}" in combined:
            return True
        n = _cn_to_int(raw_num)
        if n is not None:
            if f"第{n}{unit_char}" in combined:
                return True
            cn = _int_to_cn(n)
            if cn and f"第{cn}{unit_char}" in combined:
                return True
            if re.search(rf"(?<!\d){n}\s*{re.escape(unit_char)}", combined):
                return True
            if any(lo <= n <= hi and uc == unit_char for lo, hi, uc in ranges):
                return True
        title = rest.strip(" ：:—-·.、　")
        if len(title) >= 2 and title in combined:
            return True
        return False
    m = _CN_VOLUME_RE.match(clean)
    if m:
        raw_num, rest = m.group(1), m.group(2)
        if f"卷{raw_num}" in combined:
            return True
        n = _cn_to_int(raw_num)
        if n is not None:
            if f"卷{n}" in combined or f"第{n}卷" in combined:
                return True
            cn = _int_to_cn(n)
            if cn and (f"卷{cn}" in combined or f"第{cn}卷" in combined):
                return True
        title = rest.strip(" ：:—-·.、　")
        if len(title) >= 2 and title in combined:
            return True
        return False
    m = _EN_CHAPTER_RE.match(clean)
    if m:
        kind, num, rest = m.group(1), m.group(2), m.group(3)
        if re.search(rf"\b{re.escape(kind)}\s+{re.escape(num)}\b", combined, re.I):
            return True
        title = rest.strip(" :—-·.")
        if len(title) >= 3 and title.lower() in combined_lower:
            return True
        return False
    return False


def lint_read(
    result: dict[str, Any],
    source_text: str,
    unit_meta: dict[str, Any] | None = None,
    genres: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic pre-collection lint for a single read stage result."""
    del genres  # Reserved for future genre-specific checks; large-unit guard applies regardless of genre.
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    findings = result.get("findings") if isinstance(result.get("findings"), str) else ""
    entries = result.get("entries") if isinstance(result.get("entries"), list) else []
    limitations = result.get("limitations") if isinstance(result.get("limitations"), list) else []
    open_connections = result.get("open_connections") if isinstance(result.get("open_connections"), list) else []

    # 1. Placeholder guard
    _check_placeholder_text(findings, "read", "findings", errors)
    for i, entry in enumerate(entries):
        if isinstance(entry, dict):
            _check_placeholder_text(entry.get("content"), "read", f"entries[{i}].content", errors)
    _check_placeholder_list(limitations, "read", "limitations", errors)
    _check_placeholder_list(open_connections, "read", "open_connections", errors)
    _check_placeholder_list(result.get("chapter_coverage"), "read", "chapter_coverage", errors)

    # 2. Truncated findings check
    _check_truncated_findings(findings, "read", errors)

    # 3. Large-unit anti-middle-skip check
    src_len = len(source_text) if isinstance(source_text, str) else 0
    if src_len >= 40000 and not _declares_empty_or_noise(limitations):
        entry_contents = [
            e.get("content", "")
            for e in entries
            if isinstance(e, dict) and isinstance(e.get("content"), str)
        ]
        total_len = len(findings) + sum(len(c) for c in entry_contents)
        if total_len < 400:
            errors.append(
                _diag(
                    "large-unit-stub",
                    "read",
                    f"大单元（{src_len} 字）产出过短（findings+entries 共 {total_len} 字 < 400），疑似截断或跳过正文",
                    target="findings",
                    source_chars=src_len,
                    output_chars=total_len,
                )
            )
        locator = unit_meta.get("locator") if isinstance(unit_meta, dict) else None
        raw_headings = locator.get("headings") if isinstance(locator, dict) else None
        headings = [h for h in raw_headings if isinstance(h, str) and h.strip()] if isinstance(raw_headings, list) else []
        raw_coverage = result.get("chapter_coverage")
        coverage_items = (
            [c for c in raw_coverage if isinstance(c, str) and c.strip()]
            if isinstance(raw_coverage, list)
            else []
        )
        if len(headings) >= 4:
            combined = "\n".join([findings, *entry_contents, *coverage_items])
            combined_lower = combined.lower()
            ranges = _extract_chapter_ranges(combined)
            seg = max(1, len(headings) // 3)
            head_group = headings[:seg]
            mid_group = headings[seg:-seg]
            tail_group = headings[-seg:]
            head_hit = any(_heading_traced(h, combined, combined_lower, ranges) for h in head_group)
            mid_hit = any(_heading_traced(h, combined, combined_lower, ranges) for h in mid_group)
            tail_hit = any(_heading_traced(h, combined, combined_lower, ranges) for h in tail_group)
            missing_segments = [
                name for name, hit in (("head", head_hit), ("mid", mid_hit), ("tail", tail_hit)) if not hit
            ]
            if missing_segments and (total_len < 800 or (coverage_items and (head_hit or mid_hit or tail_hit))):
                if len(missing_segments) == 3:
                    msg = (
                        f"大单元含 {len(headings)} 个章节标题且总产出仅 {total_len} 字（< 800），"
                        "首/中/尾各段均未见章节标题或章号覆盖痕迹"
                    )
                else:
                    msg = (
                        f"大单元含 {len(headings)} 个章节标题，首/中/尾覆盖不完整"
                        f"（缺失：{', '.join(missing_segments)}；总产出 {total_len} 字）"
                    )
                warnings.append(
                    _diag(
                        "large-unit-low-coverage",
                        "read",
                        msg,
                        target="findings",
                        headings_count=len(headings),
                        output_chars=total_len,
                        missing_segments=missing_segments,
                    )
                )

    # 4. Duplicate entry warning
    seen: set[tuple[str, str]] = set()
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        content = entry.get("content")
        if not isinstance(etype, str) or not isinstance(content, str):
            continue
        key = (etype, re.sub(r"\s+", " ", content.strip()))
        if key in seen:
            warnings.append(
                _diag(
                    "duplicate-entry",
                    "read",
                    f"entries[{i}] 与先前条目重复（type={etype}）",
                    target=f"entries[{i}]",
                )
            )
        else:
            seen.add(key)

    return _report(errors, warnings)


def lint_merge(result: dict[str, Any], child_inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deterministic pre-collection lint for a merge stage result."""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    findings = result.get("findings") if isinstance(result.get("findings"), str) else ""

    # 1. Placeholder guard & truncation check
    _check_placeholder_text(findings, "merge", "findings", errors)
    for key in ("conflicts", "limitations", "open_connections"):
        _check_placeholder_list(result.get(key), "merge", key, errors)
    _check_truncated_findings(findings, "merge", errors)

    # 2. Child list preservation check
    if isinstance(child_inputs, dict) and child_inputs:
        for key in ("conflicts", "limitations", "open_connections"):
            child_count = sum(
                len(v.get(key) or [])
                for v in child_inputs.values()
                if isinstance(v, dict) and isinstance(v.get(key), list)
            )
            merged_items = result.get(key) if isinstance(result.get(key), list) else []
            if child_count > 0 and len(merged_items) == 0:
                if key == "open_connections" and _OPEN_CONN_CLOSED_RE.search(findings):
                    warnings.append(
                        _diag(
                            "dropped-child-list",
                            "merge",
                            f"下级共有 {child_count} 条 open_connections，合并后为空（findings 已含闭合/解决说明，降级为警告）",
                            target=key,
                            child_count=child_count,
                        )
                    )
                else:
                    errors.append(
                        _diag(
                            "dropped-child-list",
                            "merge",
                            f"下级共有 {child_count} 条 {key}，但合并结果被整体清零为空列表",
                            target=key,
                            child_count=child_count,
                        )
                    )

    # 3. Covered units citation check
    raw_covered = result.get("covered_units")
    covered = sorted({u for u in raw_covered if isinstance(u, str) and u}) if isinstance(raw_covered, list) else []
    if len(covered) >= 3:
        cited_std = set(_UNIT_ID_RE.findall(findings))
        missing: list[str] = []
        for uid in covered:
            if _UNIT_ID_FULL_RE.match(uid):
                if uid not in cited_std:
                    missing.append(uid)
            else:
                if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(uid)}(?![A-Za-z0-9_])", findings):
                    missing.append(uid)
        allowed_missing = max(2, len(covered) // 20)
        if len(missing) > allowed_missing:
            sample = missing[:10]
            errors.append(
                _diag(
                    "missing-covered-units",
                    "merge",
                    f"findings 未引用 {len(missing)}/{len(covered)} 个覆盖单元（允许阈值 {allowed_missing}），样本：{', '.join(sample)}",
                    target="findings",
                    missing_units=sample,
                    missing_count=len(missing),
                )
            )

    # 4. Severe undercompression check
    if isinstance(child_inputs, dict) and child_inputs:
        child_chars = sum(
            len(v.get("findings", ""))
            for v in child_inputs.values()
            if isinstance(v, dict) and isinstance(v.get("findings"), str)
        )
        if child_chars >= 4000:
            ratio = len(findings) / child_chars
            if ratio < 0.12:
                errors.append(
                    _diag(
                        "severe-undercompression",
                        "merge",
                        f"合并压缩比过低（{len(findings)}/{child_chars} = {ratio:.1%} < 12%），疑似静默截断下级内容",
                        target="findings",
                        ratio=round(ratio, 4),
                        child_chars=child_chars,
                        merged_chars=len(findings),
                    )
                )

    return _report(errors, warnings)


def extract_quotes(text: str) -> list[tuple[int, int, str]]:
    """Extract paired Chinese/curly quotes («「...」», «『...』», «“...”») with proper nesting.

    Returns list of (open_pos, close_pos, inner_text) sorted outer-first.
    """
    stack: list[tuple[str, int]] = []
    spans: list[tuple[int, int, str]] = []
    for i, ch in enumerate(text):
        if ch in _OPEN_TO_CLOSE:
            stack.append((ch, i))
        elif ch in _CLOSE_TO_OPEN:
            expected_open = _CLOSE_TO_OPEN[ch]
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == expected_open:
                    _, open_pos = stack[idx]
                    del stack[idx:]
                    spans.append((open_pos, i, text[open_pos + 1 : i]))
                    break
    spans.sort(key=lambda item: (item[0], -item[1]))
    return spans


class _SourceIndex:
    """Lazy qnorm index over all units in state['units'] to avoid redundant I/O."""

    def __init__(self, unit_ids: list[str], source_loader: Callable[[str], str]) -> None:
        self._unit_ids = sorted(dict.fromkeys(unit_ids))
        self._unit_set = set(self._unit_ids)
        self._loader = source_loader
        self._cache: dict[str, str] = {}
        self._all_loaded = False

    def get(self, uid: str) -> str | None:
        if uid in self._cache:
            return self._cache[uid]
        if uid not in self._unit_set:
            return None
        try:
            raw = self._loader(uid)
        except (KeyError, FileNotFoundError, OSError):
            return None
        norm = qnorm(raw) if isinstance(raw, str) else ""
        self._cache[uid] = norm
        return norm

    def find_all_units(self, norm_quote: str) -> list[str]:
        if not norm_quote:
            return []
        if not self._all_loaded:
            for uid in self._unit_ids:
                if uid not in self._cache:
                    self.get(uid)
            self._all_loaded = True
        return [uid for uid in self._unit_ids if norm_quote in self._cache.get(uid, "")]


def _find_duplicates(items: list[Any]) -> list[str]:
    seen: set[Any] = set()
    dups: list[str] = []
    for item in items:
        if item in seen:
            s = str(item)
            if s not in dups:
                dups.append(s)
        else:
            seen.add(item)
    return dups


def _collect_prose_texts(obj: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect free-text fields from a capability/episode/habit/profile, skipping metadata & quotes."""
    texts: list[tuple[str, str]] = []
    for key, val in obj.items():
        if key in _SYNTH_SKIP_KEYS:
            continue
        if isinstance(val, str):
            texts.append((key, val))
        elif isinstance(val, list):
            for i, elem in enumerate(val):
                if isinstance(elem, str):
                    texts.append((f"{key}[{i}]", elem))
    return texts


def _lint_synthesis_impl(
    model: dict[str, Any],
    state: dict[str, Any],
    source_loader: Callable[[str], str] | None,
    read_results: dict[str, Any] | None = None,
    stage: str = "synthesize",
) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    # 1. Placeholder guard across all text fields of the model
    _walk_placeholders(model, stage, "", errors)

    raw_units = state.get("units") if isinstance(state, dict) else None
    if isinstance(raw_units, dict):
        unit_ids = list(raw_units.keys())
    elif isinstance(raw_units, list):
        unit_ids = [u for u in raw_units if isinstance(u, str)]
    else:
        unit_ids = []
    total_units = len(unit_ids)

    capabilities = model.get("capabilities") if isinstance(model.get("capabilities"), list) else []
    episodes = model.get("episodes") if isinstance(model.get("episodes"), list) else []
    habits = model.get("habits") if isinstance(model.get("habits"), list) else []
    profile = model.get("profile") if isinstance(model.get("profile"), dict) else None

    # Build unified list of anchored objects (strictly excluding `examples`)
    anchored: list[tuple[str, str, dict[str, Any]]] = []
    for i, cap in enumerate(capabilities):
        if isinstance(cap, dict):
            cid = cap.get("id") if isinstance(cap.get("id"), str) and cap["id"] else f"capabilities[{i}]"
            anchored.append(("capability", cid, cap))
    for i, ep in enumerate(episodes):
        if isinstance(ep, dict):
            eid = ep.get("id") if isinstance(ep.get("id"), str) and ep["id"] else f"episodes[{i}]"
            anchored.append(("episode", eid, ep))
    for i, habit in enumerate(habits):
        if isinstance(habit, dict):
            hid = habit.get("id") if isinstance(habit.get("id"), str) and habit["id"] else f"habits[{i}]"
            anchored.append(("habit", hid, habit))
    if profile is not None:
        anchored.append(("profile", "PROFILE", profile))

    # 2. Evidence hygiene checks
    for kind, target, obj in anchored:
        ev = obj.get("evidence")
        ev_list = ev if isinstance(ev, list) else []
        if ev_list:
            dups = _find_duplicates(ev_list)
            if dups:
                errors.append(
                    _diag(
                        "duplicate-evidence",
                        stage,
                        f"{target} 的 evidence 含重复单元 ID：{', '.join(dups)}",
                        target=target,
                        field="evidence",
                        duplicates=dups,
                    )
                )
        if "primary_evidence" in obj and obj["primary_evidence"] is not None:
            pe = obj["primary_evidence"]
            if isinstance(pe, list):
                pe_dups = _find_duplicates(pe)
                if pe_dups:
                    errors.append(
                        _diag(
                            "duplicate-evidence",
                            stage,
                            f"{target} 的 primary_evidence 含重复单元 ID：{', '.join(pe_dups)}",
                            target=target,
                            field="primary_evidence",
                            duplicates=pe_dups,
                        )
                    )
            if kind == "capability":
                valid_pe = (
                    isinstance(pe, list)
                    and len(pe) > 0
                    and all(isinstance(u, str) and u for u in pe)
                    and set(pe) <= set(ev_list)
                )
                if not valid_pe:
                    errors.append(
                        _diag(
                            "invalid-primary-evidence",
                            stage,
                            f"{target} 的 primary_evidence 必须为 evidence 的非空子集",
                            target=target,
                        )
                    )
        if kind == "capability" and total_units >= 20 and len(ev_list) > 0.30 * total_units:
            pe = obj.get("primary_evidence")
            has_concise_primary = (
                isinstance(pe, list)
                and 0 < len(pe) <= 15
                and len(pe) == len(set(pe))
                and all(isinstance(u, str) and u for u in pe)
                and set(pe) <= set(ev_list)
            )
            if not has_concise_primary:
                warnings.append(
                    _diag(
                        "evidence-bloat",
                        stage,
                        f"{target} 引用了 {len(ev_list)}/{total_units} 个单元（超过 30%）且未提供精简的 primary_evidence（<=15 单元）",
                        target=target,
                        evidence_count=len(ev_list),
                        total_units=total_units,
                    )
                )

    # 3. Quote & misanchor verification (lazy qnorm index)
    if callable(source_loader):
        index = _SourceIndex(unit_ids, source_loader)
        for _, target, obj in anchored:
            ev_list = [u for u in (obj.get("evidence") or []) if isinstance(u, str)]
            ev_set = set(ev_list)

            # (a) Explicit `quotes` field
            raw_quotes = obj.get("quotes")
            if isinstance(raw_quotes, list):
                for qobj in raw_quotes:
                    if not isinstance(qobj, dict):
                        errors.append(
                            _diag(
                                "fabricated-quote",
                                stage,
                                f"{target} 的 quotes 条目不是对象",
                                target=target,
                            )
                        )
                        continue
                    q_unit = qobj.get("unit")
                    q_text = qobj.get("text")
                    if not isinstance(q_unit, str) or q_unit not in ev_set:
                        errors.append(
                            _diag(
                                "quote-unit-not-in-evidence",
                                stage,
                                f"{target} 的显式引文单元 {q_unit!r} 不在该对象的 evidence 中",
                                target=target,
                                unit=q_unit,
                                quote=q_text if isinstance(q_text, str) else "",
                            )
                        )
                        continue
                    norm = qnorm(q_text) if isinstance(q_text, str) else ""
                    if not norm:
                        errors.append(
                            _diag(
                                "fabricated-quote",
                                stage,
                                f"{target} 的显式引文文本为空",
                                target=target,
                                unit=q_unit,
                                quote="",
                            )
                        )
                        continue
                    unit_norm = index.get(q_unit)
                    if unit_norm is not None and norm in unit_norm:
                        continue
                    actual = [u for u in index.find_all_units(norm) if u != q_unit]
                    if actual:
                        errors.append(
                            _diag(
                                "misanchored-quote",
                                stage,
                                f"{target} 的引文「{q_text}」不在所标单元 {q_unit} 中，实际位于 {', '.join(actual)}",
                                target=target,
                                unit=q_unit,
                                quote=q_text,
                                actual_units=actual,
                            )
                        )
                    else:
                        errors.append(
                            _diag(
                                "fabricated-quote",
                                stage,
                                f"{target} 的引文「{q_text}」在全书原文中均未找到（标注单元 {q_unit}）",
                                target=target,
                                unit=q_unit,
                                quote=q_text,
                            )
                        )

            # (b) Free-text provable misanchor & explicit-quote check (strictly skips `examples`)
            for field_name, prose in _collect_prose_texts(obj):
                spans = extract_quotes(prose)
                if not spans:
                    continue
                covered_spans: list[tuple[int, int]] = []
                for open_pos, close_pos, quote_text in spans:
                    if any(a <= open_pos and close_pos <= b for a, b in covered_spans):
                        continue
                    norm = qnorm(quote_text)
                    if len(norm) < 6:
                        continue
                    # 1. Check cited evidence units first
                    if any((u_norm := index.get(u)) is not None and norm in u_norm for u in ev_list):
                        covered_spans.append((open_pos, close_pos))
                        continue
                    # 2. Check entire book for provable misanchor
                    actual = index.find_all_units(norm)
                    if actual:
                        errors.append(
                            _diag(
                                "provable-misanchor",
                                stage,
                                f"{target}.{field_name} 中的引文「{quote_text}」不在已引用 evidence 中，但逐字出现在 {', '.join(actual)}",
                                target=target,
                                field=field_name,
                                quote=quote_text,
                                actual_units=actual,
                            )
                        )
                        covered_spans.append((open_pos, close_pos))
                        continue
                    # 3. Not found anywhere in book: flag only if explicit quote marker or len >= 20
                    prefix = prose[max(0, open_pos - 16) : open_pos]
                    if _EXPLICIT_QUOTE_PREFIX_RE.search(prefix) or len(norm) >= 20:
                        errors.append(
                            _diag(
                                "unverified-explicit-quote",
                                stage,
                                f"{target}.{field_name} 中的显式/长引文「{quote_text}」在全书原文中未找到",
                                target=target,
                                field=field_name,
                                quote=quote_text,
                            )
                        )
                        covered_spans.append((open_pos, close_pos))

    # 4. Voice-layer hard conflict warning (only when read_results is provided)
    if isinstance(read_results, dict) and read_results:
        for i, cap in enumerate(capabilities):
            if not isinstance(cap, dict) or cap.get("voice") != "author":
                continue
            cid = cap.get("id") if isinstance(cap.get("id"), str) and cap["id"] else f"capabilities[{i}]"
            ev_list = [u for u in (cap.get("evidence") or []) if isinstance(u, str)]
            if not ev_list:
                continue
            all_have_entries = True
            observed_voices: set[str] = set()
            for uid in ev_list:
                rr = read_results.get(uid)
                if not isinstance(rr, dict):
                    all_have_entries = False
                    break
                unit_entries = rr.get("entries")
                if not isinstance(unit_entries, list) or not unit_entries:
                    all_have_entries = False
                    break
                for entry in unit_entries:
                    if isinstance(entry, dict) and isinstance(entry.get("voice"), str):
                        observed_voices.add(entry["voice"])
                    else:
                        all_have_entries = False
                        break
                if not all_have_entries:
                    break
            if all_have_entries and observed_voices and observed_voices <= _NON_AUTHOR_VOICES:
                warnings.append(
                    _diag(
                        "voice-mismatch",
                        stage,
                        f"{cid} 标注 voice=author，但全部引用单元的 entries 声音均属于 {sorted(observed_voices)}（不含 author）",
                        target=cid,
                        observed_voices=sorted(observed_voices),
                    )
                )

    return _report(errors, warnings)


def lint_synthesis(
    model: dict[str, Any],
    state: dict[str, Any],
    source_loader: Callable[[str], str] | None,
    read_results: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic pre-collection lint for a synthesis model."""
    return _lint_synthesis_impl(model, state, source_loader, read_results=read_results, stage="synthesize")


def lint_stage(stage: str, result: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Unified stage dispatcher for deterministic pre-collection lint."""
    if stage == "read":
        return lint_read(
            result,
            source_text=kwargs.get("source_text", ""),
            unit_meta=kwargs.get("unit_meta"),
            genres=kwargs.get("genres"),
        )
    if stage == "merge":
        return lint_merge(result, child_inputs=kwargs.get("child_inputs"))
    if stage in SYNTH_KINDS:
        return _lint_synthesis_impl(
            result,
            state=kwargs.get("state") or {},
            source_loader=kwargs.get("source_loader"),
            read_results=kwargs.get("read_results"),
            stage=stage,
        )
    return _report([], [])


def build_lint_kwargs(
    root: Path | str,
    state: dict[str, Any],
    tid: str,
    kind: str,
    packet: dict[str, Any] | None = None,
    source_text_fn: Callable[[Path, dict[str, Any], str], str] | None = None,
) -> dict[str, Any]:
    """Single source of truth for assembling context kwargs passed to lint_stage()."""
    root_path = Path(root)
    pkt = packet if isinstance(packet, dict) else {}
    loader = source_text_fn or stages.source_text
    kwargs: dict[str, Any] = {"packet": pkt, "tid": tid, "root": root_path, "state": state}
    if kind == "read":
        src_text = (pkt.get("source_unit") or {}).get("text")
        if src_text is None and tid in state.get("units", {}):
            try:
                src_text = loader(root_path, state, tid)
            except (ContractError, OSError, KeyError):
                src_text = ""
        kwargs["source_text"] = src_text or ""
        kwargs["unit_meta"] = state.get("units", {}).get(tid)
        tpl_genres = (pkt.get("templates") or {}).get("genres")
        if isinstance(tpl_genres, dict):
            kwargs["genres"] = list(tpl_genres)
        elif tid in state.get("units", {}):
            src, _ = stages.source_meta(state, tid)
            kwargs["genres"] = stages.genres_for(state, src)
        else:
            kwargs["genres"] = state.get("product", {}).get("genres")
    elif kind == "merge":
        child_inputs = pkt.get("inputs")
        if not child_inputs:
            task_info = state.get("tasks", {}).get(tid) or {}
            child_inputs = {}
            for dep in task_info.get("deps", []):
                dep_task = state.get("tasks", {}).get(dep)
                if dep_task and dep_task.get("output"):
                    out_p = root_path / dep_task["output"]
                    if out_p.is_file():
                        try:
                            child_inputs[dep] = read_json(out_p).get("result")
                        except ContractError:
                            pass
        kwargs["child_inputs"] = child_inputs or None
    elif kind in SYNTH_KINDS:
        kwargs["source_loader"] = lambda uid: loader(root_path, state, uid)
        read_results: dict[str, Any] = {}
        for uid in state.get("units", {}):
            t_u = state.get("tasks", {}).get(uid)
            if t_u and t_u.get("status") == "done" and t_u.get("output"):
                out_p = root_path / t_u["output"]
                if out_p.is_file():
                    try:
                        read_results[uid] = read_json(out_p).get("result")
                    except ContractError:
                        pass
        kwargs["read_results"] = read_results
    return kwargs


def lint_for_task(
    root: Path | str,
    state: dict[str, Any],
    tid: str,
    result: dict[str, Any],
    packet: dict[str, Any] | None = None,
    source_text_fn: Callable[[Path, dict[str, Any], str], str] | None = None,
) -> dict[str, Any]:
    """Run deterministic pre-collection lint for task `tid` using shared stage context."""
    task_info = state.get("tasks", {}).get(tid) or {}
    kind = task_info.get("kind", "")
    if kind not in {"read", "merge"} and kind not in SYNTH_KINDS:
        return _report([], [])
    kwargs = build_lint_kwargs(root, state, tid, kind, packet=packet, source_text_fn=source_text_fn)
    return lint_stage(kind, result, **kwargs)


def _format_item(idx: int, item: dict[str, Any]) -> str:
    code = item.get("code", "unknown")
    target = item.get("target")
    msg = item.get("message", "")
    prefix = f"{idx}. [{code}]" + (f" ({target})" if target else "")
    extras: list[str] = []
    if item.get("quote"):
        extras.append(f"引文=「{item['quote']}」")
    if item.get("actual_units"):
        extras.append(f"实际单元={', '.join(item['actual_units'])}")
    if item.get("missing_units"):
        extras.append(f"缺失样本={', '.join(item['missing_units'])}")
    if item.get("duplicates"):
        extras.append(f"重复项={', '.join(item['duplicates'])}")
    suffix = (" | " + "；".join(extras)) if extras else ""
    return f"{prefix} {msg}{suffix}"


def format_lint_feedback(report: dict[str, Any]) -> str:
    """Format a lint report into actionable feedback for targeted model repair."""
    errors = report.get("errors") or []
    warnings = report.get("warnings") or []
    if not errors and not warnings:
        return ""
    lines: list[str] = []
    if errors:
        head = f"前置质量闸门未通过（共 {len(errors)} 项错误"
        head += f"，{len(warnings)} 项警告" if warnings else ""
        head += "），请仅针对以下问题定向修复后重新提交："
        lines.append(head)
        lines.append("[错误]")
        for i, item in enumerate(errors, 1):
            lines.append(_format_item(i, item))
    else:
        lines.append(f"前置质量闸门通过，但有以下 {len(warnings)} 项警告供核对：")
    if warnings:
        lines.append("[警告]")
        for i, item in enumerate(warnings, 1):
            lines.append(_format_item(i, item))
    return "\n".join(lines)
