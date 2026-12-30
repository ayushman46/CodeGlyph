"""Regressions from simulated customer round 5 of provenance-checked answers.

* Re-exports (``export {X} from``, ``export type {...} from``) are followed
  like imports: "where are the error classes it exports defined?" gets each
  class at its real declaration line, and the import map never leaves a
  file it did not follow looking citable at line 1.
* A module import (``from . import types``) reaches the module's names the
  file uses (``types.ParamType``), bounded, class-shaped first for a
  question about classes.
* Every name of an import statement the question names is resolved, and
  the import map states how many names there are.
* The External package source is the package the question is about
  (``accepts`` for "Accept headers"), not packages of the file's other
  imports; a manifest line the import map resolved counts as evidence.
* "What does X import *for* authentication" narrows the file's imports.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import re
import unittest

from agent.agent import build_answer_messages
from api.query_router import build_context_with_coverage, rank_citations_by_answer, validate_answer_references
from retrieval import retriever
from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods

KY_INDEX_LIKE = {
    "package.json": '{\n  "name": "ky",\n  "type": "module"\n}\n',
    "source/index.ts": (
        "/*! MIT License */\n\n"
        "import {Ky} from './core/Ky.js';\n"
        "import {requestMethods} from './core/constants.js';\n"
        "import type {KyInstance} from './types/ky.js';\n\n"
        "const ky = Ky.create(requestMethods) as KyInstance;\n\n"
        "export default ky;\n\n"
        "export type {KyInstance} from './types/ky.js';\n"
        "export type {\n"
        "\tBeforeErrorHook,\n"
        "\tBeforeErrorState,\n"
        "} from './types/hooks.js';\n"
        "export {KyError} from './errors/KyError.js';\n"
        "export {HTTPError} from './errors/HTTPError.js';\n"
        "export {TimeoutError} from './errors/TimeoutError.js';\n"
        "export {isHTTPError} from './utils/type-guards.js';\n"
    ),
    "source/core/Ky.ts": "export class Ky {\n\tstatic create(methods) {\n\t\treturn methods;\n\t}\n}\n",
    "source/core/constants.ts": "export const requestMethods = ['get', 'post'] as const;\n",
    "source/types/ky.ts": "export type KyInstance = {\n\tget: () => void;\n};\n",
    "source/types/hooks.ts": (
        "export type BeforeErrorState = {\n\terror: Error;\n};\n\n"
        "export type BeforeErrorHook = (state: BeforeErrorState) => void;\n"
    ),
    # Line 1 is never the declaration: a comment or an import comes first.
    "source/errors/KyError.ts": (
        "/**\n Base class of every error ky throws.\n*/\n\n// Kept small on purpose.\n\n\n"
        "export class KyError extends Error {\n\tname = 'KyError';\n}\n"
    ),
    "source/errors/HTTPError.ts": (
        "import {KyError} from './KyError.js';\n"
        "import type {KyRequest} from '../types/request.js';\n\n"
        "// An HTTP response with a status outside 2xx.\n\n"
        "export class HTTPError<T = unknown> extends KyError {\n\tresponse?: T;\n}\n"
    ),
    "source/errors/TimeoutError.ts": (
        "import {KyError} from './KyError.js';\n\n\n\n\n\n"
        "export class TimeoutError extends KyError {\n\tname = 'TimeoutError';\n}\n"
    ),
    "source/utils/type-guards.ts": (
        "import {HTTPError} from '../errors/HTTPError.js';\n\n"
        "export const isHTTPError = (error: unknown): error is HTTPError => error instanceof HTTPError;\n"
    ),
}

_FILLER = "".join(f"# note {index}\n" for index in range(30))
CLICK_LIKE = {
    "pyproject.toml": '[project]\nname = "clk"\ndependencies = []\n',
    "src/clk/core.py": (
        "from __future__ import annotations\n\n"
        "import typing as t\n\n"
        "from . import types\n"
        "from .utils import echo\n\n\n"
        "class Parameter:\n"
        "    def __init__(self, type: types.ParamType | None = None, default=None) -> None:\n"
        "        self.type: types.ParamType = types.convert_type(type, default)\n\n"
        "    def is_bool_flag(self) -> bool:\n"
        "        return isinstance(self.type, types.BoolParamType)\n\n"
        "    def counting(self):\n"
        "        return types.IntRange(min=0)\n\n\n"
        "def run():\n"
        "    echo('done')\n"
    ),
    "src/clk/utils.py": "def echo(message):\n    print(message)\n",
    "src/clk/types.py": (
        '"""Parameter types."""\n\n'
        + _FILLER +
        "\nclass ParamType:\n"
        "    name: str\n\n"
        "    def convert(self, value):\n"
        "        return value\n\n\n"
        "class IntRange(ParamType):\n"
        "    def __init__(self, min=None):\n"
        "        self.min = min\n\n\n"
        "class BoolParamType(ParamType):\n"
        "    name = 'boolean'\n\n\n"
        "class FloatParamType(ParamType):\n"
        "    name = 'float'\n\n\n"
        "def convert_type(ty, default=None):\n"
        "    return ty or ParamType()\n"
    ),
}

_EXCEPTION_NAMES = ["ChunkedEncodingError", "ConnectionError", "ContentDecodingError", "HTTPError",
                    "InvalidJSONError", "InvalidURL", "MissingSchema", "StreamConsumedError"]
REQUESTS_LIKE = {
    "pyproject.toml": '[project]\nname = "req"\ndependencies = [\n    "urllib3>=1.26,<3",\n]\n',
    "src/req/models.py": (
        '"""Models."""\n\n'
        "from urllib3.fields import RequestField\n\n"
        "from .exceptions import (\n"
        + "".join(f"    {name},\n" for name in _EXCEPTION_NAMES) +
        ")\n"
        "from .exceptions import JSONDecodeError as RequestsJSONDecodeError\n"
        "from .exceptions import SSLError as RequestsSSLError\n"
        "from .utils import guess_filename\n\n\n"
        "class Response:\n"
        "    def raise_for_status(self):\n"
        "        raise HTTPError('bad')\n"
    ),
    "src/req/utils.py": "def guess_filename(obj):\n    return None\n",
    "src/req/exceptions.py": (
        '"""Exceptions."""\n\n\n'
        "class RequestException(IOError):\n"
        "    pass\n\n\n"
        + "".join(f"class {name}(RequestException):\n    \"\"\"{name}.\"\"\"\n\n\n" for name in _EXCEPTION_NAMES)
        + "class JSONDecodeError(InvalidJSONError):\n    pass\n\n\n"
        "class SSLError(ConnectionError):\n    pass\n"
    ),
}

EXPRESS_LIKE = {
    "package.json": (
        "{\n"
        '  "name": "express",\n'
        '  "dependencies": {\n'
        '    "accepts": "^2.0.0",\n'
        '    "fresh": "^2.0.0",\n'
        '    "parseurl": "^1.3.3",\n'
        '    "type-is": "^2.1.0"\n'
        "  }\n"
        "}\n"
    ),
    "lib/request.js": (
        "'use strict';\n\n"
        "var accepts = require('accepts');\n"
        "var typeis = require('type-is');\n"
        "var fresh = require('fresh');\n"
        "var parse = require('parseurl');\n\n"
        "var req = module.exports = {};\n\n"
        "req.accepts = function(){\n"
        "  var accept = accepts(this);\n"
        "  return accept.types.apply(accept, arguments);\n"
        "};\n\n"
        "req.is = function is(types) {\n"
        "  return typeis(this, types);\n"
        "};\n\n"
        "req.path = function path() {\n"
        "  return parse(this).pathname;\n"
        "};\n"
    ),
}

HTTPX_LIKE = {
    "pyproject.toml": '[project]\nname = "hx"\ndependencies = [\n    "h2>=3,<5",\n]\n',
    "hx/_client.py": (
        "from __future__ import annotations\n\n"
        "from ._auth import Auth, BasicAuth, FunctionAuth\n"
        "from ._config import DEFAULT_LIMITS\n\n\n"
        "class Client:\n"
        "    def __init__(self, auth=None, limits=DEFAULT_LIMITS):\n"
        "        self.auth = BasicAuth(*auth) if isinstance(auth, tuple) else auth\n"
        "        self.limits = limits\n\n"
        "    def _http2(self):\n"
        "        import h2  # noqa\n"
        "        return h2\n"
    ),
    "hx/_auth.py": (
        "class Auth:\n    pass\n\n\n"
        "class BasicAuth(Auth):\n"
        "    def __init__(self, username, password):\n"
        "        self.username = username\n\n\n"
        "class FunctionAuth(Auth):\n    pass\n"
    ),
    "hx/_config.py": "class Limits:\n    pass\n\n\nDEFAULT_LIMITS = Limits()\n",
}


def _declaration(files: dict[str, str], path: str, needle: str) -> int:
    return _line_of(files[path], needle)


class ReexportTests(ImportFollowingStoreCase):
    async def test_reexported_error_classes_are_shown_at_their_declarations(self):
        repo_id = await self.add_repo(KY_INDEX_LIKE)
        chunks = await self.retrieve(
            repo_id, "What does source/index.ts export, and where are the error classes it exports defined?",
        )
        for path, needle in (("source/errors/KyError.ts", "export class KyError"),
                             ("source/errors/HTTPError.ts", "export class HTTPError"),
                             ("source/errors/TimeoutError.ts", "export class TimeoutError")):
            line = _declaration(KY_INDEX_LIKE, path, needle)
            windows = _covering(chunks, path, line)
            self.assertTrue(windows, path)
            self.assertEqual(windows[0]["_retrieval_methods"], ["imported_definition"])
            self.assertEqual(windows[0]["start_line"], line, path)
            self.assertIn(f"loaded by source/index.ts:{_line_of(KY_INDEX_LIKE['source/index.ts'], path.rsplit('/', 1)[-1][:-3] + '.js')}",
                          windows[0]["_retrieval_reasons"][0])
        # Hooks about errors and the type guard are not error classes.
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path") in {"source/types/hooks.ts",
                                                                                  "source/utils/type-guards.ts"}])
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertIn("re-exports 7 names from 6 `export ... from` statements: 3 type-only names (`export type ... from`) "
                      "and 4 values (`KyError`, `HTTPError`, `TimeoutError`, `isHTTPError`)", import_map["content"])
        # A file the map did not follow is marked so, never left to look citable at line 1.
        self.assertIn("source/core/Ky.ts in this repository (not followed)", import_map["content"])
        self.assertIn("never with line 1", import_map["content"])

    async def test_a_guessed_line_one_citation_says_where_the_class_really_is(self):
        repo_id = await self.add_repo(KY_INDEX_LIKE)
        chunks = await self.retrieve(repo_id, "What does source/index.ts load?")
        _, shown = build_context_with_coverage(chunks)
        shown = [chunk for chunk in shown if not chunk.get("file_path", "").startswith("source/errors/")]
        answer = ("- `source/errors/KyError.ts:1` — `KyError`, the base class\n"
                  "- `source/errors/TimeoutError.ts:L1` — TimeoutError\n")
        _, references = await validate_answer_references(self.store, repo_id, answer, shown)
        by_path = {item["file_path"]: item for item in references}
        self.assertEqual(by_path["source/errors/KyError.ts"]["reason"], "range_outside_evidence")
        self.assertEqual(by_path["source/errors/KyError.ts"]["declared_at"],
                         {"name": "KyError", "line": _declaration(KY_INDEX_LIKE, "source/errors/KyError.ts", "export class")})
        self.assertEqual(by_path["source/errors/TimeoutError.ts"]["declared_at"]["name"], "TimeoutError")
        # A citation of the real declaration line gets no such note.
        line = _declaration(KY_INDEX_LIKE, "source/errors/HTTPError.ts", "export class")
        _, references = await validate_answer_references(
            self.store, repo_id, f"`source/errors/HTTPError.ts:L{line}` — `HTTPError`", shown)
        self.assertNotIn("declared_at", references[0])

    def test_a_group_of_names_in_the_question(self):
        question_name_group, group_match_score = retriever.question_name_group, retriever.group_match_score
        group = question_name_group("Where are the error classes it exports defined?")
        self.assertEqual(group["words"], ["error"])
        self.assertGreater(group_match_score("KyError", group), group_match_score("BeforeErrorHook", group))
        self.assertEqual(group_match_score("Ky", group), 0)
        types = question_name_group("Where are the parameter type classes that core.py imports defined?")
        self.assertEqual(types["words"], ["parameter", "type"])
        self.assertTrue(group_match_score("ParamType", types))
        self.assertTrue(group_match_score("types", types))
        self.assertIsNone(question_name_group("Where are those helpers defined?"))
        self.assertTrue(group_match_score("HTTPError", question_name_group("Which exceptions does it import?")))


class ModuleImportTests(ImportFollowingStoreCase):
    async def test_a_module_import_reaches_the_classes_the_file_uses(self):
        repo_id = await self.add_repo(CLICK_LIKE)
        chunks = await self.retrieve(repo_id, "Where are the parameter type classes that src/clk/core.py imports defined?")
        for needle in ("class ParamType", "class BoolParamType", "class IntRange"):
            line = _declaration(CLICK_LIKE, "src/clk/types.py", needle)
            windows = _covering(chunks, "src/clk/types.py", line)
            self.assertTrue(windows, needle)
            self.assertEqual(windows[0]["_retrieval_methods"], ["imported_definition"])
            self.assertIn("loaded by src/clk/core.py:5 (`.`)", windows[0]["_retrieval_reasons"][0])
            self.assertIn(f"uses it as `types.{needle.split()[1]}`", windows[0]["_retrieval_reasons"][0])
        # Classes asked about: the convert_type function and the unused FloatParamType are not.
        self.assertFalse(_covering(chunks, "src/clk/types.py", _declaration(CLICK_LIKE, "src/clk/types.py", "def convert_type")))
        self.assertFalse(_covering(chunks, "src/clk/types.py", _declaration(CLICK_LIKE, "src/clk/types.py", "class FloatParamType")))
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path") == "src/clk/utils.py"])

    async def test_an_aliased_module_import_is_followed_the_same_way(self):
        files = {**CLICK_LIKE, "src/clk/core.py": CLICK_LIKE["src/clk/core.py"].replace(
            "from . import types\n", "import clk.types as types\n")}
        repo_id = await self.add_repo(files)
        chunks = await self.retrieve(repo_id, "Where are the parameter type classes that src/clk/core.py imports defined?")
        line = _declaration(CLICK_LIKE, "src/clk/types.py", "class BoolParamType")
        windows = _covering(chunks, "src/clk/types.py", line)
        self.assertTrue(windows)
        self.assertIn("loaded by src/clk/core.py:5 (`clk.types`)", windows[0]["_retrieval_reasons"][0])


class MultiNameImportTests(ImportFollowingStoreCase):
    async def test_every_name_of_the_named_module_is_resolved_and_counted(self):
        repo_id = await self.add_repo(REQUESTS_LIKE)
        chunks = await self.retrieve(repo_id, "What does src/req/models.py import from .exceptions and where are they defined?")
        for name in [*_EXCEPTION_NAMES, "JSONDecodeError", "SSLError"]:
            line = _declaration(REQUESTS_LIKE, "src/req/exceptions.py", f"class {name}(")
            self.assertTrue(_covering(chunks, "src/req/exceptions.py", line), name)
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertIn("imports exactly 10 names from `.exceptions` (3 statements", import_map["content"])
        # Every name of the multi-line statement is listed, not the first six
        # (adjacent statements of the module share one line: "L5-L15 `.exceptions`").
        statement_line = next(line for line in import_map["content"].split("\n")
                              if re.match(r"L5\b[^`]*`\.exceptions`", line))
        self.assertIn("StreamConsumedError", statement_line)
        # The other module is not followed.
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path") == "src/req/utils.py"])


class PackageChoiceTests(ImportFollowingStoreCase):
    async def test_the_package_the_question_is_about_is_the_external_package_source(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        question = "What does lib/request.js use to parse Accept headers, and where is that code?"
        chunks = await self.retrieve(repo_id, question)
        manifest = EXPRESS_LIKE["package.json"]
        accepts_line = _line_of(manifest, '"accepts"')
        windows = _covering(chunks, "package.json", accepts_line)
        self.assertTrue(windows)
        self.assertEqual(windows[0]["_retrieval_methods"], ["external_package"])
        self.assertIn("accepts ^2.0.0", windows[0]["_retrieval_reasons"][0])
        # "is" and "parse" are words of the sentence, not the req.is / parse bindings.
        self.assertNotIn("type-is", " ".join(reason for chunk in chunks if not chunk.get("_synthetic")
                                             for reason in chunk.get("_retrieval_reasons") or []))
        self.assertNotIn("parseurl", " ".join(reason for chunk in chunks if not chunk.get("_synthetic")
                                              for reason in chunk.get("_retrieval_reasons") or []))

    async def test_a_manifest_line_the_import_map_resolved_is_evidence(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        chunks = await self.retrieve(repo_id, "What does lib/request.js use to check freshness?")
        _, shown = build_context_with_coverage(chunks)
        manifest = EXPRESS_LIKE["package.json"]
        fresh_line, type_is_line = _line_of(manifest, '"fresh"'), _line_of(manifest, '"type-is"')
        self.assertFalse(_covering(shown, "package.json", type_is_line))
        answer = (f"`lib/request.js` imports `fresh`, declared at `package.json:L{fresh_line}`; `type-is` is at "
                  f"`package.json:L{type_is_line}`.")
        _, references = await validate_answer_references(self.store, repo_id, answer, shown)
        by_line = {item["start_line"]: item for item in references if item["file_path"] == "package.json"}
        self.assertTrue(by_line[fresh_line]["valid"], by_line[fresh_line])
        # The import map names every package import, so type-is's line is backed as well.
        self.assertTrue(by_line[type_is_line]["valid"], by_line[type_is_line])
        # A manifest line no package of the map is on is not.
        _, references = await validate_answer_references(self.store, repo_id, "See `package.json:L2`.", shown)
        self.assertEqual(references[0]["reason"], "range_outside_evidence")

    async def test_imports_for_a_purpose_leave_the_others_in_the_import_map(self):
        repo_id = await self.add_repo(HTTPX_LIKE)
        chunks = await self.retrieve(
            repo_id, "What does hx/_client.py import for authentication, and where is BasicAuth defined?",
        )
        self.assertTrue(_covering(chunks, "hx/_auth.py", _declaration(HTTPX_LIKE, "hx/_auth.py", "class BasicAuth")))
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path") in {"hx/_config.py", "pyproject.toml"}])
        self.assertIn("import_map", _methods(chunks))

    def test_words_of_the_sentence_are_not_names(self):
        _question_tokens = retriever._question_tokens
        tokens = _question_tokens("What does lib/request.js use to parse Accept headers, and where is that code?")
        self.assertEqual(tokens & {"use", "parse", "is", "to"}, set())
        self.assertIn("Accept", tokens)
        # Written as code, the same word is a name.
        self.assertIn("parse", _question_tokens("Where does lib/request.js get the parse() it uses to parse URLs?"))
        self.assertIn("get", _question_tokens("Where is requests.get defined?"))
        self.assertIn("request", _question_tokens("In src/requests/api.py, what does request() call?"))


class CitedSourceTests(unittest.TestCase):
    def test_a_file_named_without_lines_does_not_mark_every_section_cited(self):
        citations = [{"file_path": "hx/_client.py", "start_line": start, "end_line": end}
                     for start, end in ((1, 93), (408, 557), (594, 743))] + [
            {"file_path": "hx/_auth.py", "start_line": 22, "end_line": 61},
            {"file_path": "hx/_auth.py", "start_line": 126, "end_line": 142}]
        references = [
            {"file_path": "hx/_client.py", "start_line": None, "end_line": None, "valid": True},
            {"file_path": "hx/_client.py", "start_line": 13, "end_line": 13, "valid": True},
            {"file_path": "hx/_client.py", "start_line": 445, "end_line": 455, "valid": True},
            {"file_path": "hx/_auth.py", "start_line": None, "end_line": None, "valid": True},
        ]
        ranked = rank_citations_by_answer("", [dict(item) for item in citations], references)
        cited = {(item["file_path"], item["start_line"]) for item in ranked if item["cited_in_answer"]}
        # The ranges the answer cites; the bare `_auth.py` mention cites its first section only.
        self.assertEqual(cited, {("hx/_client.py", 1), ("hx/_client.py", 408), ("hx/_auth.py", 22)})


class AnswerRuleTests(ImportFollowingStoreCase):
    def test_the_prompt_hides_generated_evidence_and_forbids_guessed_lines_and_locations(self):
        # Review 2: these rules apply when the evidence has an import map (or
        # other generated evidence), not to every question.
        plan = {"generated_evidence": ["import_map"]}
        system = build_answer_messages("Q", "evidence", evidence_plan=plan)[0]["content"]
        self.assertIn('Never mention it by name ("the generated import map", "the change impact summary"', system)
        self.assertIn("never with line 1 or a guessed line", system)
        self.assertIn('When the evidence has "Count:" lines', system)
        plain = build_answer_messages("Q", "evidence")[0]["content"]
        self.assertNotIn("Generated evidence", plain)
        self.assertNotIn("Code of an external dependency", plain)
        # "Never guess where a missing name is defined" belongs to the note
        # that lists the missing names.
        user = build_answer_messages("Q", "evidence", evidence_plan={"absent_terms": ["Foo"]})[-1]["content"]
        self.assertIn('never suggest a file or module where it "may be" or "is probably" defined', user)

    async def test_a_name_in_no_file_is_reported_absent_for_a_named_file_question(self):
        repo_id = await self.add_repo(HTTPX_LIKE)
        chunks = await self.retrieve(repo_id, "In hx/_client.py, where is the JsonSessionManager it imports defined?")
        plan = chunks[0]["_evidence_plan"]
        self.assertIn("JsonSessionManager", plan.get("absent_terms") or [])
        user = build_answer_messages("Q", "evidence", evidence_plan=plan)[-1]["content"]
        self.assertIn("do not occur anywhere in the indexed repository: JsonSessionManager", user)
        self.assertIn("do not guess a file where it might be defined", user)
        # A name the index has elsewhere is "not retrieved", never absent.
        user = build_answer_messages("Q", "evidence", evidence_plan={"unretrieved_identifiers": ["Limits"]})[-1]["content"]
        self.assertIn("the evidence does not include (the index has them elsewhere): `Limits`", user)


if __name__ == "__main__":
    unittest.main()
