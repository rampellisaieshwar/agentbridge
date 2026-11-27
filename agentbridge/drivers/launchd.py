"""Service driver for macOS: the bridge as a launchd user agent.

Implements the service interface (see drivers/__init__.py): install, uninstall, state, start,
stop. Keeping the Mac awake is part of the job: the bridge runs under `caffeinate -i`, which
stops idle sleep (not lid-closed sleep on battery) and is released when the bridge stops.
"""
import os
import re
import subprocess
import time

LABEL = "com.agentbridge.bridge"
PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")


def _target():
    return f"gui/{os.getuid()}/{LABEL}"


def _launchctl(*args):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True)


def state():
    """(state, pid): state is None when the service is not loaded."""
    r = _launchctl("print", _target())
    if r.returncode:
        return None, None
    found, pid = re.search(r"state = (\S+)", r.stdout), re.search(r"pid = (\d+)", r.stdout)
    return (found[1] if found else "unknown"), (pid[1] if pid else None)


def running():
    return state()[0] == "running"


def _wait_gone():
    for _ in range(50):  # bootout returns before the job is gone; bootstrap then fails with error 5
        if state()[0] is None:
            return
        time.sleep(0.2)


# Keep-awake modes. caffeinate -s only holds while on AC power, so on battery the Mac sleeps
# normally; -i holds on battery too. Neither can stop lid-closed sleep on battery.
AWAKE_FLAGS = {"always": ["/usr/bin/caffeinate", "-i"], "charger": ["/usr/bin/caffeinate", "-s"], "never": []}


def install(command, log_file, workdir, awake="charger"):
    """(Re)install and start: runs `command` (a list) at login, restarted if it dies."""
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    args = [*AWAKE_FLAGS.get(awake, AWAKE_FLAGS["charger"]), *command]
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    items = "".join(f"<string>{esc(x)}</string>" for x in args)
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array>{items}</array>
<key>WorkingDirectory</key><string>{esc(workdir)}</string>
<key>EnvironmentVariables</key><dict>
<key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
</dict>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>ThrottleInterval</key><integer>10</integer>
<key>StandardOutPath</key><string>{esc(log_file)}</string>
<key>StandardErrorPath</key><string>{esc(log_file)}</string>
</dict></plist>
"""
    _launchctl("bootout", _target())
    _wait_gone()
    with open(PLIST, "w") as f:
        f.write(plist)
    _launchctl("enable", _target())
    r = _launchctl("bootstrap", f"gui/{os.getuid()}", PLIST)
    if r.returncode:
        raise RuntimeError(f"launchctl failed: {r.stderr.strip()}")
    for _ in range(25):
        if running():
            break
        time.sleep(0.2)


def stop():
    """Stop now and stay off after a restart (disabled), releasing caffeinate."""
    _launchctl("disable", _target())
    _launchctl("bootout", _target())
    _wait_gone()


def uninstall():
    _launchctl("bootout", _target())
    _wait_gone()
    if os.path.exists(PLIST):
        os.remove(PLIST)


def installed():
    return os.path.exists(PLIST)
