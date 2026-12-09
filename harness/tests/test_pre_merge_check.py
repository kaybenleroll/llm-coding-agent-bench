"""Tests for harness/tools/pre_merge_check.

No network: a fake `gh` (PRE_MERGE_GH) serves a fixture PR. Words and left-out
names are invented at run time, so this file holds none. Real gitleaks runs.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import random
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORK = REPO / ".scratch" / "pre-merge-tests"
TOOL_FILES = [".githooks/pre-push", "harness/tools/secretcheck.py", "harness/tools/check_text",
              "harness/tools/pre_merge_check"]

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
if os.environ.get("FAKE_FAIL"):
    sys.exit(1)
fixture = json.load(open(os.environ["FAKE_PR"]))
sys.stdout.write(json.dumps(fixture["view"]) if sys.argv[2] == "view" else fixture["diff"])
"""


def invented(prefix):
    rng = random.SystemRandom()
    return prefix + "".join(rng.choice(string.ascii_lowercase) for _ in range(10))


def diff_of(path, lines):
    body = "".join(f"+{line}\n" for line in lines)
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n{body}")


def unit_line(files=1, adds=2, dels=0):
    return f"Unit size: {files} files, +{adds}/-{dels}"


class PreMergeCheck(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=WORK))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tree = self.tmp / "tree"
        for name in TOOL_FILES:
            target = self.tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, target)
        self.word = invented("zq")
        self.func = invented("fn")
        self.leave_name = invented("nm") + ".py"
        self.write("private-words.local", f"# invented\n{self.word}\n")
        self.write("leave-out.local", f"# invented\nfunc:{self.func}\nname:{self.leave_name}\n")
        gh = self.tmp / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.gh = gh

    def write(self, name, text):
        (self.tree / name).write_text(text)

    def run_check(self, *, title="Add a thing", body=None, diff=None, commits=1, stat=None,
                  number="7", fail=False, messages=None):
        diff = diff if diff is not None else diff_of("src/a.py", ["x = 1", "y = 2"])
        body = body if body is not None else f"Adds a thing.\n\nCloses #1\n\n{unit_line()}\n"
        files, adds, dels = stat or (1, 2, 0)
        view = {"title": title, "body": body, "additions": adds, "deletions": dels,
                "changedFiles": files,
                "commits": [{"oid": f"{i:040x}", "messageHeadline": f"commit {i}",
                             "messageBody": (messages[i] if messages else "Refs #1")}
                            for i in range(commits)]}
        fixture = self.tmp / "pr.json"
        fixture.write_text(json.dumps({"view": view, "diff": diff}))
        env = dict(os.environ, PRE_MERGE_GH=str(self.gh), FAKE_PR=str(fixture))
        if fail:
            env["FAKE_FAIL"] = "1"
        result = subprocess.run([str(self.tree / "harness/tools/pre_merge_check"),
                                 "--skip-tests", number], capture_output=True, env=env, cwd=self.tmp)
        out = (result.stdout + result.stderr).decode(errors="replace")
        for secret in (self.word, self.func, self.leave_name):
            self.assertNotIn(secret, out, "a private term was printed")
        return result.returncode, out

    def test_clean_pass(self):
        code, out = self.run_check()
        self.assertEqual(code, 0, out)

    def test_private_word_in_diff(self):
        code, out = self.run_check(diff=diff_of("src/a.py", ["x = 1", f"# {self.word} here"]))
        self.assertEqual(code, 1, out)
        self.assertIn("src/a.py:2", out)
        self.assertIn("private-words.local line 2", out)

    def test_private_word_in_body(self):
        code, out = self.run_check(body=f"About {self.word}.\n\n{unit_line()}\n")
        self.assertEqual(code, 1, out)
        self.assertIn("PR body", out)

    def test_private_word_in_title(self):
        code, out = self.run_check(title=f"Add {self.word}")
        self.assertEqual(code, 1, out)

    def test_leave_out_function_in_diff(self):
        code, out = self.run_check(diff=diff_of("src/a.py", ["x = 1", f"def {self.func}(): pass"]))
        self.assertEqual(code, 1, out)
        self.assertIn("leave-out.local line 2", out)
        self.assertIn("src/a.py:2", out)

    def test_leave_out_file_name(self):
        code, out = self.run_check(diff=diff_of(f"src/{self.leave_name}", ["x = 1", "y = 2"]))
        self.assertEqual(code, 1, out)
        self.assertIn("left-out file name", out)

    def test_missing_words_list(self):
        (self.tree / "private-words.local").unlink()
        code, out = self.run_check()
        self.assertEqual(code, 2, out)
        self.assertIn("missing", out)

    def test_missing_leave_out_list(self):
        (self.tree / "leave-out.local").unlink()
        code, out = self.run_check()
        self.assertEqual(code, 2, out)
        self.assertIn("missing", out)

    def test_bad_unit_size_line(self):
        code, out = self.run_check(body=f"Adds.\n\n{unit_line(files=3)}\n")
        self.assertEqual(code, 1, out)
        self.assertIn("Unit size", out)

    def test_missing_unit_size_line(self):
        code, out = self.run_check(body="Adds.\n\nCloses #1\n")
        self.assertEqual(code, 1, out)

    def test_several_closing_keywords_on_one_line(self):
        body = f"Closes #1, #2\n\n{unit_line()}\n"
        code, out = self.run_check(body=body, commits=2)
        self.assertEqual(code, 1, out)
        self.assertIn("one closing keyword", out)
        code, out = self.run_check(body=f"Closes #1\nCloses #2\n\n{unit_line()}\n", commits=2)
        self.assertEqual(code, 0, out)

    def test_multi_ref_lines_fail_in_single_commit_pr(self):
        for line in ("Closes #1, #2", "Closes #1 and fixes #2", "Fixed #1 and resolves o/r#2",
                     "resolved o/r#1, o/r#2"):
            code, out = self.run_check(body=f"{line}\n\n{unit_line()}\n", commits=1)
            self.assertEqual(code, 1, line + out)
            self.assertIn("one closing keyword", out)

    def test_one_ref_per_line_and_refs_pass(self):
        body = f"Fixes o/r#1\nresolved #2\nRefs #3, #4\n\n{unit_line()}\n"
        code, out = self.run_check(body=body)
        self.assertEqual(code, 0, out)

    def test_url_refs_count_as_issues(self):
        for line in ("Closes #1, closes https://github.com/o/r/issues/2",
                     "Closes https://github.com/o/r/issues/1 and https://github.com/o/r/issues/2"):
            code, out = self.run_check(body=f"{line}\n\n{unit_line()}\n")
            self.assertEqual(code, 1, line + out)
            self.assertIn("one closing keyword", out)
        code, out = self.run_check(body=f"Closes https://github.com/o/r/issues/1\n\n{unit_line()}\n")
        self.assertEqual(code, 0, out)

    def test_commit_message_closing_keywords(self):
        code, out = self.run_check(messages=["Closes #1, #2"])
        self.assertEqual(code, 1, out)
        self.assertIn("commit", out)
        self.assertIn("one closing keyword", out)
        code, out = self.run_check(messages=["Closes #1\nCloses #2\nRefs #3, #4"])
        self.assertEqual(code, 0, out)

    def test_added_line_starting_plus_plus_is_not_a_header(self):
        lines = ["x = 1", "++ b/other.py", f"# {self.word}"]
        code, out = self.run_check(diff=diff_of("src/a.py", lines), stat=(1, 3, 0),
                                   body=f"Closes #1\n\n{unit_line(adds=3)}\n")
        self.assertEqual(code, 1, out)
        self.assertIn("src/a.py:3", out)
        self.assertNotIn("other.py", out)

    def test_missing_gitleaks_exits_2(self):
        loader = importlib.machinery.SourceFileLoader(
            "tool_under_test", str(self.tree / "harness" / "tools" / "pre_merge_check"))
        spec = importlib.util.spec_from_loader("tool_under_test", loader)
        tool = importlib.util.module_from_spec(spec)
        loader.exec_module(tool)
        self.addCleanup(sys.path.remove, str(self.tree / "harness" / "tools"))
        real_run = subprocess.run

        def fake_run(command, *args, **kwargs):
            if isinstance(command, list) and command[-1:] == ["version"]:
                raise FileNotFoundError(command[0])  # the gitleaks lookup only
            return real_run(command, *args, **kwargs)

        view = {"title": "t", "body": f"Closes #1\n\n{unit_line()}\n", "additions": 2,
                "deletions": 0, "changedFiles": 1,
                "commits": [{"oid": "0" * 40, "messageHeadline": "c", "messageBody": ""}]}
        fixture = self.tmp / "pr.json"
        fixture.write_text(json.dumps({"view": view, "diff": diff_of("src/a.py", ["x = 1", "y = 2"])}))
        err = io.StringIO()
        env = {"PRE_MERGE_GH": str(self.gh), "FAKE_PR": str(fixture)}
        with mock.patch.dict(os.environ, env), mock.patch.object(subprocess, "run", fake_run), \
                contextlib.redirect_stderr(err):
            code = tool.main(["--skip-tests", "7"])
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("gitleaks is not available", err.getvalue())

    def test_gh_failure_exits_non_zero(self):
        code, out = self.run_check(fail=True)
        self.assertEqual(code, 2, out)

    def test_empty_diff_fails(self):
        code, out = self.run_check(diff="")
        self.assertEqual(code, 2, out)
        self.assertIn("empty diff", out)

    def test_mismatched_file_count_fails(self):
        code, out = self.run_check(stat=(2, 2, 0), body=f"Closes #1\n\n{unit_line(files=2)}\n")
        self.assertEqual(code, 2, out)
        self.assertIn("does not match", out)

    def test_unicode_digit_pr_number_fails(self):
        code, out = self.run_check(number="\u0667")
        self.assertNotEqual(code, 0, out)

    def test_missing_gitleaks_fails_closed(self):
        loader = importlib.machinery.SourceFileLoader("hook_under_test",
                                                      str(self.tree / ".githooks" / "pre-push"))
        spec = importlib.util.spec_from_loader("hook_under_test", loader)
        hook = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(self.tree / "harness" / "tools"))
        self.addCleanup(sys.path.remove, str(self.tree / "harness" / "tools"))
        loader.exec_module(hook)
        with mock.patch.object(hook.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaises(hook.CheckError):
                hook.Gitleaks(self.tmp / "gl")


if __name__ == "__main__":
    unittest.main()
