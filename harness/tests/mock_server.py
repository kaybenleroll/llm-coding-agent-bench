"""Mock OpenAI-compatible streaming server (stdlib only) for the harness tests. Binds 127.0.0.1 on an ephemeral port."""
import json
import os
import socket
import ssl
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass        # clients that hit the wall-clock cap reset the connection on purpose


def make_certs(folder):
    """A test CA and a server certificate for 127.0.0.1, made with openssl. Returns (ca, cert, key) paths."""
    os.makedirs(folder, exist_ok=True)
    ca, ca_key, cert, key, csr, ext = (os.path.join(folder, n) for n in (
        "ca.pem", "ca.key", "server.pem", "server.key", "server.csr", "server.ext"))
    with open(ext, "w", encoding="ascii") as fh:
        fh.write("basicConstraints=CA:FALSE\nsubjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n"
                 "authorityKeyIdentifier=keyid\n")
    new_key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    for args in (["req", "-x509", *new_key, "-keyout", ca_key, "-out", ca, "-days", "2", "-subj", "/CN=harness test CA",
                  "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
                 ["req", *new_key, "-keyout", key, "-out", csr, "-subj", "/CN=harness test server"],
                 ["x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial", "-days", "2",
                  "-extfile", ext, "-out", cert]):
        subprocess.run(["openssl", *args], check=True, capture_output=True)
    return ca, cert, key


class MockServer:
    def __init__(self, tls=None):
        self.script = []          # one dict per expected request, consumed in order; empty -> default OK reply
        self.requests = []        # request bodies received
        self.headers_seen = []    # request headers received, one dict per request
        self.default = {"content": "OK"}
        self.turns = []           # if set, replies by conversation: the one at the number of assistant messages received
        self.generation = []      # one dict per GET /v1/generation, consumed in order: {"total_cost": x, other data fields} or {"status": n}; empty -> 404
        self.gets = []            # (path with query, headers) of each GET
        self.release = threading.Event()      # ends every "hold" when the server stops
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.gets.append((self.path, dict(self.headers)))
                step = outer.generation.pop(0) if outer.generation else {"status": 404}
                found = self.path.startswith("/v1/generation?") and "total_cost" in step
                data = json.dumps({"data": {k: v for k, v in step.items() if k != "status"}} if found else {"error": "not found"}).encode()
                self.send_response(200 if found else step.get("status", 404))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                outer.requests.append(body)
                outer.headers_seen.append(dict(self.headers))
                if outer.turns:
                    n_turn = sum(m.get("role") == "assistant" for m in body.get("messages", []))
                    step = outer.turns[min(n_turn, len(outer.turns) - 1)]
                else:
                    step = outer.script.pop(0) if outer.script else outer.default
                if "wait" in step:            # a threading.Event: nothing is answered before the test sets it
                    step["wait"].wait(60)
                # "echo": send the received Authorization value back in the named place
                echo, auth = step.get("echo"), self.headers.get("Authorization", "")
                if step.get("escape_slash"):
                    auth = auth.replace("/", "\\/")
                auth = "." * step.get("pad", 0) + auth * step.get("times", 1)
                if step.get("reset"):         # the request is read; the connection is reset before any byte of a reply
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    os.close(self.connection.detach())
                    self.close_connection = True
                    return
                if step.get("stall"):         # the request is read and nothing is sent, not even the status line
                    outer.release.wait(60)
                    self.close_connection = True
                    return
                if "hold" in step:            # an error with no Content-Length, on a connection left open
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"x" * step["hold"])
                    self.wfile.flush()
                    outer.release.wait(60)
                    self.close_connection = True
                    return
                if echo == "status_line":
                    self.wfile.write(("NOPE %s\r\n\r\n" % auth).encode())
                    self.close_connection = True
                    return
                if echo == "body" or step.get("status", 200) != 200:
                    data = auth.encode() if echo == "body" else json.dumps(
                        step.get("error_body", {"error": {"message": "boom"}})).encode()
                    self.send_response(step.get("status", 500))
                    for name, value in step.get("headers", {}).items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if "plain_body" in step:                # a 200 that is not a stream
                    data = step["plain_body"].encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                close = step.get("close_delimited")     # no length: the reply ends only when the connection does
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header(*(("Connection", "close") if close else ("Transfer-Encoding", "chunked")))
                self.end_headers()

                def send(obj):
                    payload = (obj if isinstance(obj, str) else "data: " + json.dumps(obj)) + "\n\n"
                    b = payload.encode()
                    self.wfile.write(b if close else b"%x\r\n" % len(b) + b + b"\r\n")
                    self.wfile.flush()

                def chunk(delta, finish=None, **extra):
                    d = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    d.update(extra)
                    d.update(named)
                    return d

                named = {k: step[k] for k in ("id", "model") if k in step}
                metadata = step.get("metadata")
                if echo == "router":
                    named = {"id": auth, "model": auth}
                    metadata = {"endpoints": {"available": [{"provider": auth, "selected": True}]}}

                try:
                    time.sleep(step.get("delay_before", 0))
                    if step.get("endless"):
                        while True:
                            send(chunk({"content": "x"}))
                            time.sleep(0.05)
                    if echo == "error_line":
                        send("error: " + auth)
                    if echo == "error_object":
                        send({"error": {"message": auth}})
                    for r in _split(auth if echo == "reasoning" else step.get("reasoning", "")):
                        send(chunk({"reasoning_content": r}))
                    for r in _split(step.get("delta_reasoning", "")):
                        send(chunk({"reasoning": r}))
                    for c in _split("```python\n# %s\n```\n" % auth if echo == "content" else step.get("content", "")):
                        send(chunk({"content": c}))
                    for c in step.get("pieces", []):              # content, split exactly here
                        send(chunk({"content": c}))
                    # [{"id", "name", "arguments": a str or dict, or a list of the exact pieces}], streamed as OpenAI does
                    for i, call in enumerate(step.get("tool_calls", [])):
                        send(chunk({"tool_calls": [{"index": i, "id": call.get("id", "call_%d" % i), "type": "function",
                                                    "function": {"name": call["name"], "arguments": ""}}]}))
                        args = call.get("arguments", {})
                        if not isinstance(args, list):
                            args = _split(args if isinstance(args, str) else json.dumps(args))
                        for a in args:
                            send(chunk({"tool_calls": [{"index": i, "function": {"arguments": a}}]}))
                    for delta in step.get("deltas", []):          # any other delta, as given
                        send(chunk(delta))
                    if "wait_midway" in step:     # a threading.Event: the reply so far is out, the end is not
                        step["wait_midway"].wait(60)
                    for text in step.get("lines", []):     # raw lines, sent as they are
                        send(text)
                    if "error_usage" in step:     # an error inside the 200 stream, on a chunk that also holds the usage
                        send(dict(named, error={"message": step.get("error_message", "boom")}, usage=step["error_usage"]))
                        send("data: [DONE]")
                        self.wfile.write(b"0\r\n\r\n")
                        return
                    if step.get("drop"):
                        self.close_connection = True
                        return
                    timings = step.get("timings", {"prompt_n": 10, "prompt_per_second": 100.0,
                                                   "predicted_n": 5, "predicted_per_second": 20.0})
                    usage = step.get("usage", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
                    if echo == "timings":
                        timings = dict(timings, echo=auth)
                    if echo == "timings_key":
                        timings = dict(timings, **{auth: 1})
                    if echo == "usage":
                        usage = dict(usage, echo=[auth])
                    finish = step.get("finish", "tool_calls" if "tool_calls" in step else "stop")
                    send(chunk({}, auth if echo == "finish_reason" else finish, timings=timings))
                    if "cost" in step:
                        usage = dict(usage, cost=step["cost"])
                    last = dict(named, choices=[], usage=usage)
                    if metadata is not None:
                        last["openrouter_metadata"] = metadata
                    send(last)
                    send("data: [DONE]")
                    if not close:
                        self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = _Server(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.base_url = "http://127.0.0.1:%d/v1" % self.port
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            # the handshake happens in the request's own thread, so a client that stalls or refuses does not hold the server
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True, do_handshake_on_connect=False)
            self.base_url = "https://127.0.0.1:%d/v1" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def _split(s, n=3):
    if not s:
        return []
    k = max(1, len(s) // n)
    return [s[i:i + k] for i in range(0, len(s), k)]
