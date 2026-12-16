#!/usr/bin/env python3
"""Driver contract: every driver offers the functions the bridge uses; launchd plist content.
Run: .venv/bin/python tests/test_drivers.py"""
import os, plistlib, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import drivers
from agentbridge.drivers import launchd
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


missing = [f for f in drivers.TERMINAL_API if not callable(getattr(drivers.terminal, f, None))]
check("terminal driver (tmux) has the whole contract", not missing, missing)
missing = [f for f in drivers.SERVICE_API if not callable(getattr(drivers.service, f, None))]
check("service driver (launchd) has the whole contract", not missing, missing)

calls = []
launchd.PLIST = os.path.join(tempfile.mkdtemp(), "LaunchAgents", "x.plist")
launchd._launchctl = lambda *a: calls.append(a) or type("R", (), {"returncode": 0, "stdout": "state = running\npid = 7", "stderr": ""})()
launchd.install(["/opt/homebrew/bin/agentbridge", "bridge"], "/tmp/x/logs/bridge.log", "/tmp/x & y")
plist = plistlib.load(open(launchd.PLIST, "rb"))
check("default keep-awake = only while charging (caffeinate -s)",
      plist["ProgramArguments"] == ["/usr/bin/caffeinate", "-s", "/opt/homebrew/bin/agentbridge", "bridge"], plist)
for mode, prefix in (("always", ["/usr/bin/caffeinate", "-i"]), ("never", []), ("bogus", ["/usr/bin/caffeinate", "-s"])):
    launchd.install(["/x/agentbridge", "bridge"], "/tmp/x/l.log", "/tmp", mode)
    args = plistlib.load(open(launchd.PLIST, "rb"))["ProgramArguments"]
    check(f"keep-awake '{mode}' -> {' '.join(prefix) or 'no caffeinate'}", args == prefix + ["/x/agentbridge", "bridge"], args)

from agentbridge import cli, config
installs = []
cli.install_service = lambda: installs.append(cli.awake_mode())
cli.service_state = lambda: ("running", "1")
check("no setting yet -> charger", cli.awake_mode() == "charger")
cli.cmd_awake(type("A", (), {"mode": "always"})())
check("agb awake always: saved and bridge restarted with it", config.read_config()["AWAKE"] == "always" and installs == ["always"], installs)
cli.cmd_awake(type("A", (), {"mode": "charger"})())
check("agb awake charger: back to charger", cli.awake_mode() == "charger" and installs[-1] == "charger")
check("plist: start at login, restart if it dies", plist["RunAtLoad"] and plist["KeepAlive"])
check("plist: special characters escaped", plist["WorkingDirectory"] == "/tmp/x & y")
check("install enables before starting", [c[0] for c in calls].index("enable") < [c[0] for c in calls].index("bootstrap"), calls)
calls.clear(); launchd.stop()
check("stop disables (stays off after restart) and stops", [c[0] for c in calls][:2] == ["disable", "bootout"], calls)


print("--- delegation rules in bridged Claude settings")
import json as _json
from agentbridge import cli as _cli
_s = _json.load(open(_cli.render_hooks()))
check("agy skip-permissions pre-approved", any("agy --dangerously-skip-permissions" in r for r in _s["permissions"]["allow"]), _s.get("permissions"))
check("auto mode keeps its defaults", _s["autoMode"]["allow"][0] == "$defaults" and _s["autoMode"]["environment"][0] == "$defaults")
check("hooks still there", "PreToolUse" in _s["hooks"])
from agentbridge import policy as _policy
check("phone turns still block the flag", _policy.check("Bash", {"command": "agy --dangerously-skip-permissions -p hi"}, "/tmp") is not None)

# Claude on Windows outside Windows Terminal (phone-started sessions) draws its prompt as ">\xa0".
from agentbridge.drivers.screen import _lines, screen_state, screen_input_lines
RULE_LINE = "─" * 50
for label, prompt in (("❯ (normal)", "❯ "), ("> + no-break space (Windows background host)", ">\xa0")):
    shown = _lines(f"✻ Churned for 7s · done 12:22 PM\n\n{RULE_LINE}\n{prompt}\n{RULE_LINE}\n"
                   "  ⏵⏵ auto mode on (shift+tab to cycle) · ← 1 agent\n")
    check(f"Claude input box found with {label}",
          screen_state(shown, "claude", recognize_welcome=True) == "idle" and screen_input_lines(shown, "claude") == 1,
          (screen_state(shown, "claude", recognize_welcome=True), shown))
from agentbridge.drivers import tmux as tmuxdrv
check("tmux: npm Claude's claude.exe (macOS/Linux) counts as claude, not a shell",
      [tmuxdrv.process_name(c) for c in ("claude.exe\n", "claude", "Claude.EXE", "/x/bin/codex.exe", "zsh")]
      == ["claude", "claude", "Claude", "codex", "zsh"])

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)

