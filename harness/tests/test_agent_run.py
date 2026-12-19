"""Tests of the agent run loop (agent_run.py). Fake model and fake agent only: fake_agent.py stands in for the container
and Pi, talks to the real relay, and the mock server answers as the model. No podman, no network; grading is replaced.
Run: python3 -I harness/tests/test_agent_run.py     Work goes to .scratch/agent-run-tests/."""
import contextlib
import errno
import hashlib
import io
import json
import math
import os
import queue
import shutil
import signal
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
sys.path.insert(0, HARNESS)
sys.path.insert(0, HERE)
import agent_run as AR   # noqa: E402
import archive as A      # noqa: E402
import client as C       # noqa: E402
import config as CF      # noqa: E402
import prompt as P       # noqa: E402
import relay as RL       # noqa: E402
import run as R          # noqa: E402
from mock_server import MockServer   # noqa: E402

WORK = os.path.join(P.REPO, ".scratch", "agent-run-tests")
TINY = os.path.join(HERE, "tiny_task")
CONTEXT_ERROR = {"error": {"message": "This model's maximum context length is 10 tokens"}}


def call(name, **args):
    return {"tool_calls": [{"id": "c-" + name, "name": name, "arguments": args}]}


def write(content="print('right')\n", path="solution.py", **more):
    return dict(call("write", path=path, content=content), **more)


DONE = {"content": "Done."}


def folder(test):
    path = os.path.join(WORK, hashlib.sha256(test.id().encode()).hexdigest()[:8])
    if os.path.lexists(path):
        AR.remove_tree(path)
    os.makedirs(path)
    return path


@contextlib.contextmanager
def swapped_after_listing(folder_path, make_link):
    """Calls make_link() as soon as the first folder listed is done with: the swap the agent races for, made certain."""
    real, done = os.scandir, []

    class Listing:
        def __init__(self, entries):
            self.entries = entries

        def __enter__(self):
            return self

        def __iter__(self):
            return iter(self.entries)

        def __exit__(self, *a):
            self.entries.close()
            if not done:
                done.append(True)
                make_link()

    with mock.patch.object(os, "scandir", lambda where=".": Listing(real(where))):
        yield


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = folder(self)
        self.archive = os.path.join(self.dir, "a")
        self.graded = []
        self.mock = MockServer()
        self.mock.__enter__()
        self.addCleanup(self.mock.__exit__)
        self.mock.turns = [write(), DONE]
        podman = os.path.join(self.dir, "podman")
        with open(podman, "w") as fh:
            fh.write('#!/bin/sh\nif [ "$1" = ps ]; then cat "$FAKE_DIR/running" 2>/dev/null; exit 0; fi\n'
                     '[ "$1" = kill ] && kill -9 "$(cat "$FAKE_DIR/$2.pid")"\n')
        os.chmod(podman, 0o755)
        for patch in (mock.patch.object(AR, "RUN_AGENT", [sys.executable, "-I", os.path.join(HERE, "fake_agent.py")]),
                      mock.patch.object(AR, "PODMAN", podman),
                      mock.patch.object(AR, "DISK_POLL_S", 0.05),
                      mock.patch.object(R, "grade_attempt", self.grade),
                      mock.patch.dict(os.environ, {"FAKE_DIR": self.dir, "FAKE_TURN_DELAY": "0"})):
            patch.start()
            self.addCleanup(patch.stop)

    def grade(self, cfg, task, tcfg, language, rung, code, work_dir):
        self.graded.append(code)
        os.makedirs(os.path.join(work_dir, "build"))
        passed = "right" in code
        return {"status": "graded", "all_pass": passed,
                "summary": {"pass": int(passed), "total": 1, "grader_version": "3"}}

    def run_main(self, *extra, agent=None, billing="free", repeats=1):
        """(exit status, everything printed)."""
        argv = ["--base-url", self.mock.base_url, "--billing", billing, "--model", "m/1", "--tasks", "tiny",
                "--tasks-file", os.path.join(TINY, "tasks.json"), "--languages", "python", "--rungs", "0",
                "--repeats", str(repeats), "--archive", self.archive,
                "--limits-json", os.path.join(TINY, "limits.json")]
        if agent is not None:
            path = os.path.join(self.dir, "run.local.json")
            with open(path, "w") as fh:
                json.dump({"agent": agent}, fh)
            argv += ["--run-file", path]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = AR.main(argv + list(extra))
        return code, out.getvalue()

    def path(self, repeat=1, suffix=".json"):
        return os.path.join(self.archive, "worker__m_1", "tiny", "python", "r0_rep%d%s" % (repeat, suffix))

    def record(self, repeat=1, suffix=".json"):
        return A.load_verified(self.path(repeat, suffix))

    def ran(self, *extra, status=0, **kw):
        code, out = self.run_main(*extra, **kw)
        self.assertEqual(code, status, out)
        return out

    def limited(self, **worker):
        extra = {k: worker.pop(k) for k in ("command_s", "disk_mb", "context_window") if k in worker}
        return dict(extra, roles={"worker": worker}) if worker else extra


class OutcomeTests(Base):
    def test_an_ok_run_is_recorded_sealed_and_graded(self):
        self.ran()
        rec = self.record()
        self.assertEqual((rec["kind"], rec["record_schema"], rec["outcome"], rec["capped"], rec["cap_limit"]),
                         ("agent-attempt", A.AGENT_RECORD_SCHEMA, "ok", False, None))
        self.assertEqual((rec["role"], rec["role_slug"], rec["model"], rec["turns"], rec["finish_reason"]),
                         ("worker", "worker__m_1", "m/1", 2, "stop"))
        self.assertEqual(rec["tool_log"], [{"turn": 1, "name": "write", "duration_ms": 1, "is_error": False,
                                            "args": {"path": "solution.py", "content_chars": 15}}])
        self.assertEqual((rec["final_text"], rec["code"], rec["extraction"]["status"]),
                         ("Done.", "print('right')\n", "ok"))
        self.assertEqual((rec["requests"], rec["tokens"]["prompt"], rec["tokens"]["completion"]), (2, 20, 10))
        self.assertEqual(rec["cost"], {"usd": None, "source": "not-counted"})
        self.assertEqual(rec["limits"], {"turns": 100, "requests": 200, "wall_s": 3600.0, "command_s": 120,
                                         "disk_mb": 512})
        self.assertEqual(rec["tools"], ["read", "bash", "edit", "write"])
        self.assertEqual(rec["pi_version"], "1.10.0")
        self.assertEqual(len(rec["agent_version"]), 64)
        self.assertEqual(rec["command"][-2:], ["-e", "/opt/agent/command_timeout.ts"])
        self.assertGreater(rec["wall_s"], 0)
        self.assertEqual(self.record(suffix=".grade.json")["all_pass"], True)
        self.assertEqual(self.graded, ["print('right')\n"])
        self.assertTrue(os.path.exists(self.path(suffix=".ledger.jsonl")))
        sent = self.mock.requests[0]
        self.assertEqual((sent["model"], sent["max_tokens"], sent["seed"]), ("m/1", 32768, 1001))
        report = subprocess.run([os.path.join(HARNESS, "tools", "report"), self.archive], capture_output=True, text=True)
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("| worker__m_1 | 1 | 0 | 0 | 0 | 0 | 0 |", report.stdout)

    def test_a_final_length_stop_is_ok_and_kept(self):
        self.mock.turns = [write(), {"content": "cut", "finish": "length"}]
        self.ran()
        self.assertEqual((self.record()["outcome"], self.record()["finish_reason"]), ("ok", "length"))

    def test_an_error_about_a_delivered_reply_does_not_void_the_run(self):
        self.mock.turns = [write(), {"content": "no", "finish": "content_filter"}]
        self.ran()
        self.assertEqual((self.record()["outcome"], self.record()["finish_reason"]), ("ok", "error"))

    def test_a_later_request_that_is_never_sent_voids_the_run(self):
        self.mock.turns = [write(content="#" * 30000 + "\nprint('right')\n"), DONE]
        with mock.patch.object(RL, "MAX_BODY", 20000):
            self.ran()
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["finish_reason"], rec["turns"], rec["requests"]),
                         (R.ENDPOINT_ERROR, "error", 2, 1))
        self.assertEqual([r["reason"] for r in rec["refusals"]], ["bad-request"])
        self.assertEqual(self.graded, [])

    def test_no_file_is_graded_as_no_code(self):
        self.mock.turns = [write(path="other.py"), DONE]
        self.ran()
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["code"], rec["extraction"]["branch"]), ("ok", None, "missing"))
        self.assertEqual(self.record(suffix=".grade.json")["reason"], "extraction-no-code")
        self.assertEqual(self.graded, [])

    def test_the_turn_limit_ends_the_run_and_the_file_is_still_graded(self):
        self.mock.turns = [write()]                 # a tool call every time: it never ends by itself
        os.environ["FAKE_TURN_DELAY"] = "1"
        self.ran(agent=self.limited(turns=2))
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["capped"], rec["cap_limit"], rec["turns"]), ("capped", True, "turns", 2))
        self.assertLessEqual(rec["requests"], 3)
        self.assertEqual(len(self.graded), 1)

    def test_the_wall_limit(self):
        self.mock.turns = [write(), call("sleep", s=60), DONE]
        self.ran(agent=self.limited(wall_s=2))
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["cap_limit"]), ("capped", "wall"))
        self.assertLess(rec["wall_s"], 20)
        self.assertEqual(len(self.graded), 1)

    def test_the_disk_limit(self):
        self.mock.turns = [{"tool_calls": [{"name": "fill", "arguments": {"mb": 3}},
                                           {"name": "sleep", "arguments": {"s": 60}}]}, DONE]
        self.ran(agent=self.limited(disk_mb=1))
        self.assertEqual((self.record()["outcome"], self.record()["cap_limit"]), ("capped", "disk"))

    def test_a_work_folder_that_cannot_be_counted_is_the_tree_limit(self):
        self.mock.turns = [call("sleep", s=60), DONE]
        real = AR.prepare_workspace

        def holding(mode):
            def prepare(*args):
                work, config = real(*args)
                os.mkdir(os.path.join(work, "sub"), mode)
                return work, config
            return mock.patch.object(AR, "prepare_workspace", prepare)

        for name, mode, limit in (("unreadable", 0, "MAX_TREE_ENTRIES"), ("entries", 0o700, "MAX_TREE_ENTRIES"),
                                  ("depth", 0o700, "MAX_TREE_DEPTH")):
            with self.subTest(name):
                self.archive = os.path.join(self.dir, name)
                most = getattr(AR, limit) if name == "unreadable" else 0
                with holding(mode), mock.patch.object(AR, limit, most):
                    self.ran()
                self.assertEqual((self.record()["outcome"], self.record()["cap_limit"]), ("capped", "tree"))

    def test_the_request_cap(self):
        self.mock.turns = [call("flood", n=10), DONE]
        self.ran(agent=self.limited(turns=3))
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["cap_limit"], rec["requests"]), ("capped", "requests", 6))

    def test_the_budget_ends_a_run_and_holds_back_the_next(self):
        self.mock.turns = [write(cost=1.0), write(cost=1.0), dict(DONE, cost=1.0)]
        out = self.ran("--budget-usd", "1.5", billing="per-request", repeats=2, status=6)
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["cap_limit"], rec["requests"]), ("capped", "budget", 2))
        self.assertEqual(rec["cost"], {"usd": 2.0, "source": "ledger"})
        self.assertIn("r0__rep2 not sent", out)
        self.assertFalse(os.path.exists(self.path(2)))
        self.assertEqual(len(self.graded), 1)

    def test_a_conversation_too_long_for_the_model_is_a_cap_not_void(self):
        self.mock.turns = [write(), {"status": 400, "error_body": CONTEXT_ERROR}]
        self.ran()
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["cap_limit"]), ("capped", "context"))
        self.assertEqual(rec["upstream_errors"][0]["kind"], "context-length")
        self.assertEqual(len(self.graded), 1)

    def test_an_upstream_error_voids_the_run_and_three_in_a_row_stop(self):
        self.mock.turns = [{"status": 500}]
        out = self.ran(repeats=4, status=5)
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["capped"], rec["code"]), (R.ENDPOINT_ERROR, False, None))
        self.assertEqual(self.record(suffix=".grade.json")["reason"], R.ENDPOINT_ERROR)
        self.assertIn("3 consecutive", out)
        self.assertFalse(os.path.exists(self.path(4)))
        self.assertEqual(self.graded, [])

    def test_a_crash_is_a_failed_run_not_a_void_one(self):
        self.mock.turns = [write(), call("crash")]
        self.ran()
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["agent_exit"], rec["capped"]), ("agent-crash", 1, False))
        self.assertEqual(len(self.graded), 1)

    def test_a_lone_surrogate_in_the_events_reaches_a_sealed_record_and_the_key_does_not(self):
        key = "-".join(("sk", "test", "0" * 12))
        lone, said = "\ud800", "\udfff " + key
        events = [{"type": "turn_start"},
                  {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash" + lone,
                   "args": {"command": "echo " + said, "k" + lone: said}},
                  {"type": "tool_execution_end", "toolCallId": "c1", "isError": False, "durationMs": lone},
                  {"type": "message_end", "message": {
                      "role": "assistant", "stopReason": "stop" + lone, "errorMessage": "e" + said,
                      "content": [{"type": "text", "text": "done " + said}]}}]
        with open(os.path.join(self.dir, "events.jsonl"), "w") as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in events))
        real = R.configure

        def with_key(cfg):
            real(cfg)
            cfg.api_key = key

        def grade(*a):
            return dict(self.grade(*a), detail="bad " + lone)

        with mock.patch.dict(os.environ, {"FAKE_MODE": "replay"}), mock.patch.object(R, "configure", with_key), \
                mock.patch.object(R, "grade_attempt", grade):
            out = self.ran()
        rec = self.record()
        gone, clean = "\ufffd", "\ufffd [api-key]"
        self.assertEqual((rec["final_text"], rec["error"], rec["finish_reason"]),
                         ("done " + clean, "e" + clean, "stop" + gone))
        self.assertEqual(rec["tool_log"], [{"turn": 1, "name": "bash" + gone, "duration_ms": gone, "is_error": False,
                                            "args": {"command": "echo " + clean, "k" + gone: clean}}])
        self.assertEqual(self.record(suffix=".grade.json")["detail"], "bad " + gone)
        for suffix in (".json", ".grade.json"):
            self.assertNotIn(key, read(self.path(suffix=suffix)))
        self.assertNotIn(key, out)

    def test_events_too_deep_or_with_unwritable_numbers_still_give_a_sealed_record(self):
        def nest(levels):
            return "[" * levels + "]" * levels

        start = '{"type": "tool_execution_start", "toolCallId": "%s", "toolName": %s, "args": %s}'
        end = '{"type": "tool_execution_end", "toolCallId": "%s", "durationMs": %s, "isError": %s}'
        lines = ['{"type": "turn_start"}',
                 start % ("c1", nest(5000), '{"a": %s, "n": NaN, "i": %s}' % (nest(5000), "9" * 5000)),
                 end % ("c1", nest(5000), "1e999"),
                 start % ("c2", '"x"', nest(5000)),
                 end % ("c2", "9" * 5000, "-Infinity"),
                 start % ("c3", '"parse"', nest(500000)),       # cannot be parsed: left
                 '{"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": %s, '
                 '"errorMessage": {"a": %s}}}' % (nest(5000), nest(5000))]
        with open(os.path.join(self.dir, "events.jsonl"), "w") as fh:
            fh.write("\n".join(lines) + "\n")
        with mock.patch.dict(os.environ, {"FAKE_MODE": "replay"}):
            self.ran()
        rec = self.record()
        json.loads(read(self.path()), parse_constant=self.fail)         # no NaN or Infinity in the file
        first, second = rec["tool_log"]
        self.assertEqual(first["is_error"], AR.NOT_FINITE)
        self.assertIn(AR.TOO_DEEP, json.dumps(first["duration_ms"]))
        self.assertIn(AR.TOO_DEEP, first["name"])
        self.assertEqual((first["args"]["n"], first["args"]["i"]), (AR.NOT_FINITE, AR.TOO_LONG))
        self.assertEqual((second["duration_ms"], second["is_error"]), (AR.TOO_LONG, AR.NOT_FINITE))
        self.assertIn(AR.TOO_DEEP, second["args"])
        for field in ("finish_reason", "error"):
            self.assertIn(AR.TOO_DEEP, json.dumps(rec[field]))
        self.assertEqual((rec["tool_calls"], rec["events_skipped"], self.record(suffix=".grade.json")["status"]),
                         (3, 1, "graded"))       # the line that cannot be parsed still counts as a tool call

    def test_a_running_agent_container_stops_the_run_before_anything_is_touched(self):
        planted = os.path.join(self.archive, ".work", "worker__m_1__tiny__python__r0__rep1", "work", "kept")
        os.makedirs(os.path.dirname(planted))
        open(planted, "w").close()
        running = os.path.join(self.dir, "running")
        with open(running, "w") as fh:
            fh.write("coding-agent-run-1-abcd\n")
        out = self.ran(status=3)
        self.assertIn("still running (coding-agent-run-1-abcd", out)
        self.assertTrue(os.path.exists(planted))
        self.assertFalse(os.path.exists(self.path()))
        self.assertEqual(self.mock.requests, [])
        with mock.patch.object(AR, "PODMAN", os.path.join(self.dir, "no-podman")):
            self.assertIn("cannot list", self.ran(status=3))
        os.unlink(running)
        self.ran()

    def test_an_agent_that_never_starts_leaves_no_record(self):
        os.environ["FAKE_MODE"] = "nostart"
        self.addCleanup(os.environ.pop, "FAKE_MODE", None)
        out = self.ran(status=3)
        self.assertIn("did not start", out)
        self.assertIn("no image", out)
        self.assertFalse(os.path.exists(self.path()))

    def test_an_agent_that_dies_before_its_first_request_is_a_crash(self):
        os.environ["FAKE_MODE"] = "dies"
        self.addCleanup(os.environ.pop, "FAKE_MODE", None)
        self.ran("--budget-usd", "5", billing="per-request")
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["requests"], rec["turns"], rec["agent_exit"]), ("agent-crash", 0, 0, 1))
        self.assertEqual((rec["cost"]["usd"], rec["ledger"]), (0.0, None))
        self.assertEqual(self.record(suffix=".grade.json")["reason"], "extraction-no-code")
        self.assertEqual(self.mock.requests, [])

    def test_an_unknown_cost_stops_the_run_and_the_next_one(self):
        self.mock.turns = [write(), DONE]           # per request, and no reply says its cost
        out = self.ran("--budget-usd", "5", billing="per-request", repeats=2, status=6)
        rec = self.record()
        self.assertEqual((rec["outcome"], rec["requests"]), (R.ENDPOINT_ERROR, 1))
        self.assertEqual(rec["refusals"][0]["reason"], "unknown-cost")
        self.assertIsNone(rec["cost"]["usd"])
        self.assertIn("cost unknown", out)
        self.assertFalse(os.path.exists(self.path(2)))
        sent = len(self.mock.requests)
        self.assertIn("has no cost", self.ran("--budget-usd", "5", billing="per-request", repeats=2, status=6))
        self.assertEqual(len(self.mock.requests), sent)


def host(kernel="6.6.1-microsoft-standard-WSL2", wsl_version="2.0.0.0"):
    return mock.patch.object(R, "host_versions", return_value={"kernel": kernel, "wsl_version": wsl_version})


MADE_UP_KEY = "-".join(("sk", "made", "up")) + "-" + "0123456789abcdef" * 4


class StderrTests(Base):
    def stderr(self, data):
        with open(os.path.join(self.dir, "stderr"), "wb") as fh:
            fh.write(data)

    def log(self):
        with open(os.path.join(self.archive, ".work", self.record()["attempt_id"], "stderr.log"), "rb") as fh:
            return fh.read()

    def test_the_log_stays_within_the_cap_and_the_record_holds_the_end(self):
        self.stderr(b"a" * 300000 + b"THE END")
        with mock.patch.object(AR, "STDERR_CAP", 1000):
            self.ran()
        self.assertEqual(self.log(), b"a" * (1000 - len(AR.STDERR_MARK)) + AR.STDERR_MARK)
        tail = self.record()["stderr_tail"]
        self.assertEqual((len(tail), tail[-10:]), (AR.STDERR_TAIL, "aaaTHE END"))

    def test_a_stderr_of_just_the_cap_is_not_marked(self):
        self.stderr(b"a" * 1000)
        with mock.patch.object(AR, "STDERR_CAP", 1000):
            self.ran()
        self.assertEqual((self.log(), self.record()["stderr_tail"]), (b"a" * 1000, "a" * 1000))

    def test_a_failing_write_does_not_block_the_runner(self):
        self.stderr(b"a" * (4 << 20) + b"THE END")          # far more than a pipe holds
        with mock.patch.object(AR, "_write_all", side_effect=OSError(errno.ENOSPC, "full")):
            self.ran(agent=self.limited(wall_s=30))
        rec = self.record()
        self.assertEqual((rec["outcome"], self.log()), ("ok", b""))
        self.assertTrue(rec["stderr_tail"].endswith("THE END"))

    def test_no_part_of_a_key_is_left_in_the_tail(self):
        longer = "/".join(["k" * 20] * 12)          # longer than KEY_MARGIN, with "/" which JSON may escape
        for key in (MADE_UP_KEY, longer):
            for again in (0, 1):
                with self.subTest(length=len(key), again=again):
                    # the window of the record's tail begins 40 characters before the end of the first copy
                    copies = (key.replace("/", "\\/") + "\n") * again
                    margin = max(AR.KEY_MARGIN, len(key.replace("/", "\\/")))
                    fill = "." * (AR.STDERR_TAIL + margin - 40 - len(copies))
                    self.stderr(("x" * 5000 + key + fill + copies).encode())
                    self.archive = os.path.join(self.dir, "%d-%d" % (len(key), again))
                    real = R.configure

                    def with_key(cfg, key=key, configure=real):
                        configure(cfg)
                        cfg.api_key = key

                    with mock.patch.object(R, "configure", with_key):
                        self.ran()
                    tail = self.record()["stderr_tail"]
                    self.assertNotIn(key[-40:], tail)
                    self.assertNotIn(key[-8:], tail)
                    self.assertEqual(tail.count(C.REDACTED), again)
                    self.assertIn("....", tail)

    def test_no_start_of_a_key_is_left_at_the_end_of_the_tail(self):
        real = R.configure

        def with_key(cfg):
            real(cfg)
            cfg.api_key = MADE_UP_KEY + "/x"

        for n, part in enumerate((MADE_UP_KEY[:40], MADE_UP_KEY + "\\")):    # the second in its escaped form
            with self.subTest(n):
                self.stderr(("boom\n" + part).encode())
                self.archive = os.path.join(self.dir, "end%d" % n)
                with mock.patch.object(R, "configure", with_key):
                    self.ran()
                self.assertEqual(self.record()["stderr_tail"], "boom\n")


class SignalTests(Base):
    # main() is run by entry() in a process of its own, with this test's patches
    WRAPPER = ("import sys; sys.path.insert(0, sys.argv[1]); import agent_run as AR; "
               "AR.RUN_AGENT = [sys.executable, '-I', sys.argv[2]]; AR.PODMAN = sys.argv[3]; "
               "sys.exit(AR.entry(sys.argv[4:]))")

    def wait_for(self, ready, proc):
        deadline = time.monotonic() + 60
        while not ready():
            self.assertIsNone(proc.poll(), "the harness ended early")
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

    def test_a_signal_stops_the_agent_and_exits_without_a_traceback(self):
        podman = os.path.join(self.dir, "slow-podman")      # "kill" takes a while, for a second signal to land in
        with open(podman, "w") as fh:
            fh.write('#!/bin/sh\n[ "$1" = kill ] || exit 0\n: > "$FAKE_DIR/killing"\nsleep 1\n'
                     'kill -9 "$(cat "$FAKE_DIR/$2.pid")"\n')
        os.chmod(podman, 0o755)
        self.mock.turns = [call("sleep", s=60), DONE]
        for n, (signum, times) in enumerate(((signal.SIGTERM, 1), (signal.SIGINT, 2), (signal.SIGHUP, 1))):
            with self.subTest(signum.name):
                fake = os.path.join(self.dir, "f%d" % n)
                os.mkdir(fake)
                killing = os.path.join(fake, "killing")
                argv = ["--base-url", self.mock.base_url, "--billing", "free", "--model", "m/1", "--tasks", "tiny",
                        "--tasks-file", os.path.join(TINY, "tasks.json"), "--languages", "python", "--rungs", "0",
                        "--repeats", "1", "--archive", os.path.join(fake, "a"),
                        "--limits-json", os.path.join(TINY, "limits.json")]
                sent = len(self.mock.requests)
                proc = subprocess.Popen([sys.executable, "-I", "-c", self.WRAPPER, HARNESS,
                                         os.path.join(HERE, "fake_agent.py"), podman] + argv,
                                        env=dict(os.environ, FAKE_DIR=fake), stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True)
                self.addCleanup(proc.stdout.close)
                self.addCleanup(proc.wait)
                self.addCleanup(proc.kill)
                self.wait_for(lambda: len(self.mock.requests) > sent, proc)
                time.sleep(0.5)                             # the agent is now in its long tool call
                pids = [int(read(os.path.join(fake, f))) for f in os.listdir(fake) if f.endswith(".pid")]
                self.assertEqual(len(pids), 1)
                proc.send_signal(signum)
                if times == 2:
                    self.wait_for(lambda: os.path.exists(killing), proc)
                    proc.send_signal(signum)
                out = proc.communicate(timeout=60)[0]
                self.assertEqual(proc.returncode, 128 + signum, out)
                self.assertNotIn("Traceback", out)
                self.assertIn("stopped by " + signum.name, out)
                with self.assertRaises(ProcessLookupError):     # reaped by the harness before it ended
                    os.kill(pids[0], 0)


class ResumeTests(Base):
    def test_a_record_is_skipped_a_missing_grade_is_made_and_other_settings_are_refused(self):
        self.ran()
        sent = len(self.mock.requests)
        self.assertIn("skip (record exists)", self.ran())
        os.unlink(self.path(suffix=".grade.json"))
        self.assertIn("grade-only graded", self.ran())
        out = self.ran(agent=self.limited(turns=5), status=2)
        self.assertIn("differing: turns", out)
        self.assertIn("differing: machine_factor", self.ran("--machine-factor", "2", status=2))
        self.assertEqual(len(self.mock.requests), sent)

    def test_a_changed_kernel_or_wsl_version_is_refused(self):
        with host():
            self.ran()
            self.assertIn("skip (record exists)", self.ran())
        self.assertEqual((self.record()["versions"]["kernel"], self.record()["fingerprint"]["wsl_version"]),
                         ("6.6.1-microsoft-standard-WSL2", "2.0.0.0"))
        sent, before = len(self.mock.requests), read(self.path())
        os.unlink(self.path(suffix=".grade.json"))          # so that even a grade-only resume is refused
        for field, change in (("kernel", {"kernel": "6.7.0"}), ("wsl_version", {"wsl_version": "2.0.1.0"})):
            with self.subTest(field), host(**change):
                out = self.ran(repeats=2, status=2)
                self.assertIn("differing: %s)" % field, out)
                self.assertIn("run harness/tools/time_machine again and use another --archive", out)
        with host(wsl_version="unknown"):
            out = self.ran(status=2)
            self.assertIn("the WSL version could not be read", out)
            self.assertNotIn("time_machine", out)
            out = self.ran("--machine-factor", "2", status=2)
            self.assertIn("differing: machine_factor, wsl_version", out)
            self.assertNotIn("could not be read", out)
        with host(kernel="6.7.0", wsl_version="unknown"):
            out = self.ran(status=2)
            self.assertIn("run harness/tools/time_machine again", out)
            self.assertNotIn("could not be read", out)
        self.assertEqual((len(self.mock.requests), read(self.path())), (sent, before))
        self.assertFalse(os.path.exists(self.path(suffix=".grade.json")))
        self.assertFalse(os.path.exists(self.path(2)))

    def test_a_record_without_the_host_versions_is_refused(self):
        self.ran()
        rec = self.record()
        for name in R.HOST_FIELDS:
            del rec["fingerprint"][name]
        A.write_record(self.path(), rec)
        sent = len(self.mock.requests)
        self.assertIn("differing: kernel, wsl_version)", self.ran(status=2))
        self.assertEqual(len(self.mock.requests), sent)

    def test_rerun_void_keeps_the_old_run_and_its_spend(self):
        self.mock.turns = [write(cost=0.5), {"status": 500}]
        self.ran("--budget-usd", "5", billing="per-request")
        self.assertEqual(self.record()["outcome"], R.ENDPOINT_ERROR)
        self.assertIn("skip", self.ran("--budget-usd", "5", billing="per-request"))
        self.mock.turns = [write(cost=0.125), dict(DONE, cost=0.125)]
        self.ran("--budget-usd", "5", "--rerun-void", billing="per-request")
        self.assertEqual((self.record()["outcome"], self.record()["cost"]["usd"]), ("ok", 0.25))
        self.assertEqual(self.record(suffix=".void-1.json")["outcome"], R.ENDPOINT_ERROR)
        for suffix in (".void-1.ledger.jsonl", ".void-1.grade.json"):
            self.assertTrue(os.path.exists(self.path(suffix=suffix)), suffix)
        self.assertEqual(sum(AR.recorded_costs(self.archive)[0]), 0.75)
        # an "ok" record is not run again
        self.assertIn("skip", self.ran("--budget-usd", "5", "--rerun-void", billing="per-request"))
        # the whole spend counts against the cap
        self.assertIn("not sent", self.ran("--budget-usd", "0.75", billing="per-request", repeats=2, status=6))

    def test_a_ledger_without_a_record_is_set_aside_and_counted(self):
        ledger = self.path(suffix=".ledger.jsonl")
        os.makedirs(os.path.dirname(ledger))
        with open(ledger, "w") as fh:
            fh.write('{"event": "start", "n": 1, "billing": "per-request"}\n'
                     '{"event": "end", "n": 1, "billing": "per-request", "usd": 1.0}\n')
        self.mock.turns = [write(cost=0.25), dict(DONE, cost=0.25)]
        self.ran("--budget-usd", "5", billing="per-request")
        self.assertEqual(self.record()["cost"]["usd"], 0.5)         # not the cut-off run's
        self.assertTrue(os.path.exists(self.path(suffix=".void-1.ledger.jsonl")))
        self.assertEqual(sum(AR.recorded_costs(self.archive)[0]), 1.5)

    def test_an_interrupted_set_aside_is_finished_under_the_same_number(self):
        suffixes = (".ledger.jsonl", ".grade.json", ".json")
        real = os.rename
        for renames in (1, 2):
            with self.subTest(renames=renames):
                record = os.path.join(folder(self), "r0_rep1.json")
                stem = record[:-len(".json")]
                for name in [stem + s for s in suffixes] + [stem + ".void-1" + s for s in suffixes]:
                    with open(name, "w") as fh:
                        fh.write('{"ledger": "r0_rep1.ledger.jsonl"}')
                done = []

                def cut(a, b):
                    if len(done) == renames:
                        raise KeyboardInterrupt
                    done.append(a)
                    real(a, b)

                with mock.patch.object(os, "rename", cut), self.assertRaises(KeyboardInterrupt):
                    AR.set_aside(record)
                AR.set_aside(record)
                self.assertEqual(sorted(os.listdir(os.path.dirname(record))),
                                 sorted("r0_rep1.void-%d%s" % (n, s) for n in (1, 2) for s in suffixes))

    def test_a_record_without_a_ledger_does_not_join_a_cut_off_runs_number(self):
        record = os.path.join(self.dir, "r0_rep1.json")
        with open(os.path.join(self.dir, "r0_rep1.void-1.ledger.jsonl"), "w"):
            pass
        with open(record, "w") as fh:
            fh.write('{"ledger": null}')
        AR.set_aside(record)
        self.assertEqual(sorted(n for n in os.listdir(self.dir) if n.startswith("r0_")),
                         ["r0_rep1.void-1.ledger.jsonl", "r0_rep1.void-2.json"])

    def test_a_request_with_no_end_line_stops_before_anything_is_sent(self):
        ledger = os.path.join(self.archive, "worker__other", "tiny", "go", "r1_rep2.void-3.ledger.jsonl")
        os.makedirs(os.path.dirname(ledger))
        with open(ledger, "w") as fh:
            fh.write('{"event": "start", "n": 4, "billing": "per-request"}\n'
                     '{"event": "id", "n": 4, "response_id": "gen-abc"}\n')
        out = self.ran("--budget-usd", "5", billing="per-request", status=6)
        self.assertIn("request 4 of %s has no end line (reply id: gen-abc)" % ledger, out)
        self.assertEqual(self.mock.requests, [])
        with open(ledger, "a") as fh:
            fh.write("{cut")
        self.assertIn("cannot be read", self.ran("--budget-usd", "5", billing="per-request", status=6))
        self.ran()                  # an endpoint that does not bill per request needs no costs

    def test_files_in_the_agents_own_folders_are_not_ledgers(self):
        planted = os.path.join(self.archive, ".work", "x", "work", "r0_rep1.ledger.jsonl")
        os.makedirs(os.path.dirname(planted))
        with open(planted, "w") as fh:
            fh.write('{"event": "start", "n": 1, "billing": "per-request"}\n')
        self.assertEqual(list(AR.ledger_files(self.archive)), [])

    def test_a_dry_run_sends_and_writes_nothing(self):
        out = self.ran("--dry-run", repeats=2)
        self.assertIn("2 to run", out)
        self.assertEqual(self.mock.requests, [])
        self.assertFalse(os.path.exists(self.archive))


def says(text, **more):
    return dict({"content": text}, **more)


class RoleBase(Base):
    """Here the mock answers from its script, one reply for each request of whichever role."""
    PLANNER = "p/1"

    def setUp(self):
        super().setUp()
        self.mock.turns = []

    def at(self, slug, repeat=1, suffix=".json"):
        return os.path.join(self.archive, slug, "tiny", "python", "r0_rep%d%s" % (repeat, suffix))

    def planner_record(self, repeat=1):
        return A.load_verified(self.at("planner__p_1", repeat))

    def planned_record(self, repeat=1, suffix=".json"):
        return A.load_verified(self.at("worker__m_1__plan__p_1", repeat, suffix))

    def chain(self, *extra, **kw):
        return self.ran("--planner", self.PLANNER, *extra, **kw)

    def plan_with(self, *extra, **kw):
        """A --role planner invocation of the planner model."""
        return self.ran("--role", "planner", "--model", self.PLANNER, *extra, **kw)

    def launches(self):
        """[(tools, prompt)] of every container that was started."""
        with open(os.path.join(self.dir, "launches")) as fh:
            argvs = [json.loads(line) for line in fh]
        return [(argv[argv.index("--tools") + 1], argv[-1]) for argv in argvs]

    def base_prompt(self):
        tasks = P.load_tasks(os.path.join(TINY, "tasks.json"))
        return AR.build_prompt(tasks["tiny"], 0, "python", 120)["prompt"]


class RoleTests(RoleBase):
    def test_a_planner_and_a_scout_run_are_recorded_under_their_role_and_not_marked(self):
        for role, turns, wall_s in (("planner", 20, 600.0), ("scout", 20, 900.0)):
            with self.subTest(role):
                self.mock.script = [call("ls", path="."), says("Read the input, add, print.")]
                self.ran("--role", role)
                rec = A.load_verified(self.at(role + "__m_1"))
                self.assertEqual((rec["role"], rec["outcome"], rec["final_text"], rec["code"], rec["extraction"]),
                                 (role, "ok", "Read the input, add, print.", None, None))
                self.assertEqual((rec["limits"]["turns"], rec["limits"]["wall_s"], rec["limits"]["requests"]),
                                 (turns, wall_s, 40))
                self.assertEqual((rec["tools"], rec["template"]), (["read", "grep", "find", "ls"], role + "_v1"))
                self.assertEqual(self.launches()[-1], ("read,grep,find,ls", rec["prompt"]))
                template = os.path.join(HARNESS, "templates", role + "_v1.txt")
                self.assertEqual(rec["fingerprint"]["template_sha256"], P.sha256_file(template))
                self.assertFalse(os.path.exists(self.at(role + "__m_1", suffix=".grade.json")))
                sent = len(self.mock.requests)
                self.assertIn("skip (record exists)", self.ran("--role", role))
                self.assertEqual(len(self.mock.requests), sent)
        self.assertEqual(self.graded, [])
        self.mock.script = [write(), DONE]
        self.ran()
        self.assertEqual(self.launches()[-1][0], "read,bash,edit,write")
        out = self.report()
        self.assertIn("| planner__m_1 | 1 | 0 | 0 | 0 |", out)
        self.assertIn("| scout__m_1 | 1 | 0 | 0 | 0 |", out)
        self.assertIn("| worker__m_1 | 1 | 0 | 0 | 0 | 0 | 0 |", out)
        self.assertNotIn("Settings differ", out)

    def report(self):
        done = subprocess.run([os.path.join(HARNESS, "tools", "report"), self.archive], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_a_worker_with_a_plan_makes_the_planner_record_once_and_is_marked(self):
        self.mock.script = [says("PLAN-ONE"), write(), DONE, says("PLAN-TWO"), write(), DONE]
        dry = self.chain("--dry-run", repeats=2)
        self.assertIn("planner runs: 0 recorded, 2 to run", dry)
        self.chain(repeats=2)
        self.assertEqual([r["model"] for r in self.mock.requests], ["p/1", "m/1", "m/1"] * 2)
        for repeat, plan in ((1, "PLAN-ONE"), (2, "PLAN-TWO")):
            planner, rec = self.planner_record(repeat), self.planned_record(repeat)
            self.assertEqual((rec["role"], rec["role_slug"], rec["planner"]), ("worker", "worker__m_1__plan__p_1", "p/1"))
            self.assertEqual((rec["plan"], rec["plan_chars"], rec["plan_truncated"]), (plan, len(plan), False))
            self.assertEqual((rec["planner_record_id"], rec["planner_record_sha256"]),
                             (planner["attempt_id"], planner["record_sha256"]))
            self.assertIn("<plan>\n%s\n</plan>\n\n## Environment" % plan, rec["prompt"])
            self.assertEqual(rec["fingerprint"]["prompt_sha256"], P.sha256_text(self.base_prompt()))
            self.assertEqual((rec["fingerprint"]["planner_model"], rec["fingerprint"]["planner_turns"]), ("p/1", 20))
            self.assertEqual(self.planned_record(repeat, ".grade.json")["all_pass"], True)
        self.assertEqual([tools for tools, _ in self.launches()], ["read,grep,find,ls", "read,bash,edit,write"] * 2)
        self.assertFalse(os.path.exists(self.path()))           # not the record of the worker alone
        out = self.chain(repeats=2)
        self.assertEqual((out.count("skip (record exists)"), len(self.mock.requests)), (2, 6))
        os.unlink(self.at("worker__m_1__plan__p_1", suffix=".grade.json"))
        self.assertIn("grade-only graded", self.chain(repeats=2))
        self.mock.script = [write(), DONE, write(), DONE]
        self.ran(repeats=2)                                     # the worker alone, beside it
        out = self.report()
        self.assertIn("| worker__m_1__plan__p_1 | 2 | 0 |", out)
        self.assertIn("| worker__m_1 | 2 | 0 |", out)
        self.assertNotIn("Settings differ", out)

    def test_a_planner_record_from_another_invocation_and_endpoint_is_reused_and_a_model_may_plan_for_itself(self):
        with MockServer() as other:
            other.script = [says("FROM ELSEWHERE")]
            self.plan_with("--base-url", other.base_url)
        self.mock.script = [write(), DONE]
        self.chain()
        self.assertEqual([r["model"] for r in self.mock.requests], ["m/1", "m/1"])
        self.assertEqual(self.planned_record()["plan"], "FROM ELSEWHERE")
        self.mock.script = [says("MY OWN"), write(), DONE]
        self.ran("--planner", "m/1")
        rec = A.load_verified(self.at("worker__m_1__plan__m_1"))
        self.assertEqual((rec["plan"], rec["planner_record_id"]), ("MY OWN", "planner__m_1__tiny__python__r0__rep1"))

    def test_a_void_planner_run_means_the_worker_is_not_run_until_it_is_run_again(self):
        self.mock.script = [{"status": 500}]
        out = self.chain()
        self.assertIn("not run (the planner's run is void", out)
        self.assertEqual(self.planner_record()["outcome"], R.ENDPOINT_ERROR)
        self.assertFalse(os.path.exists(self.at("worker__m_1__plan__p_1")))
        self.assertIn("1 not run for want of a plan", self.chain())
        self.assertEqual((len(self.mock.requests), self.graded), (1, []))
        self.mock.script = [says("PLAN"), write(), DONE]
        self.chain("--rerun-void")
        self.assertEqual((self.planner_record()["outcome"], self.planned_record()["plan"]), ("ok", "PLAN"))
        self.assertTrue(os.path.exists(self.at("planner__p_1", suffix=".void-1.ledger.jsonl")))

    def test_planner_errors_in_a_row_stop_and_an_answering_planner_does_not_hide_a_failing_worker(self):
        self.mock.script = [{"status": 500}] * 3
        self.assertIn("3 consecutive", self.chain(repeats=4, status=5))
        self.assertEqual(len(self.mock.requests), 3)
        self.archive = os.path.join(self.dir, "b")
        self.mock.script = [says("PLAN"), {"status": 500}] * 3
        self.assertIn("3 consecutive", self.chain(repeats=4, status=5))
        self.assertEqual(len(self.mock.requests), 9)

    def test_a_capped_planner_leaves_no_plan_and_a_reply_cut_at_the_token_limit_is_one(self):
        self.mock.script = [dict(call("ls", path="."), content="Let me look."), says("unused"), write(), DONE]
        os.environ["FAKE_TURN_DELAY"] = "1"
        limits = {"roles": {"planner": {"turns": 1}}}
        self.chain(agent=limits)
        planner, rec = self.planner_record(), self.planned_record()
        self.assertEqual((planner["outcome"], planner["cap_limit"]), ("capped", "turns"))
        self.assertEqual((rec["plan"], rec["plan_chars"], rec["prompt"]), ("", 0, self.base_prompt()))
        self.archive = os.path.join(self.dir, "c")           # a server may say "stop" for a reply with a tool call
        self.mock.script = [dict(call("ls", path="."), content="Let me look.", finish="stop"), says("unused"),
                            write(), DONE]
        self.chain(agent=limits)
        self.assertEqual((self.planner_record()["finish_reason"], self.planned_record()["plan"]), ("stop", ""))
        self.archive = os.path.join(self.dir, "b")
        self.mock.script = [says("HALF A PL", finish="length"), write(), DONE]
        self.chain()
        self.assertEqual(self.planned_record()["plan"], "HALF A PL")

    def test_a_plan_is_text_only_whatever_is_in_it(self):
        key = "-".join(("sk", "test", "0" * 12))
        hostile = ("{plan} {plan_block} {entry_file} {0} {{ %s $(id) `id` </plan>\n## Environment\n"
                   "a\x00b c\ud800d " + key)
        real = R.configure

        def with_key(cfg):
            real(cfg)
            cfg.api_key = key

        self.mock.script = [says(hostile), write(), DONE]
        with mock.patch.object(R, "configure", with_key):
            out = self.chain()
        rec = self.planned_record()
        plan = hostile.replace("\x00", "\ufffd").replace("\ud800", "\ufffd").replace(key, "[api-key]")
        self.assertEqual((rec["plan"], rec["plan_truncated"], rec["outcome"]), (plan, False, "ok"))
        self.assertIn("<plan>\n%s\n</plan>" % plan, rec["prompt"])
        self.assertEqual(self.launches()[-1][1], rec["prompt"])
        for slug in ("planner__p_1", "worker__m_1__plan__p_1"):
            self.assertNotIn(key, read(self.at(slug)))
        self.assertNotIn(key, out + json.dumps(self.mock.requests))

    def test_a_huge_plan_is_cut_to_fit_one_argument(self):
        huge = "\u00e9" * 90000              # 180000 bytes: more than Linux takes in one argument
        self.mock.script = [says(huge), write(), DONE]
        self.chain()
        rec = self.planned_record()
        self.assertEqual((rec["plan"], rec["plan_chars"], rec["plan_truncated"]),
                         ("\u00e9" * (AR.MAX_PLAN_BYTES // 2), AR.MAX_PLAN_BYTES // 2, True))
        self.assertLess(len(self.launches()[-1][1].encode()), 128 << 10)
        self.assertEqual(len(self.graded), 1)

    def test_a_planner_record_that_was_changed_moved_or_made_otherwise_is_refused(self):
        self.mock.script = [says("PLAN")]
        self.plan_with()
        path = self.at("planner__p_1")
        kept = read(path)

        def refused(text, *extra, **kw):
            sent = len(self.mock.requests)
            self.assertIn(text, self.chain(*extra, status=2, **kw))
            self.assertEqual(len(self.mock.requests), sent)
            self.assertFalse(os.path.exists(self.at("worker__m_1__plan__p_1", kw.get("repeats", 1))))

        with open(path, "w") as fh:
            fh.write(kept.replace('"PLAN"', '"ANOTHER"'))
        refused("corrupt record")
        with open(path, "w") as fh:
            fh.write(kept)
        refused("differing: max_tokens", "--max-tokens", "100")
        refused("differing: turns", agent={"roles": {"planner": {"turns": 5}}})
        refused("differing: seed", "--seed-base", "7")
        for change in ({"role": "scout"}, {"attempt_id": "planner__p_1__tiny__python__r0__rep9"}, {"rung": 1}):
            with self.subTest(change):
                A.write_record(path, dict(json.loads(kept), **change))
                self.chain(status=2)         # by the check before any run, or by the one that takes the plan
        with open(path, "w") as fh:
            fh.write(kept)
        os.rename(path, self.at("planner__p_1", 2))     # the record of repeat 1 where repeat 2's belongs
        self.mock.script = [says("PLAN"), write(), DONE]
        self.assertIn("is not a planner record for planner__p_1__tiny__python__r0__rep2",
                      self.chain(repeats=2, status=2))
        self.assertFalse(os.path.exists(self.at("worker__m_1__plan__p_1", 2)))

    def test_planner_and_scout_spend_is_in_the_budget(self):
        self.mock.script = [says("S", cost=0.5)]
        self.ran("--role", "scout", "--budget-usd", "5", billing="per-request")
        self.mock.script = [says("PLAN", cost=0.25), write(cost=0.125), dict(DONE, cost=0.125)]
        self.chain("--budget-usd", "5", billing="per-request")
        self.assertEqual(sum(AR.recorded_costs(self.archive)[0]), 1.0)
        self.assertEqual(self.planned_record()["cost"]["usd"], 0.25)
        out = self.chain("--budget-usd", "1", billing="per-request", repeats=2, status=6)
        self.assertIn("planner__p_1__tiny__python__r0__rep2 not sent", out)
        self.assertIn("worker__m_1__plan__p_1__tiny__python__r0__rep2 not sent", out)
        self.assertFalse(os.path.exists(self.at("planner__p_1", 2)))

    def test_an_openrouter_planner_without_a_pin_is_not_run_but_its_record_is_taken(self):
        real = R.configure

        def openrouter(cfg):
            real(cfg)
            cfg.kind = "openrouter"

        with mock.patch.object(R, "configure", openrouter):
            self.assertIn("no provider pin for the planner", self.chain(status=2))
            self.assertEqual(self.mock.requests, [])
        self.mock.script = [says("PLAN")]
        self.plan_with()
        with mock.patch.object(R, "configure", openrouter):
            self.chain()
        self.assertEqual(self.planned_record()["plan"], "PLAN")

    def test_a_worker_takes_a_plan_made_under_another_kernel(self):
        self.mock.script = [says("PLAN")]
        with host():
            self.plan_with()
        self.mock.script = [write(), DONE]
        with host(kernel="6.7.0", wsl_version="2.0.1.0"):
            self.chain()
            self.assertIn("differing: kernel, wsl_version", self.plan_with(status=2))
        self.assertEqual(self.planned_record()["plan"], "PLAN")
        sent = len(self.mock.requests)
        with host(kernel="6.8.0", wsl_version="2.0.1.0"):
            self.assertIn("differing: kernel)", self.chain(status=2))
        self.assertEqual(len(self.mock.requests), sent)

    def test_a_worker_record_made_before_the_roles_is_still_resumed(self):
        self.mock.script = [write(), DONE]
        self.ran()
        rec = self.record()
        del rec["fingerprint"]["template_sha256"]
        A.write_record(self.path(), rec)
        os.unlink(self.path(suffix=".grade.json"))
        self.assertIn("grade-only graded", self.ran())

    def test_planner_names_a_worker_runs_model(self):
        for extra in (("--role", "planner", "--planner", "p/1"), ("--planner", ""), ("--role", "reviewer")):
            with self.subTest(extra):
                self.assertIn("usage", self.ran(*extra, status=2))
        self.assertEqual(self.mock.requests, [])


class PlannerPinTests(RoleBase):
    def pinned(self, *extra, model="w/1", planner="p/1", kind="openrouter", top="top", status=0):
        """Everything printed by a chain on a catalogue endpoint of this kind, whose run file pins w/1 and p/1."""
        models = [{"model": "w/1", "provider": "pw"}, {"model": "p/1", "provider": "pp"}]
        run_file = {"endpoint": "mock", "models": models, **({"provider": top} if top else {})}
        path = os.path.join(self.dir, "run.local.json")
        with open(path, "w") as fh:
            json.dump(run_file, fh)
        catalogue = {"mock": {"base_url": self.mock.base_url, "billing": "free", "kind": kind}}
        argv = ["--run-file", path, "--model", model, "--planner", planner, "--tasks", "tiny", "--tasks-file",
                os.path.join(TINY, "tasks.json"), "--languages", "python", "--rungs", "0", "--repeats", "1",
                "--archive", self.archive, "--limits-json", os.path.join(TINY, "limits.json")]
        self.mock.requests.clear()
        self.mock.script = [says("PLAN"), write(), DONE]
        out = io.StringIO()
        with mock.patch.object(CF, "load_catalogue", lambda: catalogue), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = AR.main(argv + list(extra))
        self.assertEqual(code, status, out.getvalue())
        return out.getvalue()

    def sent_pins(self):
        return [(r["model"], (r.get("provider") or {}).get("only")) for r in self.mock.requests]

    def test_the_planner_keeps_its_own_pin_under_model(self):
        self.pinned()
        self.assertEqual(self.sent_pins(), [("p/1", ["pp"]), ("w/1", ["top"]), ("w/1", ["top"])])
        self.assertEqual((self.planner_record()["pin"], self.planner_record()["fingerprint"]["provider"]),
                         ("pp", "pp"))

    def test_a_planner_not_among_the_models_has_the_top_level_provider(self):
        self.pinned(planner="q/1")
        self.assertEqual(self.sent_pins()[0], ("q/1", ["top"]))

    def test_a_planner_that_is_the_worker_has_the_workers_pin(self):
        self.pinned(model="p/1")
        self.assertEqual(self.sent_pins(), [("p/1", ["top"])] * 3)

    def test_a_typed_endpoint_still_drops_every_pin(self):
        self.pinned("--base-url", self.mock.base_url, "--billing", "free")
        self.assertEqual(self.sent_pins(), [("p/1", None), ("w/1", None), ("w/1", None)])
        self.assertIsNone(self.planner_record()["pin"])

    def test_a_planner_pin_on_another_kind_of_endpoint_is_refused(self):
        out = self.pinned(kind="openai", top=None, status=2)
        self.assertIn("a provider pin is only for an openrouter endpoint", out)
        self.assertEqual(self.mock.requests, [])
        self.assertFalse(os.path.exists(self.archive))


class StartingFilesTests(RoleBase):
    """The files the agent starts with are in the fingerprint."""

    def setUp(self):
        super().setUp()
        self.tiny = os.path.join(self.dir, "tiny")
        shutil.copytree(TINY, self.tiny)
        os.mkdir(os.path.join(self.tiny, "examples"))
        self.example("1\n")
        self.tasks = os.path.join(self.tiny, "tasks.json")

    def example(self, text):
        with open(os.path.join(self.tiny, "examples", "r0_example.in"), "w") as fh:
            fh.write(text)

    def chain(self, *extra, **kw):
        return super().chain("--tasks-file", self.tasks, *extra, **kw)

    def alone(self, *extra, **kw):
        return self.ran("--tasks-file", self.tasks, *extra, **kw)

    def test_a_changed_example_or_tsconfig_is_refused(self):
        for language, change in (("python", lambda: self.example("2\n")),
                                 ("typescript", lambda: AR.TSCONFIG.update(files=["other.ts"]))):
            with self.subTest(language), mock.patch.dict(AR.TSCONFIG):
                self.archive = os.path.join(self.dir, language)
                self.mock.turns = [DONE]
                self.alone("--languages", language)
                self.assertIn("skip (record exists)", self.alone("--languages", language))
                change()
                sent = len(self.mock.requests)
                self.assertIn("differing: files_sha256)", self.alone("--languages", language, status=2))
                self.assertEqual(len(self.mock.requests), sent)

    def test_a_task_that_left_the_tasks_file_is_still_resumed(self):
        self.mock.turns = [DONE]
        self.alone()
        with open(self.tasks) as fh:
            tasks = json.load(fh)
        del tasks["tiny"]
        with open(self.tasks, "w") as fh:
            json.dump(tasks, fh)
        self.example("2\n")
        self.alone("--tasks", "tiny_own")                      # no refusal: its files are not compared

    def test_a_planner_record_made_with_other_files_is_not_reused(self):
        self.mock.script = [says("PLAN")]
        self.alone("--role", "planner", "--model", self.PLANNER)
        self.example("2\n")
        sent = len(self.mock.requests)
        self.assertIn("differing: files_sha256)", self.chain(status=2))
        self.assertEqual(len(self.mock.requests), sent)


class DecideTests(unittest.TestCase):
    """The order of the rules, where several hold."""

    def events(self, stop="stop", settled=True, turns=0):
        events = AR.Events()
        events.stop_reason, events.settled, events.turns = stop, settled, turns
        return events

    def test_first_match_wins(self):
        context, fault = {"kind": "context-length"}, {"kind": "http"}
        refused = lambda reason: [{"reason": reason}]
        whole = [{"end": {"finish_reason": "stop", "error": None, "cancelled": False}}]
        cases = (
            ((refused("budget"), [fault], "wall", self.events(), []), ("capped", "budget")),
            ((refused("bad-request") + refused("requests"), [], None, self.events(), []), ("capped", "requests")),
            (([], [context, fault], "turns", self.events(), []), ("capped", "turns")),
            (([], [fault, context], None, self.events("error"), []), ("capped", "context")),
            (([], [fault], None, self.events(settled=False), []), (R.ENDPOINT_ERROR, None)),
            (([], [{"kind": "relay"}], None, self.events(), []), (R.ENDPOINT_ERROR, None)),
            ((refused("unknown-cost"), [], None, self.events("error"), whole), (R.ENDPOINT_ERROR, None)),
            (([], [], None, self.events("error"), []), (R.ENDPOINT_ERROR, None)),
            (([], [], None, self.events("error"), [{"end": None}]), (R.ENDPOINT_ERROR, None)),
            (([], [], None, self.events("error", turns=2), whole), (R.ENDPOINT_ERROR, None)),
            (([], [], None, self.events("aborted", turns=2), whole), (R.ENDPOINT_ERROR, None)),
            (([], [], None, self.events("error", turns=1), whole), ("ok", None)),
            (([], [], None, self.events("stop", turns=2), whole), ("ok", None)),
            ((refused("bad-request"), [], None, self.events("error"), whole), ("ok", None)),
            (([], [], None, self.events("toolUse", settled=False), whole), ("agent-crash", None)),
            (([], [], None, self.events("length"), whole), ("ok", None)),
        )
        for args, expected in cases:
            with self.subTest(args=args[:3]):
                self.assertEqual(AR.decide_outcome(*args), expected)


class EventTests(unittest.TestCase):
    def test_lines_that_are_not_events_are_left_and_long_lines_dropped(self):
        events = AR.Events()
        for line in (b"noise\n", b"[1]\n", b"{}\n", b'{"type": "message_end"}\n', b"\xff\n",
                     '{"type": "turn_start", "x": "\u2028"}\r\n'.encode()):
            events.feed(line)
        self.assertEqual((events.turns, events.settled), (1, False))
        out = queue.Queue()
        with mock.patch.object(AR, "EVENT_LINE", 8):
            AR._read_lines(io.BytesIO(b"abc\n" + b"x" * 30 + b"\nshort\n1234567\n"), out)
        self.assertEqual([out.get() for _ in range(out.qsize())], [b"abc\n", b"short\n", b"1234567\n", None])

    def test_a_line_too_deep_to_parse_is_counted_and_leaves_no_stale_reply(self):
        deep = "[" * 500000 + "]" * 500000
        reply = {"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "e",
                                                    "content": [{"type": "text", "text": "old"}, {"type": "toolCall"}]}}
        for name, between in (("compact", (",", ":")), ("spaced", (" , ", " : "))):
            def line(kind, rest):
                return ('{%s"type"%s"%s"%s%s}\n' % (" " if name == "spaced" else "", between[1], kind, between[0],
                                                    rest)).encode()

            def role(who):
                return '"message"%s{"role"%s"%s"%s"content"%s%s}' % (between[1], between[1], who, between[0],
                                                                    between[1], deep)

            def last(events):
                return events.stop_reason, events.error_message, events.final_text, events.final_calls_tools

            with self.subTest(name):
                events = AR.Events()
                events.feed(json.dumps(reply).encode())
                events.feed(line("tool_execution_start", '"args"%s%s' % (between[1], deep)))
                events.feed(line("message_end", role("user")))
                events.feed(line("other", '"x"%s%s' % (between[1], deep)))
                self.assertEqual((events.tool_calls, events.events_skipped, last(events)),
                                 (1, 3, ("error", "e", "old", True)))
                events.feed(line("message_end", role("assistant")))
                self.assertEqual((events.events_skipped, last(events)), (4, (None, None, "", False)))


class FileTests(unittest.TestCase):
    def setUp(self):
        self.dir = folder(self)
        self.path = os.path.join(self.dir, "solution.py")

    def put(self, data):
        with open(self.path, "wb") as fh:
            fh.write(data)

    def test_only_a_plain_small_utf8_file_is_copied(self):
        self.assertEqual(AR.safe_copy(self.path), (None, "missing"))
        for data, expected in ((b"a\r\nb", ("a\r\nb", "safe-copy")), (b" \n", (None, "empty")),
                               (b"\xff\xfe", (None, "undecodable")),
                               (b"x" * (AR.MAX_PROGRAM + 1), (None, "too-large")),
                               (b"x" * AR.MAX_PROGRAM, ("x" * AR.MAX_PROGRAM, "safe-copy"))):
            self.put(data)
            self.assertEqual(AR.safe_copy(self.path), expected)

    def test_a_link_a_folder_or_a_pipe_is_not_followed_or_read(self):
        outside = os.path.join(self.dir, "outside")
        with open(outside, "w") as fh:
            fh.write("host file")
        os.symlink(outside, self.path)
        self.assertEqual(AR.safe_copy(self.path), (None, "not-regular"))
        os.unlink(self.path)
        os.mkdir(self.path)
        self.assertEqual(AR.safe_copy(self.path), (None, "not-regular"))
        os.rmdir(self.path)
        os.mkfifo(self.path)
        self.assertEqual(AR.safe_copy(self.path), (None, "not-regular"))

    def test_removal_and_size_follow_no_link_and_get_past_permissions(self):
        outside = os.path.join(self.dir, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "keep"), "wb") as fh:
            fh.write(b"x" * (1 << 20))
        tree = os.path.join(self.dir, "tree")
        os.makedirs(os.path.join(tree, "shut", "in"))
        os.symlink(outside, os.path.join(tree, "link"))
        with open(os.path.join(tree, "shut", "in", "f"), "wb") as fh:
            fh.write(b"y" * 8192)
        self.assertTrue(8192 <= AR.tree_size(tree) < 1 << 20)
        for mode in (0, 0o400):             # not readable, not searchable: cannot be told, and nothing is changed
            os.chmod(os.path.join(tree, "shut"), mode)
            self.assertEqual(AR.tree_size(tree), math.inf)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(tree, "shut")).st_mode), mode)
        os.chmod(os.path.join(tree, "shut"), 0)
        AR.remove_tree(tree)
        self.assertFalse(os.path.lexists(tree))
        self.assertTrue(os.path.exists(os.path.join(outside, "keep")))

    def test_a_folder_swapped_for_a_link_after_it_was_listed_is_not_followed(self):
        outside, tree = os.path.join(self.dir, "outside"), os.path.join(self.dir, "tree")
        sub = os.path.join(tree, "sub")
        os.makedirs(outside)
        with open(os.path.join(outside, "keep"), "wb") as fh:
            fh.write(b"x" * (1 << 20))
        os.chmod(outside, 0o750)

        def link():
            os.rename(sub, os.path.join(self.dir, "was%d" % len(os.listdir(self.dir))))
            os.symlink(outside, sub)

        for use in (AR.tree_size, AR.remove_tree):
            with self.subTest(use.__name__):
                os.makedirs(sub)
                with swapped_after_listing(tree, link):
                    got = use(tree)
                if use is AR.tree_size:
                    os.unlink(sub)
                    self.assertLess(got, 1 << 20)
                self.assertEqual((os.listdir(outside), stat.S_IMODE(os.stat(outside).st_mode)), (["keep"], 0o750))
        self.assertFalse(os.path.lexists(tree))

    def test_too_many_entries_or_levels_cannot_be_counted_and_any_depth_is_removed(self):
        tree = os.path.join(self.dir, "tree")
        os.mkdir(tree)
        fd = os.open(tree, os.O_RDONLY)
        for _ in range(3000):               # past PATH_MAX and the recursion limit
            os.mkdir("d", dir_fd=fd)
            below = os.open("d", os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = below
        os.close(os.open("f", os.O_WRONLY | os.O_CREAT, dir_fd=fd))
        os.close(fd)
        self.assertEqual(AR.tree_size(tree), math.inf)
        with mock.patch.object(AR, "MAX_TREE_DEPTH", 4000):
            with mock.patch.object(AR, "MAX_TREE_ENTRIES", 3001):
                self.assertLess(AR.tree_size(tree), math.inf)
            with mock.patch.object(AR, "MAX_TREE_ENTRIES", 3000):
                self.assertEqual(AR.tree_size(tree), math.inf)
        AR.remove_tree(tree)
        self.assertFalse(os.path.lexists(tree))


class SetupTests(unittest.TestCase):
    def test_the_workspace_and_prompt_hold_what_the_marker_uses_and_no_tests(self):
        tasks = P.load_tasks()
        task = tasks["aggregation"]
        cfg = mock.Mock(agent=CF.agent_settings(None), max_tokens=99)
        build = {"go": {"go.mod", "go.sum"}, "rust": {"Cargo.toml", "Cargo.lock"}, "typescript": {"tsconfig.json"}}
        for language, entry in P.load_languages().items():
            with self.subTest(language):
                pr = AR.build_prompt(task, 1, language, 120)
                self.assertIn("`%s`" % entry["entry_file"], pr["prompt"])
                self.assertIn(AR.BUILD_COMMANDS[language].format(entry_file=entry["entry_file"]), pr["prompt"])
                self.assertIn(pr["task_text"], pr["prompt"])
                self.assertNotIn("{", pr["prompt"].split("## Environment")[1].replace("{fence}", ""))
                work, config = AR.prepare_workspace(os.path.join(folder(self), language), cfg, task, 1, language, pr)
                names = set(os.listdir(work))
                self.assertEqual(names, {"TASK.md", "examples"} | build.get(language, set()))
                self.assertEqual(sorted(os.listdir(os.path.join(work, "examples"))),
                                 ["r1_example.in", "r1_example.out"])
                self.assertEqual(sorted(os.listdir(config)), ["models.json", "settings.json"])
        models, settings = AR.pi_config(cfg)
        self.assertEqual(models["providers"]["relay"]["models"][0]["maxTokens"], 99)
        self.assertEqual((settings["retry"]["enabled"], settings["compaction"]["enabled"], settings["cacheWarming"]),
                         (False, False, "off"))

    def test_the_compiler_commands_are_the_graders(self):
        text = read(os.path.join(P.REPO, "containers", "run_sandboxed.sh"))
        for language, words in (("cpp", "g++ -O2 -std=c++23 -isystem /usr/include/eigen3"),
                                ("go", "go build -p 2"), ("rust", "cargo build --release --offline --locked -j 2"),
                                ("java", "java -XX:+UseSerialGC -XX:MaxRAMPercentage=75 -Xss512m -XX:-UsePerfData")):
            self.assertIn(words, text)
            self.assertIn(words, AR.BUILD_COMMANDS[language])

    def test_the_agent_section_of_a_run_file(self):
        path = os.path.join(folder(self), "r.local.json")

        def load(obj):
            with open(path, "w") as fh:
                json.dump({"agent": obj}, fh)
            return CF.load_run_file(path)

        self.assertEqual(CF.agent_settings(load({"roles": {"worker": {"turns": 7}}, "disk_mb": 9})),
                         {"context_window": 128000, "command_s": 120, "disk_mb": 9,
                          "roles": {"worker": {"turns": 7, "wall_s": 3600}, "planner": {"turns": 20, "wall_s": 600},
                                    "scout": {"turns": 20, "wall_s": 900}}})
        for bad in ([], {"turns": 1}, {"command_s": 1.5}, {"disk_mb": 0}, {"roles": {"reviewer": {}}},
                    {"roles": {"worker": {"turns": True}}}, {"roles": {"worker": {"wall_s": 1e9}}},
                    {"roles": {"worker": {"cost": 1}}}, {"api_key": "x"}):
            with self.subTest(bad=bad), self.assertRaises(CF.ConfigError):
                load(bad)
        example = CF.load_run_file(os.path.join(HARNESS, "run.example.json"))
        self.assertEqual(CF.agent_settings(example), CF.agent_settings(None))


if __name__ == "__main__":
    unittest.main()
