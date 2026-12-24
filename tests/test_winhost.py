"""Integration tests against a locally built abhost."""
import asyncio
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agentbridge.drivers import winhost


class HostTest(unittest.TestCase):
    def setUp(self):
        binary = os.environ.get("ABHOST_BIN") or winhost._binary()
        if not (os.path.isfile(binary) or __import__("shutil").which(binary)):
            self.skipTest("abhost is not built")
        self.temp = tempfile.TemporaryDirectory(prefix="abhost-")
        self.old = os.environ.get("ABHOST_DIR")
        os.environ["ABHOST_DIR"] = self.temp.name
        self.old_debug = os.environ.get("ABHOST_DEBUG")
        self.debug = pathlib.Path(self.temp.name) / "debug.log"
        os.environ["ABHOST_DEBUG"] = str(self.debug)
        self.name = "test-session"

    def tearDown(self):
        winhost.kill(self.name)
        if self.old is None:
            os.environ.pop("ABHOST_DIR", None)
        else:
            os.environ["ABHOST_DIR"] = self.old
        if any(test is self for test, _ in self._outcome.result.failures + self._outcome.result.errors):
            print("ABHOST_DEBUG:\n" + (self.debug.read_text(errors="replace") if self.debug.exists() else "debug file missing"), file=sys.stderr)
        if self.old_debug is None:
            os.environ.pop("ABHOST_DEBUG", None)
        else:
            os.environ["ABHOST_DEBUG"] = self.old_debug
        # Windows: the host (which holds the debug log) may still be exiting after kill.
        for _ in range(100):
            if not winhost.alive(self.name):
                break
            time.sleep(.1)
        for attempt in range(50):
            try:
                self.temp.cleanup()
                break
            except PermissionError:
                if attempt == 49:
                    raise
                time.sleep(.2)

    def check_prompt(self, kind, idle, busy):
        # Replay a full-width redraw: the terminal wraps at the right edge without
        # a newline between the upper border and the input prompt.
        draw = f"print({ascii(idle)}, flush=True); input(); print({ascii(busy)}, flush=True)"
        command = [sys.executable, "-X", "utf8", "-c", "import time; " + draw + "; time.sleep(60)"]
        self.assertIsNone(winhost.new_session(self.name, self.temp.name, {}, command, columns=90))
        winhost.set_agent(self.name, kind)

        def await_state(expected):
            deadline = time.monotonic() + 10
            while winhost.state(self.name) != expected:
                self.assertLess(time.monotonic(), deadline, winhost.capture(self.name))
                time.sleep(.05)

        await_state("idle")
        self.assertEqual(winhost.input_lines(self.name), 1)
        from agentbridge import bridge
        with mock.patch.object(bridge, "tmuxctl", winhost), mock.patch.object(bridge, "RUN_DIR", self.temp.name), \
                mock.patch.object(bridge, "note") as note, mock.patch.object(bridge, "say") as say:
            asyncio.run(bridge.deliver(self.name, "hello"))
            note.assert_called_once()
            await_state("busy")
            with self.assertLogs("agentbridge", level="WARNING") as logs:
                asyncio.run(bridge.deliver(self.name, "never log the incoming prompt"))
            say.assert_called_once()
            warning = logs.output[0]
            for expected in ("state=busy", "reason=", "esc to interrupt", "[redacted]"):
                self.assertIn(expected, warning)
            self.assertNotIn("sensitive-value", warning)
            self.assertNotIn("never log the incoming prompt", warning)

    def test_claude_prompt(self):
        # From Claude Code 2.1.336 at 90 columns, with the workspace path shortened.
        border = "─" * 90
        box = border + '❯ Try "fix typecheck errors"\n' + border
        footer = "\n  ⚠ Transcript saving is off — inherited CLAUDE_CODE_CHILD_SESSION marker · restart wit…" \
                 "\n  ⏵⏵ auto mode on (shift+tab to cycle)"
        idle = "▗ ▗   ▖ ▖  Claude Code v2.1.336\n ▘▘   ▝▝   /project\n◐ medium · /effort\n" + box + footer
        busy = "\x1b[2J\x1b[HAPI_TOKEN=sensitive-value\n✻ Working… (esc to interrupt)\n" + box + footer
        self.check_prompt("claude", idle, busy)

    def test_codex_prompt(self):
        box = "› Ask Codex to do anything\n  GPT-6.1 Terra low · /project\n  ← for agents · ? for shortcuts"
        busy = "\x1b[2J\x1b[HAPI_TOKEN=sensitive-value\n• Working (2s • esc to interrupt)\n" + box
        self.check_prompt("codex", box, busy)

    def test_session(self):
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/Q"] if os.name == "nt" else ["/bin/sh"]
        self.assertIsNone(winhost.new_session(self.name, str(pathlib.Path(__file__).resolve().parent), {}, command))
        self.assertIn(self.name, winhost.names())
        self.assertTrue(winhost.alive(self.name))
        self.assertIn(winhost.state(self.name), ("unknown", "shell"))
        self.assertEqual(winhost.input_lines(self.name), 0)
        self.assertEqual(winhost.agent(self.name), "claude")
        winhost.set_agent(self.name, "codex")
        self.assertEqual(winhost.agent(self.name), "codex")
        winhost.set_private(self.name, True)
        self.assertNotIn(self.name, winhost.shared_names())
        winhost.set_private(self.name, False)
        self.assertIn(self.name, winhost.shared_names())
        winhost.send_text(self.name, "echo ABHOST_TEST_VALUE")
        for _ in range(300):
            if "ABHOST_TEST_VALUE" in winhost.capture(self.name):
                break
            time.sleep(.1)
        self.assertIn("ABHOST_TEST_VALUE", winhost.capture(self.name))
        winhost.style_session(self.name, True)
        # what the bar shows: the folder, the agent beside it, the conversation's name in the middle
        def bar(key):
            return winhost._request("get-option", self.name, key).get("value")
        self.assertEqual(bar("@ab_agent"), "codex")
        winhost.set_folder(self.name, r"C:\Users\me\WINIT")  # as agb does when it starts the session
        self.assertEqual(bar("@ab_folder"), r"C:\Users\me\WINIT")
        self.assertIsNone(bar("@ab_conv"))  # no name yet: the bar shows the session's
        winhost.set_conv_name(self.name, "Fix the login")
        self.assertEqual(bar("@ab_conv"), "Fix the login")
        winhost.set_limit(self.name, "week 96% · resets Wed 16 Dec 20:30", "high")  # beside the agent
        self.assertEqual(bar("@ab_limit"), "week 96% · resets Wed 16 Dec 20:30")
        self.assertEqual(bar("@ab_limit_level"), "high")
        winhost.set_update(self.name, "0.4.11")  # a newer version, left of ON / OFF
        self.assertEqual(bar("@ab_update"), "0.4.11")
        winhost.set_update(self.name, "")
        self.assertEqual(bar("@ab_update"), "")
        self.assertEqual(winhost.attached(self.name), 0)  # no terminal shows it
        winhost.kill(self.name)
        for _ in range(50):
            if not winhost.alive(self.name):
                break
            time.sleep(.1)
        self.assertFalse(winhost.alive(self.name))


if __name__ == "__main__":
    unittest.main()
