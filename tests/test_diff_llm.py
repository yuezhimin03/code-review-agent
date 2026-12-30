import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from code_review_agent.analyzer import analyze_source
from code_review_agent.diff import (classify_issues, get_changed_lines,
                                    parse_unified_diff)
from code_review_agent.llm import (DeepSeekReviewer, MockLLMReviewer,
                                   get_reviewer, high_risk_snippets,
                                   merge_issues)
from code_review_agent.models import Issue


class TestDiff(unittest.TestCase):
    def test_parse_unified_diff(self):
        diff = ("diff --git a/app.py b/app.py\n"
                "--- a/app.py\n+++ b/app.py\n"
                "@@ -1,2 +1,3 @@\n+import os\n"
                "@@ -10 +11,2 @@\n+x = 1\n+y = 2\n")
        changed = parse_unified_diff(diff)
        self.assertEqual(changed["app.py"], {1, 2, 3, 11, 12})

    def test_classify_new_vs_existing_with_context(self):
        issues = analyze_source(
            "import os\nimport sys\nimport json\nimport re\nimport math\n",
            "app.py")
        new, existing = classify_issues(issues, {"app.py": {1}}, context=2)
        self.assertEqual([i.line for i in new], [1, 2, 3])
        self.assertEqual([i.line for i in existing], [4, 5])
        self.assertTrue(all(i.is_new for i in new))

    def test_get_changed_lines_non_repo_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(get_changed_lines(tmp))

    def test_get_changed_lines_real_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}
            def git(*args):
                subprocess.run(["git", "-C", tmp, *args], check=True,
                               capture_output=True, env=env)
            git("init", "-q")
            git("config", "user.email", "test")
            git("config", "user.name", "Test")
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "init")
            (root / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
            changed = get_changed_lines(root)
            self.assertIsNotNone(changed)
            self.assertIn(2, changed["app.py"])


class TestLLM(unittest.TestCase):
    def test_mock_reviewer_structured(self):
        snippets = [{"file": "a.py", "line": 2, "rule_id": "eval-exec",
                     "category": "security",
                     "code": "1: def f(x):\n2:     return eval(x)"}]
        issues = MockLLMReviewer().review(snippets)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].source, "mock-llm")
        self.assertEqual(issues[0].line, 2)

    def test_merge_dedup_keeps_higher_severity(self):
        rule = Issue("eval-exec", "error", "a.py", 2, "rule says eval",
                     category="security", source="rule")
        llm = Issue("llm-semantic", "warning", "a.py", 2, "llm agrees",
                    category="security", source="mock-llm")
        merged = merge_issues([rule], [llm])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].severity, "error")
        self.assertIn("llm agrees", merged[0].message)

    def test_merge_keeps_distinct(self):
        a = Issue("unused-import", "warning", "a.py", 1, "unused",
                  category="unused")
        b = Issue("llm-semantic", "error", "a.py", 5, "risky",
                  category="security", source="llm")
        self.assertEqual(len(merge_issues([a], [b])), 2)

    def test_deepseek_parse_response(self):
        snippet = {"file": "a.py", "line": 3, "category": "security"}
        text = ('```json\n[{"line": 3, "severity": "error", '
                '"category": "security", "message": "bad", '
                '"suggestion": "fix it"}]\n```')
        issues = DeepSeekReviewer.parse_response(text, snippet)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].source, "llm")

    def test_deepseek_parse_garbage(self):
        snippet = {"file": "a.py", "line": 1, "category": "security"}
        self.assertEqual(DeepSeekReviewer.parse_response("no json", snippet), [])

    def test_no_key_falls_back_to_mock(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsInstance(get_reviewer(), MockLLMReviewer)
            self.assertFalse(DeepSeekReviewer().available)

    def test_high_risk_snippets_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text(
                "import os\n\ndef f(x: str) -> object:\n    return eval(x)\n",
                encoding="utf-8")
            from code_review_agent.analyzer import analyze_path
            snippets = high_risk_snippets(analyze_path(root), root)
            self.assertEqual(len(snippets), 1)
            self.assertEqual(snippets[0]["rule_id"], "eval-exec")


if __name__ == "__main__":
    unittest.main()
