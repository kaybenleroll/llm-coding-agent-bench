"""Harness tests (stdlib unittest, mock server only). Run: python3 -I harness/tests/test_harness.py
Work files go to .scratch/harness-tests/. The sandbox end-to-end test needs podman and the python image of the
current container version (containers/build python); it is skipped otherwise."""
import contextlib
import datetime
import functools
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
sys.path.insert(0, HARNESS)
sys.path.insert(0, HERE)
import archive as A      # noqa: E402
import client as C       # noqa: E402
import config as CF      # noqa: E402
import extract as X      # noqa: E402
import limits as L       # noqa: E402
import load as LOAD      # noqa: E402
import prompt as P       # noqa: E402
import run as R          # noqa: E402
from mock_server import MockServer, make_certs   # noqa: E402

WORK = os.path.join(P.REPO, ".scratch", "harness-tests")
TINY = os.path.join(HERE, "tiny_task")
ASKS = os.path.join(HERE, "tiny_questions")      # a made-up task that asks questions
ANSWERS = "1: 4\n2: pot\n3: rooibos, assam\n4: assam\n"
TINY_PROMPT = {"spec": os.path.join(TINY, "SPEC.md")}     # a task config, as far as a prompt needs one
GOOD = "import sys\nprint(sum(int(x) for x in sys.stdin.read().split()))\n"
WRONG = "print(0)\n"
KEY = "fake/key+not.real=x"       # not a secret; / + . = exercise literal matching and JSON's \/ form


def fence(code, tag="python"):
    return "Here you go.\n\n```%s\n%s```\n" % (tag, code)


def have_sandbox():
    if shutil.which("podman") is None:
        return False
    version = subprocess.run([os.path.join(P.REPO, "containers", "fingerprint")], capture_output=True, text=True)
    if version.returncode != 0:
        return False
    image = "localhost/coding-sandbox-python:" + version.stdout.strip()[:12]
    return subprocess.run(["podman", "image", "exists", image], capture_output=True).returncode == 0


REAL_WAITS = C.RETRY_WAITS


def setUpModule():
    # no test waits for real before a retry, or for the machine these tests run on to be idle
    unittest.addModuleCleanup(mock.patch.stopall)
    mock.patch.object(C, "RETRY_WAITS", (0.0, 0.0, 0.0)).start()
    mock.patch.object(LOAD, "load_1m", return_value=0.0).start()


class PromptTests(unittest.TestCase):
    def test_all_real_specs_all_languages(self):
        tasks = P.load_tasks()
        for name, t in tasks.items():
            self.assertTrue(os.path.exists(t["spec"]), t["spec"])
            for lang in P.load_languages():
                for rung in t["rungs"]:
                    p = P.build_prompt(t, rung, lang)["prompt"]
                    self.assertTrue(p.startswith("Language: %s." % P.load_languages()[lang]["name"]))
                    self.assertNotIn("Part B", p)
                    self.assertNotIn("oracle", p.lower())
                    self.assertNotIn("Harness notes", p)
                    self.assertNotIn("Use only your language's standard library", p)
                    self.assertNotIn("Use only\nyour language", p)
                    self.assertEqual(p.count("You may use your language's standard library and the packages listed with this task."), 1)
                    self.assertIn("```" + P.load_languages()[lang]["fence"], p)

    def test_packages_toolchain_and_no_part_b_leak(self):
        r = P.build_prompt(TINY_PROMPT, 0, "python")
        p = r["prompt"]
        for s in ("numpy 2.5.5", "sortedcontainers 2.4.0", "CPython 3.14.8", "python solution.py", "one single fenced code block"):
            self.assertIn(s, p)
        self.assertNotIn("SECRET-RATIONALE", p)
        self.assertNotIn("larger sums", p)           # only the requested rung
        self.assertNotIn("Use only your language's standard library", p)
        self.assertNotIn("spec_edits", r)
        self.assertEqual(p.count("You may use your language's standard library and the packages listed with this task."), 1)

    def test_hash_stable_and_sensitive(self):
        a = P.build_prompt(TINY_PROMPT, 0, "go")
        b = P.build_prompt(TINY_PROMPT, 0, "go")
        c = P.build_prompt(TINY_PROMPT, 1, "go")
        self.assertEqual(a["prompt_sha256"], b["prompt_sha256"])
        self.assertNotEqual(a["prompt_sha256"], c["prompt_sha256"])
        self.assertEqual(len(a["template_sha256"]), 64)

    def test_languages_match_packages_json(self):
        with open(os.path.join(P.REPO, "containers", "packages.json"), encoding="utf-8") as fh:
            installed = {k: v for k, v in json.load(fh).items() if not k.startswith("_") and k != "container_version"}
        languages = P.load_languages()
        self.assertEqual(sorted(languages), sorted(installed))
        for lang, L in languages.items():
            self.assertEqual(L["toolchain"], installed[lang]["toolchain"], lang)
            self.assertEqual(L["also_installed"], [], lang)
            self.assertEqual(len(L["packages"]), len(installed[lang]["packages"]), lang)
            for given, want in zip(L["packages"], installed[lang]["packages"]):
                # a prompt entry is the name and version of the image, and may add a hint after it
                self.assertTrue(given == want or given.startswith(want + " ("), "%s: %r is not %r" % (lang, given, want))

    def test_unknown_language(self):
        with self.assertRaises(ValueError):
            P.build_prompt(TINY_PROMPT, 0, "cobol")


class ExtractTests(unittest.TestCase):
    def ex(self, text, lang="python"):
        return X.extract(text, lang)

    def test_single_block(self):
        r = self.ex(fence("print(1)\n"))
        self.assertEqual((r["status"], r["branch"], r["code"]), ("ok", "last-lang-match", "print(1)\n"))

    def test_last_matching_block_wins_and_code_untouched(self):
        t = "```python\nprint(1)\n```\ntext\n```py\n  print( 2 )  \n\n```\n```bash\nls\n```\n"
        r = self.ex(t)
        self.assertEqual(r["code"], "  print( 2 )  \n\n")
        self.assertEqual((r["n_blocks"], r["n_matching"]), (3, 2))

    def test_aliases(self):
        for lang, tags in {"python": ["py", "Python", "python3"], "typescript": ["ts", "TypeScript"], "cpp": ["c++", "cpp", "cxx"],
                           "rust": ["rs", "rust"], "go": ["go", "golang", "Golang"],
                           "java": ["java", "Java"]}.items():
            for tag in tags:
                r = self.ex("```%s\ncode\n```\n" % tag, lang)
                self.assertEqual(r["branch"], "last-lang-match", (lang, tag))

    def test_info_string_decorations(self):
        for info in ("python title=\"x\"", "{.python}", "Python:solution", "c++ {1}"):
            lang = "cpp" if info.startswith("c++") else "python"
            self.assertEqual(self.ex("```%s\nx\n```\n" % info, lang)["branch"], "last-lang-match", info)

    def test_other_language_matching_only_fallback_largest(self):
        t = "```\nshort\n```\n```text\nmuch longer text block here\n```\n```\nmedium one\n```\n"
        r = self.ex(t)
        self.assertEqual((r["branch"], r["code"]), ("largest-block", "medium one\n"))     # text block is excluded as non-code

    def test_wrong_language_tag_is_fallback_not_match(self):
        r = self.ex("```cpp\nint main(){}\n```\n", "python")
        self.assertEqual((r["status"], r["branch"]), ("ok", "largest-block"))

    def test_no_fence_and_empty(self):
        self.assertEqual(self.ex("just prose")["branch"], "no-fence")
        self.assertEqual(self.ex("")["branch"], "empty-answer")
        self.assertEqual(self.ex(None)["status"], "no-code")
        self.assertEqual(self.ex("```text\nonly output\n```\n")["branch"], "only-non-code-blocks")
        self.assertEqual(self.ex("```python\n\n```\n")["branch"], "empty-block")

    def test_unterminated(self):
        r = self.ex("intro\n```python\nprint(1)\nprint(2")
        self.assertEqual((r["status"], r["branch"], r["terminated"], r["code"]), ("ok", "unterminated-lang-match", False, "print(1)\nprint(2"))
        r = self.ex("```\nabc\n")
        self.assertEqual(r["branch"], "unterminated-largest")
        # a terminated match beats a later unterminated one
        r = self.ex("```python\nA\n```\n```python\nB")
        self.assertEqual((r["branch"], r["code"]), ("last-lang-match", "A\n"))

    def test_longer_fence_and_nested_backticks(self):
        t = "````python\nx = '''\n```\n'''\n````\n"
        self.assertEqual(self.ex(t)["code"], "x = '''\n```\n'''\n")
        r = self.ex("~~~python\nprint(1)\n~~~\n")
        self.assertEqual(r["code"], "print(1)\n")

    def test_crlf_preserved(self):
        r = self.ex("```python\r\nprint(1)\r\n```\r\n")
        self.assertEqual(r["code"], "print(1)\r\n")

    def test_multi_file(self):
        t = "main.go:\n```go\npackage main\n```\nutil.go:\n```go\npackage main\n```\n"
        r = self.ex(t, "go")
        self.assertEqual((r["status"], r["branch"], r["code"]), ("multi-file", "multi-file", None))
        self.assertEqual(r["labels"], ["main.go", "util.go"])
        t = "```rust\nfn main(){}\n```\n`Cargo.toml`:\n```toml\n[package]\n```\n"
        self.assertEqual(self.ex(t, "rust")["status"], "ok")        # one label only (Cargo.toml): not enough on its own
        t = "src/main.rs\n```rust\nfn main(){}\n```\nCargo.toml\n```toml\n[package]\n```\n"
        self.assertEqual(self.ex(t, "rust")["status"], "multi-file")

    def test_same_file_twice_is_a_revision(self):
        t = "solution.py\n```python\nA\n```\nsolution.py (fixed)\n```python\nB\n```\n"
        r = self.ex(t)
        self.assertEqual((r["status"], r["code"]), ("ok", "B\n"))

    def test_data_file_label_not_multi_file(self):
        t = "input.txt\n```text\n1 2\n```\nsolution.py\n```python\nprint(1)\n```\n"
        self.assertEqual(self.ex(t)["status"], "ok")

    def test_reasoning_never_searched(self):
        # extraction takes the answer only; reasoning is a separate argument the caller never passes
        self.assertEqual(self.ex("", "python")["branch"], "empty-answer")


class ClientTests(unittest.TestCase):
    def test_body_fields(self):
        b = C.build_body("m", "p", 100, 7)
        self.assertIs(b["cache_prompt"], False)
        self.assertEqual((b["seed"], b["max_tokens"], b["stream"]), (7, 100, True))
        self.assertNotIn("temperature", b)
        self.assertNotIn("chat_template_kwargs", b)
        self.assertEqual(C.build_body("m", "p", 1, 1, 0.3)["temperature"], 0.3)

    def test_body_with_a_provider_pin(self):
        b = C.build_body("m", "p", 100, 7, 0.3, provider="a/b")
        self.assertEqual(sorted(b), ["max_tokens", "messages", "model", "provider", "seed", "stream", "temperature"])
        self.assertEqual(b["provider"], {"only": ["a/b"], "order": ["a/b"], "allow_fallbacks": False,
                                         "require_parameters": True})

    def test_body_with_a_reasoning_setting(self):
        b = C.build_body("m", "p", 100, 7, provider="a/b", reasoning={"effort": "low"})
        self.assertEqual(b["reasoning"], {"effort": "low"})
        self.assertNotIn("reasoning", C.build_body("m", "p", 100, 7, provider="a/b"))

    def test_reasoning_asked_for_and_none_seen(self):
        asked = {"effort": "high"}
        self.assertTrue(C.reasoning_missing(asked, True, 0))
        self.assertTrue(C.reasoning_missing(asked, True, 0, ""))
        for case in ((None, True, 0), ({"effort": "none"}, True, 0), (asked, False, 0), (asked, True, None),
                     (asked, True, 3), (asked, True, 0, "thought")):
            with self.subTest(case=case):
                self.assertFalse(C.reasoning_missing(*case))

    def test_stream_ok_with_reasoning_and_timings(self):
        with MockServer() as s:
            s.script = [{"reasoning": "think think", "content": "answer", "usage": {
                "prompt_tokens": 11, "completion_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 4}}}]
            r = C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 30)
        self.assertEqual((r["content"], r["reasoning"], r["finish_reason"]), ("answer", "think think", "stop"))
        self.assertIsNotNone(r["ttft_s"])
        self.assertLessEqual(r["ttft_s"], r["ttft_content_s"])
        self.assertEqual(C.token_counts(r), (11, 9, 4, "usage"))
        self.assertEqual(C.speed_summary(r["timings"])["decode_tok_s"], 20.0)
        self.assertIsNone(r["error"])

    def test_http_error_and_truncated_stream(self):
        with MockServer() as s:
            s.script = [{"status": 500}, {"content": "partial", "drop": True}]
            r1 = C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 30)
            r2 = C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 30)
        self.assertIn("HTTP 500", r1["error"])
        self.assertIn("truncated", r2["error"])
        self.assertEqual(r2["content"], "partial")

    def test_refused_connection_is_an_endpoint_error_and_does_not_hang(self):
        with socket.socket() as probe:               # a local port that was free a moment ago, and is closed now
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        started = time.monotonic()
        r = C.stream_chat("http://127.0.0.1:%d/v1" % port, C.build_body("m", "p", 10, 1), 30, connect_s=5)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("ConnectionRefusedError", r["error"])
        self.assertIsNone(r["http_status"])
        self.assertFalse(r["capped"])

    def test_connection_that_never_opens_ends_at_the_connect_timeout(self):
        started = time.monotonic()
        r = C.stream_chat("http://127.0.0.1:1/v1", C.build_body("m", "p", 10, 1), 30, connect_s=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNotNone(r["error"])

    def test_cap_keeps_partial_output(self):
        with MockServer() as s:
            s.script = [{"endless": True}]
            r = C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 1.0)
        self.assertTrue(r["capped"])
        self.assertIsNone(r["error"])
        self.assertTrue(r["content"].startswith("xxx"))
        self.assertLess(r["wall_s"], 6)


class RetryPolicyTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(C, "RETRY_WAITS", REAL_WAITS)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_numbers(self):
        self.assertEqual((C.RETRY_WAITS, C.RETRY_AFTER_MAX_S, C.RETRY_BUDGET_S), ((5, 20, 60), 60, 600))
        self.assertEqual([C.retry_wait(429, n, 0) for n in range(4)], [5, 20, 60, None])

    def test_only_429_and_5xx(self):
        for status in (429, 500, 502, 503, 599):
            self.assertEqual(C.retry_wait(status, 0, 0), 5, status)
        for status in (None, 200, 301, 400, 401, 403, 404, 408, 428, 430, 499, 600):
            self.assertIsNone(C.retry_wait(status, 0, 0), status)

    def test_a_retry_after_only_lengthens_a_wait_and_is_capped(self):
        self.assertEqual([C.retry_wait(429, n, 0, 30) for n in range(3)], [30, 30, 60])
        self.assertEqual(C.retry_wait(429, 0, 0, 3600), 60)
        self.assertEqual(C.retry_wait(429, 0, 0, 0), 5)
        self.assertEqual([C.retry_after_s(v) for v in ("7", " 12 ", None, "", "1.5", "-1",
                                                       "Wed, 21 Oct 2015 07:28:00 GMT")], [7, 12] + [None] * 5)

    def test_no_retry_starts_once_the_budget_is_spent(self):
        self.assertEqual(C.retry_wait(503, 0, 599.9), 5)
        self.assertIsNone(C.retry_wait(503, 0, 600))

    def test_the_cost_of_a_request_is_the_sum_over_its_tries(self):
        free = {"usd": 0.0, "source": "rejected", "lookups": 0}
        paid = {"usd": 0.25, "source": "generation", "lookups": 2}
        lost = {"usd": None, "source": "unknown", "lookups": 1}
        self.assertEqual(R.summed_cost([paid]), paid)
        self.assertEqual(R.summed_cost([free, paid, paid]), {"usd": 0.5, "source": "generation", "lookups": 4})
        self.assertEqual(R.summed_cost([paid, lost]), {"usd": None, "source": "unknown", "lookups": 3})
        self.assertEqual(R.summed_cost([lost, paid]), {"usd": None, "source": "unknown", "lookups": 3})


class RunBase(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(WORK, self.id().split(".")[-1])
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir)

    def args(self, s, *extra, tasks="tiny", rungs="0", lang="python"):
        return ["--base-url", s.base_url, "--billing", "free", "--model", "mock/model:1",
                *self.run_size(tasks, rungs, lang), "--cap-s", "30", *extra]

    def run_size(self, tasks="tiny", rungs="0", lang="python"):
        return ["--tasks", tasks, "--languages", lang, "--rungs", rungs, "--repeats", "1", "--archive", self.dir,
                "--tasks-file", os.path.join(TINY, "tasks.json"), "--no-grade"]

    def side_dir(self):
        """A folder for config and key files, outside self.dir (which tests expect to stay empty), with KEYS_DIR in it."""
        if not hasattr(self, "_side"):
            self._side = self.dir + "-conf"
            shutil.rmtree(self._side, ignore_errors=True)
            os.makedirs(os.path.join(self._side, "keys"))
            os.chmod(os.path.join(self._side, "keys"), 0o700)
            patch = mock.patch.object(CF, "KEYS_DIR", os.path.join(self._side, "keys"))
            patch.start()
            self.addCleanup(patch.stop)
        return self._side

    def write(self, name, content):
        """A config file in the side folder; `content` is text, or an object written as JSON."""
        path = os.path.join(self.side_dir(), name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))
        return path

    def key_file(self, content, name="t", mode=0o600):
        self.side_dir()
        path = os.path.join(CF.KEYS_DIR, name)
        with open(path, "wb") as fh:
            fh.write(content.encode("utf-8"))
        os.chmod(path, mode)
        return path

    def keyed_args(self, url, key, *extra, cap_s="30"):
        """Arguments for an endpoint with a key: a run file naming the key file "t", which holds `key` and a newline."""
        self.key_file(key + "\n")
        run_file = self.write("run.local.json", {"endpoint": {"base_url": url, "key": "t", "billing": "free"},
                                                 "models": ["mock/model:1"]})
        return ["--run-file", run_file, *self.run_size(), "--cap-s", cap_s, *extra]

    def main(self, argv):
        """R.main with the console captured: (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = R.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def rec(self, rung=0, rep=1, task="tiny", lang="python"):
        return A.load_verified(A.record_path(self.dir, "mock/model:1", task, lang, rung, rep))


class RunTests(RunBase):
    def test_record_fields_and_request_settings(self):
        with MockServer() as s:
            s.script = [{"content": "OK"}, {"reasoning": "hmm", "content": fence(GOOD)}]
            self.assertEqual(R.main(self.args(s, "--max-tokens", "999", "--seed-base", "50")), 0)
            warm, req = s.requests
        self.assertEqual(warm["messages"][0]["content"], R.WARMUP_PROMPT)
        self.assertIs(req["cache_prompt"], False)
        self.assertEqual((req["seed"], req["max_tokens"]), (51, 999))
        self.assertNotIn("temperature", req)
        self.assertNotIn("chat_template_kwargs", req)
        r = self.rec()
        for k in ("harness_version", "prompt", "prompt_sha256", "template_sha256", "raw_answer", "reasoning_text", "code", "settings",
                  "seed", "model", "started_utc", "finished_utc", "tokens", "ttft_s", "wall_s", "capped", "extraction", "record_sha256",
                  "timings", "thinking", "outcome"):
            self.assertIn(k, r)
        self.assertEqual(r["prompt_sha256"], P.sha256_text(r["prompt"]))
        self.assertEqual(r["code"], GOOD)
        self.assertEqual(r["extraction"]["branch"], "last-lang-match")
        self.assertEqual(r["reasoning_text"], "hmm")
        self.assertTrue(r["thinking"]["reasoning_content_seen"])
        self.assertFalse(r["thinking"]["control_sent"])
        self.assertIsNone(r["settings"]["temperature_sent"])
        self.assertEqual(r["tokens"]["prompt"], 10)
        self.assertEqual(r["outcome"], "ok")
        self.assertFalse(r["capped"])
        # warm-up is archived separately and is not an attempt
        names = os.listdir(os.path.join(self.dir, "mock_model_1"))
        self.assertTrue(any(n.startswith("warmup-") for n in names))

    def test_run_record_holds_the_versions_and_is_stable(self):
        limits_file = os.path.join(TINY, "limits.json")
        container = subprocess.run([os.path.join(P.REPO, "containers", "fingerprint")], capture_output=True, text=True).stdout.strip()
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            R.main(self.args(s, "--no-warmup", "--rungs", "0,1", "--limits-json", limits_file, "--machine-factor", "1.25"))
        first, second = self.rec(0)["versions"], self.rec(1)["versions"]
        self.assertEqual(first, second)
        self.assertEqual(first, {"test_version": "tiny-1", "limits_sha256": L.fingerprint(limits_file),
                                 "container_version": container, "machine_factor": 1.25, **R.host_versions()})
        self.assertEqual(len(first["container_version"]), 64)
        self.assertEqual(self.rec(0)["prompt_sha256"], P.sha256_text(self.rec(0)["prompt"]))
        summaries = [n for n in os.listdir(os.path.join(self.dir, "mock_model_1")) if n.startswith("run-")]
        self.assertEqual(len(summaries), 1)
        summary = A.load_verified(os.path.join(self.dir, "mock_model_1", summaries[0]))
        self.assertEqual(summary["versions"]["limits_sha256"], first["limits_sha256"])
        self.assertEqual(summary["versions"]["test_versions"], {"tiny": "tiny-1"})

    def test_no_limits_file_leaves_its_fingerprint_empty(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            R.main(self.args(s, "--no-warmup", "--limits-json", os.path.join(self.dir, "none.json")))
        self.assertIsNone(self.rec()["versions"]["limits_sha256"])
        self.assertEqual(self.rec()["versions"]["machine_factor"], 1.0)

    def test_temperature_recorded(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            R.main(self.args(s, "--temperature", "0.6", "--no-warmup"))
            self.assertEqual(s.requests[0]["temperature"], 0.6)
        self.assertEqual(self.rec()["settings"]["temperature_sent"], 0.6)

    def test_capped_attempt(self):
        with MockServer() as s:
            s.script = [{"endless": True}]
            self.assertEqual(R.main(self.args(s, "--no-warmup", "--cap-s", "1")), 0)
        r = self.rec()
        self.assertTrue(r["capped"])
        self.assertEqual(r["outcome"], "capped")
        self.assertTrue(r["raw_answer"].startswith("xxx"))
        self.assertEqual(r["extraction"]["status"], "no-code")
        self.assertTrue(os.path.exists(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1))) is False)

    def test_a_capped_attempt_with_no_reply_is_not_a_served_one(self):
        for step, got in (({"stall": True}, False), ({"endless": True}, True)):
            with self.subTest(step=step), MockServer() as s:
                shutil.rmtree(self.dir)
                s.script = [step]
                self.assertEqual(self.main(self.args(s, "--no-warmup", "--cap-s", "1"))[0], 0)
                rec = self.rec()
                self.assertEqual((rec["outcome"], C.got_reply(rec)), ("capped", got))

    def test_error_record_and_no_retry(self):
        with MockServer() as s:
            s.script = [{"status": 500}] * 4
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)
            n = len(s.requests)
            self.assertEqual(n, 4)                 # one request and its retries
            r = self.rec()
            self.assertEqual(r["outcome"], R.ENDPOINT_ERROR)
            self.assertEqual(r["extraction"]["branch"], R.ENDPOINT_ERROR)
            self.assertIn("HTTP 500", r["error"]["message"])
            g = A.load_verified(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)))
            self.assertEqual((g["status"], g["reason"]), ("not-graded", R.ENDPOINT_ERROR))
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)       # second run: the error record counts
            self.assertEqual(len(s.requests), n)

    def test_consecutive_errors_abort(self):
        with MockServer() as s:
            s.default = {"status": 500}
            rc = R.main(self.args(s, "--no-warmup", "--rungs", "0,1", "--repeats", "3"))
            self.assertEqual(rc, 5)
            self.assertEqual(len(s.requests), 12)       # 3 attempts of 4 tries

    def test_resume_skips_existing(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            R.main(self.args(s, "--no-warmup", "--rungs", "0,1"))
            self.assertEqual(len(s.requests), 2)
            R.main(self.args(s, "--no-warmup", "--rungs", "0,1"))
            self.assertEqual(len(s.requests), 2)
            R.main(self.args(s, "--no-warmup", "--rungs", "0,1", "--repeats", "2"))
            self.assertEqual(len(s.requests), 4)

    def test_checksum_verification(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            R.main(self.args(s, "--no-warmup"))
            path = A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)
            rec = A.read_json(path)
            self.assertTrue(A.verify(rec))
            rec["code"] = "tampered"
            self.assertFalse(A.verify(rec))
            A.write_json_atomic(path, rec)
            with self.assertRaises(ValueError):
                A.load_verified(path)
            n = len(s.requests)
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 2)       # corrupt record: abort, never overwrite
            self.assertEqual(len(s.requests), n)
            self.assertEqual(A.read_json(path)["code"], "tampered")

    def test_gate_failure_aborts_cleanly(self):
        with MockServer() as s:
            self.assertEqual(R.main(self.args(s, "--gate-cmd", "false")), 3)
            self.assertEqual(s.requests, [])
            self.assertFalse(os.path.exists(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)))
            self.assertEqual(R.main(self.args(s, "--gate-cmd", "true", "--no-warmup")), 0)
            self.assertEqual(len(s.requests), 1)

    def test_gate_between_attempts(self):
        marker = os.path.join(self.dir, "gate-count")
        gate = "sh -c 'echo x >> %s; test $(wc -l < %s) -lt 2'" % (marker, marker)
        with MockServer() as s:
            rc = R.main(self.args(s, "--gate-cmd", gate, "--no-warmup", "--rungs", "0,1"))
            self.assertEqual(rc, 3)
            self.assertEqual(len(s.requests), 1)           # first attempt ran, the gate stopped the second

    def test_warmup_failure(self):
        with MockServer() as s:
            s.script = [{"status": 500}] * 4
            self.assertEqual(R.main(self.args(s)), 4)
            self.assertEqual(len(s.requests), 4)

    def test_dry_run_no_network(self):
        rc = R.main(["--base-url", "http://127.0.0.1:1/v1", "--billing", "free", "--model", "m", "--tasks", "tiny", "--languages", "python,go",
                     "--rungs", "0,1", "--repeats", "2", "--archive", self.dir, "--tasks-file", os.path.join(TINY, "tasks.json"),
                     "--dry-run"])
        self.assertEqual(rc, 0)

    def test_rung_policy(self):
        tests = os.path.join(TINY, "tests")
        self.assertEqual(R.select_test_names(tests, 0, "nested"), ["r0_a", "r0_b"])
        self.assertEqual(R.select_test_names(tests, 1, "nested"), ["r0_a", "r0_b", "r1_a"])
        self.assertEqual(R.select_test_names(tests, 1, "own"), ["r1_a"])
        tasks = P.load_tasks()
        self.assertEqual(tasks["recurrence"]["rung_policy"], "own")
        for t in ("aggregation", "orderbook", "graph"):
            self.assertEqual(tasks[t]["rung_policy"], "nested")
            self.assertEqual(os.path.dirname(os.path.dirname(tasks[t]["spec"])), os.path.join(P.REPO, "tasks"))

    def test_multi_file_not_graded(self):
        with MockServer() as s:
            s.default = {"content": "a.py\n```python\nA\n```\nb.py\n```python\nB\n```\n"}
            R.main(self.args(s, "--no-warmup", "--no-grade"))
        self.assertEqual(self.rec()["extraction"]["status"], "multi-file")


class EndpointTests(RunBase):
    def refused(self, s, url, key=None, hidden=(), prefix="endpoint: "):
        """main exits 2 and stream_chat raises, with no request, nothing written and no secret in the output.
        With a key, the URL and the key come from a run file and a key file."""
        argv = self.args(s, "--base-url", url) if key is None else self.keyed_args(url, key)
        for extra in ([], ["--dry-run"]):
            rc, out, err = self.main(argv + extra)
            self.assertEqual(rc, 2)
            self.assertTrue(err.startswith(prefix), err)
            self.assertEqual(out, "")
            for secret in hidden:
                self.assertNotIn(secret, err)
        with self.assertRaises(ValueError) as caught:
            C.stream_chat(url, C.build_body("m", "p", 10, 1), 5, key, connect_s=2)
        for secret in hidden:
            self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(s.requests, [])
        self.assertEqual(os.listdir(self.dir), [])

    def test_unsafe_urls_are_refused(self):
        with MockServer() as s:
            at = "127.0.0.1:%d" % s.port
            for url in ("http://user:zqsecret@%s/v1" % at, "http://user:zq/secret@%s/v1" % at, "http://127.0.0.1 :%d/v1" % s.port,
                        "http://%s/v1 " % at, "http://%s/v1\n" % at, "http://%s/v1?k=zqsecret" % at, "http://%s/v1#zqsecret" % at,
                        "http://127.0.0.1:zqsecret/v1", "http://127.0.0.1:99999/v1", "http://[::1/v1", "http:///v1",
                        "http:/%s/v1" % at, "%s/v1" % at, "localhost:%d/v1" % s.port, "//%s/v1" % at, "ftp://%s/v1" % at):
                with self.subTest(url=url):
                    self.refused(s, url, hidden=("zq",))

    def test_malformed_keys_are_refused(self):
        with MockServer() as s:
            for key in ("zqfake-value\n", "zqfake value", "zqfake-valu\u00e9", "zqshort", "zqfake\"value"):
                with self.subTest(key=key):
                    self.refused(s, s.base_url, key=key, hidden=("zq",), prefix="config: key t: ")

    def test_plain_http_urls_are_accepted(self):
        for url in ("http://127.0.0.1:8080/v1", "http://127.0.0.1/v1/", "http://[::1]:8080/v1", "http://localhost/v1",
                    "HTTP://192.168.1.20:8080/v1"):
            if "192.168" not in url:                # a key goes over plain http to this machine only
                C.check_endpoint(url, KEY)
            C.check_endpoint(url, "")
            C.check_endpoint(url)

    def test_a_key_over_plain_http_to_another_machine_is_refused_before_anything(self):
        blocked = AssertionError("a refused endpoint must not be looked up or connected to")
        with MockServer() as s:
            for url, host in (("http://192.0.2.1/v1", "192.0.2.1"), ("http://example.invalid/v1", "example.invalid"),
                              ("http://[::ffff:127.0.0.1]/v1", "::ffff"), ("http://localhost./v1", "localhost."),
                              ("http://127.1/v1", "127.1")):
                with self.subTest(url=url), mock.patch.object(socket.socket, "connect", side_effect=blocked) as connect, \
                        mock.patch.object(socket, "getaddrinfo", side_effect=blocked) as lookup:
                    self.refused(s, url, key=KEY, hidden=(KEY, host))
                    connect.assert_not_called()
                    lookup.assert_not_called()

    def test_a_key_is_accepted_to_loopback_and_over_https(self):
        for url in ("http://127.0.0.1/v1", "http://127.5.5.5:8080/v1", "http://[::1]:8080/v1", "http://LOCALHOST/v1",
                    "https://192.0.2.1/v1", "https://example.invalid:8443/v1", "HTTPS://localhost./v1"):
            with self.subTest(url=url):
                C.check_endpoint(url, KEY)

    def test_only_literal_loopback_forms_count(self):
        for host in ("::1%lo", "2130706433", "127.0.0.1.example.invalid", "0.0.0.0", "::"):
            with self.subTest(host=host):
                self.assertFalse(C.is_loopback(host))

    def test_key_is_sent_as_bearer_and_an_empty_key_sends_no_header(self):
        with MockServer() as s:
            results = [C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 30, k) for k in (KEY, "", None)]
        self.assertEqual([h.get("Authorization") for h in s.headers_seen], ["Bearer " + KEY, None, None])
        for r in results:
            self.assertNotIn("redactions", r)
            self.assertEqual(r["content"], "OK")


_CERTS = {}


def certs(name="certs"):
    """A test CA and server certificate, made once per name for this test run."""
    if name not in _CERTS:
        _CERTS[name] = make_certs(os.path.join(WORK, name))
    return _CERTS[name]


class TlsBase(RunBase):
    """Trusts the test CA through SSL_CERT_FILE, which the default TLS context reads."""

    def setUp(self):
        super().setUp()
        ca, cert, key = certs()
        self.tls = (cert, key)
        env = mock.patch.dict(os.environ, {"SSL_CERT_FILE": ca})
        env.start()
        self.addCleanup(env.stop)


class HttpsTests(TlsBase):
    def test_https_run_checks_the_certificate_and_host_name(self):
        cls = http.client.HTTPSConnection
        with MockServer(tls=self.tls) as s, \
                mock.patch.object(cls, "__init__", autospec=True, side_effect=cls.__init__) as made:
            self.assertEqual(R.main(self.keyed_args(s.base_url, KEY)), 0)
            self.assertEqual(len(s.requests), 2)            # warm-up and the attempt
        self.assertEqual(self.rec()["outcome"], "ok")
        self.assertEqual(made.call_count, 2)
        for call in made.call_args_list:
            context = call.kwargs["context"]
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)

    def failed(self, url, **connect):
        """One attempt against `url` ends as an endpoint error that is not marked."""
        r = C.stream_chat(url, C.build_body("m", "p", 10, 1), 30, **connect)
        self.assertIsNotNone(r["error"])
        self.assertFalse(r["capped"])
        with mock.patch.object(C, "stream_chat", functools.partial(C.stream_chat, **connect)):
            with MockServer() as unused:             # only for the other arguments; the later --base-url wins
                self.assertEqual(R.main(self.args(unused, "--no-warmup", "--base-url", url)), 0)
        self.assertEqual(self.rec()["outcome"], R.ENDPOINT_ERROR)
        g = A.load_verified(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)))
        self.assertEqual((g["status"], g["reason"]), ("not-graded", R.ENDPOINT_ERROR))
        return r["error"]

    def test_untrusted_certificate_is_an_endpoint_error(self):
        other_ca = certs("certs-other")[0]
        with MockServer(tls=self.tls) as s, mock.patch.dict(os.environ, {"SSL_CERT_FILE": other_ca}):
            self.assertIn("CERTIFICATE_VERIFY_FAILED", self.failed(s.base_url))
            self.assertEqual(s.requests, [])

    def test_name_not_in_the_certificate_is_an_endpoint_error(self):
        with MockServer(tls=self.tls) as s:
            self.assertIn("CERTIFICATE_VERIFY_FAILED", self.failed("https://localhost:%d/v1" % s.port))
            self.assertEqual(s.requests, [])

    def test_silent_handshake_ends_at_the_connect_timeout(self):
        with socket.socket() as silent:              # connections are queued, and nothing ever answers them
            silent.bind(("127.0.0.1", 0))
            silent.listen(8)
            started = time.monotonic()
            self.assertIn("timed out", self.failed("https://127.0.0.1:%d/v1" % silent.getsockname()[1], connect_s=2))
            self.assertLess(time.monotonic() - started, 15)


class CapTests(TlsBase):
    CHILD = ("import json, sys; sys.path.insert(0, sys.argv[1]); import client as C; "
             "print(json.dumps(C.stream_chat(sys.argv[2], C.build_body('m', 'p', 10, 1), 1.0)))")

    def capped_in_a_child(self, step, tls):
        """A cap that fails to end the request fails the test at the timeout, instead of hanging it."""
        with MockServer(tls=tls) as s:
            s.script = [step]
            done = subprocess.run([sys.executable, "-I", "-c", self.CHILD, HARNESS, s.base_url], capture_output=True,
                                  text=True, timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)
        r = json.loads(done.stdout)
        self.assertTrue(r["capped"])
        self.assertIsNone(r["error"])
        self.assertTrue(r["content"].startswith("xxx"), r["content"][:20])
        self.assertLess(r["wall_s"], 6)

    def test_cap_ends_an_https_request(self):
        self.capped_in_a_child({"endless": True}, self.tls)

    def test_cap_ends_a_close_delimited_reply(self):
        self.capped_in_a_child({"endless": True, "close_delimited": True}, None)

    def test_cap_ends_a_close_delimited_https_reply(self):
        self.capped_in_a_child({"endless": True, "close_delimited": True}, self.tls)

    def test_cap_before_the_request_is_sent_is_an_endpoint_error(self):
        fire = []

        class Timer:                                  # never fires by itself: the patched connect fires it
            def __init__(self, interval, function):
                fire[:] = [function]

            def start(self):
                pass

            def cancel(self):
                pass

        def during(conn):
            fire[0]()
            raise OSError("connect failed")

        def then_fire(connect):
            def after(conn):
                connect(conn)
                fire[0]()
            return after

        for tls in (None, self.tls):
            cls = http.client.HTTPSConnection if tls else http.client.HTTPConnection
            for name, connect in (("during connect", during), ("after connect", then_fire(cls.connect))):
                with self.subTest(name=name, tls=bool(tls)), MockServer(tls=tls) as s, \
                        mock.patch.object(C.threading, "Timer", Timer), \
                        mock.patch.object(cls, "connect", autospec=True, side_effect=connect):
                    r = C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 30, KEY)
                    self.assertEqual(r["error"], "wall-clock cap reached before the request was sent")
                    self.assertFalse(r["capped"])
                    self.assertIsNone(r["http_status"])
                    self.assertEqual(s.requests, [])


class ConfigBase(RunBase):
    """A temporary catalogue and run files; CATALOGUE_PATH and KEYS_DIR are patched."""

    def catalogue(self, **entries):
        path = self.write("endpoints.json", {"endpoints": entries})
        patch = mock.patch.object(CF, "CATALOGUE_PATH", path)
        patch.start()
        self.addCleanup(patch.stop)

    def entry(self, url, billing="free", **more):
        return dict({"base_url": url, "kind": "openai", "billing": billing}, **more)

    def run_file(self, endpoint, **more):
        data = dict({"endpoint": endpoint, "models": ["mock/model:1"], "tasks": ["tiny"], "languages": ["python"],
                     "rungs": [0], "repeats": 1}, **more)
        return self.write("run.local.json", data)

    def base(self, *extra):
        return ["--archive", self.dir, "--tasks-file", os.path.join(TINY, "tasks.json"), "--no-grade", "--no-warmup", *extra]

    def start(self, path, *extra):
        return ["--run-file", path, *self.base(*extra)]

    def refused(self, s, argv, hidden=()):
        rc, out, err = self.main(argv)
        self.assertEqual(rc, 2, err)
        for secret in hidden:
            self.assertNotIn(secret, out + err)
        self.assertNotIn("Traceback", out + err)
        self.assertEqual(s.requests, [])
        self.assertEqual(os.listdir(self.dir), [])
        return err


class RunFileTests(ConfigBase):
    def test_a_run_from_the_catalogue_and_a_run_file(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            self.catalogue(mock=self.entry(s.base_url))
            path = self.run_file("mock")
            rc, _, err = self.main(["--run-file", path, "--archive", self.dir, "--tasks-file",
                                    os.path.join(TINY, "tasks.json"), "--no-grade"])
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(s.requests), 2)            # warm-up and the attempt
        self.assertEqual(self.rec()["outcome"], "ok")
        names = os.listdir(os.path.join(self.dir, "mock_model_1"))
        self.assertEqual(len([n for n in names if n.startswith("run-")]), 1)
        self.assertEqual(len([n for n in names if n.startswith("warmup-")]), 1)

    def test_an_endpoint_object_with_a_key_sends_it(self):
        with MockServer() as s:
            self.key_file(KEY + "\n", name="rented")
            path = self.run_file({"base_url": s.base_url, "key": "rented", "billing": "time"})
            self.assertEqual(self.main(self.start(path))[0], 0)
            self.assertEqual(s.headers_seen[0]["Authorization"], "Bearer " + KEY)

    def sent(self, run_file_fields, *extra, model="mock/model:1"):
        """The one request of a run from a run file with these fields."""
        with MockServer() as s:
            self.catalogue(mock=self.entry(s.base_url))
            path = self.run_file("mock", **run_file_fields)
            shutil.rmtree(self.dir)
            os.makedirs(self.dir)
            rc, _, err = self.main(self.start(path, *extra))
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(s.requests), 1)
            return s.requests[0]

    def test_command_line_over_run_file_max_tokens(self):
        self.assertEqual(self.sent({"max_tokens": 77}, "--max-tokens", "55")["max_tokens"], 55)

    def test_command_line_over_run_file_models(self):
        self.assertEqual(self.sent({"models": ["from-file"]}, "--model", "from-line")["model"], "from-line")

    def test_run_file_over_default_max_tokens(self):
        self.assertEqual(self.sent({"max_tokens": 77})["max_tokens"], 77)

    def test_default_max_tokens(self):
        self.assertEqual(self.sent({})["max_tokens"], 32768)

    def test_base_url_over_a_run_file_catalogue_endpoint(self):
        with MockServer() as named, MockServer() as typed:
            self.catalogue(mock=self.entry(named.base_url))
            argv = self.start(self.run_file("mock"), "--base-url", typed.base_url, "--billing", "free")
            self.assertEqual(self.main(argv)[0], 0)
            self.assertEqual((len(named.requests), len(typed.requests)), (0, 1))

    def test_base_url_drops_the_run_file_key(self):
        with MockServer() as s:
            self.key_file(KEY, name="rented")
            path = self.run_file({"base_url": s.base_url, "key": "rented", "billing": "time"})
            self.assertEqual(self.main(self.start(path, "--base-url", s.base_url, "--billing", "free"))[0], 0)
            self.assertNotIn("Authorization", s.headers_seen[0])

    def test_billing_must_be_declared(self):
        with MockServer() as s:
            url = s.base_url
            self.catalogue(mock={"base_url": url, "kind": "openai"})
            self.assertIn("billing", self.refused(s, self.start(self.run_file("mock"))))
            self.catalogue(mock=self.entry(url, billing="monthly"))
            self.assertIn("billing", self.refused(s, self.start(self.run_file("mock")), hidden=("monthly",)))
            self.catalogue(mock=self.entry(url))
            self.assertIn("billing", self.refused(s, self.start(self.run_file({"base_url": url}))))
            typed = ["--model", "m", "--tasks", "tiny", "--languages", "python", "--rungs", "0", "--repeats", "1"]
            self.assertIn("--billing", self.refused(s, self.base("--base-url", url, *typed)))
            self.assertIn("--billing", self.refused(s, self.start(self.run_file("mock"), "--billing", "free")))

    def test_a_per_request_host_cannot_be_declared_otherwise(self):
        with MockServer() as s:
            self.catalogue(paid=self.entry(s.base_url, billing="per-request"))
            for billing in ("free", "time"):
                argv = self.start(self.run_file("paid"), "--base-url", s.base_url + "/other", "--billing", billing)
                self.assertIn("per-request", self.refused(s, argv))
                path = self.run_file({"base_url": s.base_url, "billing": billing})
                self.assertIn("per-request", self.refused(s, self.start(path)))

    def test_an_endpoint_object_may_not_borrow_a_catalogue_key(self):
        with MockServer() as s:
            self.key_file(KEY, name="shared")
            self.catalogue(other=self.entry("https://example.invalid/v1", key="shared"))
            path = self.run_file({"base_url": s.base_url, "key": "shared", "billing": "free"})
            self.assertIn("key name", self.refused(s, self.start(path), hidden=(KEY,)))

    def test_the_run_file_name_must_end_local_json(self):
        with MockServer() as s:
            path = self.write("run.json", {"endpoint": "local", "models": ["m"]})
            self.assertIn(".local.json", self.refused(s, self.start(path), hidden=("run.json",)))

    def test_no_endpoint_no_model_or_an_unknown_name(self):
        with MockServer() as s:
            self.catalogue(mock=self.entry(s.base_url))
            self.refused(s, self.start(self.write("run.local.json", {"models": ["m"]})))
            self.refused(s, self.start(self.write("run.local.json", {"endpoint": "mock"})))
            self.refused(s, self.start(self.run_file("zqvalue")), hidden=("zqvalue",))


class TimeMachineTests(unittest.TestCase):
    """tools/time_machine with the measurement faked: where the published result comes from."""

    def setUp(self):
        path = os.path.join(HARNESS, "tools", "time_machine")
        loader = importlib.machinery.SourceFileLoader("time_machine_tool", path)
        self.tool = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        with mock.patch.object(sys, "path", list(sys.path)), mock.patch.object(sys, "dont_write_bytecode", True):
            loader.exec_module(self.tool)
        patch = mock.patch.object(self.tool.LOAD, "load_1m", return_value=0.5)
        self.load = patch.start()
        self.addCleanup(patch.stop)

    def run_tool(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.tool.timing, "time_this_machine", return_value={"result_s": 3.0}) as timed, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = self.tool.main(list(args))
        return status, out.getvalue(), err.getvalue(), timed.called

    def test_the_published_result_comes_from_the_limits_file(self):
        with open(os.path.join(P.REPO, "tasks", "limits.json"), encoding="utf-8") as fh:
            published = json.load(fh)["timing_program_s"]
        status, out, err, _ = self.run_tool()
        self.assertEqual(status, 0, err)
        self.assertEqual(json.loads(out), {"result_s": 3.0, "published_s": published,
                                           "factor": round(3.0 / published, 6), "load_1m": 0.5})

    def test_the_flag_overrides_the_limits_file(self):
        with mock.patch.object(self.tool, "LIMITS_PATH", os.path.join(WORK, "no-such-limits.json")):
            status, out, err, _ = self.run_tool("--published", "2")
        self.assertEqual(status, 0, err)
        self.assertEqual(json.loads(out), {"result_s": 3.0, "published_s": 2.0, "factor": 1.5, "load_1m": 0.5})

    def test_a_busy_machine_is_not_timed_unless_the_load_is_allowed(self):
        self.load.return_value = LOAD.LIMIT + 0.01
        status, out, err, timed = self.run_tool("--published", "2")
        self.assertEqual((status, out, timed), (2, "", False))
        self.assertIn("the 1-minute load is 2.01, above 2.0", err)
        self.assertIn("--allow-load", err)
        status, out, err, timed = self.run_tool("--published", "2", "--allow-load")
        self.assertEqual((status, timed, json.loads(out)["load_1m"]), (0, True, 2.01))
        self.assertIn("warning: the 1-minute load is 2.01", err)

    def test_a_load_at_the_threshold_is_not_busy(self):
        self.load.return_value = LOAD.LIMIT
        status, _, err, timed = self.run_tool("--published", "2")
        self.assertEqual((status, err, timed), (0, "", True))

    def test_a_missing_or_unreadable_limits_file_is_an_error(self):
        os.makedirs(WORK, exist_ok=True)
        path = os.path.join(WORK, "time-machine-limits.json")
        table = '"limits": {"t": {"0": {"python": 2.0}}}'
        for content in (None, "{", "{%s}" % table, '{"timing_program_s": 0, %s}' % table):
            with self.subTest(content=content):
                if os.path.exists(path):
                    os.remove(path)
                if content is not None:
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(content)
                with mock.patch.object(self.tool, "LIMITS_PATH", path):
                    status, out, err, timed = self.run_tool()
                self.assertEqual((status, out, timed), (2, "", False))
                self.assertIn("cannot read the published result (or give --published)", err)


class FakeClock:
    """In place of the time module: a sleep moves the clock at once."""

    def __init__(self):
        self.now, self.slept = 100.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class LoadTests(unittest.TestCase):
    """The wait for a busy machine, and what a marking says of it. No load is read and nothing sleeps."""

    def settle(self, loads, wait_s=600):
        clock = FakeClock()
        with mock.patch.object(LOAD, "load_1m", side_effect=loads), mock.patch.object(LOAD, "time", clock):
            return LOAD.settle(wait_s), clock.slept

    def test_an_idle_machine_is_not_waited_for(self):
        self.assertEqual(self.settle([LOAD.LIMIT]), ((LOAD.LIMIT, 0.0), []))

    def test_the_wait_ends_when_the_load_has_fallen_or_the_time_is_up(self):
        self.assertEqual(self.settle([3.0, 2.5, 1.5]), ((1.5, 10.0), [5.0, 5.0]))
        self.assertEqual(self.settle([3.0, 2.9, 2.8, 2.7], wait_s=12), ((2.7, 12.0), [5.0, 5.0, 2.0]))

    def marked(self, loads):
        """(the grade, what was printed) of a program marked with these loads; nothing is compiled or run."""
        cfg = types.SimpleNamespace(limits_json=os.path.join(TINY, "limits.json"), machine_factor=1.0,
                                    sandbox_mem_mb=None, sandbox_cpus=None, compile_timeout_s=60)
        tcfg = {"tests_dir": os.path.join(TINY, "tests"), "rung_policy": "own"}
        out = io.StringIO()
        with mock.patch.object(LOAD, "load_1m", side_effect=loads), mock.patch.object(LOAD, "time", FakeClock()), \
                mock.patch.object(R.G, "grade_dir", return_value={"all_pass": True}), contextlib.redirect_stdout(out):
            grade = R.grade_attempt(cfg, "tiny", tcfg, "python", 0, GOOD, os.path.join(WORK, "load-marking"))
        return grade, out.getvalue()

    def test_a_marking_holds_the_load_and_the_wait_which_is_not_marking_time(self):
        grade, out = self.marked([2.6, 1.9])
        self.assertEqual((grade["status"], grade["load_1m"], grade["load_wait_s"], out), ("graded", 1.9, 5.0, ""))
        self.assertLess(grade["grade_wall_s"], 5)

    def test_a_machine_that_stays_busy_is_marked_all_the_same_with_a_warning(self):
        grade, out = self.marked([2.5] * 100)
        self.assertEqual((grade["status"], grade["load_1m"], grade["load_wait_s"]), ("graded", 2.5, R.LOAD_WAIT_S))
        self.assertIn("warning: marking with a 1-minute load of 2.50, above 2.0", out)


class CommittedConfigTests(unittest.TestCase):
    def test_committed_configs_load_and_hold_key_names_only(self):
        catalogue = CF.load_catalogue()
        self.assertEqual(sorted(catalogue), ["local", "openrouter"])
        for entry in catalogue.values():
            self.assertLessEqual(set(entry), {"base_url", "kind", "billing", "key"})
        self.assertEqual({e.get("key") for e in catalogue.values()}, {None, "openrouter"})
        example = CF.load_run_file(os.path.join(HARNESS, "run.example.json"))
        self.assertEqual(catalogue[example["endpoint"]]["kind"], "openrouter")
        self.assertTrue(example["provider"])
        self.assertGreater(example["budget_usd"], 0)


class KeyFileTests(ConfigBase):
    def keyed(self, s):
        return self.start(self.run_file({"base_url": s.base_url, "key": "t", "billing": "free"}))

    def test_a_trailing_newline_is_accepted(self):
        for end in ("", "\n", "\r\n"):
            with self.subTest(end=repr(end)):
                self.key_file(KEY + end)
                self.assertEqual(CF.read_key("t"), KEY)

    def test_an_unusable_key_file_stops_before_any_request(self):
        with MockServer() as s:
            self.side_dir()
            keys, target = CF.KEYS_DIR, os.path.join(self.side_dir(), "elsewhere")
            path = os.path.join(keys, "t")

            def check(why):
                self.assertIn(why, self.refused(s, self.keyed(s), hidden=(KEY, "zqshort")))

            def fresh(content, mode=0o600):
                if os.path.lexists(path):
                    os.remove(path)
                self.key_file(content, mode=mode)

            check("cannot be opened")                      # missing
            for content, why in (("", "empty"), (KEY + "\n" + KEY + "\n", "one key"), (KEY + "\n\n", "one key"),
                                 ("zqshort\n", "one key")):
                fresh(content)
                check(why)
            fresh(KEY, mode=0o644)
            check("mode 600")
            fresh(KEY)
            os.chmod(keys, 0o755)
            check("mode 700")
            os.chmod(keys, 0o700)
            with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
                check("not owned by you")
            os.replace(path, target)
            os.symlink(target, path)
            check("cannot be opened")
            os.remove(path)
            os.mkfifo(path, 0o600)
            check("not a regular file")
            fresh(KEY)
            real = keys + "-real"
            os.rename(keys, real)
            os.symlink(real, keys)
            check("not a real directory")
            os.remove(keys)
            check("cannot be found")

    def test_a_bad_key_name_is_refused(self):
        with MockServer() as s:
            for name in ("../zqvalue", "zq value", "z" * 65):
                with self.subTest(name=name):
                    path = self.run_file({"base_url": s.base_url, "key": name, "billing": "free"})
                    self.refused(s, self.start(path), hidden=("zq",))
                    with self.assertRaises(CF.ConfigError):
                        CF.read_key(name)


class ArgumentEchoTests(ConfigBase):
    def test_no_typed_value_is_printed(self):
        value = "zqvalue"
        with MockServer() as s:
            for extra in (["--api-key", value], ["--api-key=" + value], ["--apikey", value], ["--apikey=" + value],
                          ["--m=" + value], ["--dry-run=" + value], ["--max-tokens", value], ["--rungs", value],
                          ["--billing", value], [value]):
                with self.subTest(extra=extra[0]):
                    err = self.refused(s, self.args(s, *extra), hidden=(value,))
                    self.assertTrue(err.startswith("usage: "), err)
                    if extra[0].split("=")[0] == "--api-key":
                        self.assertIn("--api-key was removed", err)
            self.assertIn("--max-tokens", self.refused(s, self.args(s, "--max-tokens", value)))


class StrictConfigTests(ConfigBase):
    def test_strict_json_in_the_catalogue_and_the_run_file(self):
        with MockServer() as s:
            url = s.base_url
            good = '"base_url": "%s", "kind": "openai", "billing": "free"' % url
            for text in ('{"endpoints": {"a": {%s, "x": NaN}}}', '{"endpoints": {"a": {%s, "x": Infinity}}}',
                         '{"endpoints": {"a": {%s, "x": -Infinity}}}', '{"endpoints": {"a": {%s, "x": 1e999}}}',
                         '{"endpoints": {}, "endpoints": {"a": {%s}}}', '{"endpoints": {"a": {%s, "billing": "free"}}}',
                         '{"endpoints": {"a": {%s, "api_key": "zqvalue"}}}'):
                with self.subTest(catalogue=text):
                    path = self.write("endpoints.json", text % good)
                    with mock.patch.object(CF, "CATALOGUE_PATH", path):
                        self.refused(s, self.start(self.run_file("a")), hidden=("zqvalue",))
            self.catalogue(a=self.entry(url))
            whole = '{"endpoint": "a", "models": ["m"], %s}'
            nested = '{"endpoint": {"base_url": "%s", "billing": "free", "billing": "free"}, "models": ["m"]}' % url
            texts = [whole % field for field in (
                '"cap_s": NaN', '"cap_s": Infinity', '"cap_s": -Infinity', '"cap_s": 1e999', '"temperature": 1e999',
                '"repeats": 1, "repeats": 1', '"max_tokens": 0', '"max_tokens": true', '"max_tokens": 1.5', '"repeats": 0',
                '"rungs": [-1]', '"rungs": [false]', '"seed_base": -1', '"cap_s": 0', '"cap_s": -1', '"cap_s": 86401',
                '"temperature": -0.1', '"temperature": 2.1', '"temperature": null', '"tasks": "tiny"', '"other": 1')]
            for text in texts + [nested]:
                with self.subTest(run_file=text):
                    self.refused(s, self.start(self.write("run.local.json", text)), hidden=("86401",))
            err = self.refused(s, self.start(self.write("run.local.json", whole % '"api_key": "zqvalue"')), hidden=("zqvalue",))
            self.assertIn("keys do not go in config files", err)

    def test_number_options_are_checked(self):
        with MockServer() as s:
            for option, value in (("--cap-s", "nan"), ("--cap-s", "inf"), ("--cap-s", "-1"), ("--cap-s", "0"),
                                  ("--temperature", "nan"), ("--temperature", "inf"), ("--temperature", "-1"),
                                  ("--max-tokens", "0"), ("--repeats", "0"), ("--seed-base", "-1"), ("--rungs", "-1"),
                                  ("--machine-factor", "nan")):
                with self.subTest(option=option, value=value):
                    err = self.refused(s, self.args(s, option + "=" + value), hidden=() if value == "0" else (value,))
                    self.assertTrue(err.startswith("config: "), err)


class SeveralModelsTests(ConfigBase):
    def two(self, s, *extra, models=("m-one", "m-two"), rungs=(0,), repeats=1):
        self.catalogue(mock=self.entry(s.base_url))
        path = self.run_file("mock", models=list(models), rungs=list(rungs), repeats=repeats)
        return ["--run-file", path, "--archive", self.dir, "--tasks-file", os.path.join(TINY, "tasks.json"), "--no-grade", *extra]

    def summary(self, model):
        folder = os.path.join(self.dir, model)
        names = [n for n in os.listdir(folder) if n.startswith("run-")]
        self.assertEqual(len(names), 1)
        return A.load_verified(os.path.join(folder, names[0]))

    def test_each_model_has_its_own_warm_up_records_and_summary(self):
        with MockServer() as s:
            self.assertEqual(self.main(self.two(s))[0], 0)
            self.assertEqual([r["model"] for r in s.requests], ["m-one", "m-one", "m-two", "m-two"])
        for model in ("m-one", "m-two"):
            summary = self.summary(model)
            self.assertEqual((summary["model"], summary["exit"], len(summary["attempted"])), (model, 0, 1))

    def test_a_failed_warm_up_goes_on_to_the_next_model(self):
        with MockServer() as s:
            s.script = [{"status": 500}] * 4
            self.assertEqual(self.main(self.two(s))[0], 4)
            self.assertEqual(len(s.requests), 6)
        self.assertEqual(self.summary("m-one")["exit"], 4)
        self.assertEqual((self.summary("m-two")["exit"], len(self.summary("m-two")["attempted"])), (0, 1))

    def test_too_many_errors_go_on_to_the_next_model(self):
        with MockServer() as s:
            s.script = [{"status": 500}] * 12
            self.assertEqual(self.main(self.two(s, "--no-warmup", rungs=(0, 1), repeats=2))[0], 5)
            self.assertEqual(len(s.requests), 16)
        self.assertEqual((self.summary("m-one")["exit"], self.summary("m-one")["errors"]), (5, 3))
        self.assertEqual((self.summary("m-two")["exit"], len(self.summary("m-two")["attempted"])), (0, 4))

    def test_the_first_failure_is_the_exit_status(self):
        with MockServer() as s:
            s.default = {"status": 500}
            s.script = [{"status": 500}] * 4 + [{"content": "OK"}]     # m-one: warm-up fails; m-two: warm-up, then errors
            self.assertEqual(self.main(self.two(s, "--max-consecutive-errors", "1"))[0], 4)
        self.assertEqual(self.summary("m-two")["exit"], 5)

    def test_a_gate_failure_stops_before_the_second_model(self):
        with MockServer() as s:
            self.assertEqual(self.main(self.two(s, "--gate-cmd", "false"))[0], 3)
            self.assertEqual(s.requests, [])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "m-two")))

    def test_two_models_with_one_record_folder_are_refused(self):
        with MockServer() as s:
            self.assertIn("record folder", self.refused(s, self.two(s, models=("a/b", "a:b"))))

    def test_dry_run_shows_the_run_size_and_uses_no_network(self):
        with MockServer() as s:
            self.assertEqual(self.main(self.two(s, "--model", "m-one", "--no-warmup"))[0], 0)
            argv = self.two(s, "--dry-run", rungs=(0, 1))
        blocked = AssertionError("a dry run must not look up or connect")
        with mock.patch.object(socket.socket, "connect", side_effect=blocked) as connect, \
                mock.patch.object(socket, "getaddrinfo", side_effect=blocked) as lookup:
            rc, out, err = self.main(argv)
            connect.assert_not_called()
            lookup.assert_not_called()
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[-1],
                         "models: 2, attempts: 4 (1 recorded, 3 to request), warm-ups: 2, budget: none (billing free)")


class FingerprintTests(ConfigBase):
    """A record holds a fingerprint; a resume over records made with other settings is refused."""

    FIELDS = {"url", "provider", "model", "max_tokens", "temperature", "seed", "extra_body", "cap_s", "prompt_sha256",
              "test_version", "limits_sha256", "container_version", "machine_factor", "kernel", "wsl_version"}

    def snapshot(self):
        out = {}
        for root, dirs, files in os.walk(self.dir):
            out[root] = sorted(dirs)
            for name in files:
                with open(os.path.join(root, name), "rb") as fh:
                    out[os.path.join(root, name)] = fh.read()
        return out

    def first(self, s, *extra, **kw):
        s.default = {"content": fence(GOOD)}
        rc, _, err = self.main(self.args(s, "--no-warmup", *extra, **kw))
        self.assertEqual(rc, 0, err)

    def resume_refused(self, servers, argv, field):
        """Exit 2, `field` named, nothing sent to any server, nothing in the archive changed, no URL printed."""
        sent = [len(s.requests) for s in servers]
        before = self.snapshot()
        rc, out, err = self.main(argv)
        self.assertEqual(rc, 2, err)
        self.assertIn(field, err)
        self.assertNotIn("127.0.0.1", out + err)
        self.assertNotIn("Traceback", out + err)
        self.assertEqual([len(s.requests) for s in servers], sent)
        self.assertEqual(self.snapshot(), before)
        return err

    def differing(self, err):
        return re.search(r"differing: ([a-z0-9_, ]+)", err).group(1).split(", ")

    def rewrite(self, change, rung=0):
        path = A.record_path(self.dir, "mock/model:1", "tiny", "python", rung, 1)
        rec = A.load_verified(path)
        change(rec)
        A.write_record(path, rec)

    def temp_tasks(self, spec_extra="", version="tiny-1", names=("tiny",)):
        with open(os.path.join(TINY, "SPEC.md"), encoding="utf-8") as fh:
            spec = fh.read().replace("<!-- END COMMON -->", spec_extra + "<!-- END COMMON -->")
        self.write("SPEC.md", spec)
        with open(os.path.join(TINY, "tasks.json"), encoding="utf-8") as fh:
            tasks = json.load(fh)
        return self.write("tasks.json", {n: dict(tasks[n], tests_version=version) for n in names})

    def test_a_record_holds_the_fingerprint(self):
        limits_file = os.path.join(TINY, "limits.json")
        with MockServer() as s:
            self.first(s, "--seed-base", "50", "--temperature", "0.5", "--max-tokens", "99", "--machine-factor", "1.25",
                       "--limits-json", limits_file)
            url = s.base_url
        rec = self.rec()
        self.assertEqual(set(rec["fingerprint"]), self.FIELDS)
        self.assertEqual(rec["fingerprint"], {
            "url": url, "provider": None, "model": "mock/model:1", "max_tokens": 99, "temperature": 0.5, "seed": 51,
            "extra_body": {"stream_options": {"include_usage": True}, "cache_prompt": False}, "cap_s": 30.0,
            "prompt_sha256": rec["prompt_sha256"], "test_version": "tiny-1", "limits_sha256": L.fingerprint(limits_file),
            "container_version": R.timing.container_version(), "machine_factor": 1.25, **R.host_versions()})
        self.assertEqual(rec["record_schema"], 3)

    def test_each_changed_setting_is_refused_and_named(self):
        limits_file = os.path.join(TINY, "limits.json")
        with open(limits_file, encoding="utf-8") as fh:
            limits = json.load(fh)
        other_limits = self.write("limits.json", dict(limits, timing_program_s=123.0))
        cases = [("max_tokens", ["--max-tokens", "55"]), ("temperature", ["--temperature", "0.5"]),
                 ("seed", ["--seed-base", "5"]), ("cap_s", ["--cap-s", "31"]),
                 ("limits_sha256", ["--limits-json", other_limits]), ("machine_factor", ["--machine-factor", "1.5"])]
        with MockServer() as s:
            self.first(s, "--limits-json", limits_file)
            again = self.args(s, "--limits-json", limits_file, "--repeats", "2")
            for field, extra in cases:
                with self.subTest(field):
                    err = self.resume_refused([s], again + extra, field)
                    self.assertEqual(self.differing(err)[0], field)
                    self.assertIn("1 records", err)
            err = self.resume_refused([s], again + ["--machine-factor", "1.5", "--gate-cmd", "false"], "machine_factor")
            self.assertIn("recorded 1.0, now 1.5", err)
            with mock.patch.object(R.timing, "container_version", return_value="0" * 64):
                self.assertEqual(self.differing(self.resume_refused([s], again, "container_version")), ["container_version"])

    def test_a_temperature_that_was_set_against_unset_or_another(self):
        with MockServer() as s:
            self.first(s, "--temperature", "0.5")
            for extra in ([], ["--temperature", "0.7"]):
                err = self.resume_refused([s], self.args(s, "--repeats", "2", *extra), "temperature")
                self.assertEqual(self.differing(err), ["temperature"])

    def test_another_url(self):
        with MockServer() as s, MockServer() as other:
            self.first(s)
            err = self.resume_refused([s, other], self.args(other, "--repeats", "2"), "url")
            self.assertEqual(self.differing(err), ["url"])

    def test_another_model_in_the_same_folder(self):
        with MockServer() as s:
            self.first(s)
            argv = self.args(s, "--repeats", "2", "--model", "mock:model/1")
            self.assertEqual(self.differing(self.resume_refused([s], argv, "model")), ["model"])

    def test_a_changed_prompt_or_test_version(self):
        with MockServer() as s:
            path = self.temp_tasks()
            self.first(s, "--tasks-file", path)
            argv = self.args(s, "--tasks-file", path, "--repeats", "2")
            self.temp_tasks(spec_extra="One more line.\n")
            self.assertEqual(self.differing(self.resume_refused([s], argv, "prompt_sha256")), ["prompt_sha256"])
            self.temp_tasks(version="tiny-2")
            self.assertEqual(self.differing(self.resume_refused([s], argv, "test_version")), ["test_version"])

    def test_a_record_of_a_task_that_left_the_tasks_file(self):
        with MockServer() as s:
            path = self.temp_tasks(names=("tiny", "tiny_own"))
            self.first(s, "--tasks-file", path, tasks="tiny_own")
            self.temp_tasks()
            self.resume_refused([s], self.args(s, "--tasks-file", path, "--cap-s", "31"), "cap_s")
            self.first(s, "--tasks-file", path)

    def test_another_provider_or_extra_body(self):
        with MockServer() as s:
            self.first(s)
            argv = self.args(s, "--repeats", "2")
            original = self.rec()["fingerprint"]
            for field, value in (("provider", "other-slug"), ("extra_body", {"cache_prompt": True})):
                self.rewrite(lambda rec: rec.update(fingerprint=dict(original, **{field: value})))
                self.assertEqual(self.differing(self.resume_refused([s], argv, field)), [field])

    def test_other_languages_do_not_hide_another_machine_factor(self):
        with MockServer() as s:
            self.first(s)
            self.resume_refused([s], self.args(s, "--machine-factor", "2", lang="go"), "machine_factor")

    def test_no_grade_is_written_with_another_machine_factor(self):
        with MockServer() as s:
            self.first(s)
            argv = [a for a in self.args(s, "--machine-factor", "2") if a != "--no-grade"]
            self.resume_refused([s], argv, "machine_factor")
        self.assertFalse(os.path.exists(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1))))

    def test_a_mismatch_in_the_second_model_stops_the_first(self):
        with MockServer() as s:
            self.first(s, "--model", "second")
            self.catalogue(mock=self.entry(s.base_url))
            path = self.run_file("mock", models=["mock/model:1", "second"], cap_s=31)
            self.resume_refused([s], ["--run-file", path, "--archive", self.dir, "--tasks-file",
                                      os.path.join(TINY, "tasks.json"), "--no-grade"], "cap_s")

    def test_records_without_a_fingerprint_are_refused(self):
        with MockServer() as s:
            self.first(s)
            self.rewrite(lambda rec: rec.pop("fingerprint"))
            err = self.resume_refused([s], self.args(s, "--repeats", "2"), "without a fingerprint")
            self.assertIn("move them aside", err)

    def test_a_matching_resume_goes_on(self):
        with MockServer() as s:
            self.first(s)
            path = A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)
            with open(path, "rb") as fh:
                before = fh.read()
            self.first(s, "--repeats", "2", lang="python,go")
            self.assertEqual(len(s.requests), 4)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), before)
        for lang, rep in (("python", 2), ("go", 1), ("go", 2)):
            self.assertEqual(self.rec(rep=rep, lang=lang)["outcome"], "ok")


    def host(self, kernel="6.6.1-microsoft-standard-WSL2", wsl_version="2.0.0.0"):
        return mock.patch.object(R, "host_versions", return_value={"kernel": kernel, "wsl_version": wsl_version})

    def test_a_resume_on_the_same_machine_goes_on(self):
        with MockServer() as s, self.host():
            self.first(s)
            self.first(s, "--repeats", "2")
            self.assertEqual(len(s.requests), 2)

    def test_a_changed_kernel_or_wsl_version_is_refused(self):
        with MockServer() as s:
            with self.host():
                self.first(s)
            argv = self.args(s, "--repeats", "2")
            for field, change in (("kernel", {"kernel": "6.6.2-microsoft-standard-WSL2"}),
                                  ("wsl_version", {"wsl_version": "2.0.1.0"})):
                with self.subTest(field), self.host(**change):
                    err = self.resume_refused([s], argv, field)
                    self.assertEqual(self.differing(err), [field])
                    self.assertIn("run harness/tools/time_machine again and use another --archive", err)
            with self.host(wsl_version="unknown"):
                err = self.resume_refused([s], argv, "wsl_version")
                self.assertIn("the WSL version could not be read", err)
                self.assertNotIn("time_machine", err)
                err = self.resume_refused([s], argv + ["--max-tokens", "7"], "max_tokens")
                self.assertEqual(self.differing(err), ["max_tokens", "wsl_version"])
                self.assertNotIn("could not be read", err)
                self.assertNotIn("time_machine", err)
            with self.host(kernel="6.7.0", wsl_version="unknown"):
                err = self.resume_refused([s], argv, "kernel")
                self.assertIn("run harness/tools/time_machine again", err)
                self.assertNotIn("could not be read", err)

    def test_a_stored_unknown_wsl_version_is_a_changed_machine(self):
        with MockServer() as s:
            with self.host(wsl_version="unknown"):
                self.first(s)
            with self.host():
                err = self.resume_refused([s], self.args(s, "--repeats", "2"), "wsl_version")
            self.assertEqual(self.differing(err), ["wsl_version"])
            self.assertIn("run harness/tools/time_machine again and use another --archive", err)
            self.assertNotIn("could not be read", err)

    def test_a_record_without_the_host_versions_is_refused(self):
        with MockServer() as s:
            self.first(s)

            def strip(rec):
                for name in R.HOST_FIELDS:
                    del rec["fingerprint"][name]
            self.rewrite(strip)
            err = self.resume_refused([s], self.args(s, "--repeats", "2"), "kernel")
            self.assertEqual(self.differing(err), ["kernel", "wsl_version"])

    def test_a_grade_only_resume_on_a_changed_machine_is_refused(self):
        with MockServer() as s:
            with self.host():
                self.first(s)
            argv = [a for a in self.args(s) if a != "--no-grade"]
            with self.host(kernel="6.7.0"):
                self.resume_refused([s], argv, "kernel")


class StartingCodeTests(ConfigBase):
    """A task with "start" hands the model an existing program and a request to change it, in a chosen report style."""

    CODE = {"python": 'import sys\n# `` ``` ```` backticks, {braces} and {{doubled}} ones %s\nd = {"a": 0}\n'
                      'print(sum(int(x) for x in sys.stdin.read().split()))\n',
            "go": "package main\r\n\r\nfunc main() { /* {0} ``` */ }"}       # CRLF, and no newline at the end
    REQUESTS = {"symptoms": "The totals are wrong for {large} inputs.\n", "inputs": "The file `r0_a` gives a wrong sum.\n",
                "recurrence": "It has become slow.\n"}
    SENTENCE = "`%s` holds an existing program: it is the program to change."
    PINNED = "3407be3ef6fe4bab78bcf150a641a4b12ab2634a87761744b3ee062a2d084c21"     # tiny, level 0, Python

    def setUp(self):
        super().setUp()
        self.private = os.path.join(self.side_dir(), "private")
        shutil.copytree(TINY, self.private)
        for language, code in self.CODE.items():
            self.put("start." + language, code)
        for style, text in self.REQUESTS.items():
            self.put(style + ".md", text)
        self.tasks = self.write_tasks()

    def put(self, name, content):
        with open(os.path.join(self.private, name), "wb") as fh:
            fh.write(content if isinstance(content, bytes) else content.encode("utf-8"))

    def write_tasks(self, fix=None):
        """A tasks file with "tiny" (no starting code), "fix" (two styles; `fix` replaces its start) and "fix_one"."""
        task = {"spec": "SPEC.md", "tests_dir": "tests", "tests_version": "tiny-1", "rungs": [0, 1], "rung_policy": "nested"}
        if fix is None:
            fix = {"files": {"python": "start.python", "go": "start.go"},
                   "requests": {"symptoms": "symptoms.md", "inputs": "inputs.md"}}
        one = {"files": {"python": "start.python"}, "requests": {"recurrence": "recurrence.md"}}
        path = os.path.join(self.private, "tasks.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"tiny": task, "fix": dict(task, start=fix), "fix_one": dict(task, start=one)}, fh)
        return path

    def argv(self, s, *extra, tasks="fix", **kw):
        return self.args(s, "--tasks-file", self.tasks, "--no-warmup", *extra, tasks=tasks, **kw)

    def run_ok(self, s, *extra, **kw):
        s.default = {"content": fence(GOOD)}
        rc, _, err = self.main(self.argv(s, *extra, **kw))
        self.assertEqual(rc, 0, err)

    def resume_refused(self, s, *extra, **kw):
        sent = len(s.requests)
        rc, _, err = self.main(self.argv(s, *extra, **kw))
        self.assertEqual(rc, 2, err)
        self.assertIn("differing: prompt_sha256)", err)
        self.assertEqual(len(s.requests), sent)

    def test_a_single_shot_prompt_holds_the_request_and_the_code_verbatim(self):
        code = self.CODE["python"]
        with MockServer() as s:
            self.run_ok(s, "--report-style", "symptoms")
            sent = s.requests[0]["messages"][0]["content"]
        rec = self.rec(task="fix")
        self.assertEqual(rec["prompt"], sent)
        parts = ["There are at most 100 integers.", "The totals are wrong for {large} inputs.",
                 self.SENTENCE % "solution.py", "\n\n`````python\n" + code + "`````\n\n## Environment"]
        places = [sent.index(part) for part in parts]
        self.assertEqual(places, sorted(places))
        self.assertNotIn("r0_a", sent)                      # only the chosen request
        self.assertEqual(rec["start"], {"style": "symptoms", "file_sha256": P.sha256_text(code),
                                        "request_sha256": P.sha256_text(self.REQUESTS["symptoms"])})

    def test_two_languages_work_in_one_archive(self):
        with MockServer() as s:
            self.run_ok(s, "--report-style", "inputs", lang="python,go")
            self.run_ok(s, "--report-style", "inputs", lang="python,go")
            self.assertEqual(len(s.requests), 2)            # the second run skips both
        python, go = (self.rec(task="fix", lang=lang) for lang in ("python", "go"))
        self.assertIn(self.CODE["python"], python["prompt"])
        self.assertIn("\n````go\n" + self.CODE["go"] + "\n````\n", go["prompt"])
        self.assertIn(self.SENTENCE % "solution.go", go["prompt"])
        self.assertEqual(go["start"]["file_sha256"], P.sha256_text(self.CODE["go"]))
        self.assertNotEqual(python["start"]["file_sha256"], go["start"]["file_sha256"])

    def test_what_cannot_be_run_is_refused_before_anything_is_written_or_sent(self):
        two = {"files": {"python": "start.python"}, "requests": {"symptoms": "symptoms.md", "inputs": "inputs.md"}}
        over = b"#" * (P.MAX_START_BYTES + 1)
        style = ["--report-style", "symptoms"]
        cases = [
            ("unknown style", {}, ["--report-style", "typed-by-hand"], "python", "no task of the tasks file has that"),
            ("no style chosen", {}, [], "python", "choose one of its report styles with --report-style (inputs, symptoms)"),
            ("no requests", {"fix": dict(two, requests={})}, [], "python", "its start has no requests"),
            ("not an object", {"fix": "start.python"}, [], "python", "its start has no requests"),
            ("language without a file", {}, style, "python,rust", "there is no starting file for rust"),
            ("missing file", {"fix": dict(two, files={"python": "gone.py"})}, style, "python",
             "starting file for python cannot be read"),
            ("blank file", {"start.python": " \n\n"}, style, "python", "starting file for python is blank"),
            ("file not UTF-8", {"start.python": b"print(1)\xff"}, style, "python", "starting file for python is not UTF-8"),
            ("file too large", {"start.python": over}, style, "python", "starting file for python is over 1048576 bytes"),
            ("missing request", {"fix": dict(two, requests={"symptoms": "gone.md"})}, style, "python",
             "request of the report style cannot be read"),
            ("blank request", {"symptoms.md": "\n"}, style, "python", "request of the report style is blank"),
            ("request not UTF-8", {"symptoms.md": b"\xfe"}, style, "python", "request of the report style is not UTF-8"),
            ("NUL in the file", {"start.python": b"print(1)\x00\n"}, style, "python", "starting file for python holds a NUL byte"),
            ("NUL in the request", {"symptoms.md": b"wrong\x00\n"}, style, "python", "request of the report style holds a NUL byte"),
        ]
        with MockServer() as s:
            for label, change, extra, lang, message in cases:
                for dry in ([], ["--dry-run"]):
                    with self.subTest(label, dry=bool(dry)):
                        shutil.rmtree(self.private)
                        shutil.copytree(TINY, self.private)
                        for language, code in self.CODE.items():
                            self.put("start." + language, code)
                        for name, text in self.REQUESTS.items():
                            self.put(name + ".md", text)
                        self.write_tasks(change.get("fix"))
                        for name, content in change.items():
                            if name != "fix":
                                self.put(name, content)
                        err = self.refused(s, self.argv(s, *extra, *dry, lang=lang))
                        self.assertIn(message, err)
                        self.assertNotIn("typed-by-hand", err)

    def test_a_starting_file_of_exactly_the_limit_is_taken(self):
        self.put("start.python", b"#" * P.MAX_START_BYTES)
        tasks = P.load_tasks(self.tasks)
        P.choose_start(tasks, ["fix"], ["python"], "inputs")
        self.assertEqual(len(P.start_file(tasks["fix"], "python")), P.MAX_START_BYTES)

    def test_a_changed_program_request_or_style_refuses_a_resume(self):
        with MockServer() as s:
            self.run_ok(s, "--report-style", "symptoms")
            self.resume_refused(s, "--report-style", "inputs")
            self.put("start.python", self.CODE["python"] + "# changed\n")
            self.resume_refused(s, "--report-style", "symptoms")
            self.put("start.python", self.CODE["python"])
            self.put("symptoms.md", "Another complaint.\n")
            self.resume_refused(s, "--report-style", "symptoms")

    def test_a_later_run_of_other_tasks_takes_the_stored_style(self):
        with MockServer() as s:
            self.run_ok(s, "--report-style", "symptoms")
            first = self.rec(task="fix")
            self.run_ok(s, tasks="fix_one")                             # "fix" is not selected: no style is needed
            self.run_ok(s, "--report-style", "inputs", tasks="tiny")    # nor does another style touch it
            self.run_ok(s, "--report-style", "inputs", tasks="fix_one", rungs="1")
            self.assertEqual(len(s.requests), 4)
            self.assertEqual(self.rec(task="fix"), first)
            self.assertNotIn("start", self.rec(task="tiny"))
            self.assertEqual(self.rec(task="tiny")["prompt_sha256"], self.PINNED)
            self.resume_refused(s, "--report-style", "inputs", tasks="fix,fix_one")
            path = A.record_path(self.dir, "mock/model:1", "fix", "python", 0, 1)
            del first["start"]                                          # no stored style: not the same settings
            A.write_record(path, first)
            self.resume_refused(s, tasks="tiny")

    def test_tasks_with_different_style_names_run_together(self):
        with MockServer() as s:
            self.run_ok(s, "--report-style", "inputs", tasks="fix,fix_one,tiny")
            self.run_ok(s, "--report-style", "inputs", tasks="fix,fix_one,tiny")
            self.assertEqual(len(s.requests), 3)
        self.assertEqual([self.rec(task=t)["start"]["style"] for t in ("fix", "fix_one")], ["inputs", "recurrence"])
        self.assertNotIn("start", self.rec(task="tiny"))

    def test_a_task_without_starting_code_has_the_prompt_it_always_had(self):
        built = P.build_prompt(P.load_tasks(os.path.join(TINY, "tasks.json"))["tiny"], 0, "python")
        self.assertEqual(built["prompt_sha256"], self.PINNED)
        self.assertNotIn("start", built)

    def test_the_run_file_names_the_style_and_the_command_line_wins(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            self.catalogue(mock=self.entry(s.base_url))
            path = self.run_file("mock", tasks=["fix"], report_style="inputs")
            for archive, extra, style in (("a", [], "inputs"), ("b", ["--report-style", "symptoms"], "symptoms")):
                folder = os.path.join(self.dir, archive)
                rc, _, err = self.main(self.start(path, "--tasks-file", self.tasks, "--archive", folder, *extra))
                self.assertEqual(rc, 0, err)
                rec = A.load_verified(A.record_path(folder, "mock/model:1", "fix", "python", 0, 1))
                self.assertEqual(rec["start"]["style"], style)
        for bad in (1, "", ["inputs"]):
            with self.subTest(bad=bad), self.assertRaises(CF.ConfigError):
                CF.load_run_file(self.run_file("mock", report_style=bad))


class StartingGradeTests(ConfigBase):
    """The "start" block of the grade of a task with starting code, and the list of failing tests (fails) it needs.
    No sandbox: a program passes the tests whose names are words of it."""

    START = "# r0_b\nprint('the starting program')\n"
    PARTLY = "# r0_a r0_b\n"
    FULLY = "# r0_a r0_b r1_a\n"
    FAILS = {"python": ["r1_a", "r0_a"]}

    def setUp(self):
        super().setUp()
        self.private = os.path.join(self.side_dir(), "private")
        shutil.copytree(TINY, self.private)
        self.put("start.py", self.START)
        self.put("symptoms.md", "The totals are wrong.\n")
        self.tasks = os.path.join(self.private, "tasks.json")
        self.limits = os.path.join(self.private, "limits.json")
        self.write_limits("tiny", "fix")
        self.write_tasks(self.FAILS)
        self.markings = []
        for patch in (mock.patch.object(R.G, "grade_dir", self.grade_dir),
                      mock.patch.object(R.timing, "require_image")):        # a cached pass asks for the image
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, name, content):
        with open(os.path.join(self.private, name), "w", encoding="utf-8", newline="") as fh:
            fh.write(content)

    def write_limits(self, *tasks):
        of = {str(rung): {"python": 5.0, "go": 5.0} for rung in (0, 1)}
        self.put("limits.json", json.dumps({"timing_program_s": 0.5, "limits": {t: of for t in tasks}}))

    def write_tasks(self, fails, rungs=(0, 1), policy="nested"):
        """A tasks file with "tiny" (no starting code) and "fix"; fails None leaves the list out."""
        task = {"spec": "SPEC.md", "tests_dir": "tests", "tests_version": "tiny-1", "rungs": [0, 1], "rung_policy": "nested"}
        start = {"files": {"python": "start.py", "go": "start.py"}, "requests": {"symptoms": "symptoms.md"}}
        if fails is not None:
            start["fails"] = fails
        fix = dict(task, rungs=list(rungs), rung_policy=policy, start=start)
        self.put("tasks.json", json.dumps({"tiny": task, "fix": fix}))

    def grade_dir(self, language, src, build, tests_dir, limits, emit=print, names=None, **kw):
        with open(os.path.join(src, P.load_languages()[language]["entry_file"]), encoding="utf-8") as fh:
            words = fh.read().split()
        self.markings.append(list(names))
        for name in names:
            hashes = {key: R.G.sha256_file(os.path.join(tests_dir, name + suffix))
                      for key, suffix in (("input_sha256", ".in"), ("expected_sha256", ".out"))}
            emit(json.dumps(dict(hashes, test=name, status="pass" if name in words else "wrong-answer")))
        passed = len(set(names).intersection(words))
        return {"total": len(names), "pass": passed, "all_pass": passed == len(names), "grader_version": "3"}

    def argv(self, s, *extra, tasks="fix", **kw):
        argv = self.args(s, "--tasks-file", self.tasks, "--limits-json", self.limits, "--no-warmup", *extra,
                         tasks=tasks, **kw)
        return [a for a in argv if a != "--no-grade"] + (["--no-grade"] if "--no-grade" in extra else [])

    def ran(self, s, *extra, **kw):
        rc, out, err = self.main(self.argv(s, *extra, **kw))
        self.assertEqual(rc, 0, err)
        return out

    def path(self, rung=0, task="fix", archive=None):
        return A.record_path(archive or self.dir, "mock/model:1", task, "python", rung, 1)

    def graded(self, rung=0, task="fix", archive=None):
        return A.load_verified(A.grade_path(self.path(rung, task, archive)))

    def block(self, tests, passed, fails, fixed, unchanged):
        return {"tests": tests, "passed": passed, "fails": fails, "fixed": fixed, "unchanged": unchanged}

    def test_the_block_for_unchanged_partly_fixed_fully_fixed_and_no_code_answers(self):
        both = ["r0_a", "r1_a"]
        cases = [
            ("unchanged", fence(self.START + "  \n\n"), (1, ["r0_a"], 0, True), (1, both, 0, True)),
            ("partly", fence(self.PARTLY), (2, ["r0_a"], 1, False), (2, both, 1, False)),
            ("fully", fence(self.FULLY), (2, ["r0_a"], 1, False), (3, both, 2, False)),
            ("no-code", "I cannot.", (0, ["r0_a"], 0, False), (0, both, 0, False)),
        ]
        with MockServer() as s:
            for label, answer, level0, level1 in cases:
                with self.subTest(label):
                    s.default = {"content": answer}
                    archive = os.path.join(self.dir, label)
                    self.ran(s, "--archive", archive, rungs="0,1")
                    self.assertEqual(self.graded(0, archive=archive)["start"], self.block(2, *level0))
                    self.assertEqual(self.graded(1, archive=archive)["start"], self.block(3, *level1))
        self.assertEqual(self.graded(archive=os.path.join(self.dir, "no-code"))["status"], "not-graded")

    def test_no_block_without_starting_code_nor_for_a_grade_error(self):
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.ran(s, tasks="tiny")
            self.assertEqual(self.graded(task="tiny")["status"], "graded")
            self.assertNotIn("start", self.graded(task="tiny"))
            self.write_limits("tiny")                   # none for "fix"
            other = os.path.join(self.dir, "other")     # other limits, so another archive
            with mock.patch.object(R, "check_start_programs", return_value=True):     # it would refuse the run
                self.ran(s, "--archive", other)
        self.assertEqual(self.graded(archive=other)["status"], "grade-error")
        self.assertNotIn("start", self.graded(archive=other))

    def test_no_block_for_an_endpoint_error_regraded_or_not(self):
        with MockServer() as s:
            s.default = {"status": 500}
            self.ran(s)
            self.assertNotIn("start", self.graded())
            os.rename(A.grade_path(self.path()), A.grade_path(self.path()) + ".aside")
            self.assertIn("grade-only not-graded", self.ran(s))
            self.assertEqual(len(s.requests), 4)
        self.assertEqual(self.graded()["reason"], "extraction-no-code")     # as it looks to a regrade
        self.assertNotIn("start", self.graded())

    def test_a_list_of_failing_tests_that_cannot_be_used_is_refused_at_start_up(self):
        cases = [
            ("no fails", None, {}, "for python is missing"),
            ("not an object", ["r0_a"], {}, "for python is missing"),
            ("a language without a list", self.FAILS, {"lang": "python,go"}, "for go is missing"),
            ("not a list", {"python": "r0_a"}, {}, "not a list of test names"),
            ("not names", {"python": [1]}, {}, "not a list of test names"),
            ("twice", {"python": ["r0_a", "r0_a"]}, {}, "names a test twice"),
            ("not a test", {"python": ["r0_a", "r9_x"]}, {}, "not a test of the task: r9_x"),
            ("empty", {"python": []}, {}, "no test that level 0 is marked on"),
            ("no test of a level", {"python": ["r1_a"]}, {}, "no test that level 0 is marked on"),
            ("no test of its own level", {"python": ["r0_a"]}, {"policy": "own"}, "no test that level 1 is marked on"),
        ]
        with MockServer() as s:
            for label, fails, how, message in cases:
                with self.subTest(label):
                    self.write_tasks(fails, policy=how.get("policy", "nested"))
                    argv = self.argv(s, rungs="0,1", lang=how.get("lang", "python"))
                    self.assertNotIn("--tests-list", argv)
                    err = self.refused(s, argv)
                    self.assertIn("starting code: task fix: ", err)
                    self.assertIn(message, err)

    def test_a_dry_run_and_a_run_that_marks_nothing_need_no_list(self):
        self.write_tasks(None)
        with MockServer() as s:
            self.ran(s, "--dry-run")
            self.assertEqual(s.requests, [])
            self.ran(s, "--no-grade")
            self.assertEqual(len(s.requests), 1)
        self.assertFalse(os.path.exists(A.grade_path(self.path())))

    def test_a_task_of_one_level_is_accepted_with_the_default_levels(self):
        self.write_tasks({"python": ["r0_a"]}, rungs=(0,))
        with MockServer() as s:
            s.default = {"content": fence(self.PARTLY)}
            self.ran(s, rungs="0,1,2")
            self.assertEqual(len(s.requests), 1)
        self.assertEqual(self.graded()["start"], self.block(2, 2, ["r0_a"], 1, False))

    def test_a_list_that_is_not_what_the_starting_program_does_is_refused_before_anything_is_sent(self):
        cases = [
            ("listed but passes", ["r0_a", "r0_b", "r1_a"], "task fix, python: listed but passed: r0_b"),
            ("fails but not listed", ["r0_a"], "task fix, python: not listed but not passed: r1_a (wrong-answer)"),
            ("both", ["r0_a", "r0_b"], "task fix, python: listed but passed: r0_b; not listed but not passed: r1_a"),
        ]
        with MockServer() as s:
            for label, fails, message in cases:
                with self.subTest(label):
                    self.write_tasks({"python": fails})
                    err = self.refused(s, self.argv(s, rungs="0,1"))
                    self.assertIn("is not what the starting program does. " + message, err)

    def test_every_language_that_differs_is_named_at_once(self):
        self.write_tasks({"python": ["r0_b"], "go": ["r0_b"]})
        with MockServer() as s:
            err = self.refused(s, self.argv(s, lang="python,go"))
        self.assertIn("task fix, python: listed but passed: r0_b", err)
        self.assertIn("task fix, go: listed but passed: r0_b", err)

    def test_each_test_of_the_selected_levels_is_marked_once(self):
        for policy, marked in (("nested", [["r0_a", "r0_b", "r1_a"]]), ("own", [["r0_a", "r0_b"], ["r1_a"]])):
            with self.subTest(policy), MockServer() as s:
                self.write_tasks(self.FAILS, policy=policy)
                self.markings.clear()
                s.default = {"content": fence(self.FULLY)}
                self.ran(s, "--archive", os.path.join(self.dir, policy), rungs="0,1")
                self.assertEqual(self.markings[:len(marked)], marked)
                self.assertEqual(len(self.markings), len(marked) + 2)      # then the two attempts

    def test_a_starting_program_that_cannot_be_marked_is_refused(self):
        self.write_limits("tiny")                   # none for "fix"
        with MockServer() as s:
            err = self.refused(s, self.argv(s))
        self.assertIn("task fix, python: the starting program cannot be marked: limits: no limit for fix", err)

    def test_the_gate_is_asked_before_a_starting_program_is_marked(self):
        with MockServer() as s:
            rc, _, err = self.main(self.argv(s, "--gate-cmd", "false"))
            self.assertEqual((rc, s.requests, self.markings, os.listdir(self.dir)), (3, [], [], []), err)
        self.assertIn("gate failed before marking a starting program", err)

    def test_the_time_of_the_start_checks_is_printed_once_also_when_the_run_stops_there(self):
        with MockServer() as s:
            for extra, status in ((["--model", "m-two"], 0), (["--gate-cmd", "false"], 3)):
                with self.subTest(extra):
                    rc, out, err = self.main(self.argv(s, *extra))
                    self.assertEqual(rc, status, err)
                    self.assertEqual(len(re.findall(r"^start checks: \d+\.\d s$", out, re.M)), 1, out)
            self.write_tasks({"python": ["r0_b"]})          # a wrong list
            rc, out, err = self.main(self.argv(s))
            self.assertEqual(rc, 2, err)
            self.assertEqual(out.count("start checks: "), 1, out)

    MARKS = "task fix, python: marking the starting program"
    CACHED = "task fix, python: starting program: cached pass"

    def cache_entries(self):
        folder = os.path.join(self.side_dir(), "start-cache")
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def with_cache(self, s, *extra, status=0, archive="a"):
        """(whether the starting program was marked, whether a cached pass was taken) of a run with --start-cache."""
        rc, out, err = self.main(self.argv(s, "--start-cache", os.path.join(self.side_dir(), "start-cache"), "--archive",
                                           os.path.join(self.dir, archive), *extra))
        self.assertEqual(rc, status, err)
        self.assertEqual(out.count("start checks: "), 1, out)
        return self.MARKS in out.splitlines(), self.CACHED in out.splitlines()

    def test_a_passed_check_is_not_made_again_nor_the_gate_or_the_load_asked_about_it(self):
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.assertEqual(self.with_cache(s), (True, False))
            self.assertEqual(len(self.cache_entries()), 1)
            self.markings.clear()
            with mock.patch.object(LOAD, "settle", side_effect=AssertionError("the load was waited for")):
                self.assertEqual(self.with_cache(s, "--gate-cmd", "false"), (False, True))      # a resume: nothing to do
            self.assertEqual(self.markings, [])
            with mock.patch.object(LOAD, "load_1m", return_value=9.0), mock.patch.object(R, "LOAD_WAIT_S", 0):
                self.assertEqual(self.with_cache(s, archive="b"), (False, True))        # the load is no part of the key
        self.assertEqual(len(self.cache_entries()), 1)

    def test_a_cached_pass_without_the_image_is_refused_before_anything_is_sent(self):
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.with_cache(s)
            sent = len(s.requests)
            with mock.patch.object(R.timing, "require_image", side_effect=R.timing.MeasureError("no image")):
                rc, out, err = self.main(self.argv(s, "--start-cache", os.path.join(self.side_dir(), "start-cache"),
                                                   "--archive", os.path.join(self.dir, "b")))
            self.assertEqual((rc, len(s.requests)), (2, sent), err)
        self.assertIn("task fix, python: the starting program cannot be marked: no image", err)
        self.assertNotIn(self.CACHED, out)

    def test_a_change_to_anything_that_decides_the_check_marks_the_program_again(self):
        def changed_file(name, edit):
            path = os.path.join(self.private, name)
            with open(path, "rb") as fh:
                before = fh.read()

            @contextlib.contextmanager
            def change():
                with open(path, "wb") as fh:
                    fh.write(edit(before))
                try:
                    yield
                finally:
                    with open(path, "wb") as fh:
                        fh.write(before)
            return change()

        def same():
            return contextlib.nullcontext()

        host = R.host_versions()
        cases = [
            ("program", changed_file("start.py", lambda b: b + b"# more\n"), []),
            ("test input", changed_file(os.path.join("tests", "r0_a.in"), lambda b: b + b"\n"), []),
            ("expected output", changed_file(os.path.join("tests", "r0_b.out"), lambda b: b + b"\n"), []),
            ("limits", changed_file("limits.json", lambda b: b.replace(b"5.0", b"6.0")), []),
            ("machine factor", same(), ["--machine-factor", "2"]),
            ("memory", same(), ["--sandbox-mem-mb", "2000"]),
            ("processors", same(), ["--sandbox-cpus", "2"]),
            ("compile timeout", same(), ["--compile-timeout-s", "60"]),
            ("container version", mock.patch.object(R.timing, "container_version", return_value="0" * 64), []),
            ("kernel", mock.patch.object(R, "host_versions", return_value=dict(host, kernel="9.9-other")), []),
            ("WSL version", mock.patch.object(R, "host_versions", return_value=dict(host, wsl_version="9.9.9")), []),
            ("harness code", mock.patch.object(R, "harness_hashes", return_value={"grade.py": "0" * 64}), []),
        ]
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.ran(s, "--no-grade", "--start-cache", os.path.join(self.side_dir(), "start-cache"), "--archive",
                     os.path.join(self.dir, "unmarked"))
            self.assertEqual(self.cache_entries(), [])                  # nothing is checked, so nothing is kept
            self.assertEqual(self.with_cache(s), (True, False))
            for number, (label, change, extra) in enumerate(cases):
                with self.subTest(label):
                    with change:
                        self.assertEqual(self.with_cache(s, *extra, archive=str(number)), (True, False))
            self.assertEqual(self.with_cache(s, archive="again"), (False, True))
        self.assertEqual(len(self.cache_entries()), len(cases) + 1)

    def test_a_changed_list_of_failing_tests_is_checked_and_a_failed_check_is_not_kept(self):
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.with_cache(s)
            kept = self.cache_entries()
            self.write_tasks({"python": ["r0_a"]})          # as good at level 0, but another list: checked again
            self.assertEqual(self.with_cache(s), (True, False))
            kept = self.cache_entries()
            self.assertEqual(len(kept), 2)
            self.write_tasks({"python": ["r0_b"]})          # wrong
            for _ in range(2):
                self.assertEqual(self.with_cache(s, status=2), (True, False))
            self.assertEqual(self.cache_entries(), kept)
            self.write_tasks(self.FAILS)
            self.write_limits("tiny")                       # none for "fix": it cannot be marked
            self.assertEqual(self.with_cache(s, status=2, archive="b"), (True, False))
        self.assertEqual(self.cache_entries(), kept)

    def test_the_cache_is_left_alone_when_bypassed_or_the_wsl_version_is_unknown(self):
        unknown = dict(R.host_versions(), wsl_version="unknown")
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            for _ in range(2):
                self.assertEqual(self.with_cache(s, "--no-start-cache"), (True, False))
                with mock.patch.object(R, "host_versions", return_value=unknown):
                    self.assertEqual(self.with_cache(s, archive="b"), (True, False))
            self.assertEqual(self.cache_entries(), [])
            self.with_cache(s)
            self.assertEqual(self.with_cache(s, "--no-start-cache"), (True, False))

    def test_a_damaged_entry_is_marked_again_and_a_cache_that_cannot_be_written_does_not_stop_the_run(self):
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.with_cache(s)
            entry = os.path.join(self.side_dir(), "start-cache", self.cache_entries()[0])
            for damage in (b"{", b"[]", b"{}"):
                with self.subTest(damage):
                    with open(entry, "wb") as fh:
                        fh.write(damage)
                    self.assertEqual(self.with_cache(s), (True, False))
                    self.assertEqual(self.with_cache(s), (False, True))
            rc, _, err = self.main(self.argv(s, "--start-cache", entry))        # a file, not a folder
        self.assertEqual(rc, 0, err)
        self.assertIn("warning: the starting-program cache cannot be written", err)

    def resume(self, s, status, *extra):
        sent = len(s.requests)
        rc, _, err = self.main(self.argv(s, *extra, tasks="tiny"))
        self.assertEqual(rc, status, err)
        self.assertEqual(len(s.requests), sent)
        return err

    def test_a_resume_over_markings_of_other_test_files_is_refused(self):
        tests = os.path.join(self.private, "tests")

        def put(name, data):
            with open(os.path.join(tests, name), "wb") as fh:
                fh.write(data)

        with open(os.path.join(tests, "r0_a.in"), "rb") as fh:
            given = fh.read()
        with open(os.path.join(tests, "r0_a.out"), "rb") as fh:
            expected = fh.read()
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.ran(s, tasks="tiny")
            for label, name, data in (("input", "r0_a.in", given + b"\n"), ("expected", "r0_a.out", expected + b"\n")):
                with self.subTest(label):
                    put(name, data)
                    err = self.resume(s, 2)
                    self.assertIn("1 markings were made on other test files (task tiny; tests r0_a)", err)
                    put("r0_a.in", given)
                    put("r0_a.out", expected)
                    self.resume(s, 0)
            with self.subTest("a new test"):
                put("r0_new.in", given)
                put("r0_new.out", expected)
                self.assertIn("(task tiny; tests r0_new)", self.resume(s, 2))
                os.remove(os.path.join(tests, "r0_new.in"))
                os.remove(os.path.join(tests, "r0_new.out"))
            with self.subTest("a test that is gone"):
                os.rename(os.path.join(tests, "r0_a.in"), os.path.join(tests, "aside"))
                self.assertIn("(task tiny; tests r0_a)", self.resume(s, 2))
                os.rename(os.path.join(tests, "aside"), os.path.join(tests, "r0_a.in"))
            put("r0_a.in", given + b"\n")
            with self.subTest("a run that marks nothing"):
                self.resume(s, 0, "--no-grade")
            with self.subTest("moved aside, the stored program is marked again"):
                os.rename(A.grade_path(self.path(task="tiny")), A.grade_path(self.path(task="tiny")) + ".aside")
                self.resume(s, 0)
                self.resume(s, 0)

    def test_a_corrupt_marking_stops_a_resume(self):
        with MockServer() as s:
            s.default = {"content": fence(self.FULLY)}
            self.ran(s, tasks="tiny")
            with open(A.grade_path(self.path(task="tiny")), "wb") as fh:
                fh.write(b"{")
            self.assertIn("corrupt marking", self.resume(s, 2))

    def test_a_corrected_list_is_taken_by_a_regrade_that_sends_nothing(self):
        with MockServer() as s:
            s.default = {"content": fence(self.PARTLY)}
            self.write_tasks({"python": ["r0_a", "r0_b"]})          # wrong: marked by a harness that did not check
            with mock.patch.object(R, "check_start_programs", return_value=True):
                self.ran(s)
            with open(self.path(), "rb") as fh:
                record = fh.read()
            self.assertEqual(self.graded()["start"], self.block(2, 2, ["r0_a", "r0_b"], 2, False))
            self.write_tasks({"python": ["r0_a", "r1_a"]})
            os.rename(A.grade_path(self.path()), A.grade_path(self.path()) + ".aside")
            self.assertIn("grade-only graded", self.ran(s))
            self.assertEqual(len(s.requests), 1)
        self.assertEqual(self.graded()["start"], self.block(2, 2, ["r0_a"], 1, False))
        with open(self.path(), "rb") as fh:
            self.assertEqual(fh.read(), record)


class QuestionTests(ConfigBase):
    """A task of kind "questions" in single-reply runs: several files in the prompt, the reply marked as text."""

    def setUp(self):
        super().setUp()
        self.private = os.path.join(self.side_dir(), "private")
        shutil.copytree(ASKS, self.private)
        self.tasks = os.path.join(self.private, "tasks.json")

    def argv(self, s, *extra, lang="python"):
        return ["--base-url", s.base_url, "--billing", "free", "--model", "mock/model:1", "--tasks", "tiny_questions",
                "--tasks-file", self.tasks, "--tests-list", os.path.join(self.private, "tests.json"), "--languages", lang,
                "--repeats", "1", "--archive", self.dir, "--cap-s", "30", "--no-warmup",
                "--limits-json", os.path.join(self.private, "no-such-limits.json"), *extra]

    def ran(self, s, *extra, **kw):
        rc, out, err = self.main(self.argv(s, *extra, **kw))
        self.assertEqual(rc, 0, out + err)
        return out

    def record(self, lang="python"):
        return self.rec(task="tiny_questions", lang=lang)

    def graded(self, lang="python"):
        return A.load_verified(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny_questions", lang, 0, 1)))

    def put(self, path, content):
        with open(os.path.join(self.private, path), "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_every_file_is_in_the_prompt_and_the_reply_is_marked_with_nothing_run(self):
        with MockServer() as s, mock.patch.object(R, "grade_attempt", side_effect=AssertionError("a program was run")):
            s.default = {"content": ANSWERS}
            out = self.ran(s, "--machine-factor", "3", lang="python,go")
            self.assertEqual(len(s.requests), 2)            # level 0 alone, of the default levels
            sent = s.requests[0]["messages"][0]["content"]
            self.assertNotIn("tools", s.requests[0])
            self.assertIn("skip (record exists)", self.ran(s, lang="python,go"))     # another factor changes nothing
            self.assertEqual(len(s.requests), 2)
        self.assertIn("grade graded pass", out)
        rec = self.record()
        self.assertEqual(rec["prompt"], sent)
        places = [sent.index(part) for part in ("How many cups", "### `main.py`\n\n```python\nfrom shop.pot",
                                                "### `shop/pot.py`\n\n```python\nCUPS = 4\n```", "## Your reply")]
        self.assertEqual(places, sorted(places))
        for word in ("program", "single code block", "Toolchain", "expected", "r0_count"):
            self.assertNotIn(word, sent)
        self.assertEqual((rec["task_kind"], rec["template"], rec["code"], rec["extraction"]["branch"], rec["trusted"]),
                         ("questions", "single_shot_questions_v1", None, "questions", "yes"))
        files = {name: P.sha256_file(os.path.join(ASKS, "code", "python", name)) for name in ("main.py", "shop/pot.py")}
        self.assertEqual(rec["code_files"], files)
        self.assertEqual([rec["fingerprint"][k] for k in R.CONTAINER_FIELDS], [None] * 3)
        self.assertEqual([rec["versions"][k] for k in R.CONTAINER_FIELDS], [None] * 3)
        for language in ("python", "go"):
            grade = self.graded(language)
            self.assertEqual((grade["status"], grade["correct"], grade["total"], grade["passed"]), ("graded", 4, 4, True))

    def test_a_tool_call_in_the_reply_is_an_attempt_and_an_endpoint_error_is_not_marked(self):
        with MockServer() as s:
            s.script = [{"content": ANSWERS, "tool_calls": [{"name": "bash", "arguments": {"command": "ls"}},
                                                            {"name": "read", "arguments": {}}]}]
            self.assertIn("grade graded fail", self.ran(s))
            s.script = [{"status": 500}] * 4
            self.ran(s, "--archive", os.path.join(self.dir, "other"), "--languages", "go")
        self.assertEqual(self.record()["forbidden_tool_calls"], 2)
        grade = self.graded()
        self.assertEqual((grade["correct"], grade["forbidden_attempts"], grade["passed"]), (4, 2, False))
        path = A.record_path(os.path.join(self.dir, "other"), "mock/model:1", "tiny_questions", "go", 0, 1)
        self.assertEqual(A.load_verified(A.grade_path(path))["status"], "not-graded")

    def test_a_changed_expected_file_stops_the_run_and_a_resume_over_its_marks(self):
        with MockServer() as s:
            s.default = {"content": ANSWERS}
            self.ran(s)
            with open(os.path.join(self.private, "tests", "expected.json"), "a", encoding="utf-8") as fh:
                fh.write("\n")
            for extra, message in (((), "do not match the list"),
                                   (("--tests-list", self.fresh_list()), "made on other test files")):
                with self.subTest(message):
                    rc, _, err = self.main(self.argv(s, *extra))
                    self.assertEqual(rc, 2, err)
                    self.assertIn(message, err)
            self.assertEqual(len(s.requests), 1)

    def fresh_list(self):
        digest = P.sha256_file(os.path.join(self.private, "tests", "expected.json"))
        return self.write("fresh.json", {"tests_version": "tiny-q1", "files": {"tests/expected.json": digest}})

    def test_what_cannot_be_asked_is_refused_before_anything_is_written_or_sent(self):
        code = os.path.join(self.private, "code", "python")
        with open(self.tasks, encoding="utf-8") as fh:
            task = json.load(fh)["tiny_questions"]

        def undo(path):
            return lambda: os.unlink(path)

        def linked():
            os.symlink(os.path.join(self.private, "SPEC.md"), os.path.join(code, "link.py"))
            return undo(os.path.join(code, "link.py"))

        def added(name, data):
            def add():
                with open(os.path.join(code, name), "wb") as fh:
                    fh.write(data)
                return undo(os.path.join(code, name))
            return add

        def changed(**fields):
            def change():
                self.put("tasks.json", json.dumps({"tiny_questions": dict(task, **fields)}))
                return lambda: self.put("tasks.json", json.dumps({"tiny_questions": task}))
            return change

        cases = [("a link", linked, "holds a link"),
                 ("too big", added("big.py", b"#" * P.MAX_START_BYTES), "bytes in all"),
                 ("not text", added("x.bin", b"\xff\xfe"), "is not UTF-8"),
                 ("task file", added("TASK.md", b"x"), "the name of the task text"),
                 ("tests inside", changed(code={"python": "."}), "must not hold one another"),
                 ("code inside tests", changed(code={"python": "tests"}), "must not hold one another"),
                 ("no language", changed(code={"go": "code/go"}), "missing or is not a folder"),
                 ("levels", changed(rungs=[0, 1]), "rungs [0]"),
                 ("kind", changed(kind="riddles"), "kind is not one")]
        with MockServer() as s:
            for label, make, message in cases:
                with self.subTest(label):
                    restore = make()
                    self.assertIn(message, self.refused(s, self.argv(s)))
                    restore()
            os.unlink(os.path.join(self.private, "tests", "expected.json"))
            argv = self.argv(s)                             # without a tests list, the expected file is still needed
            at = argv.index("--tests-list")
            self.assertIn("the expected answers cannot be read", self.refused(s, argv[:at] + argv[at + 2:]))


class HostVersionTests(unittest.TestCase):
    def versions(self, release="6.6.1-microsoft-standard-WSL2", out=b"2.0.0.0\n", status=0, error=None):
        uname = os.uname_result(("Linux", "secret-host", release, "v", "x86_64"))
        done = subprocess.CompletedProcess([], status, out, b"")
        with mock.patch.object(R.os, "uname", return_value=uname), \
                mock.patch.object(R.subprocess, "run", return_value=done, side_effect=error) as run:
            found = R.host_versions()
        self.assertNotIn("secret-host", json.dumps(found))
        self.assertEqual(found["kernel"], release)
        if run.called:
            self.assertEqual((run.call_args.args[0], run.call_args.kwargs["timeout"]), (["wslinfo", "--version"], 5))
        return found["wsl_version"]

    def test_outside_wsl_there_is_no_wsl_version(self):
        self.assertIsNone(self.versions(release="6.8.0-generic"))

    def test_the_wsl_version(self):
        self.assertEqual(self.versions(), "2.0.0.0")
        self.assertEqual(self.versions(release="4.4.0-19041-Microsoft", out=b"2.4\n"), "2.4")

    def test_a_wsl_version_that_cannot_be_read_is_unknown(self):
        cases = {"missing": {"error": FileNotFoundError()},
                 "timeout": {"error": subprocess.TimeoutExpired("wslinfo", 5)},
                 "failing": {"status": 1}, "empty": {"out": b""}, "words": {"out": b"WSL version: 2.0.0\n"},
                 "one number": {"out": b"2\n"}, "bytes": {"out": b"\xff\xfe2\x00.\x000\x00"}}
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(self.versions(**case), "unknown")


PIN = "prov/slug"


class CostBase(ConfigBase):
    """An OpenRouter-kind endpoint that bills per request, pointing at the stand-in server."""

    def setUp(self):
        super().setUp()
        delays = mock.patch.object(R, "LOOKUP_DELAYS", (0,) * len(R.LOOKUP_DELAYS))
        delays.start()
        self.addCleanup(delays.stop)

    def paid(self, url, *extra, kind="openrouter", billing="per-request", budget=10.0, models=("mock/model:1",),
             rungs=(0,), repeats=1, warm=False, grade=False):
        self.key_file(KEY + "\n")
        self.catalogue(paid={"base_url": url, "kind": kind, "billing": billing, "key": "t"})
        more = {} if budget is None else {"budget_usd": budget}
        if kind == "openrouter":
            more["provider"] = PIN
        path = self.run_file("paid", models=list(models), rungs=list(rungs), repeats=repeats, **more)
        argv = ["--run-file", path, "--archive", self.dir, "--tasks-file", os.path.join(TINY, "tasks.json"), "--cap-s", "30"]
        return argv + ([] if warm else ["--no-warmup"]) + ([] if grade else ["--no-grade"]) + list(extra)

    def records(self, model="mock_model_1", prefix=""):
        folder = os.path.join(self.dir, model)
        out = []
        for root, _, files in os.walk(folder):
            out += [A.load_verified(os.path.join(root, f)) for f in sorted(files)
                    if f.startswith(prefix) and f.endswith(".json") and not f.endswith(".grade.json")]
        return out

    def warm_record(self, model="mock_model_1"):
        (rec,) = self.records(model, "warmup-")
        return rec

    def exit_of(self, model="mock_model_1"):
        return [r["exit"] for r in self.records(model, "run-")]


class OpenRouterTests(CostBase):
    def check_requests(self, s):
        for body, headers in zip(s.requests, s.headers_seen):
            self.assertEqual(body["provider"], {"only": [PIN], "order": [PIN], "allow_fallbacks": False,
                                                "require_parameters": True})
            self.assertEqual(headers["X-OpenRouter-Metadata"], "enabled")
            for name in ("cache_prompt", "stream_options", "reasoning", "chat_template_kwargs"):
                self.assertNotIn(name, body)
            for name in headers:
                self.assertNotIn(name.lower(), ("referer", "http-referer", "x-title", "x-openrouter-title"))

    def test_the_provider_is_fixed_and_fallback_off_on_warm_up_and_attempt(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD), "cost": 0.25}
            rc, _, err = self.main(self.paid(s.base_url, warm=True))
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(s.requests), 2)
            self.check_requests(s)

    def test_a_model_may_override_the_pin(self):
        with MockServer() as s:
            s.default = {"cost": 0.0}
            rc, _, err = self.main(self.paid(s.base_url, models=({"model": "one", "provider": "x/y"}, "two")))
            self.assertEqual(rc, 0, err)
            self.assertEqual([r["provider"]["only"] for r in s.requests], [["x/y"], [PIN]])

    def test_a_missing_or_misplaced_pin_is_refused(self):
        with MockServer() as s:
            self.paid(s.base_url)
            path = self.run_file("paid", budget_usd=1.0)
            self.assertIn("provider pin", self.refused(s, self.start(path)))
            path = self.run_file("paid", budget_usd=1.0, models=[{"model": "a", "provider": "x"}, "b"])
            self.assertIn("provider pin", self.refused(s, self.start(path)))
            self.catalogue(plain=self.entry(s.base_url))
            for more in ({"provider": PIN}, {"models": [{"model": "a", "provider": PIN}]}):
                self.assertIn("only for an openrouter", self.refused(s, self.start(self.run_file("plain", **more))))

    def test_a_record_holds_the_model_provider_settings_tokens_and_cost(self):
        metadata = {"endpoints": {"available": [{"provider": "Other", "selected": False},
                                                {"provider": "Served Co", "selected": True}]}}
        with MockServer() as s:
            s.default = {"content": fence(GOOD), "delta_reasoning": "thinking", "cost": 0.25, "id": "gen-1",
                         "model": "mock/model-1-dated", "metadata": metadata}
            self.assertEqual(self.main(self.paid(s.base_url, warm=True))[0], 0)
            self.assertEqual(s.gets, [])
        rec = self.rec()
        self.assertEqual(rec["model"], "mock/model:1")
        self.assertEqual(rec["billing"], "per-request")
        self.assertEqual(rec["cost"], {"usd": 0.25, "source": "usage", "lookups": 0})
        self.assertEqual(rec["provider"], {"pinned": PIN, "served": "Served Co", "response_model": "mock/model-1-dated",
                                           "response_id": "gen-1"})
        self.assertEqual(rec["settings"]["extra_headers"], {"X-OpenRouter-Metadata": "enabled"})
        self.assertEqual(rec["settings"]["provider"]["only"], [PIN])
        self.assertEqual(rec["fingerprint"]["provider"], PIN)
        self.assertEqual(rec["fingerprint"]["extra_body"], {})
        self.assertEqual((rec["tokens"]["prompt"], rec["tokens"]["completion"]), (10, 5))
        self.assertEqual(rec["reasoning_text"], "thinking")
        warm = self.warm_record()
        self.assertEqual((warm["billing"], warm["cost"]["usd"], warm["usage"]["cost"]), ("per-request", 0.25, 0.25))
        self.assertEqual(warm["provider"], rec["provider"])

    def test_served_is_null_without_metadata(self):
        with MockServer() as s:
            s.default = {"cost": 0.1}
            self.assertEqual(self.main(self.paid(s.base_url))[0], 0)
        self.assertEqual(self.rec()["provider"], {"pinned": PIN, "served": None, "response_model": None, "response_id": None})

    def test_an_echoed_key_in_the_metadata_or_id_is_redacted(self):
        with MockServer() as s:
            s.default = {"echo": "router", "content": "OK", "cost": 0.1}
            rc, out, err = self.main(self.paid(s.base_url, warm=True))
            self.assertEqual(rc, 0, err)
        rec = self.rec()
        for name in ("served", "response_model", "response_id"):
            self.assertEqual(rec["provider"][name], "Bearer [api-key]")
        for found in (rec, self.warm_record()):
            self.assertNotIn(KEY, json.dumps(found))
            self.assertGreaterEqual(found["redactions"], 3)
        self.assertNotIn(KEY, out + err)

    def test_the_example_run_file_runs_dry(self):
        self.key_file(KEY, name="openrouter")
        rc, out, err = self.main(["--run-file", self.write("run.local.json", CF.load_run_file(
            os.path.join(HARNESS, "run.example.json"))), "--archive", self.dir, "--dry-run"])
        self.assertEqual(rc, 0, err)
        self.assertIn("budget: cap 1 USD, recorded spend: 0 USD", out)


def counted(reasoning):
    """A usage block with this count of reasoning tokens."""
    return {"prompt_tokens": 10, "completion_tokens": 5, "completion_tokens_details": {"reasoning_tokens": reasoning}}


class ReasoningTests(CostBase):
    """The "reasoning" setting of a model's entry: who may have it, what is sent, resume and the warning."""
    HIGH = {"effort": "high"}

    def model(self, name="mock/model:1", reasoning=HIGH):
        return name if reasoning is None else {"model": name, "reasoning": reasoning}

    def test_a_bad_setting_or_another_kind_of_endpoint_is_refused_before_anything(self):
        bad = ({}, "high", None, {"effort": "huge"}, {"effort": ["high"]}, {"effort": "high", "max_tokens": 5},
               {"max_tokens": 5}, {"enabled": True})
        with MockServer() as s:
            for value in bad:
                with self.subTest(value=value):
                    argv = self.paid(s.base_url, models=({"model": "mock/model:1", "reasoning": value},), warm=True)
                    self.assertIn('{"effort": one of none, ', self.refused(s, argv, hidden=("huge",)))
            argv = self.paid(s.base_url, kind="openai", models=(self.model(),), warm=True)
            self.assertIn("only for an openrouter", self.refused(s, argv))
            self.paid(s.base_url)
            self.assertIn("unknown field", self.refused(s, self.start(
                self.run_file("paid", budget_usd=1.0, provider=PIN, reasoning=self.HIGH))))
        for effort in CF.EFFORTS:
            CF.check_reasoning({"effort": effort})

    def test_warm_up_and_attempt_carry_it_only_for_the_model_that_has_it(self):
        models = (self.model("one", {"effort": "low"}), "two")
        for extra, sent in (((), [{"effort": "low"}] * 2 + [None] * 2), (("--model", "one"), [{"effort": "low"}] * 2),
                            (("--model", "two"), [None] * 2)):
            with self.subTest(extra=extra), MockServer() as s:
                s.default = {"content": fence(GOOD), "cost": 0.0}
                shutil.rmtree(self.dir)
                rc, _, err = self.main(self.paid(s.base_url, *extra, models=models, warm=True))
                self.assertEqual(rc, 0, err)
                self.assertEqual([r.get("reasoning") for r in s.requests], sent)

    def test_a_warm_up_that_asks_for_reasoning_has_room_for_it(self):
        for setting, extra, limit in ((self.HIGH, (), 2048), (self.HIGH, ("--max-tokens", "100"), 100),
                                      ({"effort": "none"}, (), 16), (None, (), 16)):
            with self.subTest(setting=setting, extra=extra), MockServer() as s:
                s.default = {"content": fence(GOOD), "cost": 0.0}
                shutil.rmtree(self.dir, ignore_errors=True)
                argv = self.paid(s.base_url, *extra, models=(self.model(reasoning=setting),), warm=True)
                self.assertEqual(self.main(argv)[0], 0)
                self.assertEqual([r["max_tokens"] for r in s.requests], [limit, 100 if extra else 32768])

    def test_the_record_says_what_was_sent_and_a_typed_endpoint_drops_it(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD), "cost": 0.0}
            self.assertEqual(self.main(self.paid(s.base_url, models=(self.model(),)))[0], 0)
            rec = self.rec()
            self.assertEqual((rec["settings"]["reasoning"], rec["settings"]["thinking_control_sent"],
                              rec["thinking"]["control_sent"], rec["fingerprint"]["extra_body"]),
                             (self.HIGH, True, True, {"reasoning": self.HIGH}))
            shutil.rmtree(self.dir)
            argv = self.paid(s.base_url, "--base-url", s.base_url, "--billing", "per-request", "--model",
                             "mock/model:1", models=(self.model(),))
            self.assertEqual(self.main(argv)[0], 0)
            self.assertNotIn("reasoning", s.requests[-1])
        rec = self.rec()
        self.assertEqual((rec["settings"]["thinking_control_sent"], rec["thinking"]["control_sent"]), (False, False))

    def test_a_resume_refuses_a_setting_added_changed_or_removed(self):
        low = {"effort": "low"}
        for first, then, status in ((None, None, 0), (None, self.HIGH, 2), (self.HIGH, self.HIGH, 0),
                                    (self.HIGH, low, 2), (self.HIGH, None, 2)):
            with self.subTest(first=first, then=then), MockServer() as s:
                s.default = {"content": fence(GOOD), "cost": 0.0}
                shutil.rmtree(self.dir, ignore_errors=True)
                self.assertEqual(self.main(self.paid(s.base_url, models=(self.model(reasoning=first),)))[0], 0)
                rc, _, err = self.main(self.paid(s.base_url, models=(self.model(reasoning=then),), repeats=2))
                self.assertEqual(rc, status, err)
                self.assertEqual(len(s.requests), 1 if status else 2)
                if status:
                    self.assertIn("differing: extra_body)", err)

    def test_a_warning_when_reasoning_is_asked_for_and_none_is_reported(self):
        none = {"effort": "none"}
        for name, setting, step, warned in (
                ("zero", self.HIGH, {"usage": counted(0)}, True), ("absent", self.HIGH, {}, False),
                ("counted", self.HIGH, {"usage": counted(7)}, False),
                ("text", self.HIGH, {"usage": counted(0), "delta_reasoning": "thought"}, False),
                ("none asked", none, {"usage": counted(0)}, False), ("unset", None, {"usage": counted(0)}, False),
                ("no reply", self.HIGH, {"status": 500}, False)):
            with self.subTest(name), MockServer() as s:
                s.default = dict({"content": fence(GOOD), "cost": 0.0}, **step)
                shutil.rmtree(self.dir, ignore_errors=True)
                out = self.main(self.paid(s.base_url, models=(self.model(reasoning=setting),), warm=True))[1]
                lines = [x for x in out.split("\n") if x.startswith("warning: ")]
                asked = "warning: reasoning asked (effort high) and none seen: "
                self.assertEqual(lines, [asked + "warm-up of mock/model:1",
                                         asked + A.attempt_id("mock/model:1", "tiny", "python", 0, 1)] if warned else [])


class ModelLimitTests(CostBase):
    """The "max_tokens" of a model's entry: which forms are taken, what is sent and recorded, and resume."""

    def entry_of(self, name, limit):
        return name if limit is None else {"model": name, "max_tokens": limit}

    def test_a_bad_limit_is_refused_before_anything(self):
        with MockServer() as s:
            for value in (0, -1, 1.5, True, "100", None):
                with self.subTest(value=value):
                    argv = self.paid(s.base_url, models=(self.entry_of("one", 100) | {"max_tokens": value},), warm=True)
                    self.assertIn("max_tokens must be a whole number, at least 1", self.refused(s, argv))

    def test_each_model_is_sent_and_recorded_with_its_own_limit(self):
        models = (self.entry_of("one", 100), "two")
        for extra, sent in (((), [100, 100, 32768, 32768]), (("--max-tokens", "55"), [100, 100, 55, 55]),
                            (("--model", "one"), [100, 100])):
            with self.subTest(extra=extra), MockServer() as s:
                s.default = {"content": fence(GOOD), "cost": 0.0}
                shutil.rmtree(self.dir)
                # a reasoning setting, so that the warm-up takes the limit of its model
                entries = [dict({"model": m} if isinstance(m, str) else m, reasoning={"effort": "low"}) for m in models]
                rc, _, err = self.main(self.paid(s.base_url, *extra, models=entries, warm=True))
                self.assertEqual(rc, 0, err)
                self.assertEqual([r["max_tokens"] for r in s.requests], [min(n, 2048) if i % 2 == 0 else n
                                                                          for i, n in enumerate(sent)])
                (rec,) = self.records("one", "r0")
                self.assertEqual((rec["settings"]["max_tokens"], rec["fingerprint"]["max_tokens"]), (100, 100))

    def test_a_typed_endpoint_drops_it(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            self.catalogue(mock=self.entry(s.base_url))
            path = self.run_file("mock", models=[self.entry_of("mock/model:1", 100)])
            rc, _, err = self.main(self.start(path, "--base-url", s.base_url, "--billing", "free"))
            self.assertEqual(rc, 0, err)
            self.assertEqual([r["max_tokens"] for r in s.requests], [32768])

    def test_a_resume_compares_the_limit_of_each_model(self):
        for number, (first, then, status) in enumerate((
                (None, None, 0), (None, 32768, 0), (100, 100, 0), (None, 100, 2), (100, None, 2))):
            with self.subTest(first=first, then=then), MockServer() as s:
                s.default = {"content": fence(GOOD), "cost": 0.0}
                shutil.rmtree(self.dir, ignore_errors=True)
                self.assertEqual(self.main(self.paid(s.base_url, models=(self.entry_of("one", first), "two")))[0], 0)
                sent = len(s.requests)
                rc, _, err = self.main(self.paid(s.base_url, models=(self.entry_of("one", then), "two")))
                self.assertEqual((rc, len(s.requests)), (status, sent), err)
                if status:
                    self.assertIn("differing: max_tokens)", err)


class BudgetTests(CostBase):
    def test_a_per_request_endpoint_needs_a_cap(self):
        with MockServer() as s:
            self.assertIn("needs a budget", self.refused(s, self.paid(s.base_url, budget=None)))
            for budget in (0, -1, True, "5"):
                self.refused(s, self.paid(s.base_url, budget=budget))
            for text in ("nan", "inf", "0", "-1"):
                err = self.refused(s, self.paid(s.base_url, "--budget-usd=" + text, budget=None))
                self.assertIn("budget_usd", err)
            argv = self.paid(s.base_url, budget=None)
            self.refused(s, argv + ["--base-url", s.base_url, "--billing", "per-request", "--model", "m"])
        path = self.write("run.local.json", '{"budget_usd": NaN}')
        with self.assertRaises(CF.ConfigError):
            CF.load_run_file(path)

    def test_the_cap_stops_the_run_after_the_request_that_crosses_it(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD), "cost": 0.4}
            rc, out, err = self.main(self.paid(s.base_url, budget=0.7, repeats=4))
            self.assertEqual(rc, 6, err)
            self.assertEqual(len(s.requests), 2)
            self.assertIn("cost cap reached", err)
        self.assertEqual(self.exit_of(), [6])

    def test_exactly_at_the_cap_stops(self):
        with MockServer() as s:
            s.default = {"cost": 0.1}                       # ten of these add up to 1.0, not to a shade under it
            self.assertEqual(self.main(self.paid(s.base_url, budget=1.0, repeats=12))[0], 6)
            self.assertEqual(len(s.requests), 10)

    def test_the_last_request_may_cross_the_cap(self):
        with MockServer() as s:
            s.default = {"cost": 2.0}
            self.assertEqual(self.main(self.paid(s.base_url, budget=1.0))[0], 0)

    def test_the_warm_up_is_counted(self):
        with MockServer() as s:
            s.default = {"cost": 1.0}
            self.assertEqual(self.main(self.paid(s.base_url, budget=1.0, warm=True))[0], 6)
            self.assertEqual(len(s.requests), 1)
        self.assertEqual(self.records(prefix="r0_"), [])
        self.assertEqual(self.exit_of(), [6])

    def test_one_total_across_two_models(self):
        with MockServer() as s:
            s.default = {"cost": 0.6}
            argv = self.paid(s.base_url, budget=1.0, models=("m-one", "m-two", "m-three"), warm=True)
            self.assertEqual(self.main(argv)[0], 6)
            self.assertEqual([r["model"] for r in s.requests], ["m-one", "m-one"])
        for model, code in (("m-one", 0), ("m-two", 6), ("m-three", 6)):
            self.assertEqual(self.exit_of(model), [code], model)

    def test_a_resume_counts_what_is_recorded(self):
        with MockServer() as s:
            s.default = {"cost": 0.5}
            self.assertEqual(self.main(self.paid(s.base_url, budget=1.0, warm=True))[0], 0)      # warm-up and attempt: 1.0
            self.assertEqual(self.main(self.paid(s.base_url, budget=1.0, warm=True, repeats=2))[0], 6)
            self.assertEqual(len(s.requests), 2)
            self.assertEqual(self.main(self.paid(s.base_url, budget=1.5, repeats=3))[0], 6)   # one more, to 1.5
            self.assertEqual(len(s.requests), 3)

    def test_grading_goes_on_when_the_cap_is_used_up(self):
        with MockServer() as s:
            s.default = {"content": "just prose", "cost": 1.0}
            self.assertEqual(self.main(self.paid(s.base_url, budget=1.0, rungs=(1,)))[0], 0)
            grade = A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 1, 1))
            self.assertFalse(os.path.exists(grade))
            rc, _, err = self.main(self.paid(s.base_url, budget=1.0, rungs=(0, 1), grade=True))
            self.assertEqual(rc, 6, err)
            self.assertEqual(len(s.requests), 1)
        self.assertEqual(A.load_verified(grade)["reason"], "extraction-no-code")

    def test_time_and_free_need_no_cap_and_look_nothing_up(self):
        for billing in ("time", "free"):
            with self.subTest(billing), MockServer() as s:
                shutil.rmtree(self.dir)
                os.makedirs(self.dir)
                s.default = {"content": "OK", "id": "gen-1"}
                rc, out, err = self.main(self.paid(s.base_url, billing=billing, budget=None, warm=True))
                self.assertEqual(rc, 0, err)
                self.assertNotIn("budget given", out)
                self.assertEqual(self.rec()["cost"], {"usd": None, "source": "not-counted", "lookups": 0})
                rc, out, err = self.main(self.paid(s.base_url, billing=billing, budget=0.001, repeats=2))
                self.assertEqual(rc, 0, err)
                self.assertIn("budget given but not used: billing is %s" % billing, out)
                self.assertEqual(s.gets, [])

    def test_a_dry_run_shows_the_size_cap_and_spend_without_a_network(self):
        with MockServer() as s:
            s.default = {"cost": 0.25}
            self.assertEqual(self.main(self.paid(s.base_url))[0], 0)
        blocked = AssertionError("a dry run must not look up or connect")
        line = "models: 1, attempts: 2 (1 recorded, 1 to request), warm-ups: 0, budget: "
        with mock.patch.object(socket.socket, "connect", side_effect=blocked) as connect, \
                mock.patch.object(socket, "getaddrinfo", side_effect=blocked) as lookup:
            def last(budget):
                rc, out, err = self.main(self.paid(s.base_url, "--dry-run", budget=budget, repeats=2))
                self.assertEqual(rc, 0, err)
                return out.splitlines()[-1]

            self.assertEqual(last(10.0), line + "cap 10 USD, recorded spend: 0.25 USD")
            self.assertEqual(last(None), line + "cap not set, recorded spend: 0.25 USD")
            self.rewrite_cost(None)
            self.assertEqual(last(None), line + "cap not set, recorded spend: 0 USD known, plus 1 records of unknown cost")
            connect.assert_not_called()
            lookup.assert_not_called()

    def rewrite_cost(self, usd):
        path = A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)
        rec = A.load_verified(path)
        rec["cost"] = {"usd": usd, "source": "unknown", "lookups": 0}
        A.write_record(path, rec)


class UnknownCostTests(CostBase):
    def test_a_capped_request_is_looked_up(self):
        with MockServer() as s:
            s.script = [{"endless": True, "id": "gen 1&x"}]
            s.generation = [{"status": 404}, {"total_cost": 0.5}]
            rc, _, err = self.main(self.paid(s.base_url, "--cap-s", "1"))
            self.assertEqual(rc, 0, err)
            self.assertEqual([p for p, _ in s.gets], ["/v1/generation?id=gen%201%26x"] * 2)
            self.assertEqual(s.gets[0][1]["Authorization"], "Bearer " + KEY)
        rec = self.rec()
        self.assertTrue(rec["capped"])
        self.assertEqual(rec["cost"], {"usd": 0.5, "source": "generation", "lookups": 2})

    def stops(self, step, **kw):
        """One request whose cost cannot be found: exit 6, nothing more sent, the way out printed. Returns the record."""
        with MockServer() as s:
            s.script = [step]
            s.default = {"cost": 0.1}
            rc, _, err = self.main(self.paid(s.base_url, "--cap-s", "1", repeats=2, **kw))
            self.assertEqual(rc, 6, err)
            self.assertEqual(len(s.requests), 1)
            self.assertLessEqual(len(s.gets), 7)
            self.gets = len(s.gets)
        for words in ("cost unknown for ", "check the cost on the provider's account", "credit limit"):
            self.assertIn(words, err)
        self.assertEqual(self.exit_of(), [6])
        rec = self.rec()
        self.assertIsNone(rec["cost"]["usd"])
        self.assertEqual(rec["cost"]["source"], "unknown")
        return rec

    def test_a_lookup_that_never_answers_stops_the_run(self):
        rec = self.stops({"content": "OK", "id": "gen-1"})
        self.assertEqual((self.gets, rec["cost"]["lookups"]), (7, 7))

    def test_a_cost_found_at_the_last_lookup_counts(self):
        with MockServer() as s:
            s.script = [{"content": "OK", "id": "gen-1"}]
            s.generation = [{"status": 404}] * 6 + [{"total_cost": 0.5}]
            rc, _, err = self.main(self.paid(s.base_url))
            self.assertEqual(rc, 0, err)
            self.assertEqual((len(s.requests), len(s.gets)), (1, 7))
        self.assertEqual(self.rec()["cost"], {"usd": 0.5, "source": "generation", "lookups": 7})

    def test_the_waits_between_lookups_are_about_a_minute_and_bounded(self):
        mock.patch.stopall()                    # the real delays, with no real waiting
        with run_sleeps() as sleep, \
                mock.patch.object(R.C, "lookup_generation", return_value=None) as lookup:
            cfg = mock.Mock(base_url="http://127.0.0.1:1/v1", api_key=KEY)
            self.assertEqual(R.looked_up_cost(cfg, "gen-1"), (None, 7))
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0, 1, 2, 4, 8, 15, 30])
        self.assertEqual(lookup.call_count, 7)

    FOUND = {"total_cost": 0.5, "provider_name": "Prov", "native_tokens_prompt": 11,
             "native_tokens_completion": 22, "native_tokens_reasoning": 7}

    def cut_off(self, found, warm=False):
        """One attempt cut off by the cap, its cost and the rest taken from the lookup. Returns the record."""
        shutil.rmtree(self.dir)
        os.makedirs(self.dir)
        with MockServer() as s:
            s.script = [{"endless": True, "id": "gen-1"}]
            s.generation = [found]
            rc, _, err = self.main(self.paid(s.base_url, "--cap-s", "1"))
            self.assertEqual(rc, 0, err)
        return self.rec()

    def test_the_lookup_fills_what_a_cut_off_reply_left_empty(self):
        rec = self.cut_off(self.FOUND)
        self.assertEqual(rec["provider"]["served"], "Prov")
        self.assertEqual(rec["tokens"], {"prompt": 11, "completion": 22, "reasoning": 7, "source": "generation"})
        self.assertIsNone(rec["usage"])
        self.assertIsNone(rec["speed"]["decode_tok_s"])

    def test_the_lookup_never_overwrites_the_reply(self):
        with MockServer() as s:
            s.script = [{"content": "OK", "id": "gen-1",
                         "metadata": {"endpoints": {"available": [{"provider": "First", "selected": True}]}}}]
            s.generation = [self.FOUND]
            self.assertEqual(self.main(self.paid(s.base_url))[0], 0)
        rec = self.rec()
        self.assertEqual(rec["cost"]["source"], "generation")
        self.assertEqual(rec["provider"]["served"], "First")
        self.assertEqual(rec["tokens"], {"prompt": 10, "completion": 5, "reasoning": None, "source": "usage"})

    def test_odd_lookup_fields_do_not_lose_the_cost(self):
        for name, count in ((None, None), (5, "11"), (["Prov"], True), ("x" * 201, -1), ("bad\ud800", 1.5),
                            ("", 10 ** 13), ({}, [1])):
            with self.subTest(name=name, count=count):
                rec = self.cut_off({"total_cost": 0.5, "provider_name": name, "native_tokens_prompt": count,
                                    "native_tokens_completion": count})
                self.assertEqual(rec["cost"], {"usd": 0.5, "source": "generation", "lookups": 1})
                self.assertIsNone(rec["provider"]["served"])
                self.assertEqual(rec["tokens"], {"prompt": None, "completion": None, "reasoning": None, "source": None})

    def test_a_key_echoed_by_the_lookup_is_redacted(self):
        rec = self.cut_off(dict(self.FOUND, provider_name="P " + KEY))
        self.assertEqual(rec["provider"]["served"], "P [api-key]")
        self.assertEqual(rec["redactions"], 1)
        self.assertNotIn(KEY, json.dumps(rec))

    def test_a_warm_up_takes_the_served_provider_from_the_lookup(self):
        with MockServer() as s:
            s.script = [{"content": "OK", "id": "gen-1"}]
            s.default = {"cost": 0.1}
            s.generation = [self.FOUND]
            self.assertEqual(self.main(self.paid(s.base_url, warm=True))[0], 0)
        self.assertEqual(self.warm_record()["provider"]["served"], "Prov")

    def test_a_useless_lookup_figure_is_not_a_cost(self):
        for value in (None, -1, "0.1", True, float("nan"), float("inf")):
            with self.subTest(value=value), MockServer() as s:
                s.generation = [{"total_cost": value}]
                self.assertIsNone(C.lookup_generation(s.base_url, "gen-1", KEY))

    def test_a_reset_before_the_reply_is_unknown(self):
        rec = self.stops({"reset": True})
        self.assertEqual((rec["outcome"], rec["error"]["http_status"], self.gets), (R.ENDPOINT_ERROR, None, 0))

    def test_a_cap_before_any_status_line_is_unknown(self):
        rec = self.stops({"stall": True})
        self.assertTrue(rec["capped"])

    def test_a_request_capped_before_any_chunk_is_unknown(self):
        rec = self.stops({"delay_before": 3})
        self.assertTrue(rec["capped"])

    def test_a_reply_without_a_cost_from_another_kind_of_server_is_unknown(self):
        rec = self.stops({"content": "OK", "id": "gen-1"}, kind="openai")
        self.assertEqual(self.gets, 0)

    def test_an_unusable_usage_cost_is_not_zero(self):
        for value in (None, -1, "0", False, float("nan"), float("inf")):
            with self.subTest(value=value):
                shutil.rmtree(self.dir)
                os.makedirs(self.dir)
                self.stops({"content": "OK", "cost": value})

    def test_the_last_request_of_unknown_cost_still_exits_6(self):
        with MockServer() as s:
            self.assertEqual(self.main(self.paid(s.base_url))[0], 6)

    def test_an_unknown_cost_stops_the_other_models_and_is_graded_first(self):
        with MockServer() as s:
            s.default = {"content": "just prose"}
            argv = self.paid(s.base_url, models=("m-one", "m-two"), grade=True)
            self.assertEqual(self.main(argv)[0], 6)
            self.assertEqual(len(s.requests), 1)
        grade = A.grade_path(A.record_path(self.dir, "m-one", "tiny", "python", 0, 1))
        self.assertEqual(A.load_verified(grade)["reason"], "extraction-no-code")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "m-two")))

    def test_a_warm_up_of_unknown_cost_exits_6_even_if_it_failed(self):
        for step in ({"content": "OK"}, {"reset": True}):
            with self.subTest(step=step), MockServer() as s:
                shutil.rmtree(self.dir)
                os.makedirs(self.dir)
                s.script = [step]
                rc, _, err = self.main(self.paid(s.base_url, warm=True))
                self.assertEqual(rc, 6, err)
                self.assertIn("cost unknown for ", err)
                self.assertEqual(len(s.requests), 1)
                self.assertEqual(self.exit_of(), [6])
                self.assertIsNone(self.warm_record()["cost"]["usd"])

    def test_a_rejected_request_costs_nothing_and_the_run_goes_on(self):
        with MockServer() as s:
            s.script = [{"status": 429}] * 4
            s.default = {"cost": 0.1}
            rc, _, err = self.main(self.paid(s.base_url, repeats=2))
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(s.requests), 5)
        self.assertEqual(self.rec()["cost"], {"usd": 0.0, "source": "rejected", "lookups": 0})

    def test_a_connect_failure_costs_nothing(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            url = "http://127.0.0.1:%d/v1" % probe.getsockname()[1]
        rc, _, err = self.main(self.paid(url, repeats=2))
        self.assertEqual(rc, 0, err)
        for rep in (1, 2):
            self.assertEqual(self.rec(rep=rep)["cost"], {"usd": 0.0, "source": "not-sent", "lookups": 0})

    def unknown_then_resume(self, step, generation, warm=False):
        """A first run that ends on an unknown cost, then a resume. Returns (exit, stderr, POSTs, GETs of the resume)."""
        with MockServer() as s:
            s.script = [step]
            s.default = {"cost": 0.1}
            self.assertEqual(self.main(self.paid(s.base_url, warm=warm))[0], 6)
            posts, gets = len(s.requests), len(s.gets)
            path = self.records_path(warm)
            with open(path, "rb") as fh:
                before = fh.read()
            s.generation = list(generation)
            rc, _, err = self.main(self.paid(s.base_url, repeats=2, budget=self.budget))
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), before)                 # the record is not changed
            return rc, err, len(s.requests) - posts, len(s.gets) - gets

    budget = 10.0

    def records_path(self, warm):
        folder = os.path.join(self.dir, "mock_model_1")
        if warm:
            return os.path.join(folder, [n for n in os.listdir(folder) if n.startswith("warmup-")][0])
        return A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)

    def test_a_resume_looks_up_an_unknown_cost_by_its_id(self):
        for warm in (False, True):
            with self.subTest(warm=warm):
                shutil.rmtree(self.dir)
                os.makedirs(self.dir)
                self.assertEqual(self.unknown_then_resume({"content": "OK", "id": "gen-1"}, [{"total_cost": 0.2}], warm)[0::2],
                                 (0, 1 + warm))

    def test_the_looked_up_cost_counts_against_the_cap(self):
        self.budget = 1.0
        rc, _, posts, _ = self.unknown_then_resume({"content": "OK", "id": "gen-1"}, [{"total_cost": 1.0}])
        self.assertEqual((rc, posts), (6, 0))

    def test_a_resume_is_refused_if_the_lookup_fails_or_there_is_no_id(self):
        for step, gets, warm in (({"content": "OK", "id": "gen-1"}, 7, False), ({"content": "OK"}, 0, False),
                                 ({"reset": True}, 0, True)):
            with self.subTest(step=step, warm=warm):
                shutil.rmtree(self.dir)
                os.makedirs(self.dir)
                rc, err, posts, made = self.unknown_then_resume(step, [], warm)
                self.assertEqual((rc, posts, made), (6, 0, gets), err)
                for words in ("cost unknown for %s" % self.records_path(warm), "remove the record and its .grade.json",
                              "drops out of the cap", "credit limit is the backstop"):
                    self.assertIn(words, err)

    def test_a_corrupt_warm_up_record_is_not_counted_as_nothing(self):
        with MockServer() as s:
            s.default = {"cost": 0.1}
            self.assertEqual(self.main(self.paid(s.base_url, warm=True))[0], 0)
            path = self.records_path(True)
            rec = A.read_json(path)
            rec["cost"]["usd"] = 0.0
            A.write_json_atomic(path, rec)
            rc, _, err = self.main(self.paid(s.base_url, repeats=2))
            self.assertEqual(rc, 2, err)
            self.assertIn("corrupt record", err)
            self.assertEqual(len(s.requests), 2)

    def test_a_malformed_usage_or_timings_still_leaves_a_record_of_the_cost(self):
        with MockServer() as s:
            s.script = [{"usage": ["odd"], "timings": "odd"}]
            self.assertEqual(self.main(self.paid(s.base_url))[0], 6)
        self.assertIsNone(self.rec()["cost"]["usd"])

    def test_a_void_request_costs_what_its_tries_did(self):
        with MockServer() as s:
            s.script = [{"status": 429}] * 4 + [{"status": 503}] * 4 + [{"error_usage": {"cost": 0.3}}]
            rc, _, err = self.main(self.paid(s.base_url, "--max-consecutive-errors", "10", repeats=3))
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(s.requests), 9)
            self.assertTrue(all(r["provider"]["allow_fallbacks"] is False for r in s.requests))
            self.assertEqual(s.gets, [])
        self.assertEqual(self.rec(rep=3)["outcome"], R.ENDPOINT_ERROR)
        self.assertEqual(self.rec(rep=3)["cost"], {"usd": 0.3, "source": "usage", "lookups": 0})


@contextlib.contextmanager
def run_sleeps():
    """A stand-in for run.py's sleeps alone, noting them. Patching time.sleep itself would also note the polling of
    subprocess (host_versions waits for wslinfo with a timeout)."""
    sleep = mock.Mock()
    with mock.patch.object(R, "time", mock.Mock(wraps=time, sleep=sleep)):
        yield sleep


class RetryTests(CostBase):
    """The waits are patched and run.py's sleep is a stand-in that notes them."""

    def setUp(self):
        super().setUp()
        waits = mock.patch.object(C, "RETRY_WAITS", REAL_WAITS)
        waits.start()
        self.addCleanup(waits.stop)
        self.sleep = self.enterContext(run_sleeps())

    def waits(self):
        return [c.args[0] for c in self.sleep.call_args_list if c.args[0]]

    def test_a_429_then_a_reply_is_one_attempt_with_its_retry_recorded(self):
        real, times = C.stream_chat, iter((100.0, 1.5))

        def timed(*a, **kw):
            return dict(real(*a, **kw), wall_s=next(times))

        with MockServer() as s, mock.patch.object(C, "stream_chat", timed):
            s.script = [{"status": 429}, {"content": "OK"}]
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)
            self.assertEqual(len(s.requests), 2)
            self.assertEqual(s.requests[0], s.requests[1])
        rec = self.rec()
        self.assertEqual((rec["outcome"], rec["raw_answer"], rec["error"]), ("ok", "OK", None))
        self.assertEqual(rec["retries"], [{"status": 429, "wait_s": 5.0}])
        self.assertEqual(rec["wall_s"], 1.5)                # the last try's: not the first's 100 s, nor the wait
        self.assertEqual(self.waits(), [5.0])

    def test_a_request_is_retried_three_times_and_then_void(self):
        with MockServer() as s:
            s.script = [{"status": 429}] * 4
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)
            self.assertEqual(len(s.requests), 4)
        rec = self.rec()
        self.assertEqual((rec["outcome"], rec["error"]["http_status"]), (R.ENDPOINT_ERROR, 429))
        self.assertEqual([r["wait_s"] for r in rec["retries"]], [5.0, 20.0, 60.0])
        self.assertEqual(self.waits(), [5.0, 20.0, 60.0])

    def test_a_retry_after_lengthens_the_wait(self):
        with MockServer() as s:
            s.script = [{"status": 503, "headers": {"Retry-After": "30"}}, {"content": "OK"}]
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)
        self.assertEqual(self.rec()["retries"], [{"status": 503, "wait_s": 30}])
        self.assertEqual(self.waits(), [30])

    def test_other_failures_are_not_retried(self):
        for step in ({"status": 403}, {"status": 400}, {"reset": True}, {"drop": True, "content": "partial"},
                     {"error_usage": {"prompt_tokens": 1}}):
            with self.subTest(step=step), MockServer() as s:
                shutil.rmtree(self.dir)
                os.makedirs(self.dir)
                s.script = [step]
                self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)
                self.assertEqual(len(s.requests), 1)
                self.assertEqual(self.rec()["outcome"], R.ENDPOINT_ERROR)
                self.assertNotIn("retries", self.rec())
        self.assertEqual(self.waits(), [])

    def test_no_retry_once_the_budget_is_spent(self):
        with MockServer() as s, mock.patch.object(C, "RETRY_BUDGET_S", 0.0):
            s.script = [{"status": 500}]
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)
            self.assertEqual(len(s.requests), 1)
        self.assertNotIn("retries", self.rec())

    def test_the_warm_up_is_retried_too(self):
        with MockServer() as s:
            s.script = [{"status": 503}, {"content": "OK"}, {"content": "OK"}]
            self.assertEqual(R.main(self.args(s)), 0)
            self.assertEqual(len(s.requests), 3)
        folder = os.path.join(self.dir, "mock_model_1")
        warm, = [n for n in os.listdir(folder) if n.startswith("warmup-")]
        self.assertEqual(A.load_verified(os.path.join(folder, warm))["retries"], [{"status": 503, "wait_s": 5.0}])
        self.assertNotIn("retries", self.rec())

    def test_the_cost_of_the_tries_is_summed_and_an_unknown_one_stops_the_run(self):
        with MockServer() as s:
            s.script = [{"status": 429}, {"status": 503}, {"cost": 0.3}]
            rc, _, err = self.main(self.paid(s.base_url))
            self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec()["cost"], {"usd": 0.3, "source": "usage", "lookups": 0})
        shutil.rmtree(self.dir)
        os.makedirs(self.dir)
        with MockServer() as s:
            s.script = [{"status": 429}, {"content": "OK"}]
            self.assertEqual(self.main(self.paid(s.base_url))[0], 6)
        self.assertIsNone(self.rec()["cost"]["usd"])

    def test_nothing_is_sent_again_once_the_cap_is_reached(self):
        money = mock.Mock(**{"may_send.return_value": False})
        cfg = mock.Mock(api_key=None, kind="openai", billing="free")
        with MockServer() as s:
            s.script = [{"status": 429}]
            cfg.base_url = s.base_url
            res, _, retries = R.send_retried(cfg, C.build_body("m", "p", 10, 1), 30, money)
            self.assertEqual((res["http_status"], retries, len(s.requests)), (429, [], 1))
        self.assertEqual(self.waits(), [])


def clock(passed):
    """In place of run.py's clock: before STOP_AT until `passed()` is true, then after it."""
    at = R.utc_time(STOP_AT)
    return mock.patch.object(R, "utc_clock", lambda: at + datetime.timedelta(seconds=1 if passed() else -1))


STOP_AT = "2030-01-01T00:00:00Z"
PAST = "2000-01-01T00:00:00Z"


class StopAtTests(CostBase):
    """--stop-at: nothing new is started from that time on. The clock is a stand-in and nothing waits for it."""

    def test_the_time_passing_during_a_request_finishes_it_and_a_resume_does_the_rest(self):
        with MockServer() as s:
            s.default = {"content": "OK", "cost": 0.1, "delay_before": 0.05}
            argv = self.paid(s.base_url, repeats=3)
            with clock(lambda: s.requests):             # the time passes once the first request is under way
                rc, out, err = self.main(argv + ["--stop-at", STOP_AT])
            self.assertEqual((rc, len(s.requests)), (8, 1), err)
            self.assertEqual(out.count("not started (--stop-at reached)"), 2, out)
            self.assertIn("time limit reached (--stop-at)", err)
            self.assertEqual((self.rec()["outcome"], self.rec()["cost"]["usd"]), ("ok", 0.1))
            self.assertEqual(self.exit_of(), [8])
            rc, _, err = self.main(argv)
            self.assertEqual((rc, len(s.requests)), (0, 3), err)
        self.assertEqual([r["cost"]["usd"] for r in self.records(prefix="r0_")], [0.1] * 3)

    def test_a_past_time_marks_what_is_stored_and_sends_nothing(self):
        marked = {"status": "graded", "all_pass": True, "tests": []}
        with MockServer() as s:
            s.default = {"content": fence(GOOD), "cost": 0.1}
            self.assertEqual(self.main(self.paid(s.base_url))[0], 0)
            sent = len(s.requests)
            with mock.patch.object(R, "grade_attempt", return_value=marked) as grade:
                argv = self.paid(s.base_url, "--stop-at", PAST, warm=True, grade=True)
                rc, out, err = self.main(argv)
                self.assertEqual((rc, grade.call_count), (0, 1), err)       # nothing was left out, so not 8
                self.assertIn("grade-only graded", out)
                os.unlink(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)))
                rc, out, err = self.main(self.paid(s.base_url, "--stop-at", PAST, repeats=2, warm=True, grade=True))
                self.assertEqual((rc, grade.call_count), (8, 2), err)
                self.assertIn("grade-only graded", out)
            self.assertEqual(len(s.requests), sent)             # no attempt, and no warm-up for one
        self.assertEqual(self.records(prefix="warmup-"), [])

    def test_the_time_passing_during_the_warm_up_holds_the_attempt_back(self):
        with MockServer() as s:
            s.default = {"content": "OK", "cost": 0.1}
            with clock(lambda: s.requests):
                rc, out, err = self.main(self.paid(s.base_url, "--stop-at", STOP_AT, warm=True))
            self.assertEqual((rc, len(s.requests)), (8, 1), err)
        self.assertEqual(self.warm_record()["cost"]["usd"], 0.1)
        self.assertEqual(self.records(prefix="r0_"), [])

    def test_only_a_utc_time_is_taken(self):
        self.assertEqual(R.utc_time("2030-01-01T00:00:00+00:00"), R.utc_time(STOP_AT))
        for value in ("2030-01-01T00:00:00", "2030-01-01T01:00:00+01:00", "soon", ""):
            with self.subTest(value), MockServer() as s:
                rc, _, err = self.main(self.args(s, "--stop-at", value))
                self.assertEqual((rc, err.strip(), s.requests), (2, "usage: bad value for --stop-at", []))


class OpenRouterTlsTests(TlsBase, CostBase):
    def test_the_same_over_https_with_a_lookup(self):
        with MockServer(tls=self.tls) as s:
            s.default = {"content": fence(GOOD), "id": "gen-1"}
            s.generation = [{"total_cost": 0.25}, {"total_cost": 0.25}]
            rc, _, err = self.main(self.paid(s.base_url, warm=True))
            self.assertEqual(rc, 0, err)
            self.assertEqual((len(s.requests), len(s.gets)), (2, 2))
            OpenRouterTests.check_requests(self, s)
        self.assertEqual(self.rec()["cost"], {"usd": 0.25, "source": "generation", "lookups": 1})


class RedactionTests(RunBase):
    ECHOES = {"body": {"echo": "body", "status": 500}, "body_escaped": {"echo": "body", "status": 500, "escape_slash": True},
              "error_line": {"echo": "error_line"}, "error_line_escaped": {"echo": "error_line", "escape_slash": True},
              "error_object": {"echo": "error_object"}, "status_line": {"echo": "status_line"},
              "content": {"echo": "content"}, "reasoning": {"echo": "reasoning"}, "finish_reason": {"echo": "finish_reason"},
              "usage": {"echo": "usage"}, "timings": {"echo": "timings"}, "timings_key": {"echo": "timings_key"}}

    def server(self):
        return MockServer()

    def run_echo(self, name, step, warm):
        """Run one attempt against an echoing server. Returns every byte written and printed, and the records."""
        archive = os.path.join(self.dir, "%s-%d" % (name, warm))
        out, err = io.StringIO(), io.StringIO()
        with self.server() as s:
            s.default = step
            argv = self.keyed_args(s.base_url, KEY, "--archive", archive, *([] if warm else ["--no-warmup"]))
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = R.main(argv)
        written, records = out.getvalue() + err.getvalue(), {}
        for folder, _, files in os.walk(archive):
            for f in files:
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    text = fh.read()
                written += text
                kind = json.loads(text).get("kind")
                if kind in ("attempt", "warmup"):
                    records[kind] = json.loads(text)
        return rc, written, records

    def test_echoed_key_is_never_written(self):
        for name, step in self.ECHOES.items():
            for warm in (False, True):
                with self.subTest(name=name, warm=warm):
                    rc, written, records = self.run_echo(name, step, warm)
                    self.assertNotIn(KEY, written)
                    self.assertNotIn(KEY.replace("/", "\\/"), written)
                    self.assertNotIn(KEY.replace("/", "\\\\/"), written)      # as saved in a JSON file
                    self.assertIn("[api-key]", written)
                    for rec in records.values():
                        self.assertGreaterEqual(rec["redactions"], 1)
                    failed = warm and records["warmup"]["error"] is not None
                    self.assertEqual(rc, 4 if failed else 0)
                    self.assertEqual(sorted(records), sorted((["warmup"] if warm else []) + ([] if failed else ["attempt"])))

    def test_echo_across_a_cut_leaves_no_part_of_the_key(self):
        # the key starts five characters before the cut: 500 for a body, 300 for a line and an error object
        for name, step, cut, lead in (("body", {"echo": "body", "status": 401}, 500, ""),
                                      ("error_line", {"echo": "error_line"}, 300, "error: "),
                                      ("error_object", {"echo": "error_object"}, 300, "{'message': '")):
            with self.subTest(name=name):
                pad = cut - len(lead) - len("Bearer ") - 5
                _, written, records = self.run_echo(name, dict(step, pad=pad), False)
                self.assertNotIn(KEY[:4], written)
                self.assertEqual(records["attempt"]["redactions"], 1)

    def test_several_echoes_pull_no_part_of_the_key_into_the_kept_text(self):
        # each replacement shortens the text, which brings the end of what was read (part of a key) inside the cut
        for escape in (False, True):
            for pad in range(len(KEY) + 1):
                with self.subTest(escape=escape, pad=pad), self.server() as s:
                    s.default = {"echo": "body", "status": 500, "escape_slash": escape, "times": 40, "pad": pad}
                    r = C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 30, KEY)
                    self.assertIn("[api-key]", r["error"])
                    self.assertNotIn("fake", r["error"])
                    self.assertLessEqual(len(r["error"]), len("HTTP 500: ") + 500)

    def test_held_open_error_is_reported_promptly(self):
        # no Content-Length and no close: more than 500 + the margin, and just over 500 (inside the margin)
        for size in (2000, 510):
            for key in (KEY, None):
                with self.subTest(size=size, key=key), self.server() as s:
                    s.default = {"hold": size}
                    started = time.monotonic()
                    r = C.stream_chat(s.base_url, C.build_body("m", "p", 10, 1), 20, key)
                    self.assertLess(time.monotonic() - started, 10)
                    self.assertEqual(r["error"], "HTTP 500: " + "x" * 500)
                    self.assertEqual((r["http_status"], r["capped"]), (500, False))


class TlsRedactionTests(TlsBase, RedactionTests):
    """The echo, cut and held-open cases again, over HTTPS."""

    test_several_echoes_pull_no_part_of_the_key_into_the_kept_text = None     # text handling, the same on any transport

    def server(self):
        return MockServer(tls=self.tls)


@unittest.skipUnless(have_sandbox(), "needs podman and localhost/coding-sandbox-python:1")
class EndToEnd(RunBase):
    def args(self, s, *extra, **kw):
        base = super().args(s, *extra, **kw)
        base.remove("--no-grade")
        return base + ["--limits-json", os.path.join(TINY, "limits.json")]

    def test_graded_through_sandbox(self):
        with MockServer() as s:
            s.default = {"reasoning": "sum them", "content": fence(GOOD)}
            self.assertEqual(R.main(self.args(s, "--no-warmup", rungs="0,1")), 0)
        for rung, n in ((0, 2), (1, 3)):
            rec = self.rec(rung)
            g = A.load_verified(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", rung, 1)))
            self.assertEqual(g["status"], "graded")
            self.assertTrue(g["all_pass"], g)
            self.assertEqual(len(g["test_files"]), n)
            self.assertEqual(g["summary"]["grader_version"], "3")
            self.assertEqual(g["attempt_record_sha256"], rec["record_sha256"])

    def test_each_file_is_judged_by_its_own_levels_limit_and_the_factor_is_saved(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD)}
            self.assertEqual(R.main(self.args(s, "--no-warmup", "--machine-factor", "1.5", rungs="1")), 0)
        g = A.load_verified(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 1, 1)))
        self.assertEqual({t["test"]: (t["published_s"], t["limit_s"]) for t in g["tests"]},
                         {"r0_a": (2.0, 3.0), "r0_b": (2.0, 3.0), "r1_a": (6.0, 9.0)})
        self.assertEqual(g["machine_factor"], 1.5)
        self.assertEqual(g["group_shares"], {"a": {"pass": 2, "total": 2, "share": 1.0},
                                             "b": {"pass": 1, "total": 1, "share": 1.0}})

    def test_a_missing_limit_is_a_grade_error_not_a_model_failure(self):
        with MockServer() as s:
            s.default = {"content": fence(GOOD, "go")}
            self.assertEqual(R.main(self.args(s, "--no-warmup", lang="rust")), 0)
        g = A.load_verified(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "rust", 0, 1)))
        self.assertEqual(g["status"], "grade-error")
        self.assertIn("no limit for tiny, level 0, rust", g["reason"])

    def test_wrong_answer_graded_and_grade_only_resume(self):
        with MockServer() as s:
            s.default = {"content": fence(WRONG)}
            self.assertEqual(R.main(self.args(s, "--no-warmup", "--no-grade")), 0)
            gp = A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1))
            self.assertFalse(os.path.exists(gp))
            n = len(s.requests)
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)       # grade only: no new request
            self.assertEqual(len(s.requests), n)
        g = A.load_verified(gp)
        self.assertEqual((g["status"], g["all_pass"]), ("graded", False))
        self.assertEqual(g["summary"]["wrong-answer"], 2)
        self.assertEqual(g["group_shares"], {"a": {"pass": 0, "total": 1, "share": 0.0},
                                             "b": {"pass": 0, "total": 1, "share": 0.0}})


if __name__ == "__main__":
    unittest.main(verbosity=1)
