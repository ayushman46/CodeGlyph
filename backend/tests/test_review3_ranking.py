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
* An answer path that is not in the index counts as an import path only for
  an import on a line the evidence shows, with the target's own file name
  and the extension the import is written with (or the ``.ts`` file a
  written ``.js`` resolves to): an invented ``lib/express.ts`` or
  ``examples/auth.js`` (for ``examples/auth/index.js``) stays flagged, and
  the answer text is labelled, never rewritten.
* A missing file in a folder of the repository's own package
  (``src/flask/aplication.py``) gets that folder's listing and stays
  flagged, even when an example's manifest declares a package of the
  folder's name.
* A dynamic import is found after a string holding ``//`` or ``#`` (a URL is
  not a comment), and a nested call is its whole argument
  (``require(path.join(dir, name))``).
* A declaration's end is not cut at a comment or string line written at
  column 0 inside its body, so a long window is never called whole.
* Keyword-less method signatures are a JavaScript/TypeScript shape; in Java,
  Rust, PHP or Python files ``synchronized (lock) {`` or ``match (a, b) {``
  is control flow, not a declaration.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from api.query_router import build_context_with_coverage, validate_answer_references
from retrieval import provenance, retriever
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


def _code_mentioning(word: str, index: int) -> str:
    return f"def helper_{index}(value):\n    \"\"\"Part of the {word} handling.\"\"\"\n    return value\n"


DOCS_LIKE = {
    "pyproject.toml": '[project]\nname = "demo"\n',
    "docs/patterns/packages.rst": (
        "Large Applications as Packages\n==============================\n\n"
        + "For a larger application, use a package instead of a module. The recommended project layout "
          "for a larger application puts the application in a package folder.\n\n" * 6
    ),
    **{f"src/demo/module_{index}.py": _code_mentioning("application", index) for index in range(48)},
}


HISTORY_LIKE = {
    "package.json": '{\n  "name": "demo"\n}\n',
    "History.md": "5.0.0 / 2024-09-09\n==================\n\n  * remove `app.del()`, use `app.delete()` instead\n"
                  "  * remove `req.param()`\n\n4.0.0 / 2014-04-09\n==================\n\n  * add `app.route()`\n",
    "lib/application.js": "var app = exports = module.exports = {};\n\n"
                          "app.delete = function del(path) {\n  return this.route(path);\n};\n",
    **{f"test/app.del.{index}.js": "describe('app.del', function () {\n  it('should be removed and replaced', "
                                   "function () {\n    app.del('/');\n  });\n});\n" for index in range(45)},
}


class AuxiliaryCandidateTests(ImportFollowingStoreCase):
    async def test_the_best_docs_stay_keyword_candidates_beside_the_code(self):
        repo_id = await self.add_repo(DOCS_LIKE, graph=False)
        question = "What is the recommended project layout for a larger application?"
        plan = retriever.build_evidence_plan(question, "general")
        rows = await retriever.sparse_search(self.store, repo_id, question, limit=40, plan=plan, demote_auxiliary=True)
        self.assertIn("docs/patterns/packages.rst", [row["file_path"] for row in rows])
        self.assertTrue(retriever.docs_dominate_keywords(rows))
        _, shown = build_context_with_coverage(await self.retrieve(repo_id, question))
        self.assertTrue(any(source["file_path"] == "docs/patterns/packages.rst" for source in shown))

    async def test_a_release_history_question_reaches_the_changelog(self):
        repo_id = await self.add_repo(HISTORY_LIKE, graph=False)
        question = "Which version removed app.del and what replaced it?"
        self.assertTrue(retriever.question_wants_docs(question))
        _, shown = build_context_with_coverage(await self.retrieve(repo_id, question))
        self.assertTrue(any(source["file_path"] == "History.md" for source in shown))

    def test_release_history_wording_is_narrow(self):
        for question in ("Which version of the p-retry package does source/core/Ky.ts use?",
                         "How does the pool release connections?", "What does version_option add?"):
            self.assertFalse(retriever.RELEASE_HISTORY_QUESTION_PATTERN.search(question), question)
        self.assertTrue(retriever.RELEASE_HISTORY_QUESTION_PATTERN.search("What changed in the 0.28.0 release?"))


TUTORIAL_LIKE = {
    "pyproject.toml": '[project]\nname = "demo"\n',
    "src/demo/__init__.py": "from .app import Demo as Demo\nfrom .blueprints import Blueprint as Blueprint\n",
    "src/demo/app.py": "class Demo:\n    pass\n",
    "src/demo/blueprints.py": "class Blueprint:\n    pass\n",
    "src/demo/json/__init__.py": "def dumps(value):\n    return str(value)\n",
    "examples/tutorial/flaskr/__init__.py": (
        "from demo import Demo\n\n\n"
        "def create_app():\n    app = Demo(__name__)\n\n"
        "    from . import auth\n    from . import blog\n\n"
        "    app.register_blueprint(auth.bp)\n    app.register_blueprint(blog.bp)\n    return app\n"
    ),
    "examples/tutorial/flaskr/blog.py": "from demo import Blueprint\n\nbp = Blueprint('blog', __name__)\n",
    "examples/tutorial/flaskr/auth.py": "from demo import Blueprint\n\nbp = Blueprint('auth', __name__)\n",
    "examples/celery/task_app/__init__.py": "from demo import Demo\n\n\ndef create_app():\n    return Demo('celery')\n",
    "tests/apps/blueprintapp/__init__.py": "from demo import Demo\n\napp = Demo(__name__)\n",
}


class BareNameContentTests(ImportFollowingStoreCase):
    async def test_the_question_words_in_the_text_choose_the_file(self):
        repo_id = await self.add_repo(TUTORIAL_LIKE)
        chunks = await self.retrieve(repo_id, "How does the blog blueprint in __init__.py get registered?")
        named = {chunk["file_path"] for chunk in chunks if "requested_file" in (chunk.get("_retrieval_methods") or [])}
        self.assertEqual(named, {"examples/tutorial/flaskr/__init__.py"})
        register = _line_of(TUTORIAL_LIKE["examples/tutorial/flaskr/__init__.py"], "register_blueprint(blog.bp)")
        _, shown = build_context_with_coverage(chunks)
        self.assertTrue(_covering(shown, "examples/tutorial/flaskr/__init__.py", register))

    def test_several_equally_matching_files_all_stay(self):
        candidates = sorted(path for path in TUTORIAL_LIKE if path.endswith("__init__.py"))
        contents = {path: TUTORIAL_LIKE[path] for path in candidates}
        # create_app is in two files, neither is the package's main source.
        self.assertIsNone(retriever.choose_bare_name_file(
            "How does create_app in __init__.py work?", "__init__.py", candidates, {"demo"}, contents))
        # Nothing in any text: the package's main source (round 7's rule).
        self.assertEqual(retriever.choose_bare_name_file(
            "What does __init__.py export?", "__init__.py", candidates, {"demo"}, contents), "src/demo/__init__.py")
        # A folder the question names still decides first.
        self.assertEqual(retriever.choose_bare_name_file(
            "What does the json __init__.py define?", "__init__.py", candidates, {"demo"}, contents),
            "src/demo/json/__init__.py")


EXPRESS_LIKE = {
    "package.json": '{\n  "name": "demo"\n}\n',
    "index.js": "'use strict';\n\nmodule.exports = require('./lib/express');\n",
    "lib/express.js": "exports = module.exports = createApplication;\n\nfunction createApplication() {\n  return {};\n}\n",
    "examples/auth/index.js": "var express = require('../../');\n\nvar app = module.exports = express();\n"
                              + "".join(f"app.get('/{index}', function (req, res) {{ res.end(); }});\n" for index in range(30)),
    "examples/index.js": "var auth = require('./auth');\n\nauth.listen(3000);\n",
}


class ImportPathLabelTests(ImportFollowingStoreCase):
    def _shown(self, path: str) -> list[dict]:
        text = EXPRESS_LIKE[path]
        return [{"file_path": path, "start_line": 1, "end_line": text.count("\n"), "content": text}]

    async def test_an_invented_extension_or_folder_file_is_not_an_import_path(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        evidence = [*self._shown("index.js"), *self._shown("examples/index.js")]
        answer = ("The entry loads `lib/express.ts`, and the auth example is `examples/auth.js` "
                  "(`examples/auth.js:L10-L20`).")
        checked, references = await validate_answer_references(self.store, repo_id, answer, evidence)
        self.assertEqual(checked, answer)
        by_text = {item["text"]: item for item in references}
        for text in ("lib/express.ts", "examples/auth.js", "examples/auth.js:L10-L20"):
            self.assertFalse(by_text[text]["valid"], text)
            self.assertEqual(by_text[text]["reason"], "not_in_index", text)

    async def test_an_import_the_evidence_does_not_show_resolves_nothing(self):
        repo_id = await self.add_repo(KY_TIMEOUT)
        answer = "It lives in `source/utils/timeout.js`."
        _, references = await validate_answer_references(self.store, repo_id, answer, [])
        self.assertEqual(references[0]["reason"], "not_in_index")
        shown = [{"file_path": "source/core/Ky.ts", "start_line": 1, "end_line": 1,
                  "content": KY_TIMEOUT["source/core/Ky.ts"]}]
        checked, references = await validate_answer_references(self.store, repo_id, answer, shown)
        self.assertEqual(checked, answer)
        self.assertTrue(references[0]["valid"])
        self.assertEqual(references[0]["file_path"], "source/utils/timeout.ts")
        self.assertEqual(references[0]["import_path"], "source/utils/timeout.js")


KY_TIMEOUT = {
    "package.json": '{\n  "name": "ky"\n}\n',
    "source/core/Ky.ts": "import timeout from '../utils/timeout.js';\n\nexport const run = () => timeout();\n",
    "source/utils/timeout.ts": "export default async function timeout(): Promise<void> {\n\treturn;\n}\n",
}


OWN_PACKAGE_LIKE = {
    "pyproject.toml": '[project]\nname = "demo"\n',
    "src/demo/__init__.py": "from .app import Demo as Demo\n",
    "src/demo/app.py": "class Demo:\n    pass\n",
    "src/demo/ctx.py": "class Context:\n    pass\n",
    "examples/celery/pyproject.toml": '[project]\nname = "task_app"\ndependencies = [\n    "demo>=3.0",\n]\n',
    "examples/celery/task_app.py": "from demo import Demo\n\napp = Demo()\n",
}


class OwnFolderTypoTests(ImportFollowingStoreCase):
    async def test_a_typo_in_the_own_package_folder_gets_the_listing_and_stays_flagged(self):
        repo_id = await self.add_repo(OWN_PACKAGE_LIKE)
        chunks = await self.retrieve(repo_id, "What does src/demo/aplication.py define?")
        self.assertFalse([chunk for chunk in chunks if "external_package" in (chunk.get("_retrieval_methods") or [])])
        listing = [chunk for chunk in chunks if chunk.get("_synthetic")]
        self.assertTrue(listing)
        self.assertIn("src/demo/app.py", listing[0]["content"])
        _, references = await validate_answer_references(
            self.store, repo_id, "It is defined in `src/demo/aplication.py`.", chunks)
        self.assertEqual(references[0]["reason"], "not_in_index")
        self.assertNotIn("package", references[0])


class DynamicImportParsingTests(unittest.TestCase):
    def test_strings_are_not_comments_and_nested_calls_are_whole(self):
        found = provenance.dynamic_imports("lib/view.js", [
            (1, "var url = 'http://example.com'; var fn = require(mod);"),
            (2, "const engine = require(path.join(__dirname, 'engines', name));"),
            (3, "require('./static'); // require(nope)"),
            (4, "const locale = import(`./locale/${lang}.js`);"),
        ])
        self.assertEqual([(item["line"], item["text"]) for item in found], [
            (1, "require(mod)"), (2, "require(path.join(__dirname, 'engines', name))"),
            (4, "import(`./locale/${lang}.js`)"),
        ])
        found = provenance.dynamic_imports("pkg/loader.py", [
            (1, "TAG = '#plugins'; module = importlib.import_module(name)"),
            (2, "importlib.import_module('json')  # import_module(x)"),
        ])
        self.assertEqual([(item["line"], item["text"]) for item in found], [(1, "importlib.import_module(name)")])


class DeclarationExtentTests(unittest.TestCase):
    def test_column_zero_comments_and_strings_do_not_end_a_body(self):
        source = (
            "def build(name):\n    \"\"\"Build it.\"\"\"\n    value = 1\n# a column-0 comment inside the body\n"
            "    value += 2\n    text = \"\"\"\nfirst line at column 0\n\"\"\"\n    return text + name\n\n\n"
            "def other():\n    return 1\n"
        )
        lines = dict(enumerate(source.split("\n"), 1))
        self.assertEqual(retriever._declaration_extent(lines, 1), _line_of(source, "return text + name"))
        self.assertEqual(retriever._declaration_extent(lines, _line_of(source, "def other")),
                         _line_of(source, "return 1"))
        script = "function f() {\n  const t = `\nline at 0\n`;\n// note\n  return t;\n}\n\nfunction g() {}\n"
        lines = dict(enumerate(script.split("\n"), 1))
        self.assertEqual(retriever._declaration_extent(lines, 1), 7)
        outline = {entry["name"]: entry for entry in file_outline(source, "pkg/build.py")}
        self.assertEqual(outline["build"]["end_line"], _line_of(source, "return text + name"))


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
