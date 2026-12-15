"""Self-check: fake Gemini upstream + bridge, asserts the translation. Run: python check.py"""
import collections, importlib.util, json, os, socket, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

seen = {}
hits = collections.Counter()
UNIT = "}]}>!]}]finally"

class Fake(BaseHTTPRequestHandler):
    def _s(self, code, o):
        b = json.dumps(o).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.headers.get("x-goog-api-key") != "k1":
            return self._s(401, {"error": {"message": "bad key"}})
        self._s(200, {"models": [{"name": "models/gemini-x"}]})
    def do_POST(self):
        seen["path"] = self.path
        seen["req"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "fast-503" in self.path:
            time.sleep(0.3)
            return self._s(503, {"error": {"message": "busy"}})
        if "slow-503" in self.path:
            time.sleep(1.8)
            return self._s(503, {"error": {"message": "busy"}})
        if "stream-err" in self.path:
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(b'data: {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}}\n\n')
            return
        if "hang" in self.path:
            # headers, then silence; notice the bridge hanging up the way an async server would, by reading EOF
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(b": ping\n\n"); self.wfile.flush()
            t, conn = time.time(), self.connection
            conn.settimeout(0.3)
            while time.time() - t < 6:
                try:
                    if conn.recv(1) == b"":
                        seen["hung_up"] = time.time() - t
                        return
                except TimeoutError:
                    pass
            return
        if "drip" in self.path:
            # never a word, but enough comment lines that no read ever times out
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            seen.pop("drip_end", None)
            t = time.time()
            self.connection.settimeout(0.2)
            while time.time() - t < 12:
                try:
                    self.wfile.write(b": ping\n\n"); self.wfile.flush()
                    if self.connection.recv(1) == b"":
                        break
                except socket.timeout:
                    pass
                except OSError:
                    break
            seen["drip_end"] = time.time() - t
            return
        if "slow-reply" in self.path:
            # reply() arrives inside the wait and the stream then outlives it
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            time.sleep(2.5)
            for w, fin in (("first", {}), (" last", {"finishReason": "STOP"})):
                part = {"functionCall": {"name": "reply", "args": {"text": w}}}
                self.wfile.write(f"data: {json.dumps({'candidates': [dict(content={'parts': [part]}, **fin)]})}\n\n".encode())
                self.wfile.flush(); time.sleep(0 if fin else 3)
            return
        if "mute-long" in self.path:
            time.sleep(8)
            return
        if "mute" in self.path:
            time.sleep(3.5)
            return self._s(200, {"candidates": [{"content": {"parts": [{"text": "too late"}]}, "finishReason": "STOP"}]})
        if "slow-head" in self.path:
            time.sleep(3.2)
        if "slow-body" in self.path:
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.flush(); time.sleep(3.2)
            self.wfile.write(b'data: {"candidates": [{"content": {"parts": [{"text": "late"}]}, "finishReason": "STOP"}]}\n\n')
            return
        if "capped" in self.path:
            cut = {"candidates": [{"content": {"parts": [{"text": "plan", "thought": True}]}, "finishReason": "MAX_TOKENS"}]}
            if ":streamGenerateContent" not in self.path:
                return self._s(200, cut)
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(f"data: {json.dumps(cut)}\n\n".encode()); self.wfile.flush()
            return
        model = self.path.split("/models/")[1].split(":")[0]
        hits[model] += 1
        # looseN: the first N answers put the prose in plain text instead of reply(); looper also gets stuck repeating
        # typedN: the first N answers type the reply() call out as text (as gemini-4-argon did), then get stuck closing it
        typed = model.startswith("typed")
        if model.startswith("looper") or (model[:5] in ("loose", "typed") and hits[model] <= int(model[5])):
            plan = {"candidates": [{"content": {"parts": [{"text": "plan", "thought": True}]}}]}
            said = [{"text": "<rainchain>outside"}, {"text": " more"}]
            if typed:
                said = [{"text": "<CALL>default_api:re"}, {"text": "ply{text:"}, {"text": "<rainchain>inside"}, {"text": " more}"}]
            if ":streamGenerateContent" not in self.path:
                said += [{"text": UNIT * 60}] if typed else []
                return self._s(200, {"candidates": [{"content": {"parts": plan["candidates"][0]["content"]["parts"] + said},
                                                     "finishReason": "STOP"}]})
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            chunks = [plan] + [{"candidates": [{"content": {"parts": [t]}}]} for t in said]
            if model.startswith("looper") or typed:
                chunks += [{"candidates": [{"content": {"parts": [{"text": UNIT}]}}]}] * 400
            chunks[-1] = {"candidates": [dict(chunks[-1]["candidates"][0], finishReason="STOP")]}
            try:
                for c in chunks:
                    self.wfile.write(f"data: {json.dumps(c)}\n\n".encode()); self.wfile.flush()
                    time.sleep(0.002)
            except OSError:
                pass
            return
        names = [d["name"] for t in seen["req"].get("tools", []) for d in t["functionDeclarations"]]
        called = []
        if "fill" in names:
            called += [{"thoughtSignature": "SIG1"}, {"functionCall": {"name": "fill", "args": {"row": "y"}, "id": "g1"}}]
        if "reply" in names:
            called += [{"functionCall": {"name": "reply", "args": {"text": "long reply"}}}]
        if called and ":streamGenerateContent" in self.path:
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            for c in ({"candidates": [{"content": {"parts": [{"text": "plan", "thought": True}]}}]},
                      {"candidates": [{"content": {"parts": called}, "finishReason": "STOP"}]}):
                self.wfile.write(f"data: {json.dumps(c)}\n\n".encode()); self.wfile.flush()
            return
        if called:
            return self._s(200, {"candidates": [{"content": {"parts": called}, "finishReason": "STOP"}]})
        if ":streamGenerateContent" in self.path:
            assert "alt=sse" in self.path
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            for c in ({"candidates": [{"content": {"parts": [{"text": "hmm", "thought": True}]}}]},
                      {"candidates": [{"content": {"parts": [{"text": "h"}]}}]},
                      {"candidates": [{"content": {"parts": [{"text": "i"}]}, "finishReason": "STOP"}]}):
                self.wfile.write(f"data: {json.dumps(c)}\n\n".encode()); self.wfile.flush()
            return
        self._s(200, {"candidates": [{"content": {"parts": [{"text": "hmm", "thought": True}, {"text": "hi"}]},
                                      "finishReason": "MAX_TOKENS"}]})
    def log_message(self, *a): pass

up = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=up.serve_forever, daemon=True).start()
env = dict(os.environ, OAI_BRIDGE_UPSTREAM=f"http://127.0.0.1:{up.server_port}", OAI_BRIDGE_PORT="18765", OAI_BRIDGE_EXTRA_MODELS="",
           http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9", no_proxy="", NO_PROXY="")
br = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "oai-bridge.py")],
                      env=env, stdout=subprocess.DEVNULL)
short = subprocess.Popen(br.args, env=dict(env, OAI_BRIDGE_PORT="18767", OAI_BRIDGE_TIMEOUT="2"), stdout=subprocess.DEVNULL)
waits = [subprocess.Popen(br.args, env=dict(env, OAI_BRIDGE_PORT=str(p), OAI_BRIDGE_WAIT="4", OAI_BRIDGE_KEEPALIVE=k),
                          stdout=subprocess.DEVNULL) for p, k in ((18768, "1"), (18769, "0"))]
dump_path = tempfile.mkstemp(suffix=".log")[1]
quiet = subprocess.Popen(br.args, env=dict(env, OAI_BRIDGE_PORT="18766", OAI_BRIDGE_KEEPALIVE="0", OAI_BRIDGE_DUMP=dump_path),
                         stdout=subprocess.DEVNULL)
B = "http://127.0.0.1:18765/v1"

def req(path, body=None, key="k1", base=None):
    r = urllib.request.Request((base or B) + path, data=json.dumps(body).encode() if body else None,
                               headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r) as x:
            return x.status, x.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()

try:
    for port in (18765, 18766, 18767, 18768, 18769):
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health"); break
            except OSError:
                time.sleep(0.1)
    code, out = req("/models")
    assert code == 200 and [m["id"] for m in json.loads(out)["data"]] == ["gemini-x", "gemini-x[防截断]"], out
    assert req("/models", key="nope")[0] == 401
    # names in OAI_BRIDGE_EXTRA_MODELS are listed even when upstream leaves them out, without doubling ones it has
    extra = subprocess.Popen(br.args, env=dict(env, OAI_BRIDGE_PORT="18772", OAI_BRIDGE_EXTRA_MODELS="gemini-x, gemini-y"), stdout=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen("http://127.0.0.1:18772/health"); break
            except OSError:
                time.sleep(0.1)
        code, out = req("/models", base="http://127.0.0.1:18772/v1")
        ids = [m["id"] for m in json.loads(out)["data"]]
        assert ids == ["gemini-x", "gemini-y", "gemini-x[防截断]", "gemini-y[防截断]"], ids
    finally:
        extra.kill()
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "a"},
            {"role": "user", "content": [{"type": "text", "text": "b"}]}, {"role": "assistant", "content": "c"}]
    code, out = req("/chat/completions", {"model": "gemini-x", "messages": msgs, "max_tokens": 9})
    o = json.loads(out)
    assert code == 200 and o["choices"][0]["message"]["content"] == "hi", out
    assert o["choices"][0]["finish_reason"] == "length"
    g = seen["req"]
    assert seen["path"] == "/v1beta/models/gemini-x:generateContent"
    assert g["systemInstruction"] == {"parts": [{"text": "S"}]}
    assert [c["role"] for c in g["contents"]] == ["user", "model", "user"] and len(g["contents"][0]["parts"]) == 2
    assert all(s["threshold"] == "BLOCK_NONE" for s in g["safetySettings"]) and len(g["safetySettings"]) == 4
    assert g["generationConfig"]["maxOutputTokens"] == 9
    code, out = req("/chat/completions", {"model": "gemini-x", "messages": msgs, "stream": True})
    assert code == 200 and seen["path"].startswith("/v1beta/models/gemini-x:streamGenerateContent"), out
    assert '"content": "h"' in out and '"content": "i"' in out and '"reasoning_content": "hmm"' in out, out
    assert '"content": "hmm"' not in out and "tools" not in seen["req"], out
    o = json.loads(req("/chat/completions", {"model": "gemini-x", "messages": msgs})[1])
    assert o["choices"][0]["message"]["reasoning_content"] == "hmm", o
    code, out = req("/chat/completions", {"model": "gemini-x[防截断]", "messages": msgs, "stream": True,
                                          "reasoning_effort": "high"})
    g = seen["req"]
    assert seen["path"].startswith("/v1beta/models/gemini-x:streamGenerateContent"), seen["path"]
    assert g["toolConfig"]["functionCallingConfig"]["mode"] == "ANY" and g["tools"][0]["functionDeclarations"][0]["name"] == "reply"
    assert "reply(text=" in g["systemInstruction"]["parts"][-1]["text"]
    assert g["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "HIGH"}
    assert '"reasoning_content": "plan"' in out and '"content": "long reply"' in out, out
    assert '"finish_reason": "stop"' in out and out.rstrip().endswith("data: [DONE]"), out
    tools = [{"type": "function", "function": {"name": "fill", "description": "d", "parameters": {
        "type": "object", "additionalProperties": False, "properties": {"row": {"type": ["string", "null"]}}}}},
        {"type": "function", "function": {"name": "ping", "parameters": {"type": "object", "properties": {}}}}]
    rule = lambda g: "reply(text=" in json.dumps(g.get("systemInstruction"))
    decls = lambda g: g["tools"][0]["functionDeclarations"]
    # plain model + plugin tools: tools go through untouched, the call comes back as tool_calls
    code, out = req("/chat/completions", {"model": "gemini-x", "messages": msgs[:2], "tools": tools, "stream": True})
    g = seen["req"]
    assert [d["name"] for d in decls(g)] == ["fill", "ping"] and not rule(g), g
    assert "additionalProperties" not in decls(g)[0]["parameters"] and "parameters" not in decls(g)[1], decls(g)
    assert decls(g)[0]["parameters"]["properties"]["row"] == {"type": "string", "nullable": True}, decls(g)
    assert g["toolConfig"]["functionCallingConfig"]["mode"] == "AUTO"
    assert '"name": "fill"' in out and '"name": "reply"' not in out and '"finish_reason": "tool_calls"' in out, out
    cid = out.split('"tool_calls": [{"id": "')[1].split('"')[0]
    # replaying that call hands Gemini its own signature and id back; a call we never issued gets the bypass
    for tc_id, want_sig, want_id in ((cid, "SIG1", "g1"), ("c1", "skip_thought_signature_validator", None)):
        tmsgs = msgs[:2] + [{"role": "assistant", "content": None, "tool_calls": [
            {"id": tc_id, "type": "function", "function": {"name": "fill", "arguments": "{\"row\": \"x\"}"}}]},
            {"role": "tool", "tool_call_id": tc_id, "content": "{\"ok\": true}"}]
        o = json.loads(req("/chat/completions", {"model": "gemini-x", "messages": tmsgs, "tools": tools})[1])
        assert o["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "fill", o
        assert o["choices"][0]["finish_reason"] == "tool_calls" and o["choices"][0]["message"]["content"] is None, o
        parts = [p for c in seen["req"]["contents"] for p in c["parts"]]
        fc = next(p for p in parts if "functionCall" in p)
        fr = next(p["functionResponse"] for p in parts if "functionResponse" in p)
        assert fc["functionCall"]["args"] == {"row": "x"} and fc["thoughtSignature"] == want_sig, fc
        assert fc["functionCall"].get("id") == want_id and fr.get("id") == want_id and fr["name"] == "fill", (fc, fr)
    # [防截断] + plugin tools: reply() rides along, prose comes back as content and the plugin call as tool_calls
    code, out = req("/chat/completions", {"model": "gemini-x[防截断]", "messages": msgs[:2], "tools": tools, "stream": True})
    g = seen["req"]
    assert [d["name"] for d in decls(g)] == ["fill", "ping", "reply"] and rule(g), g
    assert "allowedFunctionNames" not in g["toolConfig"]["functionCallingConfig"], g["toolConfig"]
    assert '"content": "long reply"' in out and '"name": "fill"' in out and '"name": "reply"' not in out, out
    assert '"finish_reason": "tool_calls"' in out and out.rstrip().endswith("data: [DONE]"), out
    # a forced plugin tool is left alone; tool_choice none leaves reply() by itself
    req("/chat/completions", {"model": "gemini-x[防截断]", "messages": msgs[:2], "tools": tools, "tool_choice": "required"})
    g = seen["req"]
    assert [d["name"] for d in decls(g)] == ["fill", "ping"] and not rule(g), g
    assert g["toolConfig"]["functionCallingConfig"]["mode"] == "ANY"
    o = json.loads(req("/chat/completions", {"model": "gemini-x[防截断]", "messages": msgs[:2], "tools": tools, "tool_choice": "none"})[1])
    g = seen["req"]
    assert [d["name"] for d in decls(g)] == ["reply"] and rule(g), g
    assert o["choices"][0]["message"]["content"] == "long reply" and "tool_calls" not in o["choices"][0]["message"], o
    # while Gemini is silent an empty delta goes out every second, before and after its headers arrive
    beat = '"delta": {"content": ""}'
    for m, want in (("slow-head", '"content": "h"'), ("slow-body", '"content": "late"')):
        t = time.time()
        r = urllib.request.Request(B + "/chat/completions", headers={"Authorization": "Bearer k1"},
                                   data=json.dumps({"model": m, "messages": msgs[:2], "stream": True}).encode())
        with urllib.request.urlopen(r) as x:
            x.readline()
            first = time.time() - t
            out = x.read().decode()
        assert first < 2 and out.count(beat) >= 2 and out.index(beat) < out.index(want), (m, first, out)
        assert out.rstrip().endswith("data: [DONE]"), out
    assert beat not in req("/chat/completions", {"model": "gemini-x", "messages": msgs, "stream": True})[1]
    # an upstream error keeps its status when it is quick, and becomes an error event once the stream has started
    code, out = req("/chat/completions", {"model": "fast-503", "messages": msgs[:2], "stream": True})
    assert code == 503 and json.loads(out)["error"]["message"] == "busy", (code, out)
    code, out = req("/chat/completions", {"model": "slow-503", "messages": msgs[:2], "stream": True})
    assert code == 200 and '"error": {"message": "[503] busy", "type": "upstream_error", "code": 503}' in out, (code, out)
    # aistudio-api answers a stream with 200 and reports errors inside it; the status must survive into the text
    code, out = req("/chat/completions", {"model": "stream-err", "messages": msgs[:2], "stream": True})
    assert code == 200 and '"content": "[error 503] overloaded"' in out, (code, out)
    assert out.rstrip().endswith("data: [DONE]"), out
    # OAI_BRIDGE_KEEPALIVE=0: nothing is sent until Gemini speaks, so a late error still gets its status
    Q = "http://127.0.0.1:18766/v1"
    code, out = req("/chat/completions", {"model": "slow-body", "messages": msgs[:2], "stream": True}, base=Q)
    assert code == 200 and beat not in out and '"content": "late"' in out and out.rstrip().endswith("data: [DONE]"), out
    assert req("/chat/completions", {"model": "slow-503", "messages": msgs[:2], "stream": True}, base=Q)[0] == 503
    # OAI_BRIDGE_DUMP keeps what Gemini sent, line for line
    logged = open(dump_path, encoding="utf-8").read()
    assert "# " in logged and "slow-body reply_mode=False" in logged and '"text": "late"' in logged, logged
    # an upstream that goes quiet past OAI_BRIDGE_TIMEOUT says so instead of ending the stream empty
    S = "http://127.0.0.1:18767/v1"
    for stream in (True, False):
        code, out = req("/chat/completions", {"model": "mute", "messages": msgs[:2], "stream": stream}, base=S)
        assert "sent nothing for 2s" in out, (stream, code, out)
        assert (code, out.rstrip().endswith("data: [DONE]")) == ((200, True) if stream else (504, False)), (code, out)
    # the client hangs up mid-wait (stop / regenerate): the upstream call is dropped too, not left running
    seen.pop("hung_up", None)
    body = json.dumps({"model": "hang", "messages": msgs[:2], "stream": True}).encode()
    c = socket.create_connection(("127.0.0.1", 18765))
    c.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer k1\r\n"
              b"Content-Length: %d\r\n\r\n" % len(body) + body)
    c.recv(64); c.close()
    for _ in range(70):
        if "hung_up" in seen: break
        time.sleep(0.1)
    assert seen.get("hung_up", 99) < 4, seen.get("hung_up")
    r = urllib.request.Request(B + "/models", method="OPTIONS",
                               headers={"Origin": "http://127.0.0.1:8000", "Access-Control-Request-Method": "GET",
                                        "Access-Control-Request-Headers": "authorization,content-type"})
    with urllib.request.urlopen(r) as x:
        assert "authorization" in x.headers.get("Access-Control-Allow-Headers", "").lower()
    # [防截断] cut at the output limit before reply() arrived: say so instead of a blank message
    o = json.loads(req("/chat/completions", {"model": "capped[防截断]", "messages": msgs})[1])
    assert o["choices"][0]["finish_reason"] == "length" and "输出上限" in o["choices"][0]["message"]["content"], o
    code, out = req("/chat/completions", {"model": "capped[防截断]", "messages": msgs, "stream": True})
    assert "输出上限" in out and '"finish_reason": "length"' in out, out
    o = json.loads(req("/chat/completions", {"model": "capped", "messages": msgs})[1])
    assert o["choices"][0]["message"]["content"] == "", o
    # [防截断] and the prose arrives outside reply(): that attempt is dropped and asked again, the stray text never shown
    code, out = req("/chat/completions", {"model": "loose1-a[防截断]", "messages": msgs, "stream": True})
    assert hits["loose1-a"] == 2 and '"content": "long reply"' in out and "outside" not in out, (hits, out)
    assert "已掐掉重发（第 2 次）" in out and "没防住" not in out and out.rstrip().endswith("data: [DONE]"), out
    o = json.loads(req("/chat/completions", {"model": "loose1-b[防截断]", "messages": msgs})[1])
    assert hits["loose1-b"] == 2 and o["choices"][0]["message"]["content"] == "long reply", (hits, o)
    # still outside after two more tries: let it through as an ordinary stream and say so in the reasoning
    code, out = req("/chat/completions", {"model": "loose9-a[防截断]", "messages": msgs, "stream": True})
    assert hits["loose9-a"] == 3 and '"content": "<rainchain>outside more"' in out, (hits, out)
    assert "（第 3 次）" in out and out.count("没防住") == 1 and out.rstrip().endswith("data: [DONE]"), out
    o = json.loads(req("/chat/completions", {"model": "loose9-b[防截断]", "messages": msgs})[1])
    assert hits["loose9-b"] == 3 and o["choices"][0]["message"]["content"] == "<rainchain>outside more", (hits, o)
    # without the suffix plain text is just the reply
    code, out = req("/chat/completions", {"model": "loose9-c", "messages": msgs, "stream": True})
    assert hits["loose9-c"] == 1 and "outside" in out and "防截断" not in out, (hits, out)
    # stray prose that gets stuck repeating one short unit is hung up on instead of running to the output limit
    code, out = req("/chat/completions", {"model": "looper[防截断]", "messages": msgs, "stream": True})
    assert hits["looper"] == 3 and 30 < out.count("finally") < 100 and out.rstrip().endswith("data: [DONE]"), (hits, out.count("finally"))
    # past the first 64 chars ordinary stray prose streams piece by piece again
    assert out.count(UNIT + '"') > 20, out.count(UNIT + '"')
    # reply() typed out as text: asking again only gets it typed again, so the first one is kept,
    # held back whole, its shell and stuck tail stripped
    code, out = req("/chat/completions", {"model": "typed9-a[防截断]", "messages": msgs, "stream": True})
    assert hits["typed9-a"] == 1 and '"content": "<rainchain>inside more"' in out, (hits, out)
    assert "default_api" not in out and "CALL" not in out and "finally" not in out, out
    assert out.count("壳已剥掉") == 1 and "重发" not in out and "没防住" not in out and out.rstrip().endswith("data: [DONE]"), out
    o = json.loads(req("/chat/completions", {"model": "typed9-b[防截断]", "messages": msgs})[1])
    assert hits["typed9-b"] == 1 and o["choices"][0]["message"]["content"] == "<rainchain>inside more", (hits, o)
    # [防截断] with not one word inside OAI_BRIDGE_WAIT: counts the seconds in the reasoning, then stops by itself
    W, W0 = "http://127.0.0.1:18768/v1", "http://127.0.0.1:18769/v1"
    ask = lambda m, base: req("/chat/completions", {"model": m, "messages": msgs[:2], "stream": True}, base=base)
    for m in ("drip[防截断]", "mute-long[防截断]"):
        t = time.time()
        code, out = ask(m, W)
        assert 3.5 < time.time() - t < 6 and code == 200 and "等满 4 秒" in out, (m, time.time() - t, out)
        assert out.count("已等（秒）：1") == 1 and '" 2"' in out and '" 3"' in out, out
        assert out.rstrip().endswith("data: [DONE]"), out
    ask("drip[防截断]", W)
    time.sleep(1)
    assert seen.get("drip_end", 99) < 6, seen.get("drip_end")
    code, out = ask("drip[防截断]", W0)
    assert code == 504 and "等满 4 秒" in out, (code, out)
    # once the reply has started it may take as long as it likes, and the count stops
    code, out = ask("slow-reply[防截断]", W)
    assert '"content": "first"' in out and '"content": " last"' in out and "等满" not in out, out
    assert '" 2"' in out and '" 3"' not in out and out.rstrip().endswith("data: [DONE]"), out
    # a model without the suffix neither counts nor gets cut
    code, out = ask("slow-body", W)
    assert "已等" not in out and '"content": "late"' in out, out
    spec = importlib.util.spec_from_file_location("bridge", br.args[1])
    bridge = importlib.util.module_from_spec(spec); spec.loader.exec_module(bridge)
    assert bridge.unwrap("just prose") is None and bridge.unwrap("reply to her: hi") is None
    assert bridge.unwrap('reply(text="hi there")') == "hi there"
    assert bridge.unwrap("call:default_api:reply{text:<ctrl46>abc<ctrl46>}") == "abc"
    assert bridge.unwrap("<CALL>default_api:reply{text:<rainchain>\n正文}</CALL>") == "<rainchain>\n正文"
    assert bridge.unwrap('default_api:reply{text:她说"好"}') == '她说"好"'
    assert bridge.unwrap("default_api:reply{text:没写完") == "没写完"
    assert bridge.looping(UNIT * 50) and bridge.looping("x" + UNIT * 50)
    assert not bridge.looping("啊" * 700) and not bridge.looping("不要" * 350) and not bridge.looping("哈哈哈，" * 50)
    assert not bridge.looping("".join(chr(0x4e00 + i * 7 % 3000) for i in range(700)))
    print("all ok")
finally:
    os.unlink(dump_path)
    br.terminate()
    quiet.terminate()
    short.terminate()
    for w in waits:
        w.terminate()
