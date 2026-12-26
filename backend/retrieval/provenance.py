"""Where the modules a file imports come from.

Every import of a file is one of: a file of this repository (the resolved
import graph says which), an external package declared in a manifest
(``package.json``, ``pyproject.toml``, ``requirements*.txt``, ``setup.cfg``,
``setup.py``), a language built-in (``node:events``, ``os``), or none of
these. Answers use this to follow an import one hop to the definition it
loads, and to say that code living in a dependency comes from that package
(with its manifest line) instead of naming an invented path for it.

Everything here reads the indexed text; nothing is downloaded or installed,
so a dependency's own source is never available, only where it is declared
and where this repository imports it.
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
import sys
import time

from ingest.dependencies import triple_quote_state

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Manifests
# ---------------------------------------------------------------------------

_MANIFEST_NAMES = frozenset({"package.json", "pyproject.toml", "setup.cfg", "setup.py"})
_REQUIREMENTS_NAME = re.compile(r"^requirements[\w.-]*\.txt$", re.IGNORECASE)
# Manifests read for one repository: the root ones first, then the shallowest.
MAX_MANIFESTS = 12
# Folders whose manifests describe fixtures or vendored code, not the project.
_IGNORED_MANIFEST_DIRS = frozenset({"node_modules", "fixtures", "__fixtures__", "vendor", "third_party", ".git"})

_JSON_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
_JSON_SECTION_START = re.compile(r'^\s*"(' + "|".join(_JSON_SECTIONS) + r')"\s*:\s*\{')
_JSON_ENTRY = re.compile(r'"((?:@[^"/\s]+/)?[^"/\s@][^"/\s]*)"\s*:\s*"([^"]*)"')
_TOML_TABLE = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(?:#.*)?$")
_TOML_ARRAY_KEY = re.compile(r"^\s*([\w.\"'-]+)\s*=\s*\[")
_TOML_KEY_VALUE = re.compile(r"^\s*([A-Za-z0-9][\w.-]*)\s*=\s*(.+?)\s*$")
_QUOTED = re.compile(r"\"([^\"]*)\"|'([^']*)'")
_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;#]*)")
_SETUP_LIST_START = re.compile(r"\b(install_requires|requires|tests_require|extras_require)\s*=\s*[\[{]")

# Distribution names whose import name differs (``pip install pyyaml`` is
# ``import yaml``). Otherwise the import name is the normalised name with
# ``-`` as ``_``.
_PYTHON_IMPORT_ALIASES = {
    "pyyaml": ("yaml",), "beautifulsoup4": ("bs4",), "pillow": ("PIL",), "scikit-learn": ("sklearn",),
    "python-dateutil": ("dateutil",), "opencv-python": ("cv2",), "opencv-python-headless": ("cv2",),
    "attrs": ("attr", "attrs"), "protobuf": ("google",), "pyjwt": ("jwt",), "python-dotenv": ("dotenv",),
    "msgpack-python": ("msgpack",), "psycopg2-binary": ("psycopg2",), "psycopg-binary": ("psycopg",),
    "pyopenssl": ("OpenSSL",), "pysocks": ("socks",), "setuptools": ("setuptools", "pkg_resources"),
    "python-multipart": ("multipart",), "pycryptodome": ("Crypto",), "google-cloud-storage": ("google",),
    "markdown": ("markdown",), "typing-extensions": ("typing_extensions",), "importlib-metadata": ("importlib_metadata",),
}


def is_manifest_path(path: str) -> bool:
    """Whether ``path`` is a dependency manifest this module reads
    (``requirements/prod.txt`` is a requirements file too)."""
    parts = str(path or "").split("/")
    if any(part in _IGNORED_MANIFEST_DIRS for part in parts[:-1]):
        return False
    name = parts[-1]
    return name in _MANIFEST_NAMES or bool(_REQUIREMENTS_NAME.match(name)) or _in_requirements_folder(parts)


def _in_requirements_folder(parts: list[str]) -> bool:
    return len(parts) >= 2 and parts[-2].lower() == "requirements" and parts[-1].lower().endswith(".txt")


def normalise_python_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def python_import_names(distribution: str) -> tuple[str, ...]:
    """The top-level module names a Python distribution is imported as."""
    normalised = normalise_python_name(distribution)
    names = list(_PYTHON_IMPORT_ALIASES.get(normalised, ()))
    names.append(normalised.replace("-", "_"))
    if normalised.startswith("python-"):
        names.append(normalised[len("python-"):].replace("-", "_"))
    return tuple(dict.fromkeys(names))


def _dependency(name: str, version: str, path: str, line: int, section: str, ecosystem: str) -> dict:
    return {
        "name": name, "version": version.strip().strip(",").strip() or None, "manifest_path": path,
        "manifest_line": line, "section": section, "ecosystem": ecosystem,
    }


def _requirement(text: str) -> tuple[str, str] | None:
    text = text.strip()
    if not text or text.startswith(("#", "-", ".", "/")) or "://" in text or text.startswith("git+"):
        return None
    match = _REQUIREMENT.match(text)
    if not match:
        return None
    return match.group(1), match.group(2).strip()


def _package_json_dependencies(path: str, lines: list[str]) -> list[dict]:
    found: list[dict] = []
    section: str | None = None
    for number, line in enumerate(lines, 1):
        if section is None:
            start = _JSON_SECTION_START.match(line)
            if not start:
                continue
            section = start.group(1)
            line = line[start.end():]
        closing = line.find("}")
        body = line if closing < 0 else line[:closing]
        for name, version in _JSON_ENTRY.findall(body):
            found.append(_dependency(name, version, path, number, section, "npm"))
        if closing >= 0:
            section = None
    return found


def _quoted_requirements(text: str, *, skip_keys: bool = False) -> list[tuple[str, str]]:
    """Requirements in the quoted strings of ``text``; with ``skip_keys`` a
    string followed by ``:`` is a dict key (``extras_require={"dev": [...]}``)."""
    found = []
    for match in _QUOTED.finditer(text):
        if skip_keys and text[match.end():].lstrip().startswith(":"):
            continue
        requirement = _requirement(match.group(1) if match.group(1) is not None else match.group(2))
        if requirement:
            found.append(requirement)
    return found


def _outside_quotes(text: str) -> str:
    return _QUOTED.sub("", text.split("#", 1)[0])


def _pyproject_dependencies(path: str, lines: list[str]) -> list[dict]:
    found: list[dict] = []
    table = ""
    array: str | None = None
    for number, line in enumerate(lines, 1):
        if array is not None:
            for name, version in _quoted_requirements(line.split("#", 1)[0]):
                found.append(_dependency(name, version, path, number, array, "python"))
            if "]" in _outside_quotes(line):
                array = None
            continue
        header = _TOML_TABLE.match(line)
        if header:
            table = header.group(1).strip().strip("\"'")
            continue
        array_key = _TOML_ARRAY_KEY.match(line)
        key = array_key.group(1).strip("\"'") if array_key else None
        section = None
        if key is not None:
            if table == "project" and key == "dependencies":
                section = "dependencies"
            elif table == "project.optional-dependencies":
                section = f"optional-dependencies.{key}"
            elif table == "dependency-groups":
                section = f"dependency-groups.{key}"
        if section is not None:
            rest = line[array_key.end():]
            for name, version in _quoted_requirements(rest.split("#", 1)[0]):
                found.append(_dependency(name, version, path, number, section, "python"))
            if "]" not in _outside_quotes(rest):
                array = section
            continue
        if table.startswith("tool.poetry") and table.endswith(("dependencies", "dev-dependencies")):
            pair = _TOML_KEY_VALUE.match(line)
            if pair and pair.group(1).lower() != "python":
                value = pair.group(2)
                quoted = _QUOTED.search(value)
                version = (quoted.group(1) or quoted.group(2) or "") if quoted else value
                found.append(_dependency(pair.group(1), version, path, number, table.rsplit(".", 1)[-1], "python"))
    return found


def _requirements_dependencies(path: str, lines: list[str]) -> list[dict]:
    found = []
    for number, line in enumerate(lines, 1):
        requirement = _requirement(line.split(" #", 1)[0])
        if requirement:
            found.append(_dependency(*requirement, path, number, "requirements", "python"))
    return found


def _setup_cfg_dependencies(path: str, lines: list[str]) -> list[dict]:
    found = []
    table, key = "", None
    for number, line in enumerate(lines, 1):
        header = _TOML_TABLE.match(line)
        if header:
            table, key = header.group(1).strip(), None
            continue
        if not line.strip() or line.lstrip().startswith(("#", ";")):
            continue
        if line[:1] in " \t" and key:
            requirement = _requirement(line)
            if requirement:
                found.append(_dependency(*requirement, path, number, key, "python"))
            continue
        pair = re.match(r"^\s*([\w.-]+)\s*=\s*(.*)$", line)
        key = None
        if not pair:
            continue
        if (table == "options" and pair.group(1) in {"install_requires", "tests_require"}) or table == "options.extras_require":
            key = pair.group(1)
            requirement = _requirement(pair.group(2))
            if requirement:
                found.append(_dependency(*requirement, path, number, key, "python"))
    return found


def _setup_py_dependencies(path: str, lines: list[str]) -> list[dict]:
    found = []
    section: str | None = None
    depth = 0
    for number, line in enumerate(lines, 1):
        code = line.split("#", 1)[0]
        if section is None:
            start = _SETUP_LIST_START.search(code)
            if not start:
                continue
            section = start.group(1)
            code = code[start.end() - 1:]
            depth = 0
        for name, version in _quoted_requirements(code, skip_keys=True):
            found.append(_dependency(name, version, path, number, section, "python"))
        outside = _outside_quotes(code)
        depth += outside.count("[") + outside.count("{") - outside.count("]") - outside.count("}")
        if depth <= 0:
            section = None
    return found


def parse_manifest(path: str, text: str) -> list[dict]:
    """Declared dependencies of one manifest, each with its 1-based line.

    Returns ``{name, version, manifest_path, manifest_line, section,
    ecosystem}`` (``npm`` or ``python``). Line-oriented on purpose: the line
    is what an answer cites, and a manifest that does not parse as a whole
    (a trailing comma, a template) still yields the lines that do.
    """
    lines = str(text or "").split("\n")
    name = posixpath.basename(path)
    try:
        if name == "package.json":
            return _package_json_dependencies(path, lines)
        if name == "pyproject.toml":
            return _pyproject_dependencies(path, lines)
        if name == "setup.cfg":
            return _setup_cfg_dependencies(path, lines)
        if name == "setup.py":
            return _setup_py_dependencies(path, lines)
        if _REQUIREMENTS_NAME.match(name) or _in_requirements_folder(str(path).split("/")):
            return _requirements_dependencies(path, lines)
    except Exception:  # A malformed manifest never breaks an answer.
        logger.debug("Manifest %s could not be read", path, exc_info=True)
    return []


# ---------------------------------------------------------------------------
# Import statements
# ---------------------------------------------------------------------------

JS_EXTENSIONS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".astro"})
PYTHON_EXTENSIONS = frozenset({".py", ".pyi"})
NODE_BUILTINS = frozenset({
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram",
    "diagnostics_channel", "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module", "net",
    "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline", "repl", "stream", "string_decoder",
    "sys", "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib",
    "test", "sqlite",
})
PYTHON_STDLIB = frozenset(getattr(sys, "stdlib_module_names", ())) | {"__future__"}

_IDENT = r"[A-Za-z_$][\w$]*"
_JS_FROM = re.compile(r"""\bfrom\s*['"]([^'"\n]+)['"]""")
_JS_STATEMENT_START = re.compile(r"^\s*(?:import|export)\b")
# The first line of ``import {`` / ``import X, {`` / ``export {`` whose names
# continue on the next lines (not ``export function f() {``).
_JS_OPEN_BRACES = re.compile(r"^\s*(?:import\s+(?:type\s+)?(?:[\w$]+\s*,\s*)?|export\s+(?:type\s+)?)\{[^}]*$")
_JS_SIDE_EFFECT = re.compile(r"""^\s*import\s*['"]([^'"\n]+)['"]""")
_JS_REQUIRE = re.compile(r"""\brequire\(\s*['"]([^'"\n]+)['"]\s*\)""")
_JS_DYNAMIC = re.compile(r"""\bimport\(\s*['"]([^'"\n]+)['"]\s*\)""")
_JS_REQUIRE_BINDING = re.compile(
    rf"(?:\b(?:const|let|var|import)\s+(?P<name>{_IDENT})|\b(?:const|let|var)\s*\{{(?P<destructure>[^}}]*)\}}"
    rf"|(?P<target>{_IDENT}(?:\.{_IDENT})*))\s*=\s*(?:{_IDENT}(?:\.{_IDENT})*\s*=\s*)*$"
)
_PY_FROM = re.compile(r"^\s*from\s+(\.+[\w.]*|[A-Za-z_][\w.]*)\s+import\s+(.*)$")
_PY_IMPORT = re.compile(r"^\s*import\s+([A-Za-z_][\w.]*(?:\s+as\s+\w+)?(?:\s*,\s*[A-Za-z_][\w.]*(?:\s+as\s+\w+)?)*)\s*(?:#.*)?$")
_TRIPLE_QUOTES = ('"""', "'''")


def language_of(path: str) -> str | None:
    extension = posixpath.splitext(str(path or ""))[1].lower()
    if extension in JS_EXTENSIONS:
        return "js"
    if extension in PYTHON_EXTENSIONS:
        return "python"
    return None


def _js_clause_bindings(clause: str, *, exporting: bool = False) -> list[tuple[str, str]]:
    """``(local name, imported name)`` from ``X, {A, B as C}`` / ``* as NS``.

    The imported name is ``default`` for a default import and ``*`` for a
    namespace. For ``export {A as B} from`` the local name is the exported one.
    """
    clause = re.sub(r"^\s*type\s+(?=[\w{*])", "", clause.strip())
    bindings: list[tuple[str, str]] = []
    braces = re.search(r"\{([^}]*)\}", clause)
    if braces:
        for item in braces.group(1).split(","):
            words = re.sub(r"^\s*type\s+", "", item).split()
            if not words:
                continue
            if len(words) >= 3 and words[1] == "as":
                bindings.append((words[2], words[0]))
            elif re.fullmatch(_IDENT, words[0]):
                bindings.append((words[0], words[0]))
        clause = clause[: braces.start()] + clause[braces.end():]
    namespace = re.search(rf"\*\s*as\s+({_IDENT})", clause)
    if namespace:
        bindings.append((namespace.group(1), "*"))
        clause = clause[: namespace.start()] + clause[namespace.end():]
    elif exporting and "*" in clause:
        bindings.append(("*", "*"))
    default = re.match(rf"^\s*({_IDENT})\s*(?:,|$)", clause)
    if default and not exporting:
        bindings.append((default.group(1), "default"))
    return bindings


def _require_bindings(prefix: str, suffix: str) -> tuple[list[tuple[str, str]], bool]:
    """Bindings of one ``require(...)`` from the text around it.

    ``var X = require('p')`` binds X to the module, ``var m = require('p').m``
    binds m to its member, ``const {a, b: c} = require('p')`` destructures,
    and ``exports.static = require('p')`` / ``module.exports = require('p')``
    re-export it (the second flag).
    """
    member = re.match(rf"^\s*\.\s*({_IDENT})", suffix)
    imported = member.group(1) if member else "default"
    match = _JS_REQUIRE_BINDING.search(prefix.rstrip())
    if not match:
        return [], False
    if match.group("name"):
        return [(match.group("name"), imported)], False
    if match.group("destructure") is not None:
        bindings = []
        for item in match.group("destructure").split(","):
            parts = [part.strip() for part in item.split(":")]
            if parts and re.fullmatch(_IDENT, parts[0]):
                local = parts[1] if len(parts) > 1 and re.fullmatch(_IDENT, parts[1]) else parts[0]
                bindings.append((local, parts[0]))
        return bindings, False
    target = match.group("target")
    if target in {"module.exports", "exports"}:
        return [("default", imported)], True
    if target.startswith(("module.exports.", "exports.")):
        return [(target.rsplit(".", 1)[-1], imported)], True
    return [(target.rsplit(".", 1)[-1], imported)], False


def _js_statements(numbered: list[tuple[int, str]]) -> list[dict]:
    statements: list[dict] = []
    in_comment = False
    index = 0
    while index < len(numbered):
        number, line = numbered[index]
        index += 1
        stripped = line.strip()
        if in_comment:
            in_comment = "*/" not in stripped
            continue
        if stripped.startswith("/*") and "*/" not in stripped[2:]:
            in_comment = True
            continue
        if not stripped or stripped.startswith(("//", "*", "/*")) or len(line) > 2000:
            continue
        if _JS_STATEMENT_START.match(line):
            side_effect = _JS_SIDE_EFFECT.match(line)
            if side_effect:
                statements.append({"first_line": number, "last_line": number, "specifier": side_effect.group(1),
                                   "bindings": [], "reexport": False, "text": stripped})
                continue
            text, last = line, number
            # ``import {\n  a,\n  b,\n} from './x'`` ends at its ``from`` line;
            # a local ``export {\n  a,\n}`` ends at its closing brace, never
            # in the next statement.
            if not _JS_FROM.search(text) and _JS_OPEN_BRACES.match(text):
                for extra in range(index, min(len(numbered), index + 60)):
                    following = numbered[extra][1]
                    if _JS_STATEMENT_START.match(following):
                        index = extra
                        break
                    text += " " + following.strip()
                    last = numbered[extra][0]
                    if _JS_FROM.search(following) or ";" in following:
                        index = extra + 1
                        break
                    if "}" in following:
                        index = extra + 1
                        # ``}`` with ``from './x'`` on the line after it.
                        if index < len(numbered) and _JS_FROM_LINE.match(numbered[index][1]):
                            text += " " + numbered[index][1].strip()
                            last = numbered[index][0]
                            index += 1
                        break
            source = _JS_FROM.search(text)
            if source:
                head = re.match(r"^\s*(import|export)\b(.*?)\bfrom\s*['\"]", text)
                exporting = bool(head) and head.group(1) == "export"
                clause = head.group(2) if head else ""
                statements.append({
                    "first_line": number, "last_line": last, "specifier": source.group(1),
                    "bindings": _js_clause_bindings(clause, exporting=exporting), "reexport": exporting,
                    "text": " ".join(text.split()),
                })
                continue
        for pattern in (_JS_REQUIRE, _JS_DYNAMIC):
            for match in pattern.finditer(line):
                first, text = number, stripped
                bindings, reexport = (
                    _require_bindings(line[: match.start()], line[match.end():]) if pattern is _JS_REQUIRE else ([], False)
                )
                if pattern is _JS_REQUIRE and not bindings and line[: match.start()].lstrip().startswith("}"):
                    # ``const {\n  a,\n  b: c,\n} = require('./m')``
                    opened = _destructure_start(numbered, index - 1)
                    if opened is not None:
                        head = " ".join(item.strip() for _, item in numbered[opened:index - 1])
                        bindings, reexport = _require_bindings(f"{head} {line[: match.start()].strip()}", line[match.end():])
                        if bindings:
                            first, text = numbered[opened][0], " ".join(f"{head} {stripped}".split())
                statements.append({"first_line": first, "last_line": number, "specifier": match.group(1),
                                   "bindings": bindings, "reexport": reexport, "text": text})
    return statements


def _destructure_start(numbered: list[tuple[int, str]], position: int) -> int | None:
    """Index of the ``const {`` line a ``} = require(...)`` line at ``position`` closes."""
    for back in range(position - 1, max(-1, position - 40), -1):
        text = numbered[back][1]
        if _DESTRUCTURE_OPEN.search(text):
            return back
        if "{" in text or "}" in text or ";" in text:
            return None
    return None


_DESTRUCTURE_OPEN = re.compile(r"\b(?:const|let|var)\s*\{[^}]*$")
_JS_FROM_LINE = re.compile(r"""^\s*from\s*['"]""")


def _python_names(text: str) -> list[tuple[str, str]]:
    text = text.split("#", 1)[0].replace("(", " ").replace(")", " ").replace("\\", " ")
    names = []
    for item in text.split(","):
        words = item.split()
        if not words:
            continue
        if words[0] == "*":
            names.append(("*", "*"))
        elif re.fullmatch(r"[A-Za-z_]\w*", words[0]):
            local = words[2] if len(words) >= 3 and words[1] == "as" else words[0]
            names.append((local, words[0]))
    return names


def _python_statements(numbered: list[tuple[int, str]]) -> list[dict]:
    statements: list[dict] = []
    open_quote: str | None = None
    index = 0
    while index < len(numbered):
        number, line = numbered[index]
        index += 1
        if open_quote is None and "import" in line:
            from_match = _PY_FROM.match(line)
            if from_match:
                # A comment ends each physical line (``Foo,  # noqa``), so it
                # is dropped line by line, before the lines are joined.
                names_text, last = from_match.group(2).split("#", 1)[0], number
                # ``from x import (\n a,\n b,\n)`` and backslash continuations.
                while (names_text.count("(") > names_text.count(")") or names_text.rstrip().endswith("\\")) \
                        and index < len(numbered) and last - number < 80:
                    names_text += " " + numbered[index][1].split("#", 1)[0]
                    last = numbered[index][0]
                    index += 1
                statements.append({
                    "first_line": number, "last_line": last, "specifier": from_match.group(1),
                    "bindings": _python_names(names_text), "reexport": False,
                    "text": " ".join(f"from {from_match.group(1)} import {names_text}".split()),
                })
                continue
            import_match = _PY_IMPORT.match(line)
            if import_match:
                for item in import_match.group(1).split(","):
                    words = item.split()
                    if not words:
                        continue
                    module = words[0]
                    local = words[2] if len(words) >= 3 and words[1] == "as" else module.split(".", 1)[0]
                    statements.append({
                        "first_line": number, "last_line": number, "specifier": module,
                        "bindings": [(local, "*" if len(words) >= 3 else "")], "reexport": False,
                        "text": line.strip(),
                    })
                continue
        if '"""' in line or "'''" in line:
            open_quote = triple_quote_state(line, open_quote)
    return statements


def import_statements(path: str, numbered: list[tuple[int, str]]) -> list[dict]:
    """The import statements of a file, in line order.

    ``numbered`` is ``[(line number, text)]``. Each statement is
    ``{first_line, last_line, specifier, bindings, reexport, text}`` where
    ``bindings`` lists ``(local name, imported name)``: the imported name is
    ``default`` (a default import), ``*`` (a namespace or ``import x as y``),
    ``""`` (``import x.y``: the top package), or the member's own name.
    Docstrings and block comments are skipped, so usage examples are not
    imports.
    """
    language = language_of(path)
    if language == "js":
        return _js_statements(numbered)
    if language == "python":
        return _python_statements(numbered)
    return []


# ``require(mod)``, ``import(name)``, ``importlib.import_module(name)``,
# ``__import__(name)``: an import whose module is computed at run time.
_JS_DYNAMIC_CALL = re.compile(r"(?<![\w$.])(require|import)\(")
_PY_DYNAMIC_CALL = re.compile(r"(?<![\w.])((?:importlib\.)?import_module|__import__)\(")
# A module written as one plain string (``require('./x')``, ``import(`./x`)``)
# is a static import; anything else (``require(mod)``,
# ``require(path.join(dir, name))``, ``'pkg.' + name``) is an expression.
_STATIC_ARGUMENT = re.compile(r"""\s*(?:'[^'\\\n]*'|"[^"\\\n]*"|`[^`$\\\n]*`)\s*(?:,|$)""", re.DOTALL)


def _code_part(line: str, marker: str, quotes: str) -> str:
    """``line`` up to a comment ``marker`` that is outside string literals
    (``'http://x'`` and ``'# tag'`` are strings, not comments)."""
    quote = None
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in quotes:
            quote = char
        elif line.startswith(marker, index):
            return line[:index]
        index += 1
    return line


def _call_argument(code: str, start: int) -> str | None:
    """The text between the parenthesis at ``start`` and its match (nested
    calls and strings included), or None when it does not close on the line."""
    depth, quote = 0, None
    for index in range(start, min(len(code), start + 400)):
        char = code[index]
        if quote:
            if char == "\\":
                continue
            if char == quote and code[index - 1] != "\\":
                quote = None
            continue
        if char in "'\"`":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return code[start + 1:index]
    return None


def dynamic_imports(path: str, numbered: list[tuple[int, str]]) -> list[dict]:
    """Imports whose module is an expression (``require(mod)`` in
    lib/view.js loading a template engine): ``{line, text}``. Their target
    cannot be resolved statically, so no graph edge exists for them.
    Comments, docstrings and block comments are skipped; comment markers
    inside strings (``'http://x'``) are not comments."""
    language = language_of(path)
    pattern = _JS_DYNAMIC_CALL if language == "js" else _PY_DYNAMIC_CALL if language == "python" else None
    if pattern is None:
        return []
    found: list[dict] = []
    in_comment = False
    open_quote: str | None = None
    for number, line in numbered:
        stripped = line.strip()
        if language == "js":
            if in_comment:
                in_comment = "*/" not in stripped
                continue
            if stripped.startswith("/*") and "*/" not in stripped[2:]:
                in_comment = True
                continue
            if not stripped or stripped.startswith(("//", "*")):
                continue
            code = _code_part(line, "//", "'\"`")
        else:
            if open_quote is not None or not stripped or stripped.startswith("#"):
                if '"""' in line or "'''" in line:
                    open_quote = triple_quote_state(line, open_quote)
                continue
            if '"""' in line or "'''" in line:
                open_quote = triple_quote_state(line, open_quote)
            code = _code_part(line, "#", "'\"")
        for match in pattern.finditer(code):
            argument = _call_argument(code, match.end() - 1)
            if argument is None or not argument.strip() or _STATIC_ARGUMENT.match(argument):
                continue
            text = " ".join(argument.split())
            text = text if len(text) <= 80 else text[:79] + "…"
            found.append({"line": number, "text": f"{match.group(1)}({text})"})
            break
    return found[:12]


# Specifiers a bundler or tsconfig maps to local code (``@/components``,
# ``~/lib``, ``#internal``, ``$lib/utils``) or to a generated module
# (``virtual:pwa-register``): never a package name.
_JS_ALIAS = re.compile(r"^(?:@/|~|#|\$|[A-Za-z][\w+.-]*:)")


def is_js_alias(specifier: str) -> bool:
    text = str(specifier or "").strip()
    return bool(_JS_ALIAS.match(text)) and not text.startswith("node:")


def js_package_name(specifier: str) -> str | None:
    """``router`` for ``router``, ``@scope/pkg`` for ``@scope/pkg/sub``; None for a relative, URL or alias path."""
    text = str(specifier or "").strip()
    if not text or text.startswith((".", "/")) or is_js_alias(text):
        return None
    parts = text.split("/")
    if text.startswith("@"):
        return "/".join(parts[:2]) if len(parts) >= 2 and parts[1] else None
    return parts[0]


def classify_specifier(path: str, specifier: str) -> tuple[str, str | None]:
    """``(kind, package)`` of a specifier no graph edge resolved.

    ``kind`` is ``relative`` (a local path the graph did not resolve),
    ``alias`` (``@/components/Button``, ``$lib/x``: a bundler or tsconfig
    path the graph did not resolve), ``builtin`` (a Node.js core module or
    the Python standard library) or ``package`` (a bare name, checked
    against the manifests by the caller; an undeclared one is unresolved,
    it may be an alias such as ``src/utils``).
    """
    language = language_of(path)
    text = str(specifier or "")
    if language == "python":
        if text.startswith("."):
            return "relative", None
        top = text.split(".", 1)[0]
        return ("builtin", top) if top in PYTHON_STDLIB else ("package", top)
    if text.startswith("node:"):
        return "builtin", text
    if is_js_alias(text):
        return "alias", None
    package = js_package_name(text)
    if package is None:
        return "relative", None
    if package in NODE_BUILTINS:
        return "builtin", package
    return "package", package


# ---------------------------------------------------------------------------
# The declared dependencies of a repository (cached briefly)
# ---------------------------------------------------------------------------

_INDEX_TTL_SECONDS = 120.0
_INDEX_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}


def invalidate(repo_id: str) -> None:
    for key in [key for key in _INDEX_CACHE if key[0] == repo_id]:
        _INDEX_CACHE.pop(key, None)


# A manifest in one of these folders describes a subproject (an example
# application, a test fixture, the docs build), not the repository's code.
_SUBPROJECT_DIR = re.compile(r"(?:^|/)(?:examples?|tests?|docs?|benchmarks?|fixtures?)/")


def is_subproject_manifest(path: str) -> bool:
    return bool(_SUBPROJECT_DIR.search(str(path or "")))


def _manifest_rank(path: str) -> tuple:
    depth = path.count("/")
    noisy = is_subproject_manifest(path)
    return noisy, depth, posixpath.basename(path) != "package.json" and posixpath.basename(path) != "pyproject.toml", path


_PROJECT_TABLES = {"pyproject.toml": ("project", "tool.poetry"), "setup.cfg": ("metadata",)}


def _manifest_project_name(path: str, text: str) -> tuple[str, str] | None:
    """``(ecosystem, name)`` the manifest publishes this project as, or None."""
    name = posixpath.basename(path)
    if name == "package.json":
        try:
            value = json.loads(text).get("name")
        except (ValueError, AttributeError, RecursionError):
            return None
        return ("npm", value) if isinstance(value, str) and value else None
    tables, table = _PROJECT_TABLES.get(name, ()), ""
    for line in str(text or "").split("\n"):
        header = _TOML_TABLE.match(line)
        if header:
            table = header.group(1).strip()
            continue
        entry = _TOML_KEY_VALUE.match(line) if table in tables else None
        if entry and entry.group(1) == "name":
            value = entry.group(2).split("#", 1)[0].strip().strip("\"'").strip()
            return ("python", value) if re.fullmatch(r"[A-Za-z0-9][\w.-]*", value) else None
    return None


async def _own_python_packages(store, repo_id: str, stage_sql: str, stage_args: list) -> set[str]:
    """Top-level Python packages of the repository: ``src/<pkg>/__init__.py``
    and ``<pkg>/__init__.py`` at the root."""
    rows = await store.fetch_all(
        "SELECT DISTINCT file_path FROM chunks WHERE repo_id = ? AND ("
        "(file_path GLOB '*/__init__.py' AND file_path NOT GLOB '*/*/__init__.py') OR "
        "(file_path GLOB 'src/*/__init__.py' AND file_path NOT GLOB 'src/*/*/__init__.py'))"
        f"{stage_sql} LIMIT 50",
        [repo_id, *stage_args],
    )
    names = set()
    for row in rows or []:
        parts = str(row.get("file_path") or "").split("/")
        package = parts[-2] if len(parts) >= 2 else ""
        if package.isidentifier() and not is_subproject_manifest(package + "/"):
            names.add(package)
    return names


async def dependency_index(store, repo_id: str, *, staging_prefix: str | None = None) -> dict:
    """Declared dependencies of a repository, from its indexed manifests.

    Returns ``{"manifests": [paths], "npm": {name: [dependency]},
    "python": {import name (lowercase): [dependency]}, "local": {name:
    [dependency]}}``. ``local`` holds npm entries whose version is a
    ``workspace:``/``file:``/``link:``/``portal:`` reference, or that name
    one of the repository's own packages: packages of this repository, never
    external code. ``own`` lists those own package names (a top-level Python
    package folder, the name a root or non-subproject manifest publishes),
    which are never external: an example's manifest that depends on
    ``flask`` does not make the Flask repository's ``flask`` a download.
    Cached for two minutes per repository (indexing invalidates it).
    """
    key = (repo_id, staging_prefix or "")
    cached = _INDEX_CACHE.get(key)
    now = time.monotonic()
    if cached and now - cached[0] < _INDEX_TTL_SECONDS:
        return cached[1]
    stage_sql, stage_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    likes = ["%package.json", "%pyproject.toml", "%setup.cfg", "%setup.py", "%requirements%.txt"]
    # Shallowest first, so the root manifests are read even when hundreds of
    # examples/*/package.json exist (ranked in full below).
    rows = await store.fetch_all(
        f"SELECT file_path FROM chunks WHERE repo_id = ? AND ({' OR '.join('file_path LIKE ?' for _ in likes)})"
        f"{stage_sql} GROUP BY file_path "
        "ORDER BY length(file_path) - length(replace(file_path, '/', '')), file_path LIMIT 400",
        [repo_id, *likes, *stage_args],
    )
    manifests = sorted(
        (str(row.get("file_path") or "") for row in rows if is_manifest_path(str(row.get("file_path") or ""))),
        key=_manifest_rank,
    )[:MAX_MANIFESTS]
    index: dict = {"manifests": manifests, "npm": {}, "python": {}, "local": {}}
    try:
        own = {("python", name) for name in await _own_python_packages(store, repo_id, stage_sql, stage_args)}
    except Exception as error:
        logger.debug("Package folders unavailable (%s)", type(error).__name__)
        own = set()
    if manifests:
        from retrieval.code_search import indexed_file_lines

        files = await indexed_file_lines(store, repo_id, manifests, staging_prefix=staging_prefix)
        texts = {}
        for path in manifests:
            lines = files.get(path) or {}
            if lines:
                texts[path] = "\n".join(lines.get(number, "") for number in range(1, max(lines) + 1))
        for path, text in texts.items():
            published = _manifest_project_name(path, text) if not is_subproject_manifest(path) else None
            if published and published[0] == "npm":
                own.add(published)
            elif published:
                own.update(("python", name) for name in python_import_names(published[1]))
        own_npm = {name for ecosystem, name in own if ecosystem == "npm"}
        own_python = {name.lower() for ecosystem, name in own if ecosystem == "python"}
        for path, text in texts.items():
            for dependency in parse_manifest(path, text):
                if dependency["ecosystem"] == "npm" and (
                        is_local_version(dependency.get("version")) or dependency["name"] in own_npm):
                    index["local"].setdefault(dependency["name"], []).append(dependency)
                elif dependency["ecosystem"] == "npm":
                    index["npm"].setdefault(dependency["name"], []).append(dependency)
                else:
                    for name in python_import_names(dependency["name"]):
                        if name.lower() not in own_python:
                            index["python"].setdefault(name.lower(), []).append(dependency)
    index["own"] = sorted({name for _, name in own})
    _INDEX_CACHE[key] = (now, index)
    if len(_INDEX_CACHE) > 256:
        oldest = min(_INDEX_CACHE, key=lambda item: _INDEX_CACHE[item][0])
        _INDEX_CACHE.pop(oldest, None)
    return index


_LOCAL_VERSION = re.compile(r"^\s*(?:workspace|file|link|portal):")


def is_local_version(version: str | None) -> bool:
    """``workspace:*``, ``file:../ui``: a package of this repository, not a download."""
    return bool(_LOCAL_VERSION.match(str(version or "")))


def declared_package(index: dict, ecosystem: str, name: str, near_path: str | None = None) -> dict | None:
    """The manifest entry declaring ``name``: the manifest nearest ``near_path`` first, then the root.

    For a file (``near_path``), a subproject's manifest (examples/celery/
    pyproject.toml) counts only for files inside that subproject."""
    entries = (index.get(ecosystem) or {}).get(name if ecosystem == "npm" else str(name).lower()) or []
    directory = posixpath.dirname(near_path or "")
    if near_path:
        entries = [entry for entry in entries if not is_subproject_manifest(entry["manifest_path"])
                   or directory.startswith(posixpath.dirname(entry["manifest_path"]) + "/")
                   or directory == posixpath.dirname(entry["manifest_path"])]
    if not entries:
        return None

    def distance(entry: dict) -> tuple:
        manifest_dir = posixpath.dirname(entry["manifest_path"])
        inside = not manifest_dir or directory == manifest_dir or directory.startswith(manifest_dir + "/")
        runtime = entry["section"] in {"dependencies", "requirements", "install_requires", "peerDependencies"}
        # A requirements file pins an environment (tooling, tests); the
        # package's own manifest (pyproject.toml, setup.cfg) declares it.
        pinned_environment = bool(_REQUIREMENTS_NAME.match(posixpath.basename(entry["manifest_path"])))
        return (not inside, -len(manifest_dir) if inside else len(manifest_dir), not runtime, pinned_environment,
                entry["manifest_line"])
    return sorted(entries, key=distance)[0]


def all_packages(index: dict) -> list[tuple[str, dict]]:
    """``(import name, dependency)`` for every declared package, once each."""
    found: dict[tuple[str, str], dict] = {}
    for ecosystem in ("npm", "python"):
        for name, entries in (index.get(ecosystem) or {}).items():
            if entries:
                found.setdefault((ecosystem, name), declared_package(index, ecosystem, name) or entries[0])
    return [(name, entry) for (_, name), entry in found.items()]


def describe_package(dependency: dict) -> str:
    """``router ^2.2.0 (package.json:57)``."""
    version = f" {dependency['version']}" if dependency.get("version") else ""
    return f"{dependency['name']}{version} ({dependency['manifest_path']}:{dependency['manifest_line']})"


def package_reference(dependency: dict) -> dict:
    """The fields an answer reference or import map carries for a package."""
    return {
        "package": dependency["name"], "version": dependency.get("version"), "ecosystem": dependency.get("ecosystem"),
        "manifest_path": dependency["manifest_path"], "manifest_line": dependency["manifest_line"],
    }


# ---------------------------------------------------------------------------
# Where a repository imports a package
# ---------------------------------------------------------------------------

_FTS_WORD = re.compile(r"[^\W_]+")
MAX_IMPORT_SCAN_ROWS = 300


def _import_phrases(ecosystem: str, name: str) -> list[str]:
    tokens = " ".join(_FTS_WORD.findall(name.lower()))
    if not tokens:
        return []
    if ecosystem == "npm":
        return [f"require {tokens}", f"from {tokens}", f"import {tokens}"]
    return [f"import {tokens}", f"from {tokens}"]


def _package_of_statement(path: str, statement: dict) -> tuple[str, str] | None:
    kind, package = classify_specifier(path, statement["specifier"])
    if kind != "package" or not package:
        return None
    return ("npm" if language_of(path) == "js" else "python"), (package if language_of(path) == "js" else package.lower())


async def package_import_sites(store, repo_id: str, packages: list[tuple[str, str]], *,
                               staging_prefix: str | None = None, limit_rows: int = MAX_IMPORT_SCAN_ROWS) -> list[dict]:
    """Lines of indexed code that import the given ``(ecosystem, package)`` pairs.

    Returns ``{file_path, line, last_line, package, ecosystem, bindings,
    text, row}`` in file and line order (``row`` is the chunk holding the
    line, for cutting a window). The full-text index narrows the sections
    (``require('router')`` is indexed as "require router"); the statement
    parser confirms each line.
    """
    from retrieval.code_search import evidence_candidate_rows

    wanted = {(ecosystem, name if ecosystem == "npm" else name.lower()) for ecosystem, name in packages}
    needles = [phrase for ecosystem, name in wanted for phrase in _import_phrases(ecosystem, name)]
    if not needles:
        return []
    rows, _ = await evidence_candidate_rows(store, repo_id, needles, staging_prefix=staging_prefix, limit=limit_rows)
    sites: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for row in rows:
        path = str(row.get("file_path") or "")
        if language_of(path) is None:
            continue
        start = int(row.get("start_line") or 1)
        numbered = list(enumerate(str(row.get("content") or "").split("\n"), start))
        for statement in import_statements(path, numbered):
            found = _package_of_statement(path, statement)
            if not found or found not in wanted or (path, statement["first_line"]) in seen:
                continue
            seen.add((path, statement["first_line"]))
            sites.append({
                "file_path": path, "line": statement["first_line"], "last_line": statement["last_line"],
                "ecosystem": found[0], "package": found[1], "bindings": statement["bindings"],
                "text": statement["text"], "row": row,
            })
    return sorted(sites, key=lambda site: (site["file_path"], site["line"]))


# ---------------------------------------------------------------------------
# Matching words and paths to declared packages
# ---------------------------------------------------------------------------

_STEM_SUFFIXES = ("ings", "ing", "ers", "er", "ed", "es", "s")
# Path segments that name a layout, never a package.
_LAYOUT_SEGMENTS = frozenset({
    "lib", "libs", "src", "source", "app", "apps", "index", "main", "core", "utils", "util", "test", "tests", "spec",
    "dist", "build", "packages", "package", "internal", "public", "private", "common", "shared", "init", "__init__",
    "mod", "module", "modules", "node_modules", "site-packages", "vendor",
})


def word_stem(word: str) -> str:
    """A crude stem shared by a word's forms: routing, router, route -> "rout";
    retries, retry -> "retry"."""
    text = str(word or "").lower()
    if text.endswith("ies") and len(text) > 4:
        return text[:-3] + "y"
    for suffix in _STEM_SUFFIXES:
        if text.endswith(suffix) and len(text) - len(suffix) >= 4:
            text = text[: -len(suffix)]
            break
    if text.endswith("e") and len(text) > 4:
        text = text[:-1]
    return text


# Folders a package manager installs packages into: a path inside one is
# that package's code, never this repository's.
_INSTALL_DIRS = ("node_modules", "site-packages", "dist-packages")


def installed_package(path: str) -> str | None:
    """``router`` for ``node_modules/router/index.js``, ``@scope/pkg`` for
    ``node_modules/@scope/pkg/x.js``, ``yaml`` for
    ``.venv/lib/python3.12/site-packages/yaml/loader.py``; None otherwise."""
    parts = [part for part in str(path or "").strip("/").split("/") if part]
    positions = [position for position, part in enumerate(parts[:-1]) if part in _INSTALL_DIRS]
    if not positions:
        return None
    rest = parts[positions[-1] + 1:]
    if rest[0].startswith("@"):
        return "/".join(rest[:2]) if len(rest) > 2 else None
    return rest[0] if len(rest) > 1 else rest[0].split(".", 1)[0]


def path_package_candidates(path: str) -> list[str]:
    """The file stem and its folder, nearest the file first: the names a
    path that is not in the index could share with a declared package
    (``lib/router/index.js`` -> ``router``). A name match is only a hint."""
    parts = [part for part in str(path or "").strip("/").split("/") if part]
    if not parts:
        return []
    candidates = [parts[-1].split(".", 1)[0], *parts[-2:-1]]
    return [item for item in dict.fromkeys(candidates) if item and item.lower() not in _LAYOUT_SEGMENTS]


def match_package_name(index: dict, word: str, *, near_path: str | None = None, exact_case: bool = False) -> dict | None:
    """The declared package named ``word`` (npm name or Python import name).

    With ``exact_case`` a Python import name must match in case too
    (``Flask`` the class is not ``flask`` the package)."""
    found = declared_package(index, "npm", word, near_path)
    if found:
        return found
    found = declared_package(index, "python", word, near_path)
    if found and exact_case and word not in python_import_names(found["name"]):
        return None
    return found


def _reexport_phrases(name: str) -> list[str]:
    tokens = " ".join(_FTS_WORD.findall(name.lower()))
    return [f"exports {tokens}", f"as {tokens}"] if tokens else []


async def reexport_sites(store, repo_id: str, index: dict, names: list[str], *,
                         staging_prefix: str | None = None, limit_rows: int = MAX_IMPORT_SCAN_ROWS) -> list[dict]:
    """Lines that re-export a declared package under one of ``names``:
    ``exports.static = require('serve-static')``, ``export {default as
    static} from 'serve-static'``. Same shape as ``package_import_sites``.
    One full-text lookup with two phrases per name, whatever the number of
    declared packages."""
    from retrieval.code_search import evidence_candidate_rows

    wanted = set(names)
    needles = [phrase for name in dict.fromkeys(names) for phrase in _reexport_phrases(name)]
    if not needles:
        return []
    rows, _ = await evidence_candidate_rows(store, repo_id, needles, staging_prefix=staging_prefix, limit=limit_rows)
    sites: list[dict] = []
    for row in rows:
        path = str(row.get("file_path") or "")
        if language_of(path) != "js":
            continue
        numbered = list(enumerate(str(row.get("content") or "").split("\n"), int(row.get("start_line") or 1)))
        for statement in import_statements(path, numbered):
            found = _package_of_statement(path, statement) if statement["reexport"] else None
            if not found or not declared_package(index, *found, path):
                continue
            if any(local in wanted for local, _ in statement["bindings"]):
                sites.append({
                    "file_path": path, "line": statement["first_line"], "last_line": statement["last_line"],
                    "ecosystem": found[0], "package": found[1], "bindings": statement["bindings"],
                    "text": statement["text"], "row": row,
                })
    return sorted(sites, key=lambda site: (site["file_path"], site["line"]))


async def _indexed_folder(store, repo_id: str, path: str, staging_prefix: str | None) -> bool:
    """Whether the folder of ``path`` holds indexed files of this repository."""
    folder = str(path or "").strip("/").rsplit("/", 1)[0] if "/" in str(path or "").strip("/") else ""
    if not folder:
        return False
    escaped = folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    staging_sql, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    try:
        rows = await store.fetch_all(
            f"SELECT 1 AS found FROM chunks WHERE repo_id = ? AND file_path LIKE ? ESCAPE '\\'{staging_sql} LIMIT 1",
            [repo_id, f"{escaped}/%", *staging_args],
        )
    except Exception:
        return False
    return bool(rows)


async def packages_for_paths(store, repo_id: str, paths: list[str], *, index: dict | None = None,
                             staging_prefix: str | None = None, sites: list[dict] | None = None) -> tuple[dict[str, dict], list[dict]]:
    """The declared package each path that is not in the index belongs to or resembles.

    ``matched`` says how sure that is:

    * ``installed``: the path is inside ``node_modules/<pkg>/`` or
      ``site-packages/<pkg>/``; it is that package's code.
    * ``name``: the file stem or its folder equals a declared package
      (``lib/router/index.js``, ``router``). Only a hint: ``src/lib/stripe.ts``
      may be an invented file of this repository.
    * ``import``: the repository re-exports a package under the file's exact
      stem (``exports.static = require('serve-static')`` for
      ``lib/static.js``). Also a hint.

    Workspace packages (``"ui": "workspace:*"``) are this repository's code
    and never match. Returns ``({path: {dependency, matched, imported_as,
    site}}, re-export sites read)``; a path that matches nothing is left out.
    """
    if index is None:
        index = await dependency_index(store, repo_id, staging_prefix=staging_prefix)
    found: dict[str, dict] = {}
    if not index.get("npm") and not index.get("python"):
        return found, sites or []
    unmatched: list[str] = []
    for path in paths:
        installed = installed_package(path)
        dependency = match_package_name(index, installed) if installed else None
        if dependency:
            found[path] = {"dependency": dependency, "matched": "installed", "imported_as": None, "site": None}
            continue
        if installed:
            continue
        candidates = path_package_candidates(path)
        folder = path.strip("/").split("/")[-2] if path.strip("/").count("/") else None
        if folder in candidates and await _indexed_folder(store, repo_id, path, staging_prefix):
            # ``src/flask/aplication.py``: a folder of this repository (its
            # own package ``flask``) is not the package it is named like.
            candidates = [candidate for candidate in candidates if candidate != folder]
        for candidate in candidates:
            dependency = match_package_name(index, candidate, near_path=path, exact_case=True)
            if dependency:
                found[path] = {"dependency": dependency, "matched": "name", "imported_as": None, "site": None}
                break
        else:
            unmatched.append(path)
    # Only a code file can be what the repository re-exports a package as
    # (``lib/static.js``); ``CONTRIBUTING.md`` never is.
    stems = {path: path.rsplit("/", 1)[-1].split(".", 1)[0] for path in unmatched if language_of(path) == "js"}
    if stems and sites is None:
        sites = await reexport_sites(store, repo_id, index, list(stems.values()), staging_prefix=staging_prefix)
    for path, stem in stems.items():
        for site in sites or []:
            if not any(local == stem for local, _ in site["bindings"]):
                continue
            dependency = declared_package(index, site["ecosystem"], site["package"], site["file_path"])
            if dependency:
                found[path] = {"dependency": dependency, "matched": "import", "imported_as": stem,
                               "site": f"{site['file_path']}:{site['line']}"}
                break
    return found, sites or []


_RUNTIME_SECTIONS = frozenset({"dependencies", "requirements", "install_requires", "peerDependencies"})


def is_runtime_dependency(dependency: dict) -> bool:
    return dependency.get("section") in _RUNTIME_SECTIONS
