"""Tests of the comparison report (harness/tools/report), run on made-up sealed records. Needs no podman and no
network. Standard library only. Run:

    python3 -I harness/tests/test_report.py

Work files go to <repo>/.scratch/report-tests (git-ignored).
"""
import hashlib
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
import archive as A      # noqa: E402

WORK = os.path.join(REPO, ".scratch", "report-tests")
TOOL = os.path.join(HARNESS, "tools", "report")
FIGURES = "passed | tests | median s | total s | cost |"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(WORK, self.id().split(".")[-1])
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir)

    def path(self, model, task="graph", level=0, language="go", repeat=1):
        return A.record_path(self.dir, model, task, language, level, repeat)

    def attempt(self, model="alder", task="graph", level=0, language="go", repeat=1, passed=4, grade="graded",
                wall_s=10, billing="per-request", usd=0.01, fingerprint=(), grader="3", folder=None, block=None,
                tests=None, load=None, **more):
        """A record and its grade. passed is out of 4 tests; grade is a status, a not-graded reason or None."""
        cost = {"usd": usd, "source": "usage" if usd is not None else "unknown"}
        if billing != "per-request":
            cost = {"usd": None, "source": "not-counted"}
        fp = {"url": "http://127.0.0.1:1/v1", "model": model, "provider": None, "max_tokens": 100, "temperature": None,
              "extra_body": {}, "cap_s": 60.0, "seed": 1000 + repeat, "prompt_sha256": "a" * 64, "test_version": "1",
              "limits_sha256": "b" * 64, "container_version": "c" * 64, "machine_factor": 1.0}
        if fingerprint is not None:
            fp.update(fingerprint)
        rec = A.seal(dict({"kind": "attempt", "harness_version": "2", "model": model, "task": task, "rung": level,
                           "language": language, "repeat": repeat, "trusted": "yes", "outcome": "ok", "capped": False,
                           "wall_s": wall_s, "billing": billing, "cost": cost, "fingerprint": None if fingerprint is None else fp}, **more))
        path = self.path(folder or model, task, level, language, repeat)
        A.write_json_atomic(path, rec)
        if grade is None:
            return path
        made = {"attempt_record_sha256": rec["record_sha256"]}
        if grade == "graded":
            made.update(status="graded", all_pass=passed == 4,
                        summary={"pass": passed, "total": 4, "grader_version": grader})
        elif grade == "grade-error":
            made.update(status="grade-error", reason="x")
        else:
            made.update(status="not-graded", reason=grade)
        if block is not None:
            made["start"] = block
        if tests is not None:       # {test name: whether it passed}
            made["tests"] = [{"test": n, "status": "pass" if ok else "wrong-answer"} for n, ok in tests.items()]
        if load is not None:
            made["load_1m"] = load
        A.write_record(A.grade_path(path), made)
        return path

    def starting(self, model="alder", style="symptoms", task="fix", passed=4, fixed=0, fails=("r0_a", "r0_b"),
                 unchanged=False, **kw):
        """An attempt on a task with starting code: its record and the "start" block of its grade."""
        block = {"tests": 4, "passed": passed, "fails": list(fails), "fixed": fixed, "unchanged": unchanged}
        return self.attempt(model, task, passed=passed, block=block,
                            start={"style": style, "file_sha256": "a" * 64, "request_sha256": "b" * 64}, **kw)

    def agent(self, model="alder", role="worker", task="graph", level=0, language="go", repeat=1, folder=None, **kw):
        """A record of agent_run.py and its grade, in the folder of its role and model."""
        slug = "%s__%s" % (role, model)
        fp = dict({"turns": 100, "command_s": 120, "disk_mb": 512, "context_window": 128000, "tools": ["read"],
                   "pi_settings_sha256": "d" * 64, "agent_version": "e" * 64}, **kw.pop("fingerprint", {}))
        return self.attempt(model, task, level, language, repeat, fingerprint=fp, folder=folder or slug,
                            kind="agent-attempt", role=role, role_slug=slug, **kw)

    def warmup(self, model, billing="per-request", usd=0.5, name="warmup-1.json"):
        A.write_record(os.path.join(self.dir, A.slug(model), name),
                       {"kind": "warmup", "model": model, "billing": billing,
                        "cost": {"usd": usd, "source": "usage" if usd is not None else "unknown"}})

    def tool(self, folder=None):
        return subprocess.run([TOOL, folder or self.dir], capture_output=True, text=True)

    def report(self):
        done = self.tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def section(self, title, text=None):
        """The table lines of one section, without the separator."""
        body = (text or self.report()).split("## %s\n\n" % title)[1].split("\n\n")[0].strip().split("\n")
        return [body[0]] + body[2:]


class Load(Base):
    def test_the_attempts_marked_on_a_busy_machine_are_named(self):
        self.attempt(repeat=1, load=2.5, attempt_id="busy-one")
        self.attempt(repeat=2, load=2.0, attempt_id="at-the-threshold")
        self.attempt(repeat=3)                                  # marked before the load was recorded
        self.attempt(repeat=4, grade="extraction-no-code")      # nothing was run
        self.agent("birch", load=3.0, attempt_id="busy-agent")
        self.assertIn("\ngraded with load above 2.0: 2 of 4 (busy-agent, busy-one); load not recorded: 1\n", self.report())

    def test_all_recorded_and_none_busy(self):
        self.attempt(load=0.4)
        self.assertIn("\ngraded with load above 2.0: 0 of 1\n", self.report())

    def test_no_line_without_a_marking_of_a_program(self):
        self.attempt(grade=None)
        self.assertNotIn("graded with load", self.report())


class VoidTests(Base):
    def void(self, model="alder", repeat=1, status=429, **kw):
        return self.attempt(model, repeat=repeat, outcome="endpoint-error", grade="endpoint-error",
                            error={"message": "x", "http_status": status}, **kw)

    def test_void_attempts_by_kind_and_status_and_the_retried_requests(self):
        retry = {"status": 429, "wait_s": 5.0}
        self.void(repeat=1, retries=[retry] * 3)
        self.void(repeat=2)
        self.void(repeat=3, status=200)
        self.void(repeat=4, status=None)
        self.attempt("alder", repeat=5, retries=[retry])
        self.attempt("birch")
        A.write_record(os.path.join(self.dir, "birch", "warmup-1.json"),
                       {"kind": "warmup", "model": "birch", "billing": "free", "retries": [retry]})
        self.agent("cedar", repeat=1, outcome="endpoint-error", grade="endpoint-error",
                   upstream_errors=[{"kind": "http", "status": 503, "message": "x"}],
                   retries=[dict(retry, n=1), dict(retry, n=1), dict(retry, n=4)])
        self.agent("cedar", repeat=2, outcome="endpoint-error", grade="endpoint-error", upstream_errors=[])
        self.agent("cedar", "scout", grade=None, repeat=1, outcome="endpoint-error",
                   upstream_errors=[{"kind": "connection", "status": None, "message": "x"}])
        self.attempt("fir")
        self.assertEqual(self.section("Void attempts"), [
            "| model | void attempts | errors by kind and HTTP status | retried requests |",
            "| alder | 4 | connection: 1, http 429: 2, stream 200: 1 | 2 |",
            "| birch | 0 | - | 1 |",
            "| scout__cedar | 1 | connection: 1 | 0 |",
            "| worker__cedar | 2 | http 503: 1, no upstream error: 1 | 2 |"])

    def test_no_table_without_a_void_attempt_or_a_retry(self):
        self.attempt()
        self.assertNotIn("Void attempts", self.report())


class Tables(Base):
    def test_exact_rows_without_ranking(self):
        # "birch" scores higher and is later in the alphabet: it still comes second.
        self.attempt("birch", "graph", 0, "go", wall_s=4)
        self.attempt("birch", "graph", 1, "go", wall_s=8)
        self.attempt("birch", "graph", 0, "rust", wall_s=2)
        self.attempt("birch", "graph", 1, "rust", wall_s=2)
        self.attempt("alder", "graph", 0, "go", wall_s=10)
        self.attempt("alder", "graph", 1, "go", passed=1, wall_s=30)
        self.attempt("alder", "graph", 0, "rust", grade="extraction-no-code", wall_s=20)
        self.attempt("alder", "graph", 1, "rust", passed=2, wall_s=40, capped=True, outcome="capped")
        out = self.report()
        self.assertIn("Grid: 1 tasks x 2 levels x 2 languages x 1 repeats = 4 per model\n", out)
        self.assertNotIn("Settings differ", out)
        self.assertEqual(self.section("Coverage", out), [
            "| model | counted | missing | endpoint error | not graded | no code | capped | other spend |",
            "| alder | 4 | 0 | 0 | 0 | 1 | 1 | $0.0000 |",
            "| birch | 4 | 0 | 0 | 0 | 0 | 0 | $0.0000 |"])
        self.assertEqual(self.section("Totals", out), [
            "| model | " + FIGURES,
            "| alder | 1/4 25.0% | 43.8% | 25 | 100 | $0.0400 |",
            "| birch | 4/4 100.0% | 100.0% | 3 | 16 | $0.0400 |"])
        self.assertEqual(self.section("By task and level", out), [
            "| task, level | model | " + FIGURES,
            "| graph 0 | alder | 1/2 50.0% | 50.0% | 15 | 30 | $0.0200 |",
            "| graph 0 | birch | 2/2 100.0% | 100.0% | 3 | 6 | $0.0200 |",
            "| graph 1 | alder | 0/2 0.0% | 37.5% | 35 | 70 | $0.0200 |",
            "| graph 1 | birch | 2/2 100.0% | 100.0% | 5 | 10 | $0.0200 |"])
        self.assertEqual(self.section("By language", out), [
            "| language | model | " + FIGURES,
            "| go | alder | 1/2 50.0% | 62.5% | 20 | 40 | $0.0200 |",
            "| go | birch | 2/2 100.0% | 100.0% | 6 | 12 | $0.0200 |",
            "| rust | alder | 0/2 0.0% | 25.0% | 30 | 60 | $0.0200 |",
            "| rust | birch | 2/2 100.0% | 100.0% | 2 | 4 | $0.0200 |"])

    def test_untrusted_attempts_are_counted_and_their_number_stated(self):
        for repeat in (1, 2):
            self.attempt(repeat=repeat, trusted="no")
            self.attempt(language="rust", repeat=repeat)
        out = self.report()
        self.assertIn("2 of 4 grid attempts are on combinations marked untrusted.", out)
        self.assertIn("| alder | 4/4 100.0% |", out)


class Agents(Base):
    def test_a_row_for_each_role_and_model_apart_from_single_shot(self):
        self.attempt("alder")
        self.agent("alder", wall_s=30)
        self.agent("alder", repeat=2, wall_s=50, passed=1, capped=True, outcome="capped", cap_limit="turns")
        self.agent("alder", repeat=3, grade="extraction-no-code", outcome="agent-crash")
        self.agent("alder", repeat=4, outcome="endpoint-error", grade="endpoint-error", usd=0.04)
        self.agent("alder", "planner", grade=None, wall_s=12)
        self.agent("alder", "scout", grade=None, repeat=9, outcome="endpoint-error", usd=0.5)
        out = self.report()
        self.assertEqual(self.section("Coverage", out)[1:], [
            "| alder | 1* | 3 | 0 | 0 | 0 | 0 | $0.0000 |",
            "| worker__alder | 3* | 0 | 1 | 0 | 1 | 1 | $0.0400 |"])
        self.assertIn("| worker__alder | 1/3* 33.3% | 41.7% | 30 | 90 | $0.0300 |", out)
        self.assertEqual(self.section("Planner and scout runs (not marked)", out)[1:], [
            "| planner__alder | 1 | 0 | 0 | 0 | 12 | 12 | $0.0100 |",
            "| scout__alder | 1 | 0 | 0 | 1 | - | - | $0.5000 |"])     # its repeat adds nothing to the grid above

    def test_a_second_record_of_one_role_model_and_attempt_is_refused(self):
        self.agent("alder")
        self.agent("alder", folder="copy")
        done = self.tool()
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn("a second record", done.stderr)

    def test_a_null_wall_time(self):
        self.agent("alder", wall_s=None)
        self.agent("birch", wall_s=None)
        self.agent("birch", repeat=2, wall_s=7)
        out = self.report()
        self.assertIn("| worker__alder | 1/1* 100.0% | 100.0% | - | - | $0.0100 |", out)
        self.assertIn("| worker__birch | 2/2 100.0% | 100.0% | 7 | >=7 (1 unknown) | $0.0200 |", out)

    def test_the_agent_settings_that_differ_are_named(self):
        self.agent("alder")
        self.agent("birch")
        self.assertNotIn("Settings differ", self.report())
        self.agent("birch", fingerprint={"turns": 5, "agent_version": "f" * 64})
        out = self.report()
        self.assertIn("Settings differ: agent_version (worker__alder: %s; worker__birch: %s)" % ("e" * 12, "f" * 12), out)
        self.assertIn("Settings differ: turns (worker__alder: 100; worker__birch: 5)", out)


class Cost(Base):
    def cost_of(self, model, out):
        return [line for line in self.section("Totals", out) if line.startswith("| %s |" % model)][0].split(" | ")[-1]

    def test_unknown_and_uncounted_are_never_zero(self):
        self.attempt("mixed", repeat=1, usd=0.21)
        self.attempt("mixed", repeat=2, usd=None)
        self.attempt("mixed", repeat=3, usd=None)
        self.attempt("nocost", repeat=1, cost=None)
        self.attempt("nocost", repeat=2, usd=None)
        self.attempt("local", billing="free")
        self.attempt("rented", billing="time")
        self.attempt("two", repeat=1, usd=0.1)
        self.attempt("two", repeat=2, billing="free")
        out = self.report()
        self.assertEqual(self.cost_of("mixed", out), ">=$0.2100 (2 unknown) |")
        self.assertEqual(self.cost_of("nocost", out), "unknown (2) |")
        self.assertEqual(self.cost_of("local", out), "free |")
        self.assertEqual(self.cost_of("rented", out), "time-billed |")
        self.assertEqual(self.cost_of("two", out), "$0.1000 + free |")
        self.assertNotIn("$0 ", out)
        for model in ("nocost", "local", "rented"):
            for line in out.split("## Totals")[1].split("\n"):     # coverage has other spend, a real zero
                if "| %s |" % model in line:
                    self.assertNotIn("$", line)

    def test_warmups_and_uncounted_attempts_are_other_spend(self):
        self.attempt(repeat=1, usd=0.01)
        self.attempt(repeat=2, usd=0.02, grade="grade-error")
        self.attempt(repeat=3, usd=0.04, outcome="endpoint-error", grade="endpoint-error")
        self.warmup("alder", usd=0.5)
        self.warmup("alder", usd=None, name="warmup-2.json")
        out = self.report()
        self.assertTrue(self.section("Coverage", out)[1].endswith("| >=$0.5600 (1 unknown) |"))
        self.assertEqual(self.cost_of("alder", out), "$0.0100 |")


class Coverage(Base):
    def test_missing_and_not_graded_are_shown(self):
        for repeat in range(1, 7):
            self.attempt("full", repeat=repeat)
        self.attempt(repeat=1)
        os.remove(self.attempt(repeat=2))                               # no record
        self.attempt(repeat=3, grade=None)
        self.attempt(repeat=4, grade="grade-error")
        stale = self.attempt(repeat=5)
        self.attempt(repeat=5, grade=None, wall_s=11)                   # the grade is now of another record
        self.attempt(repeat=6, outcome="endpoint-error", grade="endpoint-error")
        self.warmup("idle")
        self.assertTrue(os.path.exists(A.grade_path(stale)))
        out = self.report()
        self.assertEqual(self.section("Coverage", out)[1:], [
            "| alder | 1* | 1 | 1 | 3 | 0 | 0 | $0.0400 |",
            "| full | 6 | 0 | 0 | 0 | 0 | 0 | $0.0000 |",
            "| idle | 0* | 6 | 0 | 0 | 0 | 0 | $0.5000 |"])
        self.assertIn("| alder | 1/1* 100.0% | 100.0% | 10 | 10 | $0.0100 |", out)
        self.assertIn("| idle | 0/0* | - | - | - | - |", out)


class Settings(Base):
    def lines(self):
        return [line for line in self.report().split("\n") if line.startswith(("Settings differ", "No fingerprint"))]

    def test_model_and_provider_alone_say_nothing(self):
        self.attempt("alder", fingerprint={"provider": "one"})
        self.attempt("birch", fingerprint={"provider": "two"})
        self.assertEqual(self.lines(), [])

    def test_a_global_field(self):
        self.attempt("alder")
        self.attempt("birch", fingerprint={"max_tokens": 200})
        self.assertEqual(self.lines(), ["Settings differ: max_tokens (alder: 100; birch: 200)"])

    def test_a_differing_kernel_or_wsl_version(self):
        self.attempt("alder", fingerprint={"kernel": "6.6.1", "wsl_version": "2.0.0.0"})
        self.attempt("birch", fingerprint={"kernel": "6.6.2", "wsl_version": "2.0.1.0"})
        self.assertEqual(self.lines(), ["Settings differ: kernel (alder: 6.6.1; birch: 6.6.2)",
                                        "Settings differ: wsl_version (alder: 2.0.0.0; birch: 2.0.1.0)"])

    def test_a_differing_kernel_across_roles_is_named_once(self):
        old, now = ({"kernel": k, "wsl_version": "2.0.0.0"} for k in ("6.6.1", "6.6.2"))
        self.agent("alder", role="planner", fingerprint=old)
        self.agent("birch__plan__alder", fingerprint=now)
        self.assertEqual(self.lines(), ["Settings differ: kernel (planner__alder: 6.6.1; "
                                        "worker__birch__plan__alder: 6.6.2)"])
        self.agent("cedar", role="planner", fingerprint=now)          # they now differ within a role too
        self.agent("cedar__plan__alder", fingerprint=old)
        self.assertEqual(len(self.lines()), 1)

    def test_every_other_global_field(self):
        self.attempt("alder")
        for field, value, alder, birch in (
                ("temperature", 0.5, "null", "0.5"),
                ("extra_body", {"cache_prompt": False}, "{}", '{"cache_prompt": false}'),
                ("cap_s", 90.0, "60.0", "90.0"),
                ("limits_sha256", "e" * 64, "b" * 12, "e" * 12),
                ("container_version", "f" * 64, "c" * 12, "f" * 12),
                ("machine_factor", 1.5, "1.0", "1.5")):
            with self.subTest(field):
                self.attempt("birch", fingerprint={field: value})
                self.assertEqual(self.lines(), ["Settings differ: %s (alder: %s; birch: %s)" % (field, alder, birch)])
        self.attempt("birch", grader="4")
        self.assertEqual(self.lines(), ["Settings differ: grader_version (alder: 3; birch: 4)"])

    def test_a_url_is_flagged_and_never_printed(self):
        urls = {"alder": "http://private-host.invalid:8080/v1", "birch": "https://other-host.invalid/v1"}
        for model, url in urls.items():
            path = self.attempt(model, fingerprint={"url": url})
        hashes = {m: hashlib.sha256(json.dumps(u).encode()).hexdigest()[:12] for m, u in urls.items()}
        self.assertEqual(self.lines(), ["Settings differ: url (alder: %(alder)s; birch: %(birch)s)" % hashes])
        done = [self.tool()]
        with open(path, "ab") as fh:            # a refusal must not quote the record either
            fh.write(b"x")
        done.append(self.tool())
        self.assertEqual([d.returncode for d in done], [0, 2])
        for text in [d.stdout + d.stderr for d in done]:
            self.assertNotIn("-host", text)
            self.assertNotIn("://", text)

    def test_a_per_task_field_and_a_hash(self):
        for task in ("graph", "orderbook"):
            self.attempt("alder", task, fingerprint={"test_version": "1" if task == "graph" else "2"})
        self.assertEqual(self.lines(), [])                  # tasks may differ from each other
        self.attempt("birch", "graph", fingerprint={"test_version": "3", "prompt_sha256": "d" * 64})
        self.assertEqual(self.lines(), [
            "Settings differ: prompt_sha256 for graph 0 go (alder: aaaaaaaaaaaa; birch: dddddddddddd)",
            "Settings differ: test_version for graph (alder: 1; birch: 3)"])

    def test_differing_starting_files_in_one_cell(self):
        for model, files in (("alder", "a" * 64), ("birch", "d" * 64)):
            self.attempt(model, fingerprint={"files_sha256": files}, kind="agent-attempt", role="worker",
                         role_slug=model)
        self.assertIn("Settings differ: files_sha256 for graph 0 go (alder: aaaaaaaaaaaa; birch: dddddddddddd)",
                      self.lines())

    def test_within_one_model_and_without_a_fingerprint(self):
        self.attempt(repeat=1)
        self.attempt(repeat=2, fingerprint={"seed": 9002}, harness_version="1")
        self.attempt(repeat=3, fingerprint=None)
        self.assertEqual(self.lines(), [
            "Settings differ: harness_version (alder: 1, 2)",
            "Settings differ: seed_base (alder: 1000, 9000)",
            "No fingerprint, so settings not compared (alder: 1 records)"])


class Reasoning(Base):
    def lines(self):
        return [line for line in self.report().split("\n") if line.startswith("reasoning: ")]

    def test_a_count_for_every_row_whatever_was_asked(self):
        high = {"extra_body": {"reasoning": {"effort": "high"}}}
        stop, spent = {"finish_reason": "stop"}, {"completion": 5}
        self.attempt("alder", fingerprint=high, tokens={"reasoning": 12}, **stop)
        self.attempt("alder", repeat=2, fingerprint=high, tokens={"reasoning": 0}, reasoning_text="thought", **stop)
        self.attempt("alder", repeat=3, fingerprint=high, tokens={"reasoning": 0}, **stop)
        self.attempt("alder", repeat=4, fingerprint=high, outcome="endpoint-error", grade=None)
        # capped before anything of a reply arrived, and part-way through one
        nothing = {"outcome": "capped", "capped": True, "finish_reason": "capped", "ttft_s": None, "usage": None}
        self.attempt("alder", repeat=5, fingerprint=high, tokens={"reasoning": None}, **nothing)
        self.attempt("birch", tokens={"reasoning": None}, **dict(nothing, ttft_s=0.5))
        self.agent("cedar", role="planner", tokens=dict(spent, reasoning=5), requests=2)
        self.agent("cedar__plan__cedar", tokens=dict(spent, reasoning=0), requests=2)
        self.agent("cedar__plan__cedar", repeat=2, tokens={"completion": None}, requests=1, outcome="capped")
        self.agent("cedar__plan__cedar", repeat=3, tokens={"completion": None}, requests=0, outcome="capped")
        self.assertEqual(self.lines(), [
            "reasoning: alder, seen in 2 of 3 served attempts (asked: high)",
            "reasoning: birch, seen in 0 of 1 served attempts (asked: unset)",
            "reasoning: planner__cedar, seen in 1 of 1 served attempts (asked: unset)",
            "reasoning: worker__cedar__plan__cedar, seen in 0 of 1 served attempts (asked: unset)"])

    def test_the_planner_effort_is_compared_among_workers_with_a_plan_only(self):
        planned = {"planner_model": "p", "extra_body": {"planner_reasoning": {"effort": "high"}}}
        self.agent("alder")
        self.agent("birch__plan__p", fingerprint=planned)
        self.assertNotIn("Settings differ", self.report())
        self.agent("cedar__plan__p", fingerprint={"planner_model": "p"})
        out = self.report()
        self.assertIn('Settings differ: planner_reasoning (worker__birch__plan__p: {"effort": "high"}; '
                      'worker__cedar__plan__p: null)', out)
        self.assertNotIn("Settings differ: extra_body", out)


class CutOffs(Base):
    def test_cut_off_counted_attempts_by_task_and_row(self):
        length, stop = {"finish_reason": "length"}, {"finish_reason": "stop"}
        self.attempt("alder", **length)                                     # cut off and passed
        self.attempt("alder", repeat=2, passed=0, **length)
        self.attempt("alder", repeat=3, grade="extraction-no-code", **length)
        self.attempt("alder", repeat=4, **stop)
        self.attempt("alder", repeat=5, grade=None, **length)               # not counted
        self.attempt("birch", task="other", **stop)
        # an agent run: the relay's reason, whatever Pi said
        self.agent("alder", relay_finish_reason="length", passed=0, finish_reason="stop")
        self.agent("alder", repeat=2, relay_finish_reason="stop", finish_reason="length")
        self.agent("birch", finish_reason="length")                         # made before the relay's reason
        self.agent("alder", "planner", relay_finish_reason="length", grade=None)
        out = self.report()
        self.assertEqual(self.section("Cut off at the length limit", out), [
            "| task | model | cut off (of which failed) |",
            "| graph | alder | 3 (2) |",
            "| graph | worker__alder | 1 (1) |",
            "| graph | worker__birch | 1 (0) [1] |",
            "| other | birch | 0 (0) |"])
        self.assertIn("\n[1] 1 counted agent attempts were recorded without the relay's finish reason", out)

    def test_another_effort_or_planner_limit_is_flagged(self):
        high, low = ({"extra_body": {"reasoning": {"effort": e}}} for e in ("high", "low"))
        self.attempt("alder", fingerprint=high)
        self.attempt("birch", fingerprint=low)
        self.assertIn("\nSettings differ: extra_body (", self.report())
        plan = {"planner_model": "p"}
        self.agent("alder", folder="worker__alder__plan__p", fingerprint=plan)
        self.agent("birch", folder="worker__birch__plan__p", fingerprint=dict(plan, planner_max_tokens=50))
        self.assertIn("\nSettings differ: planner_max_tokens (alder: 100", self.report().replace("worker__", ""))


class CodeQuestions(Base):
    def asked(self, model="alder", role=None, **kw):
        """A single-reply record of a task that asks questions, or with a role an agent record, and its grade."""
        make = (lambda **k: self.agent(model, role, **k)) if role else (lambda **k: self.attempt(model, **k))
        path = make(task="ask", task_kind="questions", grade=None, **kw)
        with open(path) as fh:
            rec = json.load(fh)
        A.write_record(A.grade_path(path), {
            "attempt_record_sha256": rec["record_sha256"], "status": "graded", "all_pass": True,
            "summary": {"pass": 1, "total": 1, "grader_version": "q1"}, "correct": 1, "total": 1,
            "format_failures": 0, "forbidden_attempts": 0, "tests": [{"test": "r0_type_00", "status": "pass"}]})

    def differing(self, text):
        return [line for line in text.split("\n") if line.startswith(("Settings differ", "No fingerprint"))]

    def test_a_shared_setting_that_differs_across_modes_is_named_once(self):
        self.asked("alder")
        self.asked("alder", role="scout", fingerprint={"max_tokens": 200})
        self.assertEqual(self.differing(self.report()),
                         ["Settings differ: max_tokens (alder: 100; scout__alder: 200)"])

    def test_what_differs_between_the_modes_by_design_is_not_named(self):
        self.asked("alder")
        self.asked("alder", role="scout", fingerprint={
            "cap_s": 900.0, "extra_body": {"cache_prompt": False}, "prompt_sha256": "f" * 64,
            "limits_sha256": None, "container_version": "f" * 64, "machine_factor": None})
        self.assertEqual(self.differing(self.report()), [])

    def test_the_reasoning_setting_is_compared_across_the_modes(self):
        high = {"reasoning": {"effort": "high"}}
        self.asked("alder", fingerprint={"extra_body": dict(high, cache_prompt=False)}, finish_reason="stop")
        self.asked("alder", role="scout", fingerprint={"extra_body": high})
        self.assertEqual(self.differing(self.report()), [])     # the rest of extra_body differs between the modes
        self.asked("alder", role="scout", fingerprint={"extra_body": {}}, tokens={"completion": 5})
        out = self.report()
        self.assertEqual(self.differing(out),
                         ['Settings differ: reasoning (alder: {"effort": "high"}; scout__alder: null)'])
        self.assertIn("reasoning: scout__alder, seen in 0 of 1 served attempts (asked: unset)", out)

    def test_a_mode_setting_and_a_missing_fingerprint_are_named_once(self):
        self.asked("alder")
        self.asked("birch", fingerprint={"cap_s": 90.0})
        self.asked("cedar", role="scout")
        path = self.path("plain", "ask")
        A.write_json_atomic(path, A.seal({
            "kind": "attempt", "harness_version": "2", "model": "plain", "task": "ask", "task_kind": "questions",
            "rung": 0, "language": "go", "repeat": 1, "outcome": "endpoint-error", "fingerprint": None}))
        self.assertEqual(self.differing(self.report()), [
            "No fingerprint, so settings not compared (plain: 1 records)",
            "Settings differ: cap_s (alder: 60.0; birch: 90.0)"])

    def test_only_question_runs_and_a_warmup_give_no_program_tables(self):
        self.asked("alder", role="scout")
        self.warmup("alder")
        for planner in (False, True):
            with self.subTest(planner=planner):
                if planner:     # a planner row is of a program, but is not marked
                    self.agent("alder", "planner", grade=None)
                out = self.report()
                self.assertIn("## Code questions", out)
                self.assertNotIn("Grid:", out)
                for title in ("Coverage", "Totals", "By task and level", "By language"):
                    self.assertNotIn("\n## %s\n" % title, out)
                self.assertIn("Warm-ups with no single-reply run: alder: $0.5000", out)
                self.assertEqual("## Planner and scout runs (not marked)" in out, planner)

    def test_a_warmup_stays_with_the_marked_runs_of_programs(self):
        self.asked("alder", role="scout")
        self.attempt("birch")
        self.warmup("idle")
        out = self.report()
        self.assertIn("| idle | 0* | 1 | 0 | 0 | 0 | 0 | $0.5000 |", out)
        self.assertNotIn("Warm-ups with no", out)

    def test_no_run_of_a_question_gives_no_section(self):
        self.agent("alder", "planner", grade=None)
        self.warmup("alder")
        out = self.report()
        self.assertNotIn("Code questions", out)
        self.assertIn("| alder | 0 | 0 | 0 | 0 | 0 | 0 | $0.5000 |", out)


class StartingCode(Base):
    TITLE = "Tasks with starting code"

    def results(self):
        self.starting("alder", fixed=2)
        self.starting("alder", repeat=2, passed=2, unchanged=True)
        self.starting("alder", level=1, passed=3, fixed=2, fails=("r0_a", "r0_b", "r1_a"))
        self.starting("alder", language="rust", passed=0, grade="extraction-no-code")
        self.starting("birch", passed=3, fixed=1)
        self.attempt("alder", "graph")

    def test_hand_worked_figures_after_the_other_tables(self):
        self.results()
        out = self.report()
        head = "passed | tests passed | failing now passing | passing now failing | unchanged |"
        self.assertIn("## %s\n\nReport style: fix: symptoms.\n\n### By task and level\n" % self.TITLE, out)
        self.assertGreater(out.index("## " + self.TITLE), out.index("## By language"))

        def section(title):
            body = out.split("### %s\n\n" % title)[1].split("\n\n")[0].strip().split("\n")
            return [body[0]] + body[2:]

        self.assertEqual(section("By task and level"), [
            "| task, level | model | " + head,
            "| fix 0 | alder | 1/3* 33.3% | 6/12 50.0% | 2/6 33.3% | 2/6 33.3% | 1 |",
            "| fix 0 | birch | 0/1* 0.0% | 3/4 75.0% | 1/2 50.0% | 0/2 0.0% | 0 |",
            "| fix 1 | alder | 0/1* 0.0% | 3/4 75.0% | 2/3 66.7% | 0/1 0.0% | 0 |",
            "| fix 1 | birch | 0/0* | - | - | - | - |"])
        self.assertEqual(section("By language"), [
            "| language | model | " + head,
            "| go | alder | 1/3* 33.3% | 9/12 75.0% | 4/7 57.1% | 0/5 0.0% | 1 |",
            "| go | birch | 0/1* 0.0% | 3/4 75.0% | 1/2 50.0% | 0/2 0.0% | 0 |",
            "| rust | alder | 0/1* 0.0% | 0/4 0.0% | 0/2 0.0% | 2/2 100.0% | 0 |",
            "| rust | birch | 0/0* | - | - | - | - |"])

    def test_the_rest_of_the_report_is_as_without_the_blocks(self):
        self.results()
        with_blocks = self.report()
        for root, _, files in os.walk(self.dir):
            for name in files:
                if name.endswith(".grade.json"):
                    grade = A.load_verified(os.path.join(root, name))
                    grade.pop("start", None)
                    grade.pop(A.CHECKSUM_FIELD)
                    A.write_record(os.path.join(root, name), grade)
        without = self.report()
        self.assertNotIn(self.TITLE, without)
        self.assertEqual(with_blocks.split("\n\n## " + self.TITLE)[0] + "\n", without)

    def lines(self):
        return [line for line in self.report().split("\n") if line.startswith("Settings differ")]

    def test_differing_lists_and_styles_are_named(self):
        self.starting("alder")
        self.starting("birch")
        self.assertEqual(self.lines(), [])
        self.starting("birch", "inputs", fails=("r0_a",))
        hashes = [hashlib.sha256(json.dumps(f).encode()).hexdigest()[:12] for f in (["r0_a", "r0_b"], ["r0_a"])]
        self.assertEqual(self.lines(), ["Settings differ: fails_sha256 for fix 0 go (alder: %s; birch: %s)" % tuple(hashes),
                                        "Settings differ: report_style for fix (alder: symptoms; birch: inputs)"])
        self.assertIn("Report style: fix: inputs, symptoms.", self.report())

    def test_an_attempt_without_a_block_gives_no_false_line(self):
        start = {"style": "symptoms", "file_sha256": "a" * 64, "request_sha256": "b" * 64}
        self.starting("alder")
        self.attempt("birch", "fix", outcome="endpoint-error", grade="endpoint-error", start=start)
        self.attempt("birch", "fix", repeat=2, grade=None, start=start)
        self.attempt("birch", "fix", repeat=3, grade="grade-error", start=start)
        self.assertEqual(self.lines(), [])


class TestGroups(Base):
    """The tables by test group. r<level>_<group>_<index> names a test."""

    def graded(self, *passing):
        names = ("r0_edge_00", "r0_edge_01", "r0_large_00", "r0_small_00")
        return {n: n in passing for n in names}

    def test_tests_passed_by_group_and_model_an_answer_with_no_program_failing_them_all(self):
        self.attempt("alder", tests=self.graded("r0_edge_00", "r0_large_00"), passed=2)
        self.attempt("alder", repeat=2, grade="extraction-no-code")
        self.attempt("birch", tests=self.graded("r0_edge_00", "r0_edge_01", "r0_small_00"), passed=3)
        out = self.report()
        self.assertEqual(self.section("By test group", out), [
            "| test group | model | tests passed |",
            "| edge | alder | 1/4 25.0% |",
            "| edge | birch | 2/2 100.0% |",
            "| large | alder | 1/2 50.0% |",
            "| large | birch | 0/1 0.0% |",
            "| small | alder | 0/2 0.0% |",
            "| small | birch | 1/1 100.0% |"])
        self.assertNotIn("not in the tables by test group", out)
        self.assertGreater(out.index("## By test group"), out.index("## By language"))

    def test_attempts_whose_tests_are_not_known_are_counted_in_a_line(self):
        self.attempt("alder", tests=self.graded(), passed=0)
        self.attempt("alder", "other", grade="extraction-no-code")                  # no marked run of its task
        self.attempt("alder", repeat=2, grade="extraction-no-code", fingerprint={"test_version": "2"})
        self.assertIn("\n\n2 counted attempts are not in the tables by test group: their tests are not known.",
                      self.report())

    def test_no_table_if_no_marking_names_its_tests(self):
        self.attempt("alder")
        self.assertNotIn("by test group", self.report().lower())

    def test_starting_code_by_group(self):
        fails = ("r0_edge_01", "r0_large_00")
        self.starting("alder", fails=fails, passed=2, fixed=1, tests=self.graded("r0_edge_01", "r0_small_00"))
        self.starting("alder", repeat=2, fails=fails, grade="extraction-no-code", passed=0)
        out = self.report()
        body = out.split("### By test group\n\n")[1].strip().split("\n")
        self.assertEqual([body[0]] + body[2:], [
            "| test group | model | tests passed | failing now passing | passing now failing |",
            "| edge | alder | 1/4 25.0% | 1/2 50.0% | 2/2 100.0% |",
            "| large | alder | 0/2 0.0% | 0/2 0.0% | - |",
            "| small | alder | 1/2 50.0% | - | 1/2 50.0% |"])


class Refusals(Base):
    def snapshot(self):
        found = {}
        for root, dirs, files in os.walk(self.dir):
            found[root] = sorted(dirs)
            for name in files:
                with open(os.path.join(root, name), "rb") as fh:
                    found[os.path.join(root, name)] = fh.read()
        return found

    def refused(self, path, folder=None):
        done = self.tool(folder)
        self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
        self.assertIn(path, done.stderr)

    def test_the_folder_is_left_as_it_was(self):
        self.attempt()
        self.warmup("alder")
        os.makedirs(os.path.join(self.dir, ".work", "x", "src"))
        with open(os.path.join(self.dir, "alder", "run-1.json"), "w") as fh:
            fh.write("not read")
        before = self.snapshot()
        self.report()
        self.assertEqual(self.snapshot(), before)

    def test_a_corrupt_record_grade_or_warmup_is_named(self):
        record = self.attempt()
        self.warmup("alder")
        for path in (record, A.grade_path(record), os.path.join(self.dir, "alder", "warmup-1.json")):
            with open(path, "rb") as fh:
                good = fh.read()
            for bad in (good.replace(b'"', b'"x', 1), b"{", b"[]"):
                with open(path, "wb") as fh:
                    fh.write(bad)
                self.refused(path)
            with open(path, "wb") as fh:
                fh.write(good)
        self.report()

    def test_a_bad_folder_or_no_records(self):
        missing = os.path.join(self.dir, "none")
        self.refused(missing, missing)
        self.refused(self.dir)
        self.warmup("alder")
        self.refused(self.dir)


if __name__ == "__main__":
    unittest.main()
