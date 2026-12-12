#!/usr/bin/env python3
"""/new ➕ New folder and the /log screen cleanup, without Telegram: bridge functions with a fake
home folder (nothing is made in the real one). Run: .venv/bin/python tests/test_newfolder.py"""
import os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-home-"))
FAKE_HOME = os.path.realpath(tempfile.mkdtemp(prefix="ab-fakehome-"))
os.environ["HOME"] = FAKE_HOME; os.environ["USERPROFILE"] = FAKE_HOME
sys.path.insert(0, ROOT)
from agentbridge import bridge
R = []
def check(n, ok, d=""): R.append((n, bool(ok))); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {d}"), flush=True)

SAID = []
bridge.say = lambda text, buttons=None, **kw: SAID.append((text, buttons))

os.makedirs(FAKE_HOME + "/work")
check("can make folders inside home", bridge.can_make_folder_in(FAKE_HOME + "/work"))
check("not outside home", not bridge.can_make_folder_in(tempfile.gettempdir()))
check("not in the drive list (Windows '')", not bridge.can_make_folder_in(""))

pid = bridge.new_picker(FAKE_HOME + "/work")
text, rows = bridge.picker_view(pid)
check("New folder button shown", any(b.get("callback_data") == f"f:{pid}:mk" for row in rows for b in row), rows)
toast, start = bridge.picker_tap(pid, "mk")
check("tap asks for the name", toast and start is None and "new folder's name" in SAID[-1][0], SAID[-1:])
check("a name makes the folder and opens it", bridge.take_folder_name("site") and os.path.isdir(FAKE_HOME + "/work/site")
      and "Made" in SAID[-1][0] and "/work/site" in SAID[-1][0] and SAID[-1][1], SAID[-1:])
check("only one name per tap", not bridge.take_folder_name("second") and not os.path.exists(FAKE_HOME + "/work/second"))

for bad in ("../escape", ".hidden", "a/b", " x"):
    bridge.picker_tap(pid, "mk")
    check(f"bad name refused: {bad!r}", bridge.take_folder_name(bad) and "plain name" in SAID[-1][0]
          and not os.path.exists(os.path.join(FAKE_HOME, "work", bad)), SAID[-1:])
check("nothing escaped the folder", not os.path.exists(FAKE_HOME + "/escape"))

bridge.picker_tap(pid, "mk")
check("existing folder: opened, not an error", bridge.take_folder_name("site") and "Already there" in SAID[-1][0], SAID[-1:])
bridge.picker_tap(pid, "mk")
check("a /command cancels (handled normally)", not bridge.take_folder_name("/list") and not bridge.NAME_WAIT)
bridge.picker_tap(pid, "mk"); bridge.NAME_WAIT["t"] = time.time() - bridge.NAME_WAIT_SECS - 1
check("too late: text handled normally", not bridge.take_folder_name("late") and not os.path.exists(FAKE_HOME + "/work/late"))

# ---- /log without border lines -----------------------------------------------------------
screen = "• Done\n\n" + "─" * 40 + "\n" + "─" * 40 + "\n\n› Ask Codex\n" + "─" * 40 + "\n  model · ~/p\n"
check("/log drops border lines and extra blanks", bridge.screen_for_phone(screen) == "• Done\n\n› Ask Codex\n\n  model · ~/p",
      repr(bridge.screen_for_phone(screen)))
check("/log keeps lines with text", bridge.screen_for_phone("a - b\nx = 1") == "a - b\nx = 1")

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
