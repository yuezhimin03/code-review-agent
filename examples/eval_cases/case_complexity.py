"""Fictional eval case: high cyclomatic complexity."""


def score(x: int) -> int:
    total = 0
    if x > 0:
        total += 1
    if x > 1:
        total += 1
    if x > 2:
        total += 1
    if x > 3:
        total += 1
    if x > 4:
        total += 1
    if x > 5:
        total += 1
    if x > 6:
        total += 1
    if x > 7:
        total += 1
    if x > 8:
        total += 1
    if x > 9:
        total += 1
    if x > 10:
        total += 1
    if x > 11:
        total += 1
    if x > 12:
        total += 1
    if x > 13:
        total += 1
    if x > 14:
        total += 1
    if x > 15:
        total += 1
    return total
