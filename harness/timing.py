"""Time a program in the sandbox, and apply the time-limit rules.

The first process of every sandbox container is a timer
(containers/image/timer/timer.c). It times the program only, not the start of
the container, and writes one record that the program cannot reach. This module
runs containers/run_sandboxed.sh, reads that record and holds the rules:

    published limit    10 x the slowest test of a good program, at least 2 s
    machine factor     this machine's timing program result / the published one
    limit used         published limit x factor, at least 2 s
    stop time          2 x limit used
    backstop           stop time + 30 s, enforced from outside the container

The output of a run is read here and capped: a run that writes more than its cap
to stdout or stderr is ended and has failed. A run always uses the image of the
container version recorded with it, and ignores the SANDBOX_* variables of the
user.

Standard library only. Needs podman and the images (containers/build).
"""

import contextlib
import fnmatch
import hashlib
import math
import os
import re
import selectors
import shutil
import signal
import statistics
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SANDBOX = REPO / "containers" / "run_sandboxed.sh"
FINGERPRINT = REPO / "containers" / "fingerprint"
TIMING_PROGRAM = REPO / "harness" / "timing_program"
SUFFIX = {"python": "py", "go": "go", "rust": "rs", "typescript": "ts", "cpp": "cpp", "java": "java"}

FLOOR_S = 2.0
NORMAL_MULTIPLE = 10.0
MIN_GAP = 16.0
STOP_PER_LIMIT = 2.0
BACKSTOP_EXTRA_S = 30.0
COMPILE_STOP_S = 300.0
# How long the host waits beyond the backstop before it gives up on podman itself.
HOST_GRACE_S = 120.0
# How long a run that was told to end gets before the next, harder step.
END_GRACE_S = 30.0

# Output caps in bytes: no more is kept in the memory of the host or written to its
# disk. A run with a known right answer gets output_cap(answer), however large it is.
MAX_STDOUT = 16 << 20
MAX_STDERR = 8 << 20
OUTPUT_ALLOWANCE = 1 << 20      # beyond the size of the right answer
SHORT_VERSION = 12              # of the container version: the image tag
# Options of the sandbox script that run() sets itself.
OWN_OPTIONS = ("--tag", "--src", "--build", "--stop-s", "--backstop-s", "--result", "--")


def entry_file(language):
    """The name of the source file that the sandbox compiles or runs."""
    return "Main.java" if language == "java" else f"solution.{SUFFIX[language]}"


def output_cap(expected):
    """The stdout cap for a run whose right output is expected (bytes)."""
    return len(expected) + OUTPUT_ALLOWANCE


# ---- limit rules ----

def _positive(**values):
    for name, value in values.items():
        if not (math.isfinite(value) and value > 0):
            raise ValueError(f"{name} must be above 0, not {value}")


def normal_limit(slowest_s):
    """The published limit from the slowest test of a good program."""
    _positive(slowest_s=slowest_s)
    return max(FLOOR_S, NORMAL_MULTIPLE * slowest_s)


@dataclass(frozen=True)
class PairedLimit:
    limit_s: float
    gap: float
    usable: bool    # the gap is wide enough and the limit is not under the floor


def paired_limit(fast_s, slow_s):
    """The limit half way, as a ratio, between a fast and a slow program."""
    _positive(fast_s=fast_s, slow_s=slow_s)
    limit, gap = math.sqrt(fast_s * slow_s), slow_s / fast_s
    return PairedLimit(limit, gap, gap >= MIN_GAP and limit >= FLOOR_S)


def machine_factor(this_machine_s, published_s):
    """This machine's timing program result over the published one."""
    _positive(this_machine_s=this_machine_s, published_s=published_s)
    return this_machine_s / published_s


def limit_used(published_limit_s, factor):
    """The limit on this machine. The floor applies after the factor."""
    _positive(published_limit_s=published_limit_s, factor=factor)
    return max(FLOOR_S, published_limit_s * factor)


def stop_time(limit_s):
    _positive(limit_s=limit_s)
    return STOP_PER_LIMIT * limit_s


def backstop_time(stop_s):
    _positive(stop_s=stop_s)
    return stop_s + BACKSTOP_EXTRA_S


# ---- the timer's record ----

_RECORD = re.compile(
    rb'\{"v":1,"state":"(exited|signaled|stopped|interrupted|not-started)",'
    rb'"code":([0-9]{1,3}),"signal":([0-9]{1,3}),'
    rb'"time_ns":([0-9]{1,19}),"stop_ns":([0-9]{1,19})\}\n')


@dataclass(frozen=True)
class Record:
    state: str
    code: int
    signal: int
    time_s: float
    stop_s: float


def parse_record(data):
    """The record in data, or None unless data is exactly one whole record."""
    match = _RECORD.fullmatch(data)
    if not match:
        return None
    state, code, number, elapsed, stop = match.groups()
    return Record(state.decode("ascii"), int(code), int(number), int(elapsed) / 1e9, int(stop) / 1e9)


def verdict(done, limit_s):
    """What the sandbox saw of one Run. Only "ok" can pass; the output is checked elsewhere.

    "output-limit"  it wrote more than a cap allows, whatever else happened
    "no-result"     there is no whole record: the timer was killed, or never ran
    "stopped"       the program was still running at the stop time
    "crash"         it did not end by itself with status 0
    "over-limit"    it ended well, but took longer than the limit
    """
    if done.over_output:
        return "output-limit"
    record = done.record
    if record is None:
        return "no-result"
    if record.state == "stopped":
        return "stopped"
    if record.state != "exited" or record.code != 0 or done.returncode != 0:
        return "crash"
    if record.time_s > limit_s:
        return "over-limit"
    return "ok"


# ---- running ----

@dataclass(frozen=True)
class Run:
    record: Record              # None if the timer left no whole record
    returncode: int
    stdout: bytes               # at most the cap; None if it went to the caller's stdout_file
    stderr: bytes               # at most the cap
    over_output: tuple = ()     # the streams that passed their cap: "stdout", "stderr"
    container_version: str = "" # of the image that was run

    @property
    def time_s(self):
        """The real time of the program, or None."""
        return self.record.time_s if self.record else None


class _Capture:
    """One output stream of a run: passes on at most cap bytes and drops the rest."""

    def __init__(self, name, pipe, cap, sink=None):
        self.name, self.pipe, self.room, self.exceeded = name, pipe, cap, False
        self.kept = bytearray() if sink is None else None
        self.write = self.kept.extend if sink is None else sink.write
        self.discarding = False

    def take(self, data):
        if self.discarding:
            return
        if len(data) > self.room:
            self.exceeded = True
            data = data[:self.room]
        if data:
            self.room -= len(data)
            self.write(data)


def _collect(process, captures, timeout_s):
    """Read the output of a run until it is over.

    The process group is told to end when a stream passes its cap, or after
    timeout_s: first SIGTERM, which the timer takes from outside and ends the
    run, and END_GRACE_S later SIGKILL. The pipes are read all the while, so
    that nothing waits for room to write.
    """
    steps = [signal.SIGTERM, signal.SIGKILL]
    deadline = time.monotonic() + timeout_s
    with selectors.DefaultSelector() as selector:
        for capture in captures:
            if not capture.pipe.closed:
                selector.register(capture.pipe, selectors.EVENT_READ, capture)
        while selector.get_map() or process.poll() is None:
            too_much = len(steps) == 2 and any(c.exceeded for c in captures)
            if too_much or time.monotonic() >= deadline:
                if not steps:
                    break           # something outside the group still holds a pipe
                try:
                    os.killpg(process.pid, steps.pop(0))
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + END_GRACE_S
            wait = min(max(deadline - time.monotonic(), 0.0), 0.5)
            if not selector.get_map():
                try:
                    process.wait(wait)
                except subprocess.TimeoutExpired:
                    pass
                continue
            for key, _ in selector.select(wait):
                data = os.read(key.fd, 1 << 16)
                if data:
                    key.data.take(data)
                else:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
    process.wait()


def run(language, mode="run", *, stop_s, backstop_s=None, src=None, build=None,
        stdin=b"", command=(), options=(), stdout_file=None, max_stdout=MAX_STDOUT,
        max_stderr=MAX_STDERR, version=None, work_dir=None):
    """Run one command in the sandbox and return what the timer saw.

    stdin is bytes or an open file. stdout is returned, or written to the binary
    file stdout_file. No more than max_stdout and max_stderr bytes are taken; a
    run that writes more is ended, and its verdict is "output-limit". The image
    is the one of version, by default the container version of the files here.
    work_dir holds the record file for the length of the run; it must not be
    inside src or build.
    """
    refused = [str(o) for o in options if str(o) in OWN_OPTIONS]
    if refused:
        raise ValueError(f"run() sets these itself: {' '.join(refused)}")
    backstop_s = backstop_time(stop_s) if backstop_s is None else backstop_s
    version = container_version() if version is None else version
    # No SANDBOX_* variable of the user may change a timed run.
    environment = {k: v for k, v in os.environ.items() if not k.startswith("SANDBOX_")}
    with tempfile.TemporaryDirectory(prefix="timing-", dir=work_dir) as folder:
        result = Path(folder) / "record"
        argv = [str(SANDBOX), "--tag", version[:SHORT_VERSION], "--stop-s", f"{stop_s:.9f}",
                "--backstop-s", f"{backstop_s:.9f}", "--result", str(result)]
        for flag, path in (("--src", src), ("--build", build)):
            if path is not None:
                argv += [flag, str(path)]
        argv += [*map(str, options), language, mode]
        if command:
            argv += ["--", *map(str, command)]
        if isinstance(stdin, bytes):
            given = Path(folder) / "stdin"
            given.write_bytes(stdin)
            opened = given.open("rb")
        else:
            opened = contextlib.nullcontext(stdin)
        with opened as source:
            process = subprocess.Popen(argv, stdin=source, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True,
                                       env=environment)
        captures = (_Capture("stdout", process.stdout, max_stdout, stdout_file),
                    _Capture("stderr", process.stderr, max_stderr))
        try:
            _collect(process, captures, backstop_s + HOST_GRACE_S)
        except BaseException:
            # An interrupt, or a stdout_file that cannot be written: end the run first.
            for capture in captures:
                capture.discarding = True
            _collect(process, captures, 0.0)
            raise
        data = result.read_bytes() if result.is_file() else b""
    out, err = (None if c.kept is None else bytes(c.kept) for c in captures)
    return Run(parse_record(data), process.returncode, out, err,
               tuple(c.name for c in captures if c.exceeded), version)


# ---- measuring ----

class MeasureError(Exception):
    pass


def container_version():
    return subprocess.run([str(FINGERPRINT)], capture_output=True, text=True,
                          check=True).stdout.strip()


def require_image(language, version):
    """Refuse unless the image that run() will use was built from the files of version."""
    image = f"localhost/coding-sandbox-{language}:{version[:SHORT_VERSION]}"
    done = subprocess.run(["podman", "image", "inspect", "--format",
                           '{{index .Config.Labels "coding-sandbox.version"}}', image],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        raise MeasureError(f"no image {image} (run containers/build {language})\n{done.stderr}")
    if done.stdout.strip() != version:
        raise MeasureError(f"{image} was not built from container version {version} "
                           f"(its label: {done.stdout.strip() or 'none'}); "
                           f"run containers/build {language}")


def compile_source(language, source, folder, work_dir=None, version=None):
    """Copy one source file into folder and compile it. Returns (src, build)."""
    src, build = Path(folder) / "src", Path(folder) / "build"
    src.mkdir()
    build.mkdir()
    shutil.copyfile(source, src / entry_file(language))
    done = run(language, "compile", src=src, build=build, stop_s=COMPILE_STOP_S, work_dir=work_dir,
               version=version)
    found = verdict(done, COMPILE_STOP_S)
    if found != "ok":
        raise MeasureError(f"{Path(source).name} does not compile ({found}, status "
                           f"{done.returncode}):\n"
                           + (done.stdout + done.stderr).decode("utf-8", "replace")[-3000:])
    return src, build


def _timed(language, src, build, input_path, expected, stop_s, work_dir, label, version):
    with open(input_path, "rb") as stdin:
        done = run(language, "run", src=src, build=build, stdin=stdin, stop_s=stop_s,
                   max_stdout=output_cap(expected), work_dir=work_dir, version=version)
    found = verdict(done, stop_s)
    if found == "ok" and done.stdout != expected:
        found = "wrong-answer"
    if found != "ok":
        raise MeasureError(f"{label}: {found} (status {done.returncode}, time {done.time_s})\n"
                           + done.stderr.decode("utf-8", "replace")[-2000:])
    return done.time_s


def measure(language, source, tests_dir, *, only="*", repeats=3, stop_s=600.0, work_dir=None,
            report=lambda line: None, version=None):
    """Time a correct program on every <name>.in with a <name>.out in tests_dir.

    The time of a test is the median of the repeats; one run is made first and
    thrown away. Any run that is not right and in time ends the measurement.
    """
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    tests_dir, source = Path(tests_dir), Path(source)
    names = sorted(p.stem for p in tests_dir.glob("*.in") if fnmatch.fnmatch(p.stem, only))
    if not names:
        raise MeasureError(f"no test matches {only} in {tests_dir}")
    version = container_version() if version is None else version
    require_image(language, version)
    with tempfile.TemporaryDirectory(prefix="measure-", dir=work_dir) as folder:
        src, build = compile_source(language, source, folder, work_dir, version)

        def once(name):
            expected = (tests_dir / f"{name}.out").read_bytes()
            return _timed(language, src, build, tests_dir / f"{name}.in", expected, stop_s,
                          work_dir, name, version)

        once(names[0])
        tests = {}
        for name in names:
            times = [once(name) for _ in range(repeats)]
            tests[name] = {"time_s": round(statistics.median(times), 6),
                           "runs_s": [round(t, 6) for t in times]}
            report(f"{name}  {tests[name]['time_s']:.3f} s")
    slowest = max(tests, key=lambda name: tests[name]["time_s"])
    return {"source": source.name, "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "tests": tests, "slowest_test": slowest, "slowest_s": tests[slowest]["time_s"],
            "container_version": version}


def time_this_machine(*, repeats=5, work_dir=None, version=None):
    """Run the timing program, which solves no task. result_s is the median time."""
    source = TIMING_PROGRAM / "solution.cpp"
    expected = (TIMING_PROGRAM / "expected.out").read_bytes()
    version = container_version() if version is None else version
    require_image("cpp", version)
    with tempfile.TemporaryDirectory(prefix="machine-", dir=work_dir) as folder:
        src, build = compile_source("cpp", source, folder, work_dir, version)
        empty = Path(folder) / "empty"
        empty.write_bytes(b"")
        times = [_timed("cpp", src, build, empty, expected, COMPILE_STOP_S, work_dir,
                        "timing program", version) for _ in range(repeats + 1)][1:]
    return {"result_s": round(statistics.median(times), 6),
            "runs_s": [round(t, 6) for t in times],
            "program_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "container_version": version}
