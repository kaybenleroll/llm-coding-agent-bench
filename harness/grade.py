#!/usr/bin/env python3
"""Marking script: runs a program in the sandbox on a folder of tests and compares the output byte for byte.

    python3 -I harness/grade.py LANGUAGE --src DIR --build DIR --tests DIR --limits-json FILE --task NAME
                                [--machine-factor F] [--only GLOB] [--compile-timeout-s N]

For every `<name>.in` in --tests (with `<name>.out` beside it) the program is run with the input file on stdin and
its output is compared with the expected file. One JSON line is printed per test, then one summary line:

    {"test": "r1_small_00", "status": "pass", "seconds": 0.021, "limit_s": 10.0, "published_s": 4.0,
     "ratio": 0.002, "input_sha256": "...", "expected_sha256": "...", "grader_version": "3"}
    {"summary": true, "total": 3, "pass": 3, "wrong-answer": 0, ..., "grader_version": "3"}

The time of a test is the one the timer in the container records (harness/timing.py): the program only, not the start
of the container. The limit of a test is that of its own level (harness/limits.py). The program is stopped at twice
the limit (timing.stop_time); a podman backstop stands outside that.

Statuses: pass, wrong-answer, over-limit, timeout, crash, oom, no-result, compile-error.
  timeout     still running at the stop time; it was ended.
  over-limit  exited 0 with exactly the right bytes, but after more than the limit and before the stop time.
              Not a pass.
  crash       it did not end by itself with status 0.
  oom         exit status 137, which containers/run_sandboxed.sh returns when the container memory limit killed it.
  wrong-answer exited 0 with the wrong bytes (including too much output). A record also carries "format_only": true
              when the output is right except for formatting, see below.
  no-result   the timer left no whole record: the run could not be timed. Not a pass.
A crash or timeout is reported even if some output was produced.

format-only (a flag on a wrong-answer record, never a pass): after converting every CRLF to LF, removing spaces,
tabs and CRs at the end of each line, and removing all trailing empty lines, the output equals the expected file
normalised the same way. Leading whitespace, blank lines in the middle, and different tokens remain real differences.

Model output is never echoed except a short diff snippet (first differing line, each side cut to 40 characters) in
the "detail" field of a wrong-answer record. The program's stderr is dropped. Exit status: 0 if every test passed,
1 otherwise, 2 on usage error.

Compile phase: one run in the sandbox before the tests, with its own stop time (--compile-timeout-s, default 60). A
"compile" record is printed ({"phase": "compile", "status": "ok"|"compile-error"|"compile-timeout", "seconds",
"returncode"}). If it is not ok, every test gets status "compile-error" with seconds 0 and no test is run. Compile
time is never part of a test's seconds.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import limits as L   # noqa: E402
import timing        # noqa: E402

GRADER_VERSION = "3"
DEFAULT_COMPILE_TIMEOUT_S = 60.0
SNIPPET_CHARS = 40
STATUSES = ("pass", "wrong-answer", "over-limit", "timeout", "crash", "oom", "no-result", "compile-error")
OOM_EXIT_CODE = 137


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


def group_of(name):
    """The group of a test named r<level>_<group>_<index>."""
    parts = name.split("_")
    return parts[1] if len(parts) > 1 else "none"


def group_shares(records):
    """Per test group (r<level>_<group>_<index>), how many tests passed: {group: {"pass", "total", "share"}}.

    A group counts across levels: the large files of level 0 and of level 1 are one group. A compile error counts
    as a failure of every test of every group.
    """
    counts = {}
    for rec in records:
        entry = counts.setdefault(group_of(rec["test"]), {"pass": 0, "total": 0})
        entry["total"] += 1
        entry["pass"] += rec["status"] == "pass"
    return {g: dict(e, share=round(e["pass"] / e["total"], 6)) for g, e in sorted(counts.items())}


def run_compile(language, src, build, timeout_s, options=(), version=None):
    """Compile once in the sandbox. Returns (status, seconds, returncode)."""
    started = time.monotonic()
    done = timing.run(language, "compile", src=src, build=build, stop_s=timeout_s, options=options, version=version)
    found = timing.verdict(done, timeout_s)
    seconds = done.time_s if done.time_s is not None else time.monotonic() - started
    if found == "ok":
        return "ok", seconds, done.returncode
    return ("compile-timeout" if found == "stopped" else "compile-error"), seconds, done.returncode


def run_one(language, src, build, in_path, expected, limit_s, options=(), version=None):
    """Run the program once on one input. Returns (status, seconds, returncode, output, detail)."""
    with open(in_path, "rb") as stdin:
        done = timing.run(language, "run", src=src, build=build, stdin=stdin, stop_s=timing.stop_time(limit_s),
                          max_stdout=timing.output_cap(expected), options=options, version=version)
    found = timing.verdict(done, limit_s)
    seconds = done.time_s if done.time_s is not None else 0.0
    got = done.stdout or b""
    if found == "output-limit":
        return "wrong-answer", seconds, done.returncode, got, "output too large"
    if found == "no-result":
        return "no-result", seconds, done.returncode, got, "no timer record"
    if found == "stopped":
        return "timeout", seconds, done.returncode, got, None
    if found == "crash":
        return ("oom" if done.returncode == OOM_EXIT_CODE else "crash"), seconds, done.returncode, got, None
    if got != expected:
        return "wrong-answer", seconds, done.returncode, got, diff_detail(expected, got)
    return ("over-limit" if found == "over-limit" else "pass"), seconds, done.returncode, got, None


def grade_dir(language, src, build, tests_dir, limits, emit=print, names=None, only=None, options=(),
              compile_timeout_s=DEFAULT_COMPILE_TIMEOUT_S, version=None):
    """Mark the program in src (built into build) on the tests. limits: {test name: (limit used, published or None)}."""
    all_names = sorted(f[:-3] for f in os.listdir(tests_dir) if f.endswith(".in"))
    if names is not None:
        missing = sorted(set(names) - set(all_names))
        if missing:
            raise ValueError("missing test files: %s" % ", ".join(missing))
        all_names = sorted(names)
    if only:
        all_names = [n for n in all_names if fnmatch.fnmatch(n, only)]
    if not all_names:
        raise ValueError("no .in files found in %s" % tests_dir)
    unlimited = [n for n in all_names if n not in limits]
    if unlimited:
        raise ValueError("no limit for: %s" % ", ".join(unlimited))
    counts = dict.fromkeys(STATUSES, 0)
    n_format_only = 0
    total_s = 0.0
    c_status, c_seconds, c_rc = run_compile(language, src, build, compile_timeout_s, options, version)
    compile_ok = c_status == "ok"
    compile_info = {"phase": "compile", "status": c_status, "seconds": round(c_seconds, 3),
                    "returncode": c_rc, "timeout_s": compile_timeout_s}
    emit(json.dumps(compile_info))
    for name in all_names:
        in_path = os.path.join(tests_dir, name + ".in")
        out_path = os.path.join(tests_dir, name + ".out")
        if not os.path.exists(out_path):
            raise ValueError("missing expected file %s" % out_path)
        with open(out_path, "rb") as fh:
            expected = fh.read()
        limit_s, published = limits[name]
        detail = None
        is_fmt = False
        rc = None
        if not compile_ok:
            status, seconds = "compile-error", 0.0
        else:
            status, seconds, rc, got, detail = run_one(language, src, build, in_path, expected, limit_s, options, version)
            if status == "wrong-answer" and detail != "output too large":
                is_fmt = format_only(expected, got)
        counts[status] += 1
        n_format_only += is_fmt
        total_s += seconds
        rec = {"test": name, "status": status, "seconds": round(seconds, 3), "limit_s": limit_s,
               "published_s": published, "ratio": round(seconds / limit_s, 3), "format_only": is_fmt,
               "input_sha256": sha256_file(in_path), "expected_sha256": sha256_file(out_path),
               "grader_version": GRADER_VERSION}
        if status in ("crash", "oom"):
            rec["returncode"] = rc
        if detail:
            rec["detail"] = detail
        emit(json.dumps(rec))
    summary = {"summary": True, "total": len(all_names)}
    summary.update(counts)
    summary["format_only"] = n_format_only
    summary["all_pass"] = counts["pass"] == len(all_names)
    summary["total_seconds"] = round(total_s, 3)
    summary["compile_status"] = compile_info["status"]
    summary["grader_version"] = GRADER_VERSION
    emit(json.dumps(summary))
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mark a program in the sandbox against a folder of .in/.out tests.")
    ap.add_argument("language", choices=sorted(timing.SUFFIX))
    ap.add_argument("--src", required=True, help="folder with the source (solution.<ext>; Main.java for java)")
    ap.add_argument("--build", required=True, help="folder for the build output")
    ap.add_argument("--tests", required=True, help="folder with <name>.in and <name>.out")
    ap.add_argument("--limits-json", required=True, help="the published limits (harness/limits.py)")
    ap.add_argument("--task", required=True, help="task name in the limits file")
    ap.add_argument("--machine-factor", type=float, default=1.0, help="limit used = published x factor, at least 2 s")
    ap.add_argument("--only", default=None, help="glob on test names, e.g. 'r1_large_*'")
    ap.add_argument("--compile-timeout-s", type=float, default=DEFAULT_COMPILE_TIMEOUT_S)
    args = ap.parse_args(argv)
    if args.compile_timeout_s <= 0:
        print("--compile-timeout-s must be positive", file=sys.stderr)
        return 2
    try:
        data = L.load(args.limits_json)
        names = sorted(f[:-3] for f in os.listdir(args.tests) if f.endswith(".in"))
        names = [n for n in names if not args.only or fnmatch.fnmatch(n, args.only)]
        used = L.for_tests(data, args.task, args.language, names, args.machine_factor)
        summary = grade_dir(args.language, args.src, args.build, args.tests, used, only=args.only,
                            compile_timeout_s=args.compile_timeout_s)
    except (ValueError, OSError, KeyError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    return 0 if summary["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
