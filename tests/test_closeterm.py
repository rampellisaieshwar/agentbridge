#!/usr/bin/env python3
"""Closing the terminal leaves the session running, as Ctrl+B then D does (Mac/Linux, tmux).
Real terminals (ptys) attach through tmuxctl.attach on a private tmux server, never the user's.
Run: .venv/bin/python tests/test_closeterm.py"""
import os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.name != "posix" or not shutil.which("tmux"):
    print("SKIP: needs tmux on macOS/Linux"); sys.exit(0)
os.environ["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="ab-close-")  # before anything runs tmux
os.environ.pop("TMUX", None)
# A stand-in bridge: what the terminal tells it when it closes.
import http.server, json, threading
RUN = tempfile.mkdtemp(prefix="ab-close-run-")
open(os.path.join(RUN, "hook_token"), "w").write("tok")
os.environ["AB_RUN_DIR"] = RUN
TOLD = []


class Bridge(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        name = body.get("session", "")
        there = subprocess.run(["tmux", "has-session", "-t", "=ab-" + name], capture_output=True).returncode == 0
        TOLD.append({**body, "token": self.headers.get("X-AB-Hook"), "alive_then": there})
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")

    def log_message(self, *a): pass


BRIDGE = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
threading.Thread(target=BRIDGE.serve_forever, daemon=True).start()
os.environ["AB_HOOK_PORT"] = str(BRIDGE.server_port)
sys.path.insert(0, ROOT)
import pty
from agentbridge.drivers import tmux as t
R = []


def check(name, ok, detail=""):
    R.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


def alive(name):
    return t.tmux("has-session", "-t", t.session(name)).returncode == 0


def clients(name):
    out = t.tmux("list-clients", "-t", t.session(name), "-F", "#{client_pid}").stdout.split()
    return len(out)


def start(name):
    t.tmux("new-session", "-d", "-s", t.PREFIX + name, "-x", "80", "-y", "20", "sleep 300")
    t.set_agent(name, "claude"); t.set_folder(name, "/work/My Proj")


def terminal(name):
    """A terminal showing `name` through tmuxctl.attach. Returns (pid, pty fd)."""
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.execv(sys.executable, [sys.executable, "-c",
                                  f"import sys; sys.path.insert(0, {ROOT!r}); "
                                  f"from agentbridge.drivers import tmux; tmux.attach({name!r})"])
    for _ in range(50):
        if clients(name) >= 1:
            break
        time.sleep(0.1)
    return pid, fd


def wait_gone(pid, secs=10):
    end = time.time() + secs
    while time.time() < end:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done:
            return True
        time.sleep(0.05)
    return False


def stays(name, secs=1.5):
    """Still running a while after its terminal went, with no terminal showing it."""
    time.sleep(secs)
    return alive(name) and clients(name) == 0


try:
    t.tmux("new-session", "-d", "-s", "keeper", "sleep 300")  # keeps the server up between cases

    print("--- closing the terminal leaves the session running")
    start("close")
    pid, fd = terminal("close")
    check("the terminal shows the session", clients("close") == 1, clients("close"))
    os.close(fd)  # the window closes: the terminal hangs up
    check("the terminal's process ends", wait_gone(pid), pid)
    check("closing the terminal left the session running", stays("close"))
    pid, fd = terminal("close")
    check("it can be shown again", clients("close") == 1, clients("close"))
    os.close(fd); wait_gone(pid)

    told = [x for x in TOLD if x["session"] == "close"]
    check("the bridge is told, with the agent and folder",
          told and told[0]["event"] == "TerminalClosed" and told[0]["token"] == "tok"
          and told[0]["payload"] == {"agent": "claude", "folder": "/work/My Proj"} and told[0]["alive_then"], TOLD)

    print("--- Ctrl+B then D leaves it running")
    start("detach")
    pid, fd = terminal("detach")
    time.sleep(0.5)
    os.write(fd, b"\x02d")
    n_told = len(TOLD)
    check("detach returns to the shell", wait_gone(pid), pid)
    time.sleep(0.5)
    check("after a detach the session keeps running (for the phone)", alive("detach"))
    os.close(fd)
    time.sleep(0.5)
    check("closing the window after detaching does not end it", alive("detach"))
    check("a detach tells the bridge nothing", len(TOLD) == n_told, TOLD[n_told:])

    print("--- a session shown in two terminals")
    start("two")
    a_pid, a_fd = terminal("two")
    b_pid, b_fd = terminal("two")
    for _ in range(50):
        if clients("two") == 2:
            break
        time.sleep(0.1)
    check("both terminals show it", clients("two") == 2, clients("two"))
    os.close(a_fd)
    wait_gone(a_pid)
    time.sleep(0.8)
    check("closing one terminal keeps it (the other still shows it)", alive("two"))
    os.close(b_fd)
    wait_gone(b_pid)
    check("closing the last terminal keeps it too", stays("two"))

    print("--- a session no terminal shows (started from the phone)")
    start("phone")
    time.sleep(0.5)
    check("keeps running with no terminal at all", alive("phone"))
    pid, fd = terminal("phone")
    os.close(fd)
    wait_gone(pid)
    check("opened in a terminal and closed again: still running", stays("phone"))

    print("--- the session ends by itself (/exit)")
    start("exits")
    pid, fd = terminal("exits")
    t.kill("exits")
    check("the terminal returns when the session ends", wait_gone(pid), pid)
    os.close(fd)
finally:
    t.tmux("kill-server")

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
