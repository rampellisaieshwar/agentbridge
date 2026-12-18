"""Real Telegram bridge, platform terminal driver and installed hook; no agent or bot account needed."""
import http.server
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agentbridge.drivers import terminal

CHAT = {"type": "private", "id": 111}
TOKEN = "123:fake-token"
WAIT = 60
PHONE_TEXT = "hello from the phone"


def fake_agent(settings):
    if not Path.cwd().samefile(os.environ["AB_PROJECT"]):
        raise RuntimeError(f"agent started in the wrong project: {Path.cwd()}")
    handlers = json.loads(Path(settings).read_text())["hooks"]

    def hook(event, **payload):
        command = handlers[event][0]["hooks"][0]["command"]
        result = subprocess.run(command, shell=True, text=True, capture_output=True, check=True,
                                input=json.dumps({"hook_event_name": event, **payload}), timeout=120)
        return json.loads(result.stdout) if result.stdout.strip() else None

    print("─" * 40, "❯", "─" * 40, "? for shortcuts", sep="\n", flush=True)
    for line in sys.stdin:
        # The Windows console line editor can pass the driver's clear-line keystroke through.
        prompt = line.strip().lstrip("\x15")
        print("RECEIVED " + prompt, flush=True)
        hook("UserPromptSubmit", prompt=prompt)
        allow = hook("PermissionRequest", tool_name="Bash", tool_input={"command": "echo approval-probe"})
        command = "Remove-Item -Recurse -Force x" if os.name == "nt" else "rm -rf x"
        tool = "PowerShell" if os.name == "nt" else "Bash"
        deny = hook("PreToolUse", tool_name=tool, tool_input={"command": command})
        Path("results.tmp").write_text(json.dumps([allow, deny]), encoding="utf-8")
        os.replace("results.tmp", "results.json")


class Bot(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prefix = f"/bot{TOKEN}/"
        if not self.path.startswith(prefix):
            return self.send_error(404)
        method = self.path[len(prefix):]
        result = True
        if method == "getUpdates":
            try:
                result = [self.server.updates.get(timeout=.25)]
            except queue.Empty:
                result = []
        elif method == "sendMessage":
            with self.server.lock:
                mid = len(self.server.messages) + 1
                self.server.messages.append(dict(body, message_id=mid))
            result = {"message_id": mid}
        elif method == "createForumTopic":  # threads are on by default: answer as Telegram does
            with self.server.lock:
                self.server.threads += 1
                result = {"message_thread_id": 1000 + self.server.threads, "name": body["name"]}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "result": result}).encode())

    def log_message(self, *args):
        pass


def agent_argv(project, settings):
    python = Path(sys.executable)
    if os.name != "nt":
        # tmux admits input only when the foreground executable is named claude.
        # On framework builds, bin/python re-execs the Python.app executable.
        app = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
        python = project / "claude"
        shutil.copy2(app if app.exists() else sys.executable, python)
        if sys.platform == "darwin":
            subprocess.run(["codesign", "--force", "-s", "-", python], check=True)
    return [str(python), str(Path(__file__).resolve()), "--fake-agent", settings]


class BridgeE2E(unittest.TestCase):
    def test_phone_turn(self):
        temp = tempfile.TemporaryDirectory(prefix="ab-f2-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        project = root / "fake project"
        project.mkdir()
        run = root / "home" / "run"
        bot = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Bot)
        self.addCleanup(bot.server_close)
        bot.updates = queue.Queue()
        bot.messages = []
        bot.threads = 0
        bot.lock = threading.Lock()
        thread = threading.Thread(target=bot.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(bot.shutdown)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            hook_port = sock.getsockname()[1]
        env = patch.dict(os.environ, {
            "AGENTBRIDGE_HOME": str(run.parent), "AB_RUN_DIR": str(run), "AB_DB": str(root / "db"),
            "TMUX_TMPDIR": str(root), "ABHOST_DIR": str(root / "sessions"),
            "AB_TRANSPORT": "telegram", "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "",
            "AB_TG_BASE": f"http://127.0.0.1:{bot.server_port}", "AB_TG_POLL": "1",
            "AB_HOOK_PORT": str(hook_port),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TMUX", None)
        # Render in a fresh process just like the launcher (config paths are bound at import).
        settings = subprocess.check_output([sys.executable, "-c",
            "from agentbridge.cli import render_hooks; print(render_hooks())"], cwd=ROOT, text=True).strip()
        log = root / "bridge.log"
        with log.open("wb") as output:
            bridge = subprocess.Popen([sys.executable, "-m", "agentbridge.bridge"], cwd=ROOT,
                                      stdout=output, stderr=subprocess.STDOUT)

        def stop_bridge():
            bridge.terminate()
            try:
                bridge.wait(timeout=15)
            except subprocess.TimeoutExpired:
                bridge.kill()
                bridge.wait()
                raise

        self.addCleanup(stop_bridge)
        name = f"f2-{os.getpid()}"

        def wait_for(description, probe):
            deadline = time.monotonic() + WAIT
            error = project / "agent-error.txt"
            while bridge.poll() is None and time.monotonic() < deadline:
                if error.exists():
                    self.fail(error.read_text(encoding="utf-8"))
                result = probe()
                if result:
                    return result
                time.sleep(.2)
            self.fail(f"Waiting for {description}\nScreen: {terminal.capture(name)!r}\n"
                      f"Bridge: {log.read_text(errors='replace')}")

        update_id = 0

        def push(**update):
            nonlocal update_id
            update_id += 1
            bot.updates.put(dict(update, update_id=update_id))

        def message(text):
            push(message={"message_id": update_id + 1, "date": int(time.time()), "chat": CHAT, "text": text})

        def received(text):
            def find():
                with bot.lock:
                    return next((m for m in bot.messages if text in m["text"]
                                 and str(m["chat_id"]) == str(CHAT["id"])), None)
            return wait_for(text, find)

        code = run / "pair_code"
        message("/pair " + wait_for("pair code", lambda: code.exists() and code.read_text().strip()))
        received("Paired.")
        agent_env = {"AGENTBRIDGE_SESSION": name, "AB_PROJECT": str(project), "AB_AGENT": "claude"}
        if os.name != "nt":
            agent_env["PYTHONHOME"] = sys.base_prefix
            if sys.platform == "darwin":
                agent_env["DYLD_LIBRARY_PATH"] = sysconfig.get_config_var("LIBDIR")
        def stop_session():
            terminal.kill(name)
            self.assertFalse(terminal.alive(name), "session still running after kill")

        self.addCleanup(stop_session)
        self.assertIsNone(terminal.new_session(name, str(project), agent_env, agent_argv(project, settings)))
        wait_for("idle prompt", lambda: terminal.state(name) == "idle")
        message("/list")
        received(f"{name} · claude · idle")
        message(PHONE_TEXT)
        wait_for("agent echo", lambda: "RECEIVED " + PHONE_TEXT in terminal.capture(name))

        approval = received("echo approval-probe")
        allow, deny = approval["reply_markup"]["inline_keyboard"][0]
        self.assertIn("Allow", allow["text"])
        self.assertRegex(allow["callback_data"], r"^y:[0-9a-f]{4}$")
        self.assertIn("Deny", deny["text"])
        self.assertEqual(deny["callback_data"], "n:" + allow["callback_data"][2:])
        push(callback_query={"id": "f2-tap", "from": {"id": CHAT["id"]}, "data": allow["callback_data"],
                             "message": {"message_id": approval["message_id"], "chat": CHAT, "text": approval["text"]}})
        results = project / "results.json"
        wait_for("hook decisions", results.exists)
        allowed, denied = (r["hookSpecificOutput"] for r in json.loads(results.read_text()))
        self.assertEqual(allowed, {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}})
        self.assertEqual((run / "turns" / name).read_text(), "remote")
        self.assertEqual(denied["hookEventName"], "PreToolUse")
        self.assertEqual(denied["permissionDecision"], "deny")
        self.assertIn("recursive delete", denied["permissionDecisionReason"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fake-agent"]:
        try:
            fake_agent(sys.argv[2])
        except Exception:
            import traceback
            (Path(os.environ["AB_PROJECT"]) / "agent-error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            raise
    else:
        unittest.main()
