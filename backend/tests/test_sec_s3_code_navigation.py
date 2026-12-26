"""Repository text that used to make symbol search or the dependency index raise."""

import unittest

from retrieval import provenance
from retrieval.code_search import symbol_match_tier


class SymbolCaseLength(unittest.TestCase):
    def test_names_that_grow_when_lowercased_do_not_raise(self):
        # "İ".lower() is two characters, so offsets differ from the name's.
        self.assertEqual(symbol_match_tier("İİİİfoo", "foo"), 4)
        self.assertEqual(symbol_match_tier("İİİİ_foo", "foo"), 3)
        self.assertEqual(symbol_match_tier("İİxFoo", "foo"), 3)

    def test_plain_names_keep_their_tiers(self):
        self.assertEqual(symbol_match_tier("_set_timeout", "timeout"), 3)
        self.assertEqual(symbol_match_tier("ParamType", "Type"), 3)
        self.assertEqual(symbol_match_tier("subtype", "type"), 4)


class NestedManifest(unittest.TestCase):
    def test_deeply_nested_package_json_has_no_name(self):
        self.assertIsNone(provenance._manifest_project_name("package.json", "[" * 200000))


if __name__ == "__main__":
    unittest.main()
