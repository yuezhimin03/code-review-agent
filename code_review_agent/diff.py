"""Git diff analysis: review only changed lines (plus context).

Falls back gracefully: if git is unavailable, the path is not a repository,
or the diff command fails, callers get ``None`` and should scan the whole
directory instead.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .models import Issue

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_unified_diff(diff_text: str) -> dict[str, set[int]]:
    """Parse ``git diff --unified=0`` output into {file: changed lines}."""
    changed: dict[str, set[int]] = {}
    current: str | None = None
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current = None
            else:
                # Strip the conventional b/ prefix.
                current = target[2:] if target.startswith("b/") else target
                changed.setdefault(current, set())
        elif raw.startswith("@@") and current is not None:
            match = _HUNK_RE.match(raw)
            if match:
                start = int(match.group(1))
                count = int(match.group(2)) if match.group(2) is not None else 1
                for line in range(start, start + max(count, 0)):
                    changed[current].add(line)
    return changed


def get_changed_lines(path: str | Path, base: str = "HEAD",
                      timeout: int = 30) -> dict[str, set[int]] | None:
    """Return changed lines per file via git, or None to fall back.

    ``base`` is the ref to diff against (default HEAD, i.e. staged +
    unstaged changes relative to the last commit).
    """
    target = Path(path)
    workdir = target if target.is_dir() else target.parent
    try:
        probe = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=timeout)
        if probe.returncode != 0 or probe.stdout.strip() != "true":
            return None
        root = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=timeout)
        repo_root = Path(root.stdout.strip()) if root.returncode == 0 else workdir
        result = subprocess.run(
            ["git", "-C", str(workdir), "diff", "--unified=0", base, "--", "."],
            capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    changed = parse_unified_diff(result.stdout)
    # Re-key paths relative to the reviewed directory when possible so they
    # line up with analyzer output (which is relative to the target root).
    try:
        prefix = str(target.resolve().relative_to(repo_root.resolve()))
    except ValueError:
        prefix = ""
    if prefix and prefix != ".":
        rebased: dict[str, set[int]] = {}
        for file, lines in changed.items():
            if file.startswith(prefix + "/"):
                rebased[file[len(prefix) + 1:]] = lines
            else:
                rebased[file] = lines
        changed = rebased
    return changed


def classify_issues(issues: list[Issue],
                    changed: dict[str, set[int]],
                    context: int = 3) -> tuple[list[Issue], list[Issue]]:
    """Split issues into (new, pre-existing) using changed lines.

    An issue counts as *new* when its line is a changed line or within
    ``context`` lines of one (the surrounding code was touched, so the
    reviewer should look at it). Everything else is pre-existing debt.
    """
    new: list[Issue] = []
    existing: list[Issue] = []
    for issue in issues:
        lines = changed.get(issue.file)
        if lines and any(abs(issue.line - ln) <= context for ln in lines):
            issue.is_new = True
            new.append(issue)
        else:
            issue.is_new = False
            existing.append(issue)
    return new, existing
