#!/usr/bin/env python3
"""agb pin: first set; change/remove need the current PIN; --reset for a forgotten one; the phone
is told every time. Run: .venv/bin/python tests/test_pin.py"""
import io, os, sys, tempfile
from unittest import mock
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["AGENTBRIDGE_HOME"] = tempfile.mkdtemp(prefix="ab-pin-")
sys.path.insert(0, ROOT)
from agentbridge import cli, masked, policy
R = []
def check(n, ok, d=""): R.append((n, bool(ok))); print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {d!r}"), flush=True)
os.makedirs(cli.RUN_DIR, exist_ok=True)
SENT = []

def pin(typed, args=None, answer="y"):
    """Run agb pin with these answers at the masked prompts. Returns (exit message or None, output)."""
    a = type("A", (), {"clear": False, "reset": False, **(args or {})})()
    out = io.StringIO()
    with mock.patch.object(masked, "ask", side_effect=list(typed)), mock.patch("builtins.input", return_value=answer), \
         mock.patch.object(cli, "notify", side_effect=lambda t: SENT.append(t) or True), mock.patch("sys.stdout", out):
        try:
            cli.cmd_pin(a); return None, out.getvalue()
        except SystemExit as e:
            return str(e.code), out.getvalue()

err, out = pin(["1111", "1111"])
check("first PIN: set without asking for an old one", err is None and policy.pin_ok(cli.RUN_DIR, "1111"), (err, out))
check("phone told it was set", SENT and "PIN was set" in SENT[-1], SENT)

err, out = pin(["9999", "8888", "7777"])
check("change with a wrong current PIN x3: refused", err and "--reset" in err and policy.pin_ok(cli.RUN_DIR, "1111"), (err, out))
check("says how many tries are left", "2 tries left" in out and "1 try left" in out, out)
n = len(SENT)
err, out = pin(["1111", "2222", "2222"])
check("change with the current PIN: works", err is None and policy.pin_ok(cli.RUN_DIR, "2222"), (err, out))
check("phone told it was changed", len(SENT) == n + 1 and "changed" in SENT[-1], SENT)
err, out = pin(["0000", "2222", "3333", "3333"])
check("a wrong try, then the right one: works", err is None and policy.pin_ok(cli.RUN_DIR, "3333"), (err, out))

err, out = pin(["4444", "4444"], {"reset": True}, answer="n")
check("--reset, answer no: unchanged", err == "PIN not changed." and policy.pin_ok(cli.RUN_DIR, "3333"), (err, out))
err, out = pin(["4444", "4444"], {"reset": True})
check("--reset: new PIN without the old one", err is None and policy.pin_ok(cli.RUN_DIR, "4444"), (err, out))
check("phone told it was reset", "reset (without the old PIN)" in SENT[-1], SENT[-1])

err, out = pin(["1", "2", "3"], {"clear": True})
check("--clear needs the current PIN", err and os.path.exists(policy.pin_path(cli.RUN_DIR)), (err, out))
err, out = pin(["4444"], {"clear": True})
check("--clear with the current PIN: removed", err is None and not os.path.exists(policy.pin_path(cli.RUN_DIR)), (err, out))
check("phone told it was removed", "removed" in SENT[-1], SENT[-1])

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
