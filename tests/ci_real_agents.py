"""Check that the installed Windows agent CLIs render without signing in."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agentbridge.cli import windows_agent_command
from agentbridge.drivers import winhost


SIGN_IN = "Sign in with ChatGPT"


class RealAgentTests(unittest.TestCase):
    def test_real_agents(self):
        shims = {}
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent, phase="version"):
                shim = shutil.which(f"{agent}.cmd")
                self.assertIsNotNone(shim, f"{agent}.cmd missing from PATH")
                print(f"Running {shim} --version", flush=True)
                subprocess.run([shim, "--version"], check=True, timeout=60)
                shims[agent] = shim

        for agent, shim in shims.items():
            with self.subTest(agent=agent, phase="render"), tempfile.TemporaryDirectory() as tmp:
                home, registry, project = (Path(tmp) / part for part in ("home", "registry", "project"))
                for directory in (home, registry, project):
                    directory.mkdir()
                with patch.dict(os.environ, AGENTBRIDGE_HOME=str(home), ABHOST_DIR=str(registry)):
                    self.check_session(agent, shim, project, registry)

    def check_session(self, agent, shim, project, registry):
        try:
            error = winhost.new_session(agent, str(project), {}, windows_agent_command([shim]))
            self.assertIsNone(error, error)
            winhost.set_agent(agent, agent)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                state = winhost.state(agent)
                if state in ("idle", "busy", "prompt"):
                    print(f"{agent} state: {state}")
                    break
                if SIGN_IN in winhost.capture(agent):  # Codex 0.179+ opens on this when signed out
                    print(f"{agent}: sign-in screen")
                    break
                self.assertTrue(winhost.alive(agent), f"{agent} exited before rendering")
                time.sleep(0.5)
            else:
                self.fail(f"{agent} did not render a recognized TUI within 60 seconds")
        finally:
            try:
                screen = winhost.capture(agent)
                print(f"--- {agent} screen ---\n{screen.rstrip() or '(empty)'}\n--- end screen ---")
            finally:
                winhost.kill(agent)
                deadline = time.monotonic() + 20
                while project.exists():
                    try:
                        shutil.rmtree(project)
                    except PermissionError as exc:
                        if time.monotonic() >= deadline:
                            self.fail(f"{agent} still holds {project} after kill: {exc}")
                        time.sleep(0.1)
                self.assertFalse(project.exists())
                self.assertEqual(list(registry.iterdir()), [], f"{agent} left registry entries")


if __name__ == "__main__":
    unittest.main(verbosity=2)
