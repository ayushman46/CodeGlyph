"""Provenance-checked answers: one import hop, and where packages come from.

* A question about what a named file loads, re-exports or calls follows the
  file's imports one hop (through the resolved graph) to the definition it
  loads: ``index.js`` -> ``createApplication``, ``from .core import Command``
  -> ``class Command``, ``sessions.Session()`` -> ``class Session``.
* A bare import (``require('router')``, ``from werkzeug.exceptions import``)
  is an external package: its manifest line is evidence, and the generated
  import map says the package's source is not in this repository.
* A requested path that is not indexed but names a declared package
  (``lib/router/index.js``) gets the package's import lines and manifest line
  instead of no evidence; an answer that names such a path is labelled
  ``external_dependency`` rather than "not in the index".

Database tests use a temporary embedded libSQL file seeded through the real
chunker, and the graph is built by the same scanner as indexing. No network.
"""

import asyncio
import tempfile
import time
import unittest
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from agent.agent import build_answer_messages
from api import impact, query_router
from api.answer_trust import find_unverified_identifiers
from api.query_router import build_citations, build_context_with_coverage, ensure_import_graph, validate_answer_references
from database import TursoStore, apply_migrations
from ingest.chunker import chunk_file_content
from ingest.embedder import EmbeddingUnavailableError
from retrieval import provenance, retriever
from retrieval.retriever import (
    build_evidence_plan,
    concept_words,
    is_outgoing_import_question,
)

EXPRESS = {
    "index.js": "/*!\n * express\n */\n\n'use strict';\n\nmodule.exports = require('./lib/express');\n",
    "lib/express.js": (
        "'use strict';\n\n"
        "var bodyParser = require('body-parser')\n"
        "var EventEmitter = require('node:events').EventEmitter;\n"
        "var mixin = require('merge-descriptors');\n"
        "var proto = require('./application');\n"
        "var Router = require('router');\n\n"
        "exports = module.exports = createApplication;\n\n"
        "function createApplication() {\n"
        "  var app = function(req, res, next) {\n"
        "    app.handle(req, res, next);\n"
        "  };\n"
        "  mixin(app, EventEmitter.prototype, false);\n"
        "  mixin(app, proto, false);\n"
        "  app.init();\n"
        "  return app;\n"
        "}\n\n"
        "exports.Router = Router;\n"
        "exports.static = require('serve-static');\n"
    ),
    "lib/application.js": (
        "'use strict';\n\n"
        "var finalhandler = require('finalhandler');\n"
        "var Router = require('router');\n\n"
        "var app = exports = module.exports = {};\n\n"
        "/**\n * Initialize the server.\n */\n\n"
        "app.init = function init() {\n"
        "  this.cache = Object.create(null);\n"
        "  this.router = new Router();\n"
        "};\n\n"
        "app.handle = function handle(req, res, callback) {\n"
        "  this.router.handle(req, res, callback);\n"
        "};\n"
    ),
    "package.json": (
        "{\n"
        '  "name": "express",\n'
        '  "version": "5.1.0",\n'
        '  "dependencies": {\n'
        '    "body-parser": "^2.2.0",\n'
        '    "finalhandler": "^2.1.0",\n'
        '    "merge-descriptors": "^2.0.0",\n'
        '    "router": "^2.2.0",\n'
        '    "serve-static": "^2.2.0"\n'
        "  },\n"
        '  "devDependencies": {\n'
        '    "mocha": "^10.7.3"\n'
        "  }\n"
        "}\n"
    ),
    "test/app.router.js": "var express = require('../');\nvar request = require('supertest');\n",
}

PYTHON = {
    "pyproject.toml": (
        "[project]\n"
        'name = "demo"\n'
        "dependencies = [\n"
        '    "click>=8.1.3",\n'
        '    "Werkzeug>=3.1.0",\n'
        "]\n\n"
        "[project.optional-dependencies]\n"
        'dotenv = ["python-dotenv"]\n'
    ),
    "src/demo/__init__.py": (
        "from .core import Argument as Argument\n"
        "from .core import Command as Command\n"
        "from .api import get\n"
        "from ._client import *\n"
    ),
    "src/demo/core.py": (
        "from werkzeug.exceptions import HTTPException\n\n\n"
        "class Argument:\n"
        '    """A positional parameter."""\n\n'
        "class Command:\n"
        '    """Commands are the basic building block."""\n\n'
        "    def invoke(self, ctx):\n"
        "        return ctx\n"
    ),
    "src/demo/api.py": (
        "from __future__ import annotations\n\n"
        "from . import sessions\n"
        "from .models import Response\n\n\n"
        "def request(method, url, **kwargs) -> Response:\n"
        '    """Send a request.\n\n'
        "    >>> sessions.Example()\n"
        '    """\n'
        "    with sessions.Session() as session:\n"
        "        return session.request(method=method, url=url, **kwargs)\n\n\n"
        "def get(url, params=None, **kwargs):\n"
        '    return request("get", url, params=params, **kwargs)\n'
    ),
    "src/demo/sessions.py": "class Example:\n    pass\n\n\nclass Session:\n    def request(self, method, url):\n        return method\n",
    "src/demo/models.py": "class Response:\n    status_code = 200\n",
    "src/demo/_client.py": "__all__ = [\"Client\", \"AsyncClient\"]\n\n\nclass Client:\n    pass\n\n\nclass AsyncClient:\n    pass\n",
}

TYPESCRIPT = {
    "package.json": '{\n  "name": "ky",\n  "type": "module",\n  "devDependencies": {\n    "ava": "^6.0.0"\n  }\n}\n',
    "source/index.ts": (
        "/*! MIT License */\n\n"
        "import {Ky} from './core/Ky.js';\n"
        "import {\n"
        "\trequestMethods,\n"
        "\tstop,\n"
        "} from './core/constants.js';\n\n"
        "const createInstance = () => Ky.create;\n"
        "export default createInstance;\n"
    ),
    "source/core/Ky.ts": (
        "import {stop} from './constants.js';\n\n"
        "export class Ky {\n"
        "\tstatic create(input: string) {\n"
        "\t\treturn new Ky(input);\n"
        "\t}\n"
        "}\n"
    ),
    "source/core/constants.ts": "export const requestMethods = ['get'] as const;\nexport const stop = Symbol('stop');\n",
}


def _line_of(text: str, needle: str) -> int:
    for number, line in enumerate(text.split("\n"), 1):
        if needle in line:
            return number
    raise AssertionError(f"{needle!r} not in text")


def _covering(chunks: list[dict], path: str, line: int) -> list[dict]:
    return [chunk for chunk in chunks if chunk.get("file_path") == path and not chunk.get("_synthetic")
            and int(chunk["start_line"]) <= line <= int(chunk["end_line"])]


def _methods(chunks: list[dict]) -> set[str]:
    return {method for chunk in chunks for method in chunk.get("_retrieval_methods") or []}


class ImportFollowingStoreCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TursoStore(f"file:{Path(self._tmp.name) / 'imports.db'}", "local-test-token")
        await apply_migrations(self.store)

    async def asyncTearDown(self):
        await self.store.close()
        self._tmp.cleanup()

    async def add_repo(self, files: dict[str, str], *, graph: bool = True) -> str:
        repo_id = f"repo-{uuid.uuid4()}"
        rows = []
        for path, text in files.items():
            for chunk in chunk_file_content(text, path):
                rows.append({**chunk, "id": str(uuid.uuid4()), "repo_id": repo_id, "embedding": None})
        now = datetime.now(UTC).isoformat()
        await self.store.execute(
            "INSERT INTO repos (id, user_id, repo_name, github_url, status, chunk_count, created_at, updated_at) "
            "VALUES (?, 'user-1', ?, 'https://github.com/acme/demo.git', 'ready', ?, ?, ?)",
            [repo_id, repo_id, len(rows), now, now],
        )
        await self.store.insert_chunks(rows)
        if graph:
            await impact.rebuild_dependency_graph_from_index(self.store, repo_id)
        return repo_id

    async def retrieve(self, repo_id: str, question: str, workflow: str = "general") -> list[dict]:
        with patch.object(retriever, "embed_query", side_effect=EmbeddingUnavailableError("offline")):
            return await retriever.retrieve_context(self.store, repo_id, question, top_k=8, workflow=workflow)


class ImportFollowingTests(ImportFollowingStoreCase):
    async def test_an_entry_file_leads_to_the_definition_it_loads(self):
        repo_id = await self.add_repo(EXPRESS)
        chunks = await self.retrieve(repo_id, "What does the root index.js file load?")
        self.assertEqual(chunks[0]["file_path"], "index.js")
        line = _line_of(EXPRESS["lib/express.js"], "function createApplication")
        definition = _covering(chunks, "lib/express.js", line)
        self.assertTrue(definition)
        self.assertEqual(definition[0]["_retrieval_methods"], ["imported_definition"])
        self.assertIn("loaded by index.js:7", definition[0]["_retrieval_reasons"][0])
        self.assertIn("default export `createApplication`", definition[0]["_retrieval_reasons"][0])
        # The generated import map is evidence for the model, never a citation.
        import_map = [chunk for chunk in chunks if chunk.get("_synthetic") == "import_map"]
        self.assertEqual(len(import_map), 1)
        self.assertIn(f"lib/express.js:{line}", import_map[0]["content"])
        context, shown = build_context_with_coverage(chunks)
        self.assertIn("Generated import map for index.js", context)
        self.assertNotIn("import_map", {method for citation in build_citations(shown, {"github_url": ""})
                                       for method in citation["retrieval_methods"]})

    async def test_external_packages_show_their_manifest_line_and_mixed_in_members(self):
        repo_id = await self.add_repo(EXPRESS)
        chunks = await self.retrieve(repo_id, "What does lib/express.js load and what does createApplication mix in?")
        manifest = EXPRESS["package.json"]
        router_line = _line_of(manifest, '"router"')
        windows = _covering(chunks, "package.json", router_line)
        self.assertTrue(windows)
        self.assertEqual(windows[0]["_retrieval_methods"], ["external_package"])
        self.assertIn("router ^2.2.0 (package.json:", windows[0]["_retrieval_reasons"][0])
        # devDependencies are not imported by lib/express.js: not shown.
        self.assertFalse(_covering(chunks, "package.json", _line_of(manifest, '"mocha"')))
        # ``proto = require('./application')``: the exported object and its first member.
        self.assertTrue(_covering(chunks, "lib/application.js", _line_of(EXPRESS["lib/application.js"], "app.init = function")))
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertRegex(import_map["content"], r"`router` \(Router\) -> external package router \^2\.2\.0 \(package\.json:\d+\); "
                                                r"its source is not in this repository")
        self.assertIn("`node:events` (EventEmitter) -> Node.js built-in module", import_map["content"])
        plan = chunks[0]["_evidence_plan"]
        self.assertIn("router", {item["package"] for item in plan["external_packages"]})

    async def test_python_re_export_and_named_import(self):
        repo_id = await self.add_repo(PYTHON)
        chunks = await self.retrieve(
            repo_id, "What does src/demo/__init__.py export, and where is the Command class it exports defined?",
        )
        core = PYTHON["src/demo/core.py"]
        self.assertTrue(_covering(chunks, "src/demo/core.py", _line_of(core, "class Command")))
        reason = _covering(chunks, "src/demo/core.py", _line_of(core, "class Command"))[0]["_retrieval_reasons"][0]
        self.assertIn("loaded by src/demo/__init__.py:2 (`.core`)", reason)
        # A name the question does not use is not followed when one it uses is ...
        chunks = await self.retrieve(repo_id, "src/demo/__init__.py re-exports Command; show me the class it re-exports.")
        self.assertTrue(_covering(chunks, "src/demo/core.py", _line_of(core, "class Command")))
        self.assertFalse(_covering(chunks, "src/demo/core.py", _line_of(core, "class Argument")))

    async def test_a_lowercase_function_name_is_followed_from_an_init_file(self):
        repo_id = await self.add_repo(PYTHON)
        chunks = await self.retrieve(repo_id, "Where is demo.get defined? src/demo/__init__.py imports it from somewhere.")
        self.assertTrue(_covering(chunks, "src/demo/api.py", _line_of(PYTHON["src/demo/api.py"], "def get(")))

    async def test_what_a_function_calls_through_an_imported_module(self):
        repo_id = await self.add_repo(PYTHON)
        chunks = await self.retrieve(repo_id, "In src/demo/api.py, what does request() call, and where is that defined?")
        sessions = PYTHON["src/demo/sessions.py"]
        self.assertTrue(_covering(chunks, "src/demo/sessions.py", _line_of(sessions, "class Session")))
        # A docstring example (``sessions.Example()``) is not a call, and a
        # type in the signature is not something request() calls.
        self.assertFalse(_covering(chunks, "src/demo/sessions.py", _line_of(sessions, "class Example")))
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path") == "src/demo/models.py"])

    async def test_a_star_import_brings_in_the_names_of_dunder_all(self):
        repo_id = await self.add_repo(PYTHON)
        chunks = await self.retrieve(repo_id, "What does src/demo/__init__.py import from src/demo/_client.py?")
        client = PYTHON["src/demo/_client.py"]
        for name in ("class Client", "class AsyncClient"):
            self.assertTrue(_covering(chunks, "src/demo/_client.py", _line_of(client, name)), name)
        # Only the named module's imports: core.py is not followed.
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path") == "src/demo/core.py"])

    async def test_typescript_import_specifier_in_the_question_is_not_a_missing_file(self):
        repo_id = await self.add_repo(TYPESCRIPT)
        chunks = await self.retrieve(repo_id, "What does source/index.ts import from ./core/Ky.js, and where is it defined?")
        self.assertTrue(_covering(chunks, "source/core/Ky.ts", _line_of(TYPESCRIPT["source/core/Ky.ts"], "export class Ky")))
        plan = chunks[0]["_evidence_plan"]
        self.assertNotIn("missing_files", plan)
        self.assertEqual(plan["requested_imports"], {"core/Ky.js": "source/core/Ky.ts"})
        # A multi-line ``import {...} from`` statement keeps its names.
        statements = provenance.import_statements("source/index.ts", list(enumerate(TYPESCRIPT["source/index.ts"].split("\n"), 1)))
        self.assertEqual(statements[1]["bindings"], [("requestMethods", "requestMethods"), ("stop", "stop")])
        self.assertEqual((statements[1]["first_line"], statements[1]["last_line"]), (4, 7))

    async def test_an_imported_external_name_cites_the_manifest_not_a_path(self):
        repo_id = await self.add_repo(PYTHON)
        chunks = await self.retrieve(repo_id, "Where is HTTPException, which src/demo/core.py imports, defined?")
        manifest = _covering(chunks, "pyproject.toml", _line_of(PYTHON["pyproject.toml"], "Werkzeug"))
        self.assertTrue(manifest)
        self.assertIn("Werkzeug >=3.1.0 (pyproject.toml:5)", manifest[0]["_retrieval_reasons"][0])
        self.assertEqual([item["package"] for item in chunks[0]["_evidence_plan"]["external_packages"]], ["Werkzeug"])
        # No other file is presented as HTTPException's definition.
        self.assertFalse(_methods(chunks) & {"imported_definition"})

    async def test_incoming_question_gets_no_outgoing_sections(self):
        repo_id = await self.add_repo(EXPRESS)
        chunks = await self.retrieve(repo_id, "Which modules import lib/application.js?")
        self.assertIn("dependency", _methods(chunks))
        self.assertFalse(_methods(chunks) & {"imported_definition", "external_package", "import_map"})
        # Nor does an ordinary question about a file that is not an entry point.
        chunks = await self.retrieve(repo_id, "Explain lib/application.js")
        self.assertFalse(_methods(chunks) & {"imported_definition", "external_package", "import_map"})

    async def test_a_missing_folder_that_is_a_package_gets_its_provenance(self):
        repo_id = await self.add_repo(EXPRESS)
        question = ("An old tutorial says routing lives in lib/router/index.js and lib/router/route.js. "
                    "Where does routing live in this version?")
        chunks = await self.retrieve(repo_id, question)
        self.assertTrue(_covering(chunks, "lib/application.js", _line_of(EXPRESS["lib/application.js"], "require('router')")))
        self.assertTrue(_covering(chunks, "package.json", _line_of(EXPRESS["package.json"], '"router"')))
        # Library code first: the test file's imports are not shown.
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path", "").startswith("test/")])
        note = next(chunk for chunk in chunks if chunk.get("_synthetic") == "package_provenance")
        self.assertIn("`lib/router/index.js` is not in this repository", note["content"])
        self.assertIn("router ^2.2.0", note["content"])
        plan = chunks[0]["_evidence_plan"]
        self.assertEqual(plan["missing_files"], ["lib/router/index.js", "lib/router/route.js"])
        # A missing path that names no package gets no source evidence, only
        # the listing of its nearest indexed folder (round 6: the reply must
        # still say the file is not in the index and name the real files).
        missing = await self.retrieve(repo_id, "Explain lib/widgets/gadget.js")
        self.assertEqual([chunk.get("_synthetic") for chunk in missing], ["directory_listing"])
        self.assertIn("lib/express.js", missing[0]["content"])
        self.assertEqual(missing[0]["_evidence_plan"]["missing_files"], ["lib/widgets/gadget.js"])
        # Editing never invents evidence for a missing file.
        self.assertEqual(await self.retrieve(repo_id, "Fix the bug in lib/router/index.js", workflow="editing"), [])

    async def test_where_does_a_concept_live_names_the_package_beside_the_named_file(self):
        repo_id = await self.add_repo(EXPRESS)
        chunks = await self.retrieve(repo_id, "Where is routing implemented, and what does index.js load?")
        self.assertTrue(_covering(chunks, "lib/express.js", _line_of(EXPRESS["lib/express.js"], "function createApplication")))
        self.assertTrue(_covering(chunks, "lib/application.js", _line_of(EXPRESS["lib/application.js"], "require('router')")))
        self.assertTrue(_covering(chunks, "package.json", _line_of(EXPRESS["package.json"], '"router"')))

    async def test_an_old_graph_is_upgraded_before_imports_are_followed(self):
        repo_id = await self.add_repo(PYTHON, graph=False)
        # The graph an older resolver wrote: no version row, and no edge for
        # ``from . import sessions``.
        await self.store.execute(
            "INSERT INTO repo_dependencies (repo_id, source_file, target_file, import_name, line_number) "
            "VALUES (?, 'src/demo/api.py', 'src/demo/models.py', '.models', 4)", [repo_id],
        )
        question = "In src/demo/api.py, what does request() call, and where is that defined?"
        sessions_line = _line_of(PYTHON["src/demo/sessions.py"], "class Session")
        self.assertFalse(_covering(await self.retrieve(repo_id, question), "src/demo/sessions.py", sessions_line))
        result = await ensure_import_graph(self.store, {"id": repo_id}, question, "general")
        self.assertTrue(result["rebuilt"])
        self.assertTrue(_covering(await self.retrieve(repo_id, question), "src/demo/sessions.py", sessions_line))
        # Questions that name no file, and editing, leave the graph alone.
        self.assertIsNone(await ensure_import_graph(self.store, {"id": repo_id}, "How do sessions work?", "general"))
        self.assertIsNone(await ensure_import_graph(self.store, {"id": repo_id}, question, "editing"))


class ExternalDependencyReferenceTests(ImportFollowingStoreCase):
    async def test_invented_paths_that_name_a_package_stay_flagged_with_a_package_hint(self):
        # A path named like a package may be invented: it keeps its
        # ``not_in_index`` warning and carries the package only as a hint.
        # Only a path inside the installed package is ``external_dependency``.
        repo_id = await self.add_repo(EXPRESS)
        evidence = [{"file_path": "lib/express.js", "start_line": 1, "end_line": 20, "content": ""}]
        answer = ("Routing lives in `lib/router.js` and `lib/router/index.js`; static files in `lib/static.js`. "
                  "See `lib/widgets.js`, `node_modules/router/index.js` and `lib/express.js:L3`.")
        _, references = await validate_answer_references(self.store, repo_id, answer, evidence)
        by_text = {item["text"]: item for item in references}
        router_line = _line_of(EXPRESS["package.json"], '"router"')
        for text in ("lib/router.js", "lib/router/index.js", "node_modules/router/index.js"):
            self.assertFalse(by_text[text]["valid"])
            self.assertEqual((by_text[text]["package"], by_text[text]["version"], by_text[text]["manifest_path"],
                              by_text[text]["manifest_line"]), ("router", "^2.2.0", "package.json", router_line))
        for text in ("lib/router.js", "lib/router/index.js"):
            self.assertEqual((by_text[text]["reason"], by_text[text]["package_hint"]), ("not_in_index", "name"))
        self.assertEqual(by_text["node_modules/router/index.js"]["reason"], "external_dependency")
        # ``exports.static = require('serve-static')``: re-exported as ``static``.
        static = by_text["lib/static.js"]
        self.assertEqual((static["reason"], static["package_hint"], static["package"], static["imported_as"]),
                         ("not_in_index", "import", "serve-static", "static"))
        self.assertEqual(static["import_site"], f"lib/express.js:{_line_of(EXPRESS['lib/express.js'], 'serve-static')}")
        self.assertEqual(by_text["lib/widgets.js"]["reason"], "not_in_index")
        self.assertNotIn("package", by_text["lib/widgets.js"])
        self.assertTrue(by_text["lib/express.js:L3"]["valid"])

    async def test_a_quoted_import_specifier_resolves_to_the_file_it_imports(self):
        repo_id = await self.add_repo(TYPESCRIPT)
        chunks = await self.retrieve(repo_id, "What does source/index.ts import from ./core/Ky.js, and where is it defined?")
        _, shown = build_context_with_coverage(chunks)
        answer = "It imports `Ky` from `./core/Ky.js`, defined in `source/core/Ky.ts:L3`; `./core/Gone.js` is not."
        _, references = await validate_answer_references(self.store, repo_id, answer, shown)
        by_text = {item["text"]: item for item in references}
        self.assertTrue(by_text["./core/Ky.js"]["valid"])
        self.assertEqual(by_text["./core/Ky.js"]["file_path"], "source/core/Ky.ts")
        self.assertTrue(by_text["source/core/Ky.ts:L3"]["valid"])
        self.assertEqual(by_text["./core/Gone.js"]["reason"], "not_in_index")

    async def test_code_names_called_through_a_declared_package_are_checked_against_the_repository(self):
        # A package's own source is not indexed, so a name called through it
        # counts as real only when the repository uses it; an invented one
        # (``NotARealName``) is flagged and marked with the package.
        repo_id = await self.add_repo(PYTHON)
        answer = ("It raises `werkzeug.exceptions.HTTPException` or `werkzeug.exceptions.NotARealName` "
                  "and calls `demo_helper_invented()`.")
        flagged = await find_unverified_identifiers(self.store, repo_id, answer, [])
        self.assertEqual([(item["text"], item.get("package")) for item in flagged],
                         [("werkzeug.exceptions.NotARealName", "Werkzeug"), ("demo_helper_invented()", None)])


SHOP = {
    "package.json": (
        "{\n"
        '  "name": "shop",\n'
        '  "dependencies": {\n'
        '    "stripe": "^14.0.0",\n'
        '    "axios": "^1.6.0",\n'
        '    "express": "^4.18.0",\n'
        '    "ui": "workspace:*"\n'
        "  },\n"
        '  "devDependencies": {\n'
        '    "prisma": "^5.0.0"\n'
        "  }\n"
        "}\n"
    ),
    "src/lib/payments.ts": "import Stripe from 'stripe'\n\nexport const stripe = new Stripe('key')\n",
    "src/server/app.js": "const express = require('express')\nconst axios = require('axios')\nmodule.exports = express()\n",
    "packages/ui/src/Button.tsx": "export const Button = () => null\n",
}

DJANGO = {
    "requirements.txt": "Django==4.2\nrequests>=2.31\n",
    "shop/models.py": (
        "from django.db import models\n"
        "from django.http import HttpRequest, JsonResponse\n"
        "import requests\n\n\n"
        "class Order(models.Model):\n"
        "    def fetch(self):\n"
        "        return requests.get('https://example.com')\n"
    ),
}

FASTAPI = {
    "requirements.txt": "fastapi==0.110\nrequests==2.31\n",
    "app/main.py": (
        "from fastapi import FastAPI\n\n"
        "app = FastAPI()\n\n\n"
        "@app.get('/items')\n"
        "def read_items():\n"
        "    return []\n"
    ),
    "app/clients/weather.py": "import requests\n\n\ndef forecast():\n    return requests.get('https://example.com')\n",
}


class ReviewFindingRegressionTests(ImportFollowingStoreCase):
    """Repros from the independent review of the provenance feature."""

    async def _references(self, repo_id: str, answer: str, **kwargs) -> dict[str, dict]:
        evidence = [{"file_path": "package.json", "start_line": 1, "end_line": 3, "content": ""}]
        _, references = await validate_answer_references(self.store, repo_id, answer, evidence, **kwargs)
        return {item["text"]: item for item in references}

    async def test_invented_paths_named_like_a_package_stay_flagged(self):
        # Finding 1: a folder or file named like a declared package is not
        # that package's code; only a path inside node_modules is.
        repo_id = await self.add_repo(SHOP, graph=False)
        invented = ["src/lib/stripe.ts", "src/services/axios.js", "src/server/express/middleware.js", "src/lib/prisma.ts",
                    "packages/ui/src/InventedCard.tsx"]
        by_text = await self._references(repo_id, "See " + ", ".join(f"`{path}`" for path in invented)
                                         + " and `node_modules/stripe/lib/stripe.js`.")
        for path in invented:
            self.assertEqual(by_text[path]["reason"], "not_in_index", path)
            self.assertFalse(by_text[path]["valid"], path)
        # The declared package is kept as a hint only.
        self.assertEqual((by_text["src/lib/stripe.ts"]["package"], by_text["src/lib/stripe.ts"]["manifest_line"]),
                         ("stripe", _line_of(SHOP["package.json"], '"stripe"')))
        # A workspace package is this repository's own code, never an external one.
        self.assertNotIn("package", by_text["packages/ui/src/InventedCard.tsx"])
        installed = by_text["node_modules/stripe/lib/stripe.js"]
        self.assertEqual((installed["reason"], installed["package"]), ("external_dependency", "stripe"))

    async def test_a_name_imported_from_a_package_does_not_claim_a_path(self):
        # Finding 2: ``from django.db import models`` says nothing about
        # ``blog/models/post.py``; only a re-export binding with the exact
        # file stem (``exports.static = require('serve-static')``) is a hint.
        repo_id = await self.add_repo(DJANGO, graph=False)
        by_text = await self._references(repo_id, "See `blog/models/post.py`, `shop/views/jsonresponse.py` and `shop/models/order.py`.")
        for text, item in by_text.items():
            self.assertEqual(item["reason"], "not_in_index", text)
            self.assertNotIn("package", item, text)
        repo_id = await self.add_repo(EXPRESS, graph=False)
        by_text = await self._references(repo_id, "Static files: `lib/static.js` and `lib/Static.js`.")
        self.assertEqual((by_text["lib/static.js"]["package"], by_text["lib/static.js"]["imported_as"]), ("serve-static", "static"))
        self.assertNotIn("package", by_text["lib/Static.js"])

    async def test_the_reexport_lookup_is_bounded_by_the_paths_not_the_packages(self):
        index = {"manifests": ["package.json"], "python": {}, "npm": {
            f"pkg{number}": [{"name": f"pkg{number}", "version": "1", "manifest_path": "package.json",
                              "manifest_line": number, "section": "dependencies", "ecosystem": "npm"}]
            for number in range(120)
        }}
        needles: list[list[str]] = []

        async def rows(store, repo_id, wanted, **kwargs):
            needles.append(list(wanted))
            return [], False

        with patch("retrieval.code_search.evidence_candidate_rows", rows):
            await provenance.packages_for_paths(self.store, "repo", ["lib/static.js", "lib/helpers/thing.js"], index=index)
        self.assertLessEqual(sum(len(item) for item in needles), 4)

    async def test_root_manifests_are_read_before_hundreds_of_example_manifests(self):
        # Finding 4: the manifest scan ranks before it limits.
        files = {"package.json": '{\n  "dependencies": {\n    "router": "^2.2.0"\n  }\n}\n'}
        for number in range(450):
            files[f"examples/ex{number:03d}/package.json"] = '{\n  "dependencies": {"react": "18"}\n}\n'
        repo_id = await self.add_repo(files, graph=False)
        index = await provenance.dependency_index(self.store, repo_id)
        self.assertEqual(index["manifests"][0], "package.json")
        self.assertIn("router", index["npm"])

    async def test_a_requested_name_matches_an_import_only_at_a_path_boundary(self):
        # Finding 5: ``utils.js`` is not ``src/string-utils.js``.
        files = {
            "src/index.js": "import { slugify } from './string-utils.js'\nexport const go = () => slugify('x')\n",
            "src/string-utils.js": "export function slugify(s) {\n  return s\n}\n",
        }
        repo_id = await self.add_repo(files)
        plan = {"missing_files": ["utils.js"]}
        await retriever.import_following_evidence(self.store, repo_id, "In src/index.js what does utils.js do?",
                                                  ["src/index.js"], plan, covered=[], unresolved_paths=["utils.js"])
        self.assertEqual(plan.get("missing_files"), ["utils.js"])
        self.assertNotIn("utils.js", plan.get("requested_imports") or {})
        plan = {"missing_files": ["string-utils.js"]}
        await retriever.import_following_evidence(self.store, repo_id, "In src/index.js what does string-utils.js do?",
                                                  ["src/index.js"], plan, covered=[], unresolved_paths=["string-utils.js"])
        self.assertNotIn("missing_files", plan)

    async def test_a_concept_word_like_a_package_name_is_only_a_hint(self):
        # Finding 6: "requests handled" is not the ``requests`` package.
        repo_id = await self.add_repo(FASTAPI)
        chunks = await self.retrieve(repo_id, "Where are requests handled in app/main.py?")
        plan = chunks[0]["_evidence_plan"]
        self.assertNotIn("requests", {item["package"] for item in plan.get("external_packages") or []})
        notes = [chunk["content"] for chunk in chunks if chunk.get("_synthetic") == "package_provenance"]
        for note in notes:
            self.assertNotIn("this repository uses the external package", note)
            self.assertIn("may", note)
        messages = build_answer_messages("Where are requests handled in app/main.py?", "evidence", [], "general", plan, "")
        self.assertNotIn("Say that code comes from the package", messages[-1]["content"])

    async def test_aliases_and_undeclared_packages_are_unresolved_not_absent(self):
        # Finding 7 (and a failed manifest read): never "not in this repository"
        # for an import the graph and the manifests could not place.
        files = {
            "package.json": '{\n  "dependencies": {\n    "react": "^18.0.0"\n  }\n}\n',
            "src/app.ts": (
                "import Button from '@/components/Button'\n"
                "import { load } from '$lib/utils'\n"
                "import { x } from 'src/utils'\n"
                "import React from 'react'\n"
                "export const App = () => React.createElement(Button, { load, x })\n"
            ),
        }
        repo_id = await self.add_repo(files)
        for specifier in ("@/components/Button", "$lib/utils", "~/lib/x"):
            self.assertNotEqual(provenance.classify_specifier("src/app.ts", specifier)[0], "package", specifier)
        plan: dict = {}
        evidence = await retriever.import_following_evidence(self.store, repo_id, "What does src/app.ts import?",
                                                             ["src/app.ts"], plan, covered=[])
        import_map = next(chunk["content"] for chunk in evidence if chunk.get("_synthetic") == "import_map")
        for specifier in ("@/components/Button", "$lib/utils", "src/utils"):
            line = next(line for line in import_map.split("\n") if f"`{specifier}`" in line)
            self.assertNotIn("not in this repository", line)
            self.assertIn(" -> unresolved", line)
        self.assertIn("external package react ^18.0.0", import_map)

        async def broken(*args, **kwargs):
            raise RuntimeError("manifests unavailable")

        with patch.object(provenance, "dependency_index", broken):
            evidence = await retriever.import_following_evidence(self.store, repo_id, "What does src/app.ts import?",
                                                                 ["src/app.ts"], {}, covered=[])
        import_map = next(chunk["content"] for chunk in evidence if chunk.get("_synthetic") == "import_map")
        self.assertNotIn("not declared", import_map)
        self.assertIn("`react` (React) -> package `react`; the manifests could not be read", import_map)

    async def test_same_line_imports_resolve_by_their_own_specifier(self):
        # Finding 10: two imports on one line each get their own edge.
        statements = provenance.import_statements(
            "lib/app.js", [(1, "var debug = require('debug')('app'), View = require('./view')")])
        edges = [{"target_file": "lib/view.js", "line_number": 1, "import_name": "./view"}]
        self.assertEqual([retriever._statement_targets(item, edges, statements) for item in statements], [[], ["lib/view.js"]])
        statements = provenance.import_statements("pkg/a.py", [(1, "import pkg.zeta, pkg.alpha")])
        edges = [{"target_file": "pkg/alpha.py", "line_number": 1, "import_name": "pkg.alpha"},
                 {"target_file": "pkg/zeta.py", "line_number": 1, "import_name": "pkg.zeta"}]
        self.assertEqual([retriever._statement_targets(item, edges, statements) for item in statements],
                         [["pkg/zeta.py"], ["pkg/alpha.py"]])
        # An edge from an older graph without a matching name still counts.
        statements = provenance.import_statements("lib/app.js", [(1, "var view = require('./view')")])
        edges = [{"target_file": "lib/view.js", "line_number": 1, "import_name": "./view.js"}]
        self.assertEqual(retriever._statement_targets(statements[0], edges, statements), ["lib/view.js"])

    async def test_specifiers_that_resolve_differently_per_file_are_not_merged(self):
        files = {
            "a/index.js": "const helpers = require('./utils.js')\nmodule.exports = helpers\n",
            "a/utils.js": "module.exports = { a: 1 }\n",
            "b/index.js": "const helpers = require('./utils.js')\nmodule.exports = helpers\n",
            "b/utils.js": "module.exports = { b: 1 }\n",
        }
        repo_id = await self.add_repo(files)
        evidence = await retriever.import_following_evidence(
            self.store, repo_id, "What do a/index.js and b/index.js load?", ["a/index.js", "b/index.js"], {}, covered=[])
        import_map = next(chunk for chunk in evidence if chunk.get("_synthetic") == "import_map")
        self.assertNotIn("utils.js", import_map["_import_specifiers"])
        _, references = await validate_answer_references(self.store, repo_id, "Both load `./utils.js`.", evidence)
        self.assertFalse(references[0]["valid"])

    async def test_package_labels_read_the_live_manifest_during_a_refresh(self):
        repo_id = await self.add_repo(EXPRESS, graph=False)
        # A refresh has staged a new package.json with ``router`` elsewhere.
        staged = "{\n\n\n\n\n\n" + EXPRESS["package.json"].split("{\n", 1)[1]
        rows = [{**chunk, "id": f"stage-1:{uuid.uuid4()}", "repo_id": repo_id, "embedding": None}
                for chunk in chunk_file_content(staged, "package.json")]
        await self.store.insert_chunks(rows)
        provenance.invalidate(repo_id)
        by_text = await self._references(repo_id, "Routing: `lib/router/index.js`.", staging_prefix="stage-1:")
        self.assertEqual(by_text["lib/router/index.js"]["manifest_line"], _line_of(EXPRESS["package.json"], '"router"'))

    async def test_invented_names_called_through_a_package_are_still_flagged(self):
        repo_id = await self.add_repo(DJANGO, graph=False)
        answer = ("It calls `requests.fetch_all_pages()`, `requests.get_with_retry` and `Django.made_up_helper`, "
                  "and stores `models.Model` rows via `HttpRequest`.")
        flagged = {item["text"]: item for item in await find_unverified_identifiers(self.store, repo_id, answer, [])}
        self.assertEqual(set(flagged), {"requests.fetch_all_pages()", "requests.get_with_retry", "Django.made_up_helper"})
        # The UI can say the package's own source was not indexed.
        self.assertEqual(flagged["requests.fetch_all_pages()"]["package"], "requests")
        self.assertNotIn("package", flagged["Django.made_up_helper"])


class GraphWaitTests(ImportFollowingStoreCase):
    async def test_the_impact_check_does_not_wait_again_for_the_same_graph(self):
        # Finding 13: one graph wait per question, not one per consumer.
        repo_id = await self.add_repo(EXPRESS)

        async def outdated(store, repo):
            return 0

        async def slow_rebuild(store, repo, prefix=None):
            await asyncio.sleep(30)
            return {}

        question = "What breaks if I change createApplication in lib/express.js?"
        with patch.object(impact, "stored_graph_version", outdated), \
                patch.object(impact, "rebuild_dependency_graph_from_index", slow_rebuild), \
                patch.object(query_router, "IMPORT_GRAPH_WAIT_SECONDS", 0.4), \
                patch.object(query_router, "IMPACT_GRAPH_WAIT_SECONDS", 0.4):
            started = time.monotonic()
            graph = await ensure_import_graph(self.store, {"id": repo_id}, question, "general")
            plan = build_evidence_plan(question, "general")
            plan["requested_files"] = ["lib/express.js"]
            await query_router.change_impact_evidence(self.store, {"id": repo_id}, question, plan, graph=graph)
            elapsed = time.monotonic() - started
        rebuild = impact._REBUILDS.pop(repo_id, None)
        if rebuild is not None:
            rebuild.cancel()
        self.assertTrue(graph["rebuilding"])
        self.assertLess(elapsed, 0.75)


class ProvenanceParsingRegressionTests(unittest.TestCase):
    def test_setup_py_extras_keys_are_not_packages(self):
        # Finding 3.
        setup = ('from setuptools import setup\nsetup(\n    name="mylib",\n    install_requires=["click>=8"],\n'
                 '    extras_require={\n        "dev": ["pytest", "black"],\n        "docs": ["sphinx"],\n'
                 '        "server": ["uvicorn"],\n    },\n)')
        deps = provenance.parse_manifest("setup.py", setup)
        self.assertEqual([item["name"] for item in deps], ["click", "pytest", "black", "sphinx", "uvicorn"])

    def test_comments_in_a_parenthesised_python_import(self):
        # Finding 8.
        statements = provenance.import_statements(
            "a.py", list(enumerate("from .core import (\n    Foo,  # noqa: F401\n    Bar,\n    Baz,\n)".split("\n"), 1)))
        self.assertEqual(statements[0]["bindings"], [("Foo", "Foo"), ("Bar", "Bar"), ("Baz", "Baz")])
        statements = provenance.import_statements(
            "a.py", list(enumerate("from .core import (Foo,  # see (docs)\n    Bar)\nfrom .x import y".split("\n"), 1)))
        self.assertEqual([(item["specifier"], item["bindings"]) for item in statements],
                         [(".core", [("Foo", "Foo"), ("Bar", "Bar")]), (".x", [("y", "y")])])

    def test_a_local_export_list_does_not_swallow_the_next_import(self):
        # Finding 9.
        source = "export {\n  a,\n  b\n}\nimport c from './c'\nimport d from './d'"
        statements = provenance.import_statements("a.js", list(enumerate(source.split("\n"), 1)))
        self.assertEqual([(item["first_line"], item["specifier"], item["bindings"]) for item in statements],
                         [(5, "./c", [("c", "default")]), (6, "./d", [("d", "default")])])
        source = "export {\n  a,\n  b as c\n}\nfrom './m'"
        statements = provenance.import_statements("a.js", list(enumerate(source.split("\n"), 1)))
        self.assertEqual([(item["specifier"], item["bindings"], item["reexport"]) for item in statements],
                         [("./m", [("a", "a"), ("c", "b")], True)])

    def test_a_multi_line_destructured_require(self):
        # Finding 11.
        source = "const {\n  a,\n  b: c,\n} = require('./m')"
        statements = provenance.import_statements("a.js", list(enumerate(source.split("\n"), 1)))
        self.assertEqual([(item["first_line"], item["last_line"], item["bindings"]) for item in statements],
                         [(1, 4, [("a", "a"), ("c", "b")])])

    def test_requirements_folder_files_are_manifests(self):
        # Finding 12.
        self.assertTrue(provenance.is_manifest_path("requirements/prod.txt"))
        self.assertTrue(provenance.is_manifest_path("requirements/base.txt"))
        self.assertFalse(provenance.is_manifest_path("docs/requirements/notes.md"))
        self.assertEqual([item["name"] for item in provenance.parse_manifest("requirements/prod.txt", "-r base.txt\ngunicorn==22\n")],
                         ["gunicorn"])


class ProvenanceUnitTests(unittest.TestCase):
    def test_manifests_give_each_dependency_its_line(self):
        deps = provenance.parse_manifest("package.json", EXPRESS["package.json"])
        self.assertEqual([(item["name"], item["version"], item["section"]) for item in deps][:2],
                         [("body-parser", "^2.2.0", "dependencies"), ("finalhandler", "^2.1.0", "dependencies")])
        self.assertEqual(deps[-1]["name"], "mocha")
        self.assertEqual(deps[-1]["manifest_line"], _line_of(EXPRESS["package.json"], "mocha"))
        deps = provenance.parse_manifest("pyproject.toml", PYTHON["pyproject.toml"])
        self.assertEqual([(item["name"], item["manifest_line"], item["section"]) for item in deps],
                         [("click", 4, "dependencies"), ("Werkzeug", 5, "dependencies"),
                          ("python-dotenv", 9, "optional-dependencies.dotenv")])
        deps = provenance.parse_manifest("requirements-dev.txt", "# tools\n-r base.txt\npytest>=8\nrequests[socks]==2.32\n")
        self.assertEqual([(item["name"], item["version"], item["manifest_line"]) for item in deps],
                         [("pytest", ">=8", 3), ("requests", "==2.32", 4)])
        deps = provenance.parse_manifest("setup.cfg", "[options]\ninstall_requires =\n    attrs>=21\n    PyYAML\n\n[flake8]\nx = 1\n")
        self.assertEqual([(item["name"], item["manifest_line"]) for item in deps], [("attrs", 3), ("PyYAML", 4)])
        deps = provenance.parse_manifest("setup.py", "setup(\n    install_requires=[\n        'idna<4',\n        \"urllib3\",\n    ],\n)\n")
        self.assertEqual([(item["name"], item["manifest_line"]) for item in deps], [("idna", 3), ("urllib3", 4)])
        self.assertEqual(provenance.parse_manifest("package.json", "{ not json"), [])

    def test_python_import_names_of_distributions(self):
        self.assertEqual(provenance.python_import_names("PyYAML")[0], "yaml")
        self.assertIn("dotenv", provenance.python_import_names("python-dotenv"))
        self.assertEqual(provenance.python_import_names("charset_normalizer"), ("charset_normalizer",))

    def test_javascript_bindings(self):
        lines = [
            "var methods = require('./utils').methods;",
            "const {join, resolve: res} = require('node:path');",
            "exports.static = require('serve-static');",
            "module.exports = require('./lib/express');",
            "import ky, {HTTPError as Err} from 'ky';",
            "import * as utils from './utils.js';",
            "export * from './types.js';",
            "// var fake = require('commented-out');",
            "/*",
            "import x from 'inside-a-comment';",
            "*/",
            "const lazy = await import('./lazy.js');",
        ]
        statements = provenance.import_statements("a.ts", list(enumerate(lines, 1)))
        self.assertEqual([(item["specifier"], item["bindings"], item["reexport"]) for item in statements], [
            ("./utils", [("methods", "methods")], False),
            ("node:path", [("join", "join"), ("res", "resolve")], False),
            ("serve-static", [("static", "default")], True),
            ("./lib/express", [("default", "default")], True),
            ("ky", [("Err", "HTTPError"), ("ky", "default")], False),
            ("./utils.js", [("utils", "*")], False),
            ("./types.js", [("*", "*")], True),
            ("./lazy.js", [], False),
        ])
        self.assertEqual(provenance.classify_specifier("a.js", "node:events"), ("builtin", "node:events"))
        self.assertEqual(provenance.classify_specifier("a.js", "fs"), ("builtin", "fs"))
        self.assertEqual(provenance.classify_specifier("a.js", "@scope/pkg/sub"), ("package", "@scope/pkg"))
        self.assertEqual(provenance.classify_specifier("a.js", "./x"), ("relative", None))

    def test_python_bindings_skip_docstrings(self):
        lines = [
            '"""Usage:',
            "    from demo import Flask",
            '"""',
            "from .core import (",
            "    Command,",
            "    Group as G,",
            ")",
            "import os.path",
            "import numpy as np",
        ]
        statements = provenance.import_statements("pkg/__init__.py", list(enumerate(lines, 1)))
        self.assertEqual([(item["first_line"], item["last_line"], item["specifier"], item["bindings"]) for item in statements], [
            (4, 7, ".core", [("Command", "Command"), ("G", "Group")]),
            (8, 8, "os.path", [("os", "")]),
            (9, 9, "numpy", [("np", "*")]),
        ])
        self.assertEqual(provenance.classify_specifier("a.py", "os.path"), ("builtin", "os"))
        self.assertEqual(provenance.classify_specifier("a.py", "werkzeug.exceptions"), ("package", "werkzeug"))

    def test_paths_and_words_that_can_name_a_package(self):
        self.assertEqual(provenance.path_package_candidates("lib/router/index.js"), ["router"])
        self.assertEqual(provenance.path_package_candidates("src/server/express/middleware.js"), ["middleware", "express"])
        self.assertEqual(provenance.installed_package("node_modules/@scope/pkg/x.js"), "@scope/pkg")
        self.assertEqual(provenance.installed_package(".venv/lib/python3.12/site-packages/yaml/loader.py"), "yaml")
        self.assertIsNone(provenance.installed_package("lib/router/index.js"))
        self.assertEqual({provenance.word_stem(word) for word in ("routing", "router", "route")}, {"rout"})
        self.assertEqual(concept_words("Where does routing live in this version?"), ["routing"])
        self.assertEqual(concept_words("Where is session handling implemented?"), ["session", "handling"])
        self.assertEqual(concept_words("How does routing work?"), [])

    def test_outgoing_and_incoming_wording(self):
        for question in (
            "What does the root index.js file load?",
            "src/flask/__init__.py re-exports Flask; show me the class it re-exports.",
            "Where is requests.get defined? src/requests/__init__.py imports it from somewhere.",
            "In src/requests/api.py, what does request() call, and where is that defined?",
            "Where is HTTPException, which src/flask/app.py imports, defined?",
        ):
            self.assertTrue(is_outgoing_import_question(question), question)
        for question in (
            "Which modules import httpx/_client.py?",
            "What imports httpx/_client.py?",
            "What are the imports at the top of httpx/_client.py?",
            "Who calls Flask.make_response in src/flask/app.py?",
        ):
            self.assertFalse(is_outgoing_import_question(question), question)

    def test_the_prompt_names_external_packages_and_resolved_specifiers(self):
        plan = {
            "label": "General", "external_packages": [{"package": "router", "version": "^2.2.0",
                                                       "manifest_path": "package.json", "manifest_line": 57}],
            "requested_imports": {"core/Ky.js": "source/core/Ky.ts"},
        }
        messages = build_answer_messages("Where does routing live?", "evidence", [], "general", plan, "")
        self.assertIn("never name a file path for that package's code", messages[0]["content"])
        self.assertIn("`router` ^2.2.0 declared at `package.json:L57`", messages[-1]["content"])
        self.assertIn("`core/Ky.js` resolves to `source/core/Ky.ts`", messages[-1]["content"])

    def test_plan_keys_reach_the_client(self):
        self.assertIn("external_packages", query_router._PLAN_KEYS_FROM_RETRIEVAL)
        self.assertIn("requested_imports", query_router._PLAN_KEYS_FROM_RETRIEVAL)


if __name__ == "__main__":
    unittest.main()
