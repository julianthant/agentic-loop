import ast
from pathlib import Path
from unittest import TestCase

from fleet.github.client import GitHub
from fleet.post_signature import FLEET, lease_signature, posted_by, same_post, signed, unsigned
from tests.github.fake import FakeGh

ROOT = Path(__file__).resolve().parents[2]


class PostSignatureTest(TestCase):
    def test_a_session_signs_with_its_agent_display_name_and_role(self):
        self.assertEqual(posted_by("claude/claude-opus-5-5/medium", "coder"), "Posted by Claude (coder)")
        self.assertEqual(posted_by("codex/gpt-6/xhigh", "reviewer"), "Posted by Codex (reviewer)")
        self.assertEqual(lease_signature({"role": "advisor", "session": {"route": "grok/grok-4.7/xhigh"}}),
                         "Posted by Grok (advisor)")

    def test_without_a_session_the_loop_signs_as_fleet(self):
        self.assertEqual(FLEET, "Posted by Fleet")
        self.assertEqual(posted_by(None, "reviewer"), FLEET)
        self.assertEqual(posted_by("", "coder"), FLEET)
        self.assertEqual(lease_signature(None), FLEET)

    def test_the_signature_is_the_last_line_after_a_blank_line(self):
        self.assertEqual(signed("Escalation 1: stuck\nHead: abc\n", FLEET), "Escalation 1: stuck\nHead: abc\n\nPosted by Fleet")

    def test_a_body_that_already_ends_like_a_signature_is_still_recognised_on_retry(self):
        body = "Findings\n\nPosted by Claude (reviewer)"
        posted = signed(body, "Posted by Claude (reviewer)")
        self.assertEqual(unsigned(posted), body)
        self.assertTrue(same_post(posted, body))

    def test_unsigned_returns_the_body_that_was_signed(self):
        for body in ("One line", "First\nTier: normal\n\nFindings\nmore", "Ruling: approved abc1234"):
            for by in (FLEET, "Posted by Claude (coder)", "Posted by Codex (reviewer)"):
                self.assertEqual(unsigned(signed(body, by)), body)
                self.assertEqual(unsigned(signed(body, by).replace("\n", "\r\n")), body.replace("\n", "\r\n"))

    def test_unsigned_leaves_a_body_without_a_signature_unchanged(self):
        for body in ("Body\n", "Body", "", "Posted by Fleet", "Body\nPosted by Fleet", "Body\n\nPosted by someone else",
                     "Body\n\nPosted by Fleet\n\nmore"):
            self.assertEqual(unsigned(body), body)
        self.assertEqual(unsigned(None), "")

    def test_comment_posts_the_signed_body(self):
        gh = FakeGh()
        GitHub(gh).comment("team/project", 7, "Hello", by="Posted by Claude (coder)")
        self.assertEqual(gh.calls, [("POST repos/team/project/issues/7/comments",
                                     {"body": "Hello\n\nPosted by Claude (coder)"})])

    def test_comment_requires_a_signature(self):
        with self.assertRaises(TypeError):
            GitHub(FakeGh()).comment("team/project", 7, "Hello")

    def test_every_comment_call_in_fleet_names_its_signature(self):
        unsigned_calls = []
        for path in sorted((ROOT / "fleet").rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "comment"
                        and not any(keyword.arg == "by" for keyword in node.keywords)):
                    unsigned_calls.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(unsigned_calls, [])
