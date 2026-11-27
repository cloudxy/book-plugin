"""Static coverage preflight before running L3 evaluation packets.

Catches missing task groups, missing held-out groups, unknown author targets,
and incomplete normal/changed author target coverage at zero execution cost
before `eval_book_skill.py prepare` runs.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from book_skill_common import CASE_GROUPS, ContractError, read_yaml, verify_package
import eval_book_skill

REQUIRED_HELD_OUT = frozenset({"C02", "C03", "C05", "C13", "C14"})
REQUIRED_CONDITIONS = frozenset({"normal", "changed"})
VALID_MODES = frozenset({"acceptance", "diagnostic"})


def preflight(candidate: Path | str, suite_path: Path | str, mode: str = "acceptance") -> dict:
    """Validate package + suite contracts and collect all static coverage gaps."""
    result = {
        "ok": False,
        "schema_version": None,
        "rules_version": None,
        "mode": mode,
        "planned_cases": 0,
        "missing_groups": [],
        "missing_held_out": [],
        "unknown_targets": [],
        "missing_target_coverage": {},
        "errors": [],
    }

    if mode not in VALID_MODES:
        result["errors"].append(f"unknown mode: {mode!r}; expected 'acceptance' or 'diagnostic'")
        return result

    try:
        manifest = verify_package(Path(candidate).resolve())
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        result["errors"].append(f"candidate verification failed: {exc}")
        return result

    result["schema_version"] = manifest.get("schema_version")
    try:
        rules = eval_book_skill.rules_for(manifest["schema_version"])
    except (ContractError, ValueError, TypeError, KeyError) as exc:
        result["errors"].append(str(exc))
        return result
    result["rules_version"] = rules

    try:
        suite = read_yaml(suite_path)
        cases = eval_book_skill.cases_from(suite, rules)
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        result["errors"].append(str(exc))
        return result

    result["planned_cases"] = len(cases)

    if rules == eval_book_skill.RULES:
        inventory = manifest.get("author_targets")
        if not isinstance(inventory, dict) or not inventory:
            result["errors"].append("author package target inventory missing")
            inventory_keys: set[str] = set()
        else:
            inventory_keys = set(inventory)

        unknown: set[str] = set()
        for case in cases:
            for target in case.get("author_targets", []):
                if target not in inventory_keys:
                    unknown.add(target)
        result["unknown_targets"] = sorted(unknown)

        if mode == "acceptance" and inventory_keys:
            seen_conditions: dict[str, set[str]] = {target: set() for target in inventory_keys}
            for case in cases:
                condition = case.get("author_condition")
                for target in case.get("author_targets", []):
                    if target in seen_conditions and condition in REQUIRED_CONDITIONS:
                        seen_conditions[target].add(condition)
            missing_cov: dict[str, list[str]] = {}
            for target in sorted(inventory_keys):
                missing = sorted(REQUIRED_CONDITIONS - seen_conditions[target])
                if missing:
                    missing_cov[target] = missing
            result["missing_target_coverage"] = missing_cov

    if mode == "acceptance":
        present_groups = {case["group"] for case in cases}
        result["missing_groups"] = sorted(set(CASE_GROUPS) - present_groups)
        held_groups = {case["group"] for case in cases if case.get("held_out")}
        result["missing_held_out"] = sorted(REQUIRED_HELD_OUT - held_groups)

    result["ok"] = not (
        result["errors"]
        or result["missing_groups"]
        or result["missing_held_out"]
        or result["unknown_targets"]
        or result["missing_target_coverage"]
    )
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--candidate", required=True, type=Path, help="Built candidate Skill directory")
    ap.add_argument("--suite", required=True, type=Path, help="Evaluation suite YAML path")
    ap.add_argument("--mode", choices=("acceptance", "diagnostic"), default="acceptance",
                    help="Evaluation mode (default: acceptance)")
    args = ap.parse_args(argv)
    result = preflight(args.candidate, args.suite, mode=args.mode)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
