"""Hostile text must not make a regex stall the single API process.

Three patterns run synchronously on the event loop over text an outsider
controls: indexed repository code, GitHub issue bodies and the question. Each
used to backtrack exponentially or quadratically; these cases pin the linear
forms and the matches the callers rely on.
"""

import time
import unittest

from agent import conventions, quality
from api import github_router, query_router
from retrieval import retriever

# The old patterns needed seconds to days on these inputs; the fixed ones need
# about a millisecond, so one second is a generous ceiling on a slow machine.
TIME_LIMIT_SECONDS = 1.0


class _Timed(unittest.TestCase):
    def timed(self, function, *args):
        started = time.perf_counter()
        result = function(*args)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, TIME_LIMIT_SECONDS, f"took {elapsed:.2f}s")
        return result


class StringLiteralInIndexedCodeTests(_Timed):
    def test_unterminated_literal_full_of_backslashes_returns_promptly(self):
        for quote in ('"', "'", "`"):
            line = "x = " + quote + "\\" * 200
            self.assertEqual(self.timed(query_router._code_text, line), line)

    def test_odd_backslash_run_and_many_lines_return_promptly(self):
        content = "\n".join('x = "' + "\\" * 201 + "a" for _ in range(50))
        self.timed(query_router._code_text, content)

    def test_member_reference_check_survives_hostile_chunk(self):
        chunks = [{"file_path": "app.js", "content": 'const express = require("express")\nx = "' + "\\" * 300}]
        self.timed(query_router.is_member_reference, "express.json", chunks)

    def test_literal_text_is_still_removed(self):
        self.assertEqual(query_router._code_text('a = "foo.bar" + b'), 'a = "" + b')
        self.assertEqual(query_router._code_text("a = 'it\\'s foo.bar' + b"), "a = '' + b")
        self.assertEqual(query_router._code_text('a = "say \\"hi\\" x.y" + `t.u`'), 'a = "" + ``')
        self.assertEqual(query_router._code_text('a = "it\'s" + c.d'), 'a = "" + c.d')
        self.assertEqual(query_router._code_text("# note.one\nvalue = thing.call() # tail.two"), "value = thing.call()")

    def test_escaped_quote_does_not_close_a_literal(self):
        # The closing quote is escaped, so the literal is unterminated and stays.
        self.assertEqual(query_router._code_text('a = "\\" + b.c'), 'a = "\\" + b.c')


class InlineCallInIssueTextTests(_Timed):
    def test_long_call_chain_with_trailing_text_returns_promptly(self):
        hostile = "a()" + ".b()" * 80 + " x"
        self.assertIsNone(self.timed(quality._INLINE_CALL.match, hostile))

    def test_reproduction_cases_survives_hostile_backtick_span(self):
        body = "It fails: `" + "a()" + ".b()" * 70 + " x`"
        self.assertEqual(self.timed(quality.reproduction_cases, body), [])

    def test_comment_line_with_hostile_chain_returns_promptly(self):
        note = "a()" + ".b()" * 80 + " x"
        self.assertEqual(self.timed(quality._comment_text, "# " + note), note)

    def test_hostile_comment_inside_fenced_code_returns_promptly(self):
        body = "It fails:\n\n```python\n# " + "a()" + ".b()" * 80 + " x\nparse('1 2')\n```\n"
        self.timed(quality.reproduction_cases, body)

    def test_calls_still_match(self):
        for text in (
            "print(x)",
            "foo.bar(1, 2);",
            "a().b().c()",
            "$.get('/x').then(done);",
            "client.get('/a').json()",
            "f(g(1)).h(2)",
        ):
            self.assertIsNotNone(quality._INLINE_CALL.match(text), text)
        for text in ("a().b() x", "port = 9050", "see foo(1) here", "(x)", "a().b", "f(1);;"):
            self.assertIsNone(quality._INLINE_CALL.match(text), text)

    def test_commented_out_call_is_still_not_a_note(self):
        self.assertEqual(quality._comment_text("# print(x)"), "")
        self.assertEqual(quality._comment_text("// a().b().c();"), "")
        self.assertEqual(quality._comment_text("# raises ValueError"), "raises ValueError")

    def test_quoted_failing_call_is_still_a_case(self):
        cases = quality.reproduction_cases("It fails: `parse('1 2').strip()` raises an error.")
        self.assertEqual([case["code"] for case in cases], ["parse('1 2').strip()"])


class NarrativeWordingInQuestionTests(_Timed):
    def test_newline_padded_question_returns_promptly(self):
        terms = self.timed(retriever.search_terms, "why" + "\n" * 7990 + "x")
        self.assertIsInstance(terms, list)

    def test_other_whitespace_padding_returns_promptly(self):
        for filler in ("\r\n", " \n", "\n\t", ".\n", " ", "\t"):
            question = "why" + filler * (7990 // len(filler)) + "trace"
            self.timed(retriever.search_terms, question)

    def test_instruction_word_after_blank_lines_is_still_dropped(self):
        for question in (
            "Hello.\n\n  Trace the call path of upload_file",
            "Hello.\n\n\n\nTrace the call path of upload_file",
            "Hello. \n\t Trace the call path of upload_file",
            "Trace the call path of upload_file",
            "  Please, trace the call path of upload_file",
            "Hello. Could you trace the call path of upload_file",
        ):
            terms = retriever.search_terms(question)
            self.assertNotIn("trace", terms, question)
            self.assertIn("upload_file", terms, question)

    def test_code_shaped_use_of_the_word_is_kept(self):
        self.assertIn("trace", retriever.search_terms("Where is trace(request) defined"))


class PullRequestMarkdownTests(_Timed):
    """The PR body comes from the client, the template from the indexed repository."""

    FILES = [{"file_path": "a.py", "action": "modify", "summary": "Fix it"}]

    def finalize(self, body, template=""):
        return conventions.finalize_pr_body(body, template=template, summary="Fix it.", files=self.FILES, validation=["Run it"])[0]

    def test_heading_padded_with_spaces_returns_promptly(self):
        hostile = "# a" + " " * 19_000 + "x"
        self.assertEqual(self.timed(github_router._headings, hostile), {"a x": "a x"})
        self.assertEqual(len(self.timed(conventions.template_headings, hostile)), 1)
        self.timed(self.finalize, "", hostile)
        self.timed(self.finalize, hostile, hostile)
        self.timed(conventions.note_tests_not_run, hostile)

    def test_unclosed_comments_return_promptly(self):
        hostile = "<!--" * 16_384
        self.assertEqual(self.timed(conventions.template_headings, hostile), [])
        self.timed(self.finalize, "", hostile)
        self.timed(self.finalize, hostile)

    def test_blank_lines_and_padded_keywords_return_promptly(self):
        self.timed(self.finalize, "", "a" + "\n" * 60_000 + "b\n# Summary\n")
        self.timed(conventions.untick, "\n" * 60_000 + "x")
        self.timed(lambda: conventions.ensure_issue_reference("fix" + " " * 19_000 + "x", "#1", closes=True))

    def test_neutralising_hostile_text_returns_promptly(self):
        for hostile in ("![" * 10_000, "<img" * 5_000, "`" * 20_000, "` `` " * 4_000, "fix" + " " * 19_000, "@a/" + "." * 19_000,
                        "fix a/" + "a" * 19_000, "[](" * 6_000, "```\n" * 5_000, "a.a." * 5_000 + "/", "issue 1, " * 2_000,
                        "<img " * 4_000 + ">", '<img alt=" ' * 2_000 + ">", "![a](" + "x" * 19_000):
            with self.subTest(hostile=hostile[:12]):
                self.timed(conventions.neutralise_references, hostile, set())
                self.timed(conventions.mentioned_references, hostile)
                self.timed(github_router._CLOSING_KEYWORD.findall, hostile)

    def test_headings_and_comments_still_parse(self):
        self.assertEqual(github_router._headings("## Title ##\n```\n# code\n```\n#  Two   words \n##\n# #"),
                         {"title": "Title", "two words": "Two words"})
        template = "<!-- one\n# hidden\n-->\n## Title ##\ntext\n### C\r\n"
        self.assertEqual(conventions.template_headings(template), ["Title", "C"])
        self.assertTrue(conventions.follows_template("## title\nx\n### c ###", template))
        self.assertEqual(conventions._strip_html_comments("a<!-- x\ny -->b<!---->c<!-- open"), "abc<!-- open")
        self.assertNotIn("hidden", self.finalize("<!-- hidden\nnote -->## Summary\nDone."))


if __name__ == "__main__":
    unittest.main()
