#!/usr/bin/env python3
"""setup wizard: alias editing and a full run with the outside world faked. Run: .venv/bin/python tests/test_setup.py"""
import builtins, io, os, sqlite3, sys, tempfile, contextlib
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import cli, config, setup_wizard as W
R = []
def check(n, ok, d=""): R.append(ok); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f" -> {d}"))

rc = tempfile.mktemp()
open(rc, "w").write('export X=1\nalias claude="$HOME/old/ab claude"\nalias ll="ls -l"\n')
lines = ['alias claude="/opt/bin/agentbridge claude"', 'alias codex="/opt/bin/agentbridge codex"']
W.install_aliases(lines, rc); text = open(rc).read()
check("aliases added, old claude alias commented out, others kept",
      all(l in text for l in lines) and '# alias claude="$HOME/old/ab claude"' in text and 'alias ll="ls -l"' in text, text)
check("backup kept", os.path.exists(rc + ".agentbridge-backup"))
check("running again changes nothing", W.install_aliases(lines, rc) == "already there" and open(rc).read() == text)

# full run: every outside effect faked
answers = iter(["y", "n", "n"])            # aliases yes, PIN no, voice no
builtins.input = lambda *_: next(answers)
W.secret = lambda *_: "123:token"
W.check_machine = lambda: ["claude", "codex"]
cli.check_token = lambda t: None if t != "123:token" else "TestBot"
cli.save_token = lambda t: ("TestBot", "keychain") if t == "123:token" else (None, None)
cli.install_service = lambda: None
cli.service_state = lambda: ("running", "1")
sent = []; cli.notify = lambda text: sent.append(text) or True
os.environ["SHELL"] = "/bin/zsh"; os.environ["HOME"] = tempfile.mkdtemp()
db = sqlite3.connect(config.DB_PATH); db.execute("create table if not exists kv(k text primary key, v text)")
db.execute("insert or replace into kv values('tg_chat','111')"); db.commit()
out = io.StringIO()
with contextlib.redirect_stdout(out):
    code = W.run(cli)
log = out.getvalue()
check("wizard completes", code == 0, log[-400:])
check("pairing detected", "Already paired" in log)
check("aliases written to ~/.zshrc", "agentbridge" in open(os.path.expanduser("~/.zshrc")).read())
check("PIN and voice skipped when declined", "PIN" in log and not os.path.exists(os.path.join(config.RUN_DIR, "pin.json"))
      and not os.path.exists(os.path.join(config.RUN_DIR, "voice.json")))
check("test message sent to the phone", sent and "set up" in sent[0])
print(f"\n{sum(R)}/{len(R)} passed")
sys.exit(0 if all(R) else 1)
