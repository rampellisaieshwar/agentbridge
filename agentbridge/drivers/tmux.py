"""tmux operations shared by the `ab` command and the bridge."""
import os
import re
import shutil
import subprocess
import time

PREFIX = "ab-"
MODE_TEXT = {"auto": "auto mode on", "manual": "manual mode on",
             "acceptEdits": "accept edits on", "plan": "plan mode on"}
RULE = re.compile(r"^[─━╌]{10,}")


# Full path: a bar click runs ab with tmux's own environment, whose PATH may lack Homebrew.
TMUX_BIN = shutil.which("tmux") or next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux")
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


def _lines(text):
    return [l.strip() for l in text.splitlines() if l.strip()]


# Per agent: the process name tmux reports, the busy marker, the input-box prompt character,
# and text that means "waiting on the user". Observed on claude 2.1.332, codex 0.172, agy 1.5.16.
AGENTS = {
    "claude": {"process": ("claude",), "busy": "esc to interrupt", "prompt_char": "❯",
               "waiting": ("do you want to proceed", "esc to cancel")},
    "codex": {"process": ("codex",), "busy": "esc to interrupt", "prompt_char": "›",
              "waiting": ("hooks need review", "would you like", "allow command", "approve")},
    "agy": {"process": ("agy",), "busy": "esc to cancel", "prompt_char": ">",
            # its permission prompt keeps the busy footer, so these are checked before "busy".
            # (avoid the word "approve": the idle placeholder says "auto-approved")
            "waiting": ("do you trust", "requesting permission for", "run this command?")},
}


def agent(name):
    """Which agent CLI the session runs (tmux option @ab_agent, default claude)."""
    r = tmux("show-options", "-v", "-t", pane(name), "@ab_agent")
    value = r.stdout.strip() if r.returncode == 0 else ""
    return value if value in AGENTS else "claude"


def set_agent(name, agent_name):
    tmux("set-option", "-t", pane(name), "@ab_agent", agent_name)


def _input_box(lines, prompt_char="❯"):
    """Number of lines in a ruled input box (claude, agy), or 0 if it is not on screen."""
    rules = [i for i, l in enumerate(lines) if RULE.match(l)][-2:]
    if len(rules) < 2 or len(lines) - rules[1] > 3:
        return 0
    first, second = rules
    return second - first - 1 if lines[first + 1].startswith(prompt_char) else 0


def _codex_input(lines):
    """Codex has no ruled box: its input line starts with › just above the footer."""
    tail = lines[-6:]
    if not any("? for shortcuts" in l.lower() for l in tail[-2:]):
        return 0
    return 1 if any(l.startswith("›") for l in tail) else 0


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
    lines = _lines(capture(name))
    if spec_name == "agy" and any(w in " ".join(lines[-16:]).lower() for w in spec["waiting"]):
        return "prompt"
    # codex prints its "Working (… esc to interrupt)" line above the input, so look further up.
    if any(spec["busy"] in l.lower() for l in lines[-(8 if spec_name == "codex" else 3):]):
        return "busy"
    tail = " ".join(lines[-12:]).lower()
    if spec_name != "claude" and any(w in tail for w in spec["waiting"]) and not input_lines(name, lines, spec_name):
        return "prompt"
    if input_lines(name, lines, spec_name):
        return "idle"
    if any(w in tail for w in spec["waiting"]):
        return "prompt"
    return "unknown"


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
    for key, value in env.items():
        args += ["-e", f"{key}={value}"]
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
