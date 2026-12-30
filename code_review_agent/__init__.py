"""code-review-agent: static + LLM code review with self-healing fixes.

Personal project by a 2026 graduate; see README.md for scope and limits.
"""
from .analyzer import analyze_path, analyze_source
from .models import Issue

__version__ = "0.1.0"
__all__ = ["Issue", "analyze_path", "analyze_source", "__version__"]
