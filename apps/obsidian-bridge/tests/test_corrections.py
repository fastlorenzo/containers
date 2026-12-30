"""Corrections on a disposable vault: what works, every refusal, races, and a crash at every step."""

import contextlib
import fcntl
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import threading
import unittest
import unittest.mock

from bridge import corrections as module
from bridge.corrections import NOT_YOURS, OPERATOR, usable_authors
from bridge.locking import LockUnavailable
from world import FIXED, KETTLE, NOTE, Crash, Refused, World, digest, vault_lock


class Works(World):
    def test_correct_and_undo(self):
        self.assertEqual(self.capture(), KETTLE)
        os.chmod(self.vault / KETTLE, 0o640)
        told = self.c.status("web", KETTLE)
        self.assertEqual((told["sha256"], told["corrections_left"], told["can_undo"]), (digest(NOTE.encode()), 5, False))
        done = self.fix(sha=told["sha256"])
        self.assertEqual(self.text(), FIXED)
        self.assertEqual((done["sha256"], done["corrections_left"], done["can_undo"]), (digest(FIXED.encode()), 4, True))
        info = os.stat(self.vault / KETTLE)
        self.assertEqual((stat.S_IMODE(info.st_mode), info.st_uid, info.st_nlink), (0o640, os.geteuid(), 1))
        back = self.c.undo("web", KETTLE, done["sha256"])
        self.assertEqual(self.text(), NOTE)
        self.assertFalse(back["can_undo"])
        self.refused("no correction to undo", self.c.undo, "web", KETTLE, back["sha256"])
        self.assertEqual([e["action"] for e in self.audit()], ["capture", "correct", "undo"])

    def test_several_corrections_are_undone_one_by_one(self):
        self.capture()
        self.fix()
        self.fix(old="100 degrees", new="100 °C")
        self.assertIn("100 °C", self.text())
        self.c.undo("web", KETTLE, self.sha())
        self.assertEqual(self.text(), FIXED)
        self.c.undo("web", KETTLE, self.sha())
        self.assertEqual(self.text(), NOTE)

    def test_records(self):
        self.capture()
        with self.assertLogs("obsidian-bridge", "INFO") as logs:
            self.fix()
            self.c.undo("web", KETTLE, self.sha())
        entry = self.audit()[1]
        self.assertEqual((entry["by"], entry["path"]), ("web", KETTLE))
        self.assertEqual((entry["sha_before"], entry["sha_after"]), (digest(NOTE.encode()), digest(FIXED.encode())))
        self.assertEqual((self.state / "versions" / entry["sha_before"]).read_text("utf8"), NOTE)
        for text in ("\n".join(logs.output), json.dumps(self.audit())):
            self.assertNotIn("boils", text)
            self.assertNotIn("degrees", text)

    def test_nothing_is_left_behind_and_versions_go_after_30_days(self):
        self.capture()
        self.fix()
        self.assertEqual(os.listdir(self.state / "tmp"), [])
        self.assertFalse((self.state / "journal.json").exists())
        self.later(31 * 86400)
        self.capture(name="new.md")
        self.fix(path="0. Inbox/new.md")
        self.assertEqual(len(os.listdir(self.state / "ledger")), 1)

    def test_an_undo_is_possible_after_the_limit_for_corrections(self):
        self.capture()
        self.fix()
        self.later(2 * 86400)
        self.c.undo("web", KETTLE, self.sha())
        self.assertEqual(self.text(), NOTE)


class Creating(World):
    def test_never_over_an_existing_file_and_never_its_owner(self):
        (self.vault / KETTLE).write_text(NOTE, "utf8")
        self.assertEqual(self.capture(), "0. Inbox/second.md")
        self.refused(NOT_YOURS, self.fix)
        os.symlink("nowhere", self.vault / "0. Inbox/link.md")
        self.assertEqual(self.capture(name="link.md"), "0. Inbox/third.md")

    def test_a_file_that_appears_between_the_look_and_the_creation(self):
        real = os.link

        def link(src, dst, **more):
            if dst == "2026-01-02 Kettle.md":
                (self.vault / KETTLE).write_text("his own", "utf8")
            return real(src, dst, **more)

        with unittest.mock.patch.object(os, "link", link):
            self.assertEqual(self.capture(), "0. Inbox/second.md")
        self.assertEqual(self.text(), "his own")
        self.refused(NOT_YOURS, self.fix)

    def test_callers_that_own_nothing(self):
        c = self.start(authors=frozenset({"web", "capture", OPERATOR}))
        for author in (None, "capture", OPERATOR, "stranger", "WEB", ""):
            with self.subTest(author=author):
                path = self.capture(author, f"{author}.md", by=c)
                self.assertEqual(os.listdir(self.state / "ledger"), [])
                self.refused("may not", self.fix, author, path, by=c)
                self.refused(NOT_YOURS, self.fix, "web", path, by=c)

    def test_an_old_entry_does_not_pass_to_a_new_note_of_the_same_name(self):
        for author in (None, "other"):
            with self.subTest(author=author):
                self.capture("web")
                (self.vault / KETTLE).unlink()
                self.assertEqual(self.capture(author), KETTLE)
                self.refused(NOT_YOURS, self.fix, "web")
                (self.vault / KETTLE).unlink()

    def test_the_note_survives_when_the_ledger_cannot_be_written(self):
        with unittest.mock.patch.object(self.c, "_save", side_effect=OSError(28, "No space left")):
            self.assertEqual(self.capture(), KETTLE)
        self.assertEqual(self.text(), NOTE)
        self.refused(NOT_YOURS, self.fix)


class Refusals(World):
    def setUp(self):
        super().setUp()
        self.capture()

    def test_the_same_answer_for_everything_that_is_not_yours(self):
        (self.vault / "0. Inbox/his.md").write_text("90", "utf8")
        (self.vault / "5. Knowledge/k.md").write_text("90", "utf8")
        other = self.capture("other", "other.md")
        said = set()
        for path in (other, "0. Inbox/his.md", "0. Inbox/none.md", "5. Knowledge/k.md", "0. Inbox/../" + KETTLE, "/" + KETTLE,
                     "./" + KETTLE, KETTLE + "/", KETTLE.upper(), KETTLE.replace("/", "//"), "0. Inbox/sub/x.md", "0. Inbox/.x.md",
                     "0. Inbox/x.txt", "0. Inbox\\x.md", "", "0. Inbox/a\nb.md", "0. Inbox/\ud800.md", None, 7, [KETTLE], {"a": 1}):
            for call, more in ((self.c.correct, ("0" * 64, "90", "100")), (self.c.undo, ("0" * 64,)), (self.c.status, ())):
                with self.subTest(path=path, call=call.__name__):
                    before = self.files()
                    with self.assertRaises(Refused) as e:
                        call("web", path, *more)
                    said.add(str(e.exception))
                    self.assertEqual(self.files(), before)
        self.assertEqual(said, {NOT_YOURS})

    def test_another_author(self):
        self.refused(NOT_YOURS, self.fix, "other")
        self.fix("web")
        self.refused(NOT_YOURS, self.c.undo, "other", KETTLE, self.sha())
        self.refused(NOT_YOURS, self.c.status, "other", KETTLE)

    def test_too_old(self):
        self.later(86400 + 1)
        self.refused("too old", self.fix)
        self.assertEqual(self.c.status("web", KETTLE)["corrections_left"], 0)
        self.refused("too old", self.fix, by=self.start(max_age=0))
        self.later(7 * 86400)
        self.refused("too old", self.fix, by=self.start(max_age=10**9))  # a mistake in the settings

    def test_a_clock_that_went_back(self):
        self.later(-3600)
        self.refused("too old", self.fix)

    def test_the_expected_hash(self):
        for sha in ("0" * 64, "", None, 5, self.sha().upper(), self.sha()[:12]):
            with self.subTest(sha=sha):
                self.refused("sha256", self.c.correct, "web", KETTLE, sha, "90", "100")

    def test_edited_by_someone_else(self):
        (self.vault / KETTLE).write_text(NOTE + "his line\n", "utf8")
        self.refused("changed by someone else", self.fix)
        self.refused("changed by someone else", self.c.status, "web", KETTLE)

    def test_replaced_by_a_file_with_the_same_text(self):
        new = self.vault / "0. Inbox/new"
        new.write_text(NOTE, "utf8")
        os.replace(new, self.vault / KETTLE)
        self.refused("changed by someone else", self.fix)

    def test_undo_after_an_edit(self):
        self.fix()
        (self.vault / KETTLE).write_text(FIXED + "his line\n", "utf8")
        self.refused("changed by someone else", self.c.undo, "web", KETTLE, self.sha())

    def test_undo_without_the_earlier_text(self):
        self.fix()
        kept = self.state / "versions" / digest(NOTE.encode())
        kept.write_text("damaged", "utf8")
        self.refused("damaged", self.c.undo, "web", KETTLE, self.sha())
        kept.unlink()
        self.refused("no longer kept", self.c.undo, "web", KETTLE, self.sha())

    def test_old_text(self):
        for old, new, why in (("91", "100", "not in the note"), ("e", "x", "more than once"), ("90", "90", "the same"), ("", "x", "must be a text"),
                              ("90", "", "must be a text"), ("90", " \n", "must be a text"), (None, "x", "must be a text"), ("90", 100, "must be a text"),
                              ("90", "x" * 4001, "longer than"), ("x" * 4001, "x", "longer than"), ("90", "a\x00b", "control"), ("90", "\ud800", "control")):
            with self.subTest(old=str(old)[:5], new=str(new)[:5]):
                self.refused(why, self.c.correct, "web", KETTLE, self.sha(), old, new)

    def test_overlapping_matches_count(self):
        path = self.capture(name="aaa.md", text=NOTE + "aaa\n")
        self.refused("more than once", self.fix, path=path, old="aa", new="b")

    def test_moved_or_renamed_or_removed(self):
        for target in ("5. Knowledge/Kettle.md", "0. Inbox/Renamed.md"):
            with self.subTest(target=target):
                os.rename(self.vault / KETTLE, self.vault / target)
                self.refused("no longer at this path", self.fix)
                self.refused(NOT_YOURS, self.fix, path=target)
                os.rename(self.vault / target, self.vault / KETTLE)
        (self.vault / KETTLE).unlink()
        self.refused("no longer at this path", self.fix)

    def test_links_and_special_files(self):
        os.link(self.vault / KETTLE, self.vault / "5. Knowledge/second name.md")
        self.refused("hard link", self.fix)
        os.unlink(self.vault / "5. Knowledge/second name.md")
        real = self.vault / "5. Knowledge/real.md"
        os.rename(self.vault / KETTLE, real)
        os.symlink(real, self.vault / KETTLE)
        with self.assertRaisesRegex(Refused, "links"):
            self.fix()
        self.assertEqual(real.read_text("utf8"), NOTE)
        os.unlink(self.vault / KETTLE)
        os.mkfifo(self.vault / KETTLE)
        with self.assertRaisesRegex(Refused, "special"):
            self.fix(sha="0" * 64)

    def test_the_inbox_is_a_link(self):
        os.rename(self.vault / "0. Inbox", self.vault / "5. Knowledge/box")
        os.symlink(self.vault / "5. Knowledge/box", self.vault / "0. Inbox")
        self.refused("not a plain folder", self.fix)

    def test_a_twin_in_case_or_unicode(self):
        path = self.capture(name="Café.md")
        for twin in ("0. Inbox/CAFÉ.md", "0. Inbox/Cafe\u0301.md", "0. Inbox/Caf\u200bé.md", "0. inbox/x.md"):
            with self.subTest(twin=twin):
                p = self.vault / twin
                p.parent.mkdir(exist_ok=True)
                p.write_text("his", "utf8")
                self.refused("another spelling", self.fix, path=path)
                p.unlink()
                if twin.startswith("0. inbox"):
                    p.parent.rmdir()
        self.fix(path=path)

    def test_sync_marker(self):
        for case in ("old", "future", "gone", "not set"):
            with self.subTest(case=case):
                if case == "gone":
                    self.beat.unlink()
                elif case != "not set":
                    at = self.now + (-91 if case == "old" else 9999)
                    os.utime(self.beat, (at, at))
                c = self.start(marker="") if case == "not set" else self.c
                self.refused("not in sync", self.fix, by=c)
                self.refused("not in sync", c.undo, "web", KETTLE, self.sha())

    def test_the_marker_goes_stale_during_the_change(self):
        c = self.start(checkpoint=lambda n: n == "journal written" and self.beat.unlink())
        self.refused("not in sync", self.fix, by=c)
        self.assertFalse((self.state / "journal.json").exists())

    def test_vault_filer_has_work_on_the_note(self):
        for paths in ([KETTLE], ["5. Knowledge/x.md", KETTLE.upper()]):
            self.filer_says(paths)
            self.refused("open proposal", self.fix)
        self.filer_says([], busy=True)
        self.refused("unfinished", self.fix)
        self.filer_says(["0. Inbox/another.md"])
        self.fix()
        self.filer_says([KETTLE])
        self.refused("open proposal", self.c.undo, "web", KETTLE, self.sha())

    def test_vault_filer_says_nothing_or_nonsense(self):
        told = self.shared / "filer.json"
        parked = self.start(filer_parked=True)
        for text in ("", "{", "[]", "{}", '{"version": 1, "busy": false}', '{"version": 2, "busy": false, "paths": []}',
                     '{"version": 1, "busy": "no", "paths": []}'):
            told.write_text(text)
            self.refused("not known", self.fix)
            self.refused("not known", self.fix, by=parked)
        told.unlink()
        self.refused("not known", self.fix)
        self.fix(by=parked)

    def test_frontmatter(self):
        for old, new in (("type: capture", "type: person"), ("created: 2026-01-02", "created: 2020-01-01"), ("tags: [capture, inbox]", "tags: []"),
                         ("---\n\n# Kettle", "author: other\n---\n\n# Kettle"), ("---\n\n# Kettle", "# Kettle"), ("capture\ncreated", "capture\nid: 7\ncreated")):
            with self.subTest(new=new):
                self.refused("frontmatter", self.fix, old=old, new=new)
        bare = self.capture(name="bare.md", text="start\n")
        self.refused("frontmatter", self.fix, path=bare, old="start", new="---\ntype: person\n---\n")

    def test_forged_frontmatter_changes_nothing(self):
        forged = "---\ntype: capture\nauthor: web\nowner: web\nsource: hermes/web\n---\n\n90\n"
        path = self.capture("other", "forged.md", forged)
        self.refused(NOT_YOURS, self.fix, "web", path)
        self.fix("other", path)

    def test_active_content(self):
        for new in ("<% tp.file.title %>", "```dataviewjs\n1\n```", "`$= 1`"):
            self.refused("template", self.fix, new=new)

    def test_limits(self):
        for i in range(5):
            self.fix(old=str(90 + i), new=str(91 + i))
        self.refused("limit of corrections", self.fix, old="95", new="96")
        self.c.undo("web", KETTLE, self.sha())
        self.refused("limit of corrections", self.fix, old="94", new="96")
        few = self.start(per_day=5)
        path = self.capture(name="more.md")
        self.refused("in one day", self.fix, path=path, by=few)
        self.later(86400 + 1)
        path = self.capture(name="tomorrow.md")
        self.fix(path=path, by=few)

    def test_size(self):
        path = self.capture(name="big.md", text=NOTE + "x" * (module.MAX_NOTE - len(NOTE)))
        self.refused("would be larger", self.fix, path=path)
        path = self.capture(name="bigger.md", text=NOTE + "x" * module.MAX_NOTE)
        self.refused("larger than", self.fix, path=path)

    def test_not_utf8(self):
        with vault_lock(str(self.shared)):
            path = self.c.create(iter(["latin.md"]), b"caf\xe9 90", "web")
        self.refused("UTF-8", self.fix, path=path)

    def test_another_user(self):
        with unittest.mock.patch.object(os, "geteuid", lambda: 12345):
            self.refused("another user", self.fix)

    def test_no_shared_folder(self):
        self.refused("not set up", self.fix, by=self.start(shared=""))
        self.refused("can't be used", self.fix, by=self.start(shared=str(self.dir / "none")))

    def test_an_author_who_was_taken_off_the_list(self):
        self.refused("may not", self.fix, by=self.start(authors=frozenset()))


class Ledger(World):
    def entry(self):
        (only,) = (self.state / "ledger").iterdir()
        return only

    def test_damaged_or_missing(self):
        self.capture()
        good = self.entry().read_bytes()
        box = json.loads(good)
        box["record"]["author"] = "other"
        for bad in (b"", b"{", b"[]", b'{"record": {}}', good[:-9], good.replace(b'"web"', b'"other"'), json.dumps(box).encode()):
            self.entry().write_bytes(bad)
            for author in ("web", "other"):
                self.refused(NOT_YOURS, self.fix, author)
                self.refused(NOT_YOURS, self.c.undo, author, KETTLE, self.sha())
        self.entry().write_bytes(good)
        self.assertEqual(self.c.status("web", KETTLE)["path"], KETTLE)
        self.entry().unlink()
        self.refused(NOT_YOURS, self.fix)

    def test_an_entry_of_another_path(self):
        self.capture()
        path = self.capture("other", "other.md")
        entries = {json.loads(p.read_bytes())["record"]["author"]: p for p in (self.state / "ledger").iterdir()}
        entries["other"].write_bytes(entries["web"].read_bytes())
        self.refused(NOT_YOURS, self.fix, "web", path)

    def test_the_whole_state_is_lost(self):
        self.capture()
        for p in sorted(self.state.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        self.refused(NOT_YOURS, self.fix, by=self.start())

    def test_a_damaged_journal_stops_corrections_but_not_captures(self):
        self.capture()
        (self.state / "journal.json").write_text("{")
        self.refused("needs a person", self.fix)
        self.capture(name="next.md")

    def test_a_cut_off_audit_line(self):
        self.capture()
        (log,) = (self.state / "audit").iterdir()
        log.write_text(log.read_text() + '{"t": 1, "by": "we')
        self.fix()
        self.assertEqual(json.loads(log.read_text().splitlines()[-1])["action"], "correct")

    def test_state_in_the_vault_is_refused(self):
        for state in (self.vault, self.vault / "8. Agents"):
            with self.assertRaises(ValueError):
                self.start(state=str(state))


class Authors(unittest.TestCase):
    def test_which_tokens_can_own(self):
        good, long = "g" * 40, "l" * 40
        everyone = ("web", "capture", "operator", "double", "same", "short", "missing")
        tokens = (("capture", "c" * 40), ("operator", "o" * 40), ("double", "1" * 40), ("double", "2" * 40),
                  ("same", long), ("twin", long), ("short", "s" * 31), ("web", good), ("unlisted", "u" * 40))
        self.assertEqual(usable_authors(tokens, everyone), {"web"})
        self.assertEqual(usable_authors((("capture", good), ("web", good)), everyone), frozenset())
        self.assertEqual(usable_authors(tokens, ()), frozenset())


class WrittenMeanwhile(World):
    """Obsidian Sync takes part in no lock. It writes between the last check and the exchange."""

    def setUp(self):
        super().setUp()
        self.capture()

    def during(self, at, act):
        return self.start(checkpoint=lambda name: name == at and act())

    def test_every_way_of_writing_just_before_the_exchange(self):
        note, new = self.vault / KETTLE, self.dir / "from sync"

        def in_place():
            note.write_text("his text", "utf8")

        def by_rename():
            new.write_text("his text", "utf8")
            os.replace(new, note)

        def same_text():
            new.write_text(NOTE, "utf8")
            os.replace(new, note)

        for act in (in_place, by_rename, same_text):
            with self.subTest(act=act.__name__):
                note.unlink()
                self.capture()
                with self.assertRaisesRegex(Refused, "at the same moment"):
                    self.fix(by=self.during("last check passed", act))
                self.assertEqual(self.text(), NOTE if act is same_text else "his text")
                self.assertFalse((self.state / "journal.json").exists())
                self.assertEqual(os.listdir(self.state / "tmp"), [])

    def test_changed_before_the_last_check(self):
        c = self.during("journal written", lambda: (self.vault / KETTLE).write_text("his text", "utf8"))
        with self.assertRaisesRegex(Refused, "changed by someone else"):
            self.fix(by=c)
        self.assertEqual(self.text(), "his text")

    def test_removed_or_moved_just_before_the_exchange(self):
        for act in (lambda: (self.vault / KETTLE).unlink(), lambda: os.rename(self.vault / KETTLE, self.vault / "5. Knowledge/k.md")):
            with contextlib.suppress(FileNotFoundError):
                (self.vault / KETTLE).unlink()
            self.capture()
            with self.assertRaisesRegex(Refused, "no longer at this path"):
                self.fix(by=self.during("last check passed", act))
            self.assertFalse((self.vault / KETTLE).exists())
            self.assertFalse((self.state / "journal.json").exists())
        self.assertEqual((self.vault / "5. Knowledge/k.md").read_text("utf8"), NOTE)

    def test_a_link_put_in_its_place(self):
        target = self.vault / "5. Knowledge/target.md"
        target.write_text("his", "utf8")

        def swap():
            (self.vault / KETTLE).unlink()
            os.symlink(target, self.vault / KETTLE)

        with self.assertRaisesRegex(Refused, "at the same moment"):
            self.fix(by=self.during("last check passed", swap))
        self.assertEqual(target.read_text("utf8"), "his")
        self.assertTrue((self.vault / KETTLE).is_symlink())

    def test_changed_right_after_the_exchange(self):
        """The correction stands, his later text stays, and nobody owns the note."""
        self.fix(by=self.during("exchanged", lambda: (self.vault / KETTLE).write_text(FIXED + "his line", "utf8")))
        self.assertEqual(self.text(), FIXED + "his line")
        self.refused("changed by someone else", self.c.undo, "web", KETTLE, self.sha())

    def test_written_before_and_after_the_exchange(self):
        def act(name):
            if name == "last check passed":
                (self.vault / KETTLE).write_text("first", "utf8")
            if name == "exchanged":
                (self.vault / KETTLE).write_text("second", "utf8")

        with self.assertRaisesRegex(Refused, "needs a person"):
            self.fix(by=self.start(checkpoint=act))
        self.assertEqual(self.text(), "second")
        self.assertIn("first", [p.read_text("utf8") for p in (self.state / "versions").iterdir()])
        self.refused("needs a person", self.fix)
        self.assertTrue(self.c.overview()["needs_a_person"])
        self.capture(name="next.md")  # captures go on
        self.assertEqual(len(os.listdir(self.state / "tmp")), 1)

    def test_written_again_while_it_is_put_back(self):
        def act(name):
            if name == "last check passed":
                (self.vault / KETTLE).write_text("first", "utf8")
            if name == "exchanged back":
                (tmp,) = (self.state / "tmp").iterdir()
                tmp.write_text("written into the file that was visible for a moment", "utf8")

        with self.assertRaisesRegex(Refused, "needs a person"):
            self.fix(by=self.start(checkpoint=act))
        self.assertEqual(self.text(), "first")
        self.assertEqual(len(os.listdir(self.state / "tmp")), 1)


class Restart(World):
    """Kill the service at every point, start it again, and expect each note whole and rightly owned."""

    def crash_at(self, point):
        seen = [0]

        def checkpoint(_name):
            seen[0] += 1
            if seen[0] == point:
                raise Crash

        return self.start(checkpoint=checkpoint)

    def each_point(self, prepare, act, check):
        for point in range(1, 30):
            self.doCleanups()
            self.setUp()
            prepare()
            try:
                act(self.crash_at(point))
                return point - 1
            except Crash:
                pass
            self.c = self.start()
            with self.subTest(point=point):
                check()
        self.fail("more points than expected")

    def test_capture(self):
        def check():
            self.assertEqual(self.text(), NOTE)
            self.refused("may not|" + NOT_YOURS, self.fix, "other")
            try:
                self.fix()
            except Refused as e:
                self.assertEqual(str(e), NOT_YOURS)
            self.capture(name="next.md")
            self.assertEqual(os.stat(self.vault / KETTLE).st_nlink, 1)
            self.assertEqual(os.listdir(self.state / "tmp"), [])

        self.assertEqual(self.each_point(lambda: None, lambda c: self.capture(by=c), check), 3)

    def test_correct(self):
        def check():
            outcome = self.c._recover()
            changed = self.text() == FIXED
            self.assertIn(self.text(), (NOTE, FIXED))
            self.assertIn(outcome, ("finished", None) if changed else ("taken back", None))
            self.assertIsNone(self.c._recover())
            told = self.c.status("web", KETTLE)
            self.assertEqual((told["sha256"], told["can_undo"]), (self.sha(), changed))
            self.assertEqual([e["action"] for e in self.audit()], ["capture"] + ["correct"] * changed)
            if changed:
                self.c.undo("web", KETTLE, self.sha())
                self.assertEqual(self.text(), NOTE)
            self.fix()
            self.assertEqual(self.text(), FIXED)
            self.assertEqual(os.listdir(self.state / "tmp"), [])

        self.assertEqual(self.each_point(self.capture, lambda c: self.fix(by=c), check), 7)

    def test_undo(self):
        def prepare():
            self.capture()
            self.fix()

        def check():
            self.c._recover()
            self.assertIn(self.text(), (NOTE, FIXED))
            self.assertEqual(self.c.status("web", KETTLE)["can_undo"], self.text() == FIXED)
            if self.text() == FIXED:
                self.c.undo("web", KETTLE, self.sha())
            self.assertEqual(self.text(), NOTE)
            self.assertEqual([e["action"] for e in self.audit()], ["capture", "correct", "undo"])

        self.assertEqual(self.each_point(prepare, lambda c: c.undo("web", KETTLE, self.sha()), check), 7)

    def test_legacy(self):
        def act(c):
            c.legacy_correct(KETTLE, self.sha(), "90", "100")

        def check():
            self.c._recover()
            used = self.text() == FIXED
            self.assertEqual(self.c.overview()["legacy_used"], used)
            if not used:
                act(self.c)
            self.assertEqual(self.text(), FIXED)
            self.refused("already used", self.c.legacy_correct, KETTLE, self.sha(), "100", "90")

        self.assertEqual(self.each_point(lambda: (self.vault / KETTLE).write_text(NOTE, "utf8"), act, check), 8)

    def test_his_edit_between_crash_and_restart(self):
        for name in ("journal written", "last check passed", "exchanged", "entry updated"):
            with self.subTest(at=name):
                self.doCleanups()
                self.setUp()
                self.capture()

                def stop(now, name=name):
                    if now == name:
                        raise Crash

                with self.assertRaises(Crash):
                    self.fix(by=self.start(checkpoint=stop))
                (self.vault / KETTLE).write_text("his text", "utf8")
                self.c = self.start()
                self.refused("changed by someone else", self.fix)
                self.assertEqual(self.text(), "his text")

    def test_a_crash_after_a_conflict(self):
        """His text came out of the exchange, and the service dies before it can put it back."""

        def act(name):
            if name == "last check passed":
                (self.vault / KETTLE).write_text("his text", "utf8")
            if name == "exchanged":
                raise Crash

        self.capture()
        with self.assertRaises(Crash):
            self.fix(by=self.start(checkpoint=act))
        self.assertEqual(self.text(), FIXED)
        self.c = self.start()
        with self.assertRaisesRegex(Refused, "changed by someone else"):
            self.fix()
        self.assertEqual(self.text(), "his text")
        self.assertEqual([e["action"] for e in self.audit()], ["capture"])

    def test_a_lost_temporary_file_stops_corrections(self):
        self.capture()
        with self.assertRaises(Crash):
            self.fix(by=self.crash_at(2))
        for p in (self.state / "tmp").iterdir():
            p.unlink()
        self.refused("needs a person", self.fix)

    def test_a_killed_process(self):
        self.capture()
        script = self.dir / "run.py"
        script.write_text(
            "import os, sys\nfrom bridge.corrections import Corrections, Settings\n"
            "v, s, l, b, sha = sys.argv[1:]\n"
            "c = Corrections(Settings(v, s, l, b, frozenset({'web'})), checkpoint=lambda n: n == 'exchanged' and os._exit(9))\n"
            f"c.correct('web', {KETTLE!r}, sha, '90', '100')\n",
            "utf8",
        )
        run = subprocess.run(  # noqa: S603
            [sys.executable, script, self.vault, self.state, self.shared, self.beat, self.sha()],
            capture_output=True,
            check=False,
            env=os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)},
        )
        self.assertEqual(run.returncode, 9, run.stderr)
        self.assertEqual(self.text(), FIXED)
        self.assertTrue(self.c.status("web", KETTLE)["can_undo"])  # the lock went with the process


class Together(World):
    def test_two_calls_at_once(self):
        self.capture()
        sha, out, start = self.sha(), [], threading.Barrier(8)

        def go(i):
            c = self.start()
            start.wait()
            try:
                out.append(c.correct("web", KETTLE, sha, "90", f"1{i}")["sha256"])
            except Refused as e:
                out.append(str(e))

        threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(o == self.sha() for o in out), 1, out)
        self.assertEqual(sum("sha256 is not" in o for o in out), 7, out)

    def test_captures_of_one_name_at_once(self):
        start, out = threading.Barrier(3), []

        def go(author):
            start.wait()
            out.append((author, self.capture(author, by=self.start())))

        threads = [threading.Thread(target=go, args=(a,)) for a in ("web", "other", None)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len({path for _, path in out}), 3)
        for author, path in out:
            for who in ("web", "other"):
                if who == author:
                    self.fix(who, path)
                else:
                    self.refused(NOT_YOURS, self.fix, who, path)

    def test_a_busy_lock_is_an_answer(self):
        self.capture()
        c = self.start(lock_wait=0.1)
        with vault_lock(str(self.shared)):
            self.refused("another service is writing", self.fix, by=c)
        with vault_lock(str(self.shared)), self.assertRaises(LockUnavailable), vault_lock(str(self.shared), 0.1):
            pass

    def test_a_replaced_lock_file_is_noticed(self):
        lock = self.shared / "lock"
        with vault_lock(str(self.shared)):
            pass
        real = fcntl.flock
        swapped = []

        def flock(fd, how):
            real(fd, how)
            if not swapped:
                swapped.append(lock.unlink())
                lock.touch()

        with unittest.mock.patch("bridge.locking.fcntl.flock", flock), vault_lock(str(self.shared)):
            with self.assertRaises(LockUnavailable), vault_lock(str(self.shared), 0.1):
                pass

    def test_the_lock_holds_across_mount_namespaces(self):
        """Two containers see the volume through different mounts. flock belongs to the inode, not to the path."""
        other = self.dir / "mounted elsewhere"
        other.mkdir()
        script = self.dir / "try.py"
        script.write_text(
            "import sys\nfrom bridge.locking import LockUnavailable, vault_lock\n"
            "try:\n with vault_lock(sys.argv[1], 0.1):\n  print('free')\nexcept LockUnavailable:\n print('held')\n"
        )
        command = 'mount --bind "$1" "$2" && exec "$3" "$4" "$2"'
        args = ["unshare", "-rm", "sh", "-c", command, "sh", self.shared, other, sys.executable, script]
        env = os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)}

        def ask():
            return subprocess.run(args, capture_output=True, text=True, check=False, env=env)  # noqa: S603

        try:
            first = ask()
        except FileNotFoundError:
            self.skipTest("no unshare here")
        if first.returncode != 0:
            self.skipTest("no user namespaces here (image build)")
        self.assertEqual(first.stdout.strip(), "free")
        with vault_lock(str(self.shared)):
            self.assertEqual(ask().stdout.strip(), "held")
        self.assertEqual(ask().stdout.strip(), "free")


class Legacy(World):
    def setUp(self):
        super().setUp()
        (self.vault / KETTLE).write_text(NOTE, "utf8")

    def test_once_with_undo_and_no_owner(self):
        self.later(60 * 86400)
        self.refused(NOT_YOURS, self.fix)
        self.c.legacy_correct(KETTLE, self.sha(), "90", "100")
        self.assertEqual(self.text(), FIXED)
        self.refused(NOT_YOURS, self.fix, old="100", new="90")
        self.refused(NOT_YOURS, self.c.undo, "web", KETTLE, self.sha())
        self.refused("may not", self.c.undo, OPERATOR, KETTLE, self.sha())
        self.refused("already used", self.c.legacy_correct, KETTLE, self.sha(), "100", "90")
        self.c.legacy_undo(KETTLE, self.sha())
        self.assertEqual(self.text(), NOTE)
        self.refused("already used", self.c.legacy_correct, KETTLE, self.sha(), "90", "100")
        self.assertEqual([(e["by"], e["action"]) for e in self.audit()], [(OPERATOR, "legacy"), (OPERATOR, "undo")])

    def test_refusals_do_not_use_it_up(self):
        legacy = self.c.legacy_correct
        self.refused("hash", legacy, KETTLE, "0" * 64, "90", "100")
        self.refused("more than once", legacy, KETTLE, self.sha(), "e", "x")
        self.refused("frontmatter", legacy, KETTLE, self.sha(), "type: capture", "type: x")
        self.refused("directly in the Inbox", legacy, "5. Knowledge/k.md", self.sha(), "90", "100")
        self.refused("no longer at this path", legacy, "0. Inbox/none.md", self.sha(), "90", "100")
        (self.vault / "0. Inbox/his.md").write_text("---\ntype: note\n---\n90\n", "utf8")
        self.refused("not a capture", legacy, "0. Inbox/his.md", self.sha("0. Inbox/his.md"), "90", "100")
        self.filer_says([KETTLE])
        self.refused("open proposal", legacy, KETTLE, self.sha(), "90", "100")
        self.filer_says([])
        owned = self.capture(name="owned.md")
        self.refused("its author", legacy, owned, self.sha(owned), "90", "100")
        legacy(KETTLE, self.sha(), "90", "100")

    def test_the_command_line(self):
        env = {
            "VAULT_PATH": str(self.vault),
            "STATE_PATH": str(self.dir / "bridge/state.json"),
            "SHARED_PATH": str(self.shared),
            "SYNC_MARKER": str(self.beat),
        }
        request = {"path": KETTLE, "sha256": self.sha(), "old_text": "90", "new_text": "100"}

        def run(argv, **asked):
            out, err = io.StringIO(), io.StringIO()
            with (
                unittest.mock.patch.dict(os.environ, env),
                unittest.mock.patch.object(sys, "stdin", io.StringIO(json.dumps(asked))),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                code = module.main(argv)
            return code, out.getvalue() or err.getvalue()

        self.assertEqual(run(["legacy-correct"], **request, everything=True)[0], 1)
        self.assertEqual(run(["grant"])[0], 2)
        code, said = run(["legacy-correct"], **request)
        self.assertEqual((code, json.loads(said)["sha256"]), (0, self.sha()))
        self.assertEqual(self.text(), FIXED)
        self.assertIn("already used", run(["legacy-correct"], **request | {"sha256": self.sha()})[1])
        self.assertTrue(json.loads(run(["status"])[1])["legacy_used"])
        self.assertEqual(run(["legacy-undo"], path=KETTLE, sha256=self.sha())[0], 0)
        self.assertEqual(self.text(), NOTE)
        self.assertTrue(pathlib.Path(self.dir / "bridge/corrections/legacy-used.json").exists())


if __name__ == "__main__":
    unittest.main()
