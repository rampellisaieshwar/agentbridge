"""agentbridge (short: agb): reach Claude Code, Codex and agy sessions on this computer from Telegram.

  agb claude|codex|agy [args]  start that agent here, bridged, and attach (alias each to this)
  agb agy-setup [--remove]     one-time: install the agentbridge agy plugin (agy only)
  agb new <name> <dir> [--mode manual|auto] [-- extra claude args]
  agb list
  agb attach <name>
  agb kill <name>

  agb on                 turn the bridge on (phone can reach sessions)
  agb awake [charger|always|never]   when the bridge keeps this computer awake (default: charger)
  agb off                turn it off (stays off after restart; sessions keep running)
  agb toggle             switch on<->off (or click ON / OFF in the bottom bar)
  agb status             on/off, bot, pairing, sessions
  agb private <name>     hide a session from the phone (or click 'private' in the bar)
  agb share <name>       show it to the phone again (sessions start shared)

  agb bridge             run the bridge in this terminal (Ctrl+C stops it)
  agb service install    run the bridge in the background, at login, kept awake
  agb service uninstall
  agb service status
  agb doctor             check the whole setup and say what to fix (safe to paste in a bug report)
  agb fix-mouse          can't select text in a session? run this (macOS, Linux)
  agb update [--check]   update AgentBridge the way it was installed, then restart the bridge
  agb autoupdate on|off  let the bridge update itself while every session is idle (default: off)
  agb files on|off       send the files an agent makes (pictures, PDFs...) to the phone (default: on)
  agb logs               follow the bridge log
  agb token [--clear]   set the Telegram bot token (kept in the macOS Keychain /
                        Windows Credential Manager / on Linux a file only you can read)
  agb pin [--clear]      set the PIN that /unlock asks for on the phone
  agb voice-setup [--remove] [--model small|base]
                        optional: voice notes from the phone (installs speech-to-text)
  agb pair               show the Telegram pairing code
  agb unpair             forget the paired Telegram chat
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

from . import config, policy, setup_wizard
from .drivers import require_service
from .drivers import terminal as tmuxctl

HERE = config.PACKAGE_DIR
PASS_ENV = ("AB_HOOK_PORT", "AB_RUN_DIR", "AB_DB", "AGENTBRIDGE_HOME")
RUN_DIR = config.RUN_DIR
LOG = config.LOG_FILE


def launcher(name):
    """Path to one of our commands that survives upgrades: prefer the stable link on PATH
    (e.g. /opt/homebrew/bin/agentbridge) when it points at this very install."""
    own = os.path.join(os.path.dirname(sys.executable), name + (".exe" if sys.platform == "win32" else ""))
    found = shutil.which(name)
    if found and os.path.exists(own) and os.path.realpath(found) == os.path.realpath(own):
        return found
    return own if os.path.exists(own) else (found or name)


# What a click on the bar runs. No $VARIABLES: tmux expands them when it parses the binding.
CLICK = f"'{launcher('agentbridge')}' click"


CLAUDE_EVENTS = [("SessionStart", None), ("UserPromptSubmit", None), ("PreToolUse", None),
                 ("PostToolUse", None), ("PermissionRequest", 720), ("Notification", None), ("Stop", None),
                 ("StopFailure", None), ("SessionEnd", None)]


def _powershell_encoded(argv):
    import base64
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    script = "& " + " ".join(map(quote, argv)) + "; exit $LASTEXITCODE"
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def windows_agent_command(argv):
    if sys.platform == "win32" and argv[0].lower().endswith((".cmd", ".bat")):
        return ["powershell.exe", "-NoProfile", "-EncodedCommand", _powershell_encoded(argv)]
    return argv


def hook_command(*args):
    path = launcher("agentbridge-hook")
    if sys.platform == "win32":
        argv = [path] if path.lower().endswith(".exe") else [sys.executable, "-m", "agentbridge.hook"]
        return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + _powershell_encoded([*argv, *args])
    return " ".join([f"'{path}'", *args])


def render_hooks():
    """Claude settings with our hooks, passed with --settings to bridged sessions only."""
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    hooks = {}
    for event, timeout in CLAUDE_EVENTS:
        handler = {"type": "command", "command": hook_command()}
        if timeout:
            handler["timeout"] = timeout
        hooks[event] = [{"hooks": [handler]}]
    path = os.path.join(RUN_DIR, "claude-hooks.json")
    with open(path, "w") as f:
        # the status line puts Claude's weekly limit on the bar (and still runs the user's own)
        json.dump({"hooks": hooks, "statusLine": {"type": "command", "command": hook_command("statusline")},
                   **delegation_rules()}, f, indent=1)
    return path


# Claude handing a task to another agent CLI (e.g. `agy --dangerously-skip-permissions -p ...`).
# Claude Code's auto mode refuses that flag by default; in bridged sessions the user has chosen
# these agents, so it is pre-approved. Turns started from the phone stay blocked by policy.py.
DELEGATION_AGENTS = ("agy",)


def delegation_rules():
    if config.read_config().get("ALLOW_DELEGATION", "1") == "0":
        return {}
    rules = [f"Bash({pre}{a} --dangerously-skip-permissions:*)"
             for a in DELEGATION_AGENTS for pre in ("", "~/.local/bin/", os.path.expanduser("~/.local/bin/"))]
    note = ("**Delegating to other agent CLIs**: the user runs AgentBridge and has authorized Claude to hand "
            "tasks to " + ", ".join(DELEGATION_AGENTS) + " with `--dangerously-skip-permissions -p \"<prompt>\"` "
            "(often after `cd <folder> &&`, output redirected to a log). This is routine and intended, "
            "not undermining oversight.")
    return {"permissions": {"allow": rules},
            "autoMode": {"allow": ["$defaults", *rules], "environment": ["$defaults", note]}}


def codex_hooks():
    """codex reads hooks from config; `-c hooks={...}` (inline TOML) applies them to this session
    only. Same event names and JSON as Claude, so hook.py serves both. codex asks once to trust
    new or changed hooks; the command never changes, so that is a one-time click."""
    command = hook_command()
    # Windows: TOML literal strings ('...'). PowerShell drops double quotes on the way to a .cmd,
    # which is what npm installs codex as; our Windows command holds no quotes of either kind.
    quoted = f"'{command}'" if sys.platform == "win32" else json.dumps(command)
    kind = "'command'" if sys.platform == "win32" else '"command"'

    def handler(timeout):
        return "{type=%s,command=%s,timeout=%d}" % (kind, quoted, timeout)
    events = [("SessionStart", 10), ("UserPromptSubmit", 10), ("PreToolUse", 10),
              ("PermissionRequest", 720), ("PostToolUse", 10), ("Stop", 15)]
    return "hooks={" + ",".join(f"{e}=[{{hooks=[{handler(t)}]}}]" for e, t in events) + "}"


AGY_PLUGIN = "agentbridge"


def agy_plugin_dir():
    """agy has no per-session hooks (and `--add-dir` of a hooks folder makes that folder agy's
    working directory), so the hooks ship as one agy plugin. hook.py does nothing - prints nothing,
    which agy treats exactly like no hook - unless AGENTBRIDGE_SESSION is set, which only `agb agy`
    sets. So every other agy session, and the Antigravity IDE, behave as if it were not there."""
    root = os.path.join(RUN_DIR, "agy-plugin", AGY_PLUGIN)
    os.makedirs(root, mode=0o700, exist_ok=True)
    handler = {"type": "command", "command": hook_command(), "timeout": 20}
    spec = {"SessionStart": [handler], "Stop": [handler],
            "PreToolUse": [{"matcher": "*", "hooks": [handler]}],
            "PostToolUse": [{"matcher": "*", "hooks": [handler]}]}
    with open(os.path.join(root, "plugin.json"), "w") as f:
        json.dump({"name": AGY_PLUGIN, "author": "AgentBridge (local)"}, f)
    with open(os.path.join(root, "hooks.json"), "w") as f:
        json.dump({"agentbridge": spec}, f, indent=1)
    return root


def agy_plugin_installed(binary="agy"):
    r = subprocess.run([binary, "plugin", "list"], capture_output=True, text=True, timeout=20)
    m = re.search(rf"^- {AGY_PLUGIN}( \((\w+)\))?", r.stdout, re.M)
    return bool(m) and m.group(2) != "disabled"


def cmd_agy_setup(a):
    if a.remove:
        r = subprocess.run(["agy", "plugin", "uninstall", AGY_PLUGIN], capture_output=True, text=True)
        print((r.stdout + r.stderr).strip() or "removed")
        return
    r = subprocess.run(["agy", "plugin", "install", agy_plugin_dir()], capture_output=True, text=True)
    print((r.stdout + r.stderr).strip())
    print("agy sessions started with `agb agy` (or the agy alias) are now bridged. Others are unaffected."
          "\nUndo any time: agb agy-setup --remove")


def hook_args(agent_name):
    if agent_name == "codex":
        return ["-c", codex_hooks()]
    if agent_name == "agy":
        return []  # hooks come from the agentbridge agy plugin (agb agy-setup)
    return ["--settings", render_hooks()]


def cmd_new(a):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", a.name):
        sys.exit("name: lowercase letters, digits, - and _ only")
    directory = os.path.realpath(os.path.expanduser(a.dir))
    if not os.path.isdir(directory):
        sys.exit(f"no such directory: {directory}")
    if inside_bridge(directory):
        sys.exit("refusing to bridge the bridge's own folder: its sessions could edit the bridge")
    if tmuxctl.alive(a.name):
        sys.exit(f"session {a.name} already exists")
    if any("dangerously" in x or x in ("--permission-mode", "--settings") for x in a.extra):
        sys.exit("extra args may not change permissions or settings")
    env = session_env(a.name, directory, "claude")
    binary = os.environ.get("AB_CLAUDE_BIN", "claude")
    if sys.platform == "win32":
        binary = shutil.which(binary) or binary
    command = [binary, "--settings", render_hooks(),
               "--permission-mode", a.mode, *a.extra]
    error = tmuxctl.new_session(a.name, directory, env, windows_agent_command(command))
    if error:
        sys.exit(error)
    tmuxctl.set_agent(a.name, "claude")
    tmuxctl.set_folder(a.name, directory)
    tmuxctl.style_session(a.name, service_state()[0] == "running", CLICK)
    for _ in range(20):
        time.sleep(0.5)
        text = tmuxctl.capture(a.name).lower()
        if tmuxctl.state(a.name) == "idle":
            print(f"{a.name}: ready in {a.mode} mode ({directory})")
            return
        if "trust" in text and "folder" in text:
            print(f"{a.name}: Claude is asking whether to trust this folder. Run: agb attach {a.name}")
            return
    print(f"{a.name}: started, state {tmuxctl.state(a.name)}. Check it with: agb attach {a.name}")


# Run as plain claude, never in tmux: subcommands, one-shot flags, background agents.
CLAUDE_SUBCOMMANDS = {"agents", "attach", "auth", "auto-mode", "doctor", "gateway", "import", "install",
                      "kill", "logs", "mcp", "plugin", "plugins", "purge", "respawn", "rm", "setup-token",
                      "stop", "ultrareview", "update", "upgrade"}
PLAIN_FLAGS = {"-p", "--print", "-v", "--version", "-h", "--help", "--bg", "--background"}
# Per agent CLI: subcommands and flags that are not an interactive session (run plain), and
# arguments that turn permissions off (never bridged: the phone must not drive an unguarded agent).
AGENT_CLI = {
    "claude": {"subcommands": CLAUDE_SUBCOMMANDS, "plain": PLAIN_FLAGS,
               "unsafe": ("dangerously", "bypassPermissions"), "settings_flag": "--settings"},
    "codex": {"subcommands": {"exec", "e", "review", "login", "logout", "mcp", "mcp-server", "plugin",
                              "app-server", "remote-control", "app", "completion", "update", "doctor",
                              "sandbox", "debug", "apply", "a", "queue", "archive", "delete",
                              "migrate-rollouts", "migrate-nfs-db", "unarchive", "cloud", "exec-server",
                              "features", "help", "agents"},
              "plain": {"-h", "--help", "-V", "--version"},
              "unsafe": ("dangerously", "--yolo", "danger-full-access"), "settings_flag": None},
    "agy": {"subcommands": {"acp", "agent", "agents", "changelog", "help", "install", "mcp", "mic-serve",
                            "models", "plugin", "plugins", "remote-control", "update"},
            "plain": {"-p", "--print", "--prompt", "-h", "-help", "--help", "-v", "--version"},
            "unsafe": ("dangerously",), "settings_flag": None},
}


def wants_plain(args, tty, env, agent_name="claude"):
    """Why this agent call must not be bridged, or None to bridge it."""
    spec = AGENT_CLI[agent_name]
    if env.get("TMUX") or env.get("AGENTBRIDGE_SESSION"):
        return "already inside tmux"
    if not tty:
        return "not an interactive terminal"
    if args and args[0] in spec["subcommands"]:
        return "subcommand"
    if any(a in spec["plain"] or a.startswith("--print=") for a in args):
        return "one-shot flag"
    if any(any(u in a for u in spec["unsafe"]) for a in args) or (
            spec["settings_flag"] and any(a.split("=")[0] == spec["settings_flag"] for a in args)):
        return "permission bypass or custom settings are never bridged"
    return None


def inside_bridge(directory):
    """A session in the bridge's own folder could rewrite the bridge (and its block list)
    from the phone, because the policy lets a project edit its own files. Never bridge it."""
    if sys.platform == "win32":
        import ntpath
        d = ntpath.normcase(ntpath.realpath(directory))
        for root in policy.ROOTS:
            root = ntpath.normcase(ntpath.realpath(root))
            try:
                if ntpath.commonpath([d, root]) == root:
                    return True
            except ValueError:
                pass
        return False
    d = os.path.realpath(directory)
    return any(d == root or d.startswith(root + "/") for root in policy.ROOTS)


def auto_name(directory, live):
    base = re.sub(r"[^a-z0-9_-]+", "-", os.path.basename(directory).lower()).strip("-_")[:24] or "claude"
    if not base[0].isalnum():
        base = "c" + base
    name, i = base, 2
    while name in live:
        name, i = f"{base}-{i}", i + 1
    return name


OFFER_ARGS = {"-r", "--resume", "-c", "--continue", "resume"}


def open_elsewhere(agent_name, directory, args):
    """A bridged session of this agent already open in this folder that no terminal shows (one the
    phone started, or a detached one): offer to show it instead of starting a second copy. Two
    copies of one conversation each get half the messages (phone -> one, terminal -> the other).
    Only for a plain start or a resume (-r/-c, with or without an id), never with a prompt."""
    attached = getattr(tmuxctl, "attached", None)
    folder = getattr(tmuxctl, "folder", None)
    if not attached or not folder or not sys.stdin.isatty():
        return None
    if any(not (a in OFFER_ARGS or re.fullmatch(r"[0-9a-f-]{8,}", a)) for a in args):
        return None
    here = os.path.realpath(directory)
    open_here = [n for n in tmuxctl.names() if tmuxctl.agent(n) == agent_name and not attached(n)
                 and folder(n) and os.path.realpath(folder(n)) == here]
    if not open_here:
        return None
    name = open_here[0]
    try:
        answer = input(f"agentbridge: {agent_name} is already open in this folder as '{name}', with no "
                       f"terminal showing it (its terminal was closed, or the phone started it).\n"
                       f"Show it here instead of starting another copy? [Y/n] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return name if answer.strip().lower() in ("", "y", "yes") else None


def session_env(name, directory, agent_name):
    """Environment a bridged session (and so its hooks) runs with."""
    env = {"AGENTBRIDGE_SESSION": name, "AB_PROJECT": directory, "AB_AGENT": agent_name}
    env.update({key: os.environ[key] for key in PASS_ENV if key in os.environ})
    return env


from .agentwrap import HOLD_MARK  # noqa: E402  (also printed by the Windows wrapper)


def console_python():
    """python.exe for a session wrapper: the background bridge itself runs under pythonw.exe."""
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        console = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(console):
            return console
    return exe


def hold_on_error(command, agent_name=None, binary=None):
    """tmux closes a pane the moment its program ends, and the program's last words go with it.
    If the agent fails within 30 s, keep its message on screen until Enter.
    Ctrl-C (130) and hang-up (129) close as before.

    Claude: a conversation running in Claude's own background cannot be resumed with --settings
    (our hooks), so `claude --settings .. --resume <id>` (or -r, --continue) refuses with
    "That session is running in the background (<id>) ...". Plain claude would attach to it, so
    we do the same: claude attach <id> in this pane.
    Windows: the same in Python (agentbridge.agentwrap); abhost reads state from the screen only."""
    if sys.platform == "win32":
        return [console_python(), "-m", "agentbridge.agentwrap", agent_name or "", binary or command[0], "--", *command]
    attach = ""
    if agent_name == "claude":
        attach = ('if [ "$s" -eq 1 ] && [ -n "$TMUX" ]; then '
                  f"id=$('{tmuxctl.TMUX_BIN}' capture-pane -p -J -S -30 | "
                  "sed -n 's/.*running in the background (\\([0-9a-f]\\{8\\}\\)).*/\\1/p' | tail -n 1); "
                  'if [ -n "$id" ]; then printf "\\nagentbridge: it runs in Claude\'s background, opening it with: '
                  'claude attach %s\\n" "$id"; "$1" attach "$id"; exit $?; fi; fi; ')
    # set -m: the agent gets its own process group, so tmux still names it (not sh) as the pane's program
    script = ('set -m; t=$(date +%s); "$@"; s=$?; ' + attach +
              'if [ "$s" -ne 0 ] && [ "$s" -ne 130 ] && [ "$s" -ne 129 ] && [ $(( $(date +%s) - t )) -lt 30 ]; then '
              f'printf "\\n{HOLD_MARK}%s stopped (exit code %s). Press Enter to close.\\n" "${{1##*/}}" "$s"; '
              'read _; fi; exit "$s"')
    return ["/bin/sh", "-c", script, "agentbridge", *command]


def _exec_plain(binary, args):
    if sys.platform == "win32":
        raise SystemExit(subprocess.call(windows_agent_command([binary, *args])))
    os.execv(binary, [binary, *args])


def cmd_agent(agent_name, args):
    """Drop-in for `claude` / `codex` / `agy`: same args, same permission mode, but inside a
    bridged tmux session with the bridge's hooks loaded for this session only."""
    binary = os.environ.get(f"AB_{agent_name.upper()}_BIN") or shutil.which(agent_name)
    if not binary:
        sys.exit(f"{agent_name} not found on PATH")
    reason = wants_plain(args, sys.stdin.isatty() and sys.stdout.isatty(), os.environ, agent_name)
    if reason:
        if reason.startswith("permission"):
            print(f"agentbridge: not bridged ({reason})", file=sys.stderr)
        _exec_plain(binary, args)
    directory = os.getcwd()
    if inside_bridge(directory):
        print("agentbridge: not bridged (this is the bridge's own folder)", file=sys.stderr)
        _exec_plain(binary, args)
    if agent_name == "agy" and not os.environ.get("AB_AGY_BIN") and not agy_plugin_installed():
        print("agentbridge: not bridged (run `agb agy-setup` once to bridge agy)", file=sys.stderr)
        _exec_plain(binary, args)
    newer = known_update() if sys.stderr.isatty() else None
    if newer:
        print(f"agentbridge: {newer} is available, update with: agb update", file=sys.stderr)
    existing = open_elsewhere(agent_name, directory, args)
    if existing:
        tmuxctl.attach(existing)
    name = auto_name(directory, set(tmuxctl.names()))
    size = shutil.get_terminal_size((120, 40))
    if size.columns <= 0 or size.lines <= 0:  # a terminal reporting 0x0: Python 3.10 returns it as is
        size = os.terminal_size((120, 40))
    error = tmuxctl.new_session(name, directory, session_env(name, directory, agent_name),
                                hold_on_error(windows_agent_command([binary, *hook_args(agent_name), *args]),
                                              agent_name, binary),
                                size.columns, size.lines)
    if error:
        print(f"agentbridge: could not start a session ({error}), starting plain {agent_name}", file=sys.stderr)
        _exec_plain(binary, args)
    tmuxctl.set_agent(name, agent_name)
    tmuxctl.set_folder(name, directory)
    tmuxctl.style_session(name, service_state()[0] == "running", CLICK)
    tmuxctl.attach(name)


USER_PATH = os.path.join(config.HOME, "user_path")
COMMON_BIN = ("~/.local/bin", "/opt/homebrew/bin", "/home/linuxbrew/.linuxbrew/bin", "/usr/local/bin",
              "~/.npm-global/bin", "~/.bun/bin")


def remember_path():
    """The background bridge runs with launchd's short PATH. Sessions started from the phone
    use the PATH of the last terminal that ran agb, so claude, codex, agy and node are found."""
    if sys.platform == "win32" or not sys.stdin.isatty() or not os.environ.get("PATH"):
        return
    try:
        os.makedirs(config.HOME, mode=0o700, exist_ok=True)
        with open(USER_PATH + ".tmp", "w") as f:
            f.write(os.environ["PATH"])
        os.replace(USER_PATH + ".tmp", USER_PATH)
    except OSError:
        pass


def agent_path():
    if sys.platform == "win32":
        return os.environ.get("PATH", "")
    try:
        with open(USER_PATH) as f:
            saved = f.read().strip()
    except OSError:
        saved = ""
    parts = saved.split(":") + os.environ.get("PATH", "").split(":") + [os.path.expanduser(d) for d in COMMON_BIN]
    return ":".join(dict.fromkeys(p for p in parts if p))


def phone_folder_problem(directory):
    """Why the phone may not start a session in this folder, or None."""
    directory = os.path.realpath(os.path.expanduser(directory))
    if not os.path.isdir(directory):
        return f"No such folder: {directory}"
    if inside_bridge(directory):
        return "Refused: that is AgentBridge's own folder."
    home = os.path.realpath(os.path.expanduser("~"))
    if directory == home or os.path.dirname(directory) == directory:
        # The policy lets a session edit its own project: a whole home folder or drive is too much.
        return f"Pick a project folder inside {directory}, not the whole of it."
    return None


# Each agent's own "continue the most recent conversation" (claude and codex: the one in this folder),
# and "resume this conversation id".
RESUME_ARGS = {"claude": ["--continue"], "codex": ["resume", "--last"], "agy": ["--continue"]}
RESUME_ID_ARGS = {"claude": ["--resume"], "codex": ["resume"], "agy": ["--conversation"]}


def agent_argv(binary, agent_name, resume=False):
    """Command line for a phone-started session, hooks loaded. resume: False (new conversation),
    True (the most recent one) or a conversation id from history.conversations()."""
    if not resume:
        return [binary, *hook_args(agent_name)]
    from .history import ID_RE
    if resume is not True and not ID_RE.fullmatch(str(resume)):
        raise ValueError("bad conversation id")
    extra = RESUME_ARGS[agent_name] if resume is True else [*RESUME_ID_ARGS[agent_name], resume]
    if agent_name == "codex":  # a subcommand: its options come after it
        return [binary, *extra, *hook_args("codex")]
    return [binary, *hook_args(agent_name), *extra]


def agent_binary(agent_name):
    """The agent CLI as the bridge sees it (the bridge's own PATH is short), or None."""
    return os.environ.get(f"AB_{agent_name.upper()}_BIN") or shutil.which(agent_name, path=agent_path())


def start_for_phone(agent_name, directory, resume=False, stop_first=False):
    """Start a bridged session from the phone (/new). Returns (name, None) or (None, why not).
    resume: False, True (the most recent conversation) or a conversation id.
    stop_first: that Claude conversation runs in Claude's background; stop it there first."""
    if agent_name not in AGENT_CLI:
        return None, f"Unknown agent {agent_name}. Use claude, codex or agy."
    directory = os.path.realpath(os.path.expanduser(directory))
    problem = phone_folder_problem(directory)
    if problem:
        return None, problem
    path = agent_path()
    binary = os.environ.get(f"AB_{agent_name.upper()}_BIN") or shutil.which(agent_name, path=path)
    if not binary:
        return None, (f"{agent_name} was not found. Run any agb command once in a terminal "
                      "so the bridge learns your PATH, then try again.")
    if agent_name == "agy" and not os.environ.get("AB_AGY_BIN"):
        try:
            ready = agy_plugin_installed(binary)
        except (OSError, subprocess.SubprocessError):
            ready = False
        if not ready:
            return None, "agy is not bridged yet. Run  agb agy-setup  once at the computer."
    if stop_first and agent_name == "claude" and resume not in (True, False):
        from .history import ID_RE
        if ID_RE.fullmatch(str(resume)):
            subprocess.run(windows_agent_command([binary, "stop", resume]), capture_output=True, timeout=30,
                           env={**os.environ, "PATH": path} if sys.platform != "win32" else None,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    name = auto_name(directory, set(tmuxctl.names()))
    env = session_env(name, directory, agent_name)
    if sys.platform != "win32":
        env["PATH"] = path
    error = tmuxctl.new_session(name, directory, env,
                                hold_on_error(windows_agent_command(agent_argv(binary, agent_name, resume)),
                                              agent_name, binary))
    if error:
        return None, f"Could not start the session: {error}"
    tmuxctl.set_agent(name, agent_name)
    tmuxctl.set_folder(name, directory)
    tmuxctl.style_session(name, True, CLICK)
    return name, None


def cmd_claude(args):
    cmd_agent("claude", args)


def cmd_list(_):
    for name in tmuxctl.names():
        print(f"{name}\t{tmuxctl.state(name)}\t{tmuxctl.mode(name)}"
              f"\t{'private' if tmuxctl.is_private(name) else 'shared'}")


def cmd_attach(a):
    tmuxctl.attach(a.name)


def cmd_kill(a):
    tmuxctl.kill(a.name)


def cmd_bridge(args):
    """Run the bridge in this terminal (the background service runs exactly this)."""
    if sys.platform == "win32":
        from .drivers.winpower import keep_awake
        if args.service_log:
            from contextlib import redirect_stderr, redirect_stdout
            from .drivers.winsched import publish_pid
            with open(args.service_log, "a", encoding="utf-8", buffering=1) as output, \
                    redirect_stdout(output), redirect_stderr(output), publish_pid():
                from . import bridge
                keep_awake(args.keep_awake)
                try:
                    bridge.run()
                except Exception:
                    import traceback
                    traceback.print_exc()
                    raise
            return
        keep_awake(os.environ.get("AB_KEEP_AWAKE", "never"))
    elif sys.platform.startswith("linux"):
        # The systemd unit passes --keep-awake; in a terminal it defaults to never (sleeps normally).
        from .drivers.linuxpower import keep_awake
        keep_awake(args.keep_awake if "--keep-awake" in sys.argv else os.environ.get("AB_KEEP_AWAKE", "never"))
    from . import bridge
    bridge.run()


AWAKE_MODES = {"charger": "kept awake only while charging", "always": "kept awake (also on battery)",
               "never": "sleeps normally"}


def awake_mode():
    mode = config.read_config().get("AWAKE", "charger")
    return mode if mode in AWAKE_MODES else "charger"


def install_service():
    require_service().install([launcher("agentbridge"), "bridge"], LOG, config.HOME, awake_mode())


def linux_awake_note():
    """Linux: what keep-awake really holds (polkit may allow only the idle lock), or ''."""
    if not sys.platform.startswith("linux") or awake_mode() == "never":
        return ""
    from .drivers import linuxpower
    what = linuxpower.held()
    if what == "idle":
        return "; automatic suspend blocked, full sleep block needs: agb awake --polkit"
    if what == "" and linuxpower.wanted(awake_mode()):
        return "; keep-awake NOT held, see agb logs"
    return ""


def install_polkit_rule():
    from .drivers import linuxpower
    import getpass
    rule = linuxpower.POLKIT_RULE.format(user=getpass.getuser())
    print(f"This lets the AgentBridge service block sleep for user {getpass.getuser()}. It writes "
          f"{linuxpower.POLKIT_FILE} (sudo asks for your password):\n\n{rule}")
    r = subprocess.run(["sudo", "tee", linuxpower.POLKIT_FILE], input=rule, text=True, stdout=subprocess.DEVNULL)
    if r.returncode:
        sys.exit("Not installed. Nothing was changed.")
    if service_state()[0] == "running":
        install_service()  # restart: the new lock is taken at start
    print("Installed. Remove it any time: sudo rm " + linuxpower.POLKIT_FILE)


def cmd_awake(a):
    """When the bridge keeps the computer awake: charger (default), always, or never."""
    machine = config.MACHINE
    if getattr(a, "polkit", False):
        if not sys.platform.startswith("linux"):
            sys.exit("--polkit is for Linux only.")
        return install_polkit_rule()
    if not a.mode:
        print(f"Keep-awake: {awake_mode()} ({machine} {AWAKE_MODES[awake_mode()]}{linux_awake_note()}). "
              "Change: agb awake charger|always|never")
        return
    config.write_config({"AWAKE": a.mode})
    if service_state()[0] == "running":
        install_service()  # restart under the new keep-awake setting
    print(f"Keep-awake: {a.mode}. While the bridge is on: {machine} {AWAKE_MODES[a.mode]}."
          + (" On battery it can sleep, and the phone can't reach it then." if a.mode == "charger" else ""))


def cmd_service(a):
    service = require_service()
    if a.action == "install":
        install_service()
        print(f"Bridge running in the background and at every login. Log: {LOG}")
    elif a.action == "uninstall":
        service.uninstall()
        print("Bridge service removed.")
    else:
        state, pid = service.state()
        print("not installed" if state is None else state + (f", pid {pid}" if pid else ""))


def env_value(key):
    if key == "TELEGRAM_BOT_TOKEN":
        return config.get_token()
    return os.environ.get(key) or config.read_config().get(key, "")


def paired_chat():
    if env_value("TELEGRAM_CHAT_ID"):
        return env_value("TELEGRAM_CHAT_ID")
    try:
        row = db().execute("select v from kv where k='tg_chat'").fetchone()
    except sqlite3.OperationalError:
        return ""
    return row[0] if row else ""


def telegram(method, **body):
    """Direct Bot API call from ab (the bridge may be stopped). Returns the result or None."""
    import urllib.request
    token = env_value("TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    base = os.environ.get("AB_TG_BASE", "https://api.telegram.org")
    req = urllib.request.Request(f"{base}/bot{token}/{method}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r).get("result")
    except Exception:
        return None


def notify(text):
    """A status line on the phone: silent and italic, like the bridge's own notes."""
    import html
    chat = paired_chat()
    if not chat:
        return False
    for attempt in range(3):  # a click on the bar has nobody watching: retry a brief network blip
        if telegram("sendMessage", chat_id=chat, text=f"<i>{html.escape(text, quote=False)}</i>",
                    parse_mode="HTML", disable_notification=True):
            return True
        time.sleep(1 + attempt)
    return False


BOARD_OFF = "📋 <b>Sessions</b>\n🔴 <i>Bridge is off: sessions can't be reached from here.</i>"


def board_off():
    """The bridge is stopping, so it cannot edit its pinned board: say so on the board."""
    chat = paired_chat()
    try:
        row = db().execute("select v from kv where k='board_msg_id'").fetchone()
    except sqlite3.OperationalError:
        row = None
    if chat and row:
        text = BOARD_OFF
        telegram("editMessageText", chat_id=chat, message_id=int(row[0]), parse_mode="HTML", text=text)
        try:  # record it, or the restarted bridge thinks the board is unchanged and leaves "off" up
            conn = db()
            conn.execute("insert or replace into kv values('board_text', ?)", (text,))
            conn.commit()
        except sqlite3.OperationalError:
            pass


def service_state():
    from . import drivers
    return drivers.service.state() if drivers.service else (None, None)


def cmd_on(_):
    state, _pid = service_state()
    if state == "running":
        tmuxctl.style_all(True, CLICK)
        print("Bridge is already on.")
        return
    if not env_value("TELEGRAM_BOT_TOKEN") and not env_value("AB_TRANSPORT"):
        sys.exit("No Telegram bot token yet, so the bridge has nothing to connect to. Run: agentbridge setup")
    install_service()
    tmuxctl.style_all(service_state()[0] == "running", CLICK)
    sent = notify("🟢 Bridge is on. Your sessions are reachable again.")
    machine = config.MACHINE
    print(f"Bridge ON: reachable from your phone, {machine} {AWAKE_MODES[awake_mode()]}, starts at login."
          + ("" if sent else " (Could not message the phone.)"))


def cmd_off(_):
    if service_state()[0] is None:
        tmuxctl.style_all(False, CLICK)
        print("Bridge is already off.")
        return
    board_off()
    sent = notify(f"🔴 Bridge turned off at the {config.MACHINE}. Sessions keep running, but this chat can't reach them "
                  "until it is turned on again.")
    require_service().stop()  # stays off after a restart; releases keep-awake
    tmuxctl.style_all(False, CLICK)
    machine = config.MACHINE
    print(f"Bridge OFF: phone can't reach sessions, {machine} sleeps normally, stays off after restart."
          + ("" if sent else " (Could not message the phone.)") + "\nTurn it back on with: agb on")


def cmd_toggle(_):
    lock = switch_lock()
    if not lock:
        print("A switch is already in progress.")
        return
    try:
        (cmd_off if bridge_on() else cmd_on)(None)
    finally:
        lock.close()


def bridge_on():
    return service_state()[0] == "running"


def set_privacy(name, private):
    if not tmuxctl.alive(name):
        sys.exit(f"no session {name}")
    was = tmuxctl.is_private(name)
    tmuxctl.set_private(name, private)
    tmuxctl.style_session(name, bridge_on(), CLICK)
    if was and not private:
        notify(f"▸ {name} · 🔓 shared with your phone again.")
    # Going private sends nothing: the point is that the phone stops hearing about it.
    print(f"{name}: {'private, hidden from the phone' if private else 'shared with the phone'}")


def cmd_private(a):
    set_privacy(a.name, True)


def cmd_share(a):
    set_privacy(a.name, False)


def switch_lock():
    """One bridge switch at a time, so a double-click cannot start two."""
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    lock = open(os.path.join(RUN_DIR, "toggle.lock"), "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        lock.close()
        return None
    return lock


def cmd_click(a):
    """A click on the bar: ON / OFF set the bridge (no-op if already so), private flips this
    session. tmux passes the clicked range and its own session name (ab-<name>)."""
    name = a.session[len(tmuxctl.PREFIX):] if a.session.startswith(tmuxctl.PREFIX) else a.session
    if a.range == "limit" and sys.platform != "win32":
        tmuxctl.toggle_limit(name)
        return
    if a.range == "update":
        newer = known_update()
        if newer and sys.platform != "win32":
            tmuxctl.tmux("display-message", "-t", tmuxctl.pane(name), "-d", "6000",
                         f"AgentBridge {newer} is available. To update, run: agb update")
        return
    if a.range == "private":
        if tmuxctl.alive(name):
            set_privacy(name, not tmuxctl.is_private(name))
        return
    if a.range not in ("on", "off") or (a.range == "on") == bridge_on():
        return
    lock = switch_lock()
    if lock:
        try:
            (cmd_on if a.range == "on" else cmd_off)(None)
        finally:
            lock.close()


PIN_TRIES = 3


def ask_current_pin():
    """Changing or removing a PIN needs the current one (3 tries). True if it was given."""
    from . import masked
    for left in range(PIN_TRIES - 1, -1, -1):
        if policy.pin_ok(RUN_DIR, masked.ask("Current PIN: ")):
            return True
        print("Wrong PIN." + (f" {left} {'try' if left == 1 else 'tries'} left." if left else ""))
    return False


def cmd_pin(a):
    """Set the PIN that /new and /unlock ask for. Only here at the computer: the phone can never set
    or change it. Changing or removing it needs the current PIN; --reset is for a forgotten one.
    The phone is told every time, so a change you did not make does not go unnoticed."""
    from . import masked
    path = policy.pin_path(RUN_DIR)
    have = os.path.exists(path)
    reset, clear = getattr(a, "reset", False), getattr(a, "clear", False)
    if reset and not have:
        reset = False  # nothing to reset: just set one
    if have and not reset:
        if not ask_current_pin():
            sys.exit("PIN not changed. Forgot it? Run: agb pin --reset")
    elif reset:
        print("This replaces the PIN without the old one. Your phone will be told it was reset.")
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit("PIN not changed.")
    if clear:
        if have:
            os.remove(path)
        notify(f"🔑 The PIN was removed at the {config.MACHINE}. /new and /unlock are off until one is set.")
        print("PIN removed: /new and /unlock are off.")
        return
    pin = masked.ask("New PIN (4-32 characters, no spaces): ")
    if not (4 <= len(pin) <= 32) or " " in pin:
        sys.exit("PIN must be 4-32 characters with no spaces.")
    if masked.ask("Again: ") != pin:
        sys.exit("The two PINs did not match.")
    policy.set_pin(RUN_DIR, pin)
    try:  # a new PIN also lifts any lockout from wrong tries
        conn = db()
        conn.execute("delete from kv where k in ('pin_fails','pin_disabled','pin_paused_until')")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    what = "reset (without the old PIN)" if reset else ("changed" if have else "set")
    notify(f"🔑 The PIN was {what} at the {config.MACHINE}. If that was not you, run agb pin --reset there.")
    print(f"PIN {what.split()[0]}. The phone asks for it for /new and /unlock.")


VOICE_MODELS = {"small": 400_000_000, "base": 130_000_000}  # name -> minimum plausible size (bytes)
VOICE_CONF = os.path.join(RUN_DIR, "voice.json")


def cmd_voice_setup(a):
    """Optional add-on: speech-to-text for Telegram voice notes, on this Mac (whisper.cpp).
    Nothing is installed unless the user runs this."""
    if a.remove:
        model = None
        if os.path.exists(VOICE_CONF):
            with open(VOICE_CONF) as f:
                model = json.load(f).get("model")
            os.remove(VOICE_CONF)
        if model and os.path.exists(model) and model.startswith(config.MODELS_DIR):
            os.remove(model)
        print("Voice notes are off and the speech model is deleted.\n"
              "whisper-cpp and ffmpeg stay installed (other tools may use them). To remove them too:\n"
              "  brew uninstall whisper-cpp ffmpeg")
        return
    brew = shutil.which("brew") or ("/opt/homebrew/bin/brew" if sys.platform == "darwin" else None)
    missing = [pkg for pkg, binary in (("whisper-cpp", "whisper-cli"), ("ffmpeg", "ffmpeg"))
               if not shutil.which(binary)]
    if missing and not brew:
        sys.exit(f"Voice notes need {' and '.join(missing)} (whisper-cli and ffmpeg on the PATH). Install them, "
                 "e.g. sudo apt install ffmpeg, and whisper.cpp from https://github.com/ggml-org/whisper.cpp "
                 "or Homebrew on Linux (brew install whisper-cpp), then run: agb voice-setup")
    if missing:
        print(f"Installing {', '.join(missing)} with Homebrew…")
        if subprocess.run([brew, "install", *missing]).returncode:
            sys.exit("Homebrew install failed; nothing was turned on.")
    whisper, ffmpeg = shutil.which("whisper-cli"), shutil.which("ffmpeg")
    if not (whisper and ffmpeg):
        sys.exit("whisper-cli or ffmpeg still not found; nothing was turned on.")
    models = config.MODELS_DIR
    os.makedirs(models, exist_ok=True)
    model = os.path.join(models, f"ggml-{a.model}.bin")
    if not os.path.exists(model) or os.path.getsize(model) < VOICE_MODELS[a.model]:
        import urllib.request
        url = f"https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-{a.model}.bin"
        print(f"Downloading the '{a.model}' speech model…")
        partial = model + ".part"
        with urllib.request.urlopen(url, timeout=60) as r, open(partial, "wb") as f:
            total, done = int(r.headers.get("Content-Length") or 0), 0
            while chunk := r.read(1 << 20):
                f.write(chunk)
                done += len(chunk)
                if total:
                    print(f"\r  {done * 100 // total}%  ({done >> 20} / {total >> 20} MB)", end="", flush=True)
        print()
        if os.path.getsize(partial) < VOICE_MODELS[a.model]:
            os.remove(partial)
            sys.exit("The model download looks incomplete; nothing was turned on.")
        os.replace(partial, model)
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    with open(VOICE_CONF, "w") as f:
        json.dump({"whisper": whisper, "ffmpeg": ffmpeg, "model": model}, f)
    print("Voice notes are ON. Send one to the bot: you'll see what it heard, then tap Send.\n"
          "Turn off any time: agb voice-setup --remove")


def check_token(token):
    """Ask Telegram who this token belongs to. Returns the bot's username or None."""
    import urllib.request
    base = os.environ.get("AB_TG_BASE", "https://api.telegram.org")
    try:
        with urllib.request.urlopen(f"{base}/bot{token}/getMe", timeout=10) as r:
            return json.load(r).get("result", {}).get("username")
    except Exception:
        return None


def save_token(token):
    """Validate, store (Keychain when possible), restart the bridge so it uses the new token."""
    bot = check_token(token)
    if not bot:
        return None, None
    where = config.set_token(token)
    if service_state()[0] == "running":
        install_service()
    return bot, where


def cmd_token(a):
    if a.clear:
        config.delete_token()
        store = config.token_store()
        print(f"Bot token removed from the {store} and config." if store != "config file"
              else "Bot token removed from the config file.")
        return
    from . import masked
    token = masked.ask("Telegram bot token (from @BotFather; shown as *): ").strip()
    bot, where = save_token(token)
    if not bot:
        sys.exit("Telegram did not accept that token. Nothing was changed.")
    print(f"Token for @{bot} saved in the {config.token_store() if where == 'keychain' else 'config file'}."
          " The bridge uses it from now on.")


def cmd_status(_):
    state, pid = service_state()
    on = state == "running"
    machine = config.MACHINE
    pid_info = f"pid {pid}; " if pid else ""
    print(f"Bridge:    {'ON' if on else 'OFF'}" + (f" ({pid_info}{machine} {AWAKE_MODES[awake_mode()]}{linux_awake_note()})" if on else
          ("" if state is None else f" ({state})")))
    bot = telegram("getMe") if env_value("TELEGRAM_BOT_TOKEN") else None
    print(f"Token:     {config.token_location() or 'not set (agentbridge token)'}")
    print(f"Telegram:  {'@' + bot['username'] if bot else 'bot not reachable or no token'}, "
          f"{'paired' if paired_chat() else 'NOT paired (agb pair)'}")
    names = tmuxctl.names()
    print("Sessions:  " + (", ".join(f"{n} ({tmuxctl.state(n)}{', private' if tmuxctl.is_private(n) else ''})"
                                     for n in names) or "none"))
    from . import __version__, update
    newer = known_update()
    print(f"Version:   {__version__}" + (f" ({newer} is available: agb update)" if newer else "")
          + (", updates itself" if update.auto_enabled() else ""))


def known_update():
    """The newer version the bridge last saw on PyPI, or None (read from its database, no network)."""
    from . import update
    try:
        row = db().execute("select v from kv where k='update_latest'").fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row and update.newer(row[0]) else None


def cmd_update(a):
    """agb update [--check]: update this install the way it was installed, then restart the bridge."""
    from . import __version__, update
    latest = update.latest_version()
    if not latest:
        sys.exit("Could not reach PyPI to check for a newer version. Try again later.")
    kind = update.method()
    if not update.newer(latest):
        print(f"AgentBridge {__version__} is the latest version.")
        return
    news = update.whats_new(latest)
    print(f"AgentBridge {latest} is available (you have {__version__}).")
    for line in news:
        print(f"  • {line}")
    print(f"{'More' if news else 'What' + chr(39) + 's new'}: {update.RELEASES.format(version=latest)}")
    if a.check:
        print(f"Update: agb update   (or: {update.how(kind)})")
        return
    if kind == "other":
        sys.exit(f"This copy was installed with pip or from source. Update it with: {update.how(kind)}")
    if sys.platform == "win32" and tmuxctl.names():
        sys.exit("Close the open sessions first (agb list): Windows keeps their files locked during the update.")
    ok, output = update.run(kind, agent_path(), log=lambda line: print("$ " + line, flush=True))
    if not ok:
        sys.exit(f"The update did not finish:\n{output}\nTry it by hand: {update.how(kind)}")
    now = update.installed_version(launcher("agentbridge")) or "?"
    print(f"Updated: AgentBridge {now}.")
    if service_state()[0] == "running":
        install_service()  # the bridge restarts on the new version
        print("Bridge restarted on the new version.")


def cmd_autoupdate(a):
    """agb autoupdate [on|off]: let the bridge update itself (only while every session is idle)."""
    from . import update
    if not a.mode:
        print(f"Automatic updates: {'on' if update.auto_enabled() else 'off'}. "
              "Change: agb autoupdate on|off   (off: the phone is told about new versions; update with agb update)")
        return
    config.write_config({"AUTOUPDATE": "1" if a.mode == "on" else "0"})
    print("Automatic updates on: when a new version comes out, the bridge updates itself while every session "
          "is idle, restarts, and tells the phone." if a.mode == "on" else
          "Automatic updates off: the phone is told about new versions; update with agb update.")


def cmd_files(a):
    """agb files [on|off]: whether the files an agent makes in a turn follow its reply to the phone."""
    if not a.mode:
        on = config.read_config().get("SEND_FILES", "1") != "0"
        print(f"Files the agents make are {'sent to the phone' if on else 'not sent'}. Change: agb files on|off")
        return
    config.write_config({"SEND_FILES": "1" if a.mode == "on" else "0"})
    print("On: after a reply, the pictures, PDFs, documents and archives the agent made in that turn are sent "
          "to the phone; other files it wrote are offered behind a button. Never sent: private sessions, "
          "credential and hidden files, files over 50 MB." if a.mode == "on" else
          "Off: no files are sent to the phone. Replies are not affected.")


def bridge_health(timeout=3):
    """What the running bridge says about itself (GET /health on its hook port), or None."""
    import httpx
    try:
        with open(os.path.join(RUN_DIR, "hook_token")) as f:
            token = f.read().strip()
        r = httpx.get(f"http://127.0.0.1:{os.environ.get('AB_HOOK_PORT', '8788')}/health",
                      headers={"X-AB-Hook": token}, timeout=timeout)
        if r.status_code == 404:  # a bridge from before 0.4.5: it answers, but has no /health
            return {"old": True}
        return r.json() if r.status_code == 200 else None
    except (OSError, httpx.HTTPError, ValueError):
        return None


def cmd_doctor(_):
    """agb doctor: check the whole setup and say what to fix. No tokens or chat ids are printed,
    so the output can be pasted into a bug report."""
    from . import __version__, update
    fails = []

    def line(level, label, detail=""):
        if level == "FAIL":
            fails.append(label)
        print(f"{level:4}  {label}" + (f": {detail}" if detail else ""), flush=True)

    kind = update.method()
    system = {"darwin": "macOS", "win32": "Windows"}.get(sys.platform, sys.platform.capitalize())
    line("OK", "AgentBridge", f"{__version__} ({kind} install, Python {sys.version.split()[0]}, {system})")
    latest = update.latest_version(timeout=5)
    if latest and update.newer(latest):
        line("WARN", "Update", f"{latest} is available: agb update")
    elif not latest:
        line("WARN", "Update", "could not reach PyPI to check")

    # Telegram
    if not env_value("TELEGRAM_BOT_TOKEN") and not env_value("AB_TRANSPORT"):
        line("FAIL", "Bot token", "not set: agb setup")
    else:
        bot = telegram("getMe") if env_value("TELEGRAM_BOT_TOKEN") else {"username": "(other transport)"}
        name = bot.get("username") if isinstance(bot, dict) else None
        line("OK" if bot else "FAIL", "Telegram bot", (f"@{name}" if name else "reachable") if bot else
             "not reachable (no internet, or the token was revoked: agb token)")
        line("OK" if paired_chat() else "FAIL", "Paired", "yes" if paired_chat() else "no: agb pair")
    line("OK" if os.path.exists(policy.pin_path(RUN_DIR)) else "WARN", "PIN",
         "set" if os.path.exists(policy.pin_path(RUN_DIR)) else "not set: the phone cannot start sessions (agb pin)")

    # the bridge
    state, pid = service_state()
    line("OK" if state == "running" else "FAIL", "Bridge service",
         f"running (pid {pid})" if state == "running" else f"{state or 'not installed'}: agb on")
    health = bridge_health()
    if health is None:
        line("FAIL" if state == "running" else "WARN", "Bridge answers",
             "no answer on its local port" + (": agb off, then agb on" if state == "running" else ""))
    elif health.get("old"):
        line("WARN", "Bridge version", "the running bridge is an older version than this one: agb off, then agb on")
        health = None  # it cannot say which sessions the phone sees
    else:
        here = os.path.realpath(sys.prefix)
        same = os.path.normcase(health.get("prefix", "")) == os.path.normcase(here)
        if health.get("version") != __version__:
            line("WARN", "Bridge version", f"the bridge runs {health.get('version')} but {__version__} is installed:"
                 " agb off, then agb on")
        elif not same:
            line("WARN", "Bridge copy", f"the bridge runs from {health.get('prefix')}, this command from {here}:"
                 " run agb on with the copy you want")
        else:
            line("OK", "Bridge", f"{health.get('version')}, same copy as this command, {health.get('transport')}")

    # agents and hooks
    hook = launcher("agentbridge-hook")
    line("OK" if os.path.exists(hook) or shutil.which(hook) else "FAIL", "Hook program",
         hook if os.path.exists(hook) or shutil.which(hook) else f"{hook} is missing: reinstall AgentBridge")
    path = agent_path()
    for agent_name in ("claude", "codex", "agy"):
        found = shutil.which(agent_name, path=path)
        if not found:
            line("--", agent_name, "not installed")
            continue
        detail = found
        if agent_name == "agy":
            try:
                plugged = agy_plugin_installed(found)
            except (OSError, subprocess.SubprocessError):
                plugged = None
            if plugged is False:
                line("WARN", "agy", f"{found}, but its AgentBridge plugin is not installed: agb agy-setup")
                continue
        line("OK", agent_name, detail)

    # the bar and the sessions
    if sys.platform != "win32" and shutil.which("tmux"):
        version = subprocess.run(["tmux", "-V"], capture_output=True, text=True).stdout.strip()
        from .drivers import tmux as tmux_driver
        line("OK" if tmux_driver.tmux_at_least(3, 0) else "WARN", "tmux", version or "?")
        keys = subprocess.run(["tmux", "list-keys", "-T", "root", "MouseDown1Status"],
                              capture_output=True, text=True).stdout
        mine = launcher("agentbridge")
        if keys and " click " in keys and mine not in keys:
            used = re.search(r"'([^']*)' click", keys)
            line("WARN", "Bar clicks", f"go to {used[1] if used else 'another copy'}, not {mine}: "
                 "start a session with this copy (agb claude) to fix")
        if sys.platform == "darwin" and os.path.basename(tmux_driver.owner() or "") == "tmux":
            line("WARN", "Local network", "macOS blocks it for the open sessions (\"No route to host\"), which an "
                 "older version started: end them all, then start them again")
    elif sys.platform == "win32":
        from .drivers import winhost
        host = winhost._binary()
        line("OK" if os.path.exists(host) else "FAIL", "abhost", host if os.path.exists(host)
             else f"{host} is missing: reinstall AgentBridge")
    names = tmuxctl.names()
    if not names:
        line("OK", "Sessions", "none open")
    seen = (health or {}).get("sessions") or {}
    for name in names:
        private = tmuxctl.is_private(name)
        about = f"{tmuxctl.agent(name)}, {tmuxctl.state(name)}, {'private' if private else 'public'}"
        if health is not None and name in seen and seen[name] == private:
            line("FAIL", f"Session {name}", about + (": the bridge still shows it on the phone" if private
                                                     else ": the bridge hides it from the phone"))
        else:
            line("OK", f"Session {name}", about)
    print("\n" + ("All good." if not fails else f"{len(fails)} problem(s) above.")
          + " This output has no tokens or chat ids: paste it into a bug report as it is.")
    if fails:
        sys.exit(1)


def cmd_fix_mouse(_):
    """agb fix-mouse: selecting text stopped working in a session's terminal."""
    if os.name == "nt":
        sys.exit("fix-mouse is for macOS and Linux (tmux sessions).")
    from .drivers import tmux as driver
    done = driver.reset_mouse()
    if not done:
        print("No terminal is showing a bridged session right now, so there was nothing to fix.")
    else:
        print(f"Mouse reset in: {', '.join(done)}. Try selecting again.")


def cmd_logs(_):
    os.execvp("tail", ["tail", "-n", "40", "-f", LOG])


def db():
    return sqlite3.connect(config.DB_PATH)


def cmd_pair(_):
    try:
        row = db().execute("select v from kv where k='tg_chat'").fetchone()
    except sqlite3.OperationalError:
        row = None
    if row:
        print("Already paired. Run  agb unpair  first to pair a different chat.")
        return
    path = os.path.join(RUN_DIR, "pair_code")
    if not os.path.exists(path):
        sys.exit("No code yet. Start the bridge (agb bridge, or agb service install), "
                 "send any message to your bot, then run agb pair again.")
    with open(path) as f:
        print(f"Send this to your Telegram bot:\n\n  /pair {f.read().strip()}\n")


def cmd_unpair(_):
    conn = db()
    conn.execute("delete from kv where k='tg_chat'")
    conn.commit()
    print("Unpaired. Message the bot, then run  agb pair  for a new code."
          " (TELEGRAM_CHAT_ID in .env, if set, still wins.)")


def main():
    argv = sys.argv[1:]
    remember_path()
    if argv[:1] and argv[0] in AGENT_CLI:
        return cmd_agent(argv[0], argv[1:])  # every arg belongs to the agent, so no argparse
    extra = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    p = argparse.ArgumentParser(prog="agentbridge", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    from . import __version__
    p.add_argument("--version", action="version", version=f"agentbridge {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    new = sub.add_parser("new")
    new.add_argument("name")
    new.add_argument("dir")
    new.add_argument("--mode", choices=["manual", "auto"], default="manual")
    new.set_defaults(fn=cmd_new)
    bridge = sub.add_parser("bridge")
    bridge.add_argument("--service-log", help=argparse.SUPPRESS)
    bridge.add_argument("--keep-awake", choices=AWAKE_MODES, default="charger", help=argparse.SUPPRESS)
    bridge.set_defaults(fn=cmd_bridge)
    for name, fn in (("list", cmd_list), ("logs", cmd_logs),
                     ("on", cmd_on), ("off", cmd_off), ("toggle", cmd_toggle), ("status", cmd_status),
                     ("pair", cmd_pair), ("unpair", cmd_unpair)):
        sub.add_parser(name).set_defaults(fn=fn)
    for name, fn in (("attach", cmd_attach), ("kill", cmd_kill), ("private", cmd_private),
                     ("share", cmd_share)):
        s = sub.add_parser(name)
        s.add_argument("name")
        s.set_defaults(fn=fn)
    click = sub.add_parser("click")  # what tmux runs when a switch in the bar is clicked
    click.add_argument("range", nargs="?", default="")
    click.add_argument("session", nargs="?", default="")
    click.set_defaults(fn=cmd_click)
    voice = sub.add_parser("voice-setup")  # optional: speech-to-text for voice notes (or --remove)
    voice.add_argument("--remove", action="store_true")
    voice.add_argument("--model", choices=sorted(VOICE_MODELS), default="small")
    voice.set_defaults(fn=cmd_voice_setup)
    mig = sub.add_parser("migrate")  # move a pre-package install (one folder) to ~/.agentbridge
    mig.add_argument("--from", dest="old", required=True)
    mig.set_defaults(fn=lambda a: sys.exit(__import__("agentbridge.migrate", fromlist=["run"]).run(
        sys.modules[__name__], a.old)))
    aliases = sub.add_parser("aliases", help="remove the AgentBridge aliases from your shell profile")
    aliases.add_argument("--remove", action="store_true", required=True)
    aliases.set_defaults(fn=lambda _: print("Removed AgentBridge profile block." if setup_wizard.remove_aliases(setup_wizard.rc_file()) else "No AgentBridge profile block found."))
    sub.add_parser("setup").set_defaults(fn=lambda _: sys.exit(setup_wizard.run(sys.modules[__name__])))
    tok = sub.add_parser("token")  # set (or --clear) the Telegram bot token
    tok.add_argument("--clear", action="store_true")
    tok.set_defaults(fn=cmd_token)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)  # check the whole setup, say what to fix
    sub.add_parser("fix-mouse").set_defaults(fn=cmd_fix_mouse)  # a terminal that stopped sending drags
    upd = sub.add_parser("update")  # update AgentBridge the way it was installed, restart the bridge
    upd.add_argument("--check", action="store_true", help="only say whether there is a newer version")
    upd.set_defaults(fn=cmd_update)
    au = sub.add_parser("autoupdate")  # let the bridge update itself while every session is idle
    au.add_argument("mode", nargs="?", choices=["on", "off"])
    au.set_defaults(fn=cmd_autoupdate)
    fl = sub.add_parser("files")  # send the files an agent makes to the phone
    fl.add_argument("mode", nargs="?", choices=["on", "off"])
    fl.set_defaults(fn=cmd_files)
    awake = sub.add_parser("awake")  # when the bridge keeps the Mac awake
    awake.add_argument("mode", nargs="?", choices=sorted(AWAKE_MODES))
    awake.add_argument("--polkit", action="store_true", help="Linux: let the bridge block sleep (installs a polkit rule with sudo)")
    awake.set_defaults(fn=cmd_awake)
    pin = sub.add_parser("pin")  # set the PIN for /unlock from the phone (or --clear)
    pin.add_argument("--clear", action="store_true")
    pin.add_argument("--reset", action="store_true", help="set a new PIN without the old one (forgotten)")
    pin.set_defaults(fn=cmd_pin)
    agy = sub.add_parser("agy-setup")  # install (or --remove) the agentbridge agy plugin
    agy.add_argument("--remove", action="store_true")
    agy.set_defaults(fn=cmd_agy_setup)
    svc = sub.add_parser("service")
    svc.add_argument("action", choices=["install", "uninstall", "status"])
    svc.set_defaults(fn=cmd_service)
    a = p.parse_args(argv)
    a.extra = extra
    try:
        a.fn(a)
    except KeyboardInterrupt:  # Ctrl-C at a prompt: a word, not a Python traceback
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
