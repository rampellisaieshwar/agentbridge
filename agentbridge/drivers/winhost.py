"""Terminal driver backed by an abhost process per session."""
import json
import os
import shutil
import subprocess
import sys
import time
import threading

from . import tmux as _screen_logic
from .screen import AGENTS, _lines, _input_box, _codex_input, answer_trust, screen_state

PREFIX = "ab-"
_processes = {}
_processes_lock = threading.Lock()


def _binary():
    override = os.environ.get("ABHOST_BIN")
    if override:
        return override
    name = "abhost.exe" if os.name == "nt" else "abhost"
    bundled = os.path.join(os.path.dirname(os.path.dirname(__file__)), "bin", name)
    return bundled if os.path.isfile(bundled) else (shutil.which(name) or name)


def _run(*args):
    try:
        return subprocess.run([_binary(), *args], capture_output=True, text=True, encoding="utf-8", timeout=5,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None


def _request(command, name, *args):
    result = _run(command, "--name", PREFIX + name, *args)
    if not result or result.returncode:
        return {}
    try:
        value = json.loads(result.stdout)
        return value if isinstance(value, dict) and "error" not in value else {}
    except ValueError:
        return {}


def names():
    result = _run("list")
    if not result or result.returncode:
        return []
    found = []
    for line in result.stdout.splitlines():
        try:
            name = json.loads(line)["name"]
            if name.startswith(PREFIX):
                found.append(name[len(PREFIX):])
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(found)


def alive(name):
    return bool(_request("info", name).get("alive"))


def capture(name, lines=0):
    # abhost currently retains only the visible screen, not scrollback.
    return "\n".join(_request("capture", name).get("lines", [])).rstrip("\n")


def agent(name):
    value = _request("get-option", name, "@ab_agent").get("value")
    return value if value in AGENTS else "claude"


def set_agent(name, agent_name):
    _request("set-option", name, "@ab_agent", agent_name)


def set_folder(name, directory):
    _request("set-option", name, "@ab_folder", directory)


def folder(name):
    """The folder the session was started in (/new ↩ offers to switch to it)."""
    return _request("get-option", name, "@ab_folder").get("value") or ""


def input_lines(name, lines=None, agent_name=None):
    agent_name = agent_name or agent(name)
    lines = _lines(capture(name)) if lines is None else lines
    return _codex_input(lines) if agent_name == "codex" else _input_box(lines, AGENTS[agent_name]["prompt_char"])


def state(name):
    if not alive(name):
        return "gone"
    kind = agent(name)
    # Claude can show the interrupt hint just above the ruled box and status footer.
    return screen_state(_lines(capture(name)), kind, recognize_welcome=True,
                        busy_rows=8 if kind == "claude" else None)

def mode(name):
    footer = " ".join(_lines(capture(name))[-2:]).lower()
    kind = agent(name)
    if kind == "agy":
        return next((m for m in ("auto", "plan", "accept-edits", "default") if f"{m} · " in footer), "unknown")
    if kind == "codex":
        return "n/a"
    return next((m for m, text in _screen_logic.MODE_TEXT.items() if text in footer), "unknown")


def _send(name, text):
    if not _request("send-keys", name, text).get("ok"):
        raise OSError("abhost did not acknowledge the keystrokes")


def send_text(name, text):
    for _ in range(input_lines(name) + 1):
        _send(name, "\x15")
        time.sleep(.1)
    time.sleep(.2)
    _send(name, text)
    time.sleep(.4)
    _send(name, "\r")


def escape(name):
    _send(name, "\x1b")


def press_enter(name):
    _send(name, "\r")


def trust_folder(name):
    keys_of = {"down": "\x1b[B", "up": "\x1b[A", "enter": "\r"}
    return answer_trust(lambda: _lines(capture(name)), lambda key: _send(name, keys_of[key]))


def set_mode(name, target):
    for _ in range(7):
        if mode(name) == target:
            return True
        _send(name, "\x1b[Z")
        time.sleep(.6)
    return mode(name) == target


def is_private(name):
    return _request("get-option", name, "@ab_private").get("value") == "1"


def set_private(name, private):
    _request("set-option", name, "@ab_private", "1" if private else "0")


def shared_names():
    return [name for name in names() if not is_private(name)]


def style_session(name, bridge_on, click_command=None):
    _request("set-option", name, "@ab_on", "1" if bridge_on else "0")  # for the bottom bar
    title = f"{PREFIX}{name} · {agent(name)} · {'ON' if bridge_on else 'OFF'} · {'private' if is_private(name) else 'shared'}"
    _request("set-title", name, title)


def style_all(bridge_on, click_command=None):
    for name in names():
        style_session(name, bridge_on, click_command)


def agy_prompt(name):
    lines = _lines(capture(name))
    for i, line in enumerate(lines):
        if line.lower().startswith("requesting permission for") and i + 1 < len(lines):
            if "run this command?" in " ".join(lines[i:i + 10]).lower():
                return lines[i + 1]
    return None


def agy_answer(name, allow):
    if allow and not any(line.startswith(">") and "1. yes" in line.lower() for line in _lines(capture(name))):
        return False
    _send(name, "\r" if allow else "\x1b")
    return True


def new_session(name, directory, env, command, columns=120, lines=40):
    if alive(name):
        return "session already exists"
    try:
        process = subprocess.Popen([_binary(), "start", "--name", PREFIX + name, "--cols", str(columns), "--rows", str(lines), "--", *command], cwd=directory, env={**os.environ, **env}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0), start_new_session=(os.name != "nt"))
    except OSError as exc:
        return str(exc)
    for _ in range(100):
        if alive(name):
            with _processes_lock:
                _processes[name] = process
            def reap():
                process.wait()
                with _processes_lock:
                    if _processes.get(name) is process:
                        _processes.pop(name, None)
            threading.Thread(target=reap, daemon=True).start()
            return None
        if process.poll() is not None:
            return "abhost failed to start"
        time.sleep(.05)
    process.terminate()
    process.wait()
    return "abhost did not become ready"


def attach(name):
    """Show the session here. It keeps running when this window closes, as after Ctrl+] (detach);
    the bridge is told of a closed window, so the phone can say the session is still there."""
    what = (agent(name), folder(name))
    handler = _on_window_close(lambda: _tell_closed(name, *what))
    # the Python that a click on the bottom bar runs `agentbridge click` with
    subprocess.run([_binary(), "attach", "--name", PREFIX + name], check=False,
                   env={**os.environ, "AGENTBRIDGE_PYTHON": sys.executable})
    del handler  # kept alive until here: Windows calls it while the window closes


def _tell_closed(name, agent_name, directory):
    from .. import hook
    hook.terminal_closed(name, agent_name, directory)


def _on_window_close(callback):
    """Run callback when the console window closes (CTRL_CLOSE_EVENT); Windows allows ~5 s."""
    if sys.platform != "win32":
        return None
    import ctypes
    kind = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

    def handle(event):
        if event == 2:  # CTRL_CLOSE_EVENT
            callback()
        return 0  # then Windows' usual handling

    handler = kind(handle)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
    return handler


def set_limit(name, text, level="ok"):
    """The agent's weekly limit, beside it on the bar (abhost colours it by level)."""
    _request("set-option", name, "@ab_limit_level", level)
    _request("set-option", name, "@ab_limit", text)


def set_update(name, version):
    """A newer AgentBridge version, shown on the bar left of ON / OFF ("" takes it away)."""
    _request("set-option", name, "@ab_update", version or "")


def set_conv_name(name, text):
    """The conversation's name, shown in the middle of the bar."""
    _request("set-option", name, "@ab_conv", text)


def attached(name):
    """How many windows show this session now (0: e.g. started from the phone, or detached)."""
    try:
        return int(_request("info", name).get("terminals") or 0)
    except (TypeError, ValueError):
        return 0


def show_message(name, text):
    """No status line to write to on Windows: the phone warning is enough."""


def kill(name):
    _request("kill", name)
    with _processes_lock:
        process = _processes.get(name)
    if process is not None:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
