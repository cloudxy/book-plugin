"""Persistence shared by the 0.5/0.6 production line; legacy contracts stay separate."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

from book_skill_common import ContractError, digest, json_bytes

VERSION = "0.6.0"
PYTHON_KINDS = frozenset({"build", "audit", "ledger"})
SYNTH_KINDS = frozenset({"synthesize", "synthesize-detail"})
MODULE_SCHEMAS = frozenset({"stage-modules/1", "stage-modules/2"})
INTERVENTIONS = frozenset({"policy", "retry", "unblock", "accept-gaps", "held-out-feedback"})


class StaleLeaseError(ContractError):
    """Raised when a collect attempt references an expired or superseded lease."""


class WorkerCancelled(Exception):
    """Raised when an in-flight worker is interrupted by an explicit cancellation signal."""


def atomic_text(path, content: str):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def dependency_order(tasks):
    """Topological ordering of a task DAG; raises ContractError on missing or cyclic deps."""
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


def atomic_json(path, value, compact: bool = False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if compact
        else json_bytes(value)
    )
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def locked(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def strings(value, label, allow_empty=False):
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ContractError(f"{label}: list required")
    if any(not isinstance(v, str) or not v.strip() for v in value):
        raise ContractError(f"{label}: nonempty strings required")
    return value


def decode_result(raw):
    """Accept one JSON response, optionally fenced; never extract arbitrary substrings."""
    raw = raw.strip()
    if raw.startswith("```json\n") and raw.endswith("```"):
        raw = raw[8:-3].strip()
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ContractError(f"executor did not return JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ContractError("executor result must be an object")
    return value


def file_hash(path):
    return digest(Path(path).read_bytes())


STRUCTURAL = re.compile(r"input_too_large|context[_ ]length|maximum context|too many (?:input )?tokens|request too large|exceeds? (?:the )?(?:maximum|input|context)", re.I)
QUOTA = re.compile(
    r"usage limit|hit your usage|quota exceeded|out of (?:usage|credits|quota)|credit balance(?: is too low)?"
    r"|insufficient[_ ]quota|billing[_ ]hard[_ ]limit|resets?\s+(?:at|in|on)\b",
    re.I,
)
TRANSIENT = re.compile(r"at capacity|rate.?limit|\b429\b|\b50[0234]\b|overloaded|temporar|timed out|timeout|connection|network|ECONNRESET|reset by peer|unavailable|lease expired", re.I)

_DURATION_UNIT_SECONDS = {
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
}
_DURATION_TOKEN = r"(\d+(?:\.\d+)?)\s*(days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|d|h|m|s)(?![a-z])"
_DURATION_TOKEN_RE = re.compile(_DURATION_TOKEN, re.I)
_DURATION_SPAN = rf"(?:{_DURATION_TOKEN})(?:(?:\s*,?\s*(?:and\s+)?|\s*)(?:{_DURATION_TOKEN}))*"
_ANCHORED_REL_RE = re.compile(
    rf"(?:resets?\s+in\s+|try\s+again\s+in\s+|retry[- ]?after(?:\s*[:=]\s*|\s+)|available\s+in\s+|back\s+in\s+|wait(?:\s+for)?\s+)({_DURATION_SPAN})",
    re.I,
)
_RETRY_AFTER_BARE_RE = re.compile(r"\bretry[- ]after\s*[:=]\s*(\d+(?:\.\d+)?)(?=\s*(?:$|[,;.)\]\n]))", re.I)
_GENERIC_REL_RE = re.compile(rf"\b(?:in|after)\s+({_DURATION_SPAN})", re.I)
_ISO_TZ_PART = r"(?:Z|[+-]\d{2}:?\d{2}|\s*UTC\b)"
_ISO_CORE = r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
_ANCHORED_ISO_RE = re.compile(
    rf"(?:resets?\s+(?:at|on)|try\s+again\s+(?:at|on|after)|retry\s+(?:at|after)|until|available\s+(?:at|on))\s*[:=]?\s*({_ISO_CORE}(?:{_ISO_TZ_PART})?)",
    re.I,
)
_GENERIC_ISO_RE = re.compile(rf"({_ISO_CORE}{_ISO_TZ_PART})", re.I)


def _parse_iso_timestamp(raw: str) -> float | None:
    try:
        normalized = re.sub(r"\s*UTC$", "+00:00", raw.strip(), flags=re.I)
        if normalized.endswith(("Z", "z")):
            normalized = normalized[:-1] + "+00:00"
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _parse_duration_seconds(span: str) -> float | None:
    matches = _DURATION_TOKEN_RE.findall(span)
    if not matches:
        return None
    total = 0.0
    for amount, unit in matches:
        factor = _DURATION_UNIT_SECONDS.get(unit.lower())
        if factor is None:
            return None
        total += float(amount) * factor
    return total if total > 0 else None


def parse_reset_time(text: str, now: float | None = None) -> float | None:
    """Best-effort parser for relative or ISO-8601 quota reset timestamps; never raises."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        base = float(time.time() if now is None else now)

        anchored_iso = _ANCHORED_ISO_RE.search(text)
        if anchored_iso:
            ts = _parse_iso_timestamp(anchored_iso.group(1))
            if ts is not None:
                return ts

        anchored_rel = _ANCHORED_REL_RE.search(text)
        if anchored_rel:
            delta = _parse_duration_seconds(anchored_rel.group(1))
            if delta is not None:
                return base + delta

        bare_retry = _RETRY_AFTER_BARE_RE.search(text)
        if bare_retry:
            delta = float(bare_retry.group(1))
            if delta > 0:
                return base + delta

        for match in _GENERIC_ISO_RE.finditer(text):
            ts = _parse_iso_timestamp(match.group(1))
            if ts is not None:
                return ts

        generic_rel = _GENERIC_REL_RE.search(text)
        if generic_rel:
            delta = _parse_duration_seconds(generic_rel.group(1))
            if delta is not None:
                return base + delta
    except Exception:
        return None
    return None


def classify_error(message, detail=""):
    """Infrastructure/quota failures are handled separately; structural ones are not retried unchanged."""
    observed = f"{message}\n{detail}"
    if STRUCTURAL.search(observed):
        return "structural"
    if QUOTA.search(observed):
        return "quota"
    if TRANSIENT.search(observed):
        return "transient"
    return "worker"


class WorkerTimeout(Exception):
    pass


def _terminate_process_group(process, grace: float = 1.0):
    pgid = process.pid
    if hasattr(os, "killpg"):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except OSError:
                pass
    else:
        try:
            process.terminate()
        except OSError:
            pass

    deadline = time.monotonic() + max(0.0, grace)
    while time.monotonic() < deadline:
        if process.poll() is not None:
            if not hasattr(os, "killpg"):
                break
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError, OSError):
                break
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    if hasattr(os, "killpg"):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.communicate(timeout=2)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            process.wait(timeout=1)
        except (subprocess.TimeoutExpired, OSError):
            pass


def run_worker(command, payload, timeout, cwd, poll=15, cancel_event=None):
    """Wall-clock deadline: a call stalled across machine sleep or cancelled is stopped promptly."""
    started = time.time()
    if cancel_event is not None and cancel_event.is_set():
        raise WorkerCancelled("worker cancelled before start")
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        start_new_session=True,
    )
    finished = False
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process_group(process)
                finished = True
                raise WorkerCancelled("worker cancelled") from None
            remaining = started + timeout - time.time()
            if remaining <= 0:
                _terminate_process_group(process)
                finished = True
                raise WorkerTimeout(f"worker timed out after {timeout} seconds (wall clock)") from None
            step = min(poll, remaining)
            if cancel_event is not None:
                step = min(step, 0.25)
            try:
                out, err = process.communicate(payload, timeout=max(0.05, step))
                finished = True
                return process.returncode, out, err, time.time() - started
            except subprocess.TimeoutExpired:
                # 第一次 communicate 已写入并关闭 stdin；重试轮询不得再次发送输入。
                payload = None
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process_group(process)
                    finished = True
                    raise WorkerCancelled("worker cancelled") from None
                if time.time() >= started + timeout:
                    _terminate_process_group(process)
                    finished = True
                    raise WorkerTimeout(f"worker timed out after {timeout} seconds (wall clock)") from None
    except BaseException:
        if not finished:
            _terminate_process_group(process)
        raise


def error_line(stderr, limit=300):
    """Short classified excerpt for state; full stderr stays in the private attempt log."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    for pattern in (STRUCTURAL, QUOTA, TRANSIENT):
        hit = next((line for line in reversed(lines) if pattern.search(line)), None)
        if hit is not None:
            return hit[:limit]
    return (lines[-1] if lines else "")[:limit]
