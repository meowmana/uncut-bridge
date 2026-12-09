"""Shape of an OAI_BRIDGE_DUMP file without its text: per line, what kind of part and how long."""
import json, sys

for l in open(sys.argv[1], encoding="utf-8"):
    l = l.strip()
    if l[:1] == "#":
        print(l)
        continue
    if l[:5] != "data:":
        continue
    g = json.loads(l[5:])
    c = (g.get("candidates") or [{}])[0]
    o = []
    for p in (c.get("content") or {}).get("parts") or []:
        if "functionCall" in p:
            f = p["functionCall"]
            o.append(f"调用{f.get('name', '')}{len(json.dumps(f.get('args'), ensure_ascii=False))}字")
        else:
            o.append(("思考" if p.get("thought") else "正文") + f"{len(p.get('text', ''))}字")
    print(" ".join(o), c.get("finishReason", ""), (g.get("promptFeedback") or {}).get("blockReason", ""),
          (g.get("error") or {}).get("message", ""))
