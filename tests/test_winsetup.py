import io
import os
import tempfile
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-test-home-"))
import unittest
from unittest import mock
from agentbridge import cli, setup_wizard
from agentbridge.drivers import winhost


class WindowsSetupTests(unittest.TestCase):
    def test_machine_needs_host_and_finds_agents(self):
        with mock.patch.object(setup_wizard.sys, 'platform', 'win32'), mock.patch.object(winhost, '_binary', return_value='abhost.exe'), mock.patch.object(setup_wizard.os.path, 'isfile', return_value=False), mock.patch.object(setup_wizard.shutil, 'which', side_effect=lambda x: x if x in ('abhost.exe', 'claude', 'codex') else None):
            self.assertEqual(setup_wizard.check_machine(), ['claude', 'codex'])

    def test_agy_question_once_even_after_invalid_input(self):
        with mock.patch.object(setup_wizard.sys, "platform", "win32"), \
                mock.patch("builtins.input", side_effect=["n", "maybe", "yes", "n"]) as answers, \
                mock.patch.object(setup_wizard, "install_aliases") as install:
            service = mock.Mock()
            service.RUN_DIR = tempfile.mkdtemp(prefix="ab-winsetup-")  # setup checks for an existing PIN there
            service.launcher.return_value = "agentbridge.exe"
            setup_wizard.setup_options(service, ["claude", "agy"])
        self.assertEqual(sum("Bridge agy too?" in call.args[0] for call in answers.call_args_list), 1)
        service.cmd_agy_setup.assert_called_once()
        install.assert_called_once()

    def test_service_asks_mode_before_install(self):
        service = mock.Mock()
        service.service_state.return_value = ('running', None)
        with mock.patch.object(setup_wizard.sys, 'platform', 'win32'), mock.patch('builtins.input', side_effect=['invalid', 'always']), mock.patch.object(setup_wizard.config, 'write_config') as save:
            self.assertTrue(setup_wizard.setup_service(service))
        save.assert_called_once_with({'AWAKE': 'always'})
        service.install_service.assert_called_once()

    @unittest.skipUnless(os.name == 'nt', 'Windows file locking')
    def test_windows_toggle_lock(self):
        with tempfile.TemporaryDirectory() as path, mock.patch.object(cli, 'RUN_DIR', path):
            lock = cli.switch_lock()
            self.assertIsNotNone(lock)
            self.assertIsNone(cli.switch_lock())
            lock.close()
            lock = cli.switch_lock()
            self.assertIsNotNone(lock)
            lock.close()

    def test_title_tracks_service_and_privacy(self):
        with mock.patch.object(winhost, 'agent', return_value='codex'), mock.patch.object(winhost, 'is_private', return_value=True), mock.patch.object(winhost, '_request') as request:
            winhost.style_session('demo', True)
        request.assert_any_call('set-option', 'demo', '@ab_on', '1')  # the bottom bar
        request.assert_any_call('set-title', 'demo', 'ab-demo · codex · ON · private')

    def test_toggle_refreshes_titles(self):
        with mock.patch.object(cli, 'service_state', return_value=('running', None)), mock.patch.object(cli, 'board_off'), mock.patch.object(cli, 'notify', return_value=True), mock.patch.object(cli, 'require_service') as service, mock.patch.object(cli, 'tmuxctl') as terminal, mock.patch('sys.stdout', new_callable=io.StringIO):
            cli.cmd_off(None)
        service.return_value.stop.assert_called_once()
        terminal.style_all.assert_called_once_with(False, cli.CLICK)

if __name__ == '__main__':
    unittest.main()
