#!/usr/bin/env python3
"""/mac is there on a Mac only: elsewhere no help line, no menu entry, and typed anyway it does nothing.
Runs on Windows and macOS CI (unittest) and on Linux through test_macapp.py."""
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-nomac-"))
from agentbridge import bridge, macapp


class MacOnly(unittest.TestCase):
    def test_offered_on_a_mac_only(self):
        mac = sys.platform == "darwin"
        self.assertEqual(macapp.here(), mac)
        self.assertEqual("/mac" in bridge.HELP, mac)
        self.assertEqual("mac" in [c for c, _ in bridge.TG_COMMANDS], mac)
        self.assertIn("/board", bridge.HELP)

    def test_elsewhere_it_does_nothing(self):
        said, was = [], macapp.here
        app = macapp.MacApp(lambda t, **k: said.append(t), None, None, os.environ["AGENTBRIDGE_HOME"])
        app.seen = app.until = 9e12  # even connected and unlocked
        macapp.here = lambda: False
        try:
            self.assertIsNone(app.command("open Brave", lambda: None))
        finally:
            macapp.here = was
        self.assertEqual(said, ["/mac works on a Mac only."])
        self.assertIsNone(app.job)


if __name__ == "__main__":
    unittest.main()
