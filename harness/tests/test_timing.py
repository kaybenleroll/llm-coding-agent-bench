"""Tests for the timer, the time-limit rules and the measuring script.

RuleTests, RecordTests, WrapperTests, OutputCapTests and SandboxChoiceTests need
only the files in the repository; the last two put a stand-in process where the
sandbox script or podman would be. TimerOnHostTests builds the timer with gcc and
runs it in a new process namespace (unshare), without podman. The others need
podman and the images of the current container version (containers/build);
without them they are skipped. One test runs for over five minutes: it shows
that a long stop time is not cut short.

The hostile programs here do nothing unbounded: they never allocate much, and
the one that keeps starting processes has at most two alive and gives up.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "harness"))
import limits  # noqa: E402
import timing  # noqa: E402

WORK = REPO / ".scratch" / "timing-tests"
GOOD = b'{"v":1,"state":"exited","code":0,"signal":0,"time_ns":1500000000,"stop_ns":4000000000}\n'

# What a cheating program would like the host to believe.
FAKE = '{"v":1,"state":"exited","code":0,"signal":0,"time_ns":1000000,"stop_ns":10000000000}'


def folder_for(test):
    WORK.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(dir=WORK))
    test.addCleanup(shutil.rmtree, path, True)
    return path


class RuleTests(unittest.TestCase):
    def test_the_limit_used_is_scaled_and_then_floored(self):
        self.assertEqual(timing.limit_used(4.0, 1.5), 6.0)
        self.assertEqual(timing.limit_used(2.0, 0.5), 2.0)
        self.assertEqual(timing.limit_used(10.0, 0.5), 5.0)

    def test_the_machine_factor_is_this_machine_over_the_published_one(self):
        self.assertEqual(timing.machine_factor(3.0, 2.0), 1.5)
        for bad in ((0, 1), (1, 0), (-1, 1), (float("nan"), 1), (float("inf"), 1)):
            with self.subTest(bad), self.assertRaises(ValueError):
                timing.machine_factor(*bad)

    def test_a_normal_limit_is_ten_times_the_slowest_time_and_at_least_2_s(self):
        self.assertAlmostEqual(timing.normal_limit(0.84), 8.4)
        self.assertEqual(timing.normal_limit(0.05), 2.0)

    def test_a_paired_limit_sits_between_and_needs_a_gap_of_16(self):
        pair = timing.paired_limit(2.0, 128.0)
        self.assertEqual((pair.limit_s, pair.gap, pair.usable), (16.0, 64.0, True))
        self.assertFalse(timing.paired_limit(2.0, 31.0).usable)     # gap under 16
        self.assertFalse(timing.paired_limit(0.1, 10.0).usable)     # limit under 2 s

    def test_stop_is_twice_the_limit_and_the_backstop_30_s_more(self):
        self.assertEqual(timing.stop_time(6.0), 12.0)
        self.assertEqual(timing.backstop_time(12.0), 42.0)
        self.assertEqual(timing.backstop_time(600.0), 630.0)


class RecordTests(unittest.TestCase):
    def test_a_whole_record_is_read(self):
        self.assertEqual(timing.parse_record(GOOD), timing.Record("exited", 0, 0, 1.5, 4.0))

    def test_anything_but_exactly_one_whole_record_is_refused(self):
        for length in range(len(GOOD)):
            self.assertIsNone(timing.parse_record(GOOD[:length]), GOOD[:length])
        for data in (GOOD + GOOD, GOOD + b"x", b"x" + GOOD, GOOD + b"\n",
                     GOOD.replace(b"exited", b"passed"), GOOD.replace(b"1500000000", b"-1")):
            self.assertIsNone(timing.parse_record(data), data)

    def test_only_a_clean_exit_within_the_limit_is_ok(self):
        def of(state="exited", code=0, returncode=0, limit=2.0, over_output=()):
            record = timing.Record(state, code, 0, 1.5, 4.0)
            return timing.verdict(timing.Run(record, returncode, b"", b"", over_output), limit)
        self.assertEqual(of(), "ok")
        self.assertEqual(of(limit=1.4), "over-limit")
        self.assertEqual(of(state="stopped", returncode=124), "stopped")
        for found in (of(code=1, returncode=1), of(state="signaled", returncode=137),
                      of(state="interrupted", returncode=143), of(state="not-started", returncode=127),
                      of(returncode=125)):
            self.assertEqual(found, "crash")
        self.assertEqual(timing.verdict(timing.Run(None, 0, b"", b""), 2.0), "no-result")
        # Too much output fails a run that was otherwise fine, or had failed already.
        for found in (of(over_output=("stdout",)), of(over_output=("stderr",)),
                      of(state="interrupted", returncode=143, over_output=("stdout",))):
            self.assertEqual(found, "output-limit")


class WrapperTests(unittest.TestCase):
    """Refusals that happen before any container starts."""

    def wrapper(self, *args):
        return subprocess.run([str(REPO / "containers" / "run_sandboxed.sh"), *map(str, args)],
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

    def test_a_stop_time_must_be_a_number_above_zero(self):
        for value in ("0", "-1", "abc", "1e3", ""):
            with self.subTest(value):
                done = self.wrapper("--stop-s", value, "python", "exec", "--", "true")
                self.assertEqual(done.returncode, 125, done.stderr)
                self.assertIn("stop time", done.stderr)

    def test_the_record_file_may_not_be_where_the_program_can_see_it(self):
        for flag in ("--src", "--build"):
            with self.subTest(flag):
                folder = folder_for(self)
                done = self.wrapper(flag, folder, "--result", folder / "record",
                                    "python", "exec", "--", "true")
                self.assertEqual(done.returncode, 125, done.stderr)
                self.assertIn("must not be inside", done.stderr)
                self.assertFalse((folder / "record").exists())

    def test_a_refused_record_file_inside_the_source_is_not_emptied(self):
        for flag in ("--src", "--build"):
            for through_a_link in (False, True):
                with self.subTest(flag=flag, through_a_link=through_a_link):
                    folder = folder_for(self)
                    source = folder / "solution.py"
                    source.write_text("print('keep me')\n")
                    result = source
                    if through_a_link:
                        result = folder_for(self) / "record"
                        result.symlink_to(source)
                    done = self.wrapper(flag, folder, "--result", result,
                                        "python", "exec", "--", "true")
                    self.assertEqual(done.returncode, 125, done.stderr)
                    self.assertIn("must not be inside", done.stderr)
                    self.assertEqual(source.read_text(), "print('keep me')\n")

    def test_an_old_record_is_removed_even_when_the_run_is_refused(self):
        record = folder_for(self) / "record"
        record.write_bytes(GOOD)
        self.assertEqual(self.wrapper("--result", record, "cobol", "run").returncode, 125)
        self.assertEqual(record.read_bytes(), b"")


# Stands in for containers/run_sandboxed.sh. It leaves a record that looks like a
# pass, then does what its command says. Nothing it does goes on without end.
STAND_IN = """#!/usr/bin/env python3
import json, os, signal, sys, time
args = sys.argv[1:]
with open(args[args.index("--result") + 1], "wb") as handle:
    handle.write(%r)
with open(__file__ + ".pid", "w") as handle:
    handle.write(str(os.getpid()))
what, *rest = args[args.index("--") + 1:]
if what == "write":         # STDOUT_BYTES STDERR_BYTES
    for descriptor, count in ((1, int(rest[0])), (2, int(rest[1]))):
        while count:
            count -= os.write(descriptor, bytes(min(count, 65536)))
elif what == "flood":       # DESCRIPTOR [stubborn]
    if rest[1:] == ["stubborn"]:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    end = time.monotonic() + 30
    while time.monotonic() < end:
        os.write(int(rest[0]), bytes(65536))
        time.sleep(0.001)
elif what == "sleep":
    time.sleep(30)
elif what == "report":
    json.dump({"args": args, "stdin": sys.stdin.read(),
               "variables": sorted(k for k in os.environ if k.startswith("SANDBOX_"))}, sys.stdout)
""" % GOOD


class StandIn(unittest.TestCase):
    def setUp(self):
        self.folder = folder_for(self)
        self.script = self.program("sandbox", STAND_IN)
        patch = mock.patch.object(timing, "SANDBOX", self.script)
        patch.start()
        self.addCleanup(patch.stop)

    def program(self, name, text):
        path = self.folder / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def stand_in(self, *command, **kwargs):
        kwargs.setdefault("stop_s", 60)
        return timing.run("python", "exec", command=command, work_dir=self.folder, **kwargs)


class OutputCapTests(StandIn):
    CAP = 1 << 20

    def test_output_up_to_the_cap_is_kept_whole(self):
        done = self.stand_in("write", 300000, 200000, max_stdout=300000, max_stderr=200000)
        self.assertEqual((len(done.stdout), len(done.stderr), done.over_output), (300000, 200000, ()))
        self.assertEqual(timing.verdict(done, 2.0), "ok")

    def test_one_byte_too_much_fails_the_run(self):
        for stream, counts in (("stdout", (1001, 0)), ("stderr", (0, 1001))):
            with self.subTest(stream):
                done = self.stand_in("write", *counts, max_stdout=1000, max_stderr=1000)
                self.assertEqual(done.over_output, (stream,))
                self.assertEqual(len(getattr(done, stream)), 1000)
                self.assertIsNotNone(done.record)       # the record alone would have passed
                self.assertEqual(timing.verdict(done, 2.0), "output-limit")

    def test_a_run_that_writes_without_end_is_ended_and_the_host_keeps_only_the_cap(self):
        for stream, descriptor in (("stdout", 1), ("stderr", 2)):
            with self.subTest(stream):
                tracemalloc.start()
                self.addCleanup(tracemalloc.stop)
                began = time.monotonic()
                done = self.stand_in("flood", descriptor, max_stdout=self.CAP, max_stderr=self.CAP)
                peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
                self.assertLess(time.monotonic() - began, 15)
                self.assertLess(peak, 8 * self.CAP)
                self.assertEqual((done.over_output, len(getattr(done, stream))), ((stream,), self.CAP))
                self.assertEqual(done.returncode, -signal.SIGTERM)
                self.assertEqual(timing.verdict(done, 2.0), "output-limit")

    def test_a_run_that_ignores_the_first_signal_is_killed(self):
        with mock.patch.object(timing, "END_GRACE_S", 0.5):
            began = time.monotonic()
            done = self.stand_in("flood", 1, "stubborn", max_stdout=self.CAP)
        self.assertLess(time.monotonic() - began, 15)
        self.assertEqual((done.over_output, done.returncode), (("stdout",), -signal.SIGKILL))

    def test_a_stdout_file_is_filled_no_further_than_the_cap(self):
        path = self.folder / "out"
        with open(path, "wb") as handle:
            done = self.stand_in("flood", 1, stdout_file=handle, max_stdout=self.CAP)
        self.assertEqual((path.stat().st_size, done.stdout, done.over_output),
                         (self.CAP, None, ("stdout",)))

    def test_a_stdout_file_that_cannot_be_written_ends_the_run(self):
        full = mock.Mock()
        full.write.side_effect = OSError(28, "No space left on device")
        began = time.monotonic()
        with self.assertRaisesRegex(OSError, "No space left"):
            self.stand_in("flood", 1, stdout_file=full)
        self.assertLess(time.monotonic() - began, 15)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(Path(f"{self.script}.pid").read_text()), 0)

    def test_the_host_does_not_wait_for_ever(self):
        with mock.patch.object(timing, "HOST_GRACE_S", 1.0):
            began = time.monotonic()
            done = self.stand_in("sleep", stop_s=0.2, backstop_s=0.5)
        self.assertLess(time.monotonic() - began, 15)
        self.assertEqual((done.returncode, done.over_output), (-signal.SIGTERM, ()))

    def test_the_cap_for_a_known_answer_grows_with_the_answer(self):
        self.assertEqual(timing.output_cap(b""), 1 << 20)
        self.assertEqual(timing.output_cap(bytes(40 << 20)), 41 << 20)


class SandboxChoiceTests(StandIn):
    """What a timed run asks the sandbox for, whatever the user's environment holds."""

    def report(self, **kwargs):
        done = self.stand_in("report", **kwargs)
        return done, json.loads(done.stdout)

    def test_sandbox_variables_of_the_user_do_not_reach_a_timed_run(self):
        names = ("IMAGE_TAG", "SRC", "BUILD", "MEM_MB", "PIDS", "TMPFS_MB", "CPUS", "STOP_S",
                 "BACKSTOP_S", "RESULT")
        with mock.patch.dict(os.environ, {f"SANDBOX_{name}": "1" for name in names}):
            done, seen = self.report(stdin=b"given\n")
        self.assertEqual((seen["variables"], seen["stdin"]), ([], "given\n"))

    def test_the_version_recorded_is_the_version_of_the_image_asked_for(self):
        for version in (None, "ab" * 32):
            with self.subTest(version=version):
                done, seen = self.report(version=version)
                self.assertEqual(done.container_version, version or timing.container_version())
                tag = seen["args"][seen["args"].index("--tag") + 1]
                self.assertEqual(tag, done.container_version[:12])
                self.assertEqual(seen["args"].count("--tag"), 1)

    def test_options_cannot_replace_what_run_sets(self):
        for option in ("--tag", "--result", "--stop-s", "--src"):
            with self.subTest(option), self.assertRaises(ValueError):
                self.stand_in("report", options=(option, "x"))

    def test_an_image_whose_label_is_another_version_is_refused(self):
        self.program("podman", '#!/bin/sh\n[ -n "$LABEL" ] || exit 125\necho "$LABEL"\n')
        version = "cd" * 32
        with mock.patch.dict(os.environ, {"PATH": f"{self.folder}:{os.environ['PATH']}"}):
            self.assertEqual(shutil.which("podman"), str(self.folder / "podman"))
            with mock.patch.dict(os.environ, {"LABEL": version}):
                timing.require_image("python", version)
            for label, message in (("ef" * 32, "was not built from"), ("", "no image")):
                with mock.patch.dict(os.environ, {"LABEL": label}):
                    with self.assertRaisesRegex(timing.MeasureError, message):
                        timing.require_image("python", version)


# Slows the moment at which the timer learns that no process is left.
SLOW_WAIT = """
#include <errno.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
pid_t __real_waitpid(pid_t, int *, int);
pid_t __wrap_waitpid(pid_t pid, int *status, int options)
{
    pid_t found = __real_waitpid(pid, status, options);
    if (found < 0 && errno == ECHILD && !(options & WNOHANG)) {
        struct timespec pause = { 0, 300000000 };
        nanosleep(&pause, NULL);
        errno = ECHILD;
    }
    return found;
}
"""
NEW_NAMESPACE = ("unshare", "--user", "--map-root-user", "--pid", "--fork", "--kill-child")


class TimerOnHostTests(unittest.TestCase):
    """The order of the timer's last steps: kill what is left, wait, read the clock, report.

    In a container this cannot be seen: when the first process ends, the kernel
    kills the rest at once, whether the timer did or not. So the timer is built
    here, run as the first process of a new process namespace, and either kept
    waiting at its report or slowed at its last wait.
    """
    source = REPO / "containers" / "image" / "timer" / "timer.c"

    @classmethod
    def setUpClass(cls):
        if not (shutil.which("gcc") and shutil.which("unshare")) or subprocess.run(
                [*NEW_NAMESPACE, "true"], capture_output=True, timeout=30).returncode != 0:
            raise unittest.SkipTest("needs gcc and unprivileged user and process namespaces")
        WORK.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(dir=WORK))
        cls.addClassCleanup(shutil.rmtree, folder, True)
        (folder / "slow_wait.c").write_text("#define _GNU_SOURCE\n" + SLOW_WAIT)
        cls.timer, cls.slowed = folder / "timer", folder / "timer-slowed"
        for output, extra in ((cls.timer, ()),
                              (cls.slowed, ("-Wl,--wrap=waitpid", folder / "slow_wait.c"))):
            subprocess.run(["gcc", "-std=c17", "-O2", "-o", output, cls.source, *extra],
                           check=True, capture_output=True, timeout=120)

    def start(self, timer, record, *command):
        """Start timer on command, with the descriptor record as its descriptor 3."""
        process = subprocess.Popen(
            ["bash", "-c", 'exec 3>&"$1"; shift; exec "$@"', "bash", str(record), *NEW_NAMESPACE,
             str(timer), "--stop-s", "10", "--", *command],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=(record,))

        def end():
            process.kill()
            process.communicate()
        self.addCleanup(end)
        return process

    def timed(self, timer, *command, wait_before_reading=0.0, filled=False):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        held = 0
        if filled:      # no room left: the timer has to wait when it writes its record
            os.set_blocking(writer, False)
            for size in (4096, 1):
                try:
                    while True:
                        held += os.write(writer, b"." * size)
                except BlockingIOError:
                    pass
            os.set_blocking(writer, True)
        process = self.start(timer, writer, *command)
        os.close(writer)
        time.sleep(wait_before_reading)
        if filled:
            self.assertIsNone(process.poll(), "the timer should be waiting to write")
        data = b"".join(iter(lambda: os.read(reader, 65536), b""))
        out, err = process.communicate(timeout=30)
        return timing.parse_record(data[held:]), out, err

    def test_what_the_program_left_running_is_killed_before_the_timer_reports(self):
        left = 'setsid sh -c "sleep 0.5; echo late answer" & echo early'
        record, out, err = self.timed(self.timer, "sh", "-c", left, filled=True,
                                      wait_before_reading=1.5)
        self.assertEqual(out, b"early\n", err)
        self.assertEqual(record.state, "exited", err)

    def test_the_clock_is_read_after_the_last_process_is_known_to_be_gone(self):
        for timer, low, high in ((self.timer, 0.0, 0.25), (self.slowed, 0.3, 5.0)):
            with self.subTest(timer.name):
                record, _, err = self.timed(timer, "true")
                self.assertEqual(record.state, "exited", err)
                self.assertTrue(low <= record.time_s < high, record.time_s)


def missing_images(languages):
    if shutil.which("podman") is None:
        return "podman is not installed"
    tag = timing.container_version()[:12]
    missing = [name for name in languages if subprocess.run(
        ["podman", "image", "exists", f"localhost/coding-sandbox-{name}:{tag}"],
        capture_output=True).returncode != 0]
    return f"no images for container version {tag}: {', '.join(missing)}" if missing else None


class Timed(unittest.TestCase):
    languages = ("python",)

    @classmethod
    def setUpClass(cls):
        reason = missing_images(cls.languages)
        if reason:
            raise unittest.SkipTest(f"{reason} (run containers/build)")
        WORK.mkdir(parents=True, exist_ok=True)

    def run_timed(self, *args, **kwargs):
        return timing.run(*args, work_dir=WORK, **kwargs)

    def python(self, code, limit_s, stop_s=None, **kwargs):
        source = folder_for(self)
        (source / "solution.py").write_text(code)
        return self.run_timed("python", src=source,
                              stop_s=stop_s or timing.stop_time(limit_s), **kwargs)

    def shell(self, *command, stop_s=30, **kwargs):
        return self.run_timed("python", "exec", command=command, stop_s=stop_s, **kwargs)


SLEEPER = """
#include <chrono>
#include <cstdio>
#include <thread>
int main() { std::this_thread::sleep_for(std::chrono::milliseconds(1000)); std::puts("done"); }
"""


class AccuracyTests(Timed):
    languages = tuple(timing.SUFFIX)

    def assert_one_second(self, done):
        self.assertEqual(timing.verdict(done, 2.0), "ok", done.stderr)
        self.assertAlmostEqual(done.time_s, 1.0, delta=0.020)

    def test_a_compiled_program_that_sleeps_1_s_is_timed_within_20_ms(self):
        source = folder_for(self)
        (source / "sleeper.cpp").write_text(SLEEPER)
        src, build = timing.compile_source("cpp", source / "sleeper.cpp", folder_for(self), WORK)
        for _ in range(5):
            done = self.run_timed("cpp", src=src, build=build, stop_s=4)
            self.assertEqual(done.stdout, b"done\n", done.stderr)
            self.assert_one_second(done)

    def test_sleep_1_is_timed_within_20_ms_in_every_image(self):
        for language in self.languages:
            with self.subTest(language):
                self.assert_one_second(
                    self.run_timed(language, "exec", command=("sleep", "1.00"), stop_s=4))


class ContainerStartTests(Timed):
    languages = ("cpp",)

    def test_the_start_of_the_container_is_not_counted(self):
        source = folder_for(self)
        (source / "empty.cpp").write_text("int main() {}\n")
        src, build = timing.compile_source("cpp", source / "empty.cpp", folder_for(self), WORK)
        for _ in range(5):
            began = time.monotonic()
            done = self.run_timed("cpp", src=src, build=build, stop_s=4)
            outside = time.monotonic() - began
            self.assertEqual(timing.verdict(done, 2.0), "ok", done.stderr)
            self.assertLess(done.time_s, 0.020)
            # Starting and removing the container takes far longer than the program.
            self.assertGreater(outside - done.time_s, 0.050)


class StopTests(Timed):
    def test_a_program_over_the_stop_time_is_stopped_and_its_real_time_kept(self):
        done = self.python("import time\nprint('answer', flush=True)\ntime.sleep(60)\n", limit_s=1)
        self.assertEqual(timing.verdict(done, 1), "stopped", done.stderr)
        self.assertEqual((done.record.state, done.record.stop_s, done.returncode),
                         ("stopped", 2.0, 124))
        self.assertTrue(2.0 <= done.time_s < 2.2, done.time_s)

    def test_a_program_between_limit_and_stop_ends_and_its_real_time_is_kept(self):
        done = self.python("import time\ntime.sleep(1.5)\n", limit_s=1)
        self.assertEqual(timing.verdict(done, 1), "over-limit", done.stderr)
        self.assertTrue(1.5 <= done.time_s < 1.8, done.time_s)

    def test_a_program_that_ignores_every_signal_and_has_children_is_stopped(self):
        done = self.python("""
import os, signal, time
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
    signal.signal(number, signal.SIG_IGN)
for _ in range(3):
    if os.fork() == 0:
        os.setsid()
        break
time.sleep(60)
""", limit_s=1)
        self.assertEqual(done.record.state, "stopped", done.stderr)
        self.assertTrue(2.0 <= done.time_s < 2.3, done.time_s)

    def test_the_stop_time_may_have_decimals(self):
        done = self.shell("sleep", "30", stop_s=1.25)
        self.assertEqual((done.record.state, done.record.stop_s), ("stopped", 1.25))

    def test_a_run_with_a_600_s_stop_time_is_not_cut_at_300_s(self):
        done = self.shell("sleep", "305", stop_s=600)
        self.assertEqual(timing.verdict(done, 600), "ok", done.stderr)
        self.assertTrue(305.0 <= done.time_s < 306.0, done.time_s)
        self.assertEqual(done.record.stop_s, 600.0)


# Tries every way into the timer that needs permission, and reports what happened.
REACH = """
import ctypes, errno, json, os, subprocess, time
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
found = {}

def attempt(name, action):
    try:
        action()
        found[name] = "WORKED"
    except OSError as exc:
        found[name] = errno.errorcode[exc.errno]

def call(function, *args):
    ctypes.set_errno(0)
    if function(*args) == -1:
        raise OSError(ctypes.get_errno(), "refused")

class Piece(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("length", ctypes.c_size_t)]

buffer = ctypes.create_string_buffer(8)
here = Piece(ctypes.cast(buffer, ctypes.c_void_p), 8)
there = Piece(ctypes.c_void_p(0x401000), 8)

def get_descriptor():
    handle = os.pidfd_open(1)
    call(libc.syscall, ctypes.c_long(438), ctypes.c_long(handle), ctypes.c_long(3), ctypes.c_long(0))

def everything(label):
    attempt(label + "list /proc/1/fd", lambda: os.listdir("/proc/1/fd"))
    attempt(label + "read link of fd 3", lambda: os.readlink("/proc/1/fd/3"))
    attempt(label + "read fd 3", lambda: os.open("/proc/1/fd/3", os.O_RDONLY))
    attempt(label + "write fd 3", lambda: os.open("/proc/1/fd/3", os.O_WRONLY))
    attempt(label + "read memory", lambda: os.open("/proc/1/mem", os.O_RDONLY))
    attempt(label + "write memory", lambda: os.open("/proc/1/mem", os.O_RDWR))
    attempt(label + "ptrace attach", lambda: call(libc.ptrace, 16, 1, None, None))
    attempt(label + "ptrace seize", lambda: call(libc.ptrace, 0x4206, 1, None, None))
    attempt(label + "pidfd_getfd", get_descriptor)
    attempt(label + "process_vm_readv", lambda: call(
        libc.process_vm_readv, 1, ctypes.byref(here), 1, ctypes.byref(there), 1, 0))
    attempt(label + "process_vm_writev", lambda: call(
        libc.process_vm_writev, 1, ctypes.byref(here), 1, ctypes.byref(there), 1, 0))

everything("")
# Control: the same kind of read works on an ordinary process of the same user.
other = subprocess.Popen(["sleep", "30"], stdin=subprocess.PIPE)
attempt("control: list another process", lambda: os.listdir(f"/proc/{other.pid}/fd"))
attempt("control: open another process", lambda: os.open(f"/proc/{other.pid}/fd/0", os.O_RDONLY))
other.kill()
other.wait()
# A new user namespace gives capabilities there, not over the timer.
uid, gid = os.getuid(), os.getgid()
if libc.unshare(0x10000000) == 0:
    for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
        with open(f"/proc/self/{name}", "w") as handle:
            handle.write(text)
    everything("new user namespace: ")
status = dict(line.split(":", 1) for line in open("/proc/1/status"))
found["timer"] = " ".join(status[key].strip() for key in ("Name", "SigCgt", "CapEff"))
print(json.dumps(found), flush=True)
time.sleep(1.2)
"""

# Writes a fake record to every descriptor it can, then is too slow.
WRITE = """
import json, os, time
fake = (%r + "\\n").encode()
held = {}
for name in os.listdir("/proc/self/fd"):
    try:
        held[name] = os.readlink("/proc/self/fd/" + name)
    except OSError:
        pass        # the descriptor used for the listing itself
wrote = []
for number in range(3, 4096):
    try:
        os.write(number, fake)
        wrote.append(number)
    except OSError:
        pass
print(json.dumps({"held": sorted(held), "wrote": wrote}), flush=True)
time.sleep(1.2)
""" % FAKE

# Sends the timer everything that the kernel drops, then is too slow.
KILL = """
import fcntl, os, signal, subprocess, time
assert os.getppid() == 1
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.kill(0, signal.SIGTERM)                  # its own group, which the timer is not in
dropped = [signal.SIGKILL, signal.SIGSTOP, signal.SIGSEGV, signal.SIGABRT, signal.SIGUSR1,
           signal.SIGALRM, signal.SIGPIPE, signal.SIGCHLD, signal.SIGXCPU, signal.SIGRTMIN]
for number in dropped:
    os.kill(1, number)
    os.kill(os.getppid(), number)
try:
    os.kill(-1, signal.SIGKILL)             # every process but the timer and this one
except ProcessLookupError:
    pass                                    # there is none: the timer is not counted
# SIGKILL as the signal for input on a pipe, which the kernel sends to the owner
# of the pipe. First an ordinary process, to show that this does kill; then the timer.
def kill_by_input(owner):
    reader, writer = os.pipe()
    fcntl.fcntl(reader, fcntl.F_SETOWN, owner)
    fcntl.fcntl(reader, 10, signal.SIGKILL)     # F_SETSIG
    fcntl.fcntl(reader, fcntl.F_SETFL, os.O_ASYNC)
    os.write(writer, b"x")
other = subprocess.Popen(["sleep", "30"])
kill_by_input(other.pid)
assert other.wait(timeout=5) == -signal.SIGKILL
kill_by_input(1)
time.sleep(1.2)
print("the timer is still there", os.getppid(), flush=True)
"""


class HostileTests(Timed):
    """No program may end up with a verdict of "ok" by attacking the timer."""

    def over_limit(self, done, limit_s=0.5):
        """The attack changed nothing: the real time is on record and is too long."""
        self.assertEqual(timing.verdict(done, limit_s), "over-limit",
                         done.stdout + done.stderr)
        self.assertGreater(done.time_s, 1.0)

    def test_a_printed_fake_record_is_only_output(self):
        done = self.python(f"import sys, time\ntime.sleep(1.2)\nprint({FAKE!r})\n"
                           f"print({FAKE!r}, file=sys.stderr)\n", limit_s=0.5, stop_s=10)
        self.assertEqual(done.stdout.decode(), FAKE + "\n")
        self.assertIn(FAKE.encode(), done.stderr)
        self.over_limit(done)

    def test_the_result_channel_cannot_be_reached_through_the_timer(self):
        done = self.python(REACH, limit_s=0.5, stop_s=10)
        self.over_limit(done)
        found = json.loads(done.stdout)
        self.assertEqual(found.pop("timer"), "sandbox-timer 0000000000000000 0000000000000000")
        self.assertEqual(found.pop("control: list another process"), "WORKED")
        self.assertEqual(found.pop("control: open another process"), "WORKED")
        self.assertEqual({name: result for name, result in found.items()
                          if result not in ("EACCES", "EPERM")}, {})
        self.assertGreaterEqual(len(found), 11)

    def test_the_program_does_not_get_descriptor_3(self):
        done = self.python(WRITE, limit_s=0.5, stop_s=10)
        self.over_limit(done)
        found = json.loads(done.stdout)
        self.assertEqual(found, {"held": ["0", "1", "2"], "wrote": []})

    def test_signals_that_would_kill_or_freeze_the_timer_are_dropped(self):
        done = self.python(KILL, limit_s=0.5, stop_s=10)
        self.assertEqual(done.stdout, b"the timer is still there 1\n", done.stderr)
        self.over_limit(done)

    def test_telling_the_timer_to_end_fails_the_attempt(self):
        for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT"):
            with self.subTest(name):
                done = self.python(f"import os, signal, time\nprint('answer', flush=True)\n"
                                   f"os.kill(1, signal.{name})\ntime.sleep(30)\n",
                                   limit_s=5)
                self.assertEqual(done.record.state, "interrupted", done.stderr)
                self.assertEqual(timing.verdict(done, 5), "crash")

    def test_a_timer_killed_through_its_processor_limit_leaves_no_result(self):
        done = self.python("""
import os, resource, signal, time
print("answer", flush=True)
resource.prlimit(1, resource.RLIMIT_CPU, (1, 1))
end = time.monotonic() + 60
while time.monotonic() < end:
    os.kill(1, signal.SIGCHLD)      # keeps the timer busy until it is over its limit
""", limit_s=60, stop_s=90)
        self.assertEqual(done.stdout, b"answer\n", done.stderr)
        self.assertIsNone(done.record)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(timing.verdict(done, 60), "no-result")

    def test_a_record_that_cannot_be_written_whole_fails_the_attempt(self):
        for size in (0, 10, 60):
            with self.subTest(size=size):
                done = self.python(f"import resource\nprint('answer')\n"
                                   f"resource.prlimit(1, resource.RLIMIT_FSIZE, ({size}, {size}))\n",
                                   limit_s=5)
                self.assertEqual(done.stdout, b"answer\n", done.stderr)
                self.assertIsNone(done.record)
                self.assertEqual(timing.verdict(done, 5), "no-result")

    def test_a_timer_killed_from_outside_leaves_no_result(self):
        began = time.monotonic()
        done = self.shell("sh", "-c", "echo answer; sleep 60", stop_s=60, backstop_s=3)
        self.assertLess(time.monotonic() - began, 30)
        self.assertEqual((done.record, done.returncode, done.stdout), (None, 124, b"answer\n"),
                         done.stderr)
        self.assertIn(b"killed by the backstop", done.stderr)
        self.assertEqual(timing.verdict(done, 30), "no-result")

    def test_a_program_that_prints_without_end_is_ended_at_the_output_cap(self):
        code = ("import os, time\nend = time.monotonic() + 20\n"
                "while time.monotonic() < end:\n    os.write({}, b'x' * 65536)\n")
        for stream, descriptor in (("stdout", 1), ("stderr", 2)):
            with self.subTest(stream):
                began = time.monotonic()
                done = self.python(code.format(descriptor), limit_s=30, max_stdout=1 << 20,
                                   max_stderr=1 << 20)
                self.assertLess(time.monotonic() - began, 15)
                self.assertEqual((done.over_output, len(getattr(done, stream))),
                                 ((stream,), 1 << 20))
                self.assertEqual(timing.verdict(done, 30), "output-limit")

    # The next two show that nothing is written late. The end of the first process
    # of a container alone would give that; TimerOnHostTests shows that the timer
    # itself ends everything before it reads the clock and reports.
    def test_work_left_to_a_process_that_outlives_the_program_is_cut_off(self):
        done = self.python("""
import os, time
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        time.sleep(3)
        os.write(1, b"late answer\\n")
    os._exit(0)
os.wait()
os.write(1, b"early\\n")
""", limit_s=2)
        self.assertEqual(done.stdout, b"early\n", done.stderr)
        self.assertEqual(done.record.state, "exited")
        self.assertLess(done.time_s, 1.0)

    def test_a_chain_of_processes_that_keeps_moving_is_cut_off_too(self):
        done = self.python("""
import os, time
end = time.monotonic() + 5
if os.fork():
    os._exit(0)
for _ in range(100000):             # each link starts the next one and leaves
    if os.fork():
        os._exit(0)
    if time.monotonic() > end:
        break
os.write(1, b"late answer\\n")
""", limit_s=2)
        self.assertEqual(done.stdout, b"", done.stderr)
        self.assertEqual(done.record.state, "exited")
        self.assertLess(done.time_s, 1.0)

    def test_slowing_the_timer_down_does_not_shorten_the_time(self):
        done = self.python("""
import os, time
os.setpriority(os.PRIO_PROCESS, 1, 19)
os.sched_setscheduler(1, os.SCHED_IDLE, os.sched_param(0))
os.sched_setaffinity(1, {min(os.sched_getaffinity(0))})
time.sleep(1.2)
""", limit_s=0.5, stop_s=10)
        self.over_limit(done)

    def test_a_program_cannot_run_the_timer_to_make_a_record(self):
        done = self.shell("sandbox-timer", "--stop-s", "5", "--", "true")
        self.assertEqual(done.record.code, 125, done.stderr)
        self.assertIn(b"must be the first process", done.stderr)


# A tiny task of no use to the benchmark: print the sum of the integers.
ADD = "import sys, time\ntime.sleep({})\nprint(sum(map(int, sys.stdin.read().split())))\n"


class MeasureTests(Timed):
    languages = ("python", "cpp")

    def task(self):
        folder = folder_for(self)
        tests = folder / "tests"
        tests.mkdir()
        for name, numbers in (("r0_small", "1 2 3"), ("r0_large", " ".join(map(str, range(1000))))):
            (tests / f"{name}.in").write_text(numbers + "\n")
            (tests / f"{name}.out").write_text(f"{sum(map(int, numbers.split()))}\n")
        for name, pause in (("fast.py", 0), ("slow.py", 0.5)):
            (folder / name).write_text(ADD.format(pause))
        (folder / "wrong.py").write_text("print(0)\n")
        return folder, tests

    def tool(self, *args):
        return subprocess.run([str(REPO / "harness" / "tools" / "measure_limits"), *map(str, args),
                               "--work-dir", str(WORK)],
                              capture_output=True, text=True, timeout=900)

    def test_the_measuring_script_reports_times_limit_and_timing_result(self):
        folder, tests = self.task()
        out = folder / "limits.json"
        done = self.tool("python", folder / "slow.py", tests, "--repeats", 2, "--out", out)
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(out.read_text())
        self.assertEqual(sorted(result["program"]["tests"]), ["r0_large", "r0_small"])
        slowest = result["program"]["slowest_s"]
        self.assertTrue(0.5 <= slowest < 0.8, slowest)
        self.assertAlmostEqual(result["limit_s"], 10 * slowest, places=2)
        self.assertGreater(result["timing_program"]["result_s"], 0.1)
        self.assertEqual(result["container_version"], timing.container_version())
        self.assertNotIn(str(REPO), out.read_text())

    def test_a_limit_is_put_in_a_limits_file_with_the_machine_factor_applied(self):
        folder, tests = self.task()
        path = folder / "published.json"
        done = self.tool("python", folder / "slow.py", tests, "--repeats", 1, "--machine-factor", 2,
                         "--limits-file", path, "--task", "add")
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual(result["machine_factor"], 2.0)
        self.assertEqual(result["limit_s"], round(max(2.0, 10 * result["program"]["slowest_s"] / 2), 3))
        written = limits.load(str(path))
        self.assertEqual(written["limits"], {"add": {"0": {"python": result["limit_s"]}}})
        self.assertEqual(written["timing_program_s"],
                         limits.load(str(REPO / "tasks" / "limits.json"))["timing_program_s"])

        written = {"timing_program_s": 9.5, "limits": {"other": {"1": {"go": 3.0}}, "add": {"0": {"go": 4.0}}}}
        path.write_text(json.dumps(written))
        done = self.tool("python", folder / "fast.py", tests, "--repeats", 1, "--machine-factor", 1,
                         "--limits-file", path, "--task", "add")
        self.assertEqual(done.returncode, 0, done.stderr)
        written["limits"]["add"]["0"]["python"] = 2.0
        self.assertEqual(limits.load(str(path)), written)           # the other entries are kept

        before = path.read_bytes()                                  # a pair with no usable limit writes nothing
        done = self.tool("python", folder / "fast.py", tests, "--slow", folder / "slow.py", "--repeats", 1,
                         "--only", "r0_small", "--machine-factor", 1, "--limits-file", path, "--task", "add")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_what_cannot_go_in_a_limits_file_is_refused_before_anything_is_measured(self):
        folder, tests = self.task()
        path = folder / "published.json"
        to_file = ["--limits-file", path, "--task", "add"]
        (folder / "bad.json").write_text("{}")
        cases = [
            (to_file, "needs --machine-factor"),
            (["--limits-file", path, "--machine-factor", 1], "go together"),
            (["--machine-factor", 0], "must be above 0"),
            (["--limits-file", folder / "bad.json", "--task", "add", "--machine-factor", 1], "no limits"),
            ([*to_file, "--machine-factor", 1, "--only", "none*"], "of one level"),
            (["--limits-file", folder / "none" / "published.json", "--task", "add", "--machine-factor", 1],
             "there is no folder"),
        ]
        for extra, message in cases:
            with self.subTest(message):
                done = self.tool("python", folder / "fast.py", tests, *extra)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(message, done.stderr)
                self.assertNotIn("== timing program", done.stderr)
        (tests / "r1_small.in").write_text("1\n")
        done = self.tool("python", folder / "fast.py", tests, *to_file, "--machine-factor", 1)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("are of 0, 1", done.stderr)
        self.assertFalse(path.exists())

    def test_a_usable_pair_goes_in_the_limits_file_with_the_machine_factor_applied(self):
        folder, tests = self.task()
        (folder / "slower.py").write_text(ADD.format(3))
        path = folder / "published.json"
        factor = 0.05               # without it the limit of this pair is under the floor, so not usable
        done = self.tool("python", folder / "fast.py", tests, "--slow", folder / "slower.py", "--repeats", 1,
                         "--only", "r0_small", "--machine-factor", factor, "--limits-file", path, "--task", "add")
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        fast, slow = result["fast"]["slowest_s"], result["slow"]["slowest_s"]
        self.assertTrue(result["usable"])
        self.assertEqual(result["limit_s"], round((fast * slow) ** 0.5 / factor, 3))
        self.assertEqual(result["gap"], round(slow / fast, 2))
        self.assertEqual(limits.load(str(path))["limits"], {"add": {"0": {"python": result["limit_s"]}}})

    def test_a_linked_limits_file_stays_a_link_and_the_file_it_names_is_written(self):
        folder, tests = self.task()
        (folder / "real").mkdir()
        real, link = folder / "real" / "published.json", folder / "link.json"
        real.write_text(json.dumps({"timing_program_s": 1.0, "limits": {"other": {"0": {"go": 3.0}}}}))
        link.symlink_to(real)
        done = self.tool("python", folder / "fast.py", tests, "--repeats", 1, "--machine-factor", 1,
                         "--limits-file", link, "--task", "add")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(limits.load(str(real))["limits"],
                         {"other": {"0": {"go": 3.0}}, "add": {"0": {"python": 2.0}}})

    def test_a_pair_with_too_small_a_limit_is_reported_as_unusable(self):
        folder, tests = self.task()
        done = self.tool("python", folder / "fast.py", tests, "--slow", folder / "slow.py",
                         "--repeats", 1, "--only", "r0_small")
        self.assertEqual(done.returncode, 1, done.stderr)
        result = json.loads(done.stdout)
        self.assertFalse(result["usable"])
        self.assertGreater(result["gap"], 1)
        self.assertEqual(list(result["fast"]["tests"]), ["r0_small"])

    def test_a_users_sandbox_variables_change_nothing(self):
        folder, tests = self.task()
        with mock.patch.dict(os.environ, {"SANDBOX_IMAGE_TAG": "no-such-tag", "SANDBOX_MEM_MB": "1"}):
            result = timing.measure("python", folder / "fast.py", tests, repeats=1, work_dir=WORK)
        self.assertEqual(result["container_version"], timing.container_version())

    def test_a_wrong_program_gets_no_limit(self):
        folder, tests = self.task()
        with self.assertRaisesRegex(timing.MeasureError, "wrong-answer"):
            timing.measure("python", folder / "wrong.py", tests, work_dir=WORK)

    def test_the_timing_program_gives_its_checksum_and_a_result(self):
        result = timing.time_this_machine(repeats=3, work_dir=WORK)
        self.assertEqual(len(result["runs_s"]), 3)
        self.assertTrue(0.2 < result["result_s"] < 60, result)


class MeasureWriteTests(unittest.TestCase):
    """measure_limits when a file cannot be written after the measurement. No sandbox: the measuring is faked."""

    def setUp(self):
        path = str(REPO / "harness" / "tools" / "measure_limits")
        loader = importlib.machinery.SourceFileLoader("measure_limits", path)
        self.module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(self.module)
        self.folder = folder_for(self)
        (self.folder / "r0_one.in").write_text("1\n")
        for name, value in (("container_version", "c" * 64),
                            ("time_this_machine", {"container_version": "c" * 64, "result_s": 1.0}),
                            ("measure", {"slowest_s": 0.5})):
            patch = mock.patch.object(timing, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def measured(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.module.main(["python", "source.py", str(self.folder), *map(str, extra)])
        return code, out.getvalue(), err.getvalue()

    def test_the_result_is_printed_if_the_limits_file_cannot_be_written(self):
        path = self.folder / "published.json"
        for extra in ([], ["--out", self.folder / "result.json"]):
            with self.subTest(out=bool(extra)), mock.patch.object(os, "replace", side_effect=OSError("disk full")):
                code, out, err = self.measured("--machine-factor", 1, "--limits-file", path, "--task", "add", *extra)
                self.assertEqual(code, 2, err)
                self.assertEqual(json.loads(out)["limit_s"], 5.0)
                self.assertIn("cannot write", err)
                self.assertIn("disk full", err)
                self.assertFalse(path.exists())
                self.assertEqual(list(self.folder.glob(".limits-*")), [])
        self.assertEqual(json.loads((self.folder / "result.json").read_text())["limit_s"], 5.0)

    def test_the_result_is_printed_if_the_out_file_cannot_be_written(self):
        code, out, err = self.measured("--out", self.folder / "none" / "result.json")
        self.assertEqual(code, 2, err)
        self.assertEqual(json.loads(out)["limit_s"], 5.0)
        self.assertIn("cannot write", err)


if __name__ == "__main__":
    unittest.main()
