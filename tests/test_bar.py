#!/usr/bin/env python3
"""The tmux status bar of a bridged session, drawn by a real tmux client on a private tmux server
(never the user's sessions): public (green) / private (red) switch, the name in the middle.
Run: .venv/bin/python tests/test_bar.py"""
import os, re, shutil, subprocess, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbridge.drivers import tmux as t
R = []


def check(name, ok, detail=""):
    R.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


if os.name != "posix" or not shutil.which("tmux"):
    print("SKIP: needs tmux on macOS/Linux"); sys.exit(0)

INNER, OUTER = f"abbarin{os.getpid()}", f"abbarout{os.getpid()}"
real = t.tmux
t.tmux = lambda *a: real("-L", INNER, *a) if a and a[0] != "-V" else real(*a)
GREEN_BG, RED_BG = "108;191;132", "217;83;79"


def bar(cols):
    """The bar as a terminal shows it: (plain text, the same with colour codes)."""
    subprocess.run([t.TMUX_BIN, "-L", OUTER, "kill-server"], capture_output=True)
    subprocess.run([t.TMUX_BIN, "-L", OUTER, "new-session", "-d", "-s", "o", "-x", str(cols), "-y", "6",
                    f"env -u TMUX {t.TMUX_BIN} -L {INNER} attach -t ab-winit"])
    subprocess.run([t.TMUX_BIN, "-L", OUTER, "set", "-g", "status", "off"])
    time.sleep(1.2)
    coloured = subprocess.run([t.TMUX_BIN, "-L", OUTER, "capture-pane", "-p", "-e", "-t", "o"],
                              capture_output=True, text=True).stdout.rstrip("\n").splitlines()[-1]
    return re.sub(r"\x1b\[[0-9;]*m", "", coloured), coloured


def colour_of(word, coloured):
    codes = re.findall(r"\x1b\[([0-9;]*)m", coloured[:coloured.rfind(word)])
    last = codes[-1] if codes else ""
    return "green" if GREEN_BG in last else "red" if RED_BG in last else last


try:
    real("-L", INNER, "new-session", "-d", "-s", "ab-winit", "-x", "100", "-y", "6", "sleep 120")
    real("-L", INNER, "new-session", "-d", "-s", "ab-winit-2", "-x", "100", "-y", "6", "sleep 120")
    for name, agent in (("winit", "claude"), ("winit-2", "codex")):
        t.set_folder(name, "/Users/me/Downloads/WINIT"); t.set_agent(name, agent)
    t.style_session("winit-2", True)
    t.set_private("winit", False); t.style_session("winit", True)
    plain, coloured = bar(100)
    check("left: the folder as on disk, then the agent; no ab- name", plain.startswith(" WINIT  claude ")
          and "ab-winit" not in plain, plain)
    second = real("-L", INNER, "display-message", "-p", "-t", "=ab-winit-2:", "#{T:status-left}").stdout
    check("a 2nd session in the same folder shows the same folder (the middle tells them apart)",
          __import__("re").sub(r"#\[[^\]]*\]", "", second).split() == ["WINIT", "codex"] and "winit-2" in
          real("-L", INNER, "show-options", "-v", "-t", "=ab-winit-2:", "window-status-current-format").stdout, second)
    check("before the conversation has a name, the middle shows the session's", "▸ winit " in plain, plain)
    t.set_conv_name("winit", "Read the work #1")
    named, _ = bar(100)
    check("once it has one, the conversation's name is in the middle (# shown as is)",
          "▸ Read the work #1 " in named and 30 < named.index("▸") < 60, named)
    check("shared session: switch says public, in green", plain.rstrip().endswith("public")
          and colour_of("public", coloured) == "green", plain)
    check("the name sits in the middle, as the phone shows it", "▸ winit" in plain
          and 30 < plain.index("▸ winit") < 60, plain)
    t.set_limit("winit", "week 96% · resets Wed 16 Dec 20:30", "high")
    t.set_conv_name("winit", "hi")
    t.toggle_limit("winit")
    expanded, _ = bar(80)
    check("at 80 columns the title follows the complete reset time",
          "20:30" in expanded and expanded.find("▸ hi") > expanded.find("20:30")
          and expanded.rstrip().endswith("public"), expanded)
    t.toggle_limit("winit")
    collapsed, _ = bar(80)
    check("click again hides usage and keeps the title", "week" not in collapsed and "▸ hi" in collapsed)
    t.set_update("winit", "0.4.11")
    wide, coloured = bar(100)
    check("a newer version is shown left of ON, in amber", re.search(r"↑ update 0\.4\.11\s+ON\s+OFF\s+public", wide)
          and "240;180;41" in coloured[:coloured.rfind("ON")] and wide.rstrip().endswith("public"), wide)
    check("... it is its own click range", "range=user|update" in
          real("-L", INNER, "show-options", "-v", "-t", "=ab-winit:", "@ab_update").stdout)
    narrow, _ = bar(80)
    check("at 80 columns the switches are still all there with it", "update 0.4.11" in narrow
          and narrow.rstrip().endswith("public") and " ON " in narrow and " OFF " in narrow, narrow)
    t.set_update("winit", "")
    print("BAR 100:", wide); print("BAR  80:", narrow)
    gone, _ = bar(100)
    check("once updated the bar stops saying it and the switches are where they were",
          "update" not in gone and gone.rstrip().rfind("public") == plain.rstrip().rfind("public"), gone)
    switch_at = plain.rstrip().rfind("public")
    t.set_private("winit", True); t.style_session("winit", True)
    plain, coloured = bar(100)
    check("private session: switch says private, in red", plain.rstrip().endswith("private")
          and colour_of("private", coloured) == "red", plain)
    check("the switch does not move when clicked", plain.rstrip().rfind("private") + len("private")
          == switch_at + len("public"), plain)
    t.tmux("set-option", "-u", "-t", t.pane("winit"), "@ab_conv")
    t.set_private("winit", False); t.style_session("winit", False)
    plain, coloured = bar(70)
    check("bridge OFF, narrow terminal: still public/green, name still there",
          "▸ winit" in plain and colour_of("public", coloured) == "green" and plain.rstrip().endswith("public"), plain)
finally:
    subprocess.run([t.TMUX_BIN, "-L", OUTER, "kill-server"], capture_output=True)
    real("-L", INNER, "kill-server")

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
