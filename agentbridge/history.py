"""Past conversations of Claude, Codex and agy in one folder, newest first (phone: /new -> ↩ Resume).

Read-only peeks into each agent's own files. These formats are the agents' internals and can
change: any surprise gives an empty list, and the phone then offers "resume the last one" instead.
Each entry: {"id": conversation id, "title": one line, "when": unix time of the last activity}.
"""
import datetime
import glob
import json
import os
import re
import sqlite3
import subprocess
from urllib.parse import unquote, urlparse

ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{7,63}")
HEAD_LINES = 400        # Claude: the first user message and cwd are near the top
TAIL_BYTES = 256 * 1024  # Claude: the newest title is near the end


def norm(path):
    """Comparable form of a folder: real path; on Windows also case-folded, without the long-path prefix."""
    path = str(path or "")
    if path.startswith("\\\\?\\"):
        path = path[4:]
    path = os.path.normcase(os.path.realpath(path))
    return path.rstrip("\\/") or path


def conversations(agent, folder, limit=40):
    """Newest first. folder=None: every folder (like Ctrl+A in Claude's /resume); each entry then
    also has "folder", where it is resumed."""
    folder = os.path.realpath(os.path.expanduser(folder)) if folder else None
    reader = {"claude": claude, "codex": codex, "agy": agy}.get(agent)
    if not reader:
        return []
    try:
        found = reader(folder, limit)
    except Exception:  # someone else's format: never let it break /new
        return []
    found = [c for c in found if c.get("id") and ID_RE.fullmatch(c["id"])]
    found.sort(key=lambda c: c["when"], reverse=True)
    return found[:limit]


def one_line(text, width=200):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= width else text[:width - 1] + "…"


def _same(path, folder):
    return bool(path) and (path == folder or norm(path) == norm(folder))


def uri_path(uri):
    """file:///Users/a%20b -> /Users/a b;  file:///C:/Users/x -> C:\\Users\\x on Windows."""
    from urllib.request import url2pathname
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return ""
    return url2pathname(parsed.path) if os.name == "nt" else unquote(parsed.path)


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)


# ---- Claude: ~/.claude/projects/<folder with every non-alphanumeric as ->/<session id>.jsonl ----

def title_of(agent, conversation, folder=None):
    """The name of one conversation (/rename beats the automatic title), or "" while it has none."""
    if agent == "claude":
        root = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")
        if not ID_RE.fullmatch(conversation or ""):
            return ""
        for path in glob.glob(os.path.join(root, "*", conversation + ".jsonl")):
            entry = _claude_file(path, None)
            if entry:
                return entry["title"]
        return ""
    for where in ([folder] if folder else []) + [None]:
        for entry in conversations(agent, where):
            if entry["id"] == conversation:
                return entry["title"]
    return ""


def claude(folder, limit):
    root = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")
    project = re.sub(r"[^A-Za-z0-9]", "-", folder) if folder else "*"
    files = glob.glob(os.path.join(root, project, "*.jsonl"))
    files.sort(key=os.path.getmtime, reverse=True)
    out = []
    for path in files[:limit * 2]:  # some are empty or belong to a look-alike folder name
        entry = _claude_file(path, folder)
        if entry:
            out.append(entry)
        if len(out) >= limit:
            break
    return out


def _claude_text(message):
    content = (message or {}).get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return content if isinstance(content, str) else ""


def _claude_file(path, folder):
    cwd, first = None, ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f):
            if i >= HEAD_LINES or (cwd and first):
                break
            try:
                d = json.loads(line)
            except ValueError:
                continue
            cwd = cwd or d.get("cwd")
            if not first and d.get("type") == "user" and not d.get("isMeta") and not d.get("isSidechain"):
                text = _claude_text(d.get("message")).strip()
                if text and not text.startswith("<"):  # <command-name>, <local-command-...>: not typed text
                    first = text
    if not first or (folder and cwd and not _same(cwd, folder)) or (not folder and not cwd):
        return None
    titles = {}  # the newest of each kind; a name given with /rename beats the automatic one
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        f.seek(max(0, size - TAIL_BYTES))
        for line in f.read().decode("utf-8", "replace").splitlines():
            if '"custom-title"' in line or '"ai-title"' in line:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "custom-title" and d.get("customTitle"):
                    titles["custom"] = d["customTitle"]
                elif d.get("type") == "ai-title" and d.get("aiTitle"):
                    titles["ai"] = d["aiTitle"]
    title = titles.get("custom") or titles.get("ai") or first
    return {"id": os.path.basename(path)[:-len(".jsonl")], "title": one_line(title),
            "when": os.path.getmtime(path), "folder": cwd or folder}


def claude_background(argv):
    """Claude conversations now running in Claude's own background daemon: {session id: entry}.
    argv: the claude command line for `claude agents --json` (cli.windows_agent_command'ed).
    `claude --resume <id>` with our hooks refuses those (see cli.hold_on_error)."""
    try:
        out = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return {a["sessionId"]: a for a in json.loads(out)
                if isinstance(a, dict) and a.get("kind") == "background" and a.get("sessionId")}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return {}


def idle_background(entry):
    """A background session that is not working nor waiting on a question: safe to stop."""
    return entry.get("status") == "idle" or entry.get("state") == "done"


# ---- Codex: the threads table in ~/.codex/state_<n>.sqlite ----------------------------------------

def codex(folder, limit):
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    dbs = sorted(glob.glob(os.path.join(home, "state_*.sqlite")),
                 key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0))
    if not dbs:
        return []
    with _ro(dbs[-1]) as db:
        rows = db.execute(
            "select id, name, title, first_user_message, updated_at, cwd from threads"
            " where archived = 0 and thread_source = 'user' and source in ('cli', 'vscode')"
            " and first_user_message != '' order by updated_at desc limit ?", (limit * 20,)).fetchall()
    return [{"id": r[0], "title": one_line(r[1] or r[2] or r[3]), "when": float(r[4] or 0), "folder": r[5]}
            for r in rows if r[5] and (not folder or _same(r[5], folder))][:limit]


# ---- agy: conversation_summaries in ~/.gemini/antigravity-cli ----------------------------------

def _when(text):
    text = re.sub(r"(\.\d{6})\d+", r"\1", str(text))  # nanoseconds: Python takes 6 digits
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def agy(folder, limit):
    path = os.path.expanduser("~/.gemini/antigravity-cli/conversation_summaries.db")
    if not os.path.exists(path):
        return []
    with _ro(path) as db:
        rows = db.execute(
            "select conversation_id, title, preview, last_modified_time, workspace_uris"
            " from conversation_summaries where nesting_depth = 0 and parent_conversation_id = ''"
            " order by last_modified_time desc limit ?", (limit * 20,)).fetchall()
    out = []
    for cid, title, preview, modified, uris in rows:
        try:
            dirs = [uri_path(u) for u in json.loads(uris or "[]")]
        except ValueError:
            continue
        dirs = [d for d in dirs if d]
        here = [d for d in dirs if _same(d, folder)] if folder else dirs[:1]
        if here:
            out.append({"id": cid, "title": one_line(title or preview), "when": _when(modified), "folder": here[0]})
    return out[:limit]
