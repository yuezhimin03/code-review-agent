import sys
import tempfile
import unittest
from pathlib import Path

from code_review_agent.analyzer import analyze_path, analyze_source
from code_review_agent.fixer import (ConfirmationRequired, apply_fixes,
                                     fix_source, plan_fixes)
from code_review_agent.sandbox import heal_project, run_tests_in_sandbox


def make_project(root: Path, app_source: str, test_source: str) -> Path:
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(app_source, encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(test_source, encoding="utf-8")
    return root


PASSING_TEST = (
    "import sys, unittest\n"
    "from pathlib import Path\n"
    "sys.path.insert(0, str(Path(__file__).resolve().parent.parent))\n"
    "from app import collect\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_no_leak(self):\n"
    "        self.assertEqual(collect('a'), ['a'])\n"
    "        self.assertEqual(collect('b'), ['b'])\n")

FAILING_TEST = (
    "import unittest\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_nope(self):\n"
    "        self.fail('always fails')\n")

BUGGY_APP = (
    "import sys\n\n\n"
    "def collect(item: str, bucket: list = []) -> list:\n"
    "    bucket.append(item)\n"
    "    return bucket\n\n\n"
    "def load(path: str) -> str:\n"
    "    try:\n"
    "        return open(path, encoding='utf-8').read()\n"
    "    except:\n"
    "        return ''\n")


class TestFixer(unittest.TestCase):
    def test_fix_unused_import(self):
        src = "import os\nimport sys\n\nprint(sys.argv)\n"
        new, fixes = fix_source(src, analyze_source(src, "a.py"))
        self.assertNotIn("import os", new)
        self.assertIn("import sys", new)
        self.assertEqual(len(fixes), 1)
        self.assertIn("---", fixes[0].patch)  # unified diff patch

    def test_fix_unused_from_import_partial(self):
        src = ("from collections import OrderedDict, defaultdict\n\n"
               "x = defaultdict(list)\nprint(x)\n")
        new, _ = fix_source(src, analyze_source(src, "a.py"))
        self.assertIn("from collections import defaultdict", new)
        self.assertNotIn("OrderedDict", new)

    def test_fix_bare_except(self):
        src = "def f() -> int:\n    try:\n        return 1\n    except:\n        return 0\n"
        new, fixes = fix_source(src, analyze_source(src, "a.py"))
        self.assertIn("except Exception:", new)
        self.assertEqual(fixes[0].rule_id, "bare-except")

    def test_fix_mutable_default_behaviour(self):
        src = ("def collect(item, bucket=[]):\n"
               "    bucket.append(item)\n    return bucket\n")
        new, _ = fix_source(src, analyze_source(src, "a.py"))
        self.assertIn("bucket=None", new)
        self.assertIn("if bucket is None:", new)
        namespace = {}
        exec(new, namespace)  # noqa: S102 - testing our own generated code
        self.assertEqual(namespace["collect"]("a"), ["a"])
        self.assertEqual(namespace["collect"]("b"), ["b"])

    def test_plan_fixes_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("import os\n\nprint('x')\n", encoding="utf-8")
            plan = plan_fixes(root, analyze_path(root))
            self.assertTrue(plan)
            self.assertIn("import os", (root / "a.py").read_text(encoding="utf-8"))

    def test_apply_without_confirmation_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = "import os\n\nprint('x')\n"
            (root / "a.py").write_text(original, encoding="utf-8")
            with self.assertRaises(ConfirmationRequired):
                apply_fixes(root, analyze_path(root))
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), original)

    def test_apply_with_token_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = "import os\n\nprint('x')\n"
            (root / "a.py").write_text(original, encoding="utf-8")
            fixes, backup = apply_fixes(root, analyze_path(root),
                                        confirm_token="APPLY")
            self.assertEqual(len(fixes), 1)
            self.assertNotIn("import os", (root / "a.py").read_text(encoding="utf-8"))
            self.assertEqual((backup / "a.py").read_text(encoding="utf-8"), original)


class TestSandboxHeal(unittest.TestCase):
    def test_sandbox_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_project(Path(tmp), BUGGY_APP, PASSING_TEST)
            # Unfixed code leaks state, so sandbox tests must fail...
            self.assertFalse(run_tests_in_sandbox(root, timeout=60).passed)
            # ...and a trivially passing command passes.
            ok = run_tests_in_sandbox(
                root, command=[sys.executable, "-c", "print('ok')"], timeout=60)
            self.assertTrue(ok.passed)

    def test_sandbox_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_project(Path(tmp), "x = 1\n", PASSING_TEST)
            result = run_tests_in_sandbox(
                root,
                command=[sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=1)
            self.assertTrue(result.timed_out)
            self.assertFalse(result.passed)

    def test_heal_success_keeps_fixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_project(Path(tmp), BUGGY_APP, PASSING_TEST)
            result = heal_project(root, confirm=True, timeout=60)
            self.assertTrue(result.kept)
            self.assertFalse(result.rolled_back)
            fixed = (root / "app.py").read_text(encoding="utf-8")
            self.assertIn("bucket: list = None", fixed)
            self.assertIn("except Exception:", fixed)
            self.assertNotIn("import sys", fixed)

    def test_heal_rolls_back_when_tests_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_project(Path(tmp), BUGGY_APP, FAILING_TEST)
            result = heal_project(root, confirm=True, timeout=60)
            self.assertTrue(result.rolled_back)
            self.assertFalse(result.kept)
            self.assertEqual((root / "app.py").read_text(encoding="utf-8"),
                             BUGGY_APP)

    def test_heal_retries_with_safe_fixes_only(self):
        # Test (perversely) depends on the shared mutable default, so the
        # full fix set fails; retrying with safe fixes only should pass.
        leaky_test = (
            "import sys, unittest\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent.parent))\n"
            "from app import collect\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_shared(self):\n"
            "        collect('a')\n"
            "        self.assertEqual(collect('b'), ['a', 'b'])\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = make_project(Path(tmp), BUGGY_APP, leaky_test)
            result = heal_project(root, confirm=True, timeout=60)
            self.assertTrue(result.kept)
            self.assertFalse(result.rolled_back)
            fixed = (root / "app.py").read_text(encoding="utf-8")
            self.assertIn("bucket: list = []", fixed)          # risky fix reverted
            self.assertIn("except Exception:", fixed)  # safe fix kept
            self.assertTrue(any("Attempt 2" in a for a in result.attempts))

    def test_heal_without_confirmation_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_project(Path(tmp), BUGGY_APP, PASSING_TEST)
            with self.assertRaises(ConfirmationRequired):
                heal_project(root, timeout=60)
            self.assertEqual((root / "app.py").read_text(encoding="utf-8"),
                             BUGGY_APP)


if __name__ == "__main__":
    unittest.main()
