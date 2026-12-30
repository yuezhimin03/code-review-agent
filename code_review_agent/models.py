from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

SEVERITIES = ("error", "warning", "info")
SEVERITY_RANK = {"info": 0, "warning": 1, "error": 2}

# Rules that the fixer can repair automatically.
FIXABLE_RULES = {"unused-import", "bare-except", "mutable-default-arg"}


@dataclass
class Issue:
    rule_id: str
    severity: str
    file: str
    line: int
    message: str
    evidence: str = ""
    suggestion: str = ""
    category: str = "style"
    source: str = "rule"  # rule | llm | mock-llm
    is_new: bool | None = None  # set by diff analysis; None = unknown

    @property
    def fixable(self) -> bool:
        return self.rule_id in FIXABLE_RULES

    def dedup_key(self) -> tuple[str, int, str]:
        # LLM semantic findings about the same construct share a category
        # with the rule finding, so category (not rule_id) drives merging.
        return (self.file, self.line, self.category)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["fixable"] = self.fixable
        return data


@dataclass
class FixResult:
    file: str
    rule_id: str
    line: int
    description: str
    patch: str = ""


@dataclass
class SandboxResult:
    passed: bool
    command: list[str]
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_s: float = 0.0


@dataclass
class HealResult:
    applied: list[FixResult] = field(default_factory=list)
    backup_dir: str = ""
    sandbox: SandboxResult | None = None
    rolled_back: bool = False
    attempts: list[str] = field(default_factory=list)
    kept: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied": [asdict(f) for f in self.applied],
            "backup_dir": self.backup_dir,
            "sandbox": asdict(self.sandbox) if self.sandbox else None,
            "rolled_back": self.rolled_back,
            "attempts": self.attempts,
            "kept": self.kept,
        }
