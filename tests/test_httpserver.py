#!/usr/bin/env python3
"""The built-in HTTP server (replaces FastAPI). Run: .venv/bin/python tests/test_httpserver.py"""
import asyncio, json, os, socket, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbridge.httpserver import App, HTTPException, PlainTextResponse, serve
R = []
def check(n, ok, d=""): R.append(ok); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f" -> {d}"))
app, seen = App(), {}

@app.post("/echo")
async def echo(req):
    if req.headers.get("x-key") != "k":
        raise HTTPException(403)
    return {"got": await req.json(), "q": req.query_params}

@app.get("/text")
async def text(req):
    return PlainTextResponse("hi " + req.query_params.get("n", ""))

@app.post("/wait")
async def wait(req):  # like an approval: wait until answered or the client hangs up
    for _ in range(50):
        if await req.is_disconnected():
            seen["gone"] = True
            return {}
        await asyncio.sleep(0.1)
    return {"done": True}

def raw(data, read=True):
    s = socket.create_connection(("127.0.0.1", PORT)); s.sendall(data)
    out = b""
    while read:
        chunk = s.recv(65536)
        if not chunk: break
        out += chunk
    return s if not read else out

async def main():
    global PORT
    s = socket.socket(); s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]; s.close()
    task = asyncio.create_task(serve(app, "127.0.0.1", PORT)); await asyncio.sleep(0.2)
    run = lambda f, *a: asyncio.to_thread(f, *a)
    body = json.dumps({"a": 1}).encode()
    r = await run(raw, b"POST /echo?x=2 HTTP/1.1\r\nX-Key: k\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    check("POST json + headers + query", r.startswith(b"HTTP/1.1 200") and b'{"got": {"a": 1}, "q": {"x": "2"}}' in r, r)
    r = await run(raw, b"POST /echo HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}")
    check("HTTPException -> 403", r.startswith(b"HTTP/1.1 403"), r)
    r = await run(raw, b"GET /text?n=you HTTP/1.1\r\n\r\n")
    check("plain text reply", r.startswith(b"HTTP/1.1 200") and r.endswith(b"hi you"), r)
    check("unknown path -> 404", (await run(raw, b"GET /nope HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 404"))
    check("wrong method -> 405", (await run(raw, b"GET /echo HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 405"))
    check("garbage -> 400", (await run(raw, b"POST /echo HTTP/1.1\r\nContent-Length: x\r\n\r\n")).startswith(b"HTTP/1.1 400"))
    sock = await run(raw, b"POST /wait HTTP/1.1\r\nContent-Length: 0\r\n\r\n", False)
    await asyncio.sleep(0.5); sock.close(); await asyncio.sleep(0.6)
    check("client hanging up is noticed (is_disconnected)", seen.get("gone"))
    r = await run(raw, b"POST /wait HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
    check("a client that stays is not mistaken for gone", b'"done": true' in r, r)
    task.cancel()

asyncio.run(main())
print(f"\n{sum(R)}/{len(R)} passed"); sys.exit(0 if all(R) else 1)
