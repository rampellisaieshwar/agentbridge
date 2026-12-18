#!/usr/bin/env python3
"""Mid-turn steps and text for the phone, from each agent's real data shapes.
Run: .venv/bin/python tests/test_live.py"""
import json, os, sys, tempfile, time, datetime
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T = tempfile.mkdtemp(prefix="ab-live-")
os.environ["AGENTBRIDGE_HOME"] = T + "/ab"
os.environ["CLAUDE_CONFIG_DIR"] = T + "/claude"
os.environ["CODEX_HOME"] = T + "/codex"
os.environ["HOME"] = os.environ["USERPROFILE"] = T
sys.path.insert(0, ROOT)
from agentbridge import live as L

results = []
def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"))

def eq(name, got, want):
    check(name, got == want, repr(got))

eq("Claude Read", L.step("Read", {"file_path": "/p/src/auth.py"}), "Read auth.py")
eq("Claude Edit", L.step("Edit", {"file_path": "/p/config.py"}), "Edited config.py")
eq("Claude Bash", L.step("Bash", {"command": "pytest  -q\ntests"}), "Ran pytest -q tests")
eq("Claude Grep", L.step("Grep", {"pattern": "timeout"}), "Searched timeout")
eq("MCP tool", L.step("mcp__github__list_issues", {}), "Used list_issues")
eq("Codex patch", L.step("apply_patch", {"command": "*** Begin Patch\n*** Update File: src/a.py\n*** Add File: b.py\n*** End Patch"}), "Edited a.py, b.py")
eq("Codex argv", L.step("Bash", {"command": ["ls", "-la"]}), "Ran ls -la")
eq("agy write on Windows", L.step("Write", {"file_path": "C:\\proj\\n.txt"}), "Wrote n.txt")
eq("a question is not a step", L.step("AskUserQuestion", {}), "")
check("a long command is cut", len(L.step("Bash", {"command": "x" * 500})) < 55)

now = time.time()
def iso(t): return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
def write(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))

C = "95f66925-3623-454d-b9a2-72a38294b21e"
def claude_row(t, blocks, side=False):
    return {"type": "assistant", "isSidechain": side, "timestamp": iso(t), "message": {"content": blocks}}
def txt(s): return [{"type": "text", "text": s}]
path = f"{T}/claude/projects/-p/{C}.jsonl"
write(path, [claude_row(now - 500, txt("from the last turn")),
             claude_row(now + 1, txt("Let me read the auth code.")),
             claude_row(now + 2, txt("sub-agent chatter"), side=True),
             claude_row(now + 3, [{"type": "tool_use", "name": "Read"}]),
             {"type": "mode"}])
eq("claude: transcript found by conversation id", L.transcript("claude", C), path)
eq("claude: newest text of this turn, not tool calls or sub-agents", L.said("claude", path, now), "Let me read the auth code.")
eq("claude: nothing from an earlier turn", L.said("claude", path, now + 100), "")

X = "01a27d4b-c99b-7632-a5c5-9a7aa707c71b"
def codex_row(t, phase, s):
    return {"timestamp": iso(t), "type": "response_item", "payload": {"type": "message", "role": "assistant",
            "phase": phase, "content": [{"type": "output_text", "text": s}]}}
path = f"{T}/codex/sessions/2026/12/17/rollout-2026-12-17T10-50-48-{X}.jsonl"
write(path, [codex_row(now + 1, "commentary", "Checking the tests first."), codex_row(now + 2, "final_answer", "All done.")])
eq("codex: rollout found by thread id", L.transcript("codex", X), path)
eq("codex: commentary, not the final answer", L.said("codex", path, now), "Checking the tests first.")

A = "9d79ead5-07b2-46d6-a101-664d34edd245"
def agy_row(t, content, calls):
    r = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": iso(int(t)), "content": content}
    if calls: r["tool_calls"] = [{"name": "run_command"}]
    return r
path = f"{T}/.gemini/antigravity-cli/brain/{A}/.system_generated/logs/transcript.jsonl"
write(path, [agy_row(now + 1, "I will run the build.", True), agy_row(now + 2, "Build is green.", False)])
eq("agy: transcript found by conversation id", L.transcript("agy", A), path)
eq("agy: text with a tool call, not the final reply", L.said("agy", path, now), "I will run the build.")

eq("a bad id finds nothing", L.transcript("claude", "../../etc"), None)
eq("a missing file says nothing", L.said("claude", T + "/nope.jsonl", now), "")
with open(T + "/junk.jsonl", "w") as f: f.write("not json\n[1]\n")
eq("junk says nothing", L.said("codex", T + "/junk.jsonl", now), "")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
