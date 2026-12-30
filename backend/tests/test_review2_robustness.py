"""Off-script questions the provenance heuristics must not break (review 2).

Three rounds of fixes driven by simulated-customer questions tuned the
import-following and answer-check heuristics to those questions. An
independent review asked ordinary questions about named files and found
them broken; each test here is one of its probes:

1. An absence phrase anywhere in a sentence ("there is no TTL") marked an
   invented path as "stated absent" and softened the warning.
2. A bare ``index.ts:6`` citation was forced onto an import target.
3. A lowercase function name in a verb position ("what does dispatch do")
   was dropped as a verb, so its import was not followed.
4. "Import from other modules" was read as naming a module.
5. A verb was taken as a group of names ("handle errors" -> *Handler).
6. "Which headers require encoding" was an importer question.
7. Per-line counts called imports, strings and comments calls.
8. A correct call citation got a "declared at" correction.
9. A star import was counted as a name.
10. "Take the port from the environment" followed imports.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from agent.agent import build_answer_messages, exact_search_notes
from api.answer_trust import names_presented_as_existing, stated_absent
from api.query_router import build_context_with_coverage, validate_answer_references
from retrieval import provenance, retriever
from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods

_FOLLOWED = {"imported_definition", "external_package", "import_map"}


def _fn(name: str, lines: int = 45, extra: str = "") -> str:
    return (f"export function {name}(input: any) {{\n" + "".join(f"  const v{i} = input.{name}{i};\n" for i in range(lines))
            + extra + "  return input;\n}\n\n")


_HANDLERS = [f"handle{name}" for name in ("Users", "Orders", "Billing", "Search", "Uploads", "Admin", "Reports")]
SERVER = (
    "import express from 'express';\nimport {\n" + "".join(f"  {name},\n" for name in _HANDLERS) + "} from './routes';\n"
    "import { HandlerRegistry, HandlerOptions } from './registry';\n\n"
    + _fn("createApp") + _fn("registerRoutes") + _fn("configureLogging")
    + "export function errorMiddleware(err: any, req: any, res: any, next: any) {\n  if (err.status === 404) {\n"
      "    return res.status(404).json({ error: 'not found' });\n  }\n  res.status(500).json({ error: 'internal' });\n}\n\n"
    + _fn("startServer", extra="  const port = Number(process.env.PORT || 3000);\n")
)
SERVER_REPO = {
    "package.json": '{\n  "name": "app",\n  "dependencies": {\n    "express": "^4.0.0"\n  }\n}\n',
    "src/server.ts": SERVER,
    "src/routes.ts": "".join(f"export function {name}(req: any, res: any) {{\n  res.send('{name}');\n}}\n\n" for name in _HANDLERS),
    "src/registry.ts": "export class HandlerRegistry {\n  items = [];\n}\n\nexport type HandlerOptions = { name: string };\n",
}


def _py_fn(name: str, lines: int = 30) -> str:
    return f"def {name}(request):\n" + "".join(f"    v{i} = request.{name}_{i}\n" for i in range(lines)) + "    return request\n\n\n"


_PY_HANDLERS = ["Json", "Html", "Csv", "Xml", "Static", "Upload", "Stream", "Redirect", "Health", "Metrics"]
WEB_APP = (
    "from .handlers import (\n" + "".join(f"    {name}Handler,\n" for name in _PY_HANDLERS) + ")\n\n\n"
    + "".join(_py_fn(name) for name in ("load_config", "build_routes", "setup_logging", "setup_cache", "setup_db"))
    + "def on_error(request, exc):\n    if isinstance(exc, KeyError):\n        return 404\n    log_exception(exc)\n"
      "    return 500\n\n\n" + _py_fn("serve")
)
WEB_REPO = {
    "pyproject.toml": '[project]\nname = "web"\ndependencies = []\n',
    "web/app.py": WEB_APP,
    "web/handlers.py": "".join(f"class {name}Handler:\n    def __call__(self, request):\n        return request\n\n\n"
                               for name in _PY_HANDLERS),
}

STORE_REPO = {
    "package.json": '{\n  "name": "app"\n}\n',
    "src/app.ts": "import { dispatch } from './store/dispatch';\nimport { render } from './view';\n\n"
                  "export function main() {\n  dispatch({ type: 'init' });\n  render();\n}\n",
    "src/store/dispatch.ts": "// Sends an action to every subscriber.\n\nexport function dispatch(action: any) {\n"
                             "  for (const listener of listeners) {\n    listener(action);\n  }\n}\n\nconst listeners: any[] = [];\n",
    "src/view.ts": "export function render() {\n  document.body.innerHTML = '';\n}\n",
}

ENTRY_REPO = {
    "package.json": '{\n  "name": "lib"\n}\n',
    "source/index.ts": "// Public entry.\n\nimport {Core} from './core/index.js';\nimport {helper} from './utils/helper.js';\n\n"
                       "export const make = () => new Core(helper);\nexport default make;\n",
    "source/core/index.ts": "export class Core {\n  constructor(public h: any) {}\n}\n",
    "source/utils/helper.ts": "export const helper = 1;\n",
}

SIGNUP = (
    "import { z } from 'zod';\n\n" + _fn("normalizeEmail", 12) + _fn("buildPayload", 12)
    + "export function validateSignup(form: any) {\n  const errors: string[] = [];\n"
      "  if (!form.email) errors.push('email is required');\n  return errors;\n}\n\n"
    + _fn("trackSignup", 12) + _fn("submitSignup", 12)
)
SIGNUP_REPO = {
    "package.json": '{\n  "name": "app",\n  "dependencies": {\n    "zod": "^3.0.0"\n  }\n}\n',
    "src/forms/signup.ts": SIGNUP,
    **{f"src/pages/page{index}.ts": "import { submitSignup, trackSignup } from '../forms/signup';\n\n"
                                    f"export const p{index} = () => submitSignup({{}});\n" for index in range(6)},
}

CLICK_CORE = (
    "from . import types\nfrom .utils import echo\nfrom .parser import split_opt\n\n\n"
    "class Parameter:\n    def __init__(self, type=None):\n        self.type = types.convert_type(type)\n\n\n"
    "def run(args):\n    echo(split_opt(args))\n"
)
CLICK_REPO = {
    "pyproject.toml": '[project]\nname = "clk"\ndependencies = []\n',
    "src/clk/core.py": CLICK_CORE,
    "src/clk/utils.py": "def echo(message):\n    print(message)\n",
    "src/clk/parser.py": "def split_opt(opt):\n    return opt[:1], opt[1:]\n",
    "src/clk/types.py": "class ParamType:\n    name = 'text'\n\n\ndef convert_type(ty):\n    return ty or ParamType()\n",
}


class AbsenceMustGovernThePathTests(unittest.TestCase):
    """Finding 1 (blocker): an absence phrase about something else is not the path's absence."""

    def test_an_absence_phrase_about_something_else_keeps_the_path_presented(self):
        for answer, path in (
            ("`src/cache/lru.ts` evicts the oldest entry; there is no TTL.", "src/cache/lru.ts"),
            ("Retries are handled in `lib/retry.js`, which re-sends requests if they exist in the queue.", "lib/retry.js"),
            ("The parser in `core/parse.py` handles neither tabs nor CRLF specially.", "core/parse.py"),
            ("`app/settings.py` loads values that are not listed in `.env.example`.", "app/settings.py"),
            ("Validation lives in `src/validate.ts:12-30`, and empty strings are not present in the output.",
             "src/validate.ts"),
            ("`lib/queue.js` drops jobs that don't exist anymore.", "lib/queue.js"),
            ("`server/db.go` opens the pool; connection strings are absent from logs.", "server/db.go"),
        ):
            self.assertFalse(stated_absent(answer, path), answer)

    def test_saying_the_path_itself_is_missing_still_counts(self):
        for answer, path in (
            ("`a.js`, `b.js` and `c.js` are not in this repository.", "b.js"),
            ("`lib/router/index.js` (from the tutorial) does not exist in this version.", "lib/router/index.js"),
            ("Neither `lib/a.js` nor `lib/b.js` exists here.", "lib/a.js"),
            ("`lib/router/index.js:L1-L9` is not part of this repository.", "lib/router/index.js"),
        ):
            self.assertTrue(stated_absent(answer, path), answer)

    def test_history_names_next_to_an_unrelated_absence_are_presented(self):
        self.assertEqual(names_presented_as_existing("`FooBar` handles retries; there is no TTL."), {"FooBar"})
        self.assertEqual(names_presented_as_existing("The evidence does not show `foo()`; `bar` calls `baz`."),
                         {"bar", "baz"})
        for answer in ("I did not retrieve `validate_token`.", "The retrieved evidence does not include `Limits`.",
                       "I could not find where `X` is defined.", "There is no `JsonSessionManager` in the indexed code."):
            self.assertEqual(names_presented_as_existing(answer), set(), answer)


class ReferenceResolutionTests(ImportFollowingStoreCase):
    async def test_a_bare_file_name_is_the_evidence_file_whose_lines_hold_the_range(self):
        """Finding 2: the import target only breaks ties."""
        repo_id = await self.add_repo(ENTRY_REPO)
        chunks = await self.retrieve(repo_id, "What does source/index.ts import?")
        _, shown = build_context_with_coverage(chunks)
        for answer in ("`index.ts:6` builds a `Core` with `helper`.", "The entry `index.ts:6-7` exports `make`."):
            _, references = await validate_answer_references(self.store, repo_id, answer, shown)
            self.assertEqual(references[0]["file_path"], "source/index.ts", answer)
            self.assertTrue(references[0]["valid"], answer)

    async def test_a_call_citation_gets_no_declared_at_correction(self):
        """Finding 8: only a sentence that claims a definition is corrected."""
        jobs = "def retry(job):\n    return job\n\n" + "".join(f"# pad {i}\n" for i in range(30)) + \
               "def run(job):\n    for _ in range(3):\n        retry(job)\n"
        repo_id = await self.add_repo({"pyproject.toml": '[project]\nname = "w"\n', "w/jobs.py": jobs})
        evidence = [{"file_path": "w/jobs.py", "start_line": 1, "end_line": 2, "content": "def retry(job):\n    return job"}]
        call = _line_of(jobs, "        retry(job)")
        _, references = await validate_answer_references(
            self.store, repo_id, f"`run` calls `retry` in a loop at `w/jobs.py:L{call}`.", evidence)
        self.assertEqual(references[0]["reason"], "range_outside_evidence")
        self.assertNotIn("declared_at", references[0])
        # Saying where it is defined still gets the correction.
        _, references = await validate_answer_references(
            self.store, repo_id, f"`run` is defined at `w/jobs.py:L{call}`.", evidence)
        self.assertEqual(references[0]["declared_at"], {"name": "run", "line": _line_of(jobs, "def run")})


class FollowOnlyWhenTheCodeSaysSoTests(ImportFollowingStoreCase):
    async def test_a_lowercase_imported_function_in_a_verb_position_is_followed(self):
        """Finding 3."""
        repo_id = await self.add_repo(STORE_REPO)
        chunks = await self.retrieve(repo_id, "What does dispatch do in src/app.ts?")
        self.assertTrue(_covering(chunks, "src/store/dispatch.ts", 3))
        chunks = await self.retrieve(repo_id, "In src/app.ts, what does render do?")
        self.assertTrue(_covering(chunks, "src/view.ts", 1))

    async def test_import_from_other_modules_is_the_whole_list(self):
        """Finding 4: "from other modules" names no module."""
        repo_id = await self.add_repo(CLICK_REPO)
        for question in ("What does src/clk/core.py import from other modules?",
                         "What does src/clk/core.py import from other files?"):
            chunks = await self.retrieve(repo_id, question)
            followed = {chunk["file_path"] for chunk in chunks if chunk.get("_retrieval_methods") == ["imported_definition"]}
            self.assertGreaterEqual(len(followed), 2, question)
            import_map = next(chunk for chunk in chunks if chunk.get("_synthetic") == "import_map")
            self.assertNotIn("utils.py in this repository (not followed)", import_map["content"], question)
        # A module of the file after "from" still narrows the list.
        chunks = await self.retrieve(repo_id, "What does src/clk/core.py import from .utils?")
        followed = {chunk["file_path"] for chunk in chunks if chunk.get("_retrieval_methods") == ["imported_definition"]}
        self.assertEqual(followed, {"src/clk/utils.py"})

    async def test_handle_errors_is_a_verb_not_a_group_of_handlers(self):
        """Finding 5: the file's own error handling keeps its place."""
        repo_id = await self.add_repo(WEB_REPO)
        chunks = await self.retrieve(repo_id, "How does web/app.py handle errors?")
        _, shown = build_context_with_coverage(chunks)
        self.assertFalse(_methods(shown) & _FOLLOWED)
        self.assertTrue(_covering(shown, "web/app.py", _line_of(WEB_APP, "def on_error")))
        repo_id = await self.add_repo(SERVER_REPO)
        chunks = await self.retrieve(repo_id, "How does src/server.ts handle errors?")
        self.assertFalse(_methods(chunks) & _FOLLOWED)
        self.assertTrue(_covering(chunks, "src/server.ts", _line_of(SERVER, "export function errorMiddleware")))

    def test_a_group_is_a_noun_phrase_whose_qualifier_the_code_has(self):
        group = retriever.question_name_group
        for question in ("How does src/server.ts handle errors?", "Explain the classes in models/user.py",
                         "Refactor the helpers in utils.py"):
            self.assertIsNone(group(question), question)
        self.assertEqual(group("Summarize the handlers in api/routes.py")["words"], ["handler"])
        # "React" names only the package: the group is "the hooks".
        self.assertEqual(group("List the React hooks in src/hooks/useAuth.ts", {"useSession"})["words"], ["hook"])
        self.assertIsNone(group("Why are there two exception types in app/errors.py?", {"Base"}))
        # A qualifier that is itself a kind ("exception") brings that kind's
        # name words: an exception type may be called ``*Error`` (round 6).
        self.assertEqual(group("Why are there two exception types in app/errors.py?", {"BaseException"})["words"],
                         ["exception", "error"])

    def test_a_package_binding_alone_does_not_start_following(self):
        rows = [{"file_path": "src/hooks/useAuth.ts", "start_line": 1, "content": (
            "import React, { useState } from 'react';\nimport { session } from './session';\n\n"
            "export function useAuth() {\n  const [user] = useState(session());\n  return user;\n}\n")}]
        paths = ["src/hooks/useAuth.ts"]
        self.assertFalse(retriever.follows_imports("List the React hooks in src/hooks/useAuth.ts", rows, paths, []))
        self.assertTrue(retriever.follows_imports("Where does src/hooks/useAuth.ts get its session from?", rows, paths, []))
        self.assertTrue(retriever.follows_imports("How does src/hooks/useAuth.ts use `useState`?", rows, paths, []))

    async def test_which_fields_require_validation_is_not_an_importer_question(self):
        """Finding 6: no importer list, no "list every one" note."""
        repo_id = await self.add_repo(SIGNUP_REPO)
        for question in ("Which fields require validation in src/forms/signup.ts?",
                         "Which headers require encoding in src/forms/signup.ts?"):
            chunks = await self.retrieve(repo_id, question)
            self.assertFalse([chunk for chunk in chunks if chunk.get("file_path", "").startswith("src/pages/")], question)
            self.assertNotIn("importers", chunks[0]["_evidence_plan"], question)
            self.assertTrue(_covering(chunks, "src/forms/signup.ts", _line_of(SIGNUP, "function validateSignup")))
        # Import wording still lists every importer.
        chunks = await self.retrieve(repo_id, "Which files require src/forms/signup.ts?")
        self.assertEqual(chunks[0]["_evidence_plan"]["importers"]["total"], 6)
        # "Who uses" gets a few importers, without the every-importer note.
        chunks = await self.retrieve(repo_id, "Who uses src/forms/signup.ts?")
        self.assertTrue([chunk for chunk in chunks if chunk.get("file_path", "").startswith("src/pages/")])
        self.assertNotIn("importers", chunks[0]["_evidence_plan"])

    async def test_take_the_port_from_the_environment_does_not_follow_imports(self):
        """Finding 10."""
        repo_id = await self.add_repo(SERVER_REPO)
        chunks = await self.retrieve(repo_id, "Does src/server.ts take the port from the environment?")
        self.assertFalse(_methods(chunks) & _FOLLOWED)
        self.assertTrue(_covering(chunks, "src/server.ts", _line_of(SERVER, "process.env.PORT")))


class GuardSetFindingTests(ImportFollowingStoreCase):
    """Found by the off-script guard set in retrieval_eval.py ("G" cases)."""

    def test_a_kind_that_names_carry_is_the_head_of_the_group(self):
        group = retriever.question_name_group("Summarize the error handlers in src/flask/app.py")
        self.assertEqual(group["heads"], ["handler"])
        self.assertEqual(retriever.group_match_score("_CollectErrors", group), 0)
        self.assertTrue(retriever.group_match_score("ErrorHandler", group))

    def test_code_names_in_the_question_are_not_concepts(self):
        concepts = retriever.question_concepts(
            "Why does src/flask/app.py have both handle_http_exception and handle_user_exception?")
        self.assertFalse(retriever.name_matches_concepts("HTTPException", concepts, single_word=False))
        self.assertTrue(retriever.name_matches_concepts("url_for", retriever.question_concepts("build URLs"),
                                                        single_word=True))

    def test_a_named_file_as_the_subject_of_an_import_verb(self):
        outgoing = retriever.is_outgoing_import_question
        for question in ("Show me the implementations behind what source/index.ts imports.",
                         "List the files httpx/_api.py depends on.", "Follow src/requests/api.py's imports.",
                         "Which helpers does src/click/core.py bring in from its utils module?"):
            self.assertTrue(outgoing(question), question)
        for question in ("How does src/flask/config.py load configuration from environment variables?",
                         "Which fields in src/forms/signup.ts require validation?",
                         "Which modules import httpx/_client.py?"):
            self.assertFalse(outgoing(question), question)

    async def test_subject_wording_follows_every_import_or_the_module_it_names(self):
        repo_id = await self.add_repo(CLICK_REPO)
        followed = lambda chunks: {chunk["file_path"] for chunk in chunks  # noqa: E731
                                   if chunk.get("_retrieval_methods") == ["imported_definition"]}
        # "to the code" is a place, not a purpose: nothing narrows the list,
        # and the module import reaches the name the file uses.
        chunks = await self.retrieve(repo_id, "Follow src/clk/core.py's imports to the code they point at.")
        self.assertEqual(followed(chunks), {"src/clk/types.py", "src/clk/utils.py", "src/clk/parser.py"})
        # "its utils module" names ``.utils``.
        chunks = await self.retrieve(repo_id, "Which helpers does src/clk/core.py bring in from its utils module?")
        self.assertEqual(followed(chunks), {"src/clk/utils.py"})


class CountTests(unittest.TestCase):
    def test_imports_strings_and_comments_are_not_calls(self):
        """Finding 7."""
        python = ('from .utils import retry\nimport retry\n\ndef retry(fn):\n    """Call retry() again."""\n    return fn\n\n'
                  'handler = retry\nlog.info("retry() failed")\nx = fetch()  # falls back to retry()\nretry(\n    job)\n')
        script = ("import { retry } from './retry';\n/* retry() is deprecated */\n/** retry() wraps fetch */\n"
                  "export function retry(fn) { return fn; }\nconst r = retry;\nconsole.log('retry(', 1);\nretry(() => 1);\n"
                  "items.map(retry);\nlet y = retry\n")
        for path, text, expected in (
            ("app/svc.py", python, {"imports": [1, 2], "declarations": [4], "comments": [5, 10], "strings": [9],
                                    "other": [8], "calls": [11]}),
            ("src/svc.js", script, {"imports": [1], "comments": [2, 3], "declarations": [4], "other": [5, 8, 9],
                                    "strings": [6], "calls": [7]}),
        ):
            lines = dict(enumerate(text.split("\n"), 1))
            matches = {path: {number: line for number, line in lines.items() if "retry" in line}}
            entry = retriever._classify_matches(matches, {path: lines}, ["retry"], {path: lines})[0]
            self.assertEqual({kind: entry[kind] for kind in expected}, expected, path)
            self.assertFalse(entry["partial"])

    def test_a_partly_read_file_keeps_its_sections_and_is_marked_approximate(self):
        full = {number: f"    x{number} = 1" for number in range(1, 1001)}
        full[900] = "    retry(job)"
        whole = {"big.py": {number: full[number] for number in range(1, 501)}}
        sections = {"big.py": {number: full[number] for number in range(880, 921)}}
        entry = retriever._classify_matches({"big.py": {900: full[900]}}, sections, ["retry"], whole)[0]
        self.assertEqual(entry["calls"], [900])
        self.assertTrue(entry["partial"])
        notes = " ".join(exact_search_notes({"exact_search": {"names": ["retry"], "matches": 1, "files": 1, "shown": 1,
                                                              "omitted": 0, "by_file": [entry]}}))
        self.assertIn("`big.py` 1 (approximate)", notes)
        self.assertIn("give their counts as approximate", notes)

    def test_a_star_import_is_not_counted_as_a_name(self):
        """Finding 9."""
        text = "from .exceptions import *\nfrom .exceptions import HTTPError\nimport os\n"
        statements = provenance.import_statements("pkg/models.py", list(enumerate(text.split("\n"), 1)))
        for statement in statements:
            statement["requested"] = statement["specifier"] == ".exceptions"
        counts = retriever._import_counts("pkg/models.py", statements)
        self.assertIn("imports exactly 1 name from `.exceptions`", counts[0])
        # Round 7: never "every public name" (``__all__`` may restrict it);
        # with the target unread the wording says ``__all__`` decides.
        self.assertIn("`HTTPError`, plus the names `.exceptions` exports through 1 star import (L1;", counts[0])
        self.assertNotIn("every public name", counts[0])
        self.assertNotIn("`*`", counts[0])


class PromptRuleTests(unittest.TestCase):
    def test_provenance_rules_apply_only_with_provenance_evidence(self):
        plain = build_answer_messages("Explain src/app.py", "evidence")[0]["content"]
        for phrase in ("Code of an external dependency", "Generated evidence", "say that plainly and stop there",
                       "never count names yourself"):
            self.assertNotIn(phrase, plain)
        system = build_answer_messages("Q", "evidence", evidence_plan={"generated_evidence": ["import_map"]})[0]["content"]
        self.assertIn("Code of an external dependency", system)
        self.assertIn("Generated evidence", system)
        # A manifest line is not "a file named without a window".
        self.assertIn("cite its manifest line", system)


if __name__ == "__main__":
    unittest.main()
