"""A pass-through relay between the agent and the model endpoint, on a unix socket (stdlib only).

One Relay serves one role of one run. The agent, which has no network, posts its chat requests to the socket; the relay
rebuilds each body from an allowlist, adds the key, forwards one request at a time and passes the streamed reply on line
by line. A request answered with 429 or 500 to 599 is sent again (client.retry_wait) while the agent waits: one request
of the agent's, with one "start" and one "end" line, whatever the number of tries. It holds the request cap and the
budget, and writes a ledger: one JSON line, fsynced, before a request is sent and another when it ends.

    with Relay(cfg, money, Role(...), socket_path, ledger_path) as relay:
        ...run the agent; on a kill, relay.abort()...
    relay.requests, relay.refusals, relay.upstream_errors, relay.retries, money.unknown, relay.lookup_wait_s(),
    relay.retry_wait_s()

`cfg` is what run.py's configure() leaves (base_url, kind, billing, api_key, budget_usd, pins) and `money` is the one
run.Money of the invocation. A URL or key refused by client.check_endpoint raises ValueError before anything is made.

Ledger lines, by "event": "start" (before sending), "id" (the reply's id, as soon as it is known, so that the cost of a
request with no "end" line can be looked up), "end" (its "retries" lists each try that was repeated) and "refused"
(nothing was sent).
"""
import dataclasses
import http.client
import json
import os
import re
import select
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import client as C       # noqa: E402
import run as R          # noqa: E402

PATH = "/v1/chat/completions"
MAX_BODY = 8 << 20              # longest request body taken from the agent
MAX_CONNECTIONS = 8             # live at once; one more is closed unread
CLIENT_S = 60.0                 # longest wait for the agent to send, or to take, the next bytes
LINGER_S = 5.0                  # longest spent taking the rest of a refused request's body
SOCKET_PATH_BYTES = 107         # sun_path holds 108 with the closing NUL
ERROR_SEARCH = 64 << 10         # most of a non-200 body searched for the context-length pattern
MAX_REFUSALS = 20               # noted per reason: the agent must not fill the disk with refused requests
ROLES = ("system", "developer", "user", "assistant", "tool")
FIXED_FIELDS = ("type", "role", "format", "id")     # in a delta: whole values repeated by each piece, never joined
# Best-effort scrub of the upstream text kept in the ledger: a server may echo a masked key that no redaction knows.
# It is not a guarantee. Masked forms (asterisks, an ellipsis, a key prefix) become [token]. The lookbehind lets the
# first two forms start only where a run starts, which keeps the matching linear.
TOKEN_LIKE = re.compile(r"(?<![\w-])(?:[\w-]*\*{2,}[\w*-]*|[\w-]{2,}(?:\.{3}|…)[\w-]{2,})"
                        r"|\b(?:sk|pk|rk)[-_][\w.*…-]*", re.I | re.ASCII)
SCRUB_CHARS = 4096              # text cut to this before scrubbing: keeps the scrub's work bounded


def scrub_text(message):
    """Best-effort removal of masked keys from upstream text."""
    return TOKEN_LIKE.sub("[token]", message[:SCRUB_CHARS])


# What llama-server, OpenAI-style servers and OpenRouter say when a conversation no longer fits the model.
CONTEXT_LENGTH = re.compile(r"context_length_exceeded|exceed_context_size|maximum context length|"
                            r"exceeds? the (?:available )?context|context (?:length|size|window) (?:is )?exceeded", re.I)


@dataclasses.dataclass
class Role:
    """What one role sends and is limited to. The request cap is twice the turn cap, so that turns run out first."""
    name: str
    model: str
    turns: int
    max_tokens: int
    seed: int
    temperature: float = None       # None: not sent
    reasoning: dict = None          # the model's "reasoning" setting; None: not sent
    idle_s: float = 1200.0          # longest silence of the endpoint; the run's wall limit is the caller's

    @property
    def max_requests(self):
        return 2 * self.turns


def _text(value, what):
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % what)
    return value


def _content(value):
    """Text only: a string, null, or a list of text parts. Nothing that names a URL or a file."""
    if value is None or isinstance(value, str):
        return value
    if not isinstance(value, list) or not all(isinstance(p, dict) and p.get("type") == "text" for p in value):
        raise ValueError("message content must be text")
    return [{"type": "text", "text": _text(p.get("text"), "a text part")} for p in value]


MAX_DETAILS = 256               # entries of reasoning_details kept on one message
MAX_DETAIL_ITEMS = 64           # items in a list inside one entry


def _details_ok(value):
    """Whether `value` is a list of at most MAX_DETAILS dicts whose values are strings, numbers, null or short lists of
    those; the keys are strings. Anything else is not forwarded (the caller drops all of it)."""
    def scalar(v):
        return v is None or isinstance(v, (str, int, float)) and not isinstance(v, bool)

    def field(v):
        return scalar(v) or isinstance(v, list) and len(v) <= MAX_DETAIL_ITEMS and all(map(scalar, v))

    return (isinstance(value, list) and len(value) <= MAX_DETAILS
            and all(isinstance(d, dict) and all(isinstance(k, str) and field(v) for k, v in d.items()) for d in value))


def _message(m):
    if not isinstance(m, dict) or m.get("role") not in ROLES:
        raise ValueError("each message needs a known role")
    out = {"role": m["role"], "content": _content(m.get("content"))}
    if m["role"] == "tool":
        out["tool_call_id"] = _text(m.get("tool_call_id"), "tool_call_id")
    if m["role"] == "assistant":        # some thinking models refuse a tool-call turn sent back without its reasoning
        out.update({k: m[k] for k in ("reasoning_content", "reasoning", "reasoning_text") if isinstance(m.get(k), str)})
        if _details_ok(m.get("reasoning_details")):     # OpenRouter's structured form; Pi replays it as streamed
            out["reasoning_details"] = m["reasoning_details"]
    calls = m.get("tool_calls")
    if m["role"] == "assistant" and calls:
        if not isinstance(calls, list):
            raise ValueError("tool_calls must be a list")
        out["tool_calls"] = []
        for call in calls:
            f = call.get("function") if isinstance(call, dict) else None
            if not isinstance(f, dict):
                raise ValueError("a tool call needs a function")
            out["tool_calls"].append({"id": _text(call.get("id"), "a tool call id"), "type": "function",
                                      "function": {"name": _text(f.get("name"), "a tool name"),
                                                   "arguments": _text(f.get("arguments"), "tool arguments")}})
    return out


# What separates two parts of a path: / also as JSON writes it, and \ as in a Windows path or in the mount table (\134).
_SEP = r"(?:\\?/|\\134|\\{1,2})"
# What comes before a user name in a path to a home folder: /home/, /Users/ (also on a Windows drive) or /media/; or the
# start of a path inside a file system, as the mount table ("98:0 /name") and findmnt ("[/name") give it, for a /home
# that is a file system of its own.
def _homes(sep, slash, apart, word):
    return (r"((?:%s(?:home|homes|Users|media)|%s(?:home|homes|Users))%s|%s\d+:\d+ %s|\[%s)"
            % (sep, apart, sep, word, slash, slash))


_HOMES = _homes(_SEP, r"\\?/", r"(?<![\w.-])", r"\b")
# The same for JSON text that has not been parsed: a backslash there is written twice, and the letter or digits of an
# escape (\n, \t, \u001b) are not part of the word that follows.
_JSON_SLASH = r"\\{0,2}/"
_JSON_SEP = r"(?:%s|\\{1,4}134|\\{1,4})" % _JSON_SLASH
_ESCAPE = r"(?<=\\[bfnrt])|(?<=\\u[0-9a-fA-F]{4})"
_JSON_HOMES = _homes(_JSON_SEP, _JSON_SLASH, r"(?:(?<![\w.-])|%s)" % _ESCAPE, r"(?:\b|%s)" % _ESCAPE)
JSON_LOOK_BACK = 6              # the most characters before a match that a rule for JSON text looks at


NEAR = 32                       # characters before a name that a rule's match can start in, a run of numbers aside


class _Near:
    """A rule tried only around the places of `word`, which each of its matches ends with: finditer and sub give what
    `pattern` itself would give, far sooner. A match starts at most `reach` characters before its word, but for the
    numbers of a mount-table line ("98:0 /name"), which are walked back over however many they are."""

    def __init__(self, pattern, word, reach=NEAR):
        self.pattern, self.word, self.reach = pattern, word, reach

    def _spans(self, text, pos):
        """The (start, end) to search, in order and apart, for matches that start at `pos` or later."""
        start = end = -1
        at = text.find(self.word, pos)
        while at >= 0:
            first, floor = max(at - self.reach, pos), max(end, pos)
            while first > floor and (text[first - 1] in ": " or text[first - 1].isdecimal()):
                first -= 1
            if first > end:
                if end >= 0:
                    yield start, end
                start = first
            end = at + len(self.word) + 2       # +2: what a rule looks ahead at
            at = text.find(self.word, at + 1)
        if end >= 0:
            yield start, end

    def finditer(self, text, pos=0):
        for start, end in self._spans(text, pos):
            yield from self.pattern.finditer(text, start, end)

    def sub(self, replacement, text):
        parts, done = [], 0
        for match in self.finditer(text):
            parts += (text[done:match.start()], match.expand(replacement))
            done = match.end()
        return "".join(parts) + text[done:] if parts else text


def _host_scrubber():
    """A function that takes this machine's home folder, and the user name where it names a home folder (_HOMES), out
    of strings, lists and dicts. The container's mount table can show both to the agent. The name anywhere else is left
    alone: a login such as "dev" or "src" is an ordinary folder name too. Only the plain form is found: an encoded,
    split or respelt copy goes through (containers/agent/README.md). For a caller that reads a stream in pieces,
    `hold` of the function is the longest text a rule matches or looks ahead at (but for a mount-table line with more
    than some 60 characters of numbers), and `rules_for(text)` the (pattern, replacement) pairs to apply to `text`.
    `json_rules_for(text)` and `json_hold` are the same for JSON text as it came, not parsed (the transcripts)."""
    home = os.path.expanduser("~").rstrip("/")          # from HOME
    names = {os.path.basename(home), os.environ.get("USER"), os.environ.get("LOGNAME")}
    rules, json_rules = [], []
    present = sorted(filter(None, names))               # every rule holds one of these: none there, nothing to do
    if home:
        parts = home.split("/")
        for out, slash in ((rules, r"\\?/"), (json_rules, _JSON_SLASH)):
            pattern = re.compile(slash.join(map(re.escape, parts)) + r"(?![\w-])")
            out.append((_Near(pattern, parts[-1], max(NEAR, len(home) + 2 * len(parts))), "/home/user"))
    for name in sorted(filter(None, names), key=len, reverse=True):
        for out, homes in ((rules, _HOMES), (json_rules, _JSON_HOMES)):
            out.append((_Near(re.compile(homes + re.escape(name) + r"(?![\w-]|\.\w)"), name), r"\g<1>user"))

    def rules_for(text):
        return rules if any(name in text for name in present) else []      # far faster than the rules

    def scrub(value):
        if isinstance(value, str):
            for pattern, neutral in rules_for(value):
                value = pattern.sub(neutral, value)
            return value
        if isinstance(value, list):
            return [scrub(v) for v in value]
        if isinstance(value, dict):
            return {scrub(k): scrub(v) for k, v in value.items()}
        return value

    # +2: what the name rule looks ahead at; +64: what _HOMES can match before a name
    scrub.rules_for = rules_for
    scrub.hold = max([len(home) + home.count("/") + 2 if home else 0] + [len(name) + 64 for name in present])
    scrub.json_rules_for = lambda text: json_rules if rules_for(text) else []
    scrub.json_hold = max(scrub.hold, len(home) + 2 * home.count("/") + 2 if home else 0)
    return scrub


def clean_body(body, cfg, role):
    """The request to send, built from an allowlist of what the agent sent; raises ValueError on one that cannot be.

    Kept: messages (role, text content, tool calls, an assistant's reasoning text and reasoning_details), function tools and tool_choice. The
    relay sets the model, max_tokens, temperature, seed, provider pin and the role's reasoning setting, and asks for a
    stream with its usage. Anything else is dropped, a reasoning setting of the agent's own included. Messages and tools go through _host_scrubber(); messages also have the key redacted.
    """
    if not isinstance(body, dict) or body.get("stream") is not True:
        raise ValueError("only a streaming chat request is relayed")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    scrub, key = _host_scrubber(), C._Redactor(cfg.api_key)
    out = {"model": role.model, "messages": key(scrub([_message(m) for m in messages])), "stream": True,
           "stream_options": {"include_usage": True}, "max_tokens": role.max_tokens, "seed": role.seed}
    if role.temperature is not None:
        out["temperature"] = role.temperature
    if role.reasoning is not None:
        out["reasoning"] = role.reasoning
    pin = cfg.pins.get(role.model)
    if pin is not None:                 # as build_body does: the pin fields, and no stream_options
        del out["stream_options"]
        out["provider"] = C.build_body(role.model, "", 1, 0, provider=pin)["provider"]
    tools, given = [], body.get("tools")
    for tool in given if isinstance(given, list) else []:
        f = tool.get("function") if isinstance(tool, dict) and tool.get("type") == "function" else None
        if isinstance(f, dict):
            _text(f.get("name"), "a tool name")
            tools.append({"type": "function",
                          "function": {k: f[k] for k in ("name", "description", "parameters") if k in f}})
    if tools:
        out["tools"] = scrub(tools)
        choice = body.get("tool_choice")
        if choice in ("auto", "none", "required"):
            out["tool_choice"] = choice
        elif isinstance(choice, dict) and choice.get("type") == "function" and isinstance(choice.get("function"), dict):
            out["tool_choice"] = {"type": "function",
                                  "function": {"name": _text(choice["function"].get("name"), "a tool name")}}
    return out


@dataclasses.dataclass(frozen=True)
class _Pos:
    """The step of a tool-call group with no index: its first position in the list. It never equals an int index."""
    n: int


class _Split:
    """Redacts a key that arrives in pieces. Every string in a delta, but for FIXED_FIELDS and the whole-value fields of reasoning_details, holds back an end that could
    be the start of the key until a later piece settles it; the chunk that finishes a choice releases what is held.

    A field is named by its path: the choice, then object keys, and for a list item the index of its group's first item
    that has one (else a _Pos, the position of the group's first item), or in
    reasoning_details the (index, type) of its entry. As in Pi, an item of that list joins the entry before it unless
    both give an index, or a type, and they differ. What is held for an entry is released ahead of an item of another
    one, so a key split across alternating entries (index or type) is not redacted.
    A function name is held back whole, as a client may take the first one it gets, and released with the next part of
    its call. A next part equal to the held name is taken as the server repeating the name."""

    def __init__(self, redact):
        self.redact, self.held = redact, {}         # path: (text, the fixed fields of the list items on the path)
        self.entries = {}                           # path of a reasoning_details list: (index, type) of its last entry

    @staticmethod
    def whole(path):
        """Whether the field is one Pi keeps whole: in a reasoning_details entry, all but the text and summary it joins."""
        return (len(path) > 3 and path[-3] == "reasoning_details" and type(path[-2]) is tuple
                and path[-1] not in ("text", "summary"))

    def take(self, path, items, piece, last):
        if self.whole(path):
            return self.redact(piece)               # only a whole key is found: a held end would become a junk entry
        held = self.held.pop(path, ("",))[0]
        if path[-1] == "name" and held and self.redact(piece) == held:
            piece = ""                              # the whole name again, not its next part
        text = self.redact(held + piece)
        if not last:
            safe = self.redact.drop_partial(text)
            if len(safe) < len(text):
                cut = 0 if path[-1] == "name" else len(safe)
                self.held[path] = (text[cut:], items)
                return text[:cut]
        return text

    def walk(self, value, path, items, last, seen):
        """`value` with its strings passed through take(); `seen` gets the paths of the strings and list items."""
        if isinstance(value, str):
            seen.add(path)
            return self.take(path, items, value, last)
        if isinstance(value, dict):
            return {k: v if k in FIXED_FIELDS else self.walk(v, path + (k,), items, last, seen) for k, v in value.items()}
        if not isinstance(value, list):
            return value
        out, details = [], path[-1] == "reasoning_details"
        steps, ends = ({}, {}) if details else self.groups(value)
        for n, item in enumerate(value):
            if isinstance(item, dict):
                fixed = {k: item[k] for k in ("index",) + FIXED_FIELDS if k in item}
                final = last
                if details:
                    step = self.entry(path, items, item, fixed, out)
                    final = last and n == len(value) - 1     # the items of one finishing delta are still joined
                else:
                    step = steps[n]
                    final = last and n == ends[step]
                seen.add(path + (step,))
                item = self.walk(item, path + (step,), items + (fixed,), final, seen)
            out.append(item)
        return out

    @staticmethod
    def index_of(value):
        """The tool-call index Pi would use. Pi keys a Map on a JSON number, which is a double there: 1.0 is 1, integers above
        2**53 that round to one double are one key, a huge int is Infinity, and a bool, string or null is none. NaN is none too."""
        if type(value) not in (int, float):
            return None
        try:
            key = float(value)
        except OverflowError:
            key = float("inf") if value > 0 else float("-inf")
        return key if key == key else None

    @staticmethod
    def groups(value):
        """The step of each dict item of a list delta, and the last position of each step. Items that Pi would join into one
        call share a step. Pi looks an item up by its int index (any int, negative too), else by a non-empty id, else starts
        a call. A call keeps its first index only, and an id is always (re)pointed at the call it was seen on. The step is
        the index of the call's first item that has one, else a _Pos of its first position, which no index can equal."""
        by_index, by_id, lead, own = {}, {}, {}, {}         # lead: position -> position of its group's first item
        for n, item in enumerate(value):
            if not isinstance(item, dict):
                continue
            index, ident = item.get("index"), item.get("id")
            index = _Split.index_of(index)
            ident = ident if isinstance(ident, str) and ident else None
            g = by_index.get(index) if index is not None else None
            if g is None and ident is not None:
                g = by_id.get(ident)
            g = n if g is None else g
            lead[n] = g
            if index is not None and g not in own:
                by_index[index] = g
                own[g] = index
            if ident is not None:
                by_id[ident] = g
        steps, ends = {}, {}
        for n, g in lead.items():
            steps[n] = own.get(g, _Pos(g))
            ends[steps[n]] = n
        return steps, ends

    def entry(self, path, items, item, fixed, out):
        """The (index, type) of the entry that `item` of the reasoning_details list at `path` belongs to. What is held for
        the list's last entry moves with it if that is the same one, else it is released into `out`, ahead of the item."""
        new = (self.index_of(item.get("index")),
               item["type"] if isinstance(item.get("type"), str) else None)
        old = self.entries.get(path)
        same = old is not None and all(a is None or b is None or a == b for a, b in zip(old, new))
        key = tuple(b if a is None else a for a, b in zip(old, new)) if same else new
        self.entries[path] = key
        depth, size, released = len(items), len(path), None
        for w in [w for w in self.held if w[:size] == path]:
            text, held = self.held.pop(w)
            if same:
                moved = dict(held[depth], **fixed)
                moved.update((k, v) for k, v in zip(("index", "type"), key) if v is not None)
                self.held[path + (key,) + w[size + 1:]] = (text, held[:depth] + (moved,) + held[depth + 1:])
            else:
                if released is None:
                    released = dict(held[depth])
                    out.append(released)
                self.put(released, w[size + 1:], held[depth + 1:], text)
        return key

    @staticmethod
    def put(node, path, items, text):
        """Appends `text` to the field at `path` under `node`, making what is missing on the way. In reasoning_details the
        entry held for is the list's last one."""
        items = iter(items)
        for step, following in zip(path, path[1:]):
            if type(step) in (int, float, tuple, _Pos):
                fixed = next(items)
                if type(step) is tuple:
                    found = [x for x in node if isinstance(x, dict)][-1:]
                elif type(step) is _Pos:
                    found = [x for x in node[step.n:][:1] if isinstance(x, dict)]
                else:
                    found = [x for n, x in enumerate(node) if isinstance(x, dict) and _Split.index_of(x.get("index")) == step]
                if not found:
                    found = [dict(fixed)]
                    node.append(found[0])
                node = found[0]
            else:
                kind = list if type(following) in (int, float, tuple, _Pos) else dict
                if not isinstance(node.get(step), kind):
                    node[step] = kind()
                node = node[step]
        node[path[-1]] = (node.get(path[-1]) or "") + text

    def apply(self, chunk):
        """Rewrites the deltas of one parsed chunk in place."""
        choices = chunk.get("choices")
        for c in choices if isinstance(choices, list) else []:
            if not isinstance(c, dict):
                continue
            i, last, seen = str(c.get("index", 0)), bool(c.get("finish_reason")), set()
            delta = self.walk(C._object(c.get("delta")), (i,), (), last, seen)
            for path in [w for w in self.held if w[0] == i]:
                if last or (path not in seen and path[-1] == "name" and path[:-2] in seen):
                    text, items = self.held.pop(path)
                    self.put(delta, path[1:], items, text)
            if delta or "delta" in c:
                c["delta"] = delta


class _Flight:
    """The upstream connection of the request being forwarded, so that another thread can cancel it."""

    def __init__(self):
        self.sock, self.cancelled = None, False
        self.stopped = threading.Event()        # set by cancel(): ends a wait before a retry at once

    def cancel(self):
        self.cancelled = True
        self.stopped.set()
        sock = self.sock
        try:
            if sock is not None:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)     # not sock.shutdown: see client._watchdog
        except OSError:
            pass


def _gone(sock):
    """True if the other end has closed."""
    try:
        return bool(select.select([sock], [], [], 0)[0]) and sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def _error_text(resp, sock, redact):
    """The start of a non-200 body, redacted: at most ERROR_SEARCH characters, for _fault() to search and then cut.

    The first read is client._error_body's. The rest gets C.MARGIN_S in all, as the server may hold the connection
    open. A key is redacted before the cut, and a part of one left at the end of what arrived is dropped.
    """
    data = resp.read(C.ERROR_CHARS)
    want = ERROR_SEARCH + 2 * max(map(len, redact.forms), default=0)    # a key that starts before the cut ends in this
    deadline = time.monotonic() + C.MARGIN_S
    try:
        while len(data) < want:
            sock.settimeout(max(deadline - time.monotonic(), 0.001))
            piece = resp.read1(want - len(data))
            if not piece:
                break
            data += piece
    except (OSError, http.client.HTTPException):
        pass                                    # what has arrived is enough to report the error
    # Always dropped: a server that closes early leaves a part of a key too.
    return redact.drop_partial(redact(data.decode("utf-8", "replace")))[:ERROR_SEARCH]


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, path, handler):
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(path, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)   # nothing is read or noted: no cap is used and nothing is at fault
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()                    # no thread was started
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def server_bind(self):
        super().server_bind()
        os.chmod(self.server_address, 0o600)        # before listen, so that nobody else can have connected

    def handle_error(self, request, client_address):
        pass        # an agent that is killed resets its connection


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    streaming = False
    body_read = False

    def log_message(self, *a):
        pass

    def setup(self):
        self.timeout = CLIENT_S
        super().setup()
        self.server.relay._clients.add(self.connection)

    def finish(self):
        self.server.relay._clients.discard(self.connection)
        super().finish()

    def do_GET(self):
        self.reply(404, "not found")

    def do_POST(self):
        self.streaming = False
        try:
            self.server.relay._serve(self)
        except Exception as exc:                    # noqa: BLE001  noted, so that the run is not taken as the model's
            self.server.relay._fault("relay", None, "%s: %s" % (type(exc).__name__, exc))
            self.close_connection = True

    def reply(self, status, message, code=None):
        """An error reply. It closes the connection, and tells the OpenAI SDK not to try again."""
        data = json.dumps({"error": {"message": message, "type": "relay_error", "code": code}}).encode("utf-8")
        self.close_connection = True
        try:
            self.send_response(status)
            for name, value in (("Content-Type", "application/json"), ("Content-Length", str(len(data))),
                                ("x-should-retry", "false"), ("Connection", "close")):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
            if not self.body_read:
                self.discard_body()
        except OSError:
            pass

    def discard_body(self):
        """Takes and drops what is left of a request's body, for at most LINGER_S. Closing with it unread breaks the
        client's sending of it, and the forwarder then drops the reply too."""
        length = self.headers.get("Content-Length", "0")
        known = re.fullmatch(r"[0-9]{1,12}", length) and not self.headers.get("Transfer-Encoding")
        left = int(length) if known else float("inf")   # unknown: until the client, having read the reply, closes
        deadline = time.monotonic() + LINGER_S
        while left > 0 and time.monotonic() < deadline:
            self.connection.settimeout(max(deadline - time.monotonic(), 0.001))
            piece = self.rfile.read1(min(left, 1 << 16))
            if not piece:
                break
            left -= len(piece)

    def send_piece(self, data):
        """One piece of the streamed reply, after the headers if it is the first."""
        if not self.streaming:
            self.streaming = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")     # one request each, so no idle connection holds a slot
            self.end_headers()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()


class Relay:
    """See the module text. `requests` counts those forwarded; `retries` holds {"n", "status", "wait_s"} for each try
    that was repeated; `refusals` holds {"reason", "detail"}
    for those that were not ("budget", "requests", "unknown-cost" or "bad-request"); `upstream_errors` holds {"kind", "status",
    "message"}, kind "context-length" for a conversation too long for the model, else "http", "stream", "connection"
    or "relay" (a fault of the relay itself). Messages are redacted."""

    def __init__(self, cfg, money, role, socket_path, ledger_path):
        C.check_endpoint(cfg.base_url, cfg.api_key)
        if len(os.fsencode(socket_path)) > SOCKET_PATH_BYTES:
            raise ValueError("the socket path is longer than %d bytes: %s" % (SOCKET_PATH_BYTES, socket_path))
        self.cfg, self.money, self.role = cfg, money, role
        self.socket_path, self.ledger_path = socket_path, ledger_path
        self.requests, self.refusals, self.upstream_errors = 0, [], []
        self._busy = threading.Lock()           # one request at a time, from the cap check to its "end" line
        self._state = threading.Lock()          # _closed and _flight
        self._writing = threading.RLock()
        self._closed, self._flight, self._server = False, None, None
        self._clients = set()
        self._lookup_s, self._lookup_since = 0.0, None
        self.retries = []
        self._retry_s, self._retry_since = 0.0, None

    def start(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.ledger_path)), exist_ok=True)
        server = _Server(self.socket_path, _Handler)
        server.relay = self
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self._server = server
        return self

    def abort(self):
        """For a killed agent: cancels the request upstream, waits for its "end" line (and any cost lookup), and takes
        nothing more. The ledger does not change after this returns."""
        with self._state:
            self._closed = True
            flight = self._flight
        if flight is not None:
            flight.cancel()
        for conn in list(self._clients):        # also ends a write to a client that has stopped reading
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        with self._busy:
            pass
        with self._writing:                     # a refusal being written
            pass

    def close(self):
        self.abort()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                pass

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.close()

    def lookup_wait_s(self):
        """Seconds spent so far looking up costs, which the agent spent waiting: not part of the run's wall time."""
        since = self._lookup_since
        return self._lookup_s + (time.monotonic() - since if since is not None else 0.0)

    def retry_wait_s(self):
        """Seconds spent so far on tries that were repeated and on the waits before them, which the agent spent
        waiting: not part of the run's wall time."""
        since = self._retry_since
        return self._retry_s + (time.monotonic() - since if since is not None else 0.0)

    def _ledger(self, event, **fields):
        line = json.dumps(dict({"event": event, "role": self.role.name, "model": self.role.model}, **fields))
        with self._writing:
            with open(self.ledger_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    def _fault(self, kind, status, message):
        message = C._Redactor(self.cfg.api_key)(message)
        if kind != "relay" and CONTEXT_LENGTH.search(message):     # searched before the cut
            kind = "context-length"
        message = scrub_text(message)
        error = {"kind": kind, "status": status, "message": message[:C.ERROR_CHARS]}
        self.upstream_errors.append(error)
        return error

    def _refuse(self, handler, status, reason, detail):
        with self._writing:                 # abort() takes it too: no line after it has returned
            if not self._closed and sum(r["reason"] == reason for r in self.refusals) < MAX_REFUSALS:
                self.refusals.append({"reason": reason, "detail": detail})
                self._ledger("refused", refusal=reason, detail=detail, time_utc=R.utc_now())
        handler.reply(status, "relay refused the request: %s" % detail, reason)

    def _serve(self, handler):
        if handler.path != PATH:
            return handler.reply(404, "not found")
        length = handler.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,12}", length) or handler.headers.get("Transfer-Encoding"):
            return self._refuse(handler, 411, "bad-request", "a request needs a Content-Length")
        if int(length) > MAX_BODY:
            return self._refuse(handler, 413, "bad-request", "the request body is over %d bytes" % MAX_BODY)
        try:
            raw = handler.rfile.read(int(length))
            handler.body_read = True
        except OSError:                                         # too slow, or gone: the agent's own doing
            handler.close_connection = True
            return None
        with self._busy:                                        # so only one parsed body is held at a time
            if self._closed or _gone(handler.connection):       # nobody left to answer: nothing is sent or billed
                handler.close_connection = True
                return None
            try:
                data = json.dumps(clean_body(json.loads(raw), self.cfg, self.role)).encode("utf-8")
            except RecursionError:
                return self._refuse(handler, 400, "bad-request", "the request is nested too deeply")
            except ValueError as exc:
                detail = "the body is not JSON" if isinstance(exc, (json.JSONDecodeError, UnicodeError)) else str(exc)
                return self._refuse(handler, 400, "bad-request", detail)
            if self.money.unknown:
                return self._refuse(handler, 403, "unknown-cost", "the cost of an earlier request is unknown")
            if self.requests >= self.role.max_requests:
                return self._refuse(handler, 403, "requests", "the request cap of %d is reached" % self.role.max_requests)
            if not self.money.may_send():
                return self._refuse(handler, 403, "budget", "the cost cap is reached")
            return self._forward(handler, data)

    def _forward(self, handler, data):
        flight = _Flight()
        with self._state:
            if self._closed:
                handler.close_connection = True
                return
            self._flight = flight
        cfg, redact = self.cfg, C._Redactor(self.cfg.api_key)
        self.requests += 1
        n, started, t0 = self.requests, R.utc_now(), time.monotonic()
        self._ledger("start", n=n, billing=cfg.billing, started_utc=started)
        done = threading.Event()

        def watch():            # a client that closes while the endpoint is silent is noticed too
            while not done.wait(0.1):
                if _gone(handler.connection):
                    flight.cancel()
                    return

        threading.Thread(target=watch, daemon=True).start()
        u = urllib.parse.urlparse(cfg.base_url.rstrip("/") + "/chat/completions")
        headers = dict({"Content-Type": "application/json", "Accept": "text/event-stream"}, **R.extra_headers(cfg))
        if cfg.api_key:
            headers["Authorization"] = "Bearer " + cfg.api_key
        retries, costs = [], []
        try:
            while True:
                tried = time.monotonic()
                res, fault = self._try(handler, data, u, headers, redact, flight, n)
                failed_s = time.monotonic() - tried
                wait = None
                if not flight.cancelled:
                    wait = C.retry_wait(res["http_status"], len(retries), self._retry_s + failed_s, res["retry_after"])
                if wait is None or not self.money.may_send():
                    break
                self._retry_s += failed_s
                self._retry_since = time.monotonic()
                flight.stopped.wait(wait)
                self._retry_s, self._retry_since = self.retry_wait_s(), None
                if flight.cancelled:
                    break                       # the failed try stands as the request's outcome
                retries.append({"status": res["http_status"], "wait_s": wait})
                self.retries.append(dict(retries[-1], n=n))
                costs.append(R.request_cost(self.cfg, res))       # no lookup: a reply that is not 200 needs none
        finally:
            done.set()
        cancelled = flight.cancelled
        if cancelled and fault and fault[0] == "connection":
            fault = None                        # the cancel broke the connection, not the endpoint
        wall_s = round(time.monotonic() - t0, 3)

        self._lookup_since = time.monotonic()   # the reply's end is held back until its cost is known
        cost = R.summed_cost(costs + [R.request_cost(cfg, res)])
        lookup_s = time.monotonic() - self._lookup_since if cost["lookups"] else 0.0
        self._lookup_s, self._lookup_since = self._lookup_s + lookup_s, None
        self.money.add(cost, self.ledger_path)

        error = self._fault(fault[0], res["http_status"], fault[1]) if fault else None
        provider = R.provider_record(cfg, self.role.model, res)
        redactions = redact.count + res.get("redactions", 0)
        self._ledger("end", n=n, billing=cfg.billing, started_utc=started, finished_utc=R.utc_now(), wall_s=wall_s,
                     lookup_s=round(lookup_s, 3), sent=res["sent"], upstream_status=res["http_status"],
                     response_id=res["id"], provider=redact(provider), tokens=redact(R.token_record(res)),
                     usd=cost["usd"], cost_source=cost["source"], lookups=cost["lookups"],
                     finish_reason=res["finish_reason"], cancelled=cancelled, error=error, refusal=None,
                     redactions=redactions, retries=retries)

        if error and not handler.streaming:
            status = res["http_status"]
            status = status if status and status >= 400 else 502
            phrase = "context length exceeded" if error["kind"] == "context-length" else "request failed"
            # the upstream detail stays in the ledger: a server may echo a masked key that no redaction knows
            handler.reply(status, "upstream error (HTTP %d): %s" % (status, phrase), error["kind"])
        elif error or cancelled:
            handler.close_connection = True     # no last chunk: the agent sees a reply that was cut off
        else:
            try:
                if res["done"]:
                    handler.send_piece(b"data: [DONE]\n\n")
                handler.wfile.write(b"0\r\n\r\n")
                handler.wfile.flush()
            except OSError:
                handler.close_connection = True

    def _try(self, handler, data, u, headers, redact, flight, n):
        """Sends the request once and passes on a reply that streams. Returns (what the ledger needs of it, the fault
        as (kind, message) or None)."""
        res = {"sent": False, "http_status": None, "usage": None, "timings": None, "id": None, "response_model": None,
               "router": None, "finish_reason": None, "done": False, "retry_after": None}
        fault = None            # (kind, message) of what went wrong upstream
        conn = C._connection(u, C.CONNECT_S)
        try:
            conn.connect()
            sock = flight.sock = conn.sock      # stored first, then the check: either this or cancel() sees the other
            if not flight.cancelled:
                sock.settimeout(self.role.idle_s)
                res["sent"] = True
                conn.request("POST", u.path, data, headers)
                resp = conn.getresponse()
                res["http_status"] = resp.status
                if resp.status != 200:
                    res["retry_after"] = C.retry_after_s(resp.getheader("Retry-After"))
                    fault = ("http", "HTTP %d: %s" % (resp.status, _error_text(resp, sock, redact)))
                else:
                    fault = self._pump(handler, resp, res, redact, flight, n)
                    if fault is None and not flight.cancelled and not res["done"] and res["finish_reason"] is None:
                        fault = ("connection", "truncated stream (no [DONE] and no finish_reason)")
        except Exception as exc:                # noqa: BLE001  errors are data here
            fault = ("connection", "%s: %s" % (type(exc).__name__, exc))
        finally:
            try:
                conn.close()
            except OSError:
                pass
        return res, fault

    def _pump(self, handler, resp, res, redact, flight, n):
        """Passes the reply's lines on as they arrive, noting what the ledger needs. Returns a fault, or None.

        A line is sent as it came unless the key has to be taken out of it. [DONE] is not sent here (res["done"]).
        """
        split = _Split(redact)
        ctype = resp.getheader("Content-Type") or ""
        if ctype and "event-stream" not in ctype.lower():       # a 200 that is not a stream: its text stays here
            return "stream", "non-stream reply: " + _error_text(resp, flight.sock, redact)

        def send(data):
            try:
                handler.send_piece(data)
            except OSError:
                flight.cancel()

        for raw in resp:
            if flight.cancelled:
                break
            text = raw.decode("utf-8", "replace")
            line = text.strip()
            if not line.startswith("data:"):
                clean = redact(text)
                if line.startswith("error"):                    # llama-server can emit `error: {...}` mid-stream
                    return "stream", "server error line: " + clean.strip()     # not sent: the agent gets a fixed phrase
                send(raw if clean == text else clean.encode("utf-8"))
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                res["done"] = True
                break
            ch = json.loads(payload)
            if not isinstance(ch, dict):
                raise ValueError("a stream chunk that is not an object")
            if redact.forms:
                split.apply(ch)
                ch = redact(ch)
                changed = ch != json.loads(payload)
            else:
                changed = False
            # before the error check: an error chunk can carry the id and the usage of a billed reply
            if isinstance(ch.get("id"), str) and res["id"] is None and ch["id"]:
                res["id"] = ch["id"][:C.NAME_CHARS]
                self._ledger("id", n=n, response_id=res["id"])
            if isinstance(ch.get("model"), str):
                res["response_model"] = ch["model"][:C.NAME_CHARS]
            for key, name in (("usage", "usage"), ("openrouter_metadata", "router"), ("timings", "timings")):
                if ch.get(key):
                    res[name] = ch[key]
            for c in ch["choices"] if isinstance(ch.get("choices"), list) else []:
                if isinstance(c, dict) and isinstance(c.get("finish_reason"), str):
                    res["finish_reason"] = c["finish_reason"][:C.NAME_CHARS]
            if ch.get("error"):                                 # not sent: the agent gets a fixed phrase
                return "stream", "stream error: " + str(ch["error"])
            send(("data: %s\n" % json.dumps(ch)).encode("utf-8") if changed else raw)
        return None
