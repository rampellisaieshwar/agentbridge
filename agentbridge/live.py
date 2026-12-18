"""What an agent is doing in the middle of a turn, for the phone.

- step(): one line for a finished tool call, from the PostToolUse hook ("Edited config.py").
- said(): the newest thing the agent wrote in this turn, read from its own transcript. All three
  agents save their in-between text as they go: Claude as assistant text blocks, Codex as
  "commentary" messages, agy as PLANNER_RESPONSE steps.

Read-only, and the transcripts are the agents' internals: any surprise means nothing to show.
"""
import datetime
import glob
import json
import os
import re

TAIL_BYTES = 512 * 1024
ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{7,63}")


def _name(path):
    return re.split(r"[\\/]", str(path).rstrip("\\/"))[-1]


def _short(text, width=44):
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


def step(tool, tool_input):
    """One short line for a tool call, or "" for one not worth a line."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    command = tool_input.get("command")
    if isinstance(command, list):
        command = " ".join(map(str, command))
    if tool in ("TodoWrite", "AskUserQuestion", "ToolSearch") or not tool:
        return ""
    if tool == "apply_patch" or (command and str(command).startswith("*** Begin Patch")):
        files = re.findall(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", str(command or tool_input), re.M)
        return "Edited " + (_short(", ".join(_name(f) for f in files)) if files else "files")
    if command:
        return "Ran " + _short(command)
    if path and tool == "Read":
        return "Read " + _short(_name(path))
    if path and tool == "Write":
        return "Wrote " + _short(_name(path))
    if path and tool in ("Edit", "MultiEdit", "NotebookEdit"):
        return "Edited " + _short(_name(path))
    if tool in ("Grep", "Glob") and tool_input.get("pattern"):
        return "Searched " + _short(tool_input["pattern"])
    if tool in ("WebSearch", "WebFetch"):
        return "Searched the web" if tool == "WebSearch" else "Read a web page"
    if tool in ("Task", "Agent"):
        return "Ran a sub-agent"
    return "Used " + _short(tool.split("__")[-1])


def transcript(agent, conversation):
    """The file the agent writes this conversation to, or None."""
    if not ID_RE.fullmatch(conversation or ""):
        return None
    if agent == "claude":
        root = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        found = glob.glob(os.path.join(root, "projects", "*", conversation + ".jsonl"))
    elif agent == "codex":
        root = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        found = glob.glob(os.path.join(root, "sessions", "*", "*", "*", f"rollout-*-{conversation}.jsonl"))
    elif agent == "agy":
        found = glob.glob(os.path.expanduser(os.path.join(
            "~", ".gemini", "antigravity-cli", "brain", conversation, ".system_generated", "logs", "transcript.jsonl")))
    else:
        return None
    return found[0] if found else None


def _when(text):
    text = re.sub(r"(\.\d{6})\d+", r"\1", str(text or ""))
    try:
        t = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return t.timestamp()


def _text_of(agent, d):
    if agent == "claude":
        if d.get("type") != "assistant" or d.get("isSidechain"):
            return ""
        blocks = (d.get("message") or {}).get("content")
        if not isinstance(blocks, list):
            return ""
        return "\n\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    if agent == "codex":
        p = d.get("payload") or {}
        if d.get("type") != "response_item" or p.get("role") != "assistant" or p.get("phase") != "commentary":
            return ""
        return "\n\n".join(b.get("text", "") for b in p.get("content") or [] if b.get("type") == "output_text")
    if d.get("source") != "MODEL" or d.get("type") != "PLANNER_RESPONSE" or not d.get("tool_calls"):
        return ""  # agy: text without a tool call is the final reply, which is sent on its own
    return d.get("content") or ""


def said(agent, path, since):
    """The newest in-between text written at or after `since` (unix time), or ""."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL_BYTES))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return ""
    for line in reversed(lines):
        try:
            d = json.loads(line)
            when = _when(d.get("created_at") if agent == "agy" else d.get("timestamp"))
            if when and when < since - 2:  # agy's clock has whole seconds
                return ""
            text = _text_of(agent, d).strip() if when else ""
        except (ValueError, AttributeError, TypeError):
            continue
        if text:
            return text
    return ""
