"""Tests of the marking script (harness/grade.py), run on a tiny task that is not part of the benchmark.

The task (tiny_task) is to print the sum of the integers on standard input. Four small programs stand in for a
model's answer: good, wrong, slow and crash (tiny_task/programs). Standard library only. Run:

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
import grade  # noqa: E402

WORK = os.path.join(REPO, ".scratch", "grade-tests")
TINY = os.path.join(HERE, "tiny_task")
PROGRAMS = os.path.join(TINY, "programs")
PY = sys.executable


def program(name):
    return "%s -I %s" % (PY, os.path.join(PROGRAMS, name))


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


def run_grade(cmd, path, limit, **kw):
    lines = []
    summary = grade.grade_dir(cmd, path, limit, emit=lines.append, **kw)
    return [json.loads(x) for x in lines[:-1]], summary


class GraderTests(unittest.TestCase):
    def test_correct_solution_passes(self):
        path = tiny_tests(fresh("good"), ["r0_a", "r0_b", "r1_a"])
        recs, summary = run_grade(program("good.py"), path, 20)
        self.assertEqual([r["status"] for r in recs], ["pass"] * 3, recs)
        self.assertTrue(summary["all_pass"])
        self.assertEqual(summary["total"], 3)

    def test_wrong_solution_is_wrong_answer(self):
        path = tiny_tests(fresh("wrong"), ["r0_a", "r0_b"])
        recs, summary = run_grade(program("wrong.py"), path, 20)
        self.assertEqual(recs[0]["status"], "wrong-answer", recs)
        self.assertIn("line", recs[0]["detail"])
        self.assertLess(len(recs[0]["detail"]), 200)
        self.assertFalse(summary["all_pass"])
        self.assertEqual(summary["wrong-answer"], 2)

    def test_exit_137_is_oom(self):
        path = self._one_file("oom", "1\n")
        recs, summary = run_grade("sh -c 'cat >/dev/null; exit 137'", path, 20)
        self.assertEqual(recs[0]["status"], "oom")
        self.assertEqual(recs[0]["returncode"], 137)
        self.assertEqual(summary["oom"], 1)
        self.assertEqual(summary["crash"], 0)

    def test_crash_is_crash(self):
        path = tiny_tests(fresh("crash"), ["r0_a"])
        recs, summary = run_grade(program("crash.py"), path, 20)
        self.assertEqual(recs[0]["status"], "crash")
        self.assertNotEqual(recs[0]["returncode"], 0)
        self.assertEqual(summary["crash"], 1)

    def test_missing_command_is_crash(self):
        path = tiny_tests(fresh("missing"), ["r0_a"])
        recs, _ = run_grade("/nonexistent/program", path, 5)
        self.assertEqual(recs[0]["status"], "crash")

    def test_slow_program_is_stopped(self):
        path = tiny_tests(fresh("slow"), ["r0_a"])
        recs, summary = run_grade(program("slow.py"), path, 1.0)    # stopped at twice the limit
        self.assertEqual(recs[0]["status"], "timeout", recs)
        self.assertLess(recs[0]["seconds"], 2.9)
        self.assertEqual(summary["timeout"], 1)
        # the same program passes the same file when the limit is generous
        recs, _ = run_grade(program("slow.py"), path, 20)
        self.assertEqual(recs[0]["status"], "pass", recs)

    def test_output_is_never_echoed_beyond_snippet(self):
        path = self._one_file("echo", "2\n")
        secret = "X" * 500
        recs, _ = run_grade("%s -I -c \"print('%s')\"" % (PY, secret), path, 10)
        self.assertEqual(recs[0]["status"], "wrong-answer")
        self.assertNotIn(secret, json.dumps(recs))
        self.assertLess(len(json.dumps(recs[0])), 600)

    def test_cli_exit_status_and_summary_line(self):
        path = tiny_tests(fresh("cli"), ["r0_a"])
        script = os.path.join(HARNESS, "grade.py")
        proc = subprocess.run([PY, "-I", script, "--cmd", program("good.py"), "--tests", path,
                               "--time-limit-s", "20"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        lines = [json.loads(x) for x in proc.stdout.splitlines()]
        self.assertTrue(lines[-1]["summary"])
        proc = subprocess.run([PY, "-I", script, "--cmd", program("crash.py"), "--tests", path,
                               "--time-limit-s", "20"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)

    def _one_file(self, name, expected="2\n"):
        path = fresh(name)
        with open(os.path.join(path, "t.in"), "w") as f:
            f.write("x\n")
        with open(os.path.join(path, "t.out"), "w") as f:
            f.write(expected)
        return path

    def _py(self, code):
        return "%s -I -c \"%s\"" % (PY, code)

    def test_over_limit_between_one_and_two_times_limit(self):
        path = self._one_file("over")
        cmd = self._py("import time; time.sleep(1.5); print(2)")
        recs, summary = run_grade(cmd, path, 1.0)
        self.assertEqual(recs[0]["status"], "over-limit", recs)
        self.assertFalse(summary["all_pass"])
        recs, _ = run_grade(cmd, path, 0.5)   # 1.5 s is beyond 2 x 0.5 s: hard kill
        self.assertEqual(recs[0]["status"], "timeout", recs)
        self.assertLess(recs[0]["seconds"], 1.4)

    def test_record_keys_hashes_and_limits_file(self):
        path = self._one_file("keys")
        lim = os.path.join(path, "limits.json")
        with open(lim, "w") as f:
            json.dump({"t": {"limit_s": 7, "t_ref_s": 0.7}}, f)
        lines = []
        grade.grade_dir(self._py("print(2)"), path, 3, emit=lines.append, limits=grade.load_limits(lim))
        rec = json.loads(lines[0])
        self.assertEqual((rec["limit_s"], rec["t_ref_s"]), (7.0, 0.7))
        self.assertEqual(len(rec["input_sha256"]), 64)
        self.assertEqual(rec["grader_version"], grade.GRADER_VERSION)
        self.assertEqual(rec["status"], "pass")
        self.assertFalse(rec["format_only"])

    def test_format_only_flag(self):
        for out in ("print(2, end='')", "print('2  ')", "print(2); print()", "import sys; sys.stdout.write('2\\r\\n')"):
            recs, summary = run_grade(self._py(out), self._one_file("fmt"), 10)
            self.assertEqual(recs[0]["status"], "wrong-answer", out)
            self.assertTrue(recs[0]["format_only"], out)
            self.assertEqual(summary["format_only"], 1)
        for out in ("print(' 2')", "print(3)", "print(); print(2)"):
            recs, _ = run_grade(self._py(out), self._one_file("nofmt"), 10)
            self.assertFalse(recs[0]["format_only"], out)

    def test_compile_phase(self):
        path = self._one_file("compile")
        marker = os.path.join(path, "built")
        ok = "%s -I -c \"open('%s','w').write('x')\"" % (PY, marker)
        lines = []
        grade.grade_dir("%s -I -c \"import os,sys; print(2 if os.path.exists('%s') else 9)\"" % (PY, marker),
                        path, 10, emit=lines.append, compile_cmd=ok)
        self.assertEqual(json.loads(lines[0])["status"], "ok")
        self.assertEqual(json.loads(lines[1])["status"], "pass")
        bad = self._py("raise SystemExit(3)")
        lines = []
        s = grade.grade_dir(self._py("print(2)"), path, 10, emit=lines.append, compile_cmd=bad)
        self.assertEqual(json.loads(lines[0])["status"], "compile-error")
        self.assertEqual(json.loads(lines[1])["status"], "compile-error")
        self.assertEqual(s["compile-error"], 1)
        lines = []
        grade.grade_dir(self._py("print(2)"), path, 10, emit=lines.append,
                        compile_cmd=self._py("import time; time.sleep(30)"), compile_timeout_s=0.5)
        self.assertEqual(json.loads(lines[0])["status"], "compile-timeout")
        self.assertEqual(json.loads(lines[1])["status"], "compile-error")

    def test_memory_limit_is_a_crash(self):
        path = self._one_file("mem")
        recs, _ = run_grade(self._py("x = bytearray(600*1024*1024); print(2)"), path, 10)
        self.assertEqual(recs[0]["status"], "pass")
        lines = []
        grade.grade_dir(self._py("x = bytearray(600*1024*1024); print(2)"), path, 10,
                        emit=lines.append, memory_mb=300)
        self.assertEqual(json.loads(lines[0])["status"], "crash")


if __name__ == "__main__":
    unittest.main(verbosity=2)
