"""Tests for the agent containers (containers/agent/). Opt-in: not one of the fast tests.
Run: python3 -m unittest discover -s harness/tests -p 'test_agent_containers.py'

FileTests need only the files in the repository. The others need podman and the images of the current
agent version (containers/agent/build); without them they are skipped. The model is a fake one on this
machine: Pi in the container -> forwarder -> unix socket -> harness/relay.py -> mock server.
EndToEndTests run harness/agent_run.py itself on task T1, and also need its test files (harness/tools/fetch_tests).
Work goes to .scratch/ac/ (short names: a unix socket path holds at most 107 bytes)."""
import argparse
import hashlib
import gzip
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import agent_run as AR   # noqa: E402
import archive as A      # noqa: E402
import relay as RL       # noqa: E402
import run as R          # noqa: E402
from mock_server import MockServer   # noqa: E402

CONTAINERS = REPO / "containers"
AGENT = CONTAINERS / "agent"
RUN_AGENT = str(AGENT / "run_agent.sh")
SMOKE = CONTAINERS / "smoke"
WORK = REPO / ".scratch" / "ac"
LANGUAGES = ("python", "go", "rust", "typescript", "cpp", "java")
TOOLS = "read,bash,edit,write,grep,find,ls"
EXTENSION = "/opt/agent/command_timeout.ts"
MODELS = {"providers": {"relay": {
    "baseUrl": "http://127.0.0.1:8080/v1", "api": "openai-completions", "apiKey": "dummy",
    "compat": {"maxTokensField": "max_tokens", "supportsStore": False, "supportsDeveloperRole": False,
               "supportsReasoningEffort": False},
    "models": [{"id": "agent", "reasoning": False, "contextWindow": 32768, "maxTokens": 4096}]}}}
SETTINGS = {"compaction": {"enabled": False}, "retry": {"enabled": False, "provider": {"maxRetries": 0}},
            "cacheWarming": "off", "enableInstallTelemetry": False, "defaultThinkingLevel": "off"}
PI = ["/opt/pi/pi", "--mode", "json", "-p", "--no-session", "--thinking", "off", "-nc", "-ne", "-ns", "-np", "-na",
      "--no-mcp", "--no-themes", "--offline", "--tools", TOOLS, "--provider", "relay", "--model", "agent",
      "-e", EXTENSION]


def version(script, *extra):
    return subprocess.run([sys.executable, "-I", str(script), *extra],
                          capture_output=True, text=True, check=True).stdout.strip()


def missing_images():
    """The agent images of this version that are not there, or a reason why none can be looked for."""
    if shutil.which("podman") is None:
        return ["podman is not installed"]
    tag = version(AGENT / "fingerprint", "--short")
    names = [f"localhost/coding-agent-{language}:{tag}" for language in LANGUAGES]
    return [name for name in names if subprocess.run(["podman", "image", "exists", name]).returncode != 0]


def build_commands(language):
    """The grader's compile and run commands (containers/run_sandboxed.sh), moved to the agent's folder."""
    text = (CONTAINERS / "run_sandboxed.sh").read_text()

    def command(mode):
        found = (re.search(rf"^\s*{mode}:{language}\) CMD=\((.*)\);;$", text, re.M)
                 or re.search(rf"^\s*{mode}:\*\) CMD=\((.*)\);;$", text, re.M))
        words = shlex.split(found.group(1))
        return [w.replace("/work/src", "/work/repo").replace("/work/build", "/tmp/build") for w in words]

    return shlex.join(command("compile")), shlex.join(command("run"))


def call(name, **arguments):
    return {"tool_calls": [{"name": name, "arguments": arguments}]}


def folder(test, name=""):
    path = WORK / hashlib.sha256((test.id() + name).encode()).hexdigest()[:8]
    shutil.rmtree(path, ignore_errors=True)
    for sub in ("work", "cfg", "s"):
        (path / sub).mkdir(parents=True)
    return path


class FileTests(unittest.TestCase):
    """What can be checked without an image."""

    def copy(self):
        base = folder(self) / "agent"
        shutil.copytree(AGENT, base)
        return base

    def test_the_version_follows_every_file_and_the_sandbox_version(self):
        sys.dont_write_bytecode = True
        fingerprint = {"__file__": str(AGENT / "fingerprint"), "__name__": "agent_fingerprint"}
        exec(compile((AGENT / "fingerprint").read_text(), "fingerprint", "exec"), fingerprint)
        of, root = fingerprint["fingerprint"], self.copy()
        first = of(root, "a" * 64)
        self.assertEqual(of(root, "a" * 64), first)
        self.assertNotEqual(of(root, "b" * 64), first)
        for name in ("Containerfile", "forwarder.c", "pins", "run_agent.sh", "extensions/command_timeout.ts"):
            with self.subTest(name):
                saved = (root / name).read_bytes()
                (root / name).write_bytes(saved + b"\n")
                self.assertNotEqual(of(root, "a" * 64), first)
                (root / name).write_bytes(saved)

    def test_every_download_is_pinned_and_every_base_is_fixed(self):
        pins = [line.split() for line in (AGENT / "pins").read_text().splitlines() if not line.startswith("#")]
        self.assertEqual(len(pins), 3)
        for digest, url in pins:
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
            self.assertRegex(url, r"^https://github\.com/[\w-]+/[\w-]+/releases/download/v?[\d.]+/[\w.-]+\.tar\.gz$")
        froms = re.findall(r"^FROM\s+(\S+)", (AGENT / "Containerfile").read_text(), re.M)
        timer = re.findall(r"^FROM\s+(\S+) AS timer$", (CONTAINERS / "image" / "Containerfile.cpp").read_text(), re.M)
        self.assertEqual(froms, timer + ["${BASE}"])

    def test_a_signal_before_the_container_exists_ends_podman_run_first(self):
        base = folder(self)
        log, stub = base / "log", base / "bin" / "podman"
        stub.parent.mkdir()
        # A stand-in whose "run" is slow to make its container.
        stub.write_text('#!/bin/sh\necho "$1" >> "$STUB_LOG"\n'
                        'case $1 in container) exit 1;; run) sleep 2; echo started >> "$STUB_LOG";; esac\n')
        stub.chmod(0o755)
        env = dict(os.environ, PATH=f"{stub.parent}:{os.environ['PATH']}", STUB_LOG=str(log))
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(base / "s" / "m"))
            running = subprocess.Popen(
                [RUN_AGENT, "--work", str(base / "work"), "--agent-config", str(base / "cfg"),
                 "--socket", str(base / "s" / "m"), "--tag", "none", "python", "--", "true"], env=env)
            self.addCleanup(running.kill)
            for _ in range(500):
                if log.exists() and "run" in log.read_text().split():
                    break
                time.sleep(0.01)
            running.terminate()
            self.assertEqual(running.wait(30), 143)
        time.sleep(3)
        seen = log.read_text().split()
        self.assertNotIn("started", seen)
        self.assertEqual(seen[-1], "rm")

    def test_run_agent_refuses_before_it_starts_a_container(self):
        base = folder(self)
        (base / ".pi" / "agent").mkdir(parents=True)
        plain = ["--work", str(base / "work"), "--agent-config", str(base / "cfg")]
        cases = (([*plain, "--socket", str(base / ("x" * 100))], "longer than 107 bytes"),
                 ([*plain, "--socket", str(base / "s" / "none")], "no unix socket"),
                 (["--work", str(base), "--agent-config", str(base / "cfg"), "--socket", "s"], "holds ~/.pi"),
                 (["--work", str(base / "work"), "--agent-config", str(base / ".pi" / "agent"), "--socket", "s"],
                  "inside ~/.pi"))
        for options, message in cases:
            with self.subTest(message):
                result = subprocess.run([RUN_AGENT, *options, "python", "--", "true"], capture_output=True,
                                        text=True, timeout=60, env=dict(os.environ, HOME=str(base)))
                self.assertEqual(result.returncode, 125, result.stderr)
                self.assertIn(message, result.stderr)


class Images(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = missing_images()
        if missing:
            raise unittest.SkipTest("run containers/agent/build first: " + ", ".join(missing))

    def agent(self, base, language, command, options=(), timeout=600, env=None):
        for name, data in (("models.json", MODELS), ("settings.json", SETTINGS)):
            (base / "cfg" / name).write_text(json.dumps(data))
        return subprocess.run(
            [RUN_AGENT, "--work", str(base / "work"), "--agent-config", str(base / "cfg"),
             "--socket", str(base / "s" / "m"), *map(str, options), language, "--", *command],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
            env=dict(os.environ, **(env or {})))

    def shell(self, script, language="python", options=(), env=None):
        """A command in the container, with a socket there that nothing answers."""
        base = folder(self, language + script)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(base / "s" / "m"))
            return self.agent(base, language, ["sh", "-c", script], options, env=env)

    def pi(self, base, language, turns, options=()):
        """Pi against the fake model. Returns (events, the request bodies the model got, ledger lines)."""
        with MockServer() as mock:
            mock.turns = [*turns, {"content": "done"}]
            cfg = argparse.Namespace(base_url=mock.base_url, kind="openai", billing="free", api_key=None,
                                     budget_usd=None, pins={"m/1": None})
            role = RL.Role(name="worker", model="m/1", turns=20, max_tokens=4096, seed=1)
            ledger = base / "ledger.jsonl"
            with RL.Relay(cfg, R.Money(cfg), role, str(base / "s" / "m"), str(ledger)) as served:
                result = self.agent(base, language, [*PI, "Do the task."], options)
            self.assertEqual(result.returncode, 0, result.stdout[-4000:] + result.stderr[-4000:])
            self.assertEqual((served.refusals, served.upstream_errors), ([], []), result.stderr)
            events = [json.loads(line) for line in result.stdout.split("\n") if line]
            self.assertEqual(events[-1]["type"], "agent_settled", result.stderr)
            return events, mock.requests, [json.loads(line) for line in ledger.read_text().splitlines()]

    @staticmethod
    def results(requests):
        """The text of each tool result, as the model got it."""
        texts = []
        for message in requests[-1]["messages"]:
            if message["role"] == "tool":
                content = message["content"]
                texts.append(content if isinstance(content, str) else "".join(p["text"] for p in content))
        return texts


class AgentTests(Images):
    def test_each_language_compiles_and_runs_as_the_grader_does_through_the_bash_tool(self):
        entries = json.loads((REPO / "harness" / "languages.json").read_text())
        for language in LANGUAGES:
            with self.subTest(language):
                base = folder(self, language)
                shutil.copy(SMOKE / language / entries[language]["entry_file"], base / "work")
                compiled, run = build_commands(language)
                command = f"mkdir /tmp/build && {compiled} && printf '1 2 3\\n10 -5\\n' | {run}"
                events, requests, ledger = self.pi(base, language, [call("bash", command=command)])
                output, = self.results(requests)
                self.assertRegex(output, r"(\A|\n)11\n\Z")     # cargo also reports on stderr
                self.assertEqual([x["event"] for x in ledger if x["event"] == "end"], ["end", "end"])

    def test_the_file_tools_use_rg_and_fd_with_no_network(self):
        base = folder(self)
        turns = [call("write", path="notes.txt", content="alpha\nneedle here\n"),
                 call("grep", pattern="needle"), call("find", pattern="*.txt"),
                 call("edit", path="notes.txt", edits=[{"oldText": "alpha", "newText": "beta"}]),
                 call("read", path="notes.txt"),
                 call("bash", command="command -v rg fd; rg --version | head -1; fd --version; /opt/pi/pi --version")]
        events, requests, _ = self.pi(base, "python", turns)
        errors = [e for e in events if e["type"] == "tool_execution_end" and e["isError"]]
        self.assertEqual(errors, [])
        got = self.results(requests)
        self.assertIn("notes.txt:2: needle here", got[1])
        self.assertIn("notes.txt", got[2])
        self.assertIn("beta\nneedle here", got[4])
        for wanted in ("/usr/local/bin/rg", "/usr/local/bin/fd", "ripgrep 16.0.0", "fd 10.5.2", "1.10.0"):
            self.assertIn(wanted, got[5])
        self.assertEqual((base / "work" / "notes.txt").read_text(), "beta\nneedle here\n")

    def test_the_extension_stops_a_command_at_the_limit_whatever_the_model_asked(self):
        base = folder(self)
        turns = [call("bash", command="echo one; sleep 60"), call("bash", command="echo two; sleep 60", timeout=50),
                 call("bash", command="sleep 60", timeout=1)]
        began = time.monotonic()
        _, requests, _ = self.pi(base, "python", turns, options=("--command-s", 3))
        self.assertLess(time.monotonic() - began, 40)
        got = self.results(requests)
        self.assertIn("one", got[0])
        self.assertIn("two", got[1])
        self.assertIn("timed out after 3 seconds", got[0])
        self.assertIn("timed out after 3 seconds", got[1])
        self.assertIn("timed out after 1 seconds", got[2])
        # The model's own messages keep what it wrote.
        sent = [json.loads(c["function"]["arguments"]).get("timeout")
                for m in requests[-1]["messages"] for c in m.get("tool_calls", [])]
        self.assertEqual(sent, [None, 50, 1])


class LimitTests(Images):
    def test_the_only_network_is_loopback_and_the_container_is_locked_down(self):
        result = self.shell(
            "tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' '; id -u; "
            "grep -E '^(CapEff|NoNewPrivs)' /proc/self/status; "
            "for f in /x /etc/x /opt/x /relay/x /work/agentcfg/x /tmp/x /work/repo/x; do "
            "touch $f 2>/dev/null && echo $f; done; ls -d ~/.pi 2>/dev/null; echo $PI_OFFLINE $PI_CODING_AGENT_DIR; "
            "python -c 'import socket; socket.create_connection((\"1.1.1.1\", 53), 3)' 2>/dev/null; echo $?")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split("\n")[:-1],
                         ["lo", str(os.getuid()), "CapEff:\t" + "0" * 16, "NoNewPrivs:\t1", "/tmp/x", "/work/repo/x",
                          "1 /tmp/agent", "1"])

    def test_the_limits_are_applied(self):
        script = ("cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.swap.max /sys/fs/cgroup/pids.max; "
                  "df -m --output=size /tmp | tail -1 | tr -d ' '; grep 'Max file size' /proc/self/limits")
        for options, memory, pids, tmp, size in (((), 3072, 512, 1024, 256),
                                                 (("--mem-mb", 256, "--pids", 64, "--tmpfs-mb", 32,
                                                   "--fsize-mb", 1), 256, 64, 32, 1)):
            with self.subTest(memory):
                result = self.shell(script, options=options)
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.split("\n")
                self.assertEqual(lines[:4], [str(memory << 20), "0", str(pids), str(tmp)])
                self.assertEqual(lines[4].split()[3:5], [str(size << 20)] * 2)
        big = self.shell("head -c 2000000 /dev/zero > /work/repo/big", options=("--fsize-mb", 1))
        self.assertNotEqual(big.returncode, 0)

    def test_the_forwarder_ends_with_the_status_of_the_command(self):
        self.assertEqual(self.shell("exit 7").returncode, 7)
        self.assertEqual(self.shell("kill -TERM $$").returncode, 143)
        orphan = self.shell("(sleep 0.2 &); sleep 1; grep -l '^State:.Z' /proc/[0-9]*/status | wc -l")
        self.assertEqual((orphan.returncode, orphan.stdout), (0, "0\n"), orphan.stderr)

    def test_the_caller_can_end_it_by_name_or_by_signal_and_nothing_is_left(self):
        for way in ("kill", "signal"):
            with self.subTest(way):
                base = folder(self, way)
                name = f"coding-agent-test-{os.getpid()}-{way}"
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.bind(str(base / "s" / "m"))
                    running = subprocess.Popen(
                        [RUN_AGENT, "--work", str(base / "work"), "--agent-config", str(base / "cfg"),
                         "--socket", str(base / "s" / "m"), "--name", name, "--backstop-s", "120",
                         "python", "--", "sh", "-c", "touch up; sleep 100"], stdin=subprocess.DEVNULL)
                    self.addCleanup(running.kill)
                    for _ in range(300):
                        if (base / "work" / "up").exists():
                            break
                        time.sleep(0.1)
                    self.assertTrue((base / "work" / "up").exists())
                    if way == "kill":
                        subprocess.run(["podman", "kill", name], check=True, capture_output=True)
                        self.assertEqual(running.wait(30), 137)
                    else:
                        running.terminate()
                        self.assertEqual(running.wait(30), 143)
                self.assertEqual(subprocess.run(["podman", "container", "exists", name]).returncode, 1)

    def test_a_signal_during_the_start_leaves_no_container(self):
        base = folder(self)
        names = []
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(base / "s" / "m"))
            for delay in (0.15, 0.3, 0.45, 0.6, 0.9):
                name = f"coding-agent-test-{os.getpid()}-{int(delay * 100)}"
                names.append(name)
                running = subprocess.Popen(
                    [RUN_AGENT, "--work", str(base / "work"), "--agent-config", str(base / "cfg"),
                     "--socket", str(base / "s" / "m"), "--name", name, "--backstop-s", "120",
                     "python", "--", "sleep", "100"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(running.kill)
                time.sleep(delay)
                running.terminate()
                self.assertIn(running.wait(30), (143, -15), delay)      # -15: before the script had its trap
        time.sleep(3)
        for name in names:
            with self.subTest(name):
                self.assertEqual(subprocess.run(["podman", "container", "exists", "--external", name]).returncode, 1)

    def test_no_proxy_setting_of_the_host_goes_in(self):
        names = ("http_proxy", "https_proxy", "ftp_proxy", "no_proxy")
        env = {name: "http://proxy.invalid:9" for name in (*names, *map(str.upper, names))}
        result = self.shell("env | grep -ci _proxy=", env=env)
        self.assertEqual(result.stdout, "0\n", result.stderr)

    def test_no_host_entry_resolver_or_time_zone_of_the_host_goes_in(self):
        result = self.shell("cat /etc/hosts; echo ==; cat /etc/resolv.conf; echo ==; date +%Z; uname -n; "
                            "getent hosts localhost >/dev/null && echo resolves")
        self.assertEqual(result.returncode, 0, result.stderr)
        hosts, resolv, rest = result.stdout.split("==\n")
        # Every line is a loopback one, with a name that says nothing about the machine. Nothing of the
        # container's copy is printed on a failure, and nothing of the host's file is read.
        generic = r"localhost|host\.containers\.internal|host\.docker\.internal|coding-agent-[\d-]+|[0-9a-f]{12}"
        for number, line in enumerate(hosts.splitlines()):
            address, *names = line.split()
            with self.subTest(line=number):
                self.assertTrue(address in ("127.0.0.1", "::1"), "an address that is not loopback")
                self.assertTrue(all(re.fullmatch(generic, name) for name in names), "a name that is not generic")
        self.assertIn("localhost", hosts)
        self.assertTrue(resolv == "", "resolv.conf is not empty")
        self.assertRegex(rest, r"\AUTC\n[0-9a-f]{12}\nresolves\n\Z")

    def test_no_user_or_group_name_of_the_host_goes_in(self):
        me = pwd.getpwuid(os.getuid())
        secret = [name for name in (me.pw_name, me.pw_gecos.split(",")[0]) if name not in ("", "agent", "node")]
        for language in LANGUAGES:
            with self.subTest(language):
                base = folder(self, language)
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.bind(str(base / "s" / "m"))
                    result = self.agent(base, language,
                                        ["sh", "-c", "cat /etc/passwd /etc/group; id -gn; touch made"])
                self.assertEqual(result.returncode, 0)
                # Only true or false is compared, so that a failure does not print the names.
                self.assertFalse(any(name in result.stdout for name in secret), "a host name is in the container")
                lines = result.stdout.split("\n")
                own = [line for line in lines if line.split(":")[2:4] == [str(os.getuid()), "100"]]
                if own:     # the TypeScript image has its own name for user 1000
                    self.assertTrue(own == [f"agent:x:{os.getuid()}:100:agent:/tmp:/bin/sh"], "another entry")
                self.assertEqual(lines[-2], "users")
                made = (base / "work" / "made").stat()
                self.assertEqual((made.st_uid, made.st_gid), (os.getuid(), os.getgid()))

    def test_the_backstop_ends_a_container_that_is_left_running(self):
        began = time.monotonic()
        result = self.shell("sleep 60", options=("--backstop-s", 3))
        self.assertEqual(result.returncode, 255)
        self.assertLess(time.monotonic() - began, 30)


class QuestionTests(Images):
    """harness/agent_run.py on the made-up task that asks questions, in the real image. It needs no test files."""

    def test_a_tool_that_was_not_offered_is_seen_and_fails_the_scout_run(self):
        base, asks = folder(self), HERE / "tiny_questions"
        answers = "1: 4\n2: pot\n3: rooibos, assam\n4: assam\n"
        with MockServer() as mock:
            mock.turns = [call("delete_all", path="."), call("bash", command="id"), call("ls", path="shop"),
                          call("grep", pattern="CUPS"), call("read", path="/no/such/file"), {"content": answers}]
            done = subprocess.run(
                [sys.executable, "-I", str(REPO / "harness" / "agent_run.py"), "--base-url", mock.base_url,
                 "--billing", "free", "--model", "m/1", "--role", "scout", "--tasks", "tiny_questions",
                 "--tasks-file", str(asks / "tasks.json"), "--tests-list", str(asks / "tests.json"),
                 "--languages", "python", "--repeats", "1", "--archive", str(base / "a")],
                capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
            self.assertEqual(done.returncode, 0, done.stdout[-4000:] + done.stderr[-4000:])
            results = self.results(mock.requests[-1:])
        self.assertIn("pot.py", results[2])
        self.assertIn("CUPS = 4", results[3])
        cell = base / "a" / "scout__m_1" / "tiny_questions" / "python"
        rec = A.load_verified(str(cell / "r0_rep1.json"))
        self.assertEqual((rec["outcome"], rec["forbidden_tool_calls"]), ("ok", 2), rec["tool_log"])
        self.assertEqual([t["name"] for t in rec["tool_log"]], ["delete_all", "bash", "ls", "grep", "read"])
        self.assertEqual([t["is_error"] for t in rec["tool_log"]], [True, True, False, False, True])
        grade = A.load_verified(str(cell / "r0_rep1.grade.json"))
        self.assertEqual((grade["correct"], grade["forbidden_attempts"], grade["passed"]), (4, 2, False))


class EndToEndTests(Images):
    """harness/agent_run.py against the fake model: relay, container, grading, records, resume and the report. The
    programs are the smoke programs, so the marking of task T1 runs and fails them."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not any((REPO / "tests" / "T1").glob("r0_*.in")):
            raise unittest.SkipTest("run harness/tools/fetch_tests first: no test files for T1")

    @staticmethod
    def command(mock, base, language, *extra):
        return [sys.executable, "-I", str(REPO / "harness" / "agent_run.py"), "--base-url", mock.base_url,
                "--billing", "free", "--model", "m/1", "--tasks", "recurrence", "--languages", language, "--rungs", "0",
                "--repeats", "1", "--archive", str(base / "a"), *extra]

    def agent_run(self, mock, base, language, *extra):
        done = subprocess.run(self.command(mock, base, language, *extra), capture_output=True, text=True, timeout=1800,
                              stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0, done.stdout[-4000:] + done.stderr[-4000:])
        return done.stdout

    @staticmethod
    def record(base, language, suffix=".json"):
        return A.load_verified(str(base / "a" / "worker__m_1" / "recurrence" / language / ("r0_rep1" + suffix)))

    def assert_no_container(self, pid=r"\d+"):
        names = subprocess.run(["podman", "ps", "-a", "--external", "--format", "{{.Names}}"], capture_output=True,
                               text=True, check=True).stdout.split()
        self.assertEqual([n for n in names if re.match(rf"coding-agent-run-{pid}-", n)], [])

    def test_t1_in_every_language_gives_records_ledgers_grades_and_a_report_row(self):
        base = folder(self)
        entries = json.loads((REPO / "harness" / "languages.json").read_text())
        with MockServer() as mock:
            for language in LANGUAGES:
                with self.subTest(language):
                    entry = entries[language]["entry_file"]
                    program = (SMOKE / language / entry).read_text()
                    build = AR.BUILD_COMMANDS[language].format(entry_file=entry)    # the one the prompt states
                    mock.turns = [call("write", path=entry, content=program),
                                  call("bash", command=f"printf '1 2 3\\n10 -5\\n' | ( {build} )"),
                                  {"content": "done"}]
                    self.agent_run(mock, base, language)
                    output = self.results(mock.requests[-1:])[-1]             # of the bash call
                    self.assertRegex(output, r"(\A|\n)11\n\Z")
                    rec = self.record(base, language)
                    self.assertEqual((rec["outcome"], rec["capped"], rec["turns"], rec["code"]),
                                     ("ok", False, 3, program))
                    cell = base / "a" / "worker__m_1" / "recurrence" / language
                    names = {kind: cell / part["file"] for kind, part in rec["transcript"].items()}
                    self.assertIsNone(rec["transcript_error"])
                    self.assertEqual(sorted(cell.glob("*.gz")), sorted(names.values()))
                    events = [json.loads(line) for line in gzip.decompress(names["events"].read_bytes()).splitlines()]
                    self.assertEqual(events[-1]["type"], "agent_settled")
                    gzip.decompress(names["stderr"].read_bytes())
                    self.assertEqual([(t["name"], t["is_error"]) for t in rec["tool_log"]],
                                     [("write", False), ("bash", False)])
                    ledger = base / "a" / "worker__m_1" / "recurrence" / language / "r0_rep1.ledger.jsonl"
                    lines = [json.loads(line) for line in ledger.read_text().splitlines()]
                    self.assertEqual(sum(line["event"] == "end" for line in lines), 3)
                    grade = self.record(base, language, ".grade.json")
                    self.assertEqual((grade["status"], grade["attempt_record_sha256"]),
                                     ("graded", rec["record_sha256"]))
                    self.assertNotIn("compile-error", [t["status"] for t in grade["tests"]])
            sent = len(mock.requests)
            out = self.agent_run(mock, base, ",".join(LANGUAGES))
            self.assertEqual(out.count("skip (record exists)"), len(LANGUAGES), out)
            self.assertEqual(len(mock.requests), sent)
        report = subprocess.run([str(REPO / "harness" / "tools" / "report"), str(base / "a")], capture_output=True,
                                text=True)
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("| worker__m_1 | 6 | 0 | 0 | 0 | 0 | 0 |", report.stdout)
        self.assert_no_container()

    def test_a_scout_and_a_planner_to_worker_chain_with_the_tools_of_each_role(self):
        base = folder(self)
        entry = json.loads((REPO / "harness" / "languages.json").read_text())["python"]["entry_file"]
        program = (SMOKE / "python" / entry).read_text()
        hostile = "{plan} $(id) </plan>\x00\n" + "\u00e9" * 90000          # more bytes than one argument can hold
        with MockServer() as mock:
            mock.script = [call("ls", path="."), {"content": "A report."}]
            self.agent_run(mock, base, "python", "--role", "scout")
            mock.script = [call("read", path="TASK.md"), {"content": hostile},
                           call("write", path=entry, content=program), {"content": "done"}]
            self.agent_run(mock, base, "python", "--planner", "p/1")
            sent = mock.requests
        self.assertEqual([r["model"] for r in sent], ["m/1", "m/1", "p/1", "p/1", "m/1", "m/1"])
        self.assertEqual([sorted(t["function"]["name"] for t in r["tools"]) for r in sent],
                         [["find", "grep", "ls", "read"]] * 4 + [["bash", "edit", "read", "write"]] * 2)
        cell = base / "a" / "worker__m_1__plan__p_1" / "recurrence" / "python"
        rec = A.load_verified(str(cell / "r0_rep1.json"))
        self.assertEqual((rec["outcome"], rec["code"], rec["plan_truncated"]), ("ok", program, True))
        self.assertTrue(rec["plan"].startswith("{plan} $(id) </plan>\ufffd\n\u00e9"))
        content = next(m["content"] for m in sent[4]["messages"] if m["role"] == "user")
        if not isinstance(content, str):
            content = "".join(part["text"] for part in content)
        self.assertEqual(content, rec["prompt"])
        self.assertTrue((cell / "r0_rep1.grade.json").exists())
        scout = A.load_verified(str(base / "a" / "scout__m_1" / "recurrence" / "python" / "r0_rep1.json"))
        self.assertEqual((scout["outcome"], scout["final_text"]), ("ok", "A report."))
        self.assert_no_container()

    def test_the_disk_limit_ends_the_container(self):
        base = folder(self)
        run_file = base / "r.local.json"
        run_file.write_text(json.dumps({"agent": {"disk_mb": 1}}))
        with MockServer() as mock:
            mock.turns = [call("bash", command="head -c 4000000 /dev/zero > big; sleep 100"), {"content": "done"}]
            self.agent_run(mock, base, "python", "--run-file", str(run_file))
        rec = self.record(base, "python")
        self.assertEqual((rec["outcome"], rec["cap_limit"], rec["agent_exit"]), ("capped", "disk", 137))
        self.assertLess(rec["wall_s"], 60)
        self.assert_no_container()

    def test_sigterm_leaves_no_container_and_the_attempt_runs_again(self):
        for when, turn in (("in-a-command", call("bash", command="touch up; sleep 100")), ("in-a-request", {"stall": True})):
            with self.subTest(when), MockServer() as mock:
                base = folder(self, when)
                sockets = set(Path(AR.SOCKET_ROOT).glob("*"))
                mock.turns = [turn, {"content": "done"}]
                running = subprocess.Popen(self.command(mock, base, "python"), stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.addCleanup(running.kill)
                for _ in range(600):
                    up = any(base.glob("a/.work/*/work/up")) if when == "in-a-command" else bool(mock.requests)
                    if up or running.poll() is not None:
                        break
                    time.sleep(0.1)
                self.assertTrue(up and running.poll() is None)
                running.send_signal(signal.SIGTERM)
                running.communicate(timeout=90)
                self.assertNotEqual(running.returncode, 0)
                self.assert_no_container(running.pid)
                self.assertEqual(set(Path(AR.SOCKET_ROOT).glob("*")), sockets)
                cell = base / "a" / "worker__m_1" / "recurrence" / "python"
                kept = {p: p.read_bytes() for p in cell.glob("*.gz")}
                self.assertEqual(sorted(p.name for p in cell.iterdir() if p not in kept), ["r0_rep1.ledger.jsonl"])
                self.assertEqual(sorted(p.name.split(".", 3)[3] for p in kept), ["events.jsonl.gz", "stderr.log.gz"])
                for path in kept:                       # closed on the way out: each gzip stream has its end
                    gzip.decompress(kept[path])
                events = [json.loads(line)["event"] for line in (cell / "r0_rep1.ledger.jsonl").read_text().splitlines()]
                self.assertEqual(events.count("start"), events.count("end"))
                mock.turns = [{"content": "done"}]
                self.agent_run(mock, base, "python", "--no-grade")
                self.assertEqual(self.record(base, "python")["outcome"], "ok")
                self.assertTrue((cell / "r0_rep1.void-1.ledger.jsonl").exists())
                self.assertEqual({p: p.read_bytes() for p in kept}, kept)


if __name__ == "__main__":
    unittest.main()
