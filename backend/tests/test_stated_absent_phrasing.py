"""An answer that says a named path is not where the code lives must not be
shown as presenting that path as existing (red-team finding N2).

Run with: venv/bin/python -m unittest tests.test_stated_absent_phrasing
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.answer_trust import names_presented_as_existing, stated_absent

PATH = "lib/router/index.js"


class SubjectNotInPathTests(unittest.TestCase):
    def test_a_subject_that_is_not_in_the_path(self):
        answer = ("Routing is not in `lib/router/index.js`: it comes from the external `router` "
                  "package (`package.json:57`).")
        self.assertTrue(stated_absent(answer, PATH))
        self.assertNotIn(PATH, names_presented_as_existing(answer))

    def test_contractions_and_plurals(self):
        self.assertTrue(stated_absent("Routing isn't in `lib/router/index.js` any more.", PATH))
        self.assertTrue(stated_absent("The handlers aren't in `lib/router/index.js`.", PATH))
        self.assertTrue(stated_absent("Routing was not under `lib/router/index.js` in this version.", PATH))

    def test_no_longer_lives_in(self):
        answer = "Routing no longer lives in `lib/router/index.js`; it moved to the `router` package."
        self.assertTrue(stated_absent(answer, PATH))
        self.assertTrue(stated_absent("`lib/router/index.js` no longer exists in this version.", PATH))

    def test_the_phrasings_already_recognised_still_are(self):
        self.assertTrue(stated_absent("`lib/router/index.js` is not in this repository.", PATH))
        self.assertTrue(stated_absent("`lib/router/index.js` and `lib/router/route.js` do not exist in this version.", PATH))
        self.assertTrue(stated_absent("There is no `lib/router/index.js` in this version.", PATH))

    def test_a_path_presented_as_real_is_still_presented(self):
        # The answer describes the file as if it exists: the warning must stay.
        self.assertFalse(stated_absent("`lib/router/index.js` defines the Router and its `handle` method.", PATH))
        self.assertFalse(stated_absent("Routing lives in `lib/router/index.js`, which is not in sync with `lib/router/route.js`.", PATH))
        # Mentioned as absent once and as real once: still presented.
        mixed = ("Routing is not in `lib/express.js`. `lib/router/index.js` handles every request; "
                 "start at its `handle` function.")
        self.assertFalse(stated_absent(mixed, PATH))
        self.assertIn(PATH, names_presented_as_existing(mixed))


if __name__ == "__main__":
    unittest.main()
