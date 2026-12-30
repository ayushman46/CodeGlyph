"""Regressions from the final blind A/B measurement (round 10): false flags
on correct answers.

The answers below are the saved Build P answers of round 10 (flask Q2, ky
Q5, httpx Q6), the files the real repositories' import lines (trimmed).

* The import-claim check compares a claimed module with the file's import
  statements as written: ``..globals``, ``.provider``, ``._config`` and
  ``./core/constants.js`` are the specifiers on the import lines, with or
  without the extension (a TypeScript ``.js`` specifier names the ``.ts``
  file), and a dotted module name (``flask.globals``) holds when an import
  resolves to that module. A module the file does not import stays flagged.
* A repository is never an external dependency of itself: its own
  top-level packages (``src/flask/``, ``httpx/__init__.py``, the root
  manifest's name) are local, so ``flask`` declared by an example's
  manifest (examples/celery/pyproject.toml) is not "the external package
  flask". An example's, test's or docs' manifest only labels files inside
  that subproject. ``flask.json`` written in an answer is the module
  src/flask/json/__init__.py.
* ``current_app.json.*`` is a member chain, not a path: its first part is
  bound in the evidence (``from ..globals import current_app``) and the
  evidence code uses ``current_app.json.``. An invented path whose first
  part is not used that way stays flagged.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from api.answer_trust import find_unverified_identifiers
from api.query_router import is_member_reference, validate_answer_references
from retrieval import provenance
from test_import_following import ImportFollowingStoreCase


FLASK_JSON_INIT = '''from __future__ import annotations

import json as _json
import typing as t

from ..globals import current_app
from .provider import _default

if t.TYPE_CHECKING:  # pragma: no cover
    from ..wrappers import Response


def dumps(obj: t.Any, **kwargs: t.Any) -> str:
    """Serialize data as JSON.

    If :data:`~flask.current_app` is available, it will use its
    :meth:`app.json.dumps() <flask.json.provider.JSONProvider.dumps>`
    method, otherwise it will use :func:`json.dumps`.

    .. versionchanged:: 2.2
        Calls ``current_app.json.dumps``, allowing an app to override
        the behavior.
    """
    if current_app:
        return current_app.json.dumps(obj, **kwargs)

    kwargs.setdefault("default", _default)
    return _json.dumps(obj, **kwargs)
'''
FLASK = {
    "pyproject.toml": (
        '[project]\nname = "Flask"\nversion = "3.2.0.dev"\nrequires-python = ">=3.11"\ndependencies = [\n'
        '    "blinker>=1.9.0",\n    "click>=8.1.3",\n    "itsdangerous>=2.2.0",\n    "jinja2>=3.1.2",\n'
        '    "markupsafe>=2.1.1",\n    "werkzeug>=3.1.0",\n]\n'
    ),
    "examples/celery/pyproject.toml": (
        '[project]\nname = "flask-example-celery"\nversion = "1.0.0"\n'
        'description = "Example Flask application with Celery background tasks."\nreadme = "README.md"\n'
        'classifiers = ["Private :: Do Not Upload"]\ndependencies = ["flask", "celery[redis]"]\n'
    ),
    "examples/celery/src/task_app/__init__.py": "from celery import Celery\nfrom flask import Flask\n",
    "src/flask/__init__.py": (
        "from . import json as json\nfrom .app import Flask as Flask\nfrom .globals import current_app as current_app\n"
    ),
    "src/flask/app.py": "class Flask:\n    json = None\n",
    "src/flask/globals.py": (
        "from __future__ import annotations\n\nimport typing as t\nfrom contextvars import ContextVar\n\n"
        "from werkzeug.local import LocalProxy\n\n"
        '_cv_app: ContextVar[t.Any] = ContextVar("flask.app_ctx")\n'
        "current_app: t.Any = LocalProxy(  # type: ignore[assignment]\n"
        '    _cv_app, "app", unbound_message="no app"\n)\n'
    ),
    "src/flask/json/__init__.py": FLASK_JSON_INIT,
    "src/flask/json/provider.py": (
        "from __future__ import annotations\n\nimport dataclasses\nimport decimal\nimport json\nimport typing as t\n"
        "import uuid\nfrom datetime import date\n\nfrom werkzeug.http import http_date\n\n\n"
        "def _default(o: t.Any) -> t.Any:\n    if isinstance(o, date):\n        return http_date(o)\n\n"
        "    if isinstance(o, (decimal.Decimal, uuid.UUID)):\n        return str(o)\n\n"
        '    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")\n'
    ),
}

# Round 10, Build P, flask Q2 (correct answer; 4 false flags).
FLASK_ANSWER = (
    "## Direct answer\n`current_app` comes from `src/flask/globals.py`, `_default` comes from "
    "`src/flask/json/provider.py`, and the `json` imported at line 3 is the Python standard library `json` module, "
    "imported under the alias `_json` — not Flask's own `flask.json` package.\n\n"
    "## Where it lives\n"
    "- `src/flask/json/__init__.py:L1-L7` — imports `current_app` from `..globals`, `_default` from "
    "`.provider`, and `json as _json` from the standard library.\n"
    "- `src/flask/globals.py:L9-L11` — defines `current_app` as a `LocalProxy`.\n"
    "- `src/flask/json/provider.py:L13-L20` — defines `_default`, the fallback JSON serializer for "
    "unsupported types.\n\n"
    "## How it works\n"
    "1. `src/flask/json/__init__.py:L6` imports `current_app` from `..globals` (i.e. `src/flask/globals.py`), "
    "where it is defined at `src/flask/globals.py:L9-L11` as a `LocalProxy` bound to `_cv_app`.\n"
    "2. `src/flask/json/__init__.py:L7` imports `_default` from `.provider` (i.e. `src/flask/json/provider.py`), "
    "where it is defined at `src/flask/json/provider.py:L13-L20`.\n"
    "3. `src/flask/json/__init__.py:L3` does `import json as _json`, which is the Python standard library `json` "
    "module, not Flask's own package.\n"
    "4. When `current_app` is available, functions like `dumps` delegate to `current_app.json.*` instead of using "
    "`_json` directly (e.g. `src/flask/json/__init__.py:L24-L25`).\n"
)

KY = {
    "package.json": (
        '{\n\t"name": "ky",\n\t"version": "2.2.0",\n\t"type": "module",\n\t"devDependencies": {\n'
        '\t\t"typescript": "^5.9.3"\n\t}\n}\n'
    ),
    "source/index.ts": (
        "/*! MIT License © Sindre Sorhus */\n\n"
        "import {Ky} from './core/Ky.js';\n"
        "import {\n\trequestMethods,\n\tgetSupportedResponseTypes,\n\tstop,\n\tretry,\n} from './core/constants.js';\n"
        "import type {KyInstance} from './types/ky.js';\n"
        "import {cloneDeep, validateAndMerge} from './utils/merge.js';\n\n"
        "const createInstance = (): KyInstance => {\n\tconst ky: any = () => Ky.create();\n"
        "\tky.stop = stop;\n\tky.retry = retry;\n\treturn ky as KyInstance;\n};\n\n"
        "const ky = createInstance();\n\nexport default ky;\n"
    ),
    "source/core/Ky.ts": "export class Ky {\n\tstatic create() {\n\t\treturn new Ky();\n\t}\n}\n",
    "source/core/constants.ts": (
        "export const requestMethods = ['get', 'post'] as const;\n"
        "export const getSupportedResponseTypes = () => ['json'];\n"
        "export const stop = Symbol.for('ky.stop');\n"
        "export const retry = (options?: unknown) => ({options});\n"
    ),
    "source/types/ky.ts": "export type KyInstance = any;\n",
    "source/utils/merge.ts": "export const cloneDeep = (x: any) => x;\nexport const validateAndMerge = (...x: any[]) => x;\n",
}
# Round 10, Build P, ky Q5 (the claim sentence).
KY_CLAIM = "1. `source/index.ts` imports `stop` and `retry` from `./core/constants.js` at lines 4–9."

HTTPX = {
    "pyproject.toml": '[build-system]\nrequires = ["hatchling"]\n\n[project]\nname = "httpx"\ndependencies = [\n    "httpcore==1.*",\n]\n',
    "httpx/__init__.py": "from ._api import *\n",
    "httpx/_api.py": (
        "from __future__ import annotations\n\nimport typing\nfrom contextlib import contextmanager\n\n"
        "from ._client import Client\nfrom ._config import DEFAULT_TIMEOUT_CONFIG\nfrom ._models import Response\n\n"
        '__all__ = ["get"]\n\n\n'
        "def get(url, *, timeout=DEFAULT_TIMEOUT_CONFIG):\n    return Client(timeout=timeout).get(url)\n"
    ),
    "httpx/_client.py": "class Client:\n    def __init__(self, timeout=None):\n        self.timeout = timeout\n",
    "httpx/_config.py": "class Timeout:\n    def __init__(self, timeout):\n        self.timeout = timeout\n\n\n"
                        "DEFAULT_TIMEOUT_CONFIG = Timeout(timeout=5.0)\n",
    "httpx/_models.py": "class Response:\n    pass\n",
}
# Round 10, Build P, httpx Q6 (the claim sentence).
HTTPX_CLAIM = "1. `httpx/_api.py` imports `DEFAULT_TIMEOUT_CONFIG` from `._config` at line 7."


def _evidence(files: dict, *paths: str) -> list[dict]:
    return [{"file_path": path, "start_line": 1, "end_line": files[path].count("\n") + 1, "content": files[path]}
            for path in paths]


class RelativeImportClaimTests(ImportFollowingStoreCase):
    async def flags(self, files: dict, evidence_paths: tuple, answer: str) -> list[tuple[str, str | None]]:
        repo_id = await self.add_repo(files)
        found = await find_unverified_identifiers(self.store, repo_id, answer, _evidence(files, *evidence_paths))
        return [(item["text"], item.get("not_imported_by")) for item in found]

    async def test_flask_relative_module_imports_are_the_files_imports(self):
        flags = await self.flags(FLASK, ("src/flask/json/__init__.py", "src/flask/globals.py",
                                         "src/flask/json/provider.py"), FLASK_ANSWER)
        self.assertEqual([flag for flag in flags if flag[1]], [])

    async def test_a_relative_module_the_file_does_not_import_stays_flagged(self):
        flags = await self.flags(FLASK, ("src/flask/json/__init__.py",),
                                 "`src/flask/json/__init__.py` imports `current_app` from `..sessions`.")
        self.assertEqual(flags, [("..sessions", "src/flask/json/__init__.py")])

    async def test_a_dotted_module_name_holds_when_an_import_resolves_to_it(self):
        self.assertEqual(await self.flags(
            FLASK, ("src/flask/json/__init__.py",),
            "`src/flask/json/__init__.py` imports `current_app` from `flask.globals`."), [])
        self.assertEqual(await self.flags(
            FLASK, ("src/flask/json/__init__.py",),
            "`src/flask/json/__init__.py` imports `current_app` from `flask.sessions`."),
            [("flask.sessions", "src/flask/json/__init__.py")])

    async def test_typescript_specifiers_match_with_or_without_extension(self):
        for claimed in ("./core/constants.js", "./core/constants", "./core/constants.ts"):
            claim = KY_CLAIM.replace("./core/constants.js", claimed)
            self.assertEqual(await self.flags(KY, ("source/index.ts",), claim), [], claimed)
        self.assertEqual(await self.flags(KY, ("source/index.ts",), KY_CLAIM.replace("constants", "symbols")),
                         [("./core/symbols.js", "source/index.ts")])

    async def test_python_relative_module_with_a_leading_underscore(self):
        self.assertEqual(await self.flags(HTTPX, ("httpx/_api.py",), HTTPX_CLAIM), [])
        self.assertEqual(await self.flags(HTTPX, ("httpx/_api.py",), HTTPX_CLAIM.replace("._config", "._settings")),
                         [("._settings", "httpx/_api.py")])


class OwnPackageTests(ImportFollowingStoreCase):
    async def test_the_repository_is_not_an_external_dependency_of_itself(self):
        repo_id = await self.add_repo(FLASK)
        index = await provenance.dependency_index(self.store, repo_id)
        self.assertIn("flask", index["own"])
        self.assertIsNone(provenance.match_package_name(index, "flask", exact_case=True))
        # A real third-party package of the example is still declared there.
        self.assertEqual(provenance.declared_package(index, "python", "celery", "examples/celery/src/task_app/x.py")
                         ["manifest_path"], "examples/celery/pyproject.toml")

    async def test_an_example_manifest_does_not_label_the_main_source_tree(self):
        repo_id = await self.add_repo(FLASK)
        found, _ = await provenance.packages_for_paths(
            self.store, repo_id, ["src/flask/celery.py", "examples/celery/src/task_app/celery.py"])
        self.assertNotIn("src/flask/celery.py", found)
        self.assertEqual(found["examples/celery/src/task_app/celery.py"]["dependency"]["manifest_path"],
                         "examples/celery/pyproject.toml")

    async def test_flask_answer_has_no_unverified_references(self):
        repo_id = await self.add_repo(FLASK)
        evidence = _evidence(FLASK, "src/flask/json/__init__.py", "src/flask/globals.py", "src/flask/json/provider.py")
        _, references = await validate_answer_references(self.store, repo_id, FLASK_ANSWER, evidence)
        self.assertEqual([(item["text"], item["reason"]) for item in references if not item["valid"]], [])
        module = [item for item in references if item["text"] == "flask.json"]
        self.assertEqual(module[0]["file_path"], "src/flask/json/__init__.py")
        self.assertNotIn("package", module[0])

    async def test_invented_paths_stay_flagged_without_a_package_label(self):
        repo_id = await self.add_repo(FLASK)
        evidence = _evidence(FLASK, "src/flask/json/__init__.py", "src/flask/globals.py")
        answer = ("See `flask.yaml`, `settings.json`, `current_app.settings.json` and "
                  "`src/flask/json/settings.py` for the configuration.")
        _, references = await validate_answer_references(self.store, repo_id, answer, evidence)
        flagged = {item["text"]: item for item in references if not item["valid"]}
        self.assertEqual(set(flagged), {"flask.yaml", "settings.json", "current_app.settings.json",
                                        "src/flask/json/settings.py"})
        self.assertTrue(all(item["reason"] == "not_in_index" and "package" not in item for item in flagged.values()))


class MemberChainTests(unittest.TestCase):
    def test_a_chain_on_a_name_bound_in_the_evidence_is_a_member(self):
        evidence = _evidence(FLASK, "src/flask/json/__init__.py")
        self.assertTrue(is_member_reference("current_app.json", evidence))

    def test_a_chain_on_an_unbound_or_unused_name_stays_a_path(self):
        evidence = _evidence(FLASK, "src/flask/json/__init__.py")
        # ``app.json.dumps()`` is only written in a docstring; ``app`` is not bound.
        self.assertFalse(is_member_reference("app.json", evidence))
        # Bound, but the code never uses ``current_app.settings``.
        self.assertFalse(is_member_reference("current_app.settings", evidence))
        # ``_json`` is bound, but ``_json.config`` is not used.
        self.assertFalse(is_member_reference("_json.config", evidence))


if __name__ == "__main__":
    unittest.main()
