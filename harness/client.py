"""Streaming chat-completion client for llama-server (OpenAI-compatible), stdlib only.

One request, no retries. Errors are captured into the returned dict, never raised. The wall-clock cap is enforced by a
watchdog that shuts the socket down at the deadline (a plain socket timeout would only bound silence), keeping the partial output.
"""
import http.client
import json
import socket
import threading
import time
import urllib.parse


def build_body(model, prompt, max_tokens, seed, temperature=None, system=None):
    """Request body. Only fields the harness records are sent. No thinking control is sent (chat_template_kwargs absent)."""
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = {"model": model, "messages": messages, "stream": True, "stream_options": {"include_usage": True},
            "max_tokens": max_tokens, "seed": seed, "cache_prompt": False}
    if temperature is not None:
        body["temperature"] = temperature
    return body


CONNECT_S = 30.0


def stream_chat(base_url, body, cap_s, api_key=None, now=time.perf_counter, connect_s=CONNECT_S):
    """POST {base_url}/chat/completions with `body`. Returns a dict (see keys below).

    Plain http only. A connection that is refused, does not open within connect_s seconds or breaks, and any HTTP or
    stream error, is an endpoint error: `error` is set. It says nothing about the model.
    """
    out = {"http_status": None, "error": None, "capped": False, "content": "", "reasoning": "", "finish_reason": None,
           "usage": None, "timings": None, "ttft_s": None, "ttft_content_s": None, "wall_s": None, "n_chunks": 0,
           "done_marker": False}
    u = urllib.parse.urlparse(base_url.rstrip("/") + "/chat/completions")
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=connect_s)
    state = {"capped": False}
    t0 = now()

    def on_cap():
        state["capped"] = True
        try:
            if conn.sock is not None:
                conn.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(cap_s, on_cap)
    timer.daemon = True
    timer.start()
    try:
        conn.connect()
        conn.sock.settimeout(cap_s + 30)
        conn.request("POST", u.path, json.dumps(body).encode("utf-8"), headers)
        resp = conn.getresponse()
        out["http_status"] = resp.status
        if resp.status != 200:
            out["error"] = "HTTP %d: %s" % (resp.status, resp.read(500).decode("utf-8", "replace"))
        else:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("error"):                 # llama-server can emit `error: {...}` mid-stream
                    out["error"] = "server error line: " + line[:300]
                    break
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    out["done_marker"] = True
                    break
                ch = json.loads(payload)
                out["n_chunks"] += 1
                if ch.get("error"):
                    out["error"] = "stream error: " + str(ch["error"])[:300]
                    break
                if ch.get("usage"):
                    out["usage"] = ch["usage"]
                if ch.get("timings"):
                    out["timings"] = ch["timings"]
                for c in ch.get("choices") or []:
                    d = c.get("delta") or {}
                    cont, reas = d.get("content") or "", d.get("reasoning_content") or ""
                    if (cont or reas) and out["ttft_s"] is None:
                        out["ttft_s"] = round(now() - t0, 4)
                    if cont and out["ttft_content_s"] is None:
                        out["ttft_content_s"] = round(now() - t0, 4)
                    out["content"] += cont
                    out["reasoning"] += reas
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
    out["capped"] = state["capped"]
    if out["capped"]:
        out["error"] = None            # a cap is an outcome, not an error; partial output is kept
        out["finish_reason"] = out["finish_reason"] or "capped"
    out["wall_s"] = round(now() - t0, 3)
    return out


def token_counts(res):
    """(prompt, completion, reasoning, source). Reasoning tokens only if the server reports them."""
    u = res.get("usage") or {}
    t = res.get("timings") or {}
    prompt = u.get("prompt_tokens", t.get("prompt_n"))
    comp = u.get("completion_tokens", t.get("predicted_n"))
    reasoning = (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
    src = "usage" if u else ("timings" if t else None)
    return prompt, comp, reasoning, src


def speed_summary(timings):
    t = timings or {}
    return {"prefill_tok_s": t.get("prompt_per_second"), "decode_tok_s": t.get("predicted_per_second"),
            "prompt_n": t.get("prompt_n"), "predicted_n": t.get("predicted_n"), "cache_n": t.get("cache_n")}
