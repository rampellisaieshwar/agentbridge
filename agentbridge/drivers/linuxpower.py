"""Keep a Linux computer awake while the bridge runs (the Mac uses caffeinate, Windows winpower).

A `systemd-inhibit --what=sleep:idle` lock is held by a helper process while the mode asks for it:
always, or charger = only while on mains power (checked every minute). The helper's command is
`tail --pid=<bridge> -f /dev/null`, so the lock is released even if the bridge is killed.
Like the Mac, this cannot stop lid-closed sleep (logind ignores inhibitors for the lid by default).

polkit only lets a logged-in desktop session block "sleep"; a background service may block only
"idle" (automatic suspend after inactivity, the usual way a plugged-in machine goes to sleep). So
sleep:idle is tried first and, if refused, idle alone. What is held goes to run/keep_awake for
`agb status`; POLKIT_RULE (installed by the user with sudo) allows the full lock.
"""
import glob
import os
import shutil
import signal
import subprocess
import sys
import threading

CHECK_EVERY = 60
WHATS = ("sleep:idle", "idle")  # strongest first
POLKIT_FILE = "/etc/polkit-1/rules.d/50-agentbridge.rules"
POLKIT_RULE = """polkit.addRule(function(action, subject) {{
    if (action.id == "org.freedesktop.login1.inhibit-block-sleep" && subject.user == "{user}")
        return polkit.Result.YES;
}});
"""


def state_file():
    from agentbridge import config
    return os.path.join(config.RUN_DIR, "keep_awake")


def held():
    """What the running bridge holds: 'sleep:idle', 'idle', '' (nothing), or None (unknown)."""
    try:
        with open(state_file()) as f:
            return f.read().strip()
    except OSError:
        return None


def _record(what):
    try:
        os.makedirs(os.path.dirname(state_file()), exist_ok=True)
        with open(state_file(), "w") as f:
            f.write(what + "\n")
    except OSError:
        pass


def on_mains(root="/sys/class/power_supply"):
    """True on mains power, or when there is no battery at all (a desktop)."""
    mains, battery = [], False
    for dev in glob.glob(os.path.join(root, "*")):
        try:
            with open(os.path.join(dev, "type")) as f:
                kind = f.read().strip()
        except OSError:
            continue
        if kind == "Battery":
            battery = True
        elif kind in ("Mains", "USB", "USB_C", "USB_PD"):
            try:
                with open(os.path.join(dev, "online")) as f:
                    mains.append(f.read().strip() == "1")
            except OSError:
                pass
    return any(mains) or not battery


def wanted(mode, root="/sys/class/power_supply"):
    return mode == "always" or (mode == "charger" and on_mains(root))


def inhibit_command(pid, what="sleep:idle"):
    return ["systemd-inhibit", f"--what={what}", "--who=AgentBridge", "--mode=block",
            "--why=Keeping this computer reachable from your phone",
            "tail", f"--pid={pid}", "-f", "/dev/null"]


class KeepAwake:
    START_WAIT = 1.0  # systemd-inhibit refused by polkit exits at once

    def __init__(self, mode):
        self.mode, self.proc, self.what = mode, None, ""

    def _start(self, what):
        try:
            proc = subprocess.Popen(inhibit_command(os.getpid(), what), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                    start_new_session=True)
        except OSError as exc:
            print(f"keep-awake: could not start systemd-inhibit ({exc})", file=sys.stderr, flush=True)
            return None, str(exc)
        try:
            proc.wait(self.START_WAIT)
        except subprocess.TimeoutExpired:
            return proc, ""  # still holding the lock
        return None, (proc.stderr.read() or "").strip()

    def update(self):
        want = wanted(self.mode)
        if want and (self.proc is None or self.proc.poll() is not None):
            self.proc, self.what = None, ""
            for what in WHATS:
                proc, err = self._start(what)
                if proc:
                    self.proc, self.what = proc, what
                    if what != WHATS[0]:
                        print("keep-awake: blocking automatic (idle) suspend only; polkit does not let a "
                              "background service block sleep. To allow it: agb awake --polkit",
                              file=sys.stderr, flush=True)
                    break
                print(f"keep-awake: systemd-inhibit --what={what} refused: {err}", file=sys.stderr, flush=True)
            _record(self.what)
        elif not want and self.proc is not None:
            self.release()

    def release(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                pass
        self.proc, self.what = None, ""
        _record("")

    def run(self):
        while True:
            self.update()
            threading.Event().wait(CHECK_EVERY)


def keep_awake(mode):
    try:  # unknown until the first update (status then says nothing rather than "not held")
        os.remove(state_file())
    except OSError:
        pass
    if mode not in ("always", "charger"):
        return None
    if not shutil.which("systemd-inhibit") or not shutil.which("tail"):
        print("keep-awake: systemd-inhibit not found, the computer may sleep normally", file=sys.stderr, flush=True)
        return None
    keeper = KeepAwake(mode)
    threading.Thread(target=keeper.run, daemon=True).start()
    return keeper
