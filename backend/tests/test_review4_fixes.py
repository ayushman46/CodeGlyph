"""Regressions from the fourth independent review (rounds 8-9 did not generalise).

* Release history is a past event about a named thing, the changelog,
  release notes or a release by number; "which Python versions does httpx
  support and where would I change that?" asks what is supported now (the
  manifest), so the changelog is neither admitted nor ranked up for it. A
  version number alone admits the changelog without ranking it up.

* The import-claim check reads "requires" as an import only for a
  JavaScript file naming module-shaped names (``body-parser``, not
  ``secret_key`` or ``bodyParser``); a local star import covers the names
  its target exports; ``node:events`` is ``events``; "imports `X` from
  `types`" holds when the file imports ``types``. Each flag carries the
  sentence that makes the claim, which the UI marks.
* "Which tests cover X?" ranks tests by the names each actually mentions,
  rarer names weighing more and a name in the test's own name above other
  words, spreads the first windows across files, shows a long test to its
  first mention, and says per window which names it mentions where.
* Setting literals: the longest phrase found names the setting (no
  neighbouring SESSION_COOKIE_* windows); a list element or a command-line
  option's name (``"follow_redirects",``) is not given a value.
* DEFAULT_* constants are found whatever the wording: a word the name
  shortens (MAX for maximum), a plural, one unstated part before the last
  (DEFAULT_MAX_REDIRECTS for "the default for redirects",
  DEFAULT_TIMEOUT_CONFIG for "the default timeout"), never two.
* A question word only documentation uses keeps those sections from
  demotion only when it is part of what is asked (not a framing clause:
  "In practice, ...") and the section holds another question word.
* One top-level assignment pattern (module constants, defaults, assigned
  names); ``else: x = 1`` is not a declaration of ``else``.
* The go/no-go verdict rule is in the prompt only for a question that asks
  whether to go ahead, and names the line a change would touch without
  telling an ask-mode answer to change it.
* ``setup.cfg`` mentioned in a comment or a string of the evidence is not a
  member of shown code: an invented file named without lines stays flagged.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from api.answer_trust import find_unverified_identifiers
from api.query_router import is_member_reference, validate_answer_references
from retrieval import retriever
from test_import_following import ImportFollowingStoreCase, _line_of


STAR_PACKAGE = {
    "pyproject.toml": '[project]\nname = "httpx"\n',
    "httpx/__init__.py": "from ._client import *\nfrom ._config import *\n\n__all__ = [\"Client\", \"Timeout\"]\n",
    "httpx/_client.py": "__all__ = [\"Client\", \"AsyncClient\"]\n\n\nclass Client:\n    pass\n\n\nclass AsyncClient:\n    pass\n",
    "httpx/_config.py": "class Timeout:\n    pass\n\n\ndef _private():\n    pass\n",
    "httpx/_sessions.py": (
        "from . import _config\n\n\n"
        "def get_signing_serializer(app):\n    if not app.secret_key:\n        return None\n    return app\n"
    ),
}
EXPRESS_REQUIRES = {
    "package.json": '{\n  "name": "express",\n  "dependencies": {\n    "body-parser": "^2.3.0"\n  }\n}\n',
    "lib/express.js": (
        "'use strict';\n\n"
        "var bodyParser = require('body-parser')\n"
        "var EventEmitter = require('node:events').EventEmitter;\n\n"
        "exports = module.exports = createApplication;\n\n"
        "function createApplication() {\n  return new EventEmitter();\n}\n"
    ),
}

CLICK_TESTS = {
    "pyproject.toml": '[project]\nname = "click"\n',
    "src/click/testing.py": (
        "class CliRunner:\n    def invoke(self, cli, args=None, catch_exceptions=None):\n"
        "        if catch_exceptions is None:\n            catch_exceptions = True\n        return cli\n"
    ),
    "tests/test_stream.py": "from click.testing import CliRunner\n\n\n" + "".join(
        f"def test_invoke_with_logger_{index}():\n    runner = CliRunner()\n"
        f"    runner.invoke(cli, catch_exceptions=False)\n\n\n" for index in range(6)),
    "tests/test_testing.py": (
        "from click.testing import CliRunner\n\n\n"
        "def test_catch_exceptions():\n    runner = CliRunner()\n    result = runner.invoke(cli)\n"
        "    assert result.exception\n" + "    assert result.exit_code == 1\n" * 40
        + "    runner.invoke(cli, catch_exceptions=False)\n"
    ),
}

FLASK_CONFIG = {
    "pyproject.toml": '[project]\nname = "flask"\n',
    "src/flask/app.py": (
        "class Flask:\n    default_config = {\n"
        + "".join(f'        "SESSION_COOKIE_{name}": None,\n' for name in ("NAME", "DOMAIN", "PATH", "HTTPONLY", "SECURE"))
        + "        \"SESSION_COOKIE_SAMESITE\": None,\n    }\n"
    ),
    "src/flask/sessions.py": "class SessionInterface:\n" + "".join(
        f"    def get_cookie_{name.lower()}(self, app):\n        return app.config[\"SESSION_COOKIE_{name}\"]\n\n"
        for name in ("NAME", "DOMAIN", "PATH", "HTTPONLY", "SECURE", "SAMESITE")),
}
CLI_FLAGS = {
    "pyproject.toml": '[project]\nname = "httpx"\n',
    "httpx/_main.py": (
        "import click\n\n\n@click.command()\n@click.option(\n    \"--follow-redirects\",\n    \"follow_redirects\",\n"
        "    is_flag=True,\n)\ndef main(follow_redirects):\n    pass\n"
    ),
    "httpx/_sessions.py": (
        "class Session:\n    __attrs__ = [\n        \"headers\",\n        \"trust_env\",\n    ]\n\n"
        "    def __init__(self):\n        self.trust_env = True\n"
    ),
}

HTTPX_CONFIG = {
    "pyproject.toml": '[project]\nname = "httpx"\n',
    "httpx/_config.py": (
        "import typing\n\n\nclass Limits:\n    pass\n\n\n"
        "DEFAULT_TIMEOUT_CONFIG = 5.0\nDEFAULT_LIMITS = Limits()\nDEFAULT_MAX_REDIRECTS = 20\n"
        "DEFAULT_POOL_TIMEOUT = 2.0\nDEFAULT_KEEPALIVE_EXPIRY_SECONDS = 5.0\n"
    ),
}


class ReleaseHistoryTests(unittest.TestCase):
    def test_support_and_requirement_questions_are_not_history(self):
        for question in ("Which Python versions does httpx support and where would I change that?",
                         "Which Node.js versions does express support and where would I change that?",
                         "Which Node versions are supported and how do I add Node 24 to the engines field?",
                         "What version of urllib3 is required, and where would I change the pin?",
                         "Which Python versions does requests support, and where would I change the minimum?",
                         "Which release of urllib3 does requests need, and what changed to require it?"):
            self.assertFalse(retriever.is_release_history_question(question), question)
            plan = retriever.build_evidence_plan(question)
            self.assertFalse(plan["changelog_allowed"], question)
            self.assertFalse(plan["changelog_boost"], question)

    def test_history_questions_rank_the_changelog(self):
        for question in ("When was support for Python 3.7 dropped?",
                         "When was res.redirect('back') support removed?",
                         "What changed in the 0.27.0 release?",
                         "Which version removed app.del and what replaced it?",
                         "When did express drop the app.del alias?",
                         "What do the release notes say about zstd?"):
            self.assertTrue(retriever.is_release_history_question(question), question)
            self.assertTrue(retriever.build_evidence_plan(question)["changelog_boost"], question)

    def test_a_version_number_admits_the_changelog_without_ranking_it_up(self):
        plan = retriever.build_evidence_plan("Does 0.28 still accept the proxies argument?")
        self.assertTrue(plan["changelog_allowed"])
        self.assertFalse(plan["changelog_boost"])


class ImportClaimTests(ImportFollowingStoreCase):
    async def flags(self, files: dict, path: str, answer: str) -> list[tuple[str, str | None]]:
        repo_id = await self.add_repo(files)
        evidence = [{"file_path": path, "start_line": 1, "end_line": 12, "content": files[path]}]
        return [(item["text"], item.get("not_imported_by"))
                for item in await find_unverified_identifiers(self.store, repo_id, answer, evidence)]

    async def test_prose_requires_is_not_an_import_claim(self):
        self.assertEqual(await self.flags(
            STAR_PACKAGE, "httpx/_sessions.py",
            "`get_signing_serializer` in `httpx/_sessions.py` requires `secret_key` to be set."), [])
        self.assertEqual(await self.flags(
            EXPRESS_REQUIRES, "lib/express.js", "`lib/express.js` requires `bodyParser` and `EventEmitter`."), [])

    async def test_a_javascript_file_requiring_packages_is_checked_with_node_prefixes_stripped(self):
        self.assertEqual(await self.flags(
            EXPRESS_REQUIRES, "lib/express.js", "`lib/express.js` requires `body-parser` and `events`."), [])
        self.assertEqual(await self.flags(
            EXPRESS_REQUIRES, "lib/express.js", "`lib/express.js` requires `body-parser` and `lodash`."),
            [("lodash", "lib/express.js")])

    async def test_local_star_imports_cover_the_names_their_targets_export(self):
        self.assertEqual(await self.flags(
            STAR_PACKAGE, "httpx/__init__.py", "`httpx/__init__.py` imports `Client`, `AsyncClient` and `Timeout`."), [])
        self.assertEqual(await self.flags(
            STAR_PACKAGE, "httpx/__init__.py", "`httpx/__init__.py` imports `Client` and `Clinet`."),
            [("Clinet", "httpx/__init__.py")])

    async def test_names_imported_from_an_imported_module_hold(self):
        self.assertEqual(await self.flags(
            STAR_PACKAGE, "httpx/_sessions.py", "`httpx/_sessions.py` imports `Timeout` from `_config`."), [])
        self.assertEqual(await self.flags(
            STAR_PACKAGE, "httpx/_sessions.py", "`httpx/_sessions.py` imports `Client` from `_client`."),
            [("_client", "httpx/_sessions.py")])

    async def test_each_flag_carries_the_sentence_that_makes_the_claim(self):
        repo_id = await self.add_repo(EXPRESS_REQUIRES)
        claim = "`lib/express.js` requires `body-parser` and `lodash`."
        evidence = [{"file_path": "lib/express.js", "start_line": 1, "end_line": 9,
                     "content": EXPRESS_REQUIRES["lib/express.js"]}]
        flagged = await find_unverified_identifiers(
            self.store, repo_id, f"Use `lodash` elsewhere. {claim}", evidence)
        self.assertEqual([(item["text"], item.get("sentence")) for item in flagged], [("lodash", claim)])


class CoveringTestTests(ImportFollowingStoreCase):
    async def test_a_test_named_for_the_rarer_name_comes_first_with_accurate_reasons(self):
        repo_id = await self.add_repo(CLICK_TESTS)
        question = "Which tests cover catch_exceptions in CliRunner.invoke?"
        windows = await retriever.covering_test_evidence(
            self.store, repo_id, question, retriever.build_evidence_plan(question))
        tests = [window for window in windows if not window.get("_synthetic")]
        self.assertEqual(tests[0]["file_path"], "tests/test_testing.py")
        catch = _line_of(CLICK_TESTS["tests/test_testing.py"], "runner.invoke(cli, catch_exceptions=False)")
        # The 47-line test is shown to its mention of catch_exceptions.
        self.assertLessEqual(tests[0]["start_line"], catch)
        self.assertGreaterEqual(tests[0]["end_line"], catch)
        self.assertIn(f"`catch_exceptions` at line {catch}", tests[0]["_retrieval_reasons"][0])
        # At most three tests of one file come before another file's.
        self.assertEqual([window["file_path"] for window in tests[:4]].count("tests/test_stream.py"), 3)

    def test_rarer_names_and_names_in_the_test_name_rank_higher(self):
        tests = [{"path": "tests/a.py", "line": 10 * index, "name": f"test_invoke_{index}",
                  "mentions": {"CliRunner": [1]}} for index in range(1, 6)]
        tests.append({"path": "tests/b.py", "line": 1, "name": "test_isolated", "mentions": {"CliRunner": [1],
                                                                                          "catch_exceptions": [2]}})
        tests.append({"path": "tests/b.py", "line": 9, "name": "test_catch_exceptions",
                      "mentions": {"catch_exceptions": [10]}})
        ranked = retriever._rank_covering_tests(tests, ["catch_exceptions", "CliRunner"], ["invoke"])
        self.assertEqual([test["name"] for test in ranked[:2]], ["test_catch_exceptions", "test_isolated"])


class SettingLiteralTests(ImportFollowingStoreCase):
    async def settings(self, files: dict, question: str) -> list[tuple[str, int, int]]:
        repo_id = await self.add_repo(files)
        windows = await retriever.setting_literal_evidence(
            self.store, repo_id, question, retriever.build_evidence_plan(question))
        return [(window["file_path"], window["start_line"], window["end_line"]) for window in windows]

    async def test_the_longest_phrase_names_the_setting(self):
        windows = await self.settings(
            FLASK_CONFIG, "Should we change the default of SESSION_COOKIE_SAMESITE to Lax? What depends on it?")
        config = _line_of(FLASK_CONFIG["src/flask/app.py"], '"SESSION_COOKIE_SAMESITE"')
        getter = _line_of(FLASK_CONFIG["src/flask/sessions.py"], 'app.config["SESSION_COOKIE_SAMESITE"]')
        self.assertTrue(any(path == "src/flask/app.py" and first <= config <= last for path, first, last in windows))
        self.assertTrue(any(path == "src/flask/sessions.py" and first <= getter <= last for path, first, last in windows))
        neighbour = _line_of(FLASK_CONFIG["src/flask/sessions.py"], 'app.config["SESSION_COOKIE_NAME"]')
        self.assertFalse(any(path == "src/flask/sessions.py" and first <= neighbour <= last
                             for path, first, last in windows))

    async def test_list_elements_and_option_names_are_not_settings(self):
        self.assertEqual(await self.settings(CLI_FLAGS, "By default, does httpx follow redirects?"), [])
        self.assertEqual(await self.settings(CLI_FLAGS, "Is it safe to flip trust_env to False by default?"), [])

    def test_a_literal_is_given_a_value_as_a_key_or_a_first_argument(self):
        pattern = retriever._literal_pattern("query parser")
        for line, valued in (("  this.set('query parser', 'simple');", True), ("    case 'query parser':", True),
                             ("  'query parser': fn,", True), ("  ['query parser', 'etag'],", False),
                             ("    'query parser',", False), ("  return this.get('query parser');", False)):
            self.assertEqual(retriever._literal_given_value(line, pattern.search(line)), valued, line)


class DefaultConstantWordingTests(ImportFollowingStoreCase):
    async def constants(self, question: str) -> str:
        repo_id = await self.add_repo(HTTPX_CONFIG)
        windows = await retriever.default_constant_evidence(
            self.store, repo_id, question, retriever.build_evidence_plan(question))
        return " ".join(window["_retrieval_reasons"][0] for window in windows)

    async def test_shortened_plural_and_unstated_parts_are_found(self):
        for question in ("What's the default maximum redirect count?", "What is the default for redirects?",
                         "Should we change the default max_redirects?"):
            self.assertIn("DEFAULT_MAX_REDIRECTS", await self.constants(question), question)
        self.assertIn("DEFAULT_LIMITS", await self.constants("Where are the default limits set?"))
        self.assertIn("DEFAULT_TIMEOUT_CONFIG", await self.constants("What is the default timeout?"))

    async def test_at_most_one_part_of_the_name_goes_unstated(self):
        self.assertEqual(await self.constants("What is the default expiry?"), "")
        self.assertNotIn("DEFAULT_POOL_TIMEOUT", await self.constants("What is the default for redirects?"))


class DocsOnlyWordTests(unittest.TestCase):
    ROWS = [
        {"id": "code", "file_path": "src/click/utils.py", "content": "def _detect_program_name(path=None):\n    name = path\n"},
        {"id": "commands", "file_path": "docs/commands.md", "content": "In practice, groups nest commands.\n"},
        {"id": "retries", "file_path": "docs/user/advanced.rst",
         "content": "Automatic Retries\n-----------------\nRetries with backoff use urllib3's Retry.\n"},
    ]

    def ids(self, question: str) -> set[str]:
        return retriever.docs_only_term_sections(self.ROWS, retriever.search_terms(question), question)

    def test_a_framing_word_does_not_lift_documentation(self):
        self.assertEqual(retriever.framing_words("In practice, how does click detect the program name?"),
                         ["in", "practice"])
        self.assertEqual(self.ids("In practice, how does click detect the program name?"), set())

    def test_a_documentation_word_of_the_question_still_lifts_its_section(self):
        self.assertEqual(self.ids("How do I turn on retries with backoff?"), {"retries"})
        # The word alone, with none of the question's other words beside it, is not the topic.
        self.assertEqual(self.ids("How do I configure backoff for the program?"), set())


class TopLevelAssignmentTests(unittest.TestCase):
    def test_keywords_are_never_assigned_names(self):
        from ingest.chunker import extract_symbols, python_module_assignment, top_level_assignment

        for line in ("else: x = 1", "try: y = 2", "finally: z: int = 3"):
            self.assertIsNone(python_module_assignment(line), line)
            self.assertIsNone(top_level_assignment(line), line)
        self.assertNotIn("else", extract_symbols("if a:\n    pass\nelse: x = 1\nLIMIT = 3\n", "py"))
        self.assertEqual(python_module_assignment("current_app: Proxy = LocalProxy()"), ("current_app", "variable"))
        for line, name in (("export const DEFAULT_TIMEOUT = 10", "DEFAULT_TIMEOUT"), ("exports.json = parser.json", "json"),
                           ("let retries: number = 2", "retries")):
            self.assertEqual(top_level_assignment(line).group("name"), name)
            self.assertIsNone(python_module_assignment(line), line)


class GoNoGoRuleTests(unittest.TestCase):
    def prompt(self, question: str) -> str:
        from agent.agent import build_answer_messages

        messages = build_answer_messages(question, "evidence", evidence_plan=retriever.build_evidence_plan(question))
        return messages[0]["content"]

    def test_the_verdict_rule_is_only_for_go_no_go_questions(self):
        for question in ("We want to flip the default query parser back to extended. Is it a go?",
                         "Should we change the default of SESSION_COOKIE_SAMESITE to Lax?",
                         "Is it safe to switch the default query parser from simple to extended?",
                         "Give me a go/no-go risk summary for changing make_response"):
            self.assertIn("**Go with conditions**", self.prompt(question), question)
        for question in ("What would break if we changed the default timeout from 10 seconds?",
                         "By default, does httpx follow redirects?", "How does res.cookie handle the signed option?"):
            self.assertNotIn("**Go with conditions**", self.prompt(question), question)
        self.assertNotIn("cite that line and change it", self.prompt("Is it a go?"))


class MemberReferenceTests(ImportFollowingStoreCase):
    def test_a_file_named_in_a_comment_or_string_is_not_a_member(self):
        evidence = [{"file_path": "src/requests/utils.py",
                     "content": "# proxies configured in setup.cfg are read\nx = 1\nhelp = 'see config.json'\n"},
                    {"file_path": "docs/usage.md", "content": "Run setup.cfg checks.\n"}]
        self.assertFalse(is_member_reference("setup.cfg", evidence))
        self.assertFalse(is_member_reference("config.json", evidence))
        self.assertTrue(is_member_reference("express.json", [
            {"file_path": "lib/app.js", "content": "app.use(express.json())  // parse bodies\n"}]))

    async def test_an_invented_file_named_without_lines_is_flagged(self):
        repo_id = await self.add_repo(STAR_PACKAGE)
        evidence = [{"file_path": "httpx/_config.py", "start_line": 1, "end_line": 2,
                     "content": "# limits may also come from setup.cfg\nclass Timeout:\n    pass\n"}]
        _, references = await validate_answer_references(
            self.store, repo_id, "The default timeout is read from `setup.cfg`.", evidence)
        self.assertEqual([(item["text"], item["valid"]) for item in references], [("setup.cfg", False)])


if __name__ == "__main__":
    unittest.main()
