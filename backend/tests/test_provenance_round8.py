"""Regressions from simulated customer round 8 of provenance-checked answers.

* A module that only forwards what it exports (``module.exports =
  require('./lib/express')``, ``export * from``, a package ``__init__.py``
  of imports) is followed up to two more files to the real declaration,
  cycle-safe; the reason and the import map say which file it went through
  ("via index.js:11") and the forwarding line is shown. A specifier quoted
  as written (``require('../../..')``) names the import even with no name
  in it.
* A bare common file name is chosen by the code names the question writes
  as code: the file that declares them (counting twice an import of them)
  beats a folder word ("flask's"), so the ``__init__.py`` that defines
  `dumps` is the json package's, and its real import lines are shown.
* Star imports (``from .asgi import *``) bind the names of the target's
  ``__all__``: a name or group the question asks about ("each transport
  class it exports") reaches each definition, and the import map counts the
  file's own ``__all__`` exactly.
* A package the question names that a followed file imports gets its
  manifest line (``httpcore`` -> pyproject.toml); a question about a file's
  imports as a list keeps the manifest lines of its packages; pyproject's
  runtime dependencies come before a requirements file; a requirements
  comment is never a dependency.
* Names the question writes as code (`compileTrust`, FLAG_NEEDS_VALUE) come
  before a module import's members and each gets a window; annotated
  module constants are declarations.
* Release-history questions ("which httpx release added zstd") read the
  changelog, version numbers are search phrases; a documentation section
  whose heading is the question's topic competes with code.
* A named file's section that ends inside a declaration the question is
  about runs to the declaration's end (at most 120 lines); "which tests
  cover X" shows the test functions that mention X, best named first, and
  lists the rest.
* Python module constants and annotated globals are symbols (index time
  and, for older indexes, query time).

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from api.query_router import build_context_with_coverage
from ingest.chunker import extract_symbols
from retrieval import provenance, retriever
from retrieval.code_search import find_symbols, line_declaration
from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods


EXPRESS_LIKE = {
    "package.json": '{\n  "name": "express",\n  "dependencies": {\n    "router": "^2.2.0"\n  }\n}\n',
    "index.js": "/*!\n * express\n */\n\n'use strict';\n\nmodule.exports = require('./lib/express');\n",
    "lib/express.js": (
        "'use strict';\n\n"
        "var proto = require('./application');\n\n"
        "exports = module.exports = createApplication;\n\n"
        "/**\n * Create an express application.\n */\n\n"
        "function createApplication() {\n"
        "  var app = function(req, res, next) {\n"
        "    app.handle(req, res, next);\n"
        "  };\n"
        "  return app;\n"
        "}\n"
    ),
    "lib/application.js": (
        "'use strict';\n\n"
        "var methods = require('./utils').methods;\n"
        "var compileETag = require('./utils').compileETag;\n"
        "var compileQueryParser = require('./utils').compileQueryParser;\n"
        "var compileTrust = require('./utils').compileTrust;\n\n"
        "var app = exports = module.exports = {};\n\n"
        "app.init = function init() {\n"
        "  this.settings = {};\n"
        "};\n"
    ),
    "lib/utils.js": (
        "'use strict';\n\n"
        "exports.methods = ['get', 'post'];\n\n"
        "exports.compileETag = function(val) {\n  return val;\n};\n\n"
        "exports.compileQueryParser = function compileQueryParser(val) {\n  return val;\n};\n\n"
        "exports.compileTrust = function(val) {\n  if (typeof val === 'function') return val;\n  return val;\n};\n"
    ),
    "examples/mvc/lib/boot.js": (
        "'use strict'\n\n/**\n * Module dependencies.\n */\n\n"
        "var express = require('../../..');\n"
        "var fs = require('node:fs');\n\n"
        "module.exports = function(parent, options){\n"
        "  var app = express();\n"
        "  parent.use(app);\n"
        "};\n"
    ),
}

BARRELS = {
    "package.json": '{\n  "name": "barrels",\n  "type": "module"\n}\n',
    "src/main.ts": "import {near, far, deep} from './a/index.js';\n\nexport const all = [near, far, deep];\n",
    "src/a/index.ts": "export * from './b.js';\n",
    "src/a/b.ts": "export * from './c.js';\nexport function near() {\n  return 1;\n}\n",
    "src/a/c.ts": "export * from './d.js';\nexport function far() {\n  return 2;\n}\n",
    "src/a/d.ts": "export function deep() {\n  return 3;\n}\n",
    "src/loop/x.ts": "export * from './y.js';\n",
    "src/loop/y.ts": "export * from './x.js';\n",
    "src/loop/user.ts": "import {missing} from './x.js';\n\nexport const value = missing;\n",
}

FLASK_JSON = {
    "pyproject.toml": (
        '[project]\nname = "demo"\ndependencies = [\n    "itsdangerous>=2.2.0",\n    "werkzeug>=3.1.0",\n]\n'
    ),
    "src/demo/__init__.py": (
        "from .blueprints import Blueprint as Blueprint\n"
        "from .globals import current_app as current_app\n"
        "from .json import jsonify as jsonify\n"
    ),
    "src/demo/blueprints.py": "class Blueprint:\n    \"\"\"A blueprint.\"\"\"\n",
    "src/demo/globals.py": (
        "from werkzeug.local import LocalProxy\n\n"
        "_cv_app = None\n"
        "current_app: \"FlaskProxy\" = LocalProxy(  # type: ignore[assignment]\n"
        "    _cv_app, \"app\"\n"
        ")\n"
    ),
    "src/demo/json/__init__.py": (
        "from __future__ import annotations\n\n"
        "import json as _json\n"
        "import typing as t\n\n"
        "from ..globals import current_app\n"
        "from .provider import _default\n\n\n"
        "def dumps(obj, **kwargs):\n"
        "    if current_app:\n"
        "        return current_app.json.dumps(obj, **kwargs)\n"
        "    kwargs.setdefault(\"default\", _default)\n"
        "    return _json.dumps(obj, **kwargs)\n\n\n"
        "def jsonify(*args, **kwargs):\n"
        "    return current_app.json.response(*args, **kwargs)\n"
    ),
    "src/demo/json/provider.py": "import typing as t\n\n\ndef _default(o: t.Any) -> t.Any:\n    return str(o)\n",
    "src/demo/sessions.py": (
        "from __future__ import annotations\n\n"
        "import hashlib\n"
        "import typing as t\n\n"
        "from itsdangerous import BadSignature\n"
        "from itsdangerous import URLSafeTimedSerializer\n"
        "from werkzeug.datastructures import CallbackDict\n\n"
        "from .json.tag import TaggedJSONSerializer\n\n\n"
        "class SessionMixin(CallbackDict):\n"
        "    pass\n\n\n"
        "class SecureCookieSessionInterface:\n"
        "    serializer = TaggedJSONSerializer()\n"
        "    digest_method = staticmethod(hashlib.sha1)\n"
    ),
    "src/demo/json/tag.py": "class TaggedJSONSerializer:\n    \"\"\"Serializer with tags.\"\"\"\n\n    def dumps(self, value):\n        return value\n",
}

TRANSPORTS = {
    "pyproject.toml": (
        "[project]\nname = \"httpx\"\ndependencies = [\n    \"certifi\",\n    \"httpcore==1.*\",\n    \"idna\",\n]\n"
    ),
    "requirements.txt": (
        "# We're pinning our tooling.\n"
        "# httpcore is pinned by the package itself.\n"
        "-e .[brotli,cli]\n\n"
        "# Tests\n"
        "pytest==8.4.1\n"
    ),
    "httpx/_transports/__init__.py": (
        "from .base import *\n"
        "from .default import *\n"
        "from .mock import *\n\n"
        "__all__ = [\n"
        "    \"AsyncBaseTransport\",\n"
        "    \"BaseTransport\",\n"
        "    \"HTTPTransport\",\n"
        "    \"MockTransport\",\n"
        "    \"WSGIByteStream\",\n"
        "]\n"
    ),
    "httpx/_transports/base.py": (
        "__all__ = [\"AsyncBaseTransport\", \"BaseTransport\"]\n\n\n"
        "class BaseTransport:\n    def handle_request(self, request):\n        raise NotImplementedError()\n\n\n"
        "class AsyncBaseTransport:\n    async def handle_async_request(self, request):\n        raise NotImplementedError()\n"
    ),
    "httpx/_transports/default.py": (
        "from __future__ import annotations\n\n"
        "from .base import BaseTransport\n\n"
        "__all__ = [\"HTTPTransport\"]\n\n\n"
        "class HTTPTransport(BaseTransport):\n"
        "    def __init__(self):\n"
        "        import httpcore\n\n"
        "        self._pool = httpcore.ConnectionPool()\n"
    ),
    "httpx/_transports/mock.py": (
        "from .base import BaseTransport\n\n__all__ = [\"MockTransport\"]\n\n\n"
        "class MockTransport(BaseTransport):\n    def __init__(self, handler):\n        self.handler = handler\n"
    ),
}

CLICK_LIKE = {
    "pyproject.toml": '[project]\nname = "click"\n',
    "src/click/_utils.py": (
        "from __future__ import annotations\n\n"
        "import enum\n"
        "import typing as t\n\n\n"
        "class Sentinel(enum.Enum):\n"
        "    UNSET = object()\n"
        "    FLAG_NEEDS_VALUE = object()\n\n\n"
        "UNSET: t.Literal[Sentinel.UNSET] = Sentinel.UNSET\n"
        "\"\"\"Sentinel used to indicate that a value is not set.\"\"\"\n\n"
        "FLAG_NEEDS_VALUE: t.Literal[Sentinel.FLAG_NEEDS_VALUE] = Sentinel.FLAG_NEEDS_VALUE\n"
    ),
    # Classes apart (helpers between them), so each is a window of its own.
    "src/click/types.py": "".join(
        f"class {name}ParamType:\n    name = \"{name.lower()}\"\n\n    def convert(self, value):\n        return value\n\n\n"
        f"def _helper_{index}(value):\n    value = str(value)\n    value = value.strip()\n    value = value.lower()\n"
        "    return value\n\n\n"
        for index, name in enumerate(["", "Bool", "Int", "Float", "String", "Choice", "Path", "Tuple", "File", "Date"])
    ),
    "src/click/core.py": (
        "from __future__ import annotations\n\n"
        "from types import TracebackType\n\n"
        "from . import types\n"
        "from ._utils import FLAG_NEEDS_VALUE\n"
        "from ._utils import UNSET\n\n\n"
        "class Parameter:\n"
        "    def __init__(self, type=None):\n"
        + "".join(f"        self.t{index} = types.{name}ParamType()\n"
                  for index, name in enumerate(["", "Bool", "Int", "Float", "String", "Choice", "Path", "Tuple", "File",
                                                "Date"]))
        + "        self.default = UNSET\n"
        "        self.flag = FLAG_NEEDS_VALUE\n"
    ),
}


class ReexportHopTests(ImportFollowingStoreCase):
    async def test_a_deep_relative_require_follows_a_forwarding_index_to_the_definition(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        chunks = await self.retrieve(
            repo_id, "In examples/mvc/lib/boot.js, what does require('../../..') actually resolve to, and where is the "
                     "function it hands back defined?")
        line = _line_of(EXPRESS_LIKE["lib/express.js"], "function createApplication")
        definition = _covering(chunks, "lib/express.js", line)
        self.assertTrue(definition)
        self.assertEqual(definition[0]["_retrieval_methods"], ["imported_definition"])
        self.assertIn("via index.js:7", definition[0]["_retrieval_reasons"][0])
        # The forwarding line itself is evidence, so each step can be cited.
        self.assertTrue(_covering(chunks, "index.js", 7))
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertNotIn("(not followed)", import_map["content"].split("\n", 3)[-1].split("node:fs")[0])
        self.assertIn(f"lib/express.js:{line}", import_map["content"])
        self.assertIn("via index.js:7", import_map["content"])

    def test_a_quoted_specifier_names_the_import_even_without_a_name(self):
        question = "In boot.js, what does require('../../..') resolve to?"
        self.assertTrue(retriever.specifier_named_in_question(question, "../../..", language="js"))
        self.assertFalse(retriever.specifier_named_in_question("What does boot.js load?", "../../..", language="js"))

    async def test_star_reexports_are_followed_two_more_files_and_a_cycle_ends(self):
        repo_id = await self.add_repo(BARRELS)
        chunks = await self.retrieve(repo_id, "Where are `near`, `far` and `deep`, which src/main.ts imports, defined?")
        self.assertTrue(_covering(chunks, "src/a/b.ts", _line_of(BARRELS["src/a/b.ts"], "function near")))
        self.assertTrue(_covering(chunks, "src/a/c.ts", _line_of(BARRELS["src/a/c.ts"], "function far")))
        # index -> b -> c is two more files; d would be a third.
        self.assertFalse(_covering(chunks, "src/a/d.ts", 1))
        far = _covering(chunks, "src/a/c.ts", 2)[0]
        self.assertIn("via src/a/index.ts:1", far["_retrieval_reasons"][0])
        # x.ts and y.ts forward to each other: the search ends, nothing is invented.
        looped = await self.retrieve(repo_id, "Where is `missing`, which src/loop/user.ts imports, defined?")
        self.assertFalse(_covering(looped, "src/loop/y.ts", 1))


class BareNameByCodeTests(ImportFollowingStoreCase):
    async def test_the_init_that_defines_the_named_functions_is_chosen_and_its_imports_followed(self):
        repo_id = await self.add_repo(FLASK_JSON)
        chunks = await self.retrieve(
            repo_id, "In the `__init__.py` that defines demo's `dumps` and `jsonify`, where do `_default` and "
                     "`current_app` come from?")
        self.assertEqual(chunks[0]["file_path"], "src/demo/json/__init__.py")
        self.assertTrue(_covering(chunks, "src/demo/json/__init__.py",
                                  _line_of(FLASK_JSON["src/demo/json/__init__.py"], "from .provider import _default")))
        self.assertTrue(_covering(chunks, "src/demo/json/provider.py",
                                  _line_of(FLASK_JSON["src/demo/json/provider.py"], "def _default")))
        self.assertTrue(_covering(chunks, "src/demo/globals.py",
                                  _line_of(FLASK_JSON["src/demo/globals.py"], "current_app:")))

    async def test_a_reexporting_init_is_still_chosen_when_the_question_is_about_its_reexports(self):
        repo_id = await self.add_repo(FLASK_JSON)
        chunks = await self.retrieve(repo_id, "demo's __init__.py re-exports Blueprint and jsonify. where are they "
                                              "actually defined?")
        self.assertEqual(chunks[0]["file_path"], "src/demo/__init__.py")

    def test_a_declaration_counts_more_than_an_import_of_the_same_names(self):
        contents = {path: "\n" + FLASK_JSON[path] for path in ("src/demo/__init__.py", "src/demo/json/__init__.py")}
        chosen = retriever._code_name_choice("the `__init__.py` with `jsonify` and `current_app`", list(contents),
                                             contents)
        self.assertEqual(chosen, "src/demo/json/__init__.py")
        self.assertIsNone(retriever._code_name_choice("the `__init__.py` with `Blueprint`, `jsonify`", list(contents),
                                                      contents))


class StarImportTests(ImportFollowingStoreCase):
    async def test_each_class_a_star_import_brings_in_is_followed_and_the_package_gets_its_manifest_line(self):
        repo_id = await self.add_repo(TRANSPORTS)
        chunks = await self.retrieve(
            repo_id, "httpx/_transports/__init__.py just does `from .x import *` — which file defines each transport "
                     "class it exports? and is httpcore part of this repo?")
        for path, needle in (("httpx/_transports/base.py", "class BaseTransport"),
                             ("httpx/_transports/base.py", "class AsyncBaseTransport"),
                             ("httpx/_transports/default.py", "class HTTPTransport"),
                             ("httpx/_transports/mock.py", "class MockTransport")):
            found = _covering(chunks, path, _line_of(TRANSPORTS[path], needle))
            self.assertTrue(found, needle)
            self.assertIn("imported_definition", _methods(found))
        manifest = _covering(chunks, "pyproject.toml", _line_of(TRANSPORTS["pyproject.toml"], '"httpcore'))
        self.assertTrue(manifest)
        self.assertEqual(manifest[0]["_retrieval_methods"], ["external_package"])
        self.assertIn("imported by httpx/_transports/default.py", manifest[0]["_retrieval_reasons"][0])
        self.assertFalse(_covering(chunks, "requirements.txt", 1))
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertIn("lists exactly 5 names", import_map["content"])
        self.assertIn("exactly the 2 names of `__all__` at httpx/_transports/base.py:1", import_map["content"])


class ManifestTests(ImportFollowingStoreCase):
    async def test_a_question_about_a_files_imports_keeps_the_manifest_lines_of_its_packages(self):
        repo_id = await self.add_repo(FLASK_JSON)
        chunks = await self.retrieve(
            repo_id, "which of the imports at the top of demo's sessions.py are third-party packages vs demo's own "
                     "code? where is TaggedJSONSerializer defined?")
        self.assertTrue(_covering(chunks, "src/demo/json/tag.py", 1))
        manifest = FLASK_JSON["pyproject.toml"]
        for needle in ('"itsdangerous', '"werkzeug'):
            windows = _covering(chunks, "pyproject.toml", _line_of(manifest, needle))
            self.assertTrue(windows, needle)
            self.assertEqual(windows[0]["_retrieval_methods"], ["external_package"])

    def test_pyproject_runtime_dependencies_come_before_a_requirements_file(self):
        def entry(path, line, section):
            return {"name": "httpcore", "version": "==1.*", "manifest_path": path, "manifest_line": line,
                    "section": section, "ecosystem": "python"}
        index = {"python": {"httpcore": [entry("requirements.txt", 3, "requirements"),
                                         entry("pyproject.toml", 32, "dependencies")]}}
        chosen = provenance.declared_package(index, "python", "httpcore", "httpx/_transports/default.py")
        self.assertEqual((chosen["manifest_path"], chosen["manifest_line"]), ("pyproject.toml", 32))

    def test_a_requirements_comment_is_never_a_dependency(self):
        found = provenance.parse_manifest("requirements.txt", TRANSPORTS["requirements.txt"])
        self.assertEqual([(item["name"], item["manifest_line"]) for item in found], [("pytest", 6)])


class ExplicitNamesFirstTests(ImportFollowingStoreCase):
    async def test_every_backticked_name_gets_its_definition(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        chunks = await self.retrieve(
            repo_id, "Where do `methods`, `compileETag`, `compileQueryParser` and `compileTrust` that "
                     "lib/application.js pulls in actually come from?")
        utils = EXPRESS_LIKE["lib/utils.js"]
        for needle in ("exports.methods", "exports.compileETag", "exports.compileQueryParser", "exports.compileTrust"):
            self.assertTrue(_covering(chunks, "lib/utils.js", _line_of(utils, needle)), needle)

    async def test_names_the_question_asks_about_come_before_a_module_imports_members(self):
        repo_id = await self.add_repo(CLICK_LIKE)
        chunks = await self.retrieve(
            repo_id, "In click's core.py, is `types` the standard library module or something in click? and where "
                     "are FLAG_NEEDS_VALUE and UNSET from?")
        utils = CLICK_LIKE["src/click/_utils.py"]
        self.assertTrue(_covering(chunks, "src/click/_utils.py", _line_of(utils, "UNSET: t.Literal")))
        self.assertTrue(_covering(chunks, "src/click/_utils.py", _line_of(utils, "FLAG_NEEDS_VALUE: t.Literal")))
        _, shown = build_context_with_coverage(chunks)
        self.assertTrue(_covering(shown, "src/click/_utils.py", _line_of(utils, "FLAG_NEEDS_VALUE: t.Literal")))


CHANGELOG = {
    "pyproject.toml": '[project]\nname = "httpx"\n',
    "CHANGELOG.md": (
        "# Changelog\n\n"
        "## 0.28.0 (28th November, 2024)\n\n"
        "### Removed\n\n"
        "* The deprecated `proxies` argument has now been removed.\n\n"
        "## 0.27.1 (27th August, 2024)\n\n"
        "### Added\n\n"
        "* Support for `zstd` content decoding using the python `zstandard` package is added.\n"
    ),
    "httpx/_decoders.py": (
        "class ZStandardDecoder:\n    \"\"\"Handle 'zstd' RFC 8878 decoding.\"\"\"\n\n"
        "    def decode(self, data):\n        return data\n"
    ),
    "httpx/_client.py": (
        "class Client:\n    def __init__(self, proxy=None, mounts=None):\n        \"\"\"The proxy argument.\"\"\"\n"
        "        self.proxy = proxy\n"
    ),
}

DOCS = {
    "pyproject.toml": '[project]\nname = "click"\n',
    # Code that mentions some of the question's words, as a real repository does.
    **{f"src/click/module_{index}.py": (
        f"def run_{index}(ctx, value):\n    \"\"\"Run step {index}; see the completion of the value type.\"\"\"\n"
        "    return value\n"
    ) for index in range(12)},
    "docs/shell-completion.md": (
        "# Shell Completion\n\n"
        "Click provides tab completion support for Bash, Zsh, and Fish.\n\n"
        "## Custom Type Completion\n\n"
        "When creating a custom ParamType, override its shell_complete method to provide shell completion "
        "for parameters with the type.\n\n"
        "```python\nclass EnvVarType(ParamType):\n    def shell_complete(self, ctx, param, incomplete):\n"
        "        return [CompletionItem(name) for name in os.environ]\n```\n"
    ),
    "src/click/types.py": (
        "class ParamType:\n"
        "    def shell_complete(self, ctx, param, incomplete):\n"
        "        \"\"\"Return a list of completions for the incomplete value of this custom parameter type.\"\"\"\n"
        "        return []\n"
    ),
    "src/click/shell_completion.py": (
        "class CompletionItem:\n    \"\"\"Represents a completion value and metadata about the value.\"\"\"\n\n"
        "def shell_complete(cli, ctx_args, prog_name, complete_var, instruction):\n"
        "    \"\"\"Perform shell completion for the custom type and parameter.\"\"\"\n"
        "    return 0\n\n"
        "def _resolve_context(cli, ctx_args, prog_name, args):\n    return cli\n\n"
        "class ShellComplete:\n    \"\"\"Base class for providing shell completion support.\"\"\"\n"
        "    def get_completions(self, args, incomplete):\n        \"\"\"Tab completion for a custom type.\"\"\"\n"
        "        return []\n"
    ),
}


class DocsAndChangelogTests(ImportFollowingStoreCase):
    def test_release_history_wording(self):
        for question in ("Which httpx release added zstd decoding, and when was the proxies argument removed?",
                         "When was the proxies argument removed?", "What does the changelog say about zstd?"):
            self.assertTrue(retriever.is_release_history_question(question), question)
        for question in ("When does the client change the proxy?", "How is zstd decoding done?"):
            self.assertFalse(retriever.is_release_history_question(question), question)

    async def test_a_release_question_reads_the_changelog(self):
        repo_id = await self.add_repo(CHANGELOG)
        chunks = await self.retrieve(
            repo_id, "Which httpx release added zstd decoding, and when was the proxies argument removed?")
        _, shown = build_context_with_coverage(chunks)
        self.assertTrue(_covering(shown, "CHANGELOG.md", _line_of(CHANGELOG["CHANGELOG.md"], "`zstd`")))
        self.assertTrue(_covering(shown, "CHANGELOG.md", _line_of(CHANGELOG["CHANGELOG.md"], "`proxies`")))
        # The plan says so, for the answer endpoint's own orientation-file filter.
        self.assertTrue(retriever.build_evidence_plan(
            "Which httpx release added zstd decoding?")["changelog_allowed"])
        self.assertFalse(retriever.build_evidence_plan("How is zstd decoding done?")["changelog_allowed"])
        # Without release wording the changelog stays an orientation file.
        plain = await self.retrieve(repo_id, "How is zstd decoding done?")
        self.assertFalse([chunk for chunk in plain if chunk.get("file_path") == "CHANGELOG.md"])

    def test_document_headings_are_read_from_markdown_and_rst(self):
        chunk = {"file_path": "docs/a.md", "content": "# Title\n\n```\n# not a heading\n```\n\n## Custom Type Completion\n"}
        self.assertEqual(retriever.document_headings(chunk), ["Title", "Custom Type Completion"])
        rst = {"file_path": "docs/a.rst", "content": "Application Factories\n=====================\n\ntext\n"}
        self.assertEqual(retriever.document_headings(rst), ["Application Factories"])
        terms = retriever.search_terms("How do I give my custom parameter type tab completion?")
        self.assertTrue(retriever.heading_matches_question(chunk, terms))
        self.assertFalse(retriever.heading_matches_question(rst, terms))

    async def test_a_docs_section_titled_with_the_question_competes_with_code(self):
        repo_id = await self.add_repo(DOCS)
        chunks = await self.retrieve(repo_id, "How do I give my custom parameter type tab completion?")
        _, shown = build_context_with_coverage(chunks)
        line = _line_of(DOCS["docs/shell-completion.md"], "## Custom Type Completion")
        self.assertTrue(_covering(shown, "docs/shell-completion.md", line))


KY_LIKE = {
    "package.json": '{\n  "name": "ky",\n  "type": "module"\n}\n',
    "source/core/Ky.ts": (
        "export class Ky {\n"
        + "".join(f"\thelper{index}(value: number) {{\n" + "".join(f"\t\tconst v{line} = value + {line};\n"
                                                                    for line in range(30)) + "\t\treturn value;\n\t}\n\n"
                  for index in range(4))
        + "\tasync #calculateRetryDelay(error: unknown) {\n"
        + "".join(f"\t\tconst step{line} = {line};\n" for line in range(70))
        + "\t\tconst retryAfter = 'Retry-After decision';\n"
        + "\t\treturn step0;\n\t}\n\n"
        + "".join(f"\tother{index}(value: number) {{\n" + "".join(f"\t\tconst w{line} = value * {line};\n"
                                                                   for line in range(30)) + "\t\treturn value;\n\t}\n\n"
                  for index in range(4))
        + "}\n"
    ),
}

TESTS_LIKE = {
    "pyproject.toml": '[project]\nname = "demo"\n',
    "src/demo/blueprints.py": "class Blueprint:\n    def __init__(self, name, url_prefix=None):\n        self.url_prefix = url_prefix\n",
    "tests/test_blueprints.py": "import pytest\n\n\n" + "".join(
        f"def test_template_filter_{index}(app):\n    bp = Blueprint('bp', url_prefix='/py')\n    assert bp\n\n\n"
        for index in range(12)
    ) + (
        "@pytest.mark.parametrize(\n    (\"prefix\", \"rule\"),\n    [(\"\", \"/\"), (\"/\", \"\")],\n)\n"
        "def test_blueprint_prefix_slash(app, prefix, rule):\n    bp = Blueprint('test', url_prefix=prefix)\n"
        "    assert bp\n\n\n"
        "def test_nesting_url_prefixes(app):\n    parent = Blueprint('parent', url_prefix='/parent')\n"
        "    child = Blueprint('child', url_prefix='/child')\n    assert parent and child\n"
    ),
}


class WindowTests(ImportFollowingStoreCase):
    async def test_a_section_that_cuts_a_declaration_the_question_is_about_runs_to_its_end(self):
        repo_id = await self.add_repo(KY_LIKE)
        text = KY_LIKE["source/core/Ky.ts"]
        lines = text.split("\n")
        start, decision = _line_of(text, "#calculateRetryDelay"), _line_of(text, "Retry-After decision")
        end = decision + 2

        def section(first: int, last: int) -> dict:
            # As an index built before keyword-less methods were boundaries cut it.
            return {"id": f"s{first}", "file_path": "source/core/Ky.ts", "start_line": first, "end_line": last,
                    "language": "ts", "content": "\n".join(lines[first - 1:last]), "_retrieval_reasons": ["named"]}

        cut, later = section(start - 20, start + 30), section(start + 31, end + 20)
        extended = await retriever.extend_cut_declarations(self.store, repo_id, [cut], ["refactor", "retry", "decision"])
        self.assertEqual(extended, [cut])
        self.assertEqual(cut["end_line"], end)
        self.assertEqual(cut["content"].split("\n")[-1], lines[end - 1])
        self.assertIn(f"Extended to line {end}, the end of `calculateRetryDelay`", cut["_retrieval_reasons"][-1])
        # The next section no longer repeats those lines.
        trimmed = retriever._trim_overlaps(extended, [later])
        self.assertEqual(trimmed[0]["start_line"], end + 1)
        self.assertEqual(trimmed[0]["content"].split("\n")[0], lines[end])
        # A declaration the question is not about stays cut.
        other = section(start - 20, start + 30)
        self.assertEqual(await retriever.extend_cut_declarations(self.store, repo_id, [other], ["timeout"]), [])
        self.assertEqual(other["end_line"], start + 30)

    async def test_which_tests_cover_a_name_shows_the_best_named_tests_and_lists_the_rest(self):
        repo_id = await self.add_repo(TESTS_LIKE)
        chunks = await self.retrieve(repo_id, "Which tests cover blueprints registered with a url_prefix?")
        text = TESTS_LIKE["tests/test_blueprints.py"]
        _, shown = build_context_with_coverage(chunks)
        for needle in ("def test_nesting_url_prefixes", "def test_blueprint_prefix_slash"):
            self.assertTrue(_covering(shown, "tests/test_blueprints.py", _line_of(text, needle)), needle)
        # A parametrised test's cases come with it.
        self.assertTrue(_covering(shown, "tests/test_blueprints.py", _line_of(text, "@pytest.mark.parametrize")))
        listing = next(chunk for chunk in chunks if chunk.get("_synthetic") == "test_listing")
        self.assertIn("14 test functions in 1 test files mention `url_prefix`", listing["content"])
        self.assertIn("Not shown (6", listing["content"])
        plan = listing["_evidence_plan"]["covering_tests"]
        self.assertEqual((plan["tests"], plan["shown"], plan["omitted"]), (14, 8, 6))


class ModuleConstantSymbolTests(ImportFollowingStoreCase):
    def test_module_constants_and_annotated_globals_are_symbols(self):
        source = CLICK_LIKE["src/click/_utils.py"] + "logger = object()\n__all__ = ['UNSET']\n"
        self.assertEqual(extract_symbols(source, "py"), ["Sentinel", "UNSET", "FLAG_NEEDS_VALUE"])
        self.assertEqual(line_declaration("current_app: FlaskProxy = LocalProxy(", "src/demo/globals.py"),
                         ("current_app", "variable"))
        self.assertEqual(line_declaration("UNSET: t.Final = object()", "a.py"), ("UNSET", "const"))
        self.assertIsNone(line_declaration("    UNSET = object()", "a.py"))
        self.assertIsNone(line_declaration("UNSET = object()", "a.js"))

    async def test_symbol_search_finds_module_constants_in_an_older_index(self):
        repo_id = await self.add_repo(CLICK_LIKE)
        # An index built before constants were symbols.
        await self.store.execute("UPDATE chunks SET symbols = '[\"Sentinel\"]' WHERE file_path = 'src/click/_utils.py'")
        found = await find_symbols(self.store, repo_id, "FLAG_NEEDS_VALUE")
        utils = CLICK_LIKE["src/click/_utils.py"]
        self.assertEqual([(item["path"], item["line"]) for item in found][:1],
                         [("src/click/_utils.py", _line_of(utils, "FLAG_NEEDS_VALUE: t.Literal"))])


if __name__ == "__main__":
    unittest.main()
