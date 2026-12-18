#!/usr/bin/env python3
"""Block list only for turns started from the phone. Real hook.py, no bridge needed.
Run: .venv/bin/python tests/test_origin.py"""
import unittest.mock
import json, os, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", __import__("tempfile").mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import policy
RUN = tempfile.mkdtemp(prefix="ab-origin-")
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)


def hook(payload, agent="claude", session="s1"):
    env = {**os.environ, "AB_AGENT": agent, "AGENTBRIDGE_SESSION": session, "AB_PROJECT": "/Users/x/proj",
           "AB_RUN_DIR": RUN, "AB_HOOK_PORT": "1"}
    return subprocess.run([ROOT + "/.venv/bin/agentbridge-hook"], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=20).stdout.strip()


RM = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}}
PUSH = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git push origin main"}}
BRIDGE_EDIT = {"hook_event_name": "PreToolUse", "tool_name": "Edit",
               "tool_input": {"file_path": ROOT + "/agentbridge/bridge.py"}}
PROMPT = {"hook_event_name": "UserPromptSubmit", "prompt": "do it"}
denied = lambda out: "deny" in out

print("--- claude / codex")
check("no turn recorded yet -> treated as phone, rm -rf blocked", denied(hook(RM)))
hook(PROMPT)  # typed at the Mac: no marker from the bridge
check("typed at the Mac -> rm -rf allowed", hook(RM) == "")
check("typed at the Mac -> git push allowed", hook(PUSH) == "")
check("typed at the Mac -> editing the bridge allowed", hook(BRIDGE_EDIT) == "")
policy.mark_remote(RUN, "s1", "do it")
hook(PROMPT)  # the bridge typed it
check("sent from the phone -> rm -rf blocked", denied(hook(RM)))
check("sent from the phone -> git push blocked", denied(hook(PUSH)))
check("sent from the phone -> editing the bridge blocked", denied(hook(BRIDGE_EDIT)))
check("phone marker used up: next Mac prompt is local again", (hook(PROMPT), hook(RM))[1] == "")
m = os.path.join(RUN, "remote", "s1"); policy.mark_remote(RUN, "s1", "x")
d = json.load(open(m)); d["t"] -= 600; json.dump(d, open(m, "w"))
hook(PROMPT)
check("stale phone marker (10 min old) does not taint a Mac prompt", hook(RM) == "")
check("sessions are independent", denied(hook(RM, session="other")))

print("--- a phone message that waited in a busy agent's queue")
def age_marker(session, seconds):
    m = os.path.join(RUN, "remote", session); d = json.load(open(m)); d["t"] -= seconds; json.dump(d, open(m, "w"))
LATE = {"hook_event_name": "UserPromptSubmit", "prompt": "push  the repo\nnow"}
hook(PROMPT, session="q1")  # a turn typed at the Mac is running
check("queue: the Mac turn is local", hook(RM, session="q1") == "")
policy.mark_remote(RUN, "q1", "push the repo now")
check("queue: from the moment the phone message is typed, the running turn is the phone's",
      denied(hook(PUSH, session="q1")))
age_marker("q1", 900); hook(LATE, session="q1")  # the agent gets to it 15 minutes later
check("queue: picked up 15 min later -> still the phone's turn, git push blocked", denied(hook(PUSH, session="q1")))
check("queue: its marker is used up, the next Mac prompt is local", (hook(PROMPT, session="q1"), hook(RM, session="q1"))[1] == "")
policy.mark_remote(RUN, "q1", "push the repo now"); age_marker("q1", 900)
hook(PROMPT, session="q1")  # the person types something else at the Mac first
check("queue: a different prompt typed at the Mac meanwhile is local", hook(RM, session="q1") == "")
hook(LATE, session="q1")
check("queue: the waiting phone message is still recognised after it", denied(hook(PUSH, session="q1")))
policy.mark_remote(RUN, "q1", "push the repo now"); age_marker("q1", 900)
hook({"hook_event_name": "UserPromptSubmit", "prompt": "fix the test\npush the repo now"}, session="q1")
check("queue: phone message joined with another prompt -> the phone's turn", denied(hook(PUSH, session="q1")))
policy.mark_remote(RUN, "q1", "push the repo now"); age_marker("q1", 900)
hook({"hook_event_name": "UserPromptSubmit"}, session="q1")
check("queue: prompt hook without the text + a waiting phone message -> the phone's turn", denied(hook(PUSH, session="q1")))
policy.mark_remote(RUN, "q1", "do it"); age_marker("q1", 13 * 3600)
hook(PROMPT, session="q1")
check("queue: a marker left over for 13 hours is dropped, the same words typed at the Mac are local",
      hook(RM, session="q1") == "" and not os.path.exists(os.path.join(RUN, "remote", "q1")))

print("--- agy (no prompt hook: uses the prompt carried by each tool call)")
def agy(cmd, last):
    return hook({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                 "lastUserInput": last, "cwd": "/Users/x/proj"}, agent="agy", session="a1")
check("agy typed at the Mac -> rm -rf allowed (no output)", agy("rm -rf build", "clean up") == "")
policy.mark_remote(RUN, "a1", "clean   up\nplease")
check("agy prompt from the phone -> rm -rf blocked", denied(agy("rm -rf build", "clean up please")))
m = os.path.join(RUN, "remote", "a1"); d = json.load(open(m)); d["t"] -= 600; json.dump(d, open(m, "w"))
check("agy: same phone prompt still running 10 min later -> still blocked", denied(agy("rm -rf build", "clean up please")))
check("agy: a different prompt typed at the Mac -> allowed", agy("rm -rf build", "something else") == "")

print("--- hook input is UTF-8 even when the console code page is not (Windows cp1252)")
import http.server, threading
GOT = []
class Catch(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        GOT.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", 0), Catch); threading.Thread(target=srv.serve_forever, daemon=True).start()
open(os.path.join(RUN, "hook_token"), "w").write("t")
text = "1.3\u20131.5 \u00b0C and CO\u2082"
env = {**os.environ, "AB_AGENT": "claude", "AGENTBRIDGE_SESSION": "u1", "AB_PROJECT": "/x", "AB_RUN_DIR": RUN,
       "AB_HOOK_PORT": str(srv.server_address[1]), "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
subprocess.run([ROOT + "/.venv/bin/agentbridge-hook"], env=env, timeout=20, capture_output=True,
               input=json.dumps({"hook_event_name": "Stop", "last_assistant_message": text}, ensure_ascii=False).encode("utf-8"))
srv.shutdown()
sent = json.dumps(GOT, ensure_ascii=False)
check("Stop reply with \u2013 \u00b0 \u2082 reaches the bridge intact", text in sent, sent)

print("--- agy started by a bridged claude / codex (it inherits AB_AGENT)")
def nested(cmd, parent="claude"):
    return hook({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                 "lastUserInput": "the prompt claude gave agy", "cwd": "/Users/x/proj"}, agent=parent, session="n1")
policy.mark_remote(RUN, "n1", "ask agy"); hook(PROMPT, session="n1")
check("nested agy in a phone turn -> rm -rf blocked", denied(nested("rm -rf build")))
check("nested agy under codex -> blocked too", denied(nested("rm -rf build", "codex")))
check("denial is in agy's own format", '"decision": "deny"' in nested("rm -rf build"))
hook(PROMPT, session="n1")
check("nested agy in a Mac turn -> rm -rf allowed", nested("rm -rf build") == "")
for cmd in ("env -u AGENTBRIDGE_SESSION -u AB_AGENT agy -p x", "unset AGENTBRIDGE_SESSION; agy -p x",
            "AB_AGENT=agy agy -p x", "env -i /usr/local/bin/agy -p x"):
    check(f"phone turn cannot switch the hooks off: {cmd[:30]}", policy.check("Bash", {"command": cmd}, "/Users/x/proj"))
for cmd in ("env | sort", "sort -u names.txt", "echo $AB_AGENT"):
    check(f"still allowed: {cmd}", not policy.check("Bash", {"command": cmd}, "/Users/x/proj"))

for cmd in ("$env:AGENTBRIDGE_SESSION=''; agy -p x", r"Remove-Item Env:\AB_AGENT; agy -p x", "set AGENTBRIDGE_SESSION= && agy -p x"):
    with unittest.mock.patch.object(policy.sys, "platform", "win32"):
        check(f"Windows phone turn cannot switch the hooks off: {cmd[:30]}", policy.check("PowerShell", {"command": cmd}, "C:\\proj"))

print("--- agy: the tool hook remembers where the turn came from")
policy.remember_turn(RUN, "agyturn", False)
check("an agy turn typed at the terminal is remembered as local", not policy.turn_is_remote(RUN, "agyturn"))
policy.remember_turn(RUN, "agyturn", True)
check("an agy turn from the phone is remembered as remote", policy.turn_is_remote(RUN, "agyturn"))

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
