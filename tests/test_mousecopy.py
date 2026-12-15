#!/usr/bin/env python3
"""Drag-to-copy in bridged sessions. Mouse mode (needed for the bar) used to hand every drag to
Claude Code whenever it asked for the mouse, so copying worked only sometimes. Sends real mouse
events to a tmux client on a private tmux server (never the user's sessions or clipboard).
Run: .venv/bin/python tests/test_mousecopy.py"""
import os, shutil, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbridge.drivers import tmux as t
R = []


def check(name, ok, detail=""):
    R.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


if os.name != "posix" or not shutil.which("tmux"):
    print("SKIP: needs tmux on macOS/Linux"); sys.exit(0)
import pty

SOCK = f"abmousetest{os.getpid()}"
OUT = os.path.join(tempfile.mkdtemp(prefix="ab-clip-"), "clip.txt")
real = t.tmux
t.tmux = lambda *a: real("-L", SOCK, *a)
t.clipboard_command = lambda: f"cat > '{OUT}'"


def drag(name, agent_wants_mouse):
    """Start `name` showing a line of text, drag over its first 10 columns, return what was copied."""
    if os.path.exists(OUT):
        os.remove(OUT)
    ask = r"printf '\033[?1000h\033[?1002h\033[?1006h'; " if agent_wants_mouse else ""
    real("-L", SOCK, "new-session", "-d", "-s", name, "-x", "80", "-y", "10",
         "sh", "-c", f"printf 'HELLO WORLD COPY ME\\n'; {ask}sleep 60")
    real("-L", SOCK, "set-option", "-t", name, "mouse", "on")
    t.bind_copy()
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.environ.pop("TMUX", None)
        os.execvp(t.TMUX_BIN, [t.TMUX_BIN, "-L", SOCK, "attach", "-t", name])
    try:
        time.sleep(1.0)
        flag = real("-L", SOCK, "display", "-p", "-t", name, "#{mouse_any_flag}").stdout.strip()
        for seq in ("\033[<0;1;1M", "\033[<32;5;1M", "\033[<32;11;1M", "\033[<0;11;1m"):  # SGR press, drag, release
            os.write(fd, seq.encode())
            time.sleep(0.2)
        for _ in range(20):
            if os.path.exists(OUT):
                break
            time.sleep(0.1)
        time.sleep(0.2)
        got = open(OUT).read() if os.path.exists(OUT) else None
    finally:
        real("-L", SOCK, "kill-session", "-t", name)
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    return flag, got


try:
    real("-L", SOCK, "new-session", "-d", "-s", "keeper", "sleep", "120")  # keeps the server up between cases
    flag, got = drag(t.PREFIX + "wants", True)
    check("agent asks for the mouse (like Claude Code)", flag == "1", flag)
    check("bridged session: drag copies even though the agent has the mouse", got == "HELLO WORL", got)
    flag, got = drag(t.PREFIX + "plain", False)
    check("bridged session: drag copies when the agent does not ask for the mouse", got == "HELLO WORL", got)
    flag, got = drag("other", True)
    check("non-AgentBridge tmux session keeps tmux's behaviour (drag goes to the app)", got is None, got)
finally:
    real("-L", SOCK, "kill-server")

check("bind_copy is part of the bar setup", "bind_copy()" in open(t.__file__).read())

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
