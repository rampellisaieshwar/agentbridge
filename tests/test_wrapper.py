#!/usr/bin/env python3
"""`ab claude` wrapper: what gets bridged, naming, and a real run in a pseudo-terminal
with a fake claude. Run: .venv/bin/python tests/test_wrapper.py"""
import importlib.machinery, importlib.util, os, re, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", __import__("tempfile").mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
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
p = subprocess.Popen(["script", "-q", "/dev/null", ROOT + "/.venv/bin/agentbridge", "claude", "-r", "--model", "haiku"],
                     cwd=T + "/proj dir", env=env, stdin=subprocess.PIPE,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
for _ in range(30):
    if os.path.exists(T + "/args"):
        break
    time.sleep(0.2)
args = open(T + "/args").read() if os.path.exists(T + "/args") else ""
live = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True).stdout
check("tmux session named after the folder", "ab-proj-dir" in live.split(), live)
check("claude got --settings with the rendered hooks", f"--settings {T}/run/claude-hooks.json" in args, args)
check("user's args passed through unchanged", args.split("hooks.json", 1)[-1].startswith(" -r --model haiku"), args)
check("no permission mode forced", "--permission-mode" not in args, args)
check("hooks know the session name", "ENV:proj-dir" in args, args)
subprocess.run(["tmux", "kill-session", "-t", "=ab-proj-dir"], capture_output=True)
p.kill()

print("--- status bar (private tmux server)")
os.environ["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="ab-tm-")
subprocess.run(["tmux", "new-session", "-d", "-s", "ab-st", "sleep", "60"])
def opt(name): return subprocess.run(["tmux", "show-options", "-v", "-t", "=ab-st:", name],
                                     capture_output=True, text=True).stdout
def lit(text, label): return re.search(r"#\[([^\]]*)\] " + label + " ", text).group(1)
CLICK = "/x/ab click"
ab.tmuxctl.style_all(True, CLICK); left, right = opt("status-left"), opt("status-right")
G, R, D, P = ab.tmuxctl.GREEN, ab.tmuxctl.RED, ab.tmuxctl.DIM, ab.tmuxctl.PRIVATE
check("bar: session name block, then the agent", "ab-st" in left and ab.tmuxctl.NAME in left and "claude" in left, left)
check("on: ON green, OFF dimmed", lit(right, "ON") == G and lit(right, "OFF") == D, right)
check("no instruction text", "click" not in left + right, left + right)
check("shared: private is red", lit(right, "private") == R, right)
ab.tmuxctl.style_all(False, CLICK); right = opt("status-right")
check("off: OFF red, ON dimmed", lit(right, "OFF") == R and lit(right, "ON") == D, right)
ab.tmuxctl.set_private("st", True); ab.tmuxctl.style_all(True, CLICK); right = opt("status-right")
check("private: private is green", lit(right, "private") == P, right)
check("private session not shared", ab.tmuxctl.shared_names() == [] and ab.tmuxctl.names() == ["st"])
check("each switch is its own click area", all(f"range=user|{r}" in opt("status-left") + right
                                                for r in ("on", "off", "private")))
keys = subprocess.run(["tmux", "list-keys", "-T", "root", "MouseDown1Status"], capture_output=True, text=True).stdout
check("click runs ab click <range> <session>, only in ab- sessions",
      "/x/ab click '#{mouse_status_range}' '#{session_name}'" in keys and "ab-*" in keys, keys)
check("other tmux sessions keep normal click", "select-window -t =" in keys, keys)
check("mouse on for clicks", opt("mouse").strip() == "on")
# The VS Code bug: a PATH containing spaces, both when the click is bound and when it runs.
SPACED = "/usr/bin:/bin:/x/Library/Application Support/Code/bin:/y/Visual Studio Code.app/bin"
real_path = os.environ["PATH"]; os.environ["PATH"] = SPACED + ":" + real_path
ab.tmuxctl.style_all(True, ab.CLICK)
os.environ["PATH"] = real_path
keys = subprocess.run(["tmux", "list-keys", "-T", "root", "MouseDown1Status"], capture_output=True, text=True).stdout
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
