"""Regressions from simulated customer round 9 of provenance-checked answers.

* A name the question writes as code that a named file neither declares
  nor imports by name, while the file has a local star import, is bound by
  that star import: "httpx/_transports/__init__.py is only star imports.
  Where are `WSGITransport` and `MockTransport` defined?" follows them,
  whatever the wording (no "import"/"export" verb needed).
* A change-risk or default question about a setting the code names as a
  string (``this.set('query parser', 'simple')``) shows the lines that set
  and read that literal, code first, and the test titled like the question
  in a test file that sets it; "is it a go" / "which tests would break" /
  "safe to switch" are change-risk wording.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from agent.quality import style_warnings
from api.answer_trust import find_unverified_identifiers
from api.query_router import validate_answer_references
from retrieval import retriever
from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods
from test_provenance_round8 import TRANSPORTS


STAR_TRANSPORTS = {
    **TRANSPORTS,
    "httpx/_transports/__init__.py": TRANSPORTS["httpx/_transports/__init__.py"].replace(
        "from .mock import *\n", "from .mock import *\nfrom .wsgi import *\n").replace(
        "    \"WSGIByteStream\",\n", "    \"WSGITransport\",\n"),
    "httpx/_transports/wsgi.py": (
        "from .base import BaseTransport\n\n__all__ = [\"WSGITransport\"]\n\n\n"
        "class WSGITransport(BaseTransport):\n    def __init__(self, app):\n        self.app = app\n"
    ),
    "httpx/__init__.py": (
        "from ._transports import *\n\n"
        "__all__ = [\n    \"MockTransport\",\n    \"WSGITransport\",\n]\n"
    ),
}

QUERY_PARSER_APP = {
    "package.json": '{\n  "name": "express",\n  "dependencies": {\n    "qs": "^6.14.0"\n  }\n}\n',
    "lib/application.js": (
        "'use strict';\n\n"
        "var compileQueryParser = require('./utils').compileQueryParser;\n\n"
        "var app = exports = module.exports = {};\n\n"
        "app.init = function init() {\n  this.settings = {};\n  this.defaultConfiguration();\n};\n\n"
        "app.defaultConfiguration = function defaultConfiguration() {\n"
        + "".join(f"  this.enable('feature {index}');\n" for index in range(40))
        + "  this.set('query parser', 'simple');\n"
        "  this.set('subdomain offset', 2);\n"
        "};\n\n"
        "app.set = function set(setting, val) {\n"
        "  this.settings[setting] = val;\n"
        "  switch (setting) {\n"
        "    case 'query parser':\n"
        "      this.set('query parser fn', compileQueryParser(val));\n"
        "      break;\n"
        "  }\n"
        "  return this;\n"
        "};\n"
    ),
    "lib/utils.js": (
        "'use strict';\n\n"
        "var qs = require('qs');\n\n"
        "exports.compileQueryParser = function compileQueryParser(val) {\n"
        "  switch (val) {\n"
        "    case true:\n"
        "    case 'simple':\n"
        "      return parseSimple;\n"
        "    case 'extended':\n"
        "      return parseExtendedQueryString;\n"
        "  }\n"
        "};\n\n"
        "function parseSimple(str) {\n  return new URLSearchParams(str);\n}\n\n"
        "function parseExtendedQueryString(str) {\n  return qs.parse(str, { allowPrototypes: true });\n}\n"
    ),
    "lib/request.js": (
        "'use strict';\n\n"
        "var req = exports = module.exports = {};\n\n"
        "defineGetter(req, 'query', function query(){\n"
        "  var queryparse = this.app.get('query parser fn');\n"
        "  return queryparse(this.url);\n"
        "});\n"
    ),
    "test/req.query.js": (
        "'use strict'\n\n"
        "var express = require('../');\n\n"
        "describe('req', function(){\n"
        "  describe('.query', function(){\n"
        "    it('should default to {}', function(done){\n"
        "      var app = createApp();\n"
        "      done();\n"
        "    });\n\n"
        "    it('should default to parse simple keys', function (done) {\n"
        "      var app = createApp();\n"
        "      request(app).get('/?user[name]=tj').expect(200, '{\"user[name]\":\"tj\"}', done);\n"
        "    });\n"
        "  });\n"
        "});\n\n"
        "function createApp(setting) {\n"
        "  var app = express();\n"
        "  if (setting !== undefined) {\n"
        "    app.set('query parser', setting);\n"
        "  }\n"
        "  return app;\n"
        "}\n"
    ),
}

EXPRESS_MIDDLEWARE = {
    "package.json": (
        '{\n  "name": "express",\n  "dependencies": {\n    "body-parser": "^2.3.0",\n    "router": "^2.2.0",\n'
        '    "serve-static": "^2.2.0"\n  }\n}\n'
    ),
    "lib/express.js": (
        "'use strict';\n\n"
        "var bodyParser = require('body-parser')\n"
        "var Router = require('router');\n\n"
        "exports = module.exports = createApplication;\n\n"
        "function createApplication() {\n  return {};\n}\n\n"
        "exports.Router = Router;\n"
        "exports.json = bodyParser.json\n"
        "exports.raw = bodyParser.raw\n"
        "exports.static = require('serve-static');\n"
    ),
}

PROXY_ERRORS = {
    "pyproject.toml": '[project]\nname = "requests"\ndependencies = [\n    "idna>=2.5,<4",\n    "urllib3>=1.26,<3",\n]\n',
    "src/requests/exceptions.py": (
        "class RequestException(IOError):\n    pass\n\n\n"
        "class ConnectionError(RequestException):\n    pass\n\n\n"
        "class ProxyError(ConnectionError):\n    \"\"\"A proxy error occurred.\"\"\"\n"
    ),
    "src/requests/adapters.py": (
        "import os.path\n\n"
        "from urllib3.exceptions import ProxyError as _ProxyError\n"
        "from urllib3.exceptions import ReadTimeoutError\n\n"
        "from .exceptions import ConnectionError, ProxyError\n\n\n"
        "class HTTPAdapter:\n"
        "    def send(self, request):\n"
        "        try:\n"
        "            return request\n"
        "        except _ProxyError as e:\n"
        "            raise ProxyError(e)\n"
    ),
}


def _click_testing() -> str:
    filler = "".join(f"    def helper_{index}(self, value):\n        value = str(value)\n        return value\n\n" for index in range(45))
    return (
        "import os\n"
        "import sys\n\n"
        "from . import termui\n"
        "from . import utils\n\n\n"
        "class CliRunner:\n"
        "    \"\"\"Runs a command for tests: CliRunner().invoke(cli).\"\"\"\n\n"
        "    def __init__(self, charset='utf-8'):\n        self.charset = charset\n\n"
        + filler +
        "    def isolation(self, input=None):\n"
        "        old_visible_prompt_func = termui.visible_prompt_func\n"
        "        old_hidden_prompt_func = termui.hidden_prompt_func\n"
        "        old__getchar_func = termui._getchar\n"
        "        old_should_strip_ansi = utils.should_strip_ansi\n\n"
        "        termui.visible_prompt_func = input\n"
        "        termui.hidden_prompt_func = input\n"
        "        termui._getchar = input\n"
        "        utils.should_strip_ansi = lambda: True\n"
        "        try:\n"
        "            yield\n"
        "        finally:\n"
        "            termui.visible_prompt_func = old_visible_prompt_func\n"
        "            termui.hidden_prompt_func = old_hidden_prompt_func\n"
        "            termui._getchar = old__getchar_func\n\n"
        + filler.replace("helper_", "other_") +
        "    def invoke(self, cli):\n"
        "        runner = CliRunner()\n"
        "        with self.isolation():\n"
        "            return cli.main(standalone_mode=False)\n"
    )


CLICK_TESTING = {
    "pyproject.toml": '[project]\nname = "click"\n',
    "src/click/termui.py": (
        "import typing as t\n\n"
        "visible_prompt_func: t.Callable[[str], str] = input\n\n\n"
        "def hidden_prompt_func(prompt: str) -> str:\n    import getpass\n\n    return getpass.getpass(prompt)\n\n\n"
        "_getchar: t.Callable[[bool], str] | None = None\n"
    ),
    "src/click/utils.py": "def should_strip_ansi(stream=None, color=None):\n    return color is None\n",
    "src/click/testing.py": _click_testing(),
}

KY_ERRORS = {
    "package.json": '{\n  "name": "ky",\n  "type": "module"\n}\n',
    "source/errors/KyError.ts": "export class KyError extends Error {\n\tname = 'KyError';\n}\n",
    "source/errors/HTTPError.ts": (
        "import {KyError} from './KyError.js';\n\n"
        "export class HTTPError<T = unknown> extends KyError {\n\tdata?: T;\n}\n"
    ),
    "source/errors/TimeoutError.ts": (
        "import {KyError} from './KyError.js';\n\nexport class TimeoutError extends KyError {\n\tname = 'TimeoutError';\n}\n"
    ),
    "source/errors/NonError.ts": "export class NonError extends Error {\n\tname = 'NonError';\n}\n",
    "source/core/Ky.ts": (
        "import {HTTPError} from '../errors/HTTPError.js';\n"
        "import {NonError} from '../errors/NonError.js';\n"
        "import {TimeoutError} from '../errors/TimeoutError.js';\n\n"
        "export class Ky {\n\tfail() {\n\t\tthrow new TimeoutError();\n\t}\n\n"
        "\twrap(error: unknown) {\n\t\treturn error instanceof HTTPError ? error : new NonError();\n\t}\n}\n"
    ),
}

HTTPX_DEFAULT = {
    "pyproject.toml": '[project]\nname = "httpx"\ndependencies = [\n    "httpcore==1.*",\n]\n',
    "httpx/_transports/default.py": (
        "from __future__ import annotations\n\n"
        "import contextlib\n"
        "import typing\n"
        "from types import TracebackType\n\n"
        "if typing.TYPE_CHECKING:\n    import ssl\n\n\n"
        "HTTPCORE_EXC_MAP: dict = {}\n\n\n"
        "def _load_httpcore_exceptions() -> dict:\n"
        "    import httpcore\n\n"
        "    return {httpcore.TimeoutException: TimeoutError}\n\n\n"
        "@contextlib.contextmanager\n"
        "def map_httpcore_exceptions() -> typing.Iterator[None]:\n"
        "    global HTTPCORE_EXC_MAP\n"
        "    if len(HTTPCORE_EXC_MAP) == 0:\n"
        "        HTTPCORE_EXC_MAP = _load_httpcore_exceptions()\n"
        "    yield\n"
    ),
}


class StarBoundNameTests(ImportFollowingStoreCase):
    async def test_names_written_as_code_are_followed_through_star_imports_without_import_wording(self):
        repo_id = await self.add_repo(STAR_TRANSPORTS)
        chunks = await self.retrieve(
            repo_id, "httpx/_transports/__init__.py is only star imports. Where are `WSGITransport` and "
                     "`MockTransport` actually defined?")
        for path, needle in (("httpx/_transports/wsgi.py", "class WSGITransport"),
                             ("httpx/_transports/mock.py", "class MockTransport")):
            found = _covering(chunks, path, _line_of(STAR_TRANSPORTS[path], needle))
            self.assertTrue(found, needle)
            self.assertIn("imported_definition", _methods(found))

    async def test_two_star_hops_from_the_package_entry_file(self):
        repo_id = await self.add_repo(STAR_TRANSPORTS)
        chunks = await self.retrieve(repo_id, "Where is `WSGITransport` defined? httpx/__init__.py lists it.")
        found = _covering(chunks, "httpx/_transports/wsgi.py",
                          _line_of(STAR_TRANSPORTS["httpx/_transports/wsgi.py"], "class WSGITransport"))
        self.assertTrue(found)
        self.assertIn("via httpx/_transports/__init__.py", found[0]["_retrieval_reasons"][0])

    async def test_a_name_the_file_declares_itself_is_not_followed(self):
        repo_id = await self.add_repo(STAR_TRANSPORTS)
        chunks = await self.retrieve(repo_id, "Explain `MockTransport` in httpx/_transports/mock.py")
        self.assertFalse({"imported_definition", "import_map"} & _methods(chunks))


class SettingLiteralTests(ImportFollowingStoreCase):
    def test_go_no_go_wording_is_change_risk(self):
        for question in ("We want to flip the default query parser back to extended. What would that touch, which "
                         "tests would break, and is it a go?",
                         "Is it safe to switch the default query parser from simple to extended?"):
            self.assertTrue(retriever.is_impact_question(question), question)
        self.assertFalse(retriever.is_impact_question("Is it safe to call get() from many threads?"))

    async def test_the_line_that_sets_the_default_and_the_test_of_the_default_lead(self):
        repo_id = await self.add_repo(QUERY_PARSER_APP)
        chunks = await self.retrieve(
            repo_id, "We want to flip the default query parser back to \"extended\" so ?user[name]=tj parses into "
                     "nested objects. What would that touch, which tests would break, and is it a go?")
        application = QUERY_PARSER_APP["lib/application.js"]
        default_line = _line_of(application, "this.set('query parser', 'simple')")
        self.assertTrue(_covering(chunks[:2], "lib/application.js", default_line))
        self.assertIn("give", _covering(chunks, "lib/application.js", default_line)[0]["_retrieval_reasons"][0])
        self.assertTrue(_covering(chunks, "lib/application.js", _line_of(application, "'query parser fn'")))
        self.assertTrue(_covering(chunks, "lib/request.js", _line_of(QUERY_PARSER_APP["lib/request.js"], "'query parser fn'")))
        test_line = _line_of(QUERY_PARSER_APP["test/req.query.js"], "should default to parse simple keys")
        test = _covering(chunks, "test/req.query.js", test_line)
        self.assertTrue(test)
        self.assertEqual(test[0]["start_line"], test_line)

    async def test_a_phrase_only_inside_a_sentence_string_is_not_a_setting(self):
        files = {**QUERY_PARSER_APP, "lib/application.js": QUERY_PARSER_APP["lib/application.js"].replace(
            "this.set('query parser', 'simple');", "throw new Error('the query parser is not configured');").replace(
            "case 'query parser':", "case 'parser':").replace("'query parser fn'", "'parser fn'")}
        files["lib/request.js"] = files["lib/request.js"].replace("'query parser fn'", "'parser fn'")
        repo_id = await self.add_repo(files)
        evidence = await retriever.setting_literal_evidence(
            self.store, repo_id, "What sets the default query parser?", {})
        self.assertEqual(evidence, [])


class ManifestForEveryPackageTests(ImportFollowingStoreCase):
    async def test_a_member_assigned_from_a_package_binding_gets_that_packages_manifest_line(self):
        repo_id = await self.add_repo(EXPRESS_MIDDLEWARE)
        chunks = await self.retrieve(
            repo_id, "Where do `express.json()` and `express.static()` actually come from? Is that code in "
                     "lib/express.js or somewhere else?")
        manifest = EXPRESS_MIDDLEWARE["package.json"]
        for needle in ('"body-parser"', '"serve-static"'):
            found = _covering(chunks, "package.json", _line_of(manifest, needle))
            self.assertTrue(found, needle)
            self.assertIn("external_package", _methods(found))
        plan = chunks[0]["_evidence_plan"]
        # A call is not a file request: nothing is reported missing.
        self.assertNotIn("express.json", plan.get("missing_files") or [])
        self.assertEqual(plan.get("requested_files"), ["lib/express.js"])

    async def test_an_aliased_package_import_of_the_asked_name_gets_its_manifest_line(self):
        repo_id = await self.add_repo(PROXY_ERRORS)
        chunks = await self.retrieve(
            repo_id, "src/requests/adapters.py seems to have two different `ProxyError`s. Which is which and where "
                     "is each one defined?")
        manifest = _covering(chunks, "pyproject.toml", _line_of(PROXY_ERRORS["pyproject.toml"], '"urllib3'))
        self.assertTrue(manifest)
        self.assertIn("imported by src/requests/adapters.py:3", manifest[0]["_retrieval_reasons"][0])
        self.assertTrue(_covering(chunks, "src/requests/exceptions.py",
                                  _line_of(PROXY_ERRORS["src/requests/exceptions.py"], "class ProxyError")))
        # The package imported under another name only (ReadTimeoutError) is not what was asked.
        self.assertFalse(_covering(chunks, "pyproject.toml", _line_of(PROXY_ERRORS["pyproject.toml"], '"idna')))

    def test_a_call_is_not_a_file_path(self):
        self.assertEqual(retriever.extract_requested_file_paths("Where does `express.json()` come from?"), [])
        self.assertEqual(retriever.extract_requested_file_paths("What is in config.json?"), ["config.json"])


class MemberReferenceTests(ImportFollowingStoreCase):
    async def test_a_member_of_shown_code_is_not_a_missing_file_but_an_invented_path_is(self):
        repo_id = await self.add_repo(EXPRESS_MIDDLEWARE)
        evidence = [{"file_path": "lib/express.js", "start_line": 1, "end_line": 14,
                     "content": EXPRESS_MIDDLEWARE["lib/express.js"]}]
        answer = ("`express.json` comes from `body-parser` and `express.static` from `serve-static` "
                  "(`lib/express.js:L12-L14`). Settings live in `settings.json` and `express.yaml`.")
        _, references = await validate_answer_references(self.store, repo_id, answer, evidence)
        flagged = {item["text"] for item in references if not item["valid"]}
        self.assertNotIn("express.json", flagged)
        self.assertNotIn("express.static", flagged)
        self.assertIn("settings.json", flagged)
        self.assertIn("express.yaml", flagged)
        self.assertTrue(any(item["valid"] and item["file_path"] == "lib/express.js" for item in references))

    async def test_a_dotted_name_used_only_inside_a_string_stays_a_path(self):
        repo_id = await self.add_repo(EXPRESS_MIDDLEWARE)
        evidence = [{"file_path": "lib/load.js", "start_line": 1, "end_line": 1,
                     "content": "var config = require(\"config.json\");"}]
        _, references = await validate_answer_references(self.store, repo_id, "It reads `config.json`.", evidence)
        self.assertEqual([item["reason"] for item in references], ["not_in_index"])


class NamedModuleUseTests(ImportFollowingStoreCase):
    async def test_the_lines_that_use_the_named_module_are_shown_with_its_definitions(self):
        repo_id = await self.add_repo(CLICK_TESTING)
        chunks = await self.retrieve(
            repo_id, "CliRunner in src/click/testing.py does `from . import termui` and swaps out some termui things "
                     "while invoking. Which termui attributes get patched, and where are they defined?")
        testing = CLICK_TESTING["src/click/testing.py"]
        # Shown before the rest of the file's sections (which the context
        # budget cuts first): with the imported definitions.
        import_map = next(index for index, chunk in enumerate(chunks) if chunk.get("_synthetic") == "import_map")
        for needle in ("termui.visible_prompt_func = input", "old_visible_prompt_func = termui.visible_prompt_func",
                       "termui._getchar = input"):
            self.assertTrue(_covering(chunks[:import_map], "src/click/testing.py", _line_of(testing, needle)), needle)
        termui = CLICK_TESTING["src/click/termui.py"]
        for needle in ("visible_prompt_func:", "def hidden_prompt_func", "_getchar:"):
            self.assertTrue(_covering(chunks, "src/click/termui.py", _line_of(termui, needle)), needle)

    def test_uses_already_shown_get_no_window_of_their_own(self):
        lines = {number: text for number, text in enumerate(_click_testing().split("\n"), 1)}
        statement = {"path": "src/click/testing.py"}
        chosen = [{"via_module": "termui", "name": "_getchar", "statement": statement}]
        line = _line_of(_click_testing(), "termui._getchar = input")
        shown = [{"file_path": "src/click/testing.py", "start_line": 1, "end_line": max(lines)}]
        self.assertEqual(retriever._module_use_windows(chosen, {"src/click/testing.py": lines}, shown, {"termui"}, {}), [])
        windows = retriever._module_use_windows(chosen, {"src/click/testing.py": lines}, [], {"termui"}, {})
        self.assertTrue(any(window["start_line"] <= line <= window["end_line"] for window in windows))
        # A module the question does not name is not asked about.
        self.assertEqual(retriever._module_use_windows(chosen, {"src/click/testing.py": lines}, [], {"utils"}, {}), [])


class CountAndImportClaimTests(ImportFollowingStoreCase):
    async def test_the_import_map_counts_which_imported_classes_extend_which_base(self):
        repo_id = await self.add_repo(KY_ERRORS)
        chunks = await self.retrieve(
            repo_id, "Which error classes does source/core/Ky.ts import, and do they all extend KyError? Where is "
                     "NonError defined?")
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertIn("Count: of the 3 imported names that are classes, 2 extend `KyError` (HTTPError, TimeoutError); "
                      "1 extends `Error` (NonError).", import_map["content"])

    async def test_a_module_listed_as_an_import_the_file_does_not_have_is_flagged(self):
        repo_id = await self.add_repo(HTTPX_DEFAULT)
        evidence = [{"file_path": "httpx/_transports/default.py", "start_line": 1, "end_line": 24,
                     "content": HTTPX_DEFAULT["httpx/_transports/default.py"]}]
        answer = ("There is no `threading.Lock` imported or used in the file (the only imports are `contextlib`, "
                  "`typing`, `traceback`, `ssl` and `httpcore` at `httpx/_transports/default.py:L3-L14`).")
        flagged = await find_unverified_identifiers(self.store, repo_id, answer, evidence)
        self.assertEqual([(item["text"], item.get("not_imported_by")) for item in flagged],
                         [("traceback", "httpx/_transports/default.py")])

    async def test_names_beside_an_import_claim_that_are_not_its_list_are_not_checked(self):
        repo_id = await self.add_repo(HTTPX_DEFAULT)
        evidence = [{"file_path": "httpx/_transports/default.py", "start_line": 1, "end_line": 24,
                     "content": HTTPX_DEFAULT["httpx/_transports/default.py"]}]
        answer = ("`_load_httpcore_exceptions` in `httpx/_transports/default.py:L14-L17` imports `httpcore` lazily, "
                  "and `map_httpcore_exceptions` calls it; nothing imports `threading` there.")
        self.assertEqual(await find_unverified_identifiers(self.store, repo_id, answer, evidence), [])


class WholeAppRankingTests(unittest.TestCase):
    TYPES = ("class Choice(ParamType):\n    name = 'choice'\n\n    def convert(self, value):\n        return value\n\n"
             "    def shell_complete(\n        self, ctx, param, incomplete\n    ):\n        return []\n\n\n"
             "class _OptionParser:\n    def _match_long_opt(self, opt):\n        return opt\n")

    def test_a_method_of_the_named_class_carrying_another_question_word_holds_both(self):
        found = retriever.callable_term_names(
            self.TYPES, ["tests", "cover", "tab", "completion", "choice", "values", "logic"], path="src/click/types.py")
        self.assertEqual(found, {"choice": {"Choice.shell_complete"}, "completion": {"Choice.shell_complete"}})

    def test_one_word_of_a_compound_class_name_does_not_name_the_class(self):
        found = retriever.callable_term_names(self.TYPES, ["help", "wrap", "long", "option"], path="src/click/parser.py")
        self.assertNotIn("_OptionParser._match_long_opt", {name for names in found.values() for name in names})

    def test_a_word_only_documentation_uses_marks_its_sections(self):
        rows = [
            {"id": "code", "file_path": "src/requests/adapters.py", "content": "DEFAULT_RETRIES = 0\nmax_retries = 0"},
            {"id": "doc", "file_path": "docs/user/advanced.rst",
             "content": "Example: Automatic Retries\n--------------------------\nretries = Retry(backoff_factor=0.1)"},
            {"id": "other", "file_path": "docs/user/quickstart.rst", "content": "Make a request with retries."},
        ]
        self.assertEqual(retriever.docs_only_term_sections(rows, ["retries", "backoff"]), {"doc"})
        # A word the code uses too is not the documentation's.
        rows[0]["content"] += "\nbackoff = 1"
        self.assertEqual(retriever.docs_only_term_sections(rows, ["retries", "backoff"]), set())


ADAPTER_DEFAULTS = {
    "pyproject.toml": '[project]\nname = "requests"\n',
    "src/requests/adapters.py": (
        "import os\n\n"
        + "".join(f"def helper_{index}(value):\n    return value\n\n\n" for index in range(30))
        + "DEFAULT_POOLBLOCK = False\nDEFAULT_POOLSIZE = 10\nDEFAULT_RETRIES = 0\nDEFAULT_POOL_TIMEOUT = None\n\n\n"
        "class HTTPAdapter:\n"
        "    def __init__(self, pool_connections=DEFAULT_POOLSIZE, max_retries=DEFAULT_RETRIES):\n"
        "        self.max_retries = max_retries\n"
    ),
}


class DefaultConstantTests(ImportFollowingStoreCase):
    async def test_constants_named_default_and_the_question_words_are_shown(self):
        repo_id = await self.add_repo(ADAPTER_DEFAULTS)
        windows = await retriever.default_constant_evidence(
            self.store, repo_id, "What are the default connection pool size and retry count, and where are they set?", {})
        text = ADAPTER_DEFAULTS["src/requests/adapters.py"]
        shown = {number for window in windows for number in range(window["start_line"], window["end_line"] + 1)}
        self.assertIn(_line_of(text, "DEFAULT_POOLSIZE = 10"), shown)
        self.assertIn(_line_of(text, "DEFAULT_RETRIES = 0"), shown)
        self.assertNotIn("DEFAULT_POOLBLOCK", " ".join(window["_retrieval_reasons"][0] for window in windows))
        self.assertNotIn("DEFAULT_POOL_TIMEOUT", " ".join(window["_retrieval_reasons"][0] for window in windows))


class DocstringQuoteStyleTests(unittest.TestCase):
    BEFORE = 'def to_native_string(string, encoding="ascii"):\n    return string\n'

    def test_quotes_in_docstring_prose_are_not_a_style_violation(self):
        after = ('def to_native_string(string, encoding="ascii"):\n'
                 '    """Given a string object, return the native string type.\n\n'
                 "    The encoding (default: 'ascii') is used to decode it; 'utf-8' also works.\n"
                 '    """\n'
                 '    return string\n')
        self.assertEqual(style_warnings("src/requests/_internal_utils.py", self.BEFORE, after, {"quotes": "double"},
                                        created=False), [])

    def test_a_wrong_quote_in_code_after_a_docstring_is_still_reported(self):
        after = ('def to_native_string(string, encoding="ascii"):\n'
                 '    """Return the native string type.\n\n'
                 "    It decodes 'bytes'.\n"
                 "    \"\"\"; mode = 'strict'\n"
                 "    return string.decode('ascii')\n")
        warnings = style_warnings("src/requests/_internal_utils.py", self.BEFORE, after, {"quotes": "double"},
                                  created=False)
        self.assertEqual([(item["line"], item["column"]) for item in warnings], [(5, 17), (6, 26)])

    def test_template_literals_and_block_comments_spanning_lines_are_text(self):
        before = "const a = 1;\n"
        after = ("const a = 1;\n/*\n * Returns \"x\" or 'y'.\n */\nconst b = `line one\nsays \"hi\" here`;\n"
                 "const c = \"z\";\n")
        warnings = style_warnings("lib/a.js", before, after, {"quotes": "single"}, created=False)
        self.assertEqual([item["line"] for item in warnings], [7])


if __name__ == "__main__":
    unittest.main()
