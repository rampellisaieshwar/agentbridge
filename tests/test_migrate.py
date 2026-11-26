#!/usr/bin/env python3
"""agb migrate: old one-folder install -> data folder. Service, Keychain, agy faked. Run: .venv/bin/python tests/test_migrate.py"""
import json, os, sqlite3, sys, tempfile, io, contextlib
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import cli, config, migrate
R = []
def check(n, ok, d=""): R.append(ok); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f" -> {d}"))

old = tempfile.mkdtemp(prefix="ab-old-")
db = sqlite3.connect(old + "/agentbridge.db"); db.execute("pragma journal_mode=wal")
db.execute("create table kv(k text primary key, v text)"); db.execute("insert into kv values('tg_chat','111')"); db.commit()
os.makedirs(old + "/run/turns"); open(old + "/run/hook_token", "w").write("HOOKTOKEN"); open(old + "/run/pin.json", "w").write("{}")
open(old + "/run/hooks.json", "w").write("old"); open(old + "/.env", "w").write("TELEGRAM_BOT_TOKEN=123:abc\n")
os.environ["HOME"] = tempfile.mkdtemp(); os.environ["SHELL"] = "/bin/zsh"
open(os.path.expanduser("~/.zshrc"), "w").write(f'alias claude="{old}/ab claude"\n')
stored = []; calls = []
config.set_token = lambda t: stored.append(t) or "keychain"
cli.require_service = lambda: type("S", (), {"uninstall": staticmethod(lambda: calls.append("stop-old"))})
cli.install_service = lambda: calls.append("start-new")
cli.service_state = lambda: ("running", "42")
cli.agy_plugin_installed = lambda: False
out = io.StringIO()
with contextlib.redirect_stdout(out):
    code = migrate.run(cli, old)
check("migration succeeds", code == 0, out.getvalue()[-300:])
check("pairing kept (database copied, WAL included)",
      sqlite3.connect(config.DB_PATH).execute("select v from kv where k='tg_chat'").fetchone() == ("111",))
check("hook token + PIN copied, old hooks.json not", open(config.RUN_DIR + "/hook_token").read() == "HOOKTOKEN"
      and os.path.exists(config.RUN_DIR + "/pin.json") and not os.path.exists(config.RUN_DIR + "/hooks.json"))
check("token moved to the Keychain, not into config.env", stored == ["123:abc"] and "TELEGRAM_BOT_TOKEN" not in config.read_config())
check("old bridge stopped before the new one starts", calls == ["stop-old", "start-new"], calls)
rc = open(os.path.expanduser("~/.zshrc")).read()
check("alias re-pointed, old one commented out", "# alias claude=" in rc and 'agentbridge claude"' in rc, rc)
check("old folder untouched", os.path.exists(old + "/.env") and os.path.exists(old + "/agentbridge.db"))
with contextlib.redirect_stdout(io.StringIO()):
    check("running it twice is refused", migrate.run(cli, old) == 1)
print(f"\n{sum(R)}/{len(R)} passed"); sys.exit(0 if all(R) else 1)
