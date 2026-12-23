"""Files an agent made in a turn, for the phone.

Three ways a file is found, because agents make files in three ways:
- a file tool wrote it (Write / Edit, agy's write_file, a Codex patch): the PostToolUse hook names it;
- a command made it (a script that draws a chart, a PDF export): its path is usually in the
  command or in the agent's reply ("saved to out/report.pdf");
- a command made it and nobody named it: the session's folder is searched, within limits, for
  output files changed during the turn.

Output files (pictures, PDFs, office documents, archives, sound, video) are sent by themselves.
Everything else the agent wrote (code, text, data) is only offered, behind a button.

Never sent: credential and hidden files, anything in AgentBridge's own folders, anything that is
not a regular file, anything over Telegram's 50 MB. A text file goes through the same redaction
as every message. Read-only: nothing here changes a file.
"""
import os
import re
import time

from . import policy

IMAGES = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "heic", "svg"}
DOCS = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "rtf", "epub"}
ARCHIVES = {"zip", "tar", "gz", "tgz", "bz2", "xz", "7z"}
MEDIA = {"mp3", "wav", "m4a", "ogg", "flac", "mp4", "mov", "webm", "mkv", "avi"}
OUTPUT = IMAGES | DOCS | ARCHIVES | MEDIA
PHOTO = {"png", "jpg", "jpeg", "webp"}   # shown as a picture in the chat, not as a file
PHOTO_BYTES = 10 * 1024 * 1024           # Bot API: a photo is at most 10 MB
MAX_BYTES = 50 * 1024 * 1024             # Bot API: a file a bot sends is at most 50 MB
MAX_SEND = 10        # files sent by themselves after one turn; the rest are offered
MAX_OFFER = 30       # files behind one button
BULK = 10            # more un-named new output files than this is a build or a checkout: offered, not sent
MAX_NAMED = 400      # paths remembered per turn
SCAN_ENTRIES = 20000
SCAN_SECS = 2.0
SKIP_DIRS = {"node_modules", "__pycache__", "site-packages", "venv", "Pods"}
SECRET_EXT = {"key", "pem", "p12", "pfx", "jks", "keystore", "kdbx", "ovpn", "asc", "gpg"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

PATCH = re.compile(r"^\*\*\* (?:Add|Update) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.M)
QUOTED = re.compile(r"`([^`\n]{1,300})`|\"([^\"\n]{1,300})\"|'([^'\n]{1,300})'|\]\(([^)\n]{1,300})\)")
HAS_EXT = re.compile(r"\.[A-Za-z0-9]{1,8}$")
EDGES = "'\"`()[]<>{},;:!*="


def ext(path):
    return os.path.splitext(str(path))[1][1:].lower()


def is_output(path):
    return ext(path) in OUTPUT


def is_photo(name, size):
    return ext(name) in PHOTO and size <= PHOTO_BYTES


def size_text(n):
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def paths_in_text(text):
    """Things in a reply or a command that look like a file name. Most will not exist; the
    caller keeps the ones that do."""
    text = str(text or "")[:60000]
    found = []
    for groups in QUOTED.findall(text):
        found.append(next(g for g in groups if g))
    for token in text.split():
        token = token.strip(EDGES).rstrip(".")
        if token:
            found.append(token)
    out, seen = [], set()
    for raw in found:
        raw = raw.strip().strip(EDGES).rstrip(".")
        if raw.lower().startswith("file://"):
            raw = re.sub(r"^file://(localhost)?(/(?=[A-Za-z]:))?", "", raw, flags=re.I)
        if not HAS_EXT.search(raw) or "://" in raw or len(raw) > 300 or raw in seen:
            continue
        seen.add(raw)
        out.append(raw)
        if len(out) >= MAX_NAMED:
            break
    return out


def paths_in_tool(tool, tool_input):
    """The files one finished tool call wrote, or may have written (a command's arguments)."""
    if not isinstance(tool_input, dict):
        return []
    out = []
    if tool in WRITE_TOOLS:
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if path:
            out.append(str(path))
    for value in tool_input.values():
        if isinstance(value, list):
            value = " ".join(map(str, value))
        if isinstance(value, str) and "*** " in value:  # a Codex patch, whatever the field is called
            out += [a or b for a, b in PATCH.findall(value)]
    command = tool_input.get("command")
    if isinstance(command, list):
        command = " ".join(map(str, command))
    if isinstance(command, str) and "*** Begin Patch" not in command:
        out += paths_in_text(command)
    return out[:MAX_NAMED]


def refused(path):
    """Why this file never goes to the phone, or None. `path` is resolved first, so a link to a
    secret is judged as the secret."""
    try:
        real = os.path.realpath(path)
        if not os.path.exists(real):
            return "it is gone"
        if not os.path.isfile(real):
            return "not a file"
    except (OSError, ValueError):
        return "not a file"
    shown = real.replace("\\", "/")
    name = os.path.basename(real)
    if name.startswith("."):
        return "hidden file"
    if ext(name) in SECRET_EXT or re.search(policy.CREDS, shown, re.I):
        return "credential file"
    if re.search(policy.SELF, shown, re.I):
        return "settings file"
    for root in policy.ROOTS:
        root = os.path.realpath(root)
        if real == root or real.startswith(root.rstrip("\\/") + os.sep):
            return "AgentBridge's own file"
    return None


def resolve(raw, cwd):
    """A named path as a real, existing file, or None."""
    try:
        path = os.path.expanduser(str(raw))
        if not os.path.isabs(path):
            if not cwd:
                return None
            path = os.path.join(cwd, path)
        path = os.path.realpath(path)
        return path if os.path.isfile(path) else None
    except (OSError, ValueError):
        return None


def scan(folder, since, deadline=None):
    """Output files under `folder` changed at or after `since`. Bounded: hidden folders and
    dependency folders are skipped, and it stops after SCAN_ENTRIES entries or SCAN_SECS."""
    found, seen = [], 0
    deadline = deadline or time.time() + SCAN_SECS
    try:
        folder = os.path.realpath(folder)
        home = os.path.realpath(os.path.expanduser("~"))
    except (OSError, ValueError):
        return found
    if not os.path.isdir(folder) or folder == home or os.path.dirname(folder) == folder:
        return found  # the home folder or a drive: far too much, and not a project
    for here, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        for name in files:
            seen += 1
            if name.startswith(".") or ext(name) not in OUTPUT:
                continue
            path = os.path.join(here, name)
            try:
                if os.path.getmtime(path) >= since:
                    found.append(path)
            except OSError:
                pass
        if seen > SCAN_ENTRIES or time.time() > deadline:
            break
    return found


def _entry(path):
    return {"path": path, "name": os.path.basename(path), "size": os.path.getsize(path)}


def _digest(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.digest()


def _without_copies(files):
    """An agent often makes a file in a scratch folder and then copies it to where it was asked
    for: two paths, one file. Of files with the same name, size and content, the first is kept."""
    kept, by_look = [], {}
    for f in files:
        twins = by_look.setdefault((f["name"], f["size"]), [])
        try:
            if twins and f["size"] <= MAX_BYTES and any(_digest(f["path"]) == _digest(t["path"]) for t in twins):
                continue
        except OSError:
            pass
        twins.append(f)
        kept.append(f)
    return kept


def _inside(path, folders):
    for folder in folders:
        if folder and path.startswith(os.path.realpath(folder).rstrip(os.sep) + os.sep):
            return True
    return False


def collect(named, folders, cwd, since, reply=None):
    """What to do with a turn's files: (send, offer, too_big, left_out).

    named:   paths from tools, commands and the reply, as written (relative to cwd or absolute)
    folders: searched for output files nobody named
    since:   when the turn began; older files are not this turn's
    send = sent by themselves, offer = behind the button, too_big = over Telegram's limit,
    left_out = how many more there were than one button can hold.
    reply:   the agent's last message. Given, an output file outside the folders goes by itself
             only if the reply names it: agents make previews in /tmp just to check their work."""
    since = since - 1  # file times can be a little coarser than the clock
    send, offer, too_big, seen = [], [], [], set()

    def fresh(path):
        try:
            return (path not in seen and os.path.getmtime(path) >= since and os.path.getsize(path) > 0
                    and not refused(path))
        except OSError:
            return False

    for raw in named:
        path = resolve(raw, cwd)
        if not path or not fresh(path):
            continue
        seen.add(path)
        wanted = is_output(path) and (reply is None or _inside(path, folders)
                                      or os.path.basename(path) in reply)
        (send if wanted else offer).append(_entry(path))
    deadline = time.time() + SCAN_SECS
    unnamed = []
    for folder in folders:
        if not folder:
            continue
        for path in scan(folder, since, deadline):
            path = os.path.realpath(path)
            if fresh(path):
                seen.add(path)
                unnamed.append(_entry(path))
    unnamed.sort(key=lambda f: f["path"])
    if len(unnamed) > BULK:
        offer = unnamed + offer
    else:
        send += unnamed
    # a copy of a sent file is not offered either; of two copies, the one in the project is kept
    both = _without_copies(sorted(send + offer, key=lambda f: not _inside(f["path"], folders)))
    send, offer = [f for f in both if f in send], [f for f in both if f in offer]
    for group in (send, offer):
        too_big += [f for f in group if f["size"] > MAX_BYTES]
        group[:] = [f for f in group if f["size"] <= MAX_BYTES]
    offer = send[MAX_SEND:] + offer
    return send[:MAX_SEND], offer[:MAX_OFFER], too_big, max(0, len(offer) - MAX_OFFER)


def read_for_phone(path, redact):
    """The bytes to send: (data, hidden, why). data None = do not send, `why` says why.
    A text file is redacted like a message (hidden = something was replaced); an output file
    (picture, PDF...) goes as it is."""
    why = refused(path)
    if why:
        return None, False, why
    try:
        if os.path.getsize(path) > MAX_BYTES:
            return None, False, "over Telegram's 50 MB"
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError:
        return None, False, "it is gone"
    if not data:
        return None, False, "it is empty"
    if is_output(path) or b"\0" in data[:8192]:
        return data, False, None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data, False, None
    clean = redact(text)
    return clean.encode("utf-8"), clean != text, None
