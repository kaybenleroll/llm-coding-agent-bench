"""Tests of the marking script (harness/grade.py) and the limits (harness/limits.py), run on a tiny task that is not
part of the benchmark.

The task (tiny_task) is to print the sum of the integers on standard input. Four small programs stand in for a
model's answer: good, wrong, slow and crash (tiny_task/programs). The programs run in the Python sandbox, so the tests
that mark need podman and the python image of the current container version (containers/build python); they are
skipped otherwise. The limit tests need neither. Standard library only. Run:

    python3 -I harness/tests/test_grade.py

Work files go to <repo>/.scratch/grade-tests (git-ignored).
"""
import json
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
REPO = os.path.dirname(HARNESS)
sys.path.insert(0, HARNESS)
import answers as AN  # noqa: E402
import grade  # noqa: E402
import limits  # noqa: E402

WORK = os.path.join(REPO, ".scratch", "grade-tests")
TINY = os.path.join(HERE, "tiny_task")
PROGRAMS = os.path.join(TINY, "programs")
LIMITS = os.path.join(TINY, "limits.json")


def have_sandbox():
    if shutil.which("podman") is None:
        return False
    version = subprocess.run([os.path.join(REPO, "containers", "fingerprint")], capture_output=True, text=True)
    if version.returncode != 0:
        return False
    image = "localhost/coding-sandbox-python:" + version.stdout.strip()[:12]
    return subprocess.run(["podman", "image", "exists", image], capture_output=True).returncode == 0


def fresh(name):
    path = os.path.join(WORK, name)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)
    return path


def tiny_tests(path, names):
    """Copy the named test files (without extension) of the tiny task into path."""
    for n in names:
        for ext in (".in", ".out"):
            shutil.copy(os.path.join(TINY, "tests", n + ext), path)
    return path


def one_file(name, expected="2\n"):
    path = fresh(name + "-tests")
    with open(os.path.join(path, "t.in"), "w") as f:
        f.write("x\n")
    with open(os.path.join(path, "t.out"), "w") as f:
        f.write(expected)
    return path


def solution(name, source=None, program=None):
    """A src folder holding solution.py: the source text, or a program of the tiny task. Returns (src, build)."""
    base = fresh(name + "-work")
    os.makedirs(os.path.join(base, "src"))
    os.makedirs(os.path.join(base, "build"))
    if program:
        shutil.copy(os.path.join(PROGRAMS, program), os.path.join(base, "src", "solution.py"))
    else:
        with open(os.path.join(base, "src", "solution.py"), "w") as f:
            f.write(source)
    return os.path.join(base, "src"), os.path.join(base, "build")


def run_grade(work, path, seconds, **kw):
    """Mark `work` (src, build) on the tests in path; every test gets the limit `seconds`."""
    names = sorted(f[:-3] for f in os.listdir(path) if f.endswith(".in"))
    lines = []
    summary = grade.grade_dir("python", work[0], work[1], path, {n: (seconds, None) for n in names},
                              emit=lines.append, **kw)
    return [json.loads(x) for x in lines[1:-1]], summary


class AnswerTests(unittest.TestCase):
    """The checker of a task that asks questions (answers.py), on made-up questions. No sandbox."""

    TESTS = os.path.join(HERE, "tiny_questions", "tests")
    RIGHT = "1: 4\n2: pot\n3: assam, rooibos\n4: assam\n"

    def marks(self, reply, **kw):
        got = AN.grade(self.TESTS, reply, **kw)
        self.assertEqual(got["status"], "graded", got)
        return got

    def statuses(self, reply):
        return ["format" if t.get("format_failure") else t["status"] for t in self.marks(reply)["tests"]]

    def test_the_record_of_a_right_reply(self):
        got = self.marks(self.RIGHT)
        self.assertEqual((got["correct"], got["total"], got["format_failures"], got["forbidden_attempts"], got["passed"]),
                         (4, 4, 0, 0, True))
        self.assertEqual([t["test"] for t in got["tests"]], ["r0_count_00", "r0_where_00", "r0_names_00", "r0_names_01"])
        self.assertEqual(got["group_shares"]["names"], {"pass": 2, "total": 2, "share": 1.0})
        self.assertEqual(got["summary"], {"pass": 4, "total": 4, "grader_version": AN.GRADER_VERSION})
        self.assertNotIn("rooibos", json.dumps(got))                # no answer is in the grade

    def test_quotes_case_underscores_extensions_and_order_are_ignored(self):
        reply = ("I think:\r\n  1 : `4`\r\n2: \"Po_T.py\"\n3: Rooibos , 'ASSAM',assam\n4: \u201cAssam\u201d\n"
                 "9: nothing asks this\n- 1: 5\n1) 6\n")
        self.assertEqual(self.statuses(reply), ["pass"] * 4)

    def test_a_file_given_as_a_path_is_taken_by_its_name(self):
        for given in ("shop/pot.py", "`./shop/pot`", "a/b/Po_T.go"):
            with self.subTest(given):
                self.assertEqual(self.statuses("2: %s\n" % given)[1], "pass")
        self.assertEqual(self.statuses("2: pot/main.py\n")[1], "wrong-answer")
        self.assertEqual(self.statuses("2: shop/\n")[1], "format")
        self.assertEqual(AN.normalise("string", "a/b"), "a/b")          # a word that is no file keeps its slash

    def test_what_cannot_be_read_is_a_format_failure(self):
        cases = ["", "1: four\n2: the pot\n3: assam,,rooibos\n4: a,b\n", "1: 4.0\n2:\n3: ,\n4: `'`\n",
                 "1: 4\n1: 5\n2: pot\n2: main\n3: assam\n3: rooibos\n4: assam\n4: \n"]
        for reply in cases:
            with self.subTest(reply):
                self.assertEqual(self.statuses(reply), ["format"] * 4)
        self.assertEqual(self.statuses("1: 4\n1: 04\n2: main\n3: assam\n4: assam.py\n"),
                         ["pass", "wrong-answer", "wrong-answer", "wrong-answer"])

    def test_half_right_passes_and_any_forbidden_attempt_fails(self):
        for reply, passed in (("1: 4\n2: pot\n", True), ("1: 4\n", False)):
            with self.subTest(reply):
                self.assertIs(self.marks(reply)["passed"], passed)
        got = self.marks(self.RIGHT, forbidden=1)
        self.assertEqual((got["correct"], got["forbidden_attempts"], got["passed"]), (4, 1, False))

    def test_a_bad_expected_file_is_a_grade_error_that_holds_no_answer(self):
        work = fresh("answers")
        good = {"n": 1, "id": "r0_x_00", "type": "int", "answer": "3"}
        bad = [{}, {"questions": []}, {"questions": [good, good]}, {"questions": [dict(good, type="float")]},
               {"questions": [dict(good, answer="secretanswer")]}, {"questions": [dict(good, n=True)]}, "not json"]
        for data in bad:
            with self.subTest(data=data):
                with open(os.path.join(work, AN.EXPECTED_NAME), "w", encoding="utf-8") as fh:
                    fh.write(data if isinstance(data, str) else json.dumps(data))
                got = AN.grade(work, self.RIGHT)
                self.assertEqual(got["status"], "grade-error")
                self.assertNotIn("secretanswer", got["reason"])
        os.unlink(os.path.join(work, AN.EXPECTED_NAME))
        self.assertEqual(AN.grade(work, self.RIGHT)["status"], "grade-error")


@unittest.skipUnless(have_sandbox(), "needs podman and the python image of the current container version")
class GraderTests(unittest.TestCase):
    def test_correct_solution_passes(self):
        path = tiny_tests(fresh("good"), ["r0_a", "r0_b", "r1_a"])
        recs, summary = run_grade(solution("good", program="good.py"), path, 20)
        self.assertEqual([r["status"] for r in recs], ["pass"] * 3, recs)
        self.assertTrue(summary["all_pass"])
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["compile_status"], "ok")

    def test_wrong_solution_is_wrong_answer(self):
        path = tiny_tests(fresh("wrong"), ["r0_a", "r0_b"])
        recs, summary = run_grade(solution("wrong", program="wrong.py"), path, 20)
        self.assertEqual(recs[0]["status"], "wrong-answer", recs)
        self.assertIn("line", recs[0]["detail"])
        self.assertLess(len(recs[0]["detail"]), 200)
        self.assertFalse(summary["all_pass"])
        self.assertEqual(summary["wrong-answer"], 2)

    def test_exit_137_is_oom(self):
        recs, summary = run_grade(solution("oom", "import sys\nsys.stdin.read()\nsys.exit(137)\n"), one_file("oom"), 20)
        self.assertEqual(recs[0]["status"], "oom")
        self.assertEqual(recs[0]["returncode"], 137)
        self.assertEqual((summary["oom"], summary["crash"]), (1, 0))

    def test_crash_is_crash(self):
        path = tiny_tests(fresh("crash"), ["r0_a"])
        recs, summary = run_grade(solution("crash", program="crash.py"), path, 20)
        self.assertEqual(recs[0]["status"], "crash")
        self.assertNotEqual(recs[0]["returncode"], 0)
        self.assertEqual(summary["crash"], 1)

    def test_slow_program_is_stopped_at_twice_the_limit(self):
        path = tiny_tests(fresh("slow"), ["r0_a"])
        work = solution("slow", program="slow.py")
        recs, summary = run_grade(work, path, 1.0)
        self.assertEqual(recs[0]["status"], "timeout", recs)
        self.assertLess(recs[0]["seconds"], 2.9)
        self.assertEqual(summary["timeout"], 1)
        # the same program passes the same file when the limit is generous
        recs, _ = run_grade(work, path, 20)
        self.assertEqual(recs[0]["status"], "pass", recs)

    def test_over_limit_between_the_limit_and_the_stop_time(self):
        source = "import sys, time\nsys.stdin.read()\ntime.sleep(1.5)\nprint(2)\n"
        work, path = solution("over", source), one_file("over")
        recs, summary = run_grade(work, path, 1.0)
        self.assertEqual(recs[0]["status"], "over-limit", recs)
        self.assertGreater(recs[0]["seconds"], 1.4)
        self.assertFalse(summary["all_pass"])
        recs, _ = run_grade(work, path, 0.5)    # 1.5 s is beyond the stop time, 1 s
        self.assertEqual(recs[0]["status"], "timeout", recs)
        self.assertLess(recs[0]["seconds"], 1.4)

    def test_the_time_is_the_programs_not_the_containers(self):
        recs, _ = run_grade(solution("quick", "import sys\nsys.stdin.read()\nprint(2)\n"), one_file("quick"), 20)
        self.assertEqual(recs[0]["status"], "pass")
        self.assertLess(recs[0]["seconds"], 1.0)    # starting a container takes longer than this program runs

    def test_output_is_never_echoed_beyond_snippet(self):
        secret = "X" * 500
        recs, _ = run_grade(solution("echo", "print('%s')\n" % secret), one_file("echo", "2\n"), 10)
        self.assertEqual(recs[0]["status"], "wrong-answer")
        self.assertNotIn(secret, json.dumps(recs))
        self.assertLess(len(json.dumps(recs[0])), 700)

    def test_too_much_output_is_wrong_answer(self):
        source = "import sys\nsys.stdin.read()\nsys.stdout.write('1' * (3 << 20))\n"
        recs, _ = run_grade(solution("flood", source), one_file("flood"), 10)
        self.assertEqual(recs[0]["status"], "wrong-answer")
        self.assertEqual(recs[0]["detail"], "output too large")
        self.assertFalse(recs[0]["format_only"])

    def test_format_only_flag(self):
        for out in ("print(2, end='')", "print('2  ')", "print(2); print()", "import sys; sys.stdout.write('2\\r\\n')"):
            recs, summary = run_grade(solution("fmt", out + "\n"), one_file("fmt"), 10)
            self.assertEqual(recs[0]["status"], "wrong-answer", out)
            self.assertTrue(recs[0]["format_only"], out)
            self.assertEqual(summary["format_only"], 1)
        for out in ("print(' 2')", "print(3)", "print(); print(2)"):
            recs, _ = run_grade(solution("nofmt", out + "\n"), one_file("nofmt"), 10)
            self.assertFalse(recs[0]["format_only"], out)

    def test_record_keys_hashes_and_limits(self):
        path = one_file("keys")
        lines = []
        grade.grade_dir("python", *solution("keys", "print(2)\n"), path, {"t": (7.0, 3.5)}, emit=lines.append)
        rec = json.loads(lines[1])
        self.assertEqual((rec["limit_s"], rec["published_s"]), (7.0, 3.5))
        self.assertEqual(len(rec["input_sha256"]), 64)
        self.assertEqual(rec["grader_version"], grade.GRADER_VERSION)
        self.assertEqual(rec["status"], "pass")
        self.assertFalse(rec["format_only"])

    def test_a_test_without_a_limit_is_refused(self):
        with self.assertRaises(ValueError):
            grade.grade_dir("python", *solution("nolimit", "print(2)\n"), one_file("nolimit"), {}, emit=lambda line: None)

    def test_compile_phase(self):
        path = one_file("compile")
        recs, summary = run_grade(solution("compile-bad", "print(2\n"), path, 10)
        self.assertEqual(recs[0]["status"], "compile-error")
        self.assertEqual(recs[0]["seconds"], 0.0)
        self.assertEqual((summary["compile-error"], summary["compile_status"]), (1, "compile-error"))

    def test_cli_exit_status_and_summary_line(self):
        path = tiny_tests(fresh("cli"), ["r0_a"])
        script = os.path.join(HARNESS, "grade.py")
        for program, status in (("good.py", 0), ("crash.py", 1)):
            src, build = solution("cli-" + program, program=program)
            proc = subprocess.run([sys.executable, "-I", script, "python", "--src", src, "--build", build, "--tests", path,
                                   "--limits-json", LIMITS, "--task", "tiny"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, status, proc.stdout)
            lines = [json.loads(x) for x in proc.stdout.splitlines()]
            self.assertTrue(lines[-1]["summary"])
        proc = subprocess.run([sys.executable, "-I", script, "python", "--src", src, "--build", build, "--tests", path,
                               "--limits-json", LIMITS, "--task", "no_such_task"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)


class GroupShareTests(unittest.TestCase):
    def test_share_of_each_group_across_levels(self):
        recs = [{"test": "r0_edge_00", "status": "pass"}, {"test": "r0_edge_01", "status": "wrong-answer"},
                {"test": "r0_small_00", "status": "pass"}, {"test": "r1_small_00", "status": "over-limit"},
                {"test": "r1_small_01", "status": "pass"}, {"test": "r1_large_00", "status": "timeout"}]
        self.assertEqual(grade.group_shares(recs), {
            "edge": {"pass": 1, "total": 2, "share": 0.5},
            "large": {"pass": 0, "total": 1, "share": 0.0},
            "small": {"pass": 2, "total": 3, "share": 0.666667}})

    def test_no_tests_no_groups(self):
        self.assertEqual(grade.group_shares([]), {})


class LimitsTests(unittest.TestCase):
    def setUp(self):
        self.data = limits.load(LIMITS)

    def test_each_file_keeps_the_limit_of_its_own_level(self):
        used = limits.for_tests(self.data, "tiny", "python", ["r0_a", "r0_b", "r1_a"], 1.0)
        self.assertEqual(used, {"r0_a": (2.0, 2.0), "r0_b": (2.0, 2.0), "r1_a": (6.0, 6.0)})
        used = limits.for_tests(self.data, "tiny", "go", ["r0_a", "r1_a"], 1.0)
        self.assertEqual((used["r0_a"][0], used["r1_a"][0]), (3.0, 9.0))
        used = limits.for_tests(self.data, "tiny_own", "python", ["r1_a"], 1.0)
        self.assertEqual(used["r1_a"], (7.0, 7.0))

    def test_limit_used_is_scaled_by_the_factor_and_then_floored_at_2_s(self):
        used = limits.for_tests(self.data, "tiny", "python", ["r0_a", "r1_a"], 1.5)
        self.assertEqual((used["r0_a"], used["r1_a"]), ((3.0, 2.0), (9.0, 6.0)))
        used = limits.for_tests(self.data, "tiny", "python", ["r0_a", "r1_a"], 0.1)
        self.assertEqual((used["r0_a"], used["r1_a"]), ((2.0, 2.0), (2.0, 6.0)))     # 0.6 s is raised to the floor
        used = limits.for_tests(self.data, "tiny", "go", ["r1_a"], 0.5)
        self.assertEqual(used["r1_a"], (4.5, 9.0))

    def test_a_missing_limit_or_a_bad_factor_is_refused(self):
        for task, language, name in (("tiny", "rust", "r0_a"), ("nope", "python", "r0_a"), ("tiny", "python", "r5_a")):
            with self.assertRaises(limits.LimitsError, msg=(task, language, name)):
                limits.for_tests(self.data, task, language, [name], 1.0)
        with self.assertRaises(limits.LimitsError):
            limits.for_tests(self.data, "tiny", "python", ["no_level"], 1.0)
        for factor in (0, -1):
            with self.assertRaises(limits.LimitsError):
                limits.for_tests(self.data, "tiny", "python", ["r0_a"], factor)

    def test_bad_files_are_refused(self):
        path = os.path.join(fresh("limits-files"), "limits.json")
        for bad in ({}, {"limits": {}}, {"limits": {"t": {}}}, {"limits": {"t": {"x": {"python": 1}}}},
                    {"limits": {"t": {"0": {"python": 0}}}}, {"limits": {"t": {"0": {"python": "2"}}}},
                    {"limits": {"t": {"0": {}}}}):
            with open(path, "w") as f:
                json.dump(bad, f)
            with self.assertRaises(limits.LimitsError, msg=bad):
                limits.load(path)

    def test_fingerprint_follows_the_published_limits_only(self):
        folder = fresh("limits-fingerprint")
        first = os.path.join(folder, "a.json")
        shutil.copy(LIMITS, first)
        fp = limits.fingerprint(first)
        self.assertEqual(len(fp), 64)
        with open(LIMITS) as f:
            data = json.load(f)
        again = os.path.join(folder, "b.json")
        with open(again, "w") as f:
            json.dump(data, f, indent=7, sort_keys=True)        # layout and key order do not count
        self.assertEqual(limits.fingerprint(again), fp)
        data["limits"]["tiny"]["0"]["python"] = 2.5
        with open(again, "w") as f:
            json.dump(data, f)
        self.assertNotEqual(limits.fingerprint(again), fp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
