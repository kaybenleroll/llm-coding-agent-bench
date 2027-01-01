#!/usr/bin/env python3
"""Agent run loop: the Pi coding agent writes each program in a locked-down container (containers/agent/).

    python3 -I harness/agent_run.py --run-file run.local.json [--model NAME] [--rerun-void] [--dry-run]
    python3 -I harness/agent_run.py --base-url http://HOST:PORT/v1 --billing free --model NAME \
        --tasks recurrence --languages python --rungs 0 --repeats 1
    python3 -I harness/agent_run.py --run-file run.local.json --stop-at 2027-01-31T18:00:00Z
    python3 -I harness/agent_run.py --run-file run.local.json --role planner|scout
    python3 -I harness/agent_run.py --run-file run.local.json --planner NAME

A run is one role: the worker (the default) writes the program, which is marked; the planner writes a plan and the
scout a report, both as text, and neither is marked. A task that asks questions is run by the scout only, and its last
reply is marked (README.md, "Code questions"). With --planner a worker is given the plan of that model: the
planner's record of the same task, language, level and repeat, which is made first if it is missing.

Endpoint, models, keys and run size are those of run.py; the "agent" object of the run file holds the limits. One
attempt at a time. The agent has no network: its requests go through harness/relay.py, which holds the key, the
request cap and the budget, and writes a ledger beside each record (<record>.ledger.jsonl). Its socket is in a new folder
under .scratch/ar in the repository, or under --socket-dir.

--stop-at TIME (UTC), as in run.py, starts no planner, worker or scout run from that time on. A started one is finished.

Records go to results-agent/<role>__<model>/<task>/<language>/r<rung>_rep<repeat>.json, and those of a worker with
a plan to worker__<model>__plan__<planner model>/. An existing record is
skipped. A run whose outcome is endpoint-error is void: --rerun-void renames its record and ledger to .void-<n> and
runs it again. The cost already spent is the sum over every ledger under the archive, void ones included.

Exit codes: 0 done, 2 usage, configuration, corrupt record or settings mismatch, 3 gate command failed, an agent
container is still running (or podman cannot say), Pi did not start (no event and no request) or a transcript could not
be opened (no record written for that attempt; transcript files, possibly header-only, may remain beside it), 5 too many
consecutive endpoint errors, 6 a request held back at the cost cap or a cost unknown, 7 a transcript write failed
part-way (the record is kept and says so; the batch stops), 8 a run not started because of --stop-at (a 5 or 6 is
given instead), and 129, 130 or 143 (128 + the signal) when stopped by SIGHUP, SIGINT or SIGTERM: the agent container
is stopped on the way out.
"""
import argparse
import errno
import hashlib
import json
import math
import os
import queue
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import answers as AN     # noqa: E402
import archive as A      # noqa: E402
import client as C       # noqa: E402
import config as CF      # noqa: E402
import extract as X      # noqa: E402
import prompt as P       # noqa: E402
import relay as RL       # noqa: E402
import run as R          # noqa: E402
import testfiles         # noqa: E402
import transcript as T   # noqa: E402
import trusted as TR     # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = P.REPO
AGENT_FILES = os.path.join(REPO, "containers", "agent")
SANDBOX_IMAGES = os.path.join(REPO, "containers", "image")
RUN_AGENT = [os.path.join(AGENT_FILES, "run_agent.sh")]
PODMAN = "podman"
DEFAULT_ARCHIVE = os.path.join(REPO, "results-agent")
SOCKET_ROOT = os.path.join(REPO, ".scratch", "ar")     # short: a unix socket path holds at most 107 bytes
TEMPLATES = os.path.join(HERE, "templates")
PLAN_TEMPLATE_PATH = os.path.join(TEMPLATES, "worker_plan_v1.txt")    # what stands around a plan in a worker's prompt

# A role is its name, its instructions (templates/<template>.txt), its allowed tools and whether its work is marked;
# its model is given by the invocation and its limits by the run file. "questions" is the instructions for a task that
# asks questions: only a role that has them takes such a task, and its last reply is then marked.
READ_ONLY = ("read", "grep", "find", "ls")
ROLES = {"worker": {"template": "agent_v1", "tools": ("read", "bash", "edit", "write"), "graded": True},
         "planner": {"template": "planner_v1", "tools": READ_ONLY, "graded": False},
         "scout": {"template": "scout_v1", "tools": READ_ONLY, "graded": False, "questions": "scout_questions_v1"}}
ROLE = "worker"
PI = "/opt/pi/pi"
EXTENSIONS = ("/opt/agent/command_timeout.ts",)
PI_PROVIDER, PI_MODEL = "relay", "agent"       # names inside the container only; the relay sets the real model

MAX_PROGRAM = 1 << 20           # longest program file taken from the agent's folder
EVENT_LINE = 32 << 20           # longest event line read from Pi; a longer one is skipped
MAX_TOOL_LOG = 2000
MAX_TEXT = 100000               # of the final text kept
MAX_ANSWER_TEXT = 1 << 20       # of the final text kept of a task that asks questions, whose answers may be at its end
LINE_HEAD = 256                 # bytes kept of an event line too long to read, to tell what it was
MAX_PLAN_BYTES = 64 << 10       # of a plan put in a prompt, which is one argument: Linux takes at most 128 KiB in one
MAX_ARG_BYTES = 128 << 10       # that limit, the argument's closing NUL included
STDERR_TAIL = 4000
KEY_MARGIN = 128                # least read before the record's tail, so that no part of a key is left at its start
POLL_S = 0.1
DISK_POLL_S = 1.0
MAX_TREE_ENTRIES = 100000       # in the work folder; more, or deeper, counts as over the disk limit
MAX_TREE_DEPTH = 64             # folder levels; each holds one open file while the size is counted
SETTLED_GRACE_S = 30.0          # for the container to end after Pi says it has finished
# what in a record comes from Pi's stdout, which a command in the container can write to: the host cannot check it
UNVERIFIED = ("tool_calls", "tool_log", "final_text", "finish_reason", "final_calls_tools", "error", "events_turns",
              "events_skipped")
GRACE_KILL = "settled-grace"      # the "limit" of a run Pi said had finished but whose container did not end
KILL_WAIT_S = 10.0              # after "podman kill", before the runner script is signalled
CRASH = "agent-crash"
MAX_EVENT_DEPTH = 16            # levels of lists and objects kept of an event
MAX_INT_CHARS = 20              # longest whole number kept of an event
TOO_DEEP, TOO_LONG, NOT_FINITE = "[too deep]", "[number too long]", "[not a finite number]"
# What is still told of an event line too deep to parse, from how it starts (and, for a reply, the role in it).
TOOL_START_LINE = re.compile(rb'\{\s*"type"\s*:\s*"tool_execution_start"')
MESSAGE_END_LINE = re.compile(rb'\{\s*"type"\s*:\s*"message_end"')
ASSISTANT_ROLE = re.compile(rb'"role"\s*:\s*"assistant"')
SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)     # each stops a run cleanly
SURROGATES = re.compile("[\ud800-\udfff]")
LEDGER_NAME = re.compile(r"r\d+_rep\d+(\.void-\d+)?\.ledger\.jsonl")

# The grader's compile and run commands (containers/run_sandboxed.sh) as typed in the agent's folder.
BUILD_COMMANDS = {
    "python": "python {entry_file}",
    "go": "go build -p 2 -o /tmp/solution . && /tmp/solution",
    "rust": "mkdir -p /tmp/p/src && cp Cargo.toml Cargo.lock /tmp/p && cp {entry_file} /tmp/p/src/main.rs && "
            "(cd /tmp/p && cargo build --release --offline --locked -j 2 --target-dir /tmp/t) && /tmp/t/release/solution",
    "typescript": "tsc -p tsconfig.json && node /tmp/build/solution.js",
    "cpp": "g++ -O2 -std=c++23 -isystem /usr/include/eigen3 -o /tmp/solution {entry_file} && /tmp/solution",
    "java": "mkdir -p /tmp/build && javac -cp '/usr/share/java/*' -d /tmp/build {entry_file} && java -XX:+UseSerialGC "
            "-XX:MaxRAMPercentage=75 -Xss512m -XX:-UsePerfData -cp '/tmp/build:/usr/share/java/*' Main",
}
# Copied from the sandbox images' folders into the agent's folder: what grading builds with.
BUILD_FILES = {"go": ("go/go.mod", "go/go.sum"), "rust": ("rust/Cargo.toml", "rust/Cargo.lock")}
TSCONFIG = {"extends": "/opt/ts/tsconfig.base.json",
            "compilerOptions": {"outDir": "/tmp/build", "rootDir": "."}, "files": ["solution.ts"]}


class NotStarted(Exception):
    """Pi never started (no event, no request): a fault of the machine or the harness, not an outcome."""


# -- versions, Pi settings and the prompt ------------------------------------------------------------------------------

def agent_version():
    """The fingerprint of the agent images (containers/agent/fingerprint)."""
    done = subprocess.run([sys.executable, "-I", os.path.join(AGENT_FILES, "fingerprint")], capture_output=True,
                          text=True, check=True)
    return done.stdout.strip()


def pi_version():
    with open(os.path.join(AGENT_FILES, "pins"), encoding="utf-8") as fh:
        return re.search(r"/earendil-works/pi/releases/download/v([\d.]+)/", fh.read()).group(1)


def pi_config(cfg, model):
    """(models.json, settings.json) of a run."""
    models = {"providers": {PI_PROVIDER: {
        "baseUrl": "http://127.0.0.1:8080/v1", "api": "openai-completions", "apiKey": "dummy",
        "compat": {"maxTokensField": "max_tokens", "supportsStore": False, "supportsDeveloperRole": False,
                   "supportsReasoningEffort": False},
        "models": [{"id": PI_MODEL, "reasoning": False, "contextWindow": cfg.agent["context_window"],
                    "maxTokens": cfg.model_max_tokens[model]}]}}}
    settings = {"compaction": {"enabled": False},
                "retry": {"enabled": False, "maxRetries": 0, "provider": {"maxRetries": 0}},
                "cacheWarming": "off", "defaultThinkingLevel": "off"}
    return models, settings


def template_name(role, tcfg=None):
    return ROLES[role]["questions" if P.is_questions(tcfg) else "template"]


def template_path(role, tcfg=None):
    return os.path.join(TEMPLATES, template_name(role, tcfg) + ".txt")


def marked(role, tcfg):
    """Whether a run of this role on this task (None: a task that has left the tasks file) is marked."""
    return ROLES[role]["graded"] or (P.is_questions(tcfg) and "questions" in ROLES[role])


def pi_command(prompt, role=ROLE):
    command = [PI, "--mode", "json", "-p", "--no-session", "--thinking", "off", "-nc", "-ne", "-ns", "-np", "-na",
               "--no-mcp", "--no-themes", "--offline", "--tools", ",".join(ROLES[role]["tools"]),
               "--provider", PI_PROVIDER, "--model", PI_MODEL]
    for extension in EXTENSIONS:
        command += ["-e", extension]
    return command + [prompt]


def example_files(tcfg, rung):
    """The worked example of this level beside the spec: [(name, path)]. Never anything from the tests folder."""
    folder = os.path.join(os.path.dirname(tcfg["spec"]), "examples")
    names = ["r%d_example%s" % (rung, suffix) for suffix in (".in", ".out")]
    return [(n, os.path.join(folder, n)) for n in names if os.path.isfile(os.path.join(folder, n))]


def build_prompt(tcfg, rung, language, command_s, role=ROLE, plan=None):
    """The prompt and its provenance, as prompt.build_prompt gives it. A plan (worker only) goes where the template
    marks it; an empty one adds nothing. The plan is only ever a value that is formatted in, never a format."""
    L = P.load_languages()[language]
    with open(template_path(role, tcfg), encoding="utf-8") as fh:
        template = fh.read()
    plan_block = ""
    if plan:
        with open(PLAN_TEMPLATE_PATH, encoding="utf-8") as fh:
            plan_block = fh.read().format(plan=plan) + "\n"
    task_text = P.task_text(tcfg, rung, L["entry_file"])
    also = ""
    if L.get("also_installed"):
        also = "Also present as dependencies of the above: %s.\n" % ", ".join(L["also_installed"])
    files = ["- `TASK.md`: the task above."]
    if P.is_questions(tcfg):
        files += ["- `%s`" % name for name in P.code_files(tcfg, language)]
    else:
        if tcfg.get("start") is not None:
            files.append("- `%s`: the program to change." % L["entry_file"])
        files += ["- `examples/%s`: a worked example." % name for name, _ in example_files(tcfg, rung)]
        files += ["- `%s`: a build file as the marker uses it." % os.path.basename(f)
                  for f in BUILD_FILES.get(language, ())]
        if language == "typescript":
            files.append("- `tsconfig.json`: the compiler settings the marker uses.")
    prompt = template.format(
        language_name=L["name"], task_text=task_text, toolchain=L["toolchain"], build_run=L["build_run"],
        packages=", ".join(L["packages"]), also_installed=also, entry_file=L["entry_file"], command_s=command_s,
        build_command=BUILD_COMMANDS[language].format(entry_file=L["entry_file"]), files="\n".join(files) + "\n",
        plan_block=plan_block)
    out = {"prompt": prompt, "prompt_sha256": P.sha256_text(prompt), "template": template_name(role, tcfg),
           "template_sha256": P.sha256_file(template_path(role, tcfg)),
           "languages_sha256": P.sha256_file(P.LANGUAGES_PATH),
           "spec_sha256": P.sha256_file(tcfg["spec"]), "task_text": task_text, "entry_file": L["entry_file"]}
    if tcfg.get("start") is not None:
        out["start"] = P.start_info(tcfg, language)
    if P.is_questions(tcfg):
        out["code_files"] = P.code_hashes(tcfg, language)
    return out


def check_prompt_sizes(cfg, tasks):
    """ValueError if the prompt of a selected task with starting code does not fit in one argument of a command, with
    the longest plan if there is a planner: the run would otherwise fail only after the planner had been paid for."""
    plan = None if cfg.planner is None else "x" * MAX_PLAN_BYTES
    for task, language, rung, _ in R.matrix(cfg, tasks):
        if tasks[task].get("start") is None:
            continue
        pr = build_prompt(tasks[task], rung, language, cfg.agent["command_s"], cfg.role, plan)
        if len(pr["prompt"].encode("utf-8")) >= MAX_ARG_BYTES:
            raise ValueError("task %s, level %d, %s: the prompt%s does not fit in one argument of a command (128 KiB)"
                             % (task, rung, language, "" if plan is None else " with the longest plan"))


# -- files ----------------------------------------------------------------------------------------------------------------

# The agent writes its folder while the harness reads it, and can swap a folder for a link at any moment. So below the
# top nothing is opened, changed or removed by a path: only by one name in a folder already held open, links refused.

def _open_dir(name, dir_fd=None):
    """A descriptor of the folder `name`, which is given its permissions back; NotADirectoryError if it is a link."""
    held = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)      # needs no permission on it
    try:
        os.chmod("/proc/self/fd/%d" % held, 0o700)      # the folder held, whatever is at `name` by now
        return os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=held)
    finally:
        os.close(held)


def _empty(fd, top):
    """Removes what is in folder `fd` but its subfolders, which it moves into folder `top`; returns their names there.
    So the depth the agent chose costs no recursion, no open files and no long path."""
    with os.scandir(fd) as entries:
        found = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
    folders = []
    for name, is_dir in found:
        if is_dir and fd != top:
            try:
                os.close(_open_dir(name, fd))           # a folder without write permission cannot be moved
            except NotADirectoryError:                  # swapped since it was listed
                is_dir = False
            else:
                moved = ".rm-" + secrets.token_hex(16)
                os.rename(name, moved, src_dir_fd=fd, dst_dir_fd=top)
                name = moved
        if is_dir:
            folders.append(name)
        else:
            os.unlink(name, dir_fd=fd)
    return folders


def remove_tree(path):
    """Removes a file or folder that the agent may have written: no link is followed, and a folder without
    permissions is given them back."""
    if os.path.islink(path) or not os.path.isdir(path):
        if os.path.lexists(path):
            os.unlink(path)
        return
    top = _open_dir(path)
    try:
        folders = _empty(top, top)
        while folders:
            name = folders.pop()
            try:
                fd = _open_dir(name, top)
            except NotADirectoryError:                  # swapped since it was listed
                os.unlink(name, dir_fd=top)
                continue
            try:
                folders += _empty(fd, top)
            finally:
                os.close(fd)
            os.rmdir(name, dir_fd=top)
    finally:
        os.close(top)
    os.rmdir(path)


def tree_size(path):
    """Bytes on disk under `path`, for the disk limit while the agent runs: nothing is changed and no link is followed.

    math.inf, never a count of bytes, where it cannot be told, so that nothing can be hidden or stall the run (the
    "tree" limit): a folder that cannot be read, or
    more than MAX_TREE_ENTRIES entries or MAX_TREE_DEPTH levels. What goes away or is swapped meanwhile is left out.
    """
    total, count, held = 0, 0, []       # held: (descriptor, names of its subfolders still to count), one per level
    name, parent = path, None
    try:
        while True:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                below = []
                held.append((fd, below))
                with os.scandir(fd) as entries:
                    for entry in entries:
                        count += 1
                        if count > MAX_TREE_ENTRIES:
                            return math.inf
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        total += info.st_blocks * 512
                        if stat.S_ISDIR(info.st_mode):
                            below.append(entry.name)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    return math.inf
            while held and not held[-1][1]:
                os.close(held.pop()[0])
            if not held:
                return total
            if len(held) > MAX_TREE_DEPTH:
                return math.inf
            parent, below = held[-1]
            name = below.pop()
    finally:
        for fd, _ in held:
            os.close(fd)


def safe_copy(path):
    """(text, branch) of the program file the agent left. text is None unless `path` is a regular file, not a link,
    of at most MAX_PROGRAM bytes of UTF-8 that is not blank; branch says which."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "not-regular"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, "not-regular"
        data = b""
        while len(data) <= MAX_PROGRAM:
            piece = os.read(fd, MAX_PROGRAM + 1 - len(data))
            if not piece:
                break
            data += piece
    except OSError:
        return None, "not-regular"
    finally:
        os.close(fd)
    if len(data) > MAX_PROGRAM:
        return None, "too-large"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "undecodable"
    return (text, "safe-copy") if text.strip() else (None, "empty")


def workspace_files(tcfg, rung, language, task_text):
    """{name in the work folder: bytes} of every file the agent starts with."""
    def read(path):
        with open(path, "rb") as fh:
            return fh.read()

    files = {"TASK.md": (task_text + "\n").encode("utf-8")}
    if P.is_questions(tcfg):                    # the code asked about, and nothing that is for building it
        files.update(P.code_files(tcfg, language))
        return files
    files.update(("examples/" + name, read(path)) for name, path in example_files(tcfg, rung))
    files.update((os.path.basename(f), read(os.path.join(SANDBOX_IMAGES, f))) for f in BUILD_FILES.get(language, ()))
    if language == "typescript":
        files["tsconfig.json"] = (json.dumps(TSCONFIG, indent=1) + "\n").encode("utf-8")
    if tcfg.get("start") is not None:           # the program to change, where the answer is taken from
        files[P.load_languages()[language]["entry_file"]] = P.start_file(tcfg, language)
    return files


def prepare_workspace(run_dir, cfg, model, tcfg, rung, language, pr):
    """Fresh work and agent-config folders under run_dir. Returns their paths."""
    remove_tree(run_dir)
    work, config = os.path.join(run_dir, "work"), os.path.join(run_dir, "cfg")
    os.makedirs(work)
    os.makedirs(config)

    def write(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)

    for name, data in workspace_files(tcfg, rung, language, pr["task_text"]).items():
        write(os.path.join(work, name), data)
    for name, data in zip(("models.json", "settings.json"), pi_config(cfg, model)):
        write(os.path.join(config, name), (json.dumps(data, indent=1) + "\n").encode("utf-8"))
    return work, config


# -- Pi's events ----------------------------------------------------------------------------------------------------------

def summary(args):
    """A tool call's arguments, short enough for a record."""
    if not isinstance(args, dict):
        return str(args)[:200]
    out = {}
    for key, value in list(args.items())[:20]:
        key = str(key)[:100]
        if key == "content" and isinstance(value, str):
            out["content_chars"] = len(value)
        elif isinstance(value, str):
            out[key] = value[:500 if key == "command" else 200]
        elif isinstance(value, list):
            out[key + "_items"] = len(value)
        elif value is None or isinstance(value, (bool, int, float)):
            out[key] = value
        else:
            out[key] = json.dumps(value)[:200]
    return out


def bounded(value, levels=MAX_EVENT_DEPTH):
    """`value`, as parsed from an event, fit for a record: a list or object deeper than `levels` and a number that
    JSON cannot hold are each replaced by a marker. The agent chooses both, and a record that fails to seal is lost."""
    if isinstance(value, (list, dict)):
        if not levels:
            return TOO_DEEP
        if isinstance(value, list):
            return [bounded(v, levels - 1) for v in value]
        return {k: bounded(v, levels - 1) for k, v in value.items()}
    if isinstance(value, float) and not math.isfinite(value):
        return NOT_FINITE
    return value


def parse_int(text):
    return int(text) if len(text) <= MAX_INT_CHARS else TOO_LONG


class _Overlong(bytes):
    """The first LINE_HEAD bytes of an event line of more than EVENT_LINE bytes."""


class Events:
    """What the record needs from Pi's JSON event stream (docs/json.md of Pi). A line that is not an event is left.
    A line too deep or too long to parse is counted in events_skipped: a tool call it starts is still counted, and a
    reply it ends leaves no earlier one standing as the last.

    `offered` names the tools of the run. `forbidden` counts the calls to any other, or to one whose name cannot be
    read: those the replies ask for and those Pi starts are counted apart, and the larger count is taken."""

    def __init__(self, offered=(), max_text=MAX_TEXT):
        self.offered, self.max_text = frozenset(offered), max_text
        self.asked_forbidden, self.started_forbidden = 0, 0
        self.turns, self.tool_calls, self.settled = 0, 0, False
        self.events_skipped = 0
        self.started = False        # Pi printed at least one event: the container was launched and Pi ran
        self.tool_log, self.stop_reason, self.error_message, self.final_text = [], None, None, ""
        self.final_calls_tools = False      # the last reply asked for a tool, whatever its stop reason says
        self._open = {}

    @property
    def forbidden(self):
        return max(self.asked_forbidden, self.started_forbidden)

    def _not_offered(self, name):
        return not (isinstance(name, str) and name in self.offered)

    def feed(self, line):
        if isinstance(line, _Overlong):
            self._skip(line)
            return
        try:
            try:        # nothing of an event is used before this
                event = bounded(json.loads(line, parse_int=parse_int))
            except RecursionError:          # too deep even to parse
                self._skip(line)
                return
            except ValueError:
                if TOOL_START_LINE.match(line):         # a tool call all the same, of a name that cannot be read
                    self._skip(line)
                return
            kind = event.get("type")
            self.started = self.started or isinstance(kind, str)
            if kind == "turn_start":
                self.turns += 1
            elif kind == "tool_execution_start":
                self.tool_calls += 1
                self.started_forbidden += self._not_offered(event.get("toolName"))
                if len(self.tool_log) < MAX_TOOL_LOG:
                    entry = {"turn": self.turns, "name": str(event.get("toolName"))[:100],
                             "args": summary(event.get("args")), "duration_ms": None, "is_error": None}
                    self.tool_log.append(entry)
                    self._open[event.get("toolCallId")] = entry
            elif kind == "tool_execution_end":
                entry = self._open.pop(event.get("toolCallId"), None)
                if entry is not None:
                    entry.update(duration_ms=event.get("durationMs"), is_error=event.get("isError"))
            elif kind == "message_end" and event["message"].get("role") == "assistant":
                message = event["message"]
                self.stop_reason = message.get("stopReason")
                self.error_message = message.get("errorMessage")
                content = message.get("content")
                text = "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text") \
                    if isinstance(content, list) else ""
                self.final_text = text[:self.max_text]
                calls = [p for p in content if isinstance(p, dict) and p.get("type") == "toolCall"] \
                    if isinstance(content, list) else []
                self.final_calls_tools = bool(calls)
                self.asked_forbidden += sum(self._not_offered(p.get("name")) for p in calls)
            elif kind == "agent_settled":
                self.settled = True
        except (ValueError, TypeError, KeyError, AttributeError):
            pass

    def _skip(self, line):
        self.events_skipped += 1
        if TOOL_START_LINE.match(line):
            self.tool_calls += 1
            self.started_forbidden += 1
        elif MESSAGE_END_LINE.match(line) and ASSISTANT_ROLE.search(line):
            self.stop_reason, self.error_message, self.final_text, self.final_calls_tools = None, None, "", False


def _overlong(head):
    """What is put for a line too long to keep: nothing, unless its start says that it matters (Events._skip)."""
    if TOOL_START_LINE.match(head) or (MESSAGE_END_LINE.match(head) and ASSISTANT_ROLE.search(head)):
        return [_Overlong(head)]
    return []


def _read_lines(stream, out, tee=None, gone=None):
    """Puts each LF-terminated line of `stream` on the queue, then None. A line of more than EVENT_LINE bytes is dropped
    whole, but for the first LINE_HEAD bytes of one that starts a tool call or ends a reply (_Overlong). `tee` is given
    all that is read, as it arrives: a last line with no end too, while the stream is still open.
    Once the event `gone` is set nobody takes lines: the stream is read on for `tee`, and no more are put."""
    parts, size, head = [], 0, b""      # of the line being read; no parts are kept of one too long
    try:
        while True:
            data = stream.read1(1 << 16)
            if not data:
                break
            if tee is not None:
                tee(data)
            if gone is not None and gone.is_set():
                parts, size, head = [], 0, b""
                continue
            at = 0
            while at < len(data):
                end = data.find(b"\n", at) + 1
                stop = end or len(data)
                size += stop - at
                head += data[at:min(stop, at + LINE_HEAD - len(head))]
                if size <= EVENT_LINE:
                    parts.append(data[at:stop])
                else:
                    parts = []
                if end:
                    if not (gone is not None and gone.is_set()):
                        for line in [b"".join(parts)] if size <= EVENT_LINE else _overlong(head):
                            out.put(line)
                    parts, size, head = [], 0, b""
                at = stop
        if size:
            for line in [b"".join(parts)] if size < EVENT_LINE else _overlong(head):
                out.put(line)
    except (OSError, ValueError):
        pass
    out.put(None)


class StderrLog(threading.Thread):
    """Reads the runner's stderr to its end, into the transcript writer `out`, which it then closes, and holds the last
    `keep` bytes. The writer raises nothing, so the runner never waits on a full pipe."""

    def __init__(self, stream, out, keep):
        super().__init__(daemon=True)
        self.stream, self.out, self.keep = stream, out, keep
        self.last, self.total, self.lock = bytearray(), 0, threading.Lock()

    def run(self):
        try:
            while True:
                data = self.stream.read1(1 << 16)
                if not data:
                    break
                with self.lock:
                    self.total += len(data)
                    self.last += data
                    del self.last[:-self.keep]
                self.out.write(data)
        except (OSError, ValueError):
            pass
        finally:
            self.out.close()
            self.stream.close()             # here, as it may end long after the run

    def tail(self):
        """(the last bytes read, whether they are all that was read)."""
        with self.lock:
            return bytes(self.last), self.total == len(self.last)


def stderr_tail(data, whole, margin, redact, scrub):
    """The end of the stderr for a record. Unless `data` is the whole stream, it may begin part-way through a key,
    which the redactor does not find: the first `margin` characters are dropped, after redaction. It may also end
    part-way through one (the runner killed, or still being read): a trailing start of the key is dropped."""
    text = scrub(redact.drop_partial(redact(data.decode("utf-8", "replace"))))
    return (text if whole else text[margin:])[-STDERR_TAIL:]


def stop_container(proc, name, relay):
    """Cancels the request upstream, kills the container by name, and signals the runner if that does not end it."""
    aborting = threading.Thread(target=relay.abort, daemon=True)
    aborting.start()
    try:
        subprocess.run([PODMAN, "kill", name], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        proc.wait(KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        proc.terminate()                # run_agent.sh ends "podman run" and removes the container
        try:
            proc.wait(60)
        except subprocess.TimeoutExpired:
            proc.kill()
    aborting.join()


def drive(command, name, events_t, err_t, relay, work, limits, keep, events=None):
    """Runs the agent to its end or to a limit. Returns (events, limit that stopped it or None, exit status, seconds,
    StderrLog.tail() of its last `keep` bytes of stderr).

    The seconds are the harness's own, without the time the agent waited for cost lookups and retries.
    All of stdout goes to the transcript writer `events_t` and all of stderr to `err_t`, also after a limit or a signal; both are closed here.
    """
    events, killed = events or Events(), None
    began = time.monotonic()
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    errors = StderrLog(proc.stderr, err_t, keep)
    errors.start()
    lines = queue.Queue(64)                             # bounds memory if the lines are long
    gone = threading.Event()                            # set when this function stops taking lines

    def read():
        try:
            _read_lines(proc.stdout, lines, events_t.write, gone)
        finally:
            proc.stdout.close()             # here, as it may end long after the run

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    stopper, open_stream, ended, settled_at, seconds, next_disk = None, True, None, None, None, began
    try:
        while True:
            line = None
            if open_stream:
                try:
                    line = lines.get(timeout=POLL_S)
                    open_stream = line is not None
                except queue.Empty:
                    pass
            else:
                time.sleep(POLL_S)
            if line is not None and killed is None:      # after a limit, what Pi says no longer counts
                events.feed(line)
            now = time.monotonic()
            running = proc.poll() is None
            if not running and ended is None:
                ended, seconds = now, now - began - relay.lookup_wait_s() - relay.retry_wait_s()
            if stopper is None:
                reason = None
                if running and events.settled:
                    settled_at = settled_at or now      # Pi's word: it can end the run early, never lift a limit
                if killed is None and events.turns > limits["turns"]:
                    reason = "turns"                    # whether or not the process is still there
                elif running:
                    if now - began - relay.lookup_wait_s() - relay.retry_wait_s() >= limits["wall_s"]:
                        reason = "wall"
                    elif now >= next_disk:
                        next_disk = now + DISK_POLL_S
                        size = tree_size(work)
                        if size == math.inf:
                            reason = "tree"
                        elif size > limits["disk_mb"] << 20:
                            reason = "disk"
                if reason or (running and settled_at and now - settled_at > SETTLED_GRACE_S):
                    killed = reason or GRACE_KILL
                    stopper = threading.Thread(target=stop_container, args=(proc, name, relay), daemon=True)
                    stopper.start()
            # a process left behind may hold the pipe open: it gets 10 s after the runner has gone
            if ended is not None and (not open_stream or now - ended > 10):
                break
    finally:
        if stopper is None and proc.poll() is None:     # an interrupt or a fault of the harness: no container is left
            stopper = threading.Thread(target=stop_container, args=(proc, name, relay), daemon=True)
            stopper.start()
        # the pipes are read on while the container stops, for the transcripts: the reader waits on a full queue
        deadline = (time.monotonic() if ended is None else ended) + 10
        while (stopper is not None and stopper.is_alive()) or (reader.is_alive() and time.monotonic() < deadline):
            try:
                lines.get(timeout=POLL_S)
            except queue.Empty:
                pass
        errors.join(max(deadline - time.monotonic(), 0))
        # a process left behind may still write: the reader reads on, to count it, and must not wait on a full queue
        gone.set()
        while not lines.empty():
            lines.get()                     # only this thread takes from the queue
        events_t.close()
        err_t.close()
    return events, killed, proc.returncode, max(seconds, 0.0), errors.tail()


def well_formed(value):
    """`value` with each surrogate in its strings and keys made U+FFFD. What Pi or a server says can hold a lone one
    (the JSON escape \\ud800), and nothing holding one can be written as UTF-8."""
    if isinstance(value, str):
        return SURROGATES.sub("\ufffd", value)
    if isinstance(value, list):
        return [well_formed(v) for v in value]
    if isinstance(value, dict):
        return {well_formed(k): well_formed(v) for k, v in value.items()}
    return value


def running_agents():
    """Names of the agent containers still running (run_agent.sh labels them), or None if podman cannot say."""
    try:
        done = subprocess.run([PODMAN, "ps", "--filter", "label=coding-agent=1", "--format", "{{.Names}}"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.split() if done.returncode == 0 else None


# -- ledgers and outcome -----------------------------------------------------------------------------------------------

def read_ledger(path):
    """(lines, whether any line could not be read)."""
    lines, bad = [], False
    with open(path, encoding="utf-8", errors="replace") as fh:
        for text in fh:
            try:
                line = json.loads(text)
                if not isinstance(line, dict):
                    raise ValueError
            except ValueError:
                bad = True
                continue
            lines.append(line)
    return lines, bad


def ledger_requests(lines):
    """One {"n", "start", "id", "end"} per request sent, in order."""
    out, pending = [], {}
    for line in lines:
        event, n = line.get("event"), line.get("n")
        if event == "start":
            pending[n] = {"n": n, "start": line, "id": None, "end": None}
            out.append(pending[n])
        elif event in ("id", "end") and n in pending:
            pending[n][event] = line.get("response_id") if event == "id" else line
    return out


def ledger_files(root):
    """Every ledger under an agent archive (root/role/task/language/), void ones included. The agents' own folders
    (.work) are not looked into."""
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != ".work")
        if os.path.relpath(folder, root).count(os.sep) == 2:
            for name in sorted(files):
                if LEDGER_NAME.fullmatch(name):
                    yield os.path.join(folder, name)


def recorded_costs(root):
    """(known costs, [(path, request or None)] of unknown cost) over every ledger under root."""
    known, unknown = [], []
    for path in ledger_files(root):
        try:
            lines, bad = read_ledger(path)
        except OSError:
            unknown.append((path, None))
            continue
        if bad:
            unknown.append((path, None))
        for request in ledger_requests(lines):
            line = request["end"] or request["start"]
            if line.get("billing") != "per-request":
                continue
            usd = request["end"].get("usd") if request["end"] else None
            if C.is_cost(usd):
                known.append(usd)
            else:
                unknown.append((path, request))
    return known, unknown


def add_recorded_costs(cfg, money):
    """Counts what the ledgers hold, before the first request. Returns 0, or 6 if a cost is unknown.

    A finished request without a cost is looked up again by its reply id, as run.py does; one with no "end" line is
    not: it has to be checked by hand.
    """
    known, unknown = recorded_costs(cfg.archive)
    money.costs.extend(known)
    for path, request in unknown:
        if request is None:
            print("cost unknown: a line of %s cannot be read; check the spend on the provider's account, then move the "
                  "ledger out of the archive (that spend then drops out of the cap)" % path, file=sys.stderr)
            return 6
        end = request["end"]
        gen_id = end.get("response_id") if end else request["id"]
        if end and gen_id and cfg.kind == "openrouter":
            found = R.looked_up_cost(cfg, gen_id)[0]
            if found is not None:
                money.costs.append(found["usd"])
                continue
        print("cost unknown: request %s of %s %s (reply id: %s). Look it up on the provider's account, then add the "
              "cost to the ledger or move the ledger out of the archive (that spend then drops out of the cap)"
              % (request["n"], path, "has no end line" if end is None else "has no cost", gen_id or "none received"),
              file=sys.stderr)
        return 6
    return 0


def totals(requests, billing):
    """(tokens, cost, providers served) over one run's requests. A cost that is not all known is not a number."""
    tokens = {"prompt": None, "completion": None, "reasoning": None, "source": "ledger", "requests_without_usage": 0}
    known, unknown, served = [], 0, []
    for request in requests:
        end = request["end"] or {}
        counts = end.get("tokens") or {}
        for field in ("prompt", "completion", "reasoning"):
            if type(counts.get(field)) is int:
                tokens[field] = (tokens[field] or 0) + counts[field]
        tokens["requests_without_usage"] += type(counts.get("completion")) is not int
        if C.is_cost(end.get("usd")):
            known.append(end["usd"])
        else:
            unknown += 1
        name = (end.get("provider") or {}).get("served")
        if name and name not in served:
            served.append(name)
    if billing != "per-request":
        cost = {"usd": None, "source": "not-counted"}
    elif unknown:
        cost = {"usd": None, "source": "unknown", "known_usd": math.fsum(known), "unknown_requests": unknown}
    else:
        cost = {"usd": math.fsum(known), "source": "ledger"}
    return tokens, cost, served


def delivered(requests):
    """Whether the last request got a whole reply: then an error Pi reports is about what was in it."""
    end = requests[-1]["end"] if requests else None
    return bool(end and end.get("finish_reason") and not end.get("error") and not end.get("cancelled"))


def refused_after_last_request(lines, reason="bad-request"):
    """Whether the ledger's last request or refusal is a refusal for `reason`: a turn whose request never got through."""
    for line in reversed(lines):
        if line.get("event") == "start":
            return False
        if line.get("event") == "refused":
            return line.get("refusal") == reason
    return False


def decide_outcome(refusals, upstream_errors, killed, events, requests, status=None, refused_last=False):
    """(outcome, cap_limit): the first rule that matches, the relay's account before Pi's.

    `status` is the agent's exit status; `refused_last` is refused_after_last_request(). Pi's events can be forged by
    a command in the container, so a settle counts only with a clean exit or the kill that ends a container which
    would not end after it (GRACE_KILL), and a turn count from Pi does not void a run."""
    reasons = [r["reason"] for r in refusals]
    for reason in reasons:
        if reason in ("budget", "requests"):
            return "capped", reason
    if killed and killed != GRACE_KILL:
        return "capped", killed
    if any(e["kind"] == "context-length" for e in upstream_errors):
        return "capped", "context"
    # "unknown-cost": the relay ended the run because the endpoint did not say what a request cost
    if upstream_errors or "unknown-cost" in reasons:
        return R.ENDPOINT_ERROR, None
    if events.stop_reason in ("error", "aborted") and (not delivered(requests) or refused_last):
        return R.ENDPOINT_ERROR, None       # the connection to the relay failed, or a turn's request was never sent on
    if not events.settled or not (status == 0 or killed == GRACE_KILL):
        return CRASH, None
    return "ok", None


# -- one attempt -----------------------------------------------------------------------------------------------------------

def role_slug(model, role=ROLE, planner=None):
    slug = "%s__%s" % (role, A.slug(model))
    return slug if planner is None else "%s__plan__%s" % (slug, A.slug(planner))


def last_reply(rec):
    """(the last complete reply of a record, whether there is one). Only a last reply that ended by itself or at the
    token limit is one: not the words beside a tool call, nor what came before an error. A run that was capped or
    crashed may so have none, and the text is then empty."""
    text = rec.get("final_text")
    if (rec.get("finish_reason") not in ("stop", "length") or rec.get("final_calls_tools") is not False
            or not isinstance(text, str)):
        return "", False
    return text, True


def plan_of(rec, redact):
    """(the plan a worker is given from a planner's record, whether it was cut). The record holds untrusted model text.

    Only the last complete reply (last_reply) is a plan; a planner may leave none. Returned without NUL or surrogates,
    which an argument or a file cannot hold, without the key and this machine's home folder, and of at most
    MAX_PLAN_BYTES of UTF-8.
    """
    text, found = last_reply(rec)
    if not found:
        return "", False
    text = SURROGATES.sub("\ufffd", text).replace("\x00", "\ufffd")
    data = RL._host_scrubber()(redact(text)).strip().encode("utf-8")
    return data[:MAX_PLAN_BYTES].decode("utf-8", "ignore"), len(data) > MAX_PLAN_BYTES


def agent_limits(cfg, role=ROLE):
    limits = cfg.agent["roles"][role]
    return {"turns": limits["turns"], "requests": 2 * limits["turns"], "wall_s": float(limits["wall_s"]),
            "command_s": cfg.agent["command_s"], "disk_mb": cfg.agent["disk_mb"]}


def fingerprint(cfg, model, tcfg, language, rung, repeat, versions, role=ROLE, planner=None, planner_reasoning=None,
                planner_max_tokens=None):
    """What has to be the same for two records to stand side by side. A resume compares it (preflight). Without a
    task (tcfg None) there is no prompt and no test version. What only marking uses is None for a role that is not
    marked, and what only running a program uses for a role that writes none. The prompt of a worker with a plan is
    hashed without it: each plan is in its own record. "extra_body" holds the model's reasoning setting, if it has one,
    and for a worker with a plan that of the planner record (planner_reasoning), which is not sent. Likewise
    "planner_max_tokens", the planner record's limit, is there only if it is not the worker's."""
    limits, graded = agent_limits(cfg, role), ROLES[role]["graded"]
    pr = build_prompt(tcfg, rung, language, limits["command_s"], role) if tcfg else None
    models, settings = pi_config(cfg, model)
    pi = json.dumps([models, settings, pi_command("", role)], sort_keys=True)
    extra = {}
    if cfg.reasoning.get(model):
        extra["reasoning"] = cfg.reasoning[model]
    if planner is not None and planner_reasoning:
        extra["planner_reasoning"] = planner_reasoning
    fp = {"url": cfg.base_url.rstrip("/"), "provider": cfg.pins.get(model), "model": model, "role": role,
          "max_tokens": cfg.model_max_tokens[model], "temperature": cfg.temperature, "seed": cfg.seed_base + repeat,
          "extra_body": extra, "cap_s": limits["wall_s"], "turns": limits["turns"], "command_s": limits["command_s"],
          "disk_mb": limits["disk_mb"], "context_window": cfg.agent["context_window"],
          "tools": list(ROLES[role]["tools"]), "pi_settings_sha256": P.sha256_text(pi),
          "agent_version": versions["agent_version"], "prompt_sha256": pr and pr["prompt_sha256"],
          "template_sha256": P.sha256_file(template_path(role, tcfg)),
          "test_version": tcfg.get("tests_version") if tcfg and marked(role, tcfg) else None,
          "limits_sha256": versions["limits_sha256"] if graded else None,
          "container_version": versions["container_version"],
          "machine_factor": versions["machine_factor"] if graded else None,
          **{k: versions[k] for k in R.HOST_FIELDS}}
    files = pr and workspace_files(tcfg, rung, language, pr["task_text"])
    fp["files_sha256"] = files and P.sha256_text(json.dumps(
        {n: hashlib.sha256(data).hexdigest() for n, data in files.items()}, sort_keys=True))
    if planner is not None:
        other = fingerprint(cfg, planner, tcfg, language, rung, repeat, versions, "planner")
        fp.update(planner_model=planner, planner_turns=other["turns"], planner_cap_s=other["cap_s"],
                  planner_prompt_sha256=other["prompt_sha256"], planner_template_sha256=other["template_sha256"],
                  plan_template_sha256=P.sha256_file(PLAN_TEMPLATE_PATH))
        if planner_max_tokens not in (None, fp["max_tokens"]):
            fp["planner_max_tokens"] = planner_max_tokens
    return fp


def check_socket_dir(folder):
    """ValueError unless a run's socket can be made under `folder`: it takes a folder of 8 characters and "s"."""
    if os.path.exists(folder) and not os.path.isdir(folder):
        raise ValueError("%s is not a folder" % folder)
    longest = os.path.join(folder, "x" * 8, "s")
    if len(os.fsencode(longest)) > RL.SOCKET_PATH_BYTES:
        raise ValueError("the socket path under %s would be longer than %d bytes; give a shorter folder with "
                         "--socket-dir" % (folder, RL.SOCKET_PATH_BYTES))


def run_attempt(cfg, tcfg, model, task, language, rung, repeat, versions, trusted_table, money, rec_path, role=ROLE,
                plan_record=None):
    """Run the agent once and return the (unsealed) record. Raises NotStarted if Pi never started, and
    transcript.TranscriptError, before anything is launched, if a transcript cannot be opened.

    plan_record: the planner's sealed record, for a worker of cfg.planner."""
    planner = None if plan_record is None else cfg.planner
    slug = role_slug(model, role, planner)
    attempt_id = A.attempt_id(slug, task, language, rung, repeat)
    limits, seed = agent_limits(cfg, role), cfg.seed_base + repeat
    plan, cut = (None, False) if plan_record is None else plan_of(plan_record, C._Redactor(cfg.api_key))
    pr = build_prompt(tcfg, rung, language, limits["command_s"], role, plan)
    fp = fingerprint(cfg, model, tcfg, language, rung, repeat, versions, role, planner,
                     None if plan_record is None else reasoning_of(plan_record),
                     None if plan_record is None else max_tokens_of(plan_record))
    run_dir = os.path.join(cfg.archive, ".work", attempt_id)
    work, config = prepare_workspace(run_dir, cfg, model, tcfg, rung, language, pr)
    ledger = ledger_path(rec_path)
    relayed = RL.Role(name=role, model=model, turns=limits["turns"], max_tokens=cfg.model_max_tokens[model], seed=seed,
                      temperature=cfg.temperature, reasoning=cfg.reasoning.get(model))
    name = "coding-agent-run-%d-%s" % (os.getpid(), secrets.token_hex(4))
    # the container's own end, for a harness that dies: past the wall limit, every cost lookup, the retry budget and one
    # last try of up to the relay's idle limit
    backstop = (int(limits["wall_s"]) + 300 + (90 * limits["requests"] if cfg.billing == "per-request" else 0)
                + int(C.RETRY_BUDGET_S + RL.Role.idle_s))
    os.makedirs(cfg.socket_dir, exist_ok=True)
    started = R.utc_now()
    redact, scrub = C._Redactor(cfg.api_key), RL._host_scrubber()
    margin = max([KEY_MARGIN] + [len(form) for form in redact.forms])     # a key has no longest length
    os.makedirs(os.path.dirname(rec_path), exist_ok=True)
    events_t, err_t = T.open_pair(rec_path, redact, scrub)
    sock_dir = None
    try:
        sock_dir = tempfile.mkdtemp(dir=cfg.socket_dir, prefix="")
        socket_path = os.path.join(sock_dir, "s")
        command = RUN_AGENT + [
            "--work", work, "--agent-config", config, "--socket", socket_path, "--name", name,
            "--tag", versions["agent_version"][:12], "--command-s", str(limits["command_s"]),
            "--backstop-s", str(backstop), language, "--"] + pi_command(pr["prompt"], role)
        with RL.Relay(cfg, money, relayed, socket_path, ledger) as relay:
            events, killed, status, wall_s, errors = drive(
                command, name, events_t, err_t, relay, work, limits, STDERR_TAIL + margin,
                Events(ROLES[role]["tools"], MAX_ANSWER_TEXT if P.is_questions(tcfg) else MAX_TEXT))
        finished = R.utc_now()
        lookup_s, retry_s = relay.lookup_wait_s(), relay.retry_wait_s()
    finally:
        events_t.close()
        err_t.close()
        if sock_dir is not None:
            shutil.rmtree(sock_dir, ignore_errors=True)
    stderr = stderr_tail(*errors, margin, redact, scrub)
    transcript_error = events_t.error or err_t.error
    if not events.started and relay.requests == 0 and not relay.refusals:
        raise NotStarted("exit status %s; %s%s" % (status, stderr.strip()[-1000:] or "no message",
                                                   "; transcript: %s" % transcript_error if transcript_error else ""))
    ledger_lines = read_ledger(ledger)[0] if os.path.exists(ledger) else []
    requests = ledger_requests(ledger_lines)
    outcome, cap_limit = decide_outcome(relay.refusals, relay.upstream_errors, killed, events, requests, status,
                                        refused_after_last_request(ledger_lines))
    tokens, cost, served = totals(requests, cfg.billing)
    code = extraction = None                    # only a marked role has a program file
    if ROLES[role]["graded"]:
        code, branch = safe_copy(os.path.join(work, pr["entry_file"]))
        if outcome == R.ENDPOINT_ERROR:
            code, branch = None, R.ENDPOINT_ERROR
        extraction = {"rule_version": X.EXTRACT_VERSION, "status": "ok" if code is not None else "no-code",
                      "branch": branch, "code": code}
    models, settings = pi_config(cfg, model)
    last_end = requests[-1]["end"] if requests else None
    record = {
        "kind": "agent-attempt", "record_schema": A.AGENT_RECORD_SCHEMA, "harness_version": A.HARNESS_VERSION,
        "attempt_id": attempt_id, "role": role, "role_slug": slug, "model": model, "task": task, "language": language,
        "rung": rung, "repeat": repeat, "seed": seed,
        "trusted": TR.flag(trusted_table, task, rung, language, TR.YES if P.is_questions(tcfg) else TR.NO),
        "endpoint": cfg.base_url.rstrip("/") + "/chat/completions", "pin": cfg.pins.get(model),
        "limits": limits, "tools": list(ROLES[role]["tools"]), "extensions": list(EXTENSIONS),
        "pi_version": pi_version(),
        "agent_version": versions["agent_version"],
        "settings": {"models": models, "settings": settings, "max_tokens": cfg.model_max_tokens[model],
                     "temperature_sent": cfg.temperature,
                     "thinking_control_sent": bool(cfg.reasoning.get(model))},
        "command": pi_command("", role)[:-1],
        "prompt": pr["prompt"], "prompt_sha256": pr["prompt_sha256"], "template": pr["template"],
        "template_sha256": pr["template_sha256"], "languages_sha256": pr["languages_sha256"],
        "spec_sha256": pr["spec_sha256"],
        "versions": dict(versions, test_version=tcfg.get("tests_version")), "fingerprint": fp,
        "outcome": outcome, "capped": outcome == "capped", "cap_limit": cap_limit,
        "finish_reason": events.stop_reason, "final_calls_tools": events.final_calls_tools,
        # of the last request's reply, as the relay saw it: unlike finish_reason it is not taken from Pi's events
        "relay_finish_reason": last_end.get("finish_reason") if last_end else None,
        "error": scrub(events.error_message),
        "turns": min(len(requests), limits["turns"]), "events_turns": events.turns,
        "events_mismatch": events.turns > len(requests) + len(relay.refusals) + 1 or len(requests) > events.turns,
        "unverified": list(UNVERIFIED) + (["plan"] if plan_record is not None else []),
        "tool_calls": events.tool_calls,
        "events_skipped": events.events_skipped,
        "tool_log": scrub(events.tool_log), "final_text": scrub(events.final_text),
        "requests": relay.requests, "refusals": scrub(relay.refusals),
        "upstream_errors": scrub(relay.upstream_errors),
        "ledger": os.path.basename(ledger) if requests or relay.refusals else None,
        "tokens": tokens, "billing": cfg.billing, "cost": cost,
        "provider": {"pinned": cfg.pins.get(model), "served": served},
        "wall_s": round(wall_s, 3), "lookup_wait_s": round(lookup_s, 3), "retry_wait_s": round(retry_s, 3),
        "agent_exit": status, "stderr_tail": stderr,
        "transcript": {kind: {"file": w.name, "cut": w.cut, "dropped_bytes": w.dropped, "late_bytes": w.late}
                       for kind, w in (("events", events_t), ("stderr", err_t))},
        "transcript_error": transcript_error,
        "extraction": extraction,
        "code": code, "started_utc": started, "finished_utc": finished,
    }
    if relay.retries:
        record["retries"] = relay.retries
    if "start" in pr:                       # tasks with starting code only
        record["start"] = pr["start"]
    if P.is_questions(tcfg):
        record.update(task_kind=P.QUESTIONS, code_files=pr["code_files"], forbidden_tool_calls=events.forbidden,
                      unverified=record["unverified"] + ["forbidden_tool_calls"])
    if plan_record is not None:
        record.update(planner=planner, plan=plan, plan_chars=len(plan), plan_truncated=cut,
                      planner_record_id=plan_record["attempt_id"],
                      planner_record_sha256=plan_record[A.CHECKSUM_FIELD])
    return redact(well_formed(record))         # in this order: the key is taken out of what is written


def ledger_path(rec_path):
    return rec_path[:-len(".json")] + ".ledger.jsonl"


def _cut_short(stem, n):
    """Whether an earlier set_aside to .void-<n> moved the ledger of the record still here, and stopped there. A record
    without a ledger never had one to move: the ledger under that number is then another run's."""
    if (not os.path.lexists("%s.void-%d.ledger.jsonl" % (stem, n)) or os.path.lexists("%s.void-%d.json" % (stem, n))
            or os.path.lexists(stem + ".ledger.jsonl")):
        return False
    try:
        with open(stem + ".json", encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(rec, dict) and rec.get("ledger") is not None


def set_aside(rec_path):
    """Renames the record, grade and ledger of an attempt to .void-<n>. The ledger still counts in the budget.
    The record goes last, so that an interrupted rename is finished by the next --rerun-void, under the same number."""
    stem = rec_path[:-len(".json")]
    suffixes = (".ledger.jsonl", ".grade.json", ".json")
    folder, base = os.path.split(stem)
    void = re.compile(re.escape(base) + r"\.void-(\d+)(%s)" % "|".join(map(re.escape, suffixes)))
    n = max((int(m[1]) for m in map(void.fullmatch, os.listdir(folder)) if m), default=0)
    if not _cut_short(stem, n):
        n += 1
    for suffix in suffixes:
        if os.path.lexists(stem + suffix):
            os.rename(stem + suffix, "%s.void-%d%s" % (stem, n, suffix))


def grade_one(cfg, tcfg, rec, rec_path):
    """Grade the copied program in a fresh no-network container (run.py's grade_attempt)."""
    if rec["outcome"] == R.ENDPOINT_ERROR:
        return R.write_grade(rec_path, rec, R.not_graded(R.ENDPOINT_ERROR))
    if P.is_questions(tcfg):
        reply, _ = last_reply(rec)
        return R.write_grade(rec_path, rec, AN.grade(tcfg["tests_dir"], reply, rec["forbidden_tool_calls"]))
    if rec["extraction"]["status"] != "ok" or rec.get("code") is None:
        grade = R.not_graded("extraction-" + rec["extraction"]["status"])
        if tcfg.get("start") is not None:
            grade["start"] = R.start_grade(tcfg, rec["language"], rec["rung"], None, [])
        return R.write_grade(rec_path, rec, grade)
    work = os.path.join(cfg.archive, ".work", rec["attempt_id"], "grade")     # not the folder the agent wrote in
    remove_tree(work)
    grade = R.grade_attempt(cfg, rec["task"], tcfg, rec["language"], rec["rung"], rec["code"], work)
    remove_tree(os.path.join(work, "build"))
    if tcfg.get("start") is not None and grade["status"] == "graded":
        grade["start"] = R.start_grade(tcfg, rec["language"], rec["rung"], rec["code"], grade["tests"])
    return R.write_grade(rec_path, rec, well_formed(grade))


# -- the invocation ---------------------------------------------------------------------------------------------------------

def reasoning_of(rec):
    """The reasoning setting in a record's fingerprint, or None."""
    return rec["fingerprint"]["extra_body"].get("reasoning")


def max_tokens_of(rec):
    """The output limit in a record's fingerprint."""
    return rec["fingerprint"]["max_tokens"]


def from_planner_record(cfg, of, without, task, language, rung, repeat):
    """of(the planner's record) for one worker record, and without a record that can be read `without`, the setting a
    new one would be made with. (preflight names a planner record that is corrupt.)"""
    path = A.record_path(cfg.archive, role_slug(cfg.planner, "planner"), task, language, rung, repeat)
    if os.path.exists(path):
        try:
            return of(A.load_verified(path))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            pass
    return without


def planner_reasoning_of(cfg, task, language, rung, repeat):
    """The planner's reasoning setting for one worker record."""
    return from_planner_record(cfg, reasoning_of, cfg.reasoning.get(cfg.planner), task, language, rung, repeat)


def planner_max_tokens_of(cfg, task, language, rung, repeat):
    """The planner's output limit for one worker record."""
    return from_planner_record(cfg, max_tokens_of, cfg.model_max_tokens[cfg.planner], task, language, rung, repeat)


def differences(cfg, tcfg, old, model, language, rung, repeat, versions, role, planner=None, planner_reasoning=None,
                planner_max_tokens=None):
    """The names of the settings in which the fingerprint `old` is not that of this invocation."""
    where = (language, rung, repeat, versions, role, planner, planner_reasoning, planner_max_tokens)
    try:
        new = fingerprint(cfg, model, tcfg, *where)
    except (OSError, ValueError, KeyError):         # the prompt can no longer be built, so it is not the same
        new = fingerprint(cfg, model, None, *where)
        del new["files_sha256"]                     # prompt_sha256 already says that these are not the same settings
        if tcfg is not None and marked(role, tcfg):
            new["test_version"] = tcfg.get("tests_version")
    if tcfg is None:                                # the task has left the tasks file: nothing to compare these with
        for name in ("prompt_sha256", "test_version", "planner_prompt_sha256", "files_sha256"):
            new.pop(name, None)
    if role == ROLE and planner is None and "template_sha256" not in old:
        del new["template_sha256"]                  # a worker record made before the roles: its prompt hash stands
    differing = {k for k in new if k not in old or old[k] != new[k]}
    if "planner_max_tokens" in old and "planner_max_tokens" not in new:     # there only where the limits differ
        differing.add("planner_max_tokens")
    return differing


# A planner's record may have been made by another invocation, on another endpoint, kernel or WSL version: a worker
# takes its plan all the same.
ENDPOINT_FIELDS = {"url", "provider"}
PLAN_IGNORED = ENDPOINT_FIELDS.union(R.HOST_FIELDS)


def plan_ignored(cfg):
    """The fields of a planner's record that need not be those of this invocation. On an endpoint that takes no
    reasoning setting, extra_body (which holds only that) is one: the planner may have run with one elsewhere."""
    return PLAN_IGNORED if cfg.kind == "openrouter" else PLAN_IGNORED | {"extra_body"}


def preflight(cfg, tasks, versions):
    """False, after saying why, if a record of these models is corrupt or was made with other settings; as run.py's.
    With --planner the planner's records count too."""
    folders = [(model, cfg.role, cfg.planner, set()) for model in cfg.models]
    if cfg.planner is not None:
        folders.append((cfg.planner, "planner", None, plan_ignored(cfg)))
    different, names, factors, causes = 0, set(), set(), set()
    stale, hashes = [], {}
    for model, role, planner, ignored in folders:
        for path in R.stored_records(os.path.join(cfg.archive, role_slug(model, role, planner))):
            try:
                rec = A.load_verified(path)
                old, task = rec["fingerprint"], rec["task"]
                tcfg = P.recorded_start(tasks.get(task), task, cfg.tasks, rec)
                where = (rec["language"], rec["rung"], rec["repeat"], versions)
                effort = None if planner is None else planner_reasoning_of(cfg, task, *where[:3])
                limit = None if planner is None else planner_max_tokens_of(cfg, task, *where[:3])
                differing = differences(cfg, tcfg, old, model, *where, role, planner, effort, limit) - ignored
                if tcfg is None and rec.get("task_kind") == P.QUESTIONS:
                    differing.discard("template_sha256")    # its instructions are of a kind of task no longer known
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                print("ABORT: corrupt record %s (it is never overwritten; move it aside)" % path, file=sys.stderr)
                return False
            if differing:
                different += 1
                names |= differing
                if "machine_factor" in differing:
                    factors.add(str(old.get("machine_factor")))
                causes |= {R.host_cause(differing, old, versions)} - {None}
                continue                    # the test version says enough about the tests of such a record
            if not marked(role, tasks.get(task)):
                continue
            try:
                changed = R.changed_tests(cfg, tasks.get(task), path, rec, hashes)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                print("ABORT: corrupt marking %s, or its test files cannot be read (move it aside)"
                      % A.grade_path(path), file=sys.stderr)
                return False
            if changed:
                stale.append((task, changed))
    if different:
        note = ("; machine_factor recorded %s, now %s" % (", ".join(sorted(factors)), versions["machine_factor"])
                if factors else "")
        print("resume: %d records were made with other settings (differing: %s%s); use another --archive or move them aside%s"
              % (different, ", ".join(sorted(names)), note, R.machine_note(causes, names)), file=sys.stderr)
    if stale:
        print(R.tests_note(stale), file=sys.stderr)
    return not (different or stale)


def load_plan_record(cfg, path, tcfg, task, language, rung, repeat, versions):
    """The planner's record at `path`, or None, after saying why, if it cannot be taken: corrupt, not the planner's
    record of this attempt, or made with other settings."""
    aid = A.attempt_id(role_slug(cfg.planner, "planner"), task, language, rung, repeat)
    try:
        rec = A.load_verified(path)
        same = (rec["kind"], rec["role"], rec["attempt_id"]) == ("agent-attempt", "planner", aid)
        same = same and isinstance(rec["outcome"], str)
        differing = differences(cfg, tcfg, rec["fingerprint"], cfg.planner, language, rung, repeat, versions,
                                "planner") - plan_ignored(cfg)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("ABORT: corrupt record %s (it is never overwritten; move it aside)" % path, file=sys.stderr)
        return None
    if not same or differing:
        print("ABORT: %s is not a planner record for %s with these settings%s; use another --archive or move it aside"
              % (path, aid, " (differing: %s)" % ", ".join(sorted(differing)) if differing else ""), file=sys.stderr)
        return None
    return rec


def run_model(cfg, model, tasks, versions, trusted_table, money, tried):
    """All attempts of one model. Returns the exit code. `tried` holds the planner records made by this invocation,
    which --rerun-void does not run a second time."""
    slug = role_slug(model, cfg.role, cfg.planner)
    done, skipped, regraded, unplanned, errors = [], [], [], [], 0
    consecutive = dict.fromkeys(ROLES, 0)       # per role: a planner that answers must not hide a worker that does not
    capped_out = False
    stopped = False             # a run of this model was not started because of --stop-at
    held = None                 # why the last attempt() started nothing

    def finish(code):
        summ = A.seal({"kind": "run-summary", "harness_version": A.HARNESS_VERSION, "model": model, "role": cfg.role,
                       "planner": cfg.planner, "finished_utc": R.utc_now(), "attempted": done, "skipped": skipped,
                       "grade_only": regraded, "no_plan": unplanned, "errors": errors, "exit": code,
                       "versions": dict(versions, test_versions={t: tasks[t].get("tests_version") for t in cfg.tasks})})
        A.write_json_atomic(os.path.join(cfg.archive, slug, "run-%s.json" % R.file_stamp()), summ)
        print("done: %d attempted, %d skipped, %d grade-only, %d errors" % (len(done), len(skipped), len(regraded), errors)
              + (", %d not run for want of a plan" % len(unplanned) if unplanned else ""))
        return code

    def attempt(cell, role, model, rec_path, aid, rerun, plan_record=None):
        """Makes, records and marks one run. Returns (record, None), (None, None) if the cost cap or --stop-at holds it
        back (`held` then says which), or (None, the exit code that ends this model)."""
        nonlocal errors, capped_out, stopped, held
        task, language, rung, repeat = cell
        tcfg = tasks[task]
        if not money.may_send():
            capped_out, held = True, "not sent (cost cap reached)"
            print("%s %s" % (aid, held))
            return None, None
        if R.past(cfg.stop_at):             # before a void record or a cut-off ledger is set aside
            stopped, held = True, R.NOT_STARTED
            print("%s %s" % (aid, held))
            return None, None
        if not R.run_gate(cfg.gate_cmd):
            print("ABORT: gate command failed before %s; nothing written for it" % aid, file=sys.stderr)
            return None, 3
        left = running_agents()             # one may still be writing in a folder that is about to be removed
        if left is None or left:
            print("ABORT: %s before %s; nothing written for it" % (
                "podman cannot list the containers" if left is None else
                "an agent container is still running (%s; stop it, or wait for the other run)" % ", ".join(left), aid),
                file=sys.stderr)
            return None, 3
        if rerun or os.path.lexists(ledger_path(rec_path)):     # a ledger with no record: a run that was cut off
            set_aside(rec_path)
        try:
            rec = run_attempt(cfg, tcfg, model, task, language, rung, repeat, versions, trusted_table, money, rec_path,
                              role, plan_record)
        except NotStarted as exc:
            print("ABORT: the agent did not start for %s (no record written): %s" % (aid, exc), file=sys.stderr)
            return None, finish(3)
        except T.TranscriptError as exc:
            print("ABORT: a transcript cannot be opened for %s (nothing launched, no record written): %s" % (aid, exc),
                  file=sys.stderr)
            return None, finish(3)
        A.write_record(rec_path, rec)
        rec = A.load_verified(rec_path)
        graded = marked(role, tcfg)
        said = (" program=%s" % rec["extraction"]["branch"] if ROLES[role]["graded"]
                else " chars=%d" % len(rec["final_text"]))
        print("%s %s%s turns=%d wall=%ss%s" % (aid, rec["outcome"], "/" + rec["cap_limit"] if rec["capped"] else "",
                                               rec["turns"], rec["wall_s"], said))
        R.warn_unreasoned(cfg, model, aid, rec["outcome"] != R.ENDPOINT_ERROR and C.got_reply(rec),
                          rec["tokens"]["reasoning"])
        done.append(aid)
        if rec["outcome"] == R.ENDPOINT_ERROR:
            errors += 1
            consecutive[role] += 1
            if graded:
                grade_one(cfg, tcfg, rec, rec_path)
        else:
            consecutive[role] = 0
            if graded and not cfg.no_grade:
                g = grade_one(cfg, tcfg, rec, rec_path)
                print("%s grade %s%s" % (aid, g.get("status"),
                                         "" if g.get("status") != "graded" else (" pass" if R.passed(g) else " fail")))
        if rec["transcript_error"]:         # before the other stops: it always ends the batch
            print("ABORT: a transcript of %s was not written in full (%s)" % (aid, rec["transcript_error"]),
                  file=sys.stderr)
            if money.unknown:
                print("cost unknown for a request in %s: check it on the provider's account" % money.unknown,
                      file=sys.stderr)
            return None, finish(7)
        if money.unknown:
            print("cost unknown for a request in %s: check it on the provider's account; the next run stops until the "
                  "ledger holds the cost or has been moved out of the archive" % money.unknown, file=sys.stderr)
            return None, finish(6)
        if consecutive[role] >= cfg.max_consecutive_errors:
            print("ABORT: %d consecutive endpoint errors" % consecutive[role], file=sys.stderr)
            return None, finish(5)
        return rec, None

    for cell in R.matrix(cfg, tasks):
        task, language, rung, repeat = cell
        tcfg = tasks[task]
        rec_path = A.record_path(cfg.archive, slug, task, language, rung, repeat)
        aid = A.attempt_id(slug, task, language, rung, repeat)
        rerun = False
        if os.path.exists(rec_path):
            try:
                rec = A.load_verified(rec_path)
            except ValueError as exc:
                print("ABORT: %s (corrupt record is never overwritten; move it aside)" % exc, file=sys.stderr)
                return 2
            rerun = cfg.rerun_void and rec["outcome"] == R.ENDPOINT_ERROR
            if not rerun:
                if marked(cfg.role, tcfg) and not os.path.exists(A.grade_path(rec_path)) and (rec["outcome"] == R.ENDPOINT_ERROR
                                                                              or not cfg.no_grade):
                    if not R.run_gate(cfg.gate_cmd):
                        print("ABORT: gate failed before grading %s" % aid, file=sys.stderr)
                        return 3
                    grade = grade_one(cfg, tcfg, rec, rec_path)
                    regraded.append(aid)
                    print("%s grade-only %s" % (aid, grade.get("status")))
                else:
                    skipped.append(aid)
                    print("%s skip (record exists)" % aid)
                continue
        plan_record = None
        if cfg.planner is not None:
            planner_slug = role_slug(cfg.planner, "planner")
            plan_path = A.record_path(cfg.archive, planner_slug, task, language, rung, repeat)
            plan_aid = A.attempt_id(planner_slug, task, language, rung, repeat)
            void = False
            if os.path.exists(plan_path):
                plan_record = load_plan_record(cfg, plan_path, tcfg, task, language, rung, repeat, versions)
                if plan_record is None:
                    return 2
                if cfg.rerun_void and plan_record["outcome"] == R.ENDPOINT_ERROR and plan_path not in tried:
                    plan_record, void = None, True
            if plan_record is None:
                if cfg.kind == "openrouter" and not cfg.pins.get(cfg.planner):
                    print("ABORT: no provider pin for the planner: give provider in the run file, or make its records "
                          "first with --role planner", file=sys.stderr)
                    return 2
                plan_record, code = attempt(cell, "planner", cfg.planner, plan_path, plan_aid, void)
                if code is not None:
                    return code
                if plan_record is None:         # the planner is held back, and so is the worker
                    print("%s %s" % (aid, held))
                    continue
                tried.add(plan_path)
            if plan_record["outcome"] == R.ENDPOINT_ERROR:
                unplanned.append(aid)
                print("%s not run (the planner's run is void; --rerun-void runs it again)" % aid)
                continue
        code = attempt(cell, cfg.role, model, rec_path, aid, rerun, plan_record)[1]
        if code is not None:
            return code
    return finish(6 if capped_out else R.STOPPED if stopped else 0)


def parse_args(argv):
    """The options as typed; names and meanings are run.py's. One that a run file may hold is None until resolved."""
    if any(a == "--api-key" or a.startswith("--api-key=") for a in argv):
        raise R.UsageError("--api-key was removed; put the key in a key file (see harness/README.md)")
    ap = R.Parser(prog="agent_run.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                  allow_abbrev=False)
    for name in ("--run-file", "--base-url", "--model", "--tasks", "--languages", "--rungs", "--gate-cmd"):
        ap.add_argument(name, default=None)
    ap.add_argument("--role", default=ROLE, choices=tuple(ROLES), help="the role to run (default worker)")
    ap.add_argument("--planner", default=None, help="a model whose plan each worker is given")
    ap.add_argument("--billing", default=None, choices=CF.BILLING)
    for name, kind in (("--repeats", int), ("--seed-base", int), ("--max-tokens", int), ("--temperature", float),
                       ("--budget-usd", float), ("--sandbox-mem-mb", int), ("--sandbox-cpus", float)):
        ap.add_argument(name, type=kind, default=None)
    ap.add_argument("--archive", default=DEFAULT_ARCHIVE, help="archive root (default results-agent/)")
    ap.add_argument("--tasks-file", default=P.TASKS_PATH)
    ap.add_argument("--report-style", default=None)
    ap.add_argument("--no-grade", action="store_true")
    ap.add_argument("--start-cache", default=None, metavar="DIR",
                    help="folder that keeps the starting-program checks that passed, so that they are not made again")
    ap.add_argument("--no-start-cache", action="store_true", help="mark every starting program, whatever --start-cache holds")
    ap.add_argument("--stop-at", type=R.utc_time, default=None, metavar="TIME",
                    help="UTC time, as 2027-01-31T18:00:00Z, from which no run of a role is started (exit 8)")
    ap.add_argument("--limits-json", default=R.DEFAULT_LIMITS)
    ap.add_argument("--machine-factor", type=float, default=1.0)
    ap.add_argument("--tests-list", default=None)
    ap.add_argument("--trusted-json", default=R.DEFAULT_TRUSTED)
    ap.add_argument("--socket-dir", default=None,
                    help="folder for the relay's sockets (default .scratch/ar in the repository); keep its path short")
    ap.add_argument("--compile-timeout-s", type=float, default=120.0)
    ap.add_argument("--max-consecutive-errors", type=int, default=3)
    ap.add_argument("--rerun-void", action="store_true", help="run again the attempts that ended in an endpoint error")
    ap.add_argument("--dry-run", action="store_true", help="print the matrix and recorded spend; no network, no gate")
    cfg = ap.parse_args(argv)
    if cfg.planner is not None and (cfg.role != ROLE or not cfg.planner):
        raise R.UsageError("--planner names the planner's model, for worker runs only")
    cfg.cap_s = None            # config.resolve fills it; an agent run's wall limit is the role's wall_s
    try:
        for name, item in (("tasks", str), ("languages", str), ("rungs", int)):
            value = getattr(cfg, name)
            if value is not None:
                setattr(cfg, name, [item(t) for t in value.split(",") if t])
    except ValueError:
        raise R.UsageError("bad value for --rungs") from None
    if cfg.tests_list is None and os.path.abspath(cfg.tasks_file) == P.TASKS_PATH:
        cfg.tests_list = R.DEFAULT_TESTS_LIST
    return cfg


def dry_run(cfg, tasks):
    attempts = recorded = 0
    plans = {}          # planner record path: whether it is there
    for model in cfg.models:
        slug = role_slug(model, cfg.role, cfg.planner)
        for task, language, rung, repeat in R.matrix(cfg, tasks):
            pr = build_prompt(tasks[task], rung, language, cfg.agent["command_s"], cfg.role)
            exists = os.path.exists(A.record_path(cfg.archive, slug, task, language, rung, repeat))
            print("%s prompt=%s exists=%s" % (A.attempt_id(slug, task, language, rung, repeat),
                                              pr["prompt_sha256"][:12], exists))
            attempts += 1
            recorded += exists
            if cfg.planner is not None and not exists:
                path = A.record_path(cfg.archive, role_slug(cfg.planner, "planner"), task, language, rung, repeat)
                plans[path] = os.path.exists(path)
    if cfg.planner is not None:
        print("planner runs: %d recorded, %d to run" % (sum(plans.values()), len(plans) - sum(plans.values())))
    if cfg.billing == "per-request":
        known, unknown = recorded_costs(cfg.archive)
        budget = "%s, recorded spend: %.6g USD" % (
            "cap not set" if cfg.budget_usd is None else "cap %.6g USD" % cfg.budget_usd, math.fsum(known))
        if unknown:
            budget += " known, plus %d of unknown cost" % len(unknown)
    else:
        budget = "none (billing %s)" % cfg.billing
    limits = agent_limits(cfg, cfg.role)
    print("models: %d, attempts: %d (%d recorded, %d to run), limits: %d turns, %g s, budget: %s"
          % (len(cfg.models), attempts, recorded, attempts - recorded, limits["turns"], limits["wall_s"], budget))


def main(argv=None):
    try:
        cfg = parse_args(argv if argv is not None else sys.argv[1:])
        typed = cfg.base_url is not None            # read now: configure() fills it in
        R.configure(cfg)
        run_file = CF.load_run_file(cfg.run_file) if cfg.run_file is not None else None
        cfg.agent = CF.agent_settings(run_file)
        if cfg.planner is not None:     # --model cut the list down: a planner keeps its own entry's pin all the same
            own = CF.model_entry(run_file, cfg.planner)
            pin = cfg.pins.setdefault(cfg.planner,
                                      None if typed else own.get("provider") or (run_file or {}).get("provider"))
            if pin and cfg.kind != "openrouter":
                raise CF.ConfigError("a provider pin is only for an openrouter endpoint")
            effort = cfg.reasoning.setdefault(cfg.planner, None if typed else own.get("reasoning"))
            if effort and cfg.kind != "openrouter":
                raise CF.ConfigError("a reasoning setting is only for an openrouter endpoint")
            cfg.model_max_tokens.setdefault(cfg.planner, (None if typed else own.get("max_tokens")) or cfg.max_tokens)
    except R.UsageError as exc:
        print("usage: %s" % exc, file=sys.stderr)
        return 2
    except CF.ConfigError as exc:
        print("config: %s" % exc, file=sys.stderr)
        return 2
    try:
        C.check_endpoint(cfg.base_url, cfg.api_key)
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
    asking = [t for t in cfg.tasks if P.is_questions(tasks[t])]
    if asking and "questions" not in ROLES[cfg.role]:
        print("usage: task %s asks questions: run it with --role scout" % asking[0], file=sys.stderr)
        return 2
    try:
        P.check_questions(tasks, cfg.tasks, cfg.languages)
    except ValueError as exc:
        print("questions: %s" % exc, file=sys.stderr)
        return 2
    try:
        P.choose_start(tasks, cfg.tasks, cfg.languages, cfg.report_style)
        check_prompt_sizes(cfg, tasks)
    except (OSError, ValueError) as exc:
        print("starting code: %s" % exc, file=sys.stderr)
        return 2
    try:
        trusted_table = TR.load(cfg.trusted_json)
    except (OSError, ValueError) as exc:
        print("trusted table: %s" % exc, file=sys.stderr)
        return 2
    checked = [t for t in cfg.tasks if marked(cfg.role, tasks[t])]
    if cfg.tests_list and not cfg.dry_run and not cfg.no_grade and checked:
        try:
            folders = {os.path.basename(tasks[t]["tests_dir"]) for t in checked}
            roots = {os.path.dirname(tasks[t]["tests_dir"]) for t in checked}
            listing = testfiles.load_list(cfg.tests_list)
            testfiles.check_versions(listing, {os.path.basename(t["tests_dir"]): t.get("tests_version") for t in tasks.values()})
            for root in roots:
                testfiles.verify(listing, root, folders)
        except (OSError, ValueError) as exc:
            print("test files: %s (download them with harness/tools/fetch_tests)" % exc, file=sys.stderr)
            return 2
    if not cfg.dry_run and not cfg.no_grade and ROLES[cfg.role]["graded"]:
        try:
            R.check_fails(cfg, tasks)
        except ValueError as exc:
            print("starting code: %s" % exc, file=sys.stderr)
            return 2
    if not cfg.dry_run and not cfg.no_grade:
        try:
            R.check_expected(tasks, checked)
        except ValueError as exc:
            print("questions: %s" % exc, file=sys.stderr)
            return 2
    cfg.archive = os.path.abspath(cfg.archive)
    cfg.socket_dir = os.path.abspath(SOCKET_ROOT if cfg.socket_dir is None else cfg.socket_dir)
    try:
        check_socket_dir(cfg.socket_dir)
    except ValueError as exc:
        print("socket folder: %s" % exc, file=sys.stderr)
        return 2
    if cfg.dry_run:
        dry_run(cfg, tasks)
        return 0
    try:
        versions = dict(R.run_versions(cfg), agent_version=agent_version())
    except (OSError, subprocess.CalledProcessError):
        print("cannot work out the container versions", file=sys.stderr)
        return 2
    if not preflight(cfg, tasks, versions):
        return 2
    if not cfg.no_grade and ROLES[cfg.role]["graded"]:
        try:
            if not R.timed_start_checks(cfg, tasks, versions):
                print("ABORT: gate failed before marking a starting program", file=sys.stderr)
                return 3
        except ValueError as exc:
            print("starting code: %s" % exc, file=sys.stderr)
            return 2
    money = R.Money(cfg)
    if money.counts:
        code = add_recorded_costs(cfg, money)
        if code:
            return code
    failure, stopped, tried = 0, False, set()
    for model in cfg.models:
        code = run_model(cfg, model, tasks, versions, trusted_table, money, tried)
        if code in (2, 3, 7) or money.unknown:
            return code
        if code == R.STOPPED:
            stopped = True
        elif code != 6:
            failure = failure or code
    if money.refused:
        print("cost cap reached: %.6g USD spent of %.6g; nothing more was sent" % (money.spent(), money.cap), file=sys.stderr)
        return 6
    if stopped:
        print(R.STOP_NOTE, file=sys.stderr)
        return failure or R.STOPPED
    return failure


def _terminated(signum, frame):
    for other in SIGNALS:       # a second signal must not interrupt the stopping of the container
        signal.signal(other, signal.SIG_IGN)
    raise KeyboardInterrupt(signum)     # so that the container is stopped and the relay closed on the way out


def entry(argv=None):
    """main() as a program. SIGHUP, SIGINT and SIGTERM end it with one line and exit status 128 + the signal."""
    for signum in SIGNALS:
        signal.signal(signum, _terminated)
    try:
        return main(argv)
    except KeyboardInterrupt as exc:
        signum = exc.args[0] if exc.args else signal.SIGINT
        try:
            print("stopped by %s" % signal.Signals(signum).name, file=sys.stderr)
        except OSError:         # after a hang-up the terminal may be gone
            pass
        return 128 + signum


if __name__ == "__main__":
    sys.exit(entry())
