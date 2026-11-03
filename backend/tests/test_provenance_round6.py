"""Regressions from simulated customer round 6 of provenance-checked answers.

* A name the question writes as code that is a binding of the named file is
  followed whatever the verb ("pulls in `timeout` ... chase it down"), and
  the imported definition is not crowded out of the context budget by the
  named file's long sections.
* An answer that names an import as a path (``source/utils/timeout.js`` for
  ``../utils/timeout.js``) is checked as the file the import graph resolves
  (timeout.ts), never as a missing or different file; an unresolvable one
  stays flagged.
* "The exception classes" a parenthesised multi-line import brings in are
  shown at their declarations (classes named ``*Error`` or deriving from an
  exception included), bounded, with the left-out names counted.
* An imported definition is shown whole when it is not long; a longer one is
  marked partial in its evidence header, its reason and the prompt.
* A missing path with no package hint gets its nearest folder's real files
  (and, with no folder, a reply naming the path as not in the index).
* The import map names every module the file imports (adjacent statements of
  one module share a line); a cited range across a gap says which lines were
  not in the evidence; compound references are checked part by part;
  dynamic ``require(mod)`` is listed.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from agent.agent import build_answer_messages
from api.answer_trust import stated_absent
from api.query_router import (
    build_context_with_coverage,
    build_missing_files_response,
    extract_answer_references,
    validate_answer_references,
)
from retrieval import provenance, retriever
from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods


def _filler(prefix: str, count: int) -> str:
    """Long ordinary code: functions that use ``timeout`` as a plain word."""
    return "".join(
        f"export function {prefix}{index}(options: {{timeout: number}}) {{\n"
        f"\tconst value = options.timeout + {index};\n"
        f"\tconst text = 'a fairly long line of ordinary code so the section is large {index}';\n"
        f"\treturn value + text.length;\n}}\n\n"
        for index in range(count)
    )


_TIMEOUT_BODY = (
    "import {TimeoutError} from '../errors/TimeoutError.js';\n\n"
    "export type TimeoutOptions = {\n\ttimeout: number;\n};\n\n"
    "// `Promise.race()` workaround\n"
    "export default async function timeout(\n"
    "\trequest: Request,\n"
    "\tabortController: AbortController | undefined,\n"
    "\toptions: TimeoutOptions,\n"
    "): Promise<Response> {\n"
    "\tlet timeoutId: ReturnType<typeof setTimeout> | undefined;\n"
    "\ttry {\n"
    "\t\treturn await new Promise((resolve, reject) => {\n"
    "\t\t\ttimeoutId = setTimeout(() => {\n"
    "\t\t\t\tabortController?.abort();\n"
    "\t\t\t\treject(new TimeoutError(request));\n"
    "\t\t\t}, options.timeout);\n"
    "\t\t\tfetch(request).then(resolve).catch(reject);\n"
    "\t\t});\n"
    "\t} finally {\n"
    "\t\tclearTimeout(timeoutId);\n"
    "\t}\n"
    "}\n"
)

KY_LIKE = {
    "package.json": '{\n  "name": "ky",\n  "type": "module"\n}\n',
    "source/core/Ky.ts": (
        "import {TimeoutError} from '../errors/TimeoutError.js';\n"
        "import timeout from '../utils/timeout.js';\n"
        "import delay from '../utils/delay.js';\n\n"
        + _filler("step", 520)
        + "export class Ky {\n\tasync fetch(request: Request, controller: AbortController) {\n"
        "\t\treturn timeout(request, controller, {timeout: 10});\n\t}\n}\n"
    ),
    "source/utils/timeout.ts": _TIMEOUT_BODY,
    "source/utils/delay.ts": "export default async function delay(ms: number) {\n\treturn ms;\n}\n",
    "source/errors/TimeoutError.ts": "export class TimeoutError extends Error {\n\tname = 'TimeoutError';\n}\n",
    "test/timeout.ts": "import timeout from '../source/utils/timeout.js';\n\ntimeout;\n",
}

_EXCEPTIONS = [
    ("HTTPError", "Exception"), ("RequestError", "HTTPError"), ("TransportError", "RequestError"),
    ("TimeoutException", "TransportError"), ("ConnectTimeout", "TimeoutException"), ("ReadTimeout", "TimeoutException"),
    ("WriteTimeout", "TimeoutException"), ("PoolTimeout", "TimeoutException"), ("NetworkError", "TransportError"),
    ("ReadError", "NetworkError"), ("WriteError", "NetworkError"), ("ConnectError", "NetworkError"),
    ("ProxyError", "TransportError"), ("UnsupportedProtocol", "TransportError"), ("ProtocolError", "TransportError"),
    ("LocalProtocolError", "ProtocolError"), ("RemoteProtocolError", "ProtocolError"),
]
_IMPORTED = ["ConnectError", "ConnectTimeout", "LocalProtocolError", "NetworkError", "PoolTimeout", "ProtocolError",
             "ProxyError", "ReadError", "ReadTimeout", "RemoteProtocolError", "TimeoutException", "UnsupportedProtocol",
             "WriteError", "WriteTimeout"]


def _exceptions_module(spacing: int = 0) -> str:
    padding = "".join(f"# note {index}\n" for index in range(spacing))
    return '"""Exceptions."""\n\n' + "".join(
        f"class {name}({base}):\n    \"\"\"{name}.\"\"\"\n\n    def __init__(self, message):\n"
        f"        super().__init__(message)\n\n\n{padding}"
        for name, base in _EXCEPTIONS
    )


HTTPX_LIKE = {
    "pyproject.toml": '[project]\nname = "httpx"\ndependencies = [\n    "httpcore==1.*",\n]\n',
    "httpx/__init__.py": "",
    "httpx/_transports/__init__.py": "",
    "httpx/_exceptions.py": _exceptions_module(),
    "httpx/_transports/default.py": (
        "from __future__ import annotations\n\n"
        "import contextlib\n\n"
        "from .._exceptions import (\n" + "".join(f"    {name},\n" for name in _IMPORTED) + ")\n\n"
        "import httpcore\n\n\n"
        "@contextlib.contextmanager\n"
        "def map_httpcore_exceptions():\n"
        "    try:\n        yield\n    except Exception as exc:\n"
        + "".join(f"        if isinstance(exc, httpcore.{name}):\n            raise {name}(str(exc))\n"
                  for name in _IMPORTED)
        + "        raise\n\n\n"
        "class HTTPTransport:\n    def handle_request(self, request):\n"
        "        with map_httpcore_exceptions():\n            return request\n"
    ),
    "httpx/_transports/mock.py": "class MockTransport:\n    pass\n",
}


def _long_function(name: str, lines: int) -> str:
    return f"def {name}(message=None):\n    \"\"\"Print a message.\"\"\"\n" + "".join(
        f"    value_{index} = message or {index}\n" for index in range(lines - 3)) + "    return message\n"


CLICK_LIKE = {
    "pyproject.toml": '[project]\nname = "click"\n',
    "src/click/__init__.py": "from .utils import echo\nfrom .core import Command\n",
    "src/click/utils.py": "import os\n\n\n" + _long_function("echo", 95),
    "src/click/core.py": "\n\nclass Command:\n" + "".join(f"    def method_{index}(self):\n        return {index}\n\n"
                                                         for index in range(70)),
    "src/click/termui.py": "from .utils import echo\n\n\ndef pause():\n    echo('press a key')\n",
}


class BindingWrittenAsCodeTests(ImportFollowingStoreCase):
    async def test_an_unusual_wording_still_reaches_the_whole_default_export(self):
        repo_id = await self.add_repo(KY_LIKE)
        question = ("source/core/Ky.ts pulls in `timeout` as a default import - chase it down: which file actually "
                    "implements it, and what does it do to the AbortController?")
        chunks = await self.retrieve(repo_id, question)
        _, shown = build_context_with_coverage(chunks)
        abort = _line_of(KY_LIKE["source/utils/timeout.ts"], "abortController?.abort()")
        clear = _line_of(KY_LIKE["source/utils/timeout.ts"], "clearTimeout(timeoutId)")
        # The definition is among what the model sees (not cut by the budget),
        # from the declaration line through its body.
        windows = _covering(shown, "source/utils/timeout.ts", abort)
        self.assertTrue(windows)
        self.assertEqual(windows[0]["_retrieval_methods"], ["imported_definition"])
        self.assertTrue(_covering(shown, "source/utils/timeout.ts", clear))
        # The named file's own sections are still shown first.
        self.assertEqual(shown[0]["file_path"], "source/core/Ky.ts")

    async def test_a_binding_outside_the_fetched_sections_is_followed(self):
        repo_id = await self.add_repo(KY_LIKE)
        question = "In source/core/Ky.ts, chase `timeout` down: which file implements it?"
        self.assertFalse(retriever.is_outgoing_import_question(question))
        rows = await self.store.fetch_all(
            "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks "
            "WHERE repo_id = ? AND file_path = 'source/core/Ky.ts' AND start_line > 1 ORDER BY start_line DESC LIMIT 2",
            [repo_id],
        )
        plan = retriever.build_evidence_plan(question, "general")
        evidence = await retriever._named_file_evidence(
            self.store, repo_id, question, list(rows), ["source/core/Ky.ts"], plan,
            retriever.question_focus(question, ["source/core/Ky.ts"]), section_limit=8, staging_prefix=None,
        )
        line = _line_of(KY_LIKE["source/utils/timeout.ts"], "export default async function timeout")
        self.assertTrue(_covering(evidence, "source/utils/timeout.ts", line))

    async def test_a_plain_word_that_is_not_written_as_code_does_not_follow(self):
        repo_id = await self.add_repo(KY_LIKE)
        chunks = await self.retrieve(repo_id, "How does source/core/Ky.ts handle errors?")
        self.assertFalse(_methods(chunks) & {"imported_definition", "import_map"})


class ImportPathReferenceTests(ImportFollowingStoreCase):
    async def test_an_answer_naming_the_specifier_path_is_checked_as_the_resolved_file(self):
        repo_id = await self.add_repo(KY_LIKE)
        question = "Where is the timeout function that source/core/Ky.ts imports defined?"
        chunks = await self.retrieve(repo_id, question)
        _, shown = build_context_with_coverage(chunks)
        abort = _line_of(KY_LIKE["source/utils/timeout.ts"], "abortController?.abort()")
        answer = (f"`source/core/Ky.ts` imports it from `source/utils/timeout.js`, which aborts at "
                  f"`source/utils/timeout.js:L{abort}`; the import is written `./utils/timeout.js` relative to source/.")
        checked, references = await validate_answer_references(self.store, repo_id, answer, shown)
        by_text = {item["text"]: item for item in references}
        # Labelled, not rewritten (review 3): the reference keeps what the
        # answer wrote and opens the file the import resolves to.
        self.assertEqual(checked, answer)
        self.assertEqual(by_text["source/utils/timeout.js"]["file_path"], "source/utils/timeout.ts")
        self.assertEqual(by_text["source/utils/timeout.js"]["import_path"], "source/utils/timeout.js")
        self.assertTrue(by_text["source/utils/timeout.js"]["valid"])
        self.assertTrue(by_text[f"source/utils/timeout.js:L{abort}"]["valid"])
        self.assertEqual(by_text["./utils/timeout.js"]["file_path"], "source/utils/timeout.ts")
        self.assertTrue(by_text["./utils/timeout.js"]["valid"])
        self.assertFalse([item for item in references if item.get("repaired")])
        self.assertFalse([item for item in references if item["reason"] == "not_in_index"])

    async def test_the_graph_resolves_it_without_an_import_map_and_a_wrong_path_stays_flagged(self):
        repo_id = await self.add_repo(KY_LIKE)
        answer = "It lives in `source/utils/timeout.js`; `source/utils/retry.js` and `source/core/timeout.js` do not exist."
        # The import is on a line the evidence shows (Ky.ts's imports).
        source = KY_LIKE["source/core/Ky.ts"]
        imports = [{"file_path": "source/core/Ky.ts", "start_line": 1,
                    "end_line": _line_of(source, "import timeout from"), "content": source}]
        _, references = await validate_answer_references(self.store, repo_id, answer, imports)
        by_path = {item["text"]: item for item in references}
        self.assertEqual(by_path["source/utils/timeout.js"]["file_path"], "source/utils/timeout.ts")
        self.assertEqual(by_path["source/utils/retry.js"]["reason"], "not_in_index")
        # No import is written ``source/core/timeout.js``: never mapped to timeout.ts.
        self.assertEqual(by_path["source/core/timeout.js"]["reason"], "not_in_index")
        self.assertIsNone(by_path["source/core/timeout.js"]["file_path"])


class ExceptionGroupTests(ImportFollowingStoreCase):
    QUESTION = ("Which exception classes does httpx/_transports/default.py map httpcore errors to, and where are "
                "they defined?")

    async def test_every_imported_exception_class_is_shown_at_its_declaration(self):
        repo_id = await self.add_repo(HTTPX_LIKE)
        chunks = await self.retrieve(repo_id, self.QUESTION)
        _, shown = build_context_with_coverage(chunks)
        for name in _IMPORTED:
            line = _line_of(HTTPX_LIKE["httpx/_exceptions.py"], f"class {name}(")
            windows = _covering(shown, "httpx/_exceptions.py", line)
            self.assertTrue(windows, name)
            self.assertEqual(windows[0]["_retrieval_methods"], ["imported_definition"])
        # Base classes the file does not import are not shown as its imports.
        base = _line_of(HTTPX_LIKE["httpx/_exceptions.py"], "class HTTPError(")
        self.assertFalse(_covering(shown, "httpx/_exceptions.py", base))

    async def test_spread_out_definitions_are_bounded_and_the_rest_counted(self):
        repo_id = await self.add_repo({**HTTPX_LIKE, "httpx/_exceptions.py": _exceptions_module(spacing=12)})
        chunks = await self.retrieve(repo_id, self.QUESTION)
        windows = [chunk for chunk in chunks if "imported_definition" in (chunk.get("_retrieval_methods") or [])]
        self.assertEqual(len(windows), retriever.MULTI_NAME_DEFINITION_SECTIONS)
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        omitted = len(_IMPORTED) - retriever.MULTI_NAME_DEFINITION_SECTIONS
        self.assertIn(f"{omitted} of the names asked about have no definition window here", import_map["content"])
        self.assertEqual(import_map["content"].count("(no definition window: over the bound)"), omitted)

    def test_a_qualifier_that_is_a_kind_brings_its_name_words(self):
        group = retriever.question_name_group(self.QUESTION, {"ConnectError", "TimeoutException"})
        self.assertEqual(group["heads"], ["exception", "error"])
        self.assertTrue(retriever.group_match_score("ConnectError", group))
        # A function the file declares is not a class of the group.
        self.assertIsNotNone(retriever._file_group(self.QUESTION, {"ConnectError", "TimeoutException"},
                                                   {"map_httpcore_exceptions", "HTTPTransport"}))


class DeclarationWindowTests(ImportFollowingStoreCase):
    async def test_a_95_line_function_is_shown_whole(self):
        repo_id = await self.add_repo(CLICK_LIKE)
        chunks = await self.retrieve(repo_id, "Where does src/click/termui.py get its echo function from?")
        last = _line_of(CLICK_LIKE["src/click/utils.py"], "    return message")
        windows = _covering(chunks, "src/click/utils.py", last)
        self.assertTrue(windows)
        self.assertNotIn("_declaration_span", windows[0])
        self.assertNotIn("partial", windows[0]["_retrieval_reasons"][0])

    async def test_a_long_class_window_is_marked_partial_everywhere(self):
        repo_id = await self.add_repo(CLICK_LIKE)
        question = "Where is the Command class that src/click/__init__.py exports defined?"
        chunks = await self.retrieve(repo_id, question)
        declared = _line_of(CLICK_LIKE["src/click/core.py"], "class Command:")
        window = _covering(chunks, "src/click/core.py", declared)[0]
        end = len(CLICK_LIKE["src/click/core.py"].rstrip("\n").split("\n"))
        self.assertEqual(window["_declaration_span"], [declared, end])
        self.assertIn(f"partial: lines {declared}-{window['end_line']} of the declaration's {declared}-{end}",
                      window["_retrieval_reasons"][0])
        context, _ = build_context_with_coverage(chunks)
        self.assertIn(f"(L{declared}-L{window['end_line']}) [partial: the declaration spans L{declared}-L{end}",
                      context)
        plan = chunks[0]["_evidence_plan"]
        self.assertTrue(plan["partial_declarations"])
        messages = build_answer_messages(question, context, evidence_plan=plan)
        self.assertIn("Never call such a window the full definition", messages[-1]["content"])


class BudgetReservationTests(unittest.TestCase):
    def test_reserved_evidence_survives_long_sections_before_it(self):
        big = [{"file_path": "a.py", "start_line": 1 + index * 400, "end_line": 400 + index * 400, "language": "python",
                "content": "\n".join(f"x_{index}_{line} = {line}  # filler" for line in range(400))}
               for index in range(3)]
        small = {"file_path": "b.py", "start_line": 10, "end_line": 12, "language": "python",
                 "content": "def b():\n    return 1\n", "_reserve_budget": True}
        _, shown = build_context_with_coverage([*big, small], max_characters=20_000)
        self.assertIn("b.py", [item["file_path"] for item in shown])
        self.assertTrue(any(item.get("_truncated") for item in shown))
        # Without the mark the small section is cut, as before.
        unmarked = {key: value for key, value in small.items() if key != "_reserve_budget"}
        _, shown = build_context_with_coverage([*big, unmarked], max_characters=20_000)
        self.assertNotIn("b.py", [item["file_path"] for item in shown])


class MissingPathTests(ImportFollowingStoreCase):
    async def test_a_missing_file_gets_its_folders_real_files(self):
        repo_id = await self.add_repo(HTTPX_LIKE)
        question = "What does httpx/_transports/http3.py do, and which QUIC package does it depend on?"
        chunks = await self.retrieve(repo_id, question)
        self.assertEqual([chunk.get("_synthetic") for chunk in chunks], ["directory_listing"])
        self.assertIn("httpx/_transports/default.py", chunks[0]["content"])
        self.assertIn("httpx/_transports/mock.py", chunks[0]["content"])
        plan = chunks[0]["_evidence_plan"]
        self.assertEqual(plan["missing_files"], ["httpx/_transports/http3.py"])
        context, _ = build_context_with_coverage(chunks)
        messages = build_answer_messages(question, context, evidence_plan=plan)
        self.assertIn("Say first that the file is not in the indexed code", messages[-1]["content"])

    async def test_a_path_with_no_indexed_folder_is_named_as_missing(self):
        repo_id = await self.add_repo(HTTPX_LIKE)
        self.assertEqual(await self.retrieve(repo_id, "Explain quic/engine/http3.py"), [])
        answer = build_missing_files_response(["quic/engine/http3.py"])
        _, references = await validate_answer_references(self.store, repo_id, answer, [])
        self.assertEqual([(item["text"], item["reason"]) for item in references], [("quic/engine/http3.py", "not_in_index")])
        self.assertTrue(stated_absent(answer, "quic/engine/http3.py"))


class ImportMapTests(ImportFollowingStoreCase):
    async def test_every_module_is_named_although_the_map_is_bounded(self):
        modules = [f"mod_{index:02d}" for index in range(40)]
        files = {
            "pkg/__init__.py": "",
            "pkg/core.py": "".join(f"from .{module} import name_{module}\n" for module in modules)
                           + "\n\nclass AsyncThing:\n    pass\n",
            **{f"pkg/{module}.py": f"def name_{module}():\n    return 1\n" for module in modules},
        }
        repo_id = await self.add_repo(files)
        chunks = await self.retrieve(repo_id, "In pkg/core.py, where is the AsyncCommand class it imports defined?")
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        summary = next(line for line in import_map["content"].split("\n") if line.startswith("Every module pkg/core.py"))
        self.assertIn("40 files of this repository", summary)
        for module in modules:
            self.assertIn(f"pkg/{module}.py", summary)
        self.assertIn("more import statements, from:", import_map["content"])

    async def test_adjacent_statements_of_a_module_share_a_line(self):
        files = {
            "pkg/__init__.py": "",
            "pkg/core.py": "from .exceptions import Abort\nfrom .exceptions import Exit\nfrom .utils import echo\n",
            "pkg/exceptions.py": "class Abort(Exception):\n    pass\n\n\nclass Exit(Exception):\n    pass\n",
            "pkg/utils.py": "def echo():\n    pass\n",
        }
        repo_id = await self.add_repo(files)
        chunks = await self.retrieve(repo_id, "What does pkg/core.py import?")
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertTrue(any(line.startswith("L1-L2 `.exceptions` (Abort, Exit)")
                            for line in import_map["content"].split("\n")), import_map["content"])

    async def test_a_dynamic_require_is_listed(self):
        files = {
            "package.json": '{\n  "name": "app",\n  "dependencies": {\n    "debug": "^4.4.0"\n  }\n}\n',
            "lib/view.js": (
                "'use strict';\n\nvar debug = require('debug')('view');\nvar path = require('node:path');\n\n"
                "function View(name, options) {\n  // require(mod) in a comment is not one\n"
                "  var mod = this.ext.slice(1);\n  var fn = require(mod).__express;\n  this.engine = fn;\n}\n\n"
                "module.exports = View;\n"
            ),
        }
        repo_id = await self.add_repo(files)
        chunks = await self.retrieve(repo_id, "What does lib/view.js require from Node itself and from npm packages?")
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        line = _line_of(files["lib/view.js"], "require(mod).__express")
        self.assertIn(f"L{line} `require(mod)` -> dynamic import (target not resolvable statically)", import_map["content"])
        self.assertEqual(import_map["content"].count("dynamic import (target"), 1)

    def test_dynamic_imports_in_python_and_comments(self):
        numbered = list(enumerate([
            "import importlib", "# importlib.import_module(name) in a comment", '"""', "importlib.import_module(x)", '"""',
            "module = importlib.import_module(name)", "os = __import__('os')",
        ], 1))
        self.assertEqual(provenance.dynamic_imports("app/plugins.py", numbered),
                         [{"line": 6, "text": "importlib.import_module(name)"}])


class ReferenceCheckTests(unittest.IsolatedAsyncioTestCase):
    EVIDENCE = [
        {"file_path": "src/click/core.py", "start_line": 1099, "end_line": 1248, "content": "x"},
        {"file_path": "src/click/core.py", "start_line": 1319, "end_line": 1687, "content": "x"},
        {"file_path": "src/click/termui.py", "start_line": 1010, "end_line": 1022, "content": "x"},
    ]

    async def test_a_range_across_a_gap_names_the_lines_not_shown(self):
        _, references = await validate_answer_references(
            None, None, "The evidence covers `src/click/core.py` lines 1099–1687.", self.EVIDENCE)
        self.assertEqual(references[0]["reason"], "range_outside_evidence")
        self.assertEqual(references[0]["file_path"], "src/click/core.py")
        self.assertEqual(references[0]["unshown_lines"], [[1249, 1318]])
        # A range wholly outside the evidence has no partial note.
        _, references = await validate_answer_references(None, None, "`src/click/core.py:L10-L20`", self.EVIDENCE)
        self.assertNotIn("unshown_lines", references[0])

    async def test_each_part_of_a_compound_reference_is_checked(self):
        answer = "and `pause` (`src/click/termui.py:L1017,L1023`); also src/click/termui.py:L1012, L1020-L1022."
        parsed = extract_answer_references(answer)
        self.assertEqual([(item["start"], item["end"]) for item in parsed], [(1017, 1017), (1023, 1023), (1012, 1012),
                                                                               (1020, 1022)])
        _, references = await validate_answer_references(None, None, answer, self.EVIDENCE)
        self.assertEqual([item["valid"] for item in references], [True, False, True, True])
        self.assertEqual(references[1]["text"], "src/click/termui.py:L1023")
        self.assertEqual(references[1]["compound"], "src/click/termui.py:L1017,L1023")
        self.assertEqual(references[1]["reason"], "range_outside_evidence")

    def test_a_number_after_a_plain_reference_is_not_a_range(self):
        parsed = extract_answer_references("See src/a/b.py:10, 12 files changed.")
        self.assertEqual([(item["start"], item["end"]) for item in parsed], [(10, 10)])


if __name__ == "__main__":
    unittest.main()
