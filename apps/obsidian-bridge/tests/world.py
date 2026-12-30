"""A disposable vault for the tests. Invented notes only."""

import json
import os
import pathlib
import shutil
import tempfile
import time
import unittest

from bridge.corrections import Corrections, Refused, Settings, digest
from bridge.locking import vault_lock

NOTE = "---\ntype: capture\ncreated: 2026-01-02\ntags: [capture, inbox]\n---\n\n# Kettle\n\nIt boils at 90 degrees.\n"
FIXED = NOTE.replace("90", "100")
KETTLE = "0. Inbox/2026-01-02 Kettle.md"


class Crash(BaseException):
    """Stands for the pod being killed: no handler in the service may catch it."""


class World(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.vault, self.state, self.shared = self.dir / "vault", self.dir / "state", self.dir / "shared"
        for d in (self.vault / "0. Inbox", self.vault / "5. Knowledge", self.state, self.shared):
            d.mkdir(parents=True)
        self.beat = self.dir / "connected"
        self.beat.touch()
        self.now = time.time()
        self.filer_says([])
        self.c = self.start()

    def start(self, checkpoint=lambda _name: None, lock_wait=10.0, **more):
        """The service as after a (re)start."""
        settings = {
            "vault": str(self.vault),
            "state": str(self.state),
            "shared": str(self.shared),
            "marker": str(self.beat),
            "authors": frozenset({"web", "other"}),
        }
        return Corrections(Settings(**settings | more), lambda: self.now, checkpoint, lock_wait)

    def later(self, seconds):
        self.now += seconds
        os.utime(self.beat, (self.now, self.now))

    def filer_says(self, paths, busy=False, version=1):
        told = {"version": version, "busy": busy, "paths": paths}
        (self.shared / "filer.json").write_text(json.dumps(told), "utf8")

    def capture(self, author="web", name="2026-01-02 Kettle.md", text=NOTE, by=None):
        with vault_lock(str(self.shared)):
            return (by or self.c).create(iter([name, "second.md", "third.md"]), text.encode(), author)

    def fix(self, author="web", path=KETTLE, sha=None, old="90", new="100", by=None):
        return (by or self.c).correct(author, path, sha or self.sha(path), old, new)

    def sha(self, path=KETTLE):
        try:
            return digest((self.vault / path).read_bytes())
        except OSError:
            return "0" * 64

    def text(self, path=KETTLE):
        return (self.vault / path).read_text("utf8")

    def files(self):
        return {p.relative_to(self.vault).as_posix(): p.read_bytes() for p in self.vault.rglob("*") if p.is_file()}

    def audit(self):
        lines = "".join(p.read_text("utf8") for p in sorted((self.state / "audit").iterdir())).splitlines()
        return [json.loads(line) for line in lines]

    def refused(self, why, call, *args, **more):
        """Refused for this reason, and nothing in the vault is different."""
        before = self.files()
        with self.assertRaisesRegex(Refused, why):
            call(*args, **more)
        self.assertEqual(self.files(), before)


__all__ = ["FIXED", "KETTLE", "NOTE", "Crash", "Refused", "World", "digest", "vault_lock"]
