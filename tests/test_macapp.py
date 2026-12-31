#!/usr/bin/env python3
"""/mac: real bridge process, fake Telegram, a stand-in for the Mac app. What is typed for the
terminal never reaches the app, and the other way round. Run: .venv/bin/python tests/test_macapp.py"""
import base64, http.server, json, os, re, shutil, subprocess, sys, tempfile, threading, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys.platform != "darwin":
    import runpy  # elsewhere: only that it is not offered and does nothing
    runpy.run_path(os.path.join(ROOT, "tests", "test_win_macapp.py"), run_name="__main__")
HOME = tempfile.mkdtemp(prefix="ab-mac-", dir="/tmp")
os.environ["AGENTBRIDGE_HOME"] = HOME
sys.path.insert(0, ROOT)
os.environ.pop("TMUX", None)
import httpx
from agentbridge import policy
API, HOOK, ME, RUN = 18811, 18812, 111, HOME + "/run"
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}, "AB_TRANSPORT": "telegram", "TELEGRAM_BOT_TOKEN": "123:fake",
       "TELEGRAM_CHAT_ID": str(ME), "AB_TG_BASE": f"http://127.0.0.1:{API}", "AB_TG_POLL": "1", "AB_HOOK_PORT": str(HOOK),
       "AB_RUN_DIR": RUN, "AB_DB": HOME + "/t.db", "TMUX_TMPDIR": HOME, "AB_UPDATE_FIRST": "9999", "PYTHONPATH": ROOT}
UPDATES, CALLS, seq, LOCK, R = [], [], [100], threading.Lock(), []


def check(n, ok, d=""):
    R.append((n, bool(ok))); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {d!r}"[:600]), flush=True)


class Api(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        multi = self.headers.get("content-type", "").startswith("multipart/")
        body = {"multipart": raw.decode("latin-1")} if multi else json.loads(raw or b"{}")
        method, out = self.path.rsplit("/", 1)[1], True
        if method == "getUpdates":
            time.sleep(0.1)
            with LOCK:
                out = [u for u in UPDATES if u["update_id"] >= (body.get("offset") or 0)]
        elif method == "getMe":
            out = {"id": 1, "username": "b", "is_bot": True}
        else:
            with LOCK:
                seq[0] += 1; body["_id"] = seq[0]; CALLS.append((method, body)); out = {"message_id": seq[0]}
        data = json.dumps({"ok": True, "result": out}).encode()
        self.send_response(200); self.send_header("content-length", str(len(data))); self.end_headers(); self.wfile.write(data)


def push(**k):
    with LOCK:
        seq[0] += 1; UPDATES.append({"update_id": seq[0], **k})


def send(text, reply=None, chat=ME, **more):
    seq[0] += 1; mid = seq[0]
    m = {"message_id": mid, "date": int(time.time()), "chat": {"id": chat, "type": "private"}, "from": {"id": chat}, "text": text, **more}
    if reply:
        m["reply_to_message"] = {"message_id": reply}
    push(message=m); return mid


def tap(data): push(callback_query={"id": "c", "from": {"id": ME}, "data": data, "message": {"message_id": 1, "chat": {"id": ME}}})


def told(words, since=0, secs=6, method="sendMessage"):
    end = time.time() + secs
    while time.time() < end:
        with LOCK:
            for i, (m, b) in enumerate(CALLS[since:]):
                if m == method and words in (b.get("text") or b.get("multipart") or ""): return b
        time.sleep(0.05)


def post(path, body, token=None, timeout=30):
    r = httpx.post(f"http://127.0.0.1:{HOOK}{path}", json=body, headers={"X-AB-Hook": TOKEN if token is None else token}, timeout=timeout)
    return r.status_code, r.json()


class App(threading.Thread):
    """Asks for work like the Mac app: all the time, also while it is on something."""
    def __init__(self):
        super().__init__(daemon=True); self.on, self.running, self.jobs, self.stops = True, None, [], []
    def run(self):
        while self.on:
            try: _, m = post("/mac/next", {"running": self.running} if self.running else {})
            except httpx.HTTPError: time.sleep(0.2); continue
            if m.get("job"): self.jobs.append(m["job"]); self.running = m["job"]["id"]
            if m.get("stop"): self.stops.append(m["stop"]); time.sleep(0.2)
    def job(self, n, secs=6):
        end = time.time() + secs
        while time.time() < end and len(self.jobs) < n: time.sleep(0.05)
        return self.jobs[n - 1] if len(self.jobs) >= n else None
    def finish(self, text, picture=None):
        i, self.running = self.running, None
        return post("/mac/done", {"id": i, "text": text, **({"picture": picture} if picture else {})})[1]


threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", API), Api).serve_forever, daemon=True).start()
os.makedirs(RUN, exist_ok=True)
LOG = open(HOME + "/log", "w")
bridge = subprocess.Popen([sys.executable, "-m", "agentbridge", "bridge"], env=ENV, cwd=ROOT, stdout=LOG, stderr=LOG)
tmux = lambda *a: subprocess.run(["tmux", *a], env=ENV, capture_output=True, text=True)
try:
    for _ in range(100):
        if os.path.exists(RUN + "/hook_token"): break
        time.sleep(0.1)
    TOKEN = open(RUN + "/hook_token").read().strip(); time.sleep(1)
    tmux("new-session", "-d", "-s", "ab-term", "cat > " + HOME + "/typed")
    typed = lambda: open(HOME + "/typed").read() if os.path.exists(HOME + "/typed") else ""

    n = len(CALLS); send("/mac open Brave")
    check("app not there: says how to turn it on, nothing waits", told("isn't connected", n))
    check("a stranger's token gets no work", post("/mac/next", {}, token="wrong")[0] == 403 and post("/mac/done", {}, token="wrong")[0] == 403)
    app = App(); app.start(); time.sleep(0.5)
    n = len(CALLS); send("/mac open Brave")
    check("no PIN set on the Mac: refused", told("No PIN is set", n) and not app.jobs)
    policy.set_pin(RUN, "4711")
    n = len(CALLS); send("/mac open Brave"); told("Send your PIN", n)
    check("asks for the PIN before anything", told("Send your PIN", n) and not app.jobs)
    n = len(CALLS); send("0000")
    check("wrong PIN: nothing starts, and it is deleted", told("Wrong PIN", n) and told("", n, method="deleteMessage") and not app.jobs)
    n = len(CALLS); send("/mac open Brave and check my Telegram"); told("Send your PIN", n); send("4711")
    j = app.job(1)
    check("right PIN: the app gets exactly those words", j and j["text"] == "open Brave and check my Telegram", j)
    check("the phone is told it began, with a Stop button", "mac:stop" in json.dumps((told("On it", n) or {})))
    n = len(CALLS); send("/mac second thing")
    check("one at a time", told("Still busy", n) and len(app.jobs) == 1)

    n, res = len(CALLS), {}
    ask = {"session": "mac", "event": "PermissionRequest", "payload": {"tool_name": "MacApp", "tool_input": {"app": "Telegram", "do": "Click “Send”", "it typed": "I'll be late", "you said": "tell Rahul"}}}
    t = threading.Thread(target=lambda: res.update(post("/hook", ask)[1])); t.start()
    card = told("Click “Send”?", n)
    check("its question is readable on the phone", card and "Typed: I'll be late" in card["text"] and "[mac]" not in card["text"], card)
    tap(re.search(r'y:[0-9a-f]{4}', json.dumps(card))[0]); t.join(8)
    check("Allow reaches the app", res == {"decision": "allow"}, res)

    jpg = base64.b64encode(b"\xff\xd8\xff" + b"x" * 500).decode()
    n = len(CALLS); ok = app.finish("Telegram is open in Brave.", jpg)
    m = told("Telegram is open in Brave.", n)
    check("the answer arrives, marked mac", ok == {"ok": True} and m and "mac" in m["text"], m)
    check("and the picture", told("screen.jpg", n, method="sendPhoto")); time.sleep(0.3)
    check("the picture is not kept on the Mac", os.listdir(RUN + "/mac") == [])

    n = len(CALLS); send("and now scroll down", reply=m["_id"])
    j = app.job(2); check("a reply to a [mac] message goes there, without a new PIN", j and j["text"] == "and now scroll down", j)
    n = len(CALLS); tap("mac:stop"); time.sleep(1.2)
    check("Stop reaches the app", j["id"] in app.stops, app.stops)
    app.finish("Stopped.")

    n = len(CALLS); send("run the tests"); time.sleep(2)
    check("plain words never go to the app", len(app.jobs) == 2)
    check("they go the usual way, to the terminal", "run the tests" in typed() or told("term", n), (typed(), CALLS[n:]))
    n = len(CALLS); send("hi", chat=999); send("/mac open Brave", chat=999); time.sleep(1)
    check("someone else's chat: ignored", len(app.jobs) == 2 and len(CALLS) == n, CALLS[n:])
    tmux("new-session", "-d", "-s", "ab-mac", "cat"); n = len(CALLS); send("which one", reply=m["_id"])
    check("a session that is also called mac: it asks, and guesses nothing", told("also have a session called mac", n) and len(app.jobs) == 2)
    tmux("kill-session", "-t", "ab-mac")

    n = len(CALLS); send("/mac lock"); told("Locked", n); n = len(CALLS); send("/mac open Notes")
    check("/mac lock: the PIN is needed again", told("Send your PIN", n) and len(app.jobs) == 2)
    send("4711"); app.job(3); app.running = None; n = len(CALLS)
    check("the app started again in the middle: the phone is told", told("restarted in the middle", n, secs=25))
    check("an answer that nobody waits for is not taken", post("/mac/done", {"id": "x", "text": "hello"})[1] == {"ok": False})
finally:
    bridge.terminate(); tmux("kill-server"); bridge.wait(5)
    err = [l for l in open(HOME + "/log") if "Traceback" in l or "Error" in l]
    check("no errors in the bridge's log", not err, err or open(HOME + "/log").read()[-300:])
    shutil.rmtree(HOME, ignore_errors=True)
bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
