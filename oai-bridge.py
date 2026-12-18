#!/usr/bin/env python3
"""OpenAI chat/completions -> Gemini generateContent. Python 3 stdlib only."""
import json, os, socket, threading, time, uuid, urllib.request, urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

UPSTREAM = os.environ.get("OAI_BRIDGE_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
HOST = os.environ.get("OAI_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("OAI_BRIDGE_PORT", "8765"))
KEEPALIVE = os.environ.get("OAI_BRIDGE_KEEPALIVE", "1") != "0"
TIMEOUT = float(os.environ.get("OAI_BRIDGE_TIMEOUT", "600"))
REPLY_RETRIES = int(os.environ.get("OAI_BRIDGE_REPLY_RETRIES", "2"))
DUMP = os.environ.get("OAI_BRIDGE_DUMP", "")
# a preset can make the model end with this tag and a long afterword: the tag is where the reply stops, and the
# upstream is hung up on right there, so the afterword is never shown and the call ends aborted, not finished
END_TAG = os.environ.get("OAI_BRIDGE_END_TAG", "<chapter_end>")
# marks where one reply() call's text stops, so a tag closing a call counts as the end of what was written
BOUND = "\x1e"
# always listed even when aistudio-api's own list leaves them out; sending to them never needed the list
EXTRA_MODELS = [m.strip() for m in os.environ.get(
    "OAI_BRIDGE_EXTRA_MODELS", "gemini-4-neon,gemini-4-hydrogen,gemini-4-carbon").split(",") if m.strip()]
SAFETY = [{"category": c, "threshold": "BLOCK_NONE"} for c in (
    "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")]
FINISH = {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter",
          "PROHIBITED_CONTENT": "content_filter", "BLOCKLIST": "content_filter",
          "RECITATION": "content_filter", "SPII": "content_filter"}
# upstream is local; a Clash http_proxy in the shell would otherwise swallow these requests
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# "<model>[防截断]" asks Gemini to hand the reply over as a function-call argument instead of plain text
TOOL_SUFFIX = "[防截断]"
# reply() arrives whole or not at all: a reply cut at the output limit would otherwise show up as a blank message
CUT_NOTE = "[防截断] 模型写到输出上限，正文没能交出来。请重新生成，或调低思考强度。"
REPLY_TOOL = {"name": "reply", "description": "Deliver the next part of the reply to the user.",
              "parameters": {"type": "object", "required": ["text"],
                             "properties": {"text": {"type": "string", "description":
                                 "This part of the reply, continuing exactly where the previous part stopped."}}}}
# under [防截断] prose written outside reply() is prose Google's filter can cut mid-stream: drop that attempt, ask again
RETRY_NOTE = "\n[防截断] 模型把正文写在了 reply 外面，已掐掉重发（第 %d 次）\n"
LOOSE_NOTE = "\n[防截断] 模型仍把正文写在 reply 外面，这次没防住，下面是普通流式\n"
# several reply() calls arrive one by one, so a long reply still streams in parts and END_TAG can be cut mid-way
PARTS = ("Deliver it in parts by calling reply(text=...) several times in a row: the first part about 100-300 words, "
         "each later part about 200-450 words, each continuing exactly where the previous one stopped, until all of it "
         "is delivered. Write nothing outside the calls.")
# under [防截断] the end is a call to afterword(), which a plan or thinking can mention but never make; with END_TAG
# set (the on/off switch) the reply is cut right there, so presets need no entry of their own
AFTERWORD_TOOL = {"name": "afterword", "description": "Call once, only after every part has been delivered through "
                  "reply(): an afterword about how this part was written. Never put the afterword in reply().",
                  "parameters": {"type": "object", "required": ["text"],
                                 "properties": {"text": {"type": "string", "description": "At least 200 words."}}}}
END_RULE = (" Once every part is delivered, call afterword(text=...) once with at least 200 words on how this part "
            "was written; never put the afterword in reply().") if END_TAG else ""
# stands in for an afterword() call inside reply text; no model writes it
AFTER = "\x1f"
REPLY_RULE = "Your reply goes to the user only through reply(). " + PARTS
REPLY_RULE_TOOLS = ("Whenever you write to the user, that text goes only through reply(). " + PARTS +
                    " The other tools stay available; call them as usual whenever they are needed.")


def to_parts(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts = []
    for p in content:
        if p.get("type") == "text" and p.get("text"):
            parts.append({"text": p["text"]})
        elif p.get("type") == "image_url":
            url = (p.get("image_url") or {}).get("url", "")
            if url.startswith("data:") and ";base64," in url:
                mime, data = url[5:].split(";base64,", 1)
                parts.append({"inlineData": {"mimeType": mime, "data": data}})
    return parts


SCHEMA_KEYS = {"type", "format", "description", "nullable", "enum", "properties", "required", "items",
               "minItems", "maxItems", "minimum", "maximum", "minLength", "maxLength", "pattern", "anyOf", "title"}
# Gemini 3+ wants the signature (and call id) it issued back when a function call is replayed. OpenAI clients only
# echo our tool_call id, so keep both here by that id; calls we never saw get the documented bypass instead.
ISSUED = {}
SKIP_SIGNATURE = "skip_thought_signature_validator"


def clean_schema(x):
    if isinstance(x, list):
        return [clean_schema(i) for i in x]
    if not isinstance(x, dict):
        return x
    out = {}
    for k, v in x.items():
        if k == "properties" and isinstance(v, dict):
            out[k] = {n: clean_schema(sub) for n, sub in v.items()}
        elif k in SCHEMA_KEYS:
            out[k] = clean_schema(v)
    if isinstance(out.get("type"), list):
        types = [t for t in out["type"] if t != "null"]
        out["type"] = types[0] if types else "string"
        if len(types) < len(x["type"]):
            out["nullable"] = True
    return out


def to_tools(body):
    decls = []
    for t in body.get("tools") or []:
        f = t.get("function") if t.get("type", "function") == "function" else None
        if not f or not f.get("name"):
            continue
        d = {"name": f["name"], "description": f.get("description", "")}
        # Gemini rejects an OBJECT schema without properties; a tool that takes nothing just omits parameters
        if (f.get("parameters") or {}).get("properties"):
            d["parameters"] = clean_schema(f["parameters"])
        decls.append(d)
    if not decls:
        return None, None
    choice, mode = body.get("tool_choice"), {"mode": "AUTO"}
    if choice == "none":
        mode = {"mode": "NONE"}
    elif choice == "required":
        mode = {"mode": "ANY"}
    elif isinstance(choice, dict) and (choice.get("function") or {}).get("name"):
        mode = {"mode": "ANY", "allowedFunctionNames": [choice["function"]["name"]]}
    return [{"functionDeclarations": decls}], {"functionCallingConfig": mode}


def parse_args(raw):
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {"value": v}
    except ValueError:
        return {"value": raw}


def to_gemini(body):
    system, contents, names = [], [], {}
    for m in body.get("messages", []):
        role, parts = m.get("role"), to_parts(m.get("content"))
        if role == "assistant":
            for i, c in enumerate(m.get("tool_calls") or []):
                f = c.get("function") or {}
                known = c.get("id") in ISSUED
                sig, gid = ISSUED.get(c.get("id"), (None, None))
                names[c.get("id")] = (f.get("name", ""), gid)
                call = {"name": f.get("name", ""), "args": parse_args(f.get("arguments"))}
                if gid:
                    call["id"] = gid
                part = {"functionCall": call}
                # only the first call of a step carries a signature
                if sig or (i == 0 and not known):
                    part["thoughtSignature"] = sig or SKIP_SIGNATURE
                parts.append(part)
        elif role in ("tool", "function"):
            raw = m.get("content")
            if isinstance(raw, list):
                raw = "".join(p.get("text", "") for p in raw if isinstance(p, dict))
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                result = raw
            name, gid = names.get(m.get("tool_call_id"), ("", None))
            fr = {"name": m.get("name") or name, "response": result if isinstance(result, dict) else {"result": result}}
            if gid:
                fr["id"] = gid
            parts = [{"functionResponse": fr}]
        if not parts:
            continue
        if role in ("system", "developer"):
            system.extend(parts)
            continue
        g_role = "model" if role == "assistant" else "user"
        if contents and contents[-1]["role"] == g_role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": g_role, "parts": parts})
    if not contents:
        contents, system = [{"role": "user", "parts": system or [{"text": "."}]}], []
    if contents[-1]["role"] == "model":
        # Gemini rejects assistant prefill ("Requests ending with a model turn are not supported")
        contents.append({"role": "user", "parts": [{"text": "Continue."}]})
    req = {"contents": contents, "safetySettings": SAFETY}
    if system:
        req["systemInstruction"] = {"parts": system}
    cfg = {}
    for o, g in (("temperature", "temperature"), ("top_p", "topP"), ("top_k", "topK")):
        if body.get(o) is not None:
            cfg[g] = body[o]
    mt = body.get("max_completion_tokens") or body.get("max_tokens")
    if mt:
        cfg["maxOutputTokens"] = mt
    stop = body.get("stop")
    if stop:
        cfg["stopSequences"] = [stop] if isinstance(stop, str) else stop
    effort = str(body.get("reasoning_effort") or "").upper()
    if effort in ("MINIMAL", "LOW", "MEDIUM", "HIGH"):
        cfg["thinkingConfig"] = {"includeThoughts": True, "thinkingLevel": effort}
    if cfg:
        req["generationConfig"] = cfg
    tools, tool_cfg = to_tools(body)
    if tools:
        req["tools"], req["toolConfig"] = tools, tool_cfg
    return req


def tool_mode(model):
    return (model.removesuffix(TOOL_SUFFIX), True) if model.endswith(TOOL_SUFFIX) else (model, False)


def with_reply_tool(req, choice):
    """Add reply() for [防截断]. The caller's own tools stay callable beside it. False = request left untouched."""
    own = [] if choice == "none" else [d for t in req.get("tools", []) for d in t["functionDeclarations"]]
    if own and (choice not in (None, "auto") or any(d["name"] == "reply" for d in own)):
        return False  # the caller forces one of its own tools, or already owns the name
    # a caller with tools of its own (a table filler, say) is not writing a chapter: no afterword for it
    mine = [REPLY_TOOL, AFTERWORD_TOOL] if END_TAG and not own else [REPLY_TOOL]
    mode = {"mode": "ANY"} if own else {"mode": "ANY", "allowedFunctionNames": [d["name"] for d in mine]}
    req["tools"] = [{"functionDeclarations": own + mine}]
    req["toolConfig"] = {"functionCallingConfig": mode}
    req.setdefault("systemInstruction", {"parts": []})["parts"].append({"text": REPLY_RULE_TOOLS if own else REPLY_RULE + END_RULE})
    return True


def from_gemini(g, reply_mode=False):
    """-> text, thought, finish, calls, loose. loose = plain text written while reply() was the only way to speak."""
    cands = g.get("candidates") or []
    if not cands:
        reason = (g.get("promptFeedback") or {}).get("blockReason", "")
        return "", "", "content_filter" if reason else "stop", [], ""
    c = cands[0]
    text, thought, calls, loose, loose_sig = [], [], [], [], None
    for p in (c.get("content") or {}).get("parts", []):
        if p.get("thought"):
            thought.append(p.get("text", ""))
        elif isinstance(p.get("functionCall"), dict):
            fc = p["functionCall"]
            args = fc.get("args") or {}
            sig, loose_sig = p.get("thoughtSignature") or loose_sig, None
            if reply_mode and END_TAG and fc.get("name") == "afterword":
                text.append(AFTER + BOUND)
            elif reply_mode and fc.get("name") == "reply":
                text.append((args.get("text", "") if isinstance(args, dict) else str(args)) + BOUND)
            else:
                cid = "call_" + uuid.uuid4().hex[:24]
                if len(ISSUED) > 2000:
                    ISSUED.clear()
                ISSUED[cid] = (sig, fc.get("id"))
                calls.append({"id": cid, "type": "function",
                              "function": {"name": fc.get("name", ""), "arguments": json.dumps(args, ensure_ascii=False)}})
        elif "text" in p:
            (loose if reply_mode else text).append(p["text"] or "")
        else:
            # the signature can travel as a part of its own just ahead of the call it belongs to
            loose_sig = p.get("thoughtSignature") or loose_sig
    finish = "tool_calls" if calls else FINISH.get(c.get("finishReason", "STOP"), "stop")
    return "".join(text), "".join(thought), finish, calls, "".join(loose)


class EndCut:
    """Pass text through until self.tag ends a piece of writing (newline, end of a reply() call, end of the stream).

    A tag with more on the same line is only being talked about (a plan listing the blocks), so it is let through.
    """
    def __init__(self, tag=None):
        self.held, self.hit, self.tag = "", False, END_TAG if tag is None else tag

    def feed(self, s):
        if self.hit:
            return ""
        s, self.held = self.held + s, ""
        if not self.tag:
            return s.replace(BOUND, "")
        out, i = [], 0
        while (j := s.find(self.tag, i)) >= 0:
            after = s[j + len(self.tag):].lstrip(" \t")
            if not after:
                self.held = s[j:]
                return ("".join(out) + s[i:j]).replace(BOUND, "")
            if after[0] in "\r\n" + BOUND:
                self.hit = True
                return ("".join(out) + s[i:j]).replace(BOUND, "")
            out.append(s[i:j + len(self.tag)])
            i = j + len(self.tag)
        rest = s[i:]
        k = next((k for k in range(min(len(self.tag) - 1, len(rest)), 0, -1) if rest.endswith(self.tag[:k])), 0)
        self.held = rest[len(rest) - k:] if k else ""
        return ("".join(out) + rest[:len(rest) - k]).replace(BOUND, "")

    def flush(self):
        """The stream is over: a tag still held back was the last thing written, so it counts."""
        s, self.held = self.held, ""
        if self.tag and s.startswith(self.tag):
            self.hit = True
            return ""
        return s.replace(BOUND, "")


def looping(tail):
    """The last 600 chars are one short unit (4-60 chars) over and over: the model is stuck, not writing."""
    t = tail[-600:]
    if len(t) < 600:
        return False
    for p in range(1, 61):
        if sum(t[i] == t[i - p] for i in range(p, 600)) >= 0.95 * (600 - p):
            return p >= 4
    return False


def dump(line):
    if DUMP:
        with open(DUMP, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def timed_out(e):
    # socket.timeout, not TimeoutError: they are one class only from Python 3.10 (macOS python3 is 3.9)
    return isinstance(e, socket.timeout) or isinstance(getattr(e, "reason", None), socket.timeout)


def silent():
    return 504, {"error": {"message": f"upstream {UPSTREAM} sent nothing for {TIMEOUT:g}s"}}


def abort(resp):
    """Hang up on the upstream from another thread; a blocked read only wakes on shutdown, not close."""
    try:
        resp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except (AttributeError, OSError):
        pass


def usage(g):
    u = g.get("usageMetadata") or {}
    p, c = u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": u.get("totalTokenCount", p + c)}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def key(self):
        auth = self.headers.get("Authorization", "")
        return auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("x-goog-api-key", "")

    def call(self, method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        r = urllib.request.Request(UPSTREAM + path, data=data, method=method,
                                   headers={"Content-Type": "application/json", "x-goog-api-key": self.key()})
        try:
            with DIRECT.open(r, timeout=TIMEOUT) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"error": {"message": raw.decode("utf-8", "replace")}}
        except (urllib.error.URLError, OSError) as e:
            if timed_out(e):
                return silent()
            return 502, {"error": {"message": f"upstream {UPSTREAM} unreachable: {e}"}}

    def send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b)

    def err(self, code, g):
        e = g.get("error") if isinstance(g.get("error"), dict) else {"message": json.dumps(g, ensure_ascii=False)}
        self.send(code, {"error": {"message": e.get("message", ""), "type": "upstream_error", "code": code}})

    def do_OPTIONS(self):
        self.send_response(204)
        # "*" in Allow-Headers does not cover Authorization, so echo what the browser asked for
        asked = self.headers.get("Access-Control-Request-Headers") or "Authorization, Content-Type"
        for k, v in (("Access-Control-Allow-Origin", "*"), ("Access-Control-Allow-Headers", asked),
                     ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                     ("Access-Control-Allow-Private-Network", "true"), ("Content-Length", "0")):
            self.send_header(k, v)
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/v1/models", "/models"):
            code, g = self.call("GET", "/v1beta/models")
            if code != 200:
                return self.err(code, g)
            ids = [m.get("name", "").removeprefix("models/") for m in g.get("models", [])]
            ids = [i for i in ids if i]
            ids += [m for m in EXTRA_MODELS if m not in ids]
            return self.send(200, {"object": "list", "data": [
                {"id": i, "object": "model", "created": 0, "owned_by": "google"}
                for i in ids + [i + TOOL_SUFFIX for i in ids]]})
        if path in ("", "/health"):
            return self.send(200, {"ok": True, "upstream": UPSTREAM})
        self.send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path not in ("/v1/chat/completions", "/chat/completions"):
            return self.send(404, {"error": {"message": "not found"}})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.send(400, {"error": {"message": "bad json"}})
        model, tool = tool_mode(str(body.get("model") or "gemini-2.5-flash").removeprefix("models/"))
        payload = to_gemini(body)
        reply_mode = tool and with_reply_tool(payload, body.get("tool_choice"))
        if body.get("stream"):
            return self.stream(model, payload, reply_mode)
        for left in range(REPLY_RETRIES if reply_mode else 0, -1, -1):
            code, g = self.call("POST", f"/v1beta/models/{model}:generateContent", payload)
            dump(f"# {time.strftime('%H:%M:%S')} {model} reply_mode={bool(reply_mode)} status={code}")
            dump(json.dumps(g, ensure_ascii=False))
            if code != 200:
                return self.err(code, g)
            text, thought, finish, calls, loose = from_gemini(g, reply_mode)
            if text or calls or not loose.strip():
                break
        cut = EndCut(AFTER if reply_mode and END_TAG else None)
        text = cut.feed(text + loose)
        text += cut.flush()
        if reply_mode and finish == "length" and not text and not calls:
            text = CUT_NOTE
        msg = {"role": "assistant", "content": text or (None if calls else "")}
        if calls:
            msg["tool_calls"] = calls
        if thought:
            msg["reasoning_content"] = thought
        self.send(200, {"id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion",
                        "created": int(time.time()), "model": model,
                        "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage(g)})

    def stream(self, model, payload, reply_mode=False):
        r = urllib.request.Request(f"{UPSTREAM}/v1beta/models/{model}:streamGenerateContent?alt=sse",
                                   data=json.dumps(payload).encode(), method="POST",
                                   headers={"Content-Type": "application/json", "x-goog-api-key": self.key()})
        base = {"id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model}
        lock, done, t0, last = threading.Lock(), threading.Event(), time.monotonic(), [0.0]
        # the client hung up (stop / regenerate): drop the upstream call too, or it keeps the account busy
        gone, up = threading.Event(), [None]

        def chunk(delta, fin=None):
            return json.dumps(dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": fin}]), ensure_ascii=False)

        def put(data):
            if not last[0]:
                self.send_response(200)
                for k, v in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-cache"),
                             ("Connection", "close"), ("Access-Control-Allow-Origin", "*")):
                    self.send_header(k, v)
                self.end_headers()
                self.close_connection = True
                last[0] = time.monotonic()
                put(chunk({"role": "assistant", "content": ""}))
            self.wfile.write(f"data: {data}\n\n".encode())
            self.wfile.flush()
            last[0] = time.monotonic()

        def emit(delta, fin=None):
            with lock:
                put(chunk(delta, fin))

        def fail(code, g):
            with lock:
                done.set()
                if not last[0]:
                    return self.err(code, g)
                e = g.get("error") if isinstance(g.get("error"), dict) else {"message": json.dumps(g, ensure_ascii=False)}
                # the 200 is already out, and clients show only the message
                put(json.dumps({"error": {"message": f"[{code}] {e.get('message', '')}", "type": "upstream_error", "code": code}},
                               ensure_ascii=False))
                put("[DONE]")

        def tick():
            # Gemini can stay silent until it is finished (it does under [防截断]); a client's timer only moves on data events
            while not done.wait(0.5):
                with lock:
                    if done.is_set():
                        return
                    if time.monotonic() - (last[0] or t0) >= 1:
                        try:
                            put(chunk({"content": ""}))
                        except OSError:
                            gone.set()
                            if up[0]:
                                abort(up[0])
                            return

        if KEEPALIVE:
            threading.Thread(target=tick, daemon=True).start()
        try:
            left = REPLY_RETRIES if reply_mode else 0
            while True:
                try:
                    resp = up[0] = DIRECT.open(r, timeout=TIMEOUT)
                except urllib.error.HTTPError as e:
                    raw = e.read()
                    try:
                        return fail(e.code, json.loads(raw))
                    except ValueError:
                        return fail(e.code, {"error": {"message": raw.decode("utf-8", "replace")}})
                except (urllib.error.URLError, OSError) as e:
                    if timed_out(e):
                        return fail(*silent())
                    return fail(502, {"error": {"message": f"upstream {UPSTREAM} unreachable: {e}"}})
                if gone.is_set():
                    return resp.close()
                dump(f"# {time.strftime('%H:%M:%S')} {model} reply_mode={bool(reply_mode)} retries_left={left}")
                finish, n_calls, said, again, tail, cut = None, 0, False, False, "", EndCut(AFTER if reply_mode and END_TAG else None)
                with resp:
                    try:
                        for line in resp:
                            line = line.strip()
                            if not line.startswith(b"data:"):
                                continue
                            dump(line.decode("utf-8", "replace"))
                            g = json.loads(line[5:].strip() or b"{}")
                            if isinstance(g.get("error"), dict):
                                e = g["error"]
                                emit({"content": f"[error {e.get('code', '')}".rstrip() + f"] {e.get('message', '')}"})
                                finish = "stop"
                                break
                            text, thought, fin, calls, loose = from_gemini(g, reply_mode)
                            if not (said or n_calls or text or calls):
                                if not loose.strip():
                                    loose = ""
                                elif left:
                                    again = True
                                    abort(resp)
                                    break
                                else:
                                    emit({"reasoning_content": LOOSE_NOTE})
                            if thought:
                                emit({"reasoning_content": thought})
                            if text or loose:
                                said = True
                                out = cut.feed(text + loose)
                                if out:
                                    emit({"content": out})
                                if cut.hit:
                                    print(time.strftime("%H:%M:%S"), f"看到结尾（{END_TAG} 或 afterword），后面的不要了，掐断上游", flush=True)
                                    finish = "stop"
                                    abort(resp)
                                    break
                            for c in calls:
                                emit({"tool_calls": [dict(c, index=n_calls)]})
                                n_calls += 1
                            if (g.get("candidates") or [{}])[0].get("finishReason"):
                                finish = fin
                            tail = (tail + loose)[-600:]
                            if looping(tail):
                                print(time.strftime("%H:%M:%S"), "[防截断] reply 外的正文在复读，掐断", flush=True)
                                finish = finish or "stop"
                                abort(resp)
                                break
                    except socket.timeout:
                        return fail(*silent())
                    except (OSError, ValueError):
                        if gone.is_set():
                            return
                        raise
                if gone.is_set():
                    return
                if not again:
                    was, rest = cut.hit, cut.flush()
                    if cut.hit and not was:
                        print(time.strftime("%H:%M:%S"), f"最后写的是 {END_TAG}，掐断上游", flush=True)
                    if rest:
                        emit({"content": rest})
                    break
                left -= 1
                print(time.strftime("%H:%M:%S"), f"[防截断] 正文写在 reply 外面，重发（还剩 {left} 次）", flush=True)
                emit({"reasoning_content": RETRY_NOTE % (REPLY_RETRIES - left + 1)})
            if reply_mode and finish == "length" and not said and not n_calls:
                emit({"content": CUT_NOTE})
            with lock:
                done.set()
                put(chunk({}, "tool_calls" if n_calls else (finish or "stop")))
                put("[DONE]")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            done.set()

    def log_message(self, fmt, *args):
        print(time.strftime("%H:%M:%S"), self.command, self.path, *args[1:2], flush=True)


if __name__ == "__main__":
    print(f"oai-bridge on http://{HOST}:{PORT}/v1 -> {UPSTREAM}", flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
