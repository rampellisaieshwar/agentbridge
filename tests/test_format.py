#!/usr/bin/env python3
"""Redaction, splitting and Markdown->HTML. Run: .venv/bin/python tests/test_format.py"""
import os, re, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", __import__("tempfile").mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import bridge as B

FAKE_BOT_TOKEN = "1234567890:AAFakeTokenXyZ09sdfLKJqwe8723HJKsdf"


class Redact(unittest.TestCase):
    def test_paths_survive(self):
        for p in ("/Users/someone/projects/app/src/bridge/server.py",
                  "~/notes/work/projects/end-of-day-shutdown-checklist.md",
                  "src/components/navigation/very_long_component_name_here.tsx",
                  "test_redaction_of_really_long_snake_case_function_names"):
            self.assertEqual(B.redact(p), p)

    def test_secrets_go(self):
        for s, gone in ((FAKE_BOT_TOKEN, "AAFakeToken"), ("aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5",
                        "aB3dE5"), ("OPENAI_API_KEY=abc123", "abc123"), ("deadbeef" * 5, "deadbeef"),
                        ("sk-ant-api03-AAAAAAAAAAAAAAAAAAAA", "AAAAAAAA")):
            self.assertNotIn(gone, B.redact(s), s)

    def test_secret_inside_path_goes(self):
        out = B.redact("/tmp/aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5/file")
        self.assertEqual(out, "/tmp/[blob]/file")


class Split(unittest.TestCase):
    def test_short_is_one_part(self):
        self.assertEqual(B.split_message("hello"), ["hello"])

    def test_paragraph_breaks_and_nothing_lost(self):
        paras = [f"Paragraph {i}. " + "word " * 120 for i in range(30)]
        text = "\n\n".join(paras)
        parts = B.split_message(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= B.PART + 20 for p in parts))
        self.assertTrue(all(p.startswith("Paragraph") for p in parts))  # cut at paragraph starts
        self.assertEqual(re.sub(r"\s+", " ", " ".join(parts)), re.sub(r"\s+", " ", text))

    def test_code_block_reopened(self):
        text = "Intro\n\n```python\n" + "\n".join(f"x{i} = {i}" for i in range(800)) + "\n```\n\nEnd"
        parts = B.split_message(text)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertEqual(len(re.findall(r"^\s*```", p, re.M)) % 2, 0, p[:80])
        self.assertTrue(parts[1].startswith("```python"))

    def test_no_spaces_hard_cut(self):
        parts = B.split_message("x" * 10000)
        self.assertEqual("".join(parts), "x" * 10000)


class Html(unittest.TestCase):
    def test_basics(self):
        out = B.md_to_html("# Title\n**bold** and `a<b>` here\n- item\n```\nif a < b: pass\n```")
        self.assertIn("<b>Title</b>", out)
        self.assertIn("<b>bold</b>", out)
        self.assertIn("<code>a&lt;b&gt;</code>", out)
        self.assertIn("• item", out)
        self.assertIn("<pre>if a &lt; b: pass</pre>", out)

    def test_no_markup_inside_code(self):
        self.assertIn("<code>**not bold**</code>", B.md_to_html("`**not bold**`"))

    def test_session_tag_kept_for_reply_routing(self):
        self.assertTrue(B.md_to_html("[demo] Done:\nhi").startswith("[demo] Done:"))


class TelegramLook(unittest.TestCase):
    T = B.tgui

    def test_links(self):
        self.assertIn('<a href="https://x.dev/a_b?q=1">the docs</a>', B.md_to_html("see [the docs](https://x.dev/a_b?q=1)"))
        self.assertEqual(B.md_to_html("see [app.py](src/app.py:12)"), "see app.py")

    def test_italic_but_not_globs_or_maths(self):
        self.assertEqual(B.md_to_html("this is *new* here"), "this is <i>new</i> here")
        for plain in ("run *.py and *.txt", "2 * 3 * 4", "a_b_c"):
            self.assertNotIn("<i>", B.md_to_html(plain))

    def test_strike_and_quote(self):
        self.assertIn("<s>old</s>", B.md_to_html("~~old~~ new"))
        self.assertIn("<blockquote>careful &lt;now&gt;\nplease</blockquote>", B.md_to_html("> careful <now>\n> please"))

    def test_narrow_table_is_aligned(self):
        out = B.md_to_html("| OS | Tests |\n|---|---|\n| Mac | pass |\n| Linux | fail |")
        self.assertIn("<pre>OS     Tests\n", out)
        self.assertIn("Mac    pass", out)
        self.assertNotIn("|", out)

    def test_wide_table_becomes_rows(self):
        out = B.md_to_html("| File | What changed | Why it changed |\n|--|--|--|\n| `auth.py` | the timeout is 120 | logins were failing |")
        self.assertIn("<b>auth.py</b>\n  What changed: the timeout is 120\n  Why it changed: logins were failing", out)

    def test_a_question_as_column_name_gets_no_colon(self):
        out = B.md_to_html("| Model | What we already know | Fine-tune it? |\n|--|--|--|\n| PicoDet | never tried here | No, low odds |")
        self.assertIn("Fine-tune it? No, low odds", out)

    def test_a_pipe_alone_is_not_a_table(self):
        self.assertIn("| grep x |", B.md_to_html("| grep x |"))

    def test_fold(self):
        short = "hello"
        self.assertNotIn("expandable", self.T.folded(short))
        long = "The answer. " * 30 + "\n\n" + "Detail line. " * 100
        self.assertIn("<blockquote expandable>", self.T.folded(long))
        self.assertNotIn("expandable", self.T.folded(long + "\n```\ncode\n```"))

    def test_a_reply_with_a_table_is_not_folded(self):
        wide = "| Model | What it is | Accuracy on shelves |\n|---|---|---|\n| YOLO11n v6 | the one in the app | 0.91 |"
        md = "The answer. " * 30 + "\n\n" + wide + "\n\n" + "Detail line. " * 100
        self.assertNotIn("expandable", self.T.folded(md))

    def test_edit_card_shows_the_diff(self):
        q, path, detail = self.T.approval_parts("Claude", "Edit", {"file_path": "/p/src/auth.py",
                          "old_string": "a = 1\ntimeout = 30", "new_string": "a = 1\ntimeout = 120"})
        self.assertEqual(q, "Allow Claude to edit auth.py?")
        self.assertEqual(path, "/p/src/auth.py")
        self.assertIn("-timeout = 30\n+timeout = 120", detail)

    def test_multiedit_and_write(self):
        _, _, detail = self.T.approval_parts("Claude", "MultiEdit", {"file_path": "a.py", "edits": [
            {"old_string": "one", "new_string": "uno"}, {"old_string": "two", "new_string": "dos"}]})
        self.assertIn("+uno", detail); self.assertIn("+dos", detail)
        q, _, detail = self.T.approval_parts("Codex", "Write", {"file_path": "C:\\x\\n.txt", "content": "l1\nl2"})
        self.assertEqual((q, detail), ("Allow Codex to write n.txt?", "+l1\n+l2"))

    def test_long_command_keeps_both_ends(self):
        _, _, detail = self.T.approval_parts("agy", "Bash", {"command": "echo start " + "x" * 6000 + " && rm end"})
        self.assertTrue(detail.startswith("echo start"))
        self.assertTrue(detail.endswith("&& rm end"))
        self.assertIn("characters not shown", detail)

    def test_reply_header(self):
        self.assertEqual(self.T.reply_header("winit-2", "Fix <login>", "Claude", 192),
                         "<b>✅ Fix &lt;login&gt;</b>\n<i>winit-2 · Claude · 3m 12s</i>")
        self.assertEqual(self.T.reply_header("x", "", ""), "<b>✅ x</b>")


if __name__ == "__main__":
    unittest.main(verbosity=1)
