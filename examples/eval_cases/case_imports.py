"""Fictional eval case: unused imports."""
import os
import sys
from collections import OrderedDict, defaultdict


def main(argv: list) -> int:
    groups: dict = defaultdict(list)
    groups["argv"].extend(argv)
    print(sys.argv, dict(groups))
    return 0
