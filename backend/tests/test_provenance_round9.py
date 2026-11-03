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


if __name__ == "__main__":
    unittest.main()
