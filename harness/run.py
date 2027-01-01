#!/usr/bin/env python3
"""Single-shot run loop for the coding benchmark. Read harness/README.md first.

    python3 -I harness/run.py --run-file run.local.json [--model NAME] [--dry-run]
    python3 -I harness/run.py --base-url http://HOST:PORT/v1 --billing free --model NAME \
        --tasks recurrence,graph --languages python,go --rungs 0,1,2 --repeats 3 \
        [--archive DIR] [--gate-cmd CMD] [--max-tokens N] [--temperature T] [--cap-s 1200] [--budget-usd X] [--dry-run]
        [--tasks-file FILE] [--report-style NAME] [--stop-at 2027-01-31T18:00:00Z]
        [--start-cache DIR] [--no-start-cache]

The endpoint comes from the catalogue (endpoints.json) through a run file, or from --base-url. A key is read from a key
file, never from the command line. One model at a time, one attempt at a time, no concurrency. A request answered with
HTTP 429 or 500 to 599 is sent again, a few times (client.retry_wait; each retry is recorded). Nothing else is retried: a
request that still fails is recorded as an endpoint error, which is not a failure of the model, and an existing record
(including an error record) is skipped.

A record also holds a fingerprint of the endpoint and settings; a resume over a record made with others is refused, and
so is one over a marking made on test files that are no longer the same.

A task that asks questions (README.md, "Code questions") has no program: its reply is marked as text, and nothing is
compiled or run.

Before the first request, the starting program of a task with starting code is marked: the tests it does not pass have
to be those the task lists. With --start-cache DIR a check that passed is not made again while nothing that decides it
has changed.

An endpoint that bills per request needs a budget in USD. The cost of every request, warm-ups included, is added to the
cost already recorded under the archive; at the budget nothing more is sent. A request may overshoot it.

--stop-at TIME (UTC) starts no warm-up or attempt from that time on. One already started is finished, and every
record without a marking is still marked.

Exit codes: 0 done, 2 usage, configuration, corrupt record, fingerprint or test file mismatch or a wrong list of failing
tests, 3 gate command failed (clean abort, nothing written for that attempt), 4 warm-up failed, 5 too many consecutive
endpoint errors, 6 a request held back at the cost cap or the cost of a request not found, 8 an attempt not started
because of --stop-at (a 4, 5 or 6 is given instead). If the last request of the matrix crosses the cap, nothing is held back and the run exits 0, so 0
does not by itself mean that spend is within the cap; a later run that needs a request exits 6. With several models 2, 3
and 6 stop the run (at the cap, only the sending stops: records without a grade are still graded); 4 and 5 end that model
only, and the exit status is the stopping code, else the first of them.
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import answers as AN     # noqa: E402
import archive as A      # noqa: E402
import client as C       # noqa: E402
import config as CF      # noqa: E402
import extract as X      # noqa: E402
import grade as G        # noqa: E402
import limits as LIM     # noqa: E402
import load as LOAD      # noqa: E402
import prompt as P       # noqa: E402
import testfiles        # noqa: E402
import timing           # noqa: E402
import trusted as TR     # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = P.REPO
DEFAULT_ARCHIVE = os.path.join(REPO, "results")
DEFAULT_LIMITS = os.path.join(REPO, "tasks", "limits.json")
DEFAULT_TESTS_LIST = os.path.join(REPO, "tasks", "tests.json")
DEFAULT_TRUSTED = os.path.join(REPO, "tasks", "trusted.json")
ENDPOINT_ERROR = "endpoint-error"   # the request failed: the endpoint is at fault, not the model
WARMUP_PROMPT = "Reply with the single word OK."
WARMUP_TOKENS = 16
# for a warm-up that asks for reasoning: a provider may refuse a max_tokens not above its reasoning budget, at least 1024
WARMUP_REASONING_TOKENS = 2048
LOAD_WAIT_S = 180   # the longest a marking waits for a busy machine to settle; see load.py
LOOKUP_DELAYS = (1, 2, 4, 8, 15, 30)   # seconds between the (at most 7) cost lookups of one reply, 60 in all
STOPPED = 8         # exit status: --stop-at was reached and an attempt was not started
NOT_STARTED = "not started (--stop-at reached)"
STOP_NOTE = "time limit reached (--stop-at): not every attempt was started; run again without it, or with a later time"


def utc_clock():
    return datetime.datetime.now(datetime.timezone.utc)


def utc_now():
    return utc_clock().isoformat(timespec="milliseconds")


def utc_time(text):
    """The time given to --stop-at: ISO 8601 that says it is UTC (Z or +00:00). ValueError otherwise."""
    when = datetime.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if when.utcoffset() != datetime.timedelta(0):
        raise ValueError("not a UTC time")
    return when


def past(stop_at):
    """Whether the time of --stop-at has come: then no warm-up or attempt is started."""
    return stop_at is not None and utc_clock() >= stop_at


def file_stamp():
    """For file names. Microseconds, so that two runs in one second do not overwrite each other."""
    return datetime.datetime.now().strftime("%Y%m%dT%H%M%S.%f")


def run_gate(gate_cmd):
    """True if the gate command passes (exit 0). No gate command means no gate."""
    if not gate_cmd:
        return True
    rc = subprocess.run(shlex.split(gate_cmd), stdin=subprocess.DEVNULL).returncode
    return rc == 0


def select_test_names(tests_dir, rung, policy):
    """Test base names for a prompt rung: own = rung only; nested = rungs 0..rung."""
    names = []
    for f in sorted(os.listdir(tests_dir)):
        if not f.endswith(".in") or not f.startswith("r"):
            continue
        head = f[1:].split("_", 1)[0]
        if not head.isdigit():
            continue
        r = int(head)
        if (policy == "own" and r == rung) or (policy == "nested" and r <= rung):
            if os.path.exists(os.path.join(tests_dir, f[:-3] + ".out")):
                names.append(f[:-3])
    return names


def check_fails(cfg, tasks):
    """ValueError unless every selected task with starting code lists, for each selected language, the tests that its
    starting program fails ("fails"): tests of the task, none twice, and for each selected level that the task has at
    least one of those the level is marked on."""
    for name in cfg.tasks:
        tcfg = tasks[name]
        if tcfg.get("start") is None:
            continue
        try:
            marked = {r: set(select_test_names(tcfg["tests_dir"], r, tcfg["rung_policy"])) for r in tcfg["rungs"]}
        except OSError:
            raise ValueError("task %s: its tests folder cannot be read" % name) from None
        every = set().union(*marked.values())
        fails = tcfg["start"].get("fails")
        for language in cfg.languages:
            listed = fails.get(language) if isinstance(fails, dict) else None
            where = "task %s: the list of failing tests (start, fails) for %s" % (name, language)
            if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
                raise ValueError("%s is missing or is not a list of test names" % where)
            if len(set(listed)) != len(listed):
                raise ValueError("%s names a test twice" % where)
            unknown = sorted(set(listed) - every)
            if unknown:
                raise ValueError("%s names what is not a test of the task: %s" % (where, ", ".join(unknown[:5])))
            for rung in cfg.rungs:
                if rung in marked and not marked[rung].intersection(listed):
                    raise ValueError("%s has no test that level %d is marked on" % (where, rung))


def check_expected(tasks, names):
    """ValueError unless the expected answers of every selected task that asks questions can be read."""
    for name in names:
        if P.is_questions(tasks[name]):
            try:
                AN.load_expected(tasks[name]["tests_dir"])
            except ValueError as exc:
                raise ValueError("task %s: %s" % (name, exc)) from None


def passed(grade):
    """Whether a "graded" grade is a pass: every test of a program; for questions, what answers.mark says."""
    return grade["passed"] if grade.get("kind") == "questions" else grade["all_pass"]


def start_grade(tcfg, language, rung, code, tests):
    """The "start" block of the grade of a task with starting code: the tests of the level and how many passed, those
    of them that the starting program fails and how many of these pass now, and whether `code` is the starting program,
    trailing white space aside. `tests` are the grade's; an answer with no program has none, and `code` None."""
    names = select_test_names(tcfg["tests_dir"], rung, tcfg["rung_policy"])
    passed = {t["test"] for t in tests if t["status"] == "pass"}
    listed = set(tcfg["start"]["fails"][language])
    fails = [n for n in names if n in listed]
    return {"tests": len(names), "passed": len(passed), "fails": fails, "fixed": len(passed.intersection(fails)),
            "unchanged": code is not None and code.rstrip() == P.start_file(tcfg, language).decode("utf-8").rstrip()}


def harness_hashes():
    """{file name: sha256} of the harness code (harness/*.py): a change to any of it may change what a marking says."""
    return {n: G.sha256_file(os.path.join(HERE, n)) for n in sorted(os.listdir(HERE)) if n.endswith(".py")}


def start_key(cfg, name, tcfg, language, rungs, code, versions):
    """Everything that decides whether a starting program passes its check, for --start-cache: nothing that varies
    between two runs of the same inputs, such as the time or the load. None if that cannot be told (the limits or a test
    file cannot be read, or the WSL version is unknown): the program is then marked, and nothing is kept."""
    if versions["wsl_version"] == "unknown":
        return None
    try:
        limits = LIM.load(cfg.limits_json)
        levels = []
        for rung in rungs:
            names = select_test_names(tcfg["tests_dir"], rung, tcfg["rung_policy"])
            used = LIM.for_tests(limits, name, language, names, cfg.machine_factor)
            levels.append({n: [G.sha256_file(os.path.join(tcfg["tests_dir"], n + suffix)) for suffix in (".in", ".out")]
                           + [used[n][0]] for n in names})
        code_of_harness = harness_hashes()
    except (OSError, ValueError):               # LimitsError is a ValueError
        return None
    return {"language": language, "program_sha256": P.sha256_text(code), "tests": levels,
            "fails": sorted(tcfg["start"]["fails"][language]), "machine_factor": cfg.machine_factor,
            "sandbox_mem_mb": cfg.sandbox_mem_mb, "sandbox_cpus": cfg.sandbox_cpus,
            "compile_timeout_s": cfg.compile_timeout_s, "container_version": versions["container_version"],
            **{k: versions[k] for k in HOST_FIELDS}, "harness": code_of_harness}


def start_cache_entry(cfg, key):
    """The file that says the check of this key passed; None without a cache or a key."""
    if cfg.no_start_cache or not cfg.start_cache or key is None:
        return None
    return os.path.join(cfg.start_cache, hashlib.sha256(A.canonical(key)).hexdigest() + ".json")


def cached_pass(path, key):
    """Whether the entry is there, whole and of this key."""
    try:
        return path is not None and A.load_verified(path)["key"] == key
    except (OSError, ValueError, LookupError, TypeError, AttributeError):       # missing or not an entry: mark again
        return False


def keep_pass(path, key):
    try:
        A.write_record(path, {"kind": "start-check-pass", "key": key})
    except OSError as exc:                      # the check passed all the same
        print("warning: the starting-program cache cannot be written: %s" % exc, file=sys.stderr)


def check_start_programs(cfg, tasks, versions):
    """ValueError unless, for every selected task with starting code and every selected language, the starting program
    fails exactly the tests of the selected levels that the task lists ("fails"). Marks each program; check_fails has
    to have passed. The gate command is asked first; returns False if it refuses, and nothing has been run.

    With --start-cache a check that passed before, on the same start_key, is neither made again nor asked about."""
    wrong = []
    for name in cfg.tasks:
        tcfg = tasks[name]
        rungs = [r for r in cfg.rungs if r in tcfg["rungs"]]
        if tcfg.get("start") is None or not rungs:
            continue
        if tcfg["rung_policy"] == "nested":     # the highest level holds the tests of those below it
            rungs = [max(rungs)]
        for language in cfg.languages:
            code = P.start_file(tcfg, language).decode("utf-8")
            where = "task %s, %s" % (name, language)
            key = start_key(cfg, name, tcfg, language, rungs, code, versions)
            entry = start_cache_entry(cfg, key)
            if cached_pass(entry, key):
                try:        # the key hashes the containers' files; the image built from them may be gone
                    timing.require_image(language, versions["container_version"])
                except (OSError, timing.MeasureError) as exc:
                    raise ValueError("%s: the starting program cannot be marked: %s" % (where, exc))
                print("%s: starting program: cached pass" % where, flush=True)
                continue
            if not run_gate(cfg.gate_cmd):
                return False
            print("%s: marking the starting program" % where, flush=True)
            passing, failing = set(), {}
            for rung in rungs:
                with tempfile.TemporaryDirectory(prefix="start-", ignore_cleanup_errors=True) as work:
                    grade = grade_attempt(cfg, name, tcfg, language, rung, code, work)
                if grade["status"] != "graded":
                    raise ValueError("%s: the starting program cannot be marked: %s" % (where, grade.get("reason")))
                for t in grade["tests"]:
                    if t["status"] == "pass":
                        passing.add(t["test"])
                    else:
                        failing[t["test"]] = t["status"]
            listed = set(tcfg["start"]["fails"][language])
            parts = []
            if listed & passing:
                parts.append("listed but passed: " + some_names(listed & passing))
            if set(failing) - listed:
                parts.append("not listed but not passed: "
                             + some_names(set(failing) - listed, lambda n: "%s (%s)" % (n, failing[n])))
            if parts:
                wrong.append("%s: %s" % (where, "; ".join(parts)))
            elif entry is not None:         # only a pass is kept
                keep_pass(entry, key)
    if wrong:
        raise ValueError("the list of failing tests (start, fails) is not what the starting program does. "
                         + ". ".join(wrong))
    return True


def timed_start_checks(cfg, tasks, versions):
    """check_start_programs, then one line with the seconds it took, however it ended."""
    began = time.monotonic()
    try:
        return check_start_programs(cfg, tasks, versions)
    finally:
        print("start checks: %.1f s" % (time.monotonic() - began), flush=True)


def some_names(names, show=str, limit=10):
    """The first `limit` of the names, in order, and how many more there are."""
    names = sorted(names)
    more = ["and %d more" % (len(names) - limit)] if len(names) > limit else []
    return ", ".join([show(n) for n in names[:limit]] + more)


def grade_attempt(cfg, task, task_cfg, language, rung, code, work_dir):
    """Write the code, compile and run it in the sandbox under grade.py. Returns the grade dict.

    On a busy machine it first waits for the load to fall, so that the benchmark's own builds are not counted; it marks
    whatever the load is then, and the grade holds that load and the wait."""
    L = P.load_languages()[language]
    src, build = (os.path.join(work_dir, d) for d in ("src", "build"))
    for d in (src, build):
        os.makedirs(d, exist_ok=True)
    with open(os.path.join(src, L["entry_file"]), "w", encoding="utf-8", newline="") as fh:
        fh.write(code)
    names = select_test_names(task_cfg["tests_dir"], rung, task_cfg["rung_policy"])
    if not names:
        return {"status": "grade-error", "reason": "no test files for rung %d in %s" % (rung, task_cfg["tests_dir"])}
    try:
        used = LIM.for_tests(LIM.load(cfg.limits_json), task, language, names, cfg.machine_factor)
    except (OSError, ValueError) as exc:         # LimitsError is a ValueError
        return {"status": "grade-error", "reason": "limits: %s" % exc}
    options = []
    if cfg.sandbox_mem_mb:
        options += ["--mem-mb", str(cfg.sandbox_mem_mb)]
    if cfg.sandbox_cpus:
        options += ["--cpus", str(cfg.sandbox_cpus)]
    load_1m, load_wait_s = LOAD.settle(LOAD_WAIT_S)     # before t0: the wait is not marking time
    if load_1m > LOAD.LIMIT:
        print("warning: marking with a 1-minute load of %.2f, above %.1f: programs may run more slowly"
              % (load_1m, LOAD.LIMIT), flush=True)
    lines = []
    t0 = time.monotonic()
    started = utc_now()
    try:
        summary = G.grade_dir(language, src, build, task_cfg["tests_dir"], used, emit=lines.append, names=names,
                              options=options, compile_timeout_s=cfg.compile_timeout_s)
    except (OSError, ValueError, timing.MeasureError) as exc:
        return {"status": "grade-error", "reason": str(exc)[:500]}
    tests_out, compile_rec = [], None
    for line in lines:
        o = json.loads(line)
        if o.get("summary"):
            continue
        if o.get("phase") == "compile":
            compile_rec = o
        else:
            tests_out.append(o)
    return {"status": "graded", "all_pass": bool(summary.get("all_pass")), "summary": summary, "compile": compile_rec,
            "group_shares": G.group_shares(tests_out), "tests": tests_out, "test_files": names, "rung_policy": task_cfg["rung_policy"],
            "limits_json": os.path.basename(cfg.limits_json), "machine_factor": cfg.machine_factor,
            "started_utc": started, "grade_wall_s": round(time.monotonic() - t0, 3), "load_1m": load_1m,
            "load_wait_s": load_wait_s}


def not_graded(reason):
    return {"status": "not-graded", "reason": reason}


def write_grade(rec_path, record, grade):
    grade = dict(grade, attempt_record_sha256=record[A.CHECKSUM_FIELD], harness_version=A.HARNESS_VERSION,
                 attempt_id=record["attempt_id"])
    A.write_record(A.grade_path(rec_path), grade)
    return grade


CONTAINER_FIELDS = ("limits_sha256", "container_version", "machine_factor")    # of marking that runs a program
HOST_FIELDS = ("kernel", "wsl_version")   # a change in either can change the machine's speed, so the machine factor


def host_versions():
    """The kernel release and the WSL version (None outside WSL, "unknown" if it cannot be read). The host name is
    never read."""
    kernel = os.uname().release
    wsl_version = None
    if "microsoft" in kernel.lower():
        wsl_version = "unknown"
        try:
            done = subprocess.run(["wslinfo", "--version"], capture_output=True, timeout=5)
            said = done.stdout.decode("utf-8", "replace").strip()
            if done.returncode == 0 and re.fullmatch(r"\d+(\.\d+){1,3}", said, re.ASCII):
                wsl_version = said
        except (OSError, subprocess.SubprocessError):
            pass
    return {"kernel": kernel, "wsl_version": wsl_version}


def host_cause(differing, old, versions):
    """Why one record's host fields differ: "unreadable" if the kernel matches and the WSL version is "unknown" now,
    else "changed" (a stored "unknown" included: running again cannot change a record); None if they do not differ."""
    host = differing.intersection(HOST_FIELDS)
    if not host:
        return None
    unreadable = host == {"wsl_version"} and versions["wsl_version"] == "unknown"
    return "unreadable" if unreadable else "changed"


def machine_note(causes, names):
    """What a refusal adds, given the host_cause of each record that differs in the machine's settings and the names of
    all the differing fields. Running again can only help if the WSL version is the only one."""
    if not causes:
        return ""
    if causes == {"unreadable"}:
        if names != {"wsl_version"}:
            return ""
        return "; the WSL version could not be read, so running it again may succeed"
    return "; the machine has changed: run harness/tools/time_machine again and use another --archive"


def run_versions(cfg):
    """What every record of this run says about the versions used: the limits fingerprint (None if there is no
    limits file, which only matters when grading), the container version, the machine factor and the host's."""
    try:
        limits_sha256 = LIM.fingerprint(cfg.limits_json)
    except (OSError, ValueError):
        limits_sha256 = None
    return {"limits_sha256": limits_sha256, "container_version": timing.container_version(),
            "machine_factor": cfg.machine_factor, **host_versions()}


def fingerprint(cfg, model, seed, prompt_sha256, test_version, versions, body):
    """What has to be the same for two records to stand side by side. A resume compares it (preflight)."""
    named = ("model", "messages", "stream", "max_tokens", "temperature", "seed", "provider")
    pin = body.get("provider")
    return {"url": cfg.base_url.rstrip("/"), "provider": pin["only"][0] if pin else None, "model": model,
            "max_tokens": body["max_tokens"], "temperature": body.get("temperature"), "seed": seed,
            "extra_body": {k: v for k, v in body.items() if k not in named}, "cap_s": float(cfg.cap_s),
            "prompt_sha256": prompt_sha256, "test_version": test_version, "limits_sha256": versions["limits_sha256"],
            "container_version": versions["container_version"], "machine_factor": versions["machine_factor"],
            **{k: versions[k] for k in HOST_FIELDS}}


def attempt_request(cfg, tcfg, model, language, rung, repeat, versions):
    """(prompt, seed, body, fingerprint) of one attempt, for the request and for the resume check alike.

    Without a task (tcfg None) there is no prompt (None) and no test version; the rest is as it would be sent.
    """
    seed = cfg.seed_base + repeat
    if P.is_questions(tcfg):        # nothing runs, so neither the limits nor the containers are part of the result
        versions = dict(versions, **dict.fromkeys(CONTAINER_FIELDS))
    pr = P.build_prompt(tcfg, rung, language) if tcfg else None
    body = C.build_body(model, pr["prompt"] if pr else "", cfg.model_max_tokens[model], seed, cfg.temperature,
                        provider=cfg.pins.get(model), reasoning=cfg.reasoning.get(model))
    fp = fingerprint(cfg, model, seed, pr and pr["prompt_sha256"], tcfg and tcfg.get("tests_version"), versions, body)
    return pr, seed, body, fp


def stored_records(folder):
    """The paths of all attempt records under a model's folder (folder/task/language/r<rung>_rep<repeat>.json)."""
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        if os.path.relpath(root, folder).count(os.sep) == 1:
            for name in sorted(files):
                if re.fullmatch(r"r\d+_rep\d+\.json", name):
                    yield os.path.join(root, name)


def changed_tests(cfg, tcfg, rec_path, rec, hashes):
    """The names of the tests that are not now what they were when the record at rec_path was marked: gone, new, or
    with another input or expected output. Nothing to compare (no marking, one with no tests, the marking of another
    record, a task that has left the tasks file, an unselected task whose tests are not on this machine) gives none.
    `hashes` caches the hashes of files. ValueError, KeyError or TypeError if the marking is corrupt."""
    grade_path = A.grade_path(rec_path)
    if cfg.no_grade or tcfg is None or not os.path.exists(grade_path):
        return set()
    grade = A.load_verified(grade_path)
    if grade.get("attempt_record_sha256") != rec[A.CHECKSUM_FIELD] or grade["status"] != "graded":
        return set()
    folder = tcfg["tests_dir"]
    if not os.path.isdir(folder) and rec["task"] not in cfg.tasks:
        return set()
    if grade.get("kind") == "questions":
        path = os.path.join(folder, AN.EXPECTED_NAME)
        same = os.path.isfile(path) and G.sha256_file(path) == grade["expected_sha256"]
        return set() if same else {AN.EXPECTED_NAME}
    marked = {t["test"]: (t.get("input_sha256"), t.get("expected_sha256")) for t in grade["tests"]}
    names = set(select_test_names(folder, rec["rung"], tcfg["rung_policy"])) if os.path.isdir(folder) else set()
    changed = names.symmetric_difference(marked)
    for name in names.intersection(marked):
        now = []
        for suffix in (".in", ".out"):
            path = os.path.join(folder, name + suffix)
            if path not in hashes:
                hashes[path] = G.sha256_file(path)
            now.append(hashes[path])
        if tuple(now) != marked[name]:
            changed.add(name)
    return changed


def tests_note(stale):
    """What a resume over markings on other test files is told. stale: [(task, names of the changed tests)]."""
    return ("resume: %d markings were made on other test files (task %s; tests %s); move those .grade.json files aside "
            "to mark the stored programs again, or use another --archive"
            % (len(stale), some_names({task for task, _ in stale}),
               some_names(set().union(*(names for _, names in stale)))))


def preflight(cfg, models, tasks, versions):
    """False, after saying why, if a record of these models is corrupt, has no fingerprint or was made with other
    settings, or a marking was made on other test files. Every record in a model's folder counts, not only those of this
    run's matrix, so that one folder never mixes results. Nothing is written or sent. The message names fields and tests,
    never a URL or a key.
    """
    missing = different = 0
    names, factors, causes = set(), set(), set()
    stale, hashes = [], {}
    for model in models:
        for path in stored_records(os.path.join(cfg.archive, A.slug(model))):
            try:
                rec = A.load_verified(path)
            except ValueError:
                print("ABORT: corrupt record %s (it is never overwritten; move it aside)" % path, file=sys.stderr)
                return False
            old = rec.get("fingerprint")
            if old is None:
                missing += 1
                continue
            tcfg = P.recorded_start(tasks.get(rec["task"]), rec["task"], cfg.tasks, rec)
            where = (model, rec["language"], rec["rung"], rec["repeat"], versions)
            try:
                new = attempt_request(cfg, tcfg, *where)[3]
            except (OSError, ValueError, KeyError):         # the prompt can no longer be built, so it is not the same
                new = attempt_request(cfg, None, *where)[3]
                new["test_version"] = tcfg.get("tests_version")
            if tcfg is None:                                # the task has left the tasks file: nothing to compare these with
                del new["prompt_sha256"], new["test_version"]
                if rec.get("task_kind") == P.QUESTIONS:
                    for name in CONTAINER_FIELDS:
                        del new[name]
            differing = {k for k in new if k not in old or old[k] != new[k]}
            if differing:
                different += 1
                names |= differing
                if "machine_factor" in differing:
                    factors.add(str(old.get("machine_factor")))
                causes |= {host_cause(differing, old, versions)} - {None}
                continue                    # the test version says enough about the tests of such a record
            try:
                changed = changed_tests(cfg, tasks.get(rec["task"]), path, rec, hashes)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                print("ABORT: corrupt marking %s, or its test files cannot be read (move it aside)"
                      % A.grade_path(path), file=sys.stderr)
                return False
            if changed:
                stale.append((rec["task"], changed))
    if missing:
        print("resume: %d records without a fingerprint; move them aside" % missing, file=sys.stderr)
    if different:
        note = ("; machine_factor recorded %s, now %s" % (", ".join(sorted(factors)), versions["machine_factor"])
                if factors else "")
        print("resume: %d records were made with other settings (differing: %s%s); use another --archive or move them aside%s"
              % (different, ", ".join(sorted(names)), note, machine_note(causes, names)), file=sys.stderr)
    if stale:
        print(tests_note(stale), file=sys.stderr)
    return not (missing or different or stale)


def extra_headers(cfg):
    """OpenRouter says which provider served a reply only when asked."""
    return {"X-OpenRouter-Metadata": "enabled"} if cfg.kind == "openrouter" else {}


def looked_up_cost(cfg, gen_id):
    """(what lookup_generation found or None, lookups made) for one OpenRouter reply id. It may not be there at once."""
    for n, delay in enumerate((0,) + LOOKUP_DELAYS, 1):
        time.sleep(delay)
        found = C.lookup_generation(cfg.base_url, gen_id, cfg.api_key)
        if found is not None:
            return found, n
    return None, n


def request_cost(cfg, res):
    """{"usd", "source", "lookups"} of one request. usd None means unknown: it is never taken as 0.

    A lookup that found the cost is kept in res["generation"], for the fields of the record the reply left empty.
    """
    def cost(usd, source, lookups=0):
        return {"usd": usd, "source": source, "lookups": lookups}

    if cfg.billing != "per-request":
        return cost(None, "not-counted")
    if not res["sent"]:
        return cost(0.0, "not-sent")
    usage = res["usage"]
    if isinstance(usage, dict) and C.is_cost(usage.get("cost")):
        return cost(float(usage["cost"]), "usage")
    # refused before generation, so there is no id to look up. No status at all is not this case.
    if type(res["http_status"]) is int and res["http_status"] != 200:
        return cost(0.0, "rejected")
    lookups = 0
    if cfg.kind == "openrouter" and res["id"]:
        found, lookups = looked_up_cost(cfg, res["id"])
        if found is not None:
            res["generation"] = found
            if found["redactions"]:
                res["redactions"] = res.get("redactions", 0) + found["redactions"]
            return cost(found["usd"], "generation", lookups)
    return cost(None, "unknown", lookups)


def summed_cost(costs):
    """The cost of one request from those of its tries: their sum, unknown if any of them is. Where cost is not counted
    each says so, and the last is taken."""
    last = costs[-1]
    if len(costs) == 1 or last["source"] == "not-counted":
        return last
    lookups = sum(c["lookups"] for c in costs)
    if any(c["usd"] is None for c in costs):
        return {"usd": None, "source": "unknown", "lookups": lookups}
    return {"usd": math.fsum(c["usd"] for c in costs), "source": last["source"], "lookups": lookups}


def send_retried(cfg, body, cap_s, money=None):
    """client.stream_chat, sent again as client.retry_wait says and never once `money` may send no more.

    Returns (the result of the last try, the cost of all tries, [{"status", "wait_s"}] of the retries). The result's
    wall_s is the last try's own: earlier tries and waits are not in it.
    """
    retries, costs, spent, redactions = [], [], 0.0, 0
    while True:
        res = C.stream_chat(cfg.base_url, body, cap_s, cfg.api_key, extra_headers=extra_headers(cfg))
        costs.append(request_cost(cfg, res))
        spent += res["wall_s"]
        wait = C.retry_wait(res["http_status"], len(retries), spent, res["retry_after"])
        if wait is None or (money is not None and not money.may_send()):
            break
        time.sleep(wait)
        spent += wait
        retries.append({"status": res["http_status"], "wait_s": wait})
        redactions += res.get("redactions", 0)
    if redactions:
        res["redactions"] = res.get("redactions", 0) + redactions
    return res, summed_cost(costs), retries


def served_provider(router):
    """The name of the provider openrouter_metadata marks as selected, or None."""
    try:
        for endpoint in router["endpoints"]["available"]:
            if endpoint.get("selected") is True:
                name = endpoint.get("provider")
                return name if isinstance(name, str) else None
    except (AttributeError, KeyError, TypeError):
        pass
    return None


def provider_record(cfg, model, res):
    served = served_provider(res["router"])
    if served is None and "generation" in res:
        served = res["generation"]["served"]
    return {"pinned": cfg.pins.get(model), "served": served,
            "response_model": res["response_model"], "response_id": res["id"]}


def token_record(res):
    """{"prompt", "completion", "reasoning", "source"}. Only a reply with no count at all takes those of the lookup,
    all three together. thinking.reasoning_tokens stays what the reply said, so it can be None when tokens.reasoning is not.
    """
    pt, ct, rt, source = C.token_counts(res)
    found = res.get("generation")
    if found and pt is ct is rt is None and any(v is not None for v in found["tokens"].values()):
        return dict(found["tokens"], source="generation")
    return {"prompt": pt, "completion": ct, "reasoning": rt, "source": source}


class Money:
    """The one cost total of an invocation, against the cap of an endpoint that bills per request."""

    def __init__(self, cfg):
        self.counts = cfg.billing == "per-request"
        self.cap = cfg.budget_usd
        self.costs = []
        self.refused = False        # a request was not sent because of the cap
        self.unknown = None         # the record of a request whose cost was not found

    def spent(self):
        return math.fsum(self.costs)

    def may_send(self):
        if self.counts and self.spent() >= self.cap:
            self.refused = True
            return False
        return True

    def add(self, cost, path):
        if not self.counts:
            return
        if cost["usd"] is None:
            self.unknown = path
        else:
            self.costs.append(cost["usd"])


def unknown_cost(path):
    print("cost unknown for %s: check the cost on the provider's account, then remove the record and its .grade.json; "
          "that spend then drops out of the cap, and the key's credit limit is the backstop" % path, file=sys.stderr)


def recorded_costs(cfg, models):
    """(known costs, [(path, record)] of unknown cost) of the per-request warm-up and attempt records of these models.

    A record that cannot be read or verified is (path, None): its cost is unknown too.
    """
    known, unknown = [], []
    for model in models:
        folder = os.path.join(cfg.archive, A.slug(model))
        warmups = sorted(n for n in os.listdir(folder) if n.startswith("warmup-") and n.endswith(".json")) \
            if os.path.isdir(folder) else []
        for path in [os.path.join(folder, n) for n in warmups] + list(stored_records(folder)):
            try:
                rec = A.load_verified(path)
                billing = rec.get("billing")
            except (OSError, ValueError, AttributeError):
                unknown.append((path, None))
                continue
            if billing != "per-request":
                continue
            cost = rec.get("cost")
            usd = cost.get("usd") if isinstance(cost, dict) else None
            if C.is_cost(usd):
                known.append(usd)
            else:
                unknown.append((path, rec))
    return known, unknown


def add_recorded_costs(cfg, money):
    """Count what is already recorded, before the first request. Returns 0, or the exit code that stops the run.

    A record of unknown cost is looked up again by its reply id; the record itself is not changed.
    """
    known, unknown = recorded_costs(cfg, cfg.models)
    money.costs.extend(known)
    for path, rec in unknown:
        if rec is None:
            print("ABORT: corrupt record %s (it is never overwritten; move it aside)" % path, file=sys.stderr)
            return 2
        provider = rec.get("provider")
        gen_id = provider.get("response_id") if isinstance(provider, dict) else None
        found = looked_up_cost(cfg, gen_id)[0] if cfg.kind == "openrouter" and gen_id else None
        if found is None:
            unknown_cost(path)
            return 6
        money.costs.append(found["usd"])
    return 0


def build_record(cfg, tcfg, model, task, language, rung, repeat, versions, trusted_table, money=None):
    """Make the request for one attempt and assemble the (unsealed) record.

    "versions" is the record of the run: the version of the tests, the limits fingerprint, the container version and
    the machine factor. The prompt fingerprint is prompt_sha256 (with the hashes of the template, the languages file
    and the task text).
    """
    pr, seed, body, fp = attempt_request(cfg, tcfg, model, language, rung, repeat, versions)
    started = utc_now()
    res, cost, retries = send_retried(cfg, body, cfg.cap_s, money)
    finished = utc_now()
    asks = P.is_questions(tcfg)
    if res["error"]:
        ex = {"rule_version": X.EXTRACT_VERSION, "status": "no-code", "branch": ENDPOINT_ERROR, "code": None}
    elif asks:                              # the reply itself is marked: nothing is taken out of it
        ex = {"rule_version": X.EXTRACT_VERSION, "status": "not-extracted", "branch": P.QUESTIONS, "code": None}
    else:
        ex = X.extract(res["content"], language)
    tokens = token_record(res)
    settings = {k: v for k, v in body.items() if k != "messages"}
    settings.update({"endpoint": cfg.base_url.rstrip("/") + "/chat/completions", "cap_s": cfg.cap_s,
                     "temperature_sent": body.get("temperature"),
                     "temperature_note": "server preset default" if cfg.temperature is None else "override",
                     "thinking_control_sent": "reasoning" in body, "extra_headers": extra_headers(cfg)})
    outcome = ENDPOINT_ERROR if res["error"] else ("capped" if res["capped"] else "ok")
    record = {
        "kind": "attempt", "record_schema": A.RECORD_SCHEMA, "harness_version": A.HARNESS_VERSION,
        "attempt_id": A.attempt_id(model, task, language, rung, repeat),
        "model": model, "task": task, "language": language, "rung": rung, "repeat": repeat, "seed": seed,
        "trusted": TR.flag(trusted_table, task, rung, language, TR.YES if asks else TR.NO),
        "prompt": pr["prompt"], "prompt_sha256": pr["prompt_sha256"], "template": pr["template"],
        "template_sha256": pr["template_sha256"], "languages_sha256": pr["languages_sha256"],
        "spec_sha256": pr["spec_sha256"],
        "settings": settings,
        "versions": dict(versions, test_version=tcfg.get("tests_version"),
                         **(dict.fromkeys(CONTAINER_FIELDS) if asks else {})),
        "fingerprint": fp,
        "outcome": outcome, "capped": res["capped"], "finish_reason": res["finish_reason"],
        "error": ({"message": res["error"], "http_status": res["http_status"]} if res["error"] else None),
        "raw_answer": res["content"], "reasoning_text": res["reasoning"],
        "thinking": {"reasoning_content_seen": bool(res["reasoning"]), "reasoning_chars": len(res["reasoning"]),
                     "reasoning_tokens": C.token_counts(res)[2], "control_sent": "reasoning" in body},
        "extraction": ex, "code": ex.get("code"),
        "tokens": tokens,
        "ttft_s": res["ttft_s"], "ttft_content_s": res["ttft_content_s"], "wall_s": res["wall_s"],
        "timings": res["timings"], "speed": C.speed_summary(res["timings"]), "usage": res["usage"],
        "billing": cfg.billing, "cost": cost, "provider": provider_record(cfg, model, res),
        "started_utc": started, "finished_utc": finished,
    }
    if "start" in pr:                       # tasks with starting code only
        record["start"] = pr["start"]
    if asks:
        record.update(task_kind=P.QUESTIONS, code_files=pr["code_files"], forbidden_tool_calls=res["tool_calls"])
    if retries:
        record["retries"] = retries
    if "redactions" in res:                 # the server sent the key back, even if what held it was not kept
        record["redactions"] = res["redactions"]
    return record


def warn_unreasoned(cfg, model, what, served, tokens, text=""):
    """A line in the run's output if reasoning was asked of this model and `what` shows none (client.reasoning_missing).
    The attempt stands: it is what the setting produced."""
    asked = cfg.reasoning.get(model)
    if C.reasoning_missing(asked, served, tokens, text):
        print("warning: reasoning asked (effort %s) and none seen: %s" % (asked["effort"], what), flush=True)


def warmup(cfg, model, seed, money=None):
    """Send the warm-up and save its record. Returns (ok, record path, cost)."""
    asked = cfg.reasoning.get(model)
    reasons = asked is not None and asked["effort"] != "none"
    max_tokens = min(WARMUP_REASONING_TOKENS, cfg.model_max_tokens[model]) if reasons else WARMUP_TOKENS
    body = C.build_body(model, WARMUP_PROMPT, max_tokens, seed, cfg.temperature, provider=cfg.pins.get(model),
                        reasoning=asked)
    res, cost, retries = send_retried(cfg, body, min(cfg.cap_s, 300), money)
    rec = {"kind": "warmup", "harness_version": A.HARNESS_VERSION, "model": model, "started_utc": utc_now(),
           "scored": False, "error": res["error"], "capped": res["capped"], "wall_s": res["wall_s"],
           "ttft_s": res["ttft_s"], "answer_head": res["content"][:80], "timings": res["timings"],
           "usage": res["usage"], "billing": cfg.billing, "cost": cost, "provider": provider_record(cfg, model, res)}
    if retries:
        rec["retries"] = retries
    if "redactions" in res:
        rec["redactions"] = res["redactions"]
    rec = A.seal(rec)
    path = os.path.join(cfg.archive, A.slug(model), "warmup-%s.json" % file_stamp())
    A.write_json_atomic(path, rec)
    warn_unreasoned(cfg, model, "warm-up of %s" % model, res["error"] is None and C.got_reply(res),
                    token_record(res)["reasoning"], res["reasoning"])
    return res["error"] is None, path, cost


def matrix(cfg, tasks):
    for task in cfg.tasks:
        for language in cfg.languages:
            for rung in cfg.rungs:
                if rung not in tasks[task]["rungs"]:
                    continue
                for repeat in range(1, cfg.repeats + 1):
                    yield task, language, rung, repeat


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    """argparse echoes what was typed in several messages, and that may be a key. Only fixed text is printed."""

    def error(self, message):
        m = re.match(r"argument (\S+?):? ", message)
        named = m.group(1) if m and m.group(1) in self._option_string_actions else None
        raise UsageError("bad value for %s" % named if named else "unknown option or bad argument (see --help)")


def parse_args(argv):
    """The options as typed. One that a run file may also hold is None until config.resolve fills it."""
    if any(a == "--api-key" or a.startswith("--api-key=") for a in argv):
        raise UsageError("--api-key was removed; put the key in a key file (see harness/README.md)")
    ap = Parser(prog="run.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    ap.add_argument("--run-file", default=None, help="endpoint, models and run size; the name must end .local.json")
    ap.add_argument("--base-url", default=None, help="OpenAI-compatible base, e.g. http://127.0.0.1:PORT/v1; no key is sent")
    ap.add_argument("--billing", default=None, choices=CF.BILLING, help="how --base-url is billed; required with it")
    ap.add_argument("--model", default=None, help="replaces the run file's model list")
    ap.add_argument("--tasks", default=None, help="default recurrence,aggregation,orderbook,graph")
    ap.add_argument("--languages", default=None, help="default python,go,rust,typescript,cpp,java")
    ap.add_argument("--rungs", default=None, help="default 0,1,2")
    ap.add_argument("--repeats", type=int, default=None, help="default 3")
    ap.add_argument("--seed-base", type=int, default=None, help="seed sent = seed-base + repeat (default 1000)")
    ap.add_argument("--archive", default=DEFAULT_ARCHIVE,
                    help="archive root (default results/ in the repository)")
    ap.add_argument("--tasks-file", default=P.TASKS_PATH)
    ap.add_argument("--report-style", default=None,
                    help="for tasks with starting code: which of their requests to send; one --archive per style")
    ap.add_argument("--max-tokens", type=int, default=None, help="default 32768")
    ap.add_argument("--temperature", type=float, default=None, help="default: not sent (server preset)")
    ap.add_argument("--cap-s", type=float, default=None, help="wall-clock cap per attempt, seconds (default 1200)")
    ap.add_argument("--budget-usd", type=float, default=None,
                    help="cost cap in USD, required when the endpoint bills per request")
    ap.add_argument("--stop-at", type=utc_time, default=None, metavar="TIME",
                    help="UTC time, as 2027-01-31T18:00:00Z, from which no warm-up or attempt is started (exit 8)")
    ap.add_argument("--start-cache", default=None, metavar="DIR",
                    help="folder that keeps the starting-program checks that passed, so that they are not made again")
    ap.add_argument("--no-start-cache", action="store_true", help="mark every starting program, whatever --start-cache holds")
    ap.add_argument("--no-warmup", action="store_true")
    ap.add_argument("--gate-cmd", default=None, help="run before each attempt (and the warm-up); non-zero exit aborts the run")
    ap.add_argument("--no-grade", action="store_true")
    ap.add_argument("--sandbox-mem-mb", type=int, default=None)
    ap.add_argument("--sandbox-cpus", type=float, default=None)
    ap.add_argument("--limits-json", default=DEFAULT_LIMITS, help="the published limits: task, level, language (harness/limits.py)")
    ap.add_argument("--machine-factor", type=float, default=1.0,
                    help="this machine's timing program result / the published one (harness/tools/time_machine); "
                         "limit used = published limit x factor, at least 2 s; saved with every grade")
    ap.add_argument("--tests-list", default=None,
                    help="file list of the test files, checked before the first attempt (default with the shipped task registry: "
                         "tasks/tests.json; none with another --tasks-file); download them with harness/tools/fetch_tests")
    ap.add_argument("--trusted-json", default=DEFAULT_TRUSTED, help="the trusted table: task, level, language (harness/trusted.py)")
    ap.add_argument("--compile-timeout-s", type=float, default=120.0)
    ap.add_argument("--max-consecutive-errors", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true",
                    help="print the matrix, prompt hashes, archive state and run size; no network, no gate")
    cfg = ap.parse_args(argv)
    try:
        for name, item in (("tasks", str), ("languages", str), ("rungs", int)):
            value = getattr(cfg, name)
            if value is not None:
                setattr(cfg, name, [item(t) for t in value.split(",") if t])
    except ValueError:
        raise UsageError("bad value for --rungs") from None
    if cfg.tests_list is None and os.path.abspath(cfg.tasks_file) == P.TASKS_PATH:
        cfg.tests_list = DEFAULT_TESTS_LIST
    return cfg


def configure(cfg):
    """Endpoint, models, settings and key, all checked before any write or request (a dry run too)."""
    if cfg.run_file is not None and not cfg.run_file.endswith(".local.json"):
        raise CF.ConfigError("the run file name must end .local.json")
    run_file = CF.load_run_file(cfg.run_file) if cfg.run_file is not None else None
    CF.resolve(cfg, run_file, CF.load_catalogue())
    cfg.api_key = CF.read_key(cfg.key_name) if cfg.key_name else None


def main(argv=None):
    try:
        cfg = parse_args(argv if argv is not None else sys.argv[1:])
        configure(cfg)
    except UsageError as exc:
        print("usage: %s" % exc, file=sys.stderr)
        return 2
    except CF.ConfigError as exc:
        print("config: %s" % exc, file=sys.stderr)
        return 2
    try:
        C.check_endpoint(cfg.base_url, cfg.api_key)     # before anything is written: resume treats a record as done
    except ValueError as exc:
        print("endpoint: %s" % exc, file=sys.stderr)
        return 2
    if cfg.billing != "per-request" and cfg.budget_usd is not None:
        print("budget given but not used: billing is %s" % cfg.billing)
    tasks = P.load_tasks(cfg.tasks_file)
    langs = P.load_languages()
    for t in cfg.tasks:
        if t not in tasks:
            print("unknown task %s" % t, file=sys.stderr)
            return 2
    for l in cfg.languages:
        if l not in langs:
            print("unknown language %s" % l, file=sys.stderr)
            return 2
    try:
        P.choose_start(tasks, cfg.tasks, cfg.languages, cfg.report_style)
    except ValueError as exc:
        print("starting code: %s" % exc, file=sys.stderr)
        return 2
    try:
        P.check_questions(tasks, cfg.tasks, cfg.languages)
    except ValueError as exc:
        print("questions: %s" % exc, file=sys.stderr)
        return 2
    try:
        trusted_table = TR.load(cfg.trusted_json)
    except (OSError, ValueError) as exc:
        print("trusted table: %s" % exc, file=sys.stderr)
        return 2
    if cfg.tests_list and not cfg.dry_run and not cfg.no_grade:
        try:
            folders = {os.path.basename(tasks[t]["tests_dir"]) for t in cfg.tasks}
            roots = {os.path.dirname(tasks[t]["tests_dir"]) for t in cfg.tasks}
            listing = testfiles.load_list(cfg.tests_list)
            testfiles.check_versions(listing, {os.path.basename(t["tests_dir"]): t.get("tests_version") for t in tasks.values()})
            for root in roots:
                testfiles.verify(listing, root, folders)
        except (OSError, ValueError) as exc:
            print("test files: %s (download them with harness/tools/fetch_tests)" % exc, file=sys.stderr)
            return 2
    if not cfg.dry_run and not cfg.no_grade:        # apart from the test files: a private tasks file may have no list
        try:
            check_fails(cfg, tasks)
        except ValueError as exc:
            print("starting code: %s" % exc, file=sys.stderr)
            return 2
        try:
            check_expected(tasks, cfg.tasks)
        except ValueError as exc:
            print("questions: %s" % exc, file=sys.stderr)
            return 2
    cfg.archive = os.path.abspath(cfg.archive)
    if cfg.dry_run:
        dry_run(cfg, tasks)
        return 0
    versions = run_versions(cfg)
    if not preflight(cfg, cfg.models, tasks, versions):
        return 2
    if not cfg.no_grade:
        try:
            if not timed_start_checks(cfg, tasks, versions):
                print("ABORT: gate failed before marking a starting program", file=sys.stderr)
                return 3
        except ValueError as exc:
            print("starting code: %s" % exc, file=sys.stderr)
            return 2
    money = Money(cfg)
    if money.counts:
        code = add_recorded_costs(cfg, money)
        if code:
            return code
    failure, stopped = 0, False
    for model in cfg.models:
        code = run_model(cfg, model, tasks, versions, trusted_table, money)
        if code in (2, 3) or money.unknown:
            return code
        if code == STOPPED:
            stopped = True
        elif code != 6:             # at the cap the other models still get their grade-only work done
            failure = failure or code
    if money.refused:
        print("cost cap reached: %.6g USD spent of %.6g; nothing more was sent" % (money.spent(), money.cap), file=sys.stderr)
        return 6
    if stopped:
        print(STOP_NOTE, file=sys.stderr)
        return failure or STOPPED
    return failure


def dry_run(cfg, tasks):
    attempts = recorded = warmups = 0
    for model in cfg.models:
        new = 0
        for task, language, rung, repeat in matrix(cfg, tasks):
            pr = P.build_prompt(tasks[task], rung, language)
            exists = os.path.exists(A.record_path(cfg.archive, model, task, language, rung, repeat))
            print("%s prompt=%s exists=%s" % (A.attempt_id(model, task, language, rung, repeat), pr["prompt_sha256"][:12], exists))
            attempts += 1
            recorded += exists
            new += not exists
        warmups += bool(new) and not cfg.no_warmup
    if cfg.billing == "per-request":
        known, unknown = recorded_costs(cfg, cfg.models)        # no network, so nothing is looked up
        budget = "%s, recorded spend: %.6g USD" % (
            "cap not set" if cfg.budget_usd is None else "cap %.6g USD" % cfg.budget_usd, math.fsum(known))
        if unknown:
            budget += " known, plus %d records of unknown cost" % len(unknown)
    else:
        budget = "none (billing %s)" % cfg.billing
    print("models: %d, attempts: %d (%d recorded, %d to request), warm-ups: %d, budget: %s"
          % (len(cfg.models), attempts, recorded, attempts - recorded, warmups, budget))


def run_model(cfg, model, tasks, versions, trusted_table, money):
    """All attempts of one model, with its own warm-up, error count and summary. Returns the exit code."""
    done, skipped, regraded, errors, consecutive = [], [], [], 0, 0
    first = True
    capped_out = False          # a request of this model was not sent because of the cap
    stopped = False             # an attempt of this model was not started because of --stop-at

    def finish(code):
        summ = A.seal({"kind": "run-summary", "harness_version": A.HARNESS_VERSION, "model": model,
                       "finished_utc": utc_now(), "attempted": done, "skipped": skipped, "grade_only": regraded,
                       "errors": errors, "exit": code,
                       "versions": dict(versions, test_versions={t: tasks[t].get("tests_version") for t in cfg.tasks})})
        A.write_json_atomic(os.path.join(cfg.archive, A.slug(model), "run-%s.json" % file_stamp()), summ)
        print("done: %d attempted, %d skipped, %d grade-only, %d errors" % (len(done), len(skipped), len(regraded), errors))
        return code

    for task, language, rung, repeat in matrix(cfg, tasks):
        tcfg = tasks[task]
        rec_path = A.record_path(cfg.archive, model, task, language, rung, repeat)
        aid = A.attempt_id(model, task, language, rung, repeat)
        if os.path.exists(rec_path):
            try:
                rec = A.load_verified(rec_path)
            except ValueError as exc:
                print("ABORT: %s (corrupt record is never overwritten; move it aside)" % exc, file=sys.stderr)
                return 2
            gp = A.grade_path(rec_path)
            if not os.path.exists(gp) and not cfg.no_grade:
                # record exists, grading was interrupted: grade only, no new request
                if not run_gate(cfg.gate_cmd):
                    print("ABORT: gate failed before grading %s" % aid, file=sys.stderr)
                    return 3
                g = grade_one(cfg, task, tcfg, rec, rec_path, language, rung)
                regraded.append(aid)
                print("%s grade-only %s" % (aid, g.get("status")))
            else:
                skipped.append(aid)
                print("%s skip (record exists)" % aid)
            continue
        if not money.may_send():
            capped_out = True
            print("%s not sent (cost cap reached)" % aid)
            continue
        if past(cfg.stop_at):
            stopped = True
            print("%s %s" % (aid, NOT_STARTED))
            continue
        if not run_gate(cfg.gate_cmd):
            print("ABORT: gate command failed before %s; nothing written for it" % aid, file=sys.stderr)
            return 3
        if first and not cfg.no_warmup:
            first = False
            ok, wpath, cost = warmup(cfg, model, cfg.seed_base, money)
            print("warm-up %s -> %s" % ("ok" if ok else "FAILED", wpath))
            money.add(cost, wpath)
            if money.unknown:           # before the failed warm-up: an unknown cost stops the whole run
                unknown_cost(wpath)
                return finish(6)
            if not ok:
                return finish(4)
            if not money.may_send():
                capped_out = True
                print("%s not sent (cost cap reached)" % aid)
                continue
            if past(cfg.stop_at):           # the warm-up took the run past the time
                stopped = True
                print("%s %s" % (aid, NOT_STARTED))
                continue
        first = False
        rec = build_record(cfg, tcfg, model, task, language, rung, repeat, versions, trusted_table, money)
        A.write_record(rec_path, rec)
        rec = A.load_verified(rec_path)
        print("%s %s extraction=%s/%s wall=%ss ttft=%s" % (aid, rec["outcome"], rec["extraction"]["status"],
                                                          rec["extraction"]["branch"], rec["wall_s"], rec["ttft_s"]))
        warn_unreasoned(cfg, model, aid, rec["outcome"] != ENDPOINT_ERROR and C.got_reply(rec),
                        rec["tokens"]["reasoning"], rec["reasoning_text"])
        done.append(aid)
        money.add(rec["cost"], rec_path)
        if rec["outcome"] == ENDPOINT_ERROR:
            errors += 1
            consecutive += 1
            write_grade(rec_path, rec, not_graded(ENDPOINT_ERROR))
            if money.unknown:
                unknown_cost(rec_path)
                return finish(6)
            if consecutive >= cfg.max_consecutive_errors:
                print("ABORT: %d consecutive endpoint errors" % consecutive, file=sys.stderr)
                return finish(5)
            continue
        consecutive = 0
        if not cfg.no_grade:
            g = grade_one(cfg, task, tcfg, rec, rec_path, language, rung)
            print("%s grade %s%s" % (aid, g.get("status"), "" if g.get("status") != "graded" else (" pass" if passed(g) else " fail")))
        if money.unknown:               # after the grade, which needs no request
            unknown_cost(rec_path)
            return finish(6)
    return finish(6 if capped_out else STOPPED if stopped else 0)


def grade_one(cfg, task, tcfg, rec, rec_path, language, rung):
    if P.is_questions(tcfg):
        if rec["outcome"] == ENDPOINT_ERROR:
            return write_grade(rec_path, rec, not_graded(ENDPOINT_ERROR))
        return write_grade(rec_path, rec, AN.grade(tcfg["tests_dir"], rec["raw_answer"],
                                                   rec.get("forbidden_tool_calls", 0)))
    if rec["extraction"]["status"] != "ok" or rec.get("code") is None:
        g = not_graded("extraction-" + rec["extraction"]["status"])
        # an endpoint error is graded again here when its grade was moved aside, and looks like an answer with no program
        if tcfg.get("start") is not None and rec["outcome"] != ENDPOINT_ERROR:
            g["start"] = start_grade(tcfg, language, rung, None, [])
        return write_grade(rec_path, rec, g)
    work = os.path.join(cfg.archive, ".work", rec["attempt_id"])
    g = grade_attempt(cfg, task, tcfg, language, rung, rec["code"], work)
    # the build dir is disposable; the source stays next to the record
    subprocess.run(["rm", "-rf", os.path.join(work, "build")], check=False)
    if tcfg.get("start") is not None and g["status"] == "graded":
        g["start"] = start_grade(tcfg, language, rung, rec["code"], g["tests"])
    return write_grade(rec_path, rec, g)


if __name__ == "__main__":
    sys.exit(main())
