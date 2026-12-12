"""Harness tests (stdlib unittest, mock server only). Run: python3 -I harness/tests/test_harness.py
Work files go to .scratch/harness-tests/. The sandbox end-to-end test needs podman and the python image of the
current container version (containers/build python); it is skipped otherwise."""
import contextlib
import functools
import http.client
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
import prompt as P       # noqa: E402
import run as R          # noqa: E402
from mock_server import MockServer, make_certs   # noqa: E402

WORK = os.path.join(P.REPO, ".scratch", "harness-tests")
TINY = os.path.join(HERE, "tiny_task")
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


class PromptTests(unittest.TestCase):
    def test_all_real_specs_all_languages(self):
        tasks = P.load_tasks()
        for name, t in tasks.items():
            self.assertTrue(os.path.exists(t["spec"]), t["spec"])
            for lang in P.load_languages():
                for rung in t["rungs"]:
                    p = P.build_prompt(t["spec"], rung, lang)["prompt"]
                    self.assertTrue(p.startswith("Language: %s." % P.load_languages()[lang]["name"]))
                    self.assertNotIn("Part B", p)
                    self.assertNotIn("oracle", p.lower())
                    self.assertNotIn("Harness notes", p)
                    self.assertNotIn("Use only your language's standard library", p)
                    self.assertNotIn("Use only\nyour language", p)
                    self.assertEqual(p.count("You may use your language's standard library and the packages listed with this task."), 1)
                    self.assertIn("```" + P.load_languages()[lang]["fence"], p)

    def test_packages_toolchain_and_no_part_b_leak(self):
        r = P.build_prompt(os.path.join(TINY, "SPEC.md"), 0, "python")
        p = r["prompt"]
        for s in ("numpy 2.5.5", "sortedcontainers 2.4.0", "CPython 3.14.8", "python solution.py", "one single fenced code block"):
            self.assertIn(s, p)
        self.assertNotIn("SECRET-RATIONALE", p)
        self.assertNotIn("larger sums", p)           # only the requested rung
        self.assertNotIn("Use only your language's standard library", p)
        self.assertNotIn("spec_edits", r)
        self.assertEqual(p.count("You may use your language's standard library and the packages listed with this task."), 1)

    def test_hash_stable_and_sensitive(self):
        a = P.build_prompt(os.path.join(TINY, "SPEC.md"), 0, "go")
        b = P.build_prompt(os.path.join(TINY, "SPEC.md"), 0, "go")
        c = P.build_prompt(os.path.join(TINY, "SPEC.md"), 1, "go")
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
            P.build_prompt(os.path.join(TINY, "SPEC.md"), 0, "cobol")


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
                                 "container_version": container, "machine_factor": 1.25})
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

    def test_error_record_and_no_retry(self):
        with MockServer() as s:
            s.script = [{"status": 500}]
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)
            n = len(s.requests)
            r = self.rec()
            self.assertEqual(r["outcome"], R.ENDPOINT_ERROR)
            self.assertEqual(r["extraction"]["branch"], R.ENDPOINT_ERROR)
            self.assertIn("HTTP 500", r["error"]["message"])
            g = A.load_verified(A.grade_path(A.record_path(self.dir, "mock/model:1", "tiny", "python", 0, 1)))
            self.assertEqual((g["status"], g["reason"]), ("not-graded", R.ENDPOINT_ERROR))
            self.assertEqual(R.main(self.args(s, "--no-warmup")), 0)       # second run: the error record counts, no retry
            self.assertEqual(len(s.requests), n)

    def test_consecutive_errors_abort(self):
        with MockServer() as s:
            s.default = {"status": 500}
            rc = R.main(self.args(s, "--no-warmup", "--rungs", "0,1", "--repeats", "3"))
            self.assertEqual(rc, 5)
            self.assertEqual(len(s.requests), 3)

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
            s.script = [{"status": 500}]
            self.assertEqual(R.main(self.args(s)), 4)
            self.assertEqual(len(s.requests), 1)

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

    def test_a_per_request_endpoint_allows_only_a_dry_run(self):
        with MockServer() as s:
            self.catalogue(paid=self.entry(s.base_url, billing="per-request"))
            typed = self.start(self.run_file("paid"), "--base-url", s.base_url, "--billing", "per-request")
            for argv in (self.start(self.run_file("paid")), typed):
                self.assertIn("needs the money cap", self.refused(s, argv))
                self.assertEqual(self.main(argv + ["--dry-run"])[0], 0)
            self.assertEqual(s.requests, [])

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


class CommittedConfigTests(unittest.TestCase):
    def test_committed_configs_load_and_hold_key_names_only(self):
        catalogue = CF.load_catalogue()
        self.assertEqual(sorted(catalogue), ["local", "openrouter"])
        for entry in catalogue.values():
            self.assertLessEqual(set(entry), {"base_url", "kind", "billing", "key"})
        self.assertEqual({e.get("key") for e in catalogue.values()}, {None, "openrouter"})
        example = CF.load_run_file(os.path.join(HARNESS, "run.example.json"))
        self.assertIn(example["endpoint"], catalogue)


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
            s.script = [{"status": 500}]
            self.assertEqual(self.main(self.two(s))[0], 4)
            self.assertEqual(len(s.requests), 3)
        self.assertEqual(self.summary("m-one")["exit"], 4)
        self.assertEqual((self.summary("m-two")["exit"], len(self.summary("m-two")["attempted"])), (0, 1))

    def test_too_many_errors_go_on_to_the_next_model(self):
        with MockServer() as s:
            s.script = [{"status": 500}] * 3
            self.assertEqual(self.main(self.two(s, "--no-warmup", rungs=(0, 1), repeats=2))[0], 5)
            self.assertEqual(len(s.requests), 7)
        self.assertEqual((self.summary("m-one")["exit"], self.summary("m-one")["errors"]), (5, 3))
        self.assertEqual((self.summary("m-two")["exit"], len(self.summary("m-two")["attempted"])), (0, 4))

    def test_the_first_failure_is_the_exit_status(self):
        with MockServer() as s:
            s.default = {"status": 500}
            s.script = [{"status": 500}, {"content": "OK"}]     # m-one: warm-up fails; m-two: warm-up, then errors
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
              "test_version", "limits_sha256", "container_version", "machine_factor"}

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
            "container_version": R.timing.container_version(), "machine_factor": 1.25})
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
        for name, step, cut, lead in (("body", {"echo": "body", "status": 500}, 500, ""),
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
