#!/usr/bin/env python3
"""Linux drivers: systemd user unit + keep-awake (systemd-inhibit). Runs on any OS: systemctl and
/sys/class/power_supply are faked. On Linux with a user systemd it also runs a real unit.
Run: .venv/bin/python tests/test_linux.py"""
import os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import drivers
from agentbridge.drivers import linuxpower, systemd
R = []


def check(name, ok, detail=""):
    R.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


missing = [f for f in drivers.SERVICE_API if not callable(getattr(systemd, f, None))]
check("systemd driver has the whole service contract", not missing, missing)
if sys.platform.startswith("linux"):
    check("Linux picks the systemd driver", drivers.service is systemd, drivers.service)

# ---- unit file --------------------------------------------------------------------------
text = systemd.unit_text(["/home/u/.local/bin/agentbridge", "bridge"], "/home/u/.agentbridge/logs/bridge.log",
                         "/home/u/.agentbridge")
check("ExecStart runs the bridge with the keep-awake mode (default charger)",
      'ExecStart="/home/u/.local/bin/agentbridge" "bridge" "--keep-awake" "charger"' in text, text)
for mode, want in (("always", "always"), ("never", "never"), ("bogus", "charger")):
    t = systemd.unit_text(["/x/agentbridge", "bridge"], "/l/b.log", "/w", mode)
    check(f"keep-awake '{mode}' -> {want}", f'"--keep-awake" "{want}"' in t, t)
check("restarted if it dies, no start limit", "Restart=always" in text and "StartLimitIntervalSec=0" in text)
check("starts at login (default.target)", "WantedBy=default.target" in text)
check("agb off stops only the bridge, not tmux sessions (KillMode=process)", "KillMode=process" in text)
check("log appended", "StandardOutput=append:/home/u/.agentbridge/logs/bridge.log" in text)
check("PATH has pipx's ~/.local/bin", os.path.expanduser("~/.local/bin") in text)
odd = systemd.unit_text(['/a b/100%/$x"y\\z', "bridge"], "/l 50%/b.log", "/w%d")
check("specials escaped: spaces, %, $, quotes, backslash",
      'ExecStart="/a b/100%%/$$x\\"y\\\\z"' in odd and "append:/l 50%%/b.log" in odd
      and "WorkingDirectory=/w%%d" in odd, odd)

# ---- install / stop / state with systemctl faked ---------------------------------------
calls, show = [], {"out": "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=42\n", "rc": 0}


def fake(*args):
    calls.append(args)
    out = show["out"] if args[0] == "show" else ""
    return type("R", (), {"returncode": show["rc"] if args[0] == "show" else 0, "stdout": out, "stderr": ""})()


systemd._systemctl = fake
tmp = tempfile.mkdtemp()
systemd.UNIT_DIR = os.path.join(tmp, "systemd", "user")
systemd.UNIT = os.path.join(systemd.UNIT_DIR, "agentbridge.service")
systemd.install(["/x/agentbridge", "bridge"], os.path.join(tmp, "logs", "bridge.log"), tmp, "always")
verbs = [c[0] for c in calls]
check("install writes the unit and makes the log folder",
      os.path.exists(systemd.UNIT) and os.path.isdir(os.path.join(tmp, "logs")))
check("install: daemon-reload, enable, then restart (a running bridge picks up changes)",
      verbs[:3] == ["daemon-reload", "enable", "restart"], verbs)
check("state running + pid", systemd.state() == ("running", "42") and systemd.running() and systemd.installed())
show["out"] = "LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
check("inactive -> None (off)", systemd.state() == (None, None))
show["out"] = "LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
check("no unit -> None", systemd.state() == (None, None))
show["out"] = "LoadState=loaded\nActiveState=activating\nSubState=auto-restart\nMainPID=0\n"
check("crashed, about to restart -> 'restarting'", systemd.state() == ("restarting", None))
show["out"] = "LoadState=loaded\nActiveState=failed\nSubState=failed\nMainPID=0\n"
check("failed is shown (so agb off can still clean up)", systemd.state() == ("failed", None))
show["rc"] = 1
check("systemctl error -> None", systemd.state() == (None, None))
calls.clear(); systemd.stop()
check("stop disables (stays off after restart), then stops", [c[0] for c in calls] == ["disable", "stop"], calls)
calls.clear(); systemd.uninstall()
check("uninstall removes the unit and reloads", not os.path.exists(systemd.UNIT)
      and [c[0] for c in calls] == ["disable", "stop", "daemon-reload"], calls)


def failing(*args):
    return type("R", (), {"returncode": 1, "stdout": "", "stderr": "Failed to connect to bus"})()


systemd._systemctl = failing
try:
    systemd.install(["/x/agentbridge", "bridge"], os.path.join(tmp, "l.log"), tmp)
    check("no user systemd (WSL/container): clear error", False, "no error")
except RuntimeError as exc:
    check("no user systemd (WSL/container): clear error", "agentbridge bridge" in str(exc), exc)

# ---- keep-awake -------------------------------------------------------------------------
def sysfs(devices):
    root = tempfile.mkdtemp()
    for name, kind, online in devices:
        os.makedirs(os.path.join(root, name))
        open(os.path.join(root, name, "type"), "w").write(kind + "\n")
        if online is not None:
            open(os.path.join(root, name, "online"), "w").write(online + "\n")
    return root


laptop_ac = sysfs([("AC", "Mains", "1"), ("BAT0", "Battery", None)])
laptop_bat = sysfs([("AC", "Mains", "0"), ("BAT0", "Battery", None)])
usbc = sysfs([("ucsi-source-psy-1", "USB", "1"), ("ADP1", "Mains", "0"), ("BAT1", "Battery", None)])
desktop = sysfs([])
check("laptop on charger -> mains", linuxpower.on_mains(laptop_ac))
check("laptop on battery -> not mains", not linuxpower.on_mains(laptop_bat))
check("USB-C charger counts", linuxpower.on_mains(usbc))
check("desktop (no battery) -> mains", linuxpower.on_mains(desktop))
check("charger mode: held on AC, released on battery",
      linuxpower.wanted("charger", laptop_ac) and not linuxpower.wanted("charger", laptop_bat))
check("always: held on battery too; never: never",
      linuxpower.wanted("always", laptop_bat) and not linuxpower.wanted("never", laptop_ac))
cmd = linuxpower.inhibit_command(1234)
check("inhibit blocks sleep+idle and dies with the bridge (tail --pid)",
      cmd[0] == "systemd-inhibit" and "--what=sleep:idle" in cmd and "--mode=block" in cmd
      and cmd[-4:] == ["tail", "--pid=1234", "-f", "/dev/null"], cmd)
check("never / no mode: no thread", linuxpower.keep_awake("never") is None)

# KeepAwake.update with a fake command: starts the holder when wanted, stops it when not
power = {"ac": True}
real_wanted, real_cmd = linuxpower.wanted, linuxpower.inhibit_command
linuxpower.wanted = lambda mode, root=None: mode == "always" or (mode == "charger" and power["ac"])
linuxpower.inhibit_command = lambda pid, what="sleep:idle": [sys.executable, "-c", "import time; time.sleep(60)"]
k = linuxpower.KeepAwake("charger")
k.update()
first = k.proc
check("on AC: holder started", first is not None and first.poll() is None)
k.update()
check("still on AC: same holder (not restarted)", k.proc is first)
power["ac"] = False; k.update(); time.sleep(0.3)
check("unplugged: holder stopped", k.proc is None and first.poll() is not None)
power["ac"] = True; k.update()
check("plugged in again: held again", k.proc is not None and k.proc.poll() is None)
k.release()
linuxpower.wanted, linuxpower.inhibit_command = real_wanted, real_cmd

# ---- names in messages ------------------------------------------------------------------
from agentbridge import config
if sys.platform.startswith("linux"):
    check("Linux messages say 'computer', token store is a file",
          config.MACHINE == "computer" and config.TOKEN_STORE == "config file", (config.MACHINE, config.TOKEN_STORE))
    mode = os.stat(config.CONFIG_FILE).st_mode & 0o777 if os.path.exists(config.CONFIG_FILE) else None
    config.write_config({"TELEGRAM_BOT_TOKEN": "123:test"})
    check("token file readable only by the user (0600)", os.stat(config.CONFIG_FILE).st_mode & 0o777 == 0o600,
          oct(os.stat(config.CONFIG_FILE).st_mode))

# ---- real systemd (Linux with a user manager only) ------------------------------------
if (sys.platform.startswith("linux") and shutil.which("systemctl") and os.environ.get("AB_REAL_SYSTEMD")
        and subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True).returncode in (0, 1)):
    import importlib
    importlib.reload(systemd)
    systemd.UNIT_NAME = "agentbridge-test.service"
    systemd.UNIT = os.path.join(systemd.UNIT_DIR, systemd.UNIT_NAME)
    log = os.path.join(tmp, "real", "bridge.log")
    script = os.path.join(tmp, "fake-bridge.py")
    open(script, "w").write("import sys, time\nprint('fake bridge', sys.argv[1:], flush=True)\ntime.sleep(600)\n")
    try:
        systemd.install([sys.executable, script], log, tmp, "never")
        check("real: unit runs", systemd.running(), systemd.state())
        time.sleep(0.5)
        check("real: args + log", "--keep-awake', 'never'" in open(log).read(), open(log).read())
        systemd.stop()
        check("real: stop -> off and disabled", systemd.state()[0] is None and subprocess.run(
            ["systemctl", "--user", "is-enabled", systemd.UNIT_NAME], capture_output=True).returncode != 0)
    finally:
        systemd.uninstall()
    check("real: uninstall removes it", not systemd.installed())
else:
    print("(real systemd unit test skipped: set AB_REAL_SYSTEMD=1 on Linux to run it)")

# ---- polkit refuses the sleep lock to a background service: fall back to idle ---------
fakebin = tempfile.mkdtemp(prefix="ab-inhibit-")
with open(os.path.join(fakebin, "systemd-inhibit"), "w") as f:  # refuses sleep, holds idle
    f.write('#!/bin/sh\ncase "$1" in --what=sleep:idle) echo "Failed to inhibit: Access denied" >&2; exit 1;; '
            'esac\nexec sleep 30\n')
os.chmod(os.path.join(fakebin, "systemd-inhibit"), 0o755)
old_path = os.environ["PATH"]; os.environ["PATH"] = fakebin + os.pathsep + old_path
try:
    k = linuxpower.KeepAwake("always"); k.update()
    check("sleep lock refused -> idle lock held", k.what == "idle" and k.proc and k.proc.poll() is None, k.what)
    check("status file says idle", linuxpower.held() == "idle", linuxpower.held())
    k.release()
    check("released: status file empty", linuxpower.held() == "", linuxpower.held())
    with open(os.path.join(fakebin, "systemd-inhibit"), "w") as f:  # everything allowed
        f.write("#!/bin/sh\nexec sleep 30\n")
    k = linuxpower.KeepAwake("always"); k.update()
    check("sleep allowed -> full sleep:idle lock", k.what == "sleep:idle" and linuxpower.held() == "sleep:idle", k.what)
    k.release()
    with open(os.path.join(fakebin, "systemd-inhibit"), "w") as f:  # nothing allowed
        f.write("#!/bin/sh\necho denied >&2; exit 1\n")
    k = linuxpower.KeepAwake("always"); k.update()
    check("nothing allowed -> nothing held, recorded", k.proc is None and linuxpower.held() == "", k.what)
finally:
    os.environ["PATH"] = old_path
rule = linuxpower.POLKIT_RULE.format(user="alice")
check("polkit rule: only inhibit-block-sleep, only this user",
      'action.id == "org.freedesktop.login1.inhibit-block-sleep"' in rule and 'subject.user == "alice"' in rule
      and rule.count("polkit.Result.YES") == 1, rule)

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
