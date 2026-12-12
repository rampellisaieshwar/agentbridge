#!/usr/bin/env python3
"""Masked input (agb pin, token, setup): one * per character, Backspace, Ctrl-U, Ctrl-C,
in a real pseudo-terminal. POSIX only. Run: .venv/bin/python tests/test_masked.py"""
import os, sys, pty, select, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
R = []
def check(n, ok, d=""): R.append((n, bool(ok))); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {d!r}"), flush=True)

CHILD = ("import sys; sys.path.insert(0, %r); from agentbridge import masked\n"
         "try:\n  v = masked.ask('PIN: ')\n  print('GOT[' + v + ']')\n"
         "except KeyboardInterrupt:\n  print('CANCELLED')\n") % ROOT

def run(keys):
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(sys.executable, [sys.executable, "-c", CHILD])
    out = b""
    def read(secs):
        nonlocal out
        end = time.time() + secs
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                try: out += os.read(fd, 1024)
                except OSError: return
    read(1.0)
    for k in keys:
        os.write(fd, k.encode()); read(0.15)
    read(1.0)
    os.waitpid(pid, 0)
    return out.decode("utf-8", "ignore")

o = run(["1", "2", "3", "4", "\r"])
check("each character shows a *", "PIN: ****" in o, o)
check("the PIN itself never shows", "1234" not in o.split("GOT[")[0], o)
check("returns what was typed", "GOT[1234]" in o, o)
check("Enter goes back to the left edge (no staircase)", "****\r\n" in o, o)
o = run(["1", "2", "9", "\x7f", "3", "\r"])
check("Backspace removes a * and the character", "\b \b" in o and "GOT[123]" in o, o)
o = run(["a", "b", "\x15", "4", "8", "2", "6", "\r"])
check("Ctrl-U clears the line", "GOT[4826]" in o, o)
o = run(["1", "\x03"])
check("Ctrl-C cancels", "CANCELLED" in o, o)
o = run(["\r"])
check("empty Enter returns empty", "GOT[]" in o, o)

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
