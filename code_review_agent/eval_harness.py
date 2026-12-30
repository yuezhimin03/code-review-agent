"""Evaluation harness over the fictional, hand-labelled eval cases.

Metrics:
- detection rate per rule category (matched / expected)
- false positives (findings beyond the labelled counts)
- auto-fix success rate (fixable findings gone after fixing a temp copy)
- rollback correctness (a heal whose tests must fail restores originals)
"""
from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from .analyzer import analyze_path
from .fixer import apply_fixes
from .sandbox import heal_project

DEFAULT_CASES = Path(__file__).resolve().parent.parent / "examples" / "eval_cases"


def load_manifest(cases_dir: Path) -> dict:
    return json.loads((cases_dir / "manifest.json").read_text(encoding="utf-8"))


def evaluate(cases_dir: str | Path | None = None) -> dict:
    cases = Path(cases_dir) if cases_dir else DEFAULT_CASES
    manifest = load_manifest(cases)
    expected: Counter = Counter()
    for file, rules in manifest["files"].items():
        for rule, count in rules.items():
            expected[(file, rule)] += count

    issues = analyze_path(cases)
    detected: Counter = Counter((i.file, i.rule_id) for i in issues)

    per_rule: dict[str, dict] = {}
    false_positives = 0
    matched_total = 0
    for key in sorted(set(expected) | set(detected)):
        _file, rule = key
        exp, det = expected.get(key, 0), detected.get(key, 0)
        matched = min(exp, det)
        matched_total += matched
        false_positives += max(0, det - exp)
        bucket = per_rule.setdefault(
            rule, {"expected": 0, "detected": 0, "matched": 0})
        bucket["expected"] += exp
        bucket["detected"] += det
        bucket["matched"] += matched
    for bucket in per_rule.values():
        bucket["detection_rate"] = (
            round(bucket["matched"] / bucket["expected"], 4)
            if bucket["expected"] else None)

    expected_total = sum(expected.values())
    return {
        "cases_dir": str(cases),
        "files": len(manifest["files"]),
        "expected_total": expected_total,
        "detected_total": sum(detected.values()),
        "matched_total": matched_total,
        "detection_rate": round(matched_total / expected_total, 4)
        if expected_total else None,
        "false_positives": false_positives,
        "per_rule": per_rule,
        "auto_fix": _auto_fix_rate(cases, issues),
        "rollback": _rollback_check(),
    }


def _auto_fix_rate(cases: Path, issues) -> dict:
    fixable = [i for i in issues if i.fixable]
    if not fixable:
        return {"fixable": 0, "fixed": 0, "success_rate": None}
    with tempfile.TemporaryDirectory(prefix="code-review-eval-") as tmp:
        work = Path(tmp) / "cases"
        shutil.copytree(cases, work)
        apply_fixes(work, analyze_path(work), confirm=True)
        remaining = [i for i in analyze_path(work) if i.fixable]
    fixed = len(fixable) - len(remaining)
    return {"fixable": len(fixable), "fixed": fixed,
            "success_rate": round(fixed / len(fixable), 4)}


def _rollback_check() -> dict:
    """Heal a project whose tests always fail; originals must be restored."""
    with tempfile.TemporaryDirectory(prefix="code-review-rollback-") as tmp:
        project = Path(tmp) / "proj"
        (project / "tests").mkdir(parents=True)
        original = ("import os\nimport sys\n\n\n"
                    "def home() -> str:\n    return os.path.expanduser('~')\n")
        (project / "app.py").write_text(original, encoding="utf-8")
        (project / "tests" / "test_fail.py").write_text(
            "import unittest\n\n\n"
            "class TestAlwaysFails(unittest.TestCase):\n"
            "    def test_nope(self):\n"
            "        self.fail('intentional failure for rollback eval')\n",
            encoding="utf-8")
        result = heal_project(project, confirm=True, timeout=60)
        restored = (project / "app.py").read_text(encoding="utf-8") == original
    return {"rolled_back": result.rolled_back,
            "original_restored": restored,
            "correct": bool(result.rolled_back and restored)}


def render_eval_markdown(result: dict) -> str:
    lines = ["# Evaluation results", "",
             f"- Cases: {result['files']} files in `{result['cases_dir']}`",
             f"- Expected findings: {result['expected_total']}",
             f"- Detected findings: {result['detected_total']}",
             f"- Overall detection rate: {result['detection_rate']}",
             f"- False positives: {result['false_positives']}",
             f"- Auto-fix success: {result['auto_fix']['fixed']}/"
             f"{result['auto_fix']['fixable']} "
             f"({result['auto_fix']['success_rate']})",
             f"- Rollback correct: {result['rollback']['correct']}",
             "", "| Rule | Expected | Detected | Detection rate |",
             "|---|---|---|---|"]
    for rule, bucket in sorted(result["per_rule"].items()):
        lines.append(f"| `{rule}` | {bucket['expected']} | "
                     f"{bucket['detected']} | {bucket['detection_rate']} |")
    return "\n".join(lines) + "\n"
