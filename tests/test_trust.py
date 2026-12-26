#!/usr/bin/env python3
"""The phone's Trust button picks "Yes" wherever the agent's cursor starts, and never presses Enter
on anything else. Run: .venv/bin/python tests/test_trust.py"""
import os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
os.environ.pop("TMUX", None)
from agentbridge.drivers import screen
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)


def step(text):
    return screen.trust_step(screen._lines(text))


CLAUDE = "Trust this folder?\n/x/proj\nFiles here can run code without asking. Learn more\n{} No, exit\n{} Yes, I trust this folder\nenter to confirm · esc to cancel"
print("--- which key")
check("Claude today: cursor on No -> down", step(CLAUDE.format("❯", " ")) == "down")
check("... cursor on Yes -> Enter", step(CLAUDE.format(" ", "❯")) == "enter")
check("Claude before: numbered, Yes first", step("Do you trust the files in this folder?\n❯ 1. Yes, proceed\n  2. No, exit") == "enter")
check("... cursor on 2. No -> up", step("Do you trust the files in this folder?\n  1. Yes, proceed\n> 2. No, exit") == "up")
check("agy: Yes first", step("Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n  ↑/↓ Navigate · enter Confirm") == "enter")
check("Codex's folder question", step("Do you trust the contents of this directory?\n› 1. Yes, continue\n  2. No, quit") == "enter")
for name, text in {"Codex's hook review (no Yes)": "Hooks need review\n› 1. Review hooks\n  2. Trust all and continue\n  3. Continue without trusting",
                   "a permission prompt": "Do you want to proceed?\n❯ 1. Yes\n  2. No",
                   "an idle input box": "I trust this. Yes\n────────────\n❯ Try something\n────────────", "nothing": ""}.items():
    check(f"not a trust question, no key: {name}", step(text) is None, step(text))
presses = []
check("the menu does not react: Enter is never pressed", not screen.answer_trust(
    lambda: screen._lines(CLAUDE.format("❯", " ")), presses.append) and presses == ["down"], presses)

if sys.platform != "win32" and shutil.which("tmux"):
    print("--- a real menu in a terminal (private tmux server)")
    T = tempfile.mkdtemp(prefix="abt", dir="/tmp"); os.environ["TMUX_TMPDIR"] = T
    from agentbridge.drivers import tmux
    MENU = T + "/menu.py"
    open(MENU, "w").write('''import os, sys, time, tty
at, out = int(sys.argv[1]), sys.argv[2]; tty.setcbreak(0)
while True:
    print("\\033[2J\\033[HTrust this folder?\\n/x/proj\\n" + "\\n".join(("❯ " if i == at else "  ") + o
          for i, o in enumerate(("No, exit", "Yes, I trust this folder"))) + "\\nenter to confirm", flush=True)
    key = os.read(0, 8); time.sleep(0.3)  # slow to redraw
    if key in (b"\\033[A", b"\\033[B", b"\\033OA", b"\\033OB"): at = 1 - at
    if key in (b"\\r", b"\\n"): open(out, "w").write(("no", "yes")[at]); time.sleep(30)
''')
    for start, what in ((0, "No"), (1, "Yes")):
        out = f"{T}/out{start}"
        subprocess.run(["tmux", "new-session", "-d", "-s", f"ab-m{start}", "-x", "100", "-y", "30", sys.executable, MENU, str(start), out], check=True)
        for _ in range(50):
            if "enter to confirm" in tmux.capture(f"m{start}"):
                break
            time.sleep(0.1)
        done = tmux.trust_folder(f"m{start}"); time.sleep(0.6)
        answer = open(out).read() if os.path.exists(out) else None
        check(f"cursor starts on {what}: the answer is yes", done and answer == "yes", (done, answer))
    subprocess.run(["tmux", "kill-server"], capture_output=True); shutil.rmtree(T, ignore_errors=True)

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
