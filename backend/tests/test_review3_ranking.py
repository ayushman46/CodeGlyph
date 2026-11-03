"""Regressions from the third independent review (general ranking, caeedab..HEAD).

* The "declares a question word" vote lifts at most two sections, the most
  specific first: one name made of several question words
  (``register_error_handler`` for "register an error handler") beats a
  file that merely declares many ``register_*`` names. Naming conventions
  are not topics: a first word that opens a large share of the repository's
  declarations (``test_*``), accessor verbs (get/set/handle) and the
  repository's own name.
* Keyword candidates keep the best tests and docs beside the code instead of
  ordering them after it, and documents that dominate the keyword evidence
  ("the recommended project layout") or a release-history question ("which
  version removed app.del") are not demoted below every code match.
* A bare shared file name (``__init__.py``) is chosen by the question's other
  words in the candidates' text before the package's main file; when that
  leaves several, all stay.
* Keyword-less method signatures are a JavaScript/TypeScript shape; in Java,
  Rust, PHP or Python files ``synchronized (lock) {`` or ``match (a, b) {``
  is control flow, not a declaration.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from api.query_router import build_context_with_coverage
from retrieval import retriever
from retrieval.code_search import file_outline, line_declaration
from test_import_following import ImportFollowingStoreCase, _covering, _line_of


def _declared_lifts(chunks: list[dict]) -> list[dict]:
    return [chunk for chunk in chunks if "declares_question_term" in (chunk.get("_retrieval_methods") or [])]


def _register_methods(count: int) -> str:
    return "".join(f"    def register_{name}(self, f):\n        self._{name}.append(f)\n        return f\n\n"
                   for name in ["blueprint", "template_filter", "template_global", "template_test", "url_rule",
                                "cli", "command"][:count])


FLASK_LIKE = {
    "pyproject.toml": '[project]\nname = "demo"\n',
    "src/demo/blueprints.py": "class Blueprint:\n    def register(self, app, options):\n        self.app = app\n\n"
                              + _register_methods(7),
    "src/demo/scaffold.py": (
        "class Scaffold:\n"
        "    def errorhandler(self, code_or_exception):\n"
        "        def decorator(f):\n"
        "            self.register_error_handler(code_or_exception, f)\n"
        "            return f\n"
        "        return decorator\n\n"
        "    def register_error_handler(self, code_or_exception, f):\n"
        "        \"\"\"Register a function to handle errors for the whole app.\"\"\"\n"
        "        exc_class, code = self._get_exc_class_and_code(code_or_exception)\n"
        "        self.error_handler_spec[None][code][exc_class] = f\n"
    ),
    "src/demo/app.py": "class App:\n" + "".join(
        f"    def handle_{name}(self, e):\n        \"\"\"Handle an error for the app.\"\"\"\n        return e\n\n"
        for name in ["exception", "http_exception", "user_exception", "url_build_error"]
    ),
    "src/demo/sansio_app.py": "class SansioApp:\n" + "".join(
        f"    def app_{name}(self, f):\n        \"\"\"Register for the whole app.\"\"\"\n        return f\n\n"
        for name in ["errorhandler", "template_filter", "template_global", "context_processor", "url_defaults"]
    ),
    **{f"tests/test_{index}.py": "".join(f"def test_{name}_{index}(app):\n    assert app\n\n"
                                         for name in ["create", "app_context", "register", "error_handler"])
       for index in range(30)},
}


PYTEST_LIKE = {
    "pyproject.toml": '[project]\nname = "demo"\n',
    "src/demo/app.py": "class Demo:\n    def __init__(self, name):\n        self.name = name\n",
    "tests/conftest.py": (
        "import pytest\n\nfrom demo.app import Demo\n\n\n"
        "@pytest.fixture\ndef app():\n    \"\"\"Create the app for each test.\"\"\"\n    return Demo('test')\n\n\n"
        "@pytest.fixture\ndef client(app):\n    return app.test_client()\n"
    ),
    **{f"tests/test_create_{index}.py": "".join(f"def test_create_{name}_{index}(app):\n    assert app\n\n"
                                                for name in ["app", "user", "post", "each"])
       for index in range(12)},
}


class DeclaredTermVoteTests(ImportFollowingStoreCase):
    async def test_a_name_made_of_the_question_words_is_lifted_and_the_vote_is_capped(self):
        repo_id = await self.add_repo(FLASK_LIKE)
        chunks = await self.retrieve(repo_id, "How do I register an error handler for the whole app?")
        lifted = _declared_lifts(chunks)
        self.assertLessEqual(len(lifted), retriever.DECLARED_SECTION_CAP)
        handler = _line_of(FLASK_LIKE["src/demo/scaffold.py"], "def register_error_handler")
        self.assertTrue(_covering(lifted, "src/demo/scaffold.py", handler))
        _, shown = build_context_with_coverage(chunks)
        self.assertTrue(_covering(shown[:2], "src/demo/scaffold.py", handler))

    async def test_test_functions_do_not_declare_the_words_after_test(self):
        repo_id = await self.add_repo(PYTEST_LIKE)
        self.assertIn("test", await retriever.declaration_conventions(self.store, repo_id))
        chunks = await self.retrieve(repo_id, "How do the pytest fixtures create the app for each test?")
        self.assertFalse([chunk["file_path"] for chunk in _declared_lifts(chunks)
                          if chunk["file_path"].startswith("tests/test_create_")])
        _, shown = build_context_with_coverage(chunks)
        self.assertTrue(any(source["file_path"] == "tests/conftest.py" for source in shown))

    def test_repository_conventions_need_a_large_share(self):
        # ``test_*`` in a pytest suite is a convention; ``retry*`` in ky
        # (a few per cent of its names) is a topic.
        names = [f"test_{index}" for index in range(30)] + [f"helper_{index}" for index in range(170)]
        self.assertGreaterEqual(30 / len(names), retriever.NAMING_CONVENTION_SHARE)
        self.assertLess(8 / 256, retriever.NAMING_CONVENTION_SHARE)
        self.assertEqual(retriever.callable_term_names("def test_create_user(app):\n", ["create"], {"test"}), {})
        self.assertEqual(retriever.callable_term_names("def create_user(app):\n", ["create"], {"test"}),
                         {"create": {"create_user"}})


class KeywordlessMethodLanguageTests(unittest.TestCase):
    def test_control_flow_in_other_languages_is_not_a_method(self):
        for line, path in (("        synchronized (lock) {", "src/Cache.java"),
                           ("        foreach (var item in items) {", "src/Cache.cs"),
                           ("        using (var stream = File.Open(path)) {", "src/Cache.cs"),
                           ("    match (a, b) {", "src/lib.rs"),
                           ("    elseif ($a) {", "src/a.php"),
                           ("    print(x) {", "tool.py"),
                           ("    assert(x) {", "src/check.kt")):
            self.assertIsNone(line_declaration(line, path), (line, path))
        self.assertEqual(line_declaration("\tasync #retry(): Promise<void> {", "source/core/Ky.ts"), ("retry", "method"))
        self.assertEqual(line_declaration("  render(props) {", "src/view.jsx"), ("render", "method"))

    def test_outlines_of_other_languages_have_no_control_flow_methods(self):
        java = "class Cache {\n    void put() {\n        synchronized (lock) {\n            x();\n        }\n    }\n}\n"
        names = [entry["name"] for entry in file_outline(java, "src/Cache.java")]
        self.assertNotIn("synchronized", names)
        rust = "fn pick(a: u8, b: u8) -> u8 {\n    match (a, b) {\n        _ => 0,\n    }\n}\n"
        self.assertNotIn("match", [entry["name"] for entry in file_outline(rust, "src/lib.rs")])


if __name__ == "__main__":
    unittest.main()
