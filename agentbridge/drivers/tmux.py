"""tmux operations shared by the `ab` command and the bridge."""
import os
import shutil
import subprocess
import time

PREFIX = "ab-"
MODE_TEXT = {"auto": "auto mode on", "manual": "manual mode on",
             "acceptEdits": "accept edits on", "plan": "plan mode on"}
from .screen import AGENTS, _lines, _input_box, _codex_input, screen_state


# Full path: a bar click runs ab with tmux's own environment, whose PATH may lack Homebrew.
TMUX_BIN = shutil.which("tmux") or next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux")
                                        if os.path.exists(p)), "tmux")


def tmux(*args):
    return subprocess.run([TMUX_BIN, *args], capture_output=True, text=True, timeout=5)


def session(name):
    return f"={PREFIX}{name}"


def pane(name):
    return session(name) + ":"


def names():
    out = tmux("list-sessions", "-F", "#{session_name}").stdout
    return sorted(s[len(PREFIX):] for s in out.split() if s.startswith(PREFIX))


def alive(name):
    return tmux("has-session", "-t", session(name)).returncode == 0


def capture(name, lines=0):
    args = ["capture-pane", "-p", "-t", pane(name)]
    if lines:
        args += ["-S", f"-{lines}"]
    return tmux(*args).stdout



def agent(name):
    """Which agent CLI the session runs (tmux option @ab_agent, default claude)."""
    r = tmux("show-options", "-v", "-t", pane(name), "@ab_agent")
    value = r.stdout.strip() if r.returncode == 0 else ""
    return value if value in AGENTS else "claude"


def folder(name):
    """The folder the session was started in (optional driver function: /new ↩ offers to switch to it).
    Stored as @ab_folder: tmux 3.0 (Ubuntu 20.04) leaves #{session_path} empty, so that is only the
    fallback for sessions started before @ab_folder existed."""
    r = tmux("display-message", "-p", "-t", pane(name), "#{@ab_folder}\t#{session_path}")
    if r.returncode:
        return ""
    stored, _, path = r.stdout.rstrip("\n").partition("\t")
    return stored or path


def attached(name):
    """How many terminals show this session now (0: e.g. started from the phone, or detached)."""
    r = tmux("display-message", "-p", "-t", pane(name), "#{session_attached}")
    try:
        return int(r.stdout.strip() or 0) if r.returncode == 0 else 0
    except ValueError:
        return 0


def set_folder(name, directory):
    tmux("set-option", "-t", pane(name), "@ab_folder", directory)


def set_agent(name, agent_name):
    tmux("set-option", "-t", pane(name), "@ab_agent", agent_name)



def input_lines(name, lines=None, agent_name=None):
    agent_name = agent_name or agent(name)
    lines = _lines(capture(name)) if lines is None else lines
    if agent_name == "codex":
        return _codex_input(lines)
    return _input_box(lines, AGENTS[agent_name]["prompt_char"])


def state(name):
    """gone, shell, busy, prompt, idle or unknown. Only idle may receive text."""
    if not alive(name):
        return "gone"
    spec_name = agent(name)
    spec = AGENTS[spec_name]
    command = tmux("display-message", "-p", "-t", pane(name), "#{pane_current_command}").stdout
    if command.strip() not in spec["process"]:
        return "shell"
    return screen_state(_lines(capture(name)), spec_name)

def mode(name):
    footer = " ".join(_lines(capture(name))[-2:]).lower()
    if agent(name) == "agy":
        return next((m for m in ("auto", "plan", "accept-edits", "default") if f"{m} · " in footer), "unknown")
    if agent(name) == "codex":
        return "n/a"
    return next((m for m, text in MODE_TEXT.items() if text in footer), "unknown")


def agy_prompt(name):
    """The command agy is asking permission for, or None when no permission prompt is showing.
    Screen (1.5.17): "Requesting permission for:" / "<command>" / "Run this command?" /
    "> 1. Yes, run command" ... "4. No, cancel". Enter = option 1 (run once), Esc = cancel."""
    lines = _lines(capture(name))
    for i, line in enumerate(lines):
        if line.lower().startswith("requesting permission for") and i + 1 < len(lines):
            window = " ".join(lines[i:i + 10]).lower()
            if "run this command?" in window:
                return lines[i + 1]
    return None


def agy_answer(name, allow):
    """Answer agy's permission prompt. Allow only while the cursor is on option 1."""
    lines = _lines(capture(name))
    if allow:
        if not any(l.startswith(">") and "1. yes" in l.lower() for l in lines):
            return False
        tmux("send-keys", "-t", pane(name), "Enter")
    else:
        tmux("send-keys", "-t", pane(name), "Escape")
    return True


def clear_input(name):
    """Esc can put an interrupted prompt back in the box, and new text would join it.
    Ctrl+U removes one visual line at a time."""
    for _ in range(input_lines(name) + 1):
        tmux("send-keys", "-t", pane(name), "C-u")
        time.sleep(0.1)
    time.sleep(0.2)


def send_text(name, text):
    clear_input(name)
    tmux("send-keys", "-t", pane(name), "-l", "--", text)
    time.sleep(0.4)
    tmux("send-keys", "-t", pane(name), "Enter")


def escape(name):
    tmux("send-keys", "-t", pane(name), "Escape")


def press_enter(name):
    tmux("send-keys", "-t", pane(name), "Enter")


def set_mode(name, target):
    for _ in range(7):
        if mode(name) == target:
            return True
        tmux("send-keys", "-t", pane(name), "BTab")
        time.sleep(0.6)
    return mode(name) == target


def is_private(name):
    """Private sessions are invisible to the phone. Stored as a tmux option, so it lasts as long
    as the session and every new session starts shared."""
    r = tmux("show-options", "-v", "-t", pane(name), "@ab_private")
    return r.returncode == 0 and r.stdout.strip() == "1"


def set_private(name, private):
    tmux("set-option", "-t", pane(name), "@ab_private", "1" if private else "0")


def shared_names():
    """The sessions the phone may see and control."""
    return [n for n in names() if not is_private(n)]


def bind_clicks(command):
    """Each switch in the bar is a tmux "user range". A click on one runs
    `<command> <range> <session>`. Bindings are server-wide: outside AgentBridge sessions the
    click keeps tmux's normal behaviour (select the clicked window)."""
    tmux("bind-key", "-n", "MouseDown1Status", "if-shell", "-F", "#{m:" + PREFIX + "*,#{session_name}}",
         f"run-shell -b \"{command} '#{{mouse_status_range}}' '#{{session_name}}' >/dev/null 2>&1\"",
         "select-window -t =")
    for old in ("MouseDown1StatusLeft", "MouseDown1StatusRight"):  # earlier versions bound these
        tmux("unbind-key", "-n", old)
    bind_copy()


def clipboard_command():
    """The command that puts stdin on the system clipboard, or None (tmux then only sends OSC 52)."""
    if shutil.which("pbcopy"):
        return "pbcopy"
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        return "wl-copy"
    if os.environ.get("DISPLAY"):
        if shutil.which("xclip"):
            return "xclip -selection clipboard"
        if shutil.which("xsel"):
            return "xsel -bi"
    return None


def bind_copy():
    """Mouse mode (needed for the bar) hands a drag to the agent whenever the agent asks for the mouse,
    and Claude Code asks for it on and off, so drag-to-copy worked only sometimes. In AgentBridge
    sessions a drag now always starts tmux's own selection, and letting go copies it to the system
    clipboard. Other tmux sessions keep tmux's usual behaviour."""
    ours = "#{m:" + PREFIX + "*,#{session_name}}"
    # Forward the drag (send-keys -M) when already selecting, or when the agent wants the mouse
    # outside our sessions; otherwise start a selection.
    tmux("bind-key", "-n", "MouseDrag1Pane", "if-shell", "-F",
         "#{?pane_in_mode,1,#{?" + ours + ",0,#{mouse_any_flag}}}", "send-keys -M", "copy-mode -M")
    clip = clipboard_command()
    copy = f"send-keys -X copy-pipe-and-cancel '{clip}'" if clip else "send-keys -X copy-pipe-and-cancel"
    for table in ("copy-mode", "copy-mode-vi"):
        tmux("bind-key", "-T", table, "MouseDragEnd1Pane", "if-shell", "-F", ours,
             copy, "send-keys -X copy-pipe-and-cancel")


# Bar colours (24-bit; tmux maps them down on terminals without true colour).
BAR = "bg=#1b2530,fg=#8796a5"          # the bar itself; also an unlit switch
NAME = "bg=#2b3947,fg=#e7edf3"         # session name block
DIM = BAR
GREEN = "bg=#6cbf84,fg=#0b1a10,bold"   # lit ON
RED = "bg=#d9534f,fg=#ffffff,bold"     # lit OFF / session visible to the phone
PRIVATE = "bg=#3f7a55,fg=#ffffff"      # hidden from the phone


def switch(range_name, label, style):
    return f"#[range=user|{range_name}]#[{style}] {label} #[norange {BAR}]"


def style_session(name, bridge_on, click_command=None):
    """Bar:  [ab-name] agent .............. [ON][OFF][private]
    The lit one of ON (green) / OFF (red) is the bridge state; the other is dim.
    private is green when the session is hidden from the phone, red when the phone can see it."""
    if click_command:
        bind_clicks(click_command)
        tmux("set-option", "-t", pane(name), "mouse", "on")  # clicks need mouse mode
    private = is_private(name)
    left = f"#[{NAME}] {PREFIX}{name} #[{BAR}] {agent(name)} "
    right = (switch("on", "ON", GREEN if bridge_on else DIM)
             + switch("off", "OFF", DIM if bridge_on else RED)
             + switch("private", "private", PRIVATE if private else RED))
    for option, value in (("status-style", BAR), ("status-left-length", "80"),
                          ("status-left", left), ("status-right-length", "40"), ("status-right", right),
                          ("window-status-format", ""), ("window-status-current-format", "")):
        tmux("set-option", "-t", pane(name), option, value)


def style_all(bridge_on, click_command=None):
    for name in names():
        style_session(name, bridge_on, click_command)


# ---- session lifecycle (used by the CLI) ------------------------------------------------

def new_session(name, directory, env, command, columns=120, lines=40):
    """Start `command` (a list) detached in a new bridged session. Returns an error text or None."""
    args = ["new-session", "-d", "-s", PREFIX + name, "-x", str(columns), "-y", str(lines), "-c", directory]
    # `env K=V cmd` rather than tmux's -e, which tmux 3.0 (Ubuntu 20.04) does not have.
    if env:
        command = ["env", *(f"{key}={value}" for key, value in env.items()), *command]
    result = tmux(*args, *command)
    if result.returncode:
        return result.stderr.strip() or "tmux failed"
    tmux("set-option", "-t", pane(name), "mouse", "on")
    return None


def attach(name):
    """Show the session in this terminal (replaces the current process)."""
    os.execvp(TMUX_BIN, [TMUX_BIN, "attach-session", "-t", session(name)])


def kill(name):
    tmux("kill-session", "-t", session(name))


def show_message(name, text):
    """A notice in the session's status line, for whoever is at its terminal."""
    tmux("display-message", "-d", "15000", "-t", session(name), text)
