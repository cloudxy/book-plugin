"""Shared contracts for book-workflow's own thinking/narrative pipeline."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import unquote

import yaml

VERSION = "0.4.0"
SCHEMA = "book-skill/2"
LEGACY_SCHEMA = "book-skill/1"
SUPPORTED_SCHEMAS = (LEGACY_SCHEMA, SCHEMA)
ENGINE_CONTRACT_VERSION = "book-engine/2"
# Historical raw-byte hash emitted by 0.4.0–0.6.0 builds; kept accepted so existing formal candidates stay valid.
LEGACY_FROZEN_ENGINE_SHA256 = "0c46fbece9f3075bcca8a8980a70a72eacac3756403386e4ae74cbdc5060ec63"
QUOTE_LIMIT_CN = 150
QUOTE_LIMIT_EN_WORDS = 100
INPUTS = (
    "thinking/model.yaml", "thinking/EXAMPLES.md", "expression/PROFILE.md",
    "evidence/anchors.yaml", "BOOK_OVERVIEW.md", "coverage-audit.md",
)
DIMENSIONS = ("fidelity", "modeling", "inference", "updating", "utility", "expression")
AUTHOR_DIMENSIONS = ("author_cognition", "author_expression")
STYLE_DIMENSIONS = ("viewpoint", "organization", "tone", "rhythm", "naturalness", "preservation")
CASE_GROUPS = tuple(f"C{i:02}" for i in range(1, 16))


class ContractError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    """A repeated key must not silently replace an audited value."""


def _mapping(loader, node, deep=False):
    pairs = loader.construct_pairs(node, deep=deep)
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError(f"duplicate YAML key: {key}")
        result[key] = value
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def read_yaml(path):
    try:
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=UniqueLoader)
    except (OSError, yaml.YAMLError) as exc:
        raise ContractError(f"cannot read YAML {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ContractError(f"expected mapping: {path}")
    return data


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError(f"cannot read JSON {path}: {exc}") from exc


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else json_bytes(value)).hexdigest()


def atomic_write_bytes(path, payload: bytes):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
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


def write_json(path, value):
    atomic_write_bytes(path, json_bytes(value))


def slug(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", value):
        raise ContractError(f"invalid slug: {value!r}")
    return value


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{label}: nonempty text required")
    return value


def resolve_ws(explicit=None):
    """Resolve workspace root: explicit --ws -> DSH env vars -> nearest ancestor with .dsh/."""
    if explicit:
        return os.path.abspath(str(explicit))
    for key in ("DSH_DISTILL_ROOT", "DSH_WORKSPACE_ROOT"):
        val = (os.environ.get(key) or "").strip()
        if val and os.path.isdir(val):
            return os.path.abspath(val)
    cur = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    for _ in range(6):
        if os.path.isdir(os.path.join(cur, ".dsh")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    raise ContractError("未找到工作区根 —— 请 --ws 指定，或设 DSH_DISTILL_ROOT")


def contained(root, rel):
    root = Path(root).resolve()
    rel = Path(rel)
    if rel.is_absolute() or ".." in rel.parts:
        raise ContractError(f"relative package path required: {rel}")
    current = root
    for part in rel.parts:
        current /= part
        if current.is_symlink():
            raise ContractError(f"symlink is not an input/payload: {current}")
    if not current.resolve().is_relative_to(root):
        raise ContractError(f"path escapes root: {rel}")
    return current


def tree_hashes(root):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise ContractError(f"directory required: {root}")
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ContractError(f"symlink in tree: {path}")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = digest(path.read_bytes())
    return result


def procedure_hash(book):
    root = Path(book) / ".cangjie/capabilities"
    if not root.exists():
        return None
    return digest(tree_hashes(root))


def bridge_state(task, include_evidence=False):
    task = Path(task)
    files = {rel: digest((task / rel).read_bytes()) for rel in ("book_text.md", "verified.md")}
    for rel, sha in tree_hashes(task / "skills").items():
        if include_evidence or Path(rel).name == "SKILL.md":
            files[f"skills/{rel}"] = sha
    return digest(files)


def load_source(path):
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        import fitz
        with fitz.open(path) as doc:
            return "\n".join(page.get_text() for page in doc)
    if path.suffix.lower() not in {".txt", ".md"}:
        raise ContractError("source must be UTF-8 txt/md or PDF; extract EPUB/transcripts first")
    return path.read_text(encoding="utf-8")


def qnorm(value):
    return re.sub(r"\s", "", value)


def has_cjk(value):
    return any("\u3400" <= c <= "\u9fff" for c in value)


def quote_over_limit(quote):
    if has_cjk(quote):
        return len(qnorm(quote)) > QUOTE_LIMIT_CN
    return len(quote.split()) > QUOTE_LIMIT_EN_WORDS


def source_hashes(source):
    path = Path(source)
    return {"raw_sha256": digest(path.read_bytes()),
            "text_sha256": digest(qnorm(load_source(path)).encode()), "normalization": "qnorm-v1"}


def input_snapshot(book, source):
    book = Path(book)
    files = {}
    schema = read_yaml(book / "thinking/model.yaml").get("schema_version")
    if schema not in SUPPORTED_SCHEMAS:
        raise ContractError(f"unsupported model schema: {schema}")
    required = INPUTS + (("reading/episodes.yaml",) if schema == SCHEMA else ())
    for rel in (*required, "GLOSSARY.md"):
        path = contained(book, rel)
        if path.is_file():
            files[rel] = digest(path.read_bytes())
        elif rel in required:
            raise ContractError(f"missing required input: {rel}")
    return {"files": files, "source": source_hashes(source), "procedures": procedure_hash(book)}


def section(body, heading):
    pattern = rf"^## {re.escape(heading)}\s*$"
    matches = list(re.finditer(pattern, body, re.M))
    if len(matches) != 1:
        raise ContractError(f"exactly one '## {heading}' required")
    tail = body[matches[0].end():]
    end = re.search(r"^## ", tail, re.M)
    return text(tail[:end.start()] if end else tail, heading).strip()


def markdown_records(body):
    """Metadata fences remain readable prose and have one unambiguous parser."""
    records = []
    for match in re.finditer(r"^```yaml\n(.*?)^```\s*$", body, re.M | re.S):
        data = yaml.load(match.group(1), Loader=UniqueLoader)
        if not isinstance(data, dict):
            raise ContractError("metadata fence must be a mapping")
        records.append(data)
    return records


def author_profile(model):
    """Generated view, never a second editable source of author instructions."""
    author = model["author"]
    lines = ["# 作者画像（生成视图）", "", author["portrait"], "",
             "重建范围：" + author["scope"], "", "声音层次：" + author["voice_policy"], "",
             "局限：" + author["limits"], "", "## 习惯与条件", ""]
    for habit in model["habits"]:
        lines += [f"### {habit['id']}", "", habit["statement"], "",
                  "触发：" + habit["trigger"], "", "动作与作用：" + habit["move"] + "；" + habit["effect"], "",
                  "条件：" + habit["conditions"], "", "其他解释：" + habit["alternatives"], "",
                  "反证与修正：" + habit["counterevidence"] + "；" + habit["revise_when"], ""]
    lines += ["## 任务与路径选择", ""]
    for path in model["paths"]:
        lines += [f"### {path['id']}", "", path["task"], "", path["selection"], "", path["composition"], "",
                  "修正：" + path["revise_when"], ""]
    return "\n".join(lines) + "\n"


# Formal thinking/persona/gate engine modules (excludes optional non-gate render_html_image.py and 0.5/0.6 production modules).
LEGACY_ENGINE = ("author_persona.py", "book_skill_common.py", "build_book_skill.py", "cangjie_to_dsh.py",
                 "check_diagrams.py", "eval_book_skill.py", "run_audit.py", "thinking_audit.py")


def engine_hash():
    """Semantic contract provenance hash; independent of unrelated modules and non-contract refactors."""
    return digest({
        "engine_contract": ENGINE_CONTRACT_VERSION,
        "schema": SCHEMA,
        "legacy_schema": LEGACY_SCHEMA,
        "inputs": list(INPUTS),
        "dimensions": list(DIMENSIONS),
        "author_dimensions": list(AUTHOR_DIMENSIONS),
        "style_dimensions": list(STYLE_DIMENSIONS),
        "case_groups": list(CASE_GROUPS),
    })


def is_compatible_engine_hash(value):
    return value in {engine_hash(), LEGACY_FROZEN_ENGINE_SHA256}


def verify_package(root):
    root = Path(root).resolve()
    manifest = read_json(root / "book-workflow-manifest.json")
    if manifest.get("schema_version") not in SUPPORTED_SCHEMAS:
        raise ContractError("unsupported package manifest")
    actual = tree_hashes(root)
    actual.pop("book-workflow-manifest.json", None)
    if actual != manifest.get("files") or digest(actual) != manifest.get("build_id"):
        raise ContractError("package payload changed or files missing/unlisted")
    model = read_yaml(root / "references/thinking/model.yaml")
    if model.get("schema_version") != manifest["schema_version"]:
        raise ContractError("manifest cannot downgrade/upgrade the payload schema")
    if manifest["schema_version"] == SCHEMA:
        if manifest.get("product_kind") != "author-persona":
            raise ContractError("author package product kind missing")
        targets = read_json(root / "references/author-targets.json")
        if not targets or targets != manifest.get("author_targets"):
            raise ContractError("manifest author inventory differs from built payload")
        if (root / "references/AUTHOR_PROFILE.md").read_text(encoding="utf-8") != author_profile(model):
            raise ContractError("author profile must be generated from the audited model")
    if [p for p in actual if Path(p).name == "SKILL.md"] != ["SKILL.md"]:
        raise ContractError("exactly one discoverable SKILL.md required")
    for rel in actual:
        if Path(rel).name.upper() == "ENTRY.MD":
            raise ContractError("upstream routing ENTRY.md must not be shipped")
        if rel.endswith(".md"):
            body = contained(root, rel).read_text(encoding="utf-8")
            prose = re.sub(r"```.*?```", "", body, flags=re.S)
            for target in re.findall(r"\[[^\]]*\]\(([^\s)]+)\)", prose):
                if re.match(r"(?:https?://|mailto:|#)", target):
                    continue
                raw = unquote(target.split("#", 1)[0])
                resolved = (root / rel).parent / raw
                if Path(raw).is_absolute() or not resolved.resolve().is_relative_to(root):
                    raise ContractError(f"external/absolute link in {rel}: {target}")
                if not resolved.exists():
                    raise ContractError(f"broken link in {rel}: {target}")
    entry = (root / "SKILL.md").read_text(encoding="utf-8")
    for required in ("## 思想核心", "## 叙事与口吻", "## 运用方式"):
        if required not in entry:
            raise ContractError(f"entry missing required runtime content: {required}")
    return manifest
