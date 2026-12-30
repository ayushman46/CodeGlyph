"""Regressions from simulated customer round 7 of provenance-checked answers.

* A Python relative import of any depth (``from ..helpers import x`` in a
  nested package) written in the question is followed to its definition,
  as the import graph already resolves it.
* A name a module only re-binds through an import (``from http import
  cookiejar as cookielib`` in compat.py, or ``try: import simplejson as
  json / except ImportError: import json``) is shown at its binding lines
  with what they resolve to (standard library, package), never left
  unfollowed for the answer to guess.
* A star import shows the target's ``__all__`` with its lines, and the
  import count names exactly those names (never "every public name").
* A bare common file name (``__init__.py`` of ten) means the one the
  question's folder names, or the package's main source file; the others
  are named, not read.
* Keyword-less class methods (``async #retry()``) are declarations: the
  chunker records them, outlines see them, and a question word naming
  several functions of one file ("where is retry implemented") reaches
  that code even when tests repeat the word in every section.
* Change impact evidence shows where the direct importers call the changed
  name (``merge_setting`` at sessions.py:96-97), not only their import
  statements, and labels an import as an import (never a re-export).

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from agent.agent import build_answer_messages, exact_search_notes
from api.answer_trust import find_unverified_identifiers
from api import query_router
from api.query_router import build_citations, build_context_with_coverage
from ingest.chunker import extract_symbols
from retrieval import retriever
from retrieval.code_search import file_outline, line_declaration
from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods


FLASK_LIKE = {
    "pyproject.toml": '[project]\nname = "demo"\ndependencies = [\n    "werkzeug>=3.1.0",\n]\n',
    "src/demo/__init__.py": "from .blueprints import Blueprint\nfrom .json import jsonify\n",
    "src/demo/blueprints.py": "from .sansio.blueprints import Base\n\n\nclass Blueprint(Base):\n    \"\"\"A blueprint.\"\"\"\n\n"
                              "    def register(self, app):\n        return app\n",
    "src/demo/json/__init__.py": "import json as _json\n\n\ndef jsonify(*args):\n    return _json.dumps(args)\n",
    "src/demo/helpers.py": "import os\n\n\ndef get_root_path(import_name):\n    \"\"\"Find the root path.\"\"\"\n"
                           "    return os.getcwd()\n",
    "src/demo/templating.py": "def _default_template_ctx_processor():\n    return {}\n",
    "src/demo/sansio/__init__.py": "",
    "src/demo/sansio/blueprints.py": "class Base:\n    pass\n",
    "src/demo/sansio/scaffold.py": (
        "from __future__ import annotations\n\n"
        "from werkzeug.utils import cached_property\n\n"
        "from .. import typing as ft\n"
        "from ..helpers import get_root_path\n"
        "from ..templating import _default_template_ctx_processor\n\n\n"
        "class Scaffold:\n"
        "    def __init__(self, import_name):\n"
        "        self.root_path = get_root_path(import_name)\n"
        "        self.processors = [_default_template_ctx_processor]\n\n"
        "    @cached_property\n    def name(self):\n        return 'x'\n"
    ),
    "src/demo/typing.py": "ResponseValue = str\n",
    "examples/celery/task_app/__init__.py": "from demo import Blueprint\n\nbp = Blueprint()\n",
    "examples/tutorial/flaskr/__init__.py": "from demo import jsonify\n",
    "tests/apps/blueprintapp/__init__.py": "from demo import Blueprint\n",
}

REQUESTS_LIKE = {
    "pyproject.toml": '[project]\nname = "requests"\ndependencies = [\n    "simplejson>=3",\n]\n',
    "src/requests/__init__.py": "",
    "src/requests/compat.py": (
        '"""Compatibility names."""\n\n'
        "import sys\n\n"
        "has_simplejson = False\n"
        "try:\n"
        "    import simplejson as json\n\n"
        "    has_simplejson = True\n"
        "except ImportError:\n"
        "    import json\n\n"
        "from http import cookiejar as cookielib\n"
        "from urllib.parse import urljoin\n\n"
        "builtin_str = str\n"
    ),
    "src/requests/adapters.py": "class HTTPAdapter:\n    def send(self, request):\n        return request\n",
    "src/requests/sessions.py": (
        "import os\n\n"
        "from .adapters import HTTPAdapter\n"
        "from .compat import cookielib, json, urljoin\n\n\n"
        "class Session:\n"
        "    def __init__(self):\n"
        "        self.cookies = cookielib.CookieJar()\n"
        "        self.adapter = HTTPAdapter()\n"
        "        self.encoder = json\n"
    ),
}

_API_NAMES = ["delete", "get", "head", "request", "stream"]
HTTPX_LIKE = {
    "pyproject.toml": '[project]\nname = "httpx"\n',
    "httpx/__init__.py": "from ._api import *\nfrom ._models import Response\n",
    "httpx/_models.py": "class Response:\n    pass\n",
    "httpx/_api.py": (
        "from __future__ import annotations\n\n"
        "import typing\n\n"
        "__all__ = [\n" + "".join(f'    "{name}",\n' for name in _API_NAMES) + "]\n\n\n"
        + "".join(f"def {name}(url):\n    \"\"\"{name.upper()} a URL.\"\"\"\n    return url\n\n\n" for name in _API_NAMES)
        + "def helper_not_exported(url):\n    return url\n"
    ),
}


def _retry_test_file(index: int) -> str:
    return "".join(
        f"test('retry {index} {case}: retries with retry delay and retry limit', async t => {{\n"
        f"\tconst retry = {{limit: {case}, delay: () => {case}}};\n"
        f"\tt.is(await retry.delay(), {case}); // retry attempts and retry backoff\n}});\n\n"
        for case in range(4)
    )


def _filler_methods(prefix: str, count: int) -> str:
    return "".join(
        f"\tasync #{prefix}{index}(input: Request): Promise<Response> {{\n"
        f"\t\tconst value = await fetch(input);\n"
        f"\t\tconst text = 'ordinary request handling that keeps its retry options and logic intact {index}';\n"
        f"\t\treturn value;\n\t}}\n\n"
        for index in range(count)
    )


KY_LIKE = {
    "package.json": '{\n  "name": "ky",\n  "type": "module"\n}\n',
    "source/core/Ky.ts": (
        "import delay from '../utils/delay.js';\n\n"
        "export class Ky {\n"
        "\t#retryCount = 0;\n\n"
        + _filler_methods("prepare", 90)
        + "\tasync #retry(): Promise<Response | void> {\n"
        "\t\ttry {\n\t\t\treturn await this.#fetch();\n\t\t} catch (error) {\n"
        "\t\t\treturn this.#retryFromError(error);\n\t\t}\n\t}\n\n"
        "\tasync #retryFromError(error: unknown): Promise<Response | void> {\n"
        "\t\tconst wait = this.#calculateRetryDelay(error);\n"
        "\t\tawait delay(wait, {});\n"
        "\t\treturn this.#retry();\n\t}\n\n"
        "\t#calculateRetryDelay(error: unknown): number {\n"
        "\t\tthis.#retryCount++;\n"
        "\t\treturn 0.3 * (2 ** (this.#retryCount - 1)) * 1000;\n\t}\n\n"
        + _filler_methods("finish", 30)
        + "\tasync #fetch(): Promise<Response> {\n\t\treturn fetch('x');\n\t}\n"
        "}\n"
    ),
    "source/utils/delay.ts": "export default async function delay(ms: number, options: object): Promise<void> {\n"
                             "\treturn new Promise(resolve => setTimeout(resolve, ms));\n}\n",
    "source/types/retry.ts": "export type RetryOptions = {\n\t/** How many retry attempts. */\n\tlimit?: number;\n"
                             "\t/** The retry delay between attempts. */\n\tdelay?: (attempt: number) => number;\n};\n",
    **{f"test/retry-{index}.ts": _retry_test_file(index) for index in range(48)},
}


class ParentRelativeImportTests(ImportFollowingStoreCase):
    QUESTION = ("What does src/demo/sansio/scaffold.py pull in from ..helpers and ..templating, and is "
                "cached_property demo code or a dependency?")

    def test_a_parent_relative_specifier_in_the_question_is_a_named_module(self):
        for specifier in ("..helpers", "..templating"):
            self.assertTrue(retriever.specifier_named_in_question(self.QUESTION, specifier, language="python"))
        self.assertTrue(retriever.specifier_named_in_question("what comes from ...utils?", "...utils",
                                                              language="python"))
        # Not a different module that merely shares the name.
        self.assertFalse(retriever.specifier_named_in_question(self.QUESTION, ".helpers2", language="python"))

    async def test_parent_relative_imports_are_followed_to_their_definitions(self):
        repo_id = await self.add_repo(FLASK_LIKE)
        chunks = await self.retrieve(repo_id, self.QUESTION)
        _, shown = build_context_with_coverage(chunks)
        root = _line_of(FLASK_LIKE["src/demo/helpers.py"], "def get_root_path")
        processor = _line_of(FLASK_LIKE["src/demo/templating.py"], "def _default_template_ctx_processor")
        for path, line in (("src/demo/helpers.py", root), ("src/demo/templating.py", processor)):
            windows = _covering(shown, path, line)
            self.assertTrue(windows, path)
            self.assertEqual(windows[0]["_retrieval_methods"], ["imported_definition"])
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertIn(f"`get_root_path` at src/demo/helpers.py:{root}", import_map["content"])


class ImportAliasTests(ImportFollowingStoreCase):
    QUESTION = "sessions.py imports `cookielib` from `.compat` -- what is that really, and where is `HTTPAdapter` defined?"

    async def test_an_alias_bound_by_an_import_is_shown_at_its_binding_with_its_origin(self):
        repo_id = await self.add_repo(REQUESTS_LIKE)
        chunks = await self.retrieve(repo_id, self.QUESTION)
        _, shown = build_context_with_coverage(chunks)
        compat = REQUESTS_LIKE["src/requests/compat.py"]
        binding = _line_of(compat, "from http import cookiejar as cookielib")
        windows = _covering(shown, "src/requests/compat.py", binding)
        self.assertTrue(windows)
        reason = windows[0]["_retrieval_reasons"][0]
        self.assertIn("an import alias of `http.cookiejar`: Python standard library", reason)
        self.assertIn("not a declaration", reason)
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertIn(f"at src/requests/compat.py:{binding}", import_map["content"])
        self.assertNotIn("src/requests/compat.py in this repository (not followed)", import_map["content"])
        adapter = _line_of(REQUESTS_LIKE["src/requests/adapters.py"], "class HTTPAdapter")
        self.assertTrue(_covering(shown, "src/requests/adapters.py", adapter))

    async def test_alternative_imports_in_a_try_block_are_both_shown(self):
        repo_id = await self.add_repo(REQUESTS_LIKE)
        chunks = await self.retrieve(repo_id, "What is the `json` that src/requests/sessions.py imports from `.compat`?")
        compat = REQUESTS_LIKE["src/requests/compat.py"]
        first = _line_of(compat, "import simplejson as json")
        second = _line_of(compat, "    import json")
        windows = [chunk for chunk in _covering(chunks, "src/requests/compat.py", first)
                   if chunk["end_line"] >= second]
        self.assertTrue(windows)
        reason = windows[0]["_retrieval_reasons"][0]
        self.assertIn("2 alternative imports", reason)
        self.assertIn("external package simplejson", reason)
        self.assertIn("`json` (Python standard library)", reason)


class StarImportTests(ImportFollowingStoreCase):
    QUESTION = ("httpx/__init__.py does `from ._api import *` - which names does that pull in and where is httpx.get "
                "actually implemented?")

    async def test_the_target_all_is_shown_and_counted_exactly(self):
        repo_id = await self.add_repo(HTTPX_LIKE)
        chunks = await self.retrieve(repo_id, self.QUESTION)
        _, shown = build_context_with_coverage(chunks)
        api = HTTPX_LIKE["httpx/_api.py"]
        first = _line_of(api, "__all__ = [")
        last = first + len(_API_NAMES) + 1
        windows = _covering(shown, "httpx/_api.py", first)
        self.assertTrue(windows)
        self.assertGreaterEqual(windows[0]["end_line"], last)
        self.assertIn("`__all__` of httpx/_api.py", windows[0]["_retrieval_reasons"][0])
        self.assertTrue(_covering(shown, "httpx/_api.py", _line_of(api, "def get(")))
        import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
        self.assertIn(f"exactly the {len(_API_NAMES)} names of `__all__` at httpx/_api.py:{first}-{last}",
                      import_map["content"])
        self.assertNotIn("every public name", import_map["content"])
        self.assertNotIn("helper_not_exported", import_map["content"])

    def test_a_module_without_all_says_so(self):
        info = retriever._star_exports("pkg/a.py", {1: "def run():", 2: "    return 1"})
        note = retriever.star_import_note(".a", [{"first_line": 3, "star_exports": info}])
        self.assertIn("pkg/a.py has no `__all__`", note)


class BareCommonNameTests(ImportFollowingStoreCase):
    async def test_the_folder_the_question_names_picks_one_file_and_the_others_are_named(self):
        repo_id = await self.add_repo(FLASK_LIKE)
        question = "demo's __init__.py re-exports Blueprint and jsonify. where are they actually defined?"
        chunks = await self.retrieve(repo_id, question)
        named = {chunk["file_path"] for chunk in chunks if "requested_file" in (chunk.get("_retrieval_methods") or [])}
        self.assertEqual(named, {"src/demo/__init__.py"})
        blueprint = _line_of(FLASK_LIKE["src/demo/blueprints.py"], "class Blueprint")
        self.assertTrue(_covering(chunks, "src/demo/blueprints.py", blueprint))
        plan = chunks[0]["_evidence_plan"]
        self.assertEqual(plan["ambiguous_files"][0]["chosen"], "src/demo/__init__.py")
        # The empty sansio/__init__.py has no indexed lines.
        self.assertEqual(plan["ambiguous_files"][0]["count"], 5)
        self.assertIn("examples/celery/task_app/__init__.py", plan["ambiguous_files"][0]["others"])
        context, _ = build_context_with_coverage(chunks)
        messages = build_answer_messages(question, context, evidence_plan=plan)
        self.assertIn("`__init__.py` in the question matches 5 indexed files", messages[-1]["content"])

    def test_without_a_folder_word_the_package_main_source_is_chosen(self):
        candidates = ["examples/celery/task_app/__init__.py", "src/demo/__init__.py", "src/demo/json/__init__.py",
                      "tests/apps/blueprintapp/__init__.py"]
        self.assertEqual(retriever.choose_bare_name_file("__init__.py re-exports Blueprint", "__init__.py", candidates,
                                                         {"demo"}), "src/demo/__init__.py")
        # "the json __init__.py": the nearest folder the question names.
        self.assertEqual(retriever.choose_bare_name_file("what does the json __init__.py define?", "__init__.py",
                                                         candidates, {"demo"}), "src/demo/json/__init__.py")
        # Two namesakes and nothing to choose by: both stay (earlier behaviour).
        self.assertIsNone(retriever.choose_bare_name_file("explain utils.py", "utils.py",
                                                          ["src/a/utils.py", "src/b/utils.py"], {"demo"}))


class ClassMethodDeclarationTests(ImportFollowingStoreCase):
    def test_keyword_less_class_methods_are_symbols_and_declarations(self):
        source = KY_LIKE["source/core/Ky.ts"]
        symbols = extract_symbols("export class Ky {\n" + source[source.index("\tasync #retry()"):], "ts")
        for name in ("retry", "retryFromError", "calculateRetryDelay", "Ky"):
            self.assertIn(name, symbols)
        self.assertEqual(line_declaration("\tasync #retry(): Promise<Response | void> {"), ("retry", "method"))
        self.assertEqual(line_declaration("\tstatic create(input: Input, options?: Options): KyInstance {"),
                         ("create", "method"))
        for statement in ("\t\tif (error) {", "\t\tfoo(() => {", "\t\tfor (const a of b) {", "\t\tswitch (x) {",
                          "\t\treturn this.#retryFromError(error);", "\t} catch (error) {"):
            self.assertIsNone(line_declaration(statement), statement)
        self.assertIn("calculateRetryDelay", [entry["name"] for entry in file_outline(source, "source/core/Ky.ts")])
        # Python and other languages keep their own rules.
        self.assertNotIn("foo", extract_symbols("class A:\n    foo(x) {\n", "py"))

    async def test_a_word_naming_several_methods_of_one_file_reaches_that_code(self):
        repo_id = await self.add_repo(KY_LIKE)
        chunks = await self.retrieve(repo_id, "where is retry implemented and how is the delay between attempts computed?")
        _, shown = build_context_with_coverage(chunks)
        source = KY_LIKE["source/core/Ky.ts"]
        retry = _line_of(source, "async #retry()")
        windows = _covering(shown, "source/core/Ky.ts", retry)
        self.assertTrue(windows)
        self.assertIn("declares_question_term", windows[0]["_retrieval_methods"])
        self.assertFalse(_methods(chunks) & {"imported_definition", "import_map"})

    async def test_the_section_declaring_the_methods_leads_a_named_file(self):
        repo_id = await self.add_repo(KY_LIKE)
        chunks = await self.retrieve(repo_id, "Explain the retry logic in source/core/Ky.ts")
        _, shown = build_context_with_coverage(chunks)
        retry = _line_of(KY_LIKE["source/core/Ky.ts"], "async #retryFromError(")
        self.assertTrue(_covering(shown[:3], "source/core/Ky.ts", retry))


IMPACT_LIKE = {
    "pyproject.toml": '[project]\nname = "requests"\n',
    "src/requests/__init__.py": "",
    "src/requests/utils.py": (
        "def to_key_val_list(value):\n"
        "    \"\"\"Take a dict or a list of tuples.\"\"\"\n"
        "    if isinstance(value, dict):\n        value = value.items()\n"
        "    return list(value)\n"
    ),
    "src/requests/sessions.py": (
        "from .utils import (\n    get_netrc_auth,\n    to_key_val_list,\n)\n\n\n"
        "def merge_setting(request_setting, session_setting):\n"
        "    # to_key_val_list accepts dicts here\n"
        "    merged = dict(to_key_val_list(session_setting))\n"
        "    merged.update(to_key_val_list(request_setting))\n"
        "    return merged\n"
    ),
    "src/requests/models.py": (
        "from .utils import to_key_val_list\n\n\n"
        "def encode_params(data):\n    return to_key_val_list(data or {})\n"
    ),
    "tests/test_utils.py": (
        "import pytest\n\nfrom requests.utils import to_key_val_list\n\n\n"
        "class TestToKeyValList:\n"
        "    @pytest.mark.parametrize(\n        \"value, expected\",\n        (\n"
        "            ([(\"key\", \"val\")], [(\"key\", \"val\")]),\n"
        "            ({\"key\": \"val\"}, [(\"key\", \"val\")]),\n"
        "        ),\n    )\n"
        "    def test_valid(self, value, expected):\n        assert to_key_val_list(value) == expected\n"
    ),
}


class ChangeImpactCallerTests(ImportFollowingStoreCase):
    async def test_callers_in_direct_importers_are_shown_and_imports_are_labelled_as_imports(self):
        repo_id = await self.add_repo(IMPACT_LIKE)
        question = "Go or no-go: I want to make to_key_val_list reject dicts and only accept lists of tuples. What would break?"
        plan = retriever.build_evidence_plan(question)
        evidence = await query_router.change_impact_evidence(self.store, {"id": repo_id}, question, plan)
        summary, *windows = evidence
        sessions = IMPACT_LIKE["src/requests/sessions.py"]
        first = _line_of(sessions, "merged = dict(to_key_val_list")
        callers = [item for item in windows if item["file_path"] == "src/requests/sessions.py"
                   and item["start_line"] <= first <= item["end_line"]]
        self.assertTrue(callers)
        self.assertIn(f"Caller: `merge_setting` uses `to_key_val_list` at L{first}, L{first + 1}",
                      callers[0]["_retrieval_reasons"][0])
        imports = [item for item in windows if item["file_path"] == "src/requests/sessions.py" and item["start_line"] == 1]
        self.assertIn("an import, not a call or re-export", imports[0]["_retrieval_reasons"][0])
        # The comment mentioning the name is not a use.
        self.assertIn(f"src/requests/sessions.py:{first}, src/requests/sessions.py:{first + 1}", summary["content"])
        self.assertNotIn(f"src/requests/sessions.py:{first - 1},", summary["content"])
        self.assertIn("src/requests/models.py:5", summary["content"])
        self.assertEqual(plan["change_impact"]["caller_lines"], 3)
        self.assertIn("never call it a re-export", " ".join(exact_search_notes(plan)))

    async def test_a_parametrised_test_window_includes_its_cases(self):
        repo_id = await self.add_repo(IMPACT_LIKE)
        question = "Go or no-go: I want to make to_key_val_list reject dicts and only accept lists of tuples. What would break?"
        evidence = await query_router.change_impact_evidence(self.store, {"id": repo_id}, question,
                                                             retriever.build_evidence_plan(question))
        tests = IMPACT_LIKE["tests/test_utils.py"]
        case = _line_of(tests, '({"key": "val"}')
        windows = [item for item in evidence[1:] if item["file_path"] == "tests/test_utils.py"
                   and "Test function" in item["_retrieval_reasons"][0]]
        self.assertTrue(windows)
        self.assertEqual(windows[0]["start_line"], _line_of(tests, "@pytest.mark.parametrize"))
        self.assertLessEqual(windows[0]["start_line"], case)
        self.assertGreaterEqual(windows[0]["end_line"], _line_of(tests, "assert to_key_val_list(value)"))


class SupportPathTargetTests(ImportFollowingStoreCase):
    async def test_example_files_matching_a_component_word_do_not_replace_library_code(self):
        repo_id = await self.add_repo({
            "package.json": '{\n  "name": "web"\n}\n',
            "lib/application.js": (
                "exports.init = function init() {\n  this.enable('x-powered-by');\n};\n\n"
                "exports.handle = function handle(req, res) {\n"
                "  if (this.enabled('x-powered-by')) res.setHeader('X-Powered-By', 'Web');\n};\n"
            ),
            "examples/ejs/views/header.html": "<header><h1>Powered by the header partial</h1></header>\n",
            "examples/pages/views/header.ejs": "<header>header</header>\n",
        })
        chunks = await self.retrieve(
            repo_id, "Find every place in the library code (not tests) that sets or toggles the X-Powered-By header")
        self.assertTrue(_covering(chunks, "lib/application.js", 6))
        # A question naming the examples' folder keeps them as the target.
        chunks = await self.retrieve(repo_id, "What does the header view in the ejs example render?")
        self.assertEqual({chunk["file_path"] for chunk in chunks},
                         {"examples/ejs/views/header.html", "examples/pages/views/header.ejs"})


class PartialCitationTests(unittest.TestCase):
    def test_a_partial_window_carries_its_declaration_span_to_the_client(self):
        chunk = {"file_path": "src/requests/adapters.py", "start_line": 158, "end_line": 197, "content": "class HTTPAdapter:",
                 "language": "python", "_retrieval_methods": ["imported_definition"], "_declaration_span": [158, 748]}
        whole = {**chunk, "start_line": 10, "end_line": 20}
        whole.pop("_declaration_span")
        partial, complete = build_citations([chunk, whole], {"github_url": ""})
        self.assertEqual(partial["declaration_span"], [158, 748])
        self.assertNotIn("declaration_span", complete)


class SuggestedNameTests(ImportFollowingStoreCase):
    async def test_a_missing_name_written_only_under_where_to_start_is_flagged_and_labelled(self):
        repo_id = await self.add_repo(REQUESTS_LIKE)
        answer = (
            "## Direct answer\n`Session` keeps cookies in `cookie_vault`.\n\n"
            "## Where to start\n- Add a helper that takes `send_request` and `cookie_vault`.\n"
        )
        flagged = {item["text"]: item for item in await find_unverified_identifiers(self.store, repo_id, answer, [])}
        # Both stay flagged; only the one never presented as existing is labelled.
        self.assertTrue(flagged["send_request"]["suggested_only"])
        self.assertNotIn("suggested_only", flagged["cookie_vault"])


class SafetyClaimRuleTests(unittest.TestCase):
    def test_a_safety_question_is_not_answered_with_a_bare_yes(self):
        messages = build_answer_messages("Is pushing and popping an AppContext in src/flask/ctx.py thread-safe?", "ctx")
        system = messages[0]["content"]
        self.assertIn('Never answer a bare "yes"', system)
        self.assertIn("shared mutable state, lock, or warning comment", system)


if __name__ == "__main__":
    unittest.main()
