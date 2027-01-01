"""Streaming chat-completion client for llama-server (OpenAI-compatible), stdlib only.

One request for each call: the caller retries, as retry_wait() says. Errors are captured into the returned dict, never
raised, with one exception: a refused URL or API key raises ValueError before any connection. The wall-clock cap is
enforced by a watchdog that shuts the socket down at the deadline (a plain socket timeout would only bound silence), keeping the partial output.
"""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse


def build_body(model, prompt, max_tokens, seed, temperature=None, system=None, provider=None, reasoning=None):
    """Request body. Only fields the harness records are sent. The one thinking control is `reasoning` ({"effort": ...},
    OpenRouter's field), sent as given when there is one; chat_template_kwargs is never sent.

    With a provider pin (OpenRouter) only that provider may serve it, with no fallback. `only` and `order` are both sent:
    `only` is merged with the account's allowed providers. No cache_prompt (llama-server's) and no stream_options
    (deprecated there, with no effect).
    """
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = {"model": model, "messages": messages, "stream": True, "stream_options": {"include_usage": True},
            "max_tokens": max_tokens, "seed": seed, "cache_prompt": False}
    if temperature is not None:
        body["temperature"] = temperature
    if provider is not None:
        del body["cache_prompt"], body["stream_options"]
        body["provider"] = {"only": [provider], "order": [provider], "allow_fallbacks": False, "require_parameters": True}
    if reasoning is not None:
        body["reasoning"] = reasoning
    return body


def reasoning_seen(tokens, text=""):
    """Whether a reply shows that the model reasoned: reasoning tokens above 0, or reasoning text."""
    return bool(text) or (type(tokens) is int and tokens > 0)


def got_reply(rec):
    """Whether anything of a reply arrived, from an attempt record or a result of stream_chat: content or reasoning, a
    usage block or a finish reason of the server's. A cap before any of these leaves none. For an agent record, whether
    one of its requests reports completion tokens."""
    if rec.get("kind") == "agent-attempt":
        count = (rec.get("tokens") or {}).get("completion")
        return type(count) is int and count > 0
    return rec.get("ttft_s") is not None or bool(rec.get("usage")) or rec.get("finish_reason") not in (None, "capped")


def reasoning_missing(asked, served, tokens, text=""):
    """Whether reasoning was asked for and none was seen: a setting `asked` with an effort other than "none", a served
    reply, the reasoning tokens reported as 0 and no reasoning text. A count that is absent says nothing."""
    return (bool(asked) and asked.get("effort") != "none" and served and type(tokens) is int and tokens == 0
            and not text)


CONNECT_S = 30.0
REDACTED = "[api-key]"
ERROR_CHARS = 500           # how much of a non-200 body is kept
MARGIN_S = 1.0              # the longest wait for the bytes past that, wanted only to redact a key that straddles the cut
# Neither repr nor JSON quoting changes these (but for the optional \/), and 8 characters keeps redaction off ordinary output.
KEY_PATTERN = r"[A-Za-z0-9._~+/=-]{8,}"
UNSENT = "wall-clock cap reached before the request was sent"
LOOKUP_S = 30.0             # wall-clock bound of one cost lookup
LOOKUP_BYTES = 1 << 20
NAME_CHARS = 200            # longest provider name taken from a lookup
MAX_COUNT = 10 ** 12        # largest token count taken from a lookup

# The retry policy, for single replies and warm-ups (run.py) and for the relay (relay.py). The numbers are a design
# choice, not measured, and no option changes them.
RETRY_WAITS = (5.0, 20.0, 60.0)     # before the first, second and third retry of a request
RETRY_AFTER_MAX_S = 60.0            # the longest wait that a Retry-After can ask for
RETRY_BUDGET_S = 600.0              # for one attempt: waits and failed tries; once spent, no further retry starts


def retry_wait(status, retries, spent_s, retry_after=None):
    """Seconds to wait before a request is sent again, or None if it is not to be.

    Only a reply of status 429 or 500 to 599 is retried: it comes before anything of a reply is streamed. `retries` is
    how many this request has had, `spent_s` what the attempt has spent on waits and failed tries, this one included,
    and `retry_after` the server's Retry-After in seconds, which can only lengthen the wait.
    """
    if type(status) is not int or not (status == 429 or 500 <= status <= 599):
        return None
    if retries >= len(RETRY_WAITS) or spent_s >= RETRY_BUDGET_S:
        return None
    return max(RETRY_WAITS[retries], min(retry_after or 0, RETRY_AFTER_MAX_S))


def retry_after_s(value):
    """A Retry-After header given in seconds, as a number; None if it is absent or a date."""
    text = (value or "").strip()
    return int(text) if re.fullmatch(r"[0-9]{1,9}", text) else None


def is_loopback(host):
    """True only for the literal localhost, an address in 127.0.0.0/8, or ::1. No name is resolved."""
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # not ip.is_loopback, which also accepts ::ffff:127.0.0.1 and ::1%lo
    if ip.version == 4:
        return ip in ipaddress.ip_network("127.0.0.0/8")
    return ip == ipaddress.ip_address("::1")


def check_endpoint(base_url, api_key=None):
    """Raise ValueError unless the URL and key are safe to use. The messages never contain either of them."""
    if not re.fullmatch(r"[!-~]*", base_url):
        raise ValueError("the URL may hold only printable ASCII, with no spaces")
    if any(ch in base_url for ch in "@?#"):
        raise ValueError("the URL must not hold credentials, a query or a fragment")
    try:
        u = urllib.parse.urlparse(base_url)
        scheme, host, _ = u.scheme.lower(), u.hostname, u.port       # .port raises on a bad port
    except ValueError:
        raise ValueError("the URL cannot be parsed (check the host and port)") from None
    if scheme not in ("http", "https"):
        raise ValueError("the URL must start with http:// or https://")
    if not host:
        raise ValueError("the URL has no host")
    if api_key and not re.fullmatch(KEY_PATTERN, api_key):
        raise ValueError("the API key must be at least 8 characters from A-Z a-z 0-9 . _ ~ + / = -")
    if scheme == "http" and api_key and not is_loopback(host):
        raise ValueError("a key goes over plain http only to localhost, 127.0.0.0/8 or ::1; use https")


class _Redactor:
    """Replaces the key, plain or with JSON's \\/ for /, in strings, lists and dicts. `count` is the replacements made."""

    def __init__(self, key):
        self.forms = list(dict.fromkeys((key.replace("/", "\\/"), key))) if key else []
        self.count = 0
        self.hold = max(map(len, self.forms), default=0)    # the longest text it replaces

    def __call__(self, value):
        if isinstance(value, str):
            for form in self.forms:
                self.count += value.count(form)
                value = value.replace(form, REDACTED)
            return value
        if isinstance(value, list):
            return [self(v) for v in value]
        if isinstance(value, dict):
            return {self(k): self(v) for k, v in value.items()}
        return value

    def drop_partial(self, text):
        """`text` without a trailing start of the key, left where a read stopped part-way through an echo."""
        n = max((n for form in self.forms for n in range(1, len(form)) if text.endswith(form[:n])), default=0)
        return text[:len(text) - n]


def _error_body(resp, sock, redact):
    """The start of a non-200 body, redacted and cut. Without a key, one read of ERROR_CHARS bytes."""
    data = resp.read(ERROR_CHARS)
    if not redact.forms:
        return data.decode("utf-8", "replace")
    # A key that starts before the cut, in its longest (escaped) form, ends within this margin. The server may hold the
    # connection open with less than that to send, so the extra bytes get a short timeout.
    want = ERROR_CHARS + 2 * max(map(len, redact.forms))
    sock.settimeout(MARGIN_S)
    try:
        while len(data) < want:
            piece = resp.read1(want - len(data))
            if not piece:
                break
            data += piece
    except (OSError, http.client.HTTPException):
        pass                                    # what has arrived is enough to report the error
    text = redact(data.decode("utf-8", "replace"))
    if not resp.isclosed():                     # more was to come: the end may be part of a key
        text = redact.drop_partial(text)
    return text[:ERROR_CHARS]                   # redaction shortens the text, so the cut comes last


def is_cost(value):
    """A finite number at least 0 (bool is not a number here; nan fails the comparison)."""
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def _connection(u, connect_s):
    if u.scheme == "https":
        return http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=connect_s,
                                           context=ssl.create_default_context())
    return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=connect_s)


def _watchdog(cap_s, state):
    """A started timer that, after cap_s, sets state["capped"] and shuts down state["sock"]."""
    def on_cap():
        state["capped"] = True
        sock = state["sock"]                    # not conn.sock: getresponse drops it when the response ends only at close
        try:
            if sock is not None:
                # not sock.shutdown: SSLSocket's also drops the TLS object while the reading thread uses it
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(cap_s, on_cap)
    timer.daemon = True
    timer.start()
    return timer


def _count(value):
    """A token count, or None for anything that is not a plain integer in range (bool is not one)."""
    return value if type(value) is int and 0 <= value <= MAX_COUNT else None


def lookup_generation(base_url, gen_id, api_key=None, connect_s=CONNECT_S, cap_s=LOOKUP_S):
    """What OpenRouter reports for one reply (GET {base_url}/generation?id=), or None if it gives no usable cost.

    {"usd", "served", "tokens": {"prompt", "completion", "reasoning"}, "redactions"}: data.total_cost,
    data.provider_name and the data.native_tokens_* counts (the tokenizer of the model, as in the usage of a reply).
    A read, not a model request. Same checks and TLS as stream_chat, and bounded in time. Only checked numbers and a
    short printable name, with the key redacted, leave this function; a field that fails its check is None and does not
    lose the cost. "redactions" counts the key in provider_name even if the name then fails its check and is dropped.
    """
    check_endpoint(base_url, api_key)
    if not isinstance(gen_id, str) or not gen_id:
        return None
    u = urllib.parse.urlparse(base_url.rstrip("/") + "/generation")
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    conn = _connection(u, connect_s)
    state = {"capped": False, "sock": None}
    timer = _watchdog(cap_s, state)
    try:
        conn.connect()
        sock = state["sock"] = conn.sock
        if state["capped"]:
            return None
        sock.settimeout(cap_s + 30)
        conn.request("GET", u.path + "?id=" + urllib.parse.quote(gen_id, safe=""), headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = json.loads(resp.read(LOOKUP_BYTES))["data"]
        cost = data["total_cost"]
    except Exception:                                           # noqa: BLE001  any failure means not found
        return None
    finally:
        timer.cancel()
        try:
            conn.close()
        except OSError:
            pass
    if not is_cost(cost):
        return None
    redact = _Redactor(api_key)
    name = redact(data.get("provider_name"))
    if not (isinstance(name, str) and name.isprintable() and 0 < len(name) <= NAME_CHARS):
        name = None
    tokens = {k: _count(data.get("native_tokens_" + k)) for k in ("prompt", "completion", "reasoning")}
    return {"usd": float(cost), "served": name, "tokens": tokens, "redactions": redact.count}


def stream_chat(base_url, body, cap_s, api_key=None, now=time.perf_counter, connect_s=CONNECT_S, extra_headers=None):
    """POST {base_url}/chat/completions with `body`. Returns a dict (see keys below).

    Over https the certificate and host name are checked. A connection that is refused, does not open within connect_s
    seconds (TLS handshake included) or breaks, and any HTTP or stream error, is an endpoint error: `error` is set. It
    says nothing about the model. So is a cap reached before the request was sent: `capped` stays false. Errors are data,
    except a URL or key refused by check_endpoint, which raises ValueError before any connection.

    `sent` says whether the request went out (a failure while sending counts). `id`, `response_model` and `router`
    (openrouter_metadata) are what the server says about the reply, when it says anything. `tool_calls` counts the
    tool calls in the reply: no tool is ever offered here. `retry_after` is the Retry-After of a reply that is not 200,
    in seconds (retry_after_s).

    An API key the server sends back is replaced by [api-key] throughout, and `redactions` (present only then) counts
    the replacements.
    """
    check_endpoint(base_url, api_key)
    redact = _Redactor(api_key)
    out = {"http_status": None, "error": None, "capped": False, "content": "", "reasoning": "", "finish_reason": None,
           "usage": None, "timings": None, "ttft_s": None, "ttft_content_s": None, "wall_s": None, "n_chunks": 0,
           "done_marker": False, "sent": False, "id": None, "response_model": None, "router": None, "tool_calls": 0,
           "retry_after": None}
    calls = set()
    u = urllib.parse.urlparse(base_url.rstrip("/") + "/chat/completions")
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    headers.update(extra_headers or {})
    conn = _connection(u, connect_s)
    state = {"capped": False, "sent": False, "sock": None}
    t0 = now()

    timer = _watchdog(cap_s, state)
    try:
        conn.connect()
        sock = state["sock"] = conn.sock       # stored first, then the check: either this or on_cap sees the other
        if not state["capped"]:
            sock.settimeout(cap_s + 30)
            state["sent"] = True
            conn.request("POST", u.path, json.dumps(body).encode("utf-8"), headers)
            resp = conn.getresponse()
            out["http_status"] = resp.status
            if resp.status != 200:
                out["retry_after"] = retry_after_s(resp.getheader("Retry-After"))
                out["error"] = "HTTP %d: %s" % (resp.status, _error_body(resp, sock, redact))
            else:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if line.startswith("error"):                 # llama-server can emit `error: {...}` mid-stream
                        out["error"] = "server error line: " + redact(line)[:300]
                        break
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        out["done_marker"] = True
                        break
                    ch = json.loads(payload)
                    out["n_chunks"] += 1
                    # before the error check: an error chunk can carry the id and the usage of a billed reply
                    for key, field in (("id", "id"), ("response_model", "model")):
                        if isinstance(ch.get(field), str):
                            out[key] = ch[field]
                    if ch.get("usage"):
                        out["usage"] = ch["usage"]
                    if ch.get("openrouter_metadata"):
                        out["router"] = ch["openrouter_metadata"]
                    if ch.get("error"):
                        out["error"] = "stream error: " + str(redact(ch["error"]))[:300]
                        break
                    if ch.get("timings"):
                        out["timings"] = ch["timings"]
                    for c in ch.get("choices") or []:
                        d = c.get("delta") or {}
                        cont, reas = d.get("content") or "", d.get("reasoning_content") or d.get("reasoning") or ""
                        if (cont or reas) and out["ttft_s"] is None:
                            out["ttft_s"] = round(now() - t0, 4)
                        if cont and out["ttft_content_s"] is None:
                            out["ttft_content_s"] = round(now() - t0, 4)
                        out["content"] += cont
                        out["reasoning"] += reas
                        _note_calls(calls, c.get("index"), d)
                        if c.get("finish_reason"):
                            out["finish_reason"] = c["finish_reason"]
                if out["error"] is None and not state["capped"] and not out["done_marker"] and out["finish_reason"] is None:
                    out["error"] = "truncated stream (no [DONE] and no finish_reason)"
    except Exception as exc:                                  # noqa: BLE001  errors are data here
        if not state["capped"]:
            out["error"] = "%s: %s" % (type(exc).__name__, exc)
    finally:
        timer.cancel()
        try:
            conn.close()
        except OSError:
            pass
    out["sent"] = state["sent"]
    # a reply that stopped to call a tool made at least one attempt, however it was written
    out["tool_calls"] = len(calls) or int(out["finish_reason"] in ("tool_calls", "function_call"))
    out["capped"] = state["capped"] and state["sent"]
    if state["capped"] and not state["sent"]:
        out["error"] = UNSENT          # the model was never asked, so this is not a capped answer
    elif out["capped"]:
        out["error"] = None            # a cap is an outcome, not an error; partial output is kept
        out["finish_reason"] = out["finish_reason"] or "capped"
    out["wall_s"] = round(now() - t0, 3)
    out = {k: redact(v) for k, v in out.items()}     # the fixed result keys stay as they are
    if redact.count:
        out["redactions"] = redact.count
    return out


def _note_calls(calls, choice, delta):
    """Adds to `calls` one key for each tool call that this delta starts or goes on with."""
    given = delta.get("tool_calls")
    for call in given if isinstance(given, list) else [given] if given else []:
        index = call.get("index", call.get("id")) if isinstance(call, dict) else None
        calls.add((str(choice), str(index)))
    if delta.get("function_call"):
        calls.add((str(choice), "function_call"))


def _object(value):
    """`value` if it is an object, else {}: a server's odd reply must not stop its record (and cost) being written."""
    return value if isinstance(value, dict) else {}


def token_counts(res):
    """(prompt, completion, reasoning, source). Reasoning tokens only if the server reports them."""
    u = _object(res.get("usage"))
    t = _object(res.get("timings"))
    prompt = u.get("prompt_tokens", t.get("prompt_n"))
    comp = u.get("completion_tokens", t.get("predicted_n"))
    reasoning = _object(u.get("completion_tokens_details")).get("reasoning_tokens")
    src = "usage" if u else ("timings" if t else None)
    return prompt, comp, reasoning, src


def speed_summary(timings):
    t = _object(timings)
    return {"prefill_tok_s": t.get("prompt_per_second"), "decode_tok_s": t.get("predicted_per_second"),
            "prompt_n": t.get("prompt_n"), "predicted_n": t.get("predicted_n"), "cache_n": t.get("cache_n")}
