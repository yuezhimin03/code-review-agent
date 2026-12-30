"""LLM semantic review of high-risk snippets.

With ``DEEPSEEK_API_KEY`` set, snippets flagged as high risk by the rule
engine are sent to DeepSeek (OpenAI-compatible ``/chat/completions``) for a
semantic second opinion. Without a key an offline mock reviewer produces
structured findings from heuristics, so the whole pipeline still runs.

The API key is only ever read from the environment; it is never written to
code, logs, reports, or disk.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

from .models import SEVERITY_RANK, Issue

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
HIGH_RISK_RULES = {"eval-exec", "sql-string-concat", "hardcoded-secret",
                   "bare-except", "mutable-default-arg"}

_SYSTEM_PROMPT = (
    "You are a senior code reviewer. You receive one Python snippet with "
    "line numbers. Reply with ONLY a JSON array; each item has keys "
    '"line" (int), "severity" ("error"|"warning"|"info"), '
    '"category" ("security"|"reliability"|"maintainability"), '
    '"message" (string), "suggestion" (string). '
    "Report only real problems you can justify from the snippet. "
    "Return [] if there is nothing to report."
)


def merge_issues(rule_issues: list[Issue], llm_issues: list[Issue]) -> list[Issue]:
    """Merge rule + LLM findings, de-duplicating by (file, line, category).

    When both engines flag the same construct, the higher-severity finding
    wins and the other's message is appended as corroboration.
    """
    merged: dict[tuple, Issue] = {}
    for issue in list(rule_issues) + list(llm_issues):
        key = issue.dedup_key()
        existing = merged.get(key)
        if existing is None:
            merged[key] = issue
            continue
        winner, loser = (
            (issue, existing)
            if SEVERITY_RANK[issue.severity] > SEVERITY_RANK[existing.severity]
            else (existing, issue)
        )
        if loser.message not in winner.message:
            winner.message = f"{winner.message} [also flagged by {loser.source}: {loser.message}]"
        if winner.source != loser.source and "llm" in (winner.source + loser.source):
            winner.source = "rule+llm"
        merged[key] = winner
    return sorted(merged.values(), key=lambda i: (i.file, i.line, i.rule_id))


def high_risk_snippets(issues: list[Issue], root: Path,
                       context: int = 4) -> list[dict]:
    """Extract source snippets around high-risk findings for LLM review."""
    snippets: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for issue in issues:
        if issue.rule_id not in HIGH_RISK_RULES:
            continue
        if (issue.file, issue.line) in seen:
            continue
        seen.add((issue.file, issue.line))
        path = root / issue.file if not Path(issue.file).is_absolute() else Path(issue.file)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        start = max(1, issue.line - context)
        end = min(len(lines), issue.line + context)
        numbered = "\n".join(f"{n}: {lines[n - 1]}" for n in range(start, end + 1))
        snippets.append({"file": issue.file, "line": issue.line,
                         "rule_id": issue.rule_id, "category": issue.category,
                         "code": numbered})
    return snippets


class MockLLMReviewer:
    """Offline stand-in: heuristic semantic checks, structured output."""

    name = "mock-llm"
    _PATTERNS = [
        (re.compile(r"\b(eval|exec)\s*\("), "security", "error",
         "Dynamic code execution can run attacker-controlled input.",
         "Validate input strictly or replace with a safe parser/dispatch."),
        (re.compile(r"(execute|executemany)\s*\(.*(\+|%|\.format\(|f\"|f')"),
         "security", "error",
         "Query text appears to be assembled from runtime values.",
         "Bind values as parameters instead of interpolating them."),
        (re.compile(r"(?i)(key|secret|password|token)\s*=\s*[\"'][^\"']{8,}[\"']"),
         "security", "error",
         "A credential-like literal is embedded in source code.",
         "Move credentials to environment variables / a secret manager."),
        (re.compile(r"except\s*:"), "reliability", "warning",
         "Overly broad exception handling may swallow fatal signals.",
         "Catch the narrowest exception type you can handle."),
        (re.compile(r"def\s+\w+\([^)]*=\s*(\[\]|\{\}|set\(\))"), "reliability",
         "warning",
         "Shared mutable default can leak state between calls.",
         "Default to None and construct the value inside the function."),
    ]

    def review(self, snippets: list[dict]) -> list[Issue]:
        issues: list[Issue] = []
        for snippet in snippets:
            for raw in snippet["code"].splitlines():
                match = re.match(r"\s*(\d+):\s?(.*)", raw)
                if not match:
                    continue
                line_no, code = int(match.group(1)), match.group(2)
                for pattern, category, severity, message, suggestion in self._PATTERNS:
                    if pattern.search(code):
                        issues.append(Issue(
                            rule_id="llm-semantic", severity=severity,
                            file=snippet["file"], line=line_no, message=message,
                            evidence=code.strip()[:160], suggestion=suggestion,
                            category=category, source=self.name))
                        break
        return issues


class DeepSeekReviewer:
    """DeepSeek via the OpenAI-compatible chat completions API."""

    name = "llm"

    def __init__(self, api_key: str | None = None, model: str | None = None,
                 base_url: str | None = None, timeout: int = 60):
        self.api_key = api_key if api_key is not None else os.environ.get("DEEPSEEK_API_KEY", "")
        self.model = model or os.environ.get("DEEPSEEK_MODEL", DEFAULT_MODEL)
        self.base_url = (base_url or os.environ.get(
            "DEEPSEEK_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.timeout = timeout

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _chat(self, snippet: dict) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content":
                 f"File: {snippet['file']}\n```python\n{snippet['code']}\n```"},
            ],
            "temperature": 0.1,
        }
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
            method="POST")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]

    @staticmethod
    def parse_response(text: str, snippet: dict) -> list[Issue]:
        """Parse the model's JSON array defensively (fences, prose, junk)."""
        match = re.search(r"\[.*\]", text, re.DOTALL)
        if not match:
            return []
        try:
            items = json.loads(match.group(0))
        except json.JSONDecodeError:
            return []
        issues: list[Issue] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            severity = str(item.get("severity", "warning")).lower()
            if severity not in SEVERITY_RANK:
                severity = "warning"
            try:
                line = int(item.get("line", snippet["line"]))
            except (TypeError, ValueError):
                line = snippet["line"]
            issues.append(Issue(
                rule_id="llm-semantic", severity=severity,
                file=snippet["file"], line=line,
                message=str(item.get("message", "LLM flagged this snippet."))[:500],
                evidence="", suggestion=str(item.get("suggestion", ""))[:500],
                category=str(item.get("category", snippet["category"])),
                source="llm"))
        return issues

    def review(self, snippets: list[dict]) -> list[Issue]:
        issues: list[Issue] = []
        for snippet in snippets:
            try:
                text = self._chat(snippet)
            except (urllib.error.URLError, OSError, KeyError, ValueError):
                # Network/API failure must not break the review: skip the
                # snippet and let rule findings stand on their own.
                continue
            issues.extend(self.parse_response(text, snippet))
        return issues


def get_reviewer(prefer_llm: bool = True):
    """Real DeepSeek reviewer when a key is configured, else the mock."""
    if prefer_llm:
        reviewer = DeepSeekReviewer()
        if reviewer.available:
            return reviewer
    return MockLLMReviewer()


def llm_review(issues: list[Issue], root: str | Path,
               prefer_llm: bool = True) -> tuple[list[Issue], str]:
    """Run semantic review over high-risk findings; return (issues, engine)."""
    snippets = high_risk_snippets(issues, Path(root))
    if not snippets:
        return [], "none"
    reviewer = get_reviewer(prefer_llm)
    return reviewer.review(snippets), reviewer.name
