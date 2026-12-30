"""Sandbox test execution and the self-healing loop.

After fixes are written (with confirmation), the target project's tests run
in a temporary copy -- never in place -- with a hard timeout. If tests fail,
the loop retries once with only the safest fix classes; if that also fails,
originals are restored from backup (rollback) and the failure is reported
instead of leaving a broken tree behind.
"""
from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .analyzer import analyze_path
from .fixer import apply_fixes, restore_backup
from .models import HealResult, Issue, SandboxResult

# Fix classes considered safe enough for the retry attempt.
SAFE_RULES = {"unused-import", "bare-except"}
IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".venv", "venv",
                                ".code-review-backups", "*.pyc")


def default_test_command() -> list[str]:
    return [sys.executable, "-m", "unittest", "discover", "-s", "tests"]


def run_tests_in_sandbox(project: str | Path,
                         command: list[str] | str | None = None,
                         timeout: int = 120) -> SandboxResult:
    """Copy the project to a temp dir and run its tests there."""
    source = Path(project)
    cmd = (shlex.split(command) if isinstance(command, str)
           else list(command) if command else default_test_command())
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="code-review-sandbox-") as tmp:
        sandbox_dir = Path(tmp) / "project"
        if source.is_dir():
            shutil.copytree(source, sandbox_dir, ignore=IGNORE)
            cwd = sandbox_dir
        else:
            sandbox_dir.mkdir()
            shutil.copy2(source, sandbox_dir / source.name)
            cwd = sandbox_dir
        try:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True,
                                  text=True, timeout=timeout)
            return SandboxResult(
                passed=proc.returncode == 0, command=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout[-4000:], stderr=proc.stderr[-4000:],
                duration_s=round(time.monotonic() - started, 3))
        except subprocess.TimeoutExpired as exc:
            return SandboxResult(
                passed=False, command=cmd, returncode=None,
                stdout=(exc.stdout or b"").decode("utf-8", "replace")[-4000:]
                if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                stderr=f"Timed out after {timeout}s", timed_out=True,
                duration_s=round(time.monotonic() - started, 3))
        except OSError as exc:
            return SandboxResult(
                passed=False, command=cmd, returncode=None,
                stderr=f"Could not run test command: {exc}",
                duration_s=round(time.monotonic() - started, 3))


def heal_project(project: str | Path, issues: list[Issue] | None = None,
                 confirm: bool = False, confirm_token: str | None = None,
                 test_command: list[str] | str | None = None,
                 timeout: int = 120, run_tests: bool = True) -> HealResult:
    """Apply fixes, verify in the sandbox, retry safer, or roll back.

    Confirmation is enforced by :func:`fixer.apply_fixes`; without it this
    raises ``ConfirmationRequired`` before touching any file.
    """
    root = Path(project)
    base = root if root.is_dir() else root.parent
    if issues is None:
        issues = analyze_path(root)
    result = HealResult()

    # Attempt 1: all auto-fixable classes.
    fixes, backup = apply_fixes(base, issues, confirm=confirm,
                                confirm_token=confirm_token)
    result.applied = fixes
    result.backup_dir = str(backup)
    if not fixes:
        result.attempts.append("No auto-fixable issues found; nothing written.")
        result.kept = True
        return result
    result.attempts.append(
        f"Attempt 1: applied {len(fixes)} fix(es) "
        f"({', '.join(sorted({f.rule_id for f in fixes}))}).")
    if not run_tests:
        result.kept = True
        result.attempts.append("Sandbox tests skipped by caller; fixes kept.")
        return result

    sandbox = run_tests_in_sandbox(root, test_command, timeout)
    result.sandbox = sandbox
    if sandbox.passed:
        result.kept = True
        result.attempts.append("Sandbox tests passed; fixes kept.")
        return result
    result.attempts.append(
        "Sandbox tests failed after attempt 1 "
        f"(returncode={sandbox.returncode}, timed_out={sandbox.timed_out}).")

    # Attempt 2: roll back, then apply only the safest fix classes.
    files = sorted({f.file for f in fixes})
    restore_backup(base, backup, files)
    safe_fixes, _ = apply_fixes(base, issues, confirm=True,
                                only_rules=SAFE_RULES, backup_dir=backup)
    if safe_fixes and len(safe_fixes) < len(fixes):
        result.attempts.append(
            f"Attempt 2: retrying with safe fixes only "
            f"({len(safe_fixes)} fix(es)).")
        sandbox2 = run_tests_in_sandbox(root, test_command, timeout)
        result.sandbox = sandbox2
        if sandbox2.passed:
            result.applied = safe_fixes
            result.kept = True
            result.attempts.append("Sandbox tests passed on retry; safe fixes kept.")
            return result
        result.attempts.append("Sandbox tests still failing after retry.")
    else:
        result.attempts.append("No safer subset to retry with.")

    # Give up: restore originals exactly as they were.
    restore_backup(base, backup, files)
    result.rolled_back = True
    result.kept = False
    result.attempts.append("Rolled back to backup; original files restored.")
    return result
