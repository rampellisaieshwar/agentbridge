"""tmux operations shared by the `ab` command and the bridge."""
import os
import re
import shutil
import subprocess
import sys
import time

PREFIX = "ab-"
MODE_TEXT = {"auto": "auto mode on", "manual": "manual mode on",
             "acceptEdits": "accept edits on", "plan": "plan mode on"}
from .screen import AGENTS, _lines, _input_box, _codex_input, answer_trust, screen_state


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


LIMIT_COLOURS = {"ok": "fg=#8796a5", "warn": "fg=#f0b429", "high": "fg=#ff6b6b,bold"}


def toggle_limit(name):
    tmux("set-option", "-F", "-t", pane(name), "@ab_show_limit", "#{?@ab_show_limit,0,1}")


def set_limit(name, text, level="ok"):
    """The agent's weekly limit, beside it on the bar: amber from 75% used, red from 90%."""
    style = LIMIT_COLOURS.get(level, LIMIT_COLOURS["ok"])
    tmux("set-option", "-t", pane(name), "@ab_limit", f"#[{style}]{text.replace('#', '##')} #[{BAR}]")


UPDATE = "bg=#f0b429,fg=#1b1300,bold"  # amber: a newer AgentBridge is out


def set_update(name, version):
    """A newer AgentBridge version, shown on the bar left of ON / OFF ("" takes it away). A click on
    it says how to update."""
    if version:
        tmux("set-option", "-t", pane(name), "@ab_update",
             f"#[range=user|update]#[{UPDATE}] ↑ update {version.replace('#', '##')} #[norange {BAR}] ")
    else:
        tmux("set-option", "-u", "-t", pane(name), "@ab_update")


def set_conv_name(name, text):
    """The conversation's name, shown in the middle of the bar. A # is doubled: tmux would read
    #[...] in it as a style."""
    tmux("set-option", "-t", pane(name), "@ab_conv", text.replace("#", "##"))


def set_agent(name, agent_name):
    tmux("set-option", "-t", pane(name), "@ab_agent", agent_name)



def input_lines(name, lines=None, agent_name=None):
    agent_name = agent_name or agent(name)
    lines = _lines(capture(name)) if lines is None else lines
    if agent_name == "codex":
        return _codex_input(lines)
    return _input_box(lines, AGENTS[agent_name]["prompt_char"])


def process_name(command):
    """tmux's pane_current_command as an agent name: Claude's npm package ships its program as
    bin/claude.exe even on macOS/Linux, so tmux says "claude.exe" there."""
    command = os.path.basename(command.strip())
    return command[:-4] if command.lower().endswith(".exe") else command


def foreground(name):
    """The programs in front in the pane, by the name they were started with. Claude's own installer
    links ~/.local/bin/claude to a file named by its version (versions/2.1.358), and tmux on macOS
    then says the pane runs "2.1.358"; ps still knows it was started as claude."""
    tty = tmux("display-message", "-p", "-t", pane(name), "#{pane_tty}").stdout.strip()
    if not tty:
        return set()
    try:
        out = subprocess.run(["ps", "-t", tty.removeprefix("/dev/"), "-o", "stat=", "-o", "comm="],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    found = set()
    for line in out.splitlines():
        stat, _, started_as = line.strip().partition(" ")
        if "+" in stat:  # in the terminal's foreground
            found.add(process_name(started_as))
    return found


def state(name):
    """gone, shell, busy, prompt, idle or unknown. Only idle may receive text."""
    if not alive(name):
        return "gone"
    spec_name = agent(name)
    spec = AGENTS[spec_name]
    command = tmux("display-message", "-p", "-t", pane(name), "#{pane_current_command}").stdout
    if process_name(command) not in spec["process"] and not foreground(name) & set(spec["process"]):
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


def keys(name, *args):
    """Type into the pane. tmux refusing (the session just ended, the server is gone) is an error:
    the caller must not go on as if the keys went in."""
    r = tmux("send-keys", "-t", pane(name), *args)
    if r.returncode != 0:
        raise OSError(f"tmux did not take the keys: {(r.stderr or '').strip()[:200] or r.returncode}")


def clear_input(name):
    """Esc can put an interrupted prompt back in the box, and new text would join it.
    Ctrl+U removes one visual line at a time."""
    for _ in range(input_lines(name) + 1):
        keys(name, "C-u")
        time.sleep(0.1)
    time.sleep(0.2)


def send_text(name, text):
    """Raises OSError at the first step tmux refuses: no text after a failed clear, no Enter after
    failed text."""
    clear_input(name)
    keys(name, "-l", "--", text)
    time.sleep(0.4)
    keys(name, "Enter")


def escape(name):
    tmux("send-keys", "-t", pane(name), "Escape")


def press_enter(name):
    tmux("send-keys", "-t", pane(name), "Enter")


def trust_folder(name):
    """Answer "Yes" to the agent's trust question. False: no such question, Enter not pressed."""
    keys_of = {"down": "Down", "up": "Up", "enter": "Enter"}
    return answer_trust(lambda: _lines(capture(name)), lambda key: keys(name, keys_of[key]))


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


MOUSE_OFF = "\033[?9l\033[?1000l\033[?1002l\033[?1003l\033[?1006l"


def reset_mouse(wait=0.5):
    """A terminal can get stuck reporting only mouse presses, no drags or releases, so nothing can
    be selected (seen in VS Code's terminal). Switching its mouse reporting off and on again fixes
    it, in place. -> the sessions whose terminals were reset."""
    r = tmux("list-clients", "-F", "#{client_tty}\t#{session_name}")
    clients = []
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        tty, _, name = line.partition("\t")
        if not tty or not name.startswith("ab-"):
            continue
        look = tmux("display-message", "-p", "-t", f"={name}:", "#{mouse}\t#{mouse_all_flag}")
        mouse, _, every_move = look.stdout.strip().partition("\t")
        if look.returncode or mouse in ("0", "off"):
            continue
        clients.append((tty, name[3:], every_move == "1"))

    def write(tty, codes):
        try:
            fd = os.open(tty, os.O_WRONLY | os.O_NOCTTY)
        except OSError:
            return False
        try:
            os.write(fd, codes.encode())
            return True
        except OSError:
            return False
        finally:
            os.close(fd)
    clients = [c for c in clients if write(c[0], MOUSE_OFF)]
    if clients:
        time.sleep(wait)
    done = []
    for tty, name, every_move in clients:
        # the last mode wins: all movement if the agent asked for that, else movement while dragging
        on = "\033[?1006h\033[?1000h\033[?1002h" + ("\033[?1003h" if every_move else "")
        if write(tty, on) and name not in done:
            done.append(name)
    return done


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
    """A drag goes where tmux normally sends it: to the agent when the agent asks for the mouse
    (Claude Code then selects and copies the text itself, as in a plain terminal), otherwise to
    tmux's selection. 0.4.3-0.4.4 always started tmux's selection in AgentBridge sessions (yellow
    highlight, [0/0] in the corner), which users did not want: this puts tmux's default back on
    servers that still have it. When tmux's selection is used, letting go copies it to the
    system clipboard. Other tmux sessions keep tmux's usual behaviour."""
    ours = "#{m:" + PREFIX + "*,#{session_name}}"
    tmux("bind-key", "-n", "MouseDrag1Pane", "if-shell", "-F",
         "#{||:#{pane_in_mode},#{mouse_any_flag}}", "send-keys -M", "copy-mode -M")
    clip = clipboard_command()
    copy = f"send-keys -X copy-pipe-and-cancel '{clip}'" if clip else "send-keys -X copy-pipe-and-cancel"
    for table in ("copy-mode", "copy-mode-vi"):
        tmux("bind-key", "-T", table, "MouseDragEnd1Pane", "if-shell", "-F", ours,
             copy, "send-keys -X copy-pipe-and-cancel")


# Bar colours (24-bit; tmux maps them down on terminals without true colour).
BAR = "bg=#1b2530,fg=#8796a5"          # the bar itself; also an unlit switch
NAME = "bg=#2b3947,fg=#e7edf3"         # session name block
DIM = BAR
GREEN = "bg=#6cbf84,fg=#0b1a10,bold"   # lit ON / public (the phone can see the session)
RED = "bg=#d9534f,fg=#ffffff,bold"     # lit OFF / private (hidden from the phone)
# The privacy switch says what the session is now. Both labels are as wide as each other, so the
# switch does not move when clicked.
PRIVACY_LABEL = {False: " public", True: "private"}


def tmux_at_least(major, minor):
    """tmux -V says e.g. "tmux 3.8a", "tmux 3.0a", "tmux next-3.9"."""
    m = re.search(r"(\d+)\.(\d+)", tmux("-V").stdout)
    return bool(m) and (int(m[1]), int(m[2])) >= (major, minor)


def switch(range_name, label, style):
    return f"#[range=user|{range_name}]#[{style}] {label} #[norange {BAR}]"


def style_session(name, bridge_on, click_command=None):
    """Bar:  [folder] agent ...... ▸ name ...... [↑ update X][ON][OFF][public|private]
    The left shows the folder the session runs in, as it is on disk (two sessions in one folder
    show the same); the middle tells them apart with the name the phone uses.
    The lit one of ON (green) / OFF (red) is the bridge state; the other is dim.
    The last switch says "public" (green) while the phone can see the session and "private" (red)
    once it is hidden; a click flips it. The middle shows the name as the phone shows it."""
    if click_command:
        bind_clicks(click_command)
        tmux("set-option", "-t", pane(name), "mouse", "on")  # clicks need mouse mode
    private = is_private(name)
    where = os.path.basename(folder(name).rstrip("/")) or name
    # ## : a literal # in tmux formats. @ab_limit: the weekly limit, styled (set_limit)
    left = (f"#[{NAME}] {where.replace('#', '##')} "
            + switch("limit", agent(name), BAR)
            + "#{?@ab_show_limit,#{?@ab_limit,#{@ab_limit},Weekly usage unavailable },}")
    right = ("#{?@ab_update,#{@ab_update},}"  # set_update
             + switch("on", "ON", GREEN if bridge_on else DIM)
             + switch("off", "OFF", DIM if bridge_on else RED)
             + switch("private", PRIVACY_LABEL[private], RED if private else GREEN))
    # the conversation's name (Claude's session name) once it has one; until then the session's
    middle = f"#[{NAME}] ▸ #{{?@ab_conv,#{{@ab_conv}},{name}}} #[{BAR}]"
    for option, value in (("status-style", BAR), ("status-left-length", "80"),
                          ("status-left", left), ("status-right-length", "64"), ("status-right", right),
                          ("status-justify", "centre"),
                          ("window-status-format", ""), ("window-status-current-format", middle)):
        tmux("set-option", "-t", pane(name), option, value)
    # Agents that don't take the mouse (codex, agy) get tmux's own selection when you drag. Make it look
    # like a terminal's: reversed text, not tmux's yellow, and no [line/lines] counter in the corner.
    # (copy-mode-position-format is tmux 3.5+; older tmux just keeps its counter.)
    for option, value in (("mode-style", "reverse"), ("copy-mode-position-format", "")):
        tmux("set-option", "-w", "-t", pane(name), option, value)


def style_all(bridge_on, click_command=None):
    for name in names():
        style_session(name, bridge_on, click_command)


# ---- session lifecycle (used by the CLI) ------------------------------------------------

APART_LABEL = "com.agentbridge.sessions"


def _helper():
    """macOS: the program inside AgentBridge.app in the data folder (copied there: that path stays the
    same over upgrades, and so do the permissions people gave it), or None. See mac/helper.c."""
    import filecmp
    from .. import config
    source = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mac", "AgentBridge.app")
    app = os.path.join(config.HOME, "AgentBridge.app")
    inside = [os.path.join("Contents", *x) for x in (("Info.plist",), ("_CodeSignature", "CodeResources"),
                                                     ("MacOS", "AgentBridge"))]
    program = os.path.join(app, inside[-1])
    try:
        if not all(os.path.exists(os.path.join(app, x)) and
                   filecmp.cmp(os.path.join(source, x), os.path.join(app, x), shallow=False) for x in inside):
            for x in inside:
                target = os.path.join(app, x)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copyfile(os.path.join(source, x), target + ".new")
                os.chmod(target + ".new", 0o755 if target == program else 0o644)
                os.replace(target + ".new", target)  # a new file: a running helper keeps its old one
        ok = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", app], capture_output=True, timeout=10)
        return program if ok.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _start_apart(args, name):
    """macOS: when this session starts the tmux server, have launchd start it. True if it did.

    A server started from an editor's terminal belongs to that app (its "coalition") even as a
    daemon. After Cmd+Q macOS keeps the app in the Dock while anything of it still runs, and
    quitting it there kills all of that: the server, and with it every session, also those of other
    terminals. A server launchd starts belongs to no app. It gets this process's environment and
    limits, as if started here. Any failure (no GUI login, say over ssh): the caller starts it itself.

    But macOS refuses the local network to a program of no app, without asking ("No route to host").
    So launchd starts AgentBridge.app (mac/helper.c), and that starts the server and stays until the
    server ends. The editor's permissions do not count for it: macOS asks once whether AgentBridge may
    reach the local network, and open Desktop, Documents or Downloads.
    AB_SERVER_APART=0 starts the server the old way."""
    if sys.platform != "darwin" or os.environ.get("AB_SERVER_APART") == "0" or tmux("list-sessions").returncode == 0:
        return False
    import plistlib
    import resource
    import tempfile
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMUX", "TMUX_PANE") and not re.search(r"[\x00-\x08\x0b-\x1f\ud800-\udfff]", k + v)}
    label = f"{APART_LABEL}.{os.getpid()}"
    helper = _helper()
    job = {"Label": label, "ProgramArguments": [*([helper, label] if helper else []), TMUX_BIN, *args],
           "RunAtLoad": True, "AbandonProcessGroup": True, "ProcessType": "Interactive",
           "EnvironmentVariables": env}
    if soft != resource.RLIM_INFINITY:
        job["SoftResourceLimits"] = {"NumberOfFiles": soft}
    if hard != resource.RLIM_INFINITY:
        job["HardResourceLimits"] = {"NumberOfFiles": hard}
    domain = f"gui/{os.getuid()}"
    folder = tempfile.mkdtemp(prefix="agentbridge-")  # 0700: the environment may hold keys
    started = False
    try:
        path = os.path.join(folder, "sessions.plist")
        with open(path, "wb") as f:
            plistlib.dump(job, f)
        if subprocess.run(["/bin/launchctl", "bootstrap", domain, path], capture_output=True, timeout=10).returncode:
            return False
        for _ in range(100):
            started = alive(name)
            if started:
                break
            time.sleep(0.05)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        started = alive(name)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        if not (started and helper):  # the helper stays with its server, and removes the job itself
            try:  # the job is done; a server it started is a daemon of its own and stays
                subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{label}"], capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
    return started


def owner():
    """macOS: the program whose permissions count for the running sessions (its path), or None."""
    import ctypes
    r = tmux("display-message", "-p", "#{pid}")
    if sys.platform != "darwin" or r.returncode or not r.stdout.strip().isdigit():
        return None
    try:
        pid = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid(int(r.stdout))
        path = ctypes.create_string_buffer(4096)
        found = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, path, len(path))
        return os.fsdecode(path.value) if found > 0 else None
    except (OSError, AttributeError):  # not a public function: it may go away
        return None


def new_session(name, directory, env, command, columns=120, lines=40):
    """Start `command` (a list) detached in a new bridged session. Returns an error text or None."""
    args = ["new-session", "-d", "-s", PREFIX + name, "-x", str(columns), "-y", str(lines), "-c", directory]
    # `env K=V cmd` rather than tmux's -e, which tmux 3.0 (Ubuntu 20.04) does not have.
    if env:
        command = ["env", *(f"{key}={value}" for key, value in env.items()), *command]
    if not _start_apart([*args, *command], name):
        result = tmux(*args, *command)
        if result.returncode:
            return result.stderr.strip() or "tmux failed"
    tmux("set-option", "-t", pane(name), "mouse", "on")
    return None


def _named(agent_name):
    """The tmux program under the agent's name, for the terminal's title: VS Code (and others) call a
    terminal after the program in front, and macOS takes that name from the file itself, so a link is
    not enough there. A copy in the data folder, renewed when tmux changes; TMUX_BIN if that fails."""
    import filecmp
    from .. import config
    try:
        source = os.path.realpath(TMUX_BIN)
        path = os.path.join(config.HOME, "names", agent_name)  # never on the PATH: it is not the agent
        if not (os.path.exists(path) and filecmp.cmp(source, path)):  # same size and time
            os.makedirs(os.path.dirname(path), exist_ok=True)
            new = f"{path}.{os.getpid()}"
            try:
                shutil.copy2(source, new)
                if subprocess.run([new, "-V"], capture_output=True, timeout=5).returncode:
                    return TMUX_BIN
                os.replace(new, path)
            finally:
                if os.path.exists(new):
                    os.unlink(new)
        return path
    except (OSError, subprocess.SubprocessError):
        return TMUX_BIN


def attach(name):
    """Show the session in this terminal, until it ends or the terminal leaves it (never returns).

    The session outlives the terminal: Ctrl+B then D (tmux's detach), closing the window or tab,
    quitting the editor or a dropped ssh all leave it running. It ends when the agent is quit, with
    `agb kill` or from the phone. A terminal that was closed (not detached) is reported to the bridge.

    This process becomes the tmux client, named after the agent, so the terminal's title says
    "claude" and not "Python"; a child of it waits to report the closed terminal."""
    import signal
    if os.environ.get("TMUX"):  # already inside tmux: hand over to tmux as before
        os.execvp(TMUX_BIN, [TMUX_BIN, "attach-session", "-t", session(name)])
    what = (agent(name), folder(name))  # read now: once it has ended, nothing can say
    program = _named(what[0])
    command = [what[0], "attach-session", "-t", session(name)]
    hung = []
    signal.signal(signal.SIGHUP, lambda signum, _frame: hung.append(signum))  # before the fork: none is missed
    me = os.getpid()
    alone = os.getsid(0) == me  # the terminal runs agb itself, no shell: when this ends, so does the terminal
    sys.stdout.flush()
    sys.stderr.flush()
    child = os.fork()
    if bool(child) != alone:  # the tmux client: this process, or alone, a child put in front
        try:
            if alone:
                signal.signal(signal.SIGTTOU, signal.SIG_IGN)  # or taking the terminal would stop it
                os.setpgid(0, 0)
                os.tcsetpgrp(0, os.getpid())
                signal.signal(signal.SIGTTOU, signal.SIG_DFL)
            for number in (signal.SIGPIPE, signal.SIGXFSZ):  # Python ignores these; tmux should not
                signal.signal(number, signal.SIG_DFL)
            if not hung:  # closed already: exec would forget it
                os.execv(program, command)
        finally:
            os._exit(1)
    code = 0
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C is the agent's (tmux sends it on)
        if alone:
            code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
            if code and not hung:
                time.sleep(0.3)  # tmux saw the hangup first: ours is on its way
        else:
            while not hung and os.getppid() == me:
                time.sleep(0.5)  # a signal ends it at once
            if not hung:
                time.sleep(0.3)
        if hung:
            # a new program: macOS's network code may crash in a forked copy of a process that used it
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            subprocess.Popen([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                              "from agentbridge import hook; hook.terminal_closed(*sys.argv[2:])", root, name, *what],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    finally:
        os._exit(code if code >= 0 else 1)  # the terminal may be gone: nothing to flush to


def kill(name):
    tmux("kill-session", "-t", session(name))


def show_message(name, text):
    """A notice in the session's status line, for whoever is at its terminal."""
    tmux("display-message", "-d", "15000", "-t", session(name), text)
