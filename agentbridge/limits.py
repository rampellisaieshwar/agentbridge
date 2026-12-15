"""The weekly usage limit each agent reports, shown on the bar beside the agent:

    WINIT  claude  week 96% · resets Wed 16 Dec 20:30

Claude: its status line gets `rate_limits.seven_day` after every reply (AgentBridge gives bridged
        Claude sessions a status line; the user's own status line still runs and shows).
codex:  its session file (rollout-...-<id>.jsonl) records `rate_limits` after every reply; the
        weekly window is the one of 10080 minutes.
agy:    `agy usage --json`, asked in the background on startup and after replies, at most every AGY_EVERY seconds.
"""
import datetime
import glob
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WARN, HIGH = 75, 90  # % used: amber from WARN, red from HIGH
WEEK_MINUTES = 7 * 24 * 60
AGY_EVERY = 300
TAIL = 512 * 1024


def describe(used, resets):
    """('week 96% · resets Wed 16 Dec 20:30', 'high'), or None when there is nothing to show."""
    try:
        used = max(0, min(100, round(float(used))))
    except (TypeError, ValueError):
        return None
    try:
        resets = float(resets) if resets else 0
    except (TypeError, ValueError):
        resets = 0
    if resets and resets < time.time():
        return None  # that week is over; the next reply brings the new figure
    when = time.strftime("%a %d %b %H:%M", time.localtime(resets)) if resets else ""
    level = "high" if used >= HIGH else "warn" if used >= WARN else "ok"
    return f"week {used}%" + (f" · resets {when}" if when else ""), level


def from_claude(status):
    """From the JSON Claude gives its status line."""
    week = ((status or {}).get("rate_limits") or {}).get("seven_day") or {}
    if "used_percentage" not in week:
        return None
    return describe(week.get("used_percentage"), week.get("resets_at"))


def codex_file(conversation):
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    files = glob.glob(os.path.join(home, "sessions", "*", "*", "*", f"rollout-*-{conversation}.jsonl"))
    return max(files, key=os.path.getmtime) if files else None


def codex_reading(conversation):
    """The newest weekly figure in a codex conversation's session file."""
    path = conversation and codex_file(conversation)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"rate_limits"' not in line:
            continue
        try:
            found = _find(json.loads(line), "rate_limits")
        except ValueError:
            continue
        for window in ((found or {}).get("primary"), (found or {}).get("secondary")):
            if isinstance(window, dict) and window.get("window_minutes") == WEEK_MINUTES:
                return window.get("used_percent"), window.get("resets_at")
    return None


def from_codex(conversation):
    reading = codex_reading(conversation)
    return describe(*reading) if reading else None


def _find(value, key):
    if isinstance(value, dict):
        if isinstance(value.get(key), dict):
            return value[key]
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found = _find(item, key)
            if found:
                return found
    return None


def agy_reading(data):
    """From `agy usage --json`: the weekly bucket of the Gemini models (agy's own), else the first."""
    groups = (((data or {}).get("command") or {}).get("data") or {}).get("groups") or []
    groups = sorted(groups, key=lambda g: not str(g.get("name", "")).lower().startswith("gemini"))
    for group in groups:
        for bucket in group.get("buckets") or []:
            if bucket.get("window") == "weekly" and isinstance(bucket.get("remaining_fraction"), (int, float)):
                resets = 0
                try:
                    resets = datetime.datetime.fromisoformat(
                        str(bucket.get("reset_time", "")).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass
                return (1 - bucket["remaining_fraction"]) * 100, resets
    return None


def from_agy_usage(data):
    reading = agy_reading(data)
    return describe(*reading) if reading else None


def from_agy(binary="agy"):
    try:
        out = subprocess.run([binary, "usage", "--json"], capture_output=True, text=True, timeout=40,
                             cwd=os.path.expanduser("~"),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return cached_week("agy", agy_reading(json.loads(out)))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def show(session, shown):
    """Always apply a reading: a recreated terminal starts with an empty bar."""
    if shown:
        from agentbridge.drivers import terminal
        terminal.set_limit(session, *shown)


def cached_week(agent, reading=None):
    """Save fresh readings atomically and restore only readings with a future reset."""
    from agentbridge import config
    homes = {"claude": os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude",
             "codex": os.environ.get("CODEX_HOME") or "~/.codex", "agy": "~/.gemini"}
    home = os.path.realpath(os.path.expanduser(homes[agent]))
    profile = hashlib.sha256(os.fsencode(home)).hexdigest()
    cache = Path(config.RUN_DIR, "limits", agent, profile)
    shown = describe(*reading) if reading else None
    if shown:
        used, resets = reading
        try:
            if resets:
                cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", dir=cache.parent, delete=False) as tmp:
                    json.dump({"used_percentage": used, "resets_at": resets}, tmp)
                try:
                    os.replace(tmp.name, cache)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            else:
                cache.unlink(missing_ok=True)
        except OSError:
            pass  # The live reading is still usable.
        return shown
    try:
        week = json.loads(cache.read_text())
        if float(week["resets_at"]) > time.time():
            return describe(week["used_percentage"], week["resets_at"])
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def claude_week(session, status=None):
    week = ((status or {}).get("rate_limits") or {}).get("seven_day") or {}
    show(session, cached_week("claude", (week.get("used_percentage"), week.get("resets_at"))))


def agy_in_background(session):
    """On startup or after a reply: ask `agy usage` in a detached process, at most every AGY_EVERY seconds."""
    from agentbridge import config
    stamp = os.path.join(config.RUN_DIR, "limits", "agy-asked")
    try:
        if time.time() - os.path.getmtime(stamp) < AGY_EVERY:
            return
    except OSError:
        pass
    os.makedirs(os.path.dirname(stamp), mode=0o700, exist_ok=True)
    open(stamp, "w").close()
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen([sys.executable, "-m", "agentbridge.limits", "agy", session],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=sys.platform != "win32", creationflags=flags)


def user_status_line(cwd):
    """The status line the user set up (project local > project > user), so ours can run it too."""
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    places = []
    if cwd:
        places += [os.path.join(cwd, ".claude", "settings.local.json"), os.path.join(cwd, ".claude", "settings.json")]
    places += [os.path.join(home, "settings.local.json"), os.path.join(home, "settings.json")]
    for path in places:
        try:
            with open(path, encoding="utf-8") as f:
                line = json.load(f).get("statusLine")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(line, dict) and line.get("type") == "command" and line.get("command"):
            if "agentbridge" in line["command"] and "statusline" in line["command"]:
                return None  # ours: never run it from itself
            return line["command"]
    return None


def status_line(raw):
    """Claude's status line in bridged sessions: put the weekly limit on the bar, then print the
    user's own status line (if any) so Claude shows it as before."""
    try:
        status = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        status = {}
    session = os.environ.get("AGENTBRIDGE_SESSION")
    try:
        if session:
            claude_week(session, status)
    except Exception:
        pass
    command = user_status_line((status.get("workspace") or {}).get("current_dir") or status.get("cwd"))
    if command:
        try:
            out = subprocess.run(command, shell=True, input=raw, capture_output=True, timeout=10,
                                 cwd=status.get("cwd") or None).stdout
            sys.stdout.buffer.write(out)
        except (OSError, subprocess.SubprocessError):
            pass


if __name__ == "__main__":  # python -m agentbridge.limits agy <session>
    if len(sys.argv) == 3 and sys.argv[1] == "agy":
        try:
            from agentbridge.drivers import terminal
            shown = from_agy()  # one account for every agy session: all of them get it
            for name in {sys.argv[2], *[n for n in terminal.names() if terminal.agent(n) == "agy"]}:
                show(name, shown)
        except Exception:
            pass
