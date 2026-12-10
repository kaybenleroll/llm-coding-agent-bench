"""Mock OpenAI-compatible streaming server (stdlib only) for the harness tests. Binds 127.0.0.1 on an ephemeral port."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass        # clients that hit the wall-clock cap reset the connection on purpose


class MockServer:
    def __init__(self):
        self.script = []          # one dict per expected request, consumed in order; empty -> default OK reply
        self.requests = []        # request bodies received
        self.headers_seen = []    # request headers received, one dict per request
        self.default = {"content": "OK"}
        self.release = threading.Event()      # ends every "hold" when the server stops
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                outer.requests.append(body)
                outer.headers_seen.append(dict(self.headers))
                step = outer.script.pop(0) if outer.script else outer.default
                # "echo": send the received Authorization value back in the named place
                echo, auth = step.get("echo"), self.headers.get("Authorization", "")
                if step.get("escape_slash"):
                    auth = auth.replace("/", "\\/")
                auth = "." * step.get("pad", 0) + auth * step.get("times", 1)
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
                    data = auth.encode() if echo == "body" else json.dumps({"error": {"message": "boom"}}).encode()
                    self.send_response(step.get("status", 500))
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

                def send(obj):
                    payload = (obj if isinstance(obj, str) else "data: " + json.dumps(obj)) + "\n\n"
                    b = payload.encode()
                    self.wfile.write(b"%x\r\n" % len(b) + b + b"\r\n")
                    self.wfile.flush()

                def chunk(delta, finish=None, **extra):
                    d = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    d.update(extra)
                    return d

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
                    for c in _split("```python\n# %s\n```\n" % auth if echo == "content" else step.get("content", "")):
                        send(chunk({"content": c}))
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
                    send(chunk({}, auth if echo == "finish_reason" else "stop", timings=timings))
                    send({"choices": [], "usage": usage})
                    send("data: [DONE]")
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = _Server(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.base_url = "http://127.0.0.1:%d/v1" % self.port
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
