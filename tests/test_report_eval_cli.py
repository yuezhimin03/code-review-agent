import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from code_review_agent.analyzer import analyze_source
from code_review_agent.eval_harness import evaluate, render_eval_markdown
from code_review_agent.models import Issue
from code_review_agent.report import render_html, render_markdown, summarize

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def run_cli(*args, cwd=PROJECT_ROOT):
    return subprocess.run(
        [sys.executable, "-m", "code_review_agent", *args],
        capture_output=True, text=True, cwd=cwd, timeout=120)


class TestReport(unittest.TestCase):
    def setUp(self):
        self.issues = analyze_source(
            "import os\n\ndef f(x):\n    return eval(x)\n", "a.py")

    def test_summarize(self):
        summary = summarize(self.issues)
        self.assertEqual(summary["total"], len(self.issues))
        self.assertGreaterEqual(summary["by_severity"]["error"], 1)

    def test_markdown_report(self):
        text = render_markdown(self.issues, "demo",
                               trajectory=["scanned", "merged"])
        self.assertIn("# Code Review Report", text)
        self.assertIn("eval-exec", text)
        self.assertIn("## Trajectory", text)
        self.assertIn("a.py", text)

    def test_html_report_escapes(self):
        evil = Issue("eval-exec", "error", "a.py", 1,
                     "<script>alert(1)</script>", category="security")
        text = render_html([evil], "demo")
        self.assertIn("<!DOCTYPE html>", text)
        self.assertNotIn("<script>alert(1)</script>", text)
        self.assertIn("&lt;script&gt;", text)

    def test_empty_report(self):
        self.assertIn("No issues found", render_markdown([], "clean"))


class TestEval(unittest.TestCase):
    def test_evaluate_metrics(self):
        result = evaluate()
        self.assertGreaterEqual(result["files"], 6)
        self.assertGreater(result["expected_total"], 0)
        self.assertGreaterEqual(result["detection_rate"], 0.9)
        self.assertEqual(result["false_positives"], 0)
        self.assertEqual(result["auto_fix"]["success_rate"], 1.0)
        self.assertTrue(result["rollback"]["correct"])
        for bucket in result["per_rule"].values():
            self.assertIsNotNone(bucket["detection_rate"])

    def test_render_eval_markdown(self):
        text = render_eval_markdown(evaluate())
        self.assertIn("detection rate", text)
        self.assertIn("Rollback correct: True", text)


class TestCLI(unittest.TestCase):
    def test_cli_review_json_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "bad.py"
            target.write_text("import os\n\ndef f(x):\n    return eval(x)\n",
                              encoding="utf-8")
            proc = run_cli("review", str(target), "--format", "json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            rule_ids = {i["rule_id"] for i in payload["issues"]}
            self.assertIn("eval-exec", rule_ids)
            self.assertIn("unused-import", rule_ids)

    def test_cli_review_fail_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "bad.py"
            target.write_text("x = eval('1')\n", encoding="utf-8")
            proc = run_cli("review", str(target), "--fail-on", "error")
            self.assertEqual(proc.returncode, 1)

    def test_cli_fix_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = "import os\n\nprint('x')\n"
            (root / "a.py").write_text(original, encoding="utf-8")
            proc = run_cli("fix", str(root))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Read-only by default", proc.stdout)
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), original)

    def test_cli_fix_apply_with_yes_and_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "app.py").write_text(
                "import sys\n\n\ndef collect(item: str, bucket: list = []) -> list:\n"
                "    bucket.append(item)\n    return bucket\n",
                encoding="utf-8")
            (root / "tests" / "test_app.py").write_text(
                "import sys, unittest\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent.parent))\n"
                "from app import collect\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_no_leak(self):\n"
                "        self.assertEqual(collect('a'), ['a'])\n"
                "        self.assertEqual(collect('b'), ['b'])\n",
                encoding="utf-8")
            proc = run_cli("fix", str(root), "--apply", "--yes")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("bucket: list = None",
                          (root / "app.py").read_text(encoding="utf-8"))

    def test_cli_eval(self):
        proc = run_cli("eval", "--format", "json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn("detection_rate", payload)


if __name__ == "__main__":
    unittest.main()
