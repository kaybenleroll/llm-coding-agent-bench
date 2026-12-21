"""A stand-in for containers/agent/run_agent.sh with Pi inside it, for test_agent_run.py. No container.

It takes run_agent.sh's arguments, posts the conversation to the relay's unix socket (the fake model is behind it),
prints Pi's JSON events and carries out the tool calls the model asks for, in the work folder. Besides "write" it has
tools that make a run go wrong on purpose. Its process id goes to $FAKE_DIR/<container name>.pid and each launch's
arguments, one line of JSON, to $FAKE_DIR/launches. A file $FAKE_DIR/stderr is written to its stderr."""
import http.client
import json
import os
import socket
import sys
import time


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def emit(kind, **fields):
    event = dict({"type": kind}, **fields)
    line = json.dumps(event, ensure_ascii=False)
    if any("\ud800" <= c <= "\udfff" for c in line):
        line = json.dumps(event)        # as Pi's JSON.stringify does: a lone surrogate goes out as an escape
    print(line, flush=True)


def ask(path, messages):
    """(text, tool calls, finish reason) of one request; raises OSError or ValueError on any failure."""
    conn = UnixConnection(path)
    try:
        conn.request("POST", "/v1/chat/completions",
                     json.dumps({"model": "agent", "messages": messages, "stream": True}).encode(),
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
    except http.client.HTTPException as exc:
        raise OSError("Connection error: %s" % type(exc).__name__) from None
    finally:
        conn.close()
    if resp.status != 200:
        raise ValueError("%d %s" % (resp.status, json.loads(data)["error"]["message"]))
    text, calls, finish = "", {}, None
    for line in data.split("\n"):
        if not line.startswith("data:") or line[5:].strip() == "[DONE]":
            continue
        for choice in json.loads(line[5:]).get("choices") or []:
            delta = choice.get("delta") or {}
            text += delta.get("content") or ""
            for call in delta.get("tool_calls") or []:
                got = calls.setdefault(call["index"], {"id": "", "name": "", "arguments": ""})
                got["id"] = call.get("id") or got["id"]
                got["name"] = call["function"].get("name") or got["name"]
                got["arguments"] += call["function"].get("arguments") or ""
            finish = choice.get("finish_reason") or finish
    if finish is None:
        raise OSError("the stream ended early")
    return text, [calls[i] for i in sorted(calls)], finish


def tool(name, args, work, sock, messages):
    if name == "write":
        with open(os.path.join(work, args["path"]), "w", encoding="utf-8") as fh:
            fh.write(args["content"])
    elif name == "sleep":
        time.sleep(args["s"])
    elif name == "fill":
        with open(os.path.join(work, "big"), "wb") as fh:
            fh.write(os.urandom(args["mb"] << 20))
    elif name == "flood":                   # requests of its own, as a command in the container can make
        for _ in range(args["n"]):
            try:
                ask(sock, messages[:1])
            except (OSError, ValueError):
                pass
    elif name == "crash":
        sys.exit(1)


def main(argv):
    options = dict(zip(argv[::2], argv[1:argv.index("--") - 1:2]))
    mode = os.environ.get("FAKE_MODE")
    if mode == "nostart":
        print("run_agent: no image", file=sys.stderr)
        return 125
    with open(os.path.join(os.environ["FAKE_DIR"], options["--name"] + ".pid"), "w") as fh:
        fh.write(str(os.getpid()))
    with open(os.path.join(os.environ["FAKE_DIR"], "launches"), "a") as fh:
        fh.write(json.dumps(argv) + "\n")
    work, sock, prompt = options["--work"], options["--socket"], argv[-1]
    given = os.path.join(os.environ["FAKE_DIR"], "stderr")
    if os.path.exists(given):               # what a test wants on stderr
        with open(given, "rb") as fh:
            sys.stderr.buffer.write(fh.read())
        sys.stderr.flush()
    messages = [{"role": "user", "content": prompt}]
    emit("session", version=3, id="fake", cwd="/work/repo")
    emit("agent_start")
    if mode == "dies":                      # Pi ran, and ended before it asked the model anything
        return 1
    if mode == "replay":                    # events as given, past the relay; then the program file
        with open(os.path.join(os.environ["FAKE_DIR"], "events.jsonl"), "rb") as fh:
            sys.stdout.buffer.write(fh.read())
        sys.stdout.buffer.flush()
        tool("write", {"path": "solution.py", "content": "print('right')\n"}, work, sock, messages)
        emit("agent_settled", aborted=False)
        return 0
    if mode in ("forge", "forge-crash"):    # one real turn; then what a command in the container could print
        emit("turn_start")
        text, _, finish = ask(sock, messages)
        emit("message_end", message={"role": "assistant", "content": [{"type": "text", "text": text}],
                                     "stopReason": "stop"})
        for _ in range(3):
            emit("turn_start")
        emit("message_end", message={"role": "assistant", "content": [], "stopReason": "error",
                                     "errorMessage": "forged"})
        emit("agent_settled", aborted=False)
        return 1 if mode == "forge-crash" else 0
    turn = 0
    while True:
        turn += 1
        emit("turn_start")
        if turn > 1:
            time.sleep(float(os.environ.get("FAKE_TURN_DELAY", "0")))     # the model's own time
        try:
            text, calls, finish = ask(sock, messages)
        except (OSError, ValueError) as exc:
            emit("message_end", message={"role": "assistant", "content": [], "stopReason": "error",
                                         "errorMessage": str(exc)})
            break
        reason = {"tool_calls": "toolUse", "content_filter": "error"}.get(finish, finish)
        content = [{"type": "text", "text": text}] + [{"type": "toolCall", "id": c["id"], "name": c["name"]}
                                                      for c in calls]
        emit("message_end", message={"role": "assistant", "content": content, "stopReason": reason})
        if not calls or reason == "error":
            break
        messages.append({"role": "assistant", "content": text or None, "tool_calls": [
            {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
            for c in calls]})
        for call in calls:
            args = json.loads(call["arguments"])
            emit("tool_execution_start", toolCallId=call["id"], toolName=call["name"], args=args)
            tool(call["name"], args, work, sock, messages)
            emit("tool_execution_end", toolCallId=call["id"], toolName=call["name"], result={}, isError=False,
                 durationMs=1)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": "ok"})
        emit("turn_end")
    emit("agent_end", messages=[], willRetry=False)
    emit("agent_settled", aborted=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
