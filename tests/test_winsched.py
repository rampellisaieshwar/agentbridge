import subprocess
import os
import xml.etree.ElementTree as ET
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agentbridge.drivers import winsched, winpower


class SchedulerTest(unittest.TestCase):
    def test_off_states_are_named(self):
        for csv_status, expected in (("Disabled", "stays off after restart"),
                                     ("Ready", "not running; starts at next login")):
            done = subprocess.CompletedProcess([], 0, f'"\\AgentBridge","N/A","{csv_status}"\n', "")
            with mock.patch.object(winsched, "_schtasks", return_value=done):
                self.assertEqual(winsched.state(), (expected, None))

    def test_install_and_stop(self):
        calls = []
        def run(*args):
            calls.append(args)
            if args[0] == "/Create":
                xml = pathlib.Path(args[args.index("/XML") + 1]).read_text(encoding="utf-16")
                root = ET.fromstring(xml)
                ns = {"t": root.tag[1:].split("}")[0]}
                def field(xpath):
                    return root.findtext(xpath, namespaces=ns)
                self.assertEqual(field("t:Triggers/t:LogonTrigger/t:UserId"), user)
                principal = root.find("t:Principals/t:Principal", ns)
                self.assertEqual(principal.findtext("t:UserId", namespaces=ns), user)
                self.assertEqual(principal.findtext("t:LogonType", namespaces=ns), "InteractiveToken")
                self.assertEqual(principal.findtext("t:RunLevel", namespaces=ns), "LeastPrivilege")
                self.assertEqual(root.find("t:Actions", ns).get("Context"), principal.get("id"))
                self.assertEqual(field("t:Settings/t:Hidden"), "true")
                self.assertEqual(field("t:Settings/t:RestartOnFailure/t:Interval"), "PT1M")
                self.assertEqual(field("t:Actions/t:Exec/t:WorkingDirectory"), directory)
                expected = winsched._windowless(command)  # pythonw -m agentbridge on Windows
                self.assertEqual(field("t:Actions/t:Exec/t:Command"), expected[0])
                self.assertEqual(field("t:Actions/t:Exec/t:Arguments"), subprocess.list2cmdline([*expected[1:], "--service-log", log_file, "--keep-awake", "always"]))
            return mock.Mock(returncode=0, stdout='"AgentBridge","N/A","Running"', stderr="")
        user = r"LAB&CO\test<user"
        command = [r"C:\Program Files\agentbridge.exe", "bridge"]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(winsched, "_schtasks", side_effect=run), \
                mock.patch.dict(os.environ, USERDOMAIN="LAB&CO", USERNAME="test<user"):
            log_file = os.path.join(directory, "A & B", "bridge.log")
            winsched.install(command, log_file, directory, "always")
            with mock.patch.object(winsched.config, "RUN_DIR", directory):
                with winsched.publish_pid():
                    diag = []
                    try:
                        with open(os.path.join(directory, "bridge.pid"), "rb") as f:
                            diag.append(repr(f.read(31)))
                    except Exception as e:
                        diag.append("read: " + repr(e))
                    try:
                        diag.append("alive=" + repr(winsched._pid_alive(os.getpid())) if os.name == "nt" else "unix")
                    except Exception as e:
                        diag.append("alive: " + repr(e))
                    self.assertEqual(winsched.state(), ("running", os.getpid()), " | ".join(diag))
                    self.assertEqual(winsched._bridge_pid(), os.getpid())
                self.assertIsNone(winsched._bridge_pid())
            winsched.stop()
            winsched.uninstall()
        self.assertEqual([x[0] for x in calls], ["/End", "/Create", "/Run", "/Query", "/Change", "/End", "/End", "/Delete"])

    def test_charger(self):
        kernel = mock.Mock()
        def power(ptr):
            ptr._obj.ACLineStatus = power.ac
            return 1
        kernel.GetSystemPowerStatus.side_effect = power
        power.ac = 1
        winpower._update(kernel, "charger")
        power.ac = 0
        winpower._update(kernel, "charger")
        self.assertEqual(kernel.SetThreadExecutionState.call_args_list, [mock.call(0x80000001), mock.call(0x80000000)])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_real_task(self):
        import uuid
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(winsched, "TASK", "AgentBridge-test-" + uuid.uuid4().hex):
            try:
                marker = os.path.join(directory, "finished")
                winsched.install([sys.executable, "-c", f"open({marker!r}, 'w').close()"], os.path.join(directory, "log"), str(pathlib.Path(__file__).resolve().parent))
                self.assertTrue(winsched.installed())
                winpower.keep_awake("charger")
                deadline = time.monotonic() + 30
                while not os.path.exists(marker) or winsched.running():
                    self.assertLess(time.monotonic(), deadline, "scheduled task did not finish")
                    time.sleep(.1)
            finally:
                winsched.uninstall()
            self.assertFalse(winsched.installed())

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_install_restarts_running_task(self):
        """install() on a running task must end the old process and start a new one (hand test #3, F2)."""
        import uuid
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory, mock.patch.object(winsched, "TASK", "AgentBridge-test-" + uuid.uuid4().hex):
            pids = os.path.join(directory, "pids")
            second = None
            code = f"import os, time; open({pids!r}, 'a').write(str(os.getpid()) + '\\n'); time.sleep(120)"
            def started(count):
                deadline = time.monotonic() + 30
                while True:
                    lines = pathlib.Path(pids).read_text().split() if os.path.exists(pids) else []
                    if len(lines) >= count:
                        return [int(x) for x in lines]
                    self.assertLess(time.monotonic(), deadline, f"task start {count} not seen: {lines}")
                    time.sleep(.1)
            try:
                for _ in range(2):
                    winsched.install([sys.executable, "-c", code], os.path.join(directory, "log"), directory)
                    first = started(1)[0]
                second = started(2)[1]
                self.assertNotEqual(first, second)
                deadline = time.monotonic() + 15
                while winsched._pid_alive(first):
                    self.assertLess(time.monotonic(), deadline, "old process survived the restart")
                    time.sleep(.1)
                self.assertTrue(winsched._pid_alive(second))
            finally:
                winsched.uninstall()
                deadline = time.monotonic() + 10  # the ended task still holds the folder for a moment
                while second and winsched._pid_alive(second) and time.monotonic() < deadline:
                    time.sleep(.1)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_bridge_runs_windowless(self):
        """The service command uses pythonw.exe (no console window; hand test #3, F1) and the bridge
        really starts that way: no stdout/stderr, everything goes to the service log."""
        import socket
        command = winsched._windowless([r"C:\x\agentbridge.exe", "bridge"])
        self.assertEqual(os.path.basename(command[0]).lower(), "pythonw.exe")
        self.assertEqual(command[1:], ["-m", "agentbridge", "bridge"])
        ports = []
        for _ in range(2):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                ports.append(str(s.getsockname()[1]))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            log = os.path.join(directory, "bridge.log")
            env = {**os.environ, "AGENTBRIDGE_HOME": directory, "AB_TRANSPORT": "whatsapp",
                   "AB_HOOK_PORT": ports[0], "AB_PUBLIC_PORT": ports[1]}
            for key in ("AB_RUN_DIR", "AB_DB", "TELEGRAM_BOT_TOKEN"):
                env.pop(key, None)
            process = subprocess.Popen([*command, "--service-log", log, "--keep-awake", "never"], env=env,
                                       cwd=str(pathlib.Path(__file__).resolve().parents[1]),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 30
                text = ""
                while "listening on" not in text:
                    self.assertIsNone(process.poll(), "bridge exited: " + text)
                    self.assertLess(time.monotonic(), deadline, "bridge did not start: " + text)
                    time.sleep(.2)
                    text = pathlib.Path(log).read_text(encoding="utf-8") if os.path.exists(log) else ""
                pid = pathlib.Path(directory, "run", "bridge.pid").read_text().strip()
                self.assertEqual(pid, str(process.pid))
            finally:
                process.kill()
                process.wait(10)


if __name__ == "__main__":
    unittest.main()
