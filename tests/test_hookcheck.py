#!/usr/bin/env python3
"""A phone prompt with no hook event after it (Codex hooks never trusted) -> one warning, with
the fix, on the phone and at the terminal. Run: .venv/bin/python tests/test_hookcheck.py"""
import asyncio, os, sqlite3, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["AGENTBRIDGE_HOME"] = tempfile.mkdtemp(prefix="ab-hookcheck-")
sys.path.insert(0, ROOT)
from agentbridge import bridge
R = []
def check(n, ok, d=""): R.append((n, bool(ok))); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {d!r}"), flush=True)

bridge.DB = sqlite3.connect(":memory:", isolation_level=None); bridge.DB.row_factory = sqlite3.Row
bridge.DB.executescript(bridge.SCHEMA)
bridge.HOOK_CHECK_SECS = 0
SAID, SHOWN, AGENT = [], [], {"p": "codex"}
bridge.say = lambda text, **kw: SAID.append(text)
class T:
    shared_names = staticmethod(lambda: ["p"])
    agent = staticmethod(lambda n: AGENT["p"])
    show_message = staticmethod(lambda n, text: SHOWN.append(text))
bridge.tmuxctl = T

def hook_event(t):
    bridge.DB.execute("insert or replace into sessions values('p', '/x', 'UserPromptSubmit', ?)", (t,))

run = lambda sent: asyncio.run(bridge.check_hooks_heard("p", sent))
sent = time.time(); hook_event(sent + 0.5); run(sent)
check("hooks report: no warning", not SAID, SAID)
sent = time.time() + 100; run(sent)
check("silence: phone warned with the Codex fix", SAID and "/hooks" in SAID[-1] and "trust" in SAID[-1], SAID)
check("terminal told too", SHOWN and "/hooks" in SHOWN[-1], SHOWN)
run(sent)
check("only once per session", len(SAID) == 1, SAID)
hook_event(time.time() + 200); run(time.time() + 150)
check("hooks work again: warning cleared, quiet", len(SAID) == 1)
run(time.time() + 300)
check("...and a later silence warns again", len(SAID) == 2, SAID)
AGENT["p"] = "claude"; bridge.HOOKS_WARNED.clear(); run(time.time() + 400)
check("claude: points at agb logs, not /hooks", "agb logs" in SAID[-1] and "/hooks" not in SAID[-1], SAID[-1])

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
