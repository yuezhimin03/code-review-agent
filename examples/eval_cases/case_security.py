"""Fictional eval case: security findings. The key below is an obvious
fake placeholder used only to demonstrate hardcoded-secret detection; it
is not a real credential and matches no real key format."""

API_KEY = "FAKE_EXAMPLE_KEY_DO_NOT_USE_0001"


def run_expr(expr: str) -> object:
    return eval(expr)


def find_user(cursor: object, name: str) -> object:
    query = "SELECT * FROM users WHERE name = '" + name + "'"
    return cursor.execute(query)
