"""Runs an agent inside a bridged session on Windows (abhost). macOS and Linux use the /bin/sh
script in cli.hold_on_error, which does the same:

- Claude refuses `claude --settings <our hooks> --resume <id>` (also -r, --continue) for a
  conversation running in its own background ("That session is running in the background
  (<id>) ..."); plain claude would attach to it, so we run `claude attach <id>`.
- If the agent fails within 30 s, its message stays on screen until Enter (the session would
  otherwise close and take the message with it). The bridge spots HOLD_MARK and tells the phone.

  python -m agentbridge.agentwrap <agent> <binary> -- <command...>
"""
import os
import re
import signal
import subprocess
import sys
import time

HOLD_MARK = "[agentbridge] "
BACKGROUND = re.compile(r"running in the background \(([0-9a-f]{8})\)")
CTRL_C = {130, 129, 0xC000013A, -1073741510}
QUICK = 30


def background_id(screen_lines):
    """The short id in Claude's refusal, also when the terminal wrapped that line."""
    for text in (" ".join(l.rstrip() for l in screen_lines), "".join(l.rstrip() for l in screen_lines)):
        found = BACKGROUND.findall(text)
        if found:
            return found[-1]
    return None


def screen():
    name = os.environ.get("AGENTBRIDGE_SESSION")
    if not name:
        return []
    from .drivers import terminal
    try:
        return terminal.capture(name).splitlines()
    except Exception:
        return []


def main(argv):
    if len(argv) < 4 or argv[2] != "--":
        print("usage: python -m agentbridge.agentwrap <agent> <binary> -- <command...>", file=sys.stderr)
        return 2
    agent, binary, command = argv[0], argv[1], argv[3:]
    from .cli import windows_agent_command
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C is the agent's; this wrapper waits it out
    started = time.time()
    code = subprocess.call(command)
    if agent == "claude" and code == 1:
        short = background_id(screen())
        if short:
            print(f"\nagentbridge: it runs in Claude's background, opening it with: claude attach {short}", flush=True)
            return subprocess.call(windows_agent_command([binary, "attach", short]))
    if code not in CTRL_C and code != 0 and time.time() - started < QUICK:
        name = os.path.basename(binary)
        print(f"\n{HOLD_MARK}{name} stopped (exit code {code}). Press Enter to close.", flush=True)
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
