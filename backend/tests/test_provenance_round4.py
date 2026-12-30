"""Regressions from simulated customer round 4 of provenance-checked answers.

* Natural wordings of "where does this named file get <concept> from?"
  follow its imports ("get its connection pool manager from" ->
  ``PoolManager`` from urllib3; "imports something to build URLs" ->
  ``url_for`` -> ``current_app``), while incoming and plain "explain X"
  questions stay untouched.
* A question naming an import's module (``../utils``, ``content-disposition``)
  follows that import, not the file's first imports.
* A bare file name in the answer that is a resolved import target of the
  named file means that target, not a namesake test file.
* "Which modules import X?" shows every importer (or says how many were
  left out) and the declarations of the names they import.
* An imported definition window reaches the declaration's end when that is
  only a little past the usual window.
* A path the answer itself says is absent is marked so, and package-manager
  folders such as ``node_modules`` are not flagged as invented code names.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from agent.agent import build_answer_messages
from api.answer_trust import find_unverified_identifiers, names_presented_as_existing, stated_absent
from api.query_router import build_context_with_coverage, validate_answer_references
from retrieval.retriever import (
    follows_imports,
    name_matches_concepts,
    question_concepts,
    specifier_named_in_question,
)
from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods

REQUESTS_LIKE = {
    "pyproject.toml": (
        "[project]\n"
        'name = "req"\n'
        "dependencies = [\n"
        '    "urllib3>=1.26,<3",\n'
        "]\n"
    ),
    "src/req/adapters.py": (
        "from urllib3.poolmanager import PoolManager, proxy_from_url\n\n"
        "from .utils import select_proxy\n\n\n"
        "class HTTPAdapter:\n"
        "    def init_poolmanager(self, connections):\n"
        "        self.poolmanager = PoolManager(num_pools=connections)\n\n"
        "    def get_connection(self, url, proxies=None):\n"
        "        proxy = select_proxy(url, proxies)\n"
        "        return proxy\n"
    ),
    "src/req/utils.py": "def select_proxy(url, proxies):\n    return None\n",
    "src/req/helpers.py": (
        "from .globals import current_app\n"
        "from .globals import request\n\n\n"
        "def url_for(endpoint, **values):\n"
        '    """Generate a URL to the given endpoint."""\n'
        "    return current_app.url_for(endpoint, **values)\n\n\n"
        "def flash(message):\n"
        "    return request\n"
    ),
    "src/req/globals.py": (
        "class LocalProxy:\n"
        "    pass\n\n\n"
        "current_app = LocalProxy(\n"
        "    'app',\n"
        ")\n"
        "request = LocalProxy()\n"
    ),
}

KY_LIKE = {
    "package.json": '{\n  "name": "ky",\n  "type": "module"\n}\n',
    "source/core/Ky.ts": (
        "import {HTTPError} from '../errors/HTTPError.js';\n"
        "import {NetworkError} from '../errors/NetworkError.js';\n"
        "import {TimeoutError} from '../errors/TimeoutError.js';\n"
        "import {cancelBody, streamRequest} from '../utils/body.js';\n"
        "import {mergeHeaders, cloneDeep} from '../utils/merge.js';\n"
        "import {delay} from '../utils/delay.js';\n\n"
        "export class Ky {\n"
        "\trun() {\n"
        "\t\treturn mergeHeaders(cancelBody(), delay());\n"
        "\t}\n"
        "}\n"
    ),
    "source/errors/HTTPError.ts": "export class HTTPError extends Error {}\n",
    "source/errors/NetworkError.ts": "export class NetworkError extends Error {}\n",
    "source/errors/TimeoutError.ts": "export class TimeoutError extends Error {}\n",
    "source/utils/body.ts": (
        "// Body helpers.\n\n"
        "export const cancelBody = async (body) => {\n"
        "\tawait body?.cancel();\n"
        "};\n\n"
        "export function streamRequest(request) {\n"
        "\treturn request;\n"
        "}\n"
    ),
    "source/utils/merge.ts": (
        "export const mergeHeaders = (source1, source2) => {\n"
        "\treturn new Headers(source1);\n"
        "};\n\n"
        "export const cloneDeep = (value) => structuredClone(value);\n"
    ),
    "source/utils/delay.ts": "export default async function delay(ms = 0) {\n\treturn ms;\n}\n",
    "test/merge.ts": "import test from 'ava';\n\ntest('merges', () => {});\n",
}

# A 50-line constructor: past the 40-line window, cheap enough to show whole.
_VIEW_BODY = "".join(f"  this.step{index} = {index};\n" for index in range(48))
EXPRESS_LIKE = {
    "package.json": (
        "{\n"
        '  "name": "express",\n'
        '  "dependencies": {\n'
        '    "content-disposition": "^2.0.1",\n'
        '    "debug": "^4.4.0",\n'
        '    "send": "^1.1.0"\n'
        "  }\n"
        "}\n"
    ),
    "lib/response.js": (
        "'use strict';\n\n"
        "var contentDisposition = require('content-disposition');\n"
        "var debug = require('debug')('express:response');\n"
        "var send = require('send');\n"
        "var View = require('./view');\n\n"
        "var res = module.exports = {};\n\n"
        "res.attachment = function attachment(filename) {\n"
        "  this.set('Content-Disposition', contentDisposition(filename));\n"
        "  return send(this.req, filename);\n"
        "};\n\n"
        "res.render = function render(name) {\n"
        "  debug('render %s', name);\n"
        "  return new View(name);\n"
        "};\n"
    ),
    "lib/view.js": (
        "'use strict';\n\n"
        "module.exports = View;\n\n"
        "function View(name, options) {\n"
        + _VIEW_BODY +
        "}\n\n"
        "View.prototype.lookup = function lookup(name) {\n"
        "  return name;\n"
        "};\n"
    ),
}

_IMPORTER_NAMES = ["api", "auth", "client", "config", "exceptions", "main", "types"]
HTTPX_LIKE = {
    "pkg/_models.py": (
        '"""Models."""\n\n\n'
        "class Headers:\n"
        "    pass\n\n\n"
        + "".join(f"# filler line {index}\n" for index in range(40)) +
        "\n\nclass Request:\n"
        "    def __init__(self, method):\n"
        "        self.method = method\n\n\n"
        "class Response:\n"
        "    status_code = 200\n"
    ),
    **{f"pkg/_{name}.py": f"from ._models import Request, Response\n\n\ndef use_{name}():\n    return Request\n"
       for name in _IMPORTER_NAMES},
    "tests/test_models.py": "from pkg._models import Headers\n",
}


class ProvenanceWordingTests(ImportFollowingStoreCase):
    async def test_where_a_file_gets_a_described_thing_from_follows_its_import(self):
        repo_id = await self.add_repo(REQUESTS_LIKE)
        chunks = await self.retrieve(repo_id, "Where does src/req/adapters.py get its connection pool manager from?")
        manifest = _covering(chunks, "pyproject.toml", _line_of(REQUESTS_LIKE["pyproject.toml"], "urllib3"))
        self.assertTrue(manifest)
        self.assertEqual(manifest[0]["_retrieval_methods"], ["external_package"])
        self.assertEqual([item["package"] for item in chunks[0]["_evidence_plan"]["external_packages"]], ["urllib3"])
        # ``get_connection`` only resembles "connection": what it uses is not followed.
        self.assertFalse([chunk for chunk in chunks if chunk.get("file_path") == "src/req/utils.py"])

    async def test_imports_something_to_build_urls_follows_the_helper_that_builds_them(self):
        repo_id = await self.add_repo(REQUESTS_LIKE)
        chunks = await self.retrieve(
            repo_id, "src/req/helpers.py imports something to build URLs — what is it and where is it defined?",
        )
        definition = _covering(chunks, "src/req/globals.py", _line_of(REQUESTS_LIKE["src/req/globals.py"], "current_app ="))
        self.assertTrue(definition)
        self.assertEqual(definition[0]["_retrieval_methods"], ["imported_definition"])
        self.assertIn("`current_app`, loaded by src/req/helpers.py:1", definition[0]["_retrieval_reasons"][0])

    async def test_incoming_and_explain_questions_still_do_not_follow_imports(self):
        repo_id = await self.add_repo(REQUESTS_LIKE)
        for question in ("Which modules import src/req/globals.py?", "Explain src/req/helpers.py",
                         "Explain src/req/adapters.py"):
            chunks = await self.retrieve(repo_id, question)
            self.assertFalse(_methods(chunks) & {"imported_definition", "external_package", "import_map"}, question)

    def test_the_trigger_reads_concepts_and_named_modules_in_both_directions(self):
        rows = [{"file_path": "src/req/adapters.py", "start_line": 1, "content": REQUESTS_LIKE["src/req/adapters.py"]}]
        paths = ["src/req/adapters.py"]
        for question in (
            "Where does src/req/adapters.py get its connection pool manager from?",
            "How does src/req/adapters.py set up its pool manager?",
            "What does src/req/adapters.py import from urllib3?",
            "Which file does src/req/adapters.py get its proxy helpers from?",
        ):
            self.assertTrue(follows_imports(question, rows, paths, []), question)
        for question in ("Explain src/req/adapters.py", "Which modules import src/req/adapters.py?",
                         "Summarise the retry logic in src/req/adapters.py"):
            self.assertFalse(follows_imports(question, rows, paths, []), question)
        concepts = question_concepts("Where does X get its connection pool manager from?")
        self.assertTrue(name_matches_concepts("PoolManager", concepts, single_word=False))
        self.assertFalse(name_matches_concepts("proxy_from_url", concepts, single_word=True))
        # One word matches by accident unless the question asks where something comes from.
        self.assertFalse(name_matches_concepts("url_for", question_concepts("build URLs"), single_word=False))
        self.assertTrue(name_matches_concepts("url_for", question_concepts("build URLs"), single_word=True))

    def test_a_module_named_in_the_question(self):
        js, py = "js", "python"
        self.assertTrue(specifier_named_in_question("What does Ky.ts import from ../utils?", "../utils/body.js", language=js))
        self.assertFalse(specifier_named_in_question("What does Ky.ts import from ../utils?", "../errors/HTTPError.js", language=js))
        self.assertFalse(specifier_named_in_question("What does Ky.ts import from ../utils?", "../utilsx/a.js", language=js))
        self.assertTrue(specifier_named_in_question("its content-disposition helper", "content-disposition", language=js))
        self.assertTrue(specifier_named_in_question("What does it import from urllib3?", "urllib3.poolmanager", language=py))
        self.assertTrue(specifier_named_in_question("what does it import from .provider", ".provider", language=py))
        # A plain word that is also a package name is not a named module.
        self.assertFalse(specifier_named_in_question("How does it send the file?", "send", language=js))
        self.assertTrue(specifier_named_in_question("What does it use from the send package?", "send", language=js))


class NamedModuleTests(ImportFollowingStoreCase):
    async def test_a_named_module_is_followed_instead_of_the_first_imports(self):
        repo_id = await self.add_repo(KY_LIKE)
        chunks = await self.retrieve(
            repo_id, "What does source/core/Ky.ts import from ../utils, and where are those helpers defined?",
        )
        self.assertTrue(_covering(chunks, "source/utils/body.ts", _line_of(KY_LIKE["source/utils/body.ts"], "cancelBody =")))
        self.assertTrue(_covering(chunks, "source/utils/merge.ts", _line_of(KY_LIKE["source/utils/merge.ts"], "mergeHeaders =")))
        self.assertTrue(_covering(chunks, "source/utils/delay.ts", 1))
        for path in ("source/errors/HTTPError.ts", "source/errors/NetworkError.ts", "source/errors/TimeoutError.ts"):
            self.assertFalse(_covering(chunks, path, 1), path)

    async def test_a_bare_file_name_that_is_an_import_target_is_that_file(self):
        repo_id = await self.add_repo(KY_LIKE)
        chunks = await self.retrieve(
            repo_id, "What does source/core/Ky.ts import from ../utils, and where are those helpers defined?",
        )
        _, shown = build_context_with_coverage(chunks)
        answer = "`mergeHeaders` comes from `merge.ts` and `cancelBody` from `body.ts`."
        _, references = await validate_answer_references(self.store, repo_id, answer, shown)
        by_text = {item["text"]: item for item in references}
        self.assertTrue(by_text["merge.ts"]["valid"], by_text["merge.ts"])
        self.assertEqual(by_text["merge.ts"]["file_path"], "source/utils/merge.ts")
        self.assertEqual(by_text["body.ts"]["file_path"], "source/utils/body.ts")
        # Without the import, the bare name still matches several files.
        _, references = await validate_answer_references(self.store, repo_id, "See `merge.ts`.", [])
        self.assertEqual(references[0]["reason"], "ambiguous")

    async def test_a_hyphenated_package_named_in_the_question_gets_its_manifest_line(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        chunks = await self.retrieve(
            repo_id, "Which file does lib/response.js get its content-disposition and send helpers from?",
        )
        manifest = EXPRESS_LIKE["package.json"]
        for needle in ('"content-disposition"', '"send"'):
            covering = _covering(chunks, "package.json", _line_of(manifest, needle))
            self.assertTrue(covering, needle)
            self.assertEqual(covering[0]["_retrieval_methods"], ["external_package"])
        packages = [item["package"] for item in chunks[0]["_evidence_plan"]["external_packages"]]
        self.assertIn("content-disposition", packages)
        self.assertIn("send", packages)

    async def test_an_imported_definition_reaches_the_end_of_a_slightly_long_declaration(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        chunks = await self.retrieve(repo_id, "What does lib/response.js require, and where is View defined?")
        view = EXPRESS_LIKE["lib/view.js"]
        first = _line_of(view, "function View(")
        last = _line_of(view, "this.step47") + 1
        definition = _covering(chunks, "lib/view.js", first)
        self.assertTrue(definition)
        self.assertEqual((definition[0]["start_line"], definition[0]["end_line"]), (first, last))


class ImporterListTests(ImportFollowingStoreCase):
    async def test_every_importer_is_shown_with_the_declarations_they_import(self):
        repo_id = await self.add_repo(HTTPX_LIKE)
        chunks = await self.retrieve(repo_id, "Which modules import pkg/_models.py?")
        for name in _IMPORTER_NAMES:
            covering = _covering(chunks, f"pkg/_{name}.py", 1)
            self.assertTrue(covering, name)
            self.assertEqual(covering[0]["_retrieval_methods"], ["dependency"])
        plan = chunks[0]["_evidence_plan"]
        self.assertEqual(plan["importers"]["total"], len(_IMPORTER_NAMES))
        self.assertEqual(plan["importers"]["shown"], len(_IMPORTER_NAMES))
        self.assertEqual(plan["importers"]["omitted_count"], 0)
        self.assertEqual(plan["importers"]["test_files"], 1)
        models = HTTPX_LIKE["pkg/_models.py"]
        for declaration in ("class Request:", "class Response:"):
            covering = _covering(chunks, "pkg/_models.py", _line_of(models, declaration))
            self.assertTrue(covering, declaration)
        self.assertFalse(_methods(chunks) & {"imported_definition", "import_map"})

    def test_the_prompt_says_how_many_importers_exist_and_when_the_list_is_partial(self):
        plan = {"label": "General", "importers": {
            "targets": ["pkg/_models.py"], "total": 13, "shown": 10, "omitted": ["pkg/_types.py", "pkg/_main.py", "pkg/x.py"],
            "omitted_count": 3, "test_files": 2,
        }}
        content = build_answer_messages("Which modules import pkg/_models.py?", "evidence", [], "general", plan, "")[-1]["content"]
        self.assertIn("lists 13 files that import `pkg/_models.py` (2 more test files", content)
        self.assertIn("shows the import statements of 10 of them", content)
        self.assertIn("The list is partial: 3 more importing files were left out", content)
        self.assertIn("`pkg/_types.py`", content)
        self.assertIn("never call the shown list complete", content)
        complete = dict(plan, importers={**plan["importers"], "shown": 13, "omitted": [], "omitted_count": 0})
        content = build_answer_messages("q", "evidence", [], "general", complete, "")[-1]["content"]
        self.assertNotIn("The list is partial", content)
        system = build_answer_messages("q", "evidence", [], "general", plan, "")[0]["content"]
        self.assertIn("starts at its declaration line", system)


class AnswerCheckWordingTests(ImportFollowingStoreCase):
    async def test_a_path_the_answer_says_is_absent_is_marked_stated_absent(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        evidence = [{"file_path": "lib/response.js", "start_line": 1, "end_line": 5, "content": ""}]
        for answer in (
            "`lib/router/index.js` is not in this repository; routing comes from the `router` package.",
            "Routing does not live in `lib/router/index.js`.",
            "There is no `lib/router/index.js` in this version.",
            "Both files are absent from this repository's index: `lib/router/index.js` and `lib/x.js`.",
        ):
            _, references = await validate_answer_references(self.store, repo_id, answer, evidence)
            missing = next(item for item in references if item["text"] == "lib/router/index.js")
            self.assertEqual(missing["reason"], "not_in_index")
            self.assertTrue(missing.get("stated_absent"), answer)
        answer = "`lib/router/index.js` is not in this repository. `lib/router/index.js` defines the Router class."
        _, references = await validate_answer_references(self.store, repo_id, answer, evidence)
        self.assertFalse(references[0].get("stated_absent"))

    def test_absence_sentences(self):
        self.assertTrue(stated_absent("`lib/a.js` is not in this repository.", "lib/a.js"))
        self.assertTrue(stated_absent("Routing does not live in `lib/a.js`.", "lib/a.js"))
        self.assertFalse(stated_absent("`lib/a.js` handles routing.", "lib/a.js"))
        # Round 4 live answer: a hypothetical about a missing path.
        self.assertTrue(stated_absent(
            "- `lib/application.js:L26` — imports the external `router` package, which is where `lib/a.js` would "
            "originate if it existed.\n3. Provenance states that `lib/a.js` is not in this repository.", "lib/a.js"))
        self.assertTrue(stated_absent(
            "The map lists `lib/` with 6 files, and neither `lib/a.js` nor `lib/b.js` appears among them.", "lib/b.js"))
        self.assertFalse(stated_absent("Nothing here.", "lib/a.js"))
        # ``lib/a.js`` is not ``lib/a.json``.
        self.assertFalse(stated_absent("`lib/a.json` is not in this repository. `lib/a.js` routes.", "lib/a.js"))
        self.assertEqual(names_presented_as_existing("`lib/a.js` is not present in this repository."), set())

    async def test_package_manager_folders_are_not_flagged_as_code_names(self):
        repo_id = await self.add_repo(EXPRESS_LIKE)
        answer = "Its source would live in `node_modules` or `site_packages`, and `invented_helper_name` is not real."
        flagged = await find_unverified_identifiers(self.store, repo_id, answer, [])
        self.assertEqual([item["text"] for item in flagged], ["invented_helper_name"])


if __name__ == "__main__":
    unittest.main()
