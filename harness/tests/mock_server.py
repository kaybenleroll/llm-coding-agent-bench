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
        self.default = {"content": "OK"}
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                outer.requests.append(body)
                step = outer.script.pop(0) if outer.script else outer.default
                if step.get("status", 200) != 200:
                    data = json.dumps({"error": {"message": "boom"}}).encode()
                    self.send_response(step["status"])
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
                    for r in _split(step.get("reasoning", "")):
                        send(chunk({"reasoning_content": r}))
                    for c in _split(step.get("content", "")):
                        send(chunk({"content": c}))
                    if step.get("drop"):
                        self.close_connection = True
                        return
                    send(chunk({}, "stop", timings=step.get("timings", {"prompt_n": 10, "prompt_per_second": 100.0,
                                                                         "predicted_n": 5, "predicted_per_second": 20.0})))
                    send({"choices": [], "usage": step.get("usage", {"prompt_tokens": 10, "completion_tokens": 5,
                                                                    "total_tokens": 15})})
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
        self.httpd.shutdown()
        self.httpd.server_close()


def _split(s, n=3):
    if not s:
        return []
    k = max(1, len(s) // n)
    return [s[i:i + k] for i in range(0, len(s), k)]
