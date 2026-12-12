#!/usr/bin/env python3
"""Bar OFF -> ON: the pinned board must not stay on "Bridge is off", and the on/off phone note
retries a failed send. No network: Telegram calls are faked. Run: .venv/bin/python tests/test_board.py"""
import os, sys, sqlite3, tempfile
from unittest import mock
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["AGENTBRIDGE_HOME"] = tempfile.mkdtemp(prefix="ab-board-")
sys.path.insert(0, ROOT)
from agentbridge import cli, config, bridge
R = []
def check(n, ok, d=""): R.append((n, bool(ok))); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {d!r}"), flush=True)

conn = sqlite3.connect(config.DB_PATH)
conn.execute("create table if not exists kv(k text primary key, v text)")
live = bridge.board_text([])  # what a running bridge last put on the board
conn.execute("insert or replace into kv values('board_msg_id','16')")
conn.execute("insert or replace into kv values('board_text',?)", (live,)); conn.commit()

calls = []
with mock.patch.object(cli, "paired_chat", return_value="42"), \
     mock.patch.object(cli, "telegram", side_effect=lambda m, **b: calls.append((m, b)) or {"ok": 1}):
    cli.board_off()
stored = conn.execute("select v from kv where k='board_text'").fetchone()[0]
check("OFF edits the pinned board to 'Bridge is off'", calls and calls[0][0] == "editMessageText"
      and "Bridge is off" in calls[0][1]["text"], calls)
check("OFF records the off text", stored == cli.BOARD_OFF, stored)
check("so the restarted bridge sees a change and edits the board back", bridge.board_text([]) != stored)

tries = []
def flaky(method, **body):
    tries.append(method); return None if len(tries) < 3 else {"message_id": 1}
with mock.patch.object(cli, "paired_chat", return_value="42"), mock.patch.object(cli, "telegram", side_effect=flaky), \
     mock.patch.object(cli.time, "sleep"):
    ok = cli.notify("🟢 Bridge is on.")
check("notify retries a failed send", ok and len(tries) == 3, tries)
with mock.patch.object(cli, "paired_chat", return_value="42"), mock.patch.object(cli, "telegram", return_value=None), \
     mock.patch.object(cli.time, "sleep"):
    check("notify reports failure after 3 tries", cli.notify("x") is False)
with mock.patch.object(cli, "paired_chat", return_value=None):
    check("not paired: no send, False", cli.notify("x") is False)

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
