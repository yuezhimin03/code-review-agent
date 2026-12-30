"""Fictional eval case: clean code, expect zero findings."""
import os


def join_parts(parts: list) -> str:
    return os.sep.join(parts)
