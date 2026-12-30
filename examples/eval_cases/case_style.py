"""Fictional eval case: wildcard import, exec, f-string SQL, annotations."""
from math import *


def run(code):
    exec(code)


def build_query(table: str) -> str:
    return f"SELECT * FROM {table}"
