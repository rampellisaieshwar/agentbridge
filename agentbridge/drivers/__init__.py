"""Platform drivers. Everything platform-specific sits behind these two:

terminal  runs agent CLIs in sessions the bridge can read and type into.
          Today: tmux (macOS, Linux). A Windows driver (ConPTY) would provide the same functions:
            names() alive(n) capture(n, lines) state(n) agent(n) set_agent(n, a)
            send_text(n, text) escape(n) press_enter(n) trust_folder(n) set_mode(n, m) mode(n) input_lines(n)
            is_private(n) set_private(n, p) shared_names()
            style_session(n, bridge_on, click_cmd) style_all(bridge_on, click_cmd)
            agy_prompt(n) agy_answer(n, allow) tmux(*args)  [new_session / attach / kill used by cli]
            set_folder(n, dir) folder(n)  [the folder a session started in: /new ↩ "Switch to it"]
service   keeps the bridge running in the background, at login, and the machine awake.
          launchd (macOS), systemd --user (Linux), a Task Scheduler task (Windows):
            install(command, log_file, workdir) uninstall() stop() state() running() installed()
"""
import sys

if sys.platform == "win32":
    from . import winhost as terminal
else:
    from . import tmux as terminal

# The contract every driver must meet (tests/test_drivers.py checks it).
TERMINAL_API = ("names", "alive", "capture", "state", "agent", "set_agent", "send_text", "escape", "press_enter", "trust_folder", "mode",
                "set_mode", "input_lines", "is_private", "set_private", "shared_names", "style_session",
                "style_all", "agy_prompt", "agy_answer", "new_session", "attach", "attached", "kill", "set_folder", "folder", "set_limit", "set_update")
SERVICE_API = ("install", "uninstall", "stop", "state", "running", "installed")

if sys.platform == "win32":
    from . import winsched as service
elif sys.platform == "darwin":
    from . import launchd as service
elif sys.platform.startswith("linux"):
    from . import systemd as service
else:  # pragma: no cover - other systems: run `agentbridge bridge` in a terminal
    service = None


def require_service():
    if service is None:
        raise SystemExit(f"Running the bridge as a background service is not supported on {sys.platform} yet. "
                         "Run it in a terminal instead: agentbridge bridge")
    return service
