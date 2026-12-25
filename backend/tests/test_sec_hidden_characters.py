"""Hidden and bidirectional characters cannot slip through the review ("Trojan Source").

A change that adds one to a file fails the editor's and the push-time checks,
and no path may contain one. Characters a file already had, a leading byte
order mark, emoji joiners and right-to-left text never block an edit.
The rule cases mirror frontend/src/lib/hiddenChars.test.mjs.
"""

import sys
import unittest
from unittest.mock import patch

import test_edit_quality_support as support
import test_pr_quality as pr
from agent.code_edit import CodeEditValidationError, hidden_character_findings, normalise_repository_path
from agent.editor import CodeEditor
from api.github_router import PushFileRequest

RLO, ZWSP, BOM = "\u202e", "\u200b", "\ufeff"
FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
PERSIAN = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"


def places(before, after):
    return [(entry["line"], entry["column"]) for entry in hidden_character_findings(before, after)]


class HiddenCharacterFindingsTests(unittest.TestCase):
    def test_reports_what_a_change_adds(self):
        self.assertEqual(places("a = 1\n", f"a = 1\n# \U0001f600 {RLO}note\n"), [(2, 5)])
        self.assertEqual(places("", f"x{ZWSP}y"), [(1, 2)])
        self.assertEqual(places(None, "clean\n"), [])
        self.assertIn("U+202E (right-to-left override)", hidden_character_findings("", RLO)[0]["message"])
        for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), *range(0x2060, 0x2065), 0x200B, 0xFEFF):
            self.assertEqual(places("", f"x{chr(code)}"), [(1, 2)], hex(code))

    def test_leaves_what_the_file_already_had_alone(self):
        before = f'greeting = "{RLO}shalom"\nlimit = 2\n'
        self.assertEqual(places(before, before.replace("limit = 2", "limit = 3")), [])
        self.assertEqual(places(before, before.replace("greeting", "welcome_text")), [])
        self.assertEqual(places(before, f'limit = 2\ngreeting = "{RLO}shalom"\n'), [])
        self.assertEqual(places(before, before.replace("\n", "\r\n")), [])
        self.assertEqual(places(before, before.replace("limit = 2", f"limit = 2 # {RLO}x")), [(2, 13)])
        self.assertEqual(len(places(before, before + before)), 1)
        self.assertEqual(len(places(before, f'greeting = "shalom"\nlimit = 2 # {RLO}\n')), 1)

    def test_ordinary_text_is_never_a_finding(self):
        text = f'{BOM}label = "{FAMILY}"\nword = "{PERSIAN}"\nname = "\u05e9\u05dc\u05d5\u05dd\u200f"\n'
        self.assertEqual(places("", text), [])
        self.assertEqual(places(f"{BOM}a\n", f"b\n{BOM}a\n"), [(2, 1)])

    def test_many_hidden_characters_stay_cheap_and_capped(self):
        self.assertEqual(len(hidden_character_findings(ZWSP * 50_000, ZWSP * 100_000)), 20)
        self.assertEqual(len(hidden_character_findings("", ZWSP * 100, limit=None)), 100)


class HiddenPathTests(unittest.TestCase):
    def test_paths_with_hidden_characters_are_rejected(self):
        for path in (f"src/{RLO}gnp.js", f"src/ad{ZWSP}min.py", f"{BOM}src/app.py"):
            with self.subTest(path=ascii(path)), self.assertRaises(CodeEditValidationError):
                normalise_repository_path(path)

    def test_existing_emoji_and_persian_names_stay_valid(self):
        for path in (f"docs/{FAMILY}.md", f"docs/{PERSIAN}.md"):
            self.assertEqual(normalise_repository_path(path), path)


DELAY = "source/utils/delay.ts"
OLD = "\t\t}, ms);\n\t});\n}"


def delay_edit(new):
    return support.code_edit([{"file_path": DELAY, "action": "modify", "summary": "Clamp the delay",
                               "changes": [{"old": OLD, "new": new}]}], title="Clamp the delay")


HIDDEN_EDIT = delay_edit(f"\t\t}}, ms); // {RLO}clamped\n\t}});\n}}")
CLEAN_EDIT = delay_edit("\t\t}, Math.max(0, ms));\n\t});\n}")


class EditorHiddenCharacterTests(support.KyEditorCase):
    def test_the_repair_round_is_asked_to_remove_it(self):
        result = self.edit(support.B2, [HIDDEN_EDIT, CLEAN_EDIT], evidence=self.evidence(DELAY))
        self.assertIn("U+202E", result.model.calls[1]["messages"][-1]["content"])
        self.assertNotIn(RLO, result.proposal["files"][0]["after"])
        self.assertNotIn("hidden_characters", [check["id"] for check in result.proposal["quality"]["checks"]])

    def test_one_that_survives_fails_the_proposal(self):
        result = self.edit(support.B2, [HIDDEN_EDIT, HIDDEN_EDIT], evidence=self.evidence(DELAY))
        check = self.check(result.proposal, "hidden_characters")
        self.assertEqual((check["status"], result.proposal["quality"]["status"]), ("fail", "fail"))
        self.assertEqual(check["files"][0]["file_path"], DELAY)
        self.assertTrue(result.markdown.startswith("> **Needs attention: hidden characters.**"), result.markdown[:200])

    def test_a_new_file_name_may_not_contain_a_joiner(self):
        editor = CodeEditor.__new__(CodeEditor)
        payload = {"files": [{"file_path": "src/ad\u200dmin.js", "action": "create", "content": "export {};\n"}]}
        with self.assertRaisesRegex(CodeEditValidationError, r"U\+200D"):
            editor._validate(payload, {}, {"src/ad\u200dmin.js"}, set())


class PushHiddenCharacterTests(pr.RouterTestCase):
    PATH = "src/retry.py"

    def blob_reads(self):
        return [path for method, path in self.github.requests if method == "GET" and "/git/blobs/" in path]

    def change(self, content, **fields):
        return self.request([PushFileRequest(file_path=self.PATH, new_content=content, file_sha=self.github.sha_of(self.PATH))], **fields)

    def test_an_added_character_needs_an_acknowledgement(self):
        content = pr.RETRY_PY_EDITED + f"# {RLO}note\n"
        response = self.http().post("/api/github/push-pr", json=self.change(content).model_dump())
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.headers["x-error-code"], "quality_failed")
        detail = response.json()["detail"]
        self.assertIn("1 file adds hidden characters", detail["message"])
        self.assertEqual((detail["files"][0]["line"], detail["files"][0]["column"]), (content.count("\n"), 3))
        self.assertIn("U+202E", detail["files"][0]["message"])
        self.assertEqual(self.github.writes, [])
        result = self.push(self.change(content, key="ack", acknowledge_quality=True))
        self.assertTrue(result["quality"]["acknowledged"])
        self.assertEqual(result["quality"]["files"][0]["causes"], ["hidden_characters"])

    def test_syntax_and_hidden_characters_are_both_named(self):
        response = self.http().post("/api/github/push-pr", json=self.change(pr.BROKEN_PY + f"# {RLO}\n").model_dump())
        self.assertIn("syntax errors and hidden characters", response.json()["detail"]["message"])
        self.assertEqual(len(response.json()["detail"]["files"]), 2)
        self.assertEqual(len(self.blob_reads()), 1)

    def test_a_character_the_file_already_had_passes(self):
        github = pr.FakeGitHub({self.PATH: f'WORD = "{RLO}shalom"\nLIMIT = 2\n'})
        with github.patched():
            self.github = github
            result = self.push(self.change(f'WORD = "{RLO}shalom"\nLIMIT = 3\n'))
        self.assertEqual(result["quality"]["status"], "pass")
        self.assertNotIn("causes", result["quality"]["files"][0])

    def test_an_unreadable_reviewed_revision_counts_everything_as_added(self):
        self.github.fail("GET", r"/git/blobs/", 404)
        response = self.http().post("/api/github/push-pr", json=self.change(pr.RETRY_PY_EDITED + f"# {ZWSP}\n").model_dump())
        self.assertEqual(response.status_code, 422)

    def test_the_check_does_not_depend_on_the_syntax_checker(self):
        with patch.dict(sys.modules, {"agent.quality": None}):
            response = self.http().post("/api/github/push-pr", json=self.change(pr.RETRY_PY_EDITED + f"# {RLO}\n").model_dump())
        self.assertEqual(response.status_code, 422)

    def test_ordinary_text_is_pushed_without_reading_the_reviewed_blob(self):
        result = self.push(self.change(pr.RETRY_PY_EDITED + f'LABEL = "{FAMILY} {PERSIAN}"\n'))
        self.assertEqual(result["quality"]["status"], "pass")
        self.assertEqual(self.blob_reads(), [])

    def test_paths_with_hidden_characters_are_refused(self):
        for path, action in ((f"src/{RLO}gnp.js", "create"), (f"src/{RLO}gnp.js", "modify"), ("src/ad\u200dmin.js", "create")):
            with self.subTest(path=ascii(path), action=action):
                item = {"file_path": path, "new_content": "x\n", "file_sha": "a" * 40, "action": action}
                response = self.http().post("/api/github/push-pr", json={"repo_name": pr.REPO_NAME, "edit_ticket": "t", "files": [item]})
                self.assertEqual(response.status_code, 422)
                self.assertIn("hidden character U+", response.json()["detail"])
        self.assertEqual(self.github.requests, [])


if __name__ == "__main__":
    unittest.main()
