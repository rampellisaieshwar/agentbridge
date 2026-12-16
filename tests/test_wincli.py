import argparse
import base64
import tomllib
import subprocess
import json
from pathlib import Path
import sys
import os
import tempfile
import unittest
from unittest import mock
from agentbridge import cli, setup_wizard


class WinCliTests(unittest.TestCase):
    def test_profile_idempotent_merge_and_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'profile.ps1')
            with open(path, 'w') as f:
                f.write('# existing\n')
            with mock.patch.object(setup_wizard.sys, 'platform', 'win32'), mock.patch.object(cli, 'launcher', return_value="C:\\Program Files\\Agent's\\agentbridge.exe"):
                first = setup_wizard.alias_lines(cli, ['claude', 'codex'])
                self.assertEqual(setup_wizard.install_aliases(first, path), 'added')
                self.assertEqual(setup_wizard.install_aliases(first, path), 'already there')
                setup_wizard.install_aliases(setup_wizard.alias_lines(cli, ['agy']), path)
                with open(path) as f:
                    text = f.read()
                self.assertIn("Agent''s", text)
                self.assertEqual(text.count(setup_wizard.PROFILE_BEGIN), 1)
                self.assertIn('function global:agy', text)
                self.assertTrue(setup_wizard.remove_aliases(path))
                with open(path) as f:
                    self.assertEqual(f.read().strip(), '# existing')
                self.assertFalse(setup_wizard.remove_aliases(path))

    def test_cmd_aliases_from_the_powershell_lines(self):
        with mock.patch.object(setup_wizard.sys, 'platform', 'win32'), mock.patch.object(cli, 'launcher', return_value="C:\\Program Files\\Agent's\\agentbridge.exe"):
            lines = setup_wizard.alias_lines(cli, ['claude', 'codex'])
        self.assertEqual(setup_wizard.cmd_macros(lines), [
            'claude="C:\\Program Files\\Agent\'s\\agentbridge.exe" claude $*',
            'codex="C:\\Program Files\\Agent\'s\\agentbridge.exe" codex $*'])
        ours = 'doskey /macrofile="C:\\x\\cmd-aliases.doskey"'
        self.assertEqual(setup_wizard.autorun_with("", ours), ours)
        self.assertEqual(setup_wizard.autorun_with("cls", ours), "cls & " + ours)
        self.assertEqual(setup_wizard.autorun_with("cls & " + ours, ours), "cls & " + ours)  # once
        self.assertEqual(setup_wizard.autorun_without("cls & " + ours, ours), "cls")
        self.assertEqual(setup_wizard.autorun_without(ours, ours), "")

    @unittest.skipUnless(os.name == "nt", "real Windows registry")
    def test_cmd_and_pwsh_aliases_installed_and_removed(self):
        import winreg
        with tempfile.TemporaryDirectory() as tmp:
            key = r"Software\AgentBridgeTest\Command Processor"
            with mock.patch.object(setup_wizard, 'CMD_KEY', key), \
                    mock.patch.object(setup_wizard.config, 'HOME', tmp), \
                    mock.patch.object(setup_wizard, 'pwsh_profile', return_value=os.path.join(tmp, 'pwsh', 'profile.ps1')), \
                    mock.patch.object(setup_wizard, 'rc_file', return_value=os.path.join(tmp, 'ps5.ps1')):
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
                    winreg.SetValueEx(k, "AutoRun", 0, winreg.REG_SZ, "cls")
                lines = ["function global:claude { & 'C:\\a\\agentbridge.exe' claude @args }"]
                setup_wizard.install_aliases(lines, os.path.join(tmp, 'ps5.ps1'))
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                    self.assertEqual(winreg.QueryValueEx(k, "AutoRun")[0], f'cls & doskey /macrofile="{tmp}\\cmd-aliases.doskey"')
                with open(os.path.join(tmp, 'cmd-aliases.doskey')) as f:
                    self.assertIn('claude="C:\\a\\agentbridge.exe" claude $*', f.read())
                with open(os.path.join(tmp, 'pwsh', 'profile.ps1')) as f:
                    self.assertIn('function global:claude', f.read())
                self.assertTrue(setup_wizard.remove_aliases(os.path.join(tmp, 'ps5.ps1')))
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                    self.assertEqual(winreg.QueryValueEx(k, "AutoRun")[0], "cls")
                self.assertFalse(os.path.exists(os.path.join(tmp, 'cmd-aliases.doskey')))
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)

    def test_token_clear_names_the_right_store(self):
        import contextlib
        import io
        for platform, store in (('win32', 'Windows Credential Manager'), ('darwin', 'macOS Keychain')):
            out = io.StringIO()
            with mock.patch.object(cli.sys, 'platform', platform), \
                    mock.patch.object(cli.config, 'delete_token') as delete, \
                    contextlib.redirect_stdout(out):
                cli.cmd_token(argparse.Namespace(clear=True))
            delete.assert_called_once()
            self.assertIn(f'removed from the {store} and config', out.getvalue())
            if platform == 'win32':
                self.assertNotIn('Keychain', out.getvalue())

    def test_hook_and_batch_quoting(self):
        with mock.patch.object(cli.sys, 'platform', 'win32'), mock.patch.object(cli, 'launcher', return_value="C:\\Program Files\\O'Brien\\agentbridge-hook.exe"):
            command = cli.hook_command()
            script = base64.b64decode(command.split()[-1]).decode('utf-16le')
            self.assertIn("'C:\\Program Files\\O''Brien\\agentbridge-hook.exe'", script)
            argv = cli.windows_agent_command([r'C:\Program Files\codex.cmd', "x & y", "O'Brien"])
            script = base64.b64decode(argv[-1]).decode('utf-16le')
            self.assertIn("'x & y'", script)
            self.assertIn("'O''Brien'", script)
            self.assertIn(command, cli.codex_hooks())

    def test_codex_hooks_survive_a_cmd_shim(self):
        with mock.patch.object(cli.sys, 'platform', 'win32'), mock.patch.object(cli, 'launcher', return_value='C:\\ab\\agentbridge-hook.exe'):
            value = cli.codex_hooks()
            command = cli.hook_command()
        self.assertNotIn('"', value)
        parsed = tomllib.loads(value)['hooks']
        self.assertEqual(parsed['PreToolUse'][0]['hooks'][0], {'type': 'command', 'command': command, 'timeout': 10})

    @unittest.skipUnless(sys.platform == 'win32', 'needs Windows PowerShell and cmd')
    def test_codex_hooks_through_a_real_cmd_file(self):
        value = cli.codex_hooks()
        with tempfile.TemporaryDirectory() as tmp:
            shim = os.path.join(tmp, 'codex.cmd')
            with open(shim, 'w') as f:
                f.write(f'@"{sys.executable}" -c "import json,sys;print(json.dumps(sys.argv[1:]))" %*\n')
            run = subprocess.run(cli.windows_agent_command([shim, '-c', value]), capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(run.stdout.strip().splitlines()[-1]), ['-c', value], run.stderr)

    def test_scheduled_bridge_log_and_pid(self):
        from agentbridge import bridge
        from agentbridge.drivers import winsched, winpower

        def run():
            self.assertEqual(winsched._bridge_pid(), os.getpid())
            print("plain stderr ⚠", file=sys.stderr)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cli.config, "RUN_DIR", tmp), \
                mock.patch.object(cli.sys, "platform", "win32"), mock.patch.object(bridge, "run", run), \
                mock.patch.object(winpower, "keep_awake") as awake:
            path = Path(tmp) / "bridge.log"
            cli.cmd_bridge(argparse.Namespace(service_log=path, keep_awake="always"))
            self.assertEqual(path.read_text(encoding="utf-8"), "plain stderr ⚠\n")
            awake.assert_called_once_with("always")
            self.assertIsNone(winsched._bridge_pid())

    def test_launch_argv(self):
        driver = mock.Mock()
        driver.names.return_value = []
        driver.new_session.return_value = None
        with mock.patch.object(cli.sys, 'platform', 'win32'), mock.patch.object(cli, 'tmuxctl', driver), mock.patch.object(cli, 'inside_bridge', return_value=False), mock.patch.object(cli, 'wants_plain', return_value=None), mock.patch.object(cli, 'hook_args', return_value=['--settings', 'a b']), mock.patch.object(cli, 'service_state', return_value=('running', None)), mock.patch.dict(os.environ, {'AB_CLAUDE_BIN': r'C:\bin\claude.exe'}):
            cli.cmd_agent('claude', ['hello world'])
        argv = driver.new_session.call_args.args[3]
        # runs inside the session wrapper (agentbridge.agentwrap), which then runs the agent itself
        self.assertEqual(argv[1:6], ['-m', 'agentbridge.agentwrap', 'claude', r'C:\bin\claude.exe', '--'])
        self.assertEqual(argv[6:], [r'C:\bin\claude.exe', '--settings', 'a b', 'hello world'])
        driver.set_folder.assert_called_once()
        driver.attach.assert_called_once()

if __name__ == '__main__':
    unittest.main()
