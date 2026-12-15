"""history.py: past conversations per folder for /new ↩ Resume (Codex and agy from fake databases)."""
import json
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"))


T = os.path.realpath(tempfile.mkdtemp(prefix="ab-hist-"))
PROJ, OTHER = T + "/my proj", T + "/other"
os.makedirs(PROJ); os.makedirs(OTHER)
os.environ["CODEX_HOME"] = T + "/codex"
os.environ["HOME"] = T  # agy reads ~/.gemini/antigravity-cli
os.makedirs(T + "/codex"); os.makedirs(T + "/.gemini/antigravity-cli")
from agentbridge import history, cli  # noqa: E402

db = sqlite3.connect(T + "/codex/state_5.sqlite")
db.execute("create table threads (id text, name text, title text, first_user_message text, updated_at int,"
           " cwd text, archived int, thread_source text, source text)")
rows = [("01a0-0000-0001", "", "Old title", "old msg", 100, PROJ, 0, "user", "cli"),
        ("01a0-0000-0002", "Named one", "t", "m", 300, PROJ, 0, "user", "vscode"),
        ("01a0-0000-0003", "", "", "archived", 400, PROJ, 1, "user", "cli"),
        ("01a0-0000-0004", "", "", "exec run", 500, PROJ, 0, "user", "exec"),
        ("01a0-0000-0005", "", "", "guardian", 600, PROJ, 0, "guardian_review", "cli"),
        ("01a0-0000-0006", "", "elsewhere", "x", 700, OTHER, 0, "user", "cli"),
        ("01a0-0000-0007", "", "", "", 800, PROJ, 0, "user", "cli")]
db.executemany("insert into threads values (?,?,?,?,?,?,?,?,?)", rows); db.commit(); db.close()
c = history.conversations("codex", PROJ)
check("codex: only this folder's interactive, unarchived, non-empty threads, newest first",
      [x["id"] for x in c] == ["01a0-0000-0002", "01a0-0000-0001"], c)
check("codex: thread name beats title", c and c[0]["title"] == "Named one", c)

db = sqlite3.connect(T + "/.gemini/antigravity-cli/conversation_summaries.db")
db.execute("create table conversation_summaries (conversation_id text, title text, preview text,"
           " last_modified_time datetime, workspace_uris text, nesting_depth int, parent_conversation_id text)")
uri = "file://" + PROJ.replace(" ", "%20")
db.executemany("insert into conversation_summaries values (?,?,?,?,?,?,?)", [
    ("aaaaaaaa-1", "", "a preview\nline two", "2026-12-11 09:18:53.162397123+00:00", json.dumps([uri]), 0, ""),
    ("aaaaaaaa-2", "Titled", "p", "2026-12-12 09:00:00+00:00", json.dumps([uri + "/"]), 0, ""),
    ("aaaaaaaa-3", "Sub agent", "p", "2026-12-13 09:00:00+00:00", json.dumps([uri]), 1, "aaaaaaaa-2"),
    ("aaaaaaaa-4", "Other", "p", "2026-12-14 09:00:00+00:00", json.dumps(["file://" + OTHER]), 0, ""),
    ("aaaaaaaa-5", "Broken", "p", "2026-12-14 09:00:00+00:00", "not json", 0, "")])
db.commit(); db.close()
a = history.conversations("agy", PROJ)
check("agy: this folder only (URL-encoded, trailing /), no subagents, newest first",
      [x["id"] for x in a] == ["aaaaaaaa-2", "aaaaaaaa-1"], a)
check("agy: preview used when untitled, on one line", len(a) > 1 and a[1]["title"] == "a preview line two", a)
check("agy: nanosecond times parsed", len(a) > 1 and a[1]["when"] > 1.7e9, a)

print("--- the name the bar shows, for every agent")
check("codex: the bar name is its thread name", history.title_of("codex", "01a0-0000-0002", PROJ) == "Named one")
check("codex: else its title", history.title_of("codex", "01a0-0000-0001", PROJ) == "Old title")
check("agy: the bar name is its title", history.title_of("agy", "aaaaaaaa-2", PROJ) == "Titled")
check("agy: else its preview", history.title_of("agy", "aaaaaaaa-1", PROJ) == "a preview line two")
check("an unknown conversation has no name yet (the bar keeps the session name)",
      history.title_of("codex", "nope-0000", PROJ) == "" and history.title_of("agy", "nope-0000", PROJ) == ""
      and history.title_of("claude", "5e1f2c3d-0000-4000-8000-00000000beef", PROJ) == "")
from agentbridge import hook  # noqa: E402
for where, path in (("Mac/Linux", "/h/.gemini/antigravity-cli/brain/aaaaaaaa-2/.system_generated/logs/t.jsonl"),
                    ("Windows", "C:\\Users\\me\\.gemini\\antigravity-cli\\brain\\aaaaaaaa-2\\logs\\t.jsonl")):
    check(f"agy's hook names its conversation ({where} path)",
          hook.from_agy({"hookEventName": "Stop", "transcriptPath": path}).get("session_id") == "aaaaaaaa-2")
check("agy without a transcript: no conversation id", "session_id" not in hook.from_agy({"hookEventName": "Stop"}))

check("unknown agent or missing data: empty list", history.conversations("gpt", PROJ) == []
      and history.conversations("claude", OTHER) == [])
os.remove(T + "/codex/state_5.sqlite"); open(T + "/codex/state_6.sqlite", "w").write("garbage")
check("codex format surprise: empty list, no error", history.conversations("codex", PROJ) == [])

os.environ["AGENTBRIDGE_HOME"] = T + "/ab"
check("claude resume id -> --resume <id>", cli.agent_argv("claude", "claude", "abcdef12-3")[-2:] == ["--resume", "abcdef12-3"])
check("codex resume id -> codex resume <id> -c ...", cli.agent_argv("codex", "codex", "abcdef12-3")[:3] == ["codex", "resume", "abcdef12-3"])
check("agy resume id -> --conversation <id>", cli.agent_argv("agy", "agy", "abcdef12-3")[-2:] == ["--conversation", "abcdef12-3"])
check("resume True -> continue the last one", cli.agent_argv("codex", "codex", True)[:3] == ["codex", "resume", "--last"])
try:
    cli.agent_argv("claude", "claude", "--dangerously-skip-permissions"); bad = False
except ValueError:
    bad = True
check("an id that looks like a flag is refused", bad)

failed = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed\nfailed: {failed}")
sys.exit(1 if failed else 0)
