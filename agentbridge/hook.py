#!/usr/bin/env python3
"""AgentBridge Claude Code hook.

Does nothing unless AGENTBRIDGE_SESSION is set. Anything that goes wrong here
exits 0 with no output, which leaves the normal terminal prompt in place. The one
exception is the PreToolUse block list, which fails closed.
"""
import json
import os
import sys

APPROVAL_WAIT = 700  # keep below the hooks.json timeout
AGENT = os.environ.get("AB_AGENT", "claude")
# agy (Antigravity CLI) speaks its own hook dialect. Translate it to Claude's, so the bridge
# and the block list see one format. codex already uses Claude's format.
AGY_TOOLS = {"run_command": "Bash", "write_file": "Write", "create_file": "Write", "edit_file": "Edit",
             "multi_edit_file": "Edit", "delete_file": "Write", "view_file": "Read", "read_file": "Read"}
AGY_PATH_KEYS = ("Path", "AbsolutePath", "TargetFile", "FilePath")
# agy PreToolUse: "{}" means DENY, {"decision":"ask"} can add prompts agy would not show, and
# printing NOTHING matches agy with no hook at all (verified on 1.5.17). So: no opinion = no output.


def agy_last_reply(transcript):
    """agy's Stop carries no text: the reply is the last MODEL PLANNER_RESPONSE in the transcript."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return ""
    for line in reversed(lines):
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE" and step.get("content"):
            return step["content"]
    return ""


def agy_conversation(p):
    """agy's conversation id: its transcript lives in .../brain/<id>/... (on Windows with \\)."""
    import re
    m = re.search(r"[\\/]brain[\\/]([0-9A-Za-z][0-9A-Za-z_-]{7,63})[\\/]", p.get("transcriptPath") or "")
    return p.get("conversationId") or (m.group(1) if m else "")


def from_agy(p):
    event = p.get("hookEventName", "")
    call = p.get("toolCall") or {}
    name, args = call.get("name", ""), call.get("args") or {}
    tool = AGY_TOOLS.get(name, name)
    tool_input = dict(args)
    if tool == "Bash":
        tool_input = {"command": args.get("CommandLine", "")}
    else:
        path = next((args[k] for k in AGY_PATH_KEYS if args.get(k)), None)
        if path:
            tool_input["file_path"] = path
    out = {"hook_event_name": event, "tool_name": tool, "tool_input": tool_input, "cwd": p.get("cwd"),
           "last_user_input": p.get("lastUserInput") or ""}
    conversation = agy_conversation(p)
    if conversation:
        out["session_id"] = conversation
    if event == "Stop":
        reason = p.get("terminationReason", "")
        if reason == "ERROR" or p.get("error"):
            out.update(hook_event_name="StopFailure", error=p.get("error") or reason)
        elif reason == "USER_CANCELED":
            out["hook_event_name"] = "Canceled"
        out["last_assistant_message"] = agy_last_reply(p.get("transcriptPath"))
    return out


def run_dir():
    from agentbridge import config
    return config.RUN_DIR


def post(body, timeout):
    import urllib.request
    with open(os.path.join(run_dir(), "hook_token")) as f:
        token = f.read().strip()
    port = os.environ.get("AB_HOOK_PORT", "8788")
    req = urllib.request.Request(f"http://127.0.0.1:{port}/hook",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-AB-Hook": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def terminal_closed(name, agent, folder):
    """Tell the bridge a terminal showing `name` was closed (it says so on the phone, with
    ↩ Resume, if that ended the session). Best effort: the terminal is going away."""
    try:
        post({"session": name, "event": "TerminalClosed", "payload": {"agent": agent, "folder": folder}}, 2)
    except Exception:  # no bridge running, no token yet: nothing to tell
        pass


def deny_tool(reason, agy=False):
    if agy or AGENT == "agy":
        print(json.dumps({"decision": "deny", "reason": reason}))
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))


def pre_tool(session, payload, agy=False):
    try:
        from agentbridge import policy
        # Typed at the Mac: the person is right there, so the agent behaves exactly as without
        # the bridge. Started from the phone (or unknown): the remote block list applies.
        remote = policy.turn_is_remote(run_dir(), session, payload.get("last_user_input"))
        if payload.get("last_user_input") is not None:  # agy: no prompt hook, so note it here
            policy.remember_turn(run_dir(), session, remote)
        if not remote:
            return
        reason = policy.check(payload.get("tool_name", ""), payload.get("tool_input") or {},
                              os.environ.get("AB_PROJECT") or payload.get("cwd") or os.getcwd(),
                              payload.get("scratchpad_dir", ""))
    except Exception:
        reason = "policy check failed"
    if not reason:
        return
    try:
        if reason not in policy.NEVER_UNLOCKED and policy.unlocked_until(run_dir(), session):
            # Unlocked with the PIN from the phone: let it run, and tell the phone it did.
            post({"session": session, "event": "Unlocked", "payload": {
                "reason": reason, "tool_name": payload.get("tool_name"),
                "tool_input": payload.get("tool_input")}}, 2)
            return
    except Exception:
        pass
    from agentbridge import config
    machine = config.MACHINE
    deny_tool(f"Blocked by AgentBridge remote policy: {reason}. This request came from the user's "
              f"phone. Do not retry or work around it now; tell the user to do it at the {machine}. "
              f"This block applies only to phone requests: if the user later asks again by typing "
              f"at the {machine} itself, it is allowed.", agy)
    try:
        post({"session": session, "event": "Blocked", "payload": {
            "reason": reason, "tool_name": payload.get("tool_name"),
            "tool_input": payload.get("tool_input")}}, 2)
    except Exception:
        pass


def permission(session, payload):
    answer = post({"session": session, "event": "PermissionRequest", "payload": payload},
                  APPROVAL_WAIT)
    decision = answer.get("decision")
    if decision == "allow" and answer.get("updated_input"):
        # Claude's question answered from the phone: the answers ride in the tool input.
        result = {"behavior": "allow", "updatedInput": answer["updated_input"]}
    elif decision == "allow":
        result = {"behavior": "allow"}
    elif decision == "deny":
        result = {"behavior": "deny", "message": answer.get("message", "Denied from the phone.")}
    else:
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                             "decision": result}}))


def weekly_limit(session, event, payload, agent):
    """After a reply (and at the start): the agent's weekly limit onto the bar. Claude's comes
    through its status line instead (limits.status_line)."""
    if event not in ("Stop", "SessionStart"):
        return
    try:
        from agentbridge import limits
        if agent == "claude" and event == "SessionStart":
            limits.claude_week(session)
        elif agent == "codex":
            shown = limits.cached_week("codex") if event == "SessionStart" else None
            if shown is None:
                reading = limits.codex_reading(payload.get("session_id"))
                shown = limits.cached_week("codex", reading)
            limits.show(session, shown)
        elif agent == "agy":
            if event == "SessionStart":
                limits.show(session, limits.cached_week("agy"))
            limits.agy_in_background(session)
    except Exception:
        pass


def main():
    if sys.argv[1:] == ["statusline"]:
        from agentbridge import limits
        limits.status_line(sys.stdin.buffer.read())
        return
    session = os.environ.get("AGENTBRIDGE_SESSION")
    if not session:
        return
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))  # Claude sends UTF-8; Windows' default is cp1252
    except ValueError:
        return
    # agy is told by what it sends (camelCase), not by AB_AGENT: an agy started by a bridged Claude
    # or codex inherits that session's variables, and its plugin switches on with them.
    agy = AGENT == "agy" or "hookEventName" in payload
    if agy:
        payload = from_agy(payload)
        if payload["hook_event_name"] != "PreToolUse":
            print("{}")  # agy expects a JSON object back from every hook
        if AGENT != "agy":
            # nested: the block list follows the turn that started it, and nothing else of it is
            # reported (its replies are not the session's replies)
            if payload["hook_event_name"] == "PreToolUse":
                payload["last_user_input"] = None
                pre_tool(session, payload, agy)
            return
    event = payload.get("hook_event_name", "")
    weekly_limit(session, event, payload, "agy" if agy else AGENT)
    if event == "PreToolUse":
        pre_tool(session, payload)
        return
    if event == "UserPromptSubmit":
        try:
            from agentbridge import policy
            policy.note_prompt(run_dir(), session, payload.get("prompt"))
        except Exception:
            pass  # no record = treated as a phone turn: stricter, never looser
    try:
        if event == "PermissionRequest":
            permission(session, payload)
        else:
            post({"session": session, "event": event, "payload": payload}, 2)
    except Exception:
        pass


def entry():
    """Console script `agentbridge-hook`. Always exits 0: anything else would disturb the agent."""
    try:
        main()
    finally:
        sys.exit(0)


if __name__ == "__main__":
    entry()
