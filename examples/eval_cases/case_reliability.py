"""Fictional eval case: reliability findings."""


def collect(item: str, bucket: list = []) -> list:
    bucket.append(item)
    return bucket


def load_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except:
        return ""
