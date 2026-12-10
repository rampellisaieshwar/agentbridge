"""Windows Task Scheduler service driver."""
from contextlib import contextmanager
import csv
import io
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

from .. import config

TASK = "AgentBridge"


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # the bridge has no console: don't flash one


def _schtasks(*args):
    return subprocess.run(["schtasks.exe", *args], capture_output=True, text=True, creationflags=NO_WINDOW)


def _lock_pid(file, wait):
    # Lock a byte past the PID so status can read the contents on Windows.
    if os.name == "nt":
        import msvcrt
        file.flush()
        os.lseek(file.fileno(), 32, os.SEEK_SET)  # the OS position; msvcrt locks from there, not Python's buffer
        msvcrt.locking(file.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))


@contextmanager
def publish_pid():
    os.makedirs(config.RUN_DIR, exist_ok=True)
    with open(os.path.join(config.RUN_DIR, "bridge.pid"), "a+b") as file:
        if os.name != "nt":  # Windows: no lock (its locks also block readers); status checks the pid is alive
            _lock_pid(file, wait=True)
        file.seek(0)
        file.truncate(0)
        file.write(str(os.getpid()).encode("ascii"))
        file.flush()
        try:
            yield  # process exit releases the lock, including a forced task stop
        finally:
            file.seek(0)
            file.truncate(0)
            file.flush()


def _pid_alive(pid):
    """Windows: is this process still running? (OpenProcess + GetExitCodeProcess)"""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _bridge_pid():
    path = os.path.join(config.RUN_DIR, "bridge.pid")
    try:
        if os.name == "nt":
            with open(path, "rb") as file:
                pid = int(file.read(31).strip(b"\0 \r\n") or 0)  # stop before the locked byte 32 (Windows locks block reads)
            return pid if pid and _pid_alive(pid) else None
        with open(path, "r+b") as file:
            try:
                _lock_pid(file, wait=False)
            except OSError:  # held by the running bridge
                file.seek(0)
                return int(file.read(31).strip(b"\0 \r\n"))
            return None  # no bridge owns the PID file
    except (OSError, ValueError):
        return None


def state():
    result = _schtasks("/Query", "/TN", TASK, "/FO", "CSV", "/NH")
    if result.returncode:
        return None, None
    try:
        status = next(csv.reader(io.StringIO(result.stdout)))[-1].strip().lower()
    except (StopIteration, IndexError):
        return "unknown", None
    if status == "running":
        return "running", _bridge_pid()
    # Disabled = `agb off`. Otherwise the task is enabled but the bridge is not running (it stopped
    # or failed): Task Scheduler starts it again at the next login.
    return ("stays off after restart" if status == "disabled" else "not running; starts at next login"), None


def running():
    return state()[0] == "running"


def installed():
    return state()[0] is not None


def _windowless(command):
    """The console launcher (agentbridge.exe) opens a visible window when Task Scheduler starts it;
    pythonw.exe from the same install runs the same code with no window."""
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.name == "nt" and os.path.isfile(pythonw):
        return [pythonw, "-m", "agentbridge", *command[1:]]
    return command


def _xml(command, log_file, workdir, awake):
    if command[1:] == ["bridge"]:
        mode = awake if awake in ("always", "charger", "never") else "charger"
        command = [*_windowless(command), "--service-log", log_file, "--keep-awake", mode]
    user = os.environ["USERDOMAIN"] + "\\" + os.environ["USERNAME"]
    ns = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    ET.register_namespace("", ns)
    root = ET.Element(f"{{{ns}}}Task", version="1.2")
    def add(parent, tag, text=None):
        node = ET.SubElement(parent, f"{{{ns}}}{tag}")
        node.text = text
        return node
    triggers = add(root, "Triggers")
    trigger = add(triggers, "LogonTrigger")
    add(trigger, "Enabled", "true")
    add(trigger, "UserId", user)
    principal = add(add(root, "Principals"), "Principal")
    principal.set("id", "Author")
    add(principal, "UserId", user)
    add(principal, "LogonType", "InteractiveToken")
    add(principal, "RunLevel", "LeastPrivilege")
    settings = add(root, "Settings")
    for key, value in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                       ("StopIfGoingOnBatteries", "false"), ("Hidden", "true"), ("ExecutionTimeLimit", "PT0S")):
        add(settings, key, value)
    restart = add(settings, "RestartOnFailure")
    add(restart, "Interval", "PT1M")
    add(restart, "Count", "999")
    actions = add(root, "Actions")
    actions.set("Context", "Author")
    execute = add(actions, "Exec")
    add(execute, "Command", command[0])
    add(execute, "Arguments", subprocess.list2cmdline(command[1:]))
    add(execute, "WorkingDirectory", workdir)
    return ET.tostring(root, encoding="utf-16", xml_declaration=True)


def install(command, log_file, workdir, awake="charger"):
    os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
    xml = _xml(command, log_file, workdir, awake)
    with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as file:
        path = file.name
        file.write(xml)
    old = _bridge_pid() if os.name == "nt" else None
    _schtasks("/End", "/TN", TASK)  # a running task ignores /Run (IgnoreNew): end it so this is a real restart
    for _ in range(50):
        if not (old and _pid_alive(old)):
            break
        time.sleep(0.1)
    try:
        result = _schtasks("/Create", "/TN", TASK, "/XML", path, "/F")
        if result.returncode:
            raise RuntimeError(f"schtasks create failed: {result.stderr.strip()}")
    finally:
        os.unlink(path)
    result = _schtasks("/Run", "/TN", TASK)
    if result.returncode:
        raise RuntimeError(f"schtasks run failed: {result.stderr.strip()}")
    for _ in range(50):  # wait for the new bridge to publish its pid
        if os.name != "nt" or command[1:] != ["bridge"] or _bridge_pid() not in (None, old):
            break
        time.sleep(0.1)


def stop():
    _schtasks("/Change", "/TN", TASK, "/Disable")
    _schtasks("/End", "/TN", TASK)


def uninstall():
    _schtasks("/End", "/TN", TASK)
    _schtasks("/Delete", "/TN", TASK, "/F")
