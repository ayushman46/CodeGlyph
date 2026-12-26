"""Hostile repository text must not stall or abort the import scan."""

import os
import subprocess
import sys
import tempfile
import unittest

from ingest.dependencies import (
    DependencyScanner,
    build_js_resolver_from_texts,
    build_manifest_and_dependency_manifest,
)

DEEP_JSON = '{"a":' + "[" * 200_000 + "]" * 200_000 + "}"


class HostileImportScanTests(unittest.TestCase):
    def test_padded_import_and_export_lines_scan_quickly(self):
        # A child process, because a backtracking regex cannot be interrupted.
        script = (
            "from ingest.dependencies import DependencyScanner\n"
            "s = DependencyScanner({'a.js', 'b.js'})\n"
            "s.scan_lines('a.js', ['import' + ' ' * 19000 + 'x', 'export' + ' ' * 19000 + 'x'] * 20)\n"
        )
        backend = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        subprocess.run([sys.executable, "-c", script], cwd=backend, check=True, timeout=5)

    def test_ordinary_import_forms_still_resolve(self):
        scanner = DependencyScanner({"a.js", "b.js"})
        scanner.scan_lines("a.js", [
            "import b from './b'\n", "import   {b}from './b'\n", "import * as b   from \"./b\"\n",
            "export   * from './b'\n", "export {b} from './b'\n",
        ])
        self.assertEqual([edge["line_number"] for edge in scanner.edges], [1, 2, 3, 4, 5])

    def test_deeply_nested_config_is_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as root:
            paths = []
            for name, text in (("package.json", DEEP_JSON), ("tsconfig.json", DEEP_JSON),
                               ("a.js", "import b from './b'\n"), ("b.js", "")):
                paths.append(os.path.join(root, name))
                with open(paths[-1], "w", encoding="utf-8") as handle:
                    handle.write(text)
            manifest, edges = build_manifest_and_dependency_manifest(paths, root)
        self.assertEqual(len(manifest), 4)
        self.assertEqual([edge["target_file"] for edge in edges], ["b.js"])

    def test_deeply_nested_indexed_config_is_skipped(self):
        resolver = build_js_resolver_from_texts([("package.json", DEEP_JSON), ("tsconfig.json", DEEP_JSON)])
        self.assertFalse(resolver)


if __name__ == "__main__":
    unittest.main()
