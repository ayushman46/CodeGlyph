"""Method detection must stay fast on padded lines of an untrusted file."""
import time
import unittest

from ingest.chunker import CLASS_METHOD_REGEX, extract_symbols

PAD = " " * 12_000


class MethodPatternTests(unittest.TestCase):
    def test_padded_lines_do_not_backtrack(self):
        for line in ("  " + PAD + "1", "  static" + PAD + "1", "  a" + PAD + "x", "  a()" + PAD + "x"):
            with self.subTest(line=line[:12]):
                started = time.perf_counter()
                self.assertEqual(list(CLASS_METHOD_REGEX.finditer(line)), [])
                self.assertLess(time.perf_counter() - started, 0.5)

    def test_ordinary_methods_are_still_found(self):
        source = "\n".join((
            "class A {", "  static async load(id) {", "  }", "  get(key) {", "  }", "  get size() {", "  }",
            "  *items ( a, b ) {", "  }", "  #hidden(): Map<string, number> {", "  }", "\tstatic (x) {", "\t}", "}",
        ))
        found = [match.group(1) for match in CLASS_METHOD_REGEX.finditer(source)]
        self.assertEqual(found, ["load", "get", "size", "items", "hidden", "static"])
        self.assertIn("load", extract_symbols(source, "js"))


if __name__ == "__main__":
    unittest.main()
