"""Hybrid, source-grounded retrieval over Turso chunks."""

import asyncio
import logging
import posixpath
import re
from collections import defaultdict
from typing import Dict, List

from config import ModelConfigurationError, settings
from ingest.embedder import EmbeddingUnavailableError, embed_query

logger = logging.getLogger(__name__)

FILE_PATH_PATTERN = re.compile(
    # A glob such as ``*.test.ts`` or ``src/**/x.ts`` is never a file path, so
    # a match may not start right after ``*``, ``?`` or ``[``.
    r"(?<![\w./*?\[-])((?:[\w.-]+/)*[\w.-]+\.(?:"
    r"py|pyi|js|jsx|mjs|cjs|ts|tsx|mts|cts|vue|svelte|astro|java|go|rs|rb|php|c|cc|cpp|cxx|h|hpp|cs|swift|"
    r"kt|kts|scala|dart|ex|exs|erl|lua|clj|groovy|gradle|tf|hcl|"
    r"sql|prisma|sh|bash|zsh|ps1|yaml|yml|json|jsonc|toml|ini|cfg|conf|env|md|mdx|rst|txt|html|css|scss|"
    r"sass|less|xml|graphql|gql|proto|dockerfile|lock"
    # A sentence full stop may follow the path ("... in src/a.ts."), but a
    # longer dotted name ("a.ts.bak") is not this path, and a call
    # (`express.json()`) is a method, not a file.
    r"))(?![\w*-])(?!\.[\w*])(?!\()",
    re.IGNORECASE,
)
# Technology names that look like file names ("Next.js", "Node.js"). Without a
# folder they are treated as words, never as an explicit file request.
DOTTED_TECHNOLOGY_NAMES = {
    "next.js", "node.js", "nodejs", "vue.js", "react.js", "chart.js", "express.js", "nuxt.js", "three.js",
    "d3.js", "ember.js", "backbone.js", "angular.js", "knockout.js", "socket.io", "nest.js", "deno.js",
    "alpine.js", "solid.js", "svelte.js", "p5.js", "moment.js", "day.js", "ext.js", "meteor.js", "electron.js",
    "anime.js", "pixi.js", "hapi.js", "koa.js", "sails.js", "gatsby.js", "remix.js", "preact.js", "lit.js",
}
EXPLORATORY_REPOSITORY_PATTERN = re.compile(
    # Keep this deliberately narrow. Technical questions such as "explain
    # authentication" need implementation evidence, not an automatically
    # injected README. This is only for genuinely repository-wide questions.
    r"(?:\bwhat is (?:this|the) (?:project|repository|codebase)\b|"
    r"\b(?:give|show|provide)\b.{0,32}\b(?:overview|architecture|high[- ]level)\b|"
    r"\b(?:overall|high[- ]level)\s+(?:architecture|overview)\b|"
    r"\b(?:what makes|how is)\b.{0,56}\b(?:different|unique)\b|"
    r"\b(?:purpose|about)\s+(?:this|the)\s+(?:project|repository|codebase)\b)",
    re.IGNORECASE,
)
WORD_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,}")
MAX_CHUNKS_PER_FILE = 2
# Two overlapping 150-line windows merge into one span of at most this size.
MAX_MERGED_CHUNK_LINES = 400
IMPACT_QUESTION_PATTERN = re.compile(
    r"\b(?:what\s+(?:breaks|is\s+affected)|impact|depend(?:s|encies|ent)|affected\s+files?)\b|"
    r"\bif\s+.+\s+(?:changes?|is\s+removed|is\s+renamed)\b",
    re.IGNORECASE,
)
# "What imports X?", "Which modules import X?", "Who uses X?", "X is imported
# by": the files that import a named file. "What does X import?" and "the
# imports at the top of X" are about X's own imports and do not match.
# "Require" only as code or with a file as its object ("which files require
# lib/utils.js?"): "which headers require encoding" is not about imports.
_REQUIRE_OBJECT = r"requires?(?=\s*\(|\s+(?:it|this|that|them)\b|\s+`?(?:[\w@.-]+/)*[\w@-]+\.[A-Za-z]{1,5}\b)"
IMPORTER_QUESTION_PATTERN = re.compile(
    r"\b(?:what|which|who)\b(?:\s+(?!(?:does|do|did|is|are|was|were|can|should|will)\b)[\w-]+){0,3}?\s+"
    r"(?:imports?\b(?!\s+(?:at|in)\b)|" + _REQUIRE_OBJECT + r")|"
    r"\bimported\s+by\b|\brequired\s+by\s+(?:any|other|which|what|the\s+other)\b|\bimporters?\b|"
    r"\bwho\s+uses\b|\bwhere\b[^?!\n]{0,60}\bimported\b",
    re.IGNORECASE,
)
# The literal wording that asks for every importer ("which modules import
# X?", "importers of X", "imported by", "require("): the long list and its
# completeness note. "Who uses X?" gets a few importers among other evidence.
LITERAL_IMPORTER_PATTERN = re.compile(
    r"\bimport(?:s|ed|ers?)?\b|\brequire\s*\(|\brequired\s+by\b|\b" + _REQUIRE_OBJECT, re.IGNORECASE)
ISSUE_REFERENCE_PATTERN = re.compile(r"\b(?:github\s+)?issue\s*#?\s*(\d{1,8})\b", re.IGNORECASE)

# These files are useful for repository-wide orientation, but they are not
# implementation evidence for a targeted question. Keep them out of normal
# sparse/dense retrieval so a question about a component cannot be cited with
# a generic README simply because it repeats a few of the same words.
OVERVIEW_FILE_NAMES = {
    "readme", "readme.md", "readme.rst", "readme.txt",
    "contributing", "contributing.md", "changelog", "changelog.md",
    "changes.md", "license", "license.md", "copying",
}

# A documentation word can be incidental in an implementation question (for
# example, "change the navbar; do not cite README.md"). Treat documentation as
# an evidence scope only when it is the subject of the request. This prevents a
# negated README mention from widening retrieval and reintroducing README
# citations beside concrete source files.
DOCUMENTATION_NAME_PATTERN = (
    r"(?:readme(?:\.(?:md|rst|txt))?|documentation|docs?|"
    r"contributing(?:\.(?:md|rst|txt))?|changelog(?:\.(?:md|rst|txt))?|"
    r"changes\.md|license(?:\.md)?|copying)"
)
DOCUMENTATION_REQUEST_PATTERN = re.compile(
    rf"(?:^\s*(?:(?:please|can\s+you|could\s+you)\s+)?(?:show|read|open|view|display|summari[sz]e|explain|give|provide|share|list|what(?:\s+(?:is|are|does))?|how(?:\s+(?:does|do|is|are))?|which|where)\b[^.?!]{{0,64}}"
    rf"\b{DOCUMENTATION_NAME_PATTERN}\b|"
    rf"^\s*{DOCUMENTATION_NAME_PATTERN}\s*[?.!]*\s*$)",
    re.IGNORECASE,
)
DOCUMENTATION_EXCLUSION_PATTERN = re.compile(
    r"\b(?:do\s+not|don't|dont|not|without|exclude|excluding|omit|omitting|avoid|ignore|"
    rf"irrelevant|unrelated)\b.{{0,60}}\b{DOCUMENTATION_NAME_PATTERN}\b|"
    rf"\b{DOCUMENTATION_NAME_PATTERN}\b.{{0,40}}\b"
    r"(?:not\s+relevant|irrelevant|unrelated|should\s+not\s+be\s+cited)\b",
    re.IGNORECASE,
)

# Natural-language component names do not always include a literal filename
# such as ``SiteHeader.jsx``. These hints bridge that gap without treating a
# whole repository as relevant.
# Hint tokens are specific folder/file words. Generic monorepo tokens such as
# ``app``, ``src``, ``main``, ``server`` or ``page`` match whole subtrees of a
# large repository, so they never act as hints for an ordinary question.
# "page" is product vocabulary ("the booking page") rather than a request for
# UI code, so only explicit UI wording selects the frontend family.
QUESTION_PATH_HINTS = (
    (re.compile(r"\b(?:frontend|front[- ]?end|user\s+interface|ui|react\s+components?|components?|styling|styles?|css|stylesheets?)\b", re.IGNORECASE),
     ("frontend", "front-end", "src", "components", "component", "ui", "styles", "style", "css")),
    (re.compile(r"\b(?:nav(?:igation)?(?:\s*bar)?|navbar|menu|header)\b", re.IGNORECASE),
     ("nav", "navbar", "navigation", "header", "siteheader")),
    (re.compile(r"\b(?:sidebar|side\s*bar)\b", re.IGNORECASE), ("sidebar", "side-bar")),
    (re.compile(r"\b(?:chat|conversation|message)\b", re.IGNORECASE), ("chat", "conversation", "message")),
    (re.compile(r"\b(?:auth|authentication|authorization|authenticate|authorize|sign[ -]?in|login|oauth)\b", re.IGNORECASE),
     ("auth", "authentication", "authorization", "authenticate", "authorize", "authprovider", "identity", "login", "signin", "oauth", "session", "security", "middleware")),
    (re.compile(r"\b(?:api|apis|endpoint|endpoints|route|routes|router|routers|rest)\b", re.IGNORECASE),
     ("api", "apis", "endpoint", "endpoints", "route", "routes", "router", "routers", "controller", "controllers")),
    (re.compile(r"\b(?:database|databases|db|schema|sql|migration|migrations)\b", re.IGNORECASE),
     ("database", "db", "schema", "sql", "migration", "migrations", "model", "models", "prisma")),
    (re.compile(r"\b(?:index|indexing|ingest|ingestion|clone|cloning|chunk|chunking|embed|embedding|worker|queue|summar(?:y|ize|izer)|manifest)\b", re.IGNORECASE),
     ("index", "indexing", "ingest", "ingestion", "clone", "cloning", "pipeline", "chunk", "chunker", "embed", "embedder", "embedding", "worker", "queue", "summarizer", "manifest")),
    (re.compile(r"\b(?:retriev(?:e|al)|semantic|keyword|vector|citation|citations|evidence)\b", re.IGNORECASE),
     ("retriev", "retriever", "search", "vector", "embed", "citation", "evidence")),
)
NARROW_COMPONENT_PATTERN = re.compile(
    r"\b(?:nav(?:igation)?(?:\s*bar)?|navbar|menu|header|sidebar|side\s*bar|chat|conversation|message)\b",
    re.IGNORECASE,
)
LOCATION_QUERY_PATTERN = re.compile(
    r"\b(?:where|which|what)\b.{0,60}\b(?:located|location|defined|implemented|live|lives|entry\s*point|file|path|endpoint|route|api)\b|"
    r"\b(?:locate|find|show)\b.{0,40}\b(?:api|endpoint|route|router|handler|entry\s*point|file)\b",
    re.IGNORECASE,
)
API_QUERY_PATTERN = re.compile(
    r"\b(?:api|apis|endpoint|endpoints|route|routes|router|routers|handler|handlers|rest)\b",
    re.IGNORECASE,
)

# Ordinary question words create very broad FTS matches (for example, a
# question containing ``where`` can match dozens of comments and README
# paragraphs). Remove them before sparse retrieval; technical terms remain.
QUERY_STOPWORDS = {
    "about", "after", "again", "also", "and", "are", "does", "doing", "from",
    "give", "how", "into", "its", "just", "like", "located", "location", "make",
    "please", "show", "that", "the", "this", "what", "when", "where", "which",
    "with", "would", "your", "project", "repository", "codebase", "code", "work",
    # Usage verbs prefix-match unrelated identifiers ("used" -> useDebounce);
    # usage questions search call sites by identifier instead.
    "used", "uses", "called", "calls", "usage",
    # Narrative words of bug reports and walkthrough requests. They match
    # prose everywhere and push the technical words of a long question out
    # of the bounded term list.
    "bug", "works", "but", "why", "who", "walk", "through", "fails", "same", "way", "inside",
    "every", "each", "exactly", "actually", "short", "small", "then", "there", "them", "they", "should",
    "could", "want", "need", "else", "has", "have", "had", "not", "was", "were", "did", "down", "over",
    "without",
}
# Words such as "trace", "list", "find", "report" and "point" name real things
# in some repositories (httpx's ``trace`` extension), so they are not
# stopwords. They are dropped only where they are clearly instructions: an
# imperative that opens a sentence ("Trace the call path...", "List each
# function..."), "can I find", "Bug report:", "every place", "the point where".
_NARRATIVE_WORDING_PATTERN = re.compile(
    r"(?:^|(?<=[.?!:;]\s)|(?<=\n))\s*(?:(?:please|now|also|then|and|first)\s*,?\s+)?(?:(?:can|could|would)\s+you\s+)?"
    r"(?:trace|list|find|report|point\s+(?:me\s+)?(?:to|at))\b(?![(.])|"
    r"\b(?:can|do|could|should|would|will)\s+(?:i|we|you|one)\s+(?:find|list|trace)\b|"
    r"\bbug\s+report\b|\b(?:every|each|any|all|one)\s+places?\b|\b(?:to|at)\s+the\s+point\s+(?:where|at\s+which)\b",
    re.IGNORECASE,
)
# Long questions keep this many of their own terms (code-shaped names first).
MAX_QUESTION_TERMS = 12


def is_overview_file(file_path: str, *, changelog_allowed: bool = False) -> bool:
    """Return whether a path is orientation/documentation-only evidence. A
    release-history question (``changelog_allowed``) is answered by the
    changelog, which then is evidence like any document."""
    basename = file_path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if changelog_allowed and _CHANGELOG_NAME.search(basename):
        return False
    return basename in OVERVIEW_FILE_NAMES


def is_explicit_overview_request(query: str) -> bool:
    """Return whether the query directly asks for documentation evidence.

    README/docs paths frequently appear in exclusion instructions or in a
    sentence explaining that documentation is not the implementation. Only a
    direct documentation request may opt those files back into retrieval.
    """
    if DOCUMENTATION_EXCLUSION_PATTERN.search(query):
        return False
    return bool(DOCUMENTATION_REQUEST_PATTERN.search(query))


def overview_file_sql(alias: str = "c", *, changelog_allowed: bool = False) -> str:
    """Build a static SQL predicate for overview-file exclusion.

    The names are constants, not user input, so this remains parameter-safe
    while allowing both root and nested README paths.
    """
    parts = []
    for name in sorted(OVERVIEW_FILE_NAMES):
        if changelog_allowed and _CHANGELOG_NAME.search(name):
            continue
        parts.extend([f"lower({alias}.file_path) = '{name}'", f"lower({alias}.file_path) LIKE '%/{name}'"])
    return "(" + " OR ".join(parts) + ")"


# SQL forms of TEST_PATH_PATTERN and DOC_PATH_PATTERN (constants, matched on
# the lowercased path with GLOB), for ordering keyword candidates before the
# candidate limit cuts them.
_TEST_DIR_NAMES = ("__tests__", "__mocks__", "__fixtures__", "test", "tests", "e2e", "playwright", "cypress", "fixture",
                   "fixtures", "mock", "mocks", "testing", "test-utils", "__snapshots__")
_TEST_SUFFIX_WORDS = ("test", "tests", "spec", "specs", "e2e", "stories", "story")
_DOC_DIR_NAMES = ("doc", "docs", "documentation", "agents", ".agents", ".claude", ".cursor", "guide", "guides", "specs")
_DOC_EXTENSIONS = ("md", "mdx", "markdown", "rst", "txt", "adoc")


def auxiliary_path_sql(alias: str = "c", *, tests: bool = True, docs: bool = True) -> str | None:
    """A static SQL predicate for test and/or documentation paths."""
    path = f"lower({alias}.file_path)"
    parts: list[str] = []
    if tests:
        for name in _TEST_DIR_NAMES:
            parts.extend([f"{path} GLOB '{name}/*'", f"{path} GLOB '*/{name}/*'"])
        parts.extend(f"{path} GLOB '*[._/-]{word}.[a-z0-9]*'" for word in _TEST_SUFFIX_WORDS)
    if docs:
        for name in _DOC_DIR_NAMES:
            parts.extend([f"{path} GLOB '{name}/*'", f"{path} GLOB '*/{name}/*'"])
        parts.extend(f"{path} GLOB '*.{extension}'" for extension in _DOC_EXTENSIONS)
    return "(" + " OR ".join(parts) + ")" if parts else None


def escape_like(value: str) -> str:
    """Escape user-derived path text before it is placed in a LIKE argument."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

# Codebases often name authentication modules `auth`, not `authentication`.
# These small, domain-specific expansions improve keyword retrieval without
# treating a broad README as proof for an implementation-level answer.
RETRIEVAL_TERM_ALIASES = {
    "authentication": ("auth", "login", "oauth", "session"),
    "authorization": ("authorize", "auth", "permission", "role"),
    "authenticate": ("auth", "login", "oauth", "session"),
    "authorize": ("authorization", "auth", "permission", "role"),
    "signin": ("sign_in", "login", "oauth", "auth"),
    "login": ("auth", "signin", "oauth", "session"),
}

EVIDENCE_WORKFLOWS = {
    "general": {
        "label": "Repository question",
        "focus": "Answer the question from the most directly relevant source files.",
        "terms": (),
        "path_hints": (),
    },
    "onboarding": {
        "label": "New engineer onboarding",
        "focus": "Explain the entry points, main flow, configuration, and first files a new engineer should read.",
        "terms": ("entrypoint", "main", "app", "config", "route", "service", "readme"),
        "path_hints": ("readme", "main", "app", "config", "route", "server", "index"),
    },
    "security": {
        "label": "Security review",
        "focus": "Trace authentication, authorization, trust boundaries, secrets, validation, and externally reachable handlers.",
        "terms": ("auth", "authentication", "authorization", "permission", "token", "session", "secret", "middleware", "webhook", "upload", "cors", "route", "validate", "sanitize"),
        "path_hints": ("auth", "middleware", "security", "permission", "token", "session", "config", "route", "api", "test"),
    },
    "architecture": {
        "label": "Architecture interview",
        "focus": "Describe components, boundaries, data flow, persistence, and integration points without inventing relationships.",
        "terms": ("module", "package", "service", "route", "config", "schema", "model", "database", "worker", "queue"),
        "path_hints": ("app", "api", "backend", "service", "worker", "config", "schema", "model"),
    },
    "contributor": {
        "label": "Open-source contributor",
        "focus": "Point to local development, tests, conventions, CI, and the smallest safe change surface.",
        "terms": ("contributing", "readme", "test", "tests", "ci", "workflow", "package", "script", "config"),
        "path_hints": ("contribut", "test", "spec", "ci", "workflow", "package", "readme"),
    },
    "due_diligence": {
        "label": "Technical due diligence",
        "focus": "Summarize deployment, dependencies, license, tests, configuration, and operational risks supported by the index.",
        "terms": ("license", "readme", "deploy", "docker", "config", "dependency", "test", "ci", "security"),
        "path_hints": ("license", "readme", "docker", "deploy", "config", "test", "ci", "package"),
    },
    "editing": {
        "label": "Code editing and PR",
        "focus": "Review one explicitly named source file and propose the smallest exact-match change that fixes the request.",
        "terms": ("fix", "bug", "change", "edit", "patch", "review", "test", "validation"),
        "path_hints": (),
    },
}


def extract_requested_file_paths(query: str) -> list[str]:
    paths: list[str] = []
    allow_overview = is_explicit_overview_request(query)
    for match in FILE_PATH_PATTERN.finditer(query):
        path = match.group(1)
        while path.startswith("./"):
            path = path[2:]
        if not path or path.startswith(".") and "/" not in path and path.count(".") == 1 and len(path) <= 6:
            # A bare extension such as ".ts" is not a file.
            continue
        if "/" not in path and path.lower() in DOTTED_TECHNOLOGY_NAMES:
            continue
        if (not is_overview_file(path) or allow_overview) and path not in paths:
            paths.append(path)
    # "httpx/_client.py ... modules that import _client.py" names one file
    # twice. The bare name would only repeat it (and double its budget).
    return [
        path for path in paths
        if not any(other != path and other.lower().endswith("/" + path.lower()) for other in paths)
    ]


# Wording about the answer itself ("with citations", "file:line", "keep it
# short") is an instruction, not a topic: "citations" must not select the
# retrieval/citation path family, and "file"/"line" match every chunk.
_ANSWER_INSTRUCTION_PATTERN = re.compile(
    r"\b(?:with|include|including|add|and|give|show)\s+(?:the\s+)?(?:exact\s+|precise\s+)?"
    r"(?:file\s*:\s*line\s+)?(?:citations?|references?|line\s+numbers?)\b|"
    r"\bfile\s*:\s*line(?:\s+(?:citations?|references?|numbers?))?\b|"
    r"\bkeep\s+it\s+(?:short|brief|concise)\b|https?://\S+",
    re.IGNORECASE,
)
# "Lint or style rules" and "coding style" are about code conventions, not CSS.
_CODE_STYLE_PATTERN = re.compile(
    r"\b(?:code|coding|lint(?:ing)?|naming|formatting|programming|python|javascript|typescript)\s+"
    r"(?:(?:or|and)\s+|/\s*)?style\b|"
    r"\bstyle[\s-]*(?:guides?|rules?|conventions?|checks?|checkers?|linters?|issues?|violations?)\b",
    re.IGNORECASE,
)


def strip_answer_instructions(query: str) -> str:
    """The question without wording that only shapes the answer."""
    return _ANSWER_INSTRUCTION_PATTERN.sub(" ", str(query or ""))


def extract_question_path_hints(query: str) -> list[str]:
    """Infer a small set of component-name path hints from natural language."""
    text = _CODE_STYLE_PATTERN.sub(" ", strip_answer_instructions(query))
    hints: list[str] = []
    for pattern, candidates in QUESTION_PATH_HINTS:
        if pattern.search(text):
            hints.extend(candidates)
    return list(dict.fromkeys(hints))[:16]


def is_narrow_component_question(query: str) -> bool:
    """Identify UI-component questions where unrelated files are noise."""
    return bool(NARROW_COMPONENT_PATTERN.search(query))


def is_location_question(query: str) -> bool:
    """Identify requests for the implementation location of a feature.

    Location questions need a small, path-focused evidence set. Returning
    semantically similar files merely to fill ``top_k`` is especially harmful
    here because the user is asking *where* the implementation lives.
    """
    return bool(LOCATION_QUERY_PATTERN.search(query))


def is_api_question(query: str) -> bool:
    """Identify API/route questions so retrieval can prefer server handlers."""
    return bool(API_QUERY_PATTERN.search(query))


def is_strict_target_question(
    query: str,
    requested_paths: list[str],
    include_overview_files: bool = False,
) -> bool:
    """Return whether evidence should be limited to explicit/path-targeted files."""
    # An explicit documentation request is allowed to use README/docs
    # evidence. A named file still follows the exact-file contract below.
    if include_overview_files and not requested_paths:
        return False
    return bool(
        requested_paths
        or is_narrow_component_question(query)
        or is_location_question(query)
        or is_api_question(query)
        or bool(extract_question_path_hints(query))
    )


def path_matches_hints(file_path: str, hints: list[str]) -> bool:
    """Match a path hint on filename/directory boundaries, not arbitrary text.

    Boundary matching prevents a hint such as ``api`` from selecting unrelated
    names like ``capillary.py`` while still matching ``api_client.py`` and
    ``backend/api/routes.py``.
    """
    tokens = [token for token in re.split(r"[^a-z0-9]+", file_path.lower()) if token]
    normalized_tokens = set(tokens)
    # Treat simple plural filenames (routes.py, apis.ts) as the same path
    # family as their singular query term without using substring matching.
    normalized_tokens.update(token[:-1] for token in tokens if token.endswith("s") and len(token) > 3)
    return any(hint.lower() in normalized_tokens for hint in hints)


def is_exploratory_repository_question(query: str, requested_paths: list[str]) -> bool:
    return not requested_paths and bool(EXPLORATORY_REPOSITORY_PATTERN.search(query))


def question_requests_overview_files(query: str, requested_paths: list[str]) -> bool:
    """Allow orientation files only when the user asks for them explicitly."""
    # A path such as README.md is often mentioned to say what must *not* be
    # cited. It is not an evidence request in that case.
    if DOCUMENTATION_EXCLUSION_PATTERN.search(query):
        return False
    return any(is_overview_file(path) for path in requested_paths) or is_explicit_overview_request(query)


# "Is it a go?", "go/no-go", "Should we change the default ...?", "Is it safe
# to switch ...?": the question asks for a decision about a change.
GO_NO_GO_QUESTION_PATTERN = re.compile(
    r"\bgo\s*(?:/|or)\s*no[\s-]?go\b|\bis\s+(?:it|this|that)\s+a\s+go\b"
    r"|\bshould\s+(?:we|i)\s+(?:change|switch|flip|turn|move|drop|remove|upgrade|bump|enable|disable|raise|lower)\b"
    r"|\b(?:is\s+it|would\s+it\s+be)\s+safe\s+to\s+(?:change|switch|flip|turn|move|drop|remove|upgrade|bump|"
    r"enable|disable|raise|lower)\b",
    re.IGNORECASE,
)


def is_go_no_go_question(query: str) -> bool:
    return bool(GO_NO_GO_QUESTION_PATTERN.search(query or ""))


def is_impact_question(query: str) -> bool:
    """What depends on X / what breaks if X changes, including go/no-go and risk wording."""
    return bool(IMPACT_QUESTION_PATTERN.search(query) or CHANGE_RISK_PATTERN.search(query))


def extract_issue_reference(query: str) -> str | None:
    """Return a bounded GitHub issue number when the user supplies one."""
    match = ISSUE_REFERENCE_PATTERN.search(str(query or ""))
    return match.group(1) if match else None


def _chunk_lines(chunk: Dict) -> list[str] | None:
    """Content lines when they align exactly with the chunk's line range."""
    try:
        start, end = int(chunk["start_line"]), int(chunk["end_line"])
    except (KeyError, TypeError, ValueError):
        return None
    lines = str(chunk.get("content") or "").split("\n")
    return lines if end >= start and len(lines) == end - start + 1 else None


def merge_overlapping_chunk(selected: Dict, candidate: Dict, max_lines: int = MAX_MERGED_CHUNK_LINES) -> Dict | None:
    """Merge two overlapping/adjacent chunks of one file into one span.

    Returns the merged chunk, or ``None`` when the chunks do not touch, their
    content does not align with their line numbers, or the merged span would
    be too long. The higher-ranked ``selected`` chunk keeps its identity.
    """
    if selected.get("file_path") != candidate.get("file_path"):
        return None
    first_lines, second_lines = _chunk_lines(selected), _chunk_lines(candidate)
    if first_lines is None or second_lines is None:
        return None
    a_start, a_end = int(selected["start_line"]), int(selected["end_line"])
    b_start, b_end = int(candidate["start_line"]), int(candidate["end_line"])
    if b_start > a_end + 1 or a_start > b_end + 1:
        return None
    start, end = min(a_start, b_start), max(a_end, b_end)
    if end - start + 1 > max_lines:
        return None
    lines: dict[int, str] = {}
    for base, chunk_lines in ((b_start, second_lines), (a_start, first_lines)):
        for offset, line in enumerate(chunk_lines):
            lines[base + offset] = line
    merged = dict(selected)
    merged["start_line"], merged["end_line"] = start, end
    merged["content"] = "\n".join(lines[number] for number in range(start, end + 1))
    merged["_merged_chunk_ids"] = list(dict.fromkeys([
        *(selected.get("_merged_chunk_ids") or [selected.get("id")]), candidate.get("id"),
    ]))
    merged["_retrieval_methods"] = list(dict.fromkeys([*(selected.get("_retrieval_methods") or []), *(candidate.get("_retrieval_methods") or [])]))
    merged["_retrieval_reasons"] = list(dict.fromkeys([*(selected.get("_retrieval_reasons") or []), *(candidate.get("_retrieval_reasons") or [])]))
    return merged


# Evidence for a symbol the question names (its definition, its call sites),
# and a followed call with its definition, is not limited by the per-file
# diversity cap: "list every call site of X" may need three sections of one
# file, and "why does prepare() fail" needs the call and the callee.
_PRECISE_SYMBOL_METHODS = {"symbol_definition", "symbol_usage", "called_definition", "followed_call"}


def select_diverse_chunks(candidates: list[Dict], limit: int, excluded_ids: set[str] | None = None) -> list[Dict]:
    """Pick up to ``limit`` chunks, at most two per file where possible.

    Overlapping or adjacent chunks of one file (the chunker emits overlapping
    windows) are merged into one citation span instead of using two slots for
    largely duplicate text. Definitions and call sites of a named symbol are
    exempt from the per-file cap.
    """
    excluded_ids = excluded_ids or set()
    selected: list[Dict] = []
    selected_ids = set(excluded_ids)
    per_file = defaultdict(int)

    def try_merge(chunk: Dict) -> bool:
        for index, other in enumerate(selected):
            merged = merge_overlapping_chunk(other, chunk)
            if merged is not None:
                selected[index] = merged
                selected_ids.add(chunk["id"])
                return True
        return False

    for strict in (True, False):
        for chunk in candidates:
            chunk_id, file_path = chunk["id"], chunk["file_path"]
            if chunk_id in selected_ids:
                continue
            if try_merge(chunk):
                continue
            if strict and per_file[file_path] >= MAX_CHUNKS_PER_FILE and not (
                _PRECISE_SYMBOL_METHODS & set(chunk.get("_retrieval_methods") or [])
            ):
                continue
            selected.append(chunk)
            selected_ids.add(chunk_id)
            per_file[file_path] += 1
            if len(selected) == limit:
                return selected
    return selected


def search_terms(query: str) -> list[str]:
    """Keep sparse matching resilient to punctuation and provider-unavailable embeddings."""
    # "(not tests or docs)" names what to leave out, not what to search for.
    text = NEGATED_SCOPE_PATTERN.sub(" ", strip_answer_instructions(query))
    text = _NARRATIVE_WORDING_PATTERN.sub(" ", text)
    words = [
        word.lower()
        for word in WORD_PATTERN.findall(text)
        if len(word) >= 3 and word.lower() not in QUERY_STOPWORDS
    ]
    # Code-shaped names (``_encode_files``, ``Client.get``) say more about the
    # target than prose does, so they keep their place when a long question
    # is cut to the term budget. The sort is stable for everything else.
    names = {name.lower() for name in extract_question_identifiers(text)}
    names.update(member.lower() for _, member in extract_qualified_names(text))
    terms = sorted(dict.fromkeys(words), key=lambda word: word not in names)
    for term in list(terms):
        terms.extend(RETRIEVAL_TERM_ALIASES.get(term, ()))
    return list(dict.fromkeys(terms))[:MAX_QUESTION_TERMS]


def build_evidence_plan(query: str, workflow: str = "general") -> dict:
    """Create a deterministic retrieval plan that is visible to the client.

    The plan guides sparse retrieval and gives the answer/UI an honest account
    of what was targeted. It does not claim that every target exists in a
    repository; absent targets remain an explicit evidence limitation.
    """
    profile = EVIDENCE_WORKFLOWS.get(workflow, EVIDENCE_WORKFLOWS["general"])
    # Editing requests must not search for generic process words ("fix",
    # "test", "review"): they pull tests and PR-process docs into the
    # candidate set. Those words stay available to the planner as
    # ``workflow_terms``.
    profile_terms = () if workflow == "editing" else profile["terms"]
    terms = list(dict.fromkeys([*search_terms(query), *profile_terms]))[:20]
    # Query-specific hints take precedence over workflow defaults. This keeps
    # a security or due-diligence profile from pushing the actual API/component
    # paths out of the bounded evidence plan.
    path_hints = list(dict.fromkeys([*extract_question_path_hints(query), *profile["path_hints"]]))[:16]
    requested_files = extract_requested_file_paths(query)
    issue_reference = extract_issue_reference(query)
    overview_allowed = (
        is_exploratory_repository_question(query, requested_files)
        or question_requests_overview_files(query, requested_files)
    )
    return {
        "workflow": workflow if workflow in EVIDENCE_WORKFLOWS else "general",
        "label": profile["label"],
        "focus": profile["focus"],
        "search_terms": terms,
        "workflow_terms": list(profile["terms"]),
        "path_hints": path_hints,
        "requested_files": requested_files,
        "issue_reference": issue_reference,
        "query_scope": _query_scope(query, requested_files, issue_reference),
        "overview_files_allowed": overview_allowed,
        "tests_requested": question_wants_tests(query),
        "docs_requested": question_wants_docs(query),
        # A release-history question is answered by the changelog, an
        # orientation file otherwise kept out (see is_overview_file); only
        # a history question ranks it up (changelog_boost).
        "changelog_allowed": changelog_admitted(query),
        "changelog_boost": is_release_history_question(query),
        "go_no_go": is_go_no_go_question(query),
        "tests_excluded": question_excludes_tests(query),
        "docs_excluded": question_excludes_docs(query),
    }


def _query_scope(query: str, requested_files: list[str], issue_reference: str | None) -> str:
    if issue_reference:
        return "issue"
    if requested_files:
        return "explicit_file"
    if is_narrow_component_question(query):
        return "targeted_component"
    if is_location_question(query):
        return "targeted_api_location" if is_api_question(query) else "targeted_location"
    if is_exploratory_repository_question(query, requested_files):
        return "repository_overview"
    if extract_question_path_hints(query):
        return "targeted_topic"
    return "general"


_FTS_TERM_CLEAN = re.compile(r"[^0-9A-Za-z_]")


def fts_match_expression(terms: list[str]) -> str:
    """Build a safe FTS5 MATCH expression with prefix matching.

    unicode61 keeps camelCase identifiers as one token, so a natural-language
    term like ``booking`` must use a prefix query to reach ``bookingservice``
    or the plural ``bookings``. Very short terms stay exact to avoid noise.
    Every term is reduced to word characters, so user text can never inject
    FTS operators.
    """
    parts: list[str] = []
    for term in terms:
        clean = _FTS_TERM_CLEAN.sub("", str(term)).lower()
        if not clean:
            continue
        parts.append(f'"{clean}"*' if len(clean) >= 4 else f'"{clean}"')
    return " OR ".join(dict.fromkeys(parts))


def exclude_staged(rows: list[Dict], staging_prefix: str | None) -> list[Dict]:
    """Hide replacement rows of an in-progress refresh from every result."""
    if not staging_prefix:
        return rows
    return [row for row in rows if not str(row.get("id") or "").startswith(staging_prefix)]


# Tests and docs a question does not ask for that stay keyword candidates
# beside the code (``sparse_search(demote_auxiliary=True)``).
AUXILIARY_KEYWORD_CANDIDATES = 12


async def sparse_search(
    store,
    repo_id: str,
    query: str,
    limit: int = 20,
    plan: dict | None = None,
    include_overview_files: bool = False,
    staging_prefix: str | None = None,
    demote_auxiliary: bool = False,
    changelog_allowed: bool = False,
) -> list[Dict]:
    """Keyword candidates by BM25. With ``demote_auxiliary`` the limit
    applies to the code alone and the best AUXILIARY_KEYWORD_CANDIDATES
    tests and docs the question does not ask for are kept beside it, in BM25
    order: a repository whose tests repeat every word ("retry" in 60 test
    sections) would otherwise fill the limit with them and never reach the
    code, while a question only a document answers ("the recommended project
    layout", "which version removed app.del") still reaches it."""
    terms = list(dict.fromkeys([*search_terms(query), *(plan or {}).get("search_terms", [])]))[:20]
    if not terms:
        return []
    # FTS5 is maintained with triggers in turso/00_init.sql. It avoids a
    # repository-wide LIKE scan for ordinary natural-language questions. Keep
    # the LIKE implementation as a compatibility fallback for databases that
    # were created before this migration.
    fts_expression = fts_match_expression(terms)
    # A version number ("0.28.0") is a phrase of its digit tokens to FTS.
    versions = [f'"{" ".join(re.findall(r"[0-9]+", version))}"' for version in VERSION_NUMBER_PATTERN.findall(query)]
    if versions:
        fts_expression = " OR ".join(dict.fromkeys([*versions, *([fts_expression] if fts_expression else [])]))
    if not fts_expression:
        return []
    overview_filter = "" if include_overview_files else (
        f" AND NOT {overview_file_sql('c', changelog_allowed=changelog_allowed)}")
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND c.id NOT LIKE ?", [f"{staging_prefix}%"])
    demoted = auxiliary_path_sql(
        "c", tests=not (plan or {}).get("tests_requested"), docs=not (plan or {}).get("docs_requested"),
    ) if demote_auxiliary else None
    # bm25 column weights: a match in the file path (4x) is stronger
    # evidence of the right folder than an incidental word in content.
    select = (
        "SELECT c.id, c.file_path, c.start_line, c.end_line, c.language, c.symbols, c.content, "
        "bm25(chunks_fts, 1.0, 4.0) AS score FROM chunks_fts "
        "JOIN chunks c ON c.rowid = chunks_fts.rowid "
        f"WHERE chunks_fts MATCH ? AND c.repo_id = ?{overview_filter}{staging_filter}"
    )
    order = " ORDER BY score ASC, c.file_path ASC, c.start_line ASC LIMIT ?"
    try:
        if not demoted:
            rows = await store.fetch_all(select + order, [fts_expression, repo_id, *staging_args, limit])
            return exclude_staged(rows, staging_prefix)
        rows = await store.fetch_all(
            f"SELECT * FROM ({select} AND NOT ({demoted}){order}) "
            f"UNION ALL SELECT * FROM ({select} AND ({demoted}){order})",
            [fts_expression, repo_id, *staging_args, limit,
             fts_expression, repo_id, *staging_args, AUXILIARY_KEYWORD_CANDIDATES],
        )
        rows = sorted(rows, key=lambda row: (float(row.get("score") or 0.0), str(row.get("file_path") or ""),
                                             int(row.get("start_line") or 0)))
        return exclude_staged(rows, staging_prefix)
    except Exception as error:
        logger.warning("Turso FTS unavailable; using bounded keyword fallback (%s)", type(error).__name__)
    score_parts = ["CASE WHEN lower(content) LIKE ? OR lower(file_path) LIKE ? THEN 1 ELSE 0 END" for _ in terms]
    matching_parts = ["(lower(content) LIKE ? OR lower(file_path) LIKE ?)" for _ in terms]
    score_args = [value for term in terms for value in (f"%{term}%", f"%{term}%")]
    sql = (
        "SELECT id, file_path, start_line, end_line, language, symbols, content, "
        f"({' + '.join(score_parts)}) AS score FROM chunks c WHERE c.repo_id = ? "
        f"AND ({' OR '.join(matching_parts)}){overview_filter} "
        "ORDER BY score DESC, file_path ASC, start_line ASC LIMIT ?"
    )
    rows = await store.fetch_all(sql, [*score_args, repo_id, *score_args, limit])
    # The compatibility query uses LIKE for broad SQLite support. LIKE can
    # mistake a substring in a filename (``capillary.py``) for an API path;
    # retain such a row only when its content matches a query term or its path
    # matches one of the evidence-plan tokens on a real boundary.
    path_hints = (plan or {}).get("path_hints") or []
    if path_hints:
        rows = [
            row for row in rows
            if any(term in str(row.get("content") or "").lower() for term in terms)
            or any(path_matches_hints(str(row.get("file_path") or ""), [hint]) for hint in path_hints)
        ]
    return exclude_staged(rows, staging_prefix)


async def dense_search(
    store,
    repo_id: str,
    query_embedding: list[float],
    limit: int = 20,
    include_overview_files: bool = False,
    candidate_terms: list[str] | None = None,
    candidate_limit: int | None = None,
) -> list[Dict]:
    """Dense-rerank a bounded lexical candidate set.

    Turso does not provide a usable ANN index for the current 2048-dimensional
    embeddings.  Running cosine distance over every chunk makes each question
    proportional to the whole repository.  Candidate-first retrieval keeps
    semantic reranking bounded while sparse retrieval remains the fallback for
    genuinely semantic queries with no lexical hit.
    """
    import json
    overview_filter = "" if include_overview_files else f" AND NOT {overview_file_sql('chunks')}"
    terms = list(dict.fromkeys(
        str(term).strip().lower() for term in (candidate_terms or [])
        if str(term).strip()
    ))[:20]
    if not terms:
        return []
    candidate_limit = max(limit, min(settings.dense_candidate_limit, int(candidate_limit or settings.dense_candidate_limit)))
    matching_parts = ["(lower(content) LIKE ? OR lower(file_path) LIKE ?)" for _ in terms]
    term_args = [value for term in terms for value in (f"%{term}%", f"%{term}%")]
    candidate_rows = await store.fetch_all(
        "SELECT id FROM chunks WHERE repo_id = ? AND embedding IS NOT NULL"
        f"{overview_filter} AND ({' OR '.join(matching_parts)}) LIMIT ?",
        [repo_id, *term_args, candidate_limit],
    )
    ids = [row.get("id") for row in candidate_rows if row.get("id")]
    if not ids:
        # Preserve semantic recall for a genuinely abstract question whose
        # terms occur nowhere in source. This is the exceptional slow path;
        # ordinary questions use the bounded candidate query above, while
        # sparse/overview retrieval still supplies a safe fallback.
        return await store.fetch_all(
            "SELECT id, file_path, start_line, end_line, language, symbols, content, "
            "vector_distance_cos(embedding, vector32(?)) AS distance "
            f"FROM chunks WHERE repo_id = ? AND embedding IS NOT NULL{overview_filter} "
            "ORDER BY distance ASC LIMIT ?",
            [json.dumps(query_embedding), repo_id, limit],
        )
    placeholders = ",".join("?" for _ in ids)
    return await store.fetch_all(
        "SELECT id, file_path, start_line, end_line, language, symbols, content, "
        "vector_distance_cos(embedding, vector32(?)) AS distance "
        f"FROM chunks WHERE repo_id = ? AND id IN ({placeholders}) AND embedding IS NOT NULL{overview_filter} "
        "ORDER BY distance ASC LIMIT ?",
        [json.dumps(query_embedding), repo_id, *ids, limit],
    )


async def semantic_file_search(store, repo_id: str, query_embedding, limit: int) -> list[Dict]:
    """Rank files by their centroid vector (true semantic recall, bounded).

    One row per file keeps this proportional to the number of files rather
    than chunks, and it finds the right file even when the question shares no
    words with the code (for example "how are users charged?" -> billing).
    """
    from database import embedding_blob

    try:
        return await store.fetch_all(
            "SELECT file_path, chunk_count, vector_distance_cos(embedding, vector32(?)) AS distance "
            "FROM file_vectors WHERE repo_id = ? AND embedding IS NOT NULL ORDER BY distance ASC LIMIT ?",
            [embedding_blob(query_embedding), repo_id, max(1, int(limit))],
        )
    except Exception as error:
        # Databases created before migration 06 have no file_vectors table.
        logger.debug("File-level semantic search unavailable (%s)", type(error).__name__)
        return []


async def semantic_chunks_in_files(
    store,
    repo_id: str,
    query_embedding,
    file_paths: list[str],
    limit: int,
    staging_prefix: str | None = None,
    per_file_limit: int = 3,
) -> list[Dict]:
    """Rerank only the chunks of the best files by exact cosine distance."""
    from database import embedding_blob

    paths = list(dict.fromkeys(path for path in file_paths if path))
    if not paths:
        return []
    placeholders = ",".join("?" for _ in paths)
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    args = [embedding_blob(query_embedding), repo_id, *paths, *staging_args]
    try:
        # Cap each file so one large file (often a test suite) cannot take
        # every slot of the global top-k.
        rows = await store.fetch_all(
            "WITH scored AS (SELECT id, file_path, start_line, end_line, language, symbols, content, "
            "vector_distance_cos(embedding, vector32(?)) AS distance FROM chunks "
            f"WHERE repo_id = ? AND file_path IN ({placeholders}) AND embedding IS NOT NULL{staging_filter}), "
            "ranked AS (SELECT *, ROW_NUMBER() OVER (PARTITION BY file_path ORDER BY distance ASC) AS file_rank FROM scored) "
            "SELECT id, file_path, start_line, end_line, language, symbols, content, distance FROM ranked "
            "WHERE file_rank <= ? ORDER BY distance ASC LIMIT ?",
            [*args, max(1, int(per_file_limit)), max(1, int(limit))],
        )
    except Exception as error:
        logger.debug("Windowed semantic chunk search unavailable (%s)", type(error).__name__)
        rows = await store.fetch_all(
            "SELECT id, file_path, start_line, end_line, language, symbols, content, "
            "vector_distance_cos(embedding, vector32(?)) AS distance FROM chunks "
            f"WHERE repo_id = ? AND file_path IN ({placeholders}) AND embedding IS NOT NULL{staging_filter} "
            "ORDER BY distance ASC LIMIT ?",
            [*args, max(1, int(limit))],
        )
    return exclude_staged(rows, staging_prefix)


async def semantic_rerank_ids(
    store,
    repo_id: str,
    query_embedding,
    chunk_ids: list[str],
    limit: int,
) -> list[Dict]:
    """Exact cosine rerank of a bounded candidate set (keyword/path hits)."""
    from database import embedding_blob

    ids = list(dict.fromkeys(str(value) for value in chunk_ids if value))[: settings.dense_candidate_limit]
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    return await store.fetch_all(
        "SELECT id, file_path, start_line, end_line, language, symbols, content, "
        "vector_distance_cos(embedding, vector32(?)) AS distance FROM chunks "
        f"WHERE repo_id = ? AND id IN ({placeholders}) AND embedding IS NOT NULL "
        "ORDER BY distance ASC LIMIT ?",
        [embedding_blob(query_embedding), repo_id, *ids, max(1, int(limit))],
    )


async def requested_file_chunks(store, repo_id: str, file_path: str, limit: int) -> list[Dict]:
    exact_or_suffix = escape_like(file_path.lower()) if "/" in file_path else f"%/{escape_like(file_path.lower())}"
    return await store.fetch_all(
        "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks "
        "WHERE repo_id = ? AND (lower(file_path) = ? OR lower(file_path) LIKE ? ESCAPE '\\') ORDER BY file_path, start_line LIMIT ?",
        [repo_id, file_path.lower(), exact_or_suffix, limit],
    )


def _focus_score_sql(focus: dict | None) -> tuple[str, list[object]]:
    """A coarse SQL relevance score for sections: a named identifier present
    counts 4 (exact case), a question word present counts 1."""
    names = [str(name) for name in (focus or {}).get("names") or [] if str(name)][:6]
    lowered = {name.lower() for name in names}
    # The stem, as in ``_term_regex``: "imports" also finds ``import`` lines.
    terms = [
        term[:-1] if term.endswith("s") and len(term) > 3 else term
        for term in (str(item) for item in (focus or {}).get("terms") or [])
        if term and term not in lowered
    ][:6]
    parts = [*("(CASE WHEN instr(content, ?) > 0 THEN 4 ELSE 0 END)" for _ in names),
             *("(CASE WHEN instr(lower(content), ?) > 0 THEN 1 ELSE 0 END)" for _ in terms)]
    return (" + ".join(parts) if parts else "0"), [*names, *terms]


async def requested_files_chunks(
    store,
    repo_id: str,
    file_paths: list[str],
    limit: int,
    staging_prefix: str | None = None,
    focus: dict | None = None,
) -> list[Dict]:
    """Fetch all explicitly requested files in one database round trip.

    A single OR query retains the per-path candidate budget while avoiding one
    network round trip per path. With a ``focus`` (the names and words of the
    question) the candidates are the sections that contain them, not the
    first sections of the file: a question about ``make_response`` in a
    1,500-line file needs line 1,267, not lines 1-660.
    """
    if not file_paths:
        return []
    score_sql, score_args = _focus_score_sql(focus)
    conditions: list[str] = []
    args: list[object] = [*score_args, repo_id]
    for file_path in file_paths:
        exact_or_suffix = escape_like(file_path.lower()) if "/" in file_path else f"%/{escape_like(file_path.lower())}"
        conditions.append("(lower(file_path) = ? OR lower(file_path) LIKE ? ESCAPE '\\')")
        args.extend([file_path.lower(), exact_or_suffix])
    # Hidden refresh rows are excluded in SQL so they never consume the limit.
    staging_filter = ""
    if staging_prefix:
        staging_filter = " AND id NOT LIKE ?"
        args.append(f"{staging_prefix}%")
    # A path named exactly (the root `index.js`) comes before same-named
    # files deeper down (`examples/*/index.js`), which used to fill the
    # budget first because they sort before it (round 3).
    exact_paths = [file_path.lower() for file_path in file_paths]
    exact_sql = f"CASE WHEN lower(file_path) IN ({', '.join('?' for _ in exact_paths)}) THEN 0 ELSE 1 END"
    args.extend(exact_paths)
    args.append(max(1, limit) * len(file_paths))
    rows = await store.fetch_all(
        f"SELECT id, file_path, start_line, end_line, language, symbols, content, ({score_sql}) AS focus_score FROM chunks "
        f"WHERE repo_id = ? AND ({' OR '.join(conditions)}){staging_filter} "
        f"ORDER BY {exact_sql}, focus_score DESC, file_path, start_line LIMIT ?",
        args,
    )
    found_exact = {str(row.get("file_path") or "").lower() for row in rows if isinstance(row, dict)} & set(exact_paths)
    kept = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row.pop("focus_score", None)
        path = str(row.get("file_path") or "").lower()
        # A bare name that exists exactly means that file, not its namesakes.
        if path not in found_exact and any(path.endswith(f"/{name}") for name in found_exact if "/" not in name):
            continue
        kept.append(row)
    return kept


# Ranking of the sections inside a named file. Declaring a name the question
# uses outranks any number of mentions; mentions outrank plain words.
SECTION_DECLARATION_WEIGHT = 6.0
SECTION_MENTION_WEIGHT = 3.0
SECTION_QUALIFIED_WEIGHT = 2.0
SECTION_TERM_WEIGHT = 0.5
# A question word that names a function or method the section declares.
SECTION_TERM_DECLARATION_WEIGHT = 1.5
# Sections of a named file shown before related evidence from other files.
NAMED_FILE_LEADING_SECTIONS = 3
# Words that say how to read a named file, or who is asking, not what to
# look for in it: "explain httpx/_client.py", "the imports at the top of
# app.py", "give me a tour of app.py for a new engineer". With nothing else
# to rank by, the file is read from the top.
FOCUS_INSTRUCTION_WORDS = {
    "explain", "explained", "explaining", "explanation", "summarize", "summarise", "summary", "overview",
    "describe", "description", "walkthrough", "top", "bottom", "beginning", "file", "files", "module", "modules",
    "line", "lines", "section", "sections", "part", "parts", "purpose", "contents", "content", "entire", "whole",
    "everything", "tell", "understand", "read", "look", "detail", "detailed", "details", "brief", "briefly",
    "tour", "help", "break", "can", "you", "for", "new", "engineer", "engineers", "newcomer", "beginner",
}


def question_focus(query: str, requested_paths: list[str] | None = None) -> dict:
    """What a question is about, for ranking the sections of a file.

    ``names`` are code names (identifiers and dotted members such as the
    ``get`` of ``Client.get``), matched with exact case; ``qualified`` keeps
    their owners; ``terms`` are the other question words. Words that only
    repeat a requested path ("flask", "client") are dropped because every
    section of that file contains them, and so are reading instructions
    ("explain", "top").
    """
    qualified = extract_qualified_names(query)
    names = list(dict.fromkeys([*extract_question_identifiers(query), *(member for _, member in qualified)]))
    path_words = {token for path in requested_paths or [] for token in re.split(r"[^a-z0-9]+", path.lower()) if token}
    lowered_names = {name.lower() for name in names}
    terms = [
        term for term in search_terms(query)
        if term not in lowered_names and term.strip("_") not in path_words and term not in FOCUS_INSTRUCTION_WORDS
    ]
    return {"names": names[:8], "qualified": qualified, "terms": terms}


def _term_regex(term: str) -> re.Pattern:
    """A question word as a whole word, allowing a plural or verb ending:
    "imports" matches ``import`` and ``imported``, "top" does not match
    ``stop``. Inside identifiers, ``_`` counts as a word boundary."""
    stem = term[:-1] if term.endswith("s") and len(term) > 3 else term
    return re.compile(rf"(?<![a-z0-9]){re.escape(stem)}(?:s|es|ed|ing)?(?![a-z0-9])")


_CALLABLE_KINDS = frozenset({"def", "function", "fn", "fun", "func", "method"})


def callable_term_names(content: str, terms: list[str], conventions: frozenset[str] | set[str] = frozenset(),
                        path: str | None = None) -> dict[str, set[str]]:
    """``{question word: names}`` of the functions and methods this code
    declares that the word names: "retry" for ``async #retryFromError(...)``,
    "delay" for ``#calculateDelay(...)``. A word the code only mentions does
    not count; the declaration's name does. A name opened by one of the
    repository's naming conventions (word stems, see
    ``declaration_conventions``: ``test_create`` in a pytest suite) names a
    test or a family, not the thing its other words describe, so it does not
    count."""
    from retrieval import provenance
    from retrieval.code_search import line_declaration

    wanted = {provenance.word_stem(term): term for term in terms if len(term) >= 3}
    found: dict[str, set[str]] = {}
    if not wanted:
        return found
    # A method of a class the question names, whose own name carries another
    # question word (``Choice.shell_complete`` for "completion of Choice
    # values"), holds both words as one qualified name. The method's word may
    # be the verb of the question's noun ("complete" for "completion").
    nouns = {_noun_stem(term): term for term in terms if len(term) >= 3 and _noun_stem(term)}
    owner: tuple[str, int, list[str]] | None = None
    for line in str(content or "").split("\n"):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if owner and stripped and indent <= owner[1]:
            owner = None
        declaration = line_declaration(line, path=path)
        if declaration and declaration[1] == "class":
            # The question names the class itself ("Choice"), not one word of it.
            class_words = _name_words(declaration[0])
            class_terms = [wanted[provenance.word_stem(class_words[0])]] if (
                len(class_words) == 1 and provenance.word_stem(class_words[0]) in wanted) else []
            owner = (declaration[0], indent, class_terms)
            continue
        if "(" not in line:
            continue
        if not declaration or declaration[1] not in _CALLABLE_KINDS:
            continue
        words = _name_words(declaration[0])
        if words and provenance.word_stem(words[0]) in conventions:
            continue
        for word in words:
            term = wanted.get(provenance.word_stem(word))
            if term:
                found.setdefault(term, set()).add(declaration[0])
        if owner and owner[2] and indent > owner[1]:
            own = {wanted.get(provenance.word_stem(word)) or nouns.get(provenance.word_stem(word)) for word in words} - {None}
            if own - set(owner[2]):
                qualified = f"{owner[0]}.{declaration[0]}"
                for term in {*own, *owner[2]}:
                    found.setdefault(term, set()).add(qualified)
    return found


def _noun_stem(term: str) -> str | None:
    """The verb stem of a noun made with -ion ("completion" -> "complet",
    the stem of "complete"), or None."""
    from retrieval import provenance

    match = re.match(r"^([a-z]{4,})ions?$", term.lower())
    return provenance.word_stem(match.group(1) + "e") if match else None


# Words that open accessor, predicate and dispatcher names in every
# language (``get_x``, ``is_x``, ``handle_x``): a question word like these
# says how, not what. A backstop only; repository conventions are measured
# (``declaration_conventions``).
NAMING_CONVENTION_VERBS = frozenset({"get", "set", "is", "has", "do", "make", "run", "handle", "handler"})
# A first word that opens this share of a repository's declared names is a
# naming convention there (``test_*`` in a pytest suite, ``should*`` in mocha
# specs), not a topic.
NAMING_CONVENTION_SHARE = 0.10
# At most this many sections are lifted for declaring question words, so a
# question of several words cannot replace the keyword ranking.
DECLARED_SECTION_CAP = 2
_CONVENTION_CACHE: dict[str, tuple[float, frozenset[str]]] = {}
_PROJECT_WORDS_CACHE: dict[str, tuple[float, frozenset[str]]] = {}


async def project_name_words(store, repo_id: str) -> frozenset[str]:
    """Word stems of the repository's name ("request" in requests): every
    declaration there is about it, so the word says nothing about where."""
    import time as _time

    from retrieval import provenance

    cached = _PROJECT_WORDS_CACHE.get(repo_id)
    now = _time.monotonic()
    if cached and now - cached[0] < _CONVENTION_TTL_SECONDS:
        return cached[1]
    rows = await store.fetch_all("SELECT repo_name, github_url FROM repos WHERE id = ?", [repo_id]) or []
    words: set[str] = set()
    for row in rows[:1]:
        if not isinstance(row, dict):
            continue
        for name in (str(row.get("repo_name") or ""),
                     re.sub(r"\.git$", "", str(row.get("github_url") or "").rstrip("/").rsplit("/", 1)[-1])):
            for word in _name_words(name):
                if len(word) >= 3:
                    words.update({provenance.word_stem(word), provenance.word_stem(word.rstrip("s"))})
    result = frozenset(words)
    _PROJECT_WORDS_CACHE[repo_id] = (now, result)
    if len(_PROJECT_WORDS_CACHE) > 256:
        oldest = min(_PROJECT_WORDS_CACHE, key=lambda key: _PROJECT_WORDS_CACHE[key][0])
        _PROJECT_WORDS_CACHE.pop(oldest, None)
    return result
_CONVENTION_TTL_SECONDS = 600.0


async def declaration_conventions(store, repo_id: str) -> frozenset[str]:
    """Word stems that open a large share of the repository's declared names
    (``test`` where half the functions are ``test_*``), from the indexed
    symbol lists; cached briefly."""
    import time as _time

    from retrieval import provenance

    cached = _CONVENTION_CACHE.get(repo_id)
    now = _time.monotonic()
    if cached and now - cached[0] < _CONVENTION_TTL_SECONDS:
        return cached[1]
    rows = await store.fetch_all(
        "SELECT symbols FROM chunks WHERE repo_id = ? AND symbols != '[]' LIMIT 20000", [repo_id]
    ) or []
    names: set[str] = set()
    for row in rows or []:
        names.update(name for name in _symbol_list(row.get("symbols")) if isinstance(name, str))
    first_words: dict[str, int] = defaultdict(int)
    for name in names:
        words = _name_words(name)
        if words:
            first_words[provenance.word_stem(words[0])] += 1
    result = frozenset(
        stem for stem, count in first_words.items()
        if len(names) >= 20 and count >= 5 and count / len(names) >= NAMING_CONVENTION_SHARE
    )
    _CONVENTION_CACHE[repo_id] = (now, result)
    if len(_CONVENTION_CACHE) > 256:
        oldest = min(_CONVENTION_CACHE, key=lambda key: _CONVENTION_CACHE[key][0])
        _CONVENTION_CACHE.pop(oldest, None)
    return result


def callable_term_declarations(content: str, terms: list[str]) -> list[str]:
    """The question words that name a function or method this code declares."""
    return list(callable_term_names(content, terms))


def score_file_section(chunk: Dict, focus: dict) -> tuple[float, list[str], list[str]]:
    """Score one section for a question: ``(score, declared names, mentioned names)``."""
    content = str(chunk.get("content") or "")
    symbols = set(_symbol_list(chunk.get("symbols")))
    score, declared, mentioned = 0.0, [], []
    for name in focus.get("names") or []:
        mentions = len(re.findall(rf"(?<![\w$]){re.escape(name)}(?![\w$])", content))
        if name in symbols or _definition_regex(name).search(content):
            score += SECTION_DECLARATION_WEIGHT
            declared.append(name)
        if mentions:
            score += SECTION_MENTION_WEIGHT + 0.25 * min(mentions, 4)
            mentioned.append(name)
    for owner, member in focus.get("qualified") or []:
        if re.search(rf"(?<![\w$]){re.escape(owner)}\.(?:prototype\.)?{re.escape(member)}(?![\w$])", content):
            score += SECTION_QUALIFIED_WEIGHT
    lowered = content.lower()
    score += SECTION_TERM_WEIGHT * sum(1 for term in focus.get("terms") or [] if _term_regex(term).search(lowered))
    return score, declared, mentioned


def _term_home_sections(chunks: list[Dict], terms: list[str]) -> dict[int, list[str]]:
    """``{index: words}``: for each question word, the one section that
    declares the most functions or methods it names, when that is at least
    two ("the retry logic": the section with ``#retry()`` and
    ``#retryFromError()``, not every section mentioning retries)."""
    if not terms:
        return {}
    named = [callable_term_names(str(chunk.get("content") or ""), terms, path=chunk.get("file_path"))
             for chunk in chunks]
    homes: dict[int, list[str]] = {}
    for term in terms:
        counts = [(len(found.get(term) or ()), -index) for index, found in enumerate(named)]
        best = max(counts, default=(0, 0))
        if best[0] >= 2 and sum(1 for count in counts if count[0] == best[0]) == 1:
            homes.setdefault(-best[1], []).append(term)
    return homes


def rank_file_sections(chunks: list[Dict], focus: dict) -> list[Dict]:
    """Order sections of named files by relevance to the question.

    Each returned copy carries ``_section_score`` and a reason naming the
    declarations or mentions it contains. With nothing to rank by, sections
    keep line order, so "explain this file" still starts at the top.
    """
    ranked: list[tuple[float, Dict]] = []
    homes = _term_home_sections(chunks, [str(term) for term in focus.get("terms") or []])
    for index, chunk in enumerate(chunks):
        score, declared, mentioned = score_file_section(chunk, focus)
        # "the retry logic": the section declaring ``#retry()`` and
        # ``#retryFromError()`` holds it; mentioning the word is not enough.
        score += SECTION_TERM_DECLARATION_WEIGHT * len(homes.get(index) or [])
        enriched = dict(chunk)
        reasons = ["Explicit file path requested in the question"]
        if declared:
            reasons.append("Defines " + ", ".join(f"`{name}`" for name in declared) + ", named in the question")
        elif mentioned:
            reasons.append("Uses " + ", ".join(f"`{name}`" for name in mentioned) + ", named in the question")
        enriched["_retrieval_methods"] = ["requested_file"]
        enriched["_retrieval_reasons"] = reasons
        enriched["_section_score"] = score
        enriched["_section_named"] = bool(declared or mentioned)
        ranked.append((score, enriched))
    ranked.sort(key=lambda item: (-item[0], str(item[1].get("file_path")), int(item[1].get("start_line") or 0)))
    return [chunk for _, chunk in ranked]


def _without_overlap(chunk: Dict, chosen: list[Dict]) -> Dict | None:
    """``chunk`` minus the lines ``chosen`` sections of its file already show
    (the longest remaining run), or ``None`` when little or nothing is new."""
    start, end = int(chunk["start_line"]), int(chunk["end_line"])
    covered = sorted(
        (int(other["start_line"]), int(other["end_line"])) for other in chosen
        if other.get("file_path") == chunk.get("file_path")
    )
    runs, cursor = [], start
    for first, last in covered:
        if last < cursor or first > end:
            continue
        if first > cursor:
            runs.append((cursor, first - 1))
        cursor = max(cursor, last + 1)
    if cursor <= end:
        runs.append((cursor, end))
    if not runs:
        return None
    first, last = max(runs, key=lambda run: run[1] - run[0])
    if (first, last) != (start, end) and last - first < 4:
        return None
    return window_chunk(chunk, first, last)


def select_named_sections(ranked: list[Dict], per_file_limit: int, leading_per_file: int) -> tuple[list[Dict], list[Dict]]:
    """Choose sections of named files from ``rank_file_sections`` output.

    Returns ``(leading, rest)``: each file's best sections first (so several
    named files all get their key evidence before any budget cut), then the
    remaining choices by score. Overlapping windows of two relevant sections
    merge into one span; a less relevant overlapping section keeps only its
    new lines, so filler never rides along with the best evidence.
    """
    by_file: dict[str, list[Dict]] = {}
    for chunk in ranked:
        by_file.setdefault(str(chunk.get("file_path") or ""), []).append(chunk)

    def names_a_symbol(chunk: Dict) -> bool:
        # Only sections that declare or use a name from the question merge;
        # a shared plain word is too weak a reason to show 400 lines.
        return bool(chunk.get("_section_named"))

    chosen_by_file: dict[str, list[Dict]] = {}
    for path, chunks in by_file.items():
        chosen: list[Dict] = []
        for chunk in chunks:
            if len(chosen) >= max(1, per_file_limit):
                break
            merged = None
            if names_a_symbol(chunk):
                for index, other in enumerate(chosen):
                    if names_a_symbol(other):
                        merged = merge_overlapping_chunk(other, chunk)
                        if merged is not None:
                            chosen[index] = merged
                            break
            if merged is None:
                remainder = _without_overlap(chunk, chosen)
                if remainder is not None:
                    chosen.append(remainder)
        # A later merge can grow a section over one chosen after it (1-150
        # plus 111-260 reaches into 221-370); show each line once, keeping
        # it in the better-ranked section.
        distinct: list[Dict] = []
        for chunk in chosen:
            remainder = _without_overlap(chunk, distinct)
            if remainder is not None:
                distinct.append(remainder)
        chosen_by_file[path] = distinct
    leading: list[Dict] = []
    for rank in range(max(0, leading_per_file)):
        for chosen in chosen_by_file.values():
            if rank < len(chosen) and (rank == 0 or float(chosen[rank].get("_section_score") or 0) > 0):
                leading.append(chosen[rank])
    lead_ids = {id(chunk) for chunk in leading}
    rest = sorted(
        (chunk for chosen in chosen_by_file.values() for chunk in chosen if id(chunk) not in lead_ids),
        key=lambda chunk: (-float(chunk.get("_section_score") or 0), str(chunk.get("file_path")), int(chunk.get("start_line") or 0)),
    )
    return leading, rest


async def complete_files_chunks(
    store,
    repo_id: str,
    file_paths: list[str],
    per_file_limit: int,
    staging_prefix: str | None = None,
) -> list[Dict]:
    """Fetch a bounded, complete source sequence for each selected file.

    Ordinary retrieval intentionally samples chunks. Code editing cannot: a
    patch generated from only the first two chunks can miss an import, a
    caller, or the second half of the requested function. Windowing applies
    the limit independently per file in one Turso round trip, preserving line
    order without allowing a large file to starve the other edit targets.
    """
    paths = list(dict.fromkeys(str(path).strip() for path in file_paths if str(path).strip()))
    if not paths:
        return []
    placeholders = ",".join("?" for _ in paths)
    # Filter hidden refresh rows before windowing so a changed file's
    # replacement rows cannot use up its per-file budget.
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    args: list[object] = [repo_id, *paths, *staging_args, max(1, int(per_file_limit))]
    try:
        return await store.fetch_all(
            "WITH ranked AS ("
            "SELECT id, file_path, start_line, end_line, language, symbols, content, "
            "ROW_NUMBER() OVER (PARTITION BY file_path ORDER BY start_line, id) AS file_rank "
            f"FROM chunks WHERE repo_id = ? AND file_path IN ({placeholders}){staging_filter}"
            ") SELECT id, file_path, start_line, end_line, language, symbols, content "
            "FROM ranked WHERE file_rank <= ? ORDER BY file_path, start_line, id",
            args,
        )
    except Exception as error:
        # Older SQLite/libSQL deployments may not support window functions.
        # The compatibility path is deliberately bounded and still returns
        # the complete prefix for every selected file.
        logger.warning("Windowed editing retrieval unavailable; using bounded file queries (%s)", type(error).__name__)
        rows: list[Dict] = []
        for path in paths:
            rows.extend(await requested_file_chunks(store, repo_id, path, per_file_limit))
        rows = exclude_staged(rows, staging_prefix)
        return sorted(rows, key=lambda row: (str(row.get("file_path", "")), int(row.get("start_line", 0))))


async def dependency_file_paths(store, repo_id: str, target_paths: list[str], limit: int = 8) -> list[str]:
    """Return local import/caller paths for an editing target.

    The graph is conservative and contains only resolved same-repository
    edges. Including both directions gives the code model the imports a file
    uses and the callers that must continue to compile after the change.
    """
    paths = list(dict.fromkeys(str(path).strip() for path in target_paths if str(path).strip()))
    if not paths:
        return []
    placeholders = ",".join("?" for _ in paths)
    rows = await store.fetch_all(
        "SELECT source_file, target_file FROM repo_dependencies WHERE repo_id = ? AND "
        f"(source_file IN ({placeholders}) OR target_file IN ({placeholders})) "
        "ORDER BY source_file, target_file LIMIT ?",
        [repo_id, *paths, *paths, max(1, int(limit))],
    )
    related: list[str] = []
    for row in rows:
        for value in (row.get("source_file"), row.get("target_file")):
            value = str(value or "").strip()
            if value and value not in paths and value not in related:
                related.append(value)
    return related[: max(1, int(limit))]


def _editing_candidate_paths(
    chunks: list[Dict],
    requested_paths: list[str],
    max_files: int,
) -> list[str]:
    """Rank files, rather than chunks, before expanding editing evidence."""
    scores: dict[str, float] = {}
    order: dict[str, int] = {}
    for rank, chunk in enumerate(chunks):
        path = str(chunk.get("file_path") or "").strip()
        if not path or is_overview_file(path):
            continue
        order.setdefault(path, rank)
        score = float(chunk.get("_relevance_score") or 0.0)
        methods = set(chunk.get("_retrieval_methods") or [])
        if "workflow_target" in methods:
            score += 1.0
        # Earlier ranked chunks and multiple independent matches are useful
        # signals, but never outweigh an explicitly named target.
        contribution = score + 1.0 / (rank + 1)
        plan = chunk.get("_evidence_plan") or {}
        # A change request targets implementation code: tests, specs and
        # prose docs are edit targets only when the request is about them.
        if (is_test_path(path) and not plan.get("tests_requested")) or (is_doc_path(path) and not plan.get("docs_requested")):
            contribution *= 0.1
        scores[path] = scores.get(path, 0.0) + contribution
    explicit = [path for path in requested_paths if path and not is_overview_file(path)]
    ranked = sorted(scores, key=lambda path: (-scores[path], order[path], path))
    result: list[str] = []
    for path in [*explicit, *ranked]:
        if path not in result:
            result.append(path)
        if len(result) >= max(1, int(max_files)):
            break
    return result


async def expand_editing_evidence(
    store,
    repo_id: str,
    candidate_chunks: list[Dict],
    requested_paths: list[str],
    *,
    issue_request: bool,
    staging_prefix: str | None = None,
) -> list[Dict]:
    """Replace sampled editing candidates with complete bounded file context."""
    if not candidate_chunks and not requested_paths:
        return []
    max_files = max(1, int(settings.editing_max_files))
    # Reserve a couple of slots for resolved callers/imports on issue-driven
    # edits. Without this reservation the ranked candidates could fill the
    # entire file budget before the dependency graph was consulted.
    candidate_limit = max(1, max_files - 2) if issue_request else max_files
    candidate_limit = max(candidate_limit, len(requested_paths))
    target_paths = _editing_candidate_paths(candidate_chunks, requested_paths, candidate_limit)
    if issue_request and target_paths:
        try:
            related = await dependency_file_paths(
                store, repo_id, target_paths[:max_files], limit=max_files * 2,
            )
        except Exception as error:
            logger.warning("Editing dependency retrieval unavailable for %s (%s)", repo_id, type(error).__name__)
            related = []
        for path in related:
            if path not in target_paths and len(target_paths) < max_files:
                target_paths.append(path)
    if not target_paths:
        return candidate_chunks
    rows = await complete_files_chunks(
        store, repo_id, target_paths, settings.editing_max_chunks_per_file, staging_prefix=staging_prefix,
    )
    if not rows:
        return candidate_chunks
    candidate_by_id = {str(chunk.get("id")): chunk for chunk in candidate_chunks}
    path_rank = {path: index for index, path in enumerate(target_paths)}
    expanded: list[Dict] = []
    for row in sorted(rows, key=lambda item: (path_rank.get(str(item.get("file_path")), max_files), int(item.get("start_line", 0)))):
        base = dict(candidate_by_id.get(str(row.get("id")), row))
        base.update({
            "id": row.get("id"), "file_path": row.get("file_path"),
            "start_line": row.get("start_line"), "end_line": row.get("end_line"),
            "language": row.get("language"), "symbols": row.get("symbols") or [],
            "content": row.get("content") or "",
        })
        is_explicit_target = str(row.get("file_path")) in requested_paths
        methods = list(dict.fromkeys([
            *(base.get("_retrieval_methods") or []),
            # Preserve the exact-file method for compatibility and clearer
            # citations. The additional method is useful only for inferred
            # candidates that were expanded from sampled evidence.
            *([] if is_explicit_target else ["editing_target_file"]),
        ]))
        reasons = list(dict.fromkeys([
            *(base.get("_retrieval_reasons") or []),
            "Complete bounded source for a proposed code edit",
        ]))
        if is_explicit_target:
            reasons.append("Explicit file path requested in the question")
        base["_retrieval_methods"] = methods
        base["_retrieval_reasons"] = list(dict.fromkeys(reasons))
        expanded.append(base)
    return expanded


async def path_hint_chunks(
    store,
    repo_id: str,
    hint: str,
    limit: int = 2,
    include_overview_files: bool = False,
    terms: list[str] | None = None,
) -> list[Dict]:
    """Fetch a small representative sample for an evidence-plan path hint.

    With question ``terms`` the sample is the sections that contain the most
    of them, not the first sections of the first matching file.
    """
    overview_filter = "" if include_overview_files else f" AND NOT {overview_file_sql('chunks')}"
    score_sql, score_args = _focus_score_sql({"terms": terms or []})
    rows = await store.fetch_all(
        f"SELECT id, file_path, start_line, end_line, language, symbols, content, ({score_sql}) AS focus_score FROM chunks "
        f"WHERE repo_id = ? AND lower(file_path) LIKE ?{overview_filter} ORDER BY focus_score DESC, file_path, start_line LIMIT ?",
        [*score_args, repo_id, f"%{hint.lower()}%", limit],
    )
    for row in rows:
        if isinstance(row, dict):
            row.pop("focus_score", None)
    return rows


async def path_hint_chunks_batch(
    store,
    repo_id: str,
    hints: list[str],
    limit: int = 2,
    include_overview_files: bool = False,
    terms: list[str] | None = None,
) -> list[Dict]:
    """Fetch the bounded result for every path hint in one SQL statement.

    The window function applies the same ``LIMIT`` independently to each hint
    that the former one-query-per-hint implementation used. Within a hint,
    sections containing more of the question ``terms`` come first (line
    order breaks ties), so a hint does not always sample the head of the
    alphabetically first file. Rows carry the matching hint so callers can
    preserve the evidence-plan explanations.
    """
    hints = list(dict.fromkeys(hints))
    if not hints:
        return []
    score_sql, score_args = _focus_score_sql({"terms": terms or []})
    term_order = f"{score_sql.replace('content', 'c.content')} DESC, " if score_args else ""
    values = ", ".join("(?, ?, ?)" for _ in hints)
    args: list[object] = []
    for hint_index, hint in enumerate(hints):
        args.extend([hint_index, hint, f"%{hint.lower()}%"])
    args.extend([*score_args, repo_id, max(1, limit)])
    overview_filter = "" if include_overview_files else f" AND NOT {overview_file_sql('c')}"
    try:
        rows = await store.fetch_all(
            "WITH hints(hint_order, hint, pattern) AS (VALUES " + values + "), "
            "ranked AS ("
            "SELECT c.id, c.file_path, c.start_line, c.end_line, c.language, c.symbols, c.content, "
            "h.hint AS matched_hint, h.hint_order AS hint_order, "
            f"ROW_NUMBER() OVER (PARTITION BY h.hint ORDER BY {term_order}c.file_path, c.start_line) AS hint_rank "
            "FROM chunks c JOIN hints h ON lower(c.file_path) LIKE h.pattern "
            f"WHERE c.repo_id = ?{overview_filter}) "
            "SELECT id, file_path, start_line, end_line, language, symbols, content, matched_hint, hint_order "
            "FROM ranked WHERE hint_rank <= ? ORDER BY hint_order, file_path, start_line",
            args,
        )
        return rows
    except Exception as error:
        # Keep repositories created on older SQLite/libSQL versions working;
        # the compatibility path has identical per-hint ordering and limits.
        logger.warning("Batched path-hint retrieval unavailable; using compatibility queries (%s)", type(error).__name__)
        rows: list[Dict] = []
        for hint_order, hint in enumerate(hints):
            for chunk in await path_hint_chunks(
                store, repo_id, hint, limit=limit, include_overview_files=include_overview_files, terms=terms,
            ):
                row = dict(chunk)
                row["matched_hint"] = hint
                row["hint_order"] = hint_order
                rows.append(row)
        return rows


async def dependent_file_chunks(store, repo_id: str, target_paths: list[str], limit: int = 20) -> list[Dict]:
    """Retrieve files that import a target according to the resolved graph."""
    if not target_paths:
        return []
    target_conditions = []
    target_args = []
    for path in target_paths:
        escaped_path = escape_like(path)
        target_conditions.append("(d.target_file = ? OR d.target_file LIKE ? ESCAPE '\\')")
        target_args.extend([path, f"%/{escaped_path}"])
    return await store.fetch_all(
        "SELECT DISTINCT c.id, c.file_path, c.start_line, c.end_line, c.language, c.symbols, c.content "
        "FROM repo_dependencies d JOIN chunks c ON c.repo_id = d.repo_id AND c.file_path = d.source_file "
        f"WHERE d.repo_id = ? AND ({' OR '.join(target_conditions)}) "
        "ORDER BY c.file_path, c.start_line LIMIT ?",
        [repo_id, *target_args, limit],
    )


def window_chunk(chunk: Dict, first_line: int, last_line: int) -> Dict | None:
    """A copy of ``chunk`` cut to ``first_line..last_line``, content aligned.

    An import line or a single call site needs a few lines of evidence, not
    the whole 150-line section around it.
    """
    start, end = int(chunk["start_line"]), int(chunk["end_line"])
    first, last = max(int(first_line), start), min(int(last_line), end)
    if last < first:
        return None
    if (first, last) == (start, end):
        return dict(chunk)
    lines = _chunk_lines(chunk)
    if lines is None:
        return None
    window = dict(chunk)
    window["id"] = f"{chunk.get('id')}#L{first}-L{last}"
    window["start_line"], window["end_line"] = first, last
    window["content"] = "\n".join(lines[first - start:last - start + 1])
    return window


_ENCLOSING_DECLARATION = re.compile(
    r"^\s*(?:(?:export|default|public|private|protected|static|async)\s+)*"
    r"(?:def|class|function\*?|fn|func)\s+[\w$]+|^\s*[\w$.]+\s*[:=]\s*(?:async\s+)?function\b"
)


def _code_line_mask(lines: list[str]) -> list[bool]:
    """Which lines are code: not imports, comments, doctest prompts, or lines
    inside a Python docstring (a section is assumed to start outside one)."""
    mask: list[bool] = []
    in_docstring = False
    for line in lines:
        stripped = line.strip()
        quotes = stripped.count('"""') + stripped.count("'''")
        mask.append(not (in_docstring or quotes) and not stripped.startswith(("import ", "from ", "#", "//", "*", ">>>")))
        if quotes % 2:
            in_docstring = not in_docstring
    return mask


def call_site_window(chunk: Dict, names: list[str], *, max_lines: int = 60) -> Dict | None:
    """The lines around the first call of ``names`` in a chunk, starting at the
    enclosing declaration when it is close, so the caller is identifiable."""
    lines = _chunk_lines(chunk)
    if lines is None:
        return None
    start = int(chunk["start_line"])
    patterns = [
        (re.compile(rf"(?<![\w$]){re.escape(name)}\s*\("), _definition_regex(name)) for name in names if name
    ]
    # Usage examples inside a docstring are neither call sites nor the
    # enclosing function, so only code lines are considered.
    code = _code_line_mask(lines)
    for offset, line in enumerate(lines):
        if not code[offset] or not any(call.search(line) and not declaration.search(line) for call, declaration in patterns):
            continue
        first = max(0, offset - 8)
        for back in range(offset, max(-1, offset - max_lines), -1):
            if code[back] and _ENCLOSING_DECLARATION.search(lines[back]):
                first = back
                break
        return window_chunk(chunk, start + first, start + min(len(lines) - 1, offset + 3))
    return None


async def importer_windows(
    store,
    repo_id: str,
    target_paths: list[str],
    *,
    limit: int = 4,
    include_tests: bool = False,
    staging_prefix: str | None = None,
) -> list[Dict]:
    """The import statements of files that import a target (resolved graph).

    One row per importing file: the section containing the import line, cut
    to the statement (up to its closing parenthesis), so "which modules
    import X?" is answered with exact, verifiable lines.
    """
    paths = list(dict.fromkeys(str(path) for path in target_paths if path))
    if not paths:
        return []
    placeholders = ",".join("?" for _ in paths)
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND c.id NOT LIKE ?", [f"{staging_prefix}%"])
    rows = await store.fetch_all(
        "SELECT d.source_file, d.target_file, d.line_number, c.id, c.file_path, c.start_line, c.end_line, c.language, "
        "c.symbols, c.content FROM repo_dependencies d JOIN chunks c ON c.repo_id = d.repo_id AND c.file_path = d.source_file "
        "AND c.start_line <= d.line_number AND c.end_line >= d.line_number "
        f"WHERE d.repo_id = ? AND d.target_file IN ({placeholders}) AND d.line_number > 0{staging_filter} "
        "ORDER BY d.source_file, c.start_line LIMIT ?",
        [repo_id, *paths, *staging_args, max(1, limit) * 4],
    )
    windows: dict[str, Dict] = {}
    for row in exclude_staged(rows, staging_prefix):
        source = str(row.get("source_file") or "")
        if not source or source in windows or source in paths or (is_test_path(source) and not include_tests):
            continue
        line = int(row.get("line_number") or 0)
        lines = _chunk_lines(row) or []
        offset = line - int(row.get("start_line") or 0)
        last = line
        # A parenthesised multi-line import ends at its closing parenthesis.
        if 0 <= offset < len(lines) and "(" in lines[offset] and ")" not in lines[offset]:
            for extra in range(offset + 1, min(len(lines), offset + 30)):
                if ")" in lines[extra]:
                    last = line + (extra - offset)
                    break
        chunk = {key: row.get(key) for key in ("id", "file_path", "start_line", "end_line", "language", "symbols", "content")}
        window = window_chunk(chunk, line, last)
        if window:
            window["_imports"] = str(row.get("target_file") or "")
            windows[source] = window
    ordered = sorted(windows.values(), key=lambda item: (is_test_path(str(item.get("file_path"))), str(item.get("file_path"))))
    return ordered[: max(1, limit)]


# "Which modules import X?" shows this many importers' import statements.
IMPORTER_LIST_LIMIT = 16
IMPORTED_NAME_DECLARATIONS = 4


async def importer_files(store, repo_id: str, target_paths: list[str]) -> list[str]:
    """Every file the resolved import graph says imports one of the targets."""
    paths = list(dict.fromkeys(str(path) for path in target_paths if path))
    if not paths:
        return []
    placeholders = ",".join("?" for _ in paths)
    rows = await store.fetch_all(
        f"SELECT DISTINCT source_file FROM repo_dependencies WHERE repo_id = ? AND target_file IN ({placeholders}) "
        "AND line_number > 0 ORDER BY source_file LIMIT 500",
        [repo_id, *paths],
    )
    return [str(row["source_file"]) for row in rows if row.get("source_file") and str(row["source_file"]) not in paths]


def note_importers(evidence_plan: dict, targets: list[str], files: list[str], shown: list[Dict], include_tests: bool) -> None:
    """Record how many files import the named files and how many are shown,
    so the answer says when its list of importers is partial."""
    listed = [path for path in files if include_tests or not is_test_path(path)]
    shown_paths = list(dict.fromkeys(str(row.get("file_path")) for row in shown))
    omitted = [path for path in listed if path not in shown_paths]
    evidence_plan["importers"] = {
        "targets": targets[:2],
        "total": len(listed),
        "shown": len(shown_paths),
        "omitted": omitted[:40],
        "omitted_count": len(omitted),
        "test_files": 0 if include_tests else sum(1 for path in files if is_test_path(path)),
    }


async def imported_name_declarations(store, repo_id: str, targets: list[str], importers: list[Dict],
                                     evidence_plan: dict, *, staging_prefix: str | None = None) -> list[Dict]:
    """The declaration lines (in the named file) of the names its importers
    import, most imported first: "``Request`` is declared at _models.py:382"
    is then a fact from the evidence, not a guess from the import lines."""
    from retrieval import provenance
    from retrieval.code_search import indexed_file_lines

    counts: dict[str, int] = {}
    for row in importers:
        path = str(row.get("file_path") or "")
        start = int(row.get("start_line") or 1)
        numbered = list(enumerate(str(row.get("content") or "").split("\n"), start=start))
        for statement in provenance.import_statements(path, numbered):
            for _, imported in statement["bindings"]:
                if imported not in {"default", "*", ""}:
                    counts[imported] = counts.get(imported, 0) + 1
    if not counts:
        return []
    files = await indexed_file_lines(store, repo_id, targets[:2], staging_prefix=staging_prefix)
    windows: list[Dict] = []
    for name in sorted(counts, key=lambda item: (-counts[item], item)):
        if len(windows) >= IMPORTED_NAME_DECLARATIONS:
            break
        for target in targets[:2]:
            lines = files.get(target) or {}
            line = _declaration_line(lines, name, target) if lines else None
            if not line:
                continue
            importer_count = counts[name]
            window = _evidence_window(
                target, lines, line, min(line + 2, max(lines)), language=None, label=name, method="requested_file",
                reason=f"Declaration of `{name}`, which {importer_count} of the importers shown import from {target}",
                evidence_plan=evidence_plan,
            )
            if window:
                windows.append(window)
            break
    return windows


_TEST_NAME_MARKERS = {"test", "tests", "spec", "specs", "e2e"}
# Only executable test code pairs with source; a stylesheet or template under
# tests/ is a fixture.
_TEST_CODE_PATH = re.compile(
    r"\.(?:py|js|jsx|mjs|cjs|ts|tsx|mts|cts|go|rb|java|kt|kts|scala|rs|php|cs|swift|ex|exs|dart|lua|clj)$",
    re.IGNORECASE,
)


def _name_tokens(text: str) -> set[str]:
    """Lowercase name tokens without test markers or plural ``s``."""
    tokens = {token for token in re.split(r"[^a-z0-9]+", str(text).lower()) if token} - _TEST_NAME_MARKERS
    return {token[:-1] if token.endswith("s") and len(token) > 3 else token for token in tokens}


def _test_pairing_tier(
    path: str,
    stems: list[str],
    members: list[tuple[str | None, str]],
    importers: set[str],
) -> int:
    """How strongly a test file's name ties it to the question (0 = not at all)."""
    base = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    base_tokens = _name_tokens(base)
    for owner, member in members:
        wanted = _name_tokens(member)
        if wanted and wanted <= base_tokens and (not owner or _name_tokens(owner) <= base_tokens):
            return 3
    # ``tests/test_foo.py``, ``foo.test.ts`` or ``test/foo.js``; a folder such
    # as ``tests/test_types/`` counts for a file that is itself named as a
    # test. A fixture such as ``tests/test_apps/cliapp/app.py`` is neither.
    parts = path.lower().split("/")
    named_as_test = bool(re.search(r"(?:^|[._-])(?:tests?|specs?)(?:[._-]|$)", parts[-1].rsplit(".", 1)[0]))
    in_test_root = len(parts) > 1 and parts[-2] in {"test", "tests", "spec", "specs", "__tests__"}
    stem_tokens = [_name_tokens(stem) for stem in stems]
    segments = [base_tokens] if named_as_test or in_test_root else []
    if named_as_test:
        segments.extend(_name_tokens(segment) for segment in parts[:-1])
    if path in importers or any(tokens and tokens == wanted for tokens in segments for wanted in stem_tokens):
        return 2
    first = base.lower().split(".", 1)[0]
    if len(first) >= 3 and any(len(stem) > 4 and stem != first and stem.startswith(first) for stem in stems):
        return 1
    return 0


async def paired_test_chunks(
    store,
    repo_id: str,
    source_paths: list[str],
    names: list[str],
    qualified: list[tuple[str, str]],
    *,
    limit: int = 3,
    staging_prefix: str | None = None,
    terms: list[str] | None = None,
) -> list[Dict]:
    """Test files that cover a source file or a named symbol, by convention.

    Tiers, strongest first: a test file named after the symbol
    (``res.redirect`` -> ``test/res.redirect.js``); a test named after the
    source file (``foo.py`` -> ``tests/test_foo.py``, ``foo.test.ts``) or a
    test that imports it; a test named with an abbreviation of the source
    file (``response.js`` -> ``test/res.*.js``). Only the strongest tier
    present is used. Each file contributes its section that mentions the
    names most.

    An abbreviation matches a whole family (21 ``test/res.*.js`` files for
    ``lib/response.js``), so that tier returns a generated listing of the
    family first, and only the members whose names share a question word
    (``cookie`` -> ``test/res.cookie.js``) as sections.
    """
    stems = []
    for path in source_paths:
        stem = str(path).replace("\\", "/").rsplit("/", 1)[-1].split(".", 1)[0].strip("_").lower()
        if len(stem) >= 3 and stem not in stems:
            stems.append(stem)
    members = [(owner.lower(), member.lower()) for owner, member in qualified]
    members.extend((None, name.lower()) for name in names if name and (None, name.lower()) not in members)
    patterns: list[str] = []
    for _, member in members:
        if len(member.strip("_")) >= 3:
            patterns.append(f"%{escape_like(member.strip('_'))}%")
    for stem in stems:
        patterns.append(f"%{escape_like(stem)}%")
        if len(stem) > 4:
            patterns.append(f"%/{escape_like(stem[:3])}.%")
    patterns = list(dict.fromkeys(patterns))[:12]
    if not patterns and not source_paths:
        return []
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    jobs = []
    if patterns:
        jobs.append(store.fetch_all(
            "SELECT DISTINCT file_path FROM chunks WHERE repo_id = ? AND ("
            + " OR ".join("lower(file_path) LIKE ? ESCAPE '\\'" for _ in patterns)
            + f"){staging_filter} LIMIT 400",
            [repo_id, *patterns, *staging_args],
        ))
    if source_paths:
        placeholders = ",".join("?" for _ in source_paths)
        jobs.append(store.fetch_all(
            f"SELECT DISTINCT source_file AS file_path FROM repo_dependencies WHERE repo_id = ? AND target_file IN ({placeholders}) LIMIT 200",
            [repo_id, *source_paths],
        ))
    results = await asyncio.gather(*jobs, return_exceptions=True)
    importers: set[str] = set()
    candidates: list[str] = []
    for index, result in enumerate(results):
        if isinstance(result, Exception):
            logger.debug("Test pairing lookup unavailable (%s)", type(result).__name__)
            continue
        is_import_job = bool(source_paths) and index == len(jobs) - 1
        for row in result:
            path = str(row.get("file_path") or "")
            if path and is_import_job:
                importers.add(path)
            if path and path not in candidates:
                candidates.append(path)
    tiers: dict[str, int] = {}
    for path in candidates:
        if is_test_path(path) and _TEST_CODE_PATH.search(path) and path not in source_paths:
            tier = _test_pairing_tier(path, stems, members, importers)
            if tier:
                tiers[path] = tier
    if not tiers:
        return []
    best = max(tiers.values())
    listing: Dict | None = None
    if best > 1:
        chosen = sorted(path for path, tier in tiers.items() if tier == best)[: max(1, limit)]
    else:
        family = sorted(path for path, tier in tiers.items() if tier == best)
        listing = _test_family_listing(family, source_paths)
        wanted = _name_tokens(" ".join([*(terms or []), *names, *(member for _, member in members)]))
        tokens = {path: _name_tokens(path.rsplit("/", 1)[-1].rsplit(".", 1)[0]) for path in family}
        # A token every member shares ("res") picks none of them out.
        shared = set.intersection(*tokens.values()) if len(family) > 1 else set()
        overlap = {path: len((tokens[path] - shared) & wanted) for path in family}
        chosen = sorted((path for path in family if overlap[path]), key=lambda path: (-overlap[path], path))
        chosen = chosen[: max(0, min(2, limit - 1))]
        if not chosen:
            return [listing]
    placeholders = ",".join("?" for _ in chosen)
    rows = await store.fetch_all(
        "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks "
        f"WHERE repo_id = ? AND file_path IN ({placeholders}){staging_filter} ORDER BY file_path, start_line LIMIT 80",
        [repo_id, *chosen, *staging_args],
    )
    needles = [re.compile(rf"(?<![\w$]){re.escape(member)}(?![\w$])", re.IGNORECASE) for _, member in members]
    best_rows: dict[str, tuple[int, Dict]] = {}
    for row in exclude_staged(rows, staging_prefix):
        path = str(row.get("file_path") or "")
        content = str(row.get("content") or "")
        hits = sum(len(needle.findall(content)) for needle in needles)
        if path not in best_rows or hits > best_rows[path][0]:
            best_rows[path] = (hits, row)
    result = [listing] if listing else []
    for path in chosen:
        if path in best_rows:
            row = dict(best_rows[path][1])
            row["_pairing_tier"] = tiers[path]
            result.append(row)
    return result


def _test_family_listing(family: list[str], source_paths: list[str]) -> Dict:
    """A generated evidence block naming every test file of an abbreviation
    family (``test/res.*.js`` for ``lib/response.js``), so an answer can name
    them all instead of presenting two arbitrary members as "the tests"."""
    folders = {path.rsplit("/", 1)[0] if "/" in path else "" for path in family}
    prefixes = {path.rsplit("/", 1)[-1].split(".", 1)[0] for path in family}
    sources = ", ".join(source_paths[:2])
    single = len(folders) == 1 and len(prefixes) == 1
    pattern = (
        f"{next(iter(folders)) + '/' if next(iter(folders)) else ''}{next(iter(prefixes))}.*"
        if single else f"tests named like {sources}"
    )
    lines = [
        f"{len(family)} test files are named like {sources}{f' ({pattern})' if single else ''}. "
        "They are paired by file name only; their contents were not all read.",
        "Files: " + ", ".join(family[:80]) + (f", and {len(family) - 80} more" if len(family) > 80 else ""),
    ]
    return {
        "id": f"test-listing:{pattern}:{sources}",
        "file_path": pattern,
        "start_line": 1,
        "end_line": len(lines),
        "language": "text",
        "symbols": [],
        "content": "\n".join(lines),
        "_synthetic": "test_file_listing",
    }


_LOCALE_PATH = re.compile(r"(?:^|/)(?:locales?|i18n|l10n|translations|lang)/")
_MIGRATION_PATH = re.compile(r"(?:^|/)migrations?/")
_I18N_QUESTION = re.compile(r"\b(?:i18n|l10n|translat\w*|locali[sz]\w*|locale\w*|language strings?|copy|wording)\b", re.IGNORECASE)
_MIGRATION_QUESTION = re.compile(r"\bmigrat\w*\b", re.IGNORECASE)
# Tests, specs, end-to-end suites, mocks and fixtures repeat the domain
# vocabulary of the code they exercise, so they collect keyword and semantic
# votes at once. They are evidence only when the question is about tests.
TEST_PATH_PATTERN = re.compile(
    r"(?:\.|/|_|-)(?:test|tests|spec|specs|e2e-spec|e2e|integration-test|integration\.test|stories|story)\.[a-z0-9]+$|"
    r"(?:^|/)(?:__tests__|__mocks__|__fixtures__|tests?|e2e|playwright|cypress|fixtures?|mocks?|testing|test-utils|__snapshots__)/",
    re.IGNORECASE,
)
TEST_QUESTION_PATTERN = re.compile(
    r"\b(?:tests?|testing|tested|unit[- ]tests?|spec|specs|e2e|end[- ]to[- ]end tests?|playwright|cypress|vitest|jest|"
    r"mocks?|mocked|fixtures?|coverage|storybook|stor(?:y|ies))\b",
    re.IGNORECASE,
)
# Prose documentation and agent/skill instruction files describe behaviour
# but are not the implementation. They are opt-in like README is.
DOC_PATH_PATTERN = re.compile(
    r"\.(?:md|mdx|markdown|rst|txt|adoc)$|(?:^|/)(?:docs?|documentation|agents|\.agents|\.claude|\.cursor|guides?|specs)/",
    re.IGNORECASE,
)
DOC_QUESTION_PATTERN = re.compile(
    r"\b(?:docs?|documentation|documented|readme|guides?|markdown|mdx|skills?|agents?\.md|claude\.md|"
    r"changelog|contributing|instructions?|rules?)\b",
    re.IGNORECASE,
)
# Scale of the demotion: larger than any single reciprocal-rank-fusion vote
# (1/61 ~ 0.016), so a test or doc only wins when nothing else matched.
_TEST_DOC_PENALTY = 0.05


def is_test_path(file_path: str) -> bool:
    return bool(TEST_PATH_PATTERN.search(str(file_path or "")))


def is_doc_path(file_path: str) -> bool:
    return bool(DOC_PATH_PATTERN.search(str(file_path or "")))


# "Library code (not tests or docs)" names tests and docs only to exclude
# them. A negated mention must neither lift the test/doc demotion nor count
# as a request for that evidence. Only explicit exclusion wording counts.
# "Not tested", "has no tests", "ships without tests", "without test
# coverage", "pytest ignores tests in X" and "how do I skip tests" are about
# tests, so "without", "ignore" and "skip" exclude only in phrases such as
# "without looking at the tests".
_SCOPE_WORD = r"(?:tests?|test\s+files?|test\s+code|specs?|docs?|documentation|examples?|fixtures?)"
NEGATED_SCOPE_PATTERN = re.compile(
    r"(?:\b(?:not|excluding|exclude|except|outside(?:\s+of)?|other\s+than|rather\s+than|instead\s+of|"
    r"without\s+(?:looking\s+(?:at|in(?:to)?)|reading|counting|including|considering|searching|opening))\s+|\bnon-?)"
    rf"(?:(?:the|any|in|from)\s+)?{_SCOPE_WORD}\b"
    rf"(?:\s*(?:,|/|\bor\b|\band\b|\bnor\b)\s*(?:the\s+)?{_SCOPE_WORD}\b)*",
    re.IGNORECASE,
)


def _negated_scopes(query: str) -> str:
    return " ".join(match.group(0) for match in NEGATED_SCOPE_PATTERN.finditer(str(query or "")))


def question_wants_tests(query: str) -> bool:
    return bool(TEST_QUESTION_PATTERN.search(NEGATED_SCOPE_PATTERN.sub(" ", query or "")))


# "Which version removed app.del?", "What changed in the 0.28.0 release?":
# release history, which a changelog (History.md, CHANGES.rst) records. The
# history is a past event about a named thing (removed/added/changed), or the
# question names the changelog, release notes or a release by number. "Which
# Python versions does httpx support and where would I change that?" asks
# what the project supports now: the manifest answers it, not the changelog.
_HISTORY_PAST = r"(?:removed|added|introduced|deprecated|dropped|replaced|renamed|changed|fixed)"
_HISTORY_VERB = r"(?:remove|add|introduce|deprecate|drop|replace|rename|change|fix)"
EXPLICIT_HISTORY_PATTERN = re.compile(
    r"\brelease\s+notes?\b|\bchange-?logs?\b|\bv?\d+\.\d+(?:\.\d+)?\s+release\b",
    re.IGNORECASE,
)
RELEASE_HISTORY_QUESTION_PATTERN = re.compile(
    rf"\b(?:which|what)\s+(?:[\w.-]+\s+)?(?:version|release)s?\b[^?]*?\b{_HISTORY_PAST}\b"
    rf"|\b{_HISTORY_PAST}\b[^?]*?\b(?:in|since)\s+(?:the\s+)?(?:version\s+|release\s+)?v?\d+\.\d+"
    rf"|\bwhen\s+(?:was|were)\b[^?]*?\b{_HISTORY_PAST}\b"
    rf"|\bwhen\s+did\b[^?]*?\b{_HISTORY_VERB}\b",
    re.IGNORECASE,
)
# What the project supports or requires now ("which versions does it
# support", "the minimum", "the pin", "the engines field"): not history.
CURRENT_SUPPORT_PATTERN = re.compile(
    r"\b(?:does|do|is|are|will|can)\b[^?]*?\b(?:support(?:s|ed)?|requir(?:e|es|ed)|needs?|needed)\b"
    r"|\b(?:minimum|pin(?:s|ned)?|engines?)\b",
    re.IGNORECASE,
)
VERSION_NUMBER_PATTERN = re.compile(r"(?<![\w.])v?(\d+\.\d+(?:\.\d+)?)(?![\w.]*\w)")


def is_release_history_question(query: str) -> bool:
    """A question about release history: the changelog is evidence for it
    and is ranked like a file the question names."""
    text = NEGATED_SCOPE_PATTERN.sub(" ", query or "")
    if EXPLICIT_HISTORY_PATTERN.search(text):
        return True
    return bool(RELEASE_HISTORY_QUESTION_PATTERN.search(text)) and not CURRENT_SUPPORT_PATTERN.search(text)


def changelog_admitted(query: str) -> bool:
    """The changelog may be evidence (not ranked up): a release-history
    question, or one that writes a version number ("does 0.28 still accept
    proxies="), where a release entry can answer it."""
    text = NEGATED_SCOPE_PATTERN.sub(" ", query or "")
    return is_release_history_question(text) or bool(VERSION_NUMBER_PATTERN.search(text))


def question_wants_docs(query: str) -> bool:
    text = NEGATED_SCOPE_PATTERN.sub(" ", query or "")
    return (bool(DOC_QUESTION_PATTERN.search(text)) or is_explicit_overview_request(text)
            or is_release_history_question(text))


def question_excludes_tests(query: str) -> bool:
    """The question explicitly rules out tests ("not tests", "excluding specs").

    A question that also asks about tests or coverage ("which code outside
    the tests has no test coverage?") needs that evidence, so a request
    always wins over an exclusion.
    """
    return bool(
        re.search(r"\b(?:tests?|test\s+files?|test\s+code|specs?|fixtures?)\b", _negated_scopes(query), re.IGNORECASE)
    ) and not question_wants_tests(query)


def question_excludes_docs(query: str) -> bool:
    return bool(
        re.search(r"\b(?:docs?|documentation)\b", _negated_scopes(query), re.IGNORECASE)
    ) and not question_wants_docs(query)


def docs_dominate_keywords(rows: list[Dict]) -> bool:
    """Whether the keyword evidence is about documentation: its best
    document matches the question DOCS_DOMINANCE times as strongly (BM25) as
    the best code ("the recommended project layout": docs/patterns/
    packages.rst). Tests are not counted either way: they restate the code's
    words, while a document that far ahead is where the answer is written."""
    code = [float(row["score"]) for row in rows if row.get("score") is not None
            and not is_doc_path(str(row.get("file_path") or "")) and not is_test_path(str(row.get("file_path") or ""))]
    docs = [float(row["score"]) for row in rows if row.get("score") is not None
            and is_doc_path(str(row.get("file_path") or ""))]
    # bm25() is negative: lower is a stronger match.
    return bool(code and docs) and min(code) < 0 and min(docs) <= DOCS_DOMINANCE * min(code)


# How many times the best code's BM25 strength the best document must reach
# for the documents to answer the question (``docs_dominate_keywords``).
DOCS_DOMINANCE = 2.0

_MARKDOWN_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_RST_UNDERLINE = re.compile(r"^([=\-~^\"'*+#`:.])\1{2,}\s*$")


def document_headings(chunk: Dict) -> list[str]:
    """Section titles in a documentation chunk: Markdown ``#`` headings and
    reStructuredText titles (a line underlined with ``===``/``---``)."""
    lines = str(chunk.get("content") or "").split("\n")
    headings: list[str] = []
    in_fence = False
    for position, line in enumerate(lines):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        found = _MARKDOWN_HEADING.match(line)
        if found:
            headings.append(found.group(1))
        elif position + 1 < len(lines) and line.strip() and _RST_UNDERLINE.match(lines[position + 1]) \
                and len(lines[position + 1].strip()) >= len(line.strip()) - 1 and not _RST_UNDERLINE.match(line):
            headings.append(line.strip())
    return headings


DOCS_ONLY_TERM_SECTIONS = 2


def docs_only_term_sections(rows: list[Dict], terms: list[str], query: str = "") -> set[str]:
    """Ids of the documentation sections that hold a question word no code
    or test among the keyword candidates uses ("backoff" for "how do I turn
    on retries with backoff?": only docs/user/advanced.rst's Automatic
    Retries section has it), when at most DOCS_ONLY_TERM_SECTIONS do: the
    word is the documentation's, so those sections are where it is answered.

    The word must be part of what is asked, not of a framing clause before
    it ("In practice, how does ...", "Roughly speaking, ..."), and the
    section must also hold another of the question's words: a word that
    occurs once in some prose is not, on its own, the question's topic."""
    framing = set(framing_words(query))
    content = [term for term in terms if len(term) >= 4 and term not in framing]
    found: set[str] = set()
    for term in content:
        pattern = _term_regex(term)
        docs = [row for row in rows if is_doc_path(str(row.get("file_path") or ""))
                and pattern.search(str(row.get("content") or "").lower())]
        if not docs or len(docs) > DOCS_ONLY_TERM_SECTIONS:
            continue
        if any(pattern.search(str(row.get("content") or "").lower()) for row in rows
               if not is_doc_path(str(row.get("file_path") or ""))):
            continue
        others = [_term_regex(other) for other in content if other != term]
        found.update(str(row.get("id")) for row in docs
                     if any(other.search(str(row.get("content") or "").lower()) for other in others))
    return found


# "In practice, how does ...", "Out of curiosity, what ...": a clause before
# the question proper, set off by a comma.
_FRAMING_CLAUSE = re.compile(
    r"^\s*([^,?.;:]{1,40}),\s*(?=(?:how|what|why|where|when|which|who|whose|does|do|did|is|are|was|were|can|could|"
    r"should|would|will|in\s+which)\b)",
    re.IGNORECASE,
)


def framing_words(query: str) -> list[str]:
    """The lowercase words of a framing clause the question opens with."""
    match = _FRAMING_CLAUSE.match(str(query or ""))
    return [word.lower() for word in re.findall(r"[A-Za-z]+", match.group(1))] if match else []


def heading_matches_question(chunk: Dict, terms: list[str]) -> bool:
    """Whether a documentation section is titled with the question's topic:
    one of its headings has two or more content words and every one of them
    is a word of the question ("Custom Type Completion" for "how do I give
    my custom parameter type tab completion?")."""
    if not terms or not is_doc_path(str(chunk.get("file_path") or "")):
        return False
    for heading in document_headings(chunk):
        words = [word for word in _name_words(re.sub(r"[{}`:~<>\[\]()]", " ", heading))
                 if len(word) >= 3 and word not in QUERY_STOPWORDS]
        if len(words) >= 2 and all(any(_word_matches(word, term) for term in terms) for word in words):
            return True
    return False


def _path_noise_penalties(query: str, docs_dominant: bool = False) -> list[tuple[re.Pattern, float]]:
    """Demote evidence that matches many questions but rarely answers them.

    Translation catalogues repeat every product word, historical SQL
    migrations repeat every table name, and tests/docs restate the domain
    vocabulary, so on large repositories they crowd out the implementation.
    They stay eligible (and unpenalised) when the question is about them, or
    for docs, when they dominate the keyword evidence.
    Only the first matching pattern applies to a path.
    """
    penalties: list[tuple[re.Pattern, float]] = []
    if not _I18N_QUESTION.search(query):
        penalties.append((_LOCALE_PATH, 0.03))
    if not _MIGRATION_QUESTION.search(query):
        # The live schema file should win over historical migrations.
        penalties.append((_MIGRATION_PATH, 0.8))
    if not question_wants_tests(query):
        penalties.append((TEST_PATH_PATTERN, _TEST_DOC_PENALTY))
    if not question_wants_docs(query) and not docs_dominant:
        penalties.append((DOC_PATH_PATTERN, _TEST_DOC_PENALTY))
    return penalties


# Identifier-shaped tokens: camelCase, PascalCase with an inner capital,
# snake_case (including private ``_name`` and dunder names), SCREAMING_CASE
# and anything in backticks.
_IDENTIFIER_TOKEN = re.compile(
    r"\b(?:[a-z_$][A-Za-z0-9_$]*[A-Z][A-Za-z0-9_$]*|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9_]*|"
    r"_*[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+|_+[A-Za-z][A-Za-z0-9]{2,})\b"
)
# ``Owner.member`` in prose names a method or attribute: ``Client.get``,
# ``res.redirect``, ``Flask.make_response``. File paths are removed before
# matching; a chain followed by "/" is a URL or path, not code.
_QUALIFIED_NAME = re.compile(r"(?<![\w$./-])([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+)(?![\w$/-])")
# A trailing extension or domain ("Next.js", "example.com") is not a member.
_QUALIFIED_MEMBER_STOPWORDS = {
    "py", "js", "ts", "jsx", "tsx", "mjs", "cjs", "json", "md", "mdx", "yml", "yaml", "toml", "css", "scss",
    "html", "txt", "rs", "go", "rb", "java", "php", "sh", "sql", "lock", "cfg", "ini", "xml", "vue", "svelte",
    "env", "com", "org", "net", "io", "dev", "ai", "co",
}
_BACKTICK_TOKEN = re.compile(r"`([A-Za-z_$][\w$.]{1,80})(?:\(\))?`")
# A single capitalised word is a symbol only when the question calls it one:
# "the Booking model", "the Stripe class", "where is Booking defined".
_TYPED_SYMBOL = re.compile(
    r"\b([A-Z][A-Za-z0-9_]{2,})\s+(?:model|class|interface|type|enum|struct|trait|function|component|service|"
    r"hook|schema|table|module|controller|handler|router|repository|decorator|guard|provider|object|constant)\b|"
    r"\b(?:model|class|interface|type|enum|struct|function|component|service|hook|table|controller)\s+"
    r"([A-Z][A-Za-z0-9_]{2,})\b"
)
DEFINITION_QUESTION_PATTERN = re.compile(
    r"\b(?:defined|define[sd]?|definition|declared|declaration|declares|implemented|implementation|where\s+is|"
    r"which\s+file|show\s+(?:me\s+)?the|find\s+the|what\s+(?:does|is))\b",
    re.IGNORECASE,
)
_SYMBOL_STOPWORDS = {"API", "URL", "HTTP", "JSON", "SQL", "UI", "ID", "OK", "README"}


def _without_file_paths(text: str) -> str:
    """Blank out file paths so ``test_basic.py`` or ``_client.py`` are not names."""
    return FILE_PATH_PATTERN.sub(" ", text)


def extract_qualified_names(query: str) -> list[tuple[str, str]]:
    """``(owner, member)`` pairs for dotted code names in a question, at most four.

    ``httpx.Client.get`` gives ``("Client", "get")``: the last two parts are
    the class or object and its member, and a leading package is dropped.
    """
    pairs: list[tuple[str, str]] = []
    for match in _QUALIFIED_NAME.finditer(_without_file_paths(strip_answer_instructions(query))):
        chain = match.group(1)
        if chain.lower() in DOTTED_TECHNOLOGY_NAMES:
            continue
        owner, member = chain.split(".")[-2:]
        owner, member = owner.strip("$"), member.strip("$")
        if len(owner) < 2 or len(member) < 2 or member.lower() in _QUALIFIED_MEMBER_STOPWORDS:
            continue
        if (owner, member) not in pairs:
            pairs.append((owner, member))
    return pairs[:4]


def extract_question_identifiers(query: str) -> list[str]:
    """Return code identifiers named in a question (exact case), at most six."""
    text = str(query or "")
    prose = _without_file_paths(text)
    found: list[str] = []
    for match in _BACKTICK_TOKEN.finditer(text):
        found.append(match.group(1).split(".")[-1])
    for match in _IDENTIFIER_TOKEN.finditer(prose):
        found.append(match.group(0))
    for match in _TYPED_SYMBOL.finditer(prose):
        found.append(match.group(1) or match.group(2))
    if len(text.split()) == 1 and re.fullmatch(r"[A-Za-z_$][\w$]{2,}", text.strip()):
        found.append(text.strip())
    result: list[str] = []
    for name in found:
        name = name.strip("$")
        if len(name) < 3 or name.upper() in _SYMBOL_STOPWORDS or name in result:
            continue
        # A path or extension fragment (``schema.prisma``) is not an identifier.
        if re.search(r"\.(?:\w{1,6})$", name):
            continue
        result.append(name)
    return result[:6]


# Declaration keywords that satisfy a kind the question names ("the Booking
# model" should find ``model Booking {``, not a local ``type Booking = ...``).
_KIND_DECLARATIONS = {
    "model": r"model|table|class|entity|schema|interface",
    "table": r"model|table",
    "schema": r"model|table|schema|const",
    "class": r"class",
    "interface": r"interface|type",
    "type": r"type|interface|enum|class",
    "enum": r"enum",
    "struct": r"struct",
    "trait": r"trait",
    "function": r"function|def|fn|func|const|let|var",
    "hook": r"function|const|let|var",
    "component": r"function|const|class",
    "service": r"class",
    "controller": r"class",
    "repository": r"class",
    "module": r"module|class",
}


def extract_question_symbol_kinds(query: str) -> dict[str, str]:
    """Map identifiers to the kind the question names ("Booking" -> "model")."""
    kinds: dict[str, str] = {}
    for match in re.finditer(
        r"\b([A-Za-z_][A-Za-z0-9_]{2,})\s+(model|table|schema|class|interface|type|enum|struct|trait|function|hook|"
        r"component|service|controller|repository|module)\b|"
        r"\b(model|table|class|interface|type|enum|struct|function|component|service|controller)\s+([A-Za-z_][A-Za-z0-9_]{2,})\b",
        str(query or ""),
    ):
        name, kind = (match.group(1), match.group(2)) if match.group(1) else (match.group(4), match.group(3))
        kinds.setdefault(name, kind.lower())
    return kinds


def _symbol_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str) and value.strip().startswith("["):
        import json
        try:
            parsed = json.loads(value)
            return [str(item) for item in parsed] if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


def _definition_regex(name: str) -> re.Pattern:
    """Declarations of ``name``: keyword forms, modified methods, one-line
    method signatures, and function-valued assignments/properties."""
    escaped = re.escape(name)
    modifiers = r"(?:public|private|protected|static|async|readonly|override|abstract|get|set|internal|open|suspend)"
    return re.compile(
        rf"\b(?:class|interface|type|enum|struct|trait|function\*?|def|fn|func|const|let|var|model|object|module|"
        rf"namespace|record|table)\s+\"?{escaped}\b"
        rf"|^\s*(?:export\s+)?(?:default\s+)?(?:{modifiers}\s+)+{escaped}\s*[<(]"
        rf"|^\s*{escaped}\s*(?:<[^>\n]*>)?\s*\([^)\n]*\)\s*(?::[^{{=\n]+)?\{{"
        rf"|^\s*(?:export\s+)?{escaped}\s*[:=]\s*(?:async\b|function\b|\([^)\n]*\)\s*(?::[^=\n]+)?=>|[A-Za-z_$][\w$.]*\()",
        re.MULTILINE,
    )


async def symbol_definition_chunks(
    store,
    repo_id: str,
    identifiers: list[str],
    *,
    limit_per_symbol: int = 2,
    staging_prefix: str | None = None,
    kinds: dict[str, str] | None = None,
    owners: dict[str, str] | None = None,
) -> list[Dict]:
    """Chunks that define an identifier named in the question.

    Two bounded lookups: the stored ``chunks.symbols`` list (exact name), and
    an exact (non-prefix) FTS match filtered by a declaration regex, which
    also finds class methods the chunker does not list as symbols.

    ``owners`` maps a member to the class or object the question qualified it
    with (``Client.get`` -> ``{"get": "Client"}``). A generic member such as
    ``get`` is defined in many classes; the owner picks the declaration that
    follows ``class Client`` in its file, or an assignment such as
    ``res.redirect = function``.
    """
    names = [name for name in identifiers if _FTS_TERM_CLEAN.sub("", name)][:4]
    if not names:
        return []
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    fts_staging = staging_filter.replace(" id ", " c.id ")
    columns = "id, file_path, start_line, end_line, language, symbols, content"
    found: dict[str, Dict] = {}
    for name in names:
        owner = (owners or {}).get(name)
        candidates: list[Dict] = []
        owner_rows: list[Dict] = []
        try:
            candidates.extend(await store.fetch_all(
                f"SELECT {columns} FROM chunks WHERE repo_id = ? AND symbols LIKE ? ESCAPE '\\'{staging_filter} LIMIT 60",
                [repo_id, f'%"{escape_like(name)}"%', *staging_args],
            ))
        except Exception as error:
            logger.debug("Symbol lookup unavailable (%s)", type(error).__name__)
        # A plain-word member ("get") matches most of a repository; its owner
        # lookups below are precise, so the broad scan is skipped for it.
        if not owner or _IDENTIFIER_TOKEN.fullmatch(name):
            try:
                candidates.extend(await store.fetch_all(
                    "SELECT c.id, c.file_path, c.start_line, c.end_line, c.language, c.symbols, c.content FROM chunks_fts "
                    f"JOIN chunks c ON c.rowid = chunks_fts.rowid WHERE chunks_fts MATCH ? AND c.repo_id = ?{fts_staging} "
                    "ORDER BY bm25(chunks_fts, 1.0, 4.0) ASC LIMIT 300",
                    [f'"{_FTS_TERM_CLEAN.sub("", name).lower()}"', repo_id, *staging_args],
                ))
            except Exception as error:
                logger.debug("Exact identifier FTS unavailable (%s)", type(error).__name__)
        if owner:
            owner_pattern = f'%"{escape_like(owner)}"%'
            jobs = [
                # The owner's declaration (for its line), members declared in
                # files that declare the owner, and ``owner.member`` literals.
                store.fetch_all(
                    f"SELECT {columns} FROM chunks WHERE repo_id = ? AND symbols LIKE ? ESCAPE '\\'{staging_filter} LIMIT 20",
                    [repo_id, owner_pattern, *staging_args],
                ),
                store.fetch_all(
                    f"SELECT {columns} FROM chunks WHERE repo_id = ? AND symbols LIKE ? ESCAPE '\\'{staging_filter} "
                    "AND file_path IN (SELECT file_path FROM chunks WHERE repo_id = ? AND symbols LIKE ? ESCAPE '\\') LIMIT 40",
                    [repo_id, f'%"{escape_like(name)}"%', *staging_args, repo_id, owner_pattern],
                ),
                store.fetch_all(
                    "SELECT c.id, c.file_path, c.start_line, c.end_line, c.language, c.symbols, c.content FROM chunks_fts "
                    f"JOIN chunks c ON c.rowid = chunks_fts.rowid WHERE chunks_fts MATCH ? AND c.repo_id = ?{fts_staging} "
                    "ORDER BY bm25(chunks_fts, 1.0, 4.0) ASC LIMIT 80",
                    [f'"{_FTS_TERM_CLEAN.sub("", owner).lower()} {_FTS_TERM_CLEAN.sub("", name).lower()}"', repo_id, *staging_args],
                ),
            ]
            owner_results = await asyncio.gather(*jobs, return_exceptions=True)
            for index, result in enumerate(owner_results):
                if isinstance(result, Exception):
                    logger.debug("Qualified symbol lookup unavailable (%s)", type(result).__name__)
                elif index == 0:
                    owner_rows = list(result)
                else:
                    candidates.extend(result)
        owner_lines = _owner_declaration_lines(exclude_staged(owner_rows, staging_prefix), owner) if owner else {}
        qualified_declaration = re.compile(
            rf"(?<![\w$]){re.escape(owner)}\.(?:prototype\.)?{re.escape(name)}\s*=(?!=)"
        ) if owner else None
        declaration = _definition_regex(name)
        kind = (kinds or {}).get(name)
        kind_declaration = re.compile(
            rf"\b(?:{_KIND_DECLARATIONS[kind]})\s+\"?{re.escape(name)}\b", re.IGNORECASE,
        ) if kind in _KIND_DECLARATIONS else None
        matches: list[tuple[tuple, Dict]] = []
        # Members credited to the owner whose ``class Owner`` line is above
        # their section: (index in ``matches``, path, owner line, section start).
        unverified: list[tuple[int, str, int, int]] = []
        seen: set[str] = set()
        for row in exclude_staged(candidates, staging_prefix):
            chunk_id = str(row.get("id") or "")
            path = str(row.get("file_path") or "")
            if not chunk_id or chunk_id in seen or is_overview_file(path):
                continue
            seen.add(chunk_id)
            content = str(row.get("content") or "")
            in_symbols = name in _symbol_list(row.get("symbols"))
            declaration_match = declaration.search(content)
            qualified_match = qualified_declaration.search(content) if qualified_declaration else None
            declares = bool(declaration_match or qualified_match)
            if not (in_symbols or declares):
                continue
            # Prefer, in order: implementation code over tests/docs/migrations,
            # the owner the question names (an ``owner.member =`` assignment,
            # or the nearest declaration after ``class Owner`` in its file),
            # the kind the question names, a declaration the chunker also
            # recorded as a symbol, an exported declaration, and a file
            # named after the symbol.
            stem = path.rsplit("/", 1)[-1].split(".", 1)[0].lower()
            noisy = is_test_path(path) or is_doc_path(path) or bool(_MIGRATION_PATH.search(path.lower()))
            owner_rank, owner_distance, offset = 1, 0, 0
            if declaration_match or qualified_match:
                offset = content[: (qualified_match or declaration_match).start()].count("\n")
            if qualified_match:
                owner_rank = 0
            elif owner and declaration_match and _can_be_member(declaration_match.group(0), content, offset):
                # A member belongs to the nearest ``class Owner`` above it only
                # when no other type is declared in between (``AsyncClient.send``
                # is not ``Client.send``).
                start = int(row.get("start_line") or 0)
                line = start + offset
                preceding = [entry for entry in owner_lines.get(path, []) if entry[0] <= line]
                if preceding:
                    owner_line, owner_indent = max(preceding)
                    shown_between = content.split("\n")[max(0, owner_line - start + 1): offset]
                    if not _other_type_declared(shown_between, owner, owner_indent):
                        owner_rank, owner_distance = 0, line - owner_line
                        if owner_line < start:
                            unverified.append((len(matches), path, owner_line, start))
            quality = (
                1 if noisy else 0,
                owner_rank,
                owner_distance,
                0 if kind_declaration is None or kind_declaration.search(content) else 1,
                0 if declares and in_symbols else 1 if declares else 2,
                0 if re.search(rf"\bexport\b[^\n]*\b{re.escape(name)}\b", content) else 1,
                0 if stem == name.lower() else 1,
                # A section that starts at the declaration holds more of its body.
                offset,
            )
            matches.append((quality, row))
        if unverified:
            interrupted = await _types_declared_between(
                store, repo_id, [(path, after, before) for _, path, after, before in unverified], owner,
                staging_prefix=staging_prefix,
            )
            for index, path, after, before in unverified:
                if (path, after, before) in interrupted:
                    quality, row = matches[index]
                    matches[index] = ((quality[0], 1, 0, *quality[3:]), row)
        # Once the owner's own member is found, a same-named declaration
        # elsewhere (``var redirect = express()`` in an example) is not shown
        # as the definition the question asks for.
        if any(quality[1] == 0 and not quality[0] for quality, _ in matches):
            matches = [(quality, row) for quality, row in matches if quality[1] == 0]
        matches.sort(key=lambda item: (item[0], str(item[1].get("file_path")), int(item[1].get("start_line") or 0)))
        for quality, row in matches[: max(1, limit_per_symbol)]:
            enriched = dict(row)
            enriched["_defined_symbol"] = f"{owner}.{name}" if owner and quality[1] == 0 else name
            found.setdefault(str(row["id"]), enriched)
    return list(found.values())


def _owner_declaration_lines(rows: list[Dict], owner: str) -> dict[str, list[tuple[int, int]]]:
    """``(line, indentation)`` of ``class Owner`` (or ``Owner = ...`` objects) per file."""
    pattern = re.compile(
        rf"^([ \t]*)(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|struct|object|trait)\s+{re.escape(owner)}\b|"
        rf"^([ \t]*)(?:export\s+)?(?:const|let|var)\s+{re.escape(owner)}\s*=",
        re.MULTILINE,
    )
    lines: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for row in rows:
        content = str(row.get("content") or "")
        for match in pattern.finditer(content):
            entry = (
                int(row.get("start_line") or 0) + content[: match.start()].count("\n"),
                len(match.group(1) if match.group(1) is not None else match.group(2) or ""),
            )
            path = str(row.get("file_path") or "")
            if entry not in lines[path]:
                lines[path].append(entry)
    return lines


# A type declaration line: ``class AsyncClient(BaseClient):``,
# ``export default class Router {``, ``pub struct Point``.
_TYPE_DECLARATION_LINE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:default\s+)?"
    r"(?:(?:public|private|internal|abstract|final|sealed|data|open|pub)\s+)*"
    r"(?:class|interface|struct|object|trait|enum)\s+(?P<name>[A-Za-z_$][\w$]*)",
    re.MULTILINE,
)
# Openings of a type declared at column 0, for a cheap SQL pre-filter
# (``instr`` on the content with a newline prepended).
_COLUMN0_TYPE_OPENINGS = (
    "class ", "export class ", "export default class ", "abstract class ", "export abstract class ",
    "interface ", "export interface ", "struct ", "pub struct ", "object ", "trait ", "enum ", "export enum ",
    "public class ", "data class ",
)


def _can_be_member(declaration: str, content: str, offset: int) -> bool:
    """Whether a declaration can be a member of a class or object: it is
    indented, and it is not a local ``const``/``let``/``var`` variable."""
    lines = content.split("\n")
    line = lines[offset] if 0 <= offset < len(lines) else ""
    indented = len(line) - len(line.lstrip(" \t")) > 0
    return indented and not re.match(r"(?:const|let|var)\b", declaration.lstrip())


def _other_type_declared(lines: list[str], owner: str, owner_indent: int) -> bool:
    """Whether ``lines`` declare a type other than ``owner`` at the owner's
    indentation or less, which ends the owner's body."""
    for line in lines:
        match = _TYPE_DECLARATION_LINE.match(line)
        if match and match.group("name") != owner and len(match.group("indent")) <= owner_indent:
            return True
    return False


async def _types_declared_between(
    store,
    repo_id: str,
    spans: list[tuple[str, int, int]],
    owner: str,
    *,
    staging_prefix: str | None = None,
) -> set[tuple[str, int, int]]:
    """The ``(path, after, before)`` spans in which a type other than
    ``owner`` is declared at column 0 strictly between the two lines.

    One bounded query over the sections of those files that open a type at
    column 0 (``class AsyncClient`` between ``class Client`` and a ``send``
    further down the file).
    """
    spans = list(dict.fromkeys(spans))[:8]
    if not spans:
        return set()
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    try:
        rows = await store.fetch_all(
            "SELECT file_path, start_line, content FROM chunks WHERE repo_id = ? AND ("
            + " OR ".join("(file_path = ? AND end_line > ? AND start_line < ?)" for _ in spans)
            + ") AND (" + " OR ".join("instr(char(10) || content, ?) > 0" for _ in _COLUMN0_TYPE_OPENINGS)
            + f"){staging_filter} LIMIT 30",
            [repo_id, *(value for span in spans for value in span), *("\n" + opening for opening in _COLUMN0_TYPE_OPENINGS),
             *staging_args],
        )
    except Exception as error:
        logger.debug("Type declaration lookup unavailable (%s)", type(error).__name__)
        return set()
    declared: dict[str, list[int]] = defaultdict(list)
    for row in exclude_staged(rows, staging_prefix):
        content = str(row.get("content") or "")
        for match in _TYPE_DECLARATION_LINE.finditer(content):
            if not match.group("indent") and match.group("name") != owner:
                declared[str(row.get("file_path") or "")].append(
                    int(row.get("start_line") or 0) + content[: match.start()].count("\n")
                )
    return {
        (path, after, before) for path, after, before in spans
        if any(after < line < before for line in declared.get(path, []))
    }


async def symbol_call_sites(
    store,
    repo_id: str,
    names: list[str],
    *,
    limit: int = 10,
    staging_prefix: str | None = None,
    per_file: int = 1,
) -> list[Dict]:
    """Chunks that call (not declare or import) the named identifiers.

    ``per_file`` chunks per file (one by default): the best-ranked chunks
    whose content contains a call such as ``name(`` or ``obj.name(`` on a
    line that is not the declaration. A further chunk of a file counts only
    for a call line the earlier ones do not already show, so "list every call
    site" can reach a second caller in the same large file.
    """
    clean = [name for name in dict.fromkeys(_FTS_TERM_CLEAN.sub("", str(n)) for n in names) if len(name) >= 3][:3]
    if not clean:
        return []
    expression = " OR ".join(f'"{name.lower()}"' for name in clean)
    rows = await store.fetch_all(
        "SELECT c.id, c.file_path, c.start_line, c.end_line, c.language, c.symbols, c.content FROM chunks_fts "
        "JOIN chunks c ON c.rowid = chunks_fts.rowid WHERE chunks_fts MATCH ? AND c.repo_id = ? "
        "ORDER BY bm25(chunks_fts, 1.0, 4.0) ASC LIMIT 300",
        [expression, repo_id],
    )
    patterns = [
        (re.compile(rf"(?<![\w$]){re.escape(name)}\s*(?:<[^>\n]*>)?\s*\("), _definition_regex(name))
        for name in clean
    ]
    best: dict[str, list[Dict]] = {}
    for row in exclude_staged(rows, staging_prefix):
        path = str(row.get("file_path") or "")
        taken = best.get(path, [])
        if not path or len(taken) >= max(1, per_file) or is_overview_file(path):
            continue
        start = int(row.get("start_line") or 0)
        for offset, line in enumerate(str(row.get("content") or "").split("\n")):
            stripped = line.strip()
            if stripped.startswith(("import ", "export {", "export *", "from ", "//", "*", "#")):
                continue
            if any(int(other.get("start_line") or 0) <= start + offset <= int(other.get("end_line") or 0) for other in taken):
                continue
            if any(call.search(line) and not declaration.search(line) for call, declaration in patterns):
                best.setdefault(path, []).append(row)
                break
        if len(best) >= limit * 2:
            break
    ordered = sorted(
        (row for rows_of_file in best.values() for row in rows_of_file),
        key=lambda row: is_test_path(str(row.get("file_path"))) or is_doc_path(str(row.get("file_path"))),
    )
    return ordered[:limit]


# A bare "formatter" is ordinary code (click's HelpFormatter, a logging
# formatter); only a code formatter, formatting the code, or running a
# formatter or type checker is tooling.
TOOLING_QUESTION_PATTERN = re.compile(
    r"\b(?:run|running|execute)\b[^.?!]{0,40}\b(?:tests?|specs?|suite|lint(?:er)?|linting|build|locally)\b|"
    r"\b(?:run|running|execute)\s+(?:the\s+|a\s+)?(?:code\s+)?(?:formatters?|black|isort|mypy|pyright|tsc)\b|"
    r"\b(?:lint|linter|linters|linting|eslint|prettier|ruff|flake8|pylint)\b|"
    r"\b(?:code|source|auto)[\s-]?formatt(?:er|ers|ing)\b|\bformat(?:ting)?\s+(?:the\s+|my\s+|our\s+)?(?:code|sources?)\b|"
    r"\b(?:npm|yarn|pnpm|poetry|tox|nox)\b|"
    r"\b(?:install|set\s*up|setup)\b[^.?!]{0,30}\b(?:locally|dev(?:elopment)?|dependencies)\b",
    re.IGNORECASE,
)
# Root files that define how a project is run, tested and linted, in the
# order they are preferred as evidence.
TOOLING_MANIFEST_FILES = (
    "package.json", "pyproject.toml", "setup.cfg", "tox.ini", "noxfile.py", "Makefile", "makefile", "pytest.ini",
    "setup.py", ".eslintrc.json", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.yml", ".eslintrc.yaml", "eslint.config.js",
    "eslint.config.mjs", ".prettierrc", "ruff.toml", ".flake8", ".mocharc.yml", ".mocharc.json", "Cargo.toml", "go.mod",
)


async def tooling_manifest_chunks(store, repo_id: str, *, limit: int = 4, staging_prefix: str | None = None) -> list[Dict]:
    """The first sections of the repository's root manifests and tool configs."""
    placeholders = ",".join("?" for _ in TOOLING_MANIFEST_FILES)
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    rows = await store.fetch_all(
        "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks "
        f"WHERE repo_id = ? AND file_path IN ({placeholders}){staging_filter} ORDER BY file_path, start_line LIMIT 24",
        [repo_id, *TOOLING_MANIFEST_FILES, *staging_args],
    )
    priority = {name: index for index, name in enumerate(TOOLING_MANIFEST_FILES)}
    per_file: dict[str, int] = defaultdict(int)
    chosen: list[Dict] = []
    for row in sorted(
        exclude_staged(rows, staging_prefix),
        key=lambda item: (priority.get(str(item.get("file_path")), len(priority)), int(item.get("start_line") or 0)),
    ):
        path = str(row.get("file_path") or "")
        if path not in priority or per_file[path] >= 2:
            continue
        per_file[path] += 1
        chosen.append(row)
    return chosen[: max(1, limit)]


_CALLED_NAME = re.compile(r"(?<![\w$])(_*[A-Za-z][\w$]*)\s*\(")
# Language keywords and ubiquitous builtins look like calls but have no
# repository definition worth following.
_NOT_FOLLOWED_CALLS = {
    "while", "return", "print", "isinstance", "issubclass", "super", "dict", "list", "tuple", "type", "range",
    "function", "require", "catch", "switch", "typeof", "assert", "getattr", "setattr", "hasattr", "sorted", "filter",
    "enumerate", "bool", "float", "repr", "iter", "next", "open", "format", "join", "split", "strip", "append",
    "extend", "items", "keys", "values", "update", "elif", "with", "lambda", "raise", "except", "async", "await",
    "yield", "self", "this", "console", "Error", "TypeError", "ValueError", "Promise", "Object", "Array", "String",
}


def _identifier_words(text: str) -> set[str]:
    """Lowercase words of identifiers in ``text`` (camelCase and snake_case
    split), with a plural ``s`` removed: ``_encode_files`` -> {encode, file}."""
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", str(text))
    return {word[:-1] if word.endswith("s") and len(word) > 3 else word for word in (w.lower() for w in words)}


def called_names_for_question(chunks: list[Dict], terms: list[str], known_symbols: set[str], limit: int = 2) -> list[tuple[str, str, int]]:
    """Names called in ``chunks`` that share a word with the question.

    Returns ``(name, call-site chunk id, call line)``, best first: more shared
    words in the name, then on the calling line (a name must share one word
    and its call line at least one more). Names already defined in the
    evidence (``known_symbols``) are skipped.
    """
    wanted = _identifier_words(" ".join(terms))
    best: dict[str, tuple[float, str, int]] = {}
    for chunk in chunks:
        start = int(chunk.get("start_line") or 0)
        lines = str(chunk.get("content") or "").split("\n")
        for offset, (line, is_code) in enumerate(zip(lines, _code_line_mask(lines))):
            if not is_code:
                continue
            for match in _CALLED_NAME.finditer(line):
                name = match.group(1)
                if len(name.strip("_")) < 4 or name in _NOT_FOLLOWED_CALLS or name in known_symbols:
                    continue
                # A one-word name ("request", "get") is called everywhere;
                # only compound names are specific enough to follow.
                if len(_identifier_words(name)) < 2 or _definition_regex(name).search(line):
                    continue
                shared = len(_identifier_words(name) & wanted)
                if not shared:
                    continue
                around = len(_identifier_words(line.replace(name, " ")) & wanted)
                score = shared + 0.5 * min(2, around)
                if score >= 1.5 and (name not in best or score > best[name][0]):
                    best[name] = (score, str(chunk.get("id")), start + offset)
    ordered = sorted(best.items(), key=lambda item: (-item[1][0], item[0]))
    return [(name, chunk_id, line) for name, (_, chunk_id, line) in ordered[: max(1, limit)]]


async def called_definition_chunks(
    store,
    repo_id: str,
    call_site_chunks: list[Dict],
    terms: list[str],
    *,
    known_symbols: set[str] | None = None,
    staging_prefix: str | None = None,
) -> list[tuple[Dict, str, str, str]]:
    """Definitions of question-related functions that the evidence calls.

    Returns ``(definition chunk, call-site chunk id, name, "path:line")``.
    One bounded symbol lookup covers every followed name; a definition in
    the calling file, closest to the call, is preferred.
    """
    calls = called_names_for_question(call_site_chunks, terms, known_symbols or set())
    if not calls:
        return []
    staging_filter, staging_args = ("", []) if not staging_prefix else (" AND id NOT LIKE ?", [f"{staging_prefix}%"])
    rows = await store.fetch_all(
        "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks WHERE repo_id = ? AND ("
        + " OR ".join("symbols LIKE ? ESCAPE '\\'" for _ in calls) + f"){staging_filter} LIMIT 60",
        [repo_id, *(f'%"{escape_like(name)}"%' for name, _, _ in calls), *staging_args],
    )
    rows = exclude_staged(rows, staging_prefix)
    by_id = {str(chunk.get("id")): chunk for chunk in call_site_chunks}
    found: list[tuple[Dict, str, str, str]] = []
    for name, call_site_id, call_line in calls:
        call_path = str(by_id.get(call_site_id, {}).get("file_path") or "")
        declaration = _definition_regex(name)
        candidates = []
        for row in rows:
            content = str(row.get("content") or "")
            match = declaration.search(content)
            if not match or str(row.get("id")) == call_site_id or name not in _symbol_list(row.get("symbols")):
                continue
            path = str(row.get("file_path") or "")
            line = int(row.get("start_line") or 0) + content[: match.start()].count("\n")
            noisy = is_test_path(path) or is_doc_path(path)
            candidates.append(((noisy, path != call_path, abs(line - call_line), line - int(row.get("start_line") or 0)), row))
        if candidates:
            candidates.sort(key=lambda item: item[0])
            found.append((candidates[0][1], call_site_id, name, f"{call_path}:{call_line}"))
    return found


def term_names_something(term: str, question: str) -> bool:
    """Whether a question word could name a technology, product, file or code.

    Only those are worth reporting as absent from the index. Ordinary words
    ("tour", "summary", "blast radius") were reported too, and answers
    then said "the term tour does not appear in the indexed code" (round 2).
    A name is written capitalised (RabbitMQ, Kafka), code-shaped
    (snake_case, digits, dots, dashes) or quoted.
    """
    term = str(term or "").strip()
    if not term:
        return False
    if re.search(r"[_\d.\-]", term):
        return True
    text = str(question or "")
    escaped = re.escape(term)
    if re.search(rf"[`'\"]{escaped}[`'\"]", text, re.IGNORECASE):
        return True
    for match in re.finditer(rf"(?<![\w$]){escaped}(?![\w$])", text, re.IGNORECASE):
        written = match.group(0)
        sentence_start = not text[:match.start()].strip() or text[:match.start()].rstrip()[-1:] in ".?!:"
        if any(character.isupper() for character in written[1:]) or (written[0].isupper() and not sentence_start):
            return True
    return False


async def absent_question_terms(store, repo_id: str, terms: list[str]) -> list[str]:
    """Question terms with no match anywhere in this repository's index.

    One bounded statement: each term is an ``EXISTS`` probe on the FTS index.
    Telling the model which named things are absent prevents false-premise
    answers ("publishes to RabbitMQ") built from loosely related evidence.
    """
    probes = [term for term in dict.fromkeys(_FTS_TERM_CLEAN.sub("", str(t)).lower() for t in terms) if len(term) >= 4][:8]
    if not probes:
        return []
    parts, args = [], []
    for term in probes:
        parts.append(
            "SELECT ? AS term WHERE NOT EXISTS (SELECT 1 FROM chunks_fts JOIN chunks c ON c.rowid = chunks_fts.rowid "
            "WHERE chunks_fts MATCH ? AND c.repo_id = ? LIMIT 1)"
        )
        args.extend([term, f'"{term}"*', repo_id])
    try:
        rows = await store.fetch_all(" UNION ALL ".join(parts), args)
    except Exception as error:
        logger.debug("Absent-term probe unavailable (%s)", type(error).__name__)
        return []
    absent = {str(row.get("term") or "") for row in rows or [] if isinstance(row, dict)}
    return [term for term in probes if term in absent]


async def retrieve_context(
    store,
    repo_id: str,
    query: str,
    top_k: int = 8,
    workflow: str = "general",
    *,
    staging_prefix: str | None = None,
    retrieval_query: str | None = None,
    boost_paths: list[str] | None = None,
) -> List[Dict]:
    """Plan, retrieve, fuse, and bound the evidence for one question.

    ``query`` is the user's question and drives classification (explicit file,
    component, overview, impact). ``retrieval_query`` may add technical terms
    from the previous turn so short follow-ups ("where is it called?") still
    find the right code. ``boost_paths`` are files cited in the previous answer.
    ``staging_prefix`` hides the rows of an in-progress refresh.
    """
    chunks = await _retrieve_context(
        store, repo_id, query, top_k, workflow,
        staging_prefix=staging_prefix, retrieval_query=retrieval_query, boost_paths=boost_paths,
    )
    chunks = exclude_staged(chunks, staging_prefix)
    if workflow != "editing" and (chunks or not extract_requested_file_paths(query)):
        # Exhaustive, subclass and change-risk questions also get the exact
        # search's matching lines as compact windows, ahead of the ranked
        # sections so the context budget cannot cut them.
        evidence_plan = next(
            (chunk["_evidence_plan"] for chunk in chunks if isinstance(chunk.get("_evidence_plan"), dict)), None,
        ) or build_evidence_plan(query, workflow)
        lead, docs = await exact_question_evidence(store, repo_id, query, evidence_plan, staging_prefix=staging_prefix)
        if lead or docs:
            chunks = [*lead, *chunks[:DOC_MENTION_AFTER], *docs, *chunks[DOC_MENTION_AFTER:]]
    return chunks


# Fusion constants. Reciprocal-rank fusion votes are 1/(RRF_K + rank), about
# 0.016 for a first place; every boost below is expressed on that scale.
RRF_K = 60
PATH_HINT_BOOST = 1.0 / (RRF_K + 1)
PATH_SAMPLE_WEIGHT = 0.25
# File-level semantic rank and keyword/cosine agreement count as half votes.
FILE_SEMANTIC_WEIGHT = 0.5
SEMANTIC_AGREEMENT_WEIGHT = 0.5
PREVIOUS_CITATION_BOOST = 0.008
# An exact definition of an identifier the question names outranks any
# combination of fuzzy votes for a definition/location question.
SYMBOL_DEFINITION_BONUS = 0.08
SYMBOL_MENTION_BONUS = 0.035
# A candidate that declares a function or method named by a question word.
DECLARED_TERM_WEIGHT = 2.0
# Strict (path-targeted) questions still keep the best semantic chunks of the
# few files that file-level semantic search ranks highest.
STRICT_KEEP_SEMANTIC_FILES = 3
USAGE_WEIGHT = 1.5
# A manifest answering "how do I run the tests?" counts as two votes.
TOOLING_WEIGHT = 2.0
# A definition reached from a call site scores just below the call site, and
# at least a little more than one first-place keyword vote.
CALLED_DEFINITION_SHARE = 0.99
CALLED_DEFINITION_FLOOR = 0.5 * SYMBOL_MENTION_BONUS
USAGE_QUESTION_PATTERN = re.compile(
    r"\b(?:called|calls?|callers?|used|uses|usages?|invoked|invokes|referenced|references|imported|imports|consumed|consumers?)\b",
    re.IGNORECASE,
)
# Deadline for the interactive query embedding before keyword-only retrieval.
QUERY_EMBEDDING_TIMEOUT_SECONDS = 4.0


DIRECTORY_TOKEN_PATTERN = re.compile(r"(?<![\w./*?@-])((?:[\w@.-]+/)+[\w@.-]+/?|[\w@.-]+/)(?=$|[\s,;:!?)`'\"]|\.(?:\s|$))")
MAX_DIRECTORY_LISTING_FILES = 6000


def extract_directory_candidates(query: str) -> list[str]:
    """Folder-like tokens ("packages/app-store", "src/") in a question."""
    found: list[str] = []
    for match in DIRECTORY_TOKEN_PATTERN.finditer(str(query or "")):
        token = match.group(1).strip("/").removeprefix("./")
        if not token or "//" in token or token.startswith("http") or FILE_PATH_PATTERN.fullmatch(token):
            continue
        last = token.rsplit("/", 1)[-1]
        if "." in last and re.search(r"\.[A-Za-z0-9]{1,8}$", last):
            continue  # a file, not a folder
        if token not in found:
            found.append(token)
    return found[:3]


async def directory_listing_chunk(store, repo_id: str, directory: str) -> Dict | None:
    """A generated evidence block describing an indexed folder.

    Lists child folders with file counts and the files directly inside, from
    the repository's file index, so "what lives in X/" is answered from the
    folder's real contents rather than from whichever chunks matched.
    """
    prefix = directory.strip("/")
    try:
        rows = await store.fetch_all(
            "SELECT file_path FROM repo_files WHERE repo_id = ? AND file_path LIKE ? ESCAPE '\\' ORDER BY file_path LIMIT ?",
            [repo_id, f"{escape_like(prefix)}/%", MAX_DIRECTORY_LISTING_FILES],
        )
        if not rows:
            rows = await store.fetch_all(
                "SELECT DISTINCT file_path FROM chunks WHERE repo_id = ? AND file_path LIKE ? ESCAPE '\\' ORDER BY file_path LIMIT ?",
                [repo_id, f"{escape_like(prefix)}/%", MAX_DIRECTORY_LISTING_FILES],
            )
    except Exception as error:
        logger.debug("Directory listing unavailable (%s)", type(error).__name__)
        return None
    paths = [str(row.get("file_path") or "") for row in rows or [] if isinstance(row, dict) and row.get("file_path")]
    paths = [path for path in paths if path.startswith(prefix + "/")]
    if not paths:
        return None
    children: dict[str, int] = defaultdict(int)
    direct_files: list[str] = []
    for path in paths:
        rest = path[len(prefix) + 1:]
        if "/" in rest:
            children[rest.split("/", 1)[0]] += 1
        else:
            direct_files.append(rest)
    truncated = len(paths) >= MAX_DIRECTORY_LISTING_FILES
    lines = [
        f"Directory listing for {prefix}/ from the repository file index: "
        f"{len(paths):,}{'+' if truncated else ''} indexed files, {len(children)} subfolders, {len(direct_files)} files directly inside.",
    ]
    if children:
        ordered = sorted(children.items(), key=lambda item: (-item[1], item[0]))
        lines.append("Subfolders (file count): " + ", ".join(f"{name}/ ({count})" for name, count in ordered[:200]))
        if len(ordered) > 200:
            lines.append(f"... and {len(ordered) - 200} more subfolders.")
    if direct_files:
        lines.append("Files directly in this folder: " + ", ".join(f"{prefix}/{name}" for name in direct_files[:60]))
    content = "\n".join(lines)
    return {
        "id": f"directory-listing:{prefix}",
        "file_path": prefix + "/",
        "start_line": 1,
        "end_line": len(lines),
        "language": "text",
        "symbols": [],
        "content": content,
        "_synthetic": "directory_listing",
        "_retrieval_methods": ["directory_listing"],
        "_retrieval_reasons": ["Generated listing of a folder named in the question"],
    }


async def missing_path_listings(store, repo_id: str, missing: list[str], evidence_plan: dict) -> list[Dict]:
    """Listings of the nearest indexed folder of each missing path (at most
    two folders), marked as such; [] when no folder of the path is indexed."""
    listings: list[Dict] = []
    seen: set[str] = set()
    for path in missing:
        parts = path.strip("/").split("/")[:-1]
        while parts:
            folder = "/".join(parts)
            if folder in seen:
                break
            listing = await directory_listing_chunk(store, repo_id, folder)
            if listing:
                seen.add(folder)
                listing["_retrieval_reasons"] = [f"Generated listing of {folder}/, the nearest indexed folder of "
                                                 f"{path}, which is not in the index"]
                listing["_evidence_plan"] = evidence_plan
                listings.append(listing)
                break
            parts.pop()
        if len(listings) >= 2:
            break
    if listings:
        evidence_plan["directory_listing"] = listings[0]["file_path"]
        evidence_plan["missing_file_listing"] = True
    return listings


# A bare file name that this many indexed files share (``__init__.py``,
# ``index.ts``) is ambiguous: one of them is read, and the rest are named.
AMBIGUOUS_NAME_FILES = 3
# Up to this many namesakes are read to let the question's words choose.
BARE_NAME_CONTENT_FILES = 40
_AUXILIARY_SEGMENTS = frozenset({"example", "examples", "sample", "samples", "demo", "demos", "benchmark", "benchmarks",
                                  "script", "scripts", "template", "templates"})
_GENERIC_SEGMENTS = frozenset({"src", "lib", "source", "sources", "app", "pkg", "packages", "internal"})


def _segment_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _content_words(text: str) -> set[str]:
    """Words of a file's text, identifiers split (``register_blueprint``: register, blueprint)."""
    return {word for token in set(re.findall(r"[A-Za-z_$][\w$]*", text or ""))
            for word in _name_words(token) if len(word) >= 3}


def _content_choice(query: str, name: str, pool: list[str], contents: dict[str, str]) -> list[str]:
    """The candidates whose text holds the most of the question's other words
    ("the blog blueprint in ``__init__.py``": the file that imports ``blog``
    and calls ``register_blueprint``), or every candidate when no file holds
    any of them. Accessor verbs (get, set, handle) do not choose."""
    named = set(_name_words(name))
    terms = [term for term in search_terms(_without_file_paths(query))
             if term not in NAMING_CONVENTION_VERBS
             and not any(_word_matches(word, term) for word in [*named, *NAMING_CONVENTION_VERBS])]
    if not terms:
        return pool

    def score(path: str) -> int:
        words = _content_words(contents.get(path) or "")
        return sum(1 for term in terms if term in words or any(_word_matches(word, term) for word in words))

    scores = {path: score(path) for path in pool}
    best = max(scores.values(), default=0)
    if best == 0:
        return pool
    return [path for path in pool if scores[path] == best]


def _code_name_choice(query: str, candidates: list[str], contents: dict[str, str]) -> str | None:
    """The one candidate holding the most of the question's code-written
    names, a declaration counting twice an import binding (a file that
    re-exports a name ranks below the file that defines it); None on a tie
    or when no candidate holds any."""
    from retrieval import provenance
    from retrieval.code_search import file_outline

    names = set(_code_written_names(query))
    if not names:
        return None
    scores: dict[str, int] = {}
    for path in candidates:
        text = contents.get(path) or ""
        if not text:
            continue
        lines = {number: line for number, line in enumerate(text.lstrip("\n").split("\n"), 1)}
        declared = {entry["name"] for entry in file_outline(text.lstrip("\n"), path)} | {
            name for name in names if _declaration_line(lines, name, path)}
        bound = {local for statement in provenance.import_statements(path, _numbered(lines))
                 for local, _ in statement["bindings"]}
        score = sum(2 if name in declared else 1 if name in bound else 0 for name in names)
        if score:
            scores[path] = score
    if not scores:
        return None
    ranked = sorted(scores.values(), reverse=True)
    if len(ranked) > 1 and ranked[0] == ranked[1]:
        return None
    return max(scores, key=scores.get)


def choose_bare_name_file(query: str, name: str, candidates: list[str], project_names: set[str],
                          contents: dict[str, str] | None = None) -> str | None:
    """The one file a bare name in the question means, from code evidence.

    First a folder of a candidate that the question names ("flask's
    ``__init__.py``": ``src/flask/__init__.py``; "the json
    ``__init__.py``": ``src/flask/json/__init__.py``), nearest folder first.
    Then, with the candidates' ``contents``, the file whose text holds the
    most of the question's other words ("the blog blueprint in
    ``__init__.py``": the tutorial app that registers ``blog.bp``); when
    several hold them and others do not, nothing is chosen. Only when the
    text cannot tell them apart at all, for a name many files share, the
    package's main source: not a test, example or doc path, in the folder
    named like the repository or its package, the shallowest. ``None`` when
    no single file stands out.
    """
    if len(candidates) < 2:
        return None
    if contents is not None:
        # Code names the question writes as code (`dumps`, `jsonify`) that
        # one candidate declares (or, counting less, imports) decide before
        # any folder word: "the ``__init__.py`` that defines `dumps`" is the
        # json package's, though the question also says "flask's".
        by_code = _code_name_choice(query, candidates, contents)
        if by_code:
            return by_code
    words = {_segment_key(word) for word in re.findall(r"[A-Za-z_][\w-]*", _without_file_paths(query))}
    words.discard("")
    pool = list(candidates)
    best_distance = None
    named: list[str] = []
    for path in pool:
        folders = path.split("/")[:-1]
        distance = next((position for position, folder in enumerate(reversed(folders), 1)
                         if len(_segment_key(folder)) >= 3 and folder.lower() not in _GENERIC_SEGMENTS
                         and _segment_key(folder) in words), None)
        if distance is None:
            continue
        if best_distance is None or distance < best_distance:
            best_distance, named = distance, [path]
        elif distance == best_distance:
            named.append(path)
    if len(named) == 1:
        return named[0]
    if named:
        pool = named
    if contents is not None:
        best = _content_choice(query, name, pool, contents)
        if len(best) == 1:
            return best[0]
        if len(best) < len(pool):
            # Several hold the question's words equally and others do not:
            # unclear, so all stay (the main source is no better a guess).
            return None
    if not named and len(candidates) < AMBIGUOUS_NAME_FILES:
        return None
    keys = {_segment_key(name) for name in project_names if _segment_key(name)}
    # A folder named like the project (a package called ``demo``) is its
    # source, whatever the folder name usually means.
    main = [path for path in pool if not is_test_path(path) and not is_doc_path(path) and not any(
        folder.lower() in _AUXILIARY_SEGMENTS and _segment_key(folder) not in keys for folder in path.split("/")[:-1])]
    if not main:
        return None
    packaged = [path for path in main if len(path.split("/")) >= 2 and _segment_key(path.split("/")[-2]) in keys]
    pool = packaged or main
    depth = min(path.count("/") for path in pool)
    shallowest = [path for path in pool if path.count("/") == depth]
    return shallowest[0] if len(shallowest) == 1 else None


async def resolve_bare_file_names(store, repo_id: str, query: str, requested_paths: list[str],
                                  evidence_plan: dict, staging_prefix: str | None = None) -> list[str]:
    """Replace a bare file name that several indexed files share by the one
    the question means (see ``choose_bare_name_file``) and record the others
    in ``evidence_plan["ambiguous_files"]``. A name that exists at the root
    keeps its exact-path rule; anything unclear is left as it was."""
    bare = [path for path in requested_paths if "/" not in path]
    if not bare:
        return requested_paths
    staging_filter, staging_args = ("", [])
    if staging_prefix:
        staging_filter, staging_args = " AND id NOT LIKE ?", [f"{staging_prefix}%"]
    conditions = " OR ".join("(lower(file_path) = ? OR lower(file_path) LIKE ? ESCAPE '\\')" for _ in bare)
    args: list[object] = [repo_id]
    for name in bare:
        args.extend([name.lower(), f"%/{escape_like(name.lower())}"])
    rows = await store.fetch_all(
        f"SELECT DISTINCT file_path FROM chunks WHERE repo_id = ? AND ({conditions}){staging_filter} LIMIT 400",
        [*args, *staging_args],
    )
    paths = [str(row.get("file_path") or "") for row in rows if isinstance(row, dict) and row.get("file_path")]
    if len(paths) < 2:
        return requested_paths
    repo_rows = await store.fetch_all("SELECT repo_name, github_url FROM repos WHERE id = ?", [repo_id])
    project_names: set[str] = set()
    for row in repo_rows[:1]:
        project_names.add(str(row.get("repo_name") or ""))
        project_names.add(re.sub(r"\.git$", "", str(row.get("github_url") or "").rstrip("/").rsplit("/", 1)[-1]))
    resolved = list(requested_paths)
    for name in bare:
        candidates = sorted(path for path in paths if _path_matches_request(path, name))
        if len(candidates) < 2 or any(path.lower() == name.lower() for path in candidates):
            continue
        # The candidates' text, so the question's other words can choose.
        contents: dict[str, str] = {}
        if len(candidates) <= BARE_NAME_CONTENT_FILES:
            marks = ",".join("?" for _ in candidates)
            content_rows = await store.fetch_all(
                f"SELECT file_path, content FROM chunks WHERE repo_id = ? AND file_path IN ({marks}){staging_filter} "
                "ORDER BY file_path, start_line LIMIT 400",
                [repo_id, *candidates, *staging_args],
            )
            for row in content_rows or []:
                if isinstance(row, dict) and row.get("file_path"):
                    path = str(row["file_path"])
                    contents[path] = contents.get(path, "") + "\n" + str(row.get("content") or "")
        chosen = choose_bare_name_file(query, name, candidates, project_names,
                                       contents if len(candidates) <= BARE_NAME_CONTENT_FILES else None)
        if not chosen:
            continue
        resolved[resolved.index(name)] = chosen
        others = [path for path in candidates if path != chosen]
        evidence_plan.setdefault("ambiguous_files", []).append({
            "name": name, "chosen": chosen, "count": len(candidates), "others": others[:8],
            "omitted": max(0, len(others) - 8),
        })
    return resolved


def _support_path(chunk: Dict) -> bool:
    """Tests, examples, docs, vendored and generated files (code_search's rule)."""
    from retrieval.code_search import is_support_path

    return is_support_path(str(chunk.get("file_path") or ""))


def _path_matches_request(file_path: str, requested: str) -> bool:
    path, wanted = file_path.lower(), requested.lower()
    return path == wanted or path.endswith("/" + wanted)


def _plan_scope_without_paths(query: str) -> str:
    return _query_scope(query, [], extract_issue_reference(query))


# A named file is ranked from this many candidate sections (more for files
# longer than that); related evidence from other files is capped.
NAMED_FILE_CANDIDATE_SECTIONS = 24
NAMED_FILE_COMPANIONS = 5


def _companion(chunk: Dict, method: str, reason: str, evidence_plan: dict) -> Dict:
    enriched = {key: value for key, value in chunk.items() if not key.startswith("_")}
    enriched["_retrieval_methods"] = [method]
    enriched["_retrieval_reasons"] = [reason]
    enriched["_evidence_plan"] = evidence_plan
    enriched["_relevance_score"] = 1.0
    return enriched


async def _named_file_evidence(
    store,
    repo_id: str,
    query: str,
    rows: list[Dict],
    actual_paths: list[str],
    evidence_plan: dict,
    focus: dict,
    *,
    section_limit: int,
    staging_prefix: str | None,
) -> list[Dict]:
    """Evidence for a question that names files.

    The named files' sections are ranked by the question (declarations of the
    names it uses first). When the question asks for tests, callers or
    importers, those come from the other files that hold them: paired test
    files, call sites, and import statements from the resolved graph. They
    follow the few best sections so the context budget cannot cut them, and
    they never displace the named file's best evidence.
    """
    ranked = rank_file_sections(rows, focus)
    names = list(focus.get("names") or [])
    wants_tests = bool(evidence_plan.get("tests_requested")) and not evidence_plan.get("tests_excluded")
    jobs: dict[str, object] = {}
    if wants_tests:
        jobs["tests"] = paired_test_chunks(
            store, repo_id, actual_paths, names, focus.get("qualified") or [], limit=3, staging_prefix=staging_prefix,
            terms=focus.get("terms") or [],
        )
    if names and USAGE_QUESTION_PATTERN.search(query):
        jobs["callers"] = symbol_call_sites(store, repo_id, names[:2], limit=6, staging_prefix=staging_prefix)
    importer_question = bool(IMPORTER_QUESTION_PATTERN.search(query)) and bool(LITERAL_IMPORTER_PATTERN.search(query))
    if is_impact_question(query) or IMPORTER_QUESTION_PATTERN.search(query):
        jobs["importers"] = importer_windows(
            store, repo_id, actual_paths, limit=IMPORTER_LIST_LIMIT if importer_question else 4,
            include_tests=wants_tests, staging_prefix=staging_prefix,
        )
    if importer_question:
        jobs["importer_files"] = importer_files(store, repo_id, actual_paths)
    unresolved = list(evidence_plan.get("missing_files") or [])
    import_rows = rows
    if _code_written_names(query) and any(
            not any(row.get("file_path") == path and int(row.get("start_line") or 0) <= 1 for row in rows)
            for path in actual_paths):
        # A name written as code (`timeout`, ``normalizeRetryOptions``) may
        # be a binding of an import the fetched sections do not include: the
        # files' first sections hold their imports, whatever the wording.
        import_rows = [*rows, *await _file_heads(store, repo_id, actual_paths, staging_prefix)]
    if follows_imports(query, import_rows, actual_paths, unresolved):
        # The sections of the named files that will be shown. Below, related
        # evidence takes its share of the budget first and each file keeps
        # at least two sections, so only what two sections per file show is
        # certain (with more, overlapping sections merge into longer spans
        # than the final choice may have).
        shown_leading, _ = select_named_sections(ranked, 2, NAMED_FILE_LEADING_SECTIONS)
        # Only the leading sections are certain to be shown (the related
        # evidence below shrinks the rest, and the context budget cuts it
        # first), so an import line outside them gets its own small window.
        jobs["imports"] = import_following_evidence(
            store, repo_id, query, actual_paths, evidence_plan, covered=list(shown_leading),
            unresolved_paths=unresolved, staging_prefix=staging_prefix,
        )
    missing_folders = [path for path in unresolved if "/" in path]
    if concept_words(query) or missing_folders:
        jobs["packages"] = package_provenance_evidence(
            store, repo_id, query, evidence_plan, missing_paths=missing_folders, staging_prefix=staging_prefix,
        )
    results: dict[str, list[Dict]] = {}
    if jobs:
        for key, result in zip(jobs, await asyncio.gather(*jobs.values(), return_exceptions=True)):
            if isinstance(result, Exception):
                logger.warning("Related evidence for a named file failed for %s (%s)", repo_id, type(result).__name__)
                result = []
            results[key] = exclude_staged(list(result), staging_prefix)
    companions: list[Dict] = []
    named = ", ".join(actual_paths[:2])
    for row in results.get("tests", []):
        if row.get("_synthetic"):
            listing = _companion(row, "paired_test", f"Generated list of the test files named like {named}", evidence_plan)
            listing["_synthetic"] = row["_synthetic"]
            companions.append(listing)
            continue
        subject = ", ".join(f"`{owner}.{member}`" for owner, member in focus.get("qualified") or []) or named
        reason = (
            f"One of the test files named like {named} (see the list), chosen because its name matches the question"
            if row.get("_pairing_tier") == 1 else f"Test file paired by name with {subject}"
        )
        companions.append(_companion(row, "paired_test", reason, evidence_plan))
    wants_docs = bool(evidence_plan.get("docs_requested")) and not evidence_plan.get("docs_excluded")
    for row in results.get("callers", []):
        path = str(row.get("file_path") or "")
        if path in actual_paths or (is_test_path(path) and not wants_tests) or (is_doc_path(path) and not wants_docs):
            continue
        window = call_site_window(row, names[:2])
        if window:
            called = next((name for name in names[:2] if re.search(rf"(?<![\w$]){re.escape(name)}\s*\(", window["content"])), names[0])
            companions.append(_companion(window, "symbol_usage", f"Calls `{called}` outside the named file", evidence_plan))
    importers = [
        _companion(row, "dependency", f"Imports {row.get('_imports') or named} (resolved import graph)", evidence_plan)
        for row in results.get("importers", [])
    ]
    if importer_question:
        # "Which modules import X?" is answered by the importers: all of them
        # (up to a bound), never a sample presented as the list, plus the
        # declarations of the names they import from X.
        companions = [*companions[:NAMED_FILE_COMPANIONS], *importers]
        note_importers(evidence_plan, actual_paths, results.get("importer_files", []), importers, wants_tests)
        companions.extend(await imported_name_declarations(
            store, repo_id, actual_paths, importers, evidence_plan, staging_prefix=staging_prefix,
        ))
    else:
        companions = [*companions, *importers][:NAMED_FILE_COMPANIONS]
    # What the named file imports (and where its packages come from) comes
    # right after its best sections: it is what the question asked for.
    imported = list(results.get("imports", []))
    packages = results.get("packages", [])
    for row in packages:
        # A manifest line or import line the import evidence already shows is not repeated.
        if row.get("_synthetic") or not any(
            _covers_line(other, str(row.get("file_path")), int(row.get("start_line") or 0))
            and int(row.get("end_line") or 0) <= int(other.get("end_line") or 0) for other in imported
        ):
            imported.append(row)
    for row in imported:
        # Small and asked for: the named file's long sections must not
        # crowd it out of the context budget (they are cut first).
        row["_reserve_budget"] = True
    file_count = max(1, len(actual_paths))
    per_file_limit = max(2, (section_limit - len(companions) - sum(1 for row in imported if not row.get("_synthetic"))) // file_count)
    leading, rest = select_named_sections(ranked, per_file_limit, NAMED_FILE_LEADING_SECTIONS)
    # A section that ends inside a declaration the question is about
    # (``#calculateRetryDelay`` for "the retry decision logic") runs to the
    # declaration's end when the whole declaration is not long.
    extended = await extend_cut_declarations(store, repo_id, leading, [*names, *(focus.get("terms") or [])],
                                             staging_prefix=staging_prefix)
    if extended:
        # The lines an extension took are not shown twice: a later section
        # of the same file starts after them (or goes, when they hold it all).
        rest = _trim_overlaps(extended, rest)
        leading = [kept for section in leading for kept in (
            [section] if any(section is item for item in extended) else _trim_overlaps(extended, [section]))]
    for section in [*leading, *rest]:
        section.pop("_section_score", None)
        section.pop("_section_named", None)
        section["_evidence_plan"] = evidence_plan
        section["_relevance_score"] = 2.0
    evidence = [*leading, *imported, *companions, *rest]
    _note_unretrieved_names(evidence_plan, focus, evidence)
    unretrieved = [str(name).rsplit(".", 1)[-1] for name in evidence_plan.get("unretrieved_identifiers") or []]
    if unretrieved:
        # A name in no evidence may be in no file at all ("the
        # JsonSessionManager it imports"): say so, so the answer does not
        # guess a module that might define it.
        absent = await absent_question_terms(store, repo_id, unretrieved)
        if absent:
            evidence_plan["absent_terms"] = list(dict.fromkeys([*(evidence_plan.get("absent_terms") or []), *(
                name for name in unretrieved if name.lower() in absent)]))
    return evidence


def _trim_overlaps(extended: list[Dict], sections: list[Dict]) -> list[Dict]:
    """``sections`` without the lines an extended section of the same file
    now covers: an overlapping section starts after it, or is dropped."""
    kept: list[Dict] = []
    for section in sections:
        start, end = int(section.get("start_line") or 0), int(section.get("end_line") or 0)
        for other in extended:
            if other.get("file_path") != section.get("file_path"):
                continue
            first, last = int(other["start_line"]), int(other["end_line"])
            if first <= start <= last:
                start = last + 1
        if start > end:
            continue
        if start != int(section.get("start_line") or 0):
            lines = str(section.get("content") or "").split("\n")
            offset = start - int(section["start_line"])
            section = {**section, "start_line": start, "content": "\n".join(lines[offset:])}
        kept.append(section)
    return kept


async def extend_cut_declarations(store, repo_id: str, sections: list[Dict], words: list[str], *,
                                  staging_prefix: str | None = None) -> list[Dict]:
    """Extend, in place, each code section that ends inside a declaration
    whose name carries one of ``words`` (a question word or code name) to
    that declaration's end, when the declaration is at most
    WHOLE_DECLARATION_LINES long. The reason says it was extended. Returns
    the sections extended."""
    from retrieval.code_search import indexed_file_lines, line_declaration

    words = [word for word in words if word and word.lower() not in NAMING_CONVENTION_VERBS]
    candidates = [section for section in sections if not section.get("_synthetic")
                  and not is_doc_path(str(section.get("file_path") or ""))
                  and not str(section.get("language") or "") in {"markdown", "text"}]
    if not words or not candidates:
        return []
    extended: list[Dict] = []
    paths = list(dict.fromkeys(str(section["file_path"]) for section in candidates))
    files = await indexed_file_lines(store, repo_id, paths, staging_prefix=staging_prefix)
    for section in candidates:
        path = str(section["file_path"])
        lines = files.get(path) or {}
        start, end = int(section.get("start_line") or 0), int(section.get("end_line") or 0)
        if not lines or end >= max(lines):
            continue
        best, best_name = end, ""
        for number in range(start, end + 1):
            found = line_declaration(lines.get(number, ""), path)
            if not found:
                continue
            name_words = _name_words(found[0])
            if found[0] not in words and not any(
                    _word_matches(word, wanted.lower()) for word in name_words for wanted in words):
                continue
            extent = _declaration_extent(lines, number)
            if end < extent <= number + WHOLE_DECLARATION_LINES - 1 and extent > best and all(
                    line in lines for line in range(end + 1, extent + 1)):
                best, best_name = extent, found[0]
        if best > end:
            section["content"] = "\n".join(lines[line] for line in range(start, best + 1))
            section["end_line"] = best
            section["_retrieval_reasons"] = [*(section.get("_retrieval_reasons") or []),
                                             f"Extended to line {best}, the end of `{best_name}`"]
            extended.append(section)
    return extended


def _code_written_names(query: str) -> list[str]:
    """Names a question writes as code: backticked, or identifier-shaped
    (``normalizeRetryOptions``, ``url_for``)."""
    text = _without_file_paths(strip_answer_instructions(query))
    names = [match.group(1).split(".")[-1] for match in _BACKTICK_TOKEN.finditer(text)]
    names.extend(match.group(0) for match in _QUESTION_TOKEN.finditer(re.sub(r"`[^`]*`", " ", text))
                 if _identifier_shaped(match.group(0)))
    return list(dict.fromkeys(names))


async def _file_heads(store, repo_id: str, paths: list[str], staging_prefix: str | None) -> list[Dict]:
    """The first indexed section of each file (where its imports are)."""
    heads: list[Dict] = []
    for path in paths[:2]:
        rows = await store.fetch_all(
            "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks "
            "WHERE repo_id = ? AND file_path = ? ORDER BY start_line LIMIT 3",
            [repo_id, path],
        )
        heads.extend(exclude_staged(list(rows or []), staging_prefix)[:1])
    return heads


def _note_unretrieved_names(evidence_plan: dict, focus: dict, chunks: list[Dict]) -> None:
    """Record code names from the question that no evidence chunk contains.

    The answer can then say "the retrieved code does not include X" instead
    of concluding that X does not exist in the repository.
    """
    labels = {member: f"{owner}.{member}" for owner, member in focus.get("qualified") or []}
    missing = []
    for name in focus.get("names") or []:
        pattern = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
        if not any(pattern.search(str(chunk.get("content") or "")) for chunk in chunks):
            missing.append(labels.get(name, name))
    if missing:
        evidence_plan["unretrieved_identifiers"] = missing[:6]
    else:
        evidence_plan.pop("unretrieved_identifiers", None)


# ---------------------------------------------------------------------------
# Following a named file's imports one hop, and where its packages come from
# ---------------------------------------------------------------------------

# Outgoing imports: "what does index.js load?", "the class it re-exports",
# "where is the Command class it exports defined?", "what does request()
# call, and where is that defined?". Incoming wording ("which modules import
# X?") is IMPORTER_QUESTION_PATTERN's.
OUTGOING_IMPORT_QUESTION_PATTERN = re.compile(
    r"\bwhat\s+(?:does|do|did|will|would)\b[^?!\n]{0,100}?\b(?:loads?|imports?|requires?|re-?exports?|exports?|"
    r"pull(?:s)?\s+in|brings?\s+in|mix(?:es)?\s+in|depends?\s+on|calls?|uses?|delegates?\s+to)\b|"
    r"\b(?:re-?exports?|exports?|imports?|requires?|loads?)\s+(?:it|them|that|this)\s+from\b|"
    r"\bwhich\s+(?:[\w-]+/)*[\w-]+\.[A-Za-z]{1,5}\s+(?:imports?|requires?|loads?|re-?exports?)\b|"
    r"\b(?:it|that|this)\s+(?:re-?exports?|exports?|imports?|requires?|loads?)\b|"
    r"\bwhere\s+(?:is|are)\s+(?:that|it|this|they|those)\s+(?:defined|declared|implemented)\b",
    re.IGNORECASE,
)
# "What does request() call?": what a declaration calls, not every name in it.
CALL_QUESTION_PATTERN = re.compile(r"\bcall(?:s|ed|ing)?\b|\binvok(?:e|es|ed|ing)\b|\bdelegat(?:e|es|ed|ing)\b", re.IGNORECASE)
# "What does index.js load?", "what does src/click/__init__.py export?": the
# file's imports as a whole, not one name.
FILE_IMPORTS_QUESTION_PATTERN = re.compile(
    r"\bwhat\s+(?:does|do|did|will)\s+(?:the\s+)?(?:root\s+|entry\s+|main\s+)?"
    r"(?:(?:[\w-]+/)*[\w-]+\.[A-Za-z]{1,5}|it|this\s+file|that\s+file|this\s+module)(?:\s+(?:file|module))?\s+"
    r"(?:loads?|imports?|requires?|re-?exports?|exports?|pulls?\s+in|brings?\s+in|depends?\s+on)\b",
    re.IGNORECASE,
)
# "Where does routing live?", "where is routing implemented?", "which package
# handles sessions?": a concept that may be an external package's job.
CONCEPT_LOCATION_PATTERN = re.compile(
    r"\bwhere\s+(?:is|are|does|do)\s+(?:the\s+)?((?:[A-Za-z][\w-]*\s+){0,2}?[A-Za-z][\w-]*)\s+"
    r"(?:implemented|handled|live|lives|defined|done|happens?|located|provided|comes?\s+from)\b|"
    r"\bwhich\s+(?:package|library|module|dependency)\s+(?:\w+\s+){0,3}?"
    r"(?:handles?|implements?|provides?|does|stores?|owns?)\s+(?:the\s+)?([A-Za-z][\w-]*)",
    re.IGNORECASE,
)
# Definitions reached through the named file's imports, manifest windows,
# and import lines of a package elsewhere in the repository.
IMPORTED_DEFINITION_SECTIONS = 3
IMPORTED_DEFINITION_LINES = 40
# A declaration that ends this few lines past the window is shown whole.
DECLARATION_END_GRACE_LINES = 20
# The one definition a question asks for is shown whole up to this many
# lines; a longer one is cut and its window marked partial.
WHOLE_DECLARATION_LINES = 120
# "What does X import from ../utils?": one shorter definition per module.
NAMED_MODULE_DEFINITION_SECTIONS = 9
NAMED_MODULE_DEFINITION_LINES = 16
# "Where are the error classes it exports defined?", every name of an import
# statement the question names, the members of a module import: one short
# window per name, up to a bound.
MULTI_NAME_DEFINITION_SECTIONS = 12
MULTI_NAME_DEFINITION_LINES = 12
# "What does X import *for* authentication / *from* .exceptions?": the
# question narrows the file's imports, so the rest stay in the import map.
NARROWED_IMPORTS_PATTERN = re.compile(
    r"\b(?:imports?|loads?|requires?|re-?exports?|exports?|pulls?\s+in|brings?\s+in)\s+(for|to|from|that|which)\b",
    re.IGNORECASE,
)


def _narrows_imports(query: str, statements: list[Dict], language: str | None) -> bool:
    """Whether "what does X import <for|to|from|that|which> ..." narrows X's
    imports. "From" narrows only when what follows is one of X's modules
    (``.exceptions``, ``_client.py``, ``urllib3``, "its utils module"), not
    "from other modules"; "to" only as a purpose ("to build URLs")."""
    for match in NARROWED_IMPORTS_PATTERN.finditer(query):
        word = match.group(1).lower()
        following = query[match.end():]
        if word == "to" and re.match(r"\s*(?:" + "|".join(_GROUP_DETERMINERS) + r")\b", following, re.IGNORECASE):
            # "its imports to the code they point at": a place, not a purpose.
            continue
        if word != "from":
            return True
        found = re.match(r"\s*(?:(?:the|its|their|this|that)\s+)?([^\s,;!?]+)", following, re.IGNORECASE)
        token = found.group(1).strip("`'\"").rstrip(".:") if found else ""
        if not token:
            continue
        if FILE_PATH_PATTERN.fullmatch(token) or token.startswith((".", "/", "@")) or any(
                specifier_named_in_question(f"from {following.strip()}", statement["specifier"], language=language)
                for statement in statements):
            return True
    return False


# "... and from inside httpx": every local import is asked about.
_ALL_LOCAL_IMPORTS = re.compile(r"\bfrom\s+(?:inside|within)\b", re.IGNORECASE)
# "What does index.ts export?": its re-exports come before its imports.
EXPORT_QUESTION_PATTERN = re.compile(r"\b(?:re-?)?exports?\b", re.IGNORECASE)
MANIFEST_WINDOWS = 2
MANIFEST_WINDOW_SPAN = 30
PACKAGE_IMPORT_WINDOWS = 2
IMPORT_MAP_LINES = 30
# A file this small whose code is mostly imports is an entry point: asking
# about it means asking about what it loads.
THIN_ENTRY_CODE_LINES = 40

_QUESTION_TOKEN = re.compile(r"[A-Za-z_$][\w$]*")
_DEFAULT_EXPORT_NAME = re.compile(
    r"^\s*(?:exports\s*=\s*)?module\.exports\s*=\s*(?:exports\s*=\s*)?([A-Za-z_$][\w$]*)\s*;?\s*$"
    r"|^\s*export\s+default\s+(?:async\s+)?(?:function\*?|class)\s+([A-Za-z_$][\w$]*)"
    r"|^\s*export\s+default\s+([A-Za-z_$][\w$]*)\s*;?\s*$"
)
_DEFAULT_EXPORT_OBJECT = re.compile(
    r"^\s*(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:exports\s*=\s*)?module\.exports\s*=|"
    r"^\s*module\.exports\s*=\s*(?:\{|function\b|class\b)|^\s*export\s+default\s+(?:\{|function\b|class\b|async\b)"
)


# A named file as the subject of an import verb: "what source/index.ts
# imports", "the files httpx/_api.py depends on", "does lib/express.js pull
# in", "src/requests/api.py's imports". (As the object, "which modules
# import X", it is an importer question.)
# "Load" and "require" also mean loading data and needing something ("does
# config.py load configuration from ...", "require validation"): only
# without an object of their own.
FILE_SUBJECT_IMPORT_PATTERN = re.compile(
    r"(?<![\w./-])(?:[\w.-]+/)*[\w-]+\.[A-Za-z]{1,5}`?(?:'s)?\s+(?:[a-z]+\s+)?"
    r"(?:(?:imports?|re-?exports?|depends?\s+on|rel(?:y|ies)\s+on|pulls?\s+in|brings?\s+in)\b"
    r"|(?:loads?|requires?)(?=\s*(?:[?.,;:!]|$|\b(?:and|or|from|which|that)\b)))",
    re.IGNORECASE,
)
# The file's imports as a noun ("which of the imports at the top of flask's
# sessions.py are packages"): once its imports are followed for another
# reason, the question is about all of them, so the manifest lines of its
# packages stay. (Reading the top of the file answers "what are the imports
# at the top of X?" alone: it does not start following.)
FILE_IMPORT_LIST_PATTERN = re.compile(
    r"\b(?:the|its|all)\s+imports\s+(?:[a-z]+\s+){0,4}?(?:of|in)\s+(?:[\w-]+'s\s+)?"
    r"`?(?:[\w.-]+/)*[\w-]+\.[A-Za-z]{1,5}\b",
    re.IGNORECASE,
)


def is_outgoing_import_question(query: str) -> bool:
    return bool(OUTGOING_IMPORT_QUESTION_PATTERN.search(query) or FILE_SUBJECT_IMPORT_PATTERN.search(query))


def concept_words(query: str) -> list[str]:
    """The words a "where does X live?" question asks about (``routing``)."""
    words: list[str] = []
    for match in CONCEPT_LOCATION_PATTERN.finditer(_without_file_paths(query)):
        phrase = match.group(1) or match.group(2) or ""
        words.extend(word.lower() for word in phrase.split() if len(word) >= 4 and word.lower() not in QUERY_STOPWORDS)
    return list(dict.fromkeys(words))[:4]


# Short words and verbs of the question's grammar, never the name it asks
# about: "what does lib/request.js use to parse Accept headers?" names no
# ``use``, ``to``, ``parse`` or ``is`` binding even when the file has one.
_FUNCTION_WORDS = frozenset({
    "is", "to", "in", "on", "at", "of", "or", "as", "by", "it", "if", "be", "do", "an", "we", "me", "my", "so",
    "no", "up", "us", "am", "for", "via", "per", "any", "all", "can", "its",
})
_VERB_POSITION = re.compile(r"\b(?:to|does|do|did|can|could|will|would|should|might|must|it|they)\s+([a-z]+)\b(?![\w$.(])")


def _question_tokens(query: str, names: set[str] | frozenset[str] = frozenset()) -> set[str]:
    """Code-shaped words of a question, file paths removed (exact case).

    A lowercase word in a verb position ("does X *use*", "to *parse*") is a
    word of the sentence, not a name, unless the code says otherwise: it is
    written as code elsewhere in the question (``parse()``, `` `parse` ``,
    ``url.parse``), or it is one of ``names``, the named file's own code
    names ("what does *dispatch* do in src/app.ts?" for an imported
    ``dispatch``)."""
    text = _without_file_paths(strip_answer_instructions(query))
    tokens = [match for match in _QUESTION_TOKEN.finditer(text)]
    verbs = {match.start(1) for match in _VERB_POSITION.finditer(text)}
    kept: set[str] = set()
    for match in tokens:
        token = match.group(0).strip("$")
        if len(token) < 2 or token.lower() in QUERY_STOPWORDS or token in _FUNCTION_WORDS:
            continue
        if match.start() in verbs and token not in names:
            continue
        kept.add(token)
    # A verb-position word that is also written as code elsewhere stays.
    for match in tokens:
        token = match.group(0).strip("$")
        if match.start() in verbs and token not in kept and re.search(
                rf"(?:`{re.escape(token)}`|(?<![\w$]){re.escape(token)}\s*\(|\.{re.escape(token)}\b)", text):
            kept.add(token)
    return kept


def _identifier_shaped(token: str) -> bool:
    """``HTTPException``, ``url_for``, ``PoolManager``: a name no English word
    is spelled like (a plain ``react``/``React``/``parse`` can be either)."""
    return "_" in token or bool(re.search(r"[a-z0-9][A-Z]|[A-Z]{2}", token))


# "the error classes it exports", "the parameter type classes core.py
# imports", "which exceptions": a group of names, by the word they share.
_GROUP_KINDS = {
    "classes": (), "class": (), "types": (), "functions": (), "helpers": (), "hooks": ("hook",),
    "exceptions": ("exception", "error"), "errors": ("error",), "constants": (), "decorators": ("decorator",),
    "utilities": (), "methods": (), "guards": ("guard",), "validators": ("validator",), "handlers": ("handler",),
    "adapters": ("adapter",), "transports": ("transport",), "middlewares": ("middleware",), "models": ("model",),
}
# A group is a noun phrase: a determiner, at most two qualifiers, the kind
# ("the error classes", "its parameter type classes", "which exceptions").
# Without the determiner the words are a verb and its object ("how does X
# *handle errors*"), not a group.
_GROUP_DETERMINERS = (
    "the", "its", "their", "his", "her", "our", "your", "those", "these", "this", "that", "which", "what",
    "all", "any", "every", "each", "some", "both", "several", "many", "two", "three", "four", "five",
)
GROUP_PHRASE_PATTERN = re.compile(
    r"\b(?:" + "|".join(_GROUP_DETERMINERS) + r")\s+((?:[A-Za-z][\w-]*\s+){0,2}?)("
    + "|".join(sorted(_GROUP_KINDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_CLASS_KINDS = frozenset({"classes", "class", "types", "exceptions", "errors"})
_GROUP_QUALIFIER_FILLER = frozenset({
    *_GROUP_DETERMINERS, "a", "an", "imports", "import", "imported", "exports", "export", "exported", "uses",
    "use", "used", "defines", "defined", "other", "own", "local", "main",
})


def question_name_group(query: str, names: set[str] | frozenset[str] | None = None) -> dict | None:
    """``{"words": [...], "kind": ...}`` when a question asks about a group of
    names ("the error classes" -> words ``error``, kind ``classes``;
    "the parameter type classes" -> ``parameter``, ``type``), or None.

    With ``names`` (the named file's local bindings), a qualifier counts
    only if some of those names carry it: "the React hooks" of a file whose
    only ``React`` is the package is just "the hooks"."""
    text = _without_file_paths(strip_answer_instructions(query))
    for match in GROUP_PHRASE_PATTERN.finditer(text):
        kind = match.group(2).lower()
        words = [word.lower() for word in match.group(1).split()
                 if word.lower() not in _GROUP_QUALIFIER_FILLER and len(word) >= 3]
        if names is not None:
            # From the kind backwards, while the code has the word (or, for
            # a word that is itself a kind, one of that kind's name words).
            carried = [word for name in names for word in _name_words(name)]
            kept: list[str] = []
            for word in reversed(words):
                if not any(_word_matches(item, wanted) for item in carried for wanted in _qualifier_words(word)):
                    break
                kept.insert(0, word)
            words = kept
        head_kind = _kind_of_word(words[-1]) if words and not _GROUP_KINDS[kind] else None
        if head_kind:
            # "the exception classes": classes that are exceptions, which
            # code names ``*Error`` as often as ``*Exception``.
            heads = list(_GROUP_KINDS[head_kind])
            return {"words": list(dict.fromkeys([*words[:-1], *heads])), "heads": heads, "kind": kind}
        if words and _GROUP_KINDS[kind]:
            # A kind that names carry is the head: "the error handlers" are
            # ``*Handler`` names about errors, not ``_CollectErrors``.
            return {"words": list(dict.fromkeys([*words, *_GROUP_KINDS[kind]])), "heads": list(_GROUP_KINDS[kind]),
                    "kind": kind}
        if words:
            # Otherwise the word right before the kind is the head ("type"
            # of "parameter type classes").
            return {"words": list(dict.fromkeys(words)), "heads": [words[-1]], "kind": kind}
        if _GROUP_KINDS[kind]:
            return {"words": list(_GROUP_KINDS[kind]), "heads": list(_GROUP_KINDS[kind]), "kind": kind}
    return None


def _kind_of_word(word: str) -> str | None:
    """The group kind a qualifier word names, when that kind has name words
    of its own (``exception`` -> exceptions: ``*Exception``, ``*Error``)."""
    lowered = word.lower()
    named = [kind for kind in _GROUP_KINDS if lowered in {kind, kind[:-1]}]
    return next((kind for kind in named if _GROUP_KINDS[kind]), None)


def _qualifier_words(word: str) -> tuple[str, ...]:
    kind = _kind_of_word(word)
    return tuple(dict.fromkeys([word, *(_GROUP_KINDS[kind] if kind else ())]))


def _name_words(name: str) -> list[str]:
    """``BoolParamType`` -> bool, param, type; ``convert_type`` -> convert, type."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", str(name or "")))
    return [word for word in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if word]


def _word_matches(word: str, wanted: str, *, abbreviations: bool = True) -> bool:
    """Same stem (``retries``/``retry``), or with ``abbreviations`` a
    shortening (``param`` for parameter, ``auth`` for authentication)."""
    from retrieval import provenance

    if provenance.word_stem(word) == provenance.word_stem(wanted):
        return True
    shorter, longer = sorted((word, wanted), key=len)
    return abbreviations and len(shorter) >= 4 and longer.startswith(shorter)


def group_match_score(name: str, group: dict | None) -> int:
    """How many words of the group a name carries; 0 unless it carries the
    group's head word (the last one: ``type`` of "parameter type classes")."""
    if not group or not name or name in {"default", "*"}:
        return 0
    words = _name_words(name)
    if not any(_word_matches(word, head) for word in words for head in group["heads"]):
        return 0
    # ``KyError`` is an error; ``BeforeErrorHook`` is a hook about errors.
    last = any(_word_matches(words[-1], head) for head in group["heads"])
    return sum(1 for wanted in group["words"] if any(_word_matches(word, wanted) for word in words)) + (2 if last else 0)


def _type_like(name: str) -> bool:
    """``ParamType``, ``HTTPError``: a class-shaped name, not a CONSTANT."""
    return bool(re.match(r"^_?[A-Z]", name or "")) and not re.fullmatch(r"[A-Z0-9_]+", name or "")


# "Where does X get its connection pool manager from?", "X imports something
# to build URLs", "where does X's session come from?": what the named file
# takes from elsewhere, asked about by concept rather than by name.
PROVENANCE_QUESTION_PATTERN = re.compile(
    r"\b(?:get|gets|getting|got|obtains?|takes?|pulls?|brings?|sources?|receives?)\b[^?!\n.]{0,80}?\bfrom\b|"
    r"\bcomes?\s+from\b|"
    r"\b(?:imports?|requires?|loads?|uses?|pulls?\s+in|brings?\s+in)\s+(?:something|anything|some\s+\w+|"
    r"an?\s+(?:helper|function|class|module|library|package|utility|util|object|type))\b",
    re.IGNORECASE,
)
# Question words that say what kind of thing is asked about, never which.
_CONCEPT_FILLER = frozenset({
    "file", "files", "module", "modules", "import", "imports", "imported", "importing", "helper", "helpers",
    "function", "functions", "class", "classes", "method", "methods", "defined", "define", "definition",
    "declared", "something", "anything", "get", "gets", "getting", "got", "take", "takes", "come", "comes",
    "use", "using", "for", "from", "its", "their", "where", "what", "which", "is", "are", "it", "they",
    "load", "loads", "require", "requires", "name", "names", "thing", "things", "one", "some",
})
# Words of an identifier too generic to say what it is (``get_type``, ``isBase``).
_IDENTIFIER_FILLER = frozenset({
    "get", "set", "is", "has", "for", "to", "from", "of", "the", "a", "an", "and", "or", "by", "with",
    "new", "make", "create", "base", "default", "init", "util", "utils", "helper", "helpers", "type", "types",
    "do", "on", "in", "at", "as", "it", "self", "cls", "all", "any",
})


def _concept_stem(word: str) -> str:
    text = word.lower()
    for suffix in ("ings", "ing", "ers", "er", "es", "s"):
        if text.endswith(suffix) and len(text) - len(suffix) >= 3:
            return text[: -len(suffix)]
    return text


def _name_concept_words(name: str) -> list[str]:
    """``PoolManager`` -> pool, manager; ``url_for`` -> url (filler words dropped)."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", str(name or "")))
    return [word for word in re.split(r"[^A-Za-z0-9]+", spaced.lower())
            if len(word) >= 3 and word not in _IDENTIFIER_FILLER]


def question_concepts(query: str) -> set[str]:
    """Stems of a question's content words, plus adjacent pairs joined
    (``pool manager`` also gives ``poolmanag``), file paths removed."""
    text = _without_file_paths(strip_answer_instructions(query))
    # A code name the question writes (``handle_http_exception``) is a name,
    # not a description: its parts are not concepts.
    text = re.sub(r"`[^`\n]*`|[A-Za-z_$][\w$]*", lambda match: " " if match.group(0).startswith("`") or re.search(
        r"_|[a-z0-9][A-Z]", match.group(0)) else match.group(0), text)
    words = [word for word in re.findall(r"[A-Za-z][A-Za-z0-9]*", text)
             if word.lower() not in QUERY_STOPWORDS and word.lower() not in _CONCEPT_FILLER]
    stems = {_concept_stem(word) for word in words if len(word) >= 3}
    for first, second in zip(words, words[1:]):
        stems.add(_concept_stem(first.lower() + second.lower()))
    return stems


def name_matches_concepts(name: str, concepts: set[str], *, single_word: bool) -> bool:
    """Whether every meaningful word of an identifier is a concept of the
    question (``PoolManager`` for "connection pool manager"). A one-word
    name counts only when ``single_word`` (the question asks where the
    file gets something from), since one word matches by accident."""
    words = _name_concept_words(name)
    if not words or not concepts:
        return False
    if len(words) == 1 and not single_word:
        return False
    return all(_concept_stem(word) in concepts for word in words)


# ``../utils``, ``./core/Ky.js``, ``@scope/pkg`` and Python relative modules
# of any depth: ``.compat``, ``..helpers``, ``...utils``.
_QUESTION_SPECIFIER = re.compile(r"(?<![\w./@$-])((?:(?:\.{1,2}/)+|\.+|@)?[A-Za-z_][\w.@/-]*)")


def specifier_named_in_question(query: str, specifier: str, *, language: str | None) -> bool:
    """Whether a question names this import's module: ``../utils`` for
    ``../utils/body.js``, ``.provider``, ``urllib3`` for
    ``urllib3.poolmanager``, ``content-disposition``. A plain word counts
    only after "from"/"import"/"require" or before "package"/"library"/
    "module", or when it has a ``-``, ``/``, ``.`` or ``@`` in it, so an
    ordinary word that is also a package name ("send", "debug") is not one."""
    wanted = str(specifier or "").strip()
    if not wanted:
        return False
    # The specifier quoted as written (``require('../../..')``, `` `./utils` ``),
    # including one with no name in it at all.
    if re.search(r"[`'\"]" + re.escape(wanted) + r"[`'\"]", query):
        return True
    lowered = wanted.lower()
    bare = re.sub(r"\.(?:[cm]?[jt]sx?|py|pyi|json|vue|svelte)$", "", lowered)
    for match in _QUESTION_SPECIFIER.finditer(query):
        token = match.group(1).rstrip(".,;:!?)'\"`").lower()
        if len(token.lstrip("./@")) < 3 or FILE_PATH_PATTERN.fullmatch(token):
            continue
        token_bare = re.sub(r"\.(?:[cm]?[jt]sx?|py|pyi)$", "", token)
        # A plain word that is one of the module path's names ("utils" for
        # ``.utils`` or ``../utils/merge.js``), still only with the
        # from/import/module wording below.
        segment = not re.search(r"[-/.@]", token) and token_bare in re.split(r"[/.]+", bare.lstrip("./"))
        same = segment or token_bare in {lowered, bare} or bare.startswith(token_bare + "/") or (
            language == "python" and not token_bare.startswith(".") and lowered.startswith(token_bare + ".")
        ) or (language == "python" and token_bare.startswith(".") and lowered.startswith(token_bare + "."))
        if not same:
            continue
        if re.search(r"[-/.@]", token):
            return True
        before = query[: match.start()].rstrip().lower()
        after = query[match.end():].lstrip().lower()
        if re.search(r"\b(?:from|import|imports|require|requires|package)$", before) or re.match(
                r"(?:package|library|module|dependency)\b", after):
            return True
    return False


def _numbered(lines: dict[int, str]) -> list[tuple[int, str]]:
    return [(number, lines[number]) for number in sorted(lines)]


def _file_list(lines: dict[int, str]) -> list[str]:
    return [lines.get(number, "") for number in range(1, (max(lines) if lines else 0) + 1)]


def _is_thin_entry(lines: dict[int, str], statements: list[Dict]) -> bool:
    """A short file whose code is mostly imports (``index.js``, a re-exporting ``__init__.py``)."""
    if not lines or not statements:
        return False
    code = [number for number, text in lines.items()
            if text.strip() and not text.strip().startswith(("#", "//", "/*", "*", "'use strict'", '"use strict"'))]
    imports = {number for statement in statements for number in range(statement["first_line"], statement["last_line"] + 1)}
    return len(code) <= THIN_ENTRY_CODE_LINES and sum(1 for number in code if number in imports) * 2 >= len(code)


def _declaration_line(lines: dict[int, str], name: str, path: str | None = None) -> int | None:
    """Where ``name`` is declared in a file: a top-level declaration first, then any."""
    from retrieval.code_search import line_declaration

    from ingest.chunker import top_level_assignment

    nested = None
    for number in sorted(lines):
        text = lines[number]
        found = line_declaration(text, path)
        declared = bool(found and found[0] == name)
        stripped = text.lstrip()
        if not declared and stripped and not text[:1].isspace():
            assigned = top_level_assignment(text)
            declared = bool(assigned and assigned.group("name") == name)
        if not declared:
            continue
        if not text[:1].isspace():
            return number
        if nested is None:
            nested = number
    return nested


def _value_assignment_line(lines: dict[int, str], name: str) -> int | None:
    """The top-level line that assigns ``name`` a value (``exports.json =
    ...``, ``const x = ...``, ``x = ...``), or None."""
    from ingest.chunker import top_level_assignment

    for number in sorted(lines):
        assigned = top_level_assignment(lines[number])
        if assigned and assigned.group("name") == name:
            return number
    return None


def _declaration_extent(lines: dict[int, str], line: int) -> int:
    """The last line of the declaration on ``line`` (its closing brace or
    last indented line)."""
    from retrieval.code_search import _block_end, _indent

    ordered = _file_list(lines)
    if not 1 <= line <= len(ordered):
        return line
    return max(line, _block_end(ordered, line - 1, _indent(ordered[line - 1])))


def _declaration_end(lines: dict[int, str], line: int, limit: int, whole: int = 0) -> int:
    """Where a window of the declaration on ``line`` ends: the declaration's
    end when it is short (``limit`` plus a grace, or ``whole`` lines), else
    ``limit`` lines in."""
    end = _declaration_extent(lines, line)
    if end - line + 1 <= max(limit + DECLARATION_END_GRACE_LINES, whole):
        # Cheap to show whole: ``function View() {`` through its closing brace.
        return end
    return max(line, min(end, line + limit - 1))


def _default_export(lines: dict[int, str]) -> tuple[int, str | None] | None:
    """``(line, name)`` of a JavaScript module's default export; ``name`` is
    the exported identifier or object variable (None for an inline value)."""
    found = None
    for number in sorted(lines):
        text = lines[number]
        named = _DEFAULT_EXPORT_NAME.match(text)
        if named:
            return number, next(group for group in named.groups() if group)
        inline = _DEFAULT_EXPORT_OBJECT.match(text)
        if inline and found is None:
            found = (number, inline.group(1))
    return found


def _binding_targets(statement: Dict, imported: str, targets: list[str]) -> tuple[str | None, str]:
    """The resolved file a binding comes from and how: ``module`` (the binding
    is that module), ``default`` (its default export) or ``member`` (a name
    defined in it)."""
    if not targets:
        return None, "member"
    if imported in {"default"}:
        return targets[0], "default"
    if imported in {"*", ""}:
        return targets[0], "module"
    # ``from . import sessions`` binds a submodule; a JavaScript named import
    # (``import {Ky} from './core/Ky.js'``) never does.
    for target in (item for item in targets if item.endswith((".py", ".pyi"))):
        stem = target.rsplit("/", 1)[-1].split(".", 1)[0]
        if stem == "__init__":
            stem = target.rsplit("/", 2)[-2] if target.count("/") else stem
        if stem == imported:
            return target, "module"
    ordered = sorted(targets, key=lambda target: (target.endswith(("__init__.py", "__init__.pyi")), target))
    return ordered[0], "member"


class _ImportFollowing:
    """One question's outgoing-import evidence for its named files.

    ``plan`` collects what to show as ``(priority, statement, target, how,
    name)``; ``evidence`` renders windows of the definitions it reaches, the
    manifest lines of the external packages involved and one generated
    import map. Lower priority numbers come first: names the question uses,
    then names used inside a declaration the question names, then (for a
    load/import question or an entry file) everything the file imports.
    """

    def __init__(self, store, repo_id: str, query: str, evidence_plan: dict, staging_prefix: str | None):
        self.store, self.repo_id, self.query = store, repo_id, query
        self.evidence_plan, self.staging_prefix = evidence_plan, staging_prefix
        # The question's code names and group, per named file (see import_following_evidence).
        self.tokens: set[str] = set()
        self.concepts = question_concepts(query)
        self.provenance_shape = bool(PROVENANCE_QUESTION_PATTERN.search(query))
        self.group: dict | None = None
        # Forwarding statements a definition was followed through
        # (``index.js:11 module.exports = require('./lib/express')``).
        self.hops: list[dict] = []
        # The repository's declared dependencies, once read.
        self.index: dict | None = None
        # Edges and file lines already read for this question: following
        # re-reads the same entry files and forwarding modules.
        self._edges: dict[str, list[Dict]] = {}
        self._lines: dict[str, dict[int, str]] = {}

    async def edges(self, paths: list[str]) -> dict[str, list[Dict]]:
        missing = [path for path in dict.fromkeys(paths) if path and path not in self._edges]
        if missing:
            placeholders = ",".join("?" for _ in missing)
            rows = await self.store.fetch_all(
                "SELECT source_file, target_file, import_name, line_number FROM repo_dependencies "
                f"WHERE repo_id = ? AND source_file IN ({placeholders}) AND line_number > 0 "
                "ORDER BY source_file, line_number LIMIT 2000",
                [self.repo_id, *missing],
            )
            fetched: dict[str, list[Dict]] = {path: [] for path in missing}
            for row in rows:
                fetched.setdefault(str(row.get("source_file") or ""), []).append(row)
            # A result the row limit cut is not kept: a later call reads it again.
            if len(rows) < 2000:
                self._edges.update(fetched)
            else:
                return {path: self._edges.get(path) or fetched.get(path, []) for path in paths
                        if self._edges.get(path) or fetched.get(path)}
        return {path: self._edges[path] for path in dict.fromkeys(paths) if self._edges.get(path)}

    async def read(self, paths: list[str]) -> dict[str, dict[int, str]]:
        from retrieval.code_search import indexed_file_lines

        wanted = [path for path in dict.fromkeys(paths) if path]
        missing = [path for path in wanted if path not in self._lines]
        if missing:
            found = await indexed_file_lines(self.store, self.repo_id, missing, staging_prefix=self.staging_prefix)
            # indexed_file_lines reads a bounded number of files per call.
            for path in missing:
                if path in found:
                    self._lines[path] = found[path]
        return {path: self._lines[path] for path in wanted if self._lines.get(path)}


def _statement_targets(statement: Dict, edges: list[Dict], statements: list[Dict] | None = None) -> list[str]:
    """The files the graph resolved one import statement to.

    Edges are stored per line with the specifier as ``import_name``. When
    statements share a line (``var debug = require('debug')('app'), View =
    require('./view')``, ``import pkg.zeta, pkg.alpha``) each takes only the
    edges of its own specifier; an edge naming no statement (an older graph)
    counts for every statement on its line that no other statement claims.
    """
    in_range = [edge for edge in edges if statement["first_line"] <= int(edge.get("line_number") or 0) <= statement["last_line"]]
    chosen = [edge for edge in in_range if str(edge.get("import_name") or "") == statement["specifier"]]
    if not chosen:
        claimed = {
            other["specifier"] for other in statements or []
            if other is not statement and other["first_line"] <= statement["last_line"]
            and statement["first_line"] <= other["last_line"]
        }
        chosen = [edge for edge in in_range if str(edge.get("import_name") or "") not in claimed]
    return list(dict.fromkeys(str(edge.get("target_file") or "") for edge in chosen))


def _uses_in_lines(lines: dict[int, str], first: int, last: int,
                   bindings: dict[str, tuple[Dict, str]]) -> list[tuple[str, str | None, bool]]:
    """``(binding, member, called)`` for each import binding used in
    ``first..last`` (code lines only), calls first, each in line order:
    ``sessions.Session()`` gives ``("sessions", "Session", True)``,
    ``mixin(app, proto)`` gives ``("proto", None, False)``. A parameter of a
    nested function that shadows a binding (``function(req, res)``) is not a use."""
    numbers = [number for number in range(first, last + 1) if number in lines]
    texts = [lines[number] for number in numbers]
    mask = _code_line_mask(texts)
    found: list[tuple[str, str | None]] = []
    if not bindings:
        return found
    pattern = re.compile(
        r"(?<![\w$.])(" + "|".join(re.escape(name) for name in sorted(bindings, key=len, reverse=True))
        + r")(?:\s*\.\s*([A-Za-z_$][\w$]*))?(?![\w$])"
    )
    calls: list[tuple[str, str | None]] = []
    for text, is_code in zip(texts, mask):
        if not is_code:
            continue
        for match in pattern.finditer(text):
            item = (match.group(1), match.group(2))
            if item in found or item in calls or _PARAMETER_LIST_OPEN.search(text[: match.start()]):
                continue
            # What the declaration calls comes before what it only mentions
            # (a type in a signature).
            (calls if re.match(r"\s*\(", text[match.end():]) else found).append(item)
    return [*((*item, True) for item in calls), *((*item, False) for item in found)]


_PARAMETER_LIST_OPEN = re.compile(r"(?:\bfunction\b[^(]*|\bdef\s+[\w$]+\s*|\blambda\b[^:]*)\([^)]*$|\blambda\b[^:]*$")


def _binding_names(path: str, statements: list[Dict]) -> tuple[set[str], set[str]]:
    """``(local, package)``: the names a file's imports bind, split by where
    they come from. A file of this repository (resolved, relative, aliased,
    or the file's own top package: ``from click.types import ...`` inside
    ``src/click/``) is local; a declared or bare package is not."""
    from retrieval import provenance

    own = set(path.split("/")[:-1])
    local: set[str] = set()
    package: set[str] = set()
    for statement in statements:
        kind = statement.get("kind")
        if not kind:
            kind, top = provenance.classify_specifier(path, statement["specifier"])
            if kind == "package" and str(top or "").split("/")[-1] in own:
                kind = "local"
        names = {name for binding in statement["bindings"] for name in binding if name not in {"default", "*", ""}}
        (package if kind in {"package", "builtin"} else local).update(names)
    return local, package


def _star_bound_question_names(query: str, path: str, statements: list[Dict], bound: set[str],
                               declared: set[str]) -> list[str]:
    """Code names of the question that only a star import of this repository
    can bind in ``path``: written as code, not declared by the file, not
    imported by name, and the file has a local ``*`` import or re-export."""
    from retrieval import provenance

    if not any(local == "*" and (statement.get("kind") or provenance.classify_specifier(
            path, statement["specifier"])[0]) in {"local", "relative", "alias"} for statement in statements
               for local, _ in statement["bindings"]):
        return []
    return [name for name in _code_written_names(query)
            if name not in declared and name not in bound and _identifier_shaped(name)]


def _declared_names(lines: dict[int, str], path: str) -> set[str]:
    from retrieval.code_search import file_outline

    return {entry["name"] for entry in file_outline("\n".join(_file_list(lines)), path)} if lines else set()


def _file_group(query: str, local: set[str], declared: set[str]) -> dict | None:
    """The group of imported names a question asks about ("the error classes
    it exports"), or None. A group the file declares itself ("the handlers
    in routes.py") is about its own code unless the question says import or
    export."""
    group = question_name_group(query, local)
    if not group or not any(group_match_score(name, group) for name in local):
        return None
    # A group of classes is the file's own only when it declares such
    # classes (``map_httpcore_exceptions`` is a function, not one).
    own = [name for name in declared if group_match_score(name, group)
           and (group["kind"] not in _CLASS_KINDS or _type_like(name))]
    if own and not IMPORT_WORDING.search(query):
        return None
    return group


# Literal import wording: what makes a group or a narrowed list about imports.
IMPORT_WORDING = re.compile(r"\b(?:re-?)?(?:imports?|imported|exports?|exported|requires?|loads?)\b|\brequire\s*\(",
                            re.IGNORECASE)


def follows_imports(query: str, rows: list[Dict], actual_paths: list[str], unresolved: list[str]) -> bool:
    """Whether a named-file question needs the file's imports followed.

    Yes for "what does X load/import/call?" wording, for a requested path the
    index does not have (it may be an import specifier such as
    ``./core/Ky.js``), and for an entry file that is mostly imports.
    Otherwise only when the code backs it: a word of the question is a name
    the file imports from this repository (a name it imports from a package
    only when the question says import or export, or writes it like code:
    a plain ``React`` or ``parse`` is not enough),
    the question names one of its modules, describes an imported name in
    two or more of its words ("connection pool manager": ``PoolManager``),
    asks about a group of names it imports, or asks where the file gets
    something from that one of its names matches. Read from the sections
    already fetched, so a question that needs none of this costs nothing.
    """
    from retrieval import provenance

    if is_outgoing_import_question(query) or unresolved:
        return True
    concepts = question_concepts(query)
    provenance_shape = bool(PROVENANCE_QUESTION_PATTERN.search(query))
    for path in actual_paths:
        language = provenance.language_of(path)
        if not language:
            continue
        lines: dict[int, str] = {}
        for row in rows:
            if row.get("file_path") == path:
                for offset, text in enumerate(str(row.get("content") or "").split("\n")):
                    lines.setdefault(int(row.get("start_line") or 1) + offset, text)
        statements = provenance.import_statements(path, _numbered(lines))
        local, package = _binding_names(path, statements)
        declared = _declared_names(lines, path)
        tokens = _question_tokens(query, local | declared)
        # A package's binding counts when the question says import/export
        # or writes it like code; "the React hooks" alone is not about imports.
        written = set(_code_written_names(query))
        if tokens & local or any(_identifier_shaped(token) or token in written or IMPORT_WORDING.search(query)
                                 for token in tokens & package):
            return True
        # ``from .wsgi import *`` / ``export * from './x'`` binds names the
        # file never spells out: a name the question writes as code that the
        # file neither declares nor imports by name comes through such an
        # import ("Where are `WSGITransport` and `MockTransport` defined?").
        if _star_bound_question_names(query, path, statements, local | package, declared):
            return True
        # "the parameter type classes core.py imports": a group of imported names.
        if _file_group(query, local, declared):
            return True
        # The question naming the module (``../utils``, ``content-disposition``),
        # or describing an imported name ("the connection pool manager").
        if any(specifier_named_in_question(query, statement["specifier"], language=language) for statement in statements):
            return True
        if any(name_matches_concepts(name, concepts, single_word=False) for name in local | package):
            return True
        # "Where does X get its ETag generation from?": only when a name of
        # the file is that thing ("take the port from the environment" is
        # not about an import unless the file has such a name).
        if provenance_shape and any(name_matches_concepts(name, concepts, single_word=True)
                                    for name in local | package | declared):
            return True
        if lines and min(lines) == 1 and _is_thin_entry(lines, statements):
            return True
    return False


async def import_following_evidence(
    store,
    repo_id: str,
    query: str,
    actual_paths: list[str],
    evidence_plan: dict,
    *,
    covered: list[Dict],
    unresolved_paths: list[str] | None = None,
    staging_prefix: str | None = None,
) -> list[Dict]:
    """Evidence one import hop away from the named files.

    For each named file: the import statements (resolved through the stored
    graph), the definitions they load that the question is about, the
    manifest lines of external packages it imports, and a generated import
    map that says, for every import, whether it is a file of this repository
    (with the definition's line), an external package (with its manifest
    line and version) or a built-in. ``covered`` are the named files'
    sections already shown: a definition inside them is not repeated, and an
    import line outside them gets a small window of its own.
    """
    from retrieval import provenance

    helper = _ImportFollowing(store, repo_id, query, evidence_plan, staging_prefix)
    paths = [path for path in actual_paths if provenance.language_of(path)][:2]
    if not paths:
        return []
    edges_task = asyncio.create_task(helper.edges(paths))
    index_task = asyncio.create_task(provenance.dependency_index(store, repo_id, staging_prefix=staging_prefix))
    named_lines = await helper.read(paths)
    edges = await edges_task
    try:
        index = await index_task
    except Exception as error:
        # Unknown, not "undeclared": the import map says the manifests could not be read.
        logger.debug("Dependency manifests unavailable (%s)", type(error).__name__)
        index = {"manifests": [], "npm": {}, "python": {}, "local": {}, "unavailable": True}
    helper.index = index
    # "What does A import from B?" names both files; only A's imports are followed.
    imported_by_named = {str(edge.get("target_file")) for source in paths for edge in edges.get(source, [])}
    sources = [path for path in paths if path not in imported_by_named] or paths[:1]
    # "What does X import?" asks for the whole list; "X imports ..." /
    # "what X depends on" asks for it unless the question names what.
    file_imports_question = bool(FILE_IMPORTS_QUESTION_PATTERN.search(query))
    subject_question = bool(FILE_SUBJECT_IMPORT_PATTERN.search(query) or FILE_IMPORT_LIST_PATTERN.search(query))
    whole_file = listed = False
    exports_first = bool(EXPORT_QUESTION_PATTERN.search(query))

    plan: list[dict] = []
    externals: dict[str, dict] = {}       # package -> {dependency, sites, priority}
    statements_by_path: dict[str, list[Dict]] = {}
    own_exports: dict[str, tuple[int, int, list[str]]] = {}
    unresolved = [path for path in unresolved_paths or [] if path]
    resolved_requests: dict[str, str] = {}
    for path in sources:
        lines = named_lines.get(path) or {}
        statements = provenance.import_statements(path, _numbered(lines))
        statements_by_path[path] = statements
        own_all = python_all_declaration(lines) if path.endswith((".py", ".pyi")) else None
        if own_all:
            own_exports[path] = own_all
        language = provenance.language_of(path)
        # "What does X import from other modules?" is the whole list; "...
        # from .exceptions?" (a module of the file) narrows it.
        unnarrowed = not _narrows_imports(query, statements, language) or bool(_ALL_LOCAL_IMPORTS.search(query))
        whole_file = whole_file or file_imports_question and unnarrowed
        listed = listed or whole_file or subject_question and unnarrowed
        file_edges = edges.get(path, [])
        bindings: dict[str, tuple[Dict, str]] = {}
        named_module = False
        for statement in statements:
            statement["path"] = path
            statement["targets"] = _statement_targets(statement, file_edges, statements)
            for local, imported in statement["bindings"]:
                if local not in {"default", "*"}:
                    bindings.setdefault(local, (statement, imported))
            if statement["targets"]:
                statement["kind"] = "local"
            else:
                kind, package = provenance.classify_specifier(path, statement["specifier"])
                statement["kind"], statement["package"] = kind, package
                if kind == "package":
                    ecosystem = "npm" if provenance.language_of(path) == "js" else "python"
                    statement["dependency"] = provenance.declared_package(index, ecosystem, package, path)
                    if ecosystem == "npm" and not statement["dependency"]:
                        statement["workspace"] = provenance.declared_package(
                            {"npm": index.get("local") or {}}, "npm", package, path)
                    statement["manifests_unavailable"] = bool(index.get("unavailable"))
            # A requested path that is this import's specifier ("./core/Ky.js")
            # or its resolved file is not missing: the import names it.
            # A name matches only at a path boundary: ``utils.js`` is not
            # ``string-utils.js``.
            specifier = re.sub(r"^(?:\.\.?/)+", "", statement["specifier"]).lower()
            for request in list(unresolved):
                wanted = re.sub(r"^(?:\.\.?/)+", "", request.lower())
                wanted_base = re.sub(r"\.[a-z0-9]+$", "", wanted)
                if specifier == wanted or specifier.endswith("/" + wanted) or any(
                    base == wanted_base or base.endswith("/" + wanted_base)
                    for base in (re.sub(r"\.[a-z0-9]+$", "", target.lower()) for target in statement["targets"])
                ):
                    resolved_requests[request] = statement["targets"][0] if statement["targets"] else statement["specifier"]
                    unresolved.remove(request)
                    statement["requested"] = True
            if statement.get("requested") or any(target in actual_paths for target in statement["targets"]) or \
                    specifier_named_in_question(query, statement["specifier"], language=provenance.language_of(path)):
                statement["requested"] = True
                # A named package ("from httpcore") has no definition here to
                # show, so it does not stand in for the file's other imports.
                named_module = named_module or statement["kind"] != "package"

        def want(priority: int, statement: Dict, imported: str, member: str | None = None, rank: int = 0,
                 local: str | None = None, wide: bool = False) -> None:
            if statement["kind"] == "local":
                target, how = _binding_targets(statement, imported, statement["targets"])
                name = member if how == "module" and member else (None if how in {"default", "module"} else imported)
                if how == "default" and member:
                    how, name = "member", member
                python_module = bool(target) and target.endswith((".py", ".pyi")) and (
                    imported != "*" or statement["text"].startswith("import "))
                if how == "module" and not member and local and python_module:
                    # ``from . import types`` / ``import click.types as t``:
                    # the module's names this file uses (``types.ParamType``).
                    how, wide = "module_members", wide or priority < 2
                elif how == "module" and not member and imported == "*":
                    how = "star"
                if target and (name or how in {"default", "star", "module_members"}):
                    plan.append({"priority": priority, "rank": rank, "order": len(plan), "statement": statement,
                                 "target": target, "name": name, "how": how, "local": local, "wide": wide,
                                 "requested": bool(statement.get("requested")) and priority == 0})
            elif statement.get("dependency"):
                entry = externals.setdefault(statement["dependency"]["name"], {
                    "dependency": statement["dependency"], "sites": [], "priority": priority,
                })
                entry["priority"] = min(entry["priority"], priority)
                if all(item is not statement for _, item in entry["sites"]):
                    entry["sites"].append((path, statement))

        # ``from .asgi import *`` / ``export * from './x'`` binds the names
        # the target exports (its ``__all__``, its ``export`` declarations):
        # read them, so a name or group the question asks about is found.
        stars = [statement for statement in statements if statement["kind"] == "local" and statement["targets"]
                 and any(local == "*" for local, _ in statement["bindings"])][:STAR_SEARCH_TARGETS]
        star_files = await helper.read([statement["targets"][0] for statement in stars]) if stars else {}
        for statement in stars:
            target_lines = star_files.get(statement["targets"][0]) or {}
            statement["star_names"] = _exported_names(statement["targets"][0], target_lines)[:40]
            statement["star_exports"] = _star_exports(statement["targets"][0], target_lines)
            for name in statement["star_names"]:
                bindings.setdefault(name, (statement, name))
        # The question's words that are code names of this file, and the
        # group of imported names it asks about ("the error classes").
        local_names, _ = _binding_names(path, statements)
        local_names |= {name for statement in stars for name in statement["star_names"]}
        declared_names = _declared_names(lines, path)
        tokens = _question_tokens(query, local_names | declared_names)
        group = _file_group(query, local_names, declared_names)
        helper.tokens |= tokens
        helper.group = helper.group or group
        # 1. Names the question uses that this file imports ("Flask", "Command",
        # "requests.get"), and the imports whose module the question names
        # (the first name of each such module first, so a question about
        # ``../utils`` sees one helper of every utils module). Then names the
        # question describes ("connection pool manager": ``PoolManager``).
        group_kind_wants_types = bool(group) and group["kind"] in _CLASS_KINDS
        for statement in statements:
            # A package named like the question's word ("Accept headers":
            # ``accepts``) is what the question is about.
            package_named = statement["kind"] == "package" and bool(statement.get("package")) and name_matches_concepts(
                str(statement["package"]).rsplit("/", 1)[-1], helper.concepts, single_word=True)
            # Names a star import brings in: those the question names or
            # groups (the star statement itself, when asked about, shows
            # the target's ``__all__``).
            for name in statement.get("star_names") or []:
                score = group_match_score(name, group)
                if name in tokens:
                    want(0, statement, name, local=name)
                elif score and (not group_kind_wants_types or _type_like(name)):
                    want(1, statement, name, rank=-score, local=name, wide=True)
            for position, (local, imported) in enumerate(statement["bindings"]):
                name = local if local not in {"default", "*"} else imported
                score = group_match_score(name, group)
                # ``from urllib3.exceptions import ProxyError as _ProxyError``
                # is the ``ProxyError`` the question asks about too.
                if local in tokens or imported in tokens and imported not in {"default", "*", ""} \
                        or statement.get("requested"):
                    want(0, statement, imported, rank=position if statement.get("requested") else 0, local=local)
                elif score and statement["kind"] == "local" and (
                        not group_kind_wants_types or _type_like(name)
                        or _binding_targets(statement, imported, statement["targets"])[1] == "module"):
                    # "the error classes it exports": every ``*Error`` it
                    # re-exports, best matches first.
                    want(1, statement, imported, rank=-score, local=local, wide=True)
                elif package_named or any(name_matches_concepts(name, helper.concepts, single_word=helper.provenance_shape)
                                          for name in {local, imported} if name not in {"default", "*", ""}):
                    want(1, statement, imported, local=local)
            if statement.get("requested") and not statement["bindings"]:
                want(0, statement, "default")
        # 2. Imports used inside a declaration the question names ("what does
        # request() call?": ``sessions.Session()``) or describes ("imports
        # something to build URLs": ``url_for``), calls first.
        from retrieval.code_search import file_outline

        declared = [entry for entry in file_outline("\n".join(_file_list(lines)), path) if entry["name"] in tokens]
        described = any(item["priority"] == 1 and item["statement"]["path"] == path for item in plan) or any(
            entry["priority"] == 1 and any(site == path for site, _ in entry["sites"]) for entry in externals.values())
        if not declared and helper.provenance_shape and not described:
            # Only when no import is itself what the question describes.
            declared = [entry for entry in file_outline("\n".join(_file_list(lines)), path)
                        if name_matches_concepts(entry["name"], helper.concepts, single_word=True)]
        calls_only = bool(CALL_QUESTION_PATTERN.search(query))
        for entry in declared[:2]:
            for local, member, called in _uses_in_lines(lines, entry["line"] + 1, entry["end_line"], bindings):
                if called or not calls_only:
                    statement, imported = bindings[local]
                    want(1, statement, imported, member)
        # A name the question uses that the file assigns from an import
        # (``exports.json = bodyParser.json``, ``get = api.get``): the code
        # is that import's, so it is followed like an imported name.
        for token in sorted(tokens - set(bindings)):
            number = _value_assignment_line(lines, token)
            if number is None:
                continue
            for local, member, _ in _uses_in_lines(lines, number, number, bindings):
                if local != token:
                    statement, imported = bindings[local]
                    want(0, statement, imported, member, local=local)
                    break
        # 3. "What does X load?", or an entry file that is mostly imports:
        # everything it imports, unless the question named the module.
        if (listed or _is_thin_entry(lines, statements)) and not named_module:
            for statement in statements:
                # "What does index.ts export?": its re-exports first. Imports
                # of named values come before a whole module (``from . import
                # utils``) and type-only imports, which name no runtime code.
                rank = 0 if exports_first and statement["reexport"] else 1 if exports_first else 0
                indirect = bool(re.match(r"(?:import|export)\s+type\b", statement["text"])) or bool(
                    statement["kind"] == "local" and statement["bindings"]
                    and _binding_targets(statement, statement["bindings"][0][1], statement["targets"])[1] == "module")
                rank = rank * 2 + int(indirect)
                if statement["bindings"]:
                    want(2, statement, statement["bindings"][0][1], rank=rank, local=statement["bindings"][0][0])
                else:
                    want(2, statement, "default", rank=rank)
    # "Error classes": ``KyError`` (an error) rather than ``BeforeErrorHook``
    # (a hook about errors) when names ending in the group's word exist.
    grouped = [item for item in plan if item.get("wide") and item["how"] != "module_members" and item["priority"] == 1]
    if any(-item["rank"] >= 3 for item in grouped):
        dropped = {id(item) for item in grouped if -item["rank"] < 3}
        plan = [item for item in plan if id(item) not in dropped]
    if resolved_requests:
        evidence_plan["missing_files"] = [path for path in evidence_plan.get("missing_files") or [] if path in unresolved]
        if not evidence_plan["missing_files"]:
            evidence_plan.pop("missing_files", None)
        evidence_plan["requested_imports"] = resolved_requests
    best = min([item["priority"] for item in plan] + [entry["priority"] for entry in externals.values()] + [2])
    if best < 2 and not whole_file:
        # Specific names were found: everything else stays in the import map
        # only, except, when the question is about the file's imports as a
        # list ("which of its imports are packages"), the manifest lines of
        # the packages among them.
        plan = [item for item in plan if item["priority"] < 2]
        if not listed:
            externals = {name: entry for name, entry in externals.items() if entry["priority"] < 2}

    chosen: list[dict] = []
    seen_keys: set[tuple] = set()
    for item in sorted(plan, key=lambda entry: (entry["priority"], entry.get("rank", 0), entry["order"])):
        key = (item["target"], item["name"], item["how"])
        if key not in seen_keys:
            seen_keys.add(key)
            chosen.append(item)
    # A question naming a module that several imports share (``../utils``)
    # gets one short definition of each, up to a bound.
    named_modules = len({id(item["statement"]) for item in chosen if item["priority"] == 0 and item.get("rank", 0) == 0
                         and item["statement"].get("requested")})
    chosen = chosen[: MULTI_NAME_DEFINITION_SECTIONS * 2]
    manifests = list(dict.fromkeys(entry["dependency"]["manifest_path"] for entry in externals.values()))
    files = await helper.read([*(item["target"] for item in chosen), *manifests]) if (chosen or manifests) else {}
    # ``from ._api import *``: what it brings in is the target's ``__all__``
    # when it has one, shown with its lines (never "every public name").
    star_windows: list[Dict] = []
    for item in chosen:
        statement = item["statement"]
        if item["how"] != "star" or statement.get("_all_shown"):
            continue
        statement["_all_shown"] = True
        info = statement.get("star_exports") or _star_exports(item["target"], files.get(item["target"]) or {})
        statement["star_exports"] = info
        if info["source"] == "__all__" and len(star_windows) < 2:
            window = _evidence_window(
                item["target"], files.get(item["target"]) or {}, info["first_line"], info["last_line"], language=None,
                label="__all__", method="imported_definition", evidence_plan=evidence_plan,
                reason=(f"Imported definition: `__all__` of {item['target']}, the {len(info['names'])} names "
                        f"`{statement['text']}` at {statement['path']}:{statement['first_line']} brings in"),
            )
            if window:
                window["_relevance_score"] = 1.5
                star_windows.append(window)
    chosen = _expand_star_imports(chosen, files, helper.tokens)
    chosen = _expand_module_members(chosen, files, named_lines, helper.group, helper.tokens)
    chosen = _expand_group_by_bases(chosen, files, helper.group)
    # Names the question writes as code (`compileTrust`, FLAG_NEEDS_VALUE)
    # come before the members of a module import or a group, and each gets
    # a window even past the usual bound.
    explicit = set(_code_written_names(query))
    chosen.sort(key=lambda item: item.get("name") not in explicit)
    explicit_found = {(item["target"], item["name"]) for item in chosen if item.get("name") in explicit}
    # A group of names ("the error classes it exports"), the members of a
    # module import, or every name of the one or two modules the question
    # names (``from .exceptions import (...)``) each get a short window.
    wide = {(item["target"], item["name"]) for item in chosen if item.get("wide")}
    requested = {(item["target"], item["name"]) for item in chosen if item.get("requested")}
    if len({target for target, _ in requested}) <= 2:
        wide |= requested
    section_cap = min(max(IMPORTED_DEFINITION_SECTIONS, named_modules), NAMED_MODULE_DEFINITION_SECTIONS)
    section_cap = min(max(section_cap, len(wide), len(explicit_found)), MULTI_NAME_DEFINITION_SECTIONS)
    window_lines = (IMPORTED_DEFINITION_LINES if section_cap <= IMPORTED_DEFINITION_SECTIONS
                    else NAMED_MODULE_DEFINITION_LINES if section_cap <= NAMED_MODULE_DEFINITION_SECTIONS
                    else MULTI_NAME_DEFINITION_LINES)

    candidates: list[Dict] = []
    hop_windows: list[Dict] = []
    reached: dict[int, list[str]] = {}
    shown: set[tuple[str, int]] = set()
    partial: list[str] = []
    for item in chosen:
        statement, target, name = item["statement"], item["target"], item["name"]
        target_lines = files.get(target) or (await helper.read([target])).get(target) or {}
        if not target_lines:
            continue
        # The one definition the question asks for is shown whole when it
        # is not long (a 95-line function, not its first 40 lines).
        whole = (WHOLE_DECLARATION_LINES if not candidates and item["priority"] == 0
                 and section_cap <= IMPORTED_DEFINITION_SECTIONS else 0)
        hop_count = len(helper.hops)
        found = await _imported_definition(helper, target, target_lines, name, item["how"], limit=window_lines,
                                           whole=whole)
        if not found:
            continue
        defined_in, line, last, label, detail = found
        hops = helper.hops[hop_count:]
        defined_lines = files.get(defined_in) or (await helper.read([defined_in])).get(defined_in) or {}
        files.setdefault(defined_in, defined_lines)
        extent = _declaration_extent(defined_lines, line) if defined_lines else last
        cut = extent > last
        notes = reached.setdefault(id(statement), [])
        note = f"{label} at {defined_in}:{line}" + (f"-{last}" if last > line else "") + (
            f" (partial: the declaration runs to line {extent})" if cut else "") + (
            " (via " + ", ".join(f"{hop['path']}:{hop['first_line']}" for hop in reversed(hops)) + ", which only "
            "re-exports it)" if hops else "")
        for hop in reversed(hops):
            # The forwarding line itself (``index.js:11``), so the answer can
            # cite each step from the import to the declaration.
            if len(hop_windows) < REEXPORT_EXTRA_HOPS + 1 and not any(
                    _covers_line(chunk, hop["path"], hop["first_line"]) for chunk in [*covered, *hop_windows]):
                hop_lines = files.get(hop["path"]) or (await helper.read([hop["path"]])).get(hop["path"]) or {}
                hop_window = _evidence_window(
                    hop["path"], hop_lines, hop["first_line"], hop["last_line"], language=None, label=None,
                    method="imported_definition", evidence_plan=evidence_plan,
                    reason=(f"Re-export followed: {hop['path']}:{hop['first_line']} only forwards "
                            f"`{statement['specifier']}` (loaded by {statement['path']}:{statement['first_line']}) "
                            f"to {hop['to']}"))
                if hop_window:
                    hop_window["_relevance_score"] = 1.5
                    hop_windows.append(hop_window)
        if note not in notes:
            notes.append(note)
        if (defined_in, line) in shown or any(_covers_line(chunk, defined_in, line) for chunk in covered):
            continue
        if item.get("via_module"):
            # ``from . import types`` imports the module, not the name.
            detail += f"; the module is imported, and {statement['path']} uses it as `{item['via_module']}.{name}`"
        if cut:
            detail += f"; partial: lines {line}-{last} of the declaration's {line}-{extent}"
        reason = (f"Imported definition: {label}, loaded by {statement['path']}:{statement['first_line']} "
                  f"(`{statement['specifier']}`){detail}")
        window = _evidence_window(defined_in, defined_lines, line, last, language=None, label=name,
                                  method="imported_definition", reason=reason, evidence_plan=evidence_plan)
        if window:
            window["_relevance_score"] = 1.5
            if cut:
                window["_declaration_span"] = [line, extent]
            asked = bool(item.get("wide") or item.get("requested") or item["priority"] == 0)
            window["_notes"] = [(id(statement), note, f"{label} at {defined_in}:{line}", name or label, asked)]
            candidates.append(window)
            shown.add((defined_in, line))
    if section_cap > IMPORTED_DEFINITION_SECTIONS:
        # Many short definitions: touching ones share a window.
        candidates = _merge_adjacent_windows(candidates, files, window_lines * 5)
    windows = candidates[:section_cap]
    # Names over the section bound keep their declaration line in the import
    # map, and the answer is told how many have no window.
    omitted: list[str] = []
    for window in candidates[section_cap:]:
        for statement_id, note, bare, name, asked in window.pop("_notes", []):
            notes = reached.get(statement_id) or []
            if note not in notes:
                continue
            if asked:
                notes[notes.index(note)] = f"{bare} (no definition window: over the bound)"
                omitted.append(name)
            else:
                # Not asked about: as if not followed.
                notes.remove(note)
    for statement_id in [key for key, notes in reached.items() if not notes]:
        reached.pop(statement_id)
    for window in windows:
        window.pop("_notes", None)
        span = window.get("_declaration_span")
        if span:
            partial.append(f"{window['file_path']}:L{window['start_line']}-L{window['end_line']} of L{span[0]}-L{span[1]}")
    if partial:
        evidence_plan["partial_declarations"] = partial[:6]

    # A package the question names that the named file does not import
    # itself ("is httpcore part of this repo?" about a file whose star
    # imports reach the module importing it): its manifest line, when a
    # file followed here imports it or the question writes it as code.
    await _named_package_sites(helper, query, paths, {**named_lines, **files}, externals)
    missing_manifests = [entry["dependency"]["manifest_path"] for entry in externals.values()
                         if entry["dependency"]["manifest_path"] not in files]
    if missing_manifests:
        files.update(await helper.read(missing_manifests))
    manifest_windows = _manifest_windows(externals, files, evidence_plan)
    # Import lines the shown sections of the named file do not include.
    import_windows: list[Dict] = []
    followed = [item["statement"] for item in chosen if id(item["statement"]) in reached] + [
        statement for entry in sorted(externals.values(), key=lambda entry: entry["priority"])
        for _, statement in entry["sites"][:1]
    ]
    done: set[int] = set()
    for statement in followed:
        if len(import_windows) >= 2 or id(statement) in done:
            continue
        done.add(id(statement))
        if any(_covers_line(chunk, statement["path"], statement["first_line"]) for chunk in covered):
            continue
        window = _evidence_window(statement["path"], named_lines.get(statement["path"]) or {}, statement["first_line"],
                                  statement["last_line"], language=None, label=None, method="requested_file",
                                  reason="Explicit file path requested in the question; the import statement followed",
                                  evidence_plan=evidence_plan)
        if window:
            import_windows.append(window)
    import_windows.extend(_module_use_windows(chosen, named_lines, covered, helper.tokens, evidence_plan))
    note_external_packages(evidence_plan, [
        entry["dependency"] for entry in sorted(externals.values(), key=lambda entry: entry["priority"])
    ])
    followed_ids = {id(item["statement"]) for item in chosen} | {
        id(statement) for entry in externals.values() for _, statement in entry["sites"]
    }
    # ``require(mod)``: imports whose module is computed at run time have
    # no graph edge, and are listed as such rather than left out.
    dynamic_by_path = {path: provenance.dynamic_imports(path, _numbered(named_lines.get(path) or {})) for path in sources}
    import_map = _import_map(sources, statements_by_path, reached, resolved_requests, evidence_plan, followed_ids,
                             omitted=omitted, dynamic_by_path=dynamic_by_path, own_exports=own_exports)
    base_count = _base_class_count(chosen, files)
    if import_map and base_count:
        import_map["content"] = f"{import_map['content']}\n{base_count}"
    return [*import_windows, *star_windows, *hop_windows, *windows, *manifest_windows,
            *([import_map] if import_map else [])]


async def _named_package_sites(helper: "_ImportFollowing", query: str, named: list[str],
                               files: dict[str, dict[int, str]], externals: dict[str, dict]) -> None:
    """Add to ``externals`` each declared package the question names by its
    exact name that a file read here (the named files and the files their
    imports reached) imports, or that the question writes as code."""
    from retrieval import provenance

    index = helper.index or {}
    words = {token.lower(): token for token in re.findall(r"[A-Za-z_@][\w@/.-]*[\w]", _without_file_paths(query))}
    code = {name.lower() for name in _code_written_names(query)}
    wanted: dict[str, tuple[str, str]] = {}
    for word in words:
        for ecosystem in ("python", "npm"):
            if word in (index.get(ecosystem) or {}) and not any(
                    entry["dependency"]["name"].lower() == word for entry in externals.values()):
                wanted[word] = (ecosystem, word)
    if not wanted:
        return
    for path in [*named, *(path for path in files if path not in named)]:
        language = provenance.language_of(path)
        if not language or not wanted:
            continue
        for statement in provenance.import_statements(path, _numbered(files.get(path) or {})):
            kind, package = provenance.classify_specifier(path, statement["specifier"])
            key = str(package or "").lower()
            if kind != "package" or key not in wanted:
                continue
            ecosystem = "npm" if language == "js" else "python"
            dependency = provenance.declared_package(index, ecosystem, key, path)
            if dependency:
                statement["path"] = path
                externals[dependency["name"]] = {"dependency": dependency, "sites": [(path, statement)], "priority": 0}
                wanted.pop(key, None)
    for word, (ecosystem, key) in wanted.items():
        if word in code:
            dependency = provenance.declared_package(index, ecosystem, key, named[0] if named else None)
            if dependency:
                externals[dependency["name"]] = {"dependency": dependency, "sites": [], "priority": 0}


_PY_ALL = re.compile(r"^__all__\s*(?::[^=]+)?=\s*[\[(]")
_JS_EXPORTED = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(?:function\*?|class|const|let|var|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
)


def _exported_names(path: str, lines: dict[int, str]) -> list[str]:
    """What ``from x import *`` / ``export * from 'x'`` brings in: ``__all__``
    of a Python module, the ``export`` declarations of a JavaScript one."""
    names: list[str] = []
    if path.endswith((".py", ".pyi")):
        found = python_all_declaration(lines)
        names = found[2] if found else []
    else:
        names = [match.group(1) for number in sorted(lines) if (match := _JS_EXPORTED.match(lines[number]))]
    return list(dict.fromkeys(names))


def python_all_declaration(lines: dict[int, str]) -> tuple[int, int, list[str]] | None:
    """``(first line, last line, names)`` of a Python module's ``__all__``."""
    numbers = sorted(lines)
    for position, number in enumerate(numbers):
        if _PY_ALL.match(lines[number]):
            text, last = "", number
            for following in numbers[position:position + 200]:
                text += lines[following]
                last = following
                if re.search(r"[\])]", lines[following]):
                    break
            return number, last, list(dict.fromkeys(re.findall(r"[\"']([A-Za-z_]\w*)[\"']", text)))
    return None


def _star_exports(target: str, lines: dict[int, str]) -> dict:
    """What ``from x import *`` / ``export * from 'x'`` brings in, from the
    target's own code: its ``__all__`` (with lines) when it has one."""
    if target.endswith((".py", ".pyi")):
        found = python_all_declaration(lines)
        if found:
            return {"target": target, "source": "__all__", "first_line": found[0], "last_line": found[1],
                    "names": found[2]}
        return {"target": target, "source": "public", "names": []}
    return {"target": target, "source": "exports", "names": _exported_names(target, lines)}


def star_import_note(specifier: str, stars: list[Dict]) -> str:
    """The import-count wording for star imports: the exact ``__all__`` names
    when the target has one, never "every public name" when it restricts them."""
    where = "L" + ", L".join(str(item["first_line"]) for item in stars)
    plural = "s" if len(stars) != 1 else ""
    info = next((item.get("star_exports") for item in stars if item.get("star_exports")), None)
    if info and info["source"] == "__all__":
        names = info["names"]
        return (f", plus exactly the {len(names)} names of `__all__` at {info['target']}:{info['first_line']}"
                + (f"-{info['last_line']}" if info["last_line"] > info["first_line"] else "")
                + f" through {len(stars)} star import{plural} ({where}): "
                + ", ".join(f"`{name}`" for name in names[:40]) + (" ..." if len(names) > 40 else "")
                + " (`__all__` restricts a star import to these names)")
    if info and info["source"] == "public":
        return (f", plus every top-level name of {info['target']} not starting with an underscore through "
                f"{len(stars)} star import{plural} ({where}); {info['target']} has no `__all__`")
    if info and info["source"] == "exports" and info["names"]:
        names = info["names"]
        return (f", plus the {len(names)} named exports of {info['target']} through {len(stars)} `export *` "
                f"statement{plural} ({where}): " + ", ".join(f"`{name}`" for name in names[:40])
                + (" ..." if len(names) > 40 else ""))
    return (f", plus the names `{specifier}` exports through {len(stars)} star import{plural} ({where}; "
            "the module's `__all__`, if it has one, decides which: not shown here)")


def _expand_star_imports(chosen: list[dict], files: dict[str, dict[int, str]], tokens: set[str]) -> list[dict]:
    """Replace a ``*`` import by the names it brings in (those the question uses first)."""
    expanded: list[dict] = []
    for item in chosen:
        if item["how"] != "star":
            expanded.append(item)
            continue
        names = _exported_names(item["target"], files.get(item["target"]) or {})
        names.sort(key=lambda name: name not in tokens)
        expanded.extend({**item, "name": name, "how": "member"} for name in names[:IMPORTED_DEFINITION_SECTIONS])
    return expanded


def _expand_module_members(chosen: list[dict], files: dict[str, dict[int, str]], named_lines: dict[str, dict[int, str]],
                           group: dict | None, tokens: set[str]) -> list[dict]:
    """Replace a module import (``from . import types``) by the module's
    names the importing file uses (``types.ParamType``), those the question
    names or describes first; a question about a group of classes keeps
    class-shaped names. Names the module declares that match the group join
    when the file uses fewer than three."""
    from retrieval.code_search import file_outline

    expanded: list[dict] = []
    for item in chosen:
        if item["how"] != "module_members":
            expanded.append(item)
            continue
        lines = named_lines.get(item["statement"]["path"]) or {}
        target_lines = files.get(item["target"]) or {}
        if not lines or not target_lines or not item.get("local"):
            continue
        uses = _uses_in_lines(lines, min(lines), max(lines), {item["local"]: (item["statement"], "")})
        members = [member for _, member, _ in uses if member]
        members = [member for member in dict.fromkeys(members) if _declaration_line(target_lines, member, item["target"])]
        if group and len(members) < 3:
            members.extend(entry["name"] for entry in file_outline("\n".join(_file_list(target_lines)), item["target"])
                           if group_match_score(entry["name"], group) and entry["name"] not in members
                           and "." not in entry["name"])
        wants_types = bool(group) and group["kind"] in _CLASS_KINDS
        if wants_types and any(_type_like(member) for member in members):
            members = [member for member in members if _type_like(member)]
        order = {member: position for position, member in enumerate(members)}
        members.sort(key=lambda member: (member not in tokens, -group_match_score(member, group), order[member]))
        # The whole-file list ("what does X import?") shows one name per
        # import, a module import included; asked-about modules show more.
        limit = MULTI_NAME_DEFINITION_SECTIONS if item.get("wide") else 1
        expanded.extend({**item, "name": member, "how": "member", "via_module": item["local"]}
                        for member in members[:limit])
    return expanded


MODULE_USE_WINDOWS = 2


def _module_use_windows(chosen: list[dict], named_lines: dict[str, dict[int, str]], covered: list[Dict],
                        tokens: set[str], evidence_plan: dict) -> list[Dict]:
    """The named file's lines that use a module import the question names
    (``termui.visible_prompt_func = visible_input`` for "which termui
    attributes get patched"), when its shown sections leave them out: what
    the file does with the module is what was asked, not only where the
    module's names are defined. At most MODULE_USE_WINDOWS small windows."""
    uses: dict[str, dict[int, list[str]]] = {}
    for item in chosen:
        local = item.get("via_module")
        if not local or local not in tokens:
            continue
        path = item["statement"]["path"]
        lines = named_lines.get(path) or {}
        pattern = re.compile(rf"(?<![\w$.]){re.escape(local)}\s*\.\s*({re.escape(item['name'])})(?![\w$])")
        for number, text in lines.items():
            if pattern.search(text) and not any(_covers_line(chunk, path, number) for chunk in covered):
                uses.setdefault(path, {}).setdefault(number, []).append(f"{local}.{item['name']}")
    windows: list[Dict] = []
    for path, found in uses.items():
        lines = named_lines.get(path) or {}
        # The longest runs of uses first: a block that swaps several names.
        groups = sorted(_group_lines(list(found), context=1), key=lambda group: (-len(group[2]), group[0]))
        for first, last, matched in groups[:MODULE_USE_WINDOWS - len(windows)]:
            names = list(dict.fromkeys(name for number in matched for name in found[number]))
            window = _evidence_window(
                path, lines, first, last, language=None, label=None, method="requested_file", evidence_plan=evidence_plan,
                reason="Explicit file path requested in the question; where it uses "
                       + ", ".join(f"`{name}`" for name in names[:6]) + f" ({_line_list(matched)})")
            if window:
                window["_reserve_budget"] = True
                windows.append(window)
    return windows


def _base_class_count(chosen: list[dict], files: dict[str, dict[int, str]]) -> str:
    """"Count: of the 6 imported names that are classes, 4 extend `KyError`
    (...); 2 extend `Error` (...)": the declared bases of the imported names
    that are classes, read from their declarations (shown or not), so an
    answer does not miscount which extend what."""
    bases: dict[str, list[str]] = {}
    seen: set[str] = set()
    for item in chosen:
        name, target = item.get("name"), item.get("target")
        lines = files.get(target) or {}
        if not name or name in seen or not lines:
            continue
        line = _declaration_line(lines, name, target)
        match = _CLASS_BASES.match(lines.get(line, "")) if line else None
        if not match or (match.group(1) or match.group(3)) != name:
            continue
        seen.add(name)
        parents = match.group(2) if match.group(1) else match.group(4)
        declared = [re.sub(r"[\[<].*$", "", part.strip().rsplit(".", 1)[-1])
                    for part in str(parents or "").split(",") if part.strip() and "=" not in part]
        bases.setdefault(", ".join(f"`{base}`" for base in declared if base), []).append(name)
    count = sum(len(names) for names in bases.values())
    if count < 2:
        return ""
    parts = [f"{len(names)} extend{'s' if len(names) == 1 else ''} {base} ({', '.join(names)})" if base
             else f"{len(names)} declare{'s' if len(names) == 1 else ''} no base class ({', '.join(names)})"
             for base, names in sorted(bases.items(), key=lambda item: (-len(item[1]), item[0]))]
    return f"Count: of the {count} imported names that are classes, " + "; ".join(parts) + "."


_CLASS_BASES = re.compile(
    r"^\s*class\s+([A-Za-z_]\w*)\s*\(([^)]*)\)"
    r"|^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)(?:\s*<[^>]*>)?\s+extends\s+"
    r"([A-Za-z_$][\w$.]*)"
)


def _expand_group_by_bases(chosen: list[dict], files: dict[str, dict[int, str]], group: dict | None) -> list[dict]:
    """Add the other names of a grouped import statement whose classes
    derive from a member of the group in the imported file: of "the
    exception classes" ``from .._exceptions import (ConnectError,
    ConnectTimeout, ...)`` imports, ``ConnectTimeout(TimeoutException)`` is
    one although its name does not say so."""
    if not group or group["kind"] not in _CLASS_KINDS:
        return chosen
    grouped = [item for item in chosen if item.get("wide") and item["how"] == "member" and item["priority"] == 1]
    have = {(item["target"], item["name"]) for item in chosen}
    added: dict[int, list[dict]] = {}
    for item in grouped:
        statement, target = item["statement"], item["target"]
        lines = files.get(target) or {}
        if not lines or id(statement) in added:
            continue
        bases: dict[str, list[str]] = {}
        for text in lines.values():
            match = _CLASS_BASES.match(text)
            if match:
                name = match.group(1) or match.group(3)
                parents = match.group(2) if match.group(1) else match.group(4)
                bases[name] = [part.strip().rsplit(".", 1)[-1] for part in str(parents or "").split(",") if part.strip()]
        members = {name for name in bases if group_match_score(name, group)}
        grown = True
        while grown:
            grown = False
            for name, parents in bases.items():
                if name not in members and any(parent in members for parent in parents):
                    members.add(name)
                    grown = True
        added[id(statement)] = []
        for local, imported in statement["bindings"]:
            if imported in members and (target, imported) not in have and \
                    _binding_targets(statement, imported, statement["targets"]) == (target, "member"):
                have.add((target, imported))
                added[id(statement)].append({**item, "name": imported, "local": local})
    if not any(added.values()):
        return chosen
    # In the statement's own order, right after the names already chosen from it.
    expanded: list[dict] = []
    for position, item in enumerate(chosen):
        expanded.append(item)
        statement = item["statement"]
        later = any(other["statement"] is statement for other in chosen[position + 1:])
        if not later and added.get(id(statement)):
            expanded.extend(added.pop(id(statement)))
    return expanded


def _merge_adjacent_windows(windows: list[Dict], files: dict[str, dict[int, str]], max_lines: int) -> list[Dict]:
    """Windows of one file that touch (``class ConnectTimeout`` right after
    ``class ConnectError``) become one window of at most ``max_lines``, so a
    group of short definitions fits the section bound. A partial window
    (a cut declaration) stays apart. A merged window takes the place of its
    first part, so the order of what the question asked for is kept."""
    position = {id(window): index for index, window in enumerate(windows)}
    by_file: dict[str, list[Dict]] = {}
    for window in windows:
        by_file.setdefault(window["file_path"], []).append(window)
    merged_by_file: dict[str, list[Dict]] = {}
    for path, group in by_file.items():
        lines = files.get(path) or {}
        result: list[Dict] = []
        for window in sorted(group, key=lambda item: item["start_line"]):
            previous = result[-1] if result else None
            if previous is not None and lines and not previous.get("_declaration_span") \
                    and not window.get("_declaration_span") and window["start_line"] - previous["end_line"] <= 3 \
                    and max(previous["end_line"], window["end_line"]) - previous["start_line"] + 1 <= max_lines \
                    and all(number in lines for number in range(previous["start_line"], window["end_line"] + 1)):
                last = max(previous["end_line"], window["end_line"])
                previous["content"] = "\n".join(lines[number] for number in range(previous["start_line"], last + 1))
                previous["end_line"] = last
                previous["id"] = f"imported_definition:{path}#L{previous['start_line']}-L{last}"
                previous["symbols"] = list(dict.fromkeys([*previous["symbols"], *window["symbols"]]))
                previous.setdefault("_merged", [dict(previous)]).append(window)
                position[id(previous)] = min(position[id(previous)], position[id(window)])
                previous["_notes"] = [*previous.get("_notes", []), *window.get("_notes", [])]
                continue
            result.append(window)
        merged_by_file[path] = result
    ordered: list[Dict] = []
    for item in sorted((item for group in merged_by_file.values() for item in group), key=lambda item: position[id(item)]):
        parts = item.pop("_merged", None)
        if parts:
            names = ", ".join(f"`{name}`" for name in item["symbols"])
            sites = list(dict.fromkeys(
                found.group(1) for part in parts
                for found in [re.search(r"loaded by (\S+:\d+ \(`[^`]+`\))", part["_retrieval_reasons"][0])] if found
            ))
            item["_retrieval_reasons"] = [f"Imported definitions of {len(parts)} names ({names})"
                                          + (f", loaded by {', '.join(sites)}" if sites else "")]
        ordered.append(item)
    return ordered


def _covers_line(chunk: Dict, path: str, line: int) -> bool:
    return (str(chunk.get("file_path")) == path and not chunk.get("_synthetic")
            and int(chunk.get("start_line") or 0) <= line <= int(chunk.get("end_line") or 0))


# A module that only forwards what it exports (``module.exports =
# require('./lib/express')``, ``export * from './x'``, an ``__init__.py`` that
# only imports) is followed this many more files to the real declaration.
REEXPORT_EXTRA_HOPS = 2
# At most this many ``export *`` / ``from .x import *`` targets are searched
# per forwarding file.
STAR_SEARCH_TARGETS = 12


async def _imported_definition(helper: _ImportFollowing, target: str, lines: dict[int, str], name: str | None,
                               how: str, *, limit: int = 0, whole: int = 0, hops: int = 0,
                               seen: set[str] | None = None) -> tuple[str, int, int, str, str] | None:
    """``(file, first line, last line, label, detail)`` of what an import loads.

    A default export shows the declaration of the exported name (or the
    export statement and the first member assigned to an exported object);
    a member shows its declaration. A target that only forwards it (a
    re-export, ``module.exports = require(...)``, a star import) is followed
    up to ``REEXPORT_EXTRA_HOPS`` more files, cycle-safe, and ``detail``
    says which files it went through ("via index.js:11").
    """
    from retrieval.code_search import line_declaration

    limit = limit or IMPORTED_DEFINITION_LINES
    seen = set(seen or ()) | {target}
    if how == "default":
        export = _default_export(lines)
        if not export:
            # ``module.exports = require('./lib/express')`` /
            # ``export {default} from './x'``: the default export is another file's.
            return await _forwarded_definition(helper, target, lines, None, "default", limit=limit, whole=whole,
                                               hops=hops, seen=seen)
        line, exported = export
        if exported:
            declared = _declaration_line(lines, exported, target)
            if declared and declared != line:
                return (target, declared, _declaration_end(lines, declared, limit, whole),
                        f"default export `{exported}`", f"; exported at {target}:{line}")
            if declared == line and (line_declaration(lines[line], target) or ("",))[0] == exported:
                # ``export default async function timeout(...) {``: the
                # export is the declaration, shown through its end.
                return target, line, _declaration_end(lines, line, limit, whole), f"default export `{exported}`", ""
            # ``var app = exports = module.exports = {}`` and the members
            # assigned to it after: the export plus the first member.
            member = next((number for number in sorted(lines) if number > line
                           and re.match(rf"^{re.escape(exported)}\.[A-Za-z_$][\w$]*\s*=", lines[number])), None)
            last = _declaration_end(lines, member, limit) if member else line
            return target, line, min(last, line + limit + 5), f"default export `{exported}`", ""
        return target, line, _declaration_end(lines, line, limit, whole), "default export", ""
    if not name:
        return None
    declared = _declaration_line(lines, name, target)
    if declared:
        return target, declared, _declaration_end(lines, declared, limit, whole), f"`{name}`", ""
    # ``from .app import Flask`` reached a package ``__init__`` that imports
    # it from the module that defines it: more hops.
    return await _forwarded_definition(helper, target, lines, name, how, limit=limit, whole=whole, hops=hops, seen=seen)


def _forwarding_statements(statements: list[Dict], name: str | None) -> tuple[list[Dict], list[Dict]]:
    """``(holders, forwards)`` of a file for ``name`` (None: its default
    export). Holders bind the name itself (``from .app import Flask``,
    ``export {x as name} from``); forwards hand on a whole module, which may
    hold it: ``export * from``, ``from .x import *``, ``module.exports =
    require(...)``."""
    if name is None:
        holders = [statement for statement in statements if statement.get("reexport")
                   and any(local == "default" for local, _ in statement["bindings"])]
        return holders, []
    holders = [statement for statement in statements if any(local == name for local, _ in statement["bindings"])]
    forwards = [statement for statement in statements if any(local == "*" for local, _ in statement["bindings"])
                or (statement.get("reexport") and any(local == "default" for local, _ in statement["bindings"]))]
    return holders, forwards


async def _forwarded_definition(helper: _ImportFollowing, target: str, lines: dict[int, str], name: str | None,
                                how: str, *, limit: int, whole: int, hops: int,
                                seen: set[str]) -> tuple[str, int, int, str, str] | None:
    """Where a name (or default export) that ``target`` only forwards is
    declared: through the import that binds it, else through the modules it
    forwards whole (``export *``, ``module.exports = require(...)``)."""
    from retrieval import provenance

    statements = provenance.import_statements(target, _numbered(lines))
    holders, forwards = _forwarding_statements(statements, name)
    if not holders and not forwards:
        return None
    # Past the hop limit only a name bound by an outside import (an alias,
    # below) is still answered here; nothing else needs the edges.
    if hops >= REEXPORT_EXTRA_HOPS and not (holders and name is not None):
        return None
    edges = (await helper.edges([target])).get(target, [])
    if holders:
        holder = holders[0]
        next_target = next(iter(_statement_targets(holder, edges, statements)), None)
        if name is not None and (not next_target or next_target == target):
            # ``from .compat import cookielib`` where compat.py has ``from http
            # import cookiejar as cookielib`` (or ``try: import simplejson as
            # json / except ImportError: import json``): the name is an alias
            # bound by an import of a module outside this repository. The
            # binding lines are its definition, with what they resolve to.
            return _alias_binding(helper, target, name, holders)
        candidates = [(holder, next_target)] if next_target else []
    else:
        candidates = [(statement, found) for statement in forwards[:STAR_SEARCH_TARGETS]
                      for found in _statement_targets(statement, edges, statements)[:1]]
    if hops >= REEXPORT_EXTRA_HOPS:
        return None
    for statement, next_target in candidates:
        if not next_target or next_target in seen:
            continue
        next_lines = (await helper.read([next_target])).get(next_target) or {}
        if not next_lines:
            continue
        if name is None or (statement in holders and any(
                local == name and imported == "default" for local, imported in statement["bindings"])):
            next_name, next_how = None, "default"
        else:
            # ``export {x as name} from``: ``x`` in the next file.
            next_name = next((imported for local, imported in statement["bindings"]
                              if local == name and imported not in {"*", "default", ""}), name)
            next_how = "member"
        found = await _imported_definition(helper, next_target, next_lines, next_name, next_how, limit=limit,
                                           whole=whole, hops=hops + 1, seen=seen | {next_target})
        if not found:
            continue
        defined_in, line, last, label, detail = found
        first, end = statement["first_line"], statement["last_line"]
        helper.hops.append({"path": target, "first_line": first, "last_line": end, "text": statement["text"],
                            "to": next_target})
        return defined_in, line, last, label, f", via {target}:{first} (`{statement['text']}`){detail}"
    return None


ALIAS_BINDING_SPAN = 15


def _bound_module(holder: Dict, name: str) -> str:
    """The module or attribute an import binds ``name`` to: ``http.cookiejar``
    for ``from http import cookiejar as cookielib``, ``simplejson`` for
    ``import simplejson as json``."""
    imported = next((imported for local, imported in holder["bindings"] if local == name), "")
    specifier = str(holder.get("specifier") or "")
    if holder["text"].startswith("from ") and imported not in {"", "*", "default"}:
        return f"{specifier}.{imported}" if not specifier.endswith(".") else f"{specifier}{imported}"
    return specifier


def _binding_origin(helper: "_ImportFollowing", target: str, holder: Dict) -> str:
    """Where an import outside this repository comes from, in words."""
    from retrieval import provenance

    kind, package = provenance.classify_specifier(target, holder["specifier"])
    if kind == "builtin":
        return "Python standard library" if provenance.language_of(target) == "python" else "Node.js built-in module"
    if kind == "package":
        ecosystem = "npm" if provenance.language_of(target) == "js" else "python"
        dependency = provenance.declared_package(helper.index or {}, ecosystem, package, target)
        if dependency:
            return f"external package {provenance.describe_package(dependency)}; its source is not in this repository"
        return f"package `{package}`, not declared in the manifests; its source is not in this repository"
    return "an import the graph does not resolve"


def _alias_binding(helper: "_ImportFollowing", target: str, name: str,
                   holders: list[Dict]) -> tuple[str, int, int, str, str] | None:
    """``name`` bound in ``target`` by one import, or by alternative imports
    (``try``/``except ImportError``, ``if``/``else``) close together."""
    near = [holder for holder in holders if holder["first_line"] - holders[0]["first_line"] <= ALIAS_BINDING_SPAN]
    first, last = near[0]["first_line"], max(holder["last_line"] for holder in near)
    parts = [f"L{holder['first_line']} `{holder['text']}` binds it to `{_bound_module(holder, name)}` "
             f"({_binding_origin(helper, target, holder)})" for holder in near]
    if len(near) == 1:
        origin = _binding_origin(helper, target, near[0]).split(";", 1)[0]
        label = f"`{name}` (an import alias of `{_bound_module(near[0], name)}`: {origin}, not a declaration)"
        detail = f"; bound by an import in {target}: {parts[0]}"
    else:
        label = f"`{name}` (an import alias bound by {len(near)} alternative imports, not a declaration)"
        detail = (f"; bound by {len(near)} alternative imports in {target} (which one runs depends on the "
                  f"surrounding try/except or if/else): " + "; ".join(parts))
    return target, first, last, label, detail


def _manifest_windows(externals: dict[str, dict], files: dict[str, dict[int, str]], evidence_plan: dict) -> list[Dict]:
    """Windows of the manifest lines that declare the packages in ``externals``."""
    from retrieval import provenance

    by_manifest: dict[str, list[dict]] = {}
    for entry in sorted(externals.values(), key=lambda item: (item["priority"], item["dependency"]["manifest_line"])):
        by_manifest.setdefault(entry["dependency"]["manifest_path"], []).append(entry)
    windows: list[Dict] = []
    for manifest, entries in by_manifest.items():
        lines = files.get(manifest) or {}
        if not lines:
            continue
        # The first (most relevant) package anchors the window; others join
        # it while the window stays short.
        anchor = entries[0]["dependency"]["manifest_line"]
        numbers = sorted({entry["dependency"]["manifest_line"] for entry in entries})
        first = last = anchor
        for number in numbers:
            if max(last, number) - min(first, number) < MANIFEST_WINDOW_SPAN:
                first, last = min(first, number), max(last, number)
        inside = [entry for entry in entries if first <= entry["dependency"]["manifest_line"] <= last]
        names = ", ".join(provenance.describe_package(entry["dependency"]) for entry in inside[:6])
        sites = ", ".join(dict.fromkeys(
            f"{path}:{statement['first_line']}" for entry in inside for path, statement in entry["sites"][:1]
        ))
        reason = f"External package declared in the manifest: {names}" + (f"; imported by {sites}" if sites else "")
        window = _evidence_window(manifest, lines, first, last, language=None, label=None,
                                  method="external_package", reason=reason, evidence_plan=evidence_plan)
        if window:
            windows.append(window)
        if len(windows) >= MANIFEST_WINDOWS:
            break
    return windows


def _import_where(path: str, statement: Dict, reached: dict[int, list[str]],
                  manifest_lines: dict[str, list[int]]) -> str:
    """Where one import statement's module comes from, for the import map."""
    from retrieval import provenance

    kind = statement.get("kind")
    if kind == "local":
        where = f"{', '.join(statement['targets'][:2])} in this repository"
        if reached.get(id(statement)):
            return where + "; " + ", ".join(reached[id(statement)][:MULTI_NAME_DEFINITION_SECTIONS + IMPORT_MAP_NAMES])
        return where + " (not followed)"
    if kind == "builtin":
        return "Node.js built-in module" if provenance.language_of(path) == "js" else "Python standard library"
    if kind == "package" and statement.get("dependency"):
        dependency = statement["dependency"]
        manifest_lines.setdefault(dependency["manifest_path"], []).append(int(dependency["manifest_line"]))
        return (f"external package {provenance.describe_package(dependency)}; "
                "its source is not in this repository")
    if kind == "package" and statement.get("workspace"):
        return (f"unresolved: workspace package {provenance.describe_package(statement['workspace'])} of this "
                "repository; the import graph did not resolve it to a file")
    if kind == "package" and statement.get("manifests_unavailable"):
        return f"package `{statement.get('package')}`; the manifests could not be read"
    if kind == "package":
        # An undeclared bare name may be local code the graph missed (an
        # alias such as ``src/utils``) or an undeclared dependency: never
        # "not in this repository".
        return (f"unresolved: `{statement.get('package')}` is not declared in the indexed manifests and the "
                "import graph did not resolve it to a file (it may be local code reached through an alias, "
                "or an undeclared dependency)")
    if kind == "alias":
        return "unresolved: a path alias, URL or virtual module the import graph did not resolve to an indexed file"
    return "unresolved: a relative path the import graph did not resolve to an indexed file"


def _line_ranges(statements: list[Dict]) -> str:
    """``L27-L34`` for adjacent statements, ``L24, L27-L28`` otherwise."""
    spans: list[list[int]] = []
    for statement in sorted(statements, key=lambda item: item["first_line"]):
        if spans and statement["first_line"] <= spans[-1][1] + 1:
            spans[-1][1] = max(spans[-1][1], statement["last_line"])
        else:
            spans.append([statement["first_line"], statement["last_line"]])
    return ", ".join(f"L{first}" + (f"-L{last}" if last > first else "") for first, last in spans)


def _module_summary(path: str, statements: list[Dict], dynamic: list[dict]) -> str:
    """One line naming every module a file imports, by where it comes from,
    so a list of the file's imports never stops at the map's line bound."""
    groups: dict[str, list[str]] = {"local": [], "package": [], "builtin": [], "unresolved": []}
    for statement in statements:
        kind = statement.get("kind")
        if kind == "local":
            names = statement["targets"][:1]
        elif kind == "package" and statement.get("dependency"):
            names, kind = [statement["dependency"]["name"]], "package"
        elif kind == "builtin":
            names = [statement["specifier"]]
        else:
            names, kind = [statement["specifier"]], "unresolved"
        groups[kind].extend(name for name in names if name not in groups[kind])
    labels = {"local": ("file", "files", " of this repository"), "package": ("external package", "external packages", ""),
              "builtin": ("built-in or standard library module", "built-in or standard library modules", ""),
              "unresolved": ("unresolved module", "unresolved modules", "")}
    parts = [f"{len(names)} {labels[kind][0 if len(names) == 1 else 1]}{labels[kind][2]} ({', '.join(names)})"
             for kind, names in groups.items() if names]
    if dynamic:
        parts.append(f"{len(dynamic)} dynamic import{'s' if len(dynamic) != 1 else ''} whose module is computed at run "
                     f"time ({', '.join('L' + str(item['line']) for item in dynamic)})")
    return (f"Every module {path} imports ({len(statements)} import statements): " + "; ".join(parts) + "."
            if parts else "")


def _import_map(paths: list[str], statements_by_path: dict[str, list[Dict]], reached: dict[int, list[str]],
                requested: dict[str, str], evidence_plan: dict, followed: set[int] | None = None, *,
                omitted: list[str] | None = None, dynamic_by_path: dict[str, list[dict]] | None = None,
                own_exports: dict[str, tuple[int, int, list[str]]] | None = None) -> Dict | None:
    """A generated listing of where each import of the named files comes from
    (never cited). The imports the question is about come first; adjacent
    statements of one module share a line; a summary names every module."""
    lines: list[str] = []
    for request, target in requested.items():
        lines.append(f"`{request}` in the question is the import specifier that resolves to {target}.")
    manifest_lines: dict[str, list[int]] = {}
    followed = followed or set()
    for path in paths:
        statements = statements_by_path.get(path) or []
        dynamic = (dynamic_by_path or {}).get(path) or []
        if not statements and not dynamic:
            continue
        lines.append(f"Imports of {path} (line: specifier -> where it comes from):")
        summary = _module_summary(path, statements, dynamic)
        if summary:
            lines.append(summary)
        lines.extend(_import_counts(path, statements, (own_exports or {}).get(path)))
        ordered = sorted(statements, key=lambda item: (not reached.get(id(item)), id(item) not in followed,
                                                       item["first_line"]))
        # Adjacent statements of one module with the same standing share a
        # line (``from .exceptions import Abort`` ... one per line).
        merged: list[list[Dict]] = []
        for statement in ordered:
            previous = merged[-1][-1] if merged else None
            if previous is not None and previous["specifier"] == statement["specifier"] \
                    and previous.get("kind") == statement.get("kind") and previous["reexport"] == statement["reexport"] \
                    and bool(reached.get(id(previous))) == bool(reached.get(id(statement))) \
                    and (id(previous) in followed) == (id(statement) in followed) \
                    and previous.get("targets") == statement.get("targets"):
                merged[-1].append(statement)
            else:
                merged.append([statement])
        for count, group in enumerate(merged):
            if count >= IMPORT_MAP_LINES:
                rest = merged[count:]
                lines.append(f"... and {sum(len(item) for item in rest)} more import statements, from: "
                             + ", ".join(dict.fromkeys(f"`{item[0]['specifier']}`" for item in rest)) + ".")
                break
            first = group[0]
            # Every name of an import the question is about; a few of the others.
            asked = any(id(statement) in followed or statement.get("requested") for statement in group)
            limit = IMPORT_MAP_NAMES if asked else 6
            bindings = list(dict.fromkeys(binding for statement in group for binding in statement["bindings"]))
            names = ", ".join(
                ("re-exported" if local == "default" else f"exported as {local}") if first["reexport"] and local != "*"
                else local if imported in {local, "default", "*", ""} else f"{imported} as {local}"
                for local, imported in bindings[:limit]
            ) + (f", and {len(bindings) - limit} more" if len(bindings) > limit else "")
            head = f"{_line_ranges(group)} `{first['specifier']}`" + (f" ({names})" if names else "")
            notes = [note for statement in group for note in reached.get(id(statement), [])]
            where = _import_where(path, first, {id(first): notes} if notes else {}, manifest_lines)
            lines.append(f"{head} -> {where}")
        for item in dynamic:
            lines.append(f"L{item['line']} `{item['text']}` -> dynamic import (target not resolvable statically)")
    if omitted:
        lines.append(f"{len(omitted)} of the names asked about have no definition window here (over the bound): "
                     + ", ".join(f"`{name}`" for name in omitted) + ". Their declaration lines above are not shown "
                     "lines: name them without a line number and say how many were left out.")
    if not lines:
        return None
    lines.append("An import marked (not followed) has no definition window here: cite its file only at lines a shown "
                 "window of that file contains; otherwise name the file without a line number, never with line 1 or a "
                 "guessed line.")
    # An answer may quote a specifier (`./core/Ky.js`): the reference check
    # resolves it to the file it imports instead of calling it invented.
    # ``./utils.js`` of two named files may be two different files: such a
    # specifier names neither for certain and is left out.
    specifiers: dict[str, str] = {}
    conflicting: set[str] = set()
    for statements in statements_by_path.values():
        for statement in statements:
            if statement.get("kind") == "local" and statement.get("targets"):
                key = re.sub(r"^\./", "", statement["specifier"])
                if specifiers.setdefault(key, statement["targets"][0]) != statement["targets"][0]:
                    conflicting.add(key)
    for key in conflicting:
        specifiers.pop(key, None)
    return {
        "_import_specifiers": specifiers,
        # ``source/utils/timeout.js``: a relative specifier joined to its
        # file's folder, the path an answer may write for the import.
        "_import_paths": import_specifier_paths(statements_by_path),
        # The manifest line of each package this map names is checked
        # evidence: citing `package.json:L35` for ``accepts`` is backed.
        "_evidence_lines": {path: sorted(set(numbers)) for path, numbers in manifest_lines.items()},
        "id": f"import-map:{','.join(paths)}",
        "file_path": paths[0],
        "start_line": 1,
        "end_line": len(lines),
        "language": "text",
        "symbols": [],
        "content": "\n".join(lines),
        "_synthetic": "import_map",
        "_retrieval_methods": ["import_map"],
        "_retrieval_reasons": ["Generated from the import statements, the import graph and the manifests"],
        "_evidence_plan": evidence_plan,
        "_relevance_score": 1.0,
    }


IMPORT_MAP_NAMES = 16


def import_specifier_paths(statements_by_path: dict[str, list[Dict]]) -> dict[str, str]:
    """``{joined path: resolved file}`` for the relative JavaScript imports
    of the named files (``../utils/timeout.js`` in source/core/Ky.ts gives
    ``source/utils/timeout.js`` -> source/utils/timeout.ts). A joined path
    that two imports resolve differently is left out."""
    paths: dict[str, str] = {}
    conflicting: set[str] = set()
    for path, statements in statements_by_path.items():
        for statement in statements:
            specifier = str(statement.get("specifier") or "")
            if statement.get("kind") != "local" or not statement.get("targets") or not specifier.startswith((".", "/")) \
                    or not path.endswith(tuple(_JS_SOURCE_SUFFIXES)):
                continue
            joined = posixpath.normpath(posixpath.join(posixpath.dirname(path), specifier)).lstrip("/")
            if joined.startswith("..") or joined == statement["targets"][0]:
                continue
            if paths.setdefault(joined, statement["targets"][0]) != statement["targets"][0]:
                conflicting.add(joined)
    for joined in conflicting:
        paths.pop(joined, None)
    return paths


_JS_SOURCE_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte")


def _import_counts(path: str, statements: list[Dict], own_all: tuple[int, int, list[str]] | None = None) -> list[str]:
    """Exact counts the answer can quote: the names imported from each module
    the question names, the names star imports bring in, the file's own
    ``__all__``, and what the file re-exports."""
    counts: list[str] = []
    if own_all:
        first, last, names = own_all
        counts.append(f"Count: the `__all__` of {path} (L{first}" + (f"-L{last}" if last > first else "")
                      + f") lists exactly {len(names)} name{'s' if len(names) != 1 else ''}: "
                      + ", ".join(f"`{name}`" for name in names[:40]) + (" ..." if len(names) > 40 else "") + ".")
    by_specifier: dict[str, list[Dict]] = {}
    for statement in statements:
        by_specifier.setdefault(statement["specifier"], []).append(statement)
    for specifier, group in by_specifier.items():
        group = [statement for statement in group if not statement["reexport"]]
        # ``from .exceptions import *`` is every public name of the module,
        # not a name called ``*``: counted as a statement of its own.
        stars = [statement for statement in group if any(local == "*" for local, _ in statement["bindings"])]
        names = list(dict.fromkeys(
            imported if imported not in {"default", "*", ""} else local
            for statement in group for local, imported in statement["bindings"] if local != "*"
        ))
        # A star import whose target's names were read is counted from them.
        asked = any(statement.get("requested") or statement.get("star_exports") for statement in group)
        if (names or stars) and asked:
            where = ", ".join(f"L{statement['first_line']}" + (f"-L{statement['last_line']}"
                              if statement["last_line"] > statement["first_line"] else "") for statement in group)
            star_note = star_import_note(specifier, stars) if stars else ""
            how_many = (f"exactly {len(names)} name{'s' if len(names) != 1 else ''}" if names or not stars
                        else "no name one by one")
            counts.append(f"Count: {path} imports {how_many} from "
                          f"`{specifier}` ({len(group)} statement{'s' if len(group) != 1 else ''} at {where})"
                          + (": " + ", ".join(f"`{name}`" for name in names[:24]) + (" ..." if len(names) > 24 else "")
                             if names else "") + star_note)
    reexports = [statement for statement in statements if statement["reexport"]]
    if reexports:
        names = [local for statement in reexports for local, _ in statement["bindings"] if local not in {"*"}]
        stars = sum(1 for statement in reexports for local, _ in statement["bindings"] if local == "*")
        # ``export type {A} from`` re-exports types only; the values are what callers can use at run time.
        type_only = {id(statement) for statement in reexports if re.match(r"export\s+type\b", statement["text"])}
        values = [local for statement in reexports if id(statement) not in type_only
                  for local, _ in statement["bindings"] if local != "*"]
        split = (f": {len(names) - len(values)} type-only names (`export type ... from`) and {len(values)} values ("
                 + ", ".join(f"`{name}`" for name in values[:24]) + (" ..." if len(values) > 24 else "") + ")"
                 ) if type_only else ""
        named = sum(1 for statement in reexports if any(local != "*" for local, _ in statement["bindings"]))
        counts.append(f"Count: {path} re-exports {len(names)} names from {named} `export ... from` statements"
                      + split + (f", plus everything of {stars} `export * from` statements" if stars else "") + ".")
    return counts[:8]


async def package_provenance_evidence(
    store,
    repo_id: str,
    query: str,
    evidence_plan: dict,
    *,
    missing_paths: list[str] | None = None,
    exclude_packages: set[str] | None = None,
    staging_prefix: str | None = None,
) -> list[Dict]:
    """Where a package-shaped request lives: an external dependency.

    A requested path that is not indexed (``lib/router/index.js``) is
    matched to a declared package by name (``router``), or by the name the
    repository re-exports it as (``exports.static = require('serve-static')``);
    such a package is recorded in the plan as one the evidence involves. A
    "where does routing live?" word that only resembles a package name
    (``routing`` ~ ``router``, but also ``requests`` ~ ``requests``) is a
    hint: the package's import lines and manifest line are shown with a note
    that it *may* be what the question means, and it is recorded as
    ``package_hints``, never as a fact. Returns nothing when no declared
    package matches.
    """
    from retrieval import provenance

    index = await provenance.dependency_index(store, repo_id, staging_prefix=staging_prefix)
    if not index.get("npm") and not index.get("python"):
        return []
    matches: dict[str, dict] = {}         # package -> {"dependency", "because": [..]}
    excluded = exclude_packages or set()

    def add(dependency: dict, because: str, *, hint: bool = False) -> None:
        if dependency["name"] in excluded:
            return
        entry = matches.setdefault(dependency["name"], {"dependency": dependency, "because": [], "hint": hint})
        entry["because"].append(because)
        entry["hint"] = entry["hint"] and hint

    by_path, sites = await provenance.packages_for_paths(
        store, repo_id, list(missing_paths or []), index=index, staging_prefix=staging_prefix,
    )
    for path, match in by_path.items():
        add(match["dependency"], f"`{path}` is not in this repository; " + (
            f"`{match['imported_as']}` is what {match['site']} re-exports from the external package"
            if match["matched"] == "import" else "its name matches the external package"
            if match["matched"] == "name" else "it is inside the installed external package"
        ))
    words = concept_words(query)
    if words:
        stems = {provenance.word_stem(word): word for word in words}
        for _, dependency in provenance.all_packages(index):
            word = stems.get(provenance.word_stem(dependency["name"].rsplit("/", 1)[-1]))
            if word and provenance.is_runtime_dependency(dependency):
                add(dependency, f"The question asks where {word} lives; the name of the declared external package",
                    hint=True)
    if matches:
        wanted = {(dependency["ecosystem"], name) for name, dependency in provenance.all_packages(index)
                  if dependency["name"] in matches}
        if not all(any(site["ecosystem"] == ecosystem and site["package"] == (name if ecosystem == "npm" else name.lower())
                       for site in sites) for ecosystem, name in wanted):
            sites = await provenance.package_import_sites(store, repo_id, sorted(wanted), staging_prefix=staging_prefix)
    if not matches:
        return []
    evidence: list[Dict] = []
    externals: dict[str, dict] = {}
    notes: list[str] = []
    for name, entry in sorted(matches.items(), key=lambda item: item[1]["hint"])[:2]:
        dependency = entry["dependency"]
        mine = [site for site in sites if site["package"] in {name, name.lower()} or
                provenance.declared_package(index, site["ecosystem"], site["package"]) == dependency]
        mine.sort(key=lambda site: (is_test_path(site["file_path"]) or is_doc_path(site["file_path"])
                                    or bool(re.search(r"(?:^|/)(?:examples?|benchmarks?|scripts?)/", site["file_path"])),
                                    site["file_path"].count("/"), site["file_path"], site["line"]))
        if entry["hint"] and not mine:
            # A look-alike name the repository never imports says nothing.
            continue
        for site in mine[:PACKAGE_IMPORT_WINDOWS]:
            window = window_chunk(site["row"], site["line"], site["last_line"])
            if window:
                evidence.append(_companion(
                    window, "external_package",
                    f"Imports the external package {provenance.describe_package(dependency)}", evidence_plan,
                ))
        externals[name] = {"dependency": dependency, "sites": [(site["file_path"], site) for site in mine[:1]],
                           "priority": 0, "hint": entry["hint"]}
        where = ", ".join(f"{site['file_path']}:{site['line']}" for site in mine[:4]) or "no indexed import line found"
        if entry["hint"]:
            notes.append(f"{entry['because'][0]} {provenance.describe_package(dependency)} resembles it; it is imported "
                         f"at: {where}. That package may or may not be what the question means (a name match, not "
                         "proof); if it is, that code is in the package, whose own source is not in this repository.")
        else:
            notes.append(f"{entry['because'][0]} {provenance.describe_package(dependency)}. "
                         f"Imported at: {where}. The package's own source is not in this repository.")
    if not externals:
        return []
    files = await indexed_manifests(store, repo_id, externals, staging_prefix)
    for window in _manifest_windows(
        {name: {**entry, "sites": [(path, {"first_line": site["line"]}) for path, site in entry["sites"]]}
         for name, entry in externals.items()},
        files, evidence_plan,
    ):
        evidence.append(window)
    note_external_packages(evidence_plan, [entry["dependency"] for entry in externals.values() if not entry["hint"]])
    hints = [provenance.package_reference(entry["dependency"]) for entry in externals.values() if entry["hint"]]
    known = {item.get("package") for item in evidence_plan.get("external_packages") or []}
    hints = [item for item in hints if item["package"] not in known]
    if hints:
        evidence_plan["package_hints"] = hints[:4]
    evidence.append({
        "id": "package-provenance:" + ",".join(externals),
        "file_path": ", ".join(missing_paths or []) or "the question",
        "start_line": 1,
        "end_line": len(notes),
        "language": "text",
        "symbols": [],
        "content": "\n".join(notes),
        "_evidence_lines": {
            manifest: sorted({int(entry["dependency"]["manifest_line"]) for entry in externals.values()
                              if not entry["hint"] and entry["dependency"]["manifest_path"] == manifest})
            for manifest in {entry["dependency"]["manifest_path"] for entry in externals.values() if not entry["hint"]}
        },
        "_synthetic": "package_provenance",
        "_retrieval_methods": ["external_package"],
        "_retrieval_reasons": ["Generated from the manifests and the import lines of the repository"],
        "_evidence_plan": evidence_plan,
        "_relevance_score": 1.0,
    })
    return evidence


def note_external_packages(evidence_plan: dict, dependencies: list[dict]) -> None:
    """Record external packages in the plan (the prompt and the client name them), once each."""
    from retrieval import provenance

    known = list(evidence_plan.get("external_packages") or [])
    for dependency in dependencies:
        reference = provenance.package_reference(dependency)
        if all(item.get("package") != reference["package"] for item in known):
            known.append(reference)
    if known:
        evidence_plan["external_packages"] = known[:8]


async def indexed_manifests(store, repo_id: str, externals: dict[str, dict], staging_prefix: str | None) -> dict[str, dict[int, str]]:
    from retrieval.code_search import indexed_file_lines

    paths = list(dict.fromkeys(entry["dependency"]["manifest_path"] for entry in externals.values()))
    return await indexed_file_lines(store, repo_id, paths, staging_prefix=staging_prefix) if paths else {}


async def _retrieve_context(
    store,
    repo_id: str,
    query: str,
    top_k: int,
    workflow: str,
    *,
    staging_prefix: str | None,
    retrieval_query: str | None,
    boost_paths: list[str] | None,
) -> List[Dict]:
    requested_paths = extract_requested_file_paths(query)
    include_overview = is_exploratory_repository_question(query, requested_paths)
    evidence_plan = build_evidence_plan(query, workflow)
    search_text = query
    if retrieval_query and retrieval_query.strip() and retrieval_query.strip() != query.strip():
        follow_up_terms = [term for term in search_terms(retrieval_query) if term not in evidence_plan["search_terms"]]
        if follow_up_terms:
            evidence_plan["search_terms"] = list(dict.fromkeys([*evidence_plan["search_terms"], *follow_up_terms]))[:20]
            evidence_plan["follow_up_terms"] = follow_up_terms[:8]
        search_text = retrieval_query
    include_overview_files = include_overview or question_requests_overview_files(query, requested_paths)
    evidence_plan["overview_files_allowed"] = include_overview_files
    changelog_allowed = bool(evidence_plan.get("changelog_allowed"))
    changelog_boost = changelog_allowed and bool(evidence_plan.get("changelog_boost"))
    editing_mode = workflow == "editing"
    issue_request = bool(evidence_plan.get("issue_reference"))
    previously_cited = {str(path) for path in (boost_paths or []) if path}

    # A named file is an exact request. Running broad semantic/keyword searches
    # here only adds latency because the final evidence contract already
    # discards those results. Returning an empty set when a real path is
    # absent is also safer than filling the answer with similarly-worded files.
    if requested_paths:
        # Editing needs the complete bounded set of chunks for the named file
        # so the model can form exact search/replace hunks. Normal questions
        # retain their small citation budget and latency, but rank the file's
        # sections by the question: the candidates are the sections that
        # contain its names and words, not the first sections of the file.
        per_file_limit = settings.editing_max_chunks_per_file if editing_mode else top_k
        focus = None if editing_mode else question_focus(query, requested_paths)
        candidate_limit = (
            max(per_file_limit * 3, NAMED_FILE_CANDIDATE_SECTIONS)
            if focus and (focus["names"] or focus["terms"]) else per_file_limit
        )
        # "flask's __init__.py" in a repository with ten of them: one file.
        requested_paths = await resolve_bare_file_names(store, repo_id, query, requested_paths, evidence_plan,
                                                        staging_prefix)
        rows = exclude_staged(
            await requested_files_chunks(store, repo_id, requested_paths, candidate_limit, staging_prefix, focus=focus),
            staging_prefix,
        )
        resolved = [
            path for path in requested_paths
            if any(_path_matches_request(str(row.get("file_path") or ""), path) for row in rows)
        ]
        unresolved = [path for path in requested_paths if path not in resolved]
        # A slash-less dotted word that is not an indexed file ("Next.js",
        # "Chart.js") is vocabulary, not a file request: continue with normal
        # hybrid retrieval for it. A path with folders stays an exact request.
        if not rows and all("/" not in path for path in unresolved):
            requested_paths = []
            evidence_plan["requested_files"] = []
            evidence_plan["ignored_file_like_terms"] = unresolved
            evidence_plan["query_scope"] = _plan_scope_without_paths(query)
        elif not rows:
            evidence_plan["missing_files"] = unresolved
            if editing_mode:
                return []
            # "routing lives in lib/router/index.js" names a path that is an
            # external package's job: show where the package is imported and
            # declared instead of nothing.
            try:
                provenance_rows = await package_provenance_evidence(
                    store, repo_id, query, evidence_plan, missing_paths=unresolved, staging_prefix=staging_prefix,
                )
            except Exception as error:
                logger.warning("Package provenance for missing files failed for %s (%s)", repo_id, type(error).__name__)
                provenance_rows = []
            if provenance_rows:
                return provenance_rows
            # No package explains the path ("httpx/_transports/http3.py"):
            # the real files of its nearest indexed folder, so the answer can
            # say the file is not there and what is.
            return await missing_path_listings(store, repo_id, unresolved, evidence_plan)
        else:
            if unresolved:
                evidence_plan["missing_files"] = unresolved
            requested_paths = resolved or requested_paths
    if requested_paths:
        actual_paths = list(dict.fromkeys(str(chunk.get("file_path") or "") for chunk in rows if chunk.get("file_path")))
        if not editing_mode:
            return await _named_file_evidence(
                store, repo_id, query, rows, actual_paths, evidence_plan, focus or question_focus(query, requested_paths),
                section_limit=per_file_limit * len(requested_paths), staging_prefix=staging_prefix,
            )
        if actual_paths:
            rows = exclude_staged(
                await complete_files_chunks(store, repo_id, actual_paths, settings.editing_max_chunks_per_file, staging_prefix=staging_prefix),
                staging_prefix,
            )
        requested_chunks = []
        for chunk in sorted(rows, key=lambda item: (item["file_path"], item["start_line"])):
            enriched = dict(chunk)
            enriched["_retrieval_methods"] = ["requested_file"]
            enriched["_retrieval_reasons"] = ["Explicit file path requested in the question"]
            enriched["_evidence_plan"] = evidence_plan
            enriched["_relevance_score"] = 2.0
            requested_chunks.append(enriched)

        # An issue body often names the primary file but describes a change
        # that depends on callers, imports, or tests. Add a small supporting
        # candidate pass for issue requests; normal explicit-file edits stay
        # exact-file-only and therefore remain fast and citation-precise.
        candidates = list(requested_chunks)
        if issue_request:
            # The named file is already authoritative. For issue support use
            # lexical matches from the pasted issue text rather than generic
            # path-family samples.
            support = await sparse_search(
                store, repo_id, query, limit=settings.editing_retrieval_top_k, plan=evidence_plan,
                staging_prefix=staging_prefix,
            )
            for chunk in support:
                path = str(chunk.get("file_path") or "")
                if not path or is_overview_file(path):
                    continue
                enriched = dict(chunk)
                enriched["_retrieval_methods"] = ["issue_support"]
                enriched["_retrieval_reasons"] = ["Supporting source matched the referenced issue"]
                enriched["_evidence_plan"] = evidence_plan
                enriched["_relevance_score"] = 1.0
                candidates.append(enriched)
        return await expand_editing_evidence(
            store, repo_id, candidates, actual_paths or requested_paths, issue_request=issue_request, staging_prefix=staging_prefix,
        )

    directory_candidates = [] if editing_mode else extract_directory_candidates(query)
    directory_task = asyncio.create_task(
        directory_listing_chunk(store, repo_id, directory_candidates[0])
    ) if directory_candidates else None
    identifiers = extract_question_identifiers(query)
    # Dotted names add their member, looked up with its owner: "Client.get"
    # finds ``def get`` under ``class Client``, "res.redirect" finds
    # ``res.redirect = function``.
    qualified = [] if editing_mode else extract_qualified_names(query)
    owners = {member: owner for owner, member in qualified}
    symbol_names = list(dict.fromkeys([*identifiers, *owners]))
    definition_question = bool(symbol_names) and bool(DEFINITION_QUESTION_PATTERN.search(query))
    lowered_query = query.lower()
    question_terms = [term for term in search_terms(query) if term in lowered_query]
    wants_tests = bool(evidence_plan.get("tests_requested")) and not evidence_plan.get("tests_excluded")

    # Issue text often mentions one subsystem while the actual fix also needs
    # tests, configuration, callers, or a dependency. Keep the bounded hybrid
    # retrieval set broad for an explicit issue reference.
    sparse_limit = 60 if staging_prefix else 40
    sparse_task = asyncio.create_task(
        sparse_search(
            store, repo_id, search_text, limit=sparse_limit, plan=evidence_plan,
            include_overview_files=include_overview_files, staging_prefix=staging_prefix,
            demote_auxiliary=not editing_mode and not issue_request, changelog_allowed=changelog_allowed,
        )
    )
    plan_hints = evidence_plan.get("path_hints", [])[:8]
    plan_task = asyncio.create_task(
        path_hint_chunks_batch(
            store, repo_id, plan_hints, include_overview_files=include_overview_files, terms=question_terms,
        )
    ) if plan_hints else None
    readme_task = (
        asyncio.create_task(store.fetch_all(
            "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks "
            "WHERE repo_id = ? AND lower(file_path) LIKE '%readme.md' ORDER BY start_line LIMIT 1", [repo_id]
        )) if include_overview else None
    )
    overview_task = (
        asyncio.create_task(store.fetch_all(
            "SELECT id, file_path, start_line, end_line, language, symbols, content FROM chunks "
            "WHERE repo_id = ? ORDER BY file_path, start_line LIMIT ?", [repo_id, settings.overview_retrieval_candidates]
        )) if include_overview else None
    )
    # "Where is X called/used?" also searches for the call sites of the
    # identifiers in the question (or, for a follow-up, in the earlier topic).
    # Two call sites per file, so "list every call site" can show a second
    # caller in the same large file.
    usage_names = (symbol_names or extract_question_identifiers(search_text))[:2] \
        if USAGE_QUESTION_PATTERN.search(query) and not editing_mode else []
    usage_task = asyncio.create_task(
        symbol_call_sites(store, repo_id, usage_names, limit=8, staging_prefix=staging_prefix, per_file=2)
    ) if usage_names else None
    symbol_task = asyncio.create_task(
        symbol_definition_chunks(
            store, repo_id, symbol_names, staging_prefix=staging_prefix, kinds=extract_question_symbol_kinds(query),
            owners=owners,
        )
    ) if symbol_names else None
    # "Which tests cover res.redirect?" pairs test files with the named code.
    tests_task = asyncio.create_task(
        paired_test_chunks(store, repo_id, [], symbol_names, qualified, limit=3, staging_prefix=staging_prefix)
    ) if wants_tests and symbol_names and not editing_mode else None
    # "How do I run the tests / what lint rules apply?" is answered by the
    # project's manifests and tool configuration at the repository root.
    tooling_task = asyncio.create_task(
        tooling_manifest_chunks(store, repo_id, staging_prefix=staging_prefix)
    ) if not editing_mode and TOOLING_QUESTION_PATTERN.search(query) else None
    # The query embedding is computed while keyword retrieval runs. A follow-up
    # embeds the expanded text so "where is that called?" keeps its topic. A
    # provider outage or a saturated limiter degrades to keyword + path
    # evidence within a short deadline instead of stalling the question.
    embedding_task = asyncio.create_task(asyncio.to_thread(embed_query, search_text))
    conventions_task = asyncio.create_task(
        declaration_conventions(store, repo_id)
    ) if question_terms and not editing_mode else None
    project_words_task = asyncio.create_task(
        project_name_words(store, repo_id)
    ) if question_terms and not editing_mode else None

    pending = [sparse_task]
    for task in (plan_task, readme_task, overview_task, symbol_task, usage_task, tests_task, tooling_task,
                 conventions_task, project_words_task):
        if task:
            pending.append(task)
    results = await asyncio.gather(*pending, return_exceptions=True)

    successful = []
    for result in results:
        if isinstance(result, Exception):
            logger.warning("A retrieval strategy failed for %s (%s)", repo_id, type(result).__name__)
            successful.append([])
        else:
            successful.append(result)
    cursor = 0
    sparse_chunks = successful[cursor]
    cursor += 1

    def take(task):
        nonlocal cursor
        if not task:
            return []
        value = successful[cursor]
        cursor += 1
        return value

    plan_results = take(plan_task)
    readme_chunks = take(readme_task)
    overview_chunks = take(overview_task)
    symbol_chunks = exclude_staged(take(symbol_task), staging_prefix)
    usage_chunks = exclude_staged(take(usage_task), staging_prefix)
    paired_tests = exclude_staged(take(tests_task), staging_prefix)
    tooling_chunks = exclude_staged(take(tooling_task), staging_prefix)
    conventions = take(conventions_task) or frozenset()
    project_words = take(project_words_task) or frozenset()
    plan_results = exclude_staged(plan_results, staging_prefix)
    # Question terms that no keyword result contains are probed against the
    # whole index (while the query embedding is still in flight). A term
    # with no match anywhere is reported so the answer cannot treat a false
    # premise ("publishes to RabbitMQ") as fact.
    if question_terms and not editing_mode:
        haystack = " ".join(
            f"{chunk.get('file_path') or ''} {chunk.get('content') or ''}".lower() for chunk in sparse_chunks
        )
        unmatched = [term for term in question_terms if term not in haystack and term_names_something(term, query)]
        if unmatched:
            try:
                absent_terms = await absent_question_terms(store, repo_id, unmatched)
            except Exception as error:
                logger.debug("Absent-term probe failed (%s)", type(error).__name__)
                absent_terms = []
            if absent_terms:
                evidence_plan["absent_terms"] = absent_terms

    query_embedding = None
    timeout = max(0.5, float(getattr(settings, "query_embedding_timeout_seconds", QUERY_EMBEDDING_TIMEOUT_SECONDS)))
    try:
        done, _ = await asyncio.wait({embedding_task}, timeout=timeout)
        if not done:
            # The worker thread cannot be cancelled; let it finish in the
            # background (its result warms the cache) and answer from keyword
            # evidence now.
            embedding_task.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
            evidence_plan["semantic_search"] = "timed_out"
            logger.warning("Query embedding exceeded %.1fs for %s; using keyword retrieval", timeout, repo_id)
        else:
            query_embedding = embedding_task.result()
    except (EmbeddingUnavailableError, ModelConfigurationError):
        evidence_plan["semantic_search"] = "unavailable"
        logger.warning("NVIDIA query embedding unavailable; falling back to keyword retrieval")
    except Exception as error:
        evidence_plan["semantic_search"] = "unavailable"
        logger.warning("Query embedding failed for %s (%s); using keyword retrieval", repo_id, type(error).__name__)

    semantic_file_ranks: dict[str, int] = {}
    dense_chunks: list[Dict] = []
    file_semantic_chunks: list[Dict] = []
    if query_embedding is not None:
        candidate_ids = [str(chunk.get("id")) for chunk in [*sparse_chunks[:60], *plan_results[:16]] if chunk.get("id")]
        dense_jobs = [
            semantic_file_search(store, repo_id, query_embedding, settings.file_vector_top_files),
            semantic_rerank_ids(store, repo_id, query_embedding, candidate_ids, 24),
        ]
        dense_results = await asyncio.gather(*dense_jobs, return_exceptions=True)
        file_hits = dense_results[0] if not isinstance(dense_results[0], Exception) else []
        dense_chunks = dense_results[1] if not isinstance(dense_results[1], Exception) else []
        rank = 0
        for hit in file_hits:
            path = str(hit.get("file_path") or "")
            if not path or path in semantic_file_ranks:
                continue
            if not include_overview_files and is_overview_file(path, changelog_allowed=changelog_allowed):
                continue
            semantic_file_ranks[path] = rank
            rank += 1
        semantic_paths = [*semantic_file_ranks, *[path for path in previously_cited if path not in semantic_file_ranks]]
        if semantic_paths:
            try:
                file_semantic_chunks = await semantic_chunks_in_files(
                    store, repo_id, query_embedding, semantic_paths, 24, staging_prefix=staging_prefix,
                )
            except Exception as error:
                logger.warning("Chunk-level semantic rerank failed for %s (%s)", repo_id, type(error).__name__)
        if not file_hits and not candidate_ids:
            # Legacy indexes without file vectors and no lexical candidate:
            # fall back to the bounded term-candidate semantic search.
            try:
                dense_chunks = await dense_search(
                    store, repo_id, query_embedding, include_overview_files=include_overview_files,
                    candidate_terms=[*evidence_plan.get("search_terms", []), *evidence_plan.get("path_hints", [])],
                )
            except Exception as error:
                logger.warning("Fallback semantic search failed for %s (%s)", repo_id, type(error).__name__)
        dense_chunks = exclude_staged(dense_chunks, staging_prefix)

    # Keep this guard in addition to the SQL predicates. It protects callers
    # that provide a compatibility/mock store and makes the citation contract
    # explicit at the final evidence boundary.
    if not include_overview_files:
        def kept(chunk: Dict) -> bool:
            return not is_overview_file(str(chunk.get("file_path", "")), changelog_allowed=changelog_allowed)

        dense_chunks = [chunk for chunk in dense_chunks if kept(chunk)]
        file_semantic_chunks = [chunk for chunk in file_semantic_chunks if kept(chunk)]
        sparse_chunks = [chunk for chunk in sparse_chunks if kept(chunk)]
        plan_results = [chunk for chunk in plan_results if kept(chunk)]

    # Path-hint SQL uses a LIKE pattern for portability. Confirm every hint on
    # path-token boundaries before it can become a citation, so ``api`` never
    # matches ``capillary.py``.
    plan_results = [
        chunk for chunk in plan_results
        if not chunk.get("matched_hint")
        or path_matches_hints(str(chunk.get("file_path", "")), [str(chunk["matched_hint"])])
    ]

    def annotate(chunk: Dict, method: str, reason: str) -> Dict:
        enriched = dict(chunk)
        enriched["_retrieval_methods"] = list(dict.fromkeys([*(enriched.get("_retrieval_methods") or []), method]))
        enriched["_retrieval_reasons"] = list(dict.fromkeys([*(enriched.get("_retrieval_reasons") or []), reason]))
        enriched["_evidence_plan"] = evidence_plan
        for transient in ("distance", "score", "matched_hint", "hint_rank", "hint_order"):
            enriched.pop(transient, None)
        return enriched

    scores: dict[str, float] = {}
    chunk_map: dict[str, Dict] = {}

    def vote(chunk: Dict, method: str, reason: str, value: float) -> None:
        chunk_id = chunk["id"]
        chunk_map[chunk_id] = annotate(chunk_map.get(chunk_id, chunk), method, reason)
        scores[chunk_id] = scores.get(chunk_id, 0.0) + value

    # A question about tests is answered by tests, however the docs match.
    noise_penalties = _path_noise_penalties(query, docs_dominant=not editing_mode and not wants_tests
                                            and docs_dominate_keywords(sparse_chunks))
    # A documentation section titled with the question's topic competes with
    # the code instead of being demoted as restated vocabulary.
    titled_docs = set() if editing_mode or wants_tests else {
        str(chunk.get("id")) for chunk in [*sparse_chunks, *dense_chunks]
        if heading_matches_question(chunk, question_terms)
    } | docs_only_term_sections(sparse_chunks, question_terms, query)

    def demoted(chunk_or_path) -> bool:
        if not isinstance(chunk_or_path, str) and str(chunk_or_path.get("id")) in titled_docs:
            return False
        path = chunk_or_path if isinstance(chunk_or_path, str) else str(chunk_or_path.get("file_path") or "")
        lowered = path.lower()
        return any(pattern.search(lowered) for pattern, _ in noise_penalties)

    def by_demotion(items: list) -> list:
        # Demoted evidence (tests, docs, locales, migrations) must not use up
        # the best ranks of a strategy: rank everything else first.
        return sorted(items, key=demoted)

    # Reciprocal-rank fusion, every term on the 1/(K + rank) scale.
    #
    # 1. Keyword: BM25 candidates re-ordered by their exact cosine distance
    #    (when an embedding exists). The cosine rerank only re-orders the
    #    keyword candidates and adds half a vote for agreement; it is not an
    #    independent full vote, which used to give every keyword hit twice the
    #    weight of a chunk found only by semantic search.
    sparse_chunks = by_demotion(sparse_chunks)
    dense_ranked = by_demotion(dense_chunks)
    rerank_position = {str(chunk.get("id")): index for index, chunk in enumerate(dense_ranked)}
    keyword_order = sorted(
        enumerate(sparse_chunks),
        key=lambda item: -(
            1.0 / (RRF_K + item[0] + 1)
            + (1.0 / (RRF_K + rerank_position[str(item[1].get("id"))] + 1) if str(item[1].get("id")) in rerank_position else 0.0)
        ),
    )
    for rank, (_, chunk) in enumerate(keyword_order):
        value = 1.0 / (RRF_K + rank + 1)
        position = rerank_position.get(str(chunk.get("id")))
        if position is not None:
            value += SEMANTIC_AGREEMENT_WEIGHT / (RRF_K + position + 1)
        vote(chunk, "keyword", "Keyword match in file path or source content", value)
    # Semantic matches among path-hint samples / legacy dense search that the
    # keyword pass did not return.
    sparse_ids = {str(chunk.get("id")) for chunk in sparse_chunks}
    for rank, chunk in enumerate(chunk for chunk in dense_ranked if str(chunk.get("id")) not in sparse_ids):
        vote(chunk, "semantic", "Semantic similarity to the question", 1.0 / (RRF_K + rank + 1))
    # 2. Chunk-level semantic search inside the semantically closest files.
    for rank, chunk in enumerate(by_demotion(file_semantic_chunks)):
        vote(chunk, "semantic", "Semantically closest code in the most relevant files", 1.0 / (RRF_K + rank + 1))
    # 3. Exact definitions of identifiers named in the question.
    for chunk in symbol_chunks:
        bonus = SYMBOL_DEFINITION_BONUS if definition_question else SYMBOL_MENTION_BONUS
        vote(chunk, "symbol_definition", f"Defines `{chunk.get('_defined_symbol')}`, named in the question", bonus)
        chunk_map[chunk["id"]].pop("_defined_symbol", None)
    # 3b. Call sites / references of the identifiers a usage question names.
    for rank, chunk in enumerate(by_demotion(usage_chunks)):
        vote(chunk, "symbol_usage", "References an identifier the question asks about", USAGE_WEIGHT / (RRF_K + rank + 1))
    # 4. Path-hint samples are alphabetical, so they only get a weak vote.
    for rank, chunk in enumerate(plan_results):
        matched_hint = str(chunk.get("matched_hint") or "path")
        vote(chunk, "workflow_target", f"Evidence-plan target matching the '{matched_hint}' path hint", PATH_SAMPLE_WEIGHT / (RRF_K + rank + 1))
    # 4b. Test files paired by name with the code a test question names.
    for chunk in paired_tests:
        vote(chunk, "paired_test", "Test file paired by name with code the question names", SYMBOL_MENTION_BONUS)
    # 4c. Root manifests and tool configuration for "how do I run/lint it?".
    for rank, chunk in enumerate(tooling_chunks):
        vote(chunk, "tooling_manifest", "Project manifest or tool configuration (scripts, test and lint setup)",
             TOOLING_WEIGHT / (RRF_K + rank + 1))
    file_ranks = {path: rank for rank, path in enumerate(by_demotion(list(semantic_file_ranks)))}
    # 4d. Code that declares a function or method a question word names
    #     ("where is retry implemented": ``#retryFromError()``), not only
    #     mentions the word: worth one top keyword vote per word, up to two.
    #     A word counts for the one candidate file that declares the most
    #     functions named for it (at least two): "retry" for Ky.ts with
    #     ``#retry``, ``#retryFromError``, ``#calculateRetryDelay``, not a
    #     file with one ``isRetryMarker``. A tie says nothing. One name made
    #     of two or more question words (``register_error_handler`` for
    #     "register an error handler") is specific on its own. Naming
    #     conventions (the repository's ``test_*``; get/set/is/handle) and
    #     the repository's own name ("request" in requests) are not topics,
    #     and at most DECLARED_SECTION_CAP sections are lifted, the most
    #     specific first.
    from retrieval import provenance

    convention_verbs = {provenance.word_stem(verb) for verb in NAMING_CONVENTION_VERBS}
    vote_terms = [
        term for term in question_terms
        if not {provenance.word_stem(term)} & (convention_verbs | conventions | project_words)
    ]
    if vote_terms and not editing_mode:
        declaring: dict[str, dict[str, list[str]]] = {}
        names_by_file: dict[str, dict[str, set[str]]] = {}
        for chunk_id, chunk in chunk_map.items():
            if chunk.get("_synthetic"):
                continue
            path = str(chunk.get("file_path") or "")
            named = callable_term_names(str(chunk.get("content") or ""), vote_terms, conventions, path=path)
            if named:
                declaring[chunk_id] = named
                for term, names in named.items():
                    names_by_file.setdefault(term, {}).setdefault(path, set()).update(names)
        home: dict[str, str] = {}
        for term, files in names_by_file.items():
            counts = sorted(((len(names), path) for path, names in files.items()), reverse=True)
            if counts[0][0] >= 2 and (len(counts) == 1 or counts[1][0] < counts[0][0]):
                home[term] = counts[0][1]

        def compound_terms(chunk_id: str) -> list[str]:
            # The question words the section's most specific single name holds.
            by_name: dict[str, set[str]] = {}
            for term, names in declaring[chunk_id].items():
                for name in names:
                    by_name.setdefault(name, set()).add(term)
            best = max(by_name.values(), key=len, default=set())
            return sorted(best) if len(best) >= 2 else []

        # One section per word: the one of the home file that declares the
        # most of those functions, so the vote lifts a few sections only.
        lifted: dict[str, list[str]] = {}
        for term, path in home.items():
            sections = [chunk_id for chunk_id, named in declaring.items()
                        if term in named and str(chunk_map[chunk_id].get("file_path") or "") == path
                        and not demoted(chunk_map[chunk_id])]
            if sections:
                best = max(sections, key=lambda key: (len(declaring[key][term]), scores.get(key, 0.0)))
                lifted.setdefault(best, []).append(term)
        for chunk_id in declaring:
            compound = compound_terms(chunk_id)
            if compound and not demoted(chunk_map[chunk_id]):
                terms = lifted.setdefault(chunk_id, [])
                terms.extend(term for term in compound if term not in terms)
        ranked = sorted(
            lifted.items(),
            key=lambda item: (len(compound_terms(item[0])), len(item[1]),
                              sum(len(declaring[item[0]][term]) for term in item[1]), scores.get(item[0], 0.0)),
            reverse=True,
        )
        chosen: list[tuple[str, list[str]]] = []
        covered: set[str] = set()
        for chunk_id, terms in ranked:
            # Overlapping sections declare the same names: one lift for them.
            declared = {name for term in terms for name in declaring[chunk_id][term]}
            if declared <= covered:
                continue
            covered |= declared
            chosen.append((chunk_id, terms))
            if len(chosen) >= DECLARED_SECTION_CAP:
                break
        for chunk_id, terms in chosen:
            names = [name for term in terms[:2] for name in sorted(declaring[chunk_id][term])[:2]]
            vote(chunk_map[chunk_id], "declares_question_term",
                 "Declares " + ", ".join(f"`{name}`" for name in dict.fromkeys(names)) + ", named for the question",
                 DECLARED_TERM_WEIGHT * min(2, len(terms)) / (RRF_K + 1))

    path_hints = evidence_plan.get("path_hints") or []
    for chunk_id, chunk in chunk_map.items():
        path = str(chunk.get("file_path") or "")
        lowered_path = path.lower()
        # 5. File-level semantic rank is a real fusion term for every chunk
        #    of a semantically relevant file.
        file_rank = file_ranks.get(path)
        if file_rank is not None:
            scores[chunk_id] = scores.get(chunk_id, 0.0) + FILE_SEMANTIC_WEIGHT / (RRF_K + file_rank + 1)
        # 6. A path hint breaks ties once per chunk, at fusion scale; a folder
        #    named in the question counts the same way.
        #    A release-history question names the changelog's kind of file
        #    the same way ("which release added zstd": CHANGELOG.md).
        if (path_hints and path_matches_hints(path, path_hints)) or any(
            path.startswith(directory + "/") for directory in directory_candidates
        ) or (changelog_boost and _CHANGELOG_NAME.search(path)):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + PATH_HINT_BOOST
        for pattern, penalty in noise_penalties:
            if pattern.search(lowered_path) and chunk_id not in titled_docs:
                scores[chunk_id] = scores.get(chunk_id, 0.0) - penalty
                break
        if path in previously_cited:
            scores[chunk_id] = scores.get(chunk_id, 0.0) + PREVIOUS_CITATION_BOOST
            chunk_map[chunk_id] = annotate(chunk, "conversation", "Cited in the previous answer")
    ranked_chunks = [chunk_map[chunk_id] for chunk_id in sorted(scores, key=lambda key: (-scores[key], key))]
    strict_question = is_strict_target_question(query, requested_paths, include_overview_files) and not issue_request

    # 7. One hop from a call site to the definition it calls. The best
    #    evidence for "why does prepare() fail with files=" is the call
    #    ``self._encode_files(files, data)``; the answer also needs the body of
    #    ``_encode_files``. Only called names that share a word with the
    #    question are followed, and each definition ranks just below the call
    #    site that led to it. Targeted questions (a location, a component)
    #    keep their narrow evidence.
    if not editing_mode and not strict_question and question_terms:
        try:
            expansions = await called_definition_chunks(
                store, repo_id, [chunk for chunk in ranked_chunks[:6] if not demoted(chunk)], question_terms,
                known_symbols={name for chunk in ranked_chunks[:top_k] for name in _symbol_list(chunk.get("symbols"))},
                staging_prefix=staging_prefix,
            )
        except Exception as error:
            logger.warning("Call-site definition expansion failed for %s (%s)", repo_id, type(error).__name__)
            expansions = []
        for definition, call_site_id, name, location in expansions:
            # The definition ranks right below its call site whatever other
            # votes it already has, so the budget that shows the call also
            # shows the body it calls.
            target = max(CALLED_DEFINITION_SHARE * scores.get(call_site_id, 0.0), CALLED_DEFINITION_FLOOR)
            vote(definition, "called_definition", f"Defines `{name}`, which is called at {location}",
                 max(0.0, target - scores.get(str(definition.get("id")), 0.0)))
            # The call and the definition are shown together.
            if call_site_id in chunk_map:
                vote(chunk_map[call_site_id], "followed_call", f"Calls `{name}`, whose definition is included", 0.0)
        if expansions:
            ranked_chunks = [chunk_map[chunk_id] for chunk_id in sorted(scores, key=lambda key: (-scores[key], key))]

    # Impact questions get one extra, explicitly labelled pass over the
    # resolved dependency graph. If no file is named, use only a few directly
    # matched files as targets; unresolved package aliases are never invented.
    if is_impact_question(query):
        target_paths = list(requested_paths)
        if not target_paths:
            target_paths = list(dict.fromkeys(chunk["file_path"] for chunk in [*sparse_chunks[:3], *file_semantic_chunks[:2]]))
        dependency_chunks: list[Dict] = []
        try:
            dependency_chunks = exclude_staged(await dependent_file_chunks(store, repo_id, target_paths), staging_prefix)
        except Exception as error:
            logger.warning("Dependency impact retrieval unavailable for %s (%s)", repo_id, type(error).__name__)
        for chunk in dependency_chunks:
            vote(chunk, "dependency", "Depends on a directly matched file in the indexed repository graph", 0.02)
        ranked_chunks = [chunk_map[chunk_id] for chunk_id in sorted(scores, key=lambda key: (-scores[key], key))]

    if editing_mode:
        # The ordinary final selector intentionally limits each file to two
        # representative chunks. That is correct for chat citations but would
        # silently omit most of a file from an edit prompt. Expand the chosen
        # target files before the final evidence boundary instead.
        for chunk in ranked_chunks:
            chunk["_relevance_score"] = round(scores.get(chunk["id"], 0.0), 6)
        ranked_chunks = await expand_editing_evidence(
            store, repo_id, ranked_chunks, [], issue_request=issue_request, staging_prefix=staging_prefix,
        )

    # Final citation boundary: documentation is opt-in only for an explicit
    # README/docs request or a repository-wide overview question.
    if not include_overview_files:
        ranked_chunks = [
            chunk for chunk in ranked_chunks
            if not is_overview_file(str(chunk.get("file_path", "")), changelog_allowed=changelog_allowed)
        ]
    # "Library code (not tests or docs)": an explicit exclusion removes that
    # evidence outright whenever anything else matched.
    if not editing_mode:
        for excluded, is_excluded_path in (("tests_excluded", is_test_path), ("docs_excluded", is_doc_path)):
            if evidence_plan.get(excluded):
                ranked_chunks = [
                    chunk for chunk in ranked_chunks if not is_excluded_path(str(chunk.get("file_path", "")))
                ] or ranked_chunks

    # A targeted component or implementation-location question keeps only
    # files whose paths identify the requested area, plus direct evidence that
    # is independently strong (an exact definition, a paired test or a tool
    # manifest the question asks for, or the best chunks of the semantically
    # closest files). When no path matches (the navbar lives in Layout.tsx,
    # say), fall back to the best direct keyword/semantic evidence.
    if strict_question:
        target_hints = extract_question_path_hints(query)
        strong_files = {path for path, rank in file_ranks.items() if rank < STRICT_KEEP_SEMANTIC_FILES and not demoted(path)}
        targeted_chunks = [
            chunk for chunk in ranked_chunks
            if (target_hints and path_matches_hints(str(chunk.get("file_path", "")), target_hints))
            or {"symbol_definition", "paired_test", "tooling_manifest"} & set(chunk.get("_retrieval_methods") or [])
        ]
        # A hint match does not rescue demoted evidence (a migration matching
        # "database", a doc matching "auth") when real code also matched.
        targeted_chunks = [chunk for chunk in targeted_chunks if not demoted(chunk)] or targeted_chunks
        # Nor does it make example or fixture files the target ("the
        # X-Powered-By header" is not ``examples/ejs/views/header.html``)
        # when the library's own code matched and the question names no
        # folder of those files.
        if targeted_chunks and all(_support_path(chunk) for chunk in targeted_chunks) and any(
                not _support_path(chunk) and not demoted(chunk) and {"keyword", "semantic"} & set(chunk.get("_retrieval_methods") or [])
                for chunk in ranked_chunks):
            question_words = {_segment_key(word) for word in re.findall(r"[A-Za-z_][\w-]*", query)}
            if not any(_segment_key(folder) in question_words
                       for chunk in targeted_chunks for folder in str(chunk.get("file_path") or "").split("/")[:-1]):
                targeted_chunks = []
        if targeted_chunks:
            kept = {chunk["id"] for chunk in targeted_chunks}
            ranked_chunks = [
                chunk for chunk in ranked_chunks
                if chunk["id"] in kept
                or (str(chunk.get("file_path")) in strong_files and "semantic" in (chunk.get("_retrieval_methods") or []))
            ]
        else:
            evidence_plan["strict_target_relaxed"] = True
            ranked_chunks = [
                chunk for chunk in ranked_chunks
                if {"keyword", "semantic", "symbol_definition"} & set(chunk.get("_retrieval_methods") or [])
            ]
    # Broad overview evidence is a fallback, never an automatic citation.
    if include_overview and not ranked_chunks:
        fallback_by_id: dict[str, Dict] = {}
        for chunk in [*readme_chunks, *overview_chunks]:
            # Only orientation documents are valid fallback sources; an
            # arbitrary first implementation file is not evidence.
            if not is_overview_file(str(chunk.get("file_path", ""))):
                continue
            fallback_by_id.setdefault(chunk["id"], annotate(chunk, "overview", "Repository-wide overview fallback; no direct term match"))
        ranked_chunks = list(fallback_by_id.values())

    if editing_mode:
        # Keep the response bounded even when a repository contains a very
        # large target file. Chunks are ordered by target-file confidence and
        # line number, so this never mixes arbitrary late-repository files
        # into the edit context.
        final_chunks = []
        budget = max(1, int(settings.editing_context_characters))
        for chunk in ranked_chunks:
            content_size = len(str(chunk.get("content") or ""))
            if final_chunks and content_size + 256 > budget:
                break
            final_chunks.append(chunk)
            budget -= content_size + 256
            if budget <= 0:
                break
    else:
        final_chunks = select_diverse_chunks(ranked_chunks, top_k)
    for chunk in final_chunks:
        chunk["_relevance_score"] = round(scores.get(chunk["id"], 0.0), 6)
    if directory_task is not None:
        try:
            listing = await directory_task
        except Exception as error:
            logger.debug("Directory listing failed (%s)", type(error).__name__)
            listing = None
        if listing:
            listing["_evidence_plan"] = evidence_plan
            listing["_relevance_score"] = 1.0
            evidence_plan["directory_listing"] = listing["file_path"]
            final_chunks = [listing, *final_chunks[: max(0, top_k - 1)]]
    if not editing_mode and final_chunks:
        _note_unretrieved_names(evidence_plan, {"names": symbol_names, "qualified": qualified}, final_chunks)
    return final_chunks


# ---------------------------------------------------------------------------
# Exact evidence: every place a name is used, subclasses and overrides, and
# the documentation that mentions a name a change question is about
# ---------------------------------------------------------------------------

# "Find every place that reads the timeout", "list all call sites of X",
# "where is X used/read/applied": the answer must list sites, so the exact
# search's matching lines are evidence, not only the ranked sections.
EXHAUSTIVE_QUESTION_PATTERN = re.compile(
    r"\b(?:every|each|all(?:\s+(?:of\s+)?the)?)\s+(?:[\w-]+\s+){0,2}?(?:places?|sites?|usages?|uses|references?|"
    r"callers?|occurrences?|locations?|spots?|instances?|reads?|writes?|assignments?|mentions?|lines?)\b|"
    r"\bwhere\s+(?:is|are|does|do)\s+[^?.!]{1,60}?\s(?:used|read|applied|referenced|called|set|accessed|consumed|"
    r"assigned|configured|mutated)\b|\bwhere\s+else\b",
    re.IGNORECASE,
)
# "the timeout configuration", "the retries option": the word names a
# setting, and its code forms (``self._timeout``, ``_set_timeout``,
# ``self.timeout``, ``timeout.as_dict()``, ``"timeout"``) are what to find.
_CONFIG_WORD = re.compile(
    r"\b([a-z][a-z0-9]{2,30})\s+(?:configuration|config|settings?|options?|parameters?|params?|values?|flags?|"
    r"attributes?|property|properties|fields?|variables?|keys?|arguments?|args)\b",
    re.IGNORECASE,
)
_WHERE_WORD_USED = re.compile(
    r"\bwhere\s+(?:is|are)\s+(?:the\s+)?([a-z][a-z0-9]{2,30})\s+(?:used|read|applied|referenced|set|accessed|configured)\b",
    re.IGNORECASE,
)
_NOT_CONFIG_WORDS = {
    "the", "this", "that", "these", "those", "which", "what", "some", "any", "every", "each", "default", "global",
    "same", "other", "custom", "new", "old", "current", "given", "its", "their", "your", "our", "all", "config",
    "configuration", "setting", "settings", "option", "options", "environment", "env", "user", "app", "application",
}
# "Does anything subclass Flask?", "classes that extend Base", "what
# implements Handler", "does anything override make_response?".
SUBCLASS_QUESTION_PATTERN = re.compile(
    r"\bsub-?class(?:es|ed|ing)?\b|\binherit(?:s|ed|ing)?\b|\binheritance\b|\bderive[sd]?\s+from\b|\bextends?\b|"
    r"\bextending\b|\bchild\s+class(?:es)?\b|\bimplementations\s+of\b|\bimplement(?:s|ers?)\b|\boverrid(?:e|es|ing|den)\b",
    re.IGNORECASE,
)
_OVERRIDE_WORD = re.compile(r"\boverrid(?:e|es|ing|den)\b|\bre-?implement(?:s|ed|ing)?\b", re.IGNORECASE)
_NAME_TOKEN = r"`?([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)`?(?:\(\))?"
_BASE_LEAD = re.compile(
    r"\b(?:sub-?class(?:es|ed|ing)?(?:\s+of)?|inherit(?:s|ed|ing)?(?:\s+from)?|derive[sd]?\s+from|extends?|extending|"
    r"implementations\s+of|implements|implementers\s+of|child\s+class(?:es)?\s+of)\s+(?:the\s+|a\s+|an\s+)?"
    + _NAME_TOKEN,
    re.IGNORECASE,
)
_OVERRIDE_LEAD = re.compile(r"\b(?:overrid(?:e|es|ing|den)|re-?implement(?:s|ed|ing)?)\s+(?:the\s+)?" + _NAME_TOKEN, re.IGNORECASE)
_NAME_CONTINUATION = re.compile(r"\s*(?:,|\bor\b|\band\b|/)\s*(?:the\s+)?" + _NAME_TOKEN, re.IGNORECASE)
_ASK_WORDS = {
    "anything", "something", "any", "it", "this", "that", "them", "these", "those", "from", "of", "classes", "class",
    "methods", "method", "functions", "function", "which", "what", "other", "another", "one", "ones", "its",
}
# Bounds that keep exact evidence compact: matching lines shown, characters
# of window text, and lines of context around each match.
EXACT_EVIDENCE_LINES = 36
EXACT_EVIDENCE_CHARACTERS = 7000
EXACT_EVIDENCE_WINDOW_LINES = 16
SUBCLASS_EVIDENCE_WINDOWS = 24
DOC_MENTION_WINDOWS = 4
# Documentation mentions follow this many of the best ranked sections.
DOC_MENTION_AFTER = 3
# "Go/no-go", "what would break", "blast radius", "is it safe to change",
# "the risk of changing": impact questions in other words.
CHANGE_RISK_PATTERN = re.compile(
    r"\bgo\s*/\s*no[- ]go\b|\bno[- ]go\b|\bgo\s+or\s+no[- ]go\b|\bis\s+(?:it|this|that)\s+a\s+go\b|"
    r"\b(?:what|which)\b[^.?!\n]{0,40}?\b(?:would|could|will|might)\s+break\b|"
    r"\bblast\s+radius\b|"
    r"\bsafe\s+to\s+(?:change|modify|remove|rename|refactor|delete|switch|flip|replace|drop|upgrade|bump|disable)\b|"
    r"\brisks?\b[^.?!\n]{0,40}\b(?:chang|modif|renam|remov|refactor|delet)\w*|"
    r"\b(?:chang|modif|renam|remov|refactor|delet)\w*\b[^.?!\n]{0,60}\brisks?\b",
    re.IGNORECASE,
)


def is_exhaustive_question(query: str) -> bool:
    return bool(EXHAUSTIVE_QUESTION_PATTERN.search(str(query or "")))


def exhaustive_search_names(query: str) -> tuple[list[str], list[str]]:
    """``(identifiers, setting_words)`` an exhaustive question asks about.

    Code names come first (``_set_timeout``, ``Flask.make_response`` gives
    ``make_response``). Without one, a word that names a setting ("the
    timeout configuration", "where is retries used") is searched in its code
    forms instead.
    """
    names = list(dict.fromkeys([
        *extract_question_identifiers(query), *(member for _, member in extract_qualified_names(query)),
    ]))[:3]
    if names:
        return names, []
    text = strip_answer_instructions(query)
    words = [
        match.group(1).lower() for pattern in (_CONFIG_WORD, _WHERE_WORD_USED) for match in pattern.finditer(text)
    ]
    words = [word for word in dict.fromkeys(words) if word not in _NOT_CONFIG_WORDS and word not in QUERY_STOPWORDS]
    return [], words[:2]


def exhaustive_pattern(names: list[str], words: list[str]) -> re.Pattern | None:
    """Lines that use ``names`` as whole identifiers, or ``words`` in their code forms."""
    parts = [rf"(?<![\w$]){re.escape(name)}(?![\w$])" for name in names]
    for word in words:
        escaped = re.escape(word)
        parts.extend([
            rf"_{escaped}(?![a-z0-9])",                  # self._timeout, _set_timeout
            rf"^(?:[A-Z][A-Z0-9]*_)*{re.escape(word.upper())}(?:_[A-Z0-9]+)*\s*[:=]",  # DEFAULT_TIMEOUT_CONFIG = ...
            rf"(?<=[\w$)\]])\.{escaped}(?![\w$])",       # self.timeout
            rf"(?<![\w$.]){escaped}\.(?=[A-Za-z_])",     # timeout.as_dict(), @timeout.setter
            rf"[\"']{escaped}[\"']",                    # extensions["timeout"]
        ])
    return re.compile("|".join(parts), re.MULTILINE) if parts else None


def _name_list(match: re.Match, text: str) -> list[str]:
    names = [match.group(1)]
    cursor = match.end()
    while True:
        more = _NAME_CONTINUATION.match(text, cursor)
        if not more:
            break
        names.append(more.group(1))
        cursor = more.end()
    return names


def _class_like(name: str) -> bool:
    last = name.rsplit(".", 1)[-1]
    return bool(re.match(r"[A-Z_$]", last)) and last.lower() not in _ASK_WORDS


def subclass_question_targets(query: str) -> tuple[list[str], list[str]]:
    """``(base classes, method names)`` a subclass/override question names.

    "Does anything subclass Flask or override make_response or
    finalize_request?" gives ``(["Flask"], ["make_response", "finalize_request"])``.
    ``Flask.make_response`` names both the class and the method.
    """
    text = _without_file_paths(strip_answer_instructions(query))
    if not SUBCLASS_QUESTION_PATTERN.search(text):
        return [], []
    bases: list[str] = []
    methods: list[str] = []
    for match in _BASE_LEAD.finditer(text):
        for name in _name_list(match, text):
            if _class_like(name) or "`" in text[match.start():match.end()]:
                bases.append(name.rsplit(".", 1)[-1])
            else:
                break
    if _OVERRIDE_WORD.search(text):
        for match in _OVERRIDE_LEAD.finditer(text):
            for name in _name_list(match, text):
                if name.lower() in _ASK_WORDS:
                    break
                if "." in name:
                    owner, member = name.rsplit(".", 1)
                    bases.append(owner.rsplit(".", 1)[-1])
                    methods.append(member)
                else:
                    methods.append(name)
        for owner, member in extract_qualified_names(text):
            bases.append(owner)
            methods.append(member)
    for name in extract_question_identifiers(text):
        if name in bases or name in methods:
            continue
        if re.match(r"[A-Z]", name):
            bases.append(name)
        elif _OVERRIDE_WORD.search(text):
            methods.append(name)
    bases = [name for name in dict.fromkeys(bases) if len(name) >= 2 and name.lower() not in _ASK_WORDS]
    methods = [name for name in dict.fromkeys(methods) if len(name) >= 3 and name.lower() not in _ASK_WORDS]
    return bases[:2], methods[:3]


def _evidence_window(path: str, lines: dict[int, str], first: int, last: int, *, language: str | None,
                     label: str | None, method: str, reason: str, evidence_plan: dict) -> Dict | None:
    first = max(first, min(lines) if lines else first)
    last = min(last, max(lines) if lines else last)
    if last < first or any(number not in lines for number in range(first, last + 1)):
        return None
    return {
        "id": f"{method}:{path}#L{first}-L{last}",
        "file_path": path,
        "start_line": first,
        "end_line": last,
        "language": language or "",
        "symbols": [label] if label else [],
        "content": "\n".join(lines[number] for number in range(first, last + 1)),
        "_retrieval_methods": [method],
        "_retrieval_reasons": [reason],
        "_evidence_plan": evidence_plan,
        "_relevance_score": 1.0,
    }


def _group_lines(numbers: list[int], *, context: int = 1, max_lines: int = EXACT_EVIDENCE_WINDOW_LINES) -> list[tuple[int, int, list[int]]]:
    """Matching lines grouped into windows ``(first, last, matched)`` with ``context`` lines around them."""
    groups: list[tuple[int, int, list[int]]] = []
    for number in sorted(set(numbers)):
        first, last = number - context, number + context
        # A gap of one or two lines is shown rather than split into two windows.
        if groups and first <= groups[-1][1] + 3 and last - groups[-1][0] + 1 <= max_lines:
            groups[-1] = (groups[-1][0], last, [*groups[-1][2], number])
        else:
            # Windows never overlap, so no line is shown twice.
            groups.append((max(first, groups[-1][1] + 1) if groups else first, last, [number]))
    return groups


def _line_list(numbers: list[int]) -> str:
    return ("line " if len(numbers) == 1 else "lines ") + ", ".join(str(number) for number in numbers)


async def _read_files(store, repo_id: str, paths: list[str],
                      staging_prefix: str | None) -> tuple[dict[str, dict[int, str]], dict[str, list[Dict]]]:
    """The indexed lines and the outline of a few files, to cut windows and label them."""
    from retrieval.code_search import indexed_file_lines, outline_from_lines

    try:
        files = await indexed_file_lines(store, repo_id, paths, staging_prefix=staging_prefix)
    except Exception as error:
        logger.debug("Exact evidence file text unavailable (%s)", type(error).__name__)
        return {}, {}
    return files, {path: outline_from_lines(lines, path) for path, lines in files.items()}


def _evidence_scope(evidence_plan: dict):
    """Which paths exact evidence may use: tests unless excluded, docs only when asked for."""
    tests_ok = not evidence_plan.get("tests_excluded")
    docs_ok = bool(evidence_plan.get("docs_requested")) and not evidence_plan.get("docs_excluded")

    def allowed(path: str) -> bool:
        if is_overview_file(path) or (is_doc_path(path) and not docs_ok):
            return False
        return tests_ok or not is_test_path(path)
    return allowed


_TYPE_KINDS = {"class", "struct", "interface", "record", "type", "typealias", "enum", "dataclass", "model"}
SETTING_TYPE_WINDOW_LINES = 20


async def _setting_type_declarations(store, repo_id: str, words: list[str], allowed, staging_prefix: str | None) -> list[Dict]:
    """Types named after a setting word (``timeout`` -> ``class Timeout``), at most one per word."""
    from retrieval.code_search import find_symbols

    found: list[Dict] = []
    for word in words:
        try:
            items = await find_symbols(store, repo_id, word, limit=8, staging_prefix=staging_prefix)
        except Exception as error:
            logger.debug("Setting type lookup failed (%s)", type(error).__name__)
            continue
        for item in items:
            if item["name"].lower() == word and item["kind"] in _TYPE_KINDS and allowed(item["path"]):
                found.append({**item, "word": word})
                break
    return found


async def exhaustive_usage_evidence(store, repo_id: str, query: str, evidence_plan: dict, *,
                                    staging_prefix: str | None = None) -> list[Dict]:
    """Every line that uses the names an exhaustive question asks about, as compact windows.

    Source files come before tests; matches past the line and character
    budget are counted, not shown, and the plan records how many were left
    out so the answer can say the list is partial.
    """
    from retrieval.code_search import enclosing_declaration, evidence_candidate_rows, matching_lines

    names, words = exhaustive_search_names(query)
    pattern = exhaustive_pattern(names, words)
    if pattern is None:
        return []
    rows, capped = await evidence_candidate_rows(store, repo_id, [*names, *words], staging_prefix=staging_prefix)
    rows = exclude_staged(rows, staging_prefix)
    allowed = _evidence_scope(evidence_plan)
    every_match = matching_lines(rows, pattern)
    matches = {path: found for path, found in every_match.items() if allowed(path)}
    file_lines: dict[str, dict[int, str]] = {}
    languages: dict[str, str] = {}
    for row in rows:
        path = str(row.get("file_path") or "")
        if path in matches:
            languages.setdefault(path, str(row.get("language") or ""))
            start = int(row.get("start_line") or 1)
            for offset, line in enumerate(str(row.get("content") or "").split("\n")):
                file_lines.setdefault(path, {}).setdefault(start + offset, line)
    total = sum(len(found) for found in matches.values())
    label = ", ".join(f"`{name}`" for name in names) or ", ".join(
        f"`{word}` (as `_{word}`, `.{word}`, `{word}.` or `\"{word}\"`)" for word in words
    )
    summary = {
        "names": names or words, "kind": "identifier" if names else "setting", "matches": total,
        "files": len(matches), "shown": 0, "omitted": total, "candidates_capped": capped,
    }
    if names and matches:
        # Counted here, per file, so an answer quotes counts instead of
        # adding up windows ("11 places ... core.py (4 calls)" for 3 calls,
        # a declaration and a comment). Whole files, so a docstring that
        # starts before a section is still known as one.
        from retrieval.code_search import indexed_file_lines

        try:
            whole = await indexed_file_lines(store, repo_id, _classification_order(matches)[:CLASSIFIED_MATCH_FILES],
                                             staging_prefix=staging_prefix)
        except Exception as error:
            logger.debug("Exact evidence file text unavailable (%s)", type(error).__name__)
            whole = {}
        summary["by_file"] = _classify_matches(matches, file_lines, names, whole)
    # Documentation lines that match but are outside the evidence scope are
    # counted, so the answer can say they were left out.
    left_out = {path: sorted(found) for path, found in every_match.items()
                if path not in matches and is_doc_path(path) and not is_overview_file(path)}
    if left_out:
        summary["docs_left_out"] = {"lines": sum(len(found) for found in left_out.values()),
                                    "files": [{"path": path, "lines": len(found)} for path, found in sorted(left_out.items())][:6]}
    evidence_plan["exact_search"] = summary
    if not total:
        return []
    # Source before tests and docs; files with the most matching lines first.
    ordered_paths = sorted(matches, key=lambda path: (is_test_path(path) or is_doc_path(path), -len(matches[path]), path))
    planned: list[tuple[str, int, int, list[int]]] = []
    shown_lines = characters = 0
    for path in ordered_paths:
        for first, last, matched in _group_lines(list(matches[path])):
            first = max(first, min(file_lines[path]))
            last = min(last, max(file_lines[path]))
            size = sum(len(file_lines[path].get(number, "")) + 1 for number in range(first, last + 1))
            if shown_lines + len(matched) > EXACT_EVIDENCE_LINES or characters + size > EXACT_EVIDENCE_CHARACTERS:
                break
            planned.append((path, first, last, matched))
            shown_lines += len(matched)
            characters += size
        else:
            continue
        break
    windows: list[Dict] = []
    shown = 0
    setting_types = await _setting_type_declarations(store, repo_id, words, allowed, staging_prefix)
    files, outlines = await _read_files(
        store, repo_id, list(dict.fromkeys([*(item["path"] for item in setting_types), *(item[0] for item in planned)])),
        staging_prefix,
    )
    for item in setting_types:
        # The type that holds the setting ("class Timeout"), from its
        # declaration through the start of its body (its constructor).
        outline = outlines.get(item["path"]) or []
        end = next((entry["end_line"] for entry in outline if entry["line"] == item["line"]), item["line"])
        window = _evidence_window(
            item["path"], files.get(item["path"]) or {}, item["line"], min(end, item["line"] + SETTING_TYPE_WINDOW_LINES - 1), language=None,
            label=enclosing_declaration(outline, item["line"]), method="exact_search",
            reason=f"Declares `{item['name']}`, the type that holds the {item['word']} setting", evidence_plan=evidence_plan,
        )
        if window:
            windows.append(window)
    for path, first, last, matched in planned:
        # Every declaration the window's matching lines are in (a window can
        # end one method and start the next).
        enclosing = list(dict.fromkeys(
            name for name in (enclosing_declaration(outlines.get(path) or [], number) for number in matched) if name
        ))
        reason = f"Exact search for {label}: {_line_list(matched)}" + (
            f", inside {', '.join(f'`{name}`' for name in enclosing)}" if enclosing else ""
        )
        window = _evidence_window(path, file_lines[path], first, last, language=languages.get(path), label=None,
                                  method="exact_search", reason=reason, evidence_plan=evidence_plan)
        if window:
            window["symbols"] = enclosing
            windows.append(window)
            shown += len(matched)
    summary.update(shown=shown, omitted=total - shown)
    return windows


# Files read whole to classify matches: as many as one read returns
# (code_search.EVIDENCE_LABEL_FILES); the rest are classified from their
# sections and marked partial.
CLASSIFIED_MATCH_FILES = 16
_STRING_LITERAL = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\\n])*`')


def _classification_order(matches: dict[str, dict[int, str]]) -> list[str]:
    return sorted(matches, key=lambda item: (is_test_path(item) or is_doc_path(item), item))


def _comment_mask(lines: list[str], python: bool) -> list[bool]:
    """Which lines are wholly comment or docstring: ``#``/``//`` lines, block
    comments (``/* ... */`` over several lines), lines inside a Python
    docstring, doctest prompts (a list is assumed to start outside them)."""
    mask: list[bool] = []
    in_docstring = in_block = False
    for line in lines:
        stripped = line.strip()
        if in_block:
            mask.append(True)
            in_block = "*/" not in stripped
            continue
        quotes = (stripped.count('"""') + stripped.count("'''")) if python else 0
        comment = stripped.startswith(("#", "//", "/*", "*", ">>>")) if not python else stripped.startswith(("#", ">>>"))
        mask.append(in_docstring or bool(quotes) or comment)
        if quotes % 2:
            in_docstring = not in_docstring
        if not python and stripped.startswith("/*") and "*/" not in stripped[2:]:
            in_block = True
    return mask


def _code_part(text: str, python: bool) -> tuple[str, str]:
    """``(code, strings)`` of a line: string literals and comments removed
    from the code; the strings' text kept apart."""
    strings = " ".join(match.group(0) for match in _STRING_LITERAL.finditer(text))
    code = _STRING_LITERAL.sub('""', text)
    code = re.sub(r"/\*.*?\*/", " ", code) if not python else code
    for marker in ("#",) if python else ("//", "/*"):
        if marker in code:
            code = code[: code.index(marker)]
    return code, strings


def _classify_matches(matches: dict[str, dict[int, str]], chunk_lines: dict[str, dict[int, str]],
                      names: list[str], whole: dict[str, dict[int, str]] | None = None) -> list[dict]:
    """Per file, which matching lines import a name, call it, declare it,
    mention it in a comment, docstring or string, or refer to it otherwise
    (sources before tests).

    ``whole`` holds the files read whole; ``chunk_lines`` (the sections that
    matched) fill the lines it lacks. A file not read whole from line 1
    through its last match is ``partial``: a docstring that opens before
    what was read may be misread, so its counts are approximate."""
    from retrieval import provenance

    word = re.compile("|".join(rf"(?<![\w$]){re.escape(name)}(?![\w$])" for name in names))
    call = re.compile("|".join(rf"(?<![\w$]){re.escape(name)}\s*\(" for name in names))
    trailing = re.compile("|".join(rf"(?<![\w$]){re.escape(name)}\s*$" for name in names))
    declarations = [_definition_regex(name) for name in names]
    whole = whole or {}
    result: list[dict] = []
    for path in _classification_order(matches):
        read_whole = whole.get(path) or {}
        lines = {**(chunk_lines.get(path) or {}), **read_whole}
        last_match = max(matches[path]) if matches[path] else 0
        partial = not read_whole or any(number not in read_whole for number in range(1, last_match + 1))
        python = provenance.language_of(path) == "python"
        first = min(lines) if lines else 1
        ordered = [lines.get(number, "") for number in range(first, max(lines) + 1)] if lines else []
        comments = _comment_mask(ordered, python) if ordered else []
        imported = {number for statement in provenance.import_statements(path, sorted(lines.items()))
                    for number in range(statement["first_line"], statement["last_line"] + 1)}
        entry = {"path": path, "imports": [], "calls": [], "declarations": [], "comments": [], "strings": [],
                 "other": [], "partial": partial}
        for number in sorted(matches[path]):
            text = lines.get(number, matches[path][number])
            position = number - first
            code, strings = _code_part(text, python)
            if 0 <= position < len(comments) and comments[position]:
                entry["comments"].append(number)
            elif number in imported:
                entry["imports"].append(number)
            elif not word.search(code):
                entry["strings" if word.search(strings) else "comments"].append(number)
            elif any(pattern.search(code) for pattern in declarations):
                entry["declarations"].append(number)
            elif call.search(code) or (trailing.search(code) and lines.get(number + 1, "").lstrip().startswith("(")):
                entry["calls"].append(number)
            else:
                entry["other"].append(number)
        result.append(entry)
    return result


async def subclass_evidence(store, repo_id: str, query: str, evidence_plan: dict, *,
                            staging_prefix: str | None = None) -> list[Dict]:
    """Declarations that inherit from the classes a question names, and the
    same-named methods inside them when it asks about overrides."""
    from retrieval.code_search import enclosing_declaration, find_subclass_declarations, find_symbols, member_declarations

    bases, methods = subclass_question_targets(query)
    if not bases and not methods:
        return []
    allowed = _evidence_scope(evidence_plan)
    windows: list[Dict] = []
    summary: dict = {"bases": bases, "methods": methods, "found": 0, "shown": 0, "overrides": 0,
                     "candidates_capped": False}
    evidence_plan["subclass_search"] = summary
    declarations: list[dict] = []
    for base in bases:
        found, capped = await find_subclass_declarations(store, repo_id, base, staging_prefix=staging_prefix)
        summary["candidates_capped"] = summary["candidates_capped"] or capped
        for entry in found:
            if allowed(entry["file_path"]) and all(
                (entry["file_path"], entry["line"]) != (other["file_path"], other["line"]) for other in declarations
            ):
                declarations.append({**entry, "base": base})
    summary["found"] = len(declarations)
    overrides: list[tuple[dict, int, str]] = []
    if methods:
        for entry in declarations:
            for line, name, _text in member_declarations(entry["rows"], entry["line"], methods, entry["file_path"]):
                overrides.append((entry, line, name))
        if not bases:
            # No class named: every declaration of the method, with the class it is in.
            for method in methods:
                for item in await find_symbols(store, repo_id, method, limit=12, staging_prefix=staging_prefix):
                    if item["name"] == method and allowed(item["path"]):
                        overrides.append(({"file_path": item["path"], "name": item.get("container") or "", "rows": []},
                                          int(item["line"]), method))
    summary["overrides"] = len(overrides)
    paths = list(dict.fromkeys([*(entry["file_path"] for entry in declarations[:SUBCLASS_EVIDENCE_WINDOWS]),
                                *(entry["file_path"] for entry, _line, _name in overrides)]))
    files, outlines = await _read_files(store, repo_id, paths, staging_prefix)
    characters = 0
    for entry in declarations[:SUBCLASS_EVIDENCE_WINDOWS]:
        lines = files.get(entry["file_path"]) or {}
        body_end = next((item["end_line"] for item in outlines.get(entry["file_path"], [])
                         if item["line"] == entry["line"]), entry["line"])
        enclosing = enclosing_declaration(outlines.get(entry["file_path"]) or [], entry["line"])
        window = _evidence_window(
            entry["file_path"], lines, entry["line"], min(body_end, entry["line"] + 3), language=None, label=enclosing,
            method="subclass", reason=f"Exact search: `{entry['name']}` inherits from `{entry['base']}` (line {entry['line']})",
            evidence_plan=evidence_plan,
        )
        if window and characters + len(window["content"]) <= EXACT_EVIDENCE_CHARACTERS:
            characters += len(window["content"])
            windows.append(window)
    summary["shown"] = len(windows)
    for entry, line, name in overrides[:SUBCLASS_EVIDENCE_WINDOWS]:
        lines = files.get(entry["file_path"]) or {}
        enclosing = enclosing_declaration(outlines.get(entry["file_path"]) or [], line)
        owner = entry.get("name") or (enclosing.rsplit(".", 2)[0] if enclosing and "." in enclosing else "")
        window = _evidence_window(
            entry["file_path"], lines, line, line + 2, language=None, label=enclosing, method="override",
            reason=f"Exact search: declares `{name}`" + (f" in `{owner}`" if owner else "") + f" (line {line})",
            evidence_plan=evidence_plan,
        )
        if window:
            windows.append(window)
    return windows


# Release notes mention every renamed name; reference docs and guides come first.
_CHANGELOG_NAME = re.compile(r"(?:^|/)(?:changes|changelog|history|news|release[-_]?notes)[^/]*$", re.IGNORECASE)
_DOC_PATH_LIKES = ("%.md", "%.mdx", "%.rst", "%.txt", "%.adoc", "docs/%", "doc/%", "%/docs/%", "%/doc/%")


async def doc_mention_evidence(store, repo_id: str, query: str, evidence_plan: dict, *,
                               staging_prefix: str | None = None) -> list[Dict]:
    """Documentation lines that mention the code name a change/risk question is about.

    "Is it safe to change make_response?" should see ``docs/api.rst`` and
    the quickstart that use it, instead of concluding no docs exist.
    """
    from retrieval.code_search import evidence_candidate_rows, matching_lines

    if evidence_plan.get("docs_excluded"):
        return []
    names = list(dict.fromkeys([
        *(member for _, member in extract_qualified_names(query)), *extract_question_identifiers(query),
    ]))[:2]
    if not names:
        return []
    pattern = re.compile("|".join(rf"(?<![\w$]){re.escape(name)}(?![\w$])" for name in names))
    doc_sql = " OR ".join("lower(c.file_path) LIKE ?" for _ in _DOC_PATH_LIKES)
    rows, _capped = await evidence_candidate_rows(
        store, repo_id, names, staging_prefix=staging_prefix, extra_sql=f" AND ({doc_sql})", extra_args=list(_DOC_PATH_LIKES),
    )
    rows = [row for row in exclude_staged(rows, staging_prefix)
            if is_doc_path(str(row.get("file_path") or "")) and not is_overview_file(str(row.get("file_path") or ""))]
    matches = matching_lines(rows, pattern)
    total = sum(len(found) for found in matches.values())
    evidence_plan["docs_mentions"] = {"names": names, "matches": total, "files": len(matches), "shown": 0}
    if not total:
        return []
    file_lines: dict[str, dict[int, str]] = {}
    for row in rows:
        path = str(row.get("file_path") or "")
        start = int(row.get("start_line") or 1)
        for offset, line in enumerate(str(row.get("content") or "").split("\n")):
            file_lines.setdefault(path, {}).setdefault(start + offset, line)
    windows: list[Dict] = []
    shown = 0
    # One window per file first (the most files), then more from the same files.
    groups = {
        path: _group_lines(list(found))
        for path, found in sorted(matches.items(), key=lambda item: (bool(_CHANGELOG_NAME.search(item[0])), item[0]))
    }
    for round_index in range(max(len(items) for items in groups.values())):
        for path, items in groups.items():
            if round_index >= len(items) or len(windows) >= DOC_MENTION_WINDOWS:
                continue
            first, last, matched = items[round_index]
            window = _evidence_window(
                path, file_lines[path], first, last, language=None, label=None, method="doc_mention",
                reason=f"Documentation that mentions {', '.join(f'`{name}`' for name in names)}: {_line_list(matched)}",
                evidence_plan=evidence_plan,
            )
            if window:
                windows.append(window)
                shown += len(matched)
    evidence_plan["docs_mentions"]["shown"] = shown
    return windows


_DECORATOR_SCAN_LINES = 30


def decorated_start(lines: dict[int, str], start: int) -> int:
    """The first line of the decorators stacked on the declaration at
    ``start`` (``@pytest.mark.parametrize(...)`` and its argument lines): a
    parametrised test's inputs are its cases."""
    head = lines.get(start, "")
    indent = len(head) - len(head.lstrip())
    first = start
    number = start - 1
    while number >= max(1, start - _DECORATOR_SCAN_LINES) and number in lines:
        text = lines[number]
        stripped = text.strip()
        own_indent = len(text) - len(text.lstrip())
        if not stripped or own_indent < indent:
            break
        if own_indent == indent and stripped.startswith("@"):
            first = number
        elif own_indent == indent and not stripped.startswith((")", "]", "}")):
            break
        number -= 1
    return first


# "Which tests cover url_prefix?": the test functions that mention the name,
# each from its declaration (at most this many lines), up to a bound; the
# rest are listed by name.
COVERING_TEST_WINDOWS = 8
COVERING_TEST_LINES = 30
COVERING_TEST_LISTED = 40


async def covering_test_evidence(store, repo_id: str, query: str, evidence_plan: dict, *,
                                 staging_prefix: str | None = None) -> list[Dict]:
    """The test functions that mention the code names a "which tests
    cover X?" question writes as code (``url_prefix``), those whose names
    carry more of the question's words first (``test_nesting_url_prefixes``
    for "blueprints registered with a url_prefix"), each shown from its
    declaration; how many there are, and the names of those not shown, in a
    generated listing."""
    from retrieval.code_search import enclosing_declaration, evidence_candidate_rows, matching_lines

    names = _code_written_names(query)[:3]
    patterns = {name: re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])") for name in names}
    pattern = re.compile("|".join(item.pattern for item in patterns.values()))
    rows, capped = await evidence_candidate_rows(store, repo_id, names, staging_prefix=staging_prefix)
    rows = [row for row in exclude_staged(rows, staging_prefix) if is_test_path(str(row.get("file_path") or ""))]
    matches = matching_lines(rows, pattern)
    if not matches:
        return []
    files, outlines = await _read_files(store, repo_id, sorted(matches)[:CLASSIFIED_MATCH_FILES], staging_prefix)
    lowered = {name.lower() for name in names}
    words = [term for term in search_terms(query) if term not in lowered and not _TEST_NAME_MARKERS & {term}
             and term not in {"cover", "covers", "covered", "coverage"}]
    tests: dict[tuple[str, int], dict] = {}
    for path, found in matches.items():
        outline = outlines.get(path) or []
        for number in sorted(found):
            entry = min((item for item in outline if item["line"] <= number <= item["end_line"]
                         and re.match(r"(?:test|it|describe)", str(item["name"]).rsplit(".", 1)[-1], re.IGNORECASE)),
                        key=lambda item: item["end_line"] - item["line"], default=None)
            if entry is None:
                continue
            key = (path, entry["line"])
            test = tests.setdefault(key, {"path": path, "line": entry["line"], "end": entry["end_line"],
                                          "name": enclosing_declaration(outline, entry["line"]) or entry["name"],
                                          "matched": [], "mentions": {}})
            test["matched"].append(number)
            for name in names:
                if patterns[name].search(found[number]):
                    test["mentions"].setdefault(name, []).append(number)
    if not tests:
        return []
    ordered = _rank_covering_tests(list(tests.values()), names, words)
    windows: list[Dict] = []
    for test in ordered[:COVERING_TEST_WINDOWS]:
        lines = files.get(test["path"]) or {}
        last = min(test["end"], test["line"] + COVERING_TEST_LINES - 1)
        # A parametrised test's cases are its decorator's arguments.
        first = max(decorated_start(lines, test["line"]), test["line"] - 20) if lines else test["line"]
        # The lines that mention the names are the evidence: a long test is
        # shown to the first mention of each name, or from just above it.
        mention = max(min(found) for found in test["mentions"].values()) if test["mentions"] else test["line"]
        if mention > last:
            if mention - test["line"] < 2 * COVERING_TEST_LINES:
                last = min(test["end"], mention + 3)
            else:
                first, last = mention - 10, min(test["end"], mention + 10)
        mentioned = "; ".join(f"`{name}` at {_line_list(found)}" for name, found in test["mentions"].items())
        reason = (f"Test `{test['name']}` mentions {mentioned}"
                  + (f"; lines {first}-{last} of {test['line']}-{test['end']}" if last < test["end"] else ""))
        window = _evidence_window(test["path"], lines, first, last, language=None, label=test["name"],
                                  method="exact_search", reason=reason, evidence_plan=evidence_plan)
        if window:
            windows.append(window)
    rest = ordered[len(windows):]
    summary = {"names": names, "tests": len(tests), "files": len({test["path"] for test in tests.values()}),
               "shown": len(windows), "omitted": len(rest), "candidates_capped": capped}
    evidence_plan["covering_tests"] = summary
    label = ", ".join(f"`{name}`" for name in names)
    lines = [f"{len(tests)} test functions in {summary['files']} test files mention {label}"
             + (" (the search stopped early: there may be more)" if capped else "")
             + f"; {len(windows)} are shown as windows."]
    if rest:
        lines.append(f"Not shown ({len(rest)}; name them without line numbers): " + ", ".join(
            f"`{test['name']}` in {test['path']}" for test in rest[:COVERING_TEST_LISTED])
            + (f", and {len(rest) - COVERING_TEST_LISTED} more" if len(rest) > COVERING_TEST_LISTED else "") + ".")
    listing = {
        "id": f"covering-tests:{','.join(names)}", "file_path": ", ".join(names), "start_line": 1,
        "end_line": len(lines), "language": "text", "symbols": [], "content": "\n".join(lines),
        "_synthetic": "test_listing", "_retrieval_methods": ["exact_search"],
        "_retrieval_reasons": [f"Generated list of the tests that mention {label}"], "_evidence_plan": evidence_plan,
        "_relevance_score": 1.0,
    }
    return [*windows, listing]


COVERING_TESTS_PER_FILE = 3


def _rank_covering_tests(tests: list[dict], names: list[str], words: list[str]) -> list[dict]:
    """The order "which tests cover X?" shows tests in.

    Each name the test mentions counts by how rare it is among the tests
    found (``catch_exceptions`` in 3 tests outweighs ``CliRunner`` in 40); a
    name written in the test's own name (``test_catch_exceptions``) counts
    double that and comes before the question's other words in it, which
    only break ties. At most COVERING_TESTS_PER_FILE tests of one file come
    before another file's tests; the rest follow.
    """
    import math

    mentioning = {name: sum(1 for test in tests if name in test["mentions"]) for name in names}
    weight = {name: math.log(1 + len(tests) / count) for name, count in mentioning.items() if count}

    def score(test: dict) -> tuple:
        own = _name_words(str(test["name"]).rsplit(".", 1)[-1])
        mentioned = sum(weight.get(name, 0.0) for name in test["mentions"])
        in_name = sum(2 * weight.get(name, 0.0) for name in names
                      if all(any(_word_matches(item, part) for item in own) for part in _name_words(name)))
        carried = sum(1 for word in words if any(_word_matches(part, word) for part in own))
        return (-round(in_name + mentioned, 6), -carried, test["path"], test["line"])

    ranked = sorted(tests, key=score)
    first: list[dict] = []
    later: list[dict] = []
    per_file: dict[str, int] = {}
    for test in ranked:
        per_file[test["path"]] = per_file.get(test["path"], 0) + 1
        (first if per_file[test["path"]] <= COVERING_TESTS_PER_FILE else later).append(test)
    return [*first, *later]


# "What sets the default ...", "the default query parser": a question about
# what a setting is set to.
DEFAULT_VALUE_PATTERN = re.compile(r"\bdefaults?\b|\bdefaulted\b", re.IGNORECASE)
SETTING_LITERAL_WINDOWS = 4
SETTING_LITERAL_FILES = 6
_PHRASE_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*")


def _question_phrases(query: str) -> list[str]:
    """Runs of two or three words of the question ("query parser", "trust
    proxy") and hyphenated words ("x-powered-by"), lowercase, that could be
    a setting's name written as a string in the code. Grammar words never
    start or end one."""
    text = _without_file_paths(strip_answer_instructions(query))
    words = [word.lower() for word in _PHRASE_WORD.findall(text)]

    def edge(word: str) -> bool:
        return len(word) >= 3 and word not in QUERY_STOPWORDS and word not in _FUNCTION_WORDS

    phrases = [word for word in words if "-" in word and edge(word)]
    for size in (2, 3):
        for start in range(len(words) - size + 1):
            run = words[start:start + size]
            if edge(run[0]) and edge(run[-1]) and all("-" not in word for word in run):
                phrases.append(" ".join(run))
    return list(dict.fromkeys(phrases))[:24]


def _literal_pattern(phrase: str) -> re.Pattern:
    """A string literal that is ``phrase``, or ``phrase`` and one more word
    (``'query parser'``, ``'query parser fn'``): a name, not a sentence that
    happens to contain the words."""
    body = r"[\s_-]+".join(re.escape(word) for word in phrase.split())
    extra = r"(?:[\s_-]+[A-Za-z0-9]+)?"
    return re.compile(rf"""(['"`]){extra}{body}{extra}\1""", re.IGNORECASE)


# A literal used as a key with a value: ``set('query parser', 'simple')``
# (the first argument of a call), ``'etag fn': ...``, ``case 'trust proxy':``.
# An element of a list (``"trust_env",`` in ``__attrs__``, a command-line
# option's names) is not given a value.
_KEY_WITH_VALUE = re.compile(r"""^\s*:|^\s*\)\s*[:{]""")
_CALL_FIRST_ARGUMENT = re.compile(r"""\(\s*$""")


def _literal_given_value(line: str, match: re.Match) -> bool:
    after = line[match.end():]
    return bool(_KEY_WITH_VALUE.match(after)) or (
        after.lstrip().startswith(",") and bool(_CALL_FIRST_ARGUMENT.search(line[:match.start()])))


_TEST_TITLE = re.compile(r"""^\s*(?:it|test|specify)\s*\(\s*(['"`])(.+?)\1|^\s*(?:async\s+)?def\s+(test_\w+)""")


def _best_titled_test(lines: dict[int, str], query: str) -> tuple[int, int, str] | None:
    """``(first, last, title)`` of the test whose title shares the most words
    (two or more) with the question, at most 12 lines."""
    wanted = [word for word in (word.lower() for word in _PHRASE_WORD.findall(_without_file_paths(query)))
              if len(word) >= 4 and word not in QUERY_STOPWORDS and "-" not in word]
    best: tuple[int, int, str] | None = None
    best_score = 1
    for number in sorted(lines):
        match = _TEST_TITLE.match(lines[number])
        if not match:
            continue
        title = match.group(2) or match.group(3)
        words = set(_name_words(title))
        score = sum(1 for want in dict.fromkeys(wanted) if any(_word_matches(word, want) for word in words))
        if score > best_score:
            best_score = score
            best = (number, min(_declaration_extent(lines, number), number + 11), title)
    return best


async def setting_literal_evidence(store, repo_id: str, query: str, evidence_plan: dict, *,
                                   staging_prefix: str | None = None) -> list[Dict]:
    """Where a setting the question names is set and read, when the code
    names it as a string (``app.set('query parser', 'simple')``).

    A run of the question's words that the code writes as a string literal
    in a few files is a name of the code (a setting, an option, a header),
    whatever the wording: the lines holding that literal, code before tests
    and lines that give it a value first, are shown as small windows. What
    sets a default is often one line no ranked section reaches.
    """
    from retrieval.code_search import enclosing_declaration, evidence_candidate_rows, row_lines

    phrases = _question_phrases(query)
    if not phrases:
        return []
    try:
        rows, _ = await evidence_candidate_rows(store, repo_id, phrases, staging_prefix=staging_prefix, limit=80)
    except Exception as error:
        logger.debug("Setting literal search failed (%s)", type(error).__name__)
        return []
    rows = exclude_staged(rows, staging_prefix)
    allowed = _evidence_scope(evidence_plan)
    found: dict[str, dict[str, dict[int, bool]]] = {}
    for phrase in phrases:
        pattern = _literal_pattern(phrase)
        hits: dict[str, dict[int, bool]] = {}
        for path, number, line in row_lines(rows):
            match = pattern.search(line) if len(line) <= 300 and allowed(path) and not is_doc_path(path) else None
            if match:
                hits.setdefault(path, {})[number] = _literal_given_value(line, match)
        # A literal in a few files, at least one of them code, names one
        # thing; a phrase written in many files is ordinary text.
        # A literal given a value in code (``set('query parser', ...)``) is
        # a setting's name.
        if hits and len(hits) <= SETTING_LITERAL_FILES and any(
                not is_test_path(path) and any(lines.values()) for path, lines in hits.items()):
            found[phrase] = hits
    # The longest phrase found names the setting: "session cookie samesite"
    # is SESSION_COOKIE_SAMESITE, and the shorter "session cookie" it holds
    # would only add its neighbours (SESSION_COOKIE_DOMAIN, ..._PATH).
    for phrase in sorted(found, key=len):
        if any(phrase != other and f" {phrase} " in f" {other} " for other in found):
            found.pop(phrase, None)
    if not found:
        return []
    merged: dict[str, dict[int, bool]] = {}
    for hits in found.values():
        for path, lines in hits.items():
            for number, valued in lines.items():
                merged.setdefault(path, {})[number] = merged.get(path, {}).get(number, False) or valued
    ordered = sorted(merged, key=lambda path: (is_test_path(path), -sum(merged[path].values()), -len(merged[path]), path))
    planned: list[tuple[str, int, int, list[int]]] = []
    for path in ordered:
        groups = _group_lines(list(merged[path]), context=2, max_lines=12)
        planned.extend((path, first, last, matched) for first, last, matched in groups)
    # Code before tests, the windows that give the literal a value first.
    planned.sort(key=lambda item: (is_test_path(item[0]), not any(merged[item[0]][number] for number in item[3])))
    planned = planned[:SETTING_LITERAL_WINDOWS]
    test_paths = [path for path in ordered if is_test_path(path)][:2] if is_impact_question(query) else []
    files, outlines = await _read_files(store, repo_id, list(dict.fromkeys(
        [*(item[0] for item in planned), *test_paths])), staging_prefix)
    label = ", ".join(f"'{phrase}'" for phrase in found)
    windows: list[Dict] = []
    tests: list[Dict] = []
    # "What would break?": in a test file that sets the literal, the test
    # whose title shares the most words with the question (``should default
    # to parse simple keys``) is the one a changed default breaks.
    for path in test_paths:
        found_test = _best_titled_test(files.get(path) or {}, query)
        if found_test and not any(item[0] == path and item[1] <= found_test[0] <= item[2] for item in planned):
            first, last, title = found_test
            window = _reserved_window(path, files.get(path) or {}, first, last,
                                      f"Test in a file that sets {label}, titled like the question: \"{title}\"",
                                      evidence_plan)
            if window:
                tests.append(window)
                break
    for path, first, last, matched in planned:
        enclosing = list(dict.fromkeys(
            name for name in (enclosing_declaration(outlines.get(path) or [], number) for number in matched) if name))
        valued = [number for number in matched if merged[path][number]]
        reason = f"Exact search for the string {label}: {_line_list(matched)}" + (
            f" ({_line_list(valued)} give{'s' if len(valued) == 1 else ''} it a value)" if valued else "") + (
            f", inside {', '.join(f'`{name}`' for name in enclosing)}" if enclosing else "")
        window = _reserved_window(path, files.get(path) or {}, first, last, reason, evidence_plan)
        if window:
            window["symbols"] = enclosing
            windows.append(window)
    windows.extend(tests)
    if windows:
        evidence_plan["setting_literals"] = list(found)
    return windows


_CONSTANT_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
DEFAULT_CONSTANT_WINDOWS = 3


async def default_constant_evidence(store, repo_id: str, query: str, evidence_plan: dict, *,
                                    staging_prefix: str | None = None) -> list[Dict]:
    """The module constants that hold a default the question asks about:
    ``DEFAULT_POOLSIZE = 10`` and ``DEFAULT_RETRIES = 0`` for "the default
    connection pool size and retry count". A top-level constant whose name
    has DEFAULT is shown as a small window (code only) when the question's
    words name the rest of it: a word in either form (retry/RETRIES), a
    word the name shortens (MAX for maximum), or two adjacent words joined
    ("pool size" is POOLSIZE); one part may go unstated ("the default
    redirects" is DEFAULT_MAX_REDIRECTS, "the default timeout" is
    DEFAULT_TIMEOUT_CONFIG). Constants naming more of the question come
    first."""
    from ingest.chunker import top_level_assignment
    from retrieval.code_search import evidence_candidate_rows, row_lines

    text = _without_file_paths(strip_answer_instructions(query))
    words = [word.lower() for word in re.findall(r"[A-Za-z][A-Za-z0-9]*", text)]
    content = [word for word in words if len(word) >= 3 and word not in QUERY_STOPWORDS
               and not DEFAULT_VALUE_PATTERN.fullmatch(word)]
    joined = {first + second: {first, second} for first, second in zip(words, words[1:])
              if len(first) >= 3 and len(second) >= 3 and first not in QUERY_STOPWORDS}
    said = {**{word: {word} for word in content}, **joined}
    wanted = list(said)
    if not wanted:
        return []
    # One full-text query: DEFAULT near a word's prefix (DEFAULT_MAX_REDIRECTS
    # for "redirect*", DEFAULT_RETRIES for "retr*").
    prefixes = list(dict.fromkeys(_search_prefix(word) for word in content))[:16]
    expression = " OR ".join(f"content : NEAR(default {prefix}*, 2)" for prefix in prefixes)
    try:
        rows, _ = await evidence_candidate_rows(store, repo_id, [f"default {word}" for word in wanted][:24],
                                                staging_prefix=staging_prefix, limit=60, expression=expression or None)
    except Exception as error:
        logger.debug("Default constant search failed (%s)", type(error).__name__)
        return []
    candidates: list[tuple[str, int, str, int, set[str], bool]] = []
    for path, number, line in row_lines(exclude_staged(rows, staging_prefix)):
        match = top_level_assignment(line)
        if (not match or not _CONSTANT_NAME.fullmatch(match.group("name"))
                or is_test_path(path) or is_doc_path(path) or is_overview_file(path)):
            continue
        parts = match.group("name").lower().split("_")
        rest = [part for part in parts if part != "default"]
        words_of = [{source for word in wanted if _names_part(part, word) for source in said[word]} for part in rest]
        named = sum(1 for sources in words_of if sources)
        if "default" in parts and named and len(rest) - named <= 1:
            candidates.append((path, number, match.group("name"), 2 * named - len(rest),
                               set().union(*words_of), named == len(rest)))
    # A name the question says whole wins over one that leaves a part
    # unstated for the same words (POOLSIZE, not POOL_TIMEOUT, for "pool size").
    complete = set().union(*(item[4] for item in candidates if item[5])) if candidates else set()
    found: dict[str, dict[int, tuple[str, int]]] = {}
    for path, number, name, score, sources, whole in candidates:
        if whole or not sources <= complete:
            found.setdefault(path, {})[number] = (name, score)
    if not found:
        return []
    best = {path: max(score for _, score in lines.values()) for path, lines in found.items()}
    planned = sorted(((path, first, last, matched) for path in found
                      for first, last, matched in _group_lines(list(found[path]), context=1)),
                     key=lambda item: (-max(found[item[0]][number][1] for number in item[3]), -best[item[0]], item[0],
                                       item[1]))[:DEFAULT_CONSTANT_WINDOWS]
    files, _ = await _read_files(store, repo_id, list(dict.fromkeys(item[0] for item in planned)), staging_prefix)
    windows: list[Dict] = []
    for path, first, last, matched in planned:
        names = ", ".join(f"`{found[path][number][0]}`" for number in matched)
        window = _reserved_window(path, files.get(path) or {}, first, last,
                                  f"Declares {names}, the default{'s' if len(matched) > 1 else ''} the question asks "
                                  f"about ({_line_list(matched)})", evidence_plan)
        if window:
            windows.append(window)
    return windows


def _reserved_window(path: str, lines: dict[int, str], first: int, last: int, reason: str,
                     evidence_plan: dict) -> Dict | None:
    """A small exact-search window the context budget keeps (a setting's
    line, a default constant, the test a changed default breaks)."""
    window = _evidence_window(path, lines, first, last, language=None, label=None, method="exact_search",
                              reason=reason, evidence_plan=evidence_plan)
    if window:
        window["_reserve_budget"] = True
    return window


def _search_prefix(word: str) -> str:
    """A full-text prefix that finds every form of ``word``: retry -> retr
    (retries), redirects -> redirect."""
    from retrieval import provenance

    stem = provenance.word_stem(word)
    return stem[:-1] if stem.endswith("y") and len(stem) > 4 else stem


def _names_part(part: str, word: str) -> bool:
    """A constant's name part said by a question word: the same word in
    another form, or a shortening of it (MAX for maximum, CONN for
    connections; 3+ letters)."""
    return _word_matches(part, word, abbreviations=False) or (len(part) >= 3 and word.startswith(part))


async def exact_question_evidence(store, repo_id: str, query: str, evidence_plan: dict, *,
                                  staging_prefix: str | None = None) -> tuple[list[Dict], list[Dict]]:
    """The exact-search evidence a question needs: ``(lead, docs)``.

    ``lead`` (every matching line, subclasses and overrides) answers the
    question itself and goes first; ``docs`` (documentation that mentions
    the name a change question is about) supports it and follows the best
    ranked sections.
    """
    jobs: dict[str, object] = {}
    if is_exhaustive_question(query):
        jobs["usages"] = exhaustive_usage_evidence(store, repo_id, query, evidence_plan, staging_prefix=staging_prefix)
    elif question_wants_tests(query) and not extract_requested_file_paths(query) and _code_written_names(query):
        jobs["tests"] = covering_test_evidence(store, repo_id, query, evidence_plan, staging_prefix=staging_prefix)
    if SUBCLASS_QUESTION_PATTERN.search(query):
        jobs["subclasses"] = subclass_evidence(store, repo_id, query, evidence_plan, staging_prefix=staging_prefix)
    if is_impact_question(query):
        jobs["docs"] = doc_mention_evidence(store, repo_id, query, evidence_plan, staging_prefix=staging_prefix)
    if is_impact_question(query) or DEFAULT_VALUE_PATTERN.search(query):
        jobs["settings"] = setting_literal_evidence(store, repo_id, query, evidence_plan, staging_prefix=staging_prefix)
    if DEFAULT_VALUE_PATTERN.search(query):
        jobs["defaults"] = default_constant_evidence(store, repo_id, query, evidence_plan, staging_prefix=staging_prefix)
    lead: list[Dict] = []
    docs: list[Dict] = []
    if not jobs:
        return lead, docs
    for key, result in zip(jobs, await asyncio.gather(*jobs.values(), return_exceptions=True)):
        if isinstance(result, Exception):
            logger.warning("Exact evidence search failed for %s (%s)", repo_id, type(result).__name__)
            continue
        (docs if key == "docs" else lead).extend(result)
    return lead, docs


# ---------------------------------------------------------------------------
# Code search, symbol usages, and the repository map
# ---------------------------------------------------------------------------


async def search_code(
    store,
    repo_id: str,
    query: str,
    *,
    limit: int = 30,
    staging_prefix: str | None = None,
) -> list[dict]:
    """Instant exact search across the indexed source (no model call).

    A thin wrapper kept for existing callers: ``retrieval.code_search`` owns
    the implementation and returns one entry per file with every matching line.
    """
    from retrieval.code_search import search_code as search_lines

    found = await search_lines(store, repo_id, query, limit=limit, staging_prefix=staging_prefix)
    return found["results"]


async def find_symbol_usages(
    store,
    repo_id: str,
    symbols: list[str],
    *,
    exclude_paths: set[str] | None = None,
    limit: int = 12,
    staging_prefix: str | None = None,
) -> list[dict]:
    """Return chunks that reference exact identifiers (callers, importers)."""
    names = [name for name in dict.fromkeys(_FTS_TERM_CLEAN.sub("", str(symbol)) for symbol in symbols) if len(name) >= 3][:8]
    if not names:
        return []
    expression = " OR ".join(f'"{name.lower()}"' for name in names)
    rows = await store.fetch_all(
        "SELECT c.id, c.file_path, c.start_line, c.end_line, c.language, c.symbols, c.content FROM chunks_fts "
        "JOIN chunks c ON c.rowid = chunks_fts.rowid WHERE chunks_fts MATCH ? AND c.repo_id = ? "
        "ORDER BY bm25(chunks_fts, 1.0, 4.0) ASC LIMIT ?",
        [expression, repo_id, max(1, limit) * 4],
    )
    excluded = exclude_paths or set()
    results: list[dict] = []
    seen: set[str] = set()
    for row in exclude_staged(rows, staging_prefix):
        path = str(row.get("file_path") or "")
        if not path or path in excluded or path in seen or is_overview_file(path):
            continue
        content = str(row.get("content") or "")
        if not any(re.search(rf"\b{re.escape(name)}\b", content) for name in names):
            continue
        seen.add(path)
        results.append(row)
        if len(results) >= limit:
            break
    return results


_REPO_MAP_CACHE: dict[str, tuple[float, dict]] = {}
_REPO_MAP_TTL_SECONDS = 120.0


def invalidate_repo_map(repo_id: str) -> None:
    from retrieval import provenance

    _REPO_MAP_CACHE.pop(repo_id, None)
    _CONVENTION_CACHE.pop(repo_id, None)
    _PROJECT_WORDS_CACHE.pop(repo_id, None)
    # Re-indexing can change the manifests too.
    provenance.invalidate(repo_id)


async def build_repo_map(store, repo_id: str) -> dict:
    """A compact directory tree of the indexed files, cached briefly.

    The text form is added to every answer prompt so the model can name exact
    folders; the structured form powers the repository overview.
    """
    import time as _time

    cached = _REPO_MAP_CACHE.get(repo_id)
    now = _time.monotonic()
    if cached and now - cached[0] < _REPO_MAP_TTL_SECONDS:
        return cached[1]
    rows = await store.fetch_all(
        "SELECT file_path, byte_size FROM repo_files WHERE repo_id = ? ORDER BY file_path LIMIT 25000", [repo_id]
    )
    if not rows:
        rows = await store.fetch_all(
            "SELECT DISTINCT file_path, 0 AS byte_size FROM chunks WHERE repo_id = ? ORDER BY file_path LIMIT 25000",
            [repo_id],
        )
    directories: dict[str, dict] = {}
    root_files: list[str] = []
    extensions: dict[str, int] = defaultdict(int)
    for row in rows:
        path = str(row.get("file_path") or "")
        if not path:
            continue
        size = int(row.get("byte_size") or 0)
        parts = path.split("/")
        extension = path.rsplit(".", 1)[-1].lower() if "." in parts[-1] else parts[-1].lower()
        extensions[extension] += 1
        if len(parts) == 1:
            root_files.append(path)
            continue
        for depth in range(1, min(len(parts), 4)):
            prefix = "/".join(parts[:depth])
            entry = directories.setdefault(prefix, {"path": prefix, "files": 0, "bytes": 0, "depth": depth})
            entry["files"] += 1
            entry["bytes"] += size

    def children(prefix: str, depth: int) -> list[dict]:
        found = [
            entry for path, entry in directories.items()
            if entry["depth"] == depth and (depth == 1 or path.startswith(prefix + "/"))
        ]
        return sorted(found, key=lambda entry: (-entry["files"], entry["path"]))

    tree = []
    for top in children("", 1):
        node = {"path": top["path"], "files": top["files"], "bytes": top["bytes"], "children": []}
        for second in children(top["path"], 2)[:12]:
            node["children"].append({
                "path": second["path"], "files": second["files"], "bytes": second["bytes"],
                "children": [
                    {"path": third["path"], "files": third["files"], "bytes": third["bytes"], "children": []}
                    for third in children(second["path"], 3)[:8]
                ],
            })
        tree.append(node)

    budget = max(400, int(settings.repo_map_max_characters))
    lines = [f"{len(rows):,} indexed files."]
    if root_files:
        lines.append("Root files: " + ", ".join(sorted(root_files)[:15]))
    for node in tree:
        lines.append(f"{node['path']}/ ({node['files']} files)")
        for child in node["children"][:8]:
            lines.append(f"  {child['path']}/ ({child['files']})")
            for grandchild in child["children"][:4]:
                lines.append(f"    {grandchild['path']}/ ({grandchild['files']})")
    text_lines: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > budget:
            text_lines.append("  …")
            break
        text_lines.append(line)
        used += len(line) + 1
    result = {
        "total_files": len(rows),
        "root_files": sorted(root_files)[:60],
        "tree": tree[:40],
        # Every extension is kept so language percentages are computed over
        # all indexed files; display code truncates, not this map.
        "extensions": dict(sorted(extensions.items(), key=lambda item: (-item[1], item[0]))),
        "text": "\n".join(text_lines),
    }
    _REPO_MAP_CACHE[repo_id] = (now, result)
    if len(_REPO_MAP_CACHE) > 256:
        oldest = min(_REPO_MAP_CACHE, key=lambda key: _REPO_MAP_CACHE[key][0])
        _REPO_MAP_CACHE.pop(oldest, None)
    return result
