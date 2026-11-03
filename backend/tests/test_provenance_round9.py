"""Regressions from simulated customer round 9 of provenance-checked answers.

* A name the question writes as code that a named file neither declares
  nor imports by name, while the file has a local star import, is bound by
  that star import: "httpx/_transports/__init__.py is only star imports.
  Where are `WSGITransport` and `MockTransport` defined?" follows them,
  whatever the wording (no "import"/"export" verb needed).

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from test_import_following import ImportFollowingStoreCase, _covering, _line_of, _methods
from test_provenance_round8 import TRANSPORTS


STAR_TRANSPORTS = {
    **TRANSPORTS,
    "httpx/_transports/__init__.py": TRANSPORTS["httpx/_transports/__init__.py"].replace(
        "from .mock import *\n", "from .mock import *\nfrom .wsgi import *\n").replace(
        "    \"WSGIByteStream\",\n", "    \"WSGITransport\",\n"),
    "httpx/_transports/wsgi.py": (
        "from .base import BaseTransport\n\n__all__ = [\"WSGITransport\"]\n\n\n"
        "class WSGITransport(BaseTransport):\n    def __init__(self, app):\n        self.app = app\n"
    ),
    "httpx/__init__.py": (
        "from ._transports import *\n\n"
        "__all__ = [\n    \"MockTransport\",\n    \"WSGITransport\",\n]\n"
    ),
}

class StarBoundNameTests(ImportFollowingStoreCase):
    async def test_names_written_as_code_are_followed_through_star_imports_without_import_wording(self):
        repo_id = await self.add_repo(STAR_TRANSPORTS)
        chunks = await self.retrieve(
            repo_id, "httpx/_transports/__init__.py is only star imports. Where are `WSGITransport` and "
                     "`MockTransport` actually defined?")
        for path, needle in (("httpx/_transports/wsgi.py", "class WSGITransport"),
                             ("httpx/_transports/mock.py", "class MockTransport")):
            found = _covering(chunks, path, _line_of(STAR_TRANSPORTS[path], needle))
            self.assertTrue(found, needle)
            self.assertIn("imported_definition", _methods(found))

    async def test_two_star_hops_from_the_package_entry_file(self):
        repo_id = await self.add_repo(STAR_TRANSPORTS)
        chunks = await self.retrieve(repo_id, "Where is `WSGITransport` defined? httpx/__init__.py lists it.")
        found = _covering(chunks, "httpx/_transports/wsgi.py",
                          _line_of(STAR_TRANSPORTS["httpx/_transports/wsgi.py"], "class WSGITransport"))
        self.assertTrue(found)
        self.assertIn("via httpx/_transports/__init__.py", found[0]["_retrieval_reasons"][0])

    async def test_a_name_the_file_declares_itself_is_not_followed(self):
        repo_id = await self.add_repo(STAR_TRANSPORTS)
        chunks = await self.retrieve(repo_id, "Explain `MockTransport` in httpx/_transports/mock.py")
        self.assertFalse({"imported_definition", "import_map"} & _methods(chunks))


if __name__ == "__main__":
    unittest.main()
