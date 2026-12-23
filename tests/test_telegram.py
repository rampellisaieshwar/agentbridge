#!/usr/bin/env python3
"""Telegram transport test: real bridge process, fake Telegram Bot API, no Claude needed.
Run: .venv/bin/python tests/test_telegram.py"""
import http.server, json, os, re, shutil, signal, subprocess, sys, threading, time
import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", __import__("tempfile").mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
os.environ.pop("TMUX", None)  # run from inside tmux: without this, tmux would use that (the real) server
T = ROOT + "/.ab-test/tg"; RUN = T + "/run"
HOOK, API = 18798, 18799
TOKEN, ME, STRANGER = "123:fake-token-value", 111, 222
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")},
       "AB_TRANSPORT": "telegram", "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "",
       "AB_TG_BASE": f"http://127.0.0.1:{API}", "AB_TG_POLL": "1", "AB_TG_ERROR_WAIT": "1", "AB_TG_AUTH_WAIT": "2", "AB_HOOK_PORT": str(HOOK),
       "AB_WORK_TICK": "0.5", "AB_WORK_GRACE": "4",  # working indicator: fast for the test
       "AB_TG_TOPICS_DEFAULT": "0", "AB_TG_NEWCHAT_QUIET": "1",  # threads are on by default; the tests turn them on where they mean to
       "AB_CLOSE_WAIT": "3",  # a closed terminal: how long the bridge waits for the session to end
       # updates: the fake API also plays PyPI; "updating" runs a script; the new version is a script too
       "AB_PYPI_URL": "http://127.0.0.1:18799/pypi/agentbridge-tg/json", "AB_UPDATE_FIRST": "1",
       "AB_UPDATE_EVERY": "2", "AB_INSTALL_METHOD": "pipx",
       "AB_RELEASE_NOTES_URL": "http://127.0.0.1:18799/notes/v{version}",
       "AB_UPDATE_CMD": json.dumps(["sh", "-c", f"test -f {ROOT}/.ab-test/tg/update-fails && "
                                    "{ echo 'pip: could not reach the index' >&2; exit 3; }; "
                                    f"echo updated > {ROOT}/.ab-test/tg/updated.txt"]),
       "AB_VERSION_BIN": ROOT + "/.ab-test/tg/bin/new-version",
       "AB_TEST_SERVICE_FLAG": ROOT + "/.ab-test/tg/is-service",
       "AB_RUN_DIR": RUN, "AB_DB": T + "/tg.db", "AB_APPROVAL_TTL": "30",
       "AB_CLAUDE_BIN": T + "/bin/fakeclaude",  # /new starts this: asks to trust, then looks idle
       "CLAUDE_CONFIG_DIR": T + "/claude-home",  # past conversations for /new ↩ Resume
       "TMUX_TMPDIR": T}  # private tmux server: real sessions cannot leak into the test
PY = ROOT + "/.venv/bin/python"

LOCK = threading.Lock()
UPDATES, CALLS, FAIL_NEXT, RESULTS = [], [], [], []
FAIL_DELETE = []  # status codes for the next deleteMessage calls
EDITED = {}
DEAD_TOPICS = set()  # topics the fake Telegram says no longer exist
DOWN, BADAUTH = [False], [False]
PYPI = [__import__("agentbridge").__version__]  # what the fake PyPI says is the newest version
FILES = {}
seq = [100]


class Api(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        if self.headers.get("content-type", "").startswith("multipart/"):
            body = {"multipart": raw.decode("utf-8", "replace")}
        else:
            body = json.loads(raw or b"{}")
        token, method = re.match(r"/bot([^/]+)/(\w+)", self.path).groups()
        if token != TOKEN:
            return self.reply(401, {"ok": False, "error_code": 401})
        if DOWN[0]:  # Telegram unreachable / failing
            return self.reply(502, {"ok": False, "error_code": 502, "description": "Bad Gateway"})
        if BADAUTH[0]:  # token revoked
            return self.reply(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        if method == "getUpdates":
            t0 = time.time()
            while time.time() - t0 < 1:
                with LOCK:
                    ready = [u for u in UPDATES if u["update_id"] >= body.get("offset", 0)]
                if ready:
                    return self.reply(200, {"ok": True, "result": ready})
                time.sleep(0.05)
            return self.reply(200, {"ok": True, "result": []})
        if method == "getFile":
            return self.reply(200, {"ok": True, "result": {"file_path": f"photos/{body.get('file_id')}.jpg"}})
        if method == "sendMessage" and body.get("parse_mode") and "FORCE400" in body.get("text", ""):
            return self.reply(400, {"ok": False, "error_code": 400, "description": "can't parse entities"})
        if method == "sendPhoto" and 'filename="odd-shape.png"' in body["multipart"]:
            return self.reply(400, {"ok": False, "error_code": 400, "description": "Bad Request: PHOTO_INVALID_DIMENSIONS"})
        if method == "sendMessage" and FAIL_NEXT:
            code = FAIL_NEXT.pop(0)
            return self.reply(code, {"ok": False, "error_code": code, "parameters": {"retry_after": 1}})
        if method == "deleteMessage" and FAIL_DELETE:
            code = FAIL_DELETE.pop(0)
            return self.reply(code, {"ok": False, "error_code": code, "description": "Bad Request: not now"})
        with LOCK:
            if method == "editMessageText" and EDITED.get(body.get("message_id")) == body.get("text"):
                return self.reply(400, {"ok": False, "error_code": 400,
                                        "description": "Bad Request: message is not modified"})
            CALLS.append((method, body))
            if method == "createForumTopic":
                seq[0] += 1
                return self.reply(200, {"ok": True, "result": {"message_thread_id": 9000 + len(CALLS), "name": body["name"]}})
            if body.get("message_thread_id") in DEAD_TOPICS:
                CALLS.pop()
                return self.reply(400, {"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"})
            if method == "editMessageText":
                EDITED[body.get("message_id")] = body.get("text")
        self.reply(200, {"ok": True, "result": {"message_id": len(CALLS)}})

    def do_GET(self):  # file downloads: /file/bot<token>/<file_path>; and PyPI's JSON for update checks
        if self.path.startswith("/pypi/"):
            return self.reply(200, {"info": {"version": PYPI[0]}})
        if self.path.startswith("/notes/"):  # GitHub release notes, for "what's new"
            return self.reply(200, {"body": "Intro line.\n- **Faster start.** Sessions open sooner.\n"
                                            "- **Doctor.** agb doctor checks the setup.\n- third\n- fourth"})
        m = re.match(r"/file/bot([^/]+)/(.+)", self.path)
        if not m or m[1] != TOKEN:
            return self.reply(404, {"ok": False})
        data = FILES.get(m[2], b"")
        self.send_response(200); self.end_headers(); self.wfile.write(data)

    def reply(self, code, data):
        self.send_response(code); self.end_headers(); self.wfile.write(json.dumps(data).encode())

    def log_message(self, *a): pass


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)


def push(update):
    seq[0] += 1
    with LOCK:
        UPDATES.append({"update_id": seq[0], **update})


def msg(text=None, chat=ME, kind="private", age=0, **extra):
    m = {"message_id": seq[0], "date": int(time.time() - age), "chat": {"id": chat, "type": kind},
         "from": {"id": chat}, **extra}
    if text is not None:
        m["text"] = text
    push({"message": m})


def tap(data, who=ME, message_id=1, text="approval"):
    push({"callback_query": {"id": f"cb{seq[0]}", "from": {"id": who}, "data": data,
                             "message": {"message_id": message_id, "text": text, "chat": {"id": who}}}})


def sent(method="sendMessage"):
    with LOCK:
        return [b for m, b in CALLS if m == method]


def expect(pattern, method="sendMessage", start=0, secs=8):
    t0 = time.time()
    while time.time() - t0 < secs:
        for b in sent(method)[start:]:
            if re.search(pattern, json.dumps(b, ensure_ascii=False), re.S):
                return b
        time.sleep(0.1)
    return None


def say_and_expect(text, pattern, **kw):
    n = len(sent()); msg(text, **kw); return expect(pattern, start=n)


def bridge():
    p = subprocess.Popen([PY, "-m", "agentbridge.bridge"], env=ENV, cwd=ROOT,
                         stdout=open(T + "/bridge.log", "a"), stderr=subprocess.STDOUT)
    for _ in range(50):
        try:
            httpx.post(f"http://127.0.0.1:{HOOK}/hook", json={}, timeout=1); return p
        except httpx.HTTPError:
            time.sleep(0.2)
    raise SystemExit("bridge did not start")


def permission(result, cmd, session="x"):
    token = open(RUN + "/hook_token").read().strip()
    r = httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": token}, timeout=60, json={
        "session": session, "event": "PermissionRequest",
        "payload": {"tool_name": "Bash", "tool_input": {"command": cmd}}})
    result.append(r.json())


shutil.rmtree(T, ignore_errors=True); os.makedirs(T)
threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", API), Api).serve_forever,
                 daemon=True).start()
P = bridge()

print("--- pairing")
check("pair code written for the Mac", expect("help", "setMyCommands") is not None and os.path.exists(RUN + "/pair_code"))
first = open(RUN + "/pair_code").read().strip()
P.terminate(); P.wait(); P = bridge()  # setup restarts the bridge right after showing the code
check("restart while unpaired keeps the code already shown", open(RUN + "/pair_code").read().strip() == first,
      open(RUN + "/pair_code").read())
check("/start when unpaired gives a hint", say_and_expect("/start", "not paired"))
n = len(sent()); msg("/pair 000000", kind="group"); time.sleep(1.5)
check("group chat cannot pair", len(sent()) == n, sent()[n:])
check("wrong code refused", say_and_expect("/pair 000001", "Wrong code"))
code = open(RUN + "/pair_code").read().strip()
check("right code pairs", say_and_expect(f"/pair {code}", "Paired"))
check("pair code file removed", not os.path.exists(RUN + "/pair_code"))
check("paired reply goes to my chat", (expect("Paired") or {}).get("chat_id") in (ME, str(ME)))

print("--- commands")
n = len(sent()); msg("/help", chat=STRANGER); time.sleep(1.5)
check("other chat ignored after pairing", len(sent()) == n, sent()[n:])
m = say_and_expect("/help", "/list")
check("/help is short, with an All commands button", m and len(m["text"]) < 500 and "/unlock" not in m["text"]
      and "help:all" in json.dumps(m.get("reply_markup")), m)
n = len(sent()); tap("help:all")
check("All commands shows the full list", expect("/unlock", start=n))
check("/help all too", say_and_expect("/help all", "/watching"))
cmds = sent("setMyCommands")[-1]["commands"]
check("command menu has the everyday commands, topics included",
      [c["command"] for c in cmds] == ["list", "new", "resume", "stop", "log", "topics", "help"], cmds)
check("/list@BotName handled", say_and_expect("/list@MyBot", "No sessions"))
check("stale message refused", say_and_expect("/help", "Ignored 1 message older than 5", age=900))
n = len(sent())
for _ in range(4):
    msg("/help", age=900)
time.sleep(2.5)
stale = [b["text"] for b in sent()[n:]]
check("backlog of stale messages: one summary, not one each",
      len(stale) == 1 and "Ignored 4 messages" in stale[0], stale)
check("unsupported message type refused", say_and_expect(None, "not supported yet", sticker={"file_id": "s"}))
check("text with no session", say_and_expect("hello", "No active session"))

print("--- approvals by button")
res = []; th = threading.Thread(target=permission, args=(res, "touch a")); th.start()
m = expect(r"y:([0-9a-f]{4})")
a = re.search(r"y:([0-9a-f]{4})", json.dumps(m or {}))
check("approval has Allow/Deny buttons", a and "touch a" in m["text"], m)
check("approval card: the command in monospace, green Allow, red Deny, no typing hint",
      m and "<pre>touch a</pre>" in m["text"] and "Reply:" not in m["text"]
      and [b.get("style") for b in m["reply_markup"]["inline_keyboard"][0]] == ["success", "danger"], m)
if a:
    k = len(sent("answerCallbackQuery")); tap("y:" + a[1], who=STRANGER); time.sleep(1.5)
    check("stranger's tap refused", expect("Not allowed", "answerCallbackQuery", k) and th.is_alive())
    tap("y:" + a[1]); th.join(10)
    check("Allow tap allows", res == [{"decision": "allow"}], res)
    e = expect(r"touch a.*Allowed", "editMessageText")
    check("the card itself says Allowed, buttons removed", e and "reply_markup" not in e, e)
    k = len(sent("answerCallbackQuery")); tap("y:" + a[1])
    check("second tap refused", expect("already allowed", "answerCallbackQuery", k))
res = []; n = len(sent()); th = threading.Thread(target=permission, args=(res, "touch b")); th.start()
m = expect(r"n:([0-9a-f]{4})", start=n); a = re.search(r"n:([0-9a-f]{4})", json.dumps(m or {}))
if a:
    tap("n:" + a[1]); th.join(10)
check("Deny tap denies", res == [{"decision": "deny"}], res)
res = []; n = len(sent()); th = threading.Thread(target=permission, args=(res, "touch c")); th.start()
m = expect(r"y:([0-9a-f]{4})", start=n); a = re.search(r"y:([0-9a-f]{4})", json.dumps(m or {}))
if a:
    msg("y " + a[1]); th.join(10)
check("typed 'y id' still works", res == [{"decision": "allow"}], res)

print("--- Claude's questions")
def ask_hook(result, questions, session="x"):
    token = open(RUN + "/hook_token").read().strip()
    r = httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": token}, timeout=60, json={
        "session": session, "event": "PermissionRequest",
        "payload": {"tool_name": "AskUserQuestion", "tool_input": {"questions": questions}}})
    result.append(r.json())
def quiz_id(m): return re.search(r"q:([0-9a-f]{4}):", json.dumps(m or {}))[1]
COLOR = {"question": "Which color?", "header": "Color", "multiSelect": False,
         "options": [{"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cool"}]}
FRUIT = {"question": "Which fruits?", "header": "Fruit", "multiSelect": True,
         "options": [{"label": "Apple"}, {"label": "Mango"}, {"label": "Kiwi"}]}

res = []; n = len(sent()); th = threading.Thread(target=ask_hook, args=(res, [COLOR])); th.start()
m = expect("Which color", start=n)
check("question arrives with one button per option + type my own",
      m and "Red" in json.dumps(m["reply_markup"]) and "Type my own" in json.dumps(m["reply_markup"])
      and "Question" in m["text"] and "warm" in m["text"], m)
qid = quiz_id(m); tap(f"q:{qid}:0:1", text=m["text"]); th.join(10)
check("tap an option -> Claude gets that answer",
      res and res[0].get("decision") == "allow" and res[0]["updated_input"]["answers"] == {"Which color?": "Blue"}
      and res[0]["updated_input"]["questions"] == [COLOR], res)
check("question message edited, buttons gone", expect(r"→ Blue", "editMessageText"))
k = len(sent("answerCallbackQuery")); tap(f"q:{qid}:0:0")
check("tapping an answered question refused", expect("no longer waiting", "answerCallbackQuery", k))

res = []; n = len(sent()); th = threading.Thread(target=ask_hook, args=(res, [COLOR, FRUIT])); th.start()
m = expect("Which color", start=n); qid = quiz_id(m)
check("two questions numbered 1/2", m and "Question 1/2" in m["text"], m)
tap(f"q:{qid}:0:t"); check("type my own asks for text", expect("Type your answer to: Which color", start=n))
msg("Purple, actually")
m2 = expect("Which fruits", start=n)
check("typed answer accepted, question 2/2 follows", m2 and "Question 2/2" in m2["text"]
      and "one or more" in m2["text"] and "Submit" in json.dumps(m2["reply_markup"]), m2)
k = len(sent("answerCallbackQuery")); tap(f"q:{qid}:1:s")
check("submit with nothing picked refused", expect("at least one", "answerCallbackQuery", k) and th.is_alive())
k = len(sent("editMessageReplyMarkup")); tap(f"q:{qid}:1:0"); tap(f"q:{qid}:1:2"); time.sleep(1.5)
kb = sent("editMessageReplyMarkup")[k:]
check("multi-select ticks shown", kb and "☑ Kiwi" in json.dumps(kb[-1], ensure_ascii=False)
      and "☑ Apple" in json.dumps(kb[-1], ensure_ascii=False), kb[-1:] if kb else kb)
tap(f"q:{qid}:1:s"); th.join(10)
check("all answers reach Claude together",
      res and res[0].get("updated_input", {}).get("answers") == {"Which color?": "Purple, actually",
                                                                 "Which fruits?": "Apple, Kiwi"}, res)

res = []; n = len(sent()); th = threading.Thread(target=ask_hook, args=(res, [COLOR])); th.start()
m = expect("Which color", start=n); qid = quiz_id(m)
check("typed 'y id' does not answer a question", say_and_expect(f"y {qid}", "answer it with its buttons") and th.is_alive())
token = open(RUN + "/hook_token").read().strip()
httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": token}, timeout=10, json={
    "session": "x", "event": "PostToolUse", "payload": {"tool_name": "AskUserQuestion",
    "tool_input": {"questions": [COLOR], "answers": {"Which color?": "Red"}}}})
th.join(10)
e = expect(r"Which color.*Answered on the (Mac|PC|computer)", "editMessageText")
check("answered at the Mac first -> the question itself says so, no decision from phone",
      res == [{"decision": None}] and e and "reply_markup" not in e, (res, e))
check("... and no second message about it", not any("answered at the" in b["text"] for b in sent()[n:]), sent()[n:])

print("--- delivery failures")
FAIL_NEXT.append(429)
check("429 retried after retry_after", say_and_expect("/help", "/list"))
FAIL_NEXT.append(400); n = len(sent()); msg("/help"); time.sleep(1.5)
check("400 dropped, queue not blocked", say_and_expect("/list", "No sessions"))

print("--- long replies")
def stop(text):
    token = open(RUN + "/hook_token").read().strip()
    httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": token}, timeout=10,
               json={"session": "x", "event": "Stop", "payload": {"last_assistant_message": text}})
n = len(sent()); stop("**Fixed** the bug in `app.py`.")
m = expect(r"Fixed", start=n)
check("short reply: one message, formatted, under a ✅ header", m and m.get("parse_mode") == "HTML"
      and "<b>Fixed</b>" in m["text"] and m["text"].startswith("<b>✅ x</b>") and "reply_markup" not in m, m)
mid_length = "First paragraph, the short answer. " * 8 + "\n\n" + "And then the details. " * 60
n = len(sent()); stop(mid_length)
m = expect("First paragraph", start=n)
check("a longish reply: the tail is behind Show more", m and "<blockquote expandable>" in m["text"], m)
long = "START-MARK\n\n" + "\n\n".join(f"Point {i}: " + "detail " * 100 for i in range(1, 13)) + "\n\nEND-MARK"
n = len(sent()); stop(long); time.sleep(3)
got = [b for b in sent()[n:] if "✅ x" in b["text"]]
check("long reply: ONE message with page buttons", len(got) == 1 and "START-MARK" in got[0]["text"]
      and "1 / " in json.dumps(got[0].get("reply_markup")), [b["text"][:60] for b in got])
pm = re.search(r"pg:([0-9a-f]{8}):1", json.dumps(got[0] if got else {}))
total = int(re.search(r"1 / (\d+)", json.dumps(got[0]))[1]) if pm else 0
k = len(sent("editMessageText")); tap(f"pg:{pm[1]}:{total - 1}", message_id=4242)
e = expect("END-MARK", "editMessageText", k)
check("▶ turns the same message to the last page: nothing cut", e and e["message_id"] == 4242
      and e["text"].startswith("<b>✅ x</b>") and f"{total} / {total}" in json.dumps(e["reply_markup"]), e)
check("every page fits Telegram", e and len(e["text"]) <= 4096 and len(got[0]["text"]) <= 4096)
k = len(sent("answerCallbackQuery")); tap("pg:00000000:1")
check("a page of a forgotten reply says so", expect("too old", "answerCallbackQuery", k))
k = len(sent("sendDocument")); stop("\n\n".join("para " * 200 for _ in range(60))); time.sleep(3)
check("huge reply sent as a file too", len(sent("sendDocument")) > k and "x-reply-" in sent("sendDocument")[-1]["multipart"])
n = len(sent()); stop("FORCE400 **x**")
m = expect("FORCE400", start=n)
check("formatting refused -> plain text resend", m and "parse_mode" not in m, m)
n = len(sent()); stop("Open in /Users/someone/Downloads/Cap/AgentBridge/bridge.py now")
check("long path not redacted", expect(r"Downloads/Cap/AgentBridge/bridge\.py", start=n))

print("--- reply routing")
subprocess.run(["tmux", "kill-session", "-t", "=ab-tgfake"], capture_output=True, env=ENV)
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-tgfake", "sleep", "600"], env=ENV)
time.sleep(0.5)
check("reply routes to the named session",
      say_and_expect("hello", r"▸ tgfake</b>  Claude is not running", reply_to_message={"text": "[tgfake] Done:\nok"}))
check("reply to a gone session refused",
      say_and_expect("hello", r"▸ nosuch</b>  Session is gone", reply_to_message={"text": "[nosuch] Done:\nok"}))
check("reply sets the active session", say_and_expect("/status", r"▸ tgfake</b>  shell"))
m = say_and_expect("/status", r"▸ tgfake</b>  shell"); say_and_expect("/use nosuch", "No session")
mid = len([c for c in CALLS if c[0] == "sendMessage"]) and next(i + 1 for i, c in enumerate(CALLS) if c[1] is m)
check("reply routed by message id, whatever its text says",
      say_and_expect("hello", r"▸ tgfake</b>  Claude is not running",
                     reply_to_message={"message_id": mid, "text": "anything at all"}))

print("--- nicer messages")
m = say_and_expect("/use tgfake", "Active session")
check("status events are silent italic notes", m and m.get("disable_notification") and m["text"].startswith("<i>"), m)
b = expect("Sessions", secs=15)
check("board posted silently and pinned", b and b.get("disable_notification") and expect("message_id", "pinChatMessage", secs=5), b)
check("board lists the session", expect(r"▸ <b>tgfake</b> · shell", secs=15) or
      expect(r"▸ <b>tgfake</b> · shell", "editMessageText", secs=15))
n_pins = len(sent("pinChatMessage")); subprocess.run(["tmux", "new-session", "-d", "-s", "ab-bd", "sleep", "600"], env=ENV)
check("board edited in place when sessions change", expect(r"<b>bd</b>", "editMessageText", secs=15))
time.sleep(12)
check("unchanged board: no new pin", len(sent("pinChatMessage")) == n_pins)
subprocess.run(["tmux", "kill-session", "-t", "=ab-bd"], env=ENV, capture_output=True)

print("--- private sessions")
def private(on):
    subprocess.run(["tmux", "set-option", "-t", "=ab-tgfake:", "@ab_private", "1" if on else "0"], env=ENV)
def hook_as(session, event, payload):
    token = open(RUN + "/hook_token").read().strip()
    return httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": token}, timeout=10,
                      json={"session": session, "event": event, "payload": payload}).json()
res = []; n = len(sent())
th = threading.Thread(target=permission, args=(res, "touch p", "tgfake")); th.start()
expect("touch p", start=n); private(True); th.join(10)
check("pending approval closed when session made private, said on the card",
      res == [{"decision": None}] and expect(r"touch p.*made private", "editMessageText"), res)
n = len(sent())
check("private session hidden from /list", say_and_expect("/list", "No sessions"))
check("reply into a private session refused",
      say_and_expect("hello", r"▸ tgfake</b>  Session is gone", reply_to_message={"text": "[tgfake] Done:\nok"}))
check("/use of a private session refused", say_and_expect("/use tgfake", "No session tgfake"))
check("/status does not reach a private active session", say_and_expect("/status", "No active session"))
n = len(sent())
hook_as("tgfake", "Stop", {"last_assistant_message": "SECRET-PRIVATE-REPLY"})
t0 = time.time(); r = hook_as("tgfake", "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "ls"}})
check("private approval: no decision, answered instantly at the terminal", r == {} and time.time() - t0 < 2, r)
time.sleep(1.5)
check("private session sends nothing to the phone", not any("SECRET-PRIVATE" in json.dumps(b) or "Allow" in
      json.dumps(b) for b in sent()[n:]), sent()[n:])
private(False)
check("shared again: back in /list", say_and_expect("/list", "tgfake"))
subprocess.run(["tmux", "kill-session", "-t", "=ab-tgfake"], capture_output=True, env=ENV)

print("--- watch mode")
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-wm", "sleep", "600"], env=ENV)
os.makedirs(RUN + "/turns", exist_ok=True)
def turn(origin): open(RUN + "/turns/wm", "w").write(origin)
def stop_wm(text):
    token = open(RUN + "/hook_token").read().strip()
    httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": token}, timeout=10,
               json={"session": "wm", "event": "Stop", "payload": {"last_assistant_message": text}})
def arrives(marker, secs=2.5):
    t0 = time.time()
    while time.time() - t0 < secs:
        if any(marker in b.get("text", "") for b in sent()): return True
        time.sleep(0.2)
    return False
turn("local")
stop_wm("QUIET-1"); check("quiet by default: a Mac-started reply is not sent", not arrives("QUIET-1"))
check("/list has one button per session", say_and_expect("/list", "l:open:wm"))
k = len(sent("editMessageText")); tap("l:open:wm", message_id=777)
e = expect("l:watch:wm", "editMessageText", k)
check("tapping it turns the same message into that session's controls", e and e["message_id"] == 777
      and all(x in json.dumps(e) for x in ("l:use:wm", "l:log:wm", "l:end:wm", "l:all:-")), e)
k = len(sent("editMessageText")); tap("l:use:wm", message_id=777)
check("Use makes it the active session, in place", expect("Your messages go here", "editMessageText", k)
      and say_and_expect("/status", r"▸ wm</b>"))
k = len(sent("editMessageText")); tap("l:watch:wm", message_id=777)
check("Watch from the panel", expect("Unwatch", "editMessageText", k))
tap("l:watch:wm", message_id=777); time.sleep(1.5)
n = len(sent()); tap("l:log:wm", message_id=777)
m = expect("last 30 lines", start=n)
check("Log from the panel, as a message of that session", m and m["text"].startswith("<b>▸ wm</b>"), m)
n = len(sent()); tap("l:end:wm", message_id=777)
check("End from the panel still asks first", expect(r"z:[0-9a-f]{4}:e", start=n))
k = len(sent("editMessageText")); tap("l:all:-", message_id=777)
check("◀ goes back to all sessions", expect("l:open:wm", "editMessageText", k))
k = len(sent("answerCallbackQuery")); tap("l:open:nosuch", message_id=777)
check("a session that is gone says so", expect("nosuch is gone", "answerCallbackQuery", k))
check("/list leaves watch mode quiet", say_and_expect("/watching", "Watching nothing"))
check("/watch wm", say_and_expect("/watch wm", "Watching wm"))
stop_wm("LOUD-1"); check("watched session: reply sent", arrives("LOUD-1", 5))
m = say_and_expect("/list", "l:open:wm")
check("/list marks watched", m and re.search(r"wm · .*👁", m["text"]), m)
check("/unwatch wm", say_and_expect("/unwatch wm", "Stopped watching wm"))
stop_wm("QUIET-2"); check("unwatched again: not sent", not arrives("QUIET-2"))
turn("remote")
stop_wm("PHONE-1"); check("reply to a phone-started turn always sent", arrives("PHONE-1", 5))
turn("local")
res = []; n = len(sent()); th = threading.Thread(target=permission, args=(res, "touch wm", "wm")); th.start()
m = expect("touch wm", start=n)
check("approvals always sent, even unwatched", m and "Allow" in m["text"])
if m: tap("n:" + re.search(r"n:([0-9a-f]{4})", json.dumps(m))[1]); th.join(10)
check("/watch all", say_and_expect("/watch all", "Watching all"))
stop_wm("ALL-1"); check("watch all: every reply sent", arrives("ALL-1", 5))
check("/unwatch one while watching all keeps the others", say_and_expect("/unwatch wm", "Stopped watching wm")
      and "watch_all" and say_and_expect("/watching", "Watching nothing|Watching: "))
check("/unwatch all", say_and_expect("/unwatch all", "Quiet"))
stop_wm("QUIET-3"); check("after /unwatch all: quiet", not arrives("QUIET-3"))
k = len(sent("answerCallbackQuery")); tap("w:wm")
check("Watch button works", expect("Watching wm", start=len(sent()) - 3, secs=5))
say_and_expect("/unwatch all", "Quiet")
check("/watch of an unknown session refused", say_and_expect("/watch nosuch", "No session nosuch"))

print("--- files the agent made")
from agentbridge import config as abconfig
WORK = os.path.realpath(__import__("tempfile").mkdtemp(prefix="ab-made-"))  # the session's project, outside the repo
def made(rel, data=b"data", age=0):
    path = os.path.join(WORK, rel); os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").write(data)
    if age: os.utime(path, (time.time() - age, time.time() - age))
    return path
def uploads(start_photo=0, start_doc=0):
    return [m for m in sent("sendPhoto")[start_photo:] + sent("sendDocument")[start_doc:]]
def upload_of(name, method, start=0, secs=8):
    return expect(r'filename=\\"' + re.escape(name) + r'\\"', method, start, secs)
def wm_turn(reply, tools=(), origin="remote"):
    """One turn of session wm: the prompt, its tool calls, then the reply."""
    turn(origin); hook_as("wm", "UserPromptSubmit", {"cwd": WORK}); time.sleep(0.3)
    for tool, tool_input in tools:
        hook_as("wm", "PostToolUse", {"cwd": WORK, "tool_name": tool, "tool_input": tool_input})
def wm_stop(reply):
    hook_as("wm", "Stop", {"cwd": WORK, "last_assistant_message": reply})
made("old-logo.png", age=300)
n, ph, dc = len(sent()), len(sent("sendPhoto")), len(sent("sendDocument"))
wm_turn("", [("Write", {"file_path": WORK + "/app.py", "content": "x"}), ("Write", {"file_path": "notes.txt", "content": "x"}),
             ("Bash", {"command": "python plot.py"})])
made("app.py", b"print('hi')\n"); made("notes.txt", b"the password: hunter2-very-secret\nline two\n")
made("plots/chart.png", b"PNGDATA-CHART"); made("report.pdf", b"%PDF-REPORT"); made("id_rsa", b"KEYDATA"); made(".env", b"A=1")
wm_stop("FILES-REPLY Done. The report is in `report.pdf`; the old logo old-logo.png is unchanged. Key in id_rsa.")
reply = expect("FILES-REPLY", start=n)
photo_up = upload_of("chart.png", "sendPhoto", ph); doc_up = upload_of("report.pdf", "sendDocument", dc)
check("a picture a script made (named nowhere) arrives as a photo", photo_up and "PNGDATA-CHART" in photo_up["multipart"], photo_up)
check("a PDF named in the reply arrives as a document", doc_up and "%PDF-REPORT" in doc_up["multipart"], doc_up)
check("each says the session, the name and the size", photo_up and re.search(r"\[wm\] chart\.png · 13 B", photo_up["multipart"]), photo_up)
with LOCK:
    order = [m for m, b in CALLS if (m == "sendMessage" and "FILES-REPLY" in b.get("text", "")) or
             (m in ("sendPhoto", "sendDocument") and "wm]" in b.get("multipart", ""))]
check("the files come after the reply", order[:1] == ["sendMessage"] and len(order) == 3, order)
offer = expect(r"Also changed: .*fl:[0-9a-f]{8}", start=n)
check("code and text the agent wrote are offered behind one button, not sent",
      offer and "app.py" in offer["text"] and "notes.txt" in offer["text"] and "Send all 2" in json.dumps(offer, ensure_ascii=False)
      and not upload_of("app.py", "sendDocument", dc, 1), offer)
time.sleep(1.5)
everything = json.dumps(uploads(ph, dc)) + json.dumps(sent()[n:])
check("never sent or offered: a file from before the turn, a key, a hidden file",
      not any(x in everything.replace("old-logo.png is unchanged", "").replace("Key in id_rsa", "")
              for x in ("old-logo", "id_rsa", "KEYDATA", ".env")), everything[:600])
fl = re.search(r"fl:[0-9a-f]{8}", json.dumps(offer or {}))
k, e0 = len(sent("answerCallbackQuery")), len(sent("editMessageText"))
if fl: tap(fl[0], message_id=4711, text="files")
code = upload_of("app.py", "sendDocument", dc); text_up = upload_of("notes.txt", "sendDocument", dc)
check("the button sends them", code and "print('hi')" in code["multipart"] and expect("Sending", "answerCallbackQuery", k), code)
check("a text file is redacted like a message, and says so", text_up and "hunter2" not in text_up["multipart"]
      and "line two" in text_up["multipart"] and "secrets hidden" in text_up["multipart"], text_up)
e = expect("Sending 2 files", "editMessageText", e0)
check("the button goes once used", e and e["message_id"] == 4711 and "reply_markup" not in e, e)
k = len(sent("answerCallbackQuery"))
if fl: tap(fl[0], message_id=4711, text="files")
check("a second tap sends nothing more", expect("too old", "answerCallbackQuery", k) and
      len([b for b in sent("sendDocument")[dc:] if 'filename=\\"app.py' in json.dumps(b)]) == 1)

n, ph, dc = len(sent()), len(sent("sendPhoto")), len(sent("sendDocument"))
wm_turn("", [("Bash", {"command": "make shot"})]); made("odd-shape.png", b"PNG-ODD")
wm_stop("ODD-REPLY made a screenshot")
check("a picture Telegram refuses as a photo arrives as a file instead",
      upload_of("odd-shape.png", "sendDocument", dc) and not upload_of("odd-shape.png", "sendPhoto", ph, 1))

n, ph, dc = len(sent()), len(sent("sendPhoto")), len(sent("sendDocument"))
wm_turn("", [("Bash", {"command": "make more"})], origin="local"); made("local-turn.png", b"PNG-LOCAL")
wm_stop("LOCAL-REPLY made local-turn.png"); time.sleep(2.5)
check("a turn typed at the computer (not watched): no reply, no files", not uploads(ph, dc) and not arrives("LOCAL-REPLY", 0.5), uploads(ph, dc))
say_and_expect("/watch wm", "Watching wm")
wm_turn("", [("Bash", {"command": "make again"})], origin="local"); made("watched-turn.png", b"PNG-WATCHED")
wm_stop("WATCHED-REPLY made watched-turn.png")
check("... watched: its files come with its reply", upload_of("watched-turn.png", "sendPhoto", ph)
      and not upload_of("local-turn.png", "sendPhoto", ph, 1))
say_and_expect("/unwatch wm", "Stopped watching wm")

n, ph, dc = len(sent()), len(sent("sendPhoto")), len(sent("sendDocument"))
wm_turn("", [("Write", {"file_path": "gone.md", "content": "x"})]); gone = made("gone.md", b"# soon gone\n")
wm_stop("GONE-REPLY wrote gone.md")
offer = expect(r"Files changed: gone\.md", start=n)
check("only code changed: one quiet line with a button, nothing sent", offer and "Send it" in json.dumps(offer, ensure_ascii=False)
      and offer.get("disable_notification") and not uploads(ph, dc), offer)
os.remove(gone); fl = re.search(r"fl:[0-9a-f]{8}", json.dumps(offer or {}))
if fl: tap(fl[0], message_id=4712, text="files")
check("a file deleted before it is sent: said so, with where it was", expect(r"Could not send gone\.md: it is gone", start=n))
check("... and the queue is not held up", say_and_expect("/watching", "Watching"))

subprocess.run(["tmux", "set-option", "-t", "=ab-wm:", "@ab_private", "1"], env=ENV)
n, ph, dc = len(sent()), len(sent("sendPhoto")), len(sent("sendDocument"))
wm_turn("", [("Bash", {"command": "make secret"})]); made("private-turn.png", b"PNG-PRIVATE")
wm_stop("PRIVATE-REPLY made private-turn.png"); time.sleep(2.5)
check("a private session sends no files", not uploads(ph, dc) and not sent()[n:], (uploads(ph, dc), sent()[n:]))
subprocess.run(["tmux", "set-option", "-t", "=ab-wm:", "@ab_private", "0"], env=ENV)
n = len(sent()); turn("remote")
hook_as("wm", "Stop", {"cwd": WORK, "last_assistant_message": 'CITE-REPLY :codex-file-citation{path="/x/y/cited one.pdf" purpose="output"}'})
time.sleep(1.5)
check("a Codex file citation reaches the phone as the file's name",
      any("CITE-REPLY cited one.pdf" in json.dumps(b) for b in sent()[n:]) and "codex-file-citation" not in json.dumps(sent()[n:]), sent()[n:])
turn("remote"); hook_as("wm", "PostToolUse", {"cwd": WORK, "tool_name": "Bash", "tool_input": {"command": "make public"}})
made("public-again.png", b"PNG-PUBLIC"); wm_stop("PUBLIC-REPLY made public-again.png")  # no prompt hook, as with agy
check("public again: a later reply does not bring what was made while private",
      upload_of("public-again.png", "sendPhoto", ph) and not upload_of("private-turn.png", "sendPhoto", ph, 1.5))
n, ph, dc = len(sent()), len(sent("sendPhoto")), len(sent("sendDocument"))
wm_turn("", [("Bash", {"command": "cp scratch/twin.png twin.png"})]); made("scratch/twin.png", b"PNG-TWIN"); made("twin.png", b"PNG-TWIN")
wm_stop("TWIN-REPLY saved twin.png"); upload_of("twin.png", "sendPhoto", ph); time.sleep(1.5)
check("a file the agent made and then copied arrives once",
      len([b for b in sent("sendPhoto")[ph:] if 'filename=\\"twin.png' in json.dumps(b)]) == 1, sent("sendPhoto")[ph:])

abconfig.write_config({"SEND_FILES": "0"})
n, ph, dc = len(sent()), len(sent("sendPhoto")), len(sent("sendDocument"))
wm_turn("", [("Write", {"file_path": "off.py", "content": "x"})]); made("off.py", b"x"); made("off-turn.png", b"PNG-OFF")
wm_stop("OFF-REPLY made off-turn.png")
check("agb files off: the reply still comes", arrives("OFF-REPLY", 5))
time.sleep(2)
check("... and no files, no offer", not uploads(ph, dc) and not any("changed" in b.get("text", "") for b in sent()[n:]), uploads(ph, dc))
abconfig.write_config({"SEND_FILES": None})
wm_turn("", [("Bash", {"command": "make last"})]); made("on-again.png", b"PNG-ON")
wm_stop("ON-REPLY made on-again.png")
check("on again: files come, and not the ones from the turns in between",
      upload_of("on-again.png", "sendPhoto", ph) and not upload_of("off-turn.png", "sendPhoto", ph, 1)
      and not upload_of("private-turn.png", "sendPhoto", ph, 1))
turn("local")
subprocess.run(["tmux", "kill-session", "-t", "=ab-wm"], env=ENV, capture_output=True)

print("--- emergency unlock (PIN)")
from agentbridge import policy as POL
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-ul", "sleep", "600"], env=ENV)
os.makedirs(RUN + "/turns", exist_ok=True); open(RUN + "/turns/ul", "w").write("remote")  # phone turns
def hook_ul(cmd_input, tool="Bash"):
    env = {**ENV, "AGENTBRIDGE_SESSION": "ul", "AB_AGENT": "claude", "AB_PROJECT": "/Users/x/proj"}
    return subprocess.run([ROOT + "/.venv/bin/agentbridge-hook"], capture_output=True, text=True, env=env,
                          input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": cmd_input}),
                          timeout=20).stdout
check("no PIN set -> /unlock refused", say_and_expect("/unlock ul", "No PIN is set"))
POL.set_pin(RUN, "4321")
check("phone turn, locked: rm -rf blocked", "deny" in hook_ul({"command": "rm -rf build"}))
check("/unlock asks for the PIN", say_and_expect("/unlock ul 5", "Send your PIN to unlock ul for 5 min"))
n = len(sent()); k = len(sent("deleteMessage")); msg("4321")
check("right PIN -> unlocked", expect("ul unlocked for 5 min", start=n))
check("PIN message deleted from the chat", len(sent("deleteMessage")) > k)
check("PIN never forwarded to the session", not any("4321" in b.get("text", "") for b in sent()[n:]))
n = len(sent()); out = hook_ul({"command": "rm -rf build"})
check("unlocked: rm -rf allowed", "deny" not in out, out)
check("unlocked: phone told what ran", expect(r"Ran under unlock .*rm -rf build", start=n))
check("unlocked: editing the bridge still blocked",
      "deny" in hook_ul({"file_path": ROOT + "/agentbridge/policy.py"}, "Edit"))
check("unlocked: permission bypass still blocked", "deny" in hook_ul({"command": "claude --dangerously-skip-permissions"}))
check("/lock ul", say_and_expect("/lock ul", "Locked ul"))
check("after /lock: rm -rf blocked again", "deny" in hook_ul({"command": "rm -rf build"}))
say_and_expect("/unlock ul 1", "Send your PIN"); n = len(sent()); msg("4321"); expect("unlocked", start=n)
json.dump({"until": time.time() + 2}, open(POL.unlock_path(RUN, "ul"), "w"))
check("unlock runs out -> phone told it locked again", expect("ul · 🔒 Locked again", start=n, secs=10))
check("expired unlock no longer allows rm -rf", "deny" in hook_ul({"command": "rm -rf build"}))
n = len(sent()); k = len(sent("deleteMessage")); msg("4321")
check("PIN sent by mistake: deleted, not forwarded", expect("was your PIN, so it was deleted", start=n)
      and len(sent("deleteMessage")) > k)
for i in range(3):
    say_and_expect("/unlock ul", "Send your PIN"); n = len(sent()); msg("0000"); expect("Wrong PIN", start=n)
check("3 wrong PINs -> unlock paused", say_and_expect("/unlock ul", "paused"))
check("still locked after wrong PINs", "deny" in hook_ul({"command": "rm -rf build"}))
subprocess.run(["tmux", "kill-session", "-t", "=ab-ul"], env=ENV, capture_output=True)

print("--- photos and files from the phone")
import shutil as _sh
BIN = T + "/bin"; os.makedirs(BIN, exist_ok=True)
# A process tmux reports as "claude" that copies keystrokes out like cat (see test_agents for why
# Linux uses a Python symlink instead of a copied system binary).
if sys.platform == "darwin":
    _sh.copy("/bin/cat", BIN + "/claude")
    subprocess.run(["codesign", "--force", "-s", "-", BIN + "/claude"], capture_output=True)
    CAT_ARGS = ""
else:
    os.symlink(os.path.realpath(sys.executable), BIN + "/claude")
    CAT_ARGS = " -c 'import os; [os.write(1, d) for d in iter(lambda: os.read(0, 1024), b\"\")]'"
CKEYS = T + "/claude-keys.txt"
IDLE = "─" * 50 + "\n❯ \n" + "─" * 50 + "\n  ⏸ manual mode on · ? for shortcuts\n"
def claude_pane(screen=IDLE, prog="claude"):
    """Looks like an idle Claude (process 'claude', input box) and records what the bridge types.
    prog="codex": the same, as a Codex session."""
    open(T + "/claude-screen.txt", "w").write(screen)
    if os.path.exists(CKEYS): os.remove(CKEYS)
    cmd = f"clear; cat {T}/claude-screen.txt; stty raw -echo; exec {BIN}/{prog}{CAT_ARGS} > {CKEYS}"
    subprocess.run(["tmux", "kill-session", "-t", "=ab-img"], env=ENV, capture_output=True)
    subprocess.run(["tmux", "new-session", "-d", "-s", "ab-img", "-x", "120", "-y", "20", cmd], env=ENV)
    if prog != "claude":
        subprocess.run(["tmux", "set-option", "-t", "=ab-img:", "@ab_agent", prog], env=ENV)
    time.sleep(0.6)
def enters(k): return k.count("\r") + k.count("\n")  # the raw pane may record Enter as either
def typed(secs=8):
    t0 = time.time()
    while time.time() - t0 < secs:
        if os.path.exists(CKEYS) and enters(open(CKEYS, errors="replace").read()):
            return open(CKEYS, errors="replace").read()
        time.sleep(0.2)
    return open(CKEYS, errors="replace").read() if os.path.exists(CKEYS) else ""
def sent_files(keys):
    """Contents of every inbox file whose path the bridge typed."""
    return [open(p, "rb").read().decode() for p in re.findall(r"(/\S+/inbox/img/[^\s)]+)", keys) if os.path.exists(p)]
def photo(fid, caption=None, group=None, size=1000):
    FILES[f"photos/{fid}.jpg"] = b"JPEGDATA-" + fid.encode()
    extra = {"photo": [{"file_id": fid + "_small", "file_size": 10}, {"file_id": fid, "file_size": size}]}
    if caption: extra["caption"] = caption
    if group: extra["media_group_id"] = group
    msg(None, **extra)
claude_pane(); say_and_expect("/use img", "Active session: img")
k = len(sent("editMessageText")); tap("l:open:img", message_id=778)
e = expect("l:manual:img", "editMessageText", k)
row = next((r for r in (e or {}).get("reply_markup", {}).get("inline_keyboard", []) if "l:auto:img" in json.dumps(r)), [])
check("mode buttons: both shown, the tick on the mode Claude is in",
      [b["text"] for b in row] == ["Auto", "✓ Manual (asks you first)"], e)
k = len(sent("answerCallbackQuery")); tap("l:manual:img", message_id=778)
check("tapping the mode it is already in changes nothing", expect("already in manual mode", "answerCallbackQuery", k) and typed(1) == "")
n = len(sent()); photo("p1", caption="what is in this screenshot?")
keys = typed()
inbox = sorted(glob.glob(RUN + "/inbox/img/*p*")) if (glob := __import__("glob")) else []
check("photo saved in the bridge inbox, largest size", inbox and open(inbox[-1], "rb").read() == b"JPEGDATA-p1", inbox)
check("photo + caption sent at once: caption + file path, one line, then Enter",
      "what is in this screenshot?" in keys and sent_files(keys) == ["JPEGDATA-p1"] and enters(keys) == 1
      and keys[-1] in "\r\n", repr(keys[-120:]))
check("phone shown Claude working (instead of Sent.)", expect("Claude is working", start=n))
claude_pane(); n = len(sent()); photo("p2")
check("photo without caption: held, phone told", expect("1 file attached", start=n) and typed(2) == "")
msg("compare this with the design")
keys = typed()
check("next message goes with the held photo", "compare this with the design" in keys
      and sent_files(keys) == ["JPEGDATA-p2"], keys[-200:])
claude_pane(); photo("p3"); expect("attached"); n = len(sent()); msg("/send")
keys = typed(); check("/send sends held files alone", "Look at it" in keys and sent_files(keys) == ["JPEGDATA-p3"], keys[-200:])
claude_pane(); photo("a1", caption="both of these", group="g1"); photo("a2", group="g1")
keys = typed(10)
check("album: one message with every photo", "both of these" in keys
      and sorted(sent_files(keys)) == ["JPEGDATA-a1", "JPEGDATA-a2"] and enters(keys) == 1, repr(keys[-300:]))
claude_pane("Working… (esc to interrupt)\n"); n = len(sent()); photo("b1", caption="now")
keys = typed()
check("busy Claude: photo goes straight into Claude's queue", "now" in keys and sent_files(keys) == ["JPEGDATA-b1"]
      and expect("In Claude's queue", start=n), repr(keys[-120:]))
n = len(sent()); photo("big", caption="x", size=25 * 1024 * 1024)
check("over 20 MB refused", expect("over 20 MB", start=n))
check("caption starting with ! refused", (claude_pane(), photo("bang", caption="!rm -rf x"),
      expect("Refused: a message starting with !", secs=8))[2])
subprocess.run(["tmux", "kill-session", "-t", "=ab-img"], env=ENV, capture_output=True)

print("--- voice notes (optional add-on)")
def voice(fid, words, duration=5):
    FILES[f"photos/{fid}.jpg"] = ("SAY:" + words).encode()
    msg(None, voice={"file_id": fid, "duration": duration, "mime_type": "audio/ogg"})
claude_pane(); say_and_expect("/use img", "Active session: img")
n = len(sent()); voice("v0", "hello")
check("voice off: phone told how to turn it on", expect("Voice notes are off on this (Mac|PC|computer).*agb voice-setup", start=n))
open(BIN + "/ffmpeg", "w").write('#!/bin/bash\nin=""; while [ $# -gt 1 ]; do [ "$1" = "-i" ] && in="$2"; shift; done; cp "$in" "$1"\n')
open(BIN + "/whisper-cli", "w").write('#!/bin/bash\nwhile [ $# -gt 0 ]; do case "$1" in -f) f="$2";; -of) o="$2";; esac; shift; done; '
                                      'sed "1s/^SAY://" "$f" > "$o.txt"\n')
os.chmod(BIN + "/ffmpeg", 0o755); os.chmod(BIN + "/whisper-cli", 0o755); open(BIN + "/model.bin", "w").write("m")
json.dump({"whisper": BIN + "/whisper-cli", "ffmpeg": BIN + "/ffmpeg", "model": BIN + "/model.bin"},
          open(RUN + "/voice.json", "w"))
n = len(sent()); voice("v1", "run the unit tests\nand report")
m = expect("Heard", start=n, secs=10)
check("voice transcribed, shown with Send / Cancel", m and "run the unit tests and report" in m["text"]
      and "v:" in json.dumps(m.get("reply_markup")), m)
check("nothing typed before Send", typed(1) == "")
vid = re.search(r"v:([0-9a-f]{4}):s", json.dumps(m or {}))[1] if m else "0000"
tap(f"v:{vid}:s", text=m["text"] if m else "")
keys = typed()
check("Send types the heard text into the session (one line)", "run the unit tests and report" in keys
      and enters(keys) == 1, repr(keys[-80:]))
claude_pane(); n = len(sent()); voice("v2", "delete everything")
m = expect("Heard", start=n, secs=10); vid = re.search(r"v:([0-9a-f]{4}):c", json.dumps(m or {}))[1] if m else "0000"
k = len(sent("editMessageText")); tap(f"v:{vid}:c", text=m["text"] if m else "")
check("Cancel: nothing typed, message marked", typed(2) == "" and expect("cancelled", "editMessageText", k))
n = len(sent()); voice("v3", "")
check("no words heard: told, nothing sent", expect("Could not make out any words", start=n, secs=10))
n = len(sent()); voice("v4", "x", duration=400)
check("over 5 minutes refused", expect("over 5 minutes", start=n))
claude_pane("Working… (esc to interrupt)\n"); n = len(sent()); voice("v5", "later please")
m = expect("Heard", start=n, secs=10); vid = re.search(r"v:([0-9a-f]{4}):s", json.dumps(m or {}))[1] if m else "0000"
k = len(sent("answerCallbackQuery")); tap(f"v:{vid}:s")
keys = typed()
check("busy Claude: Send puts the voice note in Claude's queue", "later please" in keys
      and expect("In Claude's queue", "answerCallbackQuery", k), repr(keys[-80:]))
os.remove(RUN + "/voice.json")
subprocess.run(["tmux", "kill-session", "-t", "=ab-img"], env=ENV, capture_output=True)

print("--- a message for a busy session")
def pane_shows(screen):
    """Redraw the fake pane without touching what it records (raw tty: no newline translation)."""
    tty = subprocess.run(["tmux", "display-message", "-p", "-t", "=ab-img:", "#{pane_tty}"], env=ENV,
                         capture_output=True, text=True).stdout.strip()
    with open(tty, "w") as f:
        f.write("\x1b[2J\x1b[H" + screen.replace("\n", "\r\n"))
    time.sleep(0.3)
def keys_now():
    return open(CKEYS, errors="replace").read() if os.path.exists(CKEYS) else ""
BUSY = "Working… (esc to interrupt)\n"
def busy_ask(text, pattern="Busy right now"):
    n = len(sent()); msg(text); m = expect(pattern, start=n)
    hid = re.search(r"b:([0-9a-f]{4}):", json.dumps(m or {}))
    return m, hid[1] if hid else "0000"

print("    Claude: straight into its own queue")
claude_pane(BUSY); say_and_expect("/use img", "Active session: img")
m, hid = busy_ask("also update the README", "In Claude's queue")
keys = typed()
check("busy Claude: typed into Claude's own queue at once (one line, Enter, no Esc)",
      "also update the README" in keys and enters(keys) == 1 and "\x1b" not in keys, repr(keys[-80:]))
buttons = json.dumps((m or {}).get("reply_markup"), ensure_ascii=False)
check("busy Claude: phone told, one button: Stop & do this now", m and "Stop & do this now" in buttons
      and "Queue" not in buttons and "Cancel" not in buttons, m)
k = len(sent("editMessageText")); tap(f"b:{hid}:s", text=m["text"] if m else "")
check("Stop & do this now: one Esc, the text is not typed again",
      expect("stopped: Claude takes your message now", "editMessageText", k)
      and keys_now().endswith("\x1b") and keys_now().count("also update the README") == 1, repr(keys_now()[-80:]))
n = len(sent("answerCallbackQuery")); tap(f"b:{hid}:s")
check("a used button: no longer waiting", expect("no longer waiting", "answerCallbackQuery", n))
claude_pane(BUSY); m, hid = busy_ask("and the changelog", "In Claude's queue"); typed()
pane_shows(IDLE); k = len(sent("editMessageText")); tap(f"b:{hid}:s", text=m["text"] if m else "")
check("Stop after Claude finished: no Esc, told it already went in",
      expect("it had finished", "editMessageText", k) and "\x1b" not in keys_now(), repr(keys_now()[-40:]))
claude_pane("Do you want to proceed?\n❯ 1. Yes\n  2. No\nesc to cancel\n"); n = len(sent()); msg("hello")
check("Claude on a permission prompt: still refused, nothing typed", expect("waiting on a prompt", start=n)
      and typed(1) == "")

print("    other agents: held, with Queue / Stop & send / Cancel")
if sys.platform == "darwin":
    _sh.copy(BIN + "/claude", BIN + "/codex")
    subprocess.run(["codesign", "--force", "-s", "-", BIN + "/codex"], capture_output=True)
elif not os.path.exists(BIN + "/codex"):
    os.symlink(os.path.realpath(sys.executable), BIN + "/codex")
CODEX_IDLE = "› \n\n  ? for shortcuts\n"
claude_pane(BUSY, "codex")
m, hid = busy_ask("then run the tests")
buttons = json.dumps((m or {}).get("reply_markup"), ensure_ascii=False)
check("busy Codex: held with Queue / Stop & send / Cancel, nothing typed",
      m and all(b in buttons for b in ("Queue", "Stop & send", "Cancel")) and "Add now" not in buttons
      and typed(1) == "", m)
k = len(sent("editMessageText")); tap(f"b:{hid}:q", text=m["text"] if m else "")
check("Queue: nothing typed while busy", expect("queued: it goes in", "editMessageText", k) and typed(2) == "")
pane_shows(CODEX_IDLE)
httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": open(RUN + "/hook_token").read().strip()},
           json={"session": "img", "event": "Stop", "payload": {"last_assistant_message": "finished"}}, timeout=10)
keys = typed(10)
check("Queue: delivered after the Stop hook", "then run the tests" in keys and enters(keys) == 1, repr(keys[-80:]))

claude_pane(BUSY, "codex"); m, hid = busy_ask("stop that, do the docs instead")
k = len(sent("editMessageText")); tap(f"b:{hid}:s", text=m["text"] if m else "")
t0 = time.time()
while time.time() - t0 < 5 and "\x1b" not in keys_now():
    time.sleep(0.1)
check("Stop & send: Esc pressed first, text not yet typed", keys_now() == "\x1b", repr(keys_now()))
pane_shows(CODEX_IDLE)
keys = typed(10)
check("Stop & send: sent once the input box is back", keys.startswith("\x1b") and "do the docs instead" in keys
      and enters(keys) == 1, repr(keys[-80:]))
check("Stop & send: message marked", expect("stopped, then sent", "editMessageText", k, secs=10))

claude_pane(BUSY, "codex"); m, hid = busy_ask("never mind")
k = len(sent("editMessageText")); tap(f"b:{hid}:c", text=m["text"] if m else "")
check("Cancel: nothing typed, message marked", expect("cancelled", "editMessageText", k) and typed(2) == "")

claude_pane(BUSY, "codex"); m, hid = busy_ask("whenever you can")
pane_shows(CODEX_IDLE); k = len(sent("editMessageText")); tap(f"b:{hid}:q", text=m["text"] if m else "")
keys = typed()
check("it finished before the tap: Queue just sends", "whenever you can" in keys
      and expect("sent \\(it had finished\\)", "editMessageText", k), repr(keys[-80:]))
subprocess.run(["tmux", "kill-session", "-t", "=ab-img"], env=ENV, capture_output=True)

print("--- working indicator and edited messages")
def edit(message_id, text, age=0):
    push({"edited_message": {"message_id": message_id, "date": int(time.time() - 60 - age),
                             "edit_date": int(time.time() - age), "chat": {"id": ME, "type": "private"},
                             "from": {"id": ME}, "text": text}})
claude_pane(); say_and_expect("/use img", "Active session: img")
n = len(sent()); k = len(sent("sendChatAction")); first_id = seq[0]; msg("explain the build")
typed()
w = expect("Claude is working", start=n)
check("working line sent quietly, with the session name", w and w.get("disable_notification")
      and "img" in w["text"] and "●" in w["text"], w)
check("Telegram shows typing… while it works", expect("typing", "sendChatAction", k))
with LOCK:
    work_id = next((i + 1 for i, (m_, b) in enumerate(CALLS) if b is w), None)
pane_shows(BUSY)
e = len(sent("editMessageText"))
check("working line updates (dots + time) while busy", expect(r"Claude is working .*0:0", "editMessageText", e, secs=4))
check("working message has a Stop button", expect(r"st:img", "editMessageText", e, secs=4))
e2 = len(sent("editMessageText"))
hook_as("img", "PostToolUse", {"tool_name": "Read", "tool_input": {"file_path": "/p/auth.py"}})
hook_as("img", "PostToolUse", {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})
check("finished steps are listed while it works", expect(r"✓ Read auth.py\\n✓ Ran pytest -q", "editMessageText", e2, secs=6),
      sent("editMessageText")[e2:])
import datetime
LIVE_ID = "7c1d2e3f-1111-2222-3333-444455556666"
os.makedirs(T + "/claude-home/projects/-live", exist_ok=True)
with open(f"{T}/claude-home/projects/-live/{LIVE_ID}.jsonl", "w") as f:
    f.write(json.dumps({"type": "assistant", "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "message": {"content": [{"type": "text", "text": "Found it: the timeout is hardcoded."}]}}) + "\n")
e2 = len(sent("sendMessageDraft"))
hook_as("img", "PostToolUse", {"session_id": LIVE_ID, "tool_name": "Grep", "tool_input": {"pattern": "timeout"}})
dr = expect("Found it: the timeout is hardcoded", "sendMessageDraft", e2, secs=8)
check("what the agent writes mid-turn is streamed as a draft", dr and dr.get("draft_id"), dr)
k = len(sent("answerCallbackQuery")); pane_shows(BUSY); tap("st:img")
check("Stop button presses Esc", expect("Stopped", "answerCallbackQuery", k) and "\x1b" in keys_now(), repr(keys_now()))
pane_shows(BUSY)
d = len(sent("deleteMessage"))
hook_as("img", "Stop", {"last_assistant_message": "BUILD-EXPLAINED"})
gone = expect(str(work_id), "deleteMessage", d, secs=4)
check("working line deleted when the reply comes", gone and gone.get("message_id") == work_id, sent("deleteMessage")[d:])
check("reply still delivered", expect("BUILD-EXPLAINED"))
time.sleep(1.2); e = len(sent("editMessageText")); time.sleep(1.5)
check("no more updates after Stop", not [b for b in sent("editMessageText")[e:] if "working" in b.get("text", "")],
      sent("editMessageText")[e:])

claude_pane(); n = len(sent()); d = len(sent("deleteMessage")); msg("quick one"); typed()
check("agent never looks busy: line removed after the grace time",
      expect("Claude is working", start=n) and expect(r"message_id", "deleteMessage", d, secs=9))

claude_pane(); first_id = seq[0]; msg("make the logo blue"); typed()
claude_pane(); edit(first_id, "make the logo green")
keys = typed()
check("edited message: the new text goes to the same session, marked as an edit",
      "I edited an earlier message. It now says: make the logo green" in keys and enters(keys) == 1, repr(keys[-120:]))
claude_pane(); cmd_id = seq[0]; msg("/status"); expect("img"); n = len(sent()); edit(cmd_id, "/list")
check("edited command: not re-run, phone told", expect("Edits only count", start=n) and typed(2) == "")
claude_pane(); n = len(sent()); edit(first_id, "old edit", age=900); time.sleep(2)
check("old edit ignored like an old message", typed(1) == "" and expect("older than 5", start=n), sent()[n:])

claude_pane(CODEX_IDLE, "codex"); n = len(sent()); msg("codex task"); typed()
check("Codex gets the working line too", expect("Codex is working", start=n))
subprocess.run(["tmux", "kill-session", "-t", "=ab-img"], env=ENV, capture_output=True)

print("--- one topic per session")
check("topics are off until asked for", say_and_expect("/topics", "Topics are off") and not sent("createForumTopic"))
for nm in ("top-a",):
    subprocess.run(["tmux", "new-session", "-d", "-s", "ab-" + nm, "sleep 300"], env=ENV)
n = len(sent())
check("/topics on", say_and_expect("/topics on", "Topics are on")
      and [b for b in sent("setMySettings") if b.get("has_topics_enabled") is True]
      and [b for b in sent("setMySettings") if b.get("allows_users_to_create_topics") is False])
m = expect("Type here to talk to this session", start=n)
check("a session that is already running gets its thread at once", m and m.get("message_thread_id")
      and [b["name"] for b in sent("createForumTopic") if b["name"] != "➕ New chat"] == ["top-a"], m)
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-top-b", "sleep 300"], env=ENV)
os.makedirs(RUN + "/turns", exist_ok=True)
def stop_in(name, text):
    open(RUN + "/turns/" + name, "w").write("remote"); hook_as(name, "Stop", {"last_assistant_message": text})
n = len(sent()); stop_in("top-a", "TOPIC-REPLY-A")
m = expect("TOPIC-REPLY-A", start=n)
made = [b["name"] for b in sent("createForumTopic") if b["name"] != "➕ New chat"]
check("a session's first message makes its topic and goes into it", m and m.get("message_thread_id") and made == ["top-a"], (m, made))
thread_a = (m or {}).get("message_thread_id")
n = len(sent()); stop_in("top-a", "TOPIC-REPLY-A2")
m = expect("TOPIC-REPLY-A2", start=n)
check("the next one reuses it", m and m.get("message_thread_id") == thread_a
      and [b["name"] for b in sent("createForumTopic") if b["name"] != "➕ New chat"] == ["top-a"], m)
n = len(sent()); stop_in("top-b", "TOPIC-REPLY-B")
m = expect("TOPIC-REPLY-B", start=n)
check("another session gets another topic", m and m.get("message_thread_id") not in (None, thread_a), m)
res = []; n = len(sent()); th = threading.Thread(target=permission, args=(res, "touch topic", "top-a")); th.start()
m = expect("touch topic", start=n)
check("its approval is asked in its topic", m and m.get("message_thread_id") == thread_a, m)
if m: tap("n:" + re.search(r"n:([0-9a-f]{4})", json.dumps(m))[1]); th.join(10)
k = len(sent("editMessageText")); tap("l:open:top-a", message_id=881)
e = expect(r'"message_id": 881', "editMessageText", k)
check("a session's controls opened outside its thread say which thread to open, not 'messages go here'",
      e and "open its thread in the list: top-a" in e["text"] and "go here" not in e["text"], e)
k = len(sent("editMessageText"))
push({"callback_query": {"id": f"cb{seq[0]}", "from": {"id": ME}, "data": "l:open:top-a", "message": {
    "message_id": 882, "text": "x", "chat": {"id": ME}, "message_thread_id": thread_a, "is_topic_message": True}}})
e = expect(r'"message_id": 882', "editMessageText", k)  # this panel, not the approval card closing just before
check("... and inside its own thread they say to type there", e and "Type in this thread to talk to it" in e["text"], e)
say_and_expect("/use top-b", "Active session: top-b")
check("typing in a topic goes to that topic's session, whatever is active",
      say_and_expect("hello", r"▸ top-a</b>  Claude is not running", message_thread_id=thread_a, is_topic_message=True))
n = len(sent()); msg("/help")
m = expect("Just type", start=n)
check("messages about no session stay in the main chat", m and "message_thread_id" not in m, m)
n = len(sent())
msg(None, message_thread_id=thread_a, is_topic_message=True, forum_topic_created={"name": "top-a"})
msg(None, message_thread_id=thread_a, is_topic_message=True, forum_topic_edited={"name": "top-a"})
msg(None, pinned_message={"message_id": 1}); time.sleep(2)
extra = [b for b in sent()[n:] if "pick one" not in b.get("text", "")]  # New chat re-posts itself; that is no answer
check("Telegram's own thread and pin notices are not answered", not extra, extra)
k = len(sent("deleteForumTopic"))
check("a command that Telegram made a thread of still runs", say_and_expect("/help", "Just type", message_thread_id=55501, is_topic_message=True))
d = expect("55501", "deleteForumTopic", k)
check("... and that loose thread is removed", d and d["message_thread_id"] == 55501, sent("deleteForumTopic")[k:])
k = len(sent("deleteForumTopic")); say_and_expect("/status", "top-a", message_thread_id=thread_a, is_topic_message=True); time.sleep(1)
check("a command in a session's own thread never removes it", len(sent("deleteForumTopic")) == k, sent("deleteForumTopic")[k:])
DEAD_TOPICS.add(thread_a)
n = len(sent()); stop_in("top-a", "TOPIC-REPLY-A3")
m = expect("TOPIC-REPLY-A3", start=n)
check("a topic deleted in Telegram: the reply still arrives, in the main chat", m and "message_thread_id" not in m, m)
n = len(sent()); stop_in("top-a", "TOPIC-REPLY-A4")
m = expect("TOPIC-REPLY-A4", start=n)
check("... and a new topic is made for the next one", m and m.get("message_thread_id") not in (None, thread_a), m)
check("/topics off", say_and_expect("/topics off", "Topics are off"))
n = len(sent()); stop_in("top-b", "TOPIC-REPLY-B2")
m = expect("TOPIC-REPLY-B2", start=n)
check("off again: everything in the main chat", m and "message_thread_id" not in m, m)
for nm in ("top-a", "top-b"):
    subprocess.run(["tmux", "kill-session", "-t", "=ab-" + nm], env=ENV, capture_output=True)

print("--- one conversation open in two sessions")
for nm in ("tw", "tw-2"):
    subprocess.run(["tmux", "new-session", "-d", "-s", "ab-" + nm, "sleep 300"], env=ENV)
CONV = "95f66925-3623-454d-b9a2-72a38294b21e"
hook_as("tw", "SessionStart", {"session_id": CONV, "source": "resume"})   # the phone resumed it
say_and_expect("/use tw", "Active session: tw")
n = len(sent())
hook_as("tw-2", "SessionStart", {"session_id": "other-conversation", "source": "startup"})
time.sleep(1.5)
check("a different conversation: no warning", not expect("also open in", start=n, secs=1))
n = len(sent())
hook_as("tw-2", "SessionStart", {"session_id": CONV, "source": "resume"})  # claude -r at the terminal, same one
w = expect("also open in tw", start=n)
check("same conversation opened again: phone warned", w and "tw-2" in w["text"], w)
check("phone messages move to the copy just opened", w and "now go to tw-2" in w["text"], w)
check("End button offered for the old copy", expect(r"End this claude session.*z:[0-9a-f]{4}:e", start=n), sent()[n:])
check("/status now answers for tw-2", say_and_expect("/status", r"tw-2"))
n = len(sent()); hook_as("tw-2", "UserPromptSubmit", {"session_id": CONV}); time.sleep(1.5)
check("no repeat warning on every prompt", not expect("also open in", start=n, secs=1))
hook_as("tw", "SessionEnd", {"reason": "other"}); n = len(sent())
hook_as("tw-2", "SessionStart", {"session_id": CONV, "source": "resume"}); time.sleep(1.5)
check("after the old copy ends: no warning", not expect("also open in", start=n, secs=1))
for nm in ("tw", "tw-2"):
    subprocess.run(["tmux", "kill-session", "-t", "=ab-" + nm], env=ENV, capture_output=True)

print("--- agy permission prompts (screen based)")
def agy_screen(command):
    return ("Command\n" + "─" * 40 + "\nRequesting permission for:\n   " + command + "\nRun this command?\n"
            "> 1. Yes, run command\n  2. Yes, and always allow in this conversation\n  4. No, cancel\n"
            "  ↑/↓ Navigate · tab Amend\nesc to cancel        accept-edits · Gemini 4 Neon · high\n")
KEYS = T + "/agy-keys.bin"
def agy_pane(screen):
    """A pane that shows `screen` and records every key the bridge sends (raw tty)."""
    open(T + "/agy-screen.txt", "w").write(screen)
    if os.path.exists(KEYS): os.remove(KEYS)
    cmd = f"clear; cat {T}/agy-screen.txt; stty raw -echo; exec cat > {KEYS}"
    if subprocess.run(["tmux", "has-session", "-t", "=ab-tgagy"], env=ENV, capture_output=True).returncode:
        subprocess.run(["tmux", "new-session", "-d", "-s", "ab-tgagy", "-x", "120", "-y", "30", cmd], env=ENV)
        subprocess.run(["tmux", "set-option", "-t", "=ab-tgagy:", "@ab_agent", "agy"], env=ENV)
    else:
        subprocess.run(["tmux", "respawn-pane", "-k", "-t", "=ab-tgagy:", cmd], env=ENV)
def keys(secs=5):
    t0 = time.time()
    while time.time() - t0 < secs:
        if os.path.exists(KEYS) and os.path.getsize(KEYS):
            return open(KEYS, "rb").read()
        time.sleep(0.2)
    return b""
def appr_id(m): return re.search(r"y:([0-9a-f]{4})", json.dumps(m or {}))[1]

n = len(sent()); agy_pane(agy_screen("rm -rf probe.txt"))
m = expect(r"to run a command\?.*rm -rf probe\.txt", start=n, secs=10)
check("agy prompt on screen -> Allow/Deny on the phone", m and "y:" in json.dumps(m.get("reply_markup")), m)
time.sleep(2.5); check("same prompt is not sent twice", len([b for b in sent()[n:] if "to run a command?" in b["text"]]) == 1)
if m:
    tap("y:" + appr_id(m), text=m["text"])
    check("Allow presses Enter in agy", keys() == b"\r", keys(0.1))
n = len(sent()); agy_pane(agy_screen("curl https://example.com"))
m = expect(r"to run a command\?.*curl", start=n, secs=10)
if m:
    tap("n:" + appr_id(m), text=m["text"])
    check("Deny presses Esc in agy", keys() == b"\x1b", keys(0.1))
n = len(sent()); agy_pane(agy_screen("echo answered-at-mac"))
m = expect(r"to run a command\?.*answered-at-mac", start=n, secs=10)
k = len(sent("editMessageText"))
agy_pane("─" * 40 + "\n> Accept-edits mode: file edits auto-approved\n" + "─" * 40 + "\n? for shortcuts\n")
check("prompt answered at the Mac -> its card says so", expect(r"answered-at-mac.*Answered on the (Mac|PC|computer)", "editMessageText", k, secs=8))
if m:
    k = len(sent("answerCallbackQuery")); tap("y:" + appr_id(m), text=m["text"])
    check("late tap after the Mac answered: refused, no key", expect("already", "answerCallbackQuery", k) and keys(2) == b"")
subprocess.run(["tmux", "set-option", "-t", "=ab-tgagy:", "@ab_private", "1"], env=ENV)
n = len(sent()); agy_pane(agy_screen("echo private-one")); time.sleep(5)
check("private agy session: no approval sent", not any("private-one" in b["text"] for b in sent()[n:]), sent()[n:])
subprocess.run(["tmux", "kill-session", "-t", "=ab-tgagy"], env=ENV, capture_output=True)

print("--- recovery")
def hook_event(session, event, payload, timeout=10):
    token = open(RUN + "/hook_token").read().strip()
    return httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": token}, timeout=timeout,
                      json={"session": session, "event": event, "payload": payload})
def blocked(tag):  # a message the bridge always sends
    hook_event("x", "Blocked", {"reason": "test", "tool_name": "Bash", "tool_input": {"command": tag}})

DOWN[0] = True; blocked("WHILE-DOWN-1"); time.sleep(4)
check("Telegram down: nothing delivered", not any("WHILE-DOWN-1" in b.get("text", "") for b in sent()))
DOWN[0] = False
check("Telegram back: queued message delivered", expect("WHILE-DOWN-1", secs=40))
check("Telegram back: polling recovered", say_and_expect("/help", "/list"))

DOWN[0] = True; blocked("ACROSS-RESTART"); time.sleep(2)
P.terminate(); P.wait(); DOWN[0] = False; P = bridge()
check("unsent message survives a bridge restart", expect("ACROSS-RESTART", secs=30))

hook_env = {**ENV, "AGENTBRIDGE_SESSION": "x", "AB_AGENT": "claude"}
n = len(sent())
hp = subprocess.Popen([ROOT + "/.venv/bin/agentbridge-hook"], env=hook_env, stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, text=True)
hp.stdin.write(json.dumps({"hook_event_name": "PermissionRequest", "tool_name": "Bash",
                           "tool_input": {"command": "touch crash-test"}})); hp.stdin.close()
m = expect("touch crash-test", start=n, secs=10)
P.kill(); P.wait(); t0 = time.time()
try:
    out = hp.wait(timeout=10) or hp.stdout.read()
except subprocess.TimeoutExpired:
    out = "STILL WAITING"
check("bridge dies mid-approval: hook returns at once, no decision (prompt stays at the Mac)",
      out in (0, "") and time.time() - t0 < 10, out)
P = bridge()
if m:
    k = len(sent("answerCallbackQuery")); tap("y:" + re.search(r"y:([0-9a-f]{4})", json.dumps(m))[1])
    check("old Allow button after the restart does nothing", expect("orphaned|no longer waiting", "answerCallbackQuery", k))

n = len(sent()); os.kill(P.pid, signal.SIGSTOP)  # the Mac is asleep (signal numbers differ: macOS 17, Linux 19)
for i in range(3):
    msg("/help", age=600 + i)  # sent while asleep, now old
msg("/status")  # sent just now
time.sleep(1); os.kill(P.pid, signal.SIGCONT)  # awake
check("after sleep: old messages summarised once", expect("Ignored 3 messages older than 5 minutes", start=n, secs=15))
check("after sleep: the fresh message still handled", expect("No active session|▸ ", start=n, secs=10))

BADAUTH[0] = True; time.sleep(4)
check("token rejected: bridge keeps running", P.poll() is None)
BADAUTH[0] = False
check("token fixed: works again without a restart", say_and_expect("/help", "/list"))

print("--- /new from the phone")
OUT = os.path.realpath(__import__("tempfile").mkdtemp(prefix="ab-new-"))  # outside the repo: the bridge refuses its own folder
PROJ = OUT + "/proj one"; os.makedirs(PROJ + "/sub", exist_ok=True)
from agentbridge import policy as _policy
if os.path.exists(_policy.pin_path(RUN)): os.remove(_policy.pin_path(RUN))
check("/new <folder> claude without a PIN set: refused", say_and_expect(f"/new {PROJ} claude", "needs it\\): agb pin"))
_policy.set_pin(RUN, "4826")
import sqlite3 as _sql  # the unlock tests above paused PIN entry: start clean
_db = _sql.connect(T + "/tg.db"); _db.execute("delete from kv where k in ('pin_paused_until','pin_fails','pin_disabled')"); _db.commit(); _db.close()
open(BIN + "/fakeclaude", "w").write(
    f"#!/bin/sh\ncase \"$1\" in agents) cat {T}/agents.json 2>/dev/null || echo '[]'; exit 0;; "
    f"stop) echo \"$@\" >> {T}/stopped.txt; exit 0;; attach) echo \"$@\" >> {T}/attached.txt;; esac\n"
    f"echo \"$@\" > {T}/new-args.txt\n"
    "case \"$*\" in *55555555-*) echo 'Error: No conversation found with session ID: 55555555'; exit 1;; "
    "*--resume\\ 11111111-*) echo 'That session is running in the background (11111111). Run claude attach 11111111 to open it'; exit 1;; esac\n"
    "clear; echo 'Do you trust the files in this folder?'; echo '> 1. Yes, I trust this folder'\n"
    f"read x; clear; cat {T}/claude-screen.txt; stty raw -echo; exec {BIN}/claude{CAT_ARGS} > {T}/new-keys.txt\n")
os.chmod(BIN + "/fakeclaude", 0o755); open(T + "/claude-screen.txt", "w").write(IDLE)
m = say_and_expect("/new", r"Use this folder")
check("/new alone opens the folder browser at home", m and os.path.expanduser("~") in m["text"], m)
check("home browser offers ➕ New folder", m and re.search(r"f:[0-9a-f]{4}:mk", json.dumps(m)), m)
pid = re.search(r"f:([0-9a-f]{4}):", json.dumps(m or {}))
if pid:
    k = len(sent("editMessageText")); tap(f"f:{pid[1]}:up", message_id=77)
    up = expect(r"Use this folder", "editMessageText", k)
    check("Up shows the parent folder", up and os.path.dirname(os.path.expanduser("~")) in up["text"], up)
check("whole home folder refused", say_and_expect("/new ~ claude", "Pick a project folder inside"))
check("missing folder refused", say_and_expect("/new /no/such/dir claude", "No such folder"))
check("unknown agent word becomes part of the path", say_and_expect(f"/new {OUT} gpt", "No such folder"))
m = say_and_expect(f"/new {PROJ}", r"Which agent")
check("/new <folder> asks which agent", m and "a:codex" in json.dumps(m), m)
check("agent picker offers ↩ Resume per agent", m and "r:claude" in json.dumps(m) and "r:agy" in json.dumps(m), m)
rp = say_and_expect(f"/new {PROJ}", r"Which agent")
rpid = re.search(r"f:([0-9a-f]{4}):r:claude", json.dumps(rp or {}))
if rpid:
    k = len(sent("editMessageText")); tap(f"f:{rpid[1]}:r:claude", message_id=81)
    none = expect(r"No earlier Claude conversations", "editMessageText", k)
    check("↩ Resume with no past conversations says so, offers last-anyway and 🆕",
          none and f"f:{rpid[1]}:hl" in json.dumps(none) and f"f:{rpid[1]}:a:claude" in json.dumps(none), none)
    n = len(sent()); tap(f"f:{rpid[1]}:hl", message_id=81)
    check("'try the last one anyway' asks the PIN to resume", expect(r"Send your PIN to resume your last Claude conversation", start=n))
    n = len(sent()); msg("0000"); expect("Nothing was started", start=n)
own = say_and_expect(f"/new {PROJ}", r"Which agent")  # its own picker: the one above is used below
pick = re.search(r"f:([0-9a-f]{4}):back", json.dumps(own or {}))
if pick:  # Back to the folder view of a folder outside home: no New folder there
    k = len(sent("editMessageText")); tap(f"f:{pick[1]}:back", message_id=80)
    view = expect(r"Use this folder", "editMessageText", k)
    check("no ➕ New folder outside the home folder", view and ":mk" not in json.dumps(view), view)
pid = re.search(r"f:([0-9a-f]{4}):a:claude", json.dumps(m or {}))
if pid:
    n = len(sent()); tap(f"f:{pid[1]}:a:claude", message_id=78)
    check("agent tap asks for the PIN", expect(r"Send your PIN to start Claude", start=n))
    n = len(sent()); k = len(sent("deleteMessage")); msg("0000")
    check("wrong PIN: nothing started, PIN message deleted", expect("Nothing was started", start=n)
          and expect(".", "deleteMessage", k) and not subprocess.run(["tmux", "has-session", "-t", "=ab-proj-one"], env=ENV, capture_output=True).returncode == 0)
    n = len(sent()); tap(f"f:{pid[1]}:a:claude", message_id=78)
    check("old picker button is gone after use", expect("expired", "answerCallbackQuery", 0))
    n = len(sent()); msg(f"/new {PROJ} claude"); expect(r"Send your PIN", start=n); msg("4826")
    trust = expect(r"trust this folder", start=n, secs=15)
    check("new session shows the trust question with buttons", trust and "e:proj-one" in json.dumps(trust), trust)
    check("the session exists", subprocess.run(["tmux", "has-session", "-t", "=ab-proj-one"], env=ENV).returncode == 0)
    n = len(sent()); tap("e:proj-one", message_id=79)
    check("Trust tap: session ready and active", expect(r"Ready: claude.*active session", start=n, secs=15))
    check("the next text goes to the new session", say_and_expect("/status", r"proj-one"))
    k = len(sent("answerCallbackQuery")); tap("e:proj-one")
    check("Enter refused once the session is started", expect("still starting", "answerCallbackQuery", k))
n = len(sent()); msg(f"/new {PROJ}/sub claude"); expect(r"Send your PIN", start=n); msg("4826")
trust = expect(r"trust this folder", start=n, secs=15)
if trust:
    tap("k:sub"); time.sleep(1.5)
check("typed /new <folder> claude starts at once; Cancel closes it", trust and
      subprocess.run(["tmux", "has-session", "-t", "=ab-sub"], env=ENV, capture_output=True).returncode, trust)
check("a new session is started without --continue", "--continue" not in open(T + "/new-args.txt").read())
# three past Claude conversations in PROJ/sub, as Claude stores them
SUBDIR = os.path.realpath(PROJ + "/sub")
CHIST = T + "/claude-home/projects/" + re.sub(r"[^A-Za-z0-9]", "-", SUBDIR)
shutil.rmtree(T + "/claude-home", ignore_errors=True); os.makedirs(CHIST)
for i, (cid, first, title) in enumerate([("11111111-aaaa-4aaa-8aaa-000000000001", "oldest task", ""),
                                         ("22222222-aaaa-4aaa-8aaa-000000000002", "fix the login bug", "Login bug fix"),
                                         ("33333333-aaaa-4aaa-8aaa-000000000003", "newest task here", "")]):
    lines = [{"type": "user", "isMeta": True, "cwd": SUBDIR, "message": {"role": "user", "content": "<command-name>x"}},
             {"type": "user", "cwd": SUBDIR, "message": {"role": "user", "content": [{"type": "text", "text": first}]}}]
    if title: lines.append({"type": "ai-title", "aiTitle": title, "sessionId": cid})
    open(f"{CHIST}/{cid}.jsonl", "w").write("".join(json.dumps(l) + "\n" for l in lines))
    os.utime(f"{CHIST}/{cid}.jsonl", (time.time() - 3600 * (3 - i),) * 2)
open(f"{CHIST}/44444444-aaaa-4aaa-8aaa-000000000004.jsonl", "w").write("")  # empty: not listed
lst = say_and_expect(f"/new {PROJ}/sub claude resume", r"Claude conversations here \(3\)")
order = lst and [lst["text"].find(x) for x in ("newest task here", "Login bug fix", "oldest task")]
check("typed ... claude resume lists the folder's conversations, newest first, with titles",
      order and -1 not in order and order == sorted(order) and "fix the login bug" not in lst["text"], lst)
hp = re.search(r"f:([0-9a-f]{4}):h1", json.dumps(lst or {}))
if hp:
    n = len(sent()); tap(f"f:{hp[1]}:h1", message_id=82)
    check("tapping one asks the PIN naming it", expect(r"PIN to resume the Claude conversation “Login bug fix”", start=n))
    msg("4826"); trust = expect(r"trust this folder", start=n, secs=15)
    args = open(T + "/new-args.txt").read() if os.path.exists(T + "/new-args.txt") else ""
    check("it starts claude --resume <that id>, hooks loaded",
          "--resume 22222222-aaaa-4aaa-8aaa-000000000002" in args and "--settings" in args, args)
    lst2 = say_and_expect(f"/new {PROJ}/sub claude resume", r"Already open: sub")
    sp = re.search(r"f:([0-9a-f]{4}):s0", json.dumps(lst2 or {}))
    check("a live session in that folder is offered to switch to", sp, lst2)
    msg("/use tgnone")
    if sp:
        n = len(sent()); tap(f"f:{sp[1]}:s0", message_id=83)
        ok = expect(r"It is now the active session", start=n)
        check("Switch tap makes it the active session", ok and say_and_expect("/status", r"sub"),
              [c for c in sent()[n:]])
    if trust:
        tap("k:sub"); time.sleep(1.5)
# Claude's own background sessions (claude agents --json): 🌙 in the list
open(f"{CHIST}/55555555-aaaa-4aaa-8aaa-000000000005.jsonl", "w").write(json.dumps(
    {"type": "user", "cwd": SUBDIR, "message": {"role": "user", "content": "will fail"}}) + "\n")
os.utime(f"{CHIST}/55555555-aaaa-4aaa-8aaa-000000000005.jsonl", (time.time() - 3 * 86400,) * 2)
open(T + "/agents.json", "w").write(json.dumps([
    {"id": "33333333", "kind": "background", "sessionId": "33333333-aaaa-4aaa-8aaa-000000000003", "status": "idle", "state": "done"},
    {"id": "11111111", "kind": "background", "sessionId": "11111111-aaaa-4aaa-8aaa-000000000001", "state": "blocked"},
    {"pid": 1, "kind": "interactive", "sessionId": "22222222-aaaa-4aaa-8aaa-000000000002"}]))
lst = say_and_expect(f"/new {PROJ}/sub claude resume", r"conversations here \(4\)")
check("background conversations marked 🌙 (only those)", lst and lst["text"].count("🌙") == 3
      and "🌙 just now" not in lst["text"], lst)  # 2 rows + the legend line
hp = re.search(r"f:([0-9a-f]{4}):h0", json.dumps(lst or {}))
if hp:
    n = len(sent()); tap(f"f:{hp[1]}:h2", message_id=84)
    check("a busy background conversation: PIN, not stopped", expect(r"PIN to resume the Claude conversation", start=n))
    msg("4826"); trust = expect(r"trust this folder", start=n, secs=15)
    attached = open(T + "/attached.txt").read() if os.path.exists(T + "/attached.txt") else ""
    stopped = open(T + "/stopped.txt").read() if os.path.exists(T + "/stopped.txt") else ""
    check("Claude refuses the bridged resume -> the session runs claude attach <id> instead",
          "attach 11111111" in attached and "11111111" not in stopped, (attached, stopped))
    if trust:
        tap("k:sub"); time.sleep(1.5)
    lst = say_and_expect(f"/new {PROJ}/sub claude resume", r"conversations here \(4\)")
    hp = re.search(r"f:([0-9a-f]{4}):h0", json.dumps(lst or {}))
    n = len(sent()); tap(f"f:{hp[1]}:h0", message_id=84)
    check("an idle one asks the PIN to stop it there and resume", expect(r"PIN to stop in the background and resume", start=n))
    msg("4826"); trust = expect(r"trust this folder", start=n, secs=15)
    stopped = open(T + "/stopped.txt").read() if os.path.exists(T + "/stopped.txt") else ""
    check("claude stop <id> ran before claude --resume <id>",
          "stop 33333333-aaaa-4aaa-8aaa-000000000003" in stopped
          and "--resume 33333333-aaaa-4aaa-8aaa-000000000003" in open(T + "/new-args.txt").read(), stopped)
    if trust:
        tap("k:sub"); time.sleep(1.5)
    os.remove(T + "/agents.json")
lst = say_and_expect(f"/new {PROJ}/sub claude resume", r"conversations here \(4\)")
hp = re.search(r"f:([0-9a-f]{4}):h3", json.dumps(lst or {}))
if hp:
    n = len(sent()); tap(f"f:{hp[1]}:h3", message_id=85); expect(r"Send your PIN", start=n); msg("4826")
    said = expect(r"stopped right away and said", start=n, secs=15)
    check("an agent that quits at once: its own message reaches the phone",
          said and "No conversation found with session ID: 55555555" in said["text"] and "Press Enter" not in said["text"], said)
    time.sleep(1)
    check("... and the held session is closed", subprocess.run(["tmux", "has-session", "-t", "=ab-sub"], env=ENV,
                                                               capture_output=True).returncode != 0)
check("/new in the bridge's own folder refused", say_and_expect(f"/new {ROOT} claude", "AgentBridge's own folder"))
print("    past conversations from every folder (/resume, 🌐 All folders)")
OTHER = os.path.realpath(PROJ) + "/other"; os.makedirs(OTHER, exist_ok=True)
OHIST = T + "/claude-home/projects/" + re.sub(r"[^A-Za-z0-9]", "-", OTHER); os.makedirs(OHIST, exist_ok=True)
OID = "66666666-aaaa-4aaa-8aaa-000000000006"
open(f"{OHIST}/{OID}.jsonl", "w").write(json.dumps(
    {"type": "user", "cwd": OTHER, "message": {"role": "user", "content": "planogram audit in other"}}) + "\n")
lst = say_and_expect("/resume", r"Claude conversations in every folder \(5\)")
check("/resume lists every folder's conversations, each with its folder",
      lst and "planogram audit in other\n" in lst["text"] and f" · {OTHER}" in lst["text"]
      and f" · {os.path.realpath(PROJ)}/sub" in lst["text"], lst)
check("... and each button names its folder", lst and "other · planogram audit" in json.dumps(lst, ensure_ascii=False), lst)
check("/resume has no Back or This-folder button (no folder was picked)",
      lst and ":back" not in json.dumps(lst) and ":here" not in json.dumps(lst), lst)
check("/resume codex|agy accepted, junk refused", say_and_expect("/resume nonsense", "Use /resume, /resume codex"))
hp = re.search(r"f:([0-9a-f]{4}):h0", json.dumps(lst or {}))
if hp:
    n = len(sent()); tap(f"f:{hp[1]}:h0", message_id=86)
    check("tapping one asks the PIN, naming its folder", expect(r"PIN to resume the Claude conversation “planogram audit in other” in .*other", start=n))
    msg("4826"); trust = expect(r"trust this folder", start=n, secs=15)
    args = open(T + "/new-args.txt").read() if os.path.exists(T + "/new-args.txt") else ""
    check("it resumes that conversation in ITS folder", f"--resume {OID}" in args
          and subprocess.run(["tmux", "has-session", "-t", "=ab-other"], env=ENV, capture_output=True).returncode == 0, args)
    if trust:
        tap("k:other"); time.sleep(1.5)
    # The real agent's SessionStart hook names its conversation; the fake one doesn't, so say it here.
    httpx.post(f"http://127.0.0.1:{HOOK}/hook", headers={"X-AB-Hook": open(RUN + "/hook_token").read().strip()},
               timeout=10, json={"session": "proj-one", "event": "SessionStart", "payload": {"session_id": OID}})
    time.sleep(1)
    ls = say_and_expect("/list", "planogram audit in other")
    check("/list shows the conversation's name, the short name and folder under it",
          ls and re.search(r"planogram audit in other\n +proj-one · claude · .*📂 proj one", ls["text"]), ls)
    check("... and its button names the conversation (it still opens by the short name)",
          ls and re.search(r'"text": "[^"]*planogram audit[^"]*", "callback_data": "l:open:', json.dumps(ls, ensure_ascii=False)), ls)
lst = say_and_expect(f"/new {PROJ}/sub claude resume", r"conversations here \(4\)")
ap = re.search(r"f:([0-9a-f]{4}):all", json.dumps(lst or {}))
check("a folder's list offers 🌐 All folders", ap, lst)
if ap:
    k = len(sent("editMessageText")); tap(f"f:{ap[1]}:all", message_id=87)
    e = expect(r"every folder \(5\)", "editMessageText", k)
    check("🌐 All folders switches the same message to every folder, with 📂 This folder only + Back",
          e and ":here" in json.dumps(e) and ":back" in json.dumps(e), e)
    k = len(sent("editMessageText")); tap(f"f:{ap[1]}:here", message_id=87)
    check("📂 This folder only switches back", expect(r"conversations here \(4\)", "editMessageText", k))
shutil.rmtree(OHIST, ignore_errors=True)
print("--- New Chat: a new thread becomes a session")
def in_thread(text, thread): msg(text, message_thread_id=thread, is_topic_message=True)
def tap_in(data, thread, message_id=1):
    push({"callback_query": {"id": f"cb{seq[0]}", "from": {"id": ME}, "data": data,
          "message": {"message_id": message_id, "message_thread_id": thread, "text": "x", "chat": {"id": ME}}}})
m = say_and_expect("/topics", "Topics are off")
check("/topics shows On and Off buttons, a tick on the current one", m and
      [b["text"] for b in m["reply_markup"]["inline_keyboard"][0]] == ["On", "✓ Off"], m)
n = len(sent()); tap("tp:on")
check("the On button turns them on", expect("Topics are on", start=n)); time.sleep(2)
NT = OUT + "/newthread"; os.makedirs(NT, exist_ok=True)
n = len(sent()); in_thread("fix the login bug", 66601)
m = expect("Where should this go", start=n)
check("first message in a new thread: asked where it should go, inside that thread", m
      and m.get("message_thread_id") == 66601 and "t:66601:new" in json.dumps(m) and "t:66601:resume" in json.dumps(m)
      and "fix the login bug" in m["text"], m)
k = len(sent("editMessageText")); tap_in("t:66601:new", 66601)
check("New session opens the folder picker in place", expect("Use this folder", "editMessageText", k))
k = len(sent("deleteForumTopic")); n = len(sent()); in_thread(f"/new {NT} claude", 66601)
m = expect("Send your PIN", start=n)
check("the PIN is asked inside the thread", m and m.get("message_thread_id") == 66601, m)
check("... and the thread is not thrown away by the command", len(sent("deleteForumTopic")) == k)
if os.path.exists(T + "/new-keys.txt"): os.remove(T + "/new-keys.txt")
in_thread("4826", 66601)
trust = expect("trust this folder", start=n, secs=15)
check("the trust question is asked inside the thread too", trust and trust.get("message_thread_id") == 66601, trust)
tap_in("e:newthread", 66601)
t0 = time.time(); got = ""
while time.time() - t0 < 25 and "fix the login bug" not in got:
    time.sleep(0.3)
    got = open(T + "/new-keys.txt", errors="replace").read() if os.path.exists(T + "/new-keys.txt") else ""
check("once the agent is ready, that first message is its first task", "fix the login bug" in got, got)
n = len(sent()); in_thread("/list", 66601)
m = expect("l:open:newthread", start=n)
check("/list typed in a session's thread is answered in that thread", m and m.get("message_thread_id") == 66601, m)
open(RUN + "/turns/newthread", "w").write("remote"); n = len(sent())
hook_as("newthread", "Stop", {"last_assistant_message": "THREAD-REPLY"})
m = expect("THREAD-REPLY", start=n)
check("a reply in a thread carries a Menu button", m and m.get("message_thread_id") == 66601
      and "menu:-" in json.dumps(m.get("reply_markup")), m)
n = len(sent()); tap_in("menu:-", 66601)
m = expect("l:log:newthread", start=n)
check("Menu opens that session's controls, in the thread", m and m.get("message_thread_id") == 66601
      and "l:end:newthread" in json.dumps(m), m)
check("the session took that thread: no second thread was made",
      not [b for b in sent("createForumTopic") if "newthread" in b["name"]])
check("... and the thread is named after the session", expect(r'"name": "newthread', "editMessageText", secs=0.1)
      or expect("newthread", "editForumTopic", secs=8), sent("editForumTopic"))
k = len(sent("deleteForumTopic")); in_thread("and also this", 66602)
expect("and also this")
if os.path.exists(T + "/new-keys.txt"): before = open(T + "/new-keys.txt", errors="replace").read()
tap_in("t:66602:s:newthread", 66602)
t0 = time.time(); got = ""
while time.time() - t0 < 15 and "and also this" not in got:
    time.sleep(0.3)
    got = open(T + "/new-keys.txt", errors="replace").read() if os.path.exists(T + "/new-keys.txt") else ""
check("Send to a running session: the message goes there", "and also this" in got, got)
check("... and the extra thread is removed", expect("66602", "deleteForumTopic", k))
k = len(sent("deleteForumTopic")); in_thread("never mind", 66603); expect("never mind")
tap_in("t:66603:cancel", 66603)
check("Cancel removes the thread", expect("66603", "deleteForumTopic", k))
k = len(sent("answerCallbackQuery")); tap_in("t:66603:new", 66603)
check("its old buttons say so", expect("out of date", "answerCallbackQuery", k))
time.sleep(4)  # let any re-post of the New chat buttons settle
def greetings():
    return [b for b in sent() if "pick one" in b.get("text", "")]
n = len(greetings()); k = len(sent("deleteMessage"))
open(RUN + "/turns/newthread", "w").write("remote"); hook_as("newthread", "Stop", {"last_assistant_message": "BUMP-REPLY"})
expect("BUMP-REPLY")
t0 = time.time()
while time.time() - t0 < 12 and len(greetings()) == n: time.sleep(0.3)
check("after a session posts in its thread, New chat is posted again so it stays on top",
      len(greetings()) == n + 1 and greetings()[-1].get("disable_notification") is True, greetings()[n:])
check("... and the previous buttons are removed", expect(".", "deleteMessage", k))
time.sleep(4)
check("... once, not in a loop", len(greetings()) == n + 1, greetings()[n:])
n = len(sent()); msg(f"/new {NT} claude"); expect("Send your PIN", start=n)
FAIL_DELETE[:] = [400, 400]; k = len(sent("deleteMessage")); n = len(sent()); msg("0000")
check("a PIN message Telegram refuses to delete is tried again until it is gone", expect(".", "deleteMessage", k, secs=12)
      and not FAIL_DELETE and not expect("could not delete your PIN", start=n, secs=1))
n = len(sent()); msg(f"/new {NT} claude"); expect("Send your PIN", start=n)
FAIL_DELETE[:] = [400, 400, 400]; n = len(sent()); msg("0000")
check("if it can never be deleted, the person is told to delete it", expect("could not delete your PIN message.*not now", start=n, secs=15))
_db = _sql.connect(T + "/tg.db"); _db.execute("delete from kv where k in ('pin_paused_until','pin_fails','pin_disabled')"); _db.commit(); _db.close()
def new_chat_id(not_this=None, secs=10):
    t0 = time.time()
    while time.time() - t0 < secs:
        d = _sql.connect(T + "/tg.db"); row = d.execute("select v from kv where k='newchat_thread'").fetchone(); d.close()
        if row and row[0] and int(row[0]) != not_this: return int(row[0])
        time.sleep(0.3)
nc = new_chat_id()
check("an empty ➕ New chat thread is waiting", nc and [b for b in sent("createForumTopic") if b["name"] == "➕ New chat"])
t0 = time.time(); g = None
while time.time() - t0 < 10 and not g:
    g = next((b for b in sent() if b.get("message_thread_id") == nc and "pick one" in b.get("text", "")), None); time.sleep(0.3)
check("... with New session and Resume buttons before anything is typed", g
      and f"t:{nc}:new" in json.dumps(g) and f"t:{nc}:resume" in json.dumps(g), g)
check("... and it says running sessions have their own thread", g and "already running has its own thread" in g["text"], g)
k = len(sent("editMessageText")); tap_in(f"t:{nc}:new", nc)
check("its New session button opens the folder picker", expect("Use this folder", "editMessageText", k))
k = len(sent("editMessageText")); tap_in(f"t:{nc}:resume", nc)
check("its Resume button opens the past conversations", expect("conversation", "editMessageText", k))
before = len([b for b in sent() if "pick one" in b.get("text", "")]); time.sleep(3)
check("the buttons are not posted again while nothing happens",
      len([b for b in sent() if "pick one" in b.get("text", "")]) == before)
n = len(sent()); k = len(sent("editForumTopic")); in_thread("train the small model", nc)
m = expect("Where should this go", start=n)
check("typing in ➕ New chat asks where it should go, in that thread", m and m.get("message_thread_id") == nc, m)
check("... the thread is named after the message", expect("train the small model", "editForumTopic", k))
nc2 = new_chat_id(not_this=nc)
check("... and a fresh empty ➕ New chat appears", nc2 and nc2 != nc, (nc, nc2))
k = len(sent("deleteForumTopic")); tap_in(f"t:{nc}:cancel", nc)
check("cancelling removes the used one, not the fresh one", expect(str(nc), "deleteForumTopic", k)
      and new_chat_id() == nc2)
k = len(sent("deleteForumTopic")); n = len(sent()); in_thread(f"/new {NT} claude", nc2)
m = expect("Send your PIN", start=n)
check("a command typed in ➕ New chat is answered there and does not remove it", m
      and m.get("message_thread_id") == nc2 and len(sent("deleteForumTopic")) == k, m)
in_thread("0000", nc2); expect("Nothing was started", start=n)
k = len(sent("deleteForumTopic")); say_and_expect("/topics off", "Topics are off")
check("/topics off takes the empty thread away", expect(str(nc2), "deleteForumTopic", k))
subprocess.run(["tmux", "kill-session", "-t", "=ab-newthread"], env=ENV, capture_output=True)

print("--- threads are on by default")
def kv_clear(*keys):
    d = _sql.connect(T + "/tg.db"); d.executemany("delete from kv where k=?", [(x,) for x in keys]); d.commit(); d.close()
P.terminate(); P.wait(); kv_clear("topics", "topics_setup")
ENV["AB_TG_TOPICS_DEFAULT"] = "1"; n = len(sent()); k = len(sent("setMySettings")); P = bridge()
check("a fresh bridge switches threads on by itself, and says so once", expect("every session now has its own thread", start=n, secs=15)
      and [b for b in sent("setMySettings")[k:] if b.get("has_topics_enabled") is True])
check("/topics off still wins", say_and_expect("/topics off", "Topics are off"))
P.terminate(); P.wait(); kv_clear("topics_setup"); n = len(sent()); k = len(sent("setMySettings")); P = bridge(); time.sleep(4)
check("... also after a restart", not expect("every session now has its own thread", start=n, secs=1)
      and not [b for b in sent("setMySettings")[k:] if b.get("has_topics_enabled") is True])
ENV["AB_TG_TOPICS_DEFAULT"] = "0"
P.terminate(); P.wait(); P = bridge()

print("--- /end and /exit from the phone")
def alive(name): return subprocess.run(["tmux", "has-session", "-t", f"=ab-{name}"], env=ENV, capture_output=True).returncode == 0
if alive("proj-one"):
    m = say_and_expect("/end proj-one", r"End this claude session")
    z = re.search(r"z:([0-9a-f]{4}):c", json.dumps(m or {}))
    check("/end asks first, with End and Keep buttons", z and "claude --resume" in m["text"], m)
    if z:
        k = len(sent("editMessageText")); tap(f"z:{z[1]}:c", message_id=90)
        check("Keep: session still running", expect("Kept proj-one", "editMessageText", k) and alive("proj-one"))
        k = len(sent("answerCallbackQuery")); tap(f"z:{z[1]}:e", message_id=90)
        check("used End button expired, nothing ended", expect("expired", "answerCallbackQuery", k) and alive("proj-one"))
    msg("/use proj-one")
    m = say_and_expect("/exit", r"proj-one.{0,6}End this")
    z = re.search(r"z:([0-9a-f]{4}):e", json.dumps(m or {}))
    check("/exit alone asks about the active session", z, m)
    if z:
        k = len(sent("editMessageText")); tap(f"z:{z[1]}:e", message_id=91)
        check("End tap: session closed, naming its agent", expect(r"Ended proj-one \(claude\)", "editMessageText", k) and not alive("proj-one"))
        check("no active session after ending it", say_and_expect("/status", r"No active session|No session"))
check("/end of a missing session", say_and_expect("/end nosuch", "No session nosuch"))
subprocess.run(["tmux", "kill-session", "-t", "=ab-proj-one"], capture_output=True, env=ENV)
shutil.rmtree(OUT, ignore_errors=True)

print("--- a closed terminal ends a session: the phone is told, with Resume")
CLOSED_CONV = "7d1c2a3b-0000-4000-8000-00000000c105"
SHUT_DIR = __import__("tempfile").mkdtemp(prefix="ab-shut-") + "/shut proj"; os.makedirs(SHUT_DIR)
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-shut", "sleep 300"], env=ENV)
hook_as("shut", "SessionStart", {"session_id": CLOSED_CONV, "source": "startup"})
n = len(sent())
hook_as("shut", "TerminalClosed", {"agent": "claude", "folder": SHUT_DIR})
time.sleep(0.5); subprocess.run(["tmux", "kill-session", "-t", "=ab-shut"], env=ENV)  # what agb does next
m = expect(r"▸ shut</b>\s+(Claude|Codex|Antigravity|session) ended.*: its terminal at the .* was closed", start=n, secs=10)
check("phone told the session ended because its terminal closed, with ↩ Resume in its folder",
      m and "rs:" in json.dumps(m.get("reply_markup")) and os.path.basename(SHUT_DIR) in json.dumps(m.get("reply_markup"), ensure_ascii=False),
      m or [b.get("text") for b in sent()[n:]])
token = re.search(r"rs:([0-9a-f]{4})", json.dumps(m.get("reply_markup") if m else {}))
n = len(sent()); tap(f"rs:{token[1] if token else '0000'}", text=m["text"] if m else "")
p = expect(r"Send your PIN to resume the Claude conversation", start=n)
check("↩ Resume asks for the PIN to resume that conversation in that folder", p and SHUT_DIR in p["text"],
      p or [b.get("text") for b in sent()[n:]] + [b.get("text") for b in sent("answerCallbackQuery")[-2:]])
k = len(sent("answerCallbackQuery")); tap(f"rs:{token[1] if token else '0000'}")
check("the button works once", expect("expired", "answerCallbackQuery", k))
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-still", "sleep 300"], env=ENV)
n = len(sent()); hook_as("still", "TerminalClosed", {"agent": "claude", "folder": SHUT_DIR})
time.sleep(4.5)
check("another terminal still shows it (session runs on): nothing said", not expect("still.*Ended", start=n, secs=0.5))
subprocess.run(["tmux", "kill-session", "-t", "=ab-still"], env=ENV)
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-hide", "sleep 300"], env=ENV)
subprocess.run([ROOT + "/.venv/bin/python", "-c", "from agentbridge.drivers import tmux; tmux.set_private('hide', True)"], env=ENV)
n = len(sent()); hook_as("hide", "TerminalClosed", {"agent": "claude", "folder": SHUT_DIR})
subprocess.run(["tmux", "kill-session", "-t", "=ab-hide"], env=ENV)
check("a private session: the phone hears nothing", not expect("hide", start=n, secs=4))

print("--- agb doctor / the bridge's health")
r = httpx.get(f"http://127.0.0.1:{HOOK}/health", timeout=10)
check("health needs the hook token", r.status_code == 403, r.status_code)
token = open(RUN + "/hook_token").read().strip()
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-dpub", "sleep 300"], env=ENV)
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-dpriv", "sleep 300"], env=ENV)
subprocess.run([ROOT + "/.venv/bin/python", "-c", "from agentbridge.drivers import tmux; tmux.set_private('dpriv', True)"], env=ENV)
h = httpx.get(f"http://127.0.0.1:{HOOK}/health", headers={"X-AB-Hook": token}, timeout=10).json()
check("health: version, this copy, which sessions the phone sees",
      h.get("version") == __import__("agentbridge").__version__ and h.get("prefix")
      and h["sessions"].get("dpub") is True and h["sessions"].get("dpriv") is False, h)
d = subprocess.run([ROOT + "/.venv/bin/agentbridge", "doctor"], env={**ENV, "AB_HOOK_PORT": str(HOOK)},
                   capture_output=True, text=True, timeout=120)
out = d.stdout + d.stderr
check("doctor: talks to the bridge, same copy", "OK    Bridge: " in out and "same copy" in out, out)
check("doctor: each session, public / private as the phone sees it",
      "Session dpub: " in out and "public" in out and "Session dpriv: " in out and "private" in out, out)
check("doctor: no bot token or chat id in its output", TOKEN not in out and str(ME) not in out, out)
check("doctor: ends with a verdict; exit 1 exactly when something FAILs",
      "Bridge service" in out and ("FAIL  " in out) == (d.returncode == 1)
      and ("problem(s) above" in out or "All good" in out), out)
for nm in ("dpub", "dpriv"):
    subprocess.run(["tmux", "kill-session", "-t", "=ab-" + nm], env=ENV)

print("--- someone working at the terminal: approvals stay there")
import pty as _pty
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-desk", "-x", "80", "-y", "20", "sleep 300"], env=ENV)
_pid, _fd = _pty.fork()
if _pid == 0:  # a terminal showing the session
    os.environ.clear(); os.environ.update({**ENV, "TERM": "xterm-256color"}); os.environ.pop("TMUX", None)
    os.execvp("tmux", ["tmux", "attach", "-t", "=ab-desk"])
for _ in range(50):
    if subprocess.run(["tmux", "display", "-p", "-t", "=ab-desk:", "#{session_attached}"], env=ENV,
                      capture_output=True, text=True).stdout.strip() == "1":
        break
    time.sleep(0.1)
POL.note_prompt(RUN, "desk")  # typed at the terminal
n = len(sent())
r = hook_event("desk", "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "rm -rf desk-local"}})
check("typed at the terminal, terminal open: no decision from the bridge (the agent asks there)",
      r.json() == {}, r.text)
check("... and nothing on the phone", not expect("desk-local", start=n, secs=2))
POL.mark_remote(RUN, "desk", "do it"); POL.note_prompt(RUN, "desk")  # this turn came from the phone
n = len(sent()); res = []
th = threading.Thread(target=lambda: res.append(hook_event("desk", "PermissionRequest",
                      {"tool_name": "Bash", "tool_input": {"command": "rm -rf desk-remote"}}, timeout=60)))
th.start()
m = expect("desk-remote", start=n)
check("a turn sent from the phone: the approval goes to the phone even with the terminal open", m, m)
aid = re.search(r"y:([0-9a-f]{4})", json.dumps(m.get("reply_markup") if m else {}))
tap(f"n:{aid[1] if aid else '0000'}"); th.join(15)
check("... and the phone's answer is used", res and res[0].json().get("decision") == "deny", res and res[0].text)
os.close(_fd); os.waitpid(_pid, 0)
POL.note_prompt(RUN, "desk")  # typed at the terminal, but no terminal shows it now (detached)
n = len(sent()); res = []
th = threading.Thread(target=lambda: res.append(hook_event("desk", "PermissionRequest",
                      {"tool_name": "Bash", "tool_input": {"command": "rm -rf desk-left"}}, timeout=60)))
th.start()
m = expect("desk-left", start=n)
check("no terminal shows it (left for the phone): the phone is asked", m, m)
aid = re.search(r"y:([0-9a-f]{4})", json.dumps(m.get("reply_markup") if m else {}))
tap(f"n:{aid[1] if aid else '0000'}"); th.join(15)
subprocess.run(["tmux", "kill-session", "-t", "=ab-desk"], env=ENV)

print("--- the conversation's name in the middle of the bar")
NAMED = "5e1f2c3d-0000-4000-8000-0000000a11ce"
proj_dir = os.path.join(T, "claude-home", "projects", "-x-named")
os.makedirs(proj_dir, exist_ok=True)
conv_file = os.path.join(proj_dir, NAMED + ".jsonl")
with open(conv_file, "w") as f:
    f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "read the work"}, "cwd": "/x/named"}) + "\n")
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-named", "sleep 300"], env=ENV)
conv_opt = lambda: subprocess.run(["tmux", "show-options", "-v", "-t", "=ab-named:", "@ab_conv"], env=ENV,
                                  capture_output=True, text=True).stdout.strip()
hook_as("named", "SessionStart", {"session_id": NAMED, "source": "startup"})
time.sleep(1.5)
with open(conv_file, "a") as f:
    f.write(json.dumps({"type": "ai-title", "aiTitle": "Read the work", "sessionId": NAMED}) + "\n")
hook_as("named", "Stop", {"session_id": NAMED, "last_assistant_message": "done"})
for _ in range(30):
    if conv_opt() == "Read the work":
        break
    time.sleep(0.2)
check("after a turn, Claude's name for the conversation is on the bar", conv_opt() == "Read the work", conv_opt())
with open(conv_file, "a") as f:
    f.write(json.dumps({"type": "custom-title", "customTitle": "Shelf #2 plan", "sessionId": NAMED}) + "\n")
hook_as("named", "Stop", {"session_id": NAMED, "last_assistant_message": "done"})
for _ in range(30):
    if conv_opt() == "Shelf ##2 plan":
        break
    time.sleep(0.2)
check("/rename wins, and the bar follows at the next turn (# kept literal)", conv_opt() == "Shelf ##2 plan", conv_opt())
subprocess.run(["tmux", "kill-session", "-t", "=ab-named"], env=ENV)

print("--- update available")
os.makedirs(T + "/bin", exist_ok=True)
open(T + "/bin/new-version", "w").write("#!/bin/sh\necho agentbridge 0.9.0\n"); os.chmod(T + "/bin/new-version", 0o755)
n = len(sent()); time.sleep(3)
check("same version on PyPI: nothing said", not expect("is available", start=n, secs=1))
PYPI[0] = "0.9.0"
m = expect(r"AgentBridge 0\.9\.0 is available", start=n, secs=8)
check("newer on PyPI: phone told, with what's new and Update now",
      m and "releases/tag/v0.9.0" in m["text"] and "upd:0.9.0" in json.dumps(m.get("reply_markup")), m)
check("what's new: up to 3 short points from the release notes, then the link",
      m and "• Faster start\n• Doctor\n• third\nMore: " in m["text"] and "fourth" not in m["text"], m)
time.sleep(4.5)
check("told once per version, not every check", len([b for b in sent()[n:] if "0.9.0 is available" in b["text"]]) == 1)
k = len(sent("answerCallbackQuery")); tap("upd:0.0.1")
check("Update now for an older version: nothing to do", expect("Already on", "answerCallbackQuery", k))
n = len(sent()); tap("upd:0.9.0")
check("Update now asks for the PIN", expect(r"Send your PIN to update AgentBridge to 0\.9\.0", start=n))
open(T + "/update-fails", "w").write("x")
msg("4826")
check("a failed update says why and how to do it by hand",
      expect(r"did not finish.*could not reach the index.*pipx upgrade agentbridge-tg", start=n, secs=15))
os.remove(T + "/update-fails")
n = len(sent()); tap("upd:0.9.0"); expect("Send your PIN", start=n); msg("4826")
done = expect(r"Updated to 0\.9\.0", start=n, secs=15)
check("PIN -> the update runs, the new version is checked", done and os.path.exists(T + "/updated.txt"), done)
check("not running as the service: asked to restart it, not exited", done and "Restart the bridge" in done["text"]
      and P.poll() is None, done)
from agentbridge import config as abconfig
abconfig.write_config({"AUTOUPDATE": "1"}); os.remove(T + "/updated.txt")
n = len(sent()); PYPI[0] = "0.9.0"  # still newer than this bridge
open(T + "/bin/new-version", "w").write("#!/bin/sh\necho agentbridge 0.9.1\n")
PYPI[0] = "0.9.1"
m = expect(r"AgentBridge 0\.9\.1 is available", start=n, secs=8)
check("automatic updates on: phone told it updates itself, no button", m and "updates itself" in m["text"]
      and "upd:" not in json.dumps(m.get("reply_markup") or {}), m)
check("... and it updates without a tap", expect(r"Updated to 0\.9\.1", start=n, secs=15) and os.path.exists(T + "/updated.txt"))
abconfig.write_config({"AUTOUPDATE": "0", "UPDATE_CHECK": "0"}); PYPI[0] = "0.9.2"; n = len(sent()); time.sleep(4.5)
check("UPDATE_CHECK=0: no checks, nothing said", not expect("0.9.2", start=n, secs=1))
abconfig.write_config({"UPDATE_CHECK": "1"})
# the bridge IS the service: after the update it says so, then exits for the service manager to restart it
open(T + "/is-service", "w").write("x"); abconfig.write_config({"AUTOUPDATE": "1"})
open(T + "/bin/new-version", "w").write("#!/bin/sh\necho agentbridge 0.9.3\n")
n = len(sent()); PYPI[0] = "0.9.3"
said = expect(r"Updated to 0\.9\.3\. The bridge restarts now", start=n, secs=15)
t0 = time.time()
while P.poll() is None and time.time() - t0 < 25:
    time.sleep(0.2)
check("as the service: says it restarts (message sent first), then exits for the service manager",
      said and P.poll() == 75, (said, P.poll()))
os.remove(T + "/is-service"); abconfig.write_config({"AUTOUPDATE": "0"}); PYPI[0] = __import__("agentbridge").__version__

print("--- restart")
P.terminate(); P.wait()
n_upd = len(UPDATES); P = bridge(); time.sleep(2)
check("still paired after restart", not os.path.exists(RUN + "/pair_code"))
n = len(sent()); time.sleep(1.5)
check("old updates not replayed", len(sent()) == n, sent()[n:])
check("works after restart", say_and_expect("/help", "/list"))

P.terminate(); P.wait()
subprocess.run(["tmux", "kill-server"], capture_output=True, env=ENV)
bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
print("bot token in bridge log:", TOKEN in open(T + "/bridge.log").read())
sys.exit(1 if bad else 0)
