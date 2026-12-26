#!/usr/bin/env python3
"""An agent that stops without a reply (an error on its screen) is not silence on the phone, and a
start question the phone cannot answer gets no Trust button. No tmux, no network.
Run: .venv/bin/python tests/test_noreply.py"""
import asyncio, os, sys, tempfile, time
from types import SimpleNamespace
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="ab-home-")  # never the real ~/.agentbridge
os.environ.update(AGENTBRIDGE_HOME=HOME, TELEGRAM_BOT_TOKEN="t", AB_NO_REPLY_WAIT="0.05",
                  AGENTBRIDGE_KEYCHAIN_SERVICE="agentbridge-test-none", AB_RUN_DIR=os.path.join(HOME, "run"))
os.environ.pop("AB_DB", None)
sys.path.insert(0, ROOT)
from agentbridge import bridge
RESULTS, SAID = [], []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)


ERROR = "› hello\n\n■ The 'gpt-x' model is not supported when using Codex with a ChatGPT account.\n› Ask Codex\n? for shortcuts"
HOOKS = "Hooks need review\n6 hooks are new or changed.\n› 1. Review hooks\n  2. Trust all and continue\n  3. Continue without trusting"
state, screen, shared = ["idle"], [ERROR], ["one"]
bridge.tmuxctl = SimpleNamespace(state=lambda n: state[0], capture=lambda *a: screen[0], shared_names=lambda: shared,
                                 names=lambda: ["one"], agent=lambda n: "codex", escape=lambda n: None)
bridge.setup()
bridge.say = lambda text, buttons=None, **kw: SAID.append((text, str(buttons)))


async def quiet(prepare=lambda t: None, hook=True):
    """A turn that began a second ago and went quiet -> what the phone was told."""
    began = time.time() - 1
    SAID.clear(); bridge.LAST_STOP.clear(); bridge.INTERRUPTED.clear(); bridge.WORKING.clear(); state[0] = "idle"; shared[:] = ["one"]
    bridge.DB.execute("insert or replace into sessions values('one', '', 'UserPromptSubmit', ?)", (began + .5 if hook else began - 99,))
    prepare(began)
    await bridge.tell_no_reply("one", {"t": began, "done": False})
    return list(SAID)


async def main():
    print("--- stopped without a reply")
    out = await quiet()
    check("the phone gets the error on the screen", len(out) == 1 and "without a reply" in out[0][0] and "not supported" in out[0][0], out)
    check("a reply came: nothing more", not await quiet(lambda t: bridge.LAST_STOP.update(one=time.time())), SAID)
    check("stopped from the phone: nothing more", not await quiet(lambda t: bridge.interrupt("one")), SAID)
    check("a new turn runs already: nothing", not await quiet(lambda t: bridge.WORKING.update(one={})), SAID)
    check("busy again: it was between two steps", not await quiet(lambda t: state.__setitem__(0, "busy")), SAID)
    check("private or gone: nothing", not await quiet(lambda t: shared.clear()), SAID)
    check("its hooks never run: the hooks warning covers it", not await quiet(hook=False), SAID)

    print("--- a start question")
    state[0], screen[0] = "prompt", HOOKS
    SAID.clear(); await bridge.wait_ready("one")
    check("Codex's hook review: shown, no Trust button", len(SAID) == 1 and "Review hooks" in SAID[0][0]
          and "e:one" not in SAID[0][1] and "k:one" in SAID[0][1], SAID)
    screen[0] = "Trust this folder?\n❯ No, exit\n  Yes, I trust this folder"
    SAID.clear(); await bridge.wait_ready("one")
    check("a trust question: with the button", len(SAID) == 1 and "e:one" in SAID[0][1], SAID)

    print("--- file names are not links")
    _, html, plain = bridge.render("[one] 📎 Files changed: hello.py, notes-2.md and 2 more\nToo big: a.zip (1.2 GB)", "note")
    check("names are shown as code, the rest is not", html.count("<code>") == 3 and "<code>hello.py</code>" in html
          and "1.2 GB" in html and html.count("<i>") == html.count("</i>") and "<" not in plain, html)
    check("other notes are untouched", "<code>" not in bridge.render("[one] Active session: a.py", "note")[1])

asyncio.run(main())
bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
