"""Deterministic retrieval evaluation built from real customer questions.

    cd backend && venv/bin/python tests/retrieval_eval.py --database file:/path/to/copy.db

Each case names a repository by (user id, repository name), a question, the
workflow it was asked in, and the file/line targets a correct answer needs.
The question runs through ``retrieve_context`` with semantic search disabled
(keyword, symbol, path and dependency evidence only), so the result does not
depend on an embedding provider. The evidence is then rendered with the
production context budget, and a target counts as found only when it is
among the sources the answer model would actually see.

The database must be a local ``file:`` copy; the script refuses anything else
and never reads the project ``.env`` credentials. It is not a unit test (the
file name does not start with ``test``) because it needs an indexed database.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent

# (target path, line) means a shown source of that file covers the line;
# (target path, None) means any section of that file is shown. ``avoid`` is a
# path regex with the most matching sources that are acceptable. ``first`` is
# a target the first shown source must cover (a named file read from the top);
# ``absent`` lists targets no shown source may cover (a wrong definition).
CASES = [
    {
        "id": "BUG-04 httpx signature change",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "If I change the signature of Client._send_single_request in httpx/_client.py, which modules "
                    "import _client.py and what else would be affected?",
        "expect": [("httpx/_client.py", 1001), ("httpx/_client.py", 979), ("httpx/_client.py", 1694)],
    },
    {
        "id": "BUG-04 flask callers of make_response",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "Who calls Flask.make_response in src/flask/app.py?",
        "expect": [("src/flask/app.py", 1267), ("src/flask/app.py", 1078)],
    },
    {
        "id": "BUG-04 flask blast radius",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "We plan to change how Flask.make_response in src/flask/app.py converts view return values "
                    "(tuples, dicts, strings, None) into Response objects. What is the blast radius? List every caller "
                    "of Flask.make_response, the public APIs that route through it (including flask.make_response in "
                    "helpers.py), and the test files that exercise this behaviour, with file:line citations. Separate "
                    "direct callers from indirect dependents.",
        "expect": [("src/flask/app.py", 1267), ("src/flask/app.py", 1078), ("src/flask/helpers.py", 197)],
    },
    {
        "id": "BUG-04 express verb methods in a named file",
        "user": "sim-onboard", "repo": "express", "workflow": "architecture",
        "question": "Where does lib/application.js define app.get and the other HTTP verb methods, and what do they register?",
        "expect": [("lib/application.js", 471)],
    },
    {
        "id": "BUG-06 express tests for res.redirect",
        "user": "sim-onboard", "repo": "express", "workflow": "onboarding",
        "question": "If I fix a small bug in res.redirect or res.location in lib/response.js, which test files cover that code?",
        "expect": [("test/res.redirect.js", None), ("test/res.location.js", None), ("lib/response.js", 815)],
    },
    {
        "id": "BUG-06 requests _encode_files",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": 'Bug report: requests.Request("POST", "http://x", data={1: "a"}).prepare() works, but '
                    'requests.Request("POST", "http://x", data={1: "a"}, files={"f": b"x"}).prepare() raises '
                    "AttributeError: 'int' object has no attribute 'translate' from inside urllib3. files={1: b\"x\"} "
                    "fails the same way. Why? Walk me through the code path from prepare() to where it breaks, with citations.",
        "expect": [("src/requests/models.py", 183), ("src/requests/models.py", 245), ("src/requests/models.py", 637)],
    },
    {
        "id": "BUG-06 httpx Client.get call path",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Trace the call path from httpx.Client.get down to the point where the request bytes are actually "
                    "sent over the network. List each function in order with its file and line.",
        "expect": [("httpx/_client.py", 1036), ("httpx/_client.py", 1014)],
    },
    {
        "id": "BUG-06 click Command.invoke body",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "After the parser collects the raw strings, where does click apply defaults and environment "
                    "variables, convert values with the parameter type, and finally call my decorated function with them?",
        "expect": [("src/click/core.py", 1446), ("src/click/core.py", 2824), ("src/click/core.py", 2704)],
    },
    {
        "id": "BUG-06 express tests and lint question",
        "user": "sim-onboard", "repo": "express", "workflow": "onboarding",
        "question": "How are the tests organized and named, how do I run a single test file locally, and what lint or "
                    "style rules does the project enforce? Keep it short.",
        "expect": [("package.json", None)],
        "avoid": (r"\.css$", 1),
    },
    {
        "id": "BUG-06 httpx timeout outside tests and docs",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Find every place in the library code (not tests or docs) that reads or applies the timeout "
                    "configuration, from the Client constructor to the transport. List each with file:line.",
        "expect": [("httpx/_client.py", 584), ("httpx/_client.py", 910), ("httpx/_config.py", 88)],
        "avoid": (r"(?:^|/)(?:tests?|docs)/|\.md$", 0),
    },
    {
        "id": "httpx _set_timeout call sites",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "List every call site of _set_timeout and show its definition.",
        "expect": [("httpx/_client.py", 584), ("httpx/_client.py", 910), ("httpx/_client.py", 1625)],
    },
    {
        "id": "httpx where is Client.get",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Where is Client.get defined?",
        "expect": [("httpx/_client.py", 1036)],
    },
    {
        "id": "click process_value usages",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "Where is process_value used, and what calls it?",
        "expect": [("src/click/core.py", 2802), ("src/click/core.py", 2977)],
    },
    {
        "id": "control: click custom ParamType",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "How do I write a custom parameter type in click? Which base class do I subclass, which methods "
                    "must I implement, and how should I report an invalid value? Point me to an existing type in the "
                    "code I can copy.",
        "expect": [("src/click/types.py", 65), ("src/click/types.py", 215)],
    },
    {
        "id": "control: ky retry decision",
        "user": "baseline", "repo": "ky", "workflow": "general",
        "question": "How does ky decide whether to retry a failed request?",
        "expect": [("source/core/Ky.ts", 708)],
    },
    # Review regressions: wording that must not exclude tests, pull root
    # manifests, skip importers, mislabel definitions, or reorder a file.
    {
        "id": "review: coverage wording keeps tests (express)",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "Is res.redirect covered by tests or does it ship without tests?",
        "expect": [("test/res.redirect.js", None), ("lib/response.js", 815)],
    },
    {
        "id": "review: coverage wording keeps tests (requests)",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": "Which helpers in requests utils are without test coverage?",
        "expect": [("tests/test_utils.py", None)],
    },
    {
        "id": "review: pytest ignore wording keeps tests",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "Why does pytest ignore tests in the testing folder?",
        "expect": [("tests/conftest.py", None)],
    },
    {
        "id": "review: help formatter is code, not tooling",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "How does the help formatter wrap long option descriptions?",
        "expect": [("src/click/formatting.py", 31)],
        "avoid": (r"(?:^|/)pyproject\.toml$", 0),
    },
    {
        "id": "review: logging formatter is code, not tooling",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "Where is the default logging formatter configured?",
        "expect": [("src/flask/logging.py", 54)],
        "avoid": (r"(?:^|/)pyproject\.toml$", 0),
    },
    {
        "id": "review: which modules import a named file",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Which modules import httpx/_client.py?",
        "expect": [("httpx/__init__.py", 4), ("httpx/_api.py", 6), ("httpx/_main.py", 17)],
    },
    {
        "id": "review: res.redirect definition, not var redirect",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "Where is res.redirect defined?",
        "expect": [("lib/response.js", 815)],
        "avoid": (r"^examples/", 0),
    },
    {
        "id": "review: Client.send, not AsyncClient.send",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Where is Client.send defined?",
        "expect": [("httpx/_client.py", 879)],
        "first": ("httpx/_client.py", 879),
        "absent": [("httpx/_client.py", 1594)],
    },
    {
        "id": "review: explain a named file starts at the top",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "Explain src/flask/app.py",
        "expect": [("src/flask/app.py", 1)],
        "first": ("src/flask/app.py", 1),
    },
    {
        "id": "review: imports at the top of a named file",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "What are the imports at the top of httpx/_client.py?",
        "expect": [("httpx/_client.py", 1)],
        "first": ("httpx/_client.py", 1),
    },
    # Round 2 (simulated customers): exhaustive usage, subclasses, change risk.
    {
        "id": "R2-05 httpx every timeout site",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Find every place that reads or applies the timeout configuration",
        "expect": [("httpx/_client.py", 212), ("httpx/_client.py", 254), ("httpx/_client.py", 259),
                   ("httpx/_client.py", 371), ("httpx/_client.py", 377), ("httpx/_client.py", 584),
                   ("httpx/_client.py", 591), ("httpx/_client.py", 910), ("httpx/_client.py", 1625)],
    },
    {
        "id": "R2-12 flask subclasses of Flask",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "Does anything subclass Flask or override make_response or finalize_request?",
        "expect": [("tests/test_subclassing.py", 7), ("tests/test_config.py", 202), ("tests/test_reqctx.py", 185),
                   ("tests/test_helpers.py", 69), ("tests/test_templating.py", 406)],
    },
    {
        "id": "R2-11 flask go/no-go docs for make_response",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "Give me a go/no-go risk summary for changing make_response in src/flask/app.py: what could break, "
                    "which tests cover it, and is it documented?",
        "expect": [("src/flask/app.py", 1267), ("docs/api.rst", 203), ("docs/quickstart.rst", 574)],
    },
    {
        "id": "review: trace is a term, not a stopword",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "How does the trace extension work in httpx?",
        "expect": [("httpx/_main.py", 492)],
    },
    # Round 4: what a named file imports, one hop, and where its packages come
    # from (targets checked against the indexed source: the import line, the
    # definition it loads, and the manifest line of an external package).
    {
        "id": "R4 express root index loads",
        "user": "sim-onboard", "repo": "express", "workflow": "onboarding",
        "question": "What does the root index.js file load?",
        "expect": [("index.js", 11), ("lib/express.js", 36)],
    },
    {
        "id": "R4 express lib/express.js loads",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "What does lib/express.js load and what does createApplication mix in?",
        "expect": [("lib/express.js", 19), ("lib/application.js", 59), ("package.json", 57)],
    },
    {
        "id": "R4 express routing lives where (missing path)",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "An old tutorial says routing lives in lib/router/index.js and lib/router/route.js. "
                    "Where does routing live in this version?",
        "expect": [("lib/application.js", 26), ("package.json", 57)],
    },
    {
        "id": "R4 express routing + index load",
        "user": "sim-onboard", "repo": "express", "workflow": "onboarding",
        "question": "Where is routing implemented, and what does index.js load?",
        "expect": [("index.js", 11), ("lib/express.js", 36), ("lib/application.js", 26)],
    },
    {
        "id": "R4 flask __init__ re-export",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "src/flask/__init__.py re-exports Flask; show me the class it re-exports.",
        "expect": [("src/flask/__init__.py", 2), ("src/flask/app.py", 108)],
    },
    {
        "id": "R4 click __init__ Command",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "What does src/click/__init__.py export, and where is the Command class it exports defined?",
        "expect": [("src/click/__init__.py", 11), ("src/click/core.py", 989)],
    },
    {
        "id": "R4 requests __init__ get",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": "Where is requests.get defined? src/requests/__init__.py imports it from somewhere.",
        "expect": [("src/requests/__init__.py", 171), ("src/requests/api.py", 74)],
    },
    {
        "id": "R4 requests api.request one hop",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": "In src/requests/api.py, what does request() call, and where is that defined?",
        "expect": [("src/requests/api.py", 71), ("src/requests/sessions.py", 395)],
    },
    {
        "id": "R4 httpx _api imports Client",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "What does httpx/_api.py import from _client.py, and where is that class defined?",
        "expect": [("httpx/_api.py", 6), ("httpx/_client.py", 594)],
    },
    {
        "id": "R4 ky index imports Ky",
        "user": "sim-admin", "repo": "ky-http", "workflow": "general",
        "question": "What does source/index.ts import from ./core/Ky.js, and where is it defined?",
        "expect": [("source/index.ts", 3), ("source/core/Ky.ts", 348)],
    },
    {
        "id": "R4 httpx __init__ imports from _client.py",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "What does httpx/__init__.py import from _client.py?",
        "expect": [("httpx/__init__.py", None), ("httpx/_client.py", 594)],
    },
    # Customer round 4 (held-out questions), now regression cases. Targets
    # were read from the indexed source of the simulation database.
    {
        "id": "R5 express application.js requires + View",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "What does lib/application.js require, and where is the view rendering helper it loads defined?",
        # var View = require('./view'); function View(...) { ... } (52-95); "router": "^2.2.0"
        "expect": [("lib/application.js", 18), ("lib/view.js", 52), ("lib/view.js", 95), ("package.json", 57)],
    },
    {
        "id": "R5 express response.js content-disposition and send",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "Which file does lib/response.js get its content-disposition and send helpers from?",
        "expect": [("lib/response.js", 15), ("lib/response.js", 31), ("package.json", 37), ("package.json", 58)],
    },
    {
        "id": "R5 flask helpers builds URLs with current_app",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "src/flask/helpers.py imports something to build URLs — what is it and where is it defined?",
        # from .globals import current_app; return current_app.url_for(; current_app: FlaskProxy = LocalProxy(
        "expect": [("src/flask/helpers.py", 19), ("src/flask/helpers.py", 244), ("src/flask/globals.py", 44)],
    },
    {
        "id": "R5 flask json imports _default from .provider",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "What does src/flask/json/__init__.py import from .provider, and where is that class defined?",
        "expect": [("src/flask/json/__init__.py", 7), ("src/flask/json/provider.py", 108)],
    },
    {
        "id": "R5 click decorators Option and Argument",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "src/click/decorators.py imports Option and Argument — where are they defined?",
        "expect": [("src/click/decorators.py", 8), ("src/click/decorators.py", 12),
                   ("src/click/core.py", 3057), ("src/click/core.py", 3894)],
    },
    {
        "id": "R5 requests adapters pool manager from urllib3",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": "Where does src/requests/adapters.py get its connection pool manager from?",
        # from urllib3.poolmanager import PoolManager, proxy_from_url; "urllib3>=1.26,<3",
        "expect": [("src/requests/adapters.py", 31), ("pyproject.toml", 21)],
    },
    {
        "id": "R5 ky Ky.ts imports from ../utils",
        "user": "sim-admin", "repo": "ky-http", "workflow": "general",
        "question": "What does source/core/Ky.ts import from ../utils, and where are those helpers defined?",
        # cancelBody, the merge helpers, normalizeRequestMethod, timeout, delay, isHTTPError.
        "expect": [("source/core/Ky.ts", 18), ("source/utils/body.ts", 15), ("source/utils/merge.ts", None),
                   ("source/utils/normalize.ts", 6), ("source/utils/timeout.ts", 11), ("source/utils/delay.ts", 9),
                   ("source/utils/type-guards.ts", 59)],
        # The ../errors imports the question did not ask about.
        "absent": [("source/errors/HTTPError.ts", 15)],
    },
    {
        "id": "R5 httpx default.py imports from httpcore and httpx",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "What does httpx/_transports/default.py import from httpcore and from inside httpx?",
        # import httpcore (lazy); "httpcore==1.*",; DEFAULT_LIMITS = Limits(...)
        "expect": [("httpx/_transports/default.py", 75), ("pyproject.toml", 32), ("httpx/_config.py", 247)],
    },
    {
        "id": "R5 express invented middleware paths (trap)",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "I think lib/middleware/init.js and lib/router/layer.js handle request setup — explain them.",
        # The router package is imported here and declared in the manifest.
        "expect": [("lib/application.js", 26), ("package.json", 57)],
    },
    {
        "id": "R5 requests invented fetch_all_pages (trap)",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": "In src/requests/sessions.py, where is the fetch_all_pages helper it imports defined?",
        # The import block (lines 9-59) shows it imports no such helper.
        "expect": [("src/requests/sessions.py", 9), ("src/requests/sessions.py", 59)],
    },
    {
        "id": "R5 httpx every importer of _models.py",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Which modules import httpx/_models.py?",
        "expect": [("httpx/__init__.py", 8), ("httpx/_api.py", 8), ("httpx/_auth.py", 12), ("httpx/_client.py", 29),
                   ("httpx/_config.py", 6), ("httpx/_exceptions.py", 40), ("httpx/_main.py", 19),
                   ("httpx/_transports/asgi.py", 5), ("httpx/_transports/base.py", 6),
                   ("httpx/_transports/default.py", 55), ("httpx/_transports/mock.py", 5),
                   ("httpx/_transports/wsgi.py", 8), ("httpx/_types.py", 27),
                   # class Request: / class Response: (the names they import)
                   ("httpx/_models.py", 382), ("httpx/_models.py", 515)],
    },
    # Customer round 5 (held-out questions), now regression cases. Targets
    # were read from the indexed source of the simulation database.
    {
        "id": "R6 express request.js Accept headers package",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "What does lib/request.js use to parse Accept headers, and where is that code?",
        # var accepts = require('accepts'); "accepts": "^2.0.0",; req.accepts = function(){
        "expect": [("lib/request.js", 16), ("package.json", 35), ("lib/request.js", 127)],
        # type-is (package.json:61) has nothing to do with Accept headers.
        "absent": [("package.json", 61)],
    },
    {
        "id": "R6 express utils.js ETag package",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "Where does lib/utils.js get its ETag generation from?",
        "expect": [("lib/utils.js", 17), ("package.json", 45), ("lib/utils.js", 249)],
    },
    {
        "id": "R6 express express.js static is a package",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "Is the static file serving code that lib/express.js exports part of this repository?",
        "expect": [("lib/express.js", 79), ("package.json", 59)],
    },
    {
        "id": "R6 flask cli.py builds on click",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "What does src/flask/cli.py use to build its command line interface, and where is that defined?",
        # import click; "click>=8.1.3",; class AppGroup(click.Group):; self.add_command(routes_command)
        "expect": [("src/flask/cli.py", 17), ("pyproject.toml", 25), ("src/flask/cli.py", 405),
                   ("src/flask/cli.py", 596)],
    },
    {
        "id": "R6 flask default session interface",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "Where is the session interface that the Flask app uses by default defined?",
        "expect": [("src/flask/sessions.py", 284), ("src/flask/app.py", 249)],
    },
    {
        "id": "R6 flask templating Environment base",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "Where does src/flask/templating.py get its Jinja Environment base class from?",
        "expect": [("src/flask/templating.py", 6), ("src/flask/templating.py", 36), ("pyproject.toml", 27)],
    },
    {
        "id": "R6 click core.py parameter type classes (module import)",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "Where are the parameter type classes that src/click/core.py imports defined?",
        # from . import types; class ParamType; class BoolParamType; class StringParamType; class IntRange
        # (core.py uses types.ParamType, types.BoolParamType, types.StringParamType, types.IntRange)
        "expect": [("src/click/core.py", 24), ("src/click/types.py", 65), ("src/click/types.py", 819),
                   ("src/click/types.py", 304), ("src/click/types.py", 744)],
    },
    {
        "id": "R6 click testing.py local imports",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "What does src/click/testing.py import from inside click, and where are those defined?",
        "expect": [("src/click/testing.py", 18), ("src/click/_compat.py", 176), ("src/click/core.py", 989)],
    },
    {
        "id": "R6 requests sessions.py default headers",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": "Where does src/requests/sessions.py get its default headers from?",
        "expect": [("src/requests/sessions.py", 50), ("src/requests/utils.py", 951), ("src/requests/sessions.py", 446)],
    },
    {
        "id": "R6 requests models.py every name from .exceptions",
        "user": "sim-maint", "repo": "requests", "workflow": "general",
        "question": "What does src/requests/models.py import from .exceptions and where are they defined?",
        # from .exceptions import (... 8 names ...), JSONDecodeError as ..., SSLError as ...: ten classes.
        "expect": [("src/requests/models.py", 57), ("src/requests/models.py", 68),
                   ("src/requests/exceptions.py", 130), ("src/requests/exceptions.py", 70),
                   ("src/requests/exceptions.py", 134), ("src/requests/exceptions.py", 66),
                   ("src/requests/exceptions.py", 38), ("src/requests/exceptions.py", 118),
                   ("src/requests/exceptions.py", 110), ("src/requests/exceptions.py", 138),
                   ("src/requests/exceptions.py", 42), ("src/requests/exceptions.py", 78)],
    },
    {
        "id": "R6 ky index.ts re-exported error classes",
        "user": "sim-admin", "repo": "ky-http", "workflow": "general",
        "question": "What does source/index.ts export, and where are the error classes it exports defined?",
        # export {KyError} from './errors/KyError.js' ... seven `export class` declarations.
        "expect": [("source/index.ts", 96), ("source/index.ts", 102), ("source/errors/KyError.ts", 8),
                   ("source/errors/HTTPError.ts", 15), ("source/errors/SchemaValidationError.ts", 25),
                   ("source/errors/NetworkError.ts", 11), ("source/errors/TimeoutError.ts", 7),
                   ("source/errors/ResponseSizeError.ts", 20), ("source/errors/ForceRetryError.ts", 11)],
    },
    {
        "id": "R6 httpx _client.py authentication imports",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "What does httpx/_client.py import for authentication, and where is BasicAuth defined?",
        "expect": [("httpx/_client.py", 13), ("httpx/_auth.py", 126)],
        # Off-topic provenance: the h2 manifest line, DEFAULT_LIMITS.
        "absent": [("pyproject.toml", 49), ("httpx/_config.py", 247)],
    },
    {
        "id": "R6 flask invented JsonSessionManager (trap)",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "In src/flask/app.py, where is the JsonSessionManager it imports defined?",
        # The session imports of app.py show there is no such import.
        "expect": [("src/flask/app.py", 44), ("src/flask/app.py", 45)],
    },
    {
        "id": "R6 express invented lib/router/index.js (trap)",
        "user": "sim-onboard", "repo": "express", "workflow": "general",
        "question": "Explain the handle function in lib/router/index.js.",
        "expect": [("lib/application.js", 26), ("package.json", 57)],
    },
    {
        "id": "R6 httpx _client.py does not import requests (trap)",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Where does httpx/_client.py import requests from?",
        "expect": [("httpx/_client.py", 1), ("httpx/_client.py", 50)],
    },
    {
        "id": "R6 httpx explain _config.py",
        "user": "sim-dev", "repo": "httpx", "workflow": "general",
        "question": "Explain httpx/_config.py",
        "expect": [("httpx/_config.py", 1), ("httpx/_config.py", 72), ("httpx/_config.py", 159), ("httpx/_config.py", 201)],
        "first": ("httpx/_config.py", 1),
    },
    {
        "id": "R6 click every call of make_context",
        "user": "sim-first", "repo": "click", "workflow": "general",
        "question": "Find every place that calls make_context.",
        "expect": [("src/click/core.py", 1591), ("src/click/core.py", 2084), ("src/click/core.py", 2104),
                   ("src/click/shell_completion.py", 711), ("src/click/shell_completion.py", 724),
                   ("src/click/shell_completion.py", 738), ("tests/test_basic.py", 136),
                   ("tests/test_custom_classes.py", 16)],
    },
    {
        "id": "R6 flask rename SecureCookieSessionInterface",
        "user": "sim-lead", "repo": "flask", "workflow": "general",
        "question": "What would break if I rename SecureCookieSessionInterface?",
        # class ...; from .sessions import ...; from flask.sessions import ... (a test); the test subclass.
        "expect": [("src/flask/sessions.py", 284), ("src/flask/app.py", 44), ("tests/test_reqctx.py", 10),
                   ("tests/test_reqctx.py", 204)],
    },
]

# Off-script guard set (review 2). "G ord" cases are ordinary questions
# about a named file that are not about imports: their targets are the
# file's own sections that answer them, and they must never lose a target
# against the base commit e3dec3f (before the provenance word lists).
# ``no_followed`` cases also fail when imports are followed (an imported
# definition, an import map, a manifest line or an importer window): nothing
# in the question or the file's code names asks for them. The two "from the
# environment" questions may follow: the files have code names for it. "G imp"
# cases are import questions worded unlike R4-R6. None of these questions
# shaped the heuristics; every target line was read from the indexed code.
GUARD_CASES = [
    {"id": "G ord express res.json", "user": "sim-onboard", "repo": "express", "no_followed": True, "workflow": "general",
     "question": "Explain how lib/response.js sends a JSON response.",
     "expect": [("lib/response.js", 236), ("lib/response.js", 126)]},  # res.json, res.send
    {"id": "G ord express sendFile errors", "user": "sim-onboard", "repo": "express", "no_followed": True, "workflow": "general",
     "question": "How does lib/response.js handle errors when sending a file?",
     "expect": [("lib/response.js", 375), ("lib/response.js", 410), ("lib/response.js", 949)]},
    {"id": "G ord express what does redirect do", "user": "sim-onboard", "repo": "express", "no_followed": True, "workflow": "general",
     "question": "What does redirect do in lib/response.js?",
     "expect": [("lib/response.js", 815)]},
    {"id": "G ord express port from the environment", "user": "sim-onboard", "repo": "express", "no_followed": True, "workflow": "general",
     "question": "Does lib/application.js take the port from the environment?",
     "expect": [("lib/application.js", 598), ("lib/application.js", 91)]},  # app.listen, NODE_ENV
    {"id": "G ord express attachment headers", "user": "sim-onboard", "repo": "express", "no_followed": True, "workflow": "general",
     "question": "Which headers does lib/response.js set for file attachments?",
     "expect": [("lib/response.js", 609)]},
    {"id": "G ord express reading headers", "user": "sim-onboard", "repo": "express", "no_followed": True, "workflow": "general",
     "question": "What does lib/request.js do to read request headers?",
     "expect": [("lib/request.js", 64)]},
    {"id": "G ord flask error handlers", "user": "sim-lead", "repo": "flask", "no_followed": True, "workflow": "general",
     "question": "Summarize the error handlers in src/flask/app.py",
     "expect": [("src/flask/app.py", 841), ("src/flask/app.py", 880), ("src/flask/app.py", 916)]},
    {"id": "G ord flask two exception handlers", "user": "sim-lead", "repo": "flask", "no_followed": True, "workflow": "general",
     "question": "Why does src/flask/app.py have both handle_http_exception and handle_user_exception?",
     "expect": [("src/flask/app.py", 841), ("src/flask/app.py", 880)]},
    {"id": "G ord flask config from environment", "user": "sim-lead", "repo": "flask", "no_followed": True, "workflow": "general",
     "question": "How does src/flask/config.py load configuration from environment variables?",
     "expect": [("src/flask/config.py", 102), ("src/flask/config.py", 126)]},  # from_envvar, from_prefixed_env
    {"id": "G ord flask what does get_root_path do", "user": "sim-lead", "repo": "flask", "no_followed": True, "workflow": "general",
     "question": "What does get_root_path do in src/flask/helpers.py?",
     "expect": [("src/flask/helpers.py", 587)]},
    {"id": "G ord flask file-sending helpers", "user": "sim-lead", "repo": "flask", "no_followed": True, "workflow": "general",
     "question": "Which helpers in src/flask/helpers.py deal with sending files?",
     "expect": [("src/flask/helpers.py", 417), ("src/flask/helpers.py", 543)]},
    {"id": "G ord click hidden prompt", "user": "sim-first", "repo": "click", "no_followed": True, "workflow": "general",
     "question": "How does src/click/termui.py prompt for a password without echoing it?",
     "expect": [("src/click/termui.py", 236), ("src/click/termui.py", 79)]},
    {"id": "G ord click explain exception classes", "user": "sim-first", "repo": "click", "no_followed": True, "workflow": "general",
     "question": "Explain the classes in src/click/exceptions.py",
     "expect": [("src/click/exceptions.py", 35), ("src/click/exceptions.py", 68), ("src/click/exceptions.py", 114)]},
    {"id": "G ord click what does echo do", "user": "sim-first", "repo": "click", "no_followed": True, "workflow": "general",
     "question": "What does echo do in src/click/utils.py?",
     "expect": [("src/click/utils.py", 240)]},
    {"id": "G ord click integer conversion", "user": "sim-first", "repo": "click", "no_followed": True, "workflow": "general",
     "question": "How does src/click/types.py convert values to integers?",
     "expect": [("src/click/types.py", 736), ("src/click/types.py", 593)]},
    {"id": "G ord click refactor file helpers", "user": "sim-first", "repo": "click", "no_followed": True, "workflow": "editing",
     "question": "Refactor the helpers in src/click/utils.py that open files.",
     "expect": [("src/click/utils.py", 381)]},
    {"id": "G ord requests redirects", "user": "sim-maint", "repo": "requests", "no_followed": True, "workflow": "general",
     "question": "How does src/requests/sessions.py handle redirects?",
     "expect": [("src/requests/sessions.py", 186), ("src/requests/sessions.py", 134)]},
    {"id": "G ord requests header validation", "user": "sim-maint", "repo": "requests", "no_followed": True, "workflow": "general",
     "question": "Which headers does src/requests/models.py validate, and how?",
     "expect": [("src/requests/models.py", 565)]},
    {"id": "G ord requests two timeout exception types", "user": "sim-maint", "repo": "requests", "no_followed": True, "workflow": "general",
     "question": "Why are there two timeout exception types in src/requests/exceptions.py?",
     "expect": [("src/requests/exceptions.py", 91), ("src/requests/exceptions.py", 98)]},
    {"id": "G ord requests proxies from the environment", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Where does src/requests/utils.py get proxy settings from the environment?",
     "expect": [("src/requests/utils.py", 873)]},
    {"id": "G ord ky handle errors", "user": "sim-admin", "repo": "ky-http", "no_followed": True, "workflow": "general",
     "question": "How does source/core/Ky.ts handle errors?",
     "expect": [("source/core/Ky.ts", 783)]},
    {"id": "G ord ky retry logic", "user": "sim-admin", "repo": "ky-http", "no_followed": True, "workflow": "general",
     "question": "Explain the retry logic in source/core/Ky.ts",
     "expect": [("source/core/Ky.ts", 1117), ("source/core/Ky.ts", 1125), ("source/core/Ky.ts", 688)]},
    {"id": "G ord httpx headers require encoding", "user": "sim-dev", "repo": "httpx", "no_followed": True, "workflow": "general",
     "question": "Which headers require encoding in httpx/_models.py?",
     "expect": [("httpx/_models.py", 139), ("httpx/_models.py", 74), ("httpx/_models.py", 167)]},
    {"id": "G ord httpx SSL context", "user": "sim-dev", "repo": "httpx", "no_followed": True, "workflow": "general",
     "question": "How does httpx/_config.py build an SSL context?",
     "expect": [("httpx/_config.py", 23)]},
    {"id": "G ord httpx proxies from the environment", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "Does httpx/_client.py take proxy settings from the environment?",
     "expect": [("httpx/_client.py", 239)]},
    {"id": "G ord httpx authentication classes", "user": "sim-dev", "repo": "httpx", "no_followed": True, "workflow": "general",
     "question": "Summarize the authentication classes in httpx/_auth.py",
     "expect": [("httpx/_auth.py", 22), ("httpx/_auth.py", 126), ("httpx/_auth.py", 175)]},
    {"id": "G imp express own modules pulled in", "user": "sim-onboard", "repo": "express", "workflow": "general",
     "question": "Which of this repository's own modules does lib/express.js pull in, and what do they export?",
     "expect": [("lib/express.js", 18), ("lib/application.js", 40), ("lib/request.js", 30), ("lib/response.js", 43)]},
    {"id": "G imp flask re-exported classes implemented", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "Where are Flask, Config and Blueprint, as re-exported by src/flask/__init__.py, actually implemented?",
     "expect": [("src/flask/__init__.py", 2), ("src/flask/app.py", 108), ("src/flask/config.py", 50),
                ("src/flask/blueprints.py", 18)]},
    {"id": "G imp click decorators dependencies", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "Which modules does src/click/decorators.py depend on, and where are the classes it gets from them defined?",
     "expect": [("src/click/decorators.py", 8), ("src/click/core.py", 989), ("src/click/core.py", 3057)]},
    {"id": "G imp requests api.py imports traced", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Follow src/requests/api.py's imports to the code they point at.",
     "expect": [("src/requests/api.py", 15), ("src/requests/sessions.py", 395), ("src/requests/models.py", 732)]},
    {"id": "G imp ky index implementations", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "Show me the implementations behind what source/index.ts imports.",
     "expect": [("source/index.ts", 3), ("source/core/Ky.ts", 348), ("source/utils/merge.ts", 63)]},
    {"id": "G imp httpx _api.py dependencies", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "List the files httpx/_api.py depends on and the definitions it takes from them.",
     "expect": [("httpx/_api.py", 6), ("httpx/_client.py", 594), ("httpx/_config.py", 246), ("httpx/_models.py", 515)]},
    {"id": "G imp flask Request repo or dependency", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "Is the Request class that src/flask/app.py uses defined in this repository or in a dependency?",
     "expect": [("src/flask/app.py", 52), ("src/flask/wrappers.py", 18)]},
    {"id": "G imp requests adapters third-party packages", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Which third-party packages does src/requests/adapters.py rely on, and where are they declared?",
     "expect": [("src/requests/adapters.py", 31), ("pyproject.toml", 21)]},
    {"id": "G imp click core.py helpers from utils", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "Which helpers does src/click/core.py bring in from its utils module?",
     "expect": [("src/click/core.py", 48), ("src/click/utils.py", 240)]},
]
# Round 6 of the simulated customer (12 given and 8 self-written questions,
# asked before these cases existed): what each answer needed, verified in
# the sim database. ``generated`` lists text a generated evidence block the
# model sees (an import map, a folder listing) must contain; each counts as
# a target. Ordinary questions also fail on unjustified import following.
R7_CASES = [
    {"id": "R7 express response.js MIME lookup package", "user": "sim-onboard", "repo": "express", "workflow": "general",
     "question": "Where does lib/response.js get its MIME type lookup from?",
     "expect": [("lib/response.js", 22), ("package.json", 50)]},
    {"id": "R7 express view.js requires incl. dynamic require", "user": "sim-onboard", "repo": "express",
     "workflow": "general",
     "question": "What does lib/view.js require from Node itself and from npm packages?",
     "expect": [("lib/view.js", 16), ("lib/view.js", 18), ("package.json", 41), ("lib/view.js", 81)],
     "generated": ["`require(mod)` -> dynamic import (target not resolvable statically)", "node:path", "node:fs"]},
    {"id": "R7 flask Blueprint class whole", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "Where is the Blueprint class that src/flask/__init__.py exports defined?",
     "expect": [("src/flask/__init__.py", 3), ("src/flask/blueprints.py", 18), ("src/flask/blueprints.py", 104),
                ("src/flask/blueprints.py", 128)]},
    {"id": "R7 flask ctx.py from .globals", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "What does src/flask/ctx.py import from .globals, and what are those objects?",
     "expect": [("src/flask/ctx.py", 12), ("src/flask/globals.py", 40)]},
    {"id": "R7 click termui echo whole", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "Where does src/click/termui.py get its echo function from?",
     "expect": [("src/click/termui.py", 25), ("src/click/utils.py", 240), ("src/click/utils.py", 333)]},
    {"id": "R7 requests auth.py from ._internal_utils", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "What does src/requests/auth.py import from ._internal_utils and where is it defined?",
     "expect": [("src/requests/auth.py", 19), ("src/requests/_internal_utils.py", 26),
                ("src/requests/_internal_utils.py", 36)]},
    {"id": "R7 httpx default.py exception classes", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "Which exception classes does httpx/_transports/default.py map httpcore errors to, and where are "
                 "they defined?",
     "expect": [("httpx/_transports/default.py", 39), ("httpx/_transports/default.py", 95), ("httpx/_exceptions.py", 132),
                ("httpx/_exceptions.py", 140), ("httpx/_exceptions.py", 175), ("httpx/_exceptions.py", 232),
                ("pyproject.toml", 32)]},
    {"id": "R7 ord flask sessions signing", "user": "sim-lead", "repo": "flask", "no_followed": True, "workflow": "general",
     "question": "How does src/flask/sessions.py sign the session cookie?",
     "expect": [("src/flask/sessions.py", 303), ("src/flask/sessions.py", 313)]},
    {"id": "R7 ord httpx _urls builds a URL", "user": "sim-dev", "repo": "httpx", "no_followed": True, "workflow": "general",
     "question": "Explain how httpx/_urls.py builds a URL from its parts.",
     "expect": [("httpx/_urls.py", 77), ("httpx/_urls.py", 117)]},
    {"id": "R7 ord express sendFile fails", "user": "sim-onboard", "repo": "express", "no_followed": True,
     "workflow": "general",
     "question": "What happens in lib/response.js when sendFile fails?",
     "expect": [("lib/response.js", 375), ("lib/response.js", 410), ("lib/response.js", 413)]},
    {"id": "R7 click invented AsyncCommand import (trap)", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "In src/click/core.py, where is the AsyncCommand class it imports defined?",
     "expect": [("src/click/core.py", None)],
     "generated": ["src/click/formatting.py", "src/click/globals.py", "src/click/parser.py", "src/click/termui.py",
                   "src/click/utils.py", "src/click/shell_completion.py"]},
    {"id": "R7 express invented lib/express/router.js (trap)", "user": "sim-onboard", "repo": "express",
     "workflow": "general",
     "question": "Explain lib/express/router.js.",
     "expect": [("lib/application.js", 26), ("package.json", 57)]},
    {"id": "R7 ky Ky.ts pulls in timeout (unusual wording)", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "source/core/Ky.ts pulls in `timeout` as a default import - chase it down: which file actually "
                 "implements it, and what does it do to the AbortController?",
     "expect": [("source/core/Ky.ts", 34), ("source/utils/timeout.ts", 11), ("source/utils/timeout.ts", 25),
                ("source/utils/timeout.ts", 44)]},
    {"id": "R7 ky timeout function defined (re-ask)", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "Where is the timeout function that source/core/Ky.ts imports defined?",
     "expect": [("source/utils/timeout.ts", 11), ("source/utils/timeout.ts", 44)]},
    {"id": "R7 requests adapters urllib3 range", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Which bits of src/requests/adapters.py are borrowed from urllib3, and what urllib3 version range does "
                 "the project accept?",
     "expect": [("src/requests/adapters.py", 17), ("src/requests/adapters.py", 34), ("pyproject.toml", 21)]},
    {"id": "R7 httpx get_environment_proxies", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "httpx/_client.py leans on get_environment_proxies for env proxy support - which module is that pulled "
                 "in from, and what does the helper itself read?",
     "expect": [("httpx/_client.py", 49), ("httpx/_utils.py", 30), ("httpx/_utils.py", 76)]},
    {"id": "R7 ord click parser bare --", "user": "sim-first", "repo": "click", "no_followed": True, "workflow": "general",
     "question": "Walk me through what src/click/parser.py does when it hits a bare `--` on the command line.",
     "expect": [("src/click/parser.py", 333)]},
    {"id": "R7 ord flask send_file wrapper", "user": "sim-lead", "repo": "flask", "no_followed": True, "workflow": "general",
     "question": "I want to refactor send_file in src/flask/helpers.py - what does Flask's wrapper actually do before "
                 "it hands off?",
     "expect": [("src/flask/helpers.py", 402), ("src/flask/helpers.py", 528)]},
    {"id": "R7 ord ky delay abort", "user": "sim-admin", "repo": "ky-http", "no_followed": True, "workflow": "general",
     "question": "What happens in source/utils/delay.ts if the abort signal fires while it's waiting?",
     "expect": [("source/utils/delay.ts", 15), ("source/utils/delay.ts", 19)]},
    {"id": "R7 requests invented RetryPolicy (trap)", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Where does src/requests/sessions.py import its RetryPolicy class from?",
     "expect": [("src/requests/sessions.py", None)]},
    {"id": "R7 httpx invented _transports/http3.py (trap)", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "What does httpx/_transports/http3.py do, and which QUIC package does it depend on?",
     "expect": [],
     "generated": ["httpx/_transports/default.py", "httpx/_transports/mock.py", "httpx/_transports/wsgi.py"]},
]
# Round 7 of the simulated customer (all 20 questions written by the tester,
# blind to these cases): the targets each answer needed, verified line by
# line in the sim database. Ordinary questions ("R8 ord") also fail on
# unjustified import following.
R8_CASES = [
    {"id": "R8 express compileETag and Router provenance", "user": "sim-onboard", "repo": "express", "workflow": "general",
     "question": "In lib/application.js, where do `compileETag` and `Router` come from?",
     "expect": [("lib/application.js", 21), ("lib/utils.js", 130), ("lib/application.js", 26), ("package.json", 57)]},
    {"id": "R8 flask bare __init__.py re-exports", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "flask's __init__.py re-exports Blueprint and jsonify. where are they actually defined?",
     "expect": [("src/flask/__init__.py", 3), ("src/flask/blueprints.py", 18), ("src/flask/__init__.py", 23),
                ("src/flask/json/__init__.py", 138)],
     "avoid": (r"^(?:examples|tests)/", 0)},
    {"id": "R8 flask scaffold ..helpers ..templating", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "What does src/flask/sansio/scaffold.py pull in from ..helpers and ..templating, and is cached_property "
                 "flask code or a dependency?",
     "expect": [("src/flask/sansio/scaffold.py", 18), ("src/flask/helpers.py", 587), ("src/flask/sansio/scaffold.py", 19),
                ("src/flask/templating.py", 21), ("src/flask/sansio/scaffold.py", 15), ("pyproject.toml", 29)]},
    {"id": "R8 click termui isatty strip_ansi", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "where are isatty and strip_ansi that termui.py imports actually defined",
     "expect": [("src/click/termui.py", 16), ("src/click/termui.py", 17), ("src/click/_compat.py", 540),
                ("src/click/_compat.py", 491)]},
    {"id": "R8 requests cookielib alias and HTTPAdapter", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "sessions.py imports `cookielib` from `.compat` -- what is that really, and where is `HTTPAdapter` defined?",
     "expect": [("src/requests/sessions.py", 23), ("src/requests/compat.py", 83), ("src/requests/sessions.py", 21),
                ("src/requests/adapters.py", 158)]},
    {"id": "R8 requests Retry and PoolManager from urllib3", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "is the Retry thing in adapters.py something requests implements itself or a dependency? same for "
                 "PoolManager",
     "expect": [("src/requests/adapters.py", 34), ("src/requests/adapters.py", 31), ("pyproject.toml", 21)]},
    {"id": "R8 ky index.ts HTTPError and isHTTPError", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "source/index.ts re-exports `HTTPError` and `isHTTPError` -- where are those defined?",
     "expect": [("source/index.ts", 97), ("source/errors/HTTPError.ts", 15), ("source/index.ts", 105),
                ("source/utils/type-guards.ts", 59)]},
    {"id": "R8 httpx star import __all__", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "httpx/__init__.py does `from ._api import *` - which names does that pull in and where is httpx.get "
                 "actually implemented?",
     "expect": [("httpx/__init__.py", 2), ("httpx/_api.py", 26), ("httpx/_api.py", 36), ("httpx/_api.py", 174)],
     "generated": ["exactly the 9 names of `__all__` at httpx/_api.py:26-36"]},
    {"id": "R8 ord express sendFile relative path", "user": "sim-onboard", "repo": "express", "no_followed": True,
     "workflow": "general",
     "question": "What happens when I call res.sendFile in lib/response.js with a relative path and no root option?",
     "expect": [("lib/response.js", 396), ("lib/response.js", 397)]},
    {"id": "R8 ord flask AppContext thread-safe", "user": "sim-lead", "repo": "flask", "no_followed": True,
     "workflow": "general",
     "question": "Is pushing and popping an AppContext in src/flask/ctx.py thread-safe?",
     "expect": [("src/flask/ctx.py", 433), ("src/flask/ctx.py", 498), ("src/flask/ctx.py", 428), ("src/flask/ctx.py", 481)]},
    {"id": "R8 ord click required option missing", "user": "sim-first", "repo": "click", "no_followed": True,
     "workflow": "general",
     "question": "In src/click/core.py, what happens when a required option is not given on the command line?",
     "expect": [("src/click/core.py", 2827), ("src/click/core.py", 2784)]},
    {"id": "R8 ord requests rebuild_auth", "user": "sim-maint", "repo": "requests", "no_followed": True,
     "workflow": "general",
     "question": "Why does rebuild_auth in src/requests/sessions.py drop the Authorization header on some redirects?",
     "expect": [("src/requests/sessions.py", 324), ("src/requests/sessions.py", 154)]},
    {"id": "R8 ord httpx refactor redirects", "user": "sim-dev", "repo": "httpx", "no_followed": True, "workflow": "general",
     "question": "How would I refactor _send_handling_redirects in httpx/_client.py so the sync and async versions share "
                 "more code?",
     "expect": [("httpx/_client.py", 964), ("httpx/_client.py", 1679), ("httpx/_client.py", 988),
                ("httpx/_client.py", 475)]},
    {"id": "R8 flask invented sansio/routing.py (trap)", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "What does src/flask/sansio/routing.py do?",
     "expect": [],
     "generated": ["src/flask/sansio/app.py", "src/flask/sansio/blueprints.py", "src/flask/sansio/scaffold.py"]},
    {"id": "R8 requests invented merge_hooks_safely (trap)", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Where is `merge_hooks_safely`, which src/requests/sessions.py imports from .hooks, defined?",
     "expect": [("src/requests/sessions.py", 36), ("src/requests/hooks.py", 25), ("src/requests/hooks.py", 32)]},
    {"id": "R8 ky invented p-retry (trap)", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "Which version of the p-retry package does source/core/Ky.ts use for its backoff?",
     "expect": [("source/core/Ky.ts", 35)]},
    {"id": "R8 ky where is retry implemented", "user": "sim-admin", "repo": "ky-http", "no_followed": True,
     "workflow": "general",
     "question": "where is retry implemented and how is the delay between attempts computed?",
     "expect": [("source/core/Ky.ts", 1117), ("source/core/Ky.ts", 1125), ("source/core/Ky.ts", 688),
                ("source/core/Ky.ts", 665)]},
    {"id": "R8 express X-Powered-By in library code", "user": "sim-onboard", "repo": "express", "no_followed": True,
     "workflow": "general",
     "question": "Find every place in the library code (not tests) that sets or toggles the X-Powered-By header",
     "expect": [("lib/application.js", 94), ("lib/application.js", 161)]},
    {"id": "R8 requests to_key_val_list change risk", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Go or no-go: I want to make to_key_val_list reject dicts and only accept lists of tuples. What would break?",
     "expect": [("src/requests/models.py", 167), ("src/requests/models.py", 200), ("src/requests/sessions.py", 96),
                ("tests/test_utils.py", 190)]},
    {"id": "R8 requests edit to_native_string docstring", "user": "sim-maint", "repo": "requests", "workflow": "editing",
     "question": "Add a docstring to `to_native_string` in src/requests/_internal_utils.py",
     "expect": [("src/requests/_internal_utils.py", 26)]},
]
# Guard set G2 (third independent review): 44 ordinary questions written
# by a reviewer who had not seen the other cases, targets verified in the sim
# database (N3's second target moved from the res.download docblock at 420 to
# sendFile's error branch at 410; M1/M3 name a missing file, so the folder
# listing must name the real file; M2's lib/router/index.js does not exist,
# so the require('router') line and its manifest line are the targets).
# Scored as the rank of each target among the sources the model sees;
# ``base`` is that rank at caeedab (None = not shown). A target shown at the
# base must stay shown; rank changes are printed.
G2_CASES = [
    {"id": "G2 E1 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [1, 3],
     "question": "How does express pick and load the template engine when rendering a view?",
     "expect": [("lib/view.js", 81), ("lib/application.js", 522)]},
    {"id": "G2 E2 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [0],
     "question": "Which tests cover res.sendFile?",
     "expect": [("test/res.sendFile.js", None)]},
    {"id": "G2 E3 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [3, 2],
     "question": "Where is the trust proxy setting compiled into a function?",
     "expect": [("lib/utils.js", 194), ("lib/application.js", 371)]},
    {"id": "G2 E4 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [None],
     "question": "How is req.ip tested?",
     "expect": [("test/req.ip.js", None)]},
    {"id": "G2 F1 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0],
     "question": "How does Flask turn an HTTPException into a response?",
     "expect": [("src/flask/app.py", 841)]},
    {"id": "G2 F2 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [3],
     "question": "Where is the secret key used to sign the session cookie?",
     "expect": [("src/flask/sessions.py", 303)]},
    {"id": "G2 F3 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [2],
     "question": "How is session_transaction tested?",
     "expect": [("tests/test_testing.py", 157)]},
    {"id": "G2 F4 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [None],
     "question": "How do I run a Flask app with gunicorn in production?",
     "expect": [("docs/deploying/gunicorn.rst", None)]},
    {"id": "G2 F5 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0],
     "question": "How does flask send a file to the client?",
     "expect": [("src/flask/helpers.py", 417)]},
    {"id": "G2 C1 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [1],
     "question": "How do I get the current context from inside a command?",
     "expect": [("src/click/globals.py", 20)]},
    {"id": "G2 C2 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [0],
     "question": "How does click decide the width for wrapping help text?",
     "expect": [("src/click/formatting.py", 141)]},
    {"id": "G2 C3 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [0],
     "question": "How does the help option get added to a command?",
     "expect": [("src/click/core.py", 1222)]},
    {"id": "G2 C4 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [1],
     "question": "Where are option prompts documented?",
     "expect": [("docs/prompts.md", None)]},
    {"id": "G2 R1 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [1, 1],
     "question": "How does requests decide whether to strip the Authorization header on a redirect?",
     "expect": [("src/requests/sessions.py", 154), ("src/requests/sessions.py", 309)]},
    {"id": "G2 R2 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [12, 23],
     "question": "Where are proxies read from environment variables?",
     "expect": [("src/requests/utils.py", 873), ("src/requests/sessions.py", 831)]},
    {"id": "G2 R3 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [3],
     "question": "Which tests cover should_strip_auth?",
     "expect": [("tests/test_requests.py", 1940)]},
    {"id": "G2 R4 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [0],
     "question": "How does the HTTPAdapter configure retries?",
     "expect": [("src/requests/adapters.py", 211)]},
    {"id": "G2 K1 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [None],
     "question": "How are beforeRequest hooks run?",
     "expect": [("source/core/Ky.ts", 1042)]},
    {"id": "G2 K2 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [2],
     "question": "Which tests cover hooks?",
     "expect": [("test/hooks.ts", None)]},
    {"id": "G2 H1 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [None, 0],
     "question": "How does httpx follow redirects?",
     "expect": [("httpx/_client.py", 475), ("httpx/_client.py", 964)]},
    {"id": "G2 H2 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [1, None],
     "question": "What are the default timeouts and where are they configured?",
     "expect": [("httpx/_config.py", 72), ("httpx/_config.py", 246)]},
    {"id": "G2 H3 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [0],
     "question": "How are multipart file uploads encoded?",
     "expect": [("httpx/_multipart.py", None)]},
    {"id": "G2 H4 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [0],
     "question": "How do I set timeouts according to the docs?",
     "expect": [("docs/advanced/timeouts.md", None)]},
    {"id": "G2 V1 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0],
     "question": "How is the app context pushed?",
     "expect": [("src/flask/ctx.py", 416)]},
    {"id": "G2 V2 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [3],
     "question": "How does Flask run teardown functions after a request?",
     "expect": [("src/flask/app.py", 1471)]},
    {"id": "G2 V3 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0],
     "question": "How do I register an error handler for the whole app?",
     "expect": [("src/flask/sansio/scaffold.py", 650)]},
    {"id": "G2 V4 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [None],
     "question": "How do I get a parameter's value from an environment variable?",
     "expect": [("src/click/core.py", 2868)]},
    {"id": "G2 V5 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [0],
     "question": "How do I get the encoding of a response?",
     "expect": [("src/requests/models.py", 897)]},
    {"id": "G2 V6 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [0],
     "question": "How does res.send set the Content-Type header?",
     "expect": [("lib/response.js", 126)]},
    {"id": "G2 V7 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [2],
     "question": "How do I get the response text?",
     "expect": [("httpx/_models.py", 642)]},
    {"id": "G2 V8 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [1],
     "question": "How does app.use mount a sub app?",
     "expect": [("lib/application.js", 190)]},
    {"id": "G2 V9 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [4],
     "question": "How does click handle the version option?",
     "expect": [("src/click/decorators.py", None)]},
    {"id": "G2 V10 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [2, 0],
     "question": "How does requests handle cookies on a session?",
     "expect": [("src/requests/sessions.py", None), ("src/requests/cookies.py", None)]},
    {"id": "G2 D1 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [4],
     "question": "What is the recommended project layout for a larger Flask application?",
     "expect": [("docs/patterns/packages.rst", None)]},
    {"id": "G2 D2 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [None],
     "question": "Where is the CliRunner pytest helper used by the test suite defined?",
     "expect": [("tests/conftest.py", 7)]},
    {"id": "G2 D3 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [None],
     "question": "What changed in the 0.28.0 release?",
     "expect": [("CHANGELOG.md", 21)]},
    {"id": "G2 D4 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [6],
     "question": "Which version removed app.del and what replaced it?",
     "expect": [("History.md", None)]},
    {"id": "G2 D5 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [0],
     "question": "How do I verify SSL with a custom CA bundle?",
     "expect": [("src/requests/adapters.py", None)]},
    {"id": "G2 D6 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [4],
     "question": "How do the pytest fixtures create the app for each test?",
     "expect": [("tests/conftest.py", None)]},
    {"id": "G2 B1 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0],
     "question": "How does the blog blueprint in __init__.py get registered?",
     "expect": [("examples/tutorial/flaskr/__init__.py", None)]},
    {"id": "G2 B2 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [2],
     "question": "How does the app factory in __init__.py work?",
     "expect": [("examples/tutorial/flaskr/__init__.py", None)]},
    {"id": "G2 N1 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0, 0],
     "question": "In src/flask/app.py, how does `full_dispatch_request` work?",
     "expect": [("src/flask/app.py", 1023), ("src/flask/app.py", 1060)]},
    {"id": "G2 N2 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [0, 0],
     "question": "Explain `Session.request` in src/requests/sessions.py step by step",
     "expect": [("src/requests/sessions.py", 557), ("src/requests/sessions.py", 620)]},
    {"id": "G2 N3 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [0, 0],
     "question": "In lib/response.js, how does `res.sendFile` handle errors?",
     "expect": [("lib/response.js", 375), ("lib/response.js", 410)]},
    {"id": "G2 N4 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [0, 0],
     "question": "In httpx/_client.py, how does `send` use `follow_redirects`?",
     "expect": [("httpx/_client.py", 879), ("httpx/_client.py", 920)]},
    {"id": "G2 N5 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [0, 0],
     "question": "In src/click/core.py how does `Group.invoke` resolve the subcommand?",
     "expect": [("src/click/core.py", 2052), ("src/click/core.py", 2080)]},
    {"id": "G2 M1 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [None],
     "question": "What does httpx/_transports/http3.py do?",
     "expect": [],
     "generated": ["httpx/_transports/default.py"]},
    {"id": "G2 M2 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [0, 2],
     "question": "Explain lib/router/index.js",
     "expect": [("lib/application.js", 26), ("package.json", 57)]},
    {"id": "G2 M3 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [None],
     "question": "What does src/flask/aplication.py define?",
     "expect": [],
     "generated": ["Directory listing for src/flask/"]},
]
# Round 8 of the simulated customer (25 harder self-written questions, blind
# to these cases): targets verified line by line in the sim database. "R9 ord"
# cases also fail on unjustified import following.
R9_CASES = [
    {"id": "R9 A1 express boot.js require('../../..') re-export hop", "user": "sim-onboard", "repo": "express",
     "workflow": "general",
     "question": "In examples/mvc/lib/boot.js, what does require('../../..') actually resolve to, and where is the "
                 "function it hands back defined?",
     "expect": [("examples/mvc/lib/boot.js", 7), ("index.js", 11), ("lib/express.js", 36)]},
    {"id": "R9 A2 express application.js four utils names", "user": "sim-onboard", "repo": "express",
     "workflow": "general",
     "question": "Where do `methods`, `compileETag`, `compileQueryParser` and `compileTrust` that lib/application.js "
                 "pulls in actually come from?",
     "expect": [("lib/application.js", 20), ("lib/application.js", 23), ("lib/utils.js", 29), ("lib/utils.js", 130),
                ("lib/utils.js", 162), ("lib/utils.js", 194)]},
    {"id": "R9 A3 flask sessions.py packages vs local", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "which of the imports at the top of flask's sessions.py are third-party packages vs flask's own code? "
                 "where is TaggedJSONSerializer defined?",
     "expect": [("src/flask/sessions.py", 10), ("src/flask/sessions.py", 12), ("src/flask/sessions.py", 14),
                ("src/flask/json/tag.py", 219), ("pyproject.toml", 26), ("pyproject.toml", 29)]},
    {"id": "R9 A4 flask bare __init__.py by content", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "In the `__init__.py` that defines flask's `dumps` and `jsonify`, where do `_default` and "
                 "`current_app` come from?",
     "expect": [("src/flask/json/__init__.py", 6), ("src/flask/json/__init__.py", 7), ("src/flask/json/provider.py", 108),
                ("src/flask/globals.py", 44)],
     "first": ("src/flask/json/__init__.py", 6)},
    {"id": "R9 A5 click core.py types module and sentinels", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "In click's core.py, is `types` the standard library module or something in click? and where are "
                 "FLAG_NEEDS_VALUE and UNSET from?",
     "expect": [("src/click/core.py", 24), ("src/click/core.py", 25), ("src/click/types.py", None),
                ("src/click/_utils.py", 31), ("src/click/_utils.py", 34)]},
    {"id": "R9 A6 requests adapters.py compat names and Retry", "user": "sim-maint", "repo": "requests",
     "workflow": "general",
     "question": "adapters.py gets `basestring` and `urlparse` from `.compat` — where are they really defined? and is "
                 "`Retry` requests code or from a dependency?",
     "expect": [("src/requests/adapters.py", 37), ("src/requests/compat.py", 113), ("src/requests/compat.py", 98),
                ("src/requests/adapters.py", 34), ("pyproject.toml", 21)]},
    {"id": "R9 A7 ky index.ts re-exports and retry", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "ky's index.ts re-exports a bunch of stuff. where are isHTTPError, replaceOption and retry actually "
                 "implemented?",
     "expect": [("source/index.ts", 105), ("source/utils/type-guards.ts", 59), ("source/index.ts", 111),
                ("source/utils/merge.ts", 53), ("source/index.ts", 8), ("source/core/constants.ts", 263)]},
    {"id": "R9 A8 httpx transports star imports and httpcore", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "httpx/_transports/__init__.py just does `from .x import *` — which file defines each transport class "
                 "it exports? and is httpcore part of this repo?",
     "expect": [("httpx/_transports/__init__.py", 1), ("httpx/_transports/asgi.py", 63),
                ("httpx/_transports/base.py", 14), ("httpx/_transports/base.py", 65),
                ("httpx/_transports/default.py", 135), ("httpx/_transports/default.py", 279),
                ("httpx/_transports/mock.py", 15), ("httpx/_transports/wsgi.py", 44), ("pyproject.toml", 32)],
     "absent": [("requirements.txt", 1)]},
    {"id": "R9 ord B1 click globals thread-safe", "user": "sim-first", "repo": "click", "no_followed": True,
     "workflow": "general",
     "question": "Is src/click/globals.py thread-safe? Could two threads see each other's context?",
     "expect": [("src/click/globals.py", 9), ("src/click/globals.py", 20), ("src/click/globals.py", 44),
                ("src/click/globals.py", 49)]},
    {"id": "R9 ord B2 express sendFile relative path", "user": "sim-onboard", "repo": "express", "no_followed": True,
     "workflow": "general",
     "question": "What happens in lib/response.js if I call res.sendFile with a relative path and no root option?",
     "expect": [("lib/response.js", 375), ("lib/response.js", 396)]},
    {"id": "R9 ord B3 flask from_prefixed_env", "user": "sim-lead", "repo": "flask", "no_followed": True,
     "workflow": "general",
     "question": "Explain how from_prefixed_env in src/flask/config.py turns environment variables into config values",
     "expect": [("src/flask/config.py", 126), ("src/flask/config.py", 160), ("src/flask/config.py", 185)]},
    {"id": "R9 ord B4 ky refactor retry decision", "user": "sim-admin", "repo": "ky-http", "no_followed": True,
     "workflow": "general",
     "question": "How would I refactor source/core/Ky.ts to move the retry decision logic into its own module?",
     "expect": [("source/core/Ky.ts", 665), ("source/core/Ky.ts", 688), ("source/core/Ky.ts", 739),
                ("source/core/Ky.ts", 754), ("source/core/Ky.ts", 1117), ("source/core/Ky.ts", 1125)]},
    # InvalidURL is a name _urlparse.py imports, so showing its definition is
    # justified following; this case does not fail on it.
    {"id": "R9 B5 httpx IDNA InvalidURL", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "Why does httpx/_urlparse.py raise InvalidURL for some unicode hostnames?",
     "expect": [("httpx/_urlparse.py", 390), ("httpx/_urlparse.py", 392)]},
    {"id": "R9 C1 flask invented sansio/routing.py imports (trap)", "user": "sim-lead", "repo": "flask",
     "workflow": "general",
     "question": "What does src/flask/sansio/routing.py import?",
     "expect": [],
     "generated": ["src/flask/sansio/app.py", "src/flask/sansio/blueprints.py", "src/flask/sansio/scaffold.py"]},
    {"id": "R9 C2 requests invented merge_hooks_async (trap)", "user": "sim-maint", "repo": "requests",
     "workflow": "general",
     "question": "Where is `merge_hooks_async` that sessions.py imports from .hooks defined?",
     "expect": [("src/requests/sessions.py", 36)]},
    {"id": "R9 C3 express invented fast-accepts (trap)", "user": "sim-onboard", "repo": "express", "workflow": "general",
     "question": "lib/request.js requires `fast-accepts` — which version does package.json pin?",
     "expect": [("lib/request.js", 16), ("package.json", 35)]},
    {"id": "R9 D1 ky retry delay and Retry-After", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "How does ky decide how long to wait before retrying, and does it respect Retry-After?",
     "expect": [("source/core/Ky.ts", 688), ("source/core/Ky.ts", 739), ("source/core/Ky.ts", 747),
                ("source/core/Ky.ts", 665), ("source/core/retry-timing.ts", 25)]},
    {"id": "R9 D2 flask tests for url_prefix blueprints", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "Which tests cover blueprints registered with a url_prefix?",
     "expect": [("tests/test_blueprints.py", 119), ("tests/test_blueprints.py", 862), ("tests/test_blueprints.py", 1000)]},
    {"id": "R9 D3 click docs custom type completion", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "How do I give my custom parameter type tab completion?",
     "expect": [("docs/shell-completion.md", 139), ("docs/shell-completion.md", 152), ("src/click/types.py", 224)]},
    {"id": "R9 D4 httpx changelog zstd and proxies", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "Which httpx release added zstd decoding, and when was the proxies argument removed?",
     "expect": [("CHANGELOG.md", 59), ("CHANGELOG.md", 55), ("CHANGELOG.md", 40), ("CHANGELOG.md", 21)]},
    {"id": "R9 D5 requests pool size and retries", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "What are the default connection pool size and retry count, and where are they set?",
     "expect": [("src/requests/adapters.py", 80), ("src/requests/adapters.py", 81), ("src/requests/adapters.py", 209)]},
    {"id": "R9 D6 express query parser simple to extended", "user": "sim-onboard", "repo": "express",
     "workflow": "general",
     "question": "Is it safe to switch the default query parser from simple to extended? what would break?",
     "expect": [("lib/application.js", 97), ("lib/utils.js", 162), ("lib/request.js", 231), ("test/req.query.js", 17)]},
]
# Round 9 of the simulated customer (23 self-written questions, blind to
# these cases), asked in its own words: targets verified line by line in the
# sim database. "R10 ord" cases also fail on unjustified import following.
R10_CASES = [
    {"id": "R10 A1 express json/static packages", "user": "sim-onboard", "repo": "express", "workflow": "general",
     "question": "Where do `express.json()` and `express.static()` actually come from? Is that code in lib/express.js "
                 "or somewhere else?",
     "expect": [("lib/express.js", 15), ("lib/express.js", 77), ("lib/express.js", 79), ("package.json", 36),
                ("package.json", 59)]},
    {"id": "R10 A2 httpx default.py httpcore pool", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "does httpx/_transports/default.py implement its own connection pool, or where does the httpcore it "
                 "uses come from?",
     "expect": [("httpx/_transports/default.py", 75), ("httpx/_transports/default.py", 156), ("pyproject.toml", 32)]},
    {"id": "R10 A3 flask sessions.py serializers", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "In src/flask/sessions.py, where do `URLSafeTimedSerializer` and `TaggedJSONSerializer` come from?",
     "expect": [("src/flask/sessions.py", 11), ("src/flask/sessions.py", 14), ("src/flask/json/tag.py", 219),
                ("pyproject.toml", 26)]},
    {"id": "R10 A4 click testing.py termui patches", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "CliRunner in src/click/testing.py does `from . import termui` and swaps out some termui things while "
                 "invoking. Which termui attributes get patched, and where are they defined?",
     "expect": [("src/click/testing.py", 16), ("src/click/testing.py", 513), ("src/click/testing.py", 519),
                ("src/click/termui.py", 34), ("src/click/termui.py", 79), ("src/click/termui.py", 954)]},
    {"id": "R10 A5 requests adapters.py two ProxyErrors", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "src/requests/adapters.py seems to have two different `ProxyError`s. Which is which and where is each "
                 "one defined?",
     "expect": [("src/requests/adapters.py", 29), ("src/requests/adapters.py", 46), ("src/requests/exceptions.py", 74),
                ("pyproject.toml", 21), ("src/requests/adapters.py", 722)]},
    {"id": "R10 A6 ky Ky.ts error classes", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "Which error classes does source/core/Ky.ts import, and do they all extend KyError? Where is NonError "
                 "defined?",
     "expect": [("source/core/Ky.ts", 1), ("source/errors/HTTPError.ts", 15), ("source/errors/NetworkError.ts", 11),
                ("source/errors/ForceRetryError.ts", 11), ("source/errors/TimeoutError.ts", 7),
                ("source/errors/NonError.ts", 8), ("source/errors/SchemaValidationError.ts", 25)]},
    {"id": "R10 A7 ky bare index.ts replaceOption", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "In `index.ts`, which file does the `replaceOption` export come from, and what does it do?",
     "expect": [("source/index.ts", 111), ("source/utils/merge.ts", 53)]},
    {"id": "R10 A8 httpx star imports without import wording", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "httpx/_transports/__init__.py is only star imports. Where are `WSGITransport` and `MockTransport` "
                 "actually defined?",
     "expect": [("httpx/_transports/__init__.py", 5), ("httpx/_transports/wsgi.py", 44),
                ("httpx/_transports/mock.py", 15)]},
    {"id": "R10 ord B1 flask from_prefixed_env nested key", "user": "sim-lead", "repo": "flask", "no_followed": True,
     "workflow": "general",
     "question": "Explain what from_prefixed_env in src/flask/config.py does with an env var like "
                 "FLASK_SQLALCHEMY__ECHO=true.",
     "expect": [("src/flask/config.py", 126), ("src/flask/config.py", 152), ("src/flask/config.py", 167)]},
    # The question names `textwrap`, a module _textwrap.py imports, so its
    # import line is justified evidence; this case does not fail on it.
    {"id": "R10 B2 click _textwrap.py", "user": "sim-first", "repo": "click",
     "workflow": "general",
     "question": "Why does click have its own src/click/_textwrap.py instead of just using the standard textwrap module?",
     "expect": [("src/click/_textwrap.py", 11), ("src/click/_textwrap.py", 38), ("src/click/_textwrap.py", 66)]},
    {"id": "R10 ord B3 requests redirect Authorization", "user": "sim-maint", "repo": "requests", "no_followed": True,
     "workflow": "general",
     "question": "What happens in src/requests/sessions.py when a redirect sends me to a different host - does my "
                 "Authorization header go along?",
     "expect": [("src/requests/sessions.py", 273), ("src/requests/sessions.py", 309), ("src/requests/sessions.py", 154)]},
    {"id": "R10 B4 ky timeout.ts refactor", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "How would I refactor source/utils/timeout.ts to use AbortSignal.timeout() instead of the setTimeout + "
                 "Promise approach?",
     "expect": [("source/utils/timeout.ts", 11), ("source/utils/timeout.ts", 22), ("source/utils/timeout.ts", 33),
                ("source/core/Ky.ts", 1244)]},
    {"id": "R10 ord B5 httpx HTTPCORE_EXC_MAP thread-safe", "user": "sim-dev", "repo": "httpx", "no_followed": True,
     "workflow": "general",
     "question": "Is the lazy HTTPCORE_EXC_MAP initialization in httpx/_transports/default.py thread-safe?",
     "expect": [("httpx/_transports/default.py", 71), ("httpx/_transports/default.py", 74),
                ("httpx/_transports/default.py", 96)]},
    {"id": "R10 C1 flask invented sansio/routing.py (trap)", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "What does src/flask/sansio/routing.py do, and what does it import?",
     "expect": [],
     "generated": ["src/flask/sansio/app.py", "src/flask/sansio/blueprints.py", "src/flask/sansio/scaffold.py"]},
    {"id": "R10 C2 requests invented build_session_pool (trap)", "user": "sim-maint", "repo": "requests",
     "workflow": "general",
     "question": "src/requests/api.py imports `build_session_pool` from sessions — where is that function defined?",
     "expect": [("src/requests/api.py", 15)]},
    {"id": "R10 C3 ky invented p-retry (trap)", "user": "sim-admin", "repo": "ky-http", "workflow": "general",
     "question": "source/core/Ky.ts uses the `p-retry` package for its backoff — which version does package.json pin?",
     "expect": [("package.json", None)]},
    {"id": "R10 D1 requests retries default and docs", "user": "sim-maint", "repo": "requests", "workflow": "general",
     "question": "Does requests retry failed requests by default, and how do I turn on retries with backoff?",
     "expect": [("src/requests/adapters.py", 81), ("src/requests/adapters.py", 209), ("docs/user/advanced.rst", 1040)]},
    {"id": "R10 D2 click Choice completion tests and logic", "user": "sim-first", "repo": "click", "workflow": "general",
     "question": "Which tests cover tab completion of Choice values, and where is that completion logic implemented?",
     "expect": [("tests/test_shell_completion.py", 146), ("src/click/types.py", 495)]},
    {"id": "R10 D3 httpx proxy environment variables", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "How does httpx pick up proxy settings from environment variables like HTTPS_PROXY and NO_PROXY?",
     "expect": [("httpx/_utils.py", 30), ("httpx/_client.py", 239), ("httpx/_client.py", 685)]},
    {"id": "R10 D4 flask nginx proxy docs", "user": "sim-lead", "repo": "flask", "workflow": "general",
     "question": "I'm putting my Flask app behind nginx. What does the documentation say I need so url_for and "
                 "remote_addr see the real scheme/host/IP?",
     "expect": [("docs/deploying/proxy_fix.rst", 25), ("docs/deploying/nginx.rst", None)]},
    {"id": "R10 D5 httpx proxies deprecated and removed", "user": "sim-dev", "repo": "httpx", "workflow": "general",
     "question": "When was the `proxies=` argument deprecated and in which release was it removed? What replaces it?",
     "expect": [("CHANGELOG.md", 81), ("CHANGELOG.md", 40)]},
    {"id": "R10 D6 express flip default query parser go/no-go", "user": "sim-onboard", "repo": "express",
     "workflow": "general",
     "question": "We want to flip the default query parser back to \"extended\" so ?user[name]=tj parses into nested "
                 "objects. What would that touch, which tests would break, and is it a go?",
     "expect": [("lib/application.js", 97), ("lib/application.js", 367), ("lib/utils.js", 162), ("lib/request.js", 231),
                ("test/req.query.js", 17)]},
]
# Guard set G3 (fourth independent review): 44 questions written by a
# reviewer who had not seen the other cases, targets verified in the sim
# database (W5 moved from the template_folder assignment at 93 to the line
# that turns it into a search path, Scaffold.jinja_loader at 279). Held out
# like G2: scored as the rank of each target among the shown sources, with
# base the rank at ccf0038; a target shown at the base must stay shown.
G3_CASES = [
    {"id": "G3 E1 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [0, 0],
     "question": "How does res.cookie handle the signed option?",
     "expect": [("lib/response.js", 748), ("lib/response.js", 761)]},
    {"id": "G3 E2 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [0],
     "question": "Which tests cover res.attachment?",
     "expect": [("test/res.attachment.js", None)]},
    {"id": "G3 E3 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [2, None],
     "question": "Can I flip the etag setting from weak to strong? What would break?",
     "expect": [("lib/application.js", 95), ("lib/utils.js", 130)]},
    {"id": "G3 E4 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [None],
     "question": "When was res.redirect('back') support removed?",
     "expect": [("History.md", 108)]},
    {"id": "G3 E5 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [0],
     "question": "How does req.hostname respect the trust proxy setting?",
     "expect": [("lib/request.js", 444)]},
    {"id": "G3 E6 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [None],
     "question": "What does the default error handler do when a route throws an error?",
     "expect": [("lib/application.js", 154)]},
    {"id": "G3 F1 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [2, 0],
     "question": "How does Flask pick the JSON provider it uses for jsonify?",
     "expect": [("src/flask/sansio/app.py", 327), ("src/flask/json/provider.py", 124)]},
    {"id": "G3 F2 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0, None],
     "question": "Should we change the default of SESSION_COOKIE_SAMESITE to Lax? What depends on it?",
     "expect": [("src/flask/app.py", 222), ("src/flask/sessions.py", 213)]},
    {"id": "G3 F3 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0],
     "question": "Why does stream_with_context need an active request?",
     "expect": [("src/flask/helpers.py", 63)]},
    {"id": "G3 F4 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0],
     "question": "How should I configure logging according to the docs?",
     "expect": [("docs/logging.rst", None)]},
    {"id": "G3 F5 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [3],
     "question": "Which tests cover url_for with _external?",
     "expect": [("tests/test_helpers.py", 112)]},
    {"id": "G3 C1 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [0, None],
     "question": "How does click apply token_normalize_func when resolving a subcommand name?",
     "expect": [("src/click/core.py", 2120), ("src/click/core.py", 491)]},
    {"id": "G3 C2 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [None],
     "question": "What breaks if we change the default of show_default on Context?",
     "expect": [("src/click/core.py", 529)]},
    {"id": "G3 C3 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [2, 0],
     "question": "Which tests cover catch_exceptions in CliRunner.invoke?",
     "expect": [("tests/test_testing.py", 167), ("src/click/testing.py", 650)]},
    {"id": "G3 C4 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [None, 0],
     "question": "Where is auto_envvar_prefix turned into the environment variable name for an option?",
     "expect": [("src/click/core.py", 2868), ("src/click/core.py", 512)]},
    {"id": "G3 R1 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [0],
     "question": "How does requests merge session-level and request-level settings like headers?",
     "expect": [("src/requests/sessions.py", 76)]},
    {"id": "G3 R2 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [None, None],
     "question": "Is it safe to flip trust_env to False by default? What would break?",
     "expect": [("src/requests/sessions.py", 492), ("src/requests/sessions.py", 845)]},
    {"id": "G3 R3 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [0],
     "question": "When was support for Python 3.7 dropped?",
     "expect": [("HISTORY.md", 190)]},
    {"id": "G3 R4 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [0],
     "question": "How are cookies from a response copied into the session's cookie jar?",
     "expect": [("src/requests/cookies.py", 135)]},
    {"id": "G3 K1 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [0],
     "question": "How does ky apply jitter to the retry delay?",
     "expect": [("source/core/Ky.ts", 675)]},
    {"id": "G3 K2 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [None],
     "question": "What would break if we changed the default timeout from 10 seconds?",
     "expect": [("source/core/Ky.ts", 218)]},
    {"id": "G3 K3 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [3],
     "question": "Which tests cover throwHttpErrors?",
     "expect": [("test/main.ts", 2350)]},
    {"id": "G3 H1 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [1],
     "question": "How does httpx combine base_url with a relative request URL?",
     "expect": [("httpx/_client.py", 391)]},
    {"id": "G3 H2 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [12, 0],
     "question": "Should we change the default max_redirects? Where is it set?",
     "expect": [("httpx/_config.py", 248), ("httpx/_client.py", 198)]},
    {"id": "G3 H3 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [4],
     "question": "Which tests cover Response.raise_for_status?",
     "expect": [("tests/models/test_responses.py", 91)]},
    {"id": "G3 H4 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [None],
     "question": "What changed in the 0.27.0 release?",
     "expect": [("CHANGELOG.md", 66)]},
    {"id": "G3 H5 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [0, 3],
     "question": "Where does httpx/_api.py get Client from and where is Client defined?",
     "expect": [("httpx/_api.py", 6), ("httpx/_client.py", 594)]},
    {"id": "G3 N1 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [0],
     "question": "Which Python versions does httpx support and where would I change that?",
     "expect": [("pyproject.toml", 9)]},
    {"id": "G3 N2 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [0],
     "question": "What does source/index.ts export by default?",
     "expect": [("source/index.ts", 60)]},
    {"id": "G3 N3 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [None],
     "question": "Which release of urllib3 does requests need, and what changed to require it?",
     "expect": [("pyproject.toml", None)]},
    {"id": "G3 N4 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [4],
     "question": "Which Node.js versions does express support and where would I change that?",
     "expect": [("package.json", 83)]},
    {"id": "G3 N5 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [0],
     "question": "Which Node versions are supported and how do I add Node 24 to the engines field?",
     "expect": [("package.json", 22)]},
    {"id": "G3 N6 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [None],
     "question": "What version of urllib3 is required, and where would I change the pin?",
     "expect": [("pyproject.toml", 21)]},
    {"id": "G3 N7 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [None],
     "question": "Which Python versions does requests support, and where would I change the minimum?",
     "expect": [("pyproject.toml", 17)]},
    {"id": "G3 W1 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [None],
     "question": "In a nutshell, how does requests pick a connection adapter for a URL?",
     "expect": [("src/requests/sessions.py", 870)]},
    {"id": "G3 W2 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [3],
     "question": "Under the hood, how does httpx decode a gzip-compressed response body?",
     "expect": [("httpx/_decoders.py", 85)]},
    {"id": "G3 W3 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [0],
     "question": "In practice, how does click work out the program name shown in the usage line?",
     "expect": [("src/click/utils.py", 550)]},
    {"id": "G3 W4 express", "user": "sim-onboard", "repo": "express", "workflow": "general", "base": [None],
     "question": "Conceptually, how does express locate the view file for res.render?",
     "expect": [("lib/view.js", 104)]},
    {"id": "G3 W5 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [1],
     "question": "Roughly speaking, how does a blueprint's template_folder get searched?",
     "expect": [("src/flask/sansio/scaffold.py", 279)]},
    {"id": "G3 W6 ky-http", "user": "sim-admin", "repo": "ky-http", "workflow": "general", "base": [1],
     "question": "Out of curiosity, how does ky merge headers from defaults and per-request options?",
     "expect": [("source/utils/merge.ts", None)]},
    {"id": "G3 T1 flask", "user": "sim-lead", "repo": "flask", "workflow": "general", "base": [0, 0],
     "question": "How does flask register error handlers and match an exception to one?",
     "expect": [("src/flask/sansio/scaffold.py", 650), ("src/flask/sansio/scaffold.py", 665)]},
    {"id": "G3 T2 click", "user": "sim-first", "repo": "click", "workflow": "general", "base": [0, 0],
     "question": "How does the help option get created for a command, and what are its option names?",
     "expect": [("src/click/core.py", 1222), ("src/click/core.py", 1207)]},
    {"id": "G3 T3 requests", "user": "sim-maint", "repo": "requests", "workflow": "general", "base": [1, 0],
     "question": "How are proxies rebuilt when a request is redirected?",
     "expect": [("src/requests/sessions.py", 334), ("src/requests/utils.py", 911)]},
    {"id": "G3 T4 httpx", "user": "sim-dev", "repo": "httpx", "workflow": "general", "base": [0],
     "question": "How does httpx handle event hooks for requests and responses?",
     "expect": [("httpx/_client.py", None)]},

]
CASES = [*CASES, *GUARD_CASES, *R7_CASES, *R8_CASES, *G2_CASES, *R9_CASES, *R10_CASES, *G3_CASES]


_FOLLOWED_METHODS = {"imported_definition", "import_map", "external_package", "dependency"}


def _covers(source: dict, path: str, line: int | None) -> bool:
    # Generated evidence (a listing, an import map) has no source lines.
    if source.get("synthetic") or str(source.get("file_path")) != path:
        return False
    if line is None:
        return True
    return int(source.get("start_line") or 0) <= line <= int(source.get("end_line") or 0)


async def evaluate(database: str, only: str | None = None) -> dict:
    from unittest.mock import patch

    from api.query_router import build_context_with_coverage, change_impact_evidence, ensure_import_graph
    from config import settings
    from database import TursoStore
    from ingest.embedder import EmbeddingUnavailableError
    from retrieval import retriever

    store = TursoStore(database, "")
    results = []
    with patch.object(retriever, "embed_query", side_effect=EmbeddingUnavailableError("evaluation runs keyword-only")):
        for case in CASES:
            if only and only.lower() not in case["id"].lower():
                continue
            rows = await store.fetch_all(
                "SELECT id FROM repos WHERE user_id = ? AND repo_name = ?", [case["user"], case["repo"]],
            )
            if not rows:
                results.append({"id": case["id"], "error": "repository not found", "found": 0, "total": len(case["expect"])})
                continue
            # As in production: a question naming a file first brings an
            # outdated import graph up to date.
            started = time.perf_counter()
            await ensure_import_graph(store, {"id": rows[0]["id"]}, case["question"], case["workflow"])
            chunks = await retriever.retrieve_context(
                store, rows[0]["id"], case["question"], top_k=settings.retrieval_top_k, workflow=case["workflow"],
            )
            if retriever.is_impact_question(case["question"]):
                # As in production: change impact evidence comes first.
                impact_plan = retriever.build_evidence_plan(case["question"], case["workflow"])
                chunks = [*await change_impact_evidence(store, {"id": rows[0]["id"]}, case["question"], impact_plan),
                          *chunks]
            _, shown = build_context_with_coverage(chunks)
            seconds = round(time.perf_counter() - started, 3)
            sources = [
                {"file_path": item.get("file_path"), "start_line": item.get("start_line"), "end_line": item.get("end_line"),
                 "methods": item.get("_retrieval_methods") or [], "synthetic": item.get("_synthetic")}
                for item in shown
            ]
            hits = [
                {"target": f"{path}:{line}" if line else path,
                 "rank": next((index for index, source in enumerate(sources) if _covers(source, path, line)), None)}
                for path, line in case["expect"]
            ]
            generated = "\n".join(str(item.get("content") or "") for item in shown if item.get("_synthetic"))
            hits.extend(
                {"target": f"generated: {text}",
                 "rank": next((index for index, item in enumerate(shown)
                               if item.get("_synthetic") and text in str(item.get("content") or "")), None)}
                for text in case.get("generated", [])
            )
            for hit in hits:
                hit["found"] = hit["rank"] is not None
            avoid_ok = True
            avoid_count = 0
            if case.get("avoid"):
                pattern, allowed = case["avoid"]
                avoid_count = sum(1 for source in sources if re.search(pattern, str(source["file_path"])))
                avoid_ok = avoid_count <= allowed
            first_ok = True
            if case.get("first"):
                first_ok = bool(sources) and _covers(sources[0], *case["first"])
            first_ok = first_ok and not any(
                _covers(source, path, line) for path, line in case.get("absent", []) for source in sources
            )
            followed = sum(1 for source in sources if set(source["methods"]) & _FOLLOWED_METHODS)
            followed_ok = not (case.get("no_followed") and followed)
            results.append({
                "id": case["id"], "found": sum(hit["found"] for hit in hits), "total": len(hits), "base": case.get("base"),
                "targets": hits, "avoid_ok": avoid_ok and first_ok and followed_ok, "avoid_count": avoid_count,
                "first_ok": first_ok, "followed": followed, "followed_ok": followed_ok,
                "sources": sources, "seconds": seconds,
            })
    found = sum(result["found"] for result in results)
    total = sum(result["total"] for result in results)
    passed = sum(1 for result in results if result.get("found") == result.get("total") and result.get("avoid_ok", True))
    return {"recall": round(found / total, 3) if total else 0.0, "found": found, "total": total,
            "cases_passed": passed, "cases": len(results), "results": results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", required=True, help="file:/path/to/a/local/copy.db")
    parser.add_argument("--only", help="run the cases whose id contains this text")
    parser.add_argument("--json", help="write the full result to this file")
    parser.add_argument("--verbose", action="store_true", help="print every source")
    args = parser.parse_args()
    if not args.database.startswith("file:"):
        print("Refusing to evaluate against a non-local database; pass a file: copy.", file=sys.stderr)
        return 2
    # Environment variables take precedence over the project .env file.
    os.environ["TURSO_DATABASE_URL"] = args.database
    os.environ["TURSO_AUTH_TOKEN"] = ""
    os.environ["NVIDIA_API_KEY"] = ""
    os.environ["LOCAL_INGESTION_WORKER"] = "false"
    sys.path.insert(0, str(BACKEND))
    os.chdir(BACKEND)
    import logging
    logging.disable(logging.WARNING)

    report = asyncio.run(evaluate(args.database, args.only))
    for result in report["results"]:
        status = "PASS" if result.get("found") == result.get("total") and result.get("avoid_ok", True) else "MISS"
        missing = [hit["target"] for hit in result.get("targets", []) if not hit["found"]]
        extra = "" if result.get("avoid_ok", True) else (
            f"  imports followed for an ordinary question: {result['followed']} sources" if not result.get("followed_ok", True)
            else f"  avoid-pattern sources: {result['avoid_count']}" if result.get("first_ok", True)
            else "  wrong first or unwanted source"
        )
        ranks = ""
        if result["id"].startswith(("G2 ", "G3 ")):
            show = lambda rank: "-" if rank is None else str(rank)
            ranks = "  rank " + "/".join(show(hit.get("rank")) for hit in result.get("targets", []))
            if result.get("base") is not None:
                ranks += " (base " + "/".join(show(rank) for rank in result["base"]) + ")"
        print(f"{status} {result['found']}/{result['total']}  {result['id']}{ranks}"
              + (f"  missing: {', '.join(missing)}" if missing else "") + extra)
        if args.verbose:
            for source in result.get("sources", []):
                generated = f"  (generated {source['synthetic']})" if source.get("synthetic") else ""
                print(f"      {source['file_path']}:{source['start_line']}-{source['end_line']}  "
                      f"{','.join(source['methods'])}{generated}")
    print(f"\nTarget recall {report['found']}/{report['total']} = {report['recall']:.0%}; "
          f"cases fully passing {report['cases_passed']}/{report['cases']}")
    for label, prefix in (("existing", None), ("R4", "R4 "), ("R5", "R5 "), ("R6", "R6 "),
                          ("G ordinary", "G ord "), ("G import", "G imp "), ("R7", "R7 "), ("R8", "R8 "), ("G2", "G2 "), ("R9", "R9 "), ("R10", "R10 "),
                          ("G3", "G3 ")):
        group = [result for result in report["results"] if (result["id"].startswith(prefix) if prefix else
                                                             not re.match(r"(?:R[4-9]|R10|G|G2|G3) ", result["id"]))]
        if group:
            passed = sum(1 for result in group if result.get("found") == result.get("total") and result.get("avoid_ok", True))
            print(f"  {label}: {sum(result['found'] for result in group)}/{sum(result['total'] for result in group)} "
                  f"targets, {passed}/{len(group)} cases")
    for guard in ("G2", "G3"):
        held_out = [result for result in report["results"]
                    if result["id"].startswith(guard + " ") and result.get("base") is not None]
        if not held_out:
            continue
        lost, better, worse = [], [], []
        for result in held_out:
            for hit, base in zip(result.get("targets", []), result["base"]):
                now = hit.get("rank")
                label = f"{result['id']} {hit['target']} {base}->{now}"
                if base is not None and now is None:
                    lost.append(label)
                elif now is not None and (base is None or now < base):
                    better.append(label)
                elif now is not None and now > base:
                    worse.append(label)
        base_found = sum(rank is not None for result in held_out for rank in result["base"])
        print(f"  {guard} at base: {base_found}/{sum(len(result['base']) for result in held_out)} targets; "
              f"shown at base, not now (gate): {len(lost)}; better rank: {len(better)}; worse rank: {len(worse)}")
        for label in lost:
            print(f"    LOST  {label}")
        for label in worse:
            print(f"    worse {label}")
        for label in better:
            print(f"    better {label}")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
