import unittest

from code_review_agent.analyzer import analyze_source, cyclomatic_complexity
import ast


def rules(source):
    return [i.rule_id for i in analyze_source(source, "sample.py")]


class TestAnalyzer(unittest.TestCase):
    def test_unused_import(self):
        self.assertIn("unused-import", rules("import os\n\nprint('hi')\n"))

    def test_used_import_not_flagged(self):
        self.assertNotIn("unused-import",
                         rules("import os\n\nprint(os.sep)\n"))

    def test_unused_from_import(self):
        src = "from collections import OrderedDict, defaultdict\n\nx = defaultdict(list)\n"
        issues = [i for i in analyze_source(src) if i.rule_id == "unused-import"]
        self.assertEqual(len(issues), 1)
        self.assertIn("OrderedDict", issues[0].message)

    def test_wildcard_import(self):
        self.assertIn("wildcard-import", rules("from math import *\n"))

    def test_bare_except(self):
        src = "def f() -> int:\n    try:\n        return 1\n    except:\n        return 0\n"
        self.assertIn("bare-except", rules(src))

    def test_specific_except_not_flagged(self):
        src = ("def f() -> int:\n    try:\n        return 1\n"
               "    except ValueError:\n        return 0\n")
        self.assertNotIn("bare-except", rules(src))

    def test_mutable_default_list_and_dict(self):
        src = "def f(a: list = [], b: dict = {}) -> list:\n    return a\n"
        self.assertEqual(rules(src).count("mutable-default-arg"), 2)

    def test_none_default_not_flagged(self):
        src = "def f(a: list = None) -> list:\n    return a or []\n"
        self.assertNotIn("mutable-default-arg", rules(src))

    def test_hardcoded_secret_fake_placeholder(self):
        # Obvious fake placeholder: demonstrates detection, not a real key.
        src = 'API_KEY = "FAKE_EXAMPLE_KEY_DO_NOT_USE_0001"\n'
        issues = analyze_source(src)
        self.assertIn("hardcoded-secret", [i.rule_id for i in issues])
        self.assertEqual(issues[0].severity, "error")

    def test_secret_from_env_not_flagged(self):
        src = "import os\n\nAPI_KEY = os.environ.get('API_KEY', '')\nprint(API_KEY)\n"
        self.assertNotIn("hardcoded-secret", rules(src))

    def test_sql_string_concat(self):
        src = 'q = "SELECT * FROM users WHERE name = \'" + name + "\'"\n'
        self.assertIn("sql-string-concat", rules(src))

    def test_sql_fstring(self):
        src = 'def f(table: str) -> str:\n    return f"SELECT * FROM {table}"\n'
        self.assertIn("sql-string-concat", rules(src))

    def test_sql_parameterized_not_flagged(self):
        src = ("def f(cur: object, name: str) -> object:\n"
               "    return cur.execute('SELECT * FROM users WHERE name = ?', (name,))\n")
        self.assertNotIn("sql-string-concat", rules(src))

    def test_eval_and_exec(self):
        self.assertIn("eval-exec", rules("x = eval('1+1')\n"))
        self.assertIn("eval-exec", rules("exec('pass')\n"))

    def test_high_complexity(self):
        body = "\n".join(f"    if x > {i}:\n        total += 1" for i in range(16))
        src = f"def score(x: int) -> int:\n    total = 0\n{body}\n    return total\n"
        self.assertIn("high-complexity", rules(src))

    def test_complexity_estimate(self):
        tree = ast.parse("def f(x):\n    if x and x > 1:\n        return 1\n    return 0\n")
        self.assertGreaterEqual(cyclomatic_complexity(tree.body[0]), 3)

    def test_long_function(self):
        body = "\n".join(f"    total += {i}" for i in range(55))
        src = f"def big() -> int:\n    total = 0\n{body}\n    return total\n"
        self.assertIn("long-function", rules(src))

    def test_todo_fixme(self):
        found = rules("# TODO: later\n# FIXME: broken\nx = 1\n")
        self.assertEqual(found.count("todo-fixme"), 2)

    def test_missing_type_annotation(self):
        self.assertIn("missing-type-annotation", rules("def f(a, b):\n    return a + b\n"))

    def test_annotated_clean_code(self):
        src = "import os\n\n\ndef join(parts: list) -> str:\n    return os.sep.join(parts)\n"
        self.assertEqual(analyze_source(src), [])

    def test_syntax_error_reported(self):
        issues = analyze_source("def broken(:\n")
        self.assertIn("syntax-error", [i.rule_id for i in issues])

    def test_future_import_not_unused(self):
        src = "from __future__ import annotations\n\nx = 1\n"
        self.assertNotIn("unused-import", rules(src))

    def test_init_return_annotation_not_required(self):
        src = "class A:\n    def __init__(self, x: int):\n        self.x = x\n"
        self.assertNotIn("missing-type-annotation", rules(src))

    def test_issue_fields(self):
        issue = analyze_source("import os\n", "mod.py")[0]
        self.assertEqual(issue.file, "mod.py")
        self.assertEqual(issue.line, 1)
        self.assertTrue(issue.evidence)
        self.assertTrue(issue.suggestion)
        self.assertIn(issue.severity, {"error", "warning", "info"})


if __name__ == "__main__":
    unittest.main()
