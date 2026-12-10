#!/usr/bin/env python3
"""Single-shot run loop for the coding benchmark. Read harness/README.md first.

    python3 -I harness/run.py --base-url http://HOST:PORT/v1 --model NAME \
        --tasks recurrence,graph --languages python,go --rungs 0,1,2 --repeats 3 \
        [--archive DIR] [--gate-cmd CMD] [--max-tokens N] [--temperature T] [--cap-s 1200] [--dry-run]

One model at a time, one attempt at a time, no concurrency. Nothing is retried: an existing record (including an error
record) is skipped, and a failed request is recorded as an endpoint error, which is not a failure of the model. Exit codes: 0 done, 2 usage or corrupt archive,
3 gate command failed (clean abort, nothing written for that attempt), 4 warm-up failed, 5 too many consecutive endpoint errors.
"""
import argparse
import datetime
import json
import os
import shlex
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import archive as A      # noqa: E402
import client as C       # noqa: E402
import extract as X      # noqa: E402
import grade as G        # noqa: E402
import limits as LIM     # noqa: E402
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


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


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


def grade_attempt(cfg, task, task_cfg, language, rung, code, work_dir):
    """Write the code, compile and run it in the sandbox under grade.py. Returns the grade dict."""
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
            "started_utc": started, "grade_wall_s": round(time.monotonic() - t0, 3)}


def not_graded(reason):
    return {"status": "not-graded", "reason": reason}


def write_grade(rec_path, record, grade):
    grade = dict(grade, attempt_record_sha256=record[A.CHECKSUM_FIELD], harness_version=A.HARNESS_VERSION,
                 attempt_id=record["attempt_id"])
    A.write_record(A.grade_path(rec_path), grade)
    return grade


def run_versions(cfg):
    """What every record of this run says about the versions used: the limits fingerprint (None if there is no
    limits file, which only matters when grading), the container version and the machine factor."""
    try:
        limits_sha256 = LIM.fingerprint(cfg.limits_json)
    except (OSError, ValueError):
        limits_sha256 = None
    return {"limits_sha256": limits_sha256, "container_version": timing.container_version(),
            "machine_factor": cfg.machine_factor}


def build_record(cfg, tcfg, model, task, language, rung, repeat, seed, versions, trusted_table):
    """Make the request for one attempt and assemble the (unsealed) record.

    "versions" is the record of the run: the version of the tests, the limits fingerprint, the container version and
    the machine factor. The prompt fingerprint is prompt_sha256 (with the hashes of the template, the languages file
    and the task text).
    """
    spec = tcfg["spec"]
    pr = P.build_prompt(spec, rung, language)
    body = C.build_body(model, pr["prompt"], cfg.max_tokens, seed, cfg.temperature)
    started = utc_now()
    res = C.stream_chat(cfg.base_url, body, cfg.cap_s, cfg.api_key)
    finished = utc_now()
    ex = X.extract(res["content"], language) if not res["error"] else {
        "rule_version": X.EXTRACT_VERSION, "status": "no-code", "branch": ENDPOINT_ERROR, "code": None}
    pt, ct, rt, tsrc = C.token_counts(res)
    settings = {k: v for k, v in body.items() if k != "messages"}
    settings.update({"endpoint": cfg.base_url.rstrip("/") + "/chat/completions", "cap_s": cfg.cap_s,
                     "temperature_sent": body.get("temperature"),
                     "temperature_note": "server preset default" if cfg.temperature is None else "override",
                     "thinking_control_sent": False})
    outcome = ENDPOINT_ERROR if res["error"] else ("capped" if res["capped"] else "ok")
    record = {
        "kind": "attempt", "record_schema": A.RECORD_SCHEMA, "harness_version": A.HARNESS_VERSION,
        "attempt_id": A.attempt_id(model, task, language, rung, repeat),
        "model": model, "task": task, "language": language, "rung": rung, "repeat": repeat, "seed": seed,
        "trusted": TR.flag(trusted_table, task, rung, language),
        "prompt": pr["prompt"], "prompt_sha256": pr["prompt_sha256"], "template": pr["template"],
        "template_sha256": pr["template_sha256"], "languages_sha256": pr["languages_sha256"],
        "spec_sha256": pr["spec_sha256"],
        "settings": settings,
        "versions": dict(versions, test_version=tcfg.get("tests_version")),
        "outcome": outcome, "capped": res["capped"], "finish_reason": res["finish_reason"],
        "error": ({"message": res["error"], "http_status": res["http_status"]} if res["error"] else None),
        "raw_answer": res["content"], "reasoning_text": res["reasoning"],
        "thinking": {"reasoning_content_seen": bool(res["reasoning"]), "reasoning_chars": len(res["reasoning"]),
                     "reasoning_tokens": rt, "control_sent": False},
        "extraction": ex, "code": ex.get("code"),
        "tokens": {"prompt": pt, "completion": ct, "reasoning": rt, "source": tsrc},
        "ttft_s": res["ttft_s"], "ttft_content_s": res["ttft_content_s"], "wall_s": res["wall_s"],
        "timings": res["timings"], "speed": C.speed_summary(res["timings"]), "usage": res["usage"],
        "started_utc": started, "finished_utc": finished,
    }
    if "redactions" in res:                 # an answer altered by redaction must be visible
        record["redactions"] = res["redactions"]
    return record


def warmup(cfg, model, seed):
    body = C.build_body(model, WARMUP_PROMPT, 16, seed, cfg.temperature)
    res = C.stream_chat(cfg.base_url, body, min(cfg.cap_s, 300), cfg.api_key)
    rec = {"kind": "warmup", "harness_version": A.HARNESS_VERSION, "model": model, "started_utc": utc_now(),
           "scored": False, "error": res["error"], "capped": res["capped"], "wall_s": res["wall_s"],
           "ttft_s": res["ttft_s"], "answer_head": res["content"][:80], "timings": res["timings"]}
    if "redactions" in res:
        rec["redactions"] = res["redactions"]
    rec = A.seal(rec)
    path = os.path.join(cfg.archive, A.slug(model), "warmup-%s.json" % time.strftime("%Y%m%dT%H%M%S"))
    A.write_json_atomic(path, rec)
    return res["error"] is None, path


def matrix(cfg, tasks):
    for task in cfg.tasks:
        for language in cfg.languages:
            for rung in cfg.rungs:
                if rung not in tasks[task]["rungs"]:
                    continue
                for repeat in range(1, cfg.repeats + 1):
                    yield task, language, rung, repeat


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", required=True, help="OpenAI-compatible base, e.g. http://127.0.0.1:PORT/v1 (no default on purpose)")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--tasks", default="recurrence,aggregation,orderbook,graph")
    ap.add_argument("--languages", default="python,go,rust,typescript,cpp,java")
    ap.add_argument("--rungs", default="0,1,2")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--seed-base", type=int, default=1000, help="seed sent = seed-base + repeat")
    ap.add_argument("--archive", default=DEFAULT_ARCHIVE,
                    help="archive root (default results/ in the repository)")
    ap.add_argument("--tasks-file", default=P.TASKS_PATH)
    ap.add_argument("--max-tokens", type=int, default=32768)
    ap.add_argument("--temperature", type=float, default=None, help="default: not sent (server preset)")
    ap.add_argument("--cap-s", type=float, default=1200.0, help="wall-clock cap per attempt, seconds (default 1200)")
    ap.add_argument("--no-warmup", action="store_true")
    ap.add_argument("--gate-cmd", default=None, help="run before each attempt (and the warm-up); non-zero exit aborts the run")
    ap.add_argument("--no-grade", action="store_true")
    ap.add_argument("--sandbox-mem-mb", type=int, default=None)
    ap.add_argument("--sandbox-cpus", type=float, default=None)
    ap.add_argument("--limits-json", default=DEFAULT_LIMITS, help="the published limits: task, level, language (harness/limits.py)")
    ap.add_argument("--machine-factor", type=float, default=1.0,
                    help="this machine's timing program result / the published one (harness/tools/time_machine --published); "
                         "limit used = published limit x factor, at least 2 s; saved with every grade")
    ap.add_argument("--tests-list", default=None,
                    help="file list of the test files, checked before the first attempt (default with the shipped task registry: "
                         "tasks/tests.json; none with another --tasks-file); download them with harness/tools/fetch_tests")
    ap.add_argument("--trusted-json", default=DEFAULT_TRUSTED, help="the trusted table: task, level, language (harness/trusted.py)")
    ap.add_argument("--compile-timeout-s", type=float, default=120.0)
    ap.add_argument("--max-consecutive-errors", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true", help="print the matrix, prompt hashes and archive state; no network, no gate")
    cfg = ap.parse_args(argv)
    cfg.tasks = [t for t in cfg.tasks.split(",") if t]
    cfg.languages = [t for t in cfg.languages.split(",") if t]
    cfg.rungs = [int(t) for t in cfg.rungs.split(",") if t]
    if cfg.tests_list is None and os.path.abspath(cfg.tasks_file) == P.TASKS_PATH:
        cfg.tests_list = DEFAULT_TESTS_LIST
    return cfg


def main(argv=None):
    cfg = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        C.check_endpoint(cfg.base_url, cfg.api_key)     # before anything is written: resume treats a record as done
    except ValueError as exc:
        print("endpoint: %s" % exc, file=sys.stderr)
        return 2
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
    cfg.archive = os.path.abspath(cfg.archive)
    versions = run_versions(cfg) if not cfg.dry_run else None
    done, skipped, regraded, errors, consecutive = [], [], [], 0, 0
    first = True
    for task, language, rung, repeat in matrix(cfg, tasks):
        tcfg = tasks[task]
        rec_path = A.record_path(cfg.archive, cfg.model, task, language, rung, repeat)
        aid = A.attempt_id(cfg.model, task, language, rung, repeat)
        exists = os.path.exists(rec_path)
        if cfg.dry_run:
            pr = P.build_prompt(tcfg["spec"], rung, language)
            print("%s prompt=%s exists=%s" % (aid, pr["prompt_sha256"][:12], exists))
            continue
        if exists:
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
        if not run_gate(cfg.gate_cmd):
            print("ABORT: gate command failed before %s; nothing written for it" % aid, file=sys.stderr)
            return 3
        if first and not cfg.no_warmup:
            ok, wpath = warmup(cfg, cfg.model, cfg.seed_base)
            print("warm-up %s -> %s" % ("ok" if ok else "FAILED", wpath))
            if not ok:
                return 4
        first = False
        seed = cfg.seed_base + repeat
        rec = build_record(cfg, tcfg, cfg.model, task, language, rung, repeat, seed, versions, trusted_table)
        A.write_record(rec_path, rec)
        rec = A.load_verified(rec_path)
        print("%s %s extraction=%s/%s wall=%ss ttft=%s" % (aid, rec["outcome"], rec["extraction"]["status"],
                                                          rec["extraction"]["branch"], rec["wall_s"], rec["ttft_s"]))
        done.append(aid)
        if rec["outcome"] == ENDPOINT_ERROR:
            errors += 1
            consecutive += 1
            write_grade(rec_path, rec, not_graded(ENDPOINT_ERROR))
            if consecutive >= cfg.max_consecutive_errors:
                print("ABORT: %d consecutive endpoint errors" % consecutive, file=sys.stderr)
                return 5
            continue
        consecutive = 0
        if not cfg.no_grade:
            g = grade_one(cfg, task, tcfg, rec, rec_path, language, rung)
            print("%s grade %s%s" % (aid, g.get("status"), "" if g.get("status") != "graded" else (" pass" if g["all_pass"] else " fail")))
    if not cfg.dry_run:
        summ = A.seal({"kind": "run-summary", "harness_version": A.HARNESS_VERSION, "model": cfg.model,
                       "finished_utc": utc_now(), "attempted": done, "skipped": skipped, "grade_only": regraded,
                       "errors": errors,
                       "versions": dict(versions, test_versions={t: tasks[t].get("tests_version") for t in cfg.tasks})})
        A.write_json_atomic(os.path.join(cfg.archive, A.slug(cfg.model), "run-%s.json" % time.strftime("%Y%m%dT%H%M%S")), summ)
        print("done: %d attempted, %d skipped, %d grade-only, %d errors" % (len(done), len(skipped), len(regraded), errors))
    return 0


def grade_one(cfg, task, tcfg, rec, rec_path, language, rung):
    if rec["extraction"]["status"] != "ok" or rec.get("code") is None:
        return write_grade(rec_path, rec, not_graded("extraction-" + rec["extraction"]["status"]))
    work = os.path.join(cfg.archive, ".work", rec["attempt_id"])
    g = grade_attempt(cfg, task, tcfg, language, rung, rec["code"], work)
    # the build dir is disposable; the source stays next to the record
    subprocess.run(["rm", "-rf", os.path.join(work, "build")], check=False)
    return write_grade(rec_path, rec, g)


if __name__ == "__main__":
    sys.exit(main())
