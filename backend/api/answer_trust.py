"""What an answer can honestly claim: code names that exist, incomplete
answers, and why a model failed.

* ``find_unverified_identifiers`` looks every backticked code name of an
  answer up in the indexed code (an FTS probe plus an exact-word check), so
  an invented method or subclass is flagged instead of sitting under the
  reference check.
* ``continuation_base`` / ``join_continuation`` append the rest of an answer
  that stopped at the output limit to the same message.
* ``describe_answer_failure`` / ``describe_model_switch`` name the model
  failure in words the chat can show.
* ``answer_check_entry`` / ``restore_answer_check`` keep these results with
  the stored message (in its ``tool_calls`` JSON, so no schema change), so a
  reloaded conversation shows the same checks and notices.
"""

import builtins
import logging
import re

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Code names that occur nowhere in the indexed code
# ---------------------------------------------------------------------------

_FENCED = re.compile(r"```.*?(?:```|$)", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_CALL_ARGUMENTS = re.compile(r"\([^()]*\)$")
_RECEIVER = re.compile(r"^(?:self|cls|this)\.")
_DOTTED_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:(?:\.|::)[A-Za-z_$][\w$]*)*")
_NAME_SEPARATOR = re.compile(r"\.|::")
_MAX_NAMES = 40
_MAX_FLAGS = 20

# Names an answer can mention that are not repository code: language
# builtins, standard-library and platform names. Only names that pass the
# symbol shape test (snake_case, camelCase, multi-hump PascalCase) need to be
# listed. Python's builtins (TypeError, isinstance, ...) are added below.
_KNOWN_NAMES = frozenset({
    # JavaScript and web platform
    "setTimeout", "clearTimeout", "setInterval", "clearInterval", "setImmediate", "queueMicrotask",
    "requestAnimationFrame", "cancelAnimationFrame", "addEventListener", "removeEventListener", "dispatchEvent",
    "hasOwnProperty", "toString", "valueOf", "toLowerCase", "toUpperCase", "forEach", "indexOf", "lastIndexOf",
    "startsWith", "endsWith", "padStart", "padEnd", "toFixed", "parseInt", "parseFloat", "isNaN", "isFinite",
    "encodeURIComponent", "decodeURIComponent", "encodeURI", "decodeURI", "structuredClone", "getElementById",
    "querySelector", "querySelectorAll", "createElement", "appendChild", "innerHTML", "textContent",
    "localStorage", "sessionStorage", "readFileSync", "writeFileSync", "existsSync", "readFile", "writeFile",
    "createServer", "createReadStream", "createWriteStream", "nextTick", "fromEntries", "getOwnPropertyNames",
    "defineProperty", "getPrototypeOf", "setPrototypeOf", "isArray", "AbortController", "AbortSignal",
    "ReadableStream", "WritableStream", "TransformStream", "TextDecoder", "TextEncoder", "ArrayBuffer",
    "Uint8Array", "URLSearchParams", "FormData", "XMLHttpRequest", "WeakMap", "WeakSet", "WeakRef", "BigInt",
    "EventEmitter", "useState", "useEffect", "useMemo", "useCallback", "useRef", "useContext", "useReducer",
    "useLayoutEffect", "console.log", "module.exports", "process.env", "instanceof", "typeof",
    # Python standard library and typing
    "exc_info", "get_type_hints", "lru_cache", "cached_property", "update_wrapper", "default_factory",
    "TypeVar", "ParamSpec", "TypedDict", "NamedTuple", "TypeAlias", "TypeGuard", "AsyncIterator",
    "AsyncGenerator", "AsyncIterable", "ContextManager", "AsyncContextManager", "MutableMapping",
    "MutableSequence", "OrderedDict", "DefaultDict", "ChainMap", "SimpleNamespace", "ThreadPoolExecutor",
    "ProcessPoolExecutor", "BytesIO", "StringIO", "TextIOWrapper", "IntEnum", "StrEnum", "IntFlag",
    "PurePath", "PosixPath", "HTTPStatus", "ABCMeta", "ContextVar", "TracebackType", "ModuleType",
    "FunctionType", "MethodType", "MappingProxyType", "NoneType", "TestCase", "MagicMock", "AsyncMock",
    "setUp", "tearDown", "assertEqual", "assertRaises", "assertTrue", "assertFalse", "assertIn",
    "async_generator", "contextmanager", "dataclass", "abstractmethod", "staticmethod", "classmethod", "TYPE_CHECKING",
    # Folders package managers and tools create, never repository symbols
    # ("the package lives in node_modules").
    "node_modules", "site_packages", "dist_packages", "bower_components", "jspm_packages", "web_modules",
})
_BUILTIN_NAMES = frozenset(name for name in dir(builtins) if not name.startswith("_"))
# A dotted name called through one of these (``asyncio.create_task``,
# ``Promise.allSettled``, ``fs.readFileSync``) is standard-library, platform
# or well-known third-party code, not a repository symbol, so it is not looked
# up, unless the repository indexes a module or folder of that name (Flask's
# ``flask/json/``).
_PLATFORM_MODULES = frozenset({
    # Python standard library
    "abc", "argparse", "array", "ast", "asyncio", "atexit", "base64", "binascii", "bisect", "builtins", "calendar",
    "codecs", "collections", "concurrent", "configparser", "contextlib", "contextvars", "copy", "csv", "ctypes",
    "dataclasses", "datetime", "decimal", "difflib", "email", "enum", "errno", "fnmatch", "fractions", "functools",
    "gc", "getpass", "glob", "gzip", "hashlib", "heapq", "hmac", "html", "http", "importlib", "inspect", "io",
    "ipaddress", "itertools", "json", "locale", "logging", "math", "mimetypes", "multiprocessing", "numbers",
    "operator", "os", "pathlib", "pickle", "platform", "pprint", "queue", "random", "re", "secrets", "select",
    "selectors", "shlex", "shutil", "signal", "socket", "sqlite3", "ssl", "statistics", "string", "struct",
    "subprocess", "sys", "tarfile", "tempfile", "textwrap", "threading", "time", "timeit", "traceback", "types",
    "typing", "unicodedata", "unittest", "urllib", "uuid", "warnings", "weakref", "xml", "zipfile", "zlib",
    # JavaScript globals and Node.js core modules
    "Array", "Atomics", "BigInt", "Buffer", "Date", "Error", "Intl", "JSON", "Map", "Math", "Number", "Object",
    "Promise", "Proxy", "Reflect", "RegExp", "Set", "String", "Symbol", "WebAssembly", "child_process", "console",
    "crypto", "dns", "document", "events", "fs", "globalThis", "https", "navigator", "net", "path", "performance",
    "process", "readline", "stream", "url", "util", "window",
    # Well-known third-party libraries
    "np", "numpy", "pd", "pandas", "pytest", "React", "ReactDOM",
})


def _looks_like_repo_symbol(part: str) -> bool:
    """Whether a name is shaped like a repository code symbol worth looking up.

    Conservative on purpose: snake_case, UPPER_SNAKE, _private, camelCase and
    multi-hump PascalCase names (``send_request``, ``BlueprintApp``) are
    checked; plain words (``request``, ``Flask``), dunders, short names and
    well-known builtins never are, because flagging them would be noise.
    """
    if len(part) < 4 or part in _KNOWN_NAMES or part in _BUILTIN_NAMES:
        return False
    if part.startswith("__") and part.endswith("__"):
        return False
    core = part.strip("_$")
    if len(core) < 3 or not re.search(r"[A-Za-z]", core):
        return False
    if "_" in core:
        return True
    if part.startswith("_"):
        return True
    if not re.search(r"[a-z]", core):
        return False  # an acronym such as HTTP or JSON
    return bool(re.search(r"[A-Z]", core[1:]))


def answer_code_names(answer: str) -> list[dict]:
    """Backticked code names in an answer (outside fenced code) that look like repository symbols.

    Returns ``{text, names}``: the exact backticked text and the symbol-like
    parts to look up. ``self._set_timeout(request)`` checks ``_set_timeout``;
    ``BaseClient.send_request`` checks both parts. File references, shell
    commands and expressions are skipped. A name called through a
    standard-library module or platform global (``asyncio.create_task``) also
    carries ``module``, which the lookup checks first.
    """
    from api.query_router import parse_reference

    visible = _FENCED.sub(" ", str(answer or ""))
    found: dict[str, dict] = {}
    for match in _INLINE_CODE.finditer(visible):
        text = match.group(1).strip()
        if not text or text in found or parse_reference(text):
            continue
        name = _CALL_ARGUMENTS.sub("", text).lstrip("@")
        name = _RECEIVER.sub("", name)
        if not _DOTTED_NAME.fullmatch(name):
            continue
        segments = _NAME_SEPARATOR.split(name)
        parts = [part for part in segments if _looks_like_repo_symbol(part)]
        if parts:
            found[text] = {"text": text, "names": list(dict.fromkeys(parts))}
            if len(segments) > 1 and segments[0] in _PLATFORM_MODULES:
                found[text]["module"] = segments[0]
            elif len(segments) > 1:
                # ``werkzeug.routing.MapAdapter``: maybe a declared package.
                found[text]["root"] = segments[0]
    return list(found.values())


# Saying that a name or path is missing ("`lib/router/index.js` is not in
# this repository", "I did not retrieve `validate_token`", "there is no
# `x.js`") counts only when the absence phrase is about that name: the name
# is the subject or object of the phrase within the same clause, joined to it
# only by other names and connecting words. "`lru.ts` evicts the oldest entry;
# there is no TTL" or "`queue.js` drops jobs that don't exist" say nothing
# about the file being missing.
# Each repetition takes one whitespace character: ``\s+`` inside the repeated
# group backtracks exponentially on a padded table cell and blocks the server.
_LINK = (r"(?:\s|,|`[^`\n]*`|\([^()\n]*\)|\b(?:and|or|nor|both|either|also|the|a|an|any|file|files|folder|"
         r"folders|module|modules|path|paths|class|function|method|name|helper|code|itself)\b)*?")
_OBJECT_LINK = (r"(?:\s|,|:|`[^`\n]*`|\([^()\n]*\)|\b(?:and|or|nor|both|either|also|the|a|an|any|file|files|folder|"
                r"folders|module|modules|path|paths|class|function|method|name|helper|code|definition|declaration|"
                r"implementation|source|of|for|called|named|such|as|like|where|how|whether|what|which|is|are|"
                r"defined|declared)\b)*?")
_PLACE = (r"(?:this|the)\s+(?:repository|repo|index|indexed\s+(?:code|snapshot|files?)|codebase|project|"
          r"(?:retrieved\s+)?evidence|retrieved\s+code)\b")
_ABSENT_PREDICATE = re.compile(
    r"^" + _LINK + r"(?:"
    r"(?:is|are|was|were)\s+(?:not|absent)\s+(?:in|from|part\s+of|present\s+in|found\s+in|included\s+in|shown\s+in)\s+"
    + _PLACE +
    r"|(?:is|are|was|were)\s+not\s+(?:retrieved|indexed|listed|among|present|shown|found)\b"
    r"|(?:is|are|was|were)\s+(?:absent|missing|nonexistent)\b"
    r"|(?:does|do|did)\s+not\s+exist\b|(?:doesn't|don't|didn't)\s+exist\b|no\s+longer\s+exists?\b"
    r"|(?:does|do|did)\s+not\s+(?:appear|live|reside)\s+(?:in|at|under|among|anywhere)\b"
    r"|(?:doesn't|don't|didn't)\s+(?:appear|live|reside)\s+(?:in|at|under|among|anywhere)\b"
    # A hypothetical: "where `lib/router/layer.js` would come from if it existed".
    r"|would\s+\w+(?:\s+\w+){0,3}?\s+if\s+(?:it|they|that|this|those|these|either|both)(?:\s+files?)?\s+"
    r"(?:existed|were\s+(?:there|present|real))\b"
    r")",
    re.IGNORECASE,
)
_ABSENT_LEAD = re.compile(
    r"(?:\b(?:did\s+not|didn't|could\s+not|couldn't|cannot|can't|do\s+not|don't)\s+(?:retrieve|find|see|locate)"
    r"|\b(?:evidence|retrieved\s+(?:code|lines|files|evidence)|index)\s+(?:does|do)\s+not\s+(?:include|contain|show|have)"
    r"|\bno\s+(?:evidence|retrieved\s+code)\s+(?:of|for|shows)"
    r"|\bthere\s+(?:is|are|was|were)\s+no|\bno\s+such"
    r"|\b(?:does|do|did)\s+not\s+(?:live|reside)\s+(?:in|at|under)|\b(?:doesn't|don't|didn't)\s+(?:live|reside)\s+(?:in|at|under)"
    # "Routing is not in `lib/router/index.js`", "isn't under `x/`", "no longer lives in `x`".
    r"|\b(?:is|are|was|were)\s+not\s+(?:in|inside|under|within)|\b(?:isn't|aren't|wasn't|weren't)\s+(?:in|inside|under|within)"
    r"|\bno\s+longer\s+(?:lives?|resides?|is|are)\s+(?:in|at|under|inside)"
    # "Both files are absent from this repository's index: `a.js` and `b.js`."
    r"|\b(?:is|are|was|were)\s+(?:not|absent)\s+(?:in|from)\s+" + _PLACE + r"(?:'s\s+index)?\s*:"
    r"|(?P<neither>\bneither))" + _OBJECT_LINK + r"$",
    re.IGNORECASE,
)
# "Neither `a.js` nor `b.js` appears among them": the names, then the verb.
_NEITHER_VERB = re.compile(r"^" + _LINK + r"(?:exists?|appears?|is|are|was|were|lives?)\b", re.IGNORECASE)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z`*_(])")
# Clauses: a semicolon, a dash, or a comma that starts a new clause (not one
# that continues a list of names: "`a.js`, `b.js` and `c.js` are not ...").
_CLAUSE_BREAK = re.compile(r"\s*(?:;|—|–|\s-\s)\s*|,\s+(?!`|(?:and|or|nor)\s+`)")
_REFERENCE_SUFFIX = re.compile(r"^(?::L?\d+(?:\s*[-–]\s*L?\d+)?)?`?")


def _clauses(answer: str):
    for line in _FENCED.sub(" ", str(answer or "")).split("\n"):
        for sentence in _SENTENCE_BREAK.split(line):
            yield from _CLAUSE_BREAK.split(sentence)


def _absence_governs(clause: str, start: int, end: int) -> bool:
    """Whether the clause says that the name at ``clause[start:end]`` is missing."""
    prefix = clause[:start]
    prefix = prefix[:-1] if prefix.endswith("`") else prefix
    rest = _REFERENCE_SUFFIX.sub("", clause[end:], count=1)
    if _ABSENT_PREDICATE.match(rest):
        return True
    lead = _ABSENT_LEAD.search(prefix[-200:])
    if not lead:
        return False
    if lead.group("neither"):
        return "nor" in (lead.group(0) + rest).lower() and bool(_NEITHER_VERB.match(rest) or _ABSENT_PREDICATE.match(rest))
    return True


def names_presented_as_existing(answer: str) -> set[str]:
    """Backticked texts named at least once without the clause saying they are missing."""
    presented: set[str] = set()
    for clause in _clauses(answer):
        for match in _INLINE_CODE.finditer(clause):
            if not _absence_governs(clause, match.start(1), match.end(1)):
                presented.add(match.group(1).strip())
    return presented


def stated_absent(answer: str, text: str) -> bool:
    """Whether every place the answer names ``text`` says it is missing
    ("`lib/router/index.js` is not in this repository"), so the answer does
    not present it as existing. False when it is never named."""
    needle = str(text or "").strip().strip("`")
    if not needle:
        return False
    pattern = re.compile(rf"(?<![\w./-]){re.escape(needle)}(?![\w/-])")
    seen = False
    for clause in _clauses(answer):
        for match in pattern.finditer(clause):
            seen = True
            if not _absence_governs(clause, match.start(), match.end()):
                return False
    return seen


def _word_pattern(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")


_MODULE_FILE_EXTENSIONS = ("py", "pyi", "js", "mjs", "cjs", "ts", "tsx", "jsx")


async def _indexed_modules(store, repo_id: str, modules: list[str], known_paths: str = "") -> set[str]:
    """The ``modules`` the repository has as a folder or source file of that name.

    Paths already in the evidence (``known_paths``) are checked first, the
    rest in one statement. When the lookup fails, only the evidence counts:
    names called through the other modules are then not looked up, which
    can miss a flag but never adds a wrong one.
    """
    suffix = "|".join(_MODULE_FILE_EXTENSIONS)
    found = {
        module for module in modules
        if re.search(rf"(?:^|/){re.escape(module)}(?:/|\.(?:{suffix})$)", known_paths, re.MULTILINE)
    }
    rest = [module for module in modules if module not in found]
    if not rest:
        return found
    parts, args = [], []
    for module in rest:
        patterns = [f"*/{module}/*", *(f"*/{module}.{extension}" for extension in _MODULE_FILE_EXTENSIONS)]
        parts.append(
            "SELECT ? AS name WHERE EXISTS (SELECT 1 FROM chunks c WHERE c.repo_id = ? AND ("
            + " OR ".join(["('/' || c.file_path) GLOB ?"] * len(patterns)) + ") LIMIT 1)"
        )
        args.extend([module, repo_id, *patterns])
    try:
        rows = await store.fetch_all(" UNION ALL ".join(parts), args)
    except Exception as error:
        logger.debug("Module lookup unavailable (%s)", type(error).__name__)
        return found
    return found | {str(row.get("name") or "") for row in rows or [] if isinstance(row, dict)}


async def _repository_names(store, repo_id: str, candidates: list[dict], known_paths: str = "") -> list[dict]:
    """Drop names called through a standard-library module or platform global the repository does not have."""
    modules = list(dict.fromkeys(item["module"] for item in candidates if item.get("module")))
    if not modules:
        return candidates
    indexed = await _indexed_modules(store, repo_id, modules, known_paths)
    return [item for item in candidates if not item.get("module") or item["module"] in indexed]


async def _note_package_names(store, repo_id: str, candidates: list[dict], known_paths: str = "", *,
                              staging_prefix: str | None = None) -> list[dict]:
    """Mark names called through an external package the manifests declare.

    ``requests.fetch_all_pages`` is still looked up: the package's source is
    never in the index, so a name the repository itself never uses cannot be
    verified and is reported (an invented API is the failure that matters).
    A real one the repository uses (``werkzeug.routing.MapAdapter`` in a
    Flask checkout) occurs in its code and is not. The mark (``package``)
    lets the answer say the package's own source was not checked. Unlike a
    standard-library module, whose names are not reported, a third-party
    package is exactly where invented APIs come from. The root must match
    the import name in case: ``Flask.x`` is the class, not the ``flask``
    package. When the manifests cannot be read nothing is marked.
    """
    roots = list(dict.fromkeys(item["root"] for item in candidates if item.get("root")))
    if not roots:
        return candidates
    from retrieval import provenance

    try:
        index = await provenance.dependency_index(store, repo_id, staging_prefix=staging_prefix)
    except Exception as error:
        logger.debug("Dependency manifests unavailable (%s)", type(error).__name__)
        return candidates
    packages = {root: provenance.match_package_name(index, root, exact_case=True) for root in roots}
    packages = {root: dependency for root, dependency in packages.items() if dependency}
    if not packages:
        return candidates
    local = await _indexed_modules(store, repo_id, list(packages), known_paths)
    for item in candidates:
        dependency = packages.get(item.get("root"))
        if dependency and item["root"] not in local:
            item["package"] = dependency["name"]
    return candidates


async def _names_missing_from_index(store, repo_id: str, names: list[str]) -> set[str] | None:
    """Names that occur nowhere in the repository's indexed code, or None when the lookup failed.

    One statement of ``NOT EXISTS`` probes: FTS5 narrows the candidate
    chunks (it tokenizes ``send_request`` as the phrase "send request"), and
    a case-sensitive GLOB with identifier boundaries confirms the exact name
    in the content or the file path, so ``http11.send_request_headers`` does
    not count as ``send_request``.
    """
    if not names:
        return set()
    parts, args = [], []
    for name in names:
        boundary = f"*[^A-Za-z0-9_$]{name}[^A-Za-z0-9_$]*"
        parts.append(
            "SELECT ? AS name WHERE NOT EXISTS (SELECT 1 FROM chunks_fts JOIN chunks c ON c.rowid = chunks_fts.rowid "
            "WHERE chunks_fts MATCH ? AND c.repo_id = ? "
            "AND ((' ' || c.content || ' ') GLOB ? OR ('/' || c.file_path || '/') GLOB ?) LIMIT 1)"
        )
        args.extend([name, f'"{name}"', repo_id, boundary, boundary])
    try:
        rows = await store.fetch_all(" UNION ALL ".join(parts), args)
    except Exception as error:
        logger.debug("Identifier lookup unavailable (%s)", type(error).__name__)
        return None
    return {str(row.get("name") or "") for row in rows or [] if isinstance(row, dict)}


async def find_unverified_identifiers(store, repo_id: str | None, answer: str, evidence_chunks: list[dict], *,
                                      staging_prefix: str | None = None) -> list[dict]:
    """Backticked code names in ``answer`` that occur nowhere in the indexed code.

    Names shown in the evidence are known to exist and are not looked up.
    Returns ``[{text, names}]`` with only the missing names (and ``package``
    when the name is called through a declared external package, whose own
    source is not indexed); an empty list
    when everything was found or the lookup itself failed (never a guess).
    """
    if not repo_id:
        return []
    try:
        claims = await find_unimported_names(store, repo_id, answer, evidence_chunks, staging_prefix=staging_prefix)
    except Exception:
        logger.warning("Answer import-claim check failed", exc_info=True)
        claims = []
    flagged = await _names_not_in_index(store, repo_id, answer, evidence_chunks, staging_prefix=staging_prefix)
    flagged_texts = {item["text"] for item in flagged}
    return [*flagged, *(item for item in claims if item["text"] not in flagged_texts)][:_MAX_FLAGS]


async def _names_not_in_index(store, repo_id: str, answer: str, evidence_chunks: list[dict], *,
                              staging_prefix: str | None = None) -> list[dict]:
    candidates = answer_code_names(answer)
    if not candidates:
        return []
    evidence = "\n".join(str(chunk.get("content") or "") for chunk in evidence_chunks if not chunk.get("_synthetic"))
    evidence_paths = "\n".join(str(chunk.get("file_path") or "") for chunk in evidence_chunks)

    shown = {
        name: bool(_word_pattern(name).search(evidence) or _word_pattern(name).search(evidence_paths))
        for item in candidates for name in item["names"]
    }
    candidates = [item for item in candidates if not all(shown[name] for name in item["names"])]
    candidates = await _repository_names(store, repo_id, candidates, evidence_paths)
    candidates = await _note_package_names(store, repo_id, candidates, evidence_paths, staging_prefix=staging_prefix)
    unknown = list(dict.fromkeys(name for item in candidates for name in item["names"] if not shown[name]))
    missing = await _names_missing_from_index(store, repo_id, unknown[:_MAX_NAMES])
    if not missing:
        return []
    flagged = []
    suggested = names_only_suggested(answer)
    for item in candidates:
        names = [name for name in item["names"] if name in missing]
        if names:
            flagged.append({"text": item["text"], "names": names, **({"package": item["package"]} if item.get("package") else {}),
                            **({"suggested_only": True} if item["text"] in suggested else {})})
    return flagged[:_MAX_FLAGS]


# "The only imports are `contextlib`, `typing`, `traceback`", "default.py
# imports `httpcore` and `ssl`": a list of names the answer says a file
# imports, written right after the claim.
_IMPORT_CLAIM = re.compile(
    r"\b(?:imports?|imported\s+modules?|(requires?))\b(?:\s+(?:are|is|include|includes|only|just|also|both))*\s*:?\s*"
    r"((?:`[^`\n]+`(?:\s*,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+)?)+)"
    r"(?:\s+from\s+`([^`\n]+)`)?",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(?:no|not|nothing|never|none|neither|nor|without)\b|n't\b", re.IGNORECASE)
_MODULE_NAME = re.compile(r"^[A-Za-z_$][\w$-]*(?:[./][A-Za-z_$][\w$-]*)*$")
# "requires" is prose ("requires `secret_key` to be set") except for a
# JavaScript file naming a package or file the way ``require()`` does:
# ``body-parser``, ``node:events``, ``@scope/pkg``, ``./application``.
_REQUIRED_MODULE = re.compile(r"^(?:node:)?(?:@[a-z0-9][\w.-]*/)?[a-z0-9][a-z0-9._-]*(?:/[a-z0-9._-]+)*$|^\.{1,2}/")


async def find_unimported_names(store, repo_id: str, answer: str, evidence_chunks: list[dict], *,
                                staging_prefix: str | None = None) -> list[dict]:
    """Names an answer lists as a file's imports that the file does not import.

    Only a list written right after an import claim ("the only imports are
    `contextlib`, `typing`, `traceback`") in a sentence that names one file
    of the evidence is checked, against that file's import statements in the
    index (modules, their parts, and the names they bind, lazy imports
    included). Returns ``[{text, names, not_imported_by, sentence}]``; an absence claim
    ("no `threading` import") is never flagged.
    """
    from api.query_router import extract_answer_references
    from retrieval import provenance
    from retrieval.code_search import indexed_file_lines
    from retrieval.retriever import _statement_targets

    evidence_paths = list(dict.fromkeys(
        str(chunk.get("file_path") or "") for chunk in evidence_chunks if chunk.get("file_path")))
    claims: list[tuple[str, list[str], str]] = []
    for line in _FENCED.sub(" ", str(answer or "")).split("\n"):
        for sentence in _SENTENCE_BREAK.split(line):
            matches = list(_IMPORT_CLAIM.finditer(sentence))
            if not matches:
                continue
            files = list(dict.fromkeys(
                path for reference in extract_answer_references(sentence)
                for path in evidence_paths if path == reference["path"] or path.endswith("/" + reference["path"])))
            if len(files) != 1 or not provenance.language_of(files[0]):
                continue
            listed: list[str] = []
            for match in matches:
                if match.group(1) and (provenance.language_of(files[0]) != "js" or not all(
                        _REQUIRED_MODULE.match(name.group(1).strip()) for name in _INLINE_CODE.finditer(match.group(2)))):
                    continue
                # "nothing imports `threading`", "no `threading` import": an absence, not a list.
                clause_head = sentence[max(sentence.rfind(";", 0, match.start()), sentence.rfind("(", 0, match.start()),
                                           sentence.rfind(",", 0, match.start())) + 1:match.start()]
                if _NEGATION.search(clause_head):
                    continue
                # "imports `ParamType` and `Choice` from `types`": members of
                # a module; the claim holds when the file imports the module.
                if match.group(3):
                    listed.append(match.group(3).strip())
                    continue
                for name_match in _INLINE_CODE.finditer(match.group(2)):
                    start = match.start(2) + name_match.start(1)
                    clause_start = max(sentence.rfind(";", 0, start), sentence.rfind("(", 0, start)) + 1
                    clause = sentence[clause_start:]
                    text = name_match.group(1).strip()
                    if (_MODULE_NAME.match(text) and not _absence_governs(clause, start - clause_start,
                                                                          start - clause_start + len(text))):
                        listed.append(text)
            if listed:
                claims.append((files[0], list(dict.fromkeys(listed)), sentence.strip()))
    if not claims:
        return []
    lines_by_file = await indexed_file_lines(store, repo_id, [path for path, _, _ in claims], staging_prefix=staging_prefix)
    flagged: list[dict] = []
    for path, names, sentence in claims:
        lines = lines_by_file.get(path) or {}
        if not lines:
            continue
        imported: set[str] = set()
        statements = provenance.import_statements(path, sorted(lines.items()))
        # A failed lookup raises: the caller then flags nothing (never a guess).
        edges = await store.fetch_all(
            "SELECT target_file, line_number, import_name FROM repo_dependencies WHERE repo_id = ? AND source_file = ?",
            [repo_id, path],
        ) or []
        # The modules as the import lines write them (``..globals``,
        # ``./core/constants.js``) and the files the graph resolved them to.
        modules: set[str] = set()
        targets: set[str] = set()
        for statement in statements:
            specifier = _NODE_PREFIX.sub("", str(statement["specifier"]))
            imported.update(part for part in re.split(r"[./]+", specifier) if part)
            imported.update(name for binding in statement["bindings"] for name in binding if name not in {"*", "default", ""})
            modules.add(_module_form(specifier))
            # ``from . import utils`` imports the module ``.utils``.
            if re.fullmatch(r"\.+", specifier):
                modules.update(_module_form(imported_name) for _, imported_name in statement["bindings"] if imported_name)
        for statement in statements:
            targets.update(_module_form(target, path=True)
                           for target in _statement_targets(statement, edges, statements) if target)
        imported.update(await _star_imported_names(store, repo_id, path, statements, edges=edges,
                                                   staging_prefix=staging_prefix))
        for name in names:
            plain = _NODE_PREFIX.sub("", name)
            module = _module_form(plain)
            relative = plain.startswith(".")
            if module and (module in modules or any(target == module or target.endswith("." + module)
                                                    for target in targets)):
                continue
            # A relative module is the specifier written on an import line;
            # its folder alone (``core`` of ``./core/constants.js``) is not.
            if relative or not any(part in imported for part in [plain, *re.split(r"[./]+", plain)[:1]]):
                # The sentence that makes the claim: the name is marked
                # there, not wherever else the answer writes it.
                flagged.append({"text": name, "names": [name], "not_imported_by": path, "sentence": sentence})
    return flagged


_NODE_PREFIX = re.compile(r"^node:")
_MODULE_EXTENSION = re.compile(r"\.(?:d\.ts|py|pyi|js|mjs|cjs|ts|tsx|jsx|mts|cts)$")


def _module_form(module: str, *, path: bool = False) -> str:
    """One spelling of a module for comparison: no relative prefix, no source
    extension (a TypeScript ``.js`` specifier names the ``.ts`` file), dots
    for separators. ``..globals`` -> ``globals``, ``./core/constants.js`` ->
    ``core.constants``; with ``path``, ``src/flask/json/__init__.py`` ->
    ``src.flask.json``."""
    text = re.sub(r"^(?:\.\.?/)+|^\.+", "", str(module or "").strip())
    text = _MODULE_EXTENSION.sub("", text)
    if path:
        text = re.sub(r"(?:^|/)(?:__init__|index)$", "", text)
    return text.replace("/", ".").strip(".")


async def _star_imported_names(store, repo_id: str, path: str, statements: list[dict], *, edges: list[dict],
                               staging_prefix: str | None = None) -> set[str]:
    """The names a file's local star imports bring in (``from ._client import
    *``): each target's ``__all__`` or ``export`` declarations, or every name
    it declares when it has neither."""
    from retrieval.code_search import indexed_file_lines, outline_from_lines
    from retrieval.retriever import _exported_names, _statement_targets

    stars = [statement for statement in statements if any(local == "*" for local, _ in statement["bindings"])]
    if not stars:
        return set()
    targets = list(dict.fromkeys(target for statement in stars for target in _statement_targets(statement, edges, statements)
                                 if target))
    if not targets:
        return set()
    files = await indexed_file_lines(store, repo_id, targets, staging_prefix=staging_prefix)
    names: set[str] = set()
    for target, target_lines in files.items():
        exported = _exported_names(target, target_lines)
        names.update(exported or (str(item["name"]).rsplit(".", 1)[-1] for item in outline_from_lines(target_lines, target)))
    return names


# The answer template's section for next steps ("## Where to start"): what
# to read, change or add. A missing name written only there may be a new
# name the answer proposes (``send_request`` for a refactor) or a mistake;
# it stays flagged, and the label says where it was written.
_SUGGESTION_HEADING = re.compile(r"^\s{0,3}#{2,4}\s+where to start\b", re.IGNORECASE)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\S")


def names_only_suggested(answer: str) -> set[str]:
    """Backticked texts that occur only in the answer's "Where to start"
    section (outside fenced code), never in the sections that describe the
    code as it is."""
    places: dict[str, set[bool]] = {}
    in_suggestions = False
    for line in _FENCED.sub(" ", str(answer or "")).split("\n"):
        if _HEADING.match(line):
            in_suggestions = bool(_SUGGESTION_HEADING.match(line))
        for match in _INLINE_CODE.finditer(line):
            places.setdefault(match.group(1).strip(), set()).add(in_suggestions)
    return {text for text, where in places.items() if where == {True}}


async def annotate_history_names(store, repo_id: str | None, history: list[dict]) -> None:
    """Note, on each earlier answer, the code names it used that occur nowhere in the indexed code.

    Earlier answers are replayed to the model as conversation context, and a
    name an earlier answer invented (Flask "subclasses" ``BlueprintApp`` and
    ``CliApp``) was repeated as fact when the question was asked again. The
    names of every earlier answer are looked up in one statement and stored
    as ``unverified_names``, which the prompt shows next to that answer.
    Names the answer only mentioned as missing ("I did not retrieve
    `validate_token`") are left out: that answer was right about them.
    """
    answers = [item for item in history if item.get("role") == "assistant" and item.get("content")]
    if not answers or not repo_id:
        return
    candidates_by_answer = []
    for item in answers:
        presented = names_presented_as_existing(item["content"])
        entries = answer_code_names(item["content"])
        candidates_by_answer.append([entry for entry in entries if entry["text"] in presented])
    every_entry = [entry for entries in candidates_by_answer for entry in entries]
    kept = {entry["text"] for entry in await _repository_names(store, repo_id, every_entry)}
    names_by_answer = [
        list(dict.fromkeys(name for entry in entries if entry["text"] in kept for name in entry["names"]))
        for entries in candidates_by_answer
    ]
    every_name = list(dict.fromkeys(name for names in names_by_answer for name in names))[:_MAX_NAMES]
    missing = await _names_missing_from_index(store, repo_id, every_name)
    if not missing:
        return
    for item, names in zip(answers, names_by_answer):
        flagged = [name for name in names if name in missing]
        if flagged:
            item["unverified_names"] = flagged[:12]


# ---------------------------------------------------------------------------
# Continuing an answer that stopped at the output limit
# ---------------------------------------------------------------------------

# A full stop after a word (not the "1." of a list item), then the next sentence.
_SENTENCE_END = re.compile(r"(?<=[^\s\d])[.!?:][)\"'*_`]*\s+(?=\S)")


def continuation_base(text: str) -> str:
    """The part of a cut-off answer to keep before its continuation.

    The answer stopped mid-sentence ("...); otherwise it"), so the unfinished
    tail is dropped and rewritten by the continuation: back to the last
    sentence end in the last line, or to the start of that line. A reply
    that already ends at a line break is kept whole.
    """
    value = str(text or "").rstrip(" \t")
    if not value or value.endswith("\n"):
        return value
    line_start = value.rfind("\n") + 1
    line = value[line_start:]
    ends = list(_SENTENCE_END.finditer(line))
    if ends:
        return value[: line_start + ends[-1].end()]
    return value[:line_start]


def _drop_repeated_start(base: str, addition: str) -> str:
    """Remove text the continuation repeated from the end of the answer so far."""
    kept = base.rstrip()
    lines = [line.strip() for line in kept.split("\n") if line.strip()]
    if lines and addition.startswith(lines[-1]) and len(lines[-1]) >= 12:
        return addition[len(lines[-1]):].lstrip()
    for size in range(min(len(kept), len(addition), 400), 19, -1):
        if kept.endswith(addition[:size]):
            return addition[size:].lstrip()
    return addition


def join_continuation(base: str, addition: str) -> str:
    """Append a continuation so the Markdown reads as one answer.

    The continuation starts at a new sentence or line. After a paragraph or
    list item a new block (a heading, paragraph or list) needs a blank line;
    inside an open code fence the text continues as written.
    """
    addition = _drop_repeated_start(base, str(addition or "").lstrip())
    if not addition:
        return base
    if not base:
        return addition
    if base.count("```") % 2:
        return base + addition
    if not base.endswith("\n"):
        separator = "" if base[-1].isspace() else " "
        return base + separator + addition
    previous = base.rstrip("\n").rsplit("\n", 1)[-1].lstrip()
    continues_list = bool(re.match(r"(?:[-*+]|\d+[.)])\s", addition)) and bool(re.match(r"(?:[-*+]|\d+[.)])\s", previous))
    continues_table = addition.startswith("|") and previous.startswith("|")
    if base.endswith("\n\n") or continues_list or continues_table:
        return base + addition
    return base + "\n" + addition


# ---------------------------------------------------------------------------
# Naming model failures
# ---------------------------------------------------------------------------

_PROFILE_NAMES = {"fast": "Fast", "detailed": "Detailed", "code": "Code"}


def _failure_reason(error: Exception | None) -> str:
    if type(error).__name__ == "ModelConfigurationError":
        return "not_configured"
    return getattr(error, "reason", None) or "invalid"


def _failure_sentence(error: Exception | None, model: str) -> str:
    reason = _failure_reason(error)
    status = getattr(error, "status", None)
    if reason == "timeout":
        return f"the {model} model did not respond in time"
    if reason == "connection":
        return "the server could not connect to NVIDIA"
    if reason == "rate_limited" and status is None:
        # The server's own limit (LocalRateLimitError): NVIDIA was not called.
        return "this server has reached its limit of model requests per minute, so try again in a minute"
    if reason == "rate_limited":
        return "NVIDIA is limiting how many requests this server can make right now (HTTP 429)"
    if reason == "unavailable":
        return f"NVIDIA's {model} model endpoint is busy or down (HTTP {status})"
    if reason == "http_error":
        return f"NVIDIA rejected the request to the {model} model (HTTP {status})"
    if reason == "planning":
        return f"the {model} model returned its reasoning instead of an answer"
    if reason == "length":
        return f"the {model} model used its whole output budget before it wrote an answer"
    if reason == "empty":
        return f"the {model} model returned an empty reply"
    if reason == "interrupted":
        cause = getattr(error, "cause", None)
        if cause == "timeout":
            return f"the {model} model stopped responding partway through the answer"
        if cause == "connection":
            return f"the connection to NVIDIA dropped partway through the {model} model's answer"
        if cause in {"unavailable", "rate_limited", "http_error"} and status:
            return f"NVIDIA stopped the {model} model's answer partway through (HTTP {status})"
        return f"the {model} model's answer stream was interrupted"
    if reason == "not_configured":
        # Server setup is the operator's concern: named in the log, not in the chat.
        logger.error("The %s model was not called: no NVIDIA API key is configured on this server", model)
        return f"the {model} model is not available on this server right now"
    return f"the {model} model returned a reply that could not be used"


def describe_answer_failure(error: Exception, model_profile: str) -> dict:
    """Why no (complete) answer was written, for the chat: ``{reason, message, model_profile}``.

    When the other chat model was tried after the requested one failed
    (``error.previous``), both failures are named. A stream that stopped
    partway ("interrupted") also carries its ``cause`` ("timeout", ...).
    """
    from agent.agent import alternate_profile

    previous = getattr(error, "previous", None)
    requested = _PROFILE_NAMES.get(model_profile, "answer")
    if previous is not None:
        other = _PROFILE_NAMES.get(alternate_profile(model_profile), "other")
        if _failure_reason(previous) == _failure_reason(error) == "timeout":
            message = f"neither the {requested} nor the {other} model responded in time."
        else:
            message = f"{_failure_sentence(previous, requested)}, and {_failure_sentence(error, other)}."
    else:
        message = f"{_failure_sentence(error, requested)}."
    failure = {
        "reason": _failure_reason(previous if previous is not None else error),
        "message": message[0].upper() + message[1:],
        "model_profile": model_profile,
    }
    cause = getattr(error, "cause", None)
    if failure["reason"] == "interrupted" and isinstance(cause, str):
        failure["cause"] = cause
    return failure


def describe_model_switch(marker, requested_profile: str) -> dict:
    """A notice that the other chat model wrote the answer, and why."""
    requested = _PROFILE_NAMES.get(requested_profile, "requested")
    used = _PROFILE_NAMES.get(getattr(marker, "profile", ""), "other")
    error = getattr(marker, "error", None)
    sentence = _failure_sentence(error, requested)
    return {
        "kind": "model_switch",
        "reason": _failure_reason(error),
        "model_profile": getattr(marker, "profile", None),
        "message": f"{sentence[0].upper() + sentence[1:]}, so the {used} model wrote this answer.",
    }


# ---------------------------------------------------------------------------
# Storing the checks with the message
# ---------------------------------------------------------------------------

ANSWER_CHECK_TOOL = "answer_check"
_STORED_FIELDS = ("answer_references", "unverified_identifiers", "answer_failure", "answer_notice")


def answer_check_entry(**fields) -> dict | None:
    """The ``tool_calls`` entry that keeps an answer's checks with the stored message, or None."""
    data = {key: fields.get(key) for key in _STORED_FIELDS if fields.get(key)}
    if not data:
        return None
    references = data.get("answer_references") or []
    summary = f"{sum(1 for item in references if item.get('valid'))} of {len(references)} file references verified"
    if data.get("unverified_identifiers"):
        summary += f"; {len(data['unverified_identifiers'])} code names not found in the indexed code"
    return {"tool": ANSWER_CHECK_TOOL, "input": {}, "result_summary": summary, "data": data}


def restore_answer_check(message: dict) -> dict:
    """Move a stored answer check out of ``tool_calls`` onto the message, as live answers carry it."""
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return message
    entry = next((call for call in calls if isinstance(call, dict) and call.get("tool") == ANSWER_CHECK_TOOL), None)
    if entry is None:
        return message
    message["tool_calls"] = [call for call in calls if call is not entry]
    data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
    for key in _STORED_FIELDS:
        if data.get(key) is not None:
            message[key] = data[key]
    return message
