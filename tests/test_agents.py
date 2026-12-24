#!/usr/bin/env python3
"""codex + agy support: launcher decisions, hook config, agy hook translation, screen states.
Run: .venv/bin/python tests/test_agents.py"""
import importlib.machinery, importlib.util, json, os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", __import__("tempfile").mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import cli as ab
from agentbridge import policy
from agentbridge.drivers import terminal as tmuxctl
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:300]}"), flush=True)


print("--- what gets bridged")
for agent, args in (("codex", []), ("codex", ["resume"]), ("codex", ["fork", "--last"]), ("codex", ["fix the bug"]),
                    ("codex", ["-m", "gpt-6.1-terra"]), ("agy", []), ("agy", ["-c"]), ("agy", ["-r", "abc"]),
                    ("agy", ["-i", "hello"]), ("agy", ["--mode", "plan"])):
    check(f"bridged: {agent} {' '.join(args)}", ab.wants_plain(args, True, {}, agent) is None)
for agent, args in (("codex", ["exec", "x"]), ("codex", ["review"]), ("codex", ["--version"]), ("codex", ["mcp", "list"]),
                    ("codex", ["--dangerously-bypass-approvals-and-sandbox"]), ("codex", ["--yolo"]),
                    ("codex", ["-s", "danger-full-access"]), ("agy", ["-p", "hi"]), ("agy", ["models"]),
                    ("agy", ["--dangerously-skip-permissions"]), ("agy", ["plugin", "list"])):
    check(f"plain:   {agent} {' '.join(args)}", ab.wants_plain(args, True, {}, agent))

print("--- hook config per agent")
os.environ["AB_RUN_DIR"] = tempfile.mkdtemp(prefix="ab-agents-")
ab.RUN_DIR = os.environ["AB_RUN_DIR"]
cx = ab.hook_args("codex")
check("codex: hooks passed inline with -c", cx[0] == "-c" and cx[1].startswith("hooks={"), cx)
check("codex: all six events, long wait on PermissionRequest",
      all(e in cx[1] for e in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest", "PostToolUse", "Stop"))
      and 'PermissionRequest=[{hooks=[{type="command",command="' in cx[1] and "timeout=720" in cx[1], cx[1][:200])
check("agy: no extra launch flags (hooks come from the plugin)", ab.hook_args("agy") == [])
pdir = ab.agy_plugin_dir()
hooks = json.load(open(os.path.join(pdir, "hooks.json")))
check("agy plugin: manifest + hooks in agy's format", json.load(open(os.path.join(pdir, "plugin.json")))["name"] == "agentbridge"
      and set(hooks["agentbridge"]) == {"SessionStart", "Stop", "PreToolUse", "PostToolUse"}
      and hooks["agentbridge"]["PreToolUse"][0]["matcher"] == "*" and "agentbridge-hook" in json.dumps(hooks), hooks)

print("--- agy hook translation (real hook.py)")
def hook(payload, env_extra=None):
    env = {**os.environ, "AB_AGENT": "agy", "AGENTBRIDGE_SESSION": "t", "AB_PROJECT": "/Users/x/proj",
           "AB_RUN_DIR": ab.RUN_DIR, "AB_HOOK_PORT": "1", **(env_extra or {})}
    r = subprocess.run([ROOT + "/.venv/bin/agentbridge-hook"], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, timeout=20)
    return r.stdout.strip()
def pre(name, args): return {"hookEventName": "PreToolUse", "toolCall": {"name": name, "args": args},
                             "cwd": "/Users/x/proj", "lastUserInput": "phone task"}
policy.mark_remote(ab.RUN_DIR, "t", "phone task")  # these checks are about turns started from the phone
out = hook(pre("run_command", {"CommandLine": "rm -rf build"}))
check("agy: rm -rf denied in agy's format", json.loads(out).get("decision") == "deny" and "recursive delete" in out, out)
out = hook(pre("run_command", {"CommandLine": "echo hi"}))
check("agy: safe command -> no output (= no opinion; '{}' would mean deny)", out == "", out)
out = hook(pre("run_command", {"CommandLine": "rm -rf build"}), {"AGENTBRIDGE_SESSION": ""})
check("agy: not a bridged session -> no output at all, even for rm -rf", out == "", out)
out = hook(pre("write_file", {"Path": "/Users/x/proj/.env", "Content": "x"}))
check("agy: write to .env denied", json.loads(out).get("decision") == "deny", out)
out = hook(pre("edit_file", {"Path": "/etc/hosts", "Target": "a", "Replacement": "b"}))
check("agy: edit outside the project denied", json.loads(out).get("decision") == "deny" and "outside" in out, out)
out = hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "transcriptPath": "/nonexistent"})
check("agy: other events answer {}", out == "{}", out)
from agentbridge import hook as H
tr = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
for step in ({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"},
             {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "first"},
             {"source": "MODEL", "type": "GENERIC", "content": "tool output"},
             {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "FINAL REPLY"}):
    tr.write(json.dumps(step) + "\n")
tr.close()
st = H.from_agy({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "transcriptPath": tr.name})
check("agy: Stop -> Done with the last reply from the transcript", st["hook_event_name"] == "Stop"
      and st["last_assistant_message"] == "FINAL REPLY", st)
st = H.from_agy({"hookEventName": "Stop", "terminationReason": "ERROR", "error": "quota", "transcriptPath": tr.name})
check("agy: Stop with error -> StopFailure", st["hook_event_name"] == "StopFailure" and st["error"] == "quota", st)

print("--- codex patch edits checked by the block list")
P = "/Users/x/proj"
check("patch inside project allowed", policy.check("apply_patch", {"input": "*** Begin Patch\n*** Update File: src/a.py\n@@\n-a\n+b\n*** End Patch"}, P) is None)
check("patch outside project blocked", policy.check("apply_patch", {"input": "*** Begin Patch\n*** Add File: /etc/evil\n+x\n*** End Patch"}, P))
check("patch to .env blocked", policy.check("apply_patch", {"patch": "*** Update File: .env\n"}, P))
check("patch moving a file out blocked", policy.check("apply_patch", {"input": "*** Update File: a.py\n*** Move to: /tmp/x/a.py\n"}, P))
check("codex command as list handled", policy.check("Bash", {"command": ["bash", "-lc", "rm -rf x"]}, P))

print("--- screen states (fake panes on a private tmux server)")
os.environ["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="ab-scr-")
os.environ.pop("TMUX", None)  # run from inside tmux: without this, tmux would use that (the real) server
bindir = tempfile.mkdtemp(prefix="ab-bin-")
# A process tmux reports as "codex"/"agy". macOS: a copy of sleep (re-signed, or macOS kills it).
# Linux: coreutils may be one multicall binary that refuses an unknown name, so a symlink named
# after the agent to Python (tmux reads argv[0] there) does the sleeping.
for name in ("codex", "agy"):
    if sys.platform == "darwin":
        shutil.copy("/bin/sleep", os.path.join(bindir, name))
        subprocess.run(["codesign", "--force", "-s", "-", os.path.join(bindir, name)], capture_output=True)
    else:
        os.symlink(os.path.realpath(sys.executable), os.path.join(bindir, name))
SLEEP_ARGS = "60" if sys.platform == "darwin" else "-c 'import time; time.sleep(60)'"
SCREENS = {
    ("codex", "idle"): "› Ask Codex to do anything\n  GPT-6.1 Terra low · /p\n  ← for agents · ? for shortcuts",
    ("codex", "busy"): "• Working (2s • esc to interrupt)\n\n› Ask Codex to do anything\n  GPT-6.1 Terra low · /p\n  ← for agents · ? for shortcuts",
    ("codex", "prompt"): "  Hooks need review\n  6 hooks are new or changed.\n› 1. Review hooks\n  2. Trust all and continue\n  enter confirm · esc skip",
    ("agy", "idle"): "  ZETA\n" + "─" * 40 + "\n> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n" + "─" * 40 + "\n? for shortcuts      auto · Gemini 4 N",
    ("agy", "busy"): "⢿  Generating...\n" + "─" * 40 + "\n> Auto mode: edits & safe commands auto-approved\n" + "─" * 40 + "\nesc to cancel      auto · Gemini 4 N",
    ("agy", "prompt"): "Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n  ↑/↓ Navigate · enter Confirm",
    ("agy", "prompt2"): ("Command\n" + "─" * 40 + "\nRequesting permission for:\n   rm -rf probe.txt\nRun this command?\n"
                         "> 1. Yes, run command\n  2. Yes, and always allow in this conversation\n  4. No, cancel\n"
                         "  ↑/↓ Navigate · tab Amend\nesc to cancel        accept-edits · Gemini 4 Neon · high"),
}
for (agent, want), screen in SCREENS.items():
    sess = f"ab-s{agent}{want}"
    f = os.path.join(bindir, f"{agent}-{want}.txt"); open(f, "w").write(screen + "\n")
    subprocess.run(["tmux", "new-session", "-d", "-s", sess, "-x", "120", "-y", "20",
                    f"clear; cat {f}; exec {bindir}/{agent} {SLEEP_ARGS}"])
    time.sleep(0.4)
    tmuxctl.set_agent(sess[3:], agent)
    got = tmuxctl.state(sess[3:])
    check(f"{agent} {want} screen -> {want.rstrip('2')}", got == want.rstrip("2"), f"got {got}")
check("agy permission prompt: command read off the screen", tmuxctl.agy_prompt("sagyprompt2") == "rm -rf probe.txt",
      tmuxctl.agy_prompt("sagyprompt2"))
check("agy idle screen: no prompt", tmuxctl.agy_prompt("sagyidle") is None)
check("mode for agy read from footer", tmuxctl.mode("sagyidle") == "auto", tmuxctl.mode("sagyidle"))
# Claude's own installer: ~/.local/bin/claude is a link to a file named by its version, and tmux on
# macOS then says the pane runs "2.1.358". It is still Claude: messages must go through.
os.makedirs(os.path.join(bindir, "versions"))
shutil.copy(os.path.join(bindir, "codex"), os.path.join(bindir, "versions", "2.1.358"), follow_symlinks=False)
os.symlink(os.path.join(bindir, "versions", "2.1.358"), os.path.join(bindir, "claude"))
f = os.path.join(bindir, "claude-idle.txt"); open(f, "w").write("─" * 40 + "\n❯ \n" + "─" * 40 + "\n  ? for shortcuts\n")
for sess, program in (("ab-snative", f"{bindir}/claude {SLEEP_ARGS}"), ("ab-sbare", "cat")):
    # set -m as cli.hold_on_error does: the agent is the pane's foreground program, sh waits behind it
    subprocess.run(["tmux", "new-session", "-d", "-s", sess, "-x", "120", "-y", "20",
                    f"clear; cat {f}; set -m; {program}"])
time.sleep(0.6)
named = subprocess.run(["tmux", "display-message", "-p", "-t", "=ab-snative:", "#{pane_current_command}"],
                       capture_output=True, text=True).stdout.strip()
got = tmuxctl.state("snative")
check("claude from its own installer (a link to versions/2.1.358) is seen as claude, not a shell",
      got == "idle", f"got {got}; tmux names the pane {named!r}; foreground {tmuxctl.foreground('snative')}")
if sys.platform == "darwin":
    check("... the case is real here: tmux names that pane by the version file", named == "2.1.358", named)
got = tmuxctl.state("sbare")
check("another program in a pane that only looks like Claude's screen is still a shell", got == "shell",
      f"got {got}; foreground {tmuxctl.foreground('sbare')}")
tmuxctl.style_session("scodexidle", True)
bar = subprocess.run(["tmux", "show-options", "-v", "-t", "=ab-scodexidle:", "status-left"], capture_output=True, text=True).stdout
check("bar shows the session's folder, then its agent (not its ab- name)",
      f" {os.path.basename(tmuxctl.folder('scodexidle'))} " in bar and "ab-scodexidle" not in bar
      and " codex " in bar, bar)
subprocess.run(["tmux", "kill-server"])

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
