#!/usr/bin/env python3
"""AgentBridge server.

Transport (AB_TRANSPORT, default telegram when TELEGRAM_BOT_TOKEN is set):
  telegram: long polls the Bot API. Outbound HTTPS only: no public port, no ngrok.
            Only one paired private chat is obeyed (TELEGRAM_CHAT_ID, or /pair).
  whatsapp: Meta Cloud API. Adds a public port with /webhook only, for ngrok.

hook port: /hook, bound to 127.0.0.1, token protected. ngrok forwards to
           localhost, so "localhost only" alone would not protect it.
"""
import asyncio
import contextvars
import hashlib
import hmac
import html
import json
import logging
import os
import sys
import re
import secrets
import sqlite3
import subprocess
import time

import httpx
from .httpserver import App, HTTPException, JSONResponse, PlainTextResponse, Request, serve as http_serve

from . import __version__, config, live, outfiles, policy, tgui, update
from .drivers import terminal as tmuxctl

MACHINE = config.MACHINE  # what phone messages call this computer
log = logging.getLogger("agentbridge")
config.load_env()
APP_SECRET = os.environ.get("WHATSAPP_APP_SECRET", "")
VERIFY_TOKEN = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
WA_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
WA_PHONE_ID = os.environ.get("WHATSAPP_PHONE_ID", "")
MY_NUMBER = re.sub(r"\D", "", os.environ.get("MY_WHATSAPP_NUMBER", ""))
GRAPH_BASE = os.environ.get("AB_GRAPH_BASE", "https://graph.facebook.com/v25.0")
TEMPLATE = os.environ.get("WHATSAPP_TEMPLATE", "")
TG_TOKEN = config.get_token()  # environment, then Keychain, then config.env
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TG_BASE = os.environ.get("AB_TG_BASE", "https://api.telegram.org")
TG_POLL = int(os.environ.get("AB_TG_POLL", "50"))
TG_ERROR_WAIT = float(os.environ.get("AB_TG_ERROR_WAIT", "10"))   # after a failed poll
TG_AUTH_WAIT = float(os.environ.get("AB_TG_AUTH_WAIT", "60"))     # after "bad token" (401)
TRANSPORT = os.environ.get("AB_TRANSPORT") or ("telegram" if TG_TOKEN else "whatsapp")
PAIR_TRIES = 5
PUBLIC_PORT = int(os.environ.get("AB_PUBLIC_PORT", "8787"))
HOOK_PORT = int(os.environ.get("AB_HOOK_PORT", "8788"))
RUN_DIR = config.RUN_DIR
DB_PATH = config.DB_PATH
APPROVAL_TTL = int(os.environ.get("AB_APPROVAL_TTL", "600"))
MAX_MESSAGE_AGE = 300
WINDOW_24H = 23.5 * 3600
LOG_CAP = 3000
BODY_CAP = 3800

DB = None
HOOK_TOKEN = ""
WAITERS = {}
WAKE = asyncio.Event()
SCHEMA = """
create table if not exists sessions(name text primary key, cwd text, last_event text, last_t real);
create table if not exists events(id integer primary key, t real, session text, event text, detail text);
create table if not exists outbox(id integer primary key, body text, status text default 'queued',
    attempts integer default 0, next_try real default 0, last_error text, created real);
create table if not exists approvals(id text primary key, session text, tool text, digest text,
    expires real, status text default 'pending', created real);
create table if not exists seen_msg_ids(id text primary key, t real);
create table if not exists queued(id integer primary key, session text, body text);
create table if not exists kv(k text primary key, v text);
create table if not exists msg_sessions(message_id integer primary key, session text, t real);
create table if not exists cards(message_id integer primary key, approval text, html text, done integer default 0);
create table if not exists pages(id text primary key, header text, parts text, t real);
create table if not exists topics(session text primary key, thread integer, name text);
"""

REDACTIONS = [
    (re.compile(r"\b(sk|pk|rk)[-_][A-Za-z0-9_-]{16,}"), "[key]"),
    (re.compile(r"\b(ghp|gho|ghs|ghu)_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"), "[key]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[key]"),
    (re.compile(r"\bxox[a-z]-[A-Za-z0-9-]{10,}"), "[key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+"), "[jwt]"),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"(?im)^(\s*(?:export\s+)?[A-Z][A-Z0-9_]*\s*=\s*).+$"), r"\1[redacted]"),
    (re.compile(r"(?i)\b([\w-]*(?:key|token|secret|passw(?:or)?d|pwd)[\w-]*\s*[=:]\s*)\S+"), r"\1[redacted]"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "[hex]"),
]
BLOB = re.compile(r"[A-Za-z0-9+/_=-]{32,}")


def _blob(m):
    """Long random-looking strings are secrets; long paths are not. Judge each path segment:
    32+ chars mixing digits, upper and lower case looks like a key."""
    def secret(seg):
        return (len(seg) >= 32 and re.search(r"\d", seg) and re.search(r"[a-z]", seg)
                and re.search(r"[A-Z]", seg))
    return "/".join("[blob]" if secret(seg) else seg for seg in m.group(0).split("/"))


def redact(text):
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return BLOB.sub(_blob, text)


# ---- long replies and formatting ---------------------------------------------

PART = 3300      # raw characters per Telegram message; HTML escaping needs headroom below 4096
MAX_PARTS = 4    # longer than this: first part + the whole reply as a file


def split_message(text, limit=PART):
    """Cut at paragraph, then line, then word breaks. A code block cut in two is closed at
    the end of one part and reopened at the start of the next, so each part renders alone."""
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n ")
    parts.append(text)
    out, reopen = [], None
    for part in parts:
        if reopen is not None:
            part = reopen + "\n" + part
        fences = re.findall(r"^\s*```(\S*)", part, re.M)
        if len(fences) % 2:
            part, reopen = part + "\n```", "```" + fences[-1]
        else:
            reopen = None
        out.append(part)
    return out


md_to_html = tgui.md_to_html
MAX_PAGES = 12   # Telegram: a long reply is one message with ◀ ▶; longer than this is a file too


def page_buttons(page_id, i, total):
    row = []
    if i > 0:
        row.append({"text": "◀", "callback_data": f"pg:{page_id}:{i - 1}"})
    row.append({"text": f"{i + 1} / {total}", "callback_data": f"pg:{page_id}:{i}"})
    if i < total - 1:
        row.append({"text": "▶", "callback_data": f"pg:{page_id}:{i + 1}"})
    return [row]


def say_done(session, text):
    """A finished reply on Telegram: one message, headed by the conversation's name and how long
    it took, answering the message that started it. More than one part: pages, turned in place."""
    text = redact((text or "").strip()) or "(no text)"
    turn = take_turn(session)
    agent = AGENT_NAMES.get(tmuxctl.agent(session), "")
    seconds = time.time() - turn["t"] if turn.get("t") else None
    header = tgui.reply_header(session, redact(session_title(session)), agent, seconds)
    parts = split_message(text)
    meta = {"header": header, "reply_to": turn.get("message_id")}
    buttons = menu_row() or None
    if len(parts) > MAX_PAGES:
        say_doc(f"{session}-reply-{time.strftime('%H%M%S')}.md", text, f"[{session}] full reply")
        parts = parts[:1]
    elif len(parts) > 1:
        page_id = secrets.token_hex(4)
        DB.execute("delete from pages where t < ?", (time.time() - 7 * 86400,))
        DB.execute("insert into pages values(?,?,?,?)", (page_id, header, json.dumps(parts), time.time()))
        buttons = page_buttons(page_id, 0, len(parts)) + menu_row()
    say(f"[{session}] {parts[0]}", buttons=buttons, fmt="done", meta=meta)


async def page_tap(client, chat, q, page_id, i):
    row = DB.execute("select * from pages where id=?", (page_id,)).fetchone()
    parts = json.loads(row["parts"]) if row else []
    message = q.get("message") or {}
    if not row or not 0 <= i < len(parts) or not message.get("message_id"):
        return await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"],
                             text="This reply is too old to page through.")
    await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"])
    markup = {"inline_keyboard": page_buttons(page_id, i, len(parts)) + menu_row()}
    ok = await tg_call(client, "editMessageText", chat_id=chat, message_id=message["message_id"],
                       text=row["header"] + "\n\n" + md_to_html(parts[i]), parse_mode="HTML",
                       link_preview_options={"is_disabled": True}, reply_markup=markup)
    if not ok:  # formatting refused: the text matters more
        await tg_call(client, "editMessageText", chat_id=chat, message_id=message["message_id"],
                      text=parts[i], reply_markup=markup)


def say_reply(session, label, text):
    """Claude's whole reply, never cut. Redacted BEFORE splitting, so no secret is ever
    split across two parts where neither half would match."""
    text = redact((text or "").strip()) or "(no text)"
    parts = split_message(text)
    if len(parts) > MAX_PARTS:
        say(f"[{session}] {label} (long reply: start below, full text in the file):\n{parts[0]}", fmt="md")
        say_doc(f"{session}-reply-{time.strftime('%H%M%S')}.md", text, f"[{session}] full reply")
        return
    for i, part in enumerate(parts, 1):
        count = f" ({i}/{len(parts)})" if len(parts) > 1 else ""
        say(f"[{session}] {label}{count}:\n{part}", fmt="md")


def tail(text, n):
    return text if len(text) <= n else "…" + text[-n:]


def kv_get(key, default=""):
    row = DB.execute("select v from kv where k=?", (key,)).fetchone()
    return row["v"] if row else default


def kv_set(key, value):
    DB.execute("insert into kv values(?,?) on conflict(k) do update set v=excluded.v", (key, str(value)))


def note(text):
    """A status event (sent, ended, locked...): one silent italic line on Telegram."""
    say(text, fmt="note")


def say(text, buttons=None, fmt=None, card=None, meta=None):
    """Queue a message. buttons: rows of {"text", "callback_data"}; Telegram only.
    fmt="md": render Markdown on Telegram, falling back to plain text. fmt="note": silent italic.
    fmt="mono": text, then a monospace block after tgui.MONO. fmt="done": a finished reply.
    card: the approval this message asks about; the message is closed when the approval is."""
    if THREAD.get() and not HEADER.match(text):
        meta = {**(meta or {}), "thread": THREAD.get()}
    DB.execute("insert into outbox(body, buttons, fmt, card, meta, created) values(?,?,?,?,?,?)",
               (redact(text)[:BODY_CAP], json.dumps(buttons) if buttons else None, fmt, card,
                json.dumps(meta) if meta else None, time.time()))
    WAKE.set()


def say_doc(filename, text, caption):
    """Queue a file (Telegram). Text must already be redacted."""
    DB.execute("insert into outbox(body, kind, filename, caption, created) values(?,?,?,?,?)",
               (text, "doc", filename, caption, time.time()))
    WAKE.set()


def describe(tool, tool_input):
    if tool_input.get("command"):  # Bash, PowerShell, ...: show the command, not the raw JSON
        return tool_input["command"]
    return tool_input.get("file_path") or tool_input.get("notebook_path") or json.dumps(tool_input)


# ---- one topic per session ------------------------------------------------------------
# Optional (/topics on). Telegram can split the private chat with a bot into topics; each shared
# session then gets its own: its messages are sent there, and what is typed there goes to it.
# A topic is made the first time a session has something to say. Whenever Telegram refuses a
# topic (deleted, topics switched off) the message goes to the main chat instead: never lost.

TOPIC_LOCK = asyncio.Lock()
# A thread the person opened with Telegram's New Chat, not tied to a session yet: {thread: first message}.
# While an update from such a thread is handled, THREAD is that thread, so the answers (folder
# picker, PIN question) appear in it; tasks started from there inherit it.
LOOSE = {}
THREAD = contextvars.ContextVar("thread", default=None)
FIRST_TASK = {}  # session -> the message that opened its thread, sent once the agent is ready


def thread_of_update(message):
    thread = (message or {}).get("message_thread_id")
    if thread and is_new_chat(thread) and topics_on():
        NEW_CHAT_BUMP["busy"] = time.time() + 180  # the person is in it: leave its messages alone
        kv_set("newchat_msg", "")  # the buttons may turn into a picker now: never delete that
        LOOSE.setdefault(thread, "")  # a command typed there (/new ...) keeps the thread for its session
    return thread if thread and (thread in LOOSE or session_of_topic(message)) else None


# Telegram's own "New Chat" tab shows every message of every thread, so it never looks new. The
# bot keeps one really empty thread instead; once it is used, the next empty one is made.
NEW_CHAT = "➕ New chat"
NEW_CHAT_RETRY = {"at": 0.0}
# Telegram orders threads by their newest message and bots cannot pin one. So after another thread
# gets a message, the New chat buttons are posted again (silently) and the old ones removed.
NEW_CHAT_BUMP = {"at": 0.0, "busy": 0.0}
NEW_CHAT_QUIET = float(os.environ.get("AB_TG_NEWCHAT_QUIET", "3"))


def new_chat_behind(thread):
    if thread and not is_new_chat(thread):
        NEW_CHAT_BUMP["at"] = time.time() + NEW_CHAT_QUIET


async def new_chat_loop():
    async with httpx.AsyncClient(timeout=15) as client:
        while True:
            await asyncio.sleep(0.5)
            now = time.time()
            if not NEW_CHAT_BUMP["at"] or now < max(NEW_CHAT_BUMP["at"], NEW_CHAT_BUMP["busy"]):
                continue
            NEW_CHAT_BUMP["at"] = 0.0
            thread = kv_get("newchat_thread")
            if not thread or not topics_on() or not tg_chat():
                continue
            old = kv_get("newchat_msg")
            kv_set("newchat_greeted", "")
            if await greet_new_chat(client, int(thread)) and old:
                await tg_call(client, "deleteMessage", chat_id=tg_chat(), message_id=int(old))


def is_new_chat(thread):
    return str(thread) == kv_get("newchat_thread")


def new_chat_used(thread):
    if is_new_chat(thread):
        kv_set("newchat_thread", "")
        NEW_CHAT_RETRY["at"] = 0.0
        NEW_CHAT_BUMP["busy"] = 0.0


async def greet_new_chat(client, thread):
    """The buttons are there before anything is typed: an empty thread says nothing about what to do."""
    if kv_get("newchat_greeted") == str(thread):
        return True
    r = await tg_call(client, "sendMessage", chat_id=tg_chat(), message_thread_id=thread,
                      disable_notification=True,
                      text="Start something new here. A session that is already running has its own "
                           "thread in the list.\nType your task, or pick one:",
                      reply_markup={"inline_keyboard": [
                          [{"text": "🆕 New session", "callback_data": f"t:{thread}:new", "style": "primary"}],
                          [{"text": "↩ Resume a past one", "callback_data": f"t:{thread}:resume"}]]})
    if r:
        kv_set("newchat_greeted", thread)
        kv_set("newchat_msg", (r.get("result") or {}).get("message_id") or "")
    return bool(r)


def new_thread_id(r):
    """The thread of a createForumTopic answer; None when Telegram refused or sent something else."""
    result = (r or {}).get("result")
    return result.get("message_thread_id") if isinstance(result, dict) else None


async def ensure_new_chat(client):
    if not topics_on() or time.time() < NEW_CHAT_RETRY["at"]:
        return
    if kv_get("newchat_thread"):
        if not await greet_new_chat(client, int(kv_get("newchat_thread"))):
            NEW_CHAT_RETRY["at"] = time.time() + 300
        return
    NEW_CHAT_RETRY["at"] = time.time() + 300  # if Telegram refuses, not on every poll
    r = await tg_call(client, "createForumTopic", chat_id=tg_chat(), name=NEW_CHAT)
    thread = new_thread_id(r)
    if thread:
        kv_set("newchat_thread", thread)
        NEW_CHAT_RETRY["at"] = 0.0
        await greet_new_chat(client, thread)


def menu_row():
    """Telegram draws no Menu button inside a thread, so replies there carry one."""
    return [[{"text": "☰ Menu", "callback_data": "menu:-"}]] if topics_on() else []


async def menu_tap(client, q):
    session = session_of_topic(q.get("message"))
    if not session or session not in tmuxctl.shared_names():
        return await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"],
                             text="This session is not running any more.")
    await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"])
    text, rows = session_view(session)
    say(text, buttons=rows)


async def offer_thread(client, message, text):
    """The first message in a new thread: ask what it should become."""
    thread = message["message_thread_id"]
    if is_new_chat(thread):  # it is a chat now: name it after the message, make the next empty one
        await tg_call(client, "editForumTopic", chat_id=tg_chat(), message_thread_id=thread,
                      name=history_one(redact(text), 60))
        new_chat_used(thread)
    LOOSE[thread] = text
    for old in list(LOOSE)[:-20]:
        LOOSE.pop(old, None)
    THREAD.set(thread)

    def b(label, action, **more):
        return [{"text": label, "callback_data": f"t:{thread}:{action}", **more}]
    rows = [b("🆕 New session", "new", style="primary"), b("↩ Resume a past one", "resume")]
    for name in tmuxctl.shared_names()[:6]:
        title = session_title(name)
        rows.append(b("💬 Send to " + history_one(f"{name} · {title}" if title else name, 38), f"s:{name}"))
    rows.append(b("✖ Cancel", "cancel"))
    preview = text if len(text) <= 300 else text[:300] + "…"
    say(f"Where should this go?\n“{preview}”", buttons=rows)


def bind_thread(session):
    """A session started from a new thread takes that thread as its own."""
    thread = THREAD.get()
    if not thread or thread not in LOOSE:
        return
    text = LOOSE.pop(thread)
    new_chat_used(thread)
    DB.execute("delete from topics where thread=?", (thread,))
    DB.execute("insert or replace into topics values(?,?,'')", (session, thread))  # '': renamed on first send
    if text:
        FIRST_TASK[session] = text


async def send_to_running(client, name):
    """The new thread's message was meant for a session that already exists: it goes there."""
    thread = THREAD.get()
    text = LOOSE.pop(thread, "")
    new_chat_used(thread)
    THREAD.set(None)
    kv_set("active", name)
    await tg_call(client, "deleteForumTopic", chat_id=tg_chat(), message_thread_id=thread)
    if text:
        await handle_text(text, target=name)


async def thread_tap(client, chat, q, thread, action):
    message = q.get("message") or {}
    if thread not in LOOSE:
        return await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"],
                             text="This is out of date. Send your message again.")
    THREAD.set(thread)
    if action.startswith("s:") and action[2:] not in tmuxctl.shared_names():
        return await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=f"{action[2:]} is gone.")
    await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"])
    if action.startswith("s:"):
        return await send_to_running(client, action[2:])
    if action == "cancel":
        LOOSE.pop(thread, None)
        THREAD.set(None)
        return await tg_call(client, "deleteForumTopic", chat_id=chat, message_thread_id=thread)
    if action == "resume":
        pid = new_picker(os.path.expanduser("~"), "claude")
        await asyncio.to_thread(open_history, pid, "claude", True)
    else:
        pid = new_picker("" if sys.platform == "win32" else os.path.expanduser("~"))
    text, rows = picker_view(pid)
    if message.get("message_id"):
        await tg_call(client, "editMessageText", chat_id=chat, message_id=message["message_id"],
                      text=text, reply_markup={"inline_keyboard": rows})


async def topics_default(client):
    """Threads are on unless the person turned them off. Tried once; a bot that Telegram won't
    switch stays in one chat."""
    if kv_get("topics") == "0" or kv_get("topics_setup") == "2" or os.environ.get("AB_TG_TOPICS_DEFAULT") == "0":
        return
    ok = await tg_call(client, "setMySettings", has_topics_enabled=True)
    if ok:
        await tg_call(client, "setMySettings", allows_users_to_create_topics=False)  # we make ➕ New chat
    elif kv_get("topics") != "1":
        me = ((await tg_call(client, "getMe") or {}).get("result") or {})
        if not me.get("has_topics_enabled"):
            return
    kv_set("topics_setup", "2")
    if kv_get("topics") != "1":
        kv_set("topics", "1")
        say(f"New: every session now has its own thread in this chat. Open one and type, or open {NEW_CHAT} "
            "to start something. Prefer one chat? /topics")
        for name in tmuxctl.shared_names():
            note(f"[{name}] Type here to talk to this session.")


def topics_on():
    return TRANSPORT == "telegram" and kv_get("topics") == "1"


def thread_of(session):
    """For calls that may go to a session's topic if it already has one."""
    if not session or not topics_on():
        return {}
    row = DB.execute("select thread from topics where session=?", (session,)).fetchone()
    return {"message_thread_id": row["thread"]} if row else {}


def session_of_topic(message):
    thread = message.get("message_thread_id")
    if not thread or not topics_on():
        return None
    row = DB.execute("select session from topics where thread=?", (thread,)).fetchone()
    return row["session"] if row else None


def topic_name(session):
    title = redact(session_title(session))
    return (f"{session} · {title}" if title else session)[:128]  # name first: Telegram cuts the end


async def ensure_topic(client, session):
    """-> {"message_thread_id": n} for a shared session, creating or renaming its topic; else {}."""
    if not session or not topics_on() or session not in tmuxctl.shared_names():
        return thread_of(session)
    async with TOPIC_LOCK:
        name = topic_name(session)
        row = DB.execute("select * from topics where session=?", (session,)).fetchone()
        if row:
            if row["name"] != name and await tg_call(client, "editForumTopic", chat_id=tg_chat(),
                                                     message_thread_id=row["thread"], name=name):
                DB.execute("update topics set name=? where session=?", (name, session))
            return {"message_thread_id": row["thread"]}
        r = await tg_call(client, "createForumTopic", chat_id=tg_chat(), name=name)
        thread = new_thread_id(r)
        if not thread:
            log.warning("could not create a topic for %s; using the main chat", session)
            return {}
        DB.execute("insert or replace into topics values(?,?,?)", (session, thread, name))
        return {"message_thread_id": thread}


# Telegram's own notices about threads and pins arrive as messages. They are not from the person.
SERVICE_KEYS = ("forum_topic_created", "forum_topic_edited", "forum_topic_closed", "forum_topic_reopened",
                "general_forum_topic_hidden", "general_forum_topic_unhidden", "pinned_message")


async def drop_loose_topic(client, message, text):
    """With topics on, Telegram can make a thread out of a command ("/topics on"). A thread that
    belongs to no session and was made by a command is removed once the command has run."""
    thread = message.get("message_thread_id")
    if not thread or not message.get("is_topic_message") or not text.startswith("/"):
        return
    if thread in LOOSE or DB.execute("select 1 from topics where thread=?", (thread,)).fetchone():
        return
    await tg_call(client, "deleteForumTopic", chat_id=tg_chat(), message_thread_id=thread)


def topic_refused(r, session):
    """True if a send failed because its topic is unusable; the mapping is then forgotten."""
    if r.status_code != 400 or not re.search(r"message thread|topic", r.text, re.I):
        return False
    DB.execute("delete from topics where session=?", (session,))
    return True


async def topics_command(rest):
    want = rest.lower()
    if want not in ("on", "off"):
        on = topics_on()
        return say(f"Topics are {'on' if on else 'off'}. With topics, every session has its own thread in this "
                   f"chat: open one and type, or open {NEW_CHAT} to start something.",
                   buttons=[[{"text": "✓ On" if on else "On", "callback_data": "tp:on"},
                             {"text": "Off" if on else "✓ Off", "callback_data": "tp:off"}]])
    async with httpx.AsyncClient(timeout=15) as client:
        ok = await tg_call(client, "setMySettings", has_topics_enabled=want == "on")
        if want == "on":
            await tg_call(client, "setMySettings", allows_users_to_create_topics=False)  # we make ➕ New chat
        me = ((await tg_call(client, "getMe") or {}).get("result") or {})
    if kv_get("newchat_thread"):  # off: it goes. on: a fresh one, in case the old one was deleted
        async with httpx.AsyncClient(timeout=15) as client:
            await tg_call(client, "deleteForumTopic", chat_id=tg_chat(), message_thread_id=int(kv_get("newchat_thread")))
        kv_set("newchat_thread", "")
    NEW_CHAT_RETRY["at"] = 0.0
    if want == "off":
        kv_set("topics", "0")
        return note("Topics are off. Everything comes to this chat again.")
    if not ok and not me.get("has_topics_enabled"):
        return say("Telegram did not let me switch topics on. Do it once in @BotFather "
                   "(open its app, pick this bot, turn on Threaded Mode), then send /topics on again.")
    kv_set("topics", "1")
    say("Topics are on. Each session has its own thread: open it and type to talk to that session. "
        "A new session gets one when it first says something.\nIf you don't see threads, close and "
        "reopen this chat, and update Telegram. /topics off undoes this.")
    for name in tmuxctl.shared_names():  # a first line in each makes its thread now
        note(f"[{name}] Type here to talk to this session.")


# ---- outbox -----------------------------------------------------------------

def whatsapp_payload(body):
    base = {"messaging_product": "whatsapp", "to": MY_NUMBER}
    last = float(kv_get("last_inbound", "0"))
    if TEMPLATE and time.time() - last > WINDOW_24H:
        param = re.sub(r"\s+", " ", body)[:900]
        return {**base, "type": "template", "template": {
            "name": TEMPLATE, "language": {"code": "en_US"},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": param}]}]}}
    return {**base, "type": "text", "text": {"body": body}}


async def send_whatsapp(client, row):
    text = row["body"] if row["kind"] != "doc" else f"{row['caption']}: too long for the chat, see the {MACHINE}."
    r = await client.post(f"{GRAPH_BASE}/{WA_PHONE_ID}/messages", json=whatsapp_payload(text),
                          headers={"Authorization": f"Bearer {WA_TOKEN}"})
    return r, None


def tg_url(method):
    return f"{TG_BASE}/bot{TG_TOKEN}/{method}"


def tg_chat():
    return TG_CHAT or kv_get("tg_chat")


async def tg_call(client, method, **body):
    """Best-effort direct call (pairing replies, button answers). Never raises."""
    try:
        r = await client.post(tg_url(method), json=body)
        return r.json() if r.status_code < 300 else None
    except (httpx.HTTPError, ValueError):
        return None


FILE_TIMEOUT = httpx.Timeout(180, connect=15)  # a 50 MB upload on a slow line
FILE_TRIES = 3


async def send_file(client, row):
    """One file an agent made (kind "file": body = its path). Read only now, so what is sent is
    what is there; a file that may not go, is gone, or that Telegram will not take is dropped
    with one line saying where it is, and never holds up the messages behind it."""
    owner = HEADER.match(row["caption"] or "")
    owner = owner[1] if owner else None
    name = row["filename"] or "file"

    def give_up(why):
        note(f"[{owner}] Could not send {name}: {why}. It is on the {MACHINE}: {row['body']}")
        return httpx.Response(400), None

    data, hidden, why = await asyncio.to_thread(outfiles.read_for_phone, row["body"], redact)
    if data is None:
        return give_up(why)
    caption = (row["caption"] or "") + (" · secrets hidden" if hidden else "")
    where = await ensure_topic(client, owner)
    methods = [("sendDocument", "document")]
    if outfiles.is_photo(name, len(data)):
        methods.insert(0, ("sendPhoto", "photo"))  # refused (odd shape, not really a picture): as a file
    try:
        for method, field in methods:
            for attempt in (where, {}):
                r = await client.post(tg_url(method), timeout=FILE_TIMEOUT,
                                      data={"chat_id": tg_chat(), "caption": caption[:1024],
                                            **{k: str(v) for k, v in attempt.items()}},
                                      files={field: (name, data)})
                if not attempt or not topic_refused(r, owner):
                    break
            if r.status_code != 400:
                break
    except httpx.HTTPError:
        if row["attempts"] + 1 >= FILE_TRIES:
            return give_up("the upload failed")
        raise
    if r.status_code < 300:
        if owner:
            remember_message(r, owner)
        return r, None
    if r.status_code == 429:
        try:
            return r, float(r.json().get("parameters", {}).get("retry_after", 5))
        except (ValueError, AttributeError):
            return r, 5
    if r.status_code in (400, 413) or row["attempts"] + 1 >= FILE_TRIES:
        return give_up("Telegram did not take it" if r.status_code in (400, 413) else "the upload failed")
    return r, None


async def send_telegram(client, row):
    if row["kind"] == "file":
        return await send_file(client, row)
    if row["kind"] == "doc":
        owner = HEADER.match(row["caption"] or "")
        owner = owner[1] if owner else None
        where = await ensure_topic(client, owner)
        for attempt in (where, {}):
            r = await client.post(tg_url("sendDocument"),
                                  data={"chat_id": tg_chat(), "caption": row["caption"] or "",
                                        **{k: str(v) for k, v in attempt.items()}},
                                  files={"document": (row["filename"], row["body"].encode(), "text/markdown")})
            if not attempt or not topic_refused(r, owner):
                break
        return r, None
    meta = json.loads(row["meta"]) if row["meta"] else {}
    session, rendered, plain = render(row["body"] or "(empty)", row["fmt"], meta)
    body = {"chat_id": tg_chat(), "text": plain, "disable_web_page_preview": True}
    if row["fmt"] == "note":
        body["disable_notification"] = True
    if meta.get("reply_to"):
        body["reply_parameters"] = {"message_id": meta["reply_to"], "allow_sending_without_reply": True}
    if row["buttons"]:
        body["reply_markup"] = {"inline_keyboard": json.loads(row["buttons"])}
    body.update(await ensure_topic(client, session))
    if meta.get("thread") and "message_thread_id" not in body:
        body["message_thread_id"] = meta["thread"]
    r = None
    if len(rendered) <= 4096:
        r = await client.post(tg_url("sendMessage"), json={**body, "text": rendered, "parse_mode": "HTML"})
        if "message_thread_id" in body and topic_refused(r, session):
            body.pop("message_thread_id")
            r = await client.post(tg_url("sendMessage"), json={**body, "text": rendered, "parse_mode": "HTML"})
        if r.status_code < 300:
            new_chat_behind(body.get("message_thread_id"))
        if r.status_code == 400:
            log.info("outbox %s: Telegram refused the formatting, sending plain text", row["id"])
            r = None
    if r is None:
        r = await client.post(tg_url("sendMessage"), json=body)
        if "message_thread_id" in body and topic_refused(r, session):
            body.pop("message_thread_id")
            r = await client.post(tg_url("sendMessage"), json=body)
    if session and r.status_code < 300:
        remember_message(r, session)
    if row["card"] and r.status_code < 300:
        remember_card(r, row["card"], rendered)
    retry_after = None
    if r.status_code == 429:
        try:
            retry_after = float(r.json().get("parameters", {}).get("retry_after", 5))
        except ValueError:
            retry_after = 5
    return r, retry_after


HEADER = re.compile(r"^\[([a-z0-9][a-z0-9_-]{0,30})\] ?")


def render(text, fmt, meta=None):
    """Internal text says "[name] ..."; Telegram shows a bold "▸ name" header (or, for a status
    note, one italic line; for a finished reply, meta's header). Returns (session, html, plain
    fallback)."""
    m = HEADER.match(text)
    session = m[1] if m else None
    rest = text[m.end():] if m else text
    esc = lambda t: html.escape(t, quote=False)
    if fmt == "note":
        who = f"▸ {session} · " if session else ""
        return session, f"<i>{esc(who + rest)}</i>", who + rest
    if fmt == "done":
        header = (meta or {}).get("header", "")
        plain = html.unescape(re.sub(r"<[^>]+>", "", header))
        return session, header + "\n\n" + tgui.folded(rest), plain + "\n\n" + rest
    if fmt == "mono":
        body, rest = tgui.with_mono(rest), rest.replace(tgui.MONO, "\n")
    else:
        body = md_to_html(rest) if fmt == "md" else esc(rest)
    if session:
        return session, f"<b>▸ {esc(session)}</b>  {body}", f"▸ {session}  {rest}"
    return session, body, rest


def remember_message(r, session):
    """Which session a sent message belongs to, so a reply to it reaches that session."""
    try:
        message_id = r.json()["result"]["message_id"]
    except (ValueError, KeyError, TypeError):
        return
    DB.execute("insert or replace into msg_sessions values(?,?,?)", (message_id, session, time.time()))


def session_of_reply(replied):
    if replied.get("message_id"):
        row = DB.execute("select session from msg_sessions where message_id=?", (replied["message_id"],)).fetchone()
        if row:
            return row["session"]
    m = re.match(r"(?:\[|▸ )([a-z0-9][a-z0-9_-]{0,30})", replied.get("text", ""))
    return m[1] if m else None


async def wait_wake(delay):
    WAKE.clear()
    try:
        await asyncio.wait_for(WAKE.wait(), min(delay, 5))
    except asyncio.TimeoutError:
        pass


async def outbox_loop():
    send = send_telegram if TRANSPORT == "telegram" else send_whatsapp
    async with httpx.AsyncClient(timeout=15) as client:
        while True:
            if TRANSPORT == "telegram" and not tg_chat():
                await wait_wake(5)  # nobody paired yet: hold messages until someone is
                continue
            row = DB.execute("select * from outbox where status='queued' order by id limit 1").fetchone()
            delay = row["next_try"] - time.time() if row else 5
            if delay > 0:
                await wait_wake(delay)
                continue
            retry_after, permanent = None, False
            try:
                r, retry_after = await send(client, row)
                error = None if r.status_code < 300 else f"http {r.status_code}"
                # 400 = the message itself is bad; retrying would block the queue forever.
                # 401/403/429/5xx can recover (new token, unblocked bot), so they retry.
                permanent = r.status_code == 400
            except httpx.HTTPError as e:
                error = type(e).__name__
            if error and permanent:
                log.warning("outbox %s rejected: %s; dropped", row["id"], error)
                DB.execute("update outbox set status='failed', last_error=? where id=?", (error, row["id"]))
            elif error:
                attempts = row["attempts"] + 1
                log.warning("outbox %s failed: %s (attempt %s)", row["id"], error, attempts)
                wait = retry_after if retry_after else min(300, 2 ** attempts)
                DB.execute("update outbox set attempts=?, next_try=?, last_error=? where id=?",
                           (attempts, time.time() + wait, error, row["id"]))
            else:
                DB.execute("update outbox set status='sent' where id=?", (row["id"],))


# ---- approvals --------------------------------------------------------------
# On Telegram a request is a card: when it is answered anywhere, expires or is cancelled, that
# same message says so and loses its buttons, instead of a second message arriving.

def remember_card(r, approval_id, rendered):
    try:
        message_id = r.json()["result"]["message_id"]
    except (ValueError, KeyError, TypeError):
        return
    DB.execute("insert or replace into cards values(?,?,?,0)", (message_id, approval_id, rendered))
    WAKE.set()


async def settle_cards(client):
    rows = DB.execute("select c.*, a.status, a.tool from cards c join approvals a on a.id = c.approval "
                      "where c.done = 0 and a.status != 'pending'").fetchall()
    for row in rows:
        if row["tool"] == "AskUserQuestion" and row["status"] == "answered":
            DB.execute("update cards set done=1 where message_id=?", (row["message_id"],))
            continue  # each question already shows the answer that was tapped
        line = tgui.CARD_DONE.get(row["status"], row["status"]).format(machine=MACHINE)
        if tmuxctl.is_private(session_of_approval(row["approval"])):
            line = "🔒 Closed: that session was made private"
        r = await client.post(tg_url("editMessageText"), json={
            "chat_id": tg_chat(), "message_id": row["message_id"], "parse_mode": "HTML",
            "text": row["html"] + "\n\n<i>" + html.escape(line, quote=False) + "</i>"})
        if r.status_code < 300 or r.status_code == 400:  # 400: deleted, or already says this
            DB.execute("update cards set done=1 where message_id=?", (row["message_id"],))


def session_of_approval(approval_id):
    row = DB.execute("select session from approvals where id=?", (approval_id,)).fetchone()
    return row["session"] if row else ""


async def card_loop():
    async with httpx.AsyncClient(timeout=15) as client:
        while True:
            try:
                if tg_chat():
                    await settle_cards(client)
            except httpx.HTTPError:
                pass  # offline: next round
            except Exception:
                log.exception("closing an approval card failed")
            await asyncio.sleep(0.7)


def approval_closed(text, as_note=False):
    """An approval or question ended without the phone. Telegram shows it on the card itself."""
    if TRANSPORT != "telegram":
        (note if as_note else say)(text)


def ask_approval(session, approval_id, tool, tool_input, plain):
    """The Allow / Deny message. plain: the WhatsApp wording, answered by typing."""
    if TRANSPORT != "telegram":
        return say(f"[{session}] {plain}\n\nReply: y {approval_id}  or  n {approval_id}  ({APPROVAL_TTL // 60} min)")
    who = AGENT_NAMES.get(tmuxctl.agent(session), "the agent") if session in tmuxctl.names() else "the agent"
    question, path, detail = tgui.approval_parts(who, tool, tool_input)
    text = f"[{session}] 🔐 {question}" + (f"\n{path}" if path else "") + tgui.MONO + detail
    say(text, fmt="mono", card=approval_id,
        buttons=[[{"text": "Allow", "callback_data": f"y:{approval_id}", "style": "success"},
                  {"text": "Deny", "callback_data": f"n:{approval_id}", "style": "danger"}]])


def close_approval(approval_id, status):
    """Atomic, so an approval can only ever be used once."""
    return DB.execute("update approvals set status=? where id=? and status='pending'",
                      (status, approval_id)).rowcount == 1


def digest_of(session, tool, tool_input):
    if tool == "AskUserQuestion":  # PostToolUse adds "answers"; match on the questions alone
        tool_input = {k: v for k, v in tool_input.items() if k != "answers"}
    blob = json.dumps([session, tool, tool_input], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def new_approval(session, tool, tool_input):
    approval_id = secrets.token_hex(2)
    while DB.execute("select 1 from approvals where id=?", (approval_id,)).fetchone():
        approval_id = secrets.token_hex(2)
    digest = digest_of(session, tool, tool_input)
    now = time.time()
    DB.execute("insert into approvals(id, session, tool, digest, expires, created) values(?,?,?,?,?,?)",
               (approval_id, session, tool, digest, now + APPROVAL_TTL, now))
    future = asyncio.get_running_loop().create_future()
    WAITERS[approval_id] = (future, digest)
    return approval_id, future, now


async def await_decision(request, session, approval_id, future, started, what):
    """Wait for the phone. Ends early, with no decision, if the Mac answers or cancels, the
    session is made private, or it expires; no decision always means Claude asks at the Mac."""
    try:
        while True:
            await asyncio.wait({future}, timeout=1)
            if future.done():
                return future.result()
            if await request.is_disconnected():
                if close_approval(approval_id, "closed"):
                    approval_closed(f"[{session}] {what} {approval_id} closed at the {MACHINE}.")
                return None
            if tmuxctl.is_private(session):
                if close_approval(approval_id, "closed"):
                    approval_closed(f"{what} {approval_id} closed: that session was made private.")
                return None
            if time.time() >= started + APPROVAL_TTL:
                if close_approval(approval_id, "expired"):
                    approval_closed(f"[{session}] {what} {approval_id} expired. Nothing was decided; "
                                    f"it is still waiting at the {MACHINE}.")
                return None
    finally:
        WAITERS.pop(approval_id, None)
        QUIZZES.pop(approval_id, None)
        if TEXT_WAIT.get("quiz") == approval_id:
            TEXT_WAIT.clear()


# ---- Claude's questions (AskUserQuestion) -------------------------------------
# Verified on 2.1.332: answering PermissionRequest with allow + updatedInput.answers
# ({question text: label, or "A, B" for multi-select, or any typed text}) answers the
# question; the same question shows at the Mac meanwhile, and whichever answers first wins.

QUIZZES = {}     # approval id -> {"session", "questions", "answers", "current", "picked"}
TEXT_WAIT = {}   # {"quiz": id, "qi": n} while the phone is typing its own answer


def quiz_keyboard(quiz_id, qi):
    quiz = QUIZZES[quiz_id]
    q = quiz["questions"][qi]
    multi = q.get("multiSelect")
    rows = []
    for oi, option in enumerate(q.get("options", [])):
        mark = ("☑ " if oi in quiz["picked"] else "☐ ") if multi else ""
        rows.append([{"text": (mark + option.get("label", "?"))[:60], "callback_data": f"q:{quiz_id}:{qi}:{oi}"}])
    last = [{"text": "✏️ Type my own", "callback_data": f"q:{quiz_id}:{qi}:t"}]
    if multi:
        last.append({"text": "✅ Submit", "callback_data": f"q:{quiz_id}:{qi}:s"})
    rows.append(last)
    return rows


def send_question(quiz_id):
    quiz = QUIZZES[quiz_id]
    qi, questions = quiz["current"], quiz["questions"]
    q = questions[qi]
    count = f" {qi + 1}/{len(questions)}" if len(questions) > 1 else ""
    header = f" · {q['header']}" if q.get("header") else ""
    lines = [f"[{quiz['session']}] ❓ Question{count}{header}", q.get("question", "")]
    if q.get("multiSelect"):
        lines.append("(pick one or more, then Submit)")
    described = [f"• {o.get('label')}: {o.get('description')}" for o in q.get("options", []) if o.get("description")]
    if described:
        lines += [""] + described
    quiz["picked"] = set()
    say("\n".join(lines), buttons=quiz_keyboard(quiz_id, qi), card=quiz_id)


def record_answer(quiz_id, answer):
    """Store the answer to the current question; ask the next one or hand all answers to Claude."""
    quiz = QUIZZES[quiz_id]
    q = quiz["questions"][quiz["current"]]
    quiz["answers"][q.get("question", "")] = answer
    quiz["current"] += 1
    if quiz["current"] < len(quiz["questions"]):
        send_question(quiz_id)
        return "Recorded."
    if not close_approval(quiz_id, "answered"):
        return "This question is no longer waiting."
    waiter = WAITERS.get(quiz_id)
    if waiter and not waiter[0].done():
        waiter[0].set_result({"answers": dict(quiz["answers"])})
    return "Sent to Claude."


async def wait_for_answers(request, session, tool_input):
    questions = tool_input.get("questions") or []
    if not questions or TRANSPORT != "telegram":
        say(f"[{session}] Claude has a question. Answer it at the {MACHINE}.")
        return None
    quiz_id, future, started = new_approval(session, "AskUserQuestion", tool_input)
    QUIZZES[quiz_id] = {"session": session, "questions": questions, "answers": {}, "current": 0, "picked": set()}
    send_question(quiz_id)
    result = await await_decision(request, session, quiz_id, future, started, "Question")
    if isinstance(result, dict):
        return {"decision": "allow", "updated_input": {**tool_input, "answers": result["answers"]}}
    return {"decision": None}


def at_terminal(session, payload=None):
    """Someone is working at the computer: a terminal shows the session and this turn was typed
    there. Approvals and questions then stay at the terminal, as without AgentBridge. A turn sent
    from the phone, or a session no terminal shows (left for the phone), still asks the phone."""
    attached = getattr(tmuxctl, "attached", None)
    if not attached:
        return False
    try:
        if not attached(session):
            return False
        last = (payload or {}).get("last_user_input") if tmuxctl.agent(session) == "agy" else None
        return not policy.turn_is_remote(RUN_DIR, session, last)
    except Exception:  # not sure: ask the phone too, as before
        return False


async def wait_for_approval(request, session, payload):
    tool = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    if tool == "AskUserQuestion":
        return await wait_for_answers(request, session, tool_input)
    approval_id, future, started = new_approval(session, tool, tool_input)
    ask_approval(session, approval_id, tool, tool_input, f"Allow {tool}?\n{tail(describe(tool, tool_input), 1200)}")
    return {"decision": await await_decision(request, session, approval_id, future, started, "Approval")}


# ---- agy permission prompts (screen based) -------------------------------------
# agy has no PermissionRequest hook, so its prompts are read off the screen. A key is only
# sent after re-checking that the very same prompt is still showing.

AGY_OPEN = {}      # session -> (approval id, command shown in the prompt)
AGY_ANSWERED = {}  # session -> (command, time): agy takes a moment to redraw after our key


async def agy_watch_loop():
    while True:
        await asyncio.sleep(2)
        try:
            check_unlocks()
        except Exception:
            log.exception("unlock check failed")
        try:
            for name in tmuxctl.shared_names():
                if tmuxctl.agent(name) == "agy":
                    await agy_check(name)
        except Exception:
            log.exception("agy watch failed")


async def agy_check(name):
    command = await asyncio.to_thread(tmuxctl.agy_prompt, name)
    current = AGY_OPEN.get(name)
    if current and current[1] == command:
        return
    if current:  # prompt gone (answered at the Mac) or replaced by another one
        AGY_OPEN.pop(name, None)
        if close_approval(current[0], "terminal"):
            approval_closed(f"[{name}] Approval {current[0]} was answered at the {MACHINE}.", as_note=True)
        waiter = WAITERS.get(current[0])
        if waiter and not waiter[0].done():
            waiter[0].set_result(None)
    if command is None:
        return
    if await asyncio.to_thread(at_terminal, name):
        return  # typed at the terminal and someone is there: agy asks there only
    done = AGY_ANSWERED.get(name)
    if done and done[0] == command and time.time() - done[1] < 6:
        return
    approval_id, future, started = new_approval(name, "AgyPrompt", {"command": command})
    AGY_OPEN[name] = (approval_id, command)
    ask_approval(name, approval_id, "AgyPrompt", {"command": command}, f"Allow command?\n{tail(command, 1200)}")
    asyncio.create_task(agy_act(name, approval_id, future, started, command))


async def agy_act(name, approval_id, future, started, command):
    try:
        while not future.done():
            await asyncio.wait({future}, timeout=1)
            if future.done():
                break
            if tmuxctl.is_private(name):
                if close_approval(approval_id, "closed"):
                    approval_closed(f"Approval {approval_id} closed: that session was made private.")
                return
            if time.time() >= started + APPROVAL_TTL:
                if close_approval(approval_id, "expired"):
                    approval_closed(f"[{name}] Approval {approval_id} expired. Nothing was decided; "
                                    f"it is still waiting at the {MACHINE}.")
                return
        decision = future.result()
        if decision not in ("allow", "deny"):
            return
        if await asyncio.to_thread(tmuxctl.agy_prompt, name) != command:
            say(f"[{name}] That prompt is no longer on screen, so no key was pressed.")
            return
        AGY_OPEN.pop(name, None)  # our own key closes the prompt: not "answered at the Mac"
        AGY_ANSWERED[name] = (command, time.time())
        if not await asyncio.to_thread(tmuxctl.agy_answer, name, decision == "allow"):
            say(f"[{name}] Could not confirm the Allow option was selected, so nothing was pressed.")
    finally:
        WAITERS.pop(approval_id, None)


def answer_approval(approval_id, allow):
    row = DB.execute("select * from approvals where id=?", (approval_id,)).fetchone()
    if not row:
        return f"No approval {approval_id}."
    if row["tool"] == "AskUserQuestion":
        return f"{approval_id} is one of Claude's questions: answer it with its buttons."
    if row["status"] != "pending":
        return f"Approval {approval_id} is already {row['status']}."
    if time.time() >= row["expires"]:
        close_approval(approval_id, "expired")
        return f"Approval {approval_id} has expired."
    waiter = WAITERS.get(approval_id)
    if not waiter or waiter[1] != row["digest"]:
        close_approval(approval_id, "closed")
        return f"Approval {approval_id} is no longer waiting."
    if not close_approval(approval_id, "allowed" if allow else "denied"):
        return f"Approval {approval_id} is already closed."
    waiter[0].set_result("allow" if allow else "deny")
    return f"{'Allowed' if allow else 'Denied'} {approval_id}."


def settle_at_terminal(session, payload):
    digest = digest_of(session, payload.get("tool_name", ""), payload.get("tool_input") or {})
    rows = DB.execute("select id, tool from approvals where session=? and digest=? and status='pending'",
                      (session, digest)).fetchall()
    for row in rows:
        if close_approval(row["id"], "terminal"):
            waiter = WAITERS.get(row["id"])
            if waiter and not waiter[0].done():
                waiter[0].set_result(None)
            what = "Question" if row["tool"] == "AskUserQuestion" else "Approval"
            approval_closed(f"[{session}] {what} {row['id']} was answered at the {MACHINE}.", as_note=True)


# ---- hook port --------------------------------------------------------------

TURNS = {}  # session -> {"t": when the running turn began, "message_id": the phone message that began it}


def take_turn(session):
    return TURNS.pop(session, {})

hook_app = App()


async def deliver_queued(session):
    await asyncio.sleep(2.5)
    if tmuxctl.state(session) != "idle" or tmuxctl.is_private(session):
        return
    row = DB.execute("select * from queued where session=? order by id limit 1", (session,)).fetchone()
    if row:
        DB.execute("delete from queued where id=?", (row["id"],))
        await send_prompt(session, row["body"], "Delivered queued message.")


CONV_NAMES = {}  # session -> the conversation name last put on its bar


async def show_conversation_name(session, conversation=None):
    """Put the conversation's name (Claude's session name: /rename, else its own title) in the
    middle of the bar. It exists after the first turn, so this runs at the start and after every
    turn; until then the bar shows the session's name."""
    conversation = conversation or kv_get(f"conv:{session}")
    if not conversation:
        return
    from . import history
    try:
        agent, folder = tmuxctl.agent(session), tmuxctl.folder(session)
        title = await asyncio.to_thread(history.title_of, agent, str(conversation), folder)
    except Exception:
        log.exception("reading the conversation name of %s failed", session)
        return
    title = " ".join(title.split())
    title = title if len(title) <= 40 else title[:39].rstrip() + "…"
    if title and CONV_NAMES.get(session) != title:
        CONV_NAMES[session] = title
        await asyncio.to_thread(tmuxctl.set_conv_name, session, title)


def session_title(session):
    """The conversation's name of a session (/rename, else its own title), "" before the first turn."""
    if CONV_NAMES.get(session):
        return CONV_NAMES[session]
    conversation = kv_get(f"conv:{session}")
    if not conversation:
        return ""
    from . import history
    try:
        title = " ".join(history.title_of(tmuxctl.agent(session), str(conversation), tmuxctl.folder(session)).split())
    except Exception:
        log.exception("reading the conversation name of %s failed", session)
        return ""
    if title:
        CONV_NAMES[session] = title if len(title) <= 40 else title[:39].rstrip() + "…"
    return CONV_NAMES.get(session, "")


@hook_app.get("/health")
async def health(request: Request):
    """For `agb doctor`: which copy of AgentBridge is running, and which sessions the phone sees."""
    if not hmac.compare_digest(request.headers.get("x-ab-hook", ""), HOOK_TOKEN):
        raise HTTPException(403)
    shared = set(await asyncio.to_thread(tmuxctl.shared_names))
    return {"version": __version__, "pid": os.getpid(), "prefix": os.path.realpath(sys.prefix),
            "transport": TRANSPORT, "sessions": {name: name in shared for name in await asyncio.to_thread(tmuxctl.names)}}


CITATION = re.compile(r':{1,2}codex-file-citation\{[^{}\n]*?path="([^"\n]+)"[^{}\n]*\}')


def plain_citations(text):
    """Codex ends a reply with :codex-file-citation{path="..." ...}; its own screen shows only the
    file's name there, and so does the phone."""
    return CITATION.sub(lambda m: re.split(r"[/\\]", m.group(1).rstrip("/\\"))[-1] or m.group(1), text)


@hook_app.post("/hook")
async def hook(request: Request):
    if not hmac.compare_digest(request.headers.get("x-ab-hook", ""), HOOK_TOKEN):
        raise HTTPException(403)
    data = await request.json()
    session, event, payload = data["session"], data["event"], data.get("payload") or {}
    if isinstance(payload.get("last_assistant_message"), str):
        payload["last_assistant_message"] = plain_citations(payload["last_assistant_message"])
    now = time.time()
    DB.execute("insert into sessions values(?,?,?,?) on conflict(name) do update set "
               "cwd=coalesce(excluded.cwd, cwd), last_event=excluded.last_event, last_t=excluded.last_t",
               (session, payload.get("cwd"), event, now))
    DB.execute("insert into events(t, session, event, detail) values(?,?,?,?)",
               (now, session, event, payload.get("tool_name")))

    if event in ("SessionStart", "Stop") and getattr(tmuxctl, "set_conv_name", None):
        asyncio.create_task(show_conversation_name(session, payload.get("session_id")))
    if tmuxctl.is_private(session):
        # Private: the phone hears nothing and decides nothing. A permission prompt simply
        # stays at the terminal (no decision = Claude asks there, as if the bridge were off).
        if event in ("Stop", "StopFailure"):
            made_files(session, payload, None, False)  # what it made while private never follows a later reply
        return {}
    if event == "TerminalClosed":  # from the terminal itself (agb), not from the agent
        asyncio.create_task(terminal_closed(session, payload, kv_get(f"conv:{session}")))
        return {}
    if event == "UserPromptSubmit":
        if now - TURNS.get(session, {}).get("t", 0) > 60:  # not the phone message that was just typed in
            TURNS[session] = {"t": now}
    if event in ("SessionStart", "UserPromptSubmit") and payload.get("session_id"):
        note_conversation(session, str(payload["session_id"]), event)
    if payload.get("session_id") and session in WORKING:
        WORKING[session]["conversation"] = str(payload["session_id"])  # agy names it here only
    if event == "PermissionRequest":
        if await asyncio.to_thread(at_terminal, session, payload):
            return {}  # no decision: the agent asks at the terminal, where the person is
        return await wait_for_approval(request, session, payload)
    if event == "PostToolUse":
        settle_at_terminal(session, payload)
        note_made(session, payload)
        entry = WORKING.get(session)
        line = live.step(payload.get("tool_name", ""), payload.get("tool_input"))
        if entry and line:
            entry["steps"] = (entry["steps"] + [redact(line)])[-STEPS_SHOWN:]
    elif event == "Stop":
        finish_working(session)
        began, heard = TURNS.get(session, {}).get("t"), hears(session, payload)
        if heard:
            if TRANSPORT == "telegram":
                say_done(session, payload.get("last_assistant_message"))
            else:
                say_reply(session, "Done", payload.get("last_assistant_message"))
        take_turn(session)
        made_files(session, payload, began, heard)  # after the reply, so they arrive under it
        asyncio.create_task(deliver_queued(session))
    elif event == "StopFailure":
        finish_working(session)
        made_files(session, payload, None, False)
        if hears(session, payload):
            say(f"[{session}] Error: {payload.get('error', 'unknown')}\n"
                f"{tail(payload.get('last_assistant_message') or '', 300)}")
    elif event == "Unlocked":
        what = describe(payload.get("tool_name", ""), payload.get("tool_input") or {})
        say(f"[{session}] ⚠ Ran under unlock ({payload.get('reason')}):\n{tail(what, 400)}")
    elif event == "Blocked":
        what = describe(payload.get("tool_name", ""), payload.get("tool_input") or {})
        say(f"[{session}] Blocked ({payload.get('reason')}):\n{tail(what, 400)}\n"
            f"This can only be done at the {MACHINE}.")
    elif event == "Notification":
        if payload.get("notification_type") not in ("permission_prompt", "idle_prompt") and watching(session):
            say(f"[{session}] {payload.get('message', 'Waiting for you.')}")
    elif event == "SessionEnd":
        finish_working(session)
        made_files(session, payload, None, False)
        LAST_STOP.pop(session, None)
        DB.execute("delete from kv where k=?", (f"conv:{session}",))
        CONV_NAMES.pop(session, None)
        if watching(session):
            note(f"[{session}] Session ended ({payload.get('reason', 'unknown')}).")
    return {}


# ---- one conversation open twice -----------------------------------------------------
# Resuming a conversation that another bridged session already has open (e.g. the phone started
# it, then `claude -r` at the terminal picked it too) gives two processes on one conversation:
# the phone keeps typing into one while the terminal shows the other. The hooks name the
# conversation (session_id), so the bridge notices, moves the phone to the newest copy (the one
# just opened) and offers to end the old one.

def note_conversation(session, conversation, event):
    key = f"conv:{session}"
    before = kv_get(key)
    kv_set(key, conversation)
    if event != "SessionStart" and before == conversation:
        return
    agent = tmuxctl.agent(session)
    twins = [n for n in tmuxctl.shared_names()
             if n != session and kv_get(f"conv:{n}") == conversation and tmuxctl.agent(n) == agent]
    if not twins:
        return
    active = kv_get("active")
    moved = active in twins or not active
    if moved:
        kv_set("active", session)
    who = AGENT_NAMES.get(agent, agent)
    say(f"[{session}] ⚠ This {who} conversation is also open in {', '.join(twins)}. Two copies of one "
        f"conversation each get only some of the messages."
        + (f"\nYour messages now go to {session} (the one just opened)." if moved else "")
        + "\nEnd the old copy below, or keep both.")
    for twin in twins:
        end_command(twin)


# ---- files the agent made --------------------------------------------------------------
# Telegram only. When a turn ends and its reply goes to the phone (a phone turn, or a watched
# session), the files the agent made in that turn follow it: pictures, PDFs, documents, archives,
# sound and video by themselves; anything else it wrote (code, text) behind one button. How they
# are found and what is never sent: outfiles.py. Off with `agb files off` (SEND_FILES=0).

MADE = {}         # session -> {"t": the turn's first tool call, "named": [paths], "scratch": folder}
LAST_STOP = {}    # session -> when its last turn ended (a turn's start, when no prompt hook said)
FILE_OFFERS = {}  # id -> {"session", "files", "t"}: files behind a "Send" button
OFFER_TTL = 24 * 3600


def files_on():
    return TRANSPORT == "telegram" and config.read_config().get("SEND_FILES", "1") != "0"


def note_made(session, payload):
    """PostToolUse: remember what this tool call wrote, or may have (resolved against the folder
    the agent was in at that moment)."""
    entry = MADE.setdefault(session, {"t": time.time(), "named": [], "scratch": ""})
    cwd = payload.get("cwd") or ""
    entry["scratch"] = payload.get("scratchpad_dir") or entry["scratch"]
    if len(entry["named"]) >= outfiles.MAX_NAMED:
        return
    try:
        for raw in outfiles.paths_in_tool(payload.get("tool_name", ""), payload.get("tool_input")):
            raw = os.path.expanduser(raw)
            entry["named"].append(raw if os.path.isabs(raw) or not cwd else os.path.join(cwd, raw))
    except Exception:
        log.exception("reading the files of a tool call failed (%s)", session)


def made_files(session, payload, began, heard):
    """The turn is over. heard: its reply went to the phone, so its files go too."""
    entry = MADE.pop(session, None) or {}
    before, LAST_STOP[session] = LAST_STOP.get(session), time.time()
    # collect() allows a second of slack for coarse file times; the last turn's end is exact, and
    # nothing from before it may come along (it may have been a private turn)
    since = began or (before + 1 if before else None) or (entry["t"] - 60 if entry else None)
    if not heard or not since or not files_on():
        return
    reply = payload.get("last_assistant_message") or ""
    named = entry.get("named", []) + outfiles.paths_in_text(reply)
    asyncio.create_task(send_made(session, named, payload.get("cwd"), entry.get("scratch"), since, reply))


def say_file(session, f):
    """Queue one file for the phone; it is read when its turn in the outbox comes."""
    DB.execute("insert into outbox(body, kind, filename, caption, created) values(?,?,?,?,?)",
               (f["path"], "file", re.sub(r"[\x00-\x1f]", "", f["name"])[-120:] or "file",
                redact(f"[{session}] {f['name']} · {outfiles.size_text(f['size'])}"), time.time()))
    WAKE.set()


async def send_made(session, named, cwd, scratch, since, reply=None):
    try:
        cwd = cwd or await asyncio.to_thread(tmuxctl.folder, session)
        send, offer, too_big, left_out = await asyncio.to_thread(
            outfiles.collect, named, [cwd, scratch], cwd, since, reply)
        if await asyncio.to_thread(tmuxctl.is_private, session):
            return  # made private while we looked
    except Exception:
        log.exception("looking for the files %s made failed", session)
        return
    for f in send:
        say_file(session, f)
    lines, buttons = [], None
    if offer:
        for old in [k for k, v in FILE_OFFERS.items() if time.time() - v["t"] > OFFER_TTL]:
            FILE_OFFERS.pop(old, None)
        offer_id = secrets.token_hex(4)
        FILE_OFFERS[offer_id] = {"session": session, "files": offer, "t": time.time()}
        names = ", ".join(f["name"] for f in offer[:6]) + (f" and {len(offer) - 6} more" if len(offer) > 6 else "")
        lines.append(f"📎 {'Also changed' if send else 'Files changed'}: {names}")
        label = "📎 Send it" if len(offer) == 1 else f"📎 Send all {len(offer)}"
        buttons = [[{"text": label, "callback_data": f"fl:{offer_id}"}]]
    if left_out:
        lines.append(f"{left_out} more changed; they are on the {MACHINE}.")
    for f in too_big:
        lines.append(f"Too big for Telegram (over 50 MB): {f['name']} ({outfiles.size_text(f['size'])})")
    if lines:
        say(f"[{session}] " + "\n".join(lines), buttons=buttons, fmt="note")


def files_tap(offer_id):
    """The "Send" button under a list of changed files -> (toast, line for the message)."""
    offer = FILE_OFFERS.pop(offer_id, None)
    if not offer or time.time() - offer["t"] > OFFER_TTL:
        return "This list is too old. Ask the agent for the file again.", None
    if offer["session"] not in tmuxctl.shared_names():
        return f"{offer['session']} is gone or private.", None
    for f in offer["files"]:
        say_file(offer["session"], f)
    count = len(offer["files"])
    return "Sending", f"Sending {count} file{'s' if count != 1 else ''}"


# ---- watch mode ---------------------------------------------------------------
# The phone is quiet by default: a session's replies and notices arrive only while it is
# watched (/watch <name>, or /watch all for everything). Always delivered regardless: the
# reply to anything sent from the phone, approvals, Claude's questions, command answers.

def watched_set():
    try:
        return set(json.loads(kv_get("watched", "[]")))
    except ValueError:
        return set()


def watching(session):
    return kv_get("watch_all") == "1" or session in watched_set()


def hears(session, payload):
    """Send this session's reply? Watched, or this turn was started from the phone."""
    if watching(session):
        return True
    try:
        last = payload.get("last_user_input") if tmuxctl.agent(session) == "agy" else None
        return policy.turn_is_remote(RUN_DIR, session, last)
    except Exception:
        return True


def watch_command(command, rest):
    names = tmuxctl.shared_names()
    if command == "/watching":
        if kv_get("watch_all") == "1":
            return "Watching all sessions (every reply comes here). /unwatch all to go quiet."
        live = sorted(watched_set() & set(names))
        return ("Watching: " + ", ".join(live) if live else "Watching nothing: the phone is quiet.") + \
            "\nYou still always get replies to what you send, approvals and questions."
    target = rest or active_session()
    on = command == "/watch"
    if target == "all":
        kv_set("watch_all", "1" if on else "0")
        if not on:
            kv_set("watched", "[]")
        return ("👁 Watching all sessions: every reply comes here." if on else
                "🔕 Quiet: replies only for what you send from here, plus approvals and questions.")
    if not target or target not in names:
        return f"No session {target or '(none given)'}. /list shows them."
    current = watched_set()
    current = current | {target} if on else current - {target}
    kv_set("watched", json.dumps(sorted(current)))
    if not on and kv_get("watch_all") == "1":
        kv_set("watch_all", "0")
        kv_set("watched", json.dumps(sorted(set(names) - {target})))
    return (f"👁 Watching {target}: its replies come here until /unwatch {target}." if on else
            f"🔕 Stopped watching {target}.")


# ---- emergency unlock -------------------------------------------------------------
# PIN set only at the Mac (agb pin). /unlock <name> [minutes] -> the bot asks for the PIN, the
# PIN message is deleted from the chat, and phone turns in that session skip the block list
# (except policy.NEVER_UNLOCKED) until /lock or the time runs out.

PIN_WAIT = {}           # {"session", "minutes", "t"} or {"start": (agent, folder, resume), "t"} while the bot waits for the PIN
PIN_TRIES, PIN_PAUSE = 3, 15 * 60
LOCK_NOTICE = set()     # sessions whose unlock we already announced as active


def pin_blocked():
    """Why the PIN cannot be asked for now (no PIN, too many wrong ones), or None."""
    if not os.path.exists(policy.pin_path(RUN_DIR)):
        return f"No PIN is set. Set one at the {MACHINE} first: agb pin"
    if kv_get("pin_disabled") == "1":
        return f"PIN actions are switched off after too many wrong PINs. Run  agb pin  at the {MACHINE} to turn them back on."
    if time.time() < float(kv_get("pin_paused_until", "0") or 0):
        return "Too many wrong PINs: PIN actions are paused for a while. Try again later."
    return None


def unlock_command(command, rest):
    words = rest.split()
    if command == "/lock":
        target = words[0] if words else active_session()
        targets = tmuxctl.names() if target == "all" else [target] if target else []
        closed = [t for t in targets if relock(t)]
        return "🔒 Locked " + ", ".join(closed) + "." if closed else "Nothing was unlocked."
    blocked = pin_blocked()
    if blocked:
        return blocked
    target = words[0] if words and not words[0].isdigit() else active_session()
    minutes = next((int(w) for w in words if w.isdigit()), 15)
    if not target or target not in tmuxctl.shared_names():
        return f"No session {target or '(none given)'}. /list shows them."
    minutes = max(1, min(minutes, policy.UNLOCK_MAX_MIN))
    PIN_WAIT.clear()
    PIN_WAIT.update(session=target, minutes=minutes, t=time.time())
    return (f"🔑 Send your PIN to unlock {target} for {minutes} min. "
            "The message is deleted right away. (Waiting 2 min.)")


def relock(session):
    path = policy.unlock_path(RUN_DIR, session)
    LOCK_NOTICE.discard(session)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def looks_like_pin(text):
    return 4 <= len(text) <= 32 and " " not in text and not text.startswith("/") \
        and os.path.exists(policy.pin_path(RUN_DIR)) \
        and policy.pin_ok(RUN_DIR, text)


async def delete_pin_message(client, message):
    """A PIN must not stay in the chat. Retried, and if it still cannot be deleted the person is told."""
    why = "no answer"
    for wait in (0, 1, 3):
        await asyncio.sleep(wait)
        try:
            r = await client.post(tg_url("deleteMessage"),
                                  json={"chat_id": tg_chat(), "message_id": message.get("message_id")})
        except httpx.HTTPError as exc:
            why = type(exc).__name__  # the class only: the message can hold the URL with the token
            continue
        if r.status_code < 300:
            return True
        try:
            why = f"{r.status_code} {r.json().get('description', '')}".strip()
        except ValueError:
            why = str(r.status_code)
        if "message to delete not found" in why:
            return True
    log.warning("could not delete a PIN message: %s", why)
    say(f"⚠️ I could not delete your PIN message ({why}). Please delete it yourself.")
    return False


async def take_pin(client, message, text):
    """Handle a message while waiting for the PIN, or a PIN sent by mistake. True = consumed."""
    waiting = PIN_WAIT and time.time() - PIN_WAIT.get("t", 0) < 120
    if not waiting:
        PIN_WAIT.clear()
        if looks_like_pin(text):
            await delete_pin_message(client, message)
            say("That message was your PIN, so it was deleted and NOT sent to any session.")
            return True
        return False
    await delete_pin_message(client, message)
    wait = dict(PIN_WAIT)
    PIN_WAIT.clear()
    what = "started" if wait.get("start") else "unlocked"
    if not policy.pin_ok(RUN_DIR, text.strip()):
        fails = int(kv_get("pin_fails", "0") or 0) + 1
        kv_set("pin_fails", fails)
        if fails >= 2 * PIN_TRIES:
            kv_set("pin_disabled", "1")
            say(f"Wrong PIN. Unlock is now switched off. Run  agb pin  at the {MACHINE} to turn it back on.")
        elif fails % PIN_TRIES == 0:
            kv_set("pin_paused_until", time.time() + PIN_PAUSE)
            say(f"Wrong PIN ({fails}). Unlock is paused for {PIN_PAUSE // 60} min.")
        else:
            say(f"Wrong PIN ({fails}). Nothing was {what}.")
        log.warning("wrong unlock PIN (%s)", fails)
        return True
    kv_set("pin_fails", "0")
    if wait.get("update"):
        log.warning("update from the phone approved by PIN")
        asyncio.create_task(do_update(wait["update"]))
        return True
    if wait.get("start"):
        log.warning("session start from the phone approved by PIN")
        asyncio.create_task(start_session(*wait["start"]))
        return True
    session, minutes = wait["session"], wait["minutes"]
    path = policy.unlock_path(RUN_DIR, session)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"until": time.time() + minutes * 60}, f)
    LOCK_NOTICE.add(session)
    log.warning("session %s unlocked from the phone for %s min", session, minutes)
    say(f"🔓 {session} unlocked for {minutes} min. What you send from here can now do the things the "
        f"block list normally stops (each one is reported). Settings and the bridge itself stay "
        f"protected. /lock {session} ends it now.")
    return True


def check_unlocks():
    """Announce unlocks that ran out (the hook already ignores expired ones)."""
    for session in list(LOCK_NOTICE):
        if not policy.unlocked_until(RUN_DIR, session):
            relock(session)
            note(f"[{session}] 🔒 Locked again (unlock time is up).")


# ---- pinned board ----------------------------------------------------------------
# One pinned message lists the shared sessions and is edited in place when anything changes,
# instead of new messages piling up. Edits do not notify; the pin shows once.

async def fresh_board():
    async with httpx.AsyncClient(timeout=15) as client:
        await update_board(client, force_new=True)


def board_sessions():
    """tmux part of the board (runs in a thread: no database here)."""
    return [(n, tmuxctl.state(n), tmuxctl.agent(n)) for n in tmuxctl.shared_names()]


def board_text(sessions):
    rows = []
    for n, state, agent_name in sessions:
        bits = [state]
        if agent_name != "claude":
            bits.append(agent_name)
        if watching(n):
            bits.append("👁")
        if policy.unlocked_until(RUN_DIR, n):
            bits.append("🔓 unlocked")
        rows.append(f"▸ <b>{html.escape(n)}</b> · " + " · ".join(bits))
    return "📋 <b>Sessions</b>\n" + ("\n".join(rows) if rows else "<i>none running</i>")


async def board_loop():
    async with httpx.AsyncClient(timeout=15) as client:
        while True:
            try:
                await update_board(client)
            except Exception:
                log.exception("board update failed")
            await asyncio.sleep(10)


async def update_board(client, force_new=False):
    chat = tg_chat()
    if not chat:
        return
    text = board_text(await asyncio.to_thread(board_sessions))
    board_id = kv_get("board_msg_id")
    if board_id and not force_new:
        if text == kv_get("board_text"):
            return
        try:
            r = await client.post(tg_url("editMessageText"), json={
                "chat_id": chat, "message_id": int(board_id), "text": text, "parse_mode": "HTML"})
            ok = r.status_code < 300 or "not modified" in r.text
        except httpx.HTTPError:
            return  # network trouble: try again next round, do not pin a duplicate
        if ok:
            kv_set("board_text", text)
            return
    if board_id:  # gone or replaced: unpin the old one before pinning a new board
        await tg_call(client, "unpinChatMessage", chat_id=chat, message_id=int(board_id))
    r = await tg_call(client, "sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_notification=True)
    if r and r.get("result"):
        kv_set("board_msg_id", r["result"]["message_id"])
        kv_set("board_text", text)
        await tg_call(client, "pinChatMessage", chat_id=chat, message_id=r["result"]["message_id"],
                      disable_notification=True)


BOX_ONLY = re.compile(r"[\s\u2500-\u257f\u2580-\u259f_\-=]*")  # box drawing, blocks, rules


def screen_for_phone(screen):
    """A terminal screen for /log: no lines that are only borders (input boxes draw full-width
    rules), and no runs of blank lines."""
    out = []
    for line in screen.splitlines():
        if BOX_ONLY.fullmatch(line):  # blank or border: at most one blank line in a row
            if out and out[-1]:
                out.append("")
            continue
        out.append(line.rstrip())
    return "\n".join(out).strip()


# ---- /end: close a session from the phone ---------------------------------------

ENDING = {}  # token -> {"name", "t"}: an /end waiting for its confirm tap
END_TTL = 120
RESUME_HINT = {"claude": "claude --resume", "codex": "codex resume"}


def end_command(name):
    """/end [name]: ask to close a session (the agent and its terminal). Nothing happens until
    the End button is tapped, so a stray /exit cannot throw away work."""
    live = tmuxctl.shared_names()
    words = name.split()
    now = len(words) == 2 and words[1] == "now"  # WhatsApp has no buttons: typed confirmation
    name = (words[0] if words else "") or active_session() or ""
    if not name:
        return say("Which session? /end <name>  (/list shows them)")
    if name not in live:
        return say(f"No session {name}.")
    for old in [k for k, v in ENDING.items() if time.time() - v["t"] > END_TTL]:
        ENDING.pop(old, None)
    token = secrets.token_hex(2)
    ENDING[token] = {"name": name, "t": time.time()}
    if now and TRANSPORT != "telegram":
        return asyncio.create_task(_end_now(token))
    agent, state = tmuxctl.agent(name), tmuxctl.state(name)
    busy = "\nIt is working right now: that work stops." if state not in ("idle", "gone") else ""
    resume = RESUME_HINT.get(agent)
    later = f"\nThe conversation is kept: at the {MACHINE}, {resume} in its folder brings it back." if resume else ""
    if TRANSPORT != "telegram":
        return say(f"[{name}] End this {agent} session? The agent quits and its terminal closes.{busy}{later}"
                   f"\nTo confirm, send: /end {name} now")
    return say(f"[{name}] End this {agent} session? The agent quits and its terminal closes.{busy}{later}",
               buttons=[[{"text": f"⏹ End {name}", "callback_data": f"z:{token}:e"},
                         {"text": "✖ Keep it", "callback_data": f"z:{token}:c"}]])


async def _stop_tap(client, chat, message, session, text):
    if message.get("message_id"):
        await tg_call(client, "editMessageText", chat_id=chat, message_id=message["message_id"],
                      text=(message.get("text", "") + "\n\n→ stopping…")[:4096])
    done = await stop_and_send(session, text)
    if message.get("message_id"):
        await tg_call(client, "editMessageText", chat_id=chat, message_id=message["message_id"],
                      text=(message.get("text", "") + f"\n\n→ {done}")[:4096])


async def _end_now(token):
    say(await end_tap(token, "e"))


CLOSED = {}  # token -> a session its terminal's closing ended: what ↩ Resume starts again
CLOSE_WAIT = float(os.environ.get("AB_CLOSE_WAIT", "8"))  # seconds for the session to end after
CLOSED_TTL = 24 * 3600


async def terminal_closed(session, payload, conversation):
    """A terminal showing `session` was closed. When that ended the session (no other terminal
    showed it), say so with ↩ Resume, so a session never just vanishes from the phone."""
    deadline = time.time() + CLOSE_WAIT
    while session in await asyncio.to_thread(tmuxctl.names):
        if time.time() > deadline:
            return  # still running: another terminal shows it
        await asyncio.sleep(0.25)
    finish_working(session)
    agent, folder = payload.get("agent") or "", payload.get("folder") or ""
    log.info("session %s ended: its terminal was closed", session)
    title = CONV_NAMES.get(session)
    who = AGENT_NAMES[agent].split()[0] if agent in AGENT_NAMES else "session"
    text = (f"[{session}] {who} ended" + (f" (“{title}”)" if title else "")
            + f": its terminal at the {MACHINE} was closed.")
    if agent not in AGENT_NAMES or not folder:
        return note(text)
    for old in [k for k, v in CLOSED.items() if time.time() - v["t"] > CLOSED_TTL]:
        CLOSED.pop(old, None)
    token = secrets.token_hex(2)
    CLOSED[token] = {"agent": agent, "folder": folder, "conversation": conversation, "t": time.time()}
    say(text + " The conversation is kept.",
        buttons=[[{"text": f"↩ Resume in {os.path.basename(folder.rstrip('/')) or folder}",
                   "callback_data": f"rs:{token}"}]])


def closed_tap(token):
    entry = CLOSED.pop(token, None)
    if not entry:
        return "This button expired. Use /resume or /new."
    conversation = entry["conversation"]
    title = ""
    if conversation:
        from . import history
        try:
            title = next((c["title"] for c in history.conversations(entry["agent"], entry["folder"])
                          if c["id"] == conversation), "")
        except Exception:  # an unreadable history must not stop the resume
            title = ""
    ask_pin_to_start(entry["agent"], entry["folder"], conversation or True, title or "the conversation")
    return "Send your PIN"


async def end_tap(token, choice):
    entry = ENDING.pop(token, None)
    if not entry or time.time() - entry["t"] > END_TTL:
        return "This question expired. Send /end again."
    name = entry["name"]
    if choice == "c":
        return f"Kept {name}."
    if name not in tmuxctl.shared_names():
        return f"{name} is already gone."
    agent_was = tmuxctl.agent(name)
    try:
        await asyncio.to_thread(tmuxctl.kill, name)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("ending %s failed: %s", name, exc)
        return f"Could not end {name}: {exc}"
    STARTING.pop(name, None)
    if kv_get("active") == name:
        kv_set("active", "")
    log.info("session %s ended from the phone", name)
    return f"Ended {name}" + (f" ({agent_was})." if agent_was else ".")


# ---- /new: start a session from the phone -------------------------------------

AGENT_NAMES = {"claude": "Claude", "codex": "Codex", "agy": "agy (Antigravity)"}
RESUME_WORDS = ("resume", "continue", "last")  # /new <folder> claude resume
HPAGE = 8  # past conversations per page
PICKERS = {}   # id -> {"path", "dirs", "page", "agent"}: one folder browser or agent picker message
STARTING = {}  # session name -> deadline: only a session the phone just started may get "Enter"
NAME_WAIT = {}  # {"pid", "t"} while the bot waits for a new folder's name (➕ New folder)
PAGE = 20
NAME_WAIT_SECS = 120


def drives():
    import string
    return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.isdir(f"{letter}:\\")]


def list_dirs(path):
    """Folder names in path (hidden ones left out), or the drive list on Windows for ""."""
    if not path:
        return drives()
    with os.scandir(path) as entries:
        names = [e.name for e in entries if not e.name.startswith((".", "$"))
                 and e.is_dir(follow_symlinks=True)]
    return sorted(names, key=str.lower)


def parent(path):
    up = os.path.dirname(path.rstrip("\\/")) if path else ""
    if sys.platform == "win32" and path and os.path.splitdrive(path)[1] in ("\\", "/", ""):
        return ""  # above C:\ comes the drive list
    return up or path


def can_make_folder_in(path):
    """New folders from the phone: only inside the home folder, never in AgentBridge's own."""
    if not path:
        return False
    from . import cli
    real, home = os.path.realpath(path), os.path.realpath(os.path.expanduser("~"))
    try:
        inside = os.path.commonpath([real, home]) == home
    except ValueError:  # other drive on Windows
        inside = False
    return inside and not cli.inside_bridge(real)


def folder_name_problem(name):
    if not name or len(name) > 100:
        return "Use a name of 1 to 100 characters."
    if name.startswith(".") or any(c in name for c in '/\\\0<>:"|?*') or name != name.strip():
        return "Use a plain name: no / \\ : * ? \" < > |, no leading dot or spaces around it."
    return None


def new_picker(path, agent=None):
    for old in list(PICKERS)[:-5]:  # keep the last few, so old buttons say "expired"
        PICKERS.pop(old, None)
    pid = secrets.token_hex(2)
    PICKERS[pid] = {"path": path, "dirs": [], "page": 0, "agent": agent}
    return pid


def picker_view(pid):
    """(text, keyboard) of a picker: folders to open, or the agent choice once a folder is chosen."""
    p = PICKERS[pid]
    shown = p["path"] or "Drives"
    if p.get("history") is not None:
        return history_view(pid)
    if p.get("choosing"):
        rows = [[{"text": f"🆕 {label}", "callback_data": f"f:{pid}:a:{name}"},
                 {"text": f"↩ Resume {label.split()[0]}", "callback_data": f"f:{pid}:r:{name}"}]
                for name, label in AGENT_NAMES.items()]
        rows.append([{"text": "◀ Back", "callback_data": f"f:{pid}:back"}])
        return (f"📂 {shown}\nWhich agent should start here? 🆕 = new conversation, "
                "↩ = continue the last one", rows)
    try:
        p["dirs"] = list_dirs(p["path"])
        problem = ""
    except OSError as exc:
        p["dirs"], problem = [], f"\n(Cannot open this folder: {exc.strerror or exc})"
    pages = max(1, -(-len(p["dirs"]) // PAGE))
    p["page"] = min(p["page"], pages - 1)
    first = p["page"] * PAGE
    buttons = [{"text": ("💽 " if not p["path"] else "📁 ") + (name if len(name) <= 28 else name[:27] + "…"),
                "callback_data": f"f:{pid}:d{first + i}"} for i, name in enumerate(p["dirs"][first:first + PAGE])]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    nav = []
    if p["path"] and parent(p["path"]) != p["path"]:
        nav.append({"text": "⬆ Up", "callback_data": f"f:{pid}:up"})
    if p["page"] > 0:
        nav.append({"text": "◀ Prev", "callback_data": f"f:{pid}:p{p['page'] - 1}"})
    if p["page"] < pages - 1:
        nav.append({"text": "More ▶", "callback_data": f"f:{pid}:p{p['page'] + 1}"})
    if nav:
        rows.append(nav)
    if p["path"]:
        last = [{"text": "✅ Use this folder", "callback_data": f"f:{pid}:use"}]
        if can_make_folder_in(p["path"]):
            last.append({"text": "➕ New folder", "callback_data": f"f:{pid}:mk"})
        rows.append(last)
    count = f"{len(p['dirs'])} folders" + (f", page {p['page'] + 1}/{pages}" if pages > 1 else "")
    return f"📂 {shown}\n{count}. Tap a folder to open it, use this one, or make a new one.{problem}", rows


def ago(when):
    secs = max(0, time.time() - when)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} ago" if unit != "d" or secs < 7 * 86400 else \
                time.strftime("%b %d", time.localtime(when))
    return "just now"


def live_here(agent, folder):
    """Bridged sessions already running this agent in this folder (a 2nd copy of a conversation
    clashes: Codex refuses it, agy warns)."""
    where = getattr(tmuxctl, "folder", None)
    if not where:
        return []
    return [n for n in tmuxctl.shared_names()
            if tmuxctl.agent(n) == agent and where(n) and history_norm(where(n)) == history_norm(folder)]


def open_history(pid, agent, everywhere=False):
    """everywhere: past conversations from every folder (Ctrl+A in Claude's /resume)."""
    from . import history
    p = PICKERS[pid]
    from . import cli
    convs = history.conversations(agent, None if everywhere else p["path"])
    binary = cli.agent_binary(agent) if agent == "claude" and convs else None
    background = history.claude_background(cli.windows_agent_command([binary, "agents", "--json"])) if binary else {}
    for c in convs:
        if c["id"] in background:
            c["bg"] = background[c["id"]]
    p.setdefault("from_folder", not everywhere)
    p.update(history=convs, hagent=agent, hpage=0, hall=everywhere,
             live=[] if everywhere else live_here(agent, os.path.realpath(p["path"])))


def folder_label(path):
    """The last part of a folder (Mac, Linux or Windows path)."""
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1] or path


def history_view(pid):
    p = PICKERS[pid]
    agent, convs, label = p["hagent"], p["history"], AGENT_NAMES[p["hagent"]].split()[0]
    everywhere = p.get("hall")
    rows = [[{"text": f"🟢 Switch to {name} (open now)", "callback_data": f"f:{pid}:s{i}"}]
            for i, name in enumerate(p["live"])]
    scope = ([{"text": "📂 This folder only", "callback_data": f"f:{pid}:here"}] if everywhere and p.get("from_folder")
             else [] if everywhere else [{"text": "🌐 All folders", "callback_data": f"f:{pid}:all"}])
    if everywhere and not convs:
        return (f"No past {label} conversations found on this {MACHINE}.",
                [scope] if scope else [])
    if not convs:
        if scope:
            rows.append(scope)
        rows.append([{"text": f"↩ Try {label}'s last one anyway", "callback_data": f"f:{pid}:hl"}])
        rows.append([{"text": f"🆕 New {label} conversation", "callback_data": f"f:{pid}:a:{agent}"}])
        rows.append([{"text": "◀ Back", "callback_data": f"f:{pid}:back"}])
        return (f"📂 {p['path']}\nNo earlier {label} conversations found in this folder."
                + ("\nOne is open now: switch to it." if p["live"] else ""), rows)
    pages = -(-len(convs) // HPAGE)
    p["hpage"] = min(p["hpage"], pages - 1)
    first = p["hpage"] * HPAGE
    lines = []
    for i, c in enumerate(convs[first:first + HPAGE], first):
        moon = "🌙 " if c.get("bg") else ""
        # Like Claude's own /resume: the name on top, then "when · full path" under it.
        where = f" · {c['folder']}" if everywhere else ""
        lines.append(f"{i + 1}. {moon}{history_one(c['title'], 90)}\n      {ago(c['when'])}{where}")
        button = (f"{folder_label(c['folder'])} · {history_one(c['title'], 34)}" if everywhere
                  else history_one(c['title'], 34))
        rows.append([{"text": f"{i + 1}. {moon}{button}", "callback_data": f"f:{pid}:h{i}"}])
    nav = []
    if p["hpage"] > 0:
        nav.append({"text": "◀ Newer", "callback_data": f"f:{pid}:p{p['hpage'] - 1}"})
    if p["hpage"] < pages - 1:
        nav.append({"text": "Older ▶", "callback_data": f"f:{pid}:p{p['hpage'] + 1}"})
    if nav:
        rows.append(nav)
    if scope:
        rows.append(scope)
    if not everywhere or p.get("from_folder"):
        rows.append([{"text": "◀ Back", "callback_data": f"f:{pid}:back"}])
    if any(c.get("bg") for c in convs):
        lines.append("\n🌙 = running in Claude's own background (claude agents). If it is idle it is "
                     "stopped there and resumed here; if it is still working it is attached as it is "
                     "(then its approvals show on the screen, /log, not as phone buttons).")
    live = ("\n🟢 Already open: " + ", ".join(p["live"]) + ". Switch to it rather than opening a "
            "conversation twice." if p["live"] else "")
    if everywhere:
        return (f"🌐 {label} conversations in every folder ({len(convs)}), newest first. "
                f"Tap one to continue it in its own folder:\n\n" + "\n\n".join(lines), rows)
    return (f"📂 {p['path']}\n↩ {label} conversations here ({len(convs)}), newest first. "
            f"Tap one to continue it:\n\n" + "\n\n".join(lines) + live, rows)


def history_norm(path):
    from . import history
    return history.norm(path)


def history_idle(entry):
    from . import history
    return history.idle_background(entry)


def history_one(title, width):
    return title if len(title) <= width else title[:width - 1] + "…"


def picker_tap(pid, op):
    """A button on a picker. Returns (toast, start) where start is (agent, folder, resume) to begin a session."""
    p = PICKERS.get(pid)
    if not p:
        return "This picker expired. Send /new again.", None
    if p.get("history") is not None:
        return history_tap(pid, op)
    if op == "up":
        p.update(path=parent(p["path"]), page=0)
    elif op == "back":
        p["choosing"] = False
    elif op == "mk" and can_make_folder_in(p["path"]):
        NAME_WAIT.clear()
        NAME_WAIT.update(pid=pid, t=time.time())
        say(f"📁 Send the new folder's name. It is made in {p['path']}. (Waiting 2 min; a /command cancels.)")
        return "Send the folder name", None
    elif op == "use":
        if p["agent"] and p.get("resume"):
            open_history(pid, p["agent"])
        elif p["agent"]:
            return "", (p["agent"], p["path"], False)
        else:
            p["choosing"] = True
    elif op[:2] == "a:" and op[2:] in AGENT_NAMES and p.get("choosing"):
        return "", (op[2:], p["path"], False)
    elif op[:2] == "r:" and op[2:] in AGENT_NAMES and p.get("choosing"):
        open_history(pid, op[2:])
    elif re.fullmatch(r"p\d+", op):
        p["page"] = int(op[1:])
    elif re.fullmatch(r"d\d+", op) and int(op[1:]) < len(p["dirs"]):
        name = p["dirs"][int(op[1:])]
        p.update(path=name if not p["path"] else os.path.join(p["path"], name), page=0)
    else:
        return "That button is out of date.", None
    return "", None


def history_tap(pid, op):
    """A button on the list of past conversations."""
    p = PICKERS[pid]
    agent = p["hagent"]
    if op == "back":
        p.update(history=None, choosing=True, agent=None, resume=False)
    elif op in ("all", "here") and (op == "all" or p.get("from_folder")):
        open_history(pid, agent, everywhere=op == "all")
    elif op == "hl":
        return "", (agent, p["path"], True)
    elif op[:2] == "a:" and op[2:] == agent:
        return "", (agent, p["path"], False)
    elif re.fullmatch(r"h\d+", op) and int(op[1:]) < len(p["history"]):
        c = p["history"][int(op[1:])]
        bg = c.get("bg")
        folder = c.get("folder") if p.get("hall") else p["path"]
        if not folder or not os.path.isdir(folder):
            return f"Its folder is gone: {folder}", None
        # idle in the background: stop it there and resume it here, bridged (phone approvals work).
        # Still working: never stopped; the session opens it with `claude attach` (see cli.hold_on_error).
        return "", (agent, folder, c["id"], c["title"], bool(bg) and history_idle(bg))
    elif re.fullmatch(r"s\d+", op) and int(op[1:]) < len(p["live"]):
        name = p["live"][int(op[1:])]
        if name not in tmuxctl.shared_names():
            return f"{name} is no longer running.", None
        return "", ("switch", name)
    elif re.fullmatch(r"p\d+", op):
        p["hpage"] = int(op[1:])
    else:
        return "That button is out of date.", None
    return "", None


def new_command(rest):
    """/new  -> folder browser.  /new <folder> [claude|codex|agy] [resume]  -> start (or ask which agent)."""
    words = rest.split()
    agent, resume = None, False
    if words and words[-1].lower() in RESUME_WORDS and len(words) > 1 and words[-2].lower() in AGENT_NAMES:
        resume = bool(words.pop())
    if words and words[-1].lower() in AGENT_NAMES:
        agent = words.pop().lower()
    elif words and words[0].lower() in AGENT_NAMES:
        agent = words.pop(0).lower()
    folder = " ".join(words)
    if not folder:
        start = "" if sys.platform == "win32" else os.path.expanduser("~")
        pid = new_picker(start, agent)
        PICKERS[pid]["resume"] = resume
        text, rows = picker_view(pid)
        return say(text, buttons=rows)
    folder = os.path.expanduser(folder)
    if not os.path.isabs(folder):
        folder = os.path.join(os.path.expanduser("~"), folder)
    if not os.path.isdir(folder):
        return say(f"No such folder: {folder}\nSend /new alone to pick one by tapping.")
    if agent and resume:
        from . import cli
        problem = cli.phone_folder_problem(folder)
        if problem:
            return say(problem)
        pid = new_picker(os.path.realpath(folder), agent)
        open_history(pid, agent)
        text, rows = picker_view(pid)
        return say(text, buttons=rows)
    if agent:
        return ask_pin_to_start(agent, os.path.realpath(folder))
    pid = new_picker(os.path.realpath(folder))
    PICKERS[pid]["choosing"] = True
    text, rows = picker_view(pid)
    return say(text, buttons=rows)


def ask_pin_to_start(agent, folder, resume=False, title="", stop_first=False):
    """Starting a session from the phone always needs the PIN (deleted from the chat at once)."""
    from . import cli
    problem = cli.phone_folder_problem(folder)
    if problem:
        return say(problem)
    blocked = pin_blocked()
    if blocked:
        return say(blocked.replace("PIN actions", "Starting sessions").replace(
            "first: agb pin", "first (starting a session from the phone needs it): agb pin"))
    PIN_WAIT.clear()
    PIN_WAIT.update(start=(agent, folder, resume, stop_first), t=time.time())
    if resume is True:
        what = f"resume your last {AGENT_NAMES[agent]} conversation"
    elif resume:
        what = (f"{'stop in the background and ' if stop_first else ''}"
                f"resume the {AGENT_NAMES[agent]} conversation “{history_one(title, 60)}”")
    else:
        what = f"start {AGENT_NAMES[agent]}"
    say(f"🔑 Send your PIN to {what} in {folder}. "
        "The message is deleted right away. (Waiting 2 min.)")


async def start_session(agent, folder, resume=False, stop_first=False):
    from . import cli  # lazy: cli imports the bridge for `agb bridge`
    note(f"{'Resuming a' if resume else 'Starting'} {AGENT_NAMES[agent]}"
         f"{' conversation' if resume else ''} in {folder}…")
    try:
        name, error = await asyncio.to_thread(cli.start_for_phone, agent, folder, resume, stop_first)
    except Exception as exc:  # a task's error would otherwise vanish silently
        log.exception("starting a session from the phone failed")
        return say(f"Could not start the session: {type(exc).__name__}: {exc}")
    if error:
        return say(error)
    bind_thread(name)
    kv_set("active", name)
    STARTING[name] = time.time() + 600
    await wait_ready(name, resume)


async def wait_ready(name, resume=False):
    """Tell the phone when the new session can take a message, or show what it is asking."""
    for _ in range(40):
        await asyncio.sleep(0.5)
        state = tmuxctl.state(name)
        if state == "gone":
            STARTING.pop(name, None)
            return say(f"[{name}] The session ended right after starting."
                       + (" The conversation may be gone or open in another window: "
                          "try /new again, or start a new one (🆕)." if resume else ""))
        if state == "idle":
            STARTING.pop(name, None)
            task = FIRST_TASK.pop(name, "")
            if task:
                note(f"[{name}] Ready. Sending your message.")
                return await handle_text(task, target=name)
            return say(f"[{name}] Ready: {tmuxctl.agent(name)}. It is now the active session: "
                       "type your task.")
        screen = tmuxctl.capture(name, 0)
        if cli_hold_mark() in screen:  # the agent quit at once: show why, then close the session
            STARTING.pop(name, None)
            lines = [l for l in screen.strip().splitlines() if l.strip() and cli_hold_mark() not in l][-12:]
            await asyncio.to_thread(tmuxctl.kill, name)
            if kv_get("active") == name:
                kv_set("active", "")
            return say(f"[{name}] It stopped right away and said:\n"
                       + "\n".join(lines))
        if "trust" in screen.lower():
            lines = [l for l in screen.strip().splitlines() if l.strip()][-14:]
            return say(f"[{name}] It asks whether to trust this folder:\n" + "\n".join(lines),
                       buttons=[[{"text": "✅ Trust (Enter)", "callback_data": f"e:{name}"},
                                 {"text": "✖ Cancel", "callback_data": f"k:{name}"}]])
    return say(f"[{name}] Started, now {tmuxctl.state(name)}. /log shows its screen.")


def cli_hold_mark():
    from . import cli
    return cli.HOLD_MARK


async def starting_tap(action, name):
    """Enter or Cancel on a session the phone just started (the trust question)."""
    if STARTING.get(name, 0) < time.time() or name not in tmuxctl.names():
        return "Only for a session that is still starting."
    if action == "k":
        STARTING.pop(name, None)
        await asyncio.to_thread(tmuxctl.kill, name)
        return f"{name} closed."
    await asyncio.to_thread(tmuxctl.press_enter, name)
    asyncio.create_task(wait_ready(name))
    return "Enter sent."


# ---- WhatsApp commands ------------------------------------------------------

HELP = """/list  sessions
/new  start a session: tap through folders (or ➕ New folder), then pick the agent
/new <folder> [claude|codex|agy]  start one directly (folder from your home, ~ works)
/new <folder> <agent> resume  pick one of that agent's past conversations there (or tap ↩ in /new)
/resume [codex|agy]  past conversations from every folder (like Ctrl+A in Claude's /resume)
/use <name>  pick the active session
/end [name]  close a session (the agent quits; asks first). /exit works too
/watch <name>|all  get that session's replies here
/unwatch <name>|all  stop them; /watching  shows what is watched
/unlock <name> [min]  with your PIN: allow blocked actions (max 60 min)
/lock <name>|all  end an unlock
/board  re-pin the live sessions board
/topics on|off  give every session its own thread in this chat
Photos and files go to the session too: with a caption they are sent at once, without one
they go with your next message (/send sends them alone).
Files the agent makes come back: pictures, PDFs and documents by themselves, code behind a button.
Voice notes (if turned on with agb voice-setup): you see what was heard, then tap Send.
/status  active session state
/log [n]  last n terminal lines
/stop  press Esc
/mode auto|manual  change mode
/queue <text>  deliver when idle
y <id> / n <id>  answer an approval
Claude's questions arrive with a button per option, plus "Type my own".
Any other text goes to the active session when idle.
Sent while it is busy: Claude puts it in its own queue (button: Stop & do this now);
other agents: buttons to Queue, Stop & send or Cancel.
Reply to a [name] message to talk to that session."""


HELP_SHORT = """Just type: it goes to your active session.
Reply to a session's message to talk to that one instead.

/list  your sessions: switch, watch, log, stop, end
/new  start a session
/resume  continue a past conversation
/stop  interrupt the agent
/log  see its terminal

Photos and files work too."""


def active_session():
    live = tmuxctl.shared_names()
    active = kv_get("active")
    if active in live:
        return active
    return live[0] if len(live) == 1 else None


NO_SESSION = "No active session. /list then /use <name>, or reply to a [name] message."
REFUSE = {"busy": "Session busy. Use /queue <text> or /stop first.",
          "prompt": "Session is waiting on a prompt. Answer it or /stop first.",
          "gone": "Session is gone: Claude exited.",
          "shell": "Claude is not running in that pane, so nothing was sent.",
          "unknown": "Could not confirm Claude's input box is ready, so nothing was sent."}


def clean_text(text):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()


def warn_send(session, state, reason):
    try:
        capture = "" if state == "gone" else tmuxctl.capture(session, 8)
        lines = capture.rstrip().splitlines()[-8:]
        screen = redact("\n".join(lines))[-1200:]
    except (OSError, subprocess.SubprocessError):
        screen = "(capture unavailable)"
    log.warning("Prompt send failed session=%s state=%s reason=%s screen=%r",
                session, state, reason, screen)


async def deliver(session, text):
    state = tmuxctl.state(session)
    if state == "busy" and TRANSPORT == "telegram":
        return await on_busy(session, text)
    if state != "idle":
        warn_send(session, state, REFUSE[state])
        return say(f"[{session}] {REFUSE[state]}")
    return await send_prompt(session, text, "Sent.")


async def send_prompt(session, text, confirmation):
    """confirmation=None: the caller tells the phone itself."""
    try:
        policy.mark_remote(RUN_DIR, session, text)  # block list on for a phone turn
        await asyncio.to_thread(tmuxctl.send_text, session, text)
    except (OSError, subprocess.SubprocessError) as exc:
        warn_send(session, "idle", f"terminal send failed ({type(exc).__name__})")
        return say(f"[{session}] Could not confirm the send. Check the session before retrying.")
    if confirmation:
        if TRANSPORT == "telegram":
            start_working(session)  # a live "working" line instead of "Sent."
        else:
            note(f"[{session}] {confirmation}")
    asyncio.create_task(check_hooks_heard(session, time.time()))
    return True


# ---- working indicator (Telegram) -----------------------------------------------------
# After a phone message goes in, one quiet line shows the agent working (●○○ dots + time) and
# Telegram shows "typing…". It reads the screen, so Claude, Codex and agy all get it. While the
# agent waits on an approval or question it says so; it is deleted when the agent is done.

WORKING = {}  # session -> {"id": message id (None until sent), "t": start, "frame", "busy_seen", "done"}
WORK_WAKE = asyncio.Event()
WORK_TICK = float(os.environ.get("AB_WORK_TICK", "3"))
WORK_GRACE = float(os.environ.get("AB_WORK_GRACE", "20"))  # time the agent may take to look busy
WORK_MAX = 3600  # stop updating after an hour
STEPS_SHOWN = 4  # finished tool calls listed under the working line
SAID_MAX = 1500  # characters of the agent's in-between text shown while it works
AGENT_NAMES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
DOTS = ("●○○", "○●○", "○○●")


WORK_TRASH = []  # message ids of replaced lines, deleted by the loop


def start_working(session):
    old = WORKING.get(session)
    if old and old["id"]:
        WORK_TRASH.append(old["id"])  # a new turn: a fresh line at the bottom of the chat
    WORKING[session] = {"id": None, "t": time.time(), "frame": 0, "busy_seen": False, "done": False,
                        "steps": [], "said": "", "drafts": True}
    WORK_WAKE.set()


def finish_working(session):
    entry = WORKING.get(session)
    if entry:
        entry["done"] = True
        WORK_WAKE.set()


def working_text(session, entry, waiting):
    secs = int(time.time() - entry["t"])
    clock = f"{secs // 60}:{secs % 60:02d}"
    who = AGENT_NAMES.get(tmuxctl.agent(session), "The agent")
    if waiting:
        lines = [f"▸ {session} · ⏸ {who} is waiting for you · {clock}"]
    else:
        lines = [f"▸ {session} · ⏳ {who} is working {DOTS[entry['frame'] % len(DOTS)]} {clock}"]
    lines += [f"✓ {line}" for line in entry["steps"]]
    if entry["said"] and not entry["drafts"]:
        lines += ["", "💬 " + tail(entry["said"], 500)]
    return "\n".join(lines)


def read_said(session, entry):
    """The newest thing the agent wrote in this turn (runs in a thread)."""
    agent = tmuxctl.agent(session)
    conversation = entry.get("conversation")
    path = live.transcript(agent, conversation) if conversation else None
    return redact(live.said(agent, path, entry["t"])) if path else ""


async def stream_said(client, chat, session, entry):
    """Show the agent's in-between text as a Telegram draft (it animates, and vanishes when the
    reply arrives). A client or server without drafts gets it inside the working message."""
    entry.setdefault("conversation", kv_get(f"conv:{session}") or None)
    text = await asyncio.to_thread(read_said, session, entry)
    if text:
        entry["said"] = text
    if entry["said"] and entry["drafts"]:
        ok = await tg_call(client, "sendMessageDraft", chat_id=int(chat), draft_id=int(entry["t"]) or 1,
                           text=tail(entry["said"], SAID_MAX), **thread_of(session))
        if not ok:
            entry["misses"] = entry.get("misses", 0) + 1
            entry["drafts"] = entry["misses"] < 3


def stop_button(session):
    return {"inline_keyboard": [[{"text": "⏹ Stop", "callback_data": f"st:{session}"}]]}


def stop_tap(session):
    if session not in tmuxctl.shared_names():
        return f"{session} is gone."
    state = tmuxctl.state(session)
    if state != "busy":  # Esc on a permission prompt would answer it; on an idle agent it does nothing
        return "It is waiting for your answer." if state == "prompt" else "It is not working right now."
    tmuxctl.escape(session)
    asyncio.create_task(deliver_when_idle(session))  # an interrupted turn sends no Stop hook
    return "Stopped."


async def working_tick(client, session, entry):
    """One update of one session's line. -> False when the line is finished."""
    chat = tg_chat()
    if entry["done"] or not chat:
        return False
    try:
        live = session in tmuxctl.shared_names()
        state = await asyncio.to_thread(tmuxctl.state, session) if live else "gone"
    except (OSError, subprocess.SubprocessError):
        state = "unknown"
    age = time.time() - entry["t"]
    if state == "busy":
        entry["busy_seen"] = True
    elif state in ("gone", "shell") or (state == "idle" and (entry["busy_seen"] or age > WORK_GRACE)):
        return False
    if age > WORK_MAX:
        if entry["id"]:
            await tg_call(client, "editMessageText", chat_id=chat, message_id=entry["id"],
                          text=f"▸ {session} · still working after {WORK_MAX // 60} min (no more updates)")
        entry["id"] = None  # keep that line
        return False
    waiting = state == "prompt"
    if not waiting:
        await stream_said(client, chat, session, entry)
    text = working_text(session, entry, waiting)
    entry["frame"] += 1
    markup = {} if waiting else {"reply_markup": stop_button(session)}
    if entry["id"] is None:
        await ensure_topic(client, session)
    if not waiting:
        await tg_call(client, "sendChatAction", chat_id=chat, action="typing", **thread_of(session))
    if entry["id"] is None:
        r = await tg_call(client, "sendMessage", chat_id=chat, text=text, disable_notification=True,
                          **markup, **thread_of(session))
        message_id = ((r or {}).get("result") or {}).get("message_id")
        if message_id:
            entry["id"] = message_id
            DB.execute("insert or replace into msg_sessions values(?,?,?)", (message_id, session, time.time()))
    else:
        await tg_call(client, "editMessageText", chat_id=chat, message_id=entry["id"], text=text, **markup)
    return True


async def working_loop():
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            while WORK_TRASH and tg_chat():
                await tg_call(client, "deleteMessage", chat_id=tg_chat(), message_id=WORK_TRASH.pop())
            for session, entry in list(WORKING.items()):
                try:
                    going = await working_tick(client, session, entry)
                except Exception:
                    log.exception("working indicator failed")
                    going = False
                if not going:
                    if entry["id"] and tg_chat():
                        await tg_call(client, "deleteMessage", chat_id=tg_chat(), message_id=entry["id"])
                    if WORKING.get(session) is entry:
                        del WORKING[session]
            WORK_WAKE.clear()
            try:
                await asyncio.wait_for(WORK_WAKE.wait(), WORK_TICK if WORKING else 60)
            except asyncio.TimeoutError:
                pass


# ---- a message for a busy session ------------------------------------------------------
# Claude: typed straight into its own queue, so it shows at the terminal too (Claude Code 2.1:
#   "Queued", read at its next step). One button, Stop & do this now = Esc: Claude then
#   interrupts and takes the queued message itself (tested), so it is never typed twice.
# Other agents (their queues are untested): held here, and the phone picks
#   Queue (the queued table, after the Stop hook, same as /queue),
#   Stop & send (Esc, wait for the input box, then send; still not free -> queued) or Cancel.

HELD = {}  # id -> {"session", "text", "t"}; text None = already in Claude's queue
STOP_WAIT = float(os.environ.get("AB_STOP_WAIT", "12"))


def _hold(session, text):
    for old in [k for k, v in HELD.items() if time.time() - v["t"] > ATTACH_TTL]:
        HELD.pop(old, None)
    hold_id = secrets.token_hex(2)
    HELD[hold_id] = {"session": session, "text": text, "t": time.time()}
    return hold_id


async def on_busy(session, text):
    if tmuxctl.agent(session) != "claude":
        return hold_for_busy(session, text)
    if not await send_prompt(session, text, None):
        return False
    hold_id = _hold(session, None)
    say(f"[{session}] ⏳ In Claude's queue: it reads it at its next step.",
        buttons=[[{"text": "⏹ Stop & do this now", "callback_data": f"b:{hold_id}:s"}]])
    return True


def hold_for_busy(session, text):
    hold_id = _hold(session, text)
    preview = text if len(text) <= 300 else text[:300] + "…"
    first = [{"text": "⏳ Queue", "callback_data": f"b:{hold_id}:q"}]
    say(f"[{session}] Busy right now. Your message:\n“{preview}”\n\n"
        "⏳ Queue: it goes in when this task is done.\n"
        "⏹ Stop & send: stops the task, then sends it.",
        buttons=[first, [{"text": "⏹ Stop & send", "callback_data": f"b:{hold_id}:s"},
                         {"text": "✖ Cancel", "callback_data": f"b:{hold_id}:c"}]])


def queue_message(session, text):
    DB.execute("insert into queued(session, body) values(?,?)", (session, text))


async def busy_tap(hold_id, choice):
    """-> (toast, done). done = the line added under the message (buttons gone); None keeps them."""
    entry = HELD.get(hold_id)
    if not entry or time.time() - entry["t"] > ATTACH_TTL:
        HELD.pop(hold_id, None)
        return "This message is no longer waiting. Send it again.", "expired"
    if choice == "c":
        HELD.pop(hold_id, None)
        return "Cancelled.", "cancelled"
    session, text = entry["session"], entry["text"]
    if session not in tmuxctl.shared_names():
        HELD.pop(hold_id, None)
        return f"{session} is gone. Nothing was sent.", "not sent: the session is gone"
    state = tmuxctl.state(session)
    if text is None:  # already in Claude's queue: Esc makes Claude stop and take it now
        if state == "idle":
            HELD.pop(hold_id, None)
            return "It had finished: your message already went in.", "it had finished: your message went in"
        if state != "busy":
            return f"{session}: {REFUSE[state]}", None
        HELD.pop(hold_id, None)
        tmuxctl.escape(session)
        return "Stopped.", "stopped: Claude takes your message now"
    if state == "idle":  # it finished meanwhile: every choice simply sends
        HELD.pop(hold_id, None)
        if await send_prompt(session, text, "Sent."):
            return "It had finished: sent.", "sent (it had finished)"
        return "Send unconfirmed. Check the session.", "unconfirmed"
    if choice == "q":
        HELD.pop(hold_id, None)
        queue_message(session, text)
        return "Queued.", "queued: it goes in when this task is done"
    if state != "busy":  # a permission prompt or question is open: typing or Esc would answer it
        return f"{session}: {REFUSE[state]}", None
    HELD.pop(hold_id, None)  # "s"
    return "Stopping…", ("stop", session, text)


async def stop_and_send(session, text):
    """Esc, then send once the input box is back. -> the line for the phone."""
    tmuxctl.escape(session)
    waited = 0.0
    while waited < STOP_WAIT:
        await asyncio.sleep(0.5)
        waited += 0.5
        state = tmuxctl.state(session) if session in tmuxctl.shared_names() else "gone"
        if state == "idle":
            if await send_prompt(session, text, "Stopped, then sent."):
                return "stopped, then sent"
            return "stopped; send unconfirmed, check the session"
        if state in ("gone", "shell"):
            return f"stopped; not sent: {REFUSE[state]}"
    queue_message(session, text)
    asyncio.create_task(deliver_when_idle(session))  # an interrupted turn sends no Stop hook
    return "Esc sent but it is not free yet: queued, it goes in when it is"


async def deliver_when_idle(session, secs=180):
    t0 = time.time()
    while time.time() - t0 < secs and session in tmuxctl.shared_names():
        if tmuxctl.state(session) == "idle":
            return await deliver_queued(session)
        await asyncio.sleep(2)


HOOK_CHECK_SECS = float(os.environ.get("AB_HOOK_CHECK_SECS", "30"))
HOOKS_WARNED = set()  # sessions already told about (cleared when one reports again)
HOOK_FIX = {
    "codex": "Codex runs AgentBridge's hooks only after you trust them once. At the {machine}, in that "
             "session: type /hooks and trust them (or answer \"Trust all\" when Codex asks at start).",
    "claude": "Its hooks are not reaching the bridge. At the {machine}: agb status, then agb logs.",
    "agy": "Its plugin is not reaching the bridge. At the {machine}: agb agy-setup, then start it again.",
}


def last_hook_time(session):
    row = DB.execute("select last_t from sessions where name=?", (session,)).fetchone()
    return row["last_t"] if row and row["last_t"] else 0


async def check_hooks_heard(session, sent_at):
    """A prompt went in from the phone, so the agent's prompt hook should report within seconds.
    Silence means its hooks do not run (Codex: never trusted), and replies and approvals will
    never reach the phone: say so once, instead of a bare "Sent." and nothing after it."""
    await asyncio.sleep(HOOK_CHECK_SECS)
    if last_hook_time(session) >= sent_at - 1:
        HOOKS_WARNED.discard(session)
        return
    if session in HOOKS_WARNED or session not in tmuxctl.shared_names():
        return
    HOOKS_WARNED.add(session)
    agent = tmuxctl.agent(session)
    log.warning("no hook event from %s (%s) %.0fs after a phone prompt", session, agent, HOOK_CHECK_SECS)
    fix = HOOK_FIX.get(agent, HOOK_FIX["claude"]).format(machine=MACHINE)
    say(f"[{session}] ⚠ No word back from {agent}: your message went in, but its replies and "
        f"approvals will not reach this chat.\n{fix}")
    try:
        tmuxctl.show_message(session, "AgentBridge: hooks not running here, the phone gets no replies. "
                             + ("Type /hooks and trust them." if agent == "codex" else "See: agb logs"))
    except Exception:
        pass


async def handle_text(text, target=None):
    """target: session named by the message being replied to; it wins over the active one."""
    text = text.strip()
    m = re.fullmatch(r"([yn])\s+([0-9a-f]{4})", text, re.I)
    if m:
        return say(answer_approval(m[2].lower(), m[1].lower() == "y"))

    command, _, rest = text.partition(" ")
    rest = rest.strip()
    command = command.lower()
    if command == "/help":
        if TRANSPORT == "telegram" and rest.lower() != "all":
            return say(HELP_SHORT, buttons=[[{"text": "All commands", "callback_data": "help:all"}]])
        return say(HELP)
    if command == "/list":
        if TRANSPORT == "telegram":
            text, rows = list_view()
            return say(text, buttons=rows or None)
        live = tmuxctl.shared_names()
        active = kv_get("active")
        def tag(n):
            return f" · {tmuxctl.agent(n)}"  # claude, codex or agy: always said
        # The conversation's name on top (like the bar's middle); under it the short name /use
        # takes, the agent, state and folder.
        lines = [f"{'*' if n == active else '-'} {session_title(n) or n}\n"
                 f"    {n}{tag(n)} · {tmuxctl.state(n)}, {tmuxctl.mode(n)}"
                 + (f" · 📂 {folder_label(tmuxctl.folder(n))}" if tmuxctl.folder(n) else "")
                 + (" 👁" if watching(n) else "") for n in live]
        buttons = [([{"text": f"Use {history_one(session_title(n), 30) or n}", "callback_data": f"u:{n}"}]
                    if n != active else []) +
                   [{"text": ("🔕 Unwatch " if watching(n) else "👁 Watch ") + n,
                     "callback_data": ("x:" if watching(n) else "w:") + n}] for n in live]
        return say("\n".join(lines) or f"No sessions. Start one at the {MACHINE} with: agb new <name> <dir>",
                   buttons=buttons or None)
    if command == "/resume":
        if TRANSPORT != "telegram":
            return say("/resume works on Telegram only.")
        agent = rest.lower() or "claude"
        if agent not in AGENT_NAMES:
            return say("Use /resume, /resume codex or /resume agy.")
        pid = new_picker(os.path.expanduser("~"), agent)
        open_history(pid, agent, everywhere=True)
        text, rows = picker_view(pid)
        return say(text, buttons=rows)
    if command == "/new":
        if TRANSPORT != "telegram":
            return say("/new works on Telegram only.")
        return new_command(rest)
    if command == "/topics":
        if TRANSPORT != "telegram":
            return say("/topics works on Telegram only.")
        return await topics_command(rest)
    if command == "/board":
        kv_set("board_text", "")
        asyncio.create_task(fresh_board())
        return note("Board refreshed and pinned.")
    if command in ("/unlock", "/lock"):
        return say(unlock_command(command, rest.lower()))
    if command in ("/watch", "/unwatch", "/watching"):
        return say(watch_command(command, rest.lower()))
    if command in ("/end", "/exit"):
        return end_command(rest.lower())
    if command == "/use":
        if rest not in tmuxctl.shared_names():
            return say(f"No session {rest or '(none given)'}.")
        kv_set("active", rest)
        return note(f"Active session: {rest}.")

    if text.startswith("/") and command not in ("/status", "/log", "/stop", "/mode", "/queue"):
        return say(f"Unknown command {command}. /help lists them.")

    if target:
        if target not in tmuxctl.shared_names():
            warn_send(target, "gone", "target unavailable")
            return say(f"[{target}] Session is gone, nothing was sent.")
        kv_set("active", target)  # follow-ups without a reply go to the same session
    session = target or active_session()
    if not session:
        if not command.startswith("/") or command == "/queue":
            warn_send(None, "gone", "no active session")
        return say(NO_SESSION)
    if command == "/status":
        row = DB.execute("select * from sessions where name=?", (session,)).fetchone()
        last = f", last event {row['last_event']}" if row else ""
        return say(f"[{session}] {tmuxctl.state(session)}, {tmuxctl.mode(session)}{last}")
    if command == "/log":
        lines = min(int(rest), 200) if rest.isdigit() else 30
        screen = tail(screen_for_phone(tmuxctl.capture(session, lines)), LOG_CAP)
        if TRANSPORT == "telegram":
            return say(f"[{session}] last {lines} lines{tgui.MONO}{screen}", fmt="mono")
        return say(f"[{session}]\n{screen}")
    if command == "/stop":
        tmuxctl.escape(session)
        await asyncio.sleep(1.5)
        asyncio.create_task(deliver_queued(session))
        return say(f"[{session}] Esc sent. Now {tmuxctl.state(session)}.")
    if command == "/mode":
        if tmuxctl.agent(session) != "claude":
            return say(f"[{session}] /mode only works for Claude sessions; this one runs {tmuxctl.agent(session)}.")
        if rest not in ("auto", "manual"):
            return say(f"[{session}] Mode is {tmuxctl.mode(session)}. Use /mode auto or /mode manual.")
        state = tmuxctl.state(session)
        if state != "idle":
            return say(f"[{session}] {REFUSE[state]}")
        changed = await asyncio.to_thread(tmuxctl.set_mode, session, rest)
        return say(f"[{session}] Mode is now {tmuxctl.mode(session)}."
                   + ("" if changed else f" Could not switch to {rest}."))

    body = clean_text(rest if command == "/queue" else text)
    if not body:
        return say("Nothing to send.")
    # In Claude's input box these prefixes change what the line means: "!" runs a shell command.
    if body[0] in "!&#":
        warn_send(session, tmuxctl.state(session), "unsafe prompt prefix")
        return say(f"Refused: a message starting with {body[0]} could run outside Claude's prompt.")
    if command == "/queue" and tmuxctl.state(session) != "idle":
        DB.execute("insert into queued(session, body) values(?,?)", (session, body))
        return say(f"[{session}] Queued.")
    await deliver(session, body)


async def handle_message(message):
    if re.sub(r"\D", "", message.get("from", "")) != MY_NUMBER or not MY_NUMBER:
        log.warning("ignored message from a sender not on the allowlist")
        return
    message_id = message.get("id", "")
    inserted = DB.execute("insert or ignore into seen_msg_ids values(?,?)", (message_id, time.time()))
    if not message_id or inserted.rowcount == 0:
        return
    kv_set("last_inbound", time.time())
    if time.time() - int(message.get("timestamp", 0)) > MAX_MESSAGE_AGE:
        return say("Ignored a message older than 5 minutes. Send it again if you still want it.")
    if message.get("type") != "text":
        return say("Only text messages are supported.")
    await handle_text(message.get("text", {}).get("body", ""))


def note_status(status):
    """Meta accepts a send first and reports delivery failure later, only by webhook."""
    if status.get("status") != "failed":
        return
    for error in status.get("errors", []) or [{}]:
        log.warning("delivery failed: code %s, %s", error.get("code"), error.get("title"))


# ---- updates ---------------------------------------------------------------------------
# Once a day the bridge asks PyPI for the newest version and tells the phone once per version,
# with Update now (PIN). With `agb autoupdate on` it updates by itself once nothing is going on.
# After an update the bridge exits; the service manager (launchd, systemd, Task Scheduler)
# starts it again on the new code.

UPDATE_FIRST = float(os.environ.get("AB_UPDATE_FIRST", "120"))     # after start
UPDATE_EVERY = float(os.environ.get("AB_UPDATE_EVERY", "86400"))   # then once a day
UPDATE_EXIT = 75  # non-zero, so restart-on-failure service managers start the bridge again
UPDATING = {}


def update_notice(latest, news=()):
    kind = update.method()
    points = "".join(f"• {line}\n" for line in news)
    text = (f"⬆️ AgentBridge {latest} is available (you have {__version__}).\n"
            + (f"\nWhat's new:\n{points}More: " if points else "What's new: ")
            + f"{update.RELEASES.format(version=latest)}\n\n")
    if kind == "other":
        return say(text + f"Update with: {update.how(kind)}")
    if update.auto_enabled():
        return say(text + "Automatic updates are on: it updates itself once every session is idle.")
    say(text + f"Tap Update now (asks your PIN), or at the {MACHINE}: agb update",
        buttons=[[{"text": f"⬆️ Update now to {latest}", "callback_data": f"upd:{latest}"}]])


def update_blocker():
    """Why an update can't run right now, or None."""
    if UPDATING.get("v"):
        return "An update is already running."
    if sys.platform == "win32" and tmuxctl.names():
        return "Close the open sessions first: Windows keeps their files locked during the update."
    return None


def update_tap(version):
    if not update.newer(version):
        return f"Already on {__version__}."
    if update.method() == "other":
        return f"Update at the {MACHINE}: {update.how('other')}"
    problem = update_blocker()
    if problem:
        return problem
    blocked = pin_blocked()
    if blocked:
        return blocked
    PIN_WAIT.clear()
    PIN_WAIT.update(update=version, t=time.time())
    say(f"🔑 Send your PIN to update AgentBridge to {version}. The bridge restarts afterwards (open sessions "
        "keep running). The message is deleted right away. (Waiting 2 min.)")
    return "Send your PIN"


def busy_somewhere():
    """Something a bridge restart would cut off. Sessions keep running through a restart (they live
    in tmux / abhost); what is lost is what the bridge holds: a phone turn it is waiting on (its
    working line), an approval or question waiting for the phone, a message held for a busy agent."""
    if WORKING or QUIZZES or HELD or PIN_WAIT:
        return True
    return bool(DB.execute("select 1 from approvals where status='pending'").fetchone())


async def outbox_empty(secs=20):
    for _ in range(int(secs * 2)):
        if not DB.execute("select 1 from outbox where status='queued'").fetchone():
            return
        await asyncio.sleep(0.5)


async def do_update(version, auto=False):
    problem = update_blocker()
    if problem:
        return say(f"Not updated: {problem}")
    UPDATING["v"] = version
    from . import cli
    try:
        note(f"⬆️ Updating AgentBridge to {version}{' (automatic updates are on)' if auto else ''}…")
        ok, output = await asyncio.to_thread(update.run, None, cli.agent_path(), log.warning)
        if not ok:
            log.warning("update to %s failed: %s", version, output)
            return say(f"❌ The update to {version} did not finish:\n{tail(output, 600)}\n\n"
                       f"Try at the {MACHINE}: {update.how()}")
        now = await asyncio.to_thread(update.installed_version, cli.launcher("agentbridge"))
        if now != version:
            return say(f"⚠️ The update ran, but the installed version says {now or 'nothing'}, not {version}. "
                       f"Check at the {MACHINE}: agb status")
        log.warning("updated to %s; restarting", version)
        if not await asyncio.to_thread(is_the_service, cli.service_state):
            return say(f"✅ Updated to {version}. Restart the bridge to use it (it is not running as the service).")
        say(f"✅ Updated to {version}. The bridge restarts now: back in a few seconds.")
        await outbox_empty()
        os._exit(UPDATE_EXIT)
    finally:
        UPDATING.pop("v", None)


def is_the_service(service_state):
    """Is THIS process the background service (so the service manager starts it again after an exit)?
    Not when run as `agb bridge` in a terminal, or as a test, while the real service runs too.
    The service's pid is this process, or its parent (macOS: caffeinate around the bridge)."""
    flag = os.environ.get("AB_TEST_SERVICE_FLAG")  # tests: this file existing = "you are the service"
    if flag:
        return os.path.exists(flag)
    state, pid = service_state()
    return state == "running" and bool(pid) and str(pid) in (str(os.getpid()), str(os.getppid()))


async def update_loop():
    await asyncio.sleep(UPDATE_FIRST)
    while True:
        try:
            purge_history()
        except sqlite3.Error:
            log.exception("deleting old history failed")
        try:
            await check_for_update()
        except Exception:
            log.exception("update check failed")
        await asyncio.sleep(UPDATE_EVERY)


async def check_for_update():
    if not update.checks_enabled():
        return
    latest = await asyncio.to_thread(update.latest_version)
    if not latest or not update.newer(latest):
        return
    kv_set("update_latest", latest)
    if kv_get("update_told") != latest:
        kv_set("update_told", latest)
        update_notice(latest, await asyncio.to_thread(update.whats_new, latest))
    if update.auto_enabled() and update.method() != "other":
        asyncio.create_task(auto_update(latest))


async def auto_update(version, wait=60):
    """Only once nothing is going on, so a turn, an approval or a question is never cut off."""
    if UPDATING.get("waiting"):
        return
    UPDATING["waiting"] = version
    try:
        while update.auto_enabled() and update.newer(version):
            if not busy_somewhere() and not update_blocker_waiting():
                break
            await asyncio.sleep(wait)
        else:
            return
    finally:
        UPDATING.pop("waiting", None)
    await do_update(version, auto=True)


def update_blocker_waiting():
    return sys.platform == "win32" and bool(tmuxctl.names())


# ---- Telegram -----------------------------------------------------------------

PAIR = {"code": None, "fails": 0}
STALE = {"count": 0}
# The menu shows the everyday ones; every other command still works typed (/help all).
TG_COMMANDS = [("list", "your sessions"), ("new", "start a session"), ("resume", "continue a past conversation"),
               ("stop", "interrupt the agent"), ("log", "see its terminal"),
               ("topics", "a thread per session: on or off"), ("help", "how this works")]


def pair_code_path():
    return os.path.join(RUN_DIR, "pair_code")


PAIR_CODE_REUSE = 3600  # a restart within this time keeps the code already shown (setup restarts the bridge)


def new_pair_code(reuse=False):
    """Shown only on the Mac (log + run/pair_code), so only someone at the Mac can pair.
    reuse: at start-up keep a recent code, so a restart does not invalidate the code on screen."""
    code = None
    if reuse:
        try:
            if os.path.getmtime(pair_code_path()) > time.time() - PAIR_CODE_REUSE:
                with open(pair_code_path()) as f:
                    code = f.read().strip()
        except OSError:
            pass
    PAIR["code"] = code if code and re.fullmatch(r"\d{6}", code) else f"{secrets.randbelow(10 ** 6):06d}"
    fd = os.open(pair_code_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(PAIR["code"])
    log.warning("Telegram is not paired. Send this to your bot:  /pair %s   (or run: agb pair)", PAIR["code"])


async def try_pair(client, chat, text):
    chat_id = chat.get("id")
    if chat.get("type") != "private":
        return
    m = re.fullmatch(r"/pair(?:@\w+)?\s+(\d{6})", text.strip())
    if not m:
        await tg_call(client, "sendMessage", chat_id=chat_id,
                      text=f"This bot is not paired. Send /pair <code>. The code is on the {MACHINE}: run  agb pair")
        return
    if not PAIR["code"] and PAIR["fails"] < PAIR_TRIES:
        new_pair_code()  # unpaired while running (agb unpair): the code is now in the Mac's log
        await tg_call(client, "sendMessage", chat_id=chat_id,
                      text=f"A new code was made. On the {MACHINE} run  agb pair  and send /pair <code>.")
        return
    if PAIR["fails"] >= PAIR_TRIES or not PAIR["code"]:
        await tg_call(client, "sendMessage", chat_id=chat_id,
                      text=f"Pairing is locked after too many wrong codes. Restart the bridge at the {MACHINE}.")
        return
    if not hmac.compare_digest(m[1], PAIR["code"]):
        PAIR["fails"] += 1
        log.warning("wrong pairing code (%s/%s)", PAIR["fails"], PAIR_TRIES)
        if PAIR["fails"] >= PAIR_TRIES:
            PAIR["code"] = None
            if os.path.exists(pair_code_path()):
                os.remove(pair_code_path())
        await tg_call(client, "sendMessage", chat_id=chat_id, text="Wrong code.")
        return
    kv_set("tg_chat", chat_id)
    PAIR["code"] = None
    if os.path.exists(pair_code_path()):
        os.remove(pair_code_path())
    log.warning("Telegram paired with a chat. Only that chat is obeyed from now on.")
    say("Paired. This chat now controls AgentBridge.\n\n" + HELP)


async def handle_tg_callback(client, q):
    paired = tg_chat()
    if not paired or str(q.get("from", {}).get("id")) != paired:
        await tg_call(client, "answerCallbackQuery", callback_query_id=q.get("id"), text="Not allowed.")
        return
    action, _, arg = (q.get("data") or "").partition(":")
    message = q.get("message") or {}
    if action in ("y", "n") and re.fullmatch(r"[0-9a-f]{4}", arg):
        result = answer_approval(arg, action == "y")
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=result)
        card = DB.execute("select 1 from cards where message_id=?", (message.get("message_id"),)).fetchone()
        if message.get("message_id") and not card:
            # Editing without reply_markup also removes the buttons, so they cannot be pressed twice.
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + f"\n\n→ {result}")[:4096])
        return
    tm = re.fullmatch(r"(\d+):(new|resume|cancel|s:[a-z0-9][a-z0-9_-]{0,30})", arg) if action == "t" else None
    if tm:
        return await thread_tap(client, paired, q, int(tm[1]), tm[2])
    if action == "menu":
        return await menu_tap(client, q)
    if action == "tp" and arg in ("on", "off"):
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"])
        return await topics_command(arg)
    if action == "help" and arg == "all":
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"])
        return say(HELP)
    if action == "st" and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", arg):
        return await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=stop_tap(arg))
    lm = re.fullmatch(r"(all|open|use|watch|stop|log|end|auto|manual):(-|[a-z0-9][a-z0-9_-]{0,30})", arg) if action == "l" else None
    if lm:
        return await panel_tap(client, paired, q, lm[1], lm[2])
    pm = re.fullmatch(r"([0-9a-f]{8}):(\d+)", arg) if action == "pg" else None
    if pm:
        return await page_tap(client, paired, q, pm[1], int(pm[2]))
    m = re.fullmatch(r"([0-9a-f]{4}):(\d):(\d+|t|s)", arg) if action == "q" else None
    if m:
        toast = quiz_tap(m[1], int(m[2]), m[3])
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast["toast"])
        if message.get("message_id") and toast.get("keyboard"):
            await tg_call(client, "editMessageReplyMarkup", chat_id=paired, message_id=message["message_id"],
                          reply_markup={"inline_keyboard": toast["keyboard"]})
        elif message.get("message_id") and toast.get("done"):
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + f"\n\n→ {toast['done']}")[:4096])
        return
    vm = re.fullmatch(r"([0-9a-f]{4}):([sc])", arg) if action == "v" else None
    if vm:
        toast, done = await voice_tap(vm[1], vm[2])
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast)
        if done and message.get("message_id"):
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + f"\n\n→ {done}")[:4096])
        return
    fm = re.fullmatch(r"([0-9a-f]{4}):(up|back|use|mk|hl|all|here|p\d+|d\d+|h\d+|s\d+|[ar]:[a-z]+)", arg) if action == "f" else None
    if fm:
        toast, start = picker_tap(fm[1], fm[2])
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], **({"text": toast} if toast else {}))
        if start and start[0] == "switch":
            PICKERS.pop(fm[1], None)
            if THREAD.get() in LOOSE:
                return await send_to_running(client, start[1])
            kv_set("active", start[1])
            if message.get("message_id"):
                await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                              text=f"→ Switched to {start[1]}")
            say(f"[{start[1]}] It is now the active session: type your task.")
        elif start:
            PICKERS.pop(fm[1], None)
            how = {True: " (last conversation)", False: ""}.get(start[2], f" ↩ {history_one(start[3], 60)}"
                                                                if len(start) > 3 else "")
            if message.get("message_id"):
                await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                              text=f"📂 {start[1]}\n→ {AGENT_NAMES[start[0]]}{how}")
            ask_pin_to_start(*start)
        elif fm[1] in PICKERS and message.get("message_id"):
            text, rows = picker_view(fm[1])
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=text, reply_markup={"inline_keyboard": rows})
        return
    if action in ("e", "k") and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", arg):
        toast = await starting_tap(action, arg)
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast)
        if message.get("message_id"):
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + f"\n\n→ {toast}")[:4096])
        return
    bm = re.fullmatch(r"([0-9a-f]{4}):([qsc])", arg) if action == "b" else None
    if bm:
        toast, done = await busy_tap(bm[1], bm[2])
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast)
        if isinstance(done, tuple):  # Stop & send waits for the agent: do not hold up the poll loop
            asyncio.create_task(_stop_tap(client, paired, message, *done[1:]))
        elif done and message.get("message_id"):
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + f"\n\n→ {done}")[:4096])
        return
    if action == "fl" and re.fullmatch(r"[0-9a-f]{8}", arg):
        toast, done = files_tap(arg)
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast)
        if done and message.get("message_id"):  # the button goes: the files are sent once
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + f"\n\n→ {done}")[:4096])
        return
    if action == "rs" and re.fullmatch(r"[0-9a-f]{4}", arg):
        toast = closed_tap(arg)
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast)
        if message.get("message_id"):  # the button goes: it cannot start the session twice
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + "\n\n→ Resuming")[:4096])
        return
    if action == "upd" and update.parse(arg):
        toast = update_tap(arg)
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast)
        return
    zm = re.fullmatch(r"([0-9a-f]{4}):([ec])", arg) if action == "z" else None
    if zm:
        toast = await end_tap(zm[1], zm[2])
        await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], text=toast)
        if message.get("message_id"):
            await tg_call(client, "editMessageText", chat_id=paired, message_id=message["message_id"],
                          text=(message.get("text", "") + f"\n\n→ {toast}")[:4096])
        return
    await tg_call(client, "answerCallbackQuery", callback_query_id=q.get("id"))
    if action == "u" and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", arg):
        await handle_text(f"/use {arg}")
    elif action in ("w", "x") and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", arg):
        await handle_text(f"/{'watch' if action == 'w' else 'unwatch'} {arg}")


# ---- /list as a control panel --------------------------------------------------------
# One message. It lists the sessions with a button each; a tap turns it into that session's
# controls, and ◀ turns it back. Telegram only.

STATE_ICONS = {"idle": "🟢", "busy": "⏳", "prompt": "🔐"}


def list_view():
    live_names = tmuxctl.shared_names()
    if not live_names:
        return (f"No sessions. Start one with /new, or at the {MACHINE} with: agb new <name> <dir>", [])
    active = kv_get("active")
    lines, rows = [], []
    for n in live_names:
        state, folder = tmuxctl.state(n), tmuxctl.folder(n)
        icon = STATE_ICONS.get(state, "⚪")
        title = session_title(n) or n
        lines.append(f"{icon} {title}{'  ← you are here' if n == active else ''}\n"
                     f"    {n} · {tmuxctl.agent(n)} · {state}, {tmuxctl.mode(n)}"
                     + (f" · 📂 {folder_label(folder)}" if folder else "") + (" 👁" if watching(n) else ""))
        rows.append([{"text": f"{icon} {history_one(title, 34)}", "callback_data": f"l:open:{n}"}])
    return "\n\n".join(lines), rows


def session_view(name):
    state, agent_name, mode = tmuxctl.state(name), tmuxctl.agent(name), tmuxctl.mode(name)
    active = kv_get("active") == name
    folder = tmuxctl.folder(name)
    lines = [f"{STATE_ICONS.get(state, '⚪')} {session_title(name) or name}",
             " · ".join([name, agent_name, f"{state}, {mode}"])]
    if folder:
        lines.append(f"📂 {folder}")
    lines.append("")
    own = thread_of(name).get("message_thread_id")
    if own and THREAD.get() == own:
        lines.append("Type in this thread to talk to it.")
    elif own:  # threads are on, and this panel is shown somewhere else (the main chat, ➕ New chat)
        lines.append(f"To talk to it, open its thread in the list: {topic_name(name)}")
    else:
        lines.append("Your messages go here." if active else "Tap Use to send your messages here.")
    if watching(name):
        lines.append("👁 Watching: its replies come to this chat.")

    def b(label, action, **more):
        return {"text": label, "callback_data": f"l:{action}:{name}", **more}
    first = [] if active else [b("💬 Use", "use", style="primary")]
    first.append(b("🔕 Unwatch" if watching(name) else "👁 Watch", "watch"))
    second = [b("📜 Log", "log")]
    if state == "busy":
        second.append(b("⏹ Stop", "stop"))
    modes = []
    if agent_name == "claude" and state == "idle":  # both shown, a tick on the one it is in
        modes = [[b("✓ Auto" if mode == "auto" else "Auto", "auto"),
                  b("✓ Manual (asks you first)" if mode == "manual" else "Manual (asks you first)", "manual")]]
    return "\n".join(lines), [first, second, *modes,
                              [b("End session", "end", style="danger")],
                              [{"text": "◀ All sessions", "callback_data": "l:all:-"}]]


async def panel_tap(client, chat, q, action, name):
    message = q.get("message") or {}
    toast, view = "", None
    if action == "all":
        view = list_view()
    elif name not in tmuxctl.shared_names():
        toast, view = f"{name} is gone.", list_view()
    elif action == "open":
        view = session_view(name)
    elif action == "use":
        kv_set("active", name)
        toast, view = f"Your messages now go to {name}.", session_view(name)
    elif action == "watch":
        toast = watch_command("/unwatch" if watching(name) else "/watch", name)
        view = session_view(name)
    elif action == "stop":
        toast = stop_tap(name)
    elif action == "log":
        await handle_text("/log", target=name)
    elif action == "end":
        end_command(name)
    elif action in ("auto", "manual"):
        if tmuxctl.agent(name) != "claude" or tmuxctl.state(name) != "idle":
            toast = "The mode can change only while Claude is idle."
        elif tmuxctl.mode(name) == action:
            toast = f"It is already in {action} mode."
        else:
            changed = await asyncio.to_thread(tmuxctl.set_mode, name, action)
            toast = f"Mode is now {tmuxctl.mode(name)}." if changed else f"Could not switch to {action}."
        view = session_view(name)
    await tg_call(client, "answerCallbackQuery", callback_query_id=q["id"], **({"text": toast[:190]} if toast else {}))
    if view and message.get("message_id"):
        text, rows = view
        await tg_call(client, "editMessageText", chat_id=chat, message_id=message["message_id"],
                      text=redact(text), reply_markup={"inline_keyboard": rows})


def quiz_tap(quiz_id, qi, choice):
    """A button on one of Claude's questions. Returns the toast to show, plus either a new
    keyboard (multi-select toggled) or the answer text (question settled, buttons removed)."""
    quiz = QUIZZES.get(quiz_id)
    if not quiz:
        return {"toast": "This question is no longer waiting.", "done": "no longer waiting"}
    if qi != quiz["current"]:
        return {"toast": "Already answered.", "done": "answered"}
    q = quiz["questions"][qi]
    options = q.get("options", [])
    if choice == "t":
        TEXT_WAIT.update(quiz=quiz_id, qi=qi)
        say(f"[{quiz['session']}] ✏️ Type your answer to: {q.get('question', '')}")
        return {"toast": "Type your answer as the next message."}
    if choice == "s":
        if not quiz["picked"]:
            return {"toast": "Pick at least one option first."}
        answer = ", ".join(options[i].get("label", "") for i in sorted(quiz["picked"]))
        return {"toast": record_answer(quiz_id, answer), "done": answer}
    oi = int(choice)
    if oi >= len(options):
        return {"toast": "Unknown option."}
    if q.get("multiSelect"):
        quiz["picked"] ^= {oi}
        return {"toast": "", "keyboard": quiz_keyboard(quiz_id, qi)}
    answer = options[oi].get("label", "")
    return {"toast": record_answer(quiz_id, answer), "done": answer}


def take_folder_name(text):
    """The name after ➕ New folder: make it and open it in a fresh browser. True if used."""
    if not NAME_WAIT:
        return False
    pid, t = NAME_WAIT.get("pid"), NAME_WAIT.get("t", 0)
    NAME_WAIT.clear()
    if text.startswith("/") or time.time() - t > NAME_WAIT_SECS or pid not in PICKERS:
        return False  # a command, too late, or the browser is gone: handle the text normally
    p = PICKERS[pid]
    problem = folder_name_problem(text)
    if problem or not can_make_folder_in(p["path"]):
        say(problem or "New folders can only be made inside your home folder.")
        return True
    path = os.path.join(p["path"], text)
    try:
        os.mkdir(path)
        made = "Made"
    except FileExistsError:
        made = "Already there:"
    except OSError as exc:
        say(f"Could not make {path}: {exc.strerror or exc}")
        return True
    new = new_picker(path, p["agent"])
    view, rows = picker_view(new)
    say(f"{made} {path}\n{view}", buttons=rows)
    return True


def take_typed_answer(text):
    """If the phone pressed "Type my own", the next plain message is that answer."""
    quiz_id, qi = TEXT_WAIT.get("quiz"), TEXT_WAIT.get("qi")
    quiz = QUIZZES.get(quiz_id)
    if not quiz or text.startswith("/") or re.fullmatch(r"[yn]\s+[0-9a-f]{4}", text, re.I):
        return False
    TEXT_WAIT.clear()
    if qi != quiz["current"]:
        return False
    result = record_answer(quiz_id, text)
    say(f"[{quiz['session']}] ✅ \"{tail(text, 200)}\". {result}")
    return True


# ---- photos and files from the phone ---------------------------------------------
# Saved in the bridge's own run/inbox/<session>/ (never inside a project), then handed to the
# session as a file path in the prompt. A caption sends at once; without one the file waits
# for the next message (or /send). An album arrives as several messages: gather them briefly.

TG_FILE_LIMIT = 20 * 1024 * 1024  # Bot API download limit
ATTACH = {}                       # {"session", "paths": [...], "t"}
ATTACH_TTL = 600


def attachment_of(message):
    if message.get("photo"):
        return message["photo"][-1], "photo.jpg"  # sizes come smallest first
    doc = message.get("document")
    if doc:
        return doc, doc.get("file_name") or "file"
    return None


def inbox_dir(session):
    path = os.path.join(RUN_DIR, "inbox", re.sub(r"[^a-z0-9_-]", "_", session))
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


async def download(client, file_id, session, name):
    meta = await tg_call(client, "getFile", file_id=file_id)
    file_path = ((meta or {}).get("result") or {}).get("file_path")
    if not file_path:
        return None
    r = await client.get(f"{TG_BASE}/file/bot{TG_TOKEN}/{file_path}")
    if r.status_code >= 300:
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[-80:] or "file"
    path = os.path.join(inbox_dir(session), f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}-{safe}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(r.content)
    return path


async def take_attachment(client, message, target):
    info, name = attachment_of(message)
    session = target or active_session()
    if not session or session not in tmuxctl.shared_names():
        return say(NO_SESSION)
    if (info.get("file_size") or 0) > TG_FILE_LIMIT:
        return say("That file is over 20 MB, the most a Telegram bot can download.")
    if ATTACH.get("session") not in (None, session) or time.time() - ATTACH.get("t", 0) > ATTACH_TTL:
        ATTACH.clear()
    path = await download(client, info["file_id"], session, name)
    if not path:
        return say("Could not download that file from Telegram. Try again.")
    ATTACH.setdefault("paths", []).append(path)
    ATTACH.update(session=session, t=time.time())
    caption = (message.get("caption") or "").strip()
    if caption:
        ATTACH["caption"] = caption
    if caption or message.get("media_group_id"):
        if not ATTACH.get("flush"):  # an album: let the rest of it arrive, then send once
            ATTACH["flush"] = asyncio.create_task(flush_album(session))
        return
    count = len(ATTACH["paths"])
    note(f"[{session}] 📎 {count} file{'s' if count > 1 else ''} attached. Your next message goes with "
         f"{'them' if count > 1 else 'it'} (or /send to send now).")


async def flush_album(session):
    await asyncio.sleep(2.5)
    ATTACH.pop("flush", None)
    if ATTACH.get("caption"):
        await send_attachments(ATTACH.pop("caption"), session)
    elif ATTACH.get("paths"):
        count = len(ATTACH["paths"])
        note(f"[{session}] 📎 {count} files attached. Your next message goes with them (or /send).")


async def send_attachments(text, target):
    session = target or ATTACH.get("session")
    paths = list(ATTACH.get("paths") or [])
    if not paths:
        return say("Nothing attached. Send a photo or a file first.")
    if time.time() - ATTACH.get("t", 0) > ATTACH_TTL:
        ATTACH.clear()
        return say("The attached files expired (10 min). Send them again.")
    ask = clean_text(text) or "I sent you this from my phone. Look at it and tell me what you see."
    if ask[0] in "!&#":  # same rule as typed text: "!" would run a shell command in the input box
        state = tmuxctl.state(session) if session in tmuxctl.shared_names() else "gone"
        warn_send(session, state, "unsafe attachment prompt prefix")
        return say(f"Refused: a message starting with {ask[0]} could run outside the agent's prompt.")
    # One line: a line break typed into the agent's input box would submit the message early.
    prompt = f"{ask} (Attached from my phone, open with your file tools: {' '.join(paths)})"
    state = tmuxctl.state(session) if session in tmuxctl.shared_names() else "gone"
    if state == "busy" and TRANSPORT == "telegram":
        ATTACH.clear()  # the message carries the file paths now
        return await on_busy(session, prompt)
    if state != "idle":
        warn_send(session, state, REFUSE[state])
        return say(f"[{session}] {REFUSE[state]} Your files stay attached: /send when it is free.")
    ATTACH.clear()
    await deliver(session, prompt)


# ---- voice notes (optional add-on: agb voice-setup) ---------------------------------
# Transcribed on this Mac with whisper.cpp. The phone sees what was heard and taps Send, so a
# mis-heard command never reaches the agent on its own.

VOICE_MAX_SECONDS = 300
VOICES = {}  # id -> {"session", "text", "t"}


def voice_conf():
    try:
        with open(os.path.join(RUN_DIR, "voice.json")) as f:
            conf = json.load(f)
        return conf if all(os.path.exists(conf.get(k, "")) for k in ("whisper", "ffmpeg", "model")) else None
    except (OSError, ValueError):
        return None


def transcribe(conf, audio):
    """ffmpeg -> 16 kHz mono wav -> whisper-cli -> text. Runs in a thread."""
    import subprocess
    wav = audio + ".wav"
    try:
        subprocess.run([conf["ffmpeg"], "-y", "-loglevel", "error", "-i", audio, "-ar", "16000", "-ac", "1", wav],
                       check=True, timeout=60, capture_output=True)
        subprocess.run([conf["whisper"], "-m", conf["model"], "-f", wav, "-l", "auto", "-nt", "-np",
                        "-otxt", "-of", audio], check=True, timeout=180, capture_output=True)
        with open(audio + ".txt") as f:
            return " ".join(f.read().split())
    except (subprocess.SubprocessError, OSError) as e:
        log.warning("transcription failed: %s", type(e).__name__)
        return None
    finally:
        for extra in (wav, audio + ".txt"):
            if os.path.exists(extra):
                os.remove(extra)


async def take_voice(client, message, target):
    conf = voice_conf()
    if not conf:
        return say(f"🎙 Voice notes are off on this {MACHINE}. To turn them on, run  agb voice-setup  at the {MACHINE} "
                   "(installs speech-to-text, about 500 MB).")
    info = message.get("voice") or message.get("audio")
    if (info.get("duration") or 0) > VOICE_MAX_SECONDS:
        return say(f"That voice note is over {VOICE_MAX_SECONDS // 60} minutes. Send a shorter one.")
    session = target or active_session()
    if not session or session not in tmuxctl.shared_names():
        return say(NO_SESSION)
    path = await download(client, info["file_id"], session, "voice.oga")
    if not path:
        return say("Could not download that voice note from Telegram. Try again.")
    note(f"[{session}] 🎙 Listening…")
    text = await asyncio.to_thread(transcribe, conf, path)
    if not text:
        return say(f"[{session}] 🎙 Could not make out any words. Try again, or type it.")
    voice_id = secrets.token_hex(2)
    VOICES[voice_id] = {"session": session, "text": text, "t": time.time()}
    say(f"[{session}] 🎙 Heard:\n“{text}”",
        buttons=[[{"text": "✅ Send", "callback_data": f"v:{voice_id}:s"},
                  {"text": "❌ Cancel", "callback_data": f"v:{voice_id}:c"}]])


async def voice_tap(voice_id, choice):
    entry = VOICES.get(voice_id)
    if not entry or time.time() - entry["t"] > ATTACH_TTL:
        VOICES.pop(voice_id, None)
        return "This voice note is no longer waiting.", "expired"
    if choice == "c":
        VOICES.pop(voice_id, None)
        return "Cancelled.", "cancelled"
    session, text = entry["session"], clean_text(entry["text"])
    if text[:1] in tuple("!&#"):
        VOICES.pop(voice_id, None)
        state = tmuxctl.state(session) if session in tmuxctl.shared_names() else "gone"
        warn_send(session, state, "unsafe voice prompt prefix")
        return "Refused: it starts with a character that could run outside the agent.", "refused"
    state = tmuxctl.state(session) if session in tmuxctl.shared_names() else "gone"
    if state == "busy":
        VOICES.pop(voice_id, None)
        if tmuxctl.agent(session) == "claude":
            ok = await on_busy(session, text)
            return ("In Claude's queue.", "in Claude's queue") if ok else ("Send unconfirmed.", "unconfirmed")
        hold_for_busy(session, text)
        return f"{session} is busy: choose below.", "busy: see the next message"
    if state != "idle":
        warn_send(session, state, REFUSE[state])
        return f"{session} is {state}. Tap Send again when it is free.", None
    VOICES.pop(voice_id, None)
    if await deliver(session, text):
        return "Sent.", "sent"
    return "Send unconfirmed. Check the session.", "unconfirmed"


async def handle_tg_update(client, update):
    THREAD.set(thread_of_update((update.get("callback_query") or {}).get("message") or update.get("message")))
    if "callback_query" in update:
        return await handle_tg_callback(client, update["callback_query"])
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    edited = "message" not in update
    chat = message.get("chat", {})
    text = message.get("text") or ""
    paired = tg_chat()
    if not paired:
        return await try_pair(client, chat, text)
    if str(chat.get("id")) != paired:
        log.warning("ignored a Telegram message from a chat that is not paired")
        return
    inserted = DB.execute("insert or ignore into seen_msg_ids values(?,?)",
                          (f"tg:{update.get('update_id')}", time.time()))
    if inserted.rowcount == 0:
        return
    if any(key in message for key in SERVICE_KEYS):
        return
    kv_set("last_inbound", time.time())
    if time.time() - int(message.get("edit_date" if edited else "date", 0)) > MAX_MESSAGE_AGE:
        STALE["count"] += 1  # summarised once per poll by telegram_loop, not one reply each
        return
    if edited:
        return await take_edit(client, message)
    target = session_of_topic(message) or session_of_reply(message.get("reply_to_message") or {})
    if message.get("voice") or message.get("audio"):
        return await take_voice(client, message, target)
    if attachment_of(message):
        return await take_attachment(client, message, target)
    if not text:
        return say("That kind of message is not supported yet. Send text, a photo or a file.")
    text = re.sub(r"^(/\w+)@\w+", r"\1", text.strip())  # /list@MyBot -> /list
    if text.lower() in ("/start", "/pair") or text.lower().startswith("/pair "):
        text = "/help"
    if await take_pin(client, message, text):
        return
    if take_folder_name(text):
        return
    if take_typed_answer(text):
        return
    thread = message.get("message_thread_id")
    if (thread and message.get("is_topic_message") and topics_on() and not target
            and not text.startswith("/")):
        return await offer_thread(client, message, text)
    if ATTACH.get("paths") and not text.startswith("/"):
        return await send_attachments(text, target)
    if text.lower() == "/send":
        return await send_attachments("", target)
    if not text.startswith("/"):
        remember_prompt(message, target)
    await handle_text(text, target=target)
    await drop_loose_topic(client, message, text)


# ---- edited messages ---------------------------------------------------------------------
# Editing a message that went to a session sends the new text to that same session, marked as
# an edit, so the agent answers it. Edits to anything else (commands, answers, PINs) are not re-run.

EDIT_PREFIX = "I edited an earlier message. It now says: "


def remember_prompt(message, target):
    """Which session a phone message went to, so an edit of it goes there too."""
    session = target or active_session()
    if session and message.get("message_id"):
        DB.execute("insert or replace into msg_sessions values(?,?,?)",
                   (-int(message["message_id"]), session, time.time()))  # negative: our own messages
        if tmuxctl.state(session) == "idle":  # busy: the running turn keeps its own message
            TURNS[session] = {"t": time.time(), "message_id": message["message_id"]}


async def take_edit(client, message):
    text = (message.get("text") or "").strip()
    if text and looks_like_pin(text):
        await tg_call(client, "deleteMessage", chat_id=tg_chat(), message_id=message.get("message_id"))
        return say("That message was your PIN, so it was deleted and NOT sent to any session.")
    row = DB.execute("select session from msg_sessions where message_id=?",
                     (-int(message.get("message_id") or 0),)).fetchone()
    if not row:
        return note("Edits only count for messages sent to a session. Send it again as a new message.")
    if not text:
        return note(f"[{row['session']}] Only edited text is passed on. Send it again as a new message.")
    await handle_text(EDIT_PREFIX + text, target=row["session"])


async def telegram_loop():
    offset = int(kv_get("tg_offset", "0") or 0)
    async with httpx.AsyncClient(timeout=TG_POLL + 15) as client:
        await tg_call(client, "deleteWebhook")  # getUpdates refuses to work while a webhook is set
        await tg_call(client, "setMyCommands",
                      commands=[{"command": c, "description": d} for c, d in TG_COMMANDS])
        while True:
            if tg_chat():
                await topics_default(client)
                await ensure_new_chat(client)
            try:
                r = await client.post(tg_url("getUpdates"), json={
                    "offset": offset, "timeout": TG_POLL,
                    "allowed_updates": ["message", "edited_message", "callback_query"]})
                data = r.json()
            except (httpx.HTTPError, ValueError) as e:
                log.warning("telegram poll failed: %s", type(e).__name__)
                await asyncio.sleep(min(5, TG_ERROR_WAIT))
                continue
            if not data.get("ok"):
                code = data.get("error_code")
                # 401 bad token, 409 another bridge is polling the same bot.
                log.warning("telegram poll error %s: %s", code, data.get("description", "")[:120])
                await asyncio.sleep(TG_AUTH_WAIT if code == 401 else TG_ERROR_WAIT)
                continue
            for update in data.get("result", []):
                offset = max(offset, update["update_id"] + 1)
                kv_set("tg_offset", offset)  # saved first: a crashing update is never replayed
                try:
                    await handle_tg_update(client, update)
                except Exception:
                    log.exception("telegram update handling failed")
            if STALE["count"]:
                n, STALE["count"] = STALE["count"], 0
                say(f"Ignored {n} message{'s' if n > 1 else ''} older than 5 minutes (sent while the bridge "
                    f"was off or the {MACHINE} was asleep). Send again if you still want it.")


# ---- public port ------------------------------------------------------------

public_app = App()


@public_app.get("/webhook")
async def webhook_verify(request: Request):
    q = request.query_params
    if VERIFY_TOKEN and q.get("hub.mode") == "subscribe" and hmac.compare_digest(
            q.get("hub.verify_token", ""), VERIFY_TOKEN):
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


@public_app.post("/webhook")
async def webhook(request: Request):
    raw = await request.body()
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not APP_SECRET or not hmac.compare_digest(request.headers.get("x-hub-signature-256", ""), expected):
        raise HTTPException(403)
    data = json.loads(raw)
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            for status in change.get("value", {}).get("statuses", []):
                note_status(status)
            for message in change.get("value", {}).get("messages", []):
                try:
                    await handle_message(message)
                except Exception:
                    log.exception("message handling failed")
    return JSONResponse({"ok": True})


# ---- startup ----------------------------------------------------------------

KEEP_HISTORY = 7 * 86400  # what was sent to the phone is not kept on disk longer than this


def purge_history():
    """Delete old message text from the database: sent (or failed) messages, hook events, approval
    cards. Queued messages stay whatever their age. Called at start-up and once a day."""
    cutoff = time.time() - KEEP_HISTORY
    DB.execute("delete from outbox where status != 'queued' and coalesce(created, 0) < ?", (cutoff,))
    DB.execute("delete from events where t < ?", (cutoff,))
    DB.execute("delete from pages where t < ?", (cutoff,))
    DB.execute("delete from seen_msg_ids where t < ?", (cutoff,))
    old = "select id from approvals where status != 'pending' and coalesce(created, 0) < ?"
    DB.execute(f"delete from cards where approval in ({old})", (cutoff,))
    DB.execute(f"delete from approvals where id in ({old})", (cutoff,))


def setup():
    global DB, HOOK_TOKEN
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    token_path = os.path.join(RUN_DIR, "hook_token")
    if not os.path.exists(token_path):
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(token_path) as f:
        HOOK_TOKEN = f.read().strip()
    DB = sqlite3.connect(DB_PATH, isolation_level=None)
    DB.row_factory = sqlite3.Row
    DB.execute("pragma journal_mode=wal")
    DB.execute("pragma secure_delete=on")  # deleted rows are overwritten, not just unlinked
    DB.executescript(SCHEMA)
    have = [r["name"] for r in DB.execute("pragma table_info(outbox)")]
    for column in ("buttons", "fmt", "kind", "filename", "caption", "card", "meta"):
        if column not in have:
            DB.execute(f"alter table outbox add column {column} text")
    # A hook waiting on an old process lost its connection, so its prompt is back at the terminal.
    DB.execute("update approvals set status='orphaned' where status='pending'")
    purge_history()
    for folder, _, files in os.walk(os.path.join(RUN_DIR, "inbox")):
        for name in files:  # files from the phone are kept for a week
            path = os.path.join(folder, name)
            if os.path.getmtime(path) < time.time() - 7 * 86400:
                os.remove(path)
    if TRANSPORT == "telegram":
        required = (("TELEGRAM_BOT_TOKEN", TG_TOKEN),)
        if not tg_chat():
            new_pair_code(reuse=True)
        elif os.path.exists(pair_code_path()):
            os.remove(pair_code_path())
    else:
        required = (("WHATSAPP_APP_SECRET", APP_SECRET), ("WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN),
                    ("WHATSAPP_TOKEN", WA_TOKEN), ("WHATSAPP_PHONE_ID", WA_PHONE_ID),
                    ("MY_WHATSAPP_NUMBER", MY_NUMBER))
    log.info("transport: %s", TRANSPORT)
    missing = [k for k, v in required if not v]
    if missing:
        log.warning("not set yet: %s", ", ".join(missing))


async def serve():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    setup()
    apps = [(hook_app, HOOK_PORT)]
    if TRANSPORT == "whatsapp":
        apps.append((public_app, PUBLIC_PORT))
    servers = [http_serve(app, "127.0.0.1", port) for app, port in apps]
    log.info("listening on 127.0.0.1:%s", ", ".join(str(port) for _, port in apps))
    workers = [asyncio.create_task(outbox_loop()), asyncio.create_task(agy_watch_loop()),
               asyncio.create_task(update_loop())]
    if TRANSPORT == "telegram" and TG_TOKEN:
        workers.append(asyncio.create_task(telegram_loop()))
        kv_set("board_text", "")  # redraw the board after every start (it may say "bridge off")
        workers.append(asyncio.create_task(board_loop()))
        workers.append(asyncio.create_task(working_loop()))
        workers.append(asyncio.create_task(card_loop()))
        workers.append(asyncio.create_task(new_chat_loop()))
    try:
        await asyncio.gather(*servers)
    finally:
        for w in workers:
            w.cancel()


def run():
    config.ensure_home()
    asyncio.run(serve())


if __name__ == "__main__":
    run()
