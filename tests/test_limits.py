"""The weekly limit on the bar, beside the agent: Claude (status line), codex (session file), agy
(`agy usage --json`). Real formats captured on 2026-12-15 from Claude Code 2.1.347, codex and agy.
Private tmux server and a temporary AgentBridge home: the user's real ones are never touched."""
import json, os, subprocess, sys, tempfile, time
from unittest.mock import patch
os.environ["AGENTBRIDGE_HOME"] = tempfile.mkdtemp(prefix="ab-home-")  # never the real ~/.agentbridge
os.environ["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="ab-lim-")  # before anything runs tmux
os.environ.pop("TMUX", None)
T = tempfile.mkdtemp(prefix="ab-limits-")
os.environ["CODEX_HOME"] = T + "/codex"
os.environ["CLAUDE_CONFIG_DIR"] = T + "/claude"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbridge import limits, cli, hook  # noqa: E402
from agentbridge.drivers import tmux as t  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


SOON = int(time.time()) + 86400  # a reset still to come
when = time.strftime("%a %d %b %H:%M", time.localtime(SOON))

print("--- wording and colour")
check("used % and the reset date and time", limits.describe(96, SOON) == (f"week 96% · resets {when}", "high"),
      limits.describe(96, SOON))
check("amber from 75% used, grey below", limits.describe(75, SOON)[1] == "warn" and limits.describe(74.4, SOON)[1] == "ok")
check("a week that is over shows nothing (the next reply brings the new one)", limits.describe(50, 1000) is None)
check("rubbish shows nothing", limits.describe("x", SOON) is None and limits.describe(None, SOON) is None)

print("--- Claude: from its status line")
status = {"session_id": "a37f2e40", "cwd": T, "workspace": {"current_dir": T},
          "rate_limits": {"five_hour": {"used_percentage": 2, "resets_at": SOON - 3600},
                          "seven_day": {"used_percentage": 96, "resets_at": SOON}}}
check("Claude's seven_day is the weekly limit", limits.from_claude(status) == (f"week 96% · resets {when}", "high"))
check("before the first reply Claude has no figures: nothing", limits.from_claude({"cwd": T}) is None)

with patch.object(t, "set_limit") as draw:
    limits.claude_week("first", status)
    draw.reset_mock()
    hook.weekly_limit("second", "SessionStart", {}, "claude")
    expected = limits.from_claude(status)
    check("new Claude session immediately restores its weekly reading",
          draw.called and draw.call_args.args == ("second", *expected))
    draw.reset_mock()
    limits.claude_week("second", status)
    check("unchanged reading redraws the live bar", draw.call_count == 1)
    draw.reset_mock()
    with patch("time.time", return_value=SOON + 1):
        limits.claude_week("third")
    check("expired Claude reading is never restored", not draw.called)

print("--- codex: from its session file")
CONV = "01a27986-bbdb-7f11-9c7c-ca1a128eadf3"
day = os.path.join(T, "codex", "sessions", "2026", "12", "15")
os.makedirs(day)
line = {"timestamp": "2026-12-15T17:20:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": None,
        "rate_limits": {"limit_id": "codex", "limit_name": None,
                        "primary": {"used_percent": 0.0, "window_minutes": 300, "resets_at": SOON - 3600},
                        "secondary": {"used_percent": 3.0, "window_minutes": 10080, "resets_at": SOON},
                        "credits": {"has_credits": False, "unlimited": False, "balance": "0"}}}}
with open(os.path.join(day, f"rollout-2026-12-15T17-16-42-{CONV}.jsonl"), "w") as f:
    f.write(json.dumps({"type": "session_meta", "payload": {"id": CONV}}) + "\n" + json.dumps(line) + "\n")
check("codex: the 10080-minute window is the week", limits.from_codex(CONV) == (f"week 3% · resets {when}", "ok"),
      limits.from_codex(CONV))
check("codex: unknown conversation: nothing", limits.from_codex("nope-0000-0000") is None and limits.from_codex(None) is None)

print("--- agy: from `agy usage --json`")
usage = {"conversation_id": "", "status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
    {"name": "Claude and GPT models", "buckets": [
        {"id": "x-weekly", "window": "weekly", "remaining_fraction": 0, "reset_time": "2099-12-15T17:28:53Z"}]},
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.7037524580955505,
         "reset_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(SOON))},
        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "2099-12-15T20:53:05Z"}]}]}}}
check("agy: Gemini's weekly bucket, used = 1 - remaining", limits.from_agy_usage(usage) == (f"week 30% · resets {when}", "ok"),
      limits.from_agy_usage(usage))
check("agy: no data: nothing", limits.from_agy_usage({}) is None and limits.from_agy_usage(None) is None)

print("--- Codex and agy startup")
with patch.object(t, "set_limit") as draw, patch.object(limits, "agy_in_background") as refresh:
    hook.weekly_limit("old", "Stop", {"session_id": CONV}, "codex")
    draw.reset_mock()
    hook.weekly_limit("new", "SessionStart", {}, "codex")
    check("new Codex conversation shows the saved week before a reply",
          draw.called and draw.call_args.args == ("new", *limits.from_codex(CONV)))
    draw.reset_mock()
    hook.weekly_limit("agy-first", "SessionStart", {}, "agy")
    check("first agy launch requests usage without borrowing Codex's reading",
          not draw.called and refresh.called)
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(usage))):
        limits.from_agy()
    hook.weekly_limit("agy-new", "SessionStart", {}, "agy")
    check("new agy session shows saved usage while a refresh is pending",
          draw.called and draw.call_args.args == ("agy-new", *limits.from_agy_usage(usage)))
    draw.reset_mock()
    with patch("time.time", return_value=SOON + 1):
        for agent in ("codex", "agy"):
            hook.weekly_limit("later", "SessionStart", {}, agent)
    check("expired Codex and agy readings stay hidden", not draw.called)
    with patch.dict(os.environ, {"CODEX_HOME": T + "/another-profile"}):
        hook.weekly_limit("separate", "SessionStart", {}, "codex")
    check("Codex profiles have separate weekly readings", not draw.called)

print("--- on the bar (private tmux)")
t.tmux("new-session", "-d", "-s", "ab-lim", "-x", "160", "-y", "10", "sleep 300")
t.set_folder("lim", "/Users/me/WINIT"); t.set_agent("lim", "claude"); t.style_session("lim", True)
rendered = lambda: subprocess.run(["tmux", "display-message", "-p", "-t", "=ab-lim:", "#{T:status-left}"],
                                  capture_output=True, text=True).stdout
check("before any figure: just the folder and the agent", " ".join(rendered().replace("#[", " #[").split()).count("week") == 0
      and "claude" in rendered(), rendered())
limits.show("lim", limits.describe(96, SOON))
check("weekly usage is hidden before the agent is clicked", "week" not in rendered())
cli.cmd_click(cli.argparse.Namespace(range="limit", session="ab-lim"))
plain = __import__("re").sub(r"#\[[^\]]*\]", "", rendered())
check("the limit sits right beside the agent", f"claude week 96% · resets {when}" in " ".join(plain.split()), plain)
check("96% used is red", "#ff6b6b" in rendered(), rendered())
limits.show("lim", limits.describe(40, SOON))
check("and follows the next figure, grey below 75%", "week 40%" in rendered() and "#ff6b6b" not in rendered(), rendered())

print("--- the hook program")
env = dict(os.environ, AGENTBRIDGE_SESSION="lim", AB_AGENT="codex", AB_HOOK_PORT="1")  # no bridge: posting fails quietly
run = lambda payload, *args: subprocess.run([sys.executable, "-m", "agentbridge.hook", *args], input=json.dumps(payload),
                                            capture_output=True, text=True, env=env, timeout=30)
run({"hook_event_name": "Stop", "session_id": CONV, "last_assistant_message": "done"})
check("codex: after a reply its weekly limit is on the bar", "week 3%" in rendered(), rendered())

os.makedirs(T + "/claude"); mine = os.path.join(T, "mine.sh")
with open(mine, "w") as f:
    f.write("#!/bin/sh\nread x; echo \"my own line\"\n")
os.chmod(mine, 0o755)
with open(T + "/claude/settings.json", "w") as f:
    json.dump({"statusLine": {"type": "command", "command": mine}}, f)
env["AB_AGENT"] = "claude"
out = run(status, "statusline")
check("Claude: the status line puts the weekly limit on the bar", "week 96%" in rendered(), rendered())
check("and still shows the user's own status line", out.stdout.strip() == "my own line", out)
with open(T + "/claude/settings.json", "w") as f:
    json.dump({"statusLine": {"type": "command", "command": "'/x/agentbridge-hook' statusline"}}, f)
out = run(status, "statusline")
check("a status line that is ours is never run from itself", out.returncode == 0 and out.stdout == "", out)
os.remove(T + "/claude/settings.json")
check("no status line of the user's: prints nothing", run(status, "statusline").stdout == "")
check("outside a bridged session: nothing on any bar, nothing printed",
      subprocess.run([sys.executable, "-m", "agentbridge.hook", "statusline"], input=json.dumps(status), text=True,
                     capture_output=True, env={k: v for k, v in env.items() if k != "AGENTBRIDGE_SESSION"}).stdout == "")

settings = json.load(open(cli.render_hooks()))
check("bridged Claude gets the status line", settings.get("statusLine", {}).get("command", "").endswith(" statusline"),
      settings.get("statusLine"))
check("agy: a Windows or Mac transcript still names its conversation",
      hook.agy_conversation({"transcriptPath": "C:\\u\\.gemini\\antigravity-cli\\brain\\aaaaaaaa-2\\t.jsonl"}) == "aaaaaaaa-2")

t.tmux("kill-server")
failed = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed\nfailed: {failed}")
sys.exit(1 if failed else 0)
