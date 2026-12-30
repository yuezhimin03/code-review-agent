"""Command line interface: review / fix / eval.

Permission boundary: ``review`` and ``eval`` are read-only. ``fix`` only
prints a plan unless ``--apply`` is given, and ``--apply`` asks for an
interactive confirmation unless ``--yes`` (explicit confirmation, e.g. in
scripts) is also passed.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .analyzer import analyze_path
from .diff import classify_issues, get_changed_lines
from .eval_harness import evaluate, render_eval_markdown
from .fixer import ConfirmationRequired, plan_fixes
from .llm import llm_review, merge_issues
from .report import render_html, render_markdown, summarize
from .sandbox import heal_project


def _review_issues(target: Path, use_diff: bool, use_llm: bool,
                   trajectory: list[str]):
    issues = analyze_path(target)
    trajectory.append(f"Rule engine scanned {target}: {len(issues)} finding(s).")
    engine = "none"
    if use_llm:
        root = target if target.is_dir() else target.parent
        llm_issues, engine = llm_review(issues, root)
        if llm_issues:
            issues = merge_issues(issues, llm_issues)
        trajectory.append(
            f"Semantic review via {engine}: {len(llm_issues)} finding(s), "
            f"{len(issues)} after merge/de-dup.")
    if use_diff:
        changed = get_changed_lines(target)
        if changed is None:
            trajectory.append(
                "Git diff unavailable (not a repo or git failed); "
                "fell back to full directory scan.")
        else:
            new, existing = classify_issues(issues, changed)
            trajectory.append(
                f"Diff analysis: {len(new)} new vs {len(existing)} "
                "pre-existing finding(s).")
    return issues, engine


def cmd_review(args) -> int:
    target = Path(args.path)
    if not target.exists():
        print(f"error: path does not exist: {target}", file=sys.stderr)
        return 2
    trajectory: list[str] = []
    issues, engine = _review_issues(target, args.diff, not args.no_llm, trajectory)
    if args.only_new:
        issues = [i for i in issues if i.is_new]
    if args.format == "json":
        payload = {"target": str(target), "engine": engine,
                   "summary": summarize(issues),
                   "issues": [i.to_dict() for i in issues],
                   "trajectory": trajectory}
        text = json.dumps(payload, indent=2, ensure_ascii=False)
    elif args.format == "html":
        text = render_html(issues, str(target), trajectory=trajectory, engine=engine)
    else:
        text = render_markdown(issues, str(target), trajectory=trajectory, engine=engine)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"Wrote {args.format} report to {args.output} "
              f"({len(issues)} issue(s)).")
    else:
        print(text)
    if args.fail_on == "error" and any(i.severity == "error" for i in issues):
        return 1
    if args.fail_on == "warning" and any(
            i.severity in {"error", "warning"} for i in issues):
        return 1
    return 0


def cmd_fix(args) -> int:
    target = Path(args.path)
    if not target.exists():
        print(f"error: path does not exist: {target}", file=sys.stderr)
        return 2
    trajectory: list[str] = []
    issues, _engine = _review_issues(target, args.diff, not args.no_llm, trajectory)
    root = target if target.is_dir() else target.parent
    plan = plan_fixes(root, issues)
    if not plan:
        print("No auto-fixable issues found. Nothing to do.")
        return 0
    print("Planned fixes (dry run):" if not args.apply else "Planned fixes:")
    for file, (_source, fixes) in sorted(plan.items()):
        for fix in fixes:
            print(f"  {file}:{fix.line} [{fix.rule_id}] {fix.description}")
            if args.show_patch:
                print(fix.patch)
    if not args.apply:
        print("\nRead-only by default: re-run with --apply to write these fixes.")
        return 0
    if not args.yes:
        answer = input("\nApply these fixes? Originals will be backed up. "
                       "Type 'yes' to confirm: ").strip().lower()
        if answer != "yes":
            print("Aborted; no files were modified.")
            return 1
    try:
        heal = heal_project(target, issues=issues, confirm=True,
                            test_command=args.test_command,
                            timeout=args.timeout,
                            run_tests=not args.no_sandbox)
    except ConfirmationRequired as exc:  # defensive; confirm=True above
        print(f"error: {exc}", file=sys.stderr)
        return 2
    trajectory.extend(heal.attempts)
    print("\n" + render_markdown(issues, str(target), heal=heal,
                                 trajectory=trajectory))
    return 0 if heal.kept else 1


def cmd_eval(args) -> int:
    result = evaluate(args.cases)
    if args.format == "json":
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(render_eval_markdown(result))
    ok = (result["detection_rate"] or 0) >= args.min_detection \
        and result["rollback"]["correct"]
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-review-agent",
        description="Static + LLM code review with self-healing fixes "
                    "and sandbox-verified rollback.")
    sub = parser.add_subparsers(dest="command", required=True)

    review = sub.add_parser("review", help="Review a file or directory (read-only)")
    review.add_argument("path")
    review.add_argument("--diff", action="store_true",
                        help="Classify findings as new vs pre-existing via git diff")
    review.add_argument("--only-new", action="store_true",
                        help="Only report findings on changed lines (needs --diff)")
    review.add_argument("--no-llm", action="store_true",
                        help="Skip semantic (DeepSeek/mock) review")
    review.add_argument("--format", choices=["md", "html", "json"], default="md")
    review.add_argument("--output", help="Write the report to this file")
    review.add_argument("--fail-on", choices=["never", "error", "warning"],
                        default="never", help="Exit non-zero at this severity (CI)")
    review.set_defaults(func=cmd_review)

    fix = sub.add_parser("fix", help="Plan or apply auto-fixes")
    fix.add_argument("path")
    fix.add_argument("--apply", action="store_true",
                     help="Actually write fixes (asks for confirmation)")
    fix.add_argument("--yes", action="store_true",
                     help="Explicit confirmation for --apply (scripts/CI)")
    fix.add_argument("--diff", action="store_true")
    fix.add_argument("--no-llm", action="store_true")
    fix.add_argument("--show-patch", action="store_true")
    fix.add_argument("--no-sandbox", action="store_true",
                     help="Skip sandbox test verification after fixing")
    fix.add_argument("--test-command",
                     help="Test command for the sandbox "
                          "(default: python -m unittest discover -s tests)")
    fix.add_argument("--timeout", type=int, default=120)
    fix.set_defaults(func=cmd_fix)

    ev = sub.add_parser("eval", help="Run the labelled evaluation cases")
    ev.add_argument("--cases", help="Eval cases directory (default: bundled)")
    ev.add_argument("--format", choices=["md", "json"], default="md")
    ev.add_argument("--min-detection", type=float, default=0.0)
    ev.set_defaults(func=cmd_eval)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
