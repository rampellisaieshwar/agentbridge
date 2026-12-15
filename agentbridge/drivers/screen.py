"""Shared terminal screen heuristics."""
import re

RULE = re.compile(r"^[─━╌]{10,}")

def _lines(text):
    return [l.strip() for l in text.splitlines() if l.strip()]


# Per agent: the process name tmux reports, the busy marker, the input-box prompt character,
# and text that means "waiting on the user". Observed on claude 2.1.332, codex 0.172, agy 1.5.16.
AGENTS = {
    # ">": Claude's ASCII fallback, drawn on Windows outside Windows Terminal (sessions the phone
    # starts run in the background host). Seen as ">\xa0" on claude 2.1.337.
    "claude": {"process": ("claude",), "busy": "esc to interrupt", "prompt_char": ("❯", ">"),
               "waiting": ("do you want to proceed", "esc to cancel")},
    "codex": {"process": ("codex",), "busy": "esc to interrupt", "prompt_char": "›",
              "waiting": ("hooks need review", "would you like", "allow command", "approve")},
    "agy": {"process": ("agy",), "busy": "esc to cancel", "prompt_char": ">",
            # its permission prompt keeps the busy footer, so these are checked before "busy".
            # (avoid the word "approve": the idle placeholder says "auto-approved")
            "waiting": ("do you trust", "requesting permission for", "run this command?")},
}


def _input_box(lines, prompt_char="❯"):
    """Number of lines in a ruled input box (claude, agy), or 0 if it is not on screen.
    prompt_char: one character or a tuple of them."""
    rules = [i for i, l in enumerate(lines) if RULE.match(l)][-2:]
    if len(rules) < 2 or len(lines) - rules[1] > 3:
        return 0
    first, second = rules
    return second - first - 1 if lines[first + 1].startswith(prompt_char) else 0


def _codex_input(lines):
    """Codex has no ruled box: its input line starts with › just above the footer."""
    tail = lines[-6:]
    if not any("? for shortcuts" in l.lower() for l in tail[-2:]):
        return 0
    return 1 if any(l.startswith("›") for l in tail) else 0



def screen_input_lines(lines, agent_name):
    return _codex_input(lines) if agent_name == "codex" else _input_box(lines, AGENTS[agent_name]["prompt_char"])


def screen_state(lines, spec_name, *, recognize_welcome=False, busy_rows=None):
    spec = AGENTS[spec_name]
    if spec_name == "agy" and any(w in " ".join(lines[-16:]).lower() for w in spec["waiting"]):
        return "prompt"
    # codex prints its "Working (… esc to interrupt)" line above the input, so look further up.
    busy_rows = busy_rows or (8 if spec_name == "codex" else 3)
    if any(spec["busy"] in l.lower() for l in lines[-busy_rows:]):
        return "busy"
    tail = " ".join(lines[-12:]).lower()
    if spec_name != "claude" and any(w in tail for w in spec["waiting"]) and not screen_input_lines(lines, spec_name):
        return "prompt"
    if screen_input_lines(lines, spec_name):
        return "idle"
    if any(w in tail for w in spec["waiting"]):
        return "prompt"
    if recognize_welcome and spec_name == "claude" and lines and re.fullmatch(
            r"Welcome to Claude Code v\d+(?:\.\d+)+", lines[0]):
        return "prompt"
    return "unknown"
