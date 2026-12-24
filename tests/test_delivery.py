#!/usr/bin/env python3
"""A message that could not be typed into the session is never reported as sent, and a queued one
is never lost. No tmux, no network: the terminal is a stand-in.
Run: .venv/bin/python tests/test_delivery.py"""
import asyncio, os, subprocess, sys, tempfile
from types import SimpleNamespace
from unittest.mock import patch
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="ab-home-")  # never the real ~/.agentbridge
os.environ.update(AGENTBRIDGE_HOME=HOME, TELEGRAM_BOT_TOKEN="t", AB_TRANSPORT="telegram",
                  AGENTBRIDGE_KEYCHAIN_SERVICE="agentbridge-test-none", AB_RUN_DIR=os.path.join(HOME, "run"))
os.environ.pop("AB_DB", None)
sys.path.insert(0, ROOT)
from agentbridge import bridge
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)


typed, broken, states = [], [False], {"one": "idle"}


def send_text(name, text):
    if broken[0]:
        raise OSError("the terminal did not take the keys")
    typed.append((name, text))


bridge.tmuxctl = SimpleNamespace(
    send_text=send_text, state=lambda n: states.get(n, "gone"), is_private=lambda n: False, agent=lambda n: "claude",
    names=lambda: list(states), shared_names=lambda: list(states), capture=lambda *a: "", mode=lambda n: "auto",
    attached=lambda n: True)
bridge.setup()
DB = bridge.DB


def queued():
    return [r["body"] for r in DB.execute("select body from queued order by id")]


def said(start):
    return [(r["body"], r["buttons"] or "") for r in DB.execute("select body, buttons from outbox where id > ? order by id", (start,))]


def last_id():
    return DB.execute("select coalesce(max(id), 0) from outbox").fetchone()[0]


async def main():
    print("--- a queued message leaves the queue only once it is typed")
    bridge.queue_message("one", "first"); bridge.queue_message("one", "second")
    broken[0] = True; n = last_id()
    await bridge.deliver_queued("one", 0)
    out = said(n)
    check("typing fails: the message is still queued, nothing was typed", queued() == ["first", "second"] and not typed, (queued(), typed))
    kept = next((o for o in out if "did not go in" in o[0]), None)
    check("the phone is told it is kept, with its text and Try again / Drop it",
          kept and "first" in kept[0] and '"qd:' in kept[1] and '"qx:' in kept[1], out)
    check("... and is never told it was sent", bridge.WORKING.get("one") is None and not any("Delivered" in o[0] for o in out), out)
    first = DB.execute("select id from queued order by id limit 1").fetchone()["id"]
    states["one"] = "busy"
    check("Try again while the agent is busy: says so, keeps it", "busy" in await bridge.queued_tap("qd", first) and queued() == ["first", "second"])
    states["one"] = "idle"; broken[0] = False
    toast = await bridge.queued_tap("qd", first); await asyncio.sleep(0.3)
    check("Try again when it works: typed once, gone from the queue", toast == "Trying again." and typed == [("one", "first")]
          and queued() == ["second"], (toast, typed, queued()))
    check("Try again on a message that already went: nothing typed twice",
          "no longer waiting" in await bridge.queued_tap("qd", first) and len(typed) == 1, typed)
    await bridge.deliver_queued("one", 0)
    check("the next one goes after it, in order", typed == [("one", "first"), ("one", "second")] and not queued(), (typed, queued()))
    bridge.queue_message("one", "unwanted"); row = DB.execute("select id from queued").fetchone()["id"]
    check("Drop it removes it without typing", await bridge.queued_tap("qx", row) == "Dropped." and not queued() and len(typed) == 2)
    bridge.queue_message("one", "a"); typed.clear()
    await asyncio.gather(bridge.deliver_queued("one", 0), bridge.deliver_queued("one", 0))
    check("two deliveries at the same moment type it once", typed == [("one", "a")] and not queued(), (typed, queued()))
    bridge.finish_working("one") if hasattr(bridge, "finish_working") else None

    print("--- a direct send that fails is not reported as sent")
    broken[0] = True; n = last_id()
    result = await bridge.send_prompt("one", "hello", "Sent.")
    check("send_prompt does not return True and says the send is unconfirmed", result is not True
          and any("Could not confirm the send" in o[0] for o in said(n)), (result, said(n)))
    broken[0] = False

    if sys.platform != "win32":
        print("--- the tmux driver stops at the first step tmux refuses")
        from agentbridge.drivers import tmux

        def refuse_from(step):
            calls = []

            def fake(*args):
                calls.append(args)
                return subprocess.CompletedProcess(args, 1 if len(calls) >= step else 0, "", "can't find pane")
            return calls, fake
        for step, what, never in ((1, "the clear", ("-l", "Enter")), (2, "the text", ("Enter",)), (3, "Enter", ())):
            calls, fake = refuse_from(step)
            with patch.object(tmux, "input_lines", return_value=0), patch.object(tmux, "tmux", fake), patch.object(tmux.time, "sleep"):
                try:
                    tmux.send_text("x", "hi"); raised = False
                except OSError:
                    raised = True
            keys = [a for c in calls for a in c]
            check(f"tmux refuses {what}: an error, and nothing is typed after it",
                  raised and len(calls) == step and not any(k in keys for k in never), calls)
        calls, fake = refuse_from(99)
        with patch.object(tmux, "input_lines", return_value=0), patch.object(tmux, "tmux", fake), patch.object(tmux.time, "sleep"):
            tmux.send_text("x", "hi")
        check("all three steps accepted: clear, text, Enter, in that order",
              [c[3:] for c in calls] == [("C-u",), ("-l", "--", "hi"), ("Enter",)], calls)

asyncio.run(main())
bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
