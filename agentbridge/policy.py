"""Remote block list, checked in the PreToolUse hook so it works in auto and manual
mode and even when the bridge is down. Command matching is best effort: it stops
ordinary dangerous commands, not code written to get around it."""
import os
import re
import ntpath
import sys

from . import config

_PKG = os.path.dirname(os.path.realpath(__file__))
# A source checkout (pyproject.toml next to the package) is protected as a whole.
ROOT = os.path.dirname(_PKG) if os.path.exists(os.path.join(os.path.dirname(_PKG), "pyproject.toml")) else _PKG
DATA = os.path.realpath(config.HOME)
ROOTS = (ROOT, DATA)  # the bridge's code and its data (PIN, tokens, turn markers) are off limits

CREDS = (r"(\.env\b(?!\.example)|\.ssh/|\.aws/|\.gnupg/|\.netrc\b|\.npmrc\b|\.pypirc\b"
         r"|\bcredentials(\.json)?\b|\bid_(rsa|ed25519|ecdsa)\b|\.pem\b|\.p12\b|/Keychains?/)")
SELF = r"(\.claude/settings|\bhooks\.json\b)"

BASH_RULES = [
    (r"\brm\s+(-\S+\s+)*-[a-zA-Z]*[rR]", "recursive delete"),
    (r"\brm\b.*\s--recursive\b", "recursive delete"),
    (r"\bfind\b.*\s-delete\b", "find -delete"),
    (r"\bxargs\b.*\brm\b", "xargs rm"),
    (r"\b(sudo|doas)\b|\bsu\s+-", "root access"),
    (r"\bgit\b(\s+-\S+(\s+\S+)?)*\s+push\b", "git push"),
    (r"\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-\S*f|\bgit\s+branch\s+-D\b", "destructive git"),
    (r"\b(curl|wget)\b.*\|\s*(sudo\s+)?(\S*/)?(ba|z|da|k|fi)?sh\b", "pipe to shell"),
    (r"\b(curl|wget)\b.*\|\s*(\S*/)?(python\d?(\.\d+)?|node|perl|ruby)\b", "pipe to interpreter"),
    (r"\bbase64\b.*\|\s*(ba|z)?sh\b", "pipe to shell"),
    (r"\bchmod\s+(-\S+\s+)*0?777\b|\bchown\s+-R\b", "broad permission change"),
    (r"\bmkfs\b|\bdd\b.*\bof=/dev/|\bdiskutil\s+erase", "disk write"),
    (r"\blaunchctl\b|\bcsrutil\b|\bspctl\b|\bsecurity\s+(find|dump|delete)-", "system change"),
    (r"\btmux\b", "tmux from inside a bridged session"),
    (r"dangerously-skip-permissions|\bbypassPermissions\b", "permission bypass"),
    # dropping the variables that switch the hooks on would run a delegated agent unfiltered
    (r"(\bunset\s+(-\S+\s+)*|(\s-u\s*|--unset[= ]))['\"]?(AGENTBRIDGE_|AB_)\w+"
     r"|\b(AGENTBRIDGE_SESSION|AB_AGENT|AB_PROJECT)=|\benv\s+(-i\b|--ignore-environment\b|-\s)",
     "permission bypass"),
    (CREDS, "credential file"),
    (SELF, "bridge or Claude settings"),
]

# These supplement the existing Unix rules only on Windows.
WINDOWS_RULES = [
    # $env:AB_AGENT=..., Remove-Item Env:\AGENTBRIDGE_SESSION: switching the hooks off
    (r"\benv:\\?(AGENTBRIDGE_|AB_)|\bset\s+\"?(AGENTBRIDGE_|AB_)\w+=", "permission bypass"),
    (r"\bremove-item\b[^\n|;&]*(?:-recurse|-force)\b", "recursive delete"),
    (r"\b(?:rm|ri|del|erase|rd|rmdir)\b[^\n|;&]*\s-(?:[a-z]*r[a-z]*|recurse)\b", "recursive delete"),
    (r"\b(?:rd|rmdir|del|erase)\b[^\n|;&]*\s/s(?:\s|$)", "recursive delete"),
    (r"(?:^|[;&|])\s*(?:format(?:\.com)?|diskpart(?:\.exe)?)(?:\s|$)", "disk write"),
    (r"\breg(?:\.exe)?\s+(?:add|delete)\b|\bset-executionpolicy\b|\b(?:icacls|takeown|bcdedit)(?:\.exe)?\b", "system change"),
    (r"\b(?:iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n|]*\|\s*(?:iex|invoke-expression)\b", "pipe to shell"),
]
WINDOWS_CREDS = CREDS.replace("/", r"[\\/]")
WIN_PREFIX = r"(?:[A-Za-z]:[\\/]|\\\\|%[A-Za-z_][A-Za-z0-9_]*%[\\/])"
WIN_DEST = (r'(?P<double>"' + WIN_PREFIX + r'[^"\r\n]*")|'
            r"(?P<single>'" + WIN_PREFIX + r"[^'\r\n]*')|"
            r"(?P<bare>" + WIN_PREFIX + r"[^\s\"'|;>]*)")


def _windows_path(raw, base):
    # Expand Windows environment variables even when the tests run on another OS.
    raw = re.sub(r"%([^%]+)%", lambda m: next((v for k, v in os.environ.items() if k.lower() == m[1].lower()), m[0]), raw)
    return ntpath.normcase(ntpath.normpath(ntpath.join(base, raw)))


def _windows_inside(path, base):
    try:
        return ntpath.commonpath([path, base]) == base
    except ValueError:
        return False


def _windows_write_reason(raw, project, scratch):
    path = _windows_path(raw, project)
    if re.search(WINDOWS_CREDS, path, re.I):
        return "credential file"
    if re.search(SELF.replace("/", r"[\\/]"), path, re.I):
        return "bridge or Claude settings"
    roots = [_windows_path(root, project) for root in ROOTS]
    project_path = _windows_path(project, project)
    if any(_windows_inside(path, root) and not _windows_inside(project_path, root) for root in roots):
        return "touches AgentBridge itself"
    allowed = [project_path] + ([_windows_path(scratch, project)] if scratch else [])
    if not any(_windows_inside(path, root) for root in allowed):
        return "write outside the project"
    return None


PATH_KEYS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
             "NotebookEdit": "notebook_path", "Read": "file_path"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def _inside(path, base):
    return path == base or path.startswith(base.rstrip("/") + "/")


PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", re.M)
PATCH_MOVE = re.compile(r"^\*\*\* Move to: (.+?)\s*$", re.M)


def _patch_paths(tool_input):
    """codex edits files with a patch ("*** Update File: path"); find every path it touches,
    whatever the tool or field is called."""
    paths = []
    for value in tool_input.values():
        if isinstance(value, str) and "*** " in value:
            paths += PATCH_FILE.findall(value) + PATCH_MOVE.findall(value)
    return paths


def check(tool, tool_input, project, scratch=""):
    """Return a reason string to block, or None to let normal permissions decide."""
    shell_tool = tool == "Bash" or (sys.platform == "win32" and tool == "PowerShell")
    if not shell_tool:
        for raw in _patch_paths(tool_input):
            reason = check("Write", {"file_path": raw}, project, scratch)
            if reason:
                return reason
    if shell_tool:
        command = tool_input.get("command", "")
        if isinstance(command, list):
            command = " ".join(map(str, command))
        if any(root in command for root in ROOTS) or "~/.agentbridge" in command or ".agentbridge/" in command:
            return "touches AgentBridge itself"
        if sys.platform == "win32":
            for pattern, reason in WINDOWS_RULES:
                if re.search(pattern, command, re.I):
                    return reason
            if re.search(WINDOWS_CREDS, command, re.I):
                return "credential file"
            # Inspect destination paths in ordinary shell redirections and write commands.
            for match in re.finditer(r"(?:>{1,2}\s*|\b(?:set-content|add-content|out-file|new-item|copy-item|move-item)\b[^\n|;&]*?)(?:" + WIN_DEST + r")", command, re.I):
                destination = match.group("double") or match.group("single") or match.group("bare")
                reason = _windows_write_reason(destination.strip("\"'"), project, scratch)
                if reason:
                    return reason
        for pattern, reason in BASH_RULES:
            if re.search(pattern, command):
                return reason
        return None

    key = PATH_KEYS.get(tool)
    if not key:
        return None
    raw = tool_input.get(key, "")
    if sys.platform == "win32":
        if re.search(WINDOWS_CREDS, raw, re.I):
            return "credential file"
        if tool in WRITE_TOOLS:
            return _windows_write_reason(raw, project, scratch)
        return None
    path = os.path.realpath(os.path.join(project, os.path.expanduser(raw)))
    if re.search(CREDS, path):
        return "credential file"
    if tool in WRITE_TOOLS:
        if any(_inside(path, root) and not _inside(os.path.realpath(project), root) for root in ROOTS):
            return "touches AgentBridge itself"
        if re.search(SELF, path):
            return "bridge or Claude settings"
        allowed = [os.path.realpath(project)]
        if scratch:
            allowed.append(os.path.realpath(scratch))
        if not any(_inside(path, a) for a in allowed):
            return "write outside the project"
    return None


# ---- who started this turn: the phone or the Mac --------------------------------------
# The block list protects against remote control, so it only applies to turns the phone
# started. The bridge leaves a marker just before it types a phone message; the agent's
# prompt hook turns that into the turn's origin. Unknown origin counts as the phone.
REMOTE_WINDOW = 120  # seconds between the bridge typing a message and the agent's prompt hook
REMOTE_MAX_AGE = 12 * 3600  # a phone message can wait in a busy agent's queue; after this the marker is dropped


def _safe(session):
    return re.sub(r"[^A-Za-z0-9_-]", "_", session)


def _set_turn(run_dir, session, remote):
    path = os.path.join(run_dir, "turns", _safe(session))
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "w") as f:
        f.write("remote" if remote else "local")


def mark_remote(run_dir, session, text):
    """Bridge: about to type `text` (from the phone) into `session`.
    The turn counts as the phone's from this moment: a busy agent can take the message into the
    turn it is already running, with no prompt hook, so waiting for that hook would be too late."""
    import json, time
    path = os.path.join(run_dir, "remote", _safe(session))
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"t": time.time(), "text": " ".join((text or "").split())}, f)
    _set_turn(run_dir, session, True)


def _pending(run_dir, session):
    import json
    try:
        with open(os.path.join(run_dir, "remote", _safe(session))) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def note_prompt(run_dir, session, prompt=None):
    """Prompt hook (claude, codex): record whether this turn came from the phone.
    `prompt` is the text the agent is starting on. A phone message typed while the agent was busy
    is picked up whenever the agent gets to it, so it is recognised by its text, not by how long
    ago it was typed. Without the text, a waiting phone message always counts (stricter)."""
    import time
    pending = _pending(run_dir, session)
    age = time.time() - pending.get("t", 0) if pending else 0
    if pending and age > REMOTE_MAX_AGE:
        pending, used = None, True  # forgotten leftovers must not taint a prompt typed days later
    elif not pending:
        used = False
    else:
        sent = pending.get("text") or ""
        if not isinstance(prompt, str) or not sent:
            remote = age < REMOTE_WINDOW if isinstance(prompt, str) else True
        else:
            remote = sent in " ".join(prompt.split()) or age < REMOTE_WINDOW
        # Not this prompt and typed long ago: the phone message is still waiting in the queue.
        used = remote
        if not remote:
            pending = None
    if used:
        try:
            os.remove(os.path.join(run_dir, "remote", _safe(session)))
        except OSError:
            pass
    remote = bool(pending)
    _set_turn(run_dir, session, remote)
    return remote


def remember_turn(run_dir, session, remote):
    """agy's tool hook: record where the current turn came from (claude/codex: note_prompt)."""
    _set_turn(run_dir, session, remote)


def turn_is_remote(run_dir, session, last_user_input=None):
    """Tool hook: apply the block list? Yes unless this turn is known to come from the Mac.
    agy has no prompt hook, but every tool call carries the prompt that started the turn."""
    import time
    if last_user_input is not None:
        pending = _pending(run_dir, session)
        if not pending:
            return False
        return (pending.get("text") == " ".join(last_user_input.split())
                or time.time() - pending.get("t", 0) < REMOTE_WINDOW)
    try:
        with open(os.path.join(run_dir, "turns", _safe(session))) as f:
            return f.read().strip() != "local"
    except OSError:
        return True


# ---- emergency unlock (PIN from the phone) --------------------------------------------
# While a session is unlocked, phone turns skip the block list, except these: they would let
# an unlock make itself permanent or take over other sessions.
NEVER_UNLOCKED = {"bridge or Claude settings", "touches AgentBridge itself", "permission bypass",
                  "tmux from inside a bridged session"}
UNLOCK_MAX_MIN = 60


def unlock_path(run_dir, session):
    return os.path.join(run_dir, "unlock", _safe(session))


def unlocked_until(run_dir, session):
    import json, time
    try:
        with open(unlock_path(run_dir, session)) as f:
            until = float(json.load(f).get("until", 0))
    except (OSError, ValueError):
        return 0
    return until if until > time.time() else 0


def pin_path(run_dir):
    return os.path.join(run_dir, "pin.json")


def pin_hash(pin, salt):
    import hashlib
    return hashlib.scrypt(pin.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def set_pin(run_dir, pin):
    import json, secrets
    salt = secrets.token_bytes(16)
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
    fd = os.open(pin_path(run_dir), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"salt": salt.hex(), "hash": pin_hash(pin, salt)}, f)


def pin_ok(run_dir, pin):
    import hmac, json
    try:
        with open(pin_path(run_dir)) as f:
            stored = json.load(f)
        return hmac.compare_digest(pin_hash(pin, bytes.fromhex(stored["salt"])), stored["hash"])
    except (OSError, ValueError, KeyError):
        return False
