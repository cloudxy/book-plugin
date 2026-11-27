# -*- coding: utf-8 -*-
"""Architecture fitness gate for book-workflow (stdlib only, Python 3.9+).

Enforces five non-negotiable structural invariants:
  1. Zero circular imports across bridge/*.py and scripts/*.py (including lazy imports).
  2. Six-host manifest & version parity across package.json, plugin.json, .claude-plugin/*,
     .zcode-plugin/plugin.json, skills/book-workflow/SKILL.md, and bridge/production_common.py.
  3. Zero hardcoded personal paths (/Users/, /home/, C:\\Users\\) in repository sources.
  4. Zero unbounded subprocess.run(...) calls without an explicit timeout= keyword.
  5. Zero sys.modules[__name__] self-injection hacks in bridge/*.py and scripts/*.py.
"""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
PERSONAL_PATH_RE = re.compile(r"/Users/|/home/|(?<![A-Za-z])[A-Za-z]:\\Users\\")


def _module_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for folder in ("bridge", "scripts"):
        base = root / folder
        if not base.is_dir():
            continue
        for py in sorted(base.glob("*.py")):
            files[py.stem] = py
    return files


def check_acyclic_imports(root: Path) -> list[str]:
    files = _module_files(root)
    graph: dict[str, set[str]] = {name: set() for name in files}
    for name, path in files.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in files and top != name:
                        graph[name].add(top)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in files and top != name:
                    graph[name].add(top)

    errors: list[str] = []
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    reported: set[tuple[str, ...]] = set()

    def dfs(u: str) -> None:
        state[u] = 1
        stack.append(u)
        for v in sorted(graph[u]):
            st = state.get(v, 0)
            if st == 1:
                cycle = stack[stack.index(v):] + [v]
                canon = tuple(cycle)
                if canon not in reported:
                    reported.add(canon)
                    errors.append("circular import: " + " -> ".join(cycle))
            elif st == 0:
                dfs(v)
        stack.pop()
        state[u] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            dfs(node)
    return errors


def check_manifest_versions(root: Path) -> list[str]:
    versions: dict[str, str | None] = {}
    for rel in ("package.json", "plugin.json", ".claude-plugin/plugin.json", ".zcode-plugin/plugin.json"):
        p = root / rel
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            versions[rel] = data.get("version")

    mkt = root / ".claude-plugin" / "marketplace.json"
    if mkt.is_file():
        data = json.loads(mkt.read_text(encoding="utf-8"))
        for idx, item in enumerate(data.get("plugins") or []):
            if isinstance(item, dict):
                versions[f".claude-plugin/marketplace.json:plugins[{idx}]"] = item.get("version")

    skill_md = root / "skills" / "book-workflow" / "SKILL.md"
    if skill_md.is_file():
        txt = skill_md.read_text(encoding="utf-8")
        m = re.match(r"^---\r?\n([\s\S]*?)\r?\n---", txt)
        if m:
            vm = re.search(r"^version:\s*[\"']?([^\"'\s]+)[\"']?\s*$", m.group(1), re.M)
            if vm:
                versions["skills/book-workflow/SKILL.md"] = vm.group(1)

    pcommon = root / "bridge" / "production_common.py"
    if pcommon.is_file():
        vm = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', pcommon.read_text(encoding="utf-8"), re.M)
        if vm:
            versions["bridge/production_common.py"] = vm.group(1)

    errors: list[str] = []
    if not versions:
        return ["no version manifests found"]
    distinct = set(versions.values())
    if None in distinct or len(distinct) != 1:
        detail = ", ".join(f"{k}={v!r}" for k, v in sorted(versions.items()))
        errors.append(f"manifest version drift detected: {detail}")
    return errors


def check_personal_paths(root: Path) -> list[str]:
    errors: list[str] = []
    scan_paths: list[Path] = []
    for folder in ("bridge", "scripts", "commands"):
        base = root / folder
        if base.is_dir():
            scan_paths.extend(sorted(p for p in base.rglob("*") if p.is_file() and p.suffix in {".py", ".md", ".js"}))
    if (root / "index.js").is_file():
        scan_paths.append(root / "index.js")
    for builtin in ("book", "book-audit", "book-diagram", "book-workflow"):
        bdir = root / "skills" / builtin
        if bdir.is_dir():
            scan_paths.extend(sorted(p for p in bdir.rglob("*") if p.is_file() and p.suffix in {".md", ".json", ".py"}))

    for path in scan_paths:
        rel = path.relative_to(root).as_posix()
        if rel == "scripts/arch_check.py":
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if rel == "bridge/distill_skill.py" and "NONPORTABLE" in line:
                continue
            if PERSONAL_PATH_RE.search(line):
                errors.append(f"hardcoded personal path in {rel}:{lineno}")
    return errors


def check_subprocess_timeouts_and_self_injection(root: Path) -> list[str]:
    errors: list[str] = []
    for path in sorted(_module_files(root).values()):
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "run"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess"
                ):
                    kw_names = {kw.arg for kw in node.keywords}
                    if "timeout" not in kw_names:
                        errors.append(f"subprocess.run without timeout= in {rel}:{node.lineno}")
            elif isinstance(node, ast.Subscript):
                if (
                    isinstance(node.value, ast.Attribute)
                    and node.value.attr == "modules"
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id == "sys"
                    and isinstance(node.slice, ast.Name)
                    and node.slice.id == "__name__"
                ):
                    errors.append(f"sys.modules[__name__] self-injection in {rel}:{node.lineno}")
    return errors


def run_all_checks(root: Path = ROOT) -> dict:
    root = Path(root).resolve()
    checks = {
        "acyclic_imports": check_acyclic_imports(root),
        "manifest_versions": check_manifest_versions(root),
        "personal_paths": check_personal_paths(root),
        "subprocess_and_hygiene": check_subprocess_timeouts_and_self_injection(root),
    }
    errors = [f"[{name}] {err}" for name, errs in checks.items() for err in errs]
    return {"ok": not errors, "root": str(root), "checks": checks, "errors": errors}


def main() -> int:
    ap = argparse.ArgumentParser(description="Run book-workflow architecture fitness checks")
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args()
    result = run_all_checks(args.root)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["ok"]:
        print("✔ 架构适应度检查全部通过（无循环导入 / 版本一致 / 无个人硬编码路径 / subprocess 全有超时 / 无 sys.modules 自注入）")
    else:
        print("🔴 架构适应度检查未通过：", file=sys.stderr)
        for err in result["errors"]:
            print(f"  - {err}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
