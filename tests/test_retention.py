#!/usr/bin/env python3
"""What was sent to the phone is deleted from the database after a week. No bridge, no network.
Run: .venv/bin/python tests/test_retention.py"""
import os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="ab-home-")  # never the real ~/.agentbridge
os.environ.update(AGENTBRIDGE_HOME=HOME, TELEGRAM_BOT_TOKEN="t", AGENTBRIDGE_KEYCHAIN_SERVICE="agentbridge-test-none")
for name in ("AB_RUN_DIR", "AB_DB"):
    os.environ.pop(name, None)
sys.path.insert(0, ROOT)
from agentbridge import bridge
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)


def count(table, where="1"):
    return bridge.DB.execute(f"select count(*) from {table} where {where}").fetchone()[0]


bridge.setup()
DB, now = bridge.DB, time.time()
old, new = now - 8 * 86400, now - 6 * 86400
SECRET = "the-reply-text-that-must-not-stay"
for created, status in ((old, "sent"), (old, "failed"), (old, "queued"), (new, "sent"), (None, "sent")):
    DB.execute("insert into outbox(body, status, created) values(?,?,?)", (f"{SECRET} {status}", status, created))
for t in (old, new):
    DB.execute("insert into events(t, session, event, detail) values(?,?,?,?)", (t, "s", "Stop", SECRET))
    DB.execute("insert into pages values(?,?,?,?)", (f"p{t}", "h", SECRET, t))
for approval, created, status in (("aaaa", old, "allowed"), ("bbbb", old, "pending"), ("cccc", new, "denied")):
    DB.execute("insert into approvals(id, session, tool, digest, expires, status, created) values(?,?,?,?,?,?,?)",
               (approval, "s", "Bash", "d", created + 600, status, created))
    DB.execute("insert into cards values(?,?,?,1)", (hash(approval) % 10 ** 6, approval, SECRET))
check("deleted rows are overwritten on disk (secure_delete)", DB.execute("pragma secure_delete").fetchone()[0] == 1)

bridge.purge_history()
check("sent and failed messages older than a week are deleted", count("outbox") == 2, count("outbox"))
check("a message still queued is kept whatever its age", count("outbox", "status='queued'") == 1)
check("a message sent 6 days ago is kept", count("outbox", "status='sent'") == 1)
check("hook events older than a week are deleted", count("events") == 1, count("events"))
check("reply pages older than a week are deleted", count("pages") == 1, count("pages"))
check("answered approvals and their cards older than a week are deleted",
      {r[0] for r in DB.execute("select id from approvals")} == {"bbbb", "cccc"}
      and {r[0] for r in DB.execute("select approval from cards")} == {"bbbb", "cccc"})
bridge.purge_history()
check("running it again changes nothing", count("outbox") == 2 and count("events") == 1)

DB.execute("pragma wal_checkpoint(truncate)")
DB.execute("insert into outbox(body, status, created) values(?,?,?)", ("GONE-" + SECRET, "sent", old))
DB.execute("insert into outbox(body, status, created) values(?,?,?)", ("GONE-" + SECRET, "sent", old))  # still in the -wal
bridge.purge_history()
for path in (bridge.DB_PATH, bridge.DB_PATH + "-wal"):
    with open(path, "rb") as f:
        check(f"the deleted text is no longer in {os.path.basename(path)}", b"GONE-" not in f.read())

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
