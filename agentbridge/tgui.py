"""How messages look on Telegram: Markdown -> Telegram HTML, approval cards, finished replies.

Pure functions: no network, no database, no terminal. bridge.py decides what to send and when.
"""
import difflib
import html
import re


def esc(text):
    return html.escape(text, quote=False)


# ---- Markdown -> Telegram HTML -----------------------------------------------------------

TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
TABLE_RULE = re.compile(r"^\s*\|?(\s*:?-{1,}:?\s*\|)+(\s*:?-{1,}:?\s*)?$")
PHONE_COLUMNS = 34  # monospace characters that fit on one line of a phone without scrolling


def _cells(line):
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _bare(text):
    """A table cell without its Markdown marks."""
    text = re.sub(r"\[([^\]\n]+)\]\([^)\s]+\)", r"\1", text)
    return re.sub(r"\*\*|`|~~", "", text)


def _table(rows):
    """A Markdown table: aligned monospace while it fits a phone, else one short block per row."""
    head, body = rows[0], rows[1:]
    n = len(head)
    body = [(r + [""] * n)[:n] for r in body]
    plain = [[_bare(c) for c in r] for r in [head] + body]
    widths = [max(len(r[i]) for r in plain) for i in range(n)]
    if sum(widths) + 2 * (n - 1) <= PHONE_COLUMNS:
        lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in plain]
        lines.insert(1, "─" * (sum(widths) + 2 * (n - 1)))
        return "<pre>" + esc("\n".join(lines)) + "</pre>"
    out = []
    for r in plain[1:]:
        lines = [f"<b>{esc(r[0])}</b>"] if r[0] else []
        lines += [f"  {esc(k)}{'' if k.endswith(('?', ':')) else ':'} {esc(v)}" if k else f"  {esc(v)}"
                  for k, v in zip(plain[0][1:], r[1:]) if v]
        out.append("\n".join(lines))
    return "\n\n".join(out) if out else esc(" · ".join(plain[0]))


def _inline(text):
    """One run of prose (no code blocks, tables or quotes in it)."""
    kept = []

    def keep(markup):
        kept.append(markup)
        return f"\x00{len(kept) - 1}\x00"
    s = re.sub(r"`([^`\n]+)`", lambda m: keep("<code>" + esc(m[1]) + "</code>"), text)
    s = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)",
               lambda m: keep('<a href="' + html.escape(m[2]) + '">' + esc(_bare(m[1])) + "</a>"), s)
    s = re.sub(r"\[([^\]\n\x00]+)\]\((?!https?://)[^)\s]+\)", r"\1", s)  # a link to a local file: its label
    s = esc(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"~~(.+?)~~", r"<s>\1</s>", s)
    s = re.sub(r"(?<![\w*])\*(?=[^\s*])([^*<>\n]+?)(?<=[^\s*])\*(?![\w*])", r"<i>\1</i>", s)
    s = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", s)
    s = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", s)
    while "\x00" in s:
        s = re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m[1])], s)
    return s


def _prose(text):
    lines, out, run = text.split("\n"), [], []

    def flush():
        if run:
            out.append(_inline("\n".join(run)))
            run.clear()
    i = 0
    while i < len(lines):
        line = lines[i]
        if TABLE_ROW.match(line) and i + 1 < len(lines) and TABLE_RULE.match(lines[i + 1]):
            flush()
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and TABLE_ROW.match(lines[i]):
                rows.append(_cells(lines[i]))
                i += 1
            out.append(_table(rows))
            continue
        if re.match(r"^\s*>", line):
            flush()
            quote = []
            while i < len(lines) and re.match(r"^\s*>", lines[i]):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            inner = "\n".join(quote)
            out.append("<blockquote>" + _inline(inner.replace("`", "")) + "</blockquote>")
            continue
        run.append(line)
        i += 1
    flush()
    return "\n".join(out)


def md_to_html(md):
    """An agent's Markdown -> Telegram HTML. Anything Telegram rejects is resent as plain text,
    so this only has to be usually right."""
    out = []
    for seg in re.split(r"(^\s*```[^\n]*\n.*?^\s*```\s*$)", md, flags=re.S | re.M):
        block = re.match(r"\s*```[^\n]*\n(.*?)^\s*```\s*$", seg, re.S | re.M)
        if block:
            out.append("<pre>" + esc(block[1].rstrip("\n")) + "</pre>")
        elif seg:
            lead = seg[:len(seg) - len(seg.lstrip("\n"))]
            trail = seg[len(seg.rstrip("\n")):] if seg.strip() else ""
            out.append(lead + _prose(seg.strip("\n")) + trail)
    return "".join(out)


FOLD_OVER = 900  # a reply longer than this shows its start, the rest behind "Show more"


def folded(md):
    """md_to_html, with a long reply's tail in a collapsed quote. Telegram does not allow code
    blocks or quotes inside one, so a reply that has any is shown whole."""
    if len(md) <= FOLD_OVER or re.search(r"^\s*(```|>)", md, re.M):
        return md_to_html(md)
    lines = md.split("\n")  # a table is what was asked for: never hide it
    if any(TABLE_ROW.match(a) and TABLE_RULE.match(b) for a, b in zip(lines, lines[1:])):
        return md_to_html(md)
    cut = md.find("\n\n", 200)
    if cut < 0 or cut > FOLD_OVER:
        cut = md.rfind("\n", 0, FOLD_OVER)
    if cut < 100 or len(md) - cut < 300:
        return md_to_html(md)
    rest = md_to_html(md[cut:].strip("\n"))
    if "<pre>" in rest:  # a narrow table
        return md_to_html(md)
    rest = rest.replace("<code>", "").replace("</code>", "")
    return md_to_html(md[:cut].rstrip()) + "\n<blockquote expandable>" + rest + "</blockquote>"


# ---- approval cards ------------------------------------------------------------------------

CARD_ROOM = 2600


def _fit(text, room=CARD_ROOM):
    """Both ends of something long: what is being approved must not hide its start or its end."""
    if len(text) <= room:
        return text
    head = room * 2 // 3
    tail = room - head
    return f"{text[:head]}\n\n… {len(text) - room} characters not shown …\n\n{text[-tail:]}"


def _diff(old, new):
    lines = difflib.unified_diff(str(old).splitlines(), str(new).splitlines(), lineterm="", n=2)
    out = []
    for line in lines:
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            if out:
                out.append("⋯")
            continue
        out.append(line)
    return "\n".join(out)


def _name(path):
    return re.split(r"[\\/]", str(path).rstrip("\\/"))[-1]


def approval_parts(who, tool, tool_input):
    """(question, path or "", what would happen) for a permission request."""
    if tool == "MacApp":  # the assistant on the Mac's screen (/mac)
        lines = [f"{label}: {tool_input[key]}" for key, label in
                 (("app", "In"), ("it typed", "Typed"), ("you said", "You asked")) if tool_input.get(key)]
        return f"{tool_input.get('do') or 'Do this'}?", "", _fit("\n".join(lines))
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if tool_input.get("command"):
        command = tool_input["command"]
        command = " ".join(map(str, command)) if isinstance(command, list) else str(command)
        return f"Allow {who} to run a command?", "", _fit(command)
    edits = tool_input.get("edits") or ([tool_input] if "old_string" in tool_input else [])
    if path and edits and all(isinstance(e, dict) and "new_string" in e for e in edits):
        diff = "\n⋯\n".join(_diff(e.get("old_string", ""), e["new_string"]) for e in edits)
        return f"Allow {who} to edit {_name(path)}?", path, _fit(diff)
    if path and isinstance(tool_input.get("content"), str):
        body = "\n".join("+" + line for line in tool_input["content"].splitlines())
        return f"Allow {who} to write {_name(path)}?", path, _fit(body)
    if path:
        return f"Allow {who} to use {tool} on {_name(path)}?", path, ""
    import json
    return f"Allow {who} to use {tool}?", "", _fit(json.dumps(tool_input, indent=1, ensure_ascii=False))


# A message body may carry one monospace block after this mark: "[name] text<MONO>code".
MONO = "\x1e"


def with_mono(text):
    head, _, code = text.partition(MONO)
    out = esc(head)
    if code.strip():
        out += "\n<pre>" + esc(code.strip("\n")) + "</pre>"
    return out


CARD_DONE = {
    "allowed": "✅ Allowed",
    "denied": "❌ Denied",
    "terminal": "✓ Answered on the {machine}",
    "closed": "✓ Closed: no longer waiting",
    "expired": "⌛ Expired. Nothing was decided; it is still waiting at the {machine}",
    "orphaned": "✓ Closed: AgentBridge restarted. Answer it at the {machine}",
    "answered": "✅ Answered",
}


# ---- a finished reply ----------------------------------------------------------------------

def took(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def reply_header(session, title, who, seconds=None):
    bits = [b for b in (session if title else "", who, took(seconds) if seconds is not None else "") if b]
    head = f"<b>✅ {esc(title or session)}</b>"
    return head + ("\n<i>" + esc(" · ".join(bits)) + "</i>" if bits else "")
