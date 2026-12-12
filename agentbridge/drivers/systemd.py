"""Service driver for Linux: the bridge as a systemd user service.

Implements the service interface (see drivers/__init__.py): install, uninstall, state, running,
stop, installed. The unit starts at login (default.target of the user manager) and is restarted
if it dies. Keep-awake is done inside the bridge (drivers/linuxpower.py, systemd-inhibit), so the
unit only passes the mode on: `agentbridge bridge --keep-awake charger|always|never`.

KillMode=process: `agb off` stops only the bridge. tmux servers it started for phone sessions
live in the same cgroup and would otherwise be killed with it; sessions must keep running.
"""
import os
import subprocess
import time

UNIT_NAME = "agentbridge.service"
UNIT_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "systemd", "user")
UNIT = os.path.join(UNIT_DIR, UNIT_NAME)

PATH = ":".join([os.path.expanduser("~/.local/bin"), "/home/linuxbrew/.linuxbrew/bin",
                 os.path.expanduser("~/.linuxbrew/bin"), "/usr/local/sbin", "/usr/local/bin",
                 "/usr/sbin", "/usr/bin", "/sbin", "/bin", "/snap/bin"])

NO_SYSTEMD = ("systemd user services are not available here (systemctl --user failed{}). "
              "Run the bridge in a terminal instead: agentbridge bridge")


def _systemctl(*args):
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        raise RuntimeError(NO_SYSTEMD.format(": no systemctl")) from None


def _quote(arg):
    """One ExecStart word: quoted, with systemd's specifiers (%) and variables ($) escaped."""
    arg = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{arg}"'


def _path_value(path):
    """A path in a key=value line (WorkingDirectory, StandardOutput): only % needs escaping."""
    return path.replace("%", "%%")


def state():
    """(state, pid): state is None when the service is not running and not about to be."""
    try:
        r = _systemctl("show", UNIT_NAME, "--property=LoadState,ActiveState,SubState,MainPID")
    except (RuntimeError, subprocess.TimeoutExpired):
        return None, None
    if r.returncode:
        return None, None
    props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    active, sub = props.get("ActiveState", ""), props.get("SubState", "")
    pid = props.get("MainPID", "0")
    pid = pid if pid not in ("", "0") else None
    if props.get("LoadState") == "not-found" or active == "inactive":
        return None, None
    if active == "active":
        return ("running" if sub == "running" else sub or "active"), pid
    if active == "activating" and sub == "auto-restart":
        return "restarting", pid  # died, systemd starts it again in a few seconds
    return active or "unknown", pid


def running():
    return state()[0] == "running"


def unit_text(command, log_file, workdir, awake="charger"):
    args = [*command, "--keep-awake", awake if awake in ("charger", "always", "never") else "charger"]
    log = _path_value(log_file)
    return f"""[Unit]
Description=AgentBridge: reach your coding agent sessions from Telegram
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart={" ".join(_quote(a) for a in args)}
WorkingDirectory={_path_value(workdir)}
Environment="PATH={PATH}"
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=10
KillMode=process
StandardOutput=append:{log}
StandardError=append:{log}

[Install]
WantedBy=default.target
"""


def install(command, log_file, workdir, awake="charger"):
    """(Re)install and (re)start: runs `command` (a list) at login, restarted if it dies."""
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    os.makedirs(UNIT_DIR, exist_ok=True)
    with open(UNIT, "w") as f:
        f.write(unit_text(command, log_file, workdir, awake))
    _systemctl("daemon-reload")
    r = _systemctl("enable", UNIT_NAME)
    if r.returncode:
        raise RuntimeError(NO_SYSTEMD.format(": " + (r.stderr.strip() or f"exit {r.returncode}")))
    # restart, not start: a running bridge must pick up the new unit (keep-awake mode, token).
    r = _systemctl("restart", UNIT_NAME)
    if r.returncode:
        raise RuntimeError(f"systemctl --user restart failed: {r.stderr.strip()}")
    for _ in range(25):
        if running():
            break
        time.sleep(0.2)


def stop():
    """Stop now and stay off after a restart (disabled); the bridge releases keep-awake as it exits."""
    _systemctl("disable", UNIT_NAME)
    _systemctl("stop", UNIT_NAME)


def uninstall():
    _systemctl("disable", UNIT_NAME)
    _systemctl("stop", UNIT_NAME)
    if os.path.exists(UNIT):
        os.remove(UNIT)
    _systemctl("daemon-reload")


def installed():
    return os.path.exists(UNIT)
