"""Tests of tools/cross_check. The model is always the harness's fake server on loopback. Run:

    python3 -m unittest discover -s tools/tests -p 'test_cross_check.py'

The sandbox is replaced by the host's Python, on the small programs written here; one end-to-end test uses the real
sandbox and is skipped without podman and the python image. Work files go to .scratch/cross-check-tests/ (git-ignored);
--out is there too, so the refusal of a folder inside the repository is switched off except in its own test.
"""
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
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
        return self.main(["--run-file", self.run_file(**fields), "--out", out or self.out, "--base-url", s.base_url,
                          "--billing", billing, "--tasks-file", tasks_file or os.path.join(TINY, "tasks.json"),
                          "--tasks", tasks, "--rungs", rungs, "--cap-s", "30", *extra])

    def main(self, argv):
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


    def test_a_reply_that_is_not_utf8_is_still_recorded_and_counted(self):
        odd = reply(GOOD + "# \ud800\n", cost=0.6)            # half of a surrogate pair, as JSON can hold it
        s = self.server(odd, odd, odd)
        code, out, err = self.check(s, billing="per-request", budget_usd=1.0)
        self.assertEqual((code, err), (6, ""), out)
        self.assertEqual(len(self.records()), 2)
        with open(self.records()[0], encoding="utf-8") as fh:
            record = json.load(fh)
        self.assertEqual(record["cost"]["usd"], 0.6)
        self.assertIn("# \ufffd", record["code"])
        self.assertEqual(self.check(s, billing="per-request", budget_usd=1.0)[0], 6)
        self.assertEqual(len(s.requests), 2)


class CutOffTests(Base):
    """A run that stops while a request is out."""

    def cut_off_at(self, s, nth, billing):
        sent = []
        real = X.C.stream_chat

        def stream_chat(*a, **kw):
            sent.append(a)
            if len(sent) == nth:
                raise KeyboardInterrupt
            return real(*a, **kw)

        with mock.patch.object(X.C, "stream_chat", stream_chat), self.assertRaises(KeyboardInterrupt):
            self.check(s, billing=billing, budget_usd=1.0)

    def test_a_cut_off_request_stops_a_paid_rerun_until_its_record_is_moved(self):
        s = self.server(*[reply(cost=0.1)] * 3)
        self.cut_off_at(s, 2, "per-request")
        self.assertEqual(len(s.requests), 1)
        left = [p for p in self.records() if "birch_two" in p]
        code, out, _ = self.check(s, billing="per-request", budget_usd=1.0)
        self.assertEqual(code, 6, out)
        self.assertEqual(len(s.requests), 1)
        self.assertIn("cost unknown for %s" % left[0], out)
        out = self.check(s, "--dry-run", billing="per-request", budget_usd=1.0)[1]
        self.assertIn("recorded spend: 0.1 USD known, plus 1 of unknown cost", out)
        self.assertEqual(out.count("collected=True"), 1)
        os.rename(left[0], os.path.join(self.dir, "moved.json"))
        code, out, _ = self.check(s, billing="per-request", budget_usd=1.0)
        self.assertEqual(code, 0, out)
        self.assertEqual([r["model"] for r in s.requests], MODELS)

    def test_a_cut_off_request_that_costs_nothing_is_asked_again(self):
        s = self.server(*[reply()] * 3)
        self.cut_off_at(s, 2, "free")
        code, out, _ = self.check(s)
        self.assertEqual(code, 0, out)
        self.assertEqual([r["model"] for r in s.requests], MODELS)
        code, out, _ = self.check(s, billing="per-request", budget_usd=1.0)      # free requests are not spend
        self.assertEqual(code, 0, out)


class AnswerTests(Base):
    """Which answers are kept, and how what a program did is read."""

    def unused(self, s, step, *extra):
        """`step` is the second model's answer: it holds a program, which must not be kept."""
        s.script = [reply(), step, reply(), reply()]
        code, out, _ = self.check(s, *extra)
        self.assertEqual(code, 5, out)
        self.assertIn("MISSING: no program from birch/two", out)
        code, out, _ = self.check(s, *extra)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(s.requests), 4)

    def test_an_answer_stopped_at_the_token_limit_is_not_kept(self):
        self.unused(self.server(), reply(finish="length"))

    def test_an_answer_cut_off_by_the_wall_clock_is_not_kept(self):
        never = threading.Event()
        self.addCleanup(never.set)
        self.unused(self.server(), reply(wait_midway=never), "--cap-s", "1")

    def test_an_answer_from_a_broken_stream_is_not_kept(self):
        self.unused(self.server(), {"content": reply()["content"], "drop": True})

    def fake_run(self, status, detail=None, output=None):
        seen = []

        def run_one(language, src, build, in_path, expected, limit_s, *a, **kw):
            seen.append(limit_s)
            return status, 0.0, 0, expected if output == "expected" else output, detail

        patch = mock.patch.object(X.G, "run_one", run_one)
        patch.start()
        self.addCleanup(patch.stop)
        return seen

    def test_a_right_output_over_the_time_limit_agrees(self):
        seen = self.fake_run("over-limit", output="expected")
        code, out, _ = self.check(self.server(*[reply()] * 3), "--limit-s", "7")
        self.assertEqual(code, 0, out)
        self.assertEqual(set(seen), {7.0})

    def test_outputs_too_large_to_keep_are_not_taken_to_be_the_same(self):
        self.fake_run("wrong-answer", "output too large")
        code, out, _ = self.check(self.server(*[reply()] * 3))
        self.assertEqual(code, 1, out)
        self.assertIn("no output to compare: wrong-answer (output too large)", out)
        self.assertNotIn("check the test", out)

    def test_one_program_alone_does_not_put_the_test_in_doubt(self):
        code, out, _ = self.check(self.server(reply(BROKEN), reply(BROKEN), reply(ZERO)))
        self.assertEqual(code, 1, out)
        self.assertIn("1 programs run", out)
        self.assertNotIn("check the test", out)


class ReuseTests(Base):
    def test_a_changed_description_or_address_asks_again(self):
        spec = os.path.join(self.dir, "SPEC.md")
        shutil.copy(os.path.join(TINY, "SPEC.md"), spec)
        shutil.copytree(os.path.join(TINY, "tests"), os.path.join(self.dir, "tests"))
        tasks = os.path.join(self.dir, "tasks.json")
        with open(tasks, "w", encoding="utf-8") as fh:
            json.dump({"tiny": {"spec": "SPEC.md", "tests_dir": "tests", "tests_version": "1", "rungs": [0],
                                "rung_policy": "own"}}, fh)
        first, other = self.server(*[reply()] * 6), self.server(*[reply()] * 3)
        for _ in range(2):
            self.assertEqual(self.check(first, tasks_file=tasks)[0], 0)
        self.assertEqual(len(first.requests), 3)
        self.assertEqual(self.check(other, tasks_file=tasks)[0], 0)
        self.assertEqual(len(other.requests), 3)
        with open(spec, encoding="utf-8") as fh:
            text = fh.read()
        with open(spec, "w", encoding="utf-8") as fh:
            fh.write(text.replace("at most 100 integers", "at most 200 integers"))
        self.assertEqual(self.check(first, tasks_file=tasks)[0], 0)
        self.assertEqual(len(first.requests), 6)

    def test_an_out_folder_with_pattern_characters_is_read_back(self):
        s = self.server(*[reply()] * 3)
        for _ in range(2):
            code, out, _ = self.check(s, out=os.path.join(self.dir, "run[1]"))
            self.assertEqual(code, 0, out)
        self.assertEqual(len(s.requests), 3)


class PaidEndpointTests(Base):
    """A run through a catalogue endpoint of kind openrouter with a key, as a real run is, but the endpoint is the fake
    server, the catalogue and the keys folder are made here and the key is not one."""

    KEY = "fake/key+not.real=x"
    PINS = ["host-a", "host-b", "host-c"]

    def setUp(self):
        super().setUp()
        self.s = self.server()
        keys = os.path.join(self.dir, "keys")
        os.mkdir(keys, 0o700)
        os.chmod(keys, 0o700)
        with open(os.path.join(keys, "fake"), "w", encoding="ascii") as fh:
            fh.write(self.KEY + "\n")
        os.chmod(os.path.join(keys, "fake"), 0o600)
        catalogue = os.path.join(self.dir, "endpoints.json")
        with open(catalogue, "w", encoding="utf-8") as fh:
            json.dump({"endpoints": {"paid": {"base_url": self.s.base_url, "kind": "openrouter",
                                              "billing": "per-request", "key": "fake"}}}, fh)
        for target, name, value in ((X.CF, "CATALOGUE_PATH", catalogue), (X.CF, "KEYS_DIR", keys),
                                    (X.R, "LOOKUP_DELAYS", (0,))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def paid(self, reasoning=None):
        models = [{"model": m, "provider": p} for m, p in zip(MODELS, self.PINS)]
        if reasoning:
            models[0]["reasoning"] = reasoning
        path = self.run_file(endpoint="paid", budget_usd=1.0, models=models)
        return self.main(["--run-file", path, "--out", self.out, "--tasks-file", os.path.join(TINY, "tasks.json"),
                          "--tasks", "tiny", "--rungs", "0", "--cap-s", "30"])

    def test_the_pin_the_key_and_the_headers_are_sent_and_the_key_is_not_stored(self):
        self.s.script = [reply(cost=0.1), reply(cost=0.1), reply(cost=0.1)]
        code, out, err = self.paid()
        self.assertEqual(code, 0, out + err)
        self.assertEqual([r["provider"]["only"] for r in self.s.requests], [[p] for p in self.PINS])
        self.assertEqual([r["provider"]["allow_fallbacks"] for r in self.s.requests], [False] * 3)
        for headers in self.s.headers_seen:
            self.assertEqual(headers["Authorization"], "Bearer " + self.KEY)
            self.assertEqual(headers["X-OpenRouter-Metadata"], "enabled")
        for root, _, files in os.walk(self.out):
            for name in files:
                with open(os.path.join(root, name), "rb") as fh:
                    self.assertNotIn(self.KEY.encode(), fh.read())

    def test_a_reasoning_setting_is_sent_and_a_change_asks_again(self):
        self.s.script = [reply(cost=0.01) for _ in range(5)]
        for effort, asked in (("high", 3), ("high", 3), ("low", 4), (None, 5)):
            with self.subTest(effort=effort):
                code, out, err = self.paid(effort and {"effort": effort})
                self.assertEqual(code, 0, out + err)
                self.assertEqual(len(self.s.requests), asked)
        self.assertEqual([r.get("reasoning") for r in self.s.requests],
                         [{"effort": "high"}, None, None, {"effort": "low"}, None])

    def test_a_recorded_cost_that_was_not_known_is_looked_up_and_counted(self):
        self.s.script = [reply(id="gen-1"), reply(cost=0.5), reply(cost=0.5)]
        code, out, _ = self.paid()                           # the lookup finds nothing yet
        self.assertEqual(code, 6, out)
        self.assertIn("cost unknown", out)
        self.assertEqual(len(self.s.requests), 1)
        del self.s.gets[:]
        self.s.generation = [{"total_cost": 0.9}]
        code, out, _ = self.paid()
        self.assertEqual(code, 6, out)                       # 0.9 looked up and 0.5 more: the third is held back
        self.assertEqual(len(self.s.requests), 2)
        self.assertIn("recorded spend under --out: 1.4 USD of 1", out)
        [(path, headers)] = self.s.gets
        self.assertEqual(path, "/v1/generation?id=gen-1")
        self.assertEqual(headers["Authorization"], "Bearer " + self.KEY)


    def test_a_key_is_not_sent_over_plain_http_and_nothing_is_recorded(self):
        with open(X.CF.CATALOGUE_PATH, "w", encoding="utf-8") as fh:
            json.dump({"endpoints": {"paid": {"base_url": "http://host.invalid/v1", "kind": "openrouter",
                                              "billing": "per-request", "key": "fake"}}}, fh)
        code, _, err = self.paid()
        self.assertEqual(code, 2)
        self.assertIn("plain http", err)
        self.assertNotIn(self.KEY, err)
        self.assertFalse(os.path.exists(self.out))


class RefusalTests(Base):
    def refused(self, s, expect, **kw):
        code, out, err = self.check(s, **kw)
        self.assertEqual(code, 2, out)
        self.assertIn(expect, err)
        self.assertEqual(s.requests, [])

    def test_what_would_check_nothing_is_refused(self):
        tasks = os.path.join(self.dir, "tasks.json")
        with open(tasks, "w", encoding="utf-8") as fh:
            json.dump({"bare": {"spec": os.path.join(TINY, "SPEC.md"), "tests_dir": os.path.join(TINY, "tests"),
                                "tests_version": "1", "rungs": [0, 2], "rung_policy": "own"}}, fh)
        s = self.server()
        self.refused(s, "no selected task has a selected level", rungs="9")
        self.refused(s, "no selected task has a selected level", tasks="")
        self.refused(s, "no tests for level 2", tasks_file=tasks, tasks="bare", rungs="2")
        self.refused(s, "unknown task", tasks="other")
        code, _, err = self.check(s, "--languages", "cobol")
        self.assertEqual((code, err), (2, "refused: unknown language\n"))

    def test_bad_options_are_refused(self):
        s = self.server()
        self.refused(s, "bad value for --rungs", rungs="x")
        for limit in ("0", "-1", "nan", "90000"):
            with self.subTest(limit=limit):
                code, _, err = self.check(s, "--limit-s", limit)
                self.assertEqual((code, err), (2, "usage: bad value for --limit-s\n"))
        for argv in (["--out", self.out], ["--run-file", self.run_file()]):
            with self.subTest(argv=argv[0]):
                code, _, err = self.main(argv)
                self.assertEqual((code, err), (2, "usage: --run-file and --out are required\n"))

    def test_the_languages_of_the_run_file_are_used(self):
        code, out, err = self.check(self.server(), "--dry-run", languages=["go"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("tiny level 0 go", out)
        self.assertNotIn("python", out)

    def test_the_shipped_tasks_have_their_test_files_checked(self):
        listing = os.path.join(self.dir, "list.json")
        with open(listing, "w", encoding="utf-8") as fh:
            json.dump({"tests_version": "1", "files": {"T1/r0_no_such_test.in": "0" * 64}}, fh)
        s = self.server()
        with mock.patch.object(X.R, "DEFAULT_TESTS_LIST", listing):
            self.refused(s, "do not match", tasks_file=X.P.TASKS_PATH, tasks="recurrence")

    def test_a_list_of_another_test_version_is_refused(self):
        listing = os.path.join(self.dir, "list.json")
        with open(os.path.join(TINY, "tests", "r0_a.in"), "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        with open(listing, "w", encoding="utf-8") as fh:
            json.dump({"tests_version": "9", "files": {"tests/r0_a.in": digest}}, fh)
        s = self.server()
        code, _, err = self.check(s, "--tests-list", listing)
        self.assertEqual(code, 2)
        self.assertIn("the registry says tests_version", err)
        self.assertEqual(s.requests, [])

    def test_git_settings_of_the_caller_do_not_decide_where_a_folder_is(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": X.git_dir(REPO)}):
            self.assertFalse(self.in_repo(os.sep))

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

    def test_the_path_that_is_checked_is_the_path_written_to(self):
        repo, elsewhere = (os.path.join(self.dir, d) for d in ("repo", "elsewhere"))
        os.makedirs(os.path.join(elsewhere, "deep"))
        os.makedirs(repo)
        os.symlink(os.path.join(elsewhere, "deep"), os.path.join(repo, "link"))
        s = self.server(reply(), reply(), reply())
        with mock.patch.object(X, "in_repo", self.in_repo), mock.patch.object(X, "REPO", repo), \
                mock.patch.object(X, "git_dir", lambda folder: None):       # the two folders stand for two places
            code, out, err = self.check(s, out=os.path.join(repo, "link", "..", "x"))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(os.listdir(repo), ["link"])
        self.assertIn("alder_one", os.listdir(os.path.join(elsewhere, "x")))

    def test_the_readme_run_file_checks_every_level(self):
        with open(os.path.join(REPO, "README.md"), encoding="utf-8") as fh:
            section = fh.read().split("### Checking new tests with other providers' models")[1]
        start = section.index('    {"endpoint"')
        path = os.path.join(self.dir, "cross.local.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(section[start:section.index("\n\n", start)])
        code, out, err = self.main(["--run-file", path, "--out", self.out, "--base-url", "http://127.0.0.1:9/v1",
                                    "--billing", "per-request", "--tasks-file", os.path.join(TINY, "tasks.json"),
                                    "--tasks", "tiny", "--dry-run"])
        self.assertEqual(code, 0, out + err)
        for level in (0, 1):
            self.assertIn("tiny level %d python" % level, out)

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
