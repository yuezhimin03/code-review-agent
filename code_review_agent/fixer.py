"""Self-healing auto-fixes with an explicit confirmation gate.

Permission boundary: reviewing is read-only. Writing a fix always requires
explicit confirmation -- ``apply_fixes(..., confirm=True)`` from the API or
an interactive ``--apply`` confirmation on the CLI. Originals are backed up
before any write so the sandbox stage can roll back.
"""
from __future__ import annotations

import ast
import difflib
import re
import shutil
from datetime import datetime
from pathlib import Path

from .models import FixResult, Issue

CONFIRM_TOKEN = "APPLY"


class ConfirmationRequired(PermissionError):
    """Raised when a write is attempted without explicit confirmation."""


def _unused_import_fix(lines: list[str], issue: Issue) -> tuple[list[str], str] | None:
    match = re.search(r"'([^']+)'", issue.message)
    if not match:
        return None
    name = match.group(1)
    idx = issue.line - 1
    if not (0 <= idx < len(lines)):
        return None
    line = lines[idx]
    stripped = line.strip()
    new_lines = list(lines)
    if stripped.startswith("from ") and " import " in stripped:
        head, _, tail = line.partition(" import ")
        names = [n.strip() for n in tail.strip().strip("()").split(",") if n.strip()]
        kept = [n for n in names
                if (n.split(" as ")[-1].strip() != name)]
        if len(kept) == len(names):
            return None
        if kept:
            new_lines[idx] = f"{head} import {', '.join(kept)}\n"
        else:
            del new_lines[idx]
        return new_lines, f"Removed unused import '{name}'"
    if stripped.startswith("import "):
        names = [n.strip() for n in stripped[len("import "):].split(",") if n.strip()]
        kept = [n for n in names
                if (n.split(" as ")[-1].strip() != name
                    and n.split(".")[0].strip() != name)]
        if len(kept) == len(names):
            return None
        indent = line[:len(line) - len(line.lstrip())]
        if kept:
            new_lines[idx] = f"{indent}import {', '.join(kept)}\n"
        else:
            del new_lines[idx]
        return new_lines, f"Removed unused import '{name}'"
    return None


def _bare_except_fix(lines: list[str], issue: Issue) -> tuple[list[str], str] | None:
    idx = issue.line - 1
    if not (0 <= idx < len(lines)):
        return None
    new_line, count = re.subn(r"except\s*:", "except Exception:", lines[idx], count=1)
    if count == 0:
        return None
    new_lines = list(lines)
    new_lines[idx] = new_line
    return new_lines, "Replaced bare 'except:' with 'except Exception:'"


def _mutable_default_fix(lines: list[str], source: str,
                         issue: Issue) -> tuple[list[str], str] | None:
    """Rewrite ``def f(x=[])`` to ``def f(x=None)`` + in-body initialisation."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    target = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.lineno == issue.line:
            target = node
            break
    if target is None or not target.body:
        return None
    args = target.args
    positional = list(args.posonlyargs) + list(args.args)
    pairs = list(zip(positional,
                     [None] * (len(positional) - len(args.defaults)) + list(args.defaults)))
    pairs += list(zip(args.kwonlyargs, args.kw_defaults))
    mutable = []
    for arg, default in pairs:
        if isinstance(default, (ast.List, ast.Dict, ast.Set)) or (
            isinstance(default, ast.Call) and isinstance(default.func, ast.Name)
            and default.func.id in {"list", "dict", "set"}
        ):
            literal = ast.get_source_segment(source, default) or "[]"
            mutable.append((arg.arg, default, literal))
    if not mutable:
        return None
    new_lines = list(lines)
    # Replace each mutable default literal with None, right-to-left so
    # column offsets stay valid.
    for _name, default, _literal in sorted(
            mutable, key=lambda m: (m[1].lineno, m[1].col_offset), reverse=True):
        idx = default.lineno - 1
        line = new_lines[idx]
        new_lines[idx] = (line[:default.col_offset] + "None"
                          + line[default.end_col_offset:])
    # Insert initialisation as the first body statements (after docstring).
    body_start = target.body[0]
    insert_at = body_start.lineno - 1
    if (isinstance(body_start, ast.Expr)
            and isinstance(body_start.value, ast.Constant)
            and isinstance(body_start.value.value, str)
            and len(target.body) > 1):
        insert_at = target.body[1].lineno - 1
    indent = " " * body_start.col_offset
    init_lines = []
    for name, _default, literal in mutable:
        init_lines.append(f"{indent}if {name} is None:\n")
        init_lines.append(f"{indent}    {name} = {literal}\n")
    new_lines[insert_at:insert_at] = init_lines
    names = ", ".join(name for name, _, _ in mutable)
    return new_lines, f"Replaced mutable default(s) {names} with None pattern"


def fix_source(source: str, issues: list[Issue],
               only_rules: set[str] | None = None) -> tuple[str, list[FixResult]]:
    """Apply all fixable issues for one file's source; return (new, fixes).

    Fixes are applied bottom-up so earlier line numbers stay valid while
    later edits are made. Mutable-default fixes are applied last per line
    group because they insert lines.
    """
    lines = source.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    fixes: list[FixResult] = []
    candidates = [i for i in issues if i.fixable
                  and (only_rules is None or i.rule_id in only_rules)]
    # One fix per (rule, line): mutable-default issues repeat per parameter
    # but a single rewrite handles all parameters of that function.
    deduped: dict[tuple[str, int, str], Issue] = {}
    for issue in candidates:
        key = (issue.rule_id, issue.line, issue.message if issue.rule_id == "unused-import" else "")
        deduped.setdefault(key, issue)
    ordered = sorted(deduped.values(), key=lambda i: i.line, reverse=True)
    for issue in ordered:
        current = "".join(lines)
        if issue.rule_id == "unused-import":
            result = _unused_import_fix(lines, issue)
        elif issue.rule_id == "bare-except":
            result = _bare_except_fix(lines, issue)
        elif issue.rule_id == "mutable-default-arg":
            result = _mutable_default_fix(lines, current, issue)
        else:
            result = None
        if result is None:
            continue
        new_lines, description = result
        patch = "".join(difflib.unified_diff(
            lines, new_lines, fromfile=f"a/{issue.file}",
            tofile=f"b/{issue.file}"))
        fixes.append(FixResult(file=issue.file, rule_id=issue.rule_id,
                               line=issue.line, description=description,
                               patch=patch))
        lines = new_lines
    return "".join(lines), list(reversed(fixes))


def plan_fixes(root: str | Path, issues: list[Issue],
               only_rules: set[str] | None = None) -> dict[str, tuple[str, list[FixResult]]]:
    """Compute fixed contents per file without writing anything."""
    base = Path(root)
    by_file: dict[str, list[Issue]] = {}
    for issue in issues:
        if issue.fixable:
            by_file.setdefault(issue.file, []).append(issue)
    plan: dict[str, tuple[str, list[FixResult]]] = {}
    for file, file_issues in by_file.items():
        path = Path(file) if Path(file).is_absolute() else base / file
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue
        new_source, fixes = fix_source(source, file_issues, only_rules)
        if fixes and new_source != source:
            plan[file] = (new_source, fixes)
    return plan


def make_backup(root: Path, files: list[str],
                backup_dir: Path | None = None) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = backup_dir or (root / ".code-review-backups" / stamp)
    dest.mkdir(parents=True, exist_ok=True)
    for file in files:
        src = Path(file) if Path(file).is_absolute() else root / file
        if src.exists():
            target = dest / file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    return dest


def restore_backup(root: Path, backup_dir: Path, files: list[str]) -> None:
    for file in files:
        saved = backup_dir / file
        dest = Path(file) if Path(file).is_absolute() else root / file
        if saved.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(saved, dest)


def apply_fixes(root: str | Path, issues: list[Issue], confirm: bool = False,
                confirm_token: str | None = None,
                only_rules: set[str] | None = None,
                backup_dir: Path | None = None) -> tuple[list[FixResult], Path]:
    """Write fixes to disk. Requires explicit confirmation.

    Confirmation is either ``confirm=True`` (API caller asserts the user
    approved) or ``confirm_token == "APPLY"``. Without it, raises
    :class:`ConfirmationRequired` and writes nothing.
    """
    if not confirm and confirm_token != CONFIRM_TOKEN:
        raise ConfirmationRequired(
            "Refusing to write fixes without explicit confirmation. "
            "Pass confirm=True or confirm_token='APPLY' (CLI: --apply).")
    base = Path(root)
    plan = plan_fixes(base, issues, only_rules)
    backup = make_backup(base, list(plan.keys()), backup_dir)
    all_fixes: list[FixResult] = []
    for file, (new_source, fixes) in plan.items():
        path = Path(file) if Path(file).is_absolute() else base / file
        path.write_text(new_source, encoding="utf-8")
        all_fixes.extend(fixes)
    return all_fixes, backup
