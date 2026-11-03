"""Regressions from the fourth independent review (rounds 8-9 did not generalise).

* Release history is a past event about a named thing, the changelog,
  release notes or a release by number; "which Python versions does httpx
  support and where would I change that?" asks what is supported now (the
  manifest), so the changelog is neither admitted nor ranked up for it. A
  version number alone admits the changelog without ranking it up.

Database tests use a temporary embedded libSQL file seeded through the real
chunker (see test_import_following.py). No network.
"""

import unittest

from retrieval import retriever


class ReleaseHistoryTests(unittest.TestCase):
    def test_support_and_requirement_questions_are_not_history(self):
        for question in ("Which Python versions does httpx support and where would I change that?",
                         "Which Node.js versions does express support and where would I change that?",
                         "Which Node versions are supported and how do I add Node 24 to the engines field?",
                         "What version of urllib3 is required, and where would I change the pin?",
                         "Which Python versions does requests support, and where would I change the minimum?",
                         "Which release of urllib3 does requests need, and what changed to require it?"):
            self.assertFalse(retriever.is_release_history_question(question), question)
            plan = retriever.build_evidence_plan(question)
            self.assertFalse(plan["changelog_allowed"], question)
            self.assertFalse(plan["changelog_boost"], question)

    def test_history_questions_rank_the_changelog(self):
        for question in ("When was support for Python 3.7 dropped?",
                         "When was res.redirect('back') support removed?",
                         "What changed in the 0.27.0 release?",
                         "Which version removed app.del and what replaced it?",
                         "When did express drop the app.del alias?",
                         "What do the release notes say about zstd?"):
            self.assertTrue(retriever.is_release_history_question(question), question)
            self.assertTrue(retriever.build_evidence_plan(question)["changelog_boost"], question)

    def test_a_version_number_admits_the_changelog_without_ranking_it_up(self):
        plan = retriever.build_evidence_plan("Does 0.28 still accept the proxies argument?")
        self.assertTrue(plan["changelog_allowed"])
        self.assertFalse(plan["changelog_boost"])


if __name__ == "__main__":
    unittest.main()
