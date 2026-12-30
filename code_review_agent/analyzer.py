"""Static checks built on the stdlib ``ast`` module plus line rules.

Every rule emits :class:`~code_review_agent.models.Issue` objects with a
severity (error/warning/info), file, line, the offending source line as
evidence, and a concrete repair suggestion.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from .models import Issue

SECRET_NAME_RE = re.compile(
    r"(api[_-]?key|secret|password|passwd|token|private[_-]?key|access[_-]?key)",
    re.IGNORECASE,
)
# Values that are obviously not credentials: empty, env lookups are handled
# at the AST level; these literal placeholders are allowed so documentation
# examples do not raise findings.
PLACEHOLDER_VALUES = {"", "changeme", "your-key-here", "xxx", "...", "none"}
TODO_RE = re.compile(r"#\s*(TODO|FIXME|XXX|HACK)\b[:\s]*(.*)", re.IGNORECASE)
SQL_KEYWORD_RE = re.compile(
    r"\b(select|insert|update|delete|drop|where)\b", re.IGNORECASE
)

COMPLEXITY_WARN = 10
COMPLEXITY_ERROR = 15
LONG_FUNCTION_LINES = 50

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules",
             ".code-review-backups", "dist", "build"}


def cyclomatic_complexity(node: ast.AST) -> int:
    """Estimate cyclomatic complexity: 1 + decision points."""
    score = 1
    for child in ast.walk(node):
        if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While,
                              ast.ExceptHandler, ast.With, ast.AsyncWith,
                              ast.IfExp)):
            score += 1
        elif isinstance(child, ast.BoolOp):
            score += len(child.values) - 1
        elif isinstance(child, ast.comprehension):
            score += 1 + len(child.ifs)
        elif isinstance(child, ast.Match):
            score += len(child.cases)
    return score


class _RuleVisitor(ast.NodeVisitor):
    def __init__(self, filename: str, lines: list[str]):
        self.filename = filename
        self.lines = lines
        self.issues: list[Issue] = []
        self.imports: list[tuple[str, int, str]] = []  # bound name, line, stmt
        self.used_names: set[str] = set()

    # -- helpers ---------------------------------------------------------
    def _evidence(self, line: int) -> str:
        if 1 <= line <= len(self.lines):
            return self.lines[line - 1].strip()[:160]
        return ""

    def _add(self, rule_id, severity, line, message, suggestion, category):
        self.issues.append(Issue(
            rule_id=rule_id, severity=severity, file=self.filename,
            line=line, message=message, evidence=self._evidence(line),
            suggestion=suggestion, category=category,
        ))

    # -- name usage (for unused imports) ---------------------------------
    def visit_Name(self, node: ast.Name) -> None:
        self.used_names.add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        root = node
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name):
            self.used_names.add(root.id)
        self.generic_visit(node)

    # -- imports ----------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            bound = alias.asname or alias.name.split(".")[0]
            self.imports.append((bound, node.lineno, "import"))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "__future__":
            return  # compiler directives, not runtime names
        for alias in node.names:
            if alias.name == "*":
                self._add("wildcard-import", "warning", node.lineno,
                          "Wildcard import pollutes the namespace and hides "
                          "where names come from.",
                          "Import the names you use explicitly.", "style")
                continue
            bound = alias.asname or alias.name
            self.imports.append((bound, node.lineno, "from"))
        self.generic_visit(node)

    def finish_unused_imports(self, tree: ast.Module) -> None:
        # Names re-exported via __all__ count as used.
        exported: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__"
                for t in node.targets
            ) and isinstance(node.value, (ast.List, ast.Tuple)):
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        exported.add(elt.value)
        for bound, line, _kind in self.imports:
            if bound not in self.used_names and bound not in exported:
                self._add("unused-import", "warning", line,
                          f"Imported name '{bound}' is never used.",
                          f"Remove '{bound}' from the import (auto-fixable).",
                          "unused")

    # -- exception handling ------------------------------------------------
    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is None:
            self._add("bare-except", "warning", node.lineno,
                      "Bare 'except:' also catches KeyboardInterrupt and "
                      "SystemExit and hides programming errors.",
                      "Use 'except Exception:' (auto-fixable) or catch a "
                      "specific exception type.", "reliability")
        self.generic_visit(node)

    # -- functions ----------------------------------------------------------
    def _check_function(self, node) -> None:
        args = node.args
        positional = list(args.posonlyargs) + list(args.args)
        defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
        for arg, default in zip(positional, defaults):
            if isinstance(default, (ast.List, ast.Dict, ast.Set)) or (
                isinstance(default, ast.Call)
                and isinstance(default.func, ast.Name)
                and default.func.id in {"list", "dict", "set"}
            ):
                self._add("mutable-default-arg", "error", node.lineno,
                          f"Mutable default value for parameter '{arg.arg}' "
                          "is shared across calls.",
                          f"Use '{arg.arg}=None' and create the value inside "
                          "the function (auto-fixable).", "reliability")
        for arg, default in zip(args.kwonlyargs, args.kw_defaults):
            if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                self._add("mutable-default-arg", "error", node.lineno,
                          f"Mutable default value for parameter '{arg.arg}' "
                          "is shared across calls.",
                          f"Use '{arg.arg}=None' and create the value inside "
                          "the function (auto-fixable).", "reliability")

        end = getattr(node, "end_lineno", node.lineno) or node.lineno
        length = end - node.lineno + 1
        if length > LONG_FUNCTION_LINES:
            self._add("long-function", "info", node.lineno,
                      f"Function '{node.name}' is {length} lines long "
                      f"(threshold {LONG_FUNCTION_LINES}).",
                      "Extract helper functions with single responsibilities.",
                      "maintainability")

        complexity = cyclomatic_complexity(node)
        if complexity > COMPLEXITY_ERROR:
            self._add("high-complexity", "error", node.lineno,
                      f"Function '{node.name}' has estimated cyclomatic "
                      f"complexity {complexity} (error threshold "
                      f"{COMPLEXITY_ERROR}).",
                      "Split branches into smaller functions or use a "
                      "dispatch table.", "maintainability")
        elif complexity > COMPLEXITY_WARN:
            self._add("high-complexity", "warning", node.lineno,
                      f"Function '{node.name}' has estimated cyclomatic "
                      f"complexity {complexity} (warning threshold "
                      f"{COMPLEXITY_WARN}).",
                      "Consider extracting branches into helper functions.",
                      "maintainability")

        # Missing type annotations (skip dunder / private helpers' self).
        params = [a for a in positional if a.arg not in {"self", "cls"}]
        params += list(args.kwonlyargs)
        missing = [a.arg for a in params if a.annotation is None]
        # __init__ implicitly returns None; requiring "-> None" is noise.
        return_missing = node.returns is None and node.name != "__init__"
        if missing or return_missing:
            parts = []
            if missing:
                parts.append("parameters: " + ", ".join(missing))
            if return_missing:
                parts.append("return value")
            self._add("missing-type-annotation", "info", node.lineno,
                      f"Function '{node.name}' is missing type annotations "
                      f"({'; '.join(parts)}).",
                      "Annotate parameters and the return type so callers "
                      "and tooling can check usage.", "typing")

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_function(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check_function(node)
        self.generic_visit(node)

    # -- assignments: hardcoded secrets & SQL strings -----------------------
    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name) and SECRET_NAME_RE.search(target.id):
                self._check_secret_literal(node.value, node.lineno, target.id)
            if isinstance(target, ast.Attribute) and SECRET_NAME_RE.search(target.attr):
                self._check_secret_literal(node.value, node.lineno, target.attr)
        self._check_sql_expr(node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and SECRET_NAME_RE.search(node.target.id):
            if node.value is not None:
                self._check_secret_literal(node.value, node.lineno, node.target.id)
        if node.value is not None:
            self._check_sql_expr(node.value)
        self.generic_visit(node)

    def _check_secret_literal(self, value: ast.AST, line: int, name: str) -> None:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            literal = value.value.strip()
            if literal.lower() in PLACEHOLDER_VALUES or len(literal) < 8:
                return
            self._add("hardcoded-secret", "error", line,
                      f"'{name}' is assigned a hardcoded string literal that "
                      "looks like a credential.",
                      "Read the value from an environment variable or a "
                      "secret manager; never commit credentials.", "security")

    def _is_sql_string(self, node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and bool(SQL_KEYWORD_RE.search(node.value))
        )

    def _contains_sql_string(self, node: ast.AST) -> bool:
        return any(self._is_sql_string(child) for child in ast.walk(node))

    def visit_BinOp(self, node: ast.BinOp) -> None:
        self._check_sql_expr(node)
        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        self._check_sql_expr(node)
        self.generic_visit(node)

    def _check_sql_expr(self, node: ast.AST) -> None:
        """Flag SQL built by concatenation / f-string / % / .format()."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            if self._contains_sql_string(node):
                self._add("sql-string-concat", "error", node.lineno,
                          "SQL query built by string concatenation/formatting "
                          "is vulnerable to SQL injection.",
                          "Use parameterized queries with placeholders "
                          "(e.g. cursor.execute(sql, params)).", "security")
        elif isinstance(node, ast.JoinedStr):
            text = "".join(
                v.value for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
            if SQL_KEYWORD_RE.search(text):
                self._add("sql-string-concat", "error", node.lineno,
                          "SQL query built with an f-string is vulnerable to "
                          "SQL injection.",
                          "Use parameterized queries with placeholders "
                          "(e.g. cursor.execute(sql, params)).", "security")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "format" and self._is_sql_string(node.func.value):
                self._add("sql-string-concat", "error", node.lineno,
                          "SQL query built with str.format() is vulnerable to "
                          "SQL injection.",
                          "Use parameterized queries with placeholders "
                          "(e.g. cursor.execute(sql, params)).", "security")
            if node.func.attr in {"execute", "executemany", "executescript"} and node.args:
                # Recurse into the query argument specifically.
                self._check_sql_expr(node.args[0])

    # -- calls: eval/exec ----------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
            self._add("eval-exec", "error", node.lineno,
                      f"Use of {node.func.id}() executes arbitrary code and "
                      "is a common injection sink.",
                      "Replace with ast.literal_eval for data, or an "
                      "explicit dispatch table for behaviour.", "security")
        self._check_sql_expr(node)
        self.generic_visit(node)


def analyze_source(source: str, filename: str = "<memory>") -> list[Issue]:
    """Run all rules over one source string."""
    lines = source.splitlines()
    issues: list[Issue] = []
    # Line rules run even if the file does not parse.
    for idx, raw in enumerate(lines, start=1):
        match = TODO_RE.search(raw)
        if match:
            issues.append(Issue(
                rule_id="todo-fixme", severity="info", file=filename, line=idx,
                message=f"{match.group(1).upper()} comment: "
                        f"{match.group(2).strip() or '(no detail)'}",
                evidence=raw.strip()[:160],
                suggestion="Track this in an issue tracker or resolve it "
                           "before merging.", category="maintainability"))
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        issues.append(Issue(
            rule_id="syntax-error", severity="error", file=filename,
            line=exc.lineno or 1, message=f"Syntax error: {exc.msg}",
            evidence=(exc.text or "").strip()[:160],
            suggestion="Fix the syntax so the file can be imported.",
            category="reliability"))
        return sorted(issues, key=lambda i: (i.file, i.line, i.rule_id))
    visitor = _RuleVisitor(filename, lines)
    visitor.visit(tree)
    visitor.finish_unused_imports(tree)
    issues.extend(visitor.issues)
    # De-duplicate identical findings (SQL check can fire twice via paths).
    seen: set[tuple] = set()
    unique: list[Issue] = []
    for issue in sorted(issues, key=lambda i: (i.file, i.line, i.rule_id)):
        key = (issue.file, issue.line, issue.rule_id, issue.message)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    return unique


def analyze_file(path: Path, root: Path | None = None) -> list[Issue]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [Issue(rule_id="read-error", severity="error",
                      file=str(path), line=1, message=f"Cannot read file: {exc}",
                      suggestion="Check the path and permissions.",
                      category="reliability")]
    display = str(path.relative_to(root)) if root and path.is_relative_to(root) else str(path)
    return analyze_source(source, display)


def iter_python_files(path: Path):
    if path.is_file():
        if path.suffix == ".py":
            yield path
        return
    for child in sorted(path.rglob("*.py")):
        if any(part in SKIP_DIRS for part in child.parts):
            continue
        yield child


def analyze_path(path: str | Path) -> list[Issue]:
    """Analyze a single file or a whole directory tree."""
    target = Path(path)
    root = target if target.is_dir() else target.parent
    issues: list[Issue] = []
    for file in iter_python_files(target):
        issues.extend(analyze_file(file, root))
    return sorted(issues, key=lambda i: (i.file, i.line, i.rule_id))
