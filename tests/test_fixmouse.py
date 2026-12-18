#!/usr/bin/env python3
"""agb fix-mouse: a real tmux client on a pty (private tmux server) receives the mouse reset.
Run: .venv/bin/python tests/test_fixmouse.py"""
import os, pty, select, shutil, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T = tempfile.mkdtemp(prefix="ab-fm-", dir="/tmp" if os.path.isdir("/tmp") else None)
os.environ["AGENTBRIDGE_HOME"] = T + "/ab"
os.environ["TMUX_TMPDIR"] = T  # private tmux server, set before any tmux call
os.environ.pop("TMUX", None)
sys.path.insert(0, ROOT)
from agentbridge.drivers import tmux as D

results = []
def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail!r}"), flush=True)

def tmux(*a):
    return subprocess.run(["tmux", *a], capture_output=True, text=True)

def attach(name):
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.execvp("tmux", ["tmux", "attach", "-t", "=" + name])
    return pid, fd

def read(fd, secs):
    out, end = b"", time.time() + secs
    while time.time() < end:
        if select.select([fd], [], [], 0.1)[0]:
            try:
                got = os.read(fd, 65536)
            except OSError:
                break
            if not got:
                break
            out += got
    return out.decode("utf-8", "replace")

def during_reset(fd):
    import threading
    got = []
    t = threading.Thread(target=lambda: got.append(read(fd, 2.5))); t.start()
    time.sleep(0.3)
    done = D.reset_mouse()
    t.join()
    return done, got[0]

OFF = "\x1b[?9l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l"
DRAG = "\x1b[?1006h\x1b[?1000h\x1b[?1002h"
pids = []
try:
    check("no tmux running: nothing to do", D.reset_mouse() == [])
    tmux("-f", "/dev/null", "new-session", "-d", "-s", "ab-all", "printf '\\033[?1003h\\033[?1006h'; sleep 120")
    tmux("set", "-g", "mouse", "on")
    check("no terminal attached: nothing to do", D.reset_mouse() == [])
    pid, fd = attach("ab-all"); pids.append(pid)
    read(fd, 2)
    done, out = during_reset(fd)
    check("agent that tracks all movement: its terminal is reset", done == ["all"], done)
    check("switched off first, then on with all movement",
          OFF in out and DRAG + "\x1b[?1003h" in out and out.index(OFF) < out.index(DRAG + "\x1b[?1003h"), out[-300:])
    os.kill(pid, 9); os.waitpid(pid, 0); os.close(fd); pids.remove(pid)
    time.sleep(0.5)
    tmux("new-session", "-d", "-s", "ab-plain", "sleep 120")
    pid, fd = attach("ab-plain"); pids.append(pid)
    read(fd, 2)
    done, out = during_reset(fd)
    check("agent without the mouse: drag reporting only", done == ["plain"] and DRAG in out and "\x1b[?1003h" not in out, (done, out[-300:]))
    os.kill(pid, 9); os.waitpid(pid, 0); os.close(fd); pids.remove(pid)
    time.sleep(0.5)
    tmux("new-session", "-d", "-s", "mine", "sleep 120")
    pid, fd = attach("mine"); pids.append(pid)
    read(fd, 2)
    done, out = during_reset(fd)
    check("a tmux session that is not AgentBridge's is left alone", done == [] and OFF not in out, (done, out[-300:]))
finally:
    for p in pids:
        os.kill(p, 9)
    tmux("kill-server")
    shutil.rmtree(T, ignore_errors=True)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
