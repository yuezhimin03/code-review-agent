"""Fictional demo project with auto-fixable problems (for `fix` demos)."""
import json
import os
import sys


def collect(item: str, bucket: list = []) -> list:
    bucket.append(item)
    return bucket


def read_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except:
        return {}


def home_dir() -> str:
    return os.path.expanduser("~")
