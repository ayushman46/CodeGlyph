"""Model-written PR text must not close issues, notify people or load images the user never asked for.

The model reads issue bodies and repository files, so an outsider can steer
the title, body and commit message that are published from the user's account.
"""

import unittest

from agent.conventions import (
    CONVENTIONAL_TITLE,
    clip_text,
    ensure_issue_reference,
    mentioned_references,
    neutralise_references,
    neutralise_title,
)
from api.github_router import _pr_conventions
from test_edit_quality_support import KyEditorCase, code_edit

REPO = "sindresorhus/ky"


class NeutraliseBodyTests(unittest.TestCase):
    def body(self, text, allowed=(), **options):
        return neutralise_references(text, set(allowed), repository=REPO, **options)

    def test_the_reported_body(self):
        text = self.body("Fix it. Closes #1, closes #2. cc @torvalds ![x](https://evil.example/p.png)", {"#7"})
        self.assertEqual(text, "Fix it. Refs #1, refs #2. cc `@torvalds` x")
        self.assertTrue(ensure_issue_reference(text, "#7", closes=False).startswith("Refs #7\n\n"))

    def test_allowed_references_still_close_in_every_spelling(self):
        for text in ("Fixes #42", "Closes #4.", "closes: #42", "Resolves sindresorhus/ky#42",
                     "Fixes https://github.com/sindresorhus/ky/issues/42", "Refs #12", "Prefixes #12"):
            self.assertEqual(self.body(text, {"#42", "#4"}), text)

    def test_other_closing_forms_only_link(self):
        for text, expected in (
            ("Fixes other/repo#42", "Refs other/repo#42"),
            ("closed: #9", "refs: #9"),
            ("Resolves\n#9", "Refs\n#9"),
            ("**Fixes** #9", "**Refs** #9"),
            ("fixes https://github.com/a/b/issues/3", "refs https://github.com/a/b/issues/3"),
            ("Fixes #420", "Refs #420"),
        ):
            self.assertEqual(self.body(text, {"#42"}), expected)

    def test_emails_code_and_wanted_mentions_are_untouched(self):
        for text in ("Mail dev@example.com", "Use `@property` and `closes #9`", "```py\n@cache\n# fixes #9\n```\nDone",
                     "- step:\n  ```\n  @cache\n  ```\n", "See https://x.dev/@name"):
            self.assertEqual(self.body(text), text)
        self.assertEqual(self.body("cc @alice @org/team", keep="Ask @alice"), "cc @alice `@org/team`")

    def test_text_that_only_looks_like_code_is_still_neutralised(self):
        for text in (
            "`a\nb` @evil `c",                       # a span over two lines, then a live mention
            "\\` @evil `",                             # an escaped backtick opens nothing
            "` @evil",
            "| a | b |\n|---|---|\n| `x | @evil ` |",  # a table cell ends the span
            "<a title=\"`\">@evil <b title=\"`\">",
            "- x\n  ```\n  code\n@evil",              # the list item ends its fence
            "- ```\n  a\n  ```\n  @evil",
            "> ```\n@evil\n```",
            "  ```\ncode\n  ```\n  @evil",
            "<div>\n```\n</div>\n\n@evil",
            "`a\u2028\u2028` @evil `",
        ):
            with self.subTest(text=text):
                result = self.body(text)
                self.assertTrue("@evil" not in result or "`@evil`" in result, result)

    def test_images(self):
        keep = "![badge](https://ci.example/badge.svg)"
        for text in ("![a](https://github.com/a/b.png)", "![a](https://user-images.githubusercontent.com/1/2.png)",
                     "![a](docs/a.png)", keep, "`![a](https://evil.example/a.png)`"):
            self.assertEqual(self.body(text, keep=keep), text)
        for text in ("![a](https://evil.example/a.png \"t\")", '<img alt="a" src="https://evil.example/a.png">',
                     '<img alt="a" src="https://evil.example\\@github.com/a.png">', "![a](//evil.example/a.png)",
                     "![a](https://github.com.evil.example/a.png)", "![a](https://github.com@evil.example/a.png)"):
            self.assertEqual(self.body(text), "a", text)
        for text in ("![a][r]\n\n[r]: https://evil.example/a.png", "![a [b] c](https://evil.example/a.png)",
                     '<img alt="![a](https://evil.example/a.png)" src="https://evil.example/b.png">'):
            result = self.body(text)
            self.assertNotIn("![", result)
            self.assertNotIn("<img", result)

    def test_a_quoted_bracket_does_not_hide_an_image(self):
        for text in ('<img alt=">" src="https://evil.example/a.png">', "<img title='>' src=https://evil.example/a.png>",
                     '<img alt="<img src=https://evil.example/a.png>', '<img alt="src=\'"src="https://evil.example/a.png"title="\'">',
                     '<img alt="' + ">" * 3000 + '" src="https://evil.example/a.png">'):
            self.assertNotIn("<img", self.body(text), text[:60])
        kept = '<img alt="a > b" src="docs/a.png"> tail'
        self.assertEqual(self.body(kept), kept)

    def test_mentions_and_references_in_other_spellings(self):
        for text, expected in (
            ("_@evil_", "_`@evil`_"),
            ("\\@evil", "\\evil"),                     # a backtick after the backslash would be plain text
            ("&#64;evil &commat;evil", "`@evil` `@evil`"),
            ("<p>\ncc @evil\n</p>\n\n@evil", "<p>\ncc evil\n</p>\n\n`@evil`"),  # HTML blocks show backticks as text
            ("Closes &#35;9", "Refs #9"),
            ("Closes [#9](https://github.com/a/b/issues/9)", "Refs [#9](https://github.com/a/b/issues/9)"),
            ("`&#64;name`, dev_@example.com", "`&#64;name`, dev_@example.com"),
        ):
            self.assertEqual(self.body(text), expected)


class NeutraliseSubjectTests(unittest.TestCase):
    def test_titles_and_commits_keep_their_wording(self):
        for text, expected in (
            ("Fix parser (fixes #99, closes #100)", "Fix parser (fixes issue #99, closes issue #100)"),
            ("fix: #99", "fix: issue #99"),
            ("Bump @types/node", "Bump @types/node"),
            ("Thank @torvalds", "Thank torvalds"),
        ):
            self.assertEqual(neutralise_title(text, set()), expected)
        self.assertRegex(neutralise_title("fix: #99", set()), CONVENTIONAL_TITLE)
        self.assertEqual(neutralise_title("fix: #99", {"#99"}), "fix: #99")
        self.assertLessEqual(len(neutralise_title("Fix the parser and " + "x" * 30 + " so it closes #100 and more", set())), 72)

    def test_references_the_user_names(self):
        self.assertEqual(mentioned_references("Fix #12 and #13, issue 14, issues 15 and 16 and https://github.com/a/b/issues/3", REPO),
                         {"#12", "#13", "#14", "#15", "#16", "a/b#3"})

    def test_clipping_never_cuts_a_reference(self):
        self.assertEqual(clip_text("a\n\nFixes #1234", 10, "\n\n"), "a")
        self.assertEqual(clip_text("short", 10, "\n"), "short")


class ProposalTextTests(KyEditorCase):
    def propose(self, question, **reply):
        change = {"file_path": "source/utils/delay.ts", "action": "modify", "summary": reply.pop("file_summary", "Validate ms"),
                  "changes": [{"old": "\treturn new Promise(", "new": "\tvoid ms;\n\treturn new Promise("}]}
        other = {"file_path": "docs/delay.md", "action": "create", "summary": "Closes #55 cc @evil", "content": "# Delay\n"}
        return self.edit(question, [code_edit([change, other], **reply)], evidence=self.evidence("source/utils/delay.ts")).proposal

    def test_only_the_issues_the_user_asked_to_close_are_closed(self):
        proposal = self.propose(
            "Fix #12 and #13 in source/utils/delay.ts", title="Fix delay (fixes #99)",
            pr_body="## Summary\nCloses #12. Closes #13. Closes #99. cc @evil ![x](https://evil.example/p.png)",
        )
        body = proposal["pr_body"]
        self.assertIn("Closes #12. Closes #13. Refs #99. cc `@evil` x", body)
        self.assertEqual(proposal["title"], "Fix delay (fixes issue #99)")
        self.assertIn("loses issue #55 cc evil", proposal["commit_message"])
        for text in (body, proposal["title"], proposal["commit_message"]):
            self.assertNotRegex(text, r"(?i)(?:close|fixe)s #(?:55|99)")
            self.assertNotIn("evil.example", text)


class PushReportTests(unittest.TestCase):
    def detail(self, body):
        return [item["detail"] for item in _pr_conventions({}, title="x", body=body, commit_message="x", generated_body="")[1]]

    def test_every_closing_reference_is_listed(self):
        self.assertEqual(self.detail("Fixes #1, closes #2 and fixes #1; resolves https://github.com/a/b/issues/3"), [
            'The description says "Fixes #1", "closes #2", "resolves https://github.com/a/b/issues/3", so merging closes those issues.'])
        self.assertEqual(self.detail("Fixes #1"), ['The description says "Fixes #1", so merging closes that issue.'])


if __name__ == "__main__":
    unittest.main()
