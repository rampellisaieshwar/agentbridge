"""Is there a newer AgentBridge, and how does this install update itself.

The bridge asks PyPI once a day (one request, nothing about the user is sent) and tells the phone
once per new version. `agb update` (or Update now on the phone, with the PIN) runs the update the
way this copy was installed. `agb autoupdate on` lets the bridge do it by itself while every session
is idle; it is off unless the user turns it on, because it installs new code without anyone looking.
"""
import json
import os
import re
import shutil
import subprocess
import sys

from . import __version__, config

PACKAGE = "agentbridge-tg"
PYPI = os.environ.get("AB_PYPI_URL", f"https://pypi.org/pypi/{PACKAGE}/json")
RELEASES = "https://github.com/rampellisaieshwar/agentbridge/releases/tag/v{version}"
TAP_FORMULA = "rampellisaieshwar/agentbridge/agentbridge"
STEP_TIMEOUT = 900


def parse(version):
    """'0.4.10' -> (0, 4, 10); anything odd -> ()."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(version or "").strip())
    return tuple(int(p) for p in m.groups()) if m else ()


def newer(latest, current=__version__):
    return bool(parse(latest)) and bool(parse(current)) and parse(latest) > parse(current)


def latest_version(timeout=10):
    """The newest release on PyPI, or None when it can't be read (offline, PyPI down)."""
    import httpx
    try:
        r = httpx.get(PYPI, timeout=timeout, headers={"User-Agent": f"agentbridge/{__version__}"})
        version = r.json()["info"]["version"] if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None
    return version if parse(version) else None


NOTES = os.environ.get("AB_RELEASE_NOTES_URL",
                       "https://api.github.com/repos/rampellisaieshwar/agentbridge/releases/tags/v{version}")


def whats_new(version, limit=3, timeout=10):
    """A few short lines on what a release brings, from its GitHub release notes: the bold heading
    of each point ("- **One conversation, one session.** ..."), else the point's first sentence.
    [] when they can't be read (the link is still shown)."""
    import httpx
    try:
        r = httpx.get(NOTES.format(version=version), timeout=timeout,
                      headers={"User-Agent": f"agentbridge/{__version__}", "Accept": "application/vnd.github+json"})
        body = r.json().get("body") or "" if r.status_code == 200 else ""
    except (httpx.HTTPError, ValueError, AttributeError):
        return []
    return note_lines(body, limit)


def note_lines(body, limit=3):
    lines = []
    for raw in str(body).splitlines():
        point = re.match(r"\s*[-*]\s+(.*)", raw)
        if not point:
            continue
        text = point[1].strip()
        bold = re.match(r"\*\*(.+?)\*\*", text)
        line = bold[1] if bold else re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
        line = re.sub(r"[*`_]", "", line).strip().rstrip(".:")
        if line:
            lines.append(line if len(line) <= 90 else line[:89].rstrip() + "…")
        if len(lines) >= limit:
            break
    return lines


def checks_enabled():
    return config.read_config().get("UPDATE_CHECK", "1") != "0"


def auto_enabled():
    return config.read_config().get("AUTOUPDATE", "0") == "1"


def method(prefix=None):
    """How this copy was installed: brew, npm, pipx, uv, or other (plain pip, a dev checkout)."""
    forced = os.environ.get("AB_INSTALL_METHOD")  # tests
    if forced and not prefix:
        return forced
    where = os.path.realpath(prefix or sys.prefix).replace("\\", "/").lower()
    if "/cellar/agentbridge/" in where or "/opt/agentbridge/" in where:
        return "brew"
    if "/agentbridge-npm/" in where + "/":
        return "npm"
    if "/pipx/venvs/" in where or "/pipx/shared/" in where:
        return "pipx"
    if "/uv/tools/" in where:
        return "uv"
    return "other"


HOW = {
    "brew": "brew update && brew upgrade agentbridge",
    "npm": "npm install -g agentbridge-tg",
    "pipx": "pipx upgrade agentbridge-tg",
    "uv": "uv tool upgrade agentbridge-tg",
    "other": "pip install -U agentbridge-tg",
}


def how(kind=None):
    """The command a person would type to update this install."""
    return HOW[kind or method()]


def _tool(name, path):
    found = shutil.which(name, path=path)
    if found:
        return found
    for folder in ("/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin", "~/.local/bin"):
        candidate = os.path.join(os.path.expanduser(folder), name)
        if os.path.exists(candidate):
            return candidate
    return None


def steps(kind=None, path=None):
    """The commands that update this install, as argv lists, or a reason they can't be run here."""
    override = os.environ.get("AB_UPDATE_CMD")  # tests
    if override:
        return [json.loads(override)]
    kind = kind or method()
    path = path or os.environ.get("PATH", "")
    if kind == "brew":
        brew = _tool("brew", path)
        return [[brew, "update", "--quiet"], [brew, "upgrade", TAP_FORMULA]] if brew else "brew not found"
    if kind == "pipx":
        pipx = _tool("pipx", path)
        return [[pipx, "upgrade", PACKAGE]] if pipx else "pipx not found"
    if kind == "uv":
        uv = _tool("uv", path)
        # --refresh-package: uv caches PyPI's index for a while and would miss a release minutes old
        return [[uv, "tool", "upgrade", "--refresh-package", PACKAGE, PACKAGE]] if uv else "uv not found"
    if kind == "npm":
        npm, node = _tool("npm", path), _tool("node", path)
        if not npm or not node:
            return "npm not found"
        root = subprocess.run([npm, "root", "-g"], capture_output=True, text=True, timeout=60).stdout.strip()
        wrapper = os.path.join(root, PACKAGE, "bin", "agentbridge.js")
        # the npm package only pins the version; running its wrapper once rebuilds the Python side
        return [[npm, "install", "-g", f"{PACKAGE}@latest"], [node, wrapper, "--version"]]
    return f"installed with pip or from source: update it with  {HOW['other']}"


def run(kind=None, path=None, log=None):
    """Run the update. -> (ok, last lines of output)."""
    todo = steps(kind, path)
    if isinstance(todo, str):
        return False, todo
    env = {**os.environ, "PATH": path or os.environ.get("PATH", ""), "HOMEBREW_NO_ENV_HINTS": "1"}
    output = []
    for argv in todo:
        if log:
            log(" ".join(argv))
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=STEP_TIMEOUT, env=env,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{os.path.basename(argv[0])}: {type(exc).__name__}"
        output += (r.stdout + r.stderr).strip().splitlines()
        if r.returncode:
            return False, "\n".join(output[-8:]) or f"{os.path.basename(argv[0])} failed ({r.returncode})"
    return True, "\n".join(output[-8:])


def installed_version(launcher):
    """The version the command on disk reports now (after an update it differs from __version__)."""
    try:
        r = subprocess.run([os.environ.get("AB_VERSION_BIN") or launcher, "--version"], capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+\.\d+\.\d+)", r.stdout + r.stderr)
    return m[1] if m else None
