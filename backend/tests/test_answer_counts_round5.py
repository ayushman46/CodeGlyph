"""Counts an answer quotes come from the data (simulated customer round 5).

* R5-17 "Find every place that calls make_context": the exact search
  counts calls, declarations and comment or docstring mentions per file,
  so the answer does not add up windows itself ("11 places ... core.py (4
  calls)" for 3 calls), and documentation matches outside the evidence are
  counted and named instead of dropped silently.
* R5-18 "What would break if I rename SecureCookieSessionInterface?": the
  change impact evidence splits affected test files into direct and
  indirect importers and shows the import lines a rename breaks first (a
  test module importing the class by name) as citable windows.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from agent.agent import exact_search_notes
from api import query_router
from api.query_router import build_citations
from retrieval.retriever import build_evidence_plan
from test_import_following import ImportFollowingStoreCase, _line_of

CORE = (
    '"""Core."""\n\n\n'
    "class Command:\n"
    "    #: The context class to create with :meth:`make_context`.\n"
    "    context_class = dict\n\n"
    "    def make_context(self, info_name, args, parent=None, **extra):\n"
    '        """Create a new context. Prefer ``make_context`` over the class."""\n'
    "        return self.context_class()\n\n"
    "    def main(self, args=None):\n"
    "        with self.make_context('cli', args) as ctx:\n"
    "            return ctx\n\n\n"
    "class Group(Command):\n"
    "    def invoke(self, ctx):\n"
    "        sub_ctx = self.make_context('sub', [], parent=ctx)\n"
    "        other = self.make_context(\n"
    "            'other', [], parent=ctx,\n"
    "        )\n"
    "        return sub_ctx, other\n"
)
CLICK_LIKE = {
    "src/clk/core.py": CORE,
    "tests/test_basic.py": "from clk.core import Command\n\n\ndef test_ctx():\n    with Command().make_context('foo', []) as ctx:\n        assert ctx\n",
    "docs/exceptions.md": "# Exceptions\n\nCall it yourself:\n\n    ctx = command.make_context(\"name\", [\"args\"])\n",
}

SESSIONS = (
    "class SessionInterface:\n    pass\n\n\n"
    "class SecureCookieSessionInterface(SessionInterface):\n"
    '    """The default session interface."""\n'
)
FLASK_LIKE = {
    "flask/__init__.py": "",
    "flask/sessions.py": SESSIONS,
    "flask/app.py": (
        "from .sessions import SecureCookieSessionInterface\n"
        "from .sessions import SessionInterface\n\n\n"
        "class Flask:\n"
        "    session_interface: SessionInterface = SecureCookieSessionInterface()\n"
    ),
    "flask/ctx.py": "from .sessions import SessionInterface\n\n\ndef open_session(si: SessionInterface):\n    return si\n",
    "tests/test_reqctx.py": (
        "import pytest\n\n"
        "from flask.sessions import SecureCookieSessionInterface\n\n\n"
        "def test_session_dynamic_cookie_name():\n"
        "    class PathAware(SecureCookieSessionInterface):\n"
        "        pass\n"
    ),
    "tests/test_basic.py": "from flask.app import Flask\n\n\ndef test_app():\n    assert Flask\n",
}


class ExhaustiveCountTests(ImportFollowingStoreCase):
    async def test_counts_per_file_separate_calls_from_declarations_and_comments(self):
        repo_id = await self.add_repo(CLICK_LIKE)
        chunks = await self.retrieve(repo_id, "Find every place that calls make_context.")
        plan = chunks[0]["_evidence_plan"]
        by_file = {item["path"]: item for item in plan["exact_search"]["by_file"]}
        core = by_file["src/clk/core.py"]
        self.assertEqual(core["calls"], [_line_of(CORE, "self.make_context('cli'"), _line_of(CORE, "self.make_context('sub'"),
                                         _line_of(CORE, "other = self.make_context(")])
        self.assertEqual(core["declarations"], [_line_of(CORE, "def make_context")])
        self.assertEqual(core["comments"], [_line_of(CORE, "#: The context class"), _line_of(CORE, "Prefer ``make_context``")])
        self.assertEqual(by_file["tests/test_basic.py"]["calls"], [5])
        # The documentation example is outside the evidence, and counted.
        self.assertNotIn("docs/exceptions.md", by_file)
        self.assertEqual(plan["exact_search"]["docs_left_out"],
                         {"lines": 1, "files": [{"path": "docs/exceptions.md", "lines": 1}]})
        notes = " ".join(exact_search_notes(plan))
        self.assertIn("calls: 4 in 2 files (`src/clk/core.py` 3:", notes)
        self.assertIn("declarations: 1 in 1 file", notes)
        self.assertIn("mentions in comments or docstrings: 2 in 1 file", notes)
        self.assertIn("1 more matching lines are in documentation files", notes)
        self.assertIn("`docs/exceptions.md` (1 line)", notes)


class ChangeImpactDepthTests(ImportFollowingStoreCase):
    async def test_rename_impact_separates_direct_tests_and_shows_the_imports_a_rename_breaks(self):
        repo_id = await self.add_repo(FLASK_LIKE)
        question = "What would break if I rename SecureCookieSessionInterface?"
        plan = build_evidence_plan(question)
        evidence = await query_router.change_impact_evidence(self.store, {"id": repo_id}, question, plan)
        summary, *windows = evidence
        self.assertEqual(summary["_synthetic"], "change_impact_summary")
        self.assertIn("1 import flask/sessions.py directly and 1 import it indirectly", summary["content"])
        self.assertIn("Test files that import it directly (path:line of the import): tests/test_reqctx.py:3",
                      summary["content"])
        self.assertIn("tests/test_basic.py (via flask/app.py)", summary["content"])
        spans = {(item["file_path"], item["start_line"]) for item in windows}
        # The test module's import of the class and the app's import are citable.
        self.assertIn(("tests/test_reqctx.py", 3), spans)
        self.assertIn(("flask/app.py", 1), spans)
        # ctx.py imports only SessionInterface and is not a test file.
        self.assertNotIn("flask/ctx.py", {item["file_path"] for item in windows})
        self.assertEqual(plan["change_impact"]["direct_test_files"], 1)
        self.assertEqual(plan["change_impact"]["indirect_test_files"], 1)
        notes = " ".join(exact_search_notes(plan))
        self.assertIn("1 import flask/sessions.py directly and 1 only indirectly", notes)
        self.assertIn("never the generated summary", notes)
        cited = {item["file_path"] for item in build_citations(evidence, {"github_url": ""})}
        self.assertIn("tests/test_reqctx.py", cited)


if __name__ == "__main__":
    unittest.main()
