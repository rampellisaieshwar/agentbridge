"""Resume from the phone on the platform's own terminal driver (abhost on Windows, tmux elsewhere).

A fake `claude` refuses --resume of a conversation "running in the background" (as Claude does
when our --settings hooks are passed): the session must then run `claude attach <id>`.
A fake that fails at once must keep its message on screen (HOLD_MARK) until Enter.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="ab-resume-")).resolve()
os.environ["AGENTBRIDGE_HOME"] = str(TMP / "abhome")
os.environ["TMUX_TMPDIR"] = str(TMP)  # private tmux server (ignored on Windows)
os.environ.pop("TMUX", None)

from agentbridge import cli, history  # noqa: E402
from agentbridge.agentwrap import HOLD_MARK, background_id  # noqa: E402
from agentbridge.drivers import terminal  # noqa: E402

BG_ID, FAIL_ID = "abcdef12-0000-4000-8000-000000000001", "deadbeef-0000-4000-8000-000000000002"

FAKE = r'''
import sys, time, pathlib
args = sys.argv[1:]
log = pathlib.Path(sys.argv[0]).with_name("calls.txt")
with open(log, "a") as f:
    f.write(" ".join(args) + "\n")
if "--resume" in args and args[args.index("--resume") + 1].startswith("abcdef12"):
    print("That session is running in the background (abcdef12). Run `claude attach abcdef12` to open it,"
          " or `claude stop abcdef12` first to resume it here.", flush=True)
    sys.exit(1)
if "--resume" in args and args[args.index("--resume") + 1].startswith("deadbeef"):
    print("Error: No conversation found with session ID: deadbeef", flush=True)
    sys.exit(1)
print("ATTACHED" if args[:1] == ["attach"] else "STARTED", flush=True)
time.sleep(120)
'''


def fake_claude(folder):
    script = folder / "fake_claude.py"
    script.write_text(FAKE)
    if os.name == "nt":
        launcher = folder / "claude.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        launcher = folder / "claude"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return launcher


def wait_for(check, secs=30):
    end = time.time() + secs
    while time.time() < end:
        value = check()
        if value:
            return value
        time.sleep(.3)
    return check()


class ResumeOnThisPlatform(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bin = TMP / "bin"
        cls.bin.mkdir()
        os.environ["AB_CLAUDE_BIN"] = str(fake_claude(cls.bin))
        cls.project = TMP / "my project"
        cls.project.mkdir()
        cls.started = []

    @classmethod
    def tearDownClass(cls):
        for name in cls.started:
            try:
                terminal.kill(name)
            except Exception:
                pass
        if os.name != "nt":
            subprocess.run([terminal.TMUX_BIN, "kill-server"], capture_output=True)
        shutil.rmtree(TMP, ignore_errors=True)

    def start(self, resume):
        name, error = cli.start_for_phone("claude", str(self.project), resume)
        self.assertIsNone(error)
        self.started.append(name)
        return name

    def calls(self):
        path = self.bin / "calls.txt"
        return path.read_text() if path.exists() else ""

    def test_background_conversation_is_attached(self):
        name = self.start(BG_ID)
        self.assertTrue(wait_for(lambda: "attach abcdef12" in self.calls()), self.calls())
        self.assertTrue(wait_for(lambda: "ATTACHED" in terminal.capture(name)), terminal.capture(name))
        self.assertTrue(terminal.alive(name))
        self.assertIn("--settings", self.calls().splitlines()[0])  # the first try carried our hooks
        self.assertEqual(history.norm(terminal.folder(name)), history.norm(str(self.project)))
        terminal.kill(name)

    def test_quick_failure_stays_on_screen_until_enter(self):
        name = self.start(FAIL_ID)
        screen = wait_for(lambda: HOLD_MARK in terminal.capture(name) and terminal.capture(name))
        self.assertTrue(screen, terminal.capture(name))
        self.assertIn("No conversation found", screen)
        self.assertTrue(terminal.alive(name))
        terminal.press_enter(name)
        self.assertTrue(wait_for(lambda: not terminal.alive(name), 15))

    def test_paths_match_across_forms(self):
        d = str(self.project)
        self.assertEqual(history.norm(history.uri_path(self.project.as_uri())), history.norm(d))
        if os.name == "nt":
            self.assertEqual(history.norm("\\\\?\\" + d), history.norm(d.upper()))

    def test_background_id_survives_wrapping(self):
        self.assertEqual(background_id(["That session is running in the back", "ground (abcdef12). Run"]), "abcdef12")
        self.assertEqual(background_id(["nothing here"]), None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
