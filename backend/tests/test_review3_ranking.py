"""Regressions from the third independent review (general ranking, caeedab..HEAD).

* The "declares a question word" vote lifts at most two sections, the most
  specific first: one name made of several question words
  (``register_error_handler`` for "register an error handler") beats a
  file that merely declares many ``register_*`` names. Naming conventions
  are not topics: a first word that opens a large share of the repository's
  declarations (``test_*``), accessor verbs (get/set/handle) and the
  repository's own name.
* Keyword candidates keep the best tests and docs beside the code instead of
  ordering them after it, and documents that dominate the keyword evidence
  ("the recommended project layout") or a release-history question ("which
  version removed app.del") are not demoted below every code match.
* A bare shared file name (``__init__.py``) is chosen by the question's other
  words in the candidates' text before the package's main file; when that
  leaves several, all stay.
* Keyword-less method signatures are a JavaScript/TypeScript shape; in Java,
  Rust, PHP or Python files ``synchronized (lock) {`` or ``match (a, b) {``
  is control flow, not a declaration.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from api.query_router import build_context_with_coverage
from retrieval import retriever
from retrieval.code_search import file_outline, line_declaration
from test_import_following import ImportFollowingStoreCase, _covering, _line_of


class KeywordlessMethodLanguageTests(unittest.TestCase):
    def test_control_flow_in_other_languages_is_not_a_method(self):
        for line, path in (("        synchronized (lock) {", "src/Cache.java"),
                           ("        foreach (var item in items) {", "src/Cache.cs"),
                           ("        using (var stream = File.Open(path)) {", "src/Cache.cs"),
                           ("    match (a, b) {", "src/lib.rs"),
                           ("    elseif ($a) {", "src/a.php"),
                           ("    print(x) {", "tool.py"),
                           ("    assert(x) {", "src/check.kt")):
            self.assertIsNone(line_declaration(line, path), (line, path))
        self.assertEqual(line_declaration("\tasync #retry(): Promise<void> {", "source/core/Ky.ts"), ("retry", "method"))
        self.assertEqual(line_declaration("  render(props) {", "src/view.jsx"), ("render", "method"))

    def test_outlines_of_other_languages_have_no_control_flow_methods(self):
        java = "class Cache {\n    void put() {\n        synchronized (lock) {\n            x();\n        }\n    }\n}\n"
        names = [entry["name"] for entry in file_outline(java, "src/Cache.java")]
        self.assertNotIn("synchronized", names)
        rust = "fn pick(a: u8, b: u8) -> u8 {\n    match (a, b) {\n        _ => 0,\n    }\n}\n"
        self.assertNotIn("match", [entry["name"] for entry in file_outline(rust, "src/lib.rs")])


if __name__ == "__main__":
    unittest.main()
