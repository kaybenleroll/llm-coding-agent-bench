"""Tests of tools/cross_check. The model is always the harness's fake server on loopback. Run:

    python3 -m unittest discover -s tools/tests -p 'test_cross_check.py'

The sandbox is replaced by the host's Python, on the small programs written here; one end-to-end test uses the real
sandbox and is skipped without podman and the python image. Work files go to .scratch/cross-check-tests/ (git-ignored);
--out is there too, so the refusal of a folder inside the repository is switched off except in its own test.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
HARNESS = os.path.join(REPO, "harness")
TINY = os.path.join(HARNESS, "tests", "tiny_task")
sys.path.insert(0, HARNESS)
sys.path.insert(0, os.path.join(HARNESS, "tests"))
from mock_server import MockServer   # noqa: E402


def load_tool():
    path = os.path.join(REPO, "tools", "cross_check")
    loader = importlib.machinery.SourceFileLoader("cross_check", path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("cross_check", loader))
    with mock.patch.object(sys, "path", list(sys.path)), mock.patch.object(sys, "dont_write_bytecode", True):
        loader.exec_module(module)
    return module


X = load_tool()

WORK = os.path.join(REPO, ".scratch", "cross-check-tests")
MODELS = ["alder/one", "birch/two", "cedar/three"]
GOOD = "import sys\nprint(sum(int(x) for x in sys.stdin.read().split()))\n"
ZERO = "print(0)\n"
ONE = "print(1)\n"
CRASH = "raise SystemExit(3)\n"
BROKEN = "def (\n"


def reply(code=GOOD, **more):
    return dict({"content": "```python\n%s```\n" % code}, **more)


def host_compile(language, src, build, timeout_s, *a, **kw):
    with open(os.path.join(src, "solution.py"), encoding="utf-8") as fh:
        try:
            compile(fh.read(), "solution.py", "exec")
        except SyntaxError:
            return "compile-error", 0.0, 1
    return "ok", 0.0, 0


def host_run(language, src, build, in_path, expected, limit_s, *a, **kw):
    with open(in_path, "rb") as stdin:
        done = subprocess.run([sys.executable, "-I", os.path.join(src, "solution.py")], stdin=stdin,
                              capture_output=True, timeout=30)
    if done.returncode != 0:
        return "crash", 0.0, done.returncode, done.stdout, None
    if done.stdout != expected:
        return "wrong-answer", 0.0, 0, done.stdout, X.G.diff_detail(expected, done.stdout)
    return "pass", 0.0, 0, done.stdout, None


class Base(unittest.TestCase):
    sandbox = False

    def setUp(self):
        self.dir = os.path.join(WORK, self.id().split(".")[-1])
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir)
        self.out = os.path.join(self.dir, "out")
        self.in_repo = X.in_repo
        patch = mock.patch.object(X, "in_repo", lambda path: False)
        patch.start()
        self.addCleanup(patch.stop)
        if not self.sandbox:
            for target, name, value in ((X.G, "run_compile", host_compile), (X.G, "run_one", host_run),
                                        (X.timing, "require_image", lambda *a: None),
                                        (X.timing, "container_version", lambda: "0" * 64)):
                patch = mock.patch.object(target, name, value)
                patch.start()
                self.addCleanup(patch.stop)

    def run_file(self, **fields):
        path = os.path.join(self.dir, "cross.local.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(dict({"models": MODELS}, **fields), fh)
        return path

    def check(self, s, *extra, billing="free", out=None, tasks_file=None, tasks="tiny", rungs="0", **fields):
        argv = ["--run-file", self.run_file(**fields), "--out", out or self.out, "--base-url", s.base_url,
                "--billing", billing, "--tasks-file", tasks_file or os.path.join(TINY, "tasks.json"),
                "--tasks", tasks, "--rungs", rungs, "--cap-s", "30", *extra]
        out_text, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_text), contextlib.redirect_stderr(err):
            code = X.main(argv)
        return code, out_text.getvalue(), err.getvalue()

    def server(self, *script):
        s = MockServer()
        s.script = list(script)
        s.__enter__()
        self.addCleanup(s.__exit__, None, None, None)
        return s

    def records(self):
        found = []
        for root, _, files in os.walk(self.out):
            found += [os.path.join(root, f) for f in files if "_try" in f]
        return sorted(found)


class CheckTests(Base):
    def test_three_programs_that_agree_pass(self):
        s = self.server(reply(), reply(), reply())
        code, out, err = self.check(s)
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("PASSED", out)
        self.assertIn("3 programs run on 2 tests, 0 with a disagreement", out)
        self.assertEqual([r["model"] for r in s.requests], MODELS)
        for request in s.requests:
            self.assertEqual([m["role"] for m in request["messages"]], ["user"])
        self.assertEqual(len(self.records()), 3)
        reports = [f for f in os.listdir(self.out) if f.startswith("report-")]
        with open(os.path.join(self.out, reports[0]), encoding="utf-8") as fh:
            self.assertTrue(fh.read().endswith("on every test\nexit 0\n"))

    def test_every_disagreement_is_reported_with_who_said_what(self):
        s = self.server(reply(), reply(ZERO), reply(CRASH))
        code, out, _ = self.check(s, rungs="1")                  # nested: the tests of levels 0 and 1
        self.assertEqual(code, 1, out)
        for name in ("r0_a", "r0_b", "r1_a"):
            self.assertIn("DISAGREEMENT on test %s\n    alder/one: the expected output\n    birch/two: other output 1"
                          % name, out)
        self.assertEqual(out.count("cedar/three: no output to compare: crash"), 3)
        self.assertNotIn("check the test", out)

    def test_two_different_wrong_outputs_are_told_apart(self):
        code, out, _ = self.check(self.server(reply(ZERO), reply(ONE), reply(ZERO)))
        self.assertEqual(code, 1, out)
        self.assertIn("alder/one, cedar/three: other output 1", out)
        self.assertIn("birch/two: other output 2", out)

    def test_programs_that_agree_against_the_expected_output_point_at_the_test(self):
        code, out, _ = self.check(self.server(reply(ZERO), reply(ZERO), reply(ZERO)))
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("check the test"), 2)
        self.assertIn("2 where only the expected output differs", out)

    def test_a_program_that_does_not_compile_is_a_disagreement(self):
        code, out, _ = self.check(self.server(reply(), reply(BROKEN), reply()))
        self.assertEqual(code, 1, out)
        self.assertIn("the program of birch/two does not compile", out)
        self.assertIn("2 programs run on 2 tests, 0 with a disagreement", out)

    def test_a_missing_program_does_not_pass_and_only_it_is_asked_again(self):
        s = self.server(reply(), {"status": 500}, {"content": "no code here"}, reply(), reply())
        code, out, _ = self.check(s)
        self.assertEqual(code, 5, out)
        self.assertIn("MISSING: no program from birch/two", out)
        self.assertIn("MISSING: no program from cedar/three", out)
        code, out, _ = self.check(s)
        self.assertEqual(code, 0, out)
        self.assertEqual([r["model"] for r in s.requests], MODELS + MODELS[1:])
        self.assertEqual(len(self.records()), 5)

    def test_collected_programs_are_reused_until_the_settings_change(self):
        s = self.server(*[reply()] * 6)
        self.assertEqual(self.check(s)[0], 0)
        self.assertEqual(self.check(s)[0], 0)
        self.assertEqual(len(s.requests), 3)
        self.assertEqual(self.check(s, "--seed-base", "7")[0], 0)
        self.assertEqual(len(s.requests), 6)

    def test_the_description_alone_is_sent(self):
        for name, text in (("start.py", "STARTING_PROGRAM = 1\n"), ("symptoms.md", "THE ERROR REPORT\n")):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        shutil.copytree(os.path.join(TINY, "tests"), os.path.join(self.dir, "tests"))
        tasks = os.path.join(self.dir, "tasks.json")
        with open(tasks, "w", encoding="utf-8") as fh:
            json.dump({"fix": {"spec": os.path.join(TINY, "SPEC.md"), "tests_dir": "tests", "tests_version": "1",
                               "rungs": [0], "rung_policy": "own",
                               "start": {"files": {"python": "start.py"}, "requests": {"symptoms": "symptoms.md"}}}}, fh)
        s = self.server(*[reply()] * 3)
        code, out, err = self.check(s, tasks_file=tasks, tasks="fix")
        self.assertEqual(code, 0, out + err)
        for request in s.requests:
            prompt = request["messages"][0]["content"]
            self.assertIn("small sums", prompt)
            for hidden in ("STARTING_PROGRAM", "THE ERROR REPORT", "existing program", "SECRET-RATIONALE"):
                self.assertNotIn(hidden, prompt)

    def test_a_dry_run_sends_and_writes_nothing(self):
        s = self.server()
        code, out, _ = self.check(s, "--dry-run", billing="per-request", budget_usd=1.0)
        self.assertEqual(code, 0, out)
        self.assertIn("collected=False", out)
        self.assertIn("budget: cap 1 USD, recorded spend: 0 USD", out)
        self.assertEqual(s.requests, [])
        self.assertFalse(os.path.exists(self.out))


class SpendTests(Base):
    def test_the_cap_holds_back_requests_and_counts_earlier_runs(self):
        s = self.server(reply(cost=0.6), reply(cost=0.6), reply(cost=0.6))
        code, out, _ = self.check(s, billing="per-request", budget_usd=1.0)
        self.assertEqual(code, 6, out)
        self.assertEqual(len(s.requests), 2)
        self.assertIn("cedar/three: not asked (cost cap)", out)
        self.assertIn("recorded spend under --out: 1.2 USD of 1", out)
        self.assertEqual(self.check(s, billing="per-request", budget_usd=1.0)[0], 6)
        self.assertEqual(len(s.requests), 2)
        code, out, _ = self.check(s, "--budget-usd", "2", billing="per-request", budget_usd=1.0)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(s.requests), 3)

    def test_the_cap_counts_the_requests_of_other_models(self):
        s = self.server(reply(cost=0.5), reply(cost=0.5), reply(cost=0.5))
        self.assertEqual(self.check(s, billing="per-request", budget_usd=2.0)[0], 0)
        others = ["elm/a", "fir/b", "gum/c"]
        code, out, _ = self.check(s, billing="per-request", budget_usd=1.5, models=others)
        self.assertEqual(code, 6, out)
        self.assertEqual(len(s.requests), 3)

    def test_a_cost_that_is_not_known_stops_the_asking(self):
        s = self.server(reply(), reply(cost=0.1))
        code, out, _ = self.check(s, billing="per-request", budget_usd=1.0)
        self.assertEqual(code, 6, out)
        self.assertIn("cost unknown", out)
        self.assertEqual(len(s.requests), 1)
        code, out, _ = self.check(s, billing="per-request", budget_usd=1.0)
        self.assertEqual(code, 6, out)
        self.assertEqual(len(s.requests), 1)

    def test_per_request_billing_needs_a_budget(self):
        s = self.server()
        code, _, err = self.check(s, billing="per-request")
        self.assertEqual(code, 2)
        self.assertIn("needs a budget", err)
        self.assertEqual(s.requests, [])


class RefusalTests(Base):
    def refused(self, s, expect, **kw):
        code, out, err = self.check(s, **kw)
        self.assertEqual(code, 2, out)
        self.assertIn(expect, err)
        self.assertEqual(s.requests, [])

    def test_three_models_from_different_providers(self):
        s = self.server()
        for models in (MODELS[:2], MODELS + ["dogwood/four"], ["alder/one", "Alder/two", "cedar/three"],
                       ["one", "birch/two", "cedar/three"]):
            with self.subTest(models=models):
                self.refused(s, "three different providers", models=models)

    def test_the_programs_cannot_go_into_the_repository(self):
        s = self.server()
        with mock.patch.object(X, "in_repo", self.in_repo):
            for out in (REPO, os.path.join(REPO, "results", "cross"), self.out):
                with self.subTest(out=out):
                    self.refused(s, "outside this repository", out=out)
        self.assertFalse(os.path.exists(self.out))

    def test_what_counts_as_inside_the_repository(self):
        self.assertFalse(self.in_repo(os.sep))
        link = os.path.join(self.dir, "link")
        os.symlink(os.sep, link)
        self.assertFalse(self.in_repo(link))                      # followed: it leads out
        self.assertTrue(self.in_repo(os.path.join(self.dir, "not", "made", "yet")))
        with mock.patch.object(X, "REPO", self.dir):              # another folder of the same clone: a worktree of it
            self.assertTrue(self.in_repo(os.path.join(REPO, "tools")))

    def test_test_files_that_do_not_match_their_list(self):
        listing = os.path.join(self.dir, "list.json")
        with open(listing, "w", encoding="utf-8") as fh:
            json.dump({"tests_version": "tiny-1", "files": {"tests/r0_a.in": "0" * 64}}, fh)
        s = self.server()
        code, _, err = self.check(s, "--tests-list", listing)
        self.assertEqual(code, 2)
        self.assertIn("do not match", err)
        self.assertEqual(s.requests, [])

    def test_a_missing_image_is_found_before_anything_is_asked(self):
        with mock.patch.object(X.timing, "require_image", side_effect=X.timing.MeasureError("no image")):
            self.refused(self.server(), "no image")


def have_sandbox():
    if shutil.which("podman") is None:
        return False
    image = "localhost/coding-sandbox-python:" + X.timing.container_version()[:12]
    return subprocess.run(["podman", "image", "exists", image], capture_output=True).returncode == 0


@unittest.skipUnless(have_sandbox(), "needs podman and the python image (containers/build python)")
class SandboxTests(Base):
    sandbox = True

    def test_end_to_end_in_the_sandbox(self):
        code, out, err = self.check(self.server(reply(), reply(ZERO), reply(CRASH)))
        self.assertEqual(code, 1, out + err)
        self.assertIn("alder/one: the expected output", out)
        self.assertIn("birch/two: other output 1", out)
        self.assertIn("cedar/three: no output to compare: crash", out)


if __name__ == "__main__":
    unittest.main()
