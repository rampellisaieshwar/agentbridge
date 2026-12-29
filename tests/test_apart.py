#!/usr/bin/env python3
"""macOS: the tmux server is started outside the app whose terminal ran agb, so quitting that app
(also from the Dock, which kills everything of it) does not end the sessions.
A private tmux server and /bin programs only. Run: .venv/bin/python tests/test_apart.py"""
import ctypes, os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys.platform != "darwin" or not shutil.which("tmux"):
    print("SKIP: macOS with tmux only"); sys.exit(0)
if subprocess.run(["launchctl", "print", f"gui/{os.getuid()}"], capture_output=True).returncode:
    print("SKIP: needs a GUI login"); sys.exit(0)
os.environ["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="ab-apart-")  # before anything runs tmux
for key in ("TMUX", "AB_SERVER_APART"):
    os.environ.pop(key, None)
os.environ["AGENTBRIDGE_HOME"] = tempfile.mkdtemp(prefix="ab-apart-home-")  # AgentBridge.app goes here
os.environ["AB_APART_TEST"] = "kept <&> \u00e9"
sys.path.insert(0, ROOT)
from agentbridge.drivers import tmux as t
R = []
PROC = ctypes.CDLL("/usr/lib/libproc.dylib")


def check(name, ok, detail=""):
    R.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


def coalition(pid):
    """What macOS quits together: PROC_PIDCOALITIONINFO, the resource coalition."""
    out = (ctypes.c_uint64 * 8)()
    return out[0] if PROC.proc_pidinfo(int(pid), 20, ctypes.c_uint64(0), out, 40) > 0 else None


def server():
    return int(t.tmux("display-message", "-p", "#{pid}").stdout)


def jobs():
    return [x for x in subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout.splitlines()
            if f"{t.APART_LABEL}.{os.getpid()}" in x]


def gone():
    for _ in range(50):
        if not jobs():
            return True
        time.sleep(0.1)
    return False


def shown(name, text):
    for _ in range(40):
        if text in t.capture(name):
            return True
        time.sleep(0.1)
    return False


try:
    here = coalition(os.getpid())
    check("this process's coalition is known", here)
    say = 'echo "$AB_APART_TEST|$OWN|$PWD|$(ulimit -n)|"; exec sleep 300'
    error = t.new_session("one", "/usr/bin", {"OWN": "mine"}, ["/bin/sh", "-c", say])
    check("the first session starts", error is None and t.alive("one"), error)
    first = server()
    check("its server is outside this app", coalition(first) not in (None, here), (coalition(first), here))
    limit = subprocess.run(["/bin/sh", "-c", "ulimit -n"], capture_output=True, text=True).stdout.strip()
    check("with this environment, the session's own, its folder and the open-file limit",
          shown("one", f"{os.environ['AB_APART_TEST']}|mine|/usr/bin|{limit}|"), t.capture("one"))
    app = os.path.join(os.path.realpath(os.environ["AGENTBRIDGE_HOME"]), "AgentBridge.app")
    check("AgentBridge.app owns the sessions, so macOS can ask about the local network",
          (t.owner() or "").startswith(app + "/"), t.owner())
    check("it stays with the server", len(jobs()) == 1, jobs())
    error = t.new_session("two", "/usr/bin", {}, ["/bin/sleep", "300"])
    check("the next session uses the same server", error is None and server() == first, error)
    pane = t.tmux("display-message", "-p", "-t", t.pane("two"), "#{pane_pid}").stdout.strip()
    check("and is outside this app too", coalition(pane) not in (None, here), coalition(pane))
    t.tmux("kill-server")
    check("and leaves with it: no launchd job is left behind", gone(), jobs())
    program = t._helper()
    with open(program, "ab") as f:
        f.write(b"x")
    check("a damaged AgentBridge.app is replaced", t._helper() == program and
          subprocess.run(["codesign", "--verify", "--strict", app], capture_output=True).returncode == 0)
    helper, t._helper = t._helper, lambda: None
    error = t.new_session("bare", "/usr/bin", {}, ["/bin/sleep", "300"])
    check("without AgentBridge.app: still apart, no job left", error is None and coalition(server()) not in (None, here)
          and gone(), (error, jobs()))
    t._helper = helper
    t.tmux("kill-server"); time.sleep(0.5)
    os.environ["AB_SERVER_APART"] = "0"
    error = t.new_session("old", "/usr/bin", {}, ["/bin/sleep", "300"])
    check("AB_SERVER_APART=0: started here, as before", error is None and coalition(server()) == here, error)
finally:
    t.tmux("kill-server")

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
