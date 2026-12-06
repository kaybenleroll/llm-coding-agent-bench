#!/usr/bin/env python3
"""Language-neutral grader for the coding-benchmark tasks (stdin/stdout, byte-exact output).

    python3 grade.py --cmd "<command>" --tests <dir> [--time-limit-s N] [--only GLOB]
                     [--limits-json FILE] [--compile-cmd CMD] [--compile-timeout-s N] [--memory-mb N]

For every `<name>.in` in --tests (with `<name>.out` beside it) the command is run with
the input file on stdin; its stdout is compared byte for byte with the expected file.
One JSON line is printed per test, then one summary JSON line:

    {"test": "r1_small_00", "status": "pass", "seconds": 0.021, "limit_s": 10.0, "t_ref_s": null,
     "ratio": 0.002, "input_sha256": "...", "expected_sha256": "...", "grader_version": "2"}
    {"summary": true, "total": 3, "pass": 3, "wrong-answer": 0, ..., "grader_version": "2"}

Statuses: pass, wrong-answer, over-limit, timeout, crash, oom, compile-error.
  timeout     wall clock reached 2x the file's limit (the hard kill horizon); the process group is killed.
  over-limit  exited 0 with exactly the right bytes, but after more than 1x and at most 2x the limit.
              Non-passing; the scoring layer decides what to do with it.
  crash       non-zero exit status or killed by a signal (this includes a memory-limit kill, see --memory-mb).
  oom         exit status 137 (OOM_EXIT_CODE): what containers/run_sandboxed.sh returns when the container
              memory limit killed the program (it maps a non-OOM 137 to 124). Run bare on the host, any
              program exiting 137 (a SIGKILL seen through a shell) is also reported as oom.
  wrong-answer exited 0 within 2x the limit with the wrong bytes (including too much output). A record
              also carries "format_only": true when the output is right except for formatting, see below.
A crash or timeout is reported even if some output was produced.

format-only (a flag on a wrong-answer record, never a pass): after converting every CRLF to LF,
removing spaces, tabs and CRs at the end of each line, and removing all trailing empty lines, the
output equals the expected file normalised the same way. Leading whitespace, blank lines in the
middle, and different tokens remain real differences.

Model output is never echoed except a short diff snippet (first differing line, each
side cut to 40 characters) in the "detail" field of a wrong-answer record. The program's
stderr is discarded. Exit status: 0 if every test passed, 1 otherwise, 2 on usage error.

Compile phase: --compile-cmd runs once before the tests (same splitting rules, own timeout
--compile-timeout-s, default 60, process group killed on expiry). A "compile" record is printed
({"phase": "compile", "status": "ok"|"compile-error"|"compile-timeout", "seconds", "returncode"}).
If it is not ok, every test gets status "compile-error" with seconds 0 and no test is run.
Compile time is never part of a test's seconds.

--limits-json FILE: JSON object mapping test name to either a number (limit in seconds) or
{"limit_s": N, "t_ref_s": M} (t_ref_s is the reference time the limit was derived from; it is only
recorded). Names not in the file use --time-limit-s. "ratio" is seconds / limit_s.

--memory-mb N: sets RLIMIT_AS (address space) in the child via resource.setrlimit. Opt-in and
crude: runtimes that reserve large virtual ranges (JVM, Go, Node) need a generous value, and an
allocation failure shows up as a crash, not a distinct status. A container limit is the real answer.

SECURITY: this script runs whatever --cmd it is given directly on the host with the
caller's privileges. It provides NO sandboxing. Real model-written code must be run
inside a container (network off, read-only root, resource limits, non-root user); harness/run.py
passes the invocation of containers/run_sandboxed.sh as --cmd and --compile-cmd.

The command is split with shlex and run without a shell; use `sh -c '...'` explicitly
if a shell is needed. Timing is wall clock for the whole process, start-up included.
"""
import argparse
import fnmatch
import json
import hashlib
import os
import resource
import shlex
import signal
import subprocess
import sys
import threading
import time

GRADER_VERSION = "2"
OOM_EXIT_CODE = 137
DEFAULT_TIME_LIMIT_S = 10.0
KILL_FACTOR = 2.0  # hard kill at this multiple of the limit
DEFAULT_COMPILE_TIMEOUT_S = 60.0
SNIPPET_CHARS = 40
EXTRA_OUTPUT_ALLOWANCE = 1 << 20  # bytes beyond the expected size before output is cut off


def _snippet(s):
    s = s.decode("utf-8", "replace") if isinstance(s, bytes) else s
    s = s.replace("\r", "\\r").replace("\t", "\\t")
    return s if len(s) <= SNIPPET_CHARS else s[:SNIPPET_CHARS] + "..."


def diff_detail(expected, got):
    """Short description of the first difference between two byte strings."""
    exp_lines = expected.split(b"\n")
    got_lines = got.split(b"\n")
    for i in range(max(len(exp_lines), len(got_lines))):
        e = exp_lines[i] if i < len(exp_lines) else None
        g = got_lines[i] if i < len(got_lines) else None
        if e != g:
            return "line %d: expected %s, got %s" % (
                i + 1,
                "<end of output>" if e is None else repr(_snippet(e)),
                "<end of output>" if g is None else repr(_snippet(g)))
    return "outputs differ"


def _normalise(b):
    lines = b.replace(b"\r\n", b"\n").split(b"\n")
    lines = [ln.rstrip(b" \t\r") for ln in lines]
    while lines and lines[-1] == b"":
        lines.pop()
    return lines


def format_only(expected, got):
    """True if the outputs differ only in line endings, trailing whitespace or trailing blank lines."""
    return expected != got and _normalise(expected) == _normalise(got)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_compile(cmd, timeout_s):
    """Run the compile command once. Returns (status, seconds, returncode)."""
    argv = shlex.split(cmd)
    if not argv:
        raise ValueError("empty --compile-cmd")
    start = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return "compile-error", 0.0, None
    try:
        rc = proc.wait(timeout=timeout_s)
        status = "ok" if rc == 0 else "compile-error"
    except subprocess.TimeoutExpired:
        status, rc = "compile-timeout", None
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
    return status, time.monotonic() - start, rc


def run_one(argv, in_path, kill_after_s, max_out, memory_mb=None):
    """Run the command once, killing it after kill_after_s. Returns (status, seconds, returncode, stdout_bytes, truncated)."""
    buf = bytearray()
    state = {"truncated": False}
    with open(in_path, "rb") as stdin:
        start = time.monotonic()
        preexec = None
        if memory_mb:
            limit_bytes = int(memory_mb * 1024 * 1024)

            def preexec():
                resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
        try:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, start_new_session=True,
                                    preexec_fn=preexec)
        except OSError as exc:
            return "crash", 0.0, None, b"", False, "cannot start command: %s" % exc.strerror

        def kill():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        def reader():
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    return
                if len(buf) + len(chunk) > max_out:
                    state["truncated"] = True
                    kill()
                    return
                buf.extend(chunk)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        timed_out = False
        try:
            proc.wait(timeout=kill_after_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill()
            proc.wait()
        seconds = time.monotonic() - start
        t.join(timeout=5)
        kill()  # any stragglers in the group
        proc.stdout.close()
    if timed_out:
        return "timeout", seconds, proc.returncode, bytes(buf), state["truncated"], None
    if state["truncated"]:
        return "wrong-answer", seconds, proc.returncode, bytes(buf), True, "output too large"
    if proc.returncode == OOM_EXIT_CODE:
        return "oom", seconds, proc.returncode, bytes(buf), False, None
    if proc.returncode != 0:
        return "crash", seconds, proc.returncode, bytes(buf), False, None
    return "ok", seconds, proc.returncode, bytes(buf), False, None


def load_limits(path):
    """Read --limits-json into {name: (limit_s, t_ref_s or None)}."""
    with open(path) as fh:
        raw = json.load(fh)
    out = {}
    for name, v in raw.items():
        if isinstance(v, dict):
            out[name] = (float(v["limit_s"]), v.get("t_ref_s"))
        else:
            out[name] = (float(v), None)
        if out[name][0] <= 0:
            raise ValueError("non-positive limit for %s" % name)
    return out


def grade_dir(cmd, tests_dir, time_limit_s, only=None, emit=print, limits=None,
              compile_cmd=None, compile_timeout_s=DEFAULT_COMPILE_TIMEOUT_S, memory_mb=None):
    argv = shlex.split(cmd)
    if not argv:
        raise ValueError("empty --cmd")
    limits = limits or {}
    names = sorted(f[:-3] for f in os.listdir(tests_dir) if f.endswith(".in"))
    if only:
        names = [n for n in names if fnmatch.fnmatch(n, only)]
    if not names:
        raise ValueError("no .in files found in %s" % tests_dir)
    counts = {"pass": 0, "wrong-answer": 0, "over-limit": 0, "timeout": 0, "crash": 0, "oom": 0, "compile-error": 0}
    n_format_only = 0
    total_s = 0.0
    compile_ok = True
    compile_info = None
    if compile_cmd:
        c_status, c_seconds, c_rc = run_compile(compile_cmd, compile_timeout_s)
        compile_ok = c_status == "ok"
        compile_info = {"phase": "compile", "status": c_status, "seconds": round(c_seconds, 3),
                        "returncode": c_rc, "timeout_s": compile_timeout_s}
        emit(json.dumps(compile_info))
    for name in names:
        in_path = os.path.join(tests_dir, name + ".in")
        out_path = os.path.join(tests_dir, name + ".out")
        if not os.path.exists(out_path):
            raise ValueError("missing expected file %s" % out_path)
        with open(out_path, "rb") as fh:
            expected = fh.read()
        limit_s, t_ref = limits.get(name, (time_limit_s, None))
        rec = {"test": name}
        detail = None
        is_fmt = False
        if not compile_ok:
            status, seconds, rc = "compile-error", 0.0, None
        else:
            status, seconds, rc, got, truncated, note = run_one(
                argv, in_path, limit_s * KILL_FACTOR, len(expected) + EXTRA_OUTPUT_ALLOWANCE, memory_mb)
            detail = note
            if status == "ok":
                if got == expected:
                    status = "over-limit" if seconds > limit_s else "pass"
                else:
                    status = "wrong-answer"
                    detail = diff_detail(expected, got)
                    is_fmt = format_only(expected, got)
        counts[status] += 1
        n_format_only += is_fmt
        total_s += seconds
        rec.update({"status": status, "seconds": round(seconds, 3), "limit_s": limit_s,
                    "t_ref_s": t_ref, "ratio": round(seconds / limit_s, 3),
                    "format_only": is_fmt,
                    "input_sha256": sha256_file(in_path), "expected_sha256": sha256_file(out_path),
                    "grader_version": GRADER_VERSION})
        if status in ("crash", "oom"):
            rec["returncode"] = rc
        if detail:
            rec["detail"] = detail
        emit(json.dumps(rec))
    summary = {"summary": True, "total": len(names)}
    summary.update(counts)
    summary["format_only"] = n_format_only
    summary["all_pass"] = counts["pass"] == len(names)
    summary["total_seconds"] = round(total_s, 3)
    summary["time_limit_s"] = time_limit_s
    summary["kill_factor"] = KILL_FACTOR
    summary["compile_status"] = compile_info["status"] if compile_info else None
    summary["memory_mb"] = memory_mb
    summary["grader_version"] = GRADER_VERSION
    emit(json.dumps(summary))
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Grade a command against a directory of .in/.out tests.")
    ap.add_argument("--cmd", required=True, help="command run once per test, input on stdin")
    ap.add_argument("--tests", required=True, help="directory containing <name>.in and <name>.out")
    ap.add_argument("--time-limit-s", type=float, default=DEFAULT_TIME_LIMIT_S,
                    help="per-test wall-clock limit in seconds (default %g)" % DEFAULT_TIME_LIMIT_S)
    ap.add_argument("--only", default=None, help="glob on test names, e.g. 'r1_large_*'")
    ap.add_argument("--limits-json", default=None,
                    help="JSON file: per-test limit (number or {limit_s, t_ref_s}); overrides --time-limit-s")
    ap.add_argument("--compile-cmd", default=None, help="command run once before the tests (compiled languages)")
    ap.add_argument("--compile-timeout-s", type=float, default=DEFAULT_COMPILE_TIMEOUT_S,
                    help="compile timeout in seconds (default %g)" % DEFAULT_COMPILE_TIMEOUT_S)
    ap.add_argument("--memory-mb", type=float, default=None,
                    help="RLIMIT_AS for the test command, in MiB (default: none)")
    args = ap.parse_args(argv)
    if args.time_limit_s <= 0:
        print("--time-limit-s must be positive", file=sys.stderr)
        return 2
    try:
        limits = load_limits(args.limits_json) if args.limits_json else None
        summary = grade_dir(args.cmd, args.tests, args.time_limit_s, args.only, limits=limits,
                            compile_cmd=args.compile_cmd, compile_timeout_s=args.compile_timeout_s,
                            memory_mb=args.memory_mb)
    except (ValueError, OSError, KeyError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    return 0 if summary["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
