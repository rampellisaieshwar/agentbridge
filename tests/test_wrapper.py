#!/usr/bin/env python3
"""`ab claude` wrapper: what gets bridged, naming, and a real run in a pseudo-terminal
with a fake claude. Run: .venv/bin/python tests/test_wrapper.py"""
import importlib.machinery, importlib.util, os, re, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", __import__("tempfile").mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
# A private tmux server for the WHOLE file, set before anything runs tmux. Sessions this test starts
# would otherwise land on the user's real tmux server, and starting one re-binds the server-wide bar
# clicks to this checkout: a later click on ON then reinstalled the real service from it.
os.environ["TMUX_TMPDIR"] = __import__("tempfile").mkdtemp(prefix="ab-tm-")
os.environ.pop("TMUX", None)
from agentbridge import cli as ab
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


print("--- what gets bridged")
for args in ([], ["-r"], ["--resume"], ["-c"], ["fix the failing test"], ["--model", "opus"],
             ["--permission-mode", "plan"]):
    check(f"bridged: claude {' '.join(args)}", ab.wants_plain(args, True, {}) is None)
for args in (["-p", "hi"], ["--print"], ["--version"], ["-h"], ["mcp", "list"], ["update"], ["doctor"],
             ["--bg", "x"], ["--dangerously-skip-permissions"], ["--permission-mode", "bypassPermissions"],
             ["--settings", "x.json"], ["--settings=x.json"]):
    check(f"plain:   claude {' '.join(args)}", ab.wants_plain(args, True, {}))
check("plain when piped", ab.wants_plain([], False, {}))
check("plain inside tmux", ab.wants_plain([], True, {"TMUX": "/tmp/x"}))

print("--- names")
check("folder name", ab.auto_name("/x/My Project!", set()) == "my-project")
check("taken name gets -2", ab.auto_name("/x/cap", {"cap"}) == "cap-2")
check("then -3", ab.auto_name("/x/cap", {"cap", "cap-2"}) == "cap-3")
check("odd folder", ab.auto_name("/x/_.", set()) == "claude")

print("--- a session already open here that no terminal shows")
class FakeT:
    def __init__(self, sessions): self.s = sessions  # name -> (agent, folder, attached)
    def names(self): return sorted(self.s)
    def agent(self, n): return self.s[n][0]
    def folder(self, n): return self.s[n][1]
    def attached(self, n): return self.s[n][2]
real_t, real_isatty, real_input = ab.tmuxctl, sys.stdin.isatty, __builtins__.input if hasattr(__builtins__, "input") else input
import builtins
asked = []
def offer(sessions, args=(), answer="", tty=True, agent="claude", folder="/w/winit"):
    ab.tmuxctl = FakeT(sessions)
    sys.stdin.isatty = lambda: tty
    asked.clear()
    builtins.input = lambda prompt="": (asked.append(prompt), answer)[1]
    try:
        return ab.open_elsewhere(agent, folder, list(args))
    finally:
        ab.tmuxctl, sys.stdin.isatty, builtins.input = real_t, real_isatty, real_input
W = "/w/winit"
check("phone-started session here, nobody watching: offered, Enter = show it",
      offer({"winit": ("claude", W, 0)}) == "winit" and "already open in this folder as 'winit'" in asked[0], asked)
check("claude -r offers it too", offer({"winit": ("claude", W, 0)}, ["-r"]) == "winit")
check("claude --resume <id> offers it too", offer({"winit": ("claude", W, 0)}, ["--resume", "95f66925-3623-454d-b9a2-72a38294b21e"]) == "winit")
check("answer n: start a new one", offer({"winit": ("claude", W, 0)}, answer="n") is None)
check("already shown in a terminal: not offered", offer({"winit": ("claude", W, 1)}) is None and not asked)
check("other folder: not offered", offer({"x": ("claude", "/w/other", 0)}) is None and not asked)
check("other agent: not offered", offer({"winit": ("codex", W, 0)}) is None and not asked)
check("with a prompt: not offered", offer({"winit": ("claude", W, 0)}, ["fix the test"]) is None and not asked)
check("not a terminal: not offered", offer({"winit": ("claude", W, 0)}, tty=False) is None and not asked)

print("--- the bridge's own folder")
check("bridge folder never bridged", ab.inside_bridge(ROOT) and ab.inside_bridge(ROOT + "/tests"))
check("other folders fine", not ab.inside_bridge(os.path.dirname(ROOT)) and not ab.inside_bridge(ROOT + "-x"))
r = __import__("subprocess").run([ROOT + "/.venv/bin/agentbridge", "new", "zz", ROOT], capture_output=True, text=True)
check("ab new refuses the bridge folder", r.returncode and "refusing" in r.stderr, r.stderr)

print("--- real run in a pseudo-terminal")
import tempfile
T = tempfile.mkdtemp(prefix="ab-wrap-"); os.makedirs(T + "/proj dir", exist_ok=True)  # outside the bridge folder
fake = T + "/fake-claude"
with open(fake, "w") as f:
    f.write('#!/bin/bash\necho "ARGS:$*" > "%s/args"; echo "ENV:$AGENTBRIDGE_SESSION" >> "%s/args"; sleep 30\n' % (T, T))
os.chmod(fake, 0o755)
if os.path.exists(T + "/args"):
    os.remove(T + "/args")
env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "AGENTBRIDGE_SESSION")}
env.update(AB_CLAUDE_BIN=fake, AB_RUN_DIR=T + "/run")
subprocess.run(["tmux", "kill-session", "-t", "=ab-proj-dir"], capture_output=True)
cmd = [ROOT + "/.venv/bin/agentbridge", "claude", "-r", "--model", "haiku"]
import shlex  # script(1): BSD/macOS takes the command after the file, util-linux wants -c "command"
pty = ["script", "-q", "/dev/null", *cmd] if sys.platform == "darwin" else ["script", "-q", "-c", shlex.join(cmd), "/dev/null"]
p = subprocess.Popen(pty,
                     cwd=T + "/proj dir", env=env, stdin=subprocess.PIPE,
                     stdout=open(T + "/pty.out", "wb"), stderr=subprocess.STDOUT)  # what the terminal showed
for _ in range(30):
    if os.path.exists(T + "/args"):
        break
    time.sleep(0.2)
args = open(T + "/args").read() if os.path.exists(T + "/args") else ""
live = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True).stdout
check("tmux session named after the folder", "ab-proj-dir" in live.split(),
      f"sessions={live!r} terminal={open(T + '/pty.out', errors='replace').read()[-400:]!r}")
check("claude got --settings with the rendered hooks", f"--settings {T}/run/claude-hooks.json" in args, args)
check("user's args passed through unchanged", args.split("hooks.json", 1)[-1].startswith(" -r --model haiku"), args)
check("no permission mode forced", "--permission-mode" not in args, args)
check("hooks know the session name", "ENV:proj-dir" in args, args)
subprocess.run(["tmux", "kill-session", "-t", "=ab-proj-dir"], capture_output=True)
p.kill()

print("--- status bar (private tmux server)")
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-st", "sleep", "60"])
def opt(name): return subprocess.run(["tmux", "show-options", "-v", "-t", "=ab-st:", name],
                                     capture_output=True, text=True).stdout
def lit(text, label): return re.search(r"#\[([^\]]*)\] " + label + " ", text).group(1)
CLICK = "/x/ab click"
ab.tmuxctl.set_folder("st", "/Users/me/Work/My #1 Proj/"); ab.tmuxctl.set_agent("st", "claude")
ab.tmuxctl.style_all(True, CLICK); left, right = opt("status-left"), opt("status-right")
G, R, D = ab.tmuxctl.GREEN, ab.tmuxctl.RED, ab.tmuxctl.DIM
check("bar: the folder on the left, as on disk (a # kept literal), then the agent",
      "] My ##1 Proj " in left and ab.tmuxctl.NAME in left and "ab-st" not in left
      and left.index("My ##1 Proj") < left.index(" claude "), left)
check("on: ON green, OFF dimmed", lit(right, "ON") == G and lit(right, "OFF") == D, right)
check("no instruction text", "click" not in left + right, left + right)
check("shared: the switch says public, green", lit(right, " public") == G and "] private " not in right, right)
def middle(): return subprocess.run(["tmux", "display-message", "-p", "-t", "=ab-st:",
                                    "#{T:window-status-current-format}"], capture_output=True, text=True).stdout
check("the name in the middle, as the phone shows it, until the conversation has one",
      "▸ st " in middle() and "centre" in opt("status-justify"), middle())
ab.tmuxctl.set_conv_name("st", "Fix the login")
check("then the conversation's name (Claude's session name)", "▸ Fix the login " in middle(), middle())
ab.tmuxctl.style_all(False, CLICK); right = opt("status-right")
check("off: OFF red, ON dimmed", lit(right, "OFF") == R and lit(right, "ON") == D, right)
ab.tmuxctl.set_private("st", True); ab.tmuxctl.style_all(True, CLICK); right = opt("status-right")
check("private: the switch says private, red", lit(right, "private") == R and "public" not in right, right)
check("private session not shared", ab.tmuxctl.shared_names() == [] and ab.tmuxctl.names() == ["st"])
check("each switch is its own click area", all(f"range=user|{r}" in opt("status-left") + right
                                                for r in ("on", "off", "private")))
def status_click_keys():
    """The MouseDown1Status binding. Read from the whole root table: tmux 3.7 prints nothing for
    `list-keys -T root MouseDown1Status`."""
    out = subprocess.run(["tmux", "list-keys", "-T", "root"], capture_output=True, text=True).stdout
    return "\n".join(line for line in out.splitlines() if " MouseDown1Status " in line)
keys = status_click_keys()
check("click runs ab click <range> <session>, only in ab- sessions",
      "/x/ab click '#{mouse_status_range}' '#{session_name}'" in keys and "ab-*" in keys, keys)
check("other tmux sessions keep normal click", "select-window -t =" in keys, keys)
check("mouse on for clicks", opt("mouse").strip() == "on")
# The VS Code bug: a PATH containing spaces, both when the click is bound and when it runs.
SPACED = "/usr/bin:/bin:/x/Library/Application Support/Code/bin:/y/Visual Studio Code.app/bin"
real_path = os.environ["PATH"]; os.environ["PATH"] = SPACED + ":" + real_path
ab.tmuxctl.style_all(True, ab.CLICK)
os.environ["PATH"] = real_path
keys = status_click_keys()
check("click binding has no PATH / $ expansion in it", "Application Support" not in keys and "PATH=" not in keys, keys)
subprocess.run(["tmux", "set-environment", "-g", "PATH", SPACED])
was = ab.tmuxctl.is_private("st")
r = subprocess.run(["tmux", "run-shell", "-t", "=ab-st:", f"{ab.CLICK} 'private' 'ab-st' 2>&1"], capture_output=True, text=True)
check("click works with a spaced PATH (VS Code terminal)", r.returncode == 0 and ab.tmuxctl.is_private("st") != was,
      r.stdout + r.stderr)
ab.tmuxctl.set_private("st", True)
ab.cmd_click(ab.argparse.Namespace(range="private", session="ab-st"))
check("clicking private flips it back to shared", not ab.tmuxctl.is_private("st"))
check("new sessions start shared", ab.tmuxctl.shared_names() == ["st"])
subprocess.run(["tmux", "kill-server"])

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
