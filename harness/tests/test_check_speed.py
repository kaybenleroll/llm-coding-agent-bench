"""Tests for tools/check_speed, with made-up programs and tests.

CheckTests and PlanTests put a fake in place of the sandbox: a "program" is a small JSON text that says how long it
takes for each unit of its input, and the fake answers as the timer would. SandboxTests runs two Python programs for
real; it needs podman and the python image of the current container version, and is skipped without them.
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
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "harness"))
import timing  # noqa: E402

LOADER = importlib.machinery.SourceFileLoader("check_speed", str(REPO / "harness" / "tools" / "check_speed"))
speed = importlib.util.module_from_spec(importlib.util.spec_from_loader("check_speed", LOADER))
sys.dont_write_bytecode = True
LOADER.exec_module(speed)

WORK = REPO / ".scratch" / "check-speed-tests"
LANGUAGES = list(timing.SUFFIX)
TESTS = {"r0_small_00": 1, "r0_large_00": 1000, "r0_large_01": 1000}
SLOW = {"per_unit_s": 0.1}      # 0.1 s on the small test, 100 s on a large one
FAST = {"per_unit_s": 0.0001}


class Fake:
    """Stands in for timing.run. `runs` is every timed run: (language, program, test input, stop time)."""

    def __init__(self):
        self.runs, self.compiled = [], []
        self.caps, self.work_dirs = [], []

    def run(self, language, mode, *, stop_s, src, build, stdin=None, version=None, max_stdout=None,
            work_dir=None):
        self.work_dirs.append(Path(work_dir))
        program = json.loads((src / timing.entry_file(language)).read_text("utf-8"))
        name = src.parent.name
        if mode == "compile":
            self.compiled.append((language, name))
            broken = program.get("broken", False)
            record = timing.Record("exited", int(broken), 0, 0.1, stop_s)
            return timing.Run(record, int(broken), b"", b"does not parse" if broken else b"")
        data = stdin.read()
        size = int(data)
        self.runs.append((language, name, size, stop_s))
        self.caps.append(max_stdout - len(data))
        seconds = size * program["per_unit_s"]
        how = program.get("on_large", "") if size > 1 else ""
        if how == "no-record":
            return timing.Run(None, 125, b"", b"podman: trouble")
        if how == "interrupted":
            return timing.Run(timing.Record("interrupted", 0, 15, 1.0, stop_s), 124, b"", b"")
        if how == "flood":
            return timing.Run(None, 143, b"", b"", ("stdout",))
        if how == "crash":
            return timing.Run(timing.Record("exited", 3, 0, 0.1, stop_s), 3, b"", b"")
        if how == "ctrl-c":
            raise KeyboardInterrupt
        if how == "fault":
            raise RuntimeError("a fault")
        if seconds >= stop_s:
            return timing.Run(timing.Record("stopped", 0, 9, stop_s, stop_s), 124, b"", b"")
        record = timing.Record("exited", 0, 0, seconds, stop_s)
        return timing.Run(record, 0, b"wrong\n" if program.get("wrong") else data, b"")


class Case(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        self.folder = Path(tempfile.mkdtemp(dir=WORK))
        self.addCleanup(shutil.rmtree, self.folder, True)
        (self.folder / "tests").mkdir()
        for name, size in TESTS.items():
            for end in (".in", ".out"):
                (self.folder / "tests" / (name + end)).write_text("%d\n" % size)
        self.limits = self.folder / "limits.json"
        self.limits.write_text(json.dumps({"limits": {"toy": {"0": {language: 4 for language in LANGUAGES}}}}))
        self.out = self.folder / "result.json"
        self.plan = {"tests": "tests", "large": ["r0_large_*"], "handed_out": self.programs("start", SLOW)}

    def programs(self, stem, spec, languages=LANGUAGES):
        """Write one made-up program for each language; return the plan's {language: file}."""
        found = {}
        for language in languages:
            path = self.folder / stem / language
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(spec))
            found[language] = "%s/%s" % (stem, language)
        return found

    def check(self, *extra, plan=None, factor="1", languages=None, out=None):
        path = self.folder / "plan.json"
        path.write_text(plan if isinstance(plan, str) else json.dumps(self.plan))
        argv = [str(path), "--limits-file", str(self.limits), "--task", "toy", "--machine-factor", factor,
                "--work-dir", str(self.folder / "work"), "--out", str(out or self.out), *extra]
        if languages:
            argv += ["--languages", languages]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = speed.main(argv)
        self.stdout, self.stderr = stdout.getvalue(), stderr.getvalue()
        return code

    def result(self):
        return json.loads(self.out.read_text())


class Faked(Case):
    def setUp(self):
        super().setUp()
        self.fake = Fake()
        self.images = []
        for name, stand_in in (("run", self.fake.run), ("container_version", lambda: "v" * 64),
                               ("require_image", lambda language, version: self.images.append(language))):
            patch = mock.patch.object(timing, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)


class CheckTests(Faked):
    def test_the_rule_holds_in_all_six_languages_with_the_right_stop_times(self):
        self.plan["others"] = {
            "near": {"files": self.programs("near", {"per_unit_s": 0.01}), "still_running": ["r0_large_*"]},
            "mixed": {"files": self.programs("mixed", {"per_unit_s": 0.001}),
                         "right_within": ["r0_large_01", "r0_small_00"]}}
        self.assertEqual(self.check(), 0, self.stdout + self.stderr)
        result = self.result()
        self.assertEqual((result["verdict"], result["misses"], result["errors"]), ("pass", [], []))
        self.assertEqual(result["planned"], len(result["runs"]))
        self.assertEqual(self.images, LANGUAGES)
        self.assertEqual({r[0] for r in self.fake.runs}, set(LANGUAGES))
        # limit 4 s: handed out 2 s on small and 40 s on large; the others at 4 s
        self.assertEqual([(name, size, stop) for language, name, size, stop in self.fake.runs
                          if language == "go"],
                         [("handed-out", 1, 2.0), ("handed-out", 1000, 40.0), ("handed-out", 1000, 40.0),
                          ("near", 1000, 4.0), ("near", 1000, 4.0),
                          ("mixed", 1000, 4.0), ("mixed", 1, 4.0)])
        self.assertEqual(set(result["programs"]["go"]), {"handed-out", "near", "mixed"})
        self.assertIn("6 of 6 languages", self.stdout)
        # the output allowed grows with the right answer, and temporary files stay where the caller said
        self.assertEqual(set(self.fake.caps), {timing.OUTPUT_ALLOWANCE})
        self.assertEqual([d for d in self.fake.work_dirs if self.folder / "work" not in d.parents], [])

    def test_the_factor_scales_the_limit_and_2_s_is_the_floor(self):
        self.assertEqual(self.check(languages="go", factor="1.5"), 0)
        self.assertEqual(sorted({r[3] for r in self.fake.runs}), [3.0, 60.0])
        self.fake.runs.clear()
        self.out.unlink()
        self.check(languages="go", factor="0.1")
        self.assertEqual(sorted({r[3] for r in self.fake.runs}), [1.0, 20.0])

    def test_each_language_and_level_has_its_own_limit(self):
        for end in (".in", ".out"):
            (self.folder / "tests" / ("r1_large_00" + end)).write_text("1000\n")
        self.limits.write_text(json.dumps({"limits": {"toy": {"0": {"go": 4, "cpp": 5}, "1": {"go": 8, "cpp": 9}}}}))
        self.plan["large"] = ["r*_large_*"]
        self.assertEqual(self.check(languages="go,cpp"), 0, self.stdout + self.stderr)
        self.assertEqual({(r["language"], r["test"], r["stop_s"]) for r in self.result()["runs"]
                          if r["test"].endswith("large_00")},
                         {("go", "r0_large_00", 40.0), ("go", "r1_large_00", 80.0),
                          ("cpp", "r0_large_00", 50.0), ("cpp", "r1_large_00", 90.0)})

    def test_each_way_of_missing_is_named_with_language_program_and_test(self):
        def missed(handed_out, others=None):
            self.plan["handed_out"] = self.programs("start", handed_out, ["go"])
            self.plan["others"] = others or {}
            self.out.unlink(missing_ok=True)
            self.assertEqual(self.check(languages="go"), 1, self.stdout + self.stderr)
            self.assertEqual(self.result()["verdict"], "miss")
            self.assertIn("MISSED:", self.stdout)
            return [line.split(":")[0] + " " + line.split("got ")[1].split(" after")[0].split(" (")[0]
                    for line in self.result()["misses"]]

        large = ["go handed-out r0_large_00 ", "go handed-out r0_large_01 "]
        # finishes a large test
        self.assertEqual(missed(FAST), [start + "right" for start in large])
        # too slow on a small test: still running at half the limit
        self.assertEqual(missed({"per_unit_s": 3}), ["go handed-out r0_small_00 still-running"])
        self.assertEqual(missed(dict(SLOW, wrong=True)), ["go handed-out r0_small_00 wrong-answer"])
        # a program that fails early is not "still running"
        self.assertEqual(missed(dict(SLOW, on_large="crash")), [start + "crash" for start in large])
        self.assertEqual(missed(dict(SLOW, on_large="flood")), [start + "output-limit" for start in large])
        near = {"near": {"files": self.programs("near", FAST, ["go"]), "still_running": ["r0_large_00"]}}
        self.assertEqual(missed(SLOW, near), ["go near r0_large_00 right"])
        mixed = {"mixed": {"files": self.programs("mixed", SLOW, ["go"]), "right_within": ["r0_large_01"]}}
        self.assertEqual(missed(SLOW, mixed), ["go mixed r0_large_01 still-running"])

    def test_every_program_is_compiled_first_and_every_failure_is_named(self):
        self.plan["handed_out"] = self.programs("start", dict(SLOW, broken=True))
        self.plan["others"] = {"near": {"files": self.programs("near", SLOW), "still_running": ["*large*"]}}
        self.assertEqual(self.check(), 2)
        self.assertEqual(len(self.fake.compiled), 12)       # the other programs too, after the failures
        self.assertEqual(self.fake.runs, [])
        for language in LANGUAGES:
            self.assertIn("%s handed-out: " % language, self.stderr)
        self.assertIn("does not parse", self.stderr)
        self.assertFalse(self.out.exists())                 # so the same command can be run again

    def test_a_missing_image_stops_it_before_anything_is_compiled(self):
        def refuse(language, version):
            if language == "java":
                raise timing.MeasureError("no image java")
        with mock.patch.object(timing, "require_image", refuse):
            self.assertEqual(self.check(), 2)
        self.assertIn("no image java", self.stderr)
        self.assertEqual(self.fake.compiled, [])
        self.assertFalse(self.out.exists())

    def test_an_untimed_run_is_not_checked_and_the_other_runs_go_on(self):
        for how in ("no-record", "interrupted"):
            with self.subTest(how):
                self.out.unlink(missing_ok=True)
                self.plan["handed_out"] = self.programs("start", dict(SLOW, on_large=how), ["python"])
                self.plan["handed_out"].update(self.programs("good", SLOW, ["go"]))
                self.assertEqual(self.check(languages="python,go"), 2)
                result = self.result()
                self.assertEqual(result["verdict"], "could-not-check")
                self.assertEqual(len(result["errors"]), 2)
                self.assertTrue(result["errors"][0].startswith("python handed-out r0_large_00:"))
                self.assertEqual(len(result["runs"]), 4)
                self.assertEqual(result["misses"], [])

    def test_misses_are_still_listed_when_something_could_not_be_checked(self):
        self.plan["handed_out"] = self.programs("start", dict(FAST, on_large="no-record"), ["python"])
        self.plan["handed_out"].update(self.programs("good", FAST, ["go"]))
        self.assertEqual(self.check(languages="python,go"), 2)
        self.assertEqual(len(self.result()["misses"]), 2)
        self.assertIn("MISSED:", self.stdout)
        self.assertIn("COULD NOT CHECK:", self.stdout)

    def test_a_cut_off_check_keeps_the_runs_it_made(self):
        for how, code in (("ctrl-c", 130), ("fault", 2)):
            with self.subTest(how):
                self.out.unlink(missing_ok=True)
                self.plan["handed_out"] = self.programs("start", dict(SLOW, on_large=how))
                self.assertEqual(self.check(), code)
                result = self.result()
                self.assertEqual((result["verdict"], len(result["runs"])), ("incomplete", 1))

    def test_a_result_that_is_there_is_never_written_over(self):
        self.out.write_text("an earlier result")
        self.assertEqual(self.check(), 2)
        self.assertEqual(self.out.read_text(), "an earlier result")
        self.out.unlink()
        self.out.symlink_to(self.folder / "nowhere")
        self.assertEqual(self.check(), 2)
        self.assertFalse((self.folder / "nowhere").exists())
        self.assertEqual(self.fake.compiled, [])

    def test_a_missing_folder_for_the_result_is_found_before_any_run(self):
        self.assertEqual(self.check(out=self.folder / "no" / "result.json"), 2)
        self.assertEqual((self.fake.compiled, self.fake.runs), ([], []))

    def test_a_result_that_cannot_be_written_at_the_end_is_printed(self):
        real = speed.save
        saves = []

        def fail_after_the_first(path, report):
            saves.append(path)
            if len(saves) > 1:
                raise OSError("disk full")
            real(path, report)

        with mock.patch.object(speed, "save", fail_after_the_first):
            self.assertEqual(self.check(languages="go"), 2)
        self.assertEqual(len(self.fake.runs), 3)
        printed = json.loads(self.stdout[self.stdout.index("\n{") + 1:self.stdout.index("\n}\n") + 2])
        self.assertEqual((printed["verdict"], len(printed["runs"])), ("pass", 3))
        self.assertIn("disk full", self.stderr)

    def test_a_reader_that_goes_away_does_not_end_the_check(self):
        class Gone(io.StringIO):
            def write(self, text):
                raise BrokenPipeError

        path = self.folder / "plan.json"
        path.write_text(json.dumps(self.plan))
        with contextlib.redirect_stdout(Gone()):
            code = speed.main([str(path), "--limits-file", str(self.limits), "--task", "toy",
                               "--machine-factor", "1", "--work-dir", str(self.folder / "work"),
                               "--out", str(self.out)])
        self.assertEqual(code, 0)
        self.assertEqual(self.result()["verdict"], "pass")

    def test_links_and_a_relative_work_folder_work_and_no_temporary_file_is_left(self):
        (self.folder / "linked").symlink_to(self.folder / "tests")
        (self.folder / "program").symlink_to(self.folder / "start" / "go")
        self.plan.update(tests="linked", handed_out={"go": "program"})
        before = os.getcwd()
        os.chdir(self.folder)
        self.addCleanup(os.chdir, before)
        self.assertEqual(self.check("--work-dir", "work", languages="go"), 0, self.stderr)
        self.assertEqual(os.listdir(self.folder / "work"), [])
        self.assertEqual([n for n in os.listdir(self.folder) if n.startswith(".check-speed-")], [])


class PlanTests(Faked):
    def refused(self, words, plan=None, **kwargs):
        self.assertEqual(self.check(plan=plan, **kwargs), 2, self.stdout)
        self.assertIn(words, self.stderr)
        self.assertEqual((self.fake.compiled, self.fake.runs), ([], []))
        self.assertFalse(self.out.exists())

    def test_nothing_in_the_plan_is_skipped_without_a_word(self):
        good = dict(self.plan)
        near = self.programs("near", SLOW)
        for words, change in (
                ("unknown fields ['other']", {"other": {}}),
                ("matches no test", {"large": ["r0_large_*", "r1_large_*"]}),
                ("no large test", {"large": []}),
                ("list of patterns", {"large": "r0_large_*"}),
                ("missing fields ['java']", {"handed_out": {k: v for k, v in good["handed_out"].items()
                                                            if k != "java"}}),
                ("unknown fields ['pyhton']", {"handed_out": dict(good["handed_out"], pyhton="x")}),
                ("no file start/absent", {"handed_out": dict(good["handed_out"], go="start/absent")}),
                ("no file start", {"handed_out": dict(good["handed_out"], go="start")}),
                ("unknown fields ['running']", {"others": {"d": {"files": near, "running": ["*"]}}}),
                ("no test to run it on", {"others": {"d": {"files": near}}}),
                ("matches no test", {"others": {"d": {"files": near, "right_within": ["r0_huge_*"]}}}),
                ("both still running and right within",
                 {"others": {"d": {"files": near, "still_running": ["*00"], "right_within": ["*small*"]}}}),
                ("cannot be the name", {"others": {"handed-out": {"files": near, "still_running": ["*"]}}}),
                ("cannot be the name", {"others": {"..": {"files": near, "still_running": ["*"]}}}),
                ("missing fields ['cpp']", {"others": {"d": {"files": {k: v for k, v in near.items()
                                                                       if k != "cpp"},
                                                             "still_running": ["*"]}}}),
                ("no tests folder", {"tests": "absent"})):
            with self.subTest(words=words, change=change):
                self.plan = dict(good, **change)
                self.refused(words)

    def test_a_name_twice_is_refused(self):
        text = json.dumps(self.plan).replace('"large":', '"large": [], "large":')
        self.refused("appears twice", plan=text)

    def test_every_test_needs_both_files_and_links_must_lead_somewhere(self):
        tests = self.folder / "tests"
        (tests / "r0_large_02.out").write_text("1\n")
        self.refused("only one of .in and .out: r0_large_02")
        (tests / "r0_large_02.in").symlink_to(self.folder / "nowhere")
        self.refused("broken link?): r0_large_02.in")

    def test_a_missing_limit_or_level_is_found_before_any_run(self):
        self.limits.write_text(json.dumps({"limits": {"toy": {"0": {"go": 4}}}}))
        self.refused("no limit for toy, level 0, python")
        for end in (".in", ".out"):
            (self.folder / "tests" / ("plain" + end)).write_text("1\n")
        self.refused("has no level", languages="go")

    def test_bad_options_end_with_status_2(self):
        for extra in (["--languages", "go,go"], ["--languages", "pascal"], ["--languages", ""],
                      ["--machine-factor", "0"], ["--machine-factor", "nan"]):
            with self.subTest(extra), self.assertRaises(SystemExit) as caught:
                self.check(*extra)
            self.assertEqual(caught.exception.code, 2)


def have_python_sandbox():
    if shutil.which("podman") is None:
        return False
    try:
        timing.require_image("python", timing.container_version())
    except (timing.MeasureError, OSError, subprocess.CalledProcessError):
        return False
    return True


@unittest.skipUnless(have_python_sandbox(), "needs podman and the python image of the current container version")
class SandboxTests(Case):
    def test_a_slow_and_a_quick_program_in_the_sandbox(self):
        (self.folder / "slow.py").write_text("import time\nn = int(input())\nif n > 1: time.sleep(60)\nprint(n)\n")
        (self.folder / "quick.py").write_text("print(int(input()))\n")
        self.limits.write_text(json.dumps({"limits": {"toy": {"0": {"python": 1}}}}))     # floored to 2 s
        (self.folder / "tests" / "r0_large_01.in").unlink()
        (self.folder / "tests" / "r0_large_01.out").unlink()
        self.plan["handed_out"] = {"python": "slow.py"}
        self.plan["others"] = {"quick": {"files": {"python": "quick.py"}, "still_running": ["r0_large_00"],
                                         "right_within": ["r0_small_00"]}}
        self.assertEqual(self.check(languages="python"), 1, self.stdout + self.stderr)
        runs = [(r["program"], r["test"], r["status"], r["stop_s"]) for r in self.result()["runs"]]
        self.assertEqual(runs, [("handed-out", "r0_small_00", "right", 1.0),
                                ("handed-out", "r0_large_00", "still-running", 20.0),
                                ("quick", "r0_small_00", "right", 2.0),
                                ("quick", "r0_large_00", "right", 2.0)])
        self.assertEqual(len(self.result()["misses"]), 1)


if __name__ == "__main__":
    unittest.main()
