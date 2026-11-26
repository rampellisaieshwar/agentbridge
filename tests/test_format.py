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


if __name__ == "__main__":
    unittest.main(verbosity=1)
