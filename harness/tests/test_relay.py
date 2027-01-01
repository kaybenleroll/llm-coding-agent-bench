"""Relay tests (stdlib unittest, mock server only). Run: python3 -I harness/tests/test_relay.py
Sockets and ledgers go to .scratch/rt/ (short names: a unix socket path holds at most 107 bytes)."""
import argparse
import contextlib
import hashlib
import http.client
import json
import math
import os
import random
import shutil
import socket
import stat
import sys
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
sys.path.insert(0, HARNESS)
sys.path.insert(0, HERE)
import prompt as P       # noqa: E402
import client as C       # noqa: E402
import relay as RL       # noqa: E402
import run as R          # noqa: E402
from mock_server import MockServer   # noqa: E402

WORK = os.path.join(P.REPO, ".scratch", "rt")
KEY = "fake/key+not.real=x"       # not a secret, as in test_harness
ASK = {"model": "agent", "messages": [{"role": "user", "content": "hello"}], "stream": True,
       "stream_options": {"include_usage": True}}


def setUpModule():
    # no test waits for real before a retry
    unittest.addModuleCleanup(mock.patch.stopall)
    mock.patch.object(C, "RETRY_WAITS", (0.0, 0.0, 0.0)).start()


@contextlib.contextmanager
def fake_waits():
    """A wait before a retry returns at once and moves the relay's clock on. Yields the waits asked for."""
    real, ahead, waits = time.monotonic, [0.0], []

    class Flight(RL._Flight):
        def __init__(self):
            super().__init__()

            def wait(seconds):
                waits.append(seconds)
                ahead[0] += seconds

            self.stopped.wait = wait

    clock = types.SimpleNamespace(monotonic=lambda: real() + ahead[0])
    with mock.patch.object(RL, "_Flight", Flight), mock.patch.object(RL, "time", clock):
        yield waits


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=30)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def events(data):
    """The parsed chunks of a reply body."""
    return [json.loads(line[5:]) for line in data.decode().splitlines()
            if line.startswith("data:") and line[5:].strip() != "[DONE]"]


def joined(chunks, field="content"):
    return "".join(c.get("delta", {}).get(field) or "" for ch in chunks for c in ch.get("choices") or [])


def arguments(chunks):
    return "".join(t["function"].get("arguments", "") for ch in chunks for c in ch.get("choices") or []
                   for t in c.get("delta", {}).get("tool_calls") or [])


def until(test, what=None):
    for _ in range(500):
        if test():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for %s" % (what or test))


class RelayBase(unittest.TestCase):
    def setUp(self):
        name = hashlib.sha256(self.id().encode()).hexdigest()[:8]
        self.dir = os.path.join(WORK, name)
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir)
        self.sock = os.path.join(self.dir, "s")
        self.ledger = os.path.join(self.dir, "r.ledger.jsonl")
        self.mock = MockServer()
        self.mock.__enter__()
        self.addCleanup(self.mock.__exit__)

    def relay(self, billing="free", kind="openai", key=None, budget=None, pin=None, money=None, url=None, **role):
        cfg = argparse.Namespace(base_url=url or self.mock.base_url, kind=kind, billing=billing, api_key=key,
                                 budget_usd=budget, pins={"m/1": pin})
        role = RL.Role(**dict({"name": "worker", "model": "m/1", "turns": 10, "max_tokens": 99, "seed": 7}, **role))
        relay = RL.Relay(cfg, money or R.Money(cfg), role, self.sock, self.ledger).start()
        self.addCleanup(relay.close)
        return relay

    def send(self, body=ASK, path=RL.PATH):
        conn = UnixConnection(self.sock)
        self.addCleanup(conn.close)
        conn.request("POST", path, body if isinstance(body, bytes) else json.dumps(body).encode(),
                     {"Content-Type": "application/json", "Authorization": "Bearer dummy"})
        return conn

    def post(self, body=ASK, path=RL.PATH):
        """(status, body) of one request, read to its end."""
        resp = self.send(body, path).getresponse()
        return resp.status, resp.read()

    def background(self, fn):
        out = []
        thread = threading.Thread(target=lambda: out.append(fn()), daemon=True)
        thread.start()
        return thread, out

    def lines(self, event=None):
        if not os.path.exists(self.ledger):
            return []
        with open(self.ledger, encoding="utf-8") as fh:
            found = [json.loads(line) for line in fh]
        return [x for x in found if event in (None, x["event"])]


class PassThroughTests(RelayBase):
    def test_tool_calls_and_later_turns_pass_through(self):
        self.mock.turns = [{"id": "r1", "tool_calls": [{"id": "c1", "name": "write", "arguments": {"path": "a"}},
                                                       {"id": "c2", "name": "bash", "arguments": {"command": "ls"}}]},
                           {"id": "r2", "content": "Done."}]
        relay = self.relay()
        conn = self.send()
        first = events(conn.getresponse().read())
        calls = [t for ch in first for c in ch["choices"] for t in c["delta"].get("tool_calls", [])]
        self.assertEqual([t["id"] for t in calls if "id" in t], ["c1", "c2"])
        self.assertEqual(arguments(first), '{"path": "a"}{"command": "ls"}')
        self.assertEqual([c["finish_reason"] for ch in first for c in ch["choices"] if c["finish_reason"]],
                         ["tool_calls"])
        self.assertEqual(first[-1]["usage"]["total_tokens"], 15)
        history = ASK["messages"] + [
            {"role": "assistant", "content": None, "reasoning_content": "hm", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "write", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
        conn.request("POST", RL.PATH, json.dumps(dict(ASK, messages=history)).encode())     # a new connection, made by the client
        body = conn.getresponse().read()
        self.assertEqual(joined(events(body)), "Done.")
        self.assertTrue(body.endswith(b"data: [DONE]\n\n"))
        sent = self.mock.requests[1]["messages"]
        self.assertEqual(sent[1], history[1])                       # its reasoning_content included
        self.assertEqual(sent[2], history[2])
        self.assertEqual(relay.requests, 2)
        self.assertEqual((relay.refusals, relay.upstream_errors), ([], []))

    def test_chunks_arrive_before_the_reply_ends(self):
        release = threading.Event()
        self.mock.script = [{"pieces": ["early"], "wait_midway": release}]
        self.relay()
        resp = self.send().getresponse()
        self.assertEqual(joined(events(resp.readline())), "early")
        release.set()
        self.assertIn(b"[DONE]", resp.read())

    def test_the_socket_is_private_and_removed_and_a_long_path_is_refused(self):
        relay = self.relay()
        self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o600)
        relay.close()
        self.assertFalse(os.path.exists(self.sock))
        with self.assertRaisesRegex(ValueError, "107 bytes"):
            RL.Relay(relay.cfg, relay.money, relay.role, os.path.join(self.dir, "x" * 100), self.ledger)


class AllowlistTests(RelayBase):
    def test_the_body_is_rebuilt(self):
        self.relay(temperature=0.5)
        tool = {"type": "function", "function": {"name": "read", "description": "d", "parameters": {}, "extra": 1}}
        extra = {"model": "other", "max_tokens": 10 ** 9, "max_completion_tokens": 10 ** 9, "temperature": 2, "seed": 1,
                 "n": 5, "store": True, "plugins": [{}], "models": ["x"], "reasoning": {}, "reasoning_effort": "high",
                 "provider": {"only": ["x"]}, "stream_options": {"include_usage": False},
                 "tools": [dict(tool, cache_control={}), {"type": "web_search"}], "tool_choice": "auto"}
        messages = [{"role": "user", "name": "n", "content": [{"type": "text", "text": "hi", "cache_control": {}}]}]
        self.assertEqual(self.post(dict(ASK, messages=messages, **extra))[0], 200)
        self.assertEqual(self.mock.requests[0], {
            "model": "m/1", "stream": True, "stream_options": {"include_usage": True}, "max_tokens": 99, "seed": 7,
            "temperature": 0.5, "tool_choice": "auto",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            "tools": [{"type": "function", "function": {"name": "read", "description": "d", "parameters": {}}}]})
        self.assertNotIn("dummy", json.dumps(self.mock.headers_seen[0]))     # the agent's headers are not passed on

    def test_the_reasoning_setting_is_that_of_the_role_not_of_the_agent(self):
        self.relay(kind="openrouter", pin="prov", reasoning={"effort": "high"})
        extra = {"reasoning": {"effort": "low", "max_tokens": 5}, "reasoning_effort": "low", "include_reasoning": False}
        self.assertEqual(self.post(dict(ASK, **extra))[0], 200)
        sent = self.mock.requests[0]
        self.assertEqual(sent["reasoning"], {"effort": "high"})
        self.assertNotIn("reasoning_effort", sent)
        self.assertNotIn("include_reasoning", sent)

    def test_reasoning_is_kept_on_assistant_messages_as_text_only(self):
        self.relay()
        messages = [{"role": "user", "content": "q", "reasoning": "r"},
                    {"role": "assistant", "content": "a", "reasoning_content": "one", "reasoning": "two"},
                    {"role": "assistant", "content": "b", "reasoning_content": {"x": 1}, "reasoning": ["y"],
                     "reasoning_text": 5, "reasoning_details": "x"}]
        self.assertEqual(self.post(dict(ASK, messages=messages))[0], 200)
        self.assertEqual(self.mock.requests[0]["messages"], [{"role": "user", "content": "q"}, messages[1],
                                                             {"role": "assistant", "content": "b"}])

    def test_reasoning_details_are_kept_when_valid_and_dropped_when_not(self):
        self.relay()
        good = [{"type": "reasoning.text", "text": "t", "signature": None, "index": 0, "id": "i", "x": [1, "a", None]},
                {}]
        bad = ([1], [{"a": {"b": 1}}], [{"a": [[1]]}], [{"a": True}], [{"a": [0] * 65}], [{}] * 257, {"a": 1}, "s")
        messages = [{"role": "assistant", "content": "a", "reasoning_text": "rt", "reasoning_details": good}]
        messages += [{"role": "assistant", "content": "b", "reasoning_details": b} for b in bad]
        self.assertEqual(self.post(dict(ASK, messages=messages))[0], 200)
        sent = self.mock.requests[0]["messages"]
        self.assertEqual(sent[0], messages[0])
        self.assertEqual(sent[1:], [{"role": "assistant", "content": "b"}] * len(bad))

    def test_reasoning_details_are_scrubbed_and_the_key_is_redacted(self):
        self.relay(key="sk-zz-secret")
        fake = {"HOME": "/srv/homes/zz-fake", "USER": "zz-fake", "LOGNAME": "zz-fake"}
        detail = {"type": "reasoning.text", "text": "see /srv/homes/zz-fake/x and sk-zz-secret", "data": ["sk-zz-secret"]}
        messages = [{"role": "assistant", "content": "a", "reasoning_text": "sk-zz-secret",
                     "reasoning_details": [detail]}]
        with mock.patch.dict(os.environ, fake):
            self.assertEqual(self.post(dict(ASK, messages=messages))[0], 200)
        sent = self.mock.requests[0]["messages"][0]
        self.assertNotIn("sk-zz-secret", json.dumps(sent))
        self.assertNotIn("zz-fake", json.dumps(sent))
        self.assertIn("/home/user/x", sent["reasoning_details"][0]["text"])

    def test_the_home_folder_and_user_name_are_not_sent_upstream(self):
        self.relay()
        fake = {"HOME": "/srv/homes/zz-fake", "USER": "zz-fake", "LOGNAME": "zz-fake"}
        seen = ("upperdir=/srv/homes/zz-fake/store:x /homes/zz-fake/w /home/zz-fake. "
                "\\/srv\\/homes\\/zz-fake /srv/homes/zz-fake2 zz-fake.txt the zz-fake")
        sent = ("upperdir=/home/user/store:x /homes/user/w /home/user. "
                "/home/user /srv/homes/zz-fake2 zz-fake.txt the zz-fake")
        call = {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": seen}}
        messages = [{"role": "system", "content": seen}, {"role": "user", "content": [{"type": "text", "text": seen}]},
                    {"role": "assistant", "content": None, "reasoning_content": seen, "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": "c1", "content": seen}]
        tool = {"name": "read", "description": seen, "parameters": {"properties": {"p": {"description": seen}}}}
        with mock.patch.dict(os.environ, fake):
            self.assertEqual(self.post(dict(ASK, messages=messages, tools=[{"type": "function", "function": tool}]))[0],
                             200)
        out = self.mock.requests[0]
        self.assertEqual([out["messages"][0]["content"], out["messages"][1]["content"][0]["text"],
                          out["messages"][2]["reasoning_content"],
                          out["messages"][2]["tool_calls"][0]["function"]["arguments"],
                          out["messages"][3]["content"], out["tools"][0]["function"]["description"],
                          out["tools"][0]["function"]["parameters"]["properties"]["p"]["description"]], [sent] * 7)

    def test_a_name_that_is_an_ordinary_folder_name_is_replaced_only_where_it_names_a_home(self):
        with mock.patch.dict(os.environ, {"HOME": "/home/dev", "USER": "dev", "LOGNAME": "dev"}):
            scrub = RL._host_scrubber()
        hidden = {
            "/home/dev/project": "/home/user/project",
            "lowerdir=/var/home/dev/a:/export/home/dev/b": "lowerdir=/var/home/user/a:/export/home/user/b",
            "home/dev/x": "home/user/x",
            "/Users/dev/x /media/dev/disk": "/Users/user/x /media/user/disk",
            "/zq7/q7/Users/dev/x": "/zq7/q7/Users/user/x",
            "\\/zq7\\/q7\\/Users\\/dev": "\\/zq7\\/q7\\/Users\\/user",
            "Q7:\\Users\\dev\\x Q7:\\\\Users\\\\dev": "Q7:\\Users\\user\\x Q7:\\\\Users\\\\user",
            # the mount table and findmnt: a path inside a file system
            "36 35 98:0 /dev/project /work/repo rw": "36 35 98:0 /user/project /work/repo rw",
            "path=Q7:\\134Users\\134dev\\134x": "path=Q7:\\134Users\\134user\\134x",
            "/dev/sdd[/dev/project]": "/dev/sdd[/user/project]",
        }
        for text, wanted in hidden.items():
            with self.subTest(text):
                self.assertEqual(scrub(text), wanted)
        for text in ("cat /dev/null > /dev/shm/x", "src/dev/main.go and ./dev/ and /opt/dev", "dev/test dev.txt",
                     "go run ./cmd/dev", "/home/devon /home/dev-2", "chrome/dev /tmp/myhome/dev"):
            with self.subTest(text):
                self.assertEqual(scrub(text), text)

    def test_the_literal_check_before_the_rules_changes_no_output(self):
        with mock.patch.dict(os.environ, {"HOME": "/srv/u/zz-fake", "USER": "zz-fake", "LOGNAME": "zz-fake"}):
            scrub = RL._host_scrubber()
        for text, wanted in (
                ("nothing of it here: /srv/u/other 98:0 /x", None),
                ("the name alone zz-fake", None),
                ("cd /srv/u/zz-fake/a and /home/zz-fake", "cd /home/user/a and /home/user"),
                ("\\/srv\\/u\\/zz-fake\\/a", "/home/user\\/a"),
                ("36 35 98:0 /zz-fake /w rw", "36 35 98:0 /user /w rw"),
                ("path=Q7:\\134Users\\134zz-fake", "path=Q7:\\134Users\\134user")):
            with self.subTest(text):
                self.assertEqual(scrub(text), text if wanted is None else wanted)
        self.assertGreaterEqual(scrub.hold, len("\\/srv\\/u\\/zz-fake") + 2)
        self.assertGreaterEqual(scrub.hold, len("zz-fake") + 64)

    def test_a_pinned_provider_and_the_key(self):
        self.relay(kind="openrouter", pin="prov", key=KEY)
        self.assertEqual(self.post()[0], 200)
        sent, headers = self.mock.requests[0], self.mock.headers_seen[0]
        self.assertEqual(sent["provider"], {"only": ["prov"], "order": ["prov"], "allow_fallbacks": False,
                                            "require_parameters": True})
        self.assertNotIn("stream_options", sent)
        self.assertNotIn("temperature", sent)
        self.assertEqual((headers["Authorization"], headers["X-OpenRouter-Metadata"]), ("Bearer " + KEY, "enabled"))

    def test_what_is_refused(self):
        relay = self.relay()
        url = [{"type": "image_url", "image_url": {"url": "http://example.invalid/x"}}]
        for body in (dict(ASK, messages=[{"role": "user", "content": url}]), dict(ASK, stream=False),
                     dict(ASK, messages=[]), dict(ASK, messages=[{"role": "nobody"}]), b"not json", b"[" * 100000):
            status, data = self.post(body)
            self.assertEqual(status, 400, data)
        with mock.patch.object(RL, "MAX_BODY", 10):
            self.assertEqual(self.post()[0], 413)
        self.assertEqual(self.post(path="/v1/models")[0], 404)
        conn = UnixConnection(self.sock)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/models")
        self.assertEqual(conn.getresponse().status, 404)
        self.assertEqual(self.mock.requests, [])
        self.assertEqual({r["reason"] for r in relay.refusals}, {"bad-request"})
        self.assertEqual(len(relay.refusals), 7)
        self.assertEqual(relay.upstream_errors, [])

    def test_a_refusal_reaches_a_client_that_is_still_sending(self):
        """A reply sent before the body is read must not break the sending of it: the forwarder would drop the reply."""
        self.relay()
        big = b"x" * (4 << 20)                  # far more than the socket buffers hold
        self.assertEqual(self.post(big, path="/v1/models")[0], 404)
        with mock.patch.object(RL, "MAX_BODY", 10):
            self.assertEqual(self.post(big)[0], 413)
        for headers, status in (({"Transfer-Encoding": "chunked"}, 411), ({"Content-Length": "x"}, 411)):
            conn = UnixConnection(self.sock)
            self.addCleanup(conn.close)
            conn.putrequest("POST", RL.PATH)
            for name, value in headers.items():
                conn.putheader(name, value)
            conn.endheaders()
            conn.send(big)
            resp = conn.getresponse()
            self.assertEqual(resp.status, status, headers)
            resp.read()
        conn = UnixConnection(self.sock)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/models", big)
        self.assertEqual(conn.getresponse().status, 404)
        self.assertEqual(self.mock.requests, [])


class LimitTests(RelayBase):
    def test_one_request_at_a_time(self):
        release = threading.Event()
        self.mock.script = [{"content": "a", "wait": release}]
        self.relay()
        first, _ = self.background(self.post)
        until(lambda: self.mock.requests)
        second, out = self.background(self.post)
        time.sleep(0.3)
        self.assertEqual(len(self.mock.requests), 1)
        release.set()
        first.join(20)
        second.join(20)
        self.assertEqual((len(self.mock.requests), out[0][0]), (2, 200))
        self.assertEqual([x["event"] for x in self.lines() if x["event"] != "id"], ["start", "end", "start", "end"])

    def test_the_request_cap_is_twice_the_turns(self):
        relay = self.relay(turns=1)
        self.assertEqual([self.post()[0] for _ in range(3)], [200, 200, 403])
        self.assertEqual(len(self.mock.requests), 2)
        self.assertEqual([r["reason"] for r in relay.refusals], ["requests"])
        self.assertEqual(self.lines("refused")[0]["refusal"], "requests")

    def test_parallel_requests_cannot_all_pass_the_budget(self):
        self.mock.default = {"content": "OK", "cost": 0.6, "delay_before": 0.1}
        relay = self.relay(billing="per-request", budget=1.0)
        runs = [self.background(self.post) for _ in range(5)]
        for thread, _ in runs:
            thread.join(30)
        self.assertEqual(sorted(out[0][0] for _, out in runs), [200, 200, 403, 403, 403])
        self.assertEqual(len(self.mock.requests), 2)
        self.assertEqual({r["reason"] for r in relay.refusals}, {"budget"})
        self.assertTrue(relay.money.refused)
        self.assertEqual([x["usd"] for x in self.lines("end")], [0.6, 0.6])

    def test_an_unknown_cost_stops_further_requests(self):
        relay = self.relay(billing="per-request", budget=1.0)
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(relay.money.unknown, self.ledger)
        status, data = self.post()
        self.assertEqual((status, json.loads(data)["error"]["code"]), (403, "unknown-cost"))
        self.assertEqual(len(self.mock.requests), 1)
        end = self.lines("end")[0]
        self.assertEqual((end["usd"], end["cost_source"]), (None, "unknown"))

    def test_the_end_of_the_reply_waits_for_the_cost_lookup(self):
        self.mock.script = [{"id": "gen-1", "content": "x"}]
        self.mock.generation = [{"status": 404}, {"total_cost": 0.25, "provider_name": "Prov"}]
        with mock.patch.object(R, "LOOKUP_DELAYS", (0.3,)):
            relay = self.relay(billing="per-request", budget=1.0, kind="openrouter", pin="prov")
            resp = self.send().getresponse()
            body = b""
            while b"[DONE]" not in body:
                body += resp.readline()
                waited = relay.lookup_wait_s()
        self.assertGreaterEqual(waited, 0.3)
        end = self.lines("end")[0]
        self.assertEqual((end["usd"], end["cost_source"], end["lookups"]), (0.25, "generation", 2))
        self.assertEqual(end["provider"]["served"], "Prov")
        self.assertGreaterEqual(end["lookup_s"], 0.3)
        self.assertLess(end["wall_s"], 0.3)


class ConnectionTests(RelayBase):
    def raw(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(s.close)
        s.settimeout(10)
        s.connect(self.sock)
        return s

    def quiet(self, relay):
        self.assertEqual((relay.requests, relay.refusals, relay.upstream_errors, self.lines()), (0, [], [], []))
        self.assertEqual(self.mock.requests, [])

    def test_connections_over_the_bound_are_closed_unread(self):
        with mock.patch.object(RL, "MAX_CONNECTIONS", 2):
            relay = self.relay(turns=1)
        held = [self.raw(), self.raw()]
        for _ in range(20):
            self.assertEqual(self.raw().recv(1), b"")
        self.quiet(relay)
        for s in held:
            s.close()
        until(lambda: relay._server.slots._value == 2, "the slots to be free")
        self.assertEqual([self.post()[0] for _ in range(2)], [200, 200])      # the whole request cap is left

    def test_a_silent_or_stalled_client_is_dropped(self):
        with mock.patch.object(RL, "CLIENT_S", 0.3):
            relay = self.relay()
            silent, stalled = self.raw(), self.raw()
            stalled.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 100\r\n\r\n{")
            t0 = time.monotonic()
            self.assertEqual((silent.recv(1), stalled.recv(1)), (b"", b""))
            self.assertLess(time.monotonic() - t0, 5)
        self.quiet(relay)


class LedgerTests(RelayBase):
    def test_a_line_before_the_request_and_one_after(self):
        release = threading.Event()
        self.mock.script = [{"id": "r1", "model": "served/m", "content": "x", "wait": release,
                             "metadata": {"endpoints": {"available": [{"provider": "Prov", "selected": True}]}}}]
        self.relay(billing="per-request", budget=1.0)
        self.mock.default = {"content": "OK"}
        thread, _ = self.background(self.post)
        until(lambda: self.mock.requests)
        self.assertEqual([(x["event"], x["n"]) for x in self.lines()], [("start", 1)])   # written before it was sent
        release.set()
        thread.join(20)
        start, known, end = self.lines()
        self.assertEqual((known["event"], known["response_id"]), ("id", "r1"))
        self.assertEqual((start["role"], start["model"], start["billing"]), ("worker", "m/1", "per-request"))
        for name, value in (("event", "end"), ("n", 1), ("role", "worker"), ("model", "m/1"), ("response_id", "r1"),
                            ("upstream_status", 200), ("finish_reason", "stop"), ("sent", True), ("cancelled", False),
                            ("error", None), ("refusal", None), ("redactions", 0)):
            self.assertEqual(end[name], value, name)
        self.assertEqual(end["provider"], {"pinned": None, "served": "Prov", "response_model": "served/m",
                                           "response_id": "r1"})
        self.assertEqual(end["tokens"], {"prompt": 10, "completion": 5, "reasoning": None, "source": "usage"})
        for name in ("started_utc", "finished_utc", "wall_s", "lookup_s", "usd", "cost_source"):
            self.assertIn(name, end)


class RedactionTests(RelayBase):
    def test_a_key_split_across_chunks(self):
        self.mock.script = [{"id": "r1", "pieces": ["see fake/", "key+not", ".real=x and fa"], "tool_calls": [
            {"name": "write", "arguments": ['{"k": "fake\\/key+no', 't.real=x", "n": "fak']}]}]
        relay = self.relay(key=KEY)
        data = self.post()[1]
        chunks = events(data)
        self.assertEqual(joined(chunks), "see [api-key] and fa")       # a start that never completes is let through
        self.assertEqual(arguments(chunks), '{"k": "[api-key]", "n": "fak')
        self.assertNotIn(b"not.real", data)
        with open(self.ledger, encoding="utf-8") as fh:
            self.assertNotIn(KEY, fh.read())
        self.assertEqual(self.lines("end")[0]["redactions"], 2)
        self.assertEqual(relay.upstream_errors, [])

    def test_a_key_split_across_any_delta_field(self):
        def detail(text):
            return {"reasoning_details": [{"index": 0, "type": "reasoning.text", "text": text}]}

        def name(piece):
            return {"tool_calls": [{"index": 0, "function": {"name": piece}}]}

        self.mock.script = [{"deltas": [detail("see fake/"), detail("key+not.real=x and fa"),
                                        name("fake/key+n"), name("ot.real=x")]}]
        self.relay(key=KEY)
        data = self.post()[1]
        deltas = [c["delta"] for ch in events(data) for c in ch["choices"]]
        details = [d for delta in deltas for d in delta.get("reasoning_details", [])]
        self.assertEqual("".join(d.get("text", "") for d in details), "see [api-key] and fa")
        self.assertEqual({(d["index"], d["type"]) for d in details}, {(0, "reasoning.text")})
        calls = [t for delta in deltas for t in delta.get("tool_calls", [])]
        self.assertEqual("".join(t["function"].get("name", "") for t in calls), "[api-key]")
        self.assertNotIn(b"not.real", data)

    def test_whole_value_detail_fields_are_not_held_back(self):
        key = "s" + "k-" + "not-a-real-key"
        enc = lambda d, **kw: {"reasoning_details": [dict({"index": 0, "type": "reasoning.encrypted", "data": d}, **kw)]}
        self.mock.script = [{"deltas": [enc("QUJDREVGs"), enc("QUJDsk", id="x"), enc("A" + key + "B", signature="Zs")]}]
        self.relay(key=key)
        data = self.post()[1]
        details = [d for ch in events(data) for c in ch["choices"] for d in c["delta"].get("reasoning_details", [])]
        self.assertEqual([d["data"] for d in details], ["QUJDREVGs", "QUJDsk", "A[api-key]B"])
        self.assertEqual(details[2]["signature"], "Zs")
        self.assertNotIn(b"not-a-real", data)

    def test_a_key_split_across_summary_chunks_is_held_back(self):
        key = "s" + "k-" + "not-a-real-key"
        part = lambda t: {"reasoning_details": [{"index": 0, "type": "reasoning.summary", "summary": t}]}
        self.mock.script = [{"deltas": [part("a s"), part("k-not-a-re"), part("al-key z")]}]
        self.relay(key=key)
        data = self.post()[1]
        details = [d for ch in events(data) for c in ch["choices"] for d in c["delta"].get("reasoning_details", [])]
        self.assertEqual("".join(d.get("summary", "") for d in details), "a [api-key] z")
        self.assertNotIn(b"not-a-real", data)

    @staticmethod
    def pi_merge(details):
        """What Pi stores for these streamed reasoning_details (appendOpenAIReasoningDetail)."""
        out = []
        for d in details:
            if d["type"] == "reasoning.text" and "text" not in d:
                d = dict(d, text="")
            prev = out[-1] if out else None
            field = {"reasoning.text": "text", "reasoning.summary": "summary"}.get(d["type"])
            if (field and prev and prev["type"] == d["type"]
                    and (d.get("index") is None or prev.get("index") is None or float(d["index"]) == float(prev["index"]))):
                prev[field] += d[field]
                if d.get("signature") and not prev.get("signature"):
                    prev["signature"] = d["signature"]
                for k in ("id", "format", "index"):
                    if prev.get(k) is None and d.get(k) is not None:
                        prev[k] = d[k]
            else:
                out.append(dict(d))
        return out

    def details(self, deltas):
        """The reasoning_details entries the agent gets when `deltas` (lists of entries) arrive, under a made-up key.
        Asserts that Pi stores for them what it would store for `deltas`, the key redacted."""
        key = "s" + "k-" + "not-a-real-key"
        self.mock.script = [{"deltas": [{"reasoning_details": d} for d in deltas]}]
        self.relay(key=key)
        data = self.post()[1]
        self.assertNotIn(b"not-a-real", data)
        got = [d for ch in events(data) for c in ch["choices"] for d in c["delta"].get("reasoning_details", [])]
        want = self.pi_merge([d for delta in deltas for d in delta])
        for d in want:
            for field in ("text", "summary"):
                if field in d:
                    d[field] = d[field].replace(key, "[api-key]")
        self.assertEqual(self.pi_merge(got), want)
        return got

    @staticmethod
    def entry(index=0, kind="text", **fields):
        out = {} if index is None else {"index": index}
        return dict(out, type="reasoning." + kind, **fields)

    def test_a_held_end_is_sent_before_another_entry(self):
        e = self.entry
        got = self.details([[e(text="thinking thi s")], [e(text="", signature="SIG0")], [e(1, text="second block")]])
        self.assertEqual([(d["index"], d["text"]) for d in got],
                         [(0, "thinking thi "), (0, ""), (0, "s"), (1, "second block")])

    def test_a_held_end_and_a_signature_without_text(self):
        e = self.entry
        self.details([[e(text="ends s")], [e(signature="SIG0")], [e(1, text="next")]])

    def test_a_held_end_and_another_index_in_the_same_delta(self):
        e = self.entry
        self.details([[e(text="ends s"), e(1, text="next s")]])

    def test_a_held_end_and_an_encrypted_entry_on_the_same_index(self):
        e = self.entry
        got = self.details([[e(kind="summary", summary="it s")], [e(kind="encrypted", data="QUJD")]])
        self.assertEqual([d["type"].split(".")[1] for d in got], ["summary", "summary", "encrypted"])

    def test_index_less_items_of_one_type_are_joined(self):
        e = self.entry
        self.details([[e(None, text="a s"), e(None, text="k-not-a-real-key s")], [e(1, text="z")]])

    def one_entry(self, first, second):
        e = self.entry
        got = self.details([[e(first, text="a sk-no")], [e(second, text="t-a-real-")],
                            [e(second, text="key z", signature="SIG0")]])
        self.assertEqual("".join(d["text"] for d in got), "a [api-key] z")

    def test_a_key_split_across_the_chunks_of_one_entry_is_redacted(self):
        self.one_entry(0, 0)

    def test_a_key_split_where_the_first_chunk_has_no_index(self):
        self.one_entry(None, 0)

    def test_a_key_split_where_later_chunks_have_no_index(self):
        self.one_entry(0, None)

    def test_a_key_split_within_a_finishing_delta_is_redacted(self):
        chunk = {"choices": [{"index": 0, "delta": {"reasoning_details": [self.entry(None, text="sk-no")]}}]}
        key = "s" + "k-" + "not-a-real-key"
        split = RL._Split(RL.C._Redactor(key))
        split.apply(chunk)
        end = {"choices": [{"index": 0, "finish_reason": "stop", "delta": {"reasoning_details": [
            self.entry(None, text=""), self.entry(None, text="t-a-real-key"), self.entry(None, signature="S")]}}]}
        split.apply(end)
        got = self.pi_merge(end["choices"][0]["delta"]["reasoning_details"])
        self.assertEqual([d["text"] for d in got], ["[api-key]"])

    @staticmethod
    def pi_calls(deltas):
        """The arguments of each tool call Pi builds from the tool_calls of `deltas`: it finds a call by its numeric index (a double, so
        1.0 is 1 and 2**53 is 2**53 + 1), else
        by a non-empty id, else starts a new one. A call takes the first index it sees and no later one; an id always
        points at the last call it was seen on (ensureToolCallBlock, openai-completions.ts, Pi v1.10.0)."""
        calls, by_index, by_id = [], {}, {}
        for items in deltas:
            for t in items:
                index = t.get("index")
                if type(index) in (int, float) and index == index:
                    index = float(index) if abs(index) < 10 ** 308 else (math.inf if index > 0 else -math.inf)
                else:
                    index = None
                ident = t.get("id")
                call = by_index.get(index) if index is not None else None
                call = call or (by_id.get(ident) if ident else None)
                if call is None:
                    call = {"index": None, "args": ""}
                    calls.append(call)
                if index is not None and call["index"] is None:
                    call["index"] = index
                    by_index[index] = call
                if ident:
                    by_id[ident] = call
                call["args"] += t.get("function", {}).get("arguments", "")
        return [c["args"] for c in calls]

    def tool_pieces(self, *deltas):
        """Runs `deltas` (lists of tool_calls items; the last finishes the choice) through the redaction and returns the
        arguments of each call as Pi builds them from the input and from the output."""
        key = "s" + "k-" + "not-a-real-key"
        split = RL._Split(RL.C._Redactor(key))
        want = [a.replace(key, "[api-key]") for a in self.pi_calls(deltas)]
        out = []
        for n, items in enumerate(deltas):
            chunk = {"choices": [{"index": 0, "delta": {"tool_calls": items}}]}
            if n == len(deltas) - 1:
                chunk["choices"][0]["finish_reason"] = "tool_calls"
            split.apply(chunk)
            out.append(chunk["choices"][0]["delta"].get("tool_calls", []))
        return self.pi_calls(out), want

    @staticmethod
    def piece(text, **kw):
        return dict(kw, function={"arguments": text})

    def check_pieces(self, *deltas):
        got, want = self.tool_pieces(*deltas)
        self.assertEqual(got, want)
        for args in got:
            self.assertNotIn("not-a-real", args)

    def test_a_key_split_between_calls_items_of_one_finishing_delta(self):
        p = self.piece
        for name, deltas in (
                ("same index", [[p("sk-no", index=0), p("t-a-real-key", index=0)]]),
                ("interleaved", [[p("sk-no", index=0), p("{}", index=1), p("t-a-real-key", index=0)]]),
                ("no index, same id", [[p("sk-no", id="a"), p("t-a-real-key", id="a")]]),
                ("no index, different ids", [[p("sk-no", id="a"), p("t-a-real-key", id="b")]]),
                ("no index, no ids", [[p("sk-no"), p("t-a-real-key")]]),
                ("index then same id", [[p("sk-no", index=0, id="a"), p("t-a-real-key", index=1, id="a")]]),
                ("index then none", [[p("sk-no", index=1), p("t-a-real-key")]]),
                ("none then index", [[p("sk-no"), p("t-a-real-key", index=0)]]),
                ("two groups", [[p("sk-no", index=0), p("sk-no", id="x"), p("t-a-real-key", index=0),
                                 p("t-a-real-key", id="x")]]),
                ("held tail", [[p("sk-no", index=0)], [p("t-a-", index=0), p("real-key", index=0)]]),
                ("held tail, no index", [[p("sk-no", id="a")], [p("t-a-", id="a"), p("real-key", id="a")]])):
            with self.subTest(name):
                self.check_pieces(*deltas)

    def test_large_integer_indexes_are_one_key_as_they_are_in_pi(self):
        p = self.piece
        big = 2 ** 53
        self.assertEqual(float(big), float(big + 1))
        self.check_pieces([p("sk-no", index=big)], [p("", index=big), p("t-a-real-key", index=big + 1)])
        self.check_pieces([p("sk-no", index=10 ** 300)], [p("t-a-real-key", index=1e300)])
        self.check_pieces([p("sk-no", index=10 ** 400)], [p("t-a-real-key", index=float("inf"))])

    def test_a_held_tail_at_a_non_integral_or_infinite_index_is_released_into_its_item(self):
        p = self.piece
        for index in (1.5, float("inf"), -1.5):
            with self.subTest(index=index):
                self.check_pieces([p("sk-no", index=index)], [p("t-a-", index=index), p("real-key", index=index)])
                got, want = self.tool_pieces([p("sk-no", index=index)], [p("{}", index=2)])
                self.assertEqual((got, want), (["sk-no", "{}"], ["sk-no", "{}"]))

    def test_the_index_key_is_a_double_whatever_the_number_type(self):
        p = self.piece
        key = RL._Split.index_of
        self.assertEqual((key(1), key(1.0), key(-0.0), key(0)), (1.0, 1.0, 0.0, 0.0))
        self.assertEqual(key(2 ** 53), key(2 ** 53 + 1))
        self.assertEqual(key(10 ** 400), float("inf"))
        self.assertEqual(key(-10 ** 400), float("-inf"))
        self.assertEqual([key(v) for v in (True, "1", None, float("nan"), [1])], [None] * 5)
        steps, _ = RL._Split.groups([p("a", index=2 ** 53), p("b", index=2 ** 53 + 1), p("c", index=1.0), p("d", index=1)])
        self.assertEqual((steps[0], steps[2]), (steps[1], steps[3]))
        self.assertNotEqual(steps[0], steps[2])
        self.assertEqual(steps[0], 2.0 ** 53)

    def test_a_reasoning_entry_at_a_non_integral_index_is_not_the_entry_at_another_index(self):
        e = self.entry
        got = self.details([[e(1.5, text="a sk-no")], [e(2, text="t-a-real-key")]])
        self.assertEqual("".join(d["text"] for d in got), "a sk-not-a-real-key")

    def test_reasoning_entries_at_large_integer_indexes_are_one_entry_as_in_pi(self):
        e = self.entry
        got = self.details([[e(2 ** 53, text="a sk-no")], [e(2 ** 53 + 1, text="t-a-real-key z")]])
        self.assertEqual("".join(d["text"] for d in got), "a [api-key] z")

    def test_negative_indexes_join_as_indexes_in_pi(self):
        p = self.piece
        self.check_pieces([p("sk-no", index=-1), p("t-a-real-key", index=-1)])
        self.check_pieces([p("sk-no", index=-1)], [p("t-a-", index=-1), p("real-key", index=-1)])
        steps, _ = RL._Split.groups([p("a", index=-1), p("b", index=-1), p("c")])
        self.assertEqual(steps[0], steps[1])
        self.assertEqual(steps[0], -1)
        self.assertNotEqual(steps[2], -1)

    def test_an_item_joined_by_id_does_not_register_its_index(self):
        p = self.piece
        deltas = [[p("sk-no", index=0, id="a"), p("t-a-", index=1, id="a"), p("real-key", index=1)]]
        got, want = self.tool_pieces(*deltas)
        self.assertEqual(want, ["sk-not-a-", "real-key"])
        self.assertEqual(got, want)
        self.assertEqual(got, ["sk-not-a-", "real-key"])

    def test_a_negative_index_does_not_join_a_no_index_item(self):
        p = self.piece
        steps, _ = RL._Split.groups([p("t-a-real-key"), p("sk-no", index=-1)])
        self.assertNotEqual(steps[0], steps[1])
        got, want = self.tool_pieces([p("t-a-real-key"), p("sk-no", index=-1)])
        self.assertEqual(got, want)
        self.assertEqual(got, ["t-a-real-key", "sk-no"])

    def test_a_held_tail_on_a_no_index_item_returns_to_it(self):
        p = self.piece
        split = RL._Split(RL.C._Redactor("s" + "k-" + "not-a-real-key"))
        split.apply({"choices": [{"index": 0, "delta": {"tool_calls": [p("{}", id="b"), p("sk-no", id="a")]}}]})
        end = {"choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {"tool_calls": [
            p("{}", id="b"), {"id": "a", "function": {"name": "f"}}]}}]}
        split.apply(end)
        items = end["choices"][0]["delta"]["tool_calls"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1]["function"], {"name": "f", "arguments": "sk-no"})

    def test_an_id_is_re_pointed_at_the_call_it_was_last_seen_on_and_is_checked_after_the_index(self):
        p = self.piece
        for name, deltas in (
                ("re-pointed", [[p("{}", index=0, id="a"), p("{}", index=1, id="b"), p("sk-no", index=1, id="a"),
                                 p("t-a-real-key", id="a")]]),
                ("index before id", [[p("{}", index=0, id="a"), p("sk-no", index=1, id="b"),
                                      p("t-a-real-key", index=1, id="a")]])):
            with self.subTest(name):
                self.check_pieces(*deltas)
        got, want = self.tool_pieces([p("{}", index=0, id="a"), p("sk-no", index=1, id="b"),
                                      p("t-a-real-key", index=1, id="a")])
        self.assertEqual(got, want)
        self.assertEqual(len(got), 2)

    def test_a_held_tail_goes_back_to_its_position_when_that_is_not_the_last(self):
        p = self.piece
        split = RL._Split(RL.C._Redactor("s" + "k-" + "not-a-real-key"))
        split.apply({"choices": [{"index": 0, "delta": {"tool_calls": [p("sk-no"), p("{}")]}}]})
        end = {"choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {"tool_calls": [
            {"function": {"name": "f"}}, p("{}")]}}]}
        split.apply(end)
        items = end["choices"][0]["delta"]["tool_calls"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["function"], {"name": "f", "arguments": "sk-no"})
        self.assertEqual(items[1]["function"], {"arguments": "{}"})

    def test_a_held_tail_does_not_go_to_a_no_index_item_that_only_sits_at_its_index(self):
        p = self.piece
        split = RL._Split(RL.C._Redactor("s" + "k-" + "not-a-real-key"))
        split.apply({"choices": [{"index": 0, "delta": {"tool_calls": [p("sk-no", index=0)]}}]})
        end = {"choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {"tool_calls": [p("{}")]}}]}
        split.apply(end)
        items = end["choices"][0]["delta"]["tool_calls"]
        self.assertEqual([i["function"]["arguments"] for i in items], ["{}", "sk-no"])
        self.assertEqual(items[1]["index"], 0)

    def test_an_integral_float_index_is_the_same_index_as_the_int(self):
        p = self.piece
        self.check_pieces([p("sk-no", index=1), p("t-a-real-key", index=1.0)])
        self.check_pieces([p("sk-no", index=1.0)], [p("t-a-", index=1), p("real-key", index=1.0)])
        steps, _ = RL._Split.groups([p("a", index=1), p("b", index=1.0), p("c", index=1.5), p("d", index=True),
                                     p("e", index="1")])
        self.assertEqual(steps[0], steps[1])
        self.assertEqual(len({steps[0], steps[2]}), 2)
        self.assertEqual(len({steps[n] for n in range(5)}), 4)      # True and "1" are no index: their own calls
        self.assertEqual(steps[2], 1.5)

    def test_items_of_different_calls_do_not_exchange_text(self):
        got, want = self.tool_pieces([self.piece("sk-no", index=1), self.piece("t-a-real-key")])
        self.assertEqual(got, want)
        self.assertEqual(len(got), 2)
        got, want = self.tool_pieces([self.piece("{\"a\":1}"), self.piece("{\"b\":2}")])
        self.assertEqual(got, ["{\"a\":1}", "{\"b\":2}"])

    def test_a_name_that_could_start_the_key_is_sent_whole(self):
        self.mock.script = [{"tool_calls": [{"id": "c1", "name": "ls", "arguments": ["{", "}"]}]}]
        self.relay(key="sk-not-a-real-key")
        calls = [t for ch in events(self.post()[1]) for c in ch["choices"] for t in c["delta"].get("tool_calls", [])]
        self.assertEqual([t["function"]["name"] for t in calls if t["function"].get("name")], ["ls"])
        self.assertEqual("".join(t["function"].get("arguments", "") for t in calls), "{}")

    def names(self, *pieces):
        """The function names the agent gets when each of `pieces` arrives in its own delta, under a fake key."""
        self.mock.script = [{"deltas": [{"tool_calls": [{"index": 0, "function": {"name": p}}]} for p in pieces]}]
        self.relay(key="sk-not-a-real-key")
        data = self.post()[1]
        self.assertNotIn(b"not-a-real", data)
        return [t["function"]["name"] for ch in events(data) for c in ch["choices"]
                for t in c["delta"].get("tool_calls", []) if t["function"].get("name")]

    def test_a_repeated_name_is_not_doubled(self):
        self.assertEqual(self.names("ls", "ls", "ls"), ["ls"])

    def test_a_name_split_across_deltas_is_joined(self):
        self.assertEqual("".join(self.names("list_files", "_s", "orted")), "list_files_sorted")

    def test_a_key_split_across_name_fragments_is_redacted(self):
        self.assertEqual("".join(self.names("sk-not-a", "-real-key")), "[api-key]")

    def test_a_key_the_server_echoes(self):
        for step, status in (({"echo": "body", "status": 401}, 401), ({"echo": "reasoning"}, 200),
                             ({"echo": "error_line"}, 502), ({"echo": "error_object"}, 502),
                             ({"echo": "router"}, 200), ({"echo": "usage"}, 200)):
            with self.subTest(echo=step["echo"]):
                self.mock.script = [step]
                relay = self.relay(key=KEY)
                resp = self.send().getresponse()
                try:
                    data = resp.read()
                except http.client.IncompleteRead as exc:       # an error inside the stream cuts the reply off
                    data = exc.partial
                relay.close()
                with open(self.ledger, encoding="utf-8") as fh:
                    text = fh.read() + data.decode() + json.dumps(relay.upstream_errors)
                self.assertEqual(resp.status, status)
                self.assertNotIn("not.real", text)


class NearRuleTests(unittest.TestCase):
    """The rules tried only around a name give what the plain patterns give."""

    def test_the_rules_near_a_name_match_as_the_plain_patterns_do(self):
        rng, found = random.Random(5), 0
        for home, user in (("/srv/people/zed", "zed"), ("/home/zed.smith", "zed"), ("/home/ann/ann", "ann"),
                           ("/data/0/77", "7"), ("/" + "deep/" * 12 + "zed", "zed-made-up")):
            with mock.patch.dict(os.environ, {"HOME": home, "USER": user, "LOGNAME": user}):
                scrub = RL._host_scrubber()
            base = home.rsplit("/", 1)[1]
            words = [user, base, home, home.replace("/", "\\/"), home.replace("/", "\\\\/"), "home", "homes", "Users",
                     "media", "/", "\\/", "\\", "\\\\", "134", "\\134", "98", "0", ":", " ", "98:0 /", "[", "[/",
                     ".", "-", "_", "x", "\n", "\\n", "\\t", "\\u0041", "\u00e9", "\u0663", "1" * 40, "2 " * 30]
            for number in range(3000):
                text = "".join(rng.choice(words) for _ in range(rng.randrange(1, 30)))
                if number % 3 == 0:         # a whole match, so that each form is met often
                    text += rng.choice(("98:0 /", "1" * 90 + ":2 /", "x/home/", "[/", "\\nhome/", "\\\\134Users\\\\134",
                                        "")) + rng.choice((user, base, home)) + rng.choice(words)
                pos = rng.randrange(len(text) + 1)
                for near, replacement in scrub.rules_for(text) + scrub.json_rules_for(text):
                    wanted = [m.span() for m in near.pattern.finditer(text, pos)]
                    found += len(wanted)
                    self.assertEqual([m.span() for m in near.finditer(text, pos)], wanted, (near.pattern.pattern, text, pos))
                    self.assertEqual(near.sub(replacement, text), near.pattern.sub(replacement, text), text)
        self.assertGreater(found, 10000)


class ErrorTests(RelayBase):
    def cut_off(self, relay):
        """(status, what arrived) of a request whose reply may end early."""
        resp = self.send().getresponse()
        try:
            return resp.status, resp.read()
        except http.client.IncompleteRead as exc:
            return resp.status, exc.partial

    def test_a_context_length_error_is_told_apart(self):
        llama = {"error": {"code": 400, "message": "request (9 tokens) exceeds the available context size (8 tokens)",
                           "type": "exceed_context_size_error"}}
        router = {"error": {"message": "This endpoint's maximum context length is 8 tokens.", "code": 400}}
        self.mock.script = [{"status": 400, "error_body": llama}, {"status": 400, "error_body": router},
                            {"status": 400}, {"status": 404}]
        relay = self.relay(billing="per-request", budget=1.0)
        self.assertEqual([self.post()[0] for _ in range(4)], [400, 400, 400, 404])
        self.assertEqual([(e["kind"], e["status"]) for e in relay.upstream_errors],
                         [("context-length", 400), ("context-length", 400), ("http", 400), ("http", 404)])
        self.assertEqual([(x["usd"], x["cost_source"]) for x in self.lines("end")], [(0.0, "rejected")] * 4)
        self.assertIsNone(relay.money.unknown)

    def test_the_agent_sees_only_a_generic_error(self):
        masked = {"error": {"message": "Incorrect API key provided: sk-...wxyz. maximum context length is 8 tokens"}}
        plain = {"error": {"message": "Incorrect API key provided: sk-...wxyz"}}
        self.mock.script = [{"status": 401, "error_body": masked}, {"status": 401, "error_body": plain}]
        relay = self.relay(key=KEY)
        replies = [self.post() for _ in range(2)]
        self.assertEqual([r[0] for r in replies], [401, 401])
        for _, body in replies:
            self.assertNotIn("wxyz", body.decode())
            self.assertNotIn("Incorrect", body.decode())
            self.assertIn("HTTP 401", body.decode())
        self.assertEqual([e["kind"] for e in relay.upstream_errors], ["context-length", "http"])
        with open(self.ledger, encoding="utf-8") as fh:
            text = fh.read() + json.dumps(relay.upstream_errors)
        self.assertNotIn("wxyz", text)
        self.assertNotIn("sk-", text)

    def test_upstream_text_in_a_200_reply_does_not_reach_the_agent(self):
        masked = "Incorrect API key provided: sk-...wxyz"
        bare = "Incorrect API key provided: 7f3a...wxyz"
        star = "Incorrect API key provided: abcd****wxyz"
        ctx = "Incorrect key sk-...wxyz; maximum context length is 8 tokens"
        err = lambda m: json.dumps({"error": {"message": m}})
        self.mock.script = [
            {"lines": ["error: " + err(masked)]},
            {"lines": ["error: " + err(bare)]},
            {"lines": ["data: " + err(star)]},
            {"error_usage": {"prompt_tokens": 1}, "error_message": ctx},
            {"plain_body": err(masked)},
            {"plain_body": err(bare)},
            {"plain_body": err(ctx)},
        ]
        relay = self.relay()
        replies = [self.post() for _ in range(7)]
        for status, body in replies:
            self.assertEqual(status, 502)
            self.assertIn("HTTP 502", body.decode())
            for word in ("wxyz", "Incorrect", "sk-", "7f3a", "abcd"):
                self.assertNotIn(word, body.decode())
        self.assertEqual([e["kind"] for e in relay.upstream_errors],
                         ["stream", "stream", "stream", "context-length", "stream", "stream", "context-length"])
        with open(self.ledger, encoding="utf-8") as fh:
            text = fh.read() + json.dumps(relay.upstream_errors)
        for word in ("wxyz", "sk-", "7f3a", "abcd"):
            self.assertNotIn(word, text)

    def test_the_ledger_scrub_keeps_names_and_codes_and_drops_masked_keys(self):
        keep = ("ConnectionResetError SSLCertVerificationError CERTIFICATE_VERIFY_FAILED invalid_request_error "
                "exceed_context_size_error context_length_exceeded tokens_per_minute_limit_reached "
                "token_limit_exceeded key_not_found_error")
        self.assertEqual(RL.scrub_text(keep), keep)
        stars, dots = "*" * 4, "." * 3
        for parts in (("sk", "-", dots, "wxyz"), ("sk", "-proj-abcdefgh", stars), ("abcd", stars, "wxyz"),
                      ("abcd", dots, "wxyz"), ("abcd", "…", "wxyz"), ("sk", "_li", "ve_", "abcdefghij"),
                      ("token", "_abcd", stars), ("key", "-abcd", dots, "wxyz")):
            key = "".join(parts)
            self.assertEqual(RL.scrub_text("bad key %s here" % key), "bad key [token] here", key)

    def test_the_scrub_is_fast_on_long_text(self):
        import time
        for text in ("é" * 1000000, "aé-" * 300000, "x" * 1000000, "x-" * 500000, "*a" * 500000):
            start = time.monotonic()
            RL.scrub_text(text)
            self.assertLess(time.monotonic() - start, 0.5)

    def test_a_long_error_body_is_searched_before_it_is_cut(self):
        long = {"error": {"message": "x " * 300 + " maximum context length is 8 tokens " + "y " * 300}}
        echo = {"error": {"message": "x " * 235 + KEY + "y " * 300 + KEY}}
        self.mock.script = [{"status": 400, "error_body": long}, {"status": 400, "error_body": echo}]
        relay = self.relay(key=KEY)
        replies = [self.post()[1] for _ in range(2)]
        self.assertEqual([e["kind"] for e in relay.upstream_errors], ["context-length", "http"])
        self.assertEqual([len(e["message"]) for e in relay.upstream_errors], [500, 500])
        with mock.patch.object(RL, "ERROR_SEARCH", 520):       # the cut falls inside the echoed key
            self.mock.script = [{"status": 400, "error_body": echo}]
            replies.append(self.post()[1])
        with open(self.ledger, encoding="utf-8") as fh:
            text = fh.read() + json.dumps(relay.upstream_errors) + b"".join(replies).decode()
        self.assertNotIn("fake/", text)
        self.assertNotIn("fake\\", text)

    def test_errors_in_and_instead_of_the_stream(self):
        self.mock.script = [{"error_usage": {"prompt_tokens": 1}}, {"drop": True, "content": "partial"},
                            {"reset": True}]
        relay = self.relay()
        for status in (502, 200, 502):
            got, data = self.cut_off(relay)
            self.assertEqual(got, status)
            self.assertNotIn(b"[DONE]", data)
        self.assertEqual([e["kind"] for e in relay.upstream_errors], ["stream", "connection", "connection"])
        self.assertEqual([x["error"]["kind"] for x in self.lines("end")], ["stream", "connection", "connection"])

    def test_an_endpoint_that_refuses_the_connection(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        relay = self.relay(url="http://127.0.0.1:%d/v1" % port, billing="per-request", budget=1.0)
        self.assertEqual(self.post()[0], 502)
        self.assertEqual(relay.upstream_errors[0]["kind"], "connection")
        end = self.lines("end")[0]
        self.assertEqual((end["sent"], end["usd"], end["cost_source"]), (False, 0.0, "not-sent"))


class RetryTests(RelayBase):
    def test_a_429_then_a_reply_is_one_request_with_its_retry_in_the_end_line(self):
        self.mock.script = [{"status": 429}, {"content": "hi", "cost": 0.25}]
        relay = self.relay(billing="per-request", budget=1.0)
        status, data = self.post()
        self.assertEqual((status, joined(events(data))), (200, "hi"))
        self.assertEqual((len(self.mock.requests), relay.requests, relay.upstream_errors), (2, 1, []))
        self.assertEqual(self.mock.requests[0], self.mock.requests[1])
        self.assertEqual([x["event"] for x in self.lines()], ["start", "end"])
        end, = self.lines("end")
        self.assertEqual((end["n"], end["upstream_status"], end["retries"], end["usd"], end["error"]),
                         (1, 200, [{"status": 429, "wait_s": 0.0}], 0.25, None))
        self.assertEqual(relay.retries, [{"n": 1, "status": 429, "wait_s": 0.0}])

    def test_after_three_retries_the_failure_stands(self):
        self.mock.script = [{"status": 429}] * 4
        relay = self.relay(billing="per-request", budget=1.0)
        with mock.patch.object(C, "RETRY_WAITS", (5.0, 20.0, 60.0)), fake_waits() as waits:
            self.assertEqual(self.post()[0], 429)
        self.assertEqual((len(self.mock.requests), waits), (4, [5.0, 20.0, 60.0]))
        end, = self.lines("end")
        self.assertEqual([r["wait_s"] for r in end["retries"]], [5.0, 20.0, 60.0])
        self.assertEqual((end["usd"], end["cost_source"]), (0.0, "rejected"))
        self.assertEqual([(e["kind"], e["status"]) for e in relay.upstream_errors], [("http", 429)])
        self.assertTrue(85 <= relay.retry_wait_s() < 95, relay.retry_wait_s())

    def test_a_retry_after_lengthens_the_wait(self):
        self.mock.script = [{"status": 503, "headers": {"Retry-After": "30"}}, {"content": "ok"}]
        self.relay()
        with fake_waits() as waits:
            self.assertEqual(self.post()[0], 200)
        self.assertEqual(waits, [30])

    def test_other_failures_are_not_retried(self):
        self.mock.script = [{"status": 403}, {"reset": True}, {"error_usage": {"prompt_tokens": 1}}]
        relay = self.relay()
        self.assertEqual([self.post()[0] for _ in range(3)], [403, 502, 502])
        self.assertEqual((len(self.mock.requests), relay.retries), (3, []))
        self.assertEqual([x["retries"] for x in self.lines("end")], [[], [], []])
        self.assertEqual(relay.retry_wait_s(), 0.0)

    def test_the_budget_is_for_all_the_requests_of_a_run(self):
        self.mock.script = [{"status": 500}, {"content": "a"}, {"status": 500}]
        relay = self.relay()
        with mock.patch.object(C, "RETRY_WAITS", (700.0, 700.0, 700.0)), fake_waits() as waits:
            self.assertEqual([self.post()[0] for _ in range(2)], [200, 500])
        self.assertEqual((waits, len(self.mock.requests), len(relay.retries)), ([700.0], 3, 1))

    def test_no_retry_once_the_cap_is_reached(self):
        self.mock.script = [{"status": 429}]
        money = R.Money(argparse.Namespace(billing="free", budget_usd=None))
        relay = self.relay(money=money)
        with mock.patch.object(money, "may_send", side_effect=[True, False]):
            self.assertEqual(self.post()[0], 429)
        self.assertEqual((len(self.mock.requests), relay.retries), (1, []))

    def waiting(self, stop):
        """A wait of a minute, ended by `stop`: at once, and nothing more is sent."""
        self.mock.script = [{"status": 429}]
        relay = self.relay(billing="per-request", budget=1.0)
        with mock.patch.object(C, "RETRY_WAITS", (60.0, 60.0, 60.0)):
            conn = self.send()
            until(lambda: relay._retry_since is not None, "the wait")
            t0 = time.monotonic()
            stop(relay, conn)
            until(lambda: self.lines("end"), "the end line")
        self.assertLess(time.monotonic() - t0, 3)
        end, = self.lines("end")
        self.assertEqual((end["cancelled"], end["retries"], end["upstream_status"], end["usd"]), (True, [], 429, 0.0))
        self.assertEqual((len(self.mock.requests), relay.retries), (1, []))
        self.assertIsNone(relay.money.unknown)
        self.assertLess(relay.retry_wait_s(), 5)

    def test_abort_ends_a_wait(self):
        self.waiting(lambda relay, conn: relay.abort())

    def test_a_client_that_goes_away_ends_a_wait(self):
        self.waiting(lambda relay, conn: conn.sock.shutdown(socket.SHUT_RDWR))


class CancelTests(RelayBase):
    def cancelled(self, step, stop):
        """A request the endpoint never finishes, ended by `stop`; the relay must finish its ledger line quickly."""
        self.mock.script = [step]
        relay = self.relay(billing="per-request", budget=1.0)
        conn = self.send()
        until(lambda: self.mock.requests)
        t0 = time.monotonic()
        stop(relay, conn)
        until(lambda: self.lines("end"), "the end line")
        self.assertLess(time.monotonic() - t0, 3)
        end = self.lines("end")[0]
        self.assertEqual((end["cancelled"], end["error"], end["cost_source"]), (True, None, "unknown"))
        self.assertEqual(relay.upstream_errors, [])
        self.assertEqual(relay.money.unknown, self.ledger)
        return relay

    def test_abort_cancels_the_stream(self):
        def stop(relay, conn):
            conn.getresponse().readline()
            relay.abort()
            self.assertEqual(len(self.lines("end")), 1)            # already written when abort returns

        relay = self.cancelled({"endless": True, "id": "r1"}, stop)
        size = os.path.getsize(self.ledger)
        with self.assertRaises((OSError, http.client.HTTPException)):
            self.post()
        self.assertEqual((os.path.getsize(self.ledger), len(self.mock.requests)), (size, 1))
        self.assertEqual(self.lines("id")[0]["response_id"], "r1")
        self.assertEqual(relay.refusals, [])

    def test_abort_while_the_endpoint_is_silent(self):
        self.cancelled({"stall": True}, lambda relay, conn: relay.abort())

    def test_a_client_that_goes_away_ends_the_request(self):
        def stop(relay, conn):
            conn.sock.shutdown(socket.SHUT_RDWR)

        self.cancelled({"stall": True}, stop)

    def test_a_queued_request_of_a_gone_client_is_not_sent(self):
        release = threading.Event()
        self.mock.script = [{"content": "a", "wait": release}]
        relay = self.relay()
        first, _ = self.background(self.post)
        until(lambda: self.mock.requests)
        gone = self.send()
        gone.close()
        release.set()
        first.join(20)
        self.assertEqual(self.post()[0], 200)
        self.assertEqual((len(self.mock.requests), relay.requests), (2, 2))


if __name__ == "__main__":
    unittest.main()
