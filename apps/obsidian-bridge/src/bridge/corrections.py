"""Reversible corrections of a client's own, recent, untouched captures.

A client that captured a note under its own named token may replace one piece of text in it, and undo that, while
the note still lies in the Inbox exactly as this service wrote it. Nothing else: no other note, no append, no
move, no delete.

Whose note it is comes from a ledger outside the vault. An entry is made only for a file this service has just
created itself, for the token that asked for it. Names, frontmatter and request fields are never looked at. Any
edit by anyone else changes the hash or the inode, and with that the note is nobody's any more.

How a change is made, with the shared lock held (locking.py):

1. The new text is a finished file next to the ledger, the earlier text is kept, and the journal is on disk.
2. The note is read once more, then the two files change places in one step (RENAME_EXCHANGE).
3. The file that came out is compared with what was expected. If Obsidian Sync, which takes part in no lock,
   wrote the note between 2 and 3, the files change places again and its text stays.

After a restart the inode of the temporary file tells which side of the exchange the crash was on.

Standard library only: vault-filer tests itself against this exact file.

For the operator, inside the pod (never over the network):
  python -m bridge.corrections status
  python -m bridge.corrections legacy-correct < request.json
  python -m bridge.corrections legacy-undo < request.json
request.json: {"path": "0. Inbox/...", "sha256": "...", "old_text": "...", "new_text": "..."}; undo needs the first two.
"""

import contextlib
import ctypes
import errno
import hashlib
import json
import logging
import os
import platform
import re
import stat
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, NoReturn

from .locking import LockUnavailable, vault_lock

LOG = logging.getLogger("obsidian-bridge.corrections")

INBOX = "0. Inbox"
OPERATOR = "operator"
# Names that never own anything: the shared capture token, and the command line.
RESERVED_AUTHORS = frozenset({"capture", OPERATOR})
MIN_TOKEN = 32

KEEP_DAYS = 30
MARKER_MAX_AGE = 90
MAX_AGE_CEILING = 7 * 86400
MAX_TEXT = 4_000
MAX_NOTE = 100_000
FILER_FILE = "filer.json"

# One answer for "no such note", "not a capture", "someone else's" and "not in the Inbox".
NOT_YOURS = "there is no capture of yours at this path that can still be corrected"

_FRONTMATTER = re.compile(rb"\A---[ \t]*\r?\n(?:.*?\r?\n)??---[ \t]*(?:\r?\n|\Z)", re.S)
# Code that Obsidian plugins run when a note is opened.
_ACTIVE = re.compile(r"<%|dataviewjs|`\$=", re.I)
_SHA = re.compile(r"[0-9a-f]{64}")
_RENAMEAT2 = {"x86_64": 316, "aarch64": 276}


class Refused(Exception):
    """A rule said no. The message goes to the caller."""


class Damaged(Exception):
    """A ledger entry that can't be trusted."""


# -- small file helpers ------------------------------------------------------


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sync_dir(path: str | int) -> None:
    fd = path if isinstance(path, int) else os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        if fd != path:
            os.close(fd)


def write_new(path: str, data: bytes, mode: int = 0o600) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def put(path: str, data: bytes) -> None:
    """Replace a file of our own as a whole."""
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        write_new(tmp, data)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    sync_dir(os.path.dirname(path))


def exchange(src: str, dir_fd: int, name: str) -> None:
    """Let two files change places in one step, so that neither content is ever lost."""
    number = _RENAMEAT2.get(platform.machine())
    if number is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    libc = ctypes.CDLL(None, use_errno=True)
    done = libc.syscall(
        ctypes.c_long(number),
        ctypes.c_int(-100),  # AT_FDCWD; src is absolute
        ctypes.c_char_p(os.fsencode(src)),
        ctypes.c_int(dir_fd),
        ctypes.c_char_p(os.fsencode(name)),
        ctypes.c_uint(2),  # RENAME_EXCHANGE
    )
    if done != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def fold(name: str) -> str:
    """The form in which two names are the same file on Windows, macOS or to the eye."""
    plain = "".join(c for c in unicodedata.normalize("NFKC", name) if unicodedata.category(c) != "Cf")
    return unicodedata.normalize("NFKC", plain.casefold()).rstrip(" .")


def usable_authors(tokens: tuple[tuple[str, str], ...], wanted: tuple[str, ...]) -> frozenset[str]:
    """The token names that may own captures.

    The operator of the bridge lists them. A name still doesn't count when it is shared by design, when its value
    also belongs to another name (then the token doesn't say who called), or when the value is too short.
    """
    names = [name for name, _ in tokens]
    values = [value for _, value in tokens]
    return frozenset(
        name
        for name, value in tokens
        if name in wanted
        and name not in RESERVED_AUTHORS
        and names.count(name) == 1
        and values.count(value) == 1
        and len(value) >= MIN_TOKEN
    )


@dataclass(frozen=True)
class Settings:
    vault: str
    state: str
    shared: str
    marker: str
    authors: frozenset[str] = frozenset()
    max_age: int = 86400
    per_note: int = 5
    per_day: int = 20
    # vault-filer publishes which notes it has work on. Only a deployment that says it is parked may do without.
    filer_parked: bool = False


class Corrections:
    def __init__(
        self,
        settings: Settings,
        clock: Callable[[], float] = time.time,
        checkpoint: Callable[[str], None] = lambda _name: None,
        lock_wait: float = 10.0,
    ) -> None:
        self.cfg, self.clock, self.checkpoint, self.lock_wait = settings, clock, checkpoint, lock_wait
        vault, state = os.path.realpath(settings.vault), os.path.realpath(settings.state)
        if state == vault or state.startswith(vault + os.sep):
            raise ValueError("the corrections state must be outside the vault")
        for name in ("ledger", "versions", "audit", "tmp"):
            os.makedirs(os.path.join(state, name), mode=0o700, exist_ok=True)
        self.state = state
        self.journal = os.path.join(state, "journal.json")
        self.legacy_used = os.path.join(state, "legacy-used.json")

    # -- conditions ----------------------------------------------------------

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        if not self.cfg.shared:
            raise Refused("corrections are not set up: there is no shared write lock")
        try:
            with vault_lock(self.cfg.shared, self.lock_wait):
                yield
        except LockUnavailable as exc:
            raise Refused(str(exc)) from exc

    def _may(self, author: str | None) -> str:
        if author is None or author in RESERVED_AUTHORS or author not in self.cfg.authors:
            raise Refused("this client may not correct captures")
        return author

    def _synced(self) -> None:
        """obsidian-sync touches the marker while it is connected and has nothing left to transfer."""
        try:
            age = self.clock() - os.stat(self.cfg.marker).st_mtime if self.cfg.marker else None
        except OSError:
            age = None
        if age is None or not -MARKER_MAX_AGE <= age <= MARKER_MAX_AGE:
            raise Refused("the vault copy is not in sync with Obsidian right now; nothing is changed")

    def _filer_free(self, path: str) -> None:
        """vault-filer has no open proposal or unfinished change on this note. The lock is held: it isn't writing."""
        try:
            with open(os.path.join(self.cfg.shared, FILER_FILE), encoding="utf-8") as handle:
                told = json.load(handle)
            busy, paths = told["busy"], [str(p) for p in told["paths"]]
            if told["version"] != 1 or not isinstance(busy, bool):
                raise ValueError
        except FileNotFoundError:
            if self.cfg.filer_parked:
                return
            raise Refused("it is not known whether the filing service is working on this note") from None
        except (OSError, ValueError, KeyError, TypeError):
            raise Refused("it is not known whether the filing service is working on this note") from None
        if busy:
            raise Refused("the filing service has an unfinished change")
        if any([fold(x) for x in p.split("/")] == [fold(x) for x in path.split("/")] for p in paths):
            raise Refused("the filing service has an open proposal or change for this note")

    # -- ledger --------------------------------------------------------------

    def _entry(self, path: str) -> str:
        return os.path.join(self.state, "ledger", digest(path.encode()) + ".json")

    def _load(self, path: str) -> dict[str, Any] | None:
        try:
            with open(self._entry(path), "rb") as handle:
                box = json.load(handle)
            record = box["record"]
            if box["sum"] != digest(json.dumps(record, sort_keys=True).encode()) or record["path"] != path:
                raise Damaged(path)
            return record
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Damaged(path) from exc

    def _save(self, record: dict[str, Any]) -> None:
        box = {"record": record, "sum": digest(json.dumps(record, sort_keys=True).encode())}
        put(self._entry(record["path"]), json.dumps(box, sort_keys=True).encode())
        now = self.clock()
        os.utime(self._entry(record["path"]), (now, now))  # _expire goes by it

    def _forget(self, path: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._entry(path))
            sync_dir(os.path.join(self.state, "ledger"))

    def _owned(self, author: str, path: Any) -> dict[str, Any]:
        """The author's entry for this path. The vault isn't touched before this has passed."""
        if not isinstance(path, str) or not self._inbox_name(path):
            raise Refused(NOT_YOURS)
        try:
            record = self._load(path)
        except Damaged:
            LOG.error("ledger entry damaged: %s", os.path.basename(self._entry(path)))
            record = None
        if record is None or record["author"] != author:
            raise Refused(NOT_YOURS)
        return record

    @staticmethod
    def _inbox_name(path: str) -> str:
        """The file name of a note directly in the Inbox, or '' for anything else."""
        folder, _, name = path.partition("/")
        plain = name.endswith(".md") and not name.startswith(".") and "/" not in name and "\\" not in name
        if folder != INBOX or not plain or any(unicodedata.category(c) in ("Cc", "Cs") for c in name):
            return ""
        return name

    # -- kept versions and audit ---------------------------------------------

    def _keep(self, data: bytes) -> str:
        sha = digest(data)
        path = os.path.join(self.state, "versions", sha)
        if not os.path.exists(path):
            put(path, data)
        now = self.clock()
        os.utime(path, (now, now))
        return sha

    def _kept(self, sha: str) -> bytes:
        try:
            with open(os.path.join(self.state, "versions", sha), "rb") as handle:
                data = handle.read()
        except OSError:
            raise Refused("the earlier text is no longer kept") from None
        if digest(data) != sha:
            raise Refused("the earlier text is damaged")
        return data

    def _expire(self) -> None:
        """Versions go after 30 days, and so do entries: neither a correction nor an undo is possible any more."""
        limit = self.clock() - KEEP_DAYS * 86400
        for folder in ("versions", "ledger"):
            for item in os.scandir(os.path.join(self.state, folder)):
                if item.stat().st_mtime < limit:
                    os.unlink(item.path)

    def _audit_files(self) -> list[str]:
        folder = os.path.join(self.state, "audit")
        return [os.path.join(folder, name) for name in sorted(os.listdir(folder))[-2:]]

    def _audit(self, entry: dict[str, Any]) -> None:
        """Append one line. After a restart the same change is not written twice."""
        for path in self._audit_files():
            with open(path, encoding="utf-8", errors="replace") as handle:
                if any(f'"change": "{entry["change"]}"' in line for line in handle):
                    return
        at = time.gmtime(entry["t"])
        path = os.path.join(self.state, "audit", time.strftime("%Y-%m", at) + ".jsonl")
        line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", at), **entry}, ensure_ascii=False)
        with open(path, "a+b") as handle:
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":  # a line cut off by a crash
                    handle.write(b"\n")
            handle.write(line.encode() + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        LOG.info("audit %s", line)

    def _today(self, author: str) -> int:
        """Corrections of this author in the last 24 hours. A line that can't be read counts."""
        count = 0
        for path in self._audit_files():
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                        count += (
                            entry["by"] == author
                            and entry["action"] == "correct"
                            and entry["t"] > self.clock() - 86400
                        )
                    except (ValueError, KeyError, TypeError):
                        count += 1
        return count

    # -- the note ------------------------------------------------------------

    def _inbox(self) -> int:
        try:
            return os.open(
                os.path.join(self.cfg.vault, INBOX), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
        except OSError:
            raise Refused("the Inbox is not a plain folder") from None

    @staticmethod
    def _read(inbox: int, name: str) -> tuple[bytes, os.stat_result]:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=inbox)
        except FileNotFoundError:
            raise Refused("the note is no longer at this path") from None
        except OSError:
            raise Refused("links and special files are not followed") from None
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise Refused("links and special files are not followed")
            if info.st_nlink != 1:
                raise Refused("the note has a second name (hard link)")
            if info.st_size > MAX_NOTE:
                raise Refused(f"the note is larger than {MAX_NOTE} bytes")
            return handle.read(MAX_NOTE + 1), info

    def _unchanged(self, inbox: int, name: str, record: dict[str, Any]) -> tuple[bytes, os.stat_result]:
        data, info = self._read(inbox, name)
        if info.st_ino != record["ino"] or digest(data) != record["sha"]:
            raise Refused("the note was changed by someone else since; it can't be corrected any more")
        return data, info

    def _no_twin(self, inbox: int, name: str) -> None:
        """No second name that is the same file on his other devices, for the note or for the Inbox."""
        for listing, own in ((os.listdir(inbox), name), (os.listdir(self.cfg.vault), INBOX)):
            if any(other != own and fold(other) == fold(own) for other in listing):
                raise Refused("a file with the same name in another spelling exists")

    @staticmethod
    def _edit(data: bytes, old: str, new: str) -> bytes:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused("the note is not valid UTF-8") from None
        first = text.find(old)
        if first < 0:
            raise Refused("old_text is not in the note")
        if text.find(old, first + 1) >= 0:
            raise Refused("old_text is in the note more than once; give more of the text around it")
        after = text[:first] + new + text[first + len(old) :]
        result = after.encode()
        before_head, after_head = _FRONTMATTER.match(data), _FRONTMATTER.match(result)
        if (before_head and before_head[0]) != (after_head and after_head[0]):
            raise Refused("the frontmatter (type, date, tags, source) can't be corrected")
        if len(_ACTIVE.findall(after)) > len(_ACTIVE.findall(text)):
            raise Refused("template tokens and Dataview scripts can't be added")
        if len(result) > MAX_NOTE:
            raise Refused(f"the note would be larger than {MAX_NOTE} bytes")
        return result

    @staticmethod
    def _texts(old: Any, new: Any) -> None:
        for name, value in (("old_text", old), ("new_text", new)):
            if not isinstance(value, str) or not value.strip():
                raise Refused(f"{name} must be a text")
            if len(value) > MAX_TEXT:
                raise Refused(f"{name} is longer than {MAX_TEXT} characters")
            if any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t\r" for c in value):
                raise Refused(f"{name} has control characters")
        if old == new:
            raise Refused("old_text and new_text are the same")

    # -- creating ------------------------------------------------------------

    def create(self, names: Iterator[str], data: bytes, author: str | None) -> str:
        """Create a note under the first free name. Call it with the shared lock held.

        The note appears whole or not at all, and never over an existing file. The entry follows it, so a crash in
        between leaves a note without an owner. An entry for an earlier note of the same name goes first.
        """
        self._clean()
        tmp = os.path.join(self.state, "tmp", f"capture-{uuid.uuid4().hex}")
        write_new(tmp, data, 0o644)
        inode = os.stat(tmp).st_ino
        folder = os.path.join(self.cfg.vault, INBOX)
        os.makedirs(folder, exist_ok=True)
        inbox = self._inbox()
        try:
            for name in names:
                path = f"{INBOX}/{name}"
                if name in os.listdir(inbox):
                    continue
                self._forget(path)
                try:
                    os.link(tmp, name, dst_dir_fd=inbox, follow_symlinks=False)
                except FileExistsError:
                    continue
                sync_dir(inbox)
                break
            else:
                raise RuntimeError("could not find a free filename")
            self.checkpoint("note created")
            os.unlink(tmp)
            self.checkpoint("temporary name removed")
            if author is not None and author in self.cfg.authors and author not in RESERVED_AUTHORS:
                self._own(path, inode, data, author)
            return path
        finally:
            os.close(inbox)

    def _own(self, path: str, inode: int, data: bytes, author: str) -> None:
        now = self.clock()
        record = {
            "id": uuid.uuid4().hex,
            "author": author,
            "path": path,
            "ino": inode,
            "sha": digest(data),
            "captured": now,
            "corrections": 0,
            "last": "",
            "undo": [],
        }
        try:
            self._save(record)
            self.checkpoint("entry written")
            self._audit(
                {"t": now, "change": record["id"], "by": author, "action": "capture", "path": path}
                | {"sha_before": None, "sha_after": record["sha"]}
            )
        except OSError as exc:  # the note is safe; it just can't be corrected, or its audit line is missing
            LOG.error("ledger not written: %s", exc.strerror)

    def _clean(self) -> None:
        """Temporary files of a crashed capture. Those of a change belong to the journal."""
        folder = os.path.join(self.state, "tmp")
        keep = os.path.exists(self.journal)
        for name in os.listdir(folder):
            if name.startswith("capture-") or not keep:
                os.unlink(os.path.join(folder, name))

    # -- what a client can ask for -------------------------------------------

    def status(self, author: str | None, path: Any) -> dict[str, Any]:
        """The hash a correction must name. Only for the author's own, untouched note."""
        author = self._may(author)
        with self._locked():
            self._recover()
            record = self._owned(author, path)
            inbox = self._inbox()
            try:
                self._unchanged(inbox, self._inbox_name(path), record)
            finally:
                os.close(inbox)
            return self._answer(record)

    def _answer(self, record: dict[str, Any]) -> dict[str, Any]:
        until = record["captured"] + self._max_age()
        left = max(0, self.cfg.per_note - record["corrections"]) if self.clock() <= until else 0
        return {
            "path": record["path"],
            "sha256": record["sha"],
            "corrections_left": left,
            "correctable_until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until)),
            "can_undo": bool(record["undo"]),
        }

    def _max_age(self) -> int:
        return min(self.cfg.max_age, MAX_AGE_CEILING)

    def correct(self, author: str | None, path: Any, sha256: Any, old_text: Any, new_text: Any) -> dict[str, Any]:
        author = self._may(author)
        self._texts(old_text, new_text)
        with self._locked():
            self._recover()
            self._synced()
            record = self._owned(author, path)
            age = self.clock() - record["captured"]
            if not -60 <= age <= self._max_age():
                raise Refused("the capture is too old to be corrected")
            if record["corrections"] >= self.cfg.per_note:
                raise Refused("this note has reached its limit of corrections")
            if self._today(author) >= self.cfg.per_day:
                raise Refused("too many corrections in one day")
            return self._change("correct", record, sha256, lambda data: self._edit(data, old_text, new_text))

    def undo(self, author: str | None, path: Any, sha256: Any) -> dict[str, Any]:
        """Take back the last correction, only while the note is exactly what that correction left."""
        author = self._may(author)
        with self._locked():
            self._recover()
            self._synced()
            return self._undo(self._owned(author, path), sha256)

    def _undo(self, record: dict[str, Any], sha256: Any) -> dict[str, Any]:
        if not record["undo"]:
            raise Refused("there is no correction to undo")
        return self._change("undo", record, sha256, lambda _data: self._kept(record["undo"][-1]))

    # -- carrying out --------------------------------------------------------

    def _change(
        self, action: str, record: dict[str, Any], sha256: Any, make: Callable[[bytes], bytes]
    ) -> dict[str, Any]:
        if not isinstance(sha256, str) or not _SHA.fullmatch(sha256):
            raise Refused("sha256 must be the hash of the note, 64 hexadecimal digits")
        path, name = record["path"], self._inbox_name(record["path"])
        inbox = self._inbox()
        try:
            data, info = self._unchanged(inbox, name, record)
            if sha256 != record["sha"]:
                raise Refused("sha256 is not the hash of the note as it is now")
            self._no_twin(inbox, name)
            self._filer_free(path)
            result = make(data)
            if info.st_uid != os.geteuid():
                raise Refused("the note belongs to another user")

            self._expire()
            self._clean()
            self._keep(data)
            self._keep(result)
            change = uuid.uuid4().hex
            tmp = os.path.join(self.state, "tmp", f"change-{change}")
            write_new(tmp, result)
            os.chmod(tmp, stat.S_IMODE(info.st_mode))
            if os.stat(tmp).st_gid != info.st_gid:
                os.chown(tmp, -1, info.st_gid)
            self.checkpoint("temporary file written")
            journal = {
                "change": change,
                "t": self.clock(),
                "action": action,
                "by": record["author"],
                "path": path,
                "entry": record["id"],
                "ino_old": info.st_ino,
                "ino_new": os.stat(tmp).st_ino,
                "sha_old": record["sha"],
                "sha_new": digest(result),
            }
            put(self.journal, json.dumps(journal).encode())
            self.checkpoint("journal written")

            try:
                self._synced()
                self._unchanged(inbox, name, record)
                self.checkpoint("last check passed")
                exchange(tmp, inbox, name)
                sync_dir(inbox)
            except (Refused, OSError) as exc:
                self._settle(journal, inbox)
                if isinstance(exc, FileNotFoundError):
                    raise Refused("the note is no longer at this path") from None
                raise
            self.checkpoint("exchanged")
            if not self._settle(journal, inbox):
                raise Refused("the note was changed by someone else at the same moment; that text stays")
            after = self._load(path)
            return self._answer(after) if after else {"path": path, "sha256": journal["sha_new"]}
        except Damaged:
            raise Refused(NOT_YOURS) from None
        finally:
            os.close(inbox)

    def _recover(self) -> str | None:
        """Finish or take back what a restart interrupted."""
        try:
            with open(self.journal, "rb") as handle:
                journal = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise Refused("an earlier change needs a person; no corrections until then") from None
        inbox = self._inbox()
        try:
            return "finished" if self._settle(journal, inbox) else "taken back"
        finally:
            os.close(inbox)

    def _settle(self, journal: dict[str, Any], inbox: int) -> bool:
        """Bring a change to its end from any point. True: it stands. False: the vault is as it was.

        The temporary name holds our new file until the exchange, and what was in the vault after it.
        """
        if journal.get("stuck"):
            raise Refused("an earlier change needs a person; no corrections until then")
        tmp = os.path.join(self.state, "tmp", f"change-{journal['change']}")
        name = self._inbox_name(journal["path"])
        try:
            out = os.lstat(tmp)
        except FileNotFoundError:
            self._stop(journal)  # the journal always goes first, so this is not our doing
        if self._is(tmp, out, journal["ino_new"], journal["sha_new"]):
            self._drop(tmp)
            return False
        if not self._is(tmp, out, journal["ino_old"], journal["sha_old"]):
            # Someone wrote the note between the last check and the exchange. That text goes back.
            if stat.S_ISREG(out.st_mode) and out.st_size <= 50_000_000:
                with open(tmp, "rb") as handle:
                    self._keep(handle.read())
            if out.st_ino == journal["ino_new"]:
                self._stop(journal)  # already back in place once, and written again meanwhile
            try:
                data, info = self._read(inbox, name)
            except Refused:
                data, info = b"", None
            if info is not None and info.st_ino == journal["ino_new"] and digest(data) == journal["sha_new"]:
                exchange(tmp, inbox, name)
                sync_dir(inbox)
                self.checkpoint("exchanged back")
                again = os.lstat(tmp)
                if self._is(tmp, again, journal["ino_new"], journal["sha_new"]):
                    self._drop(tmp)
                    return False
            self._stop(journal)
        self._finish(journal, tmp)
        return True

    def _stop(self, journal: dict[str, Any]) -> NoReturn:
        """Two writers at once, more than one step can undo. Every text is kept; a person has to look."""
        put(self.journal, json.dumps(journal | {"stuck": True}).encode())
        LOG.error("change %s needs a person: the note was written more than once during it", journal["change"])
        raise Refused("an earlier change needs a person; no corrections until then")

    @staticmethod
    def _is(path: str, info: os.stat_result, inode: int, sha: str) -> bool:
        if not stat.S_ISREG(info.st_mode) or info.st_ino != inode or info.st_nlink != 1 or info.st_size > MAX_NOTE:
            return False
        with open(path, "rb") as handle:
            return digest(handle.read()) == sha

    def _drop(self, tmp: str) -> None:
        os.unlink(self.journal)
        sync_dir(self.state)
        os.unlink(tmp)

    def _finish(self, journal: dict[str, Any], tmp: str) -> None:
        """Everything here can run twice without a second effect."""
        try:
            record = self._load(journal["path"])
        except Damaged:
            record = None  # the note has no owner any more
        if record and record["id"] == journal["entry"] and record["last"] != journal["change"]:
            if journal["action"] == "undo":
                record["undo"].pop()
            else:
                record["corrections"] += 1
                record["undo"].append(journal["sha_old"])
            record |= {"last": journal["change"], "ino": journal["ino_new"], "sha": journal["sha_new"]}
            self._save(record)
        self.checkpoint("entry updated")
        self._audit(
            {k: journal[k] for k in ("t", "change", "by", "action", "path")}
            | {"sha_before": journal["sha_old"], "sha_after": journal["sha_new"]}
        )
        self.checkpoint("audit written")
        if journal["action"] == "legacy":
            put(self.legacy_used, json.dumps({"change": journal["change"], "t": journal["t"]}).encode())
            self.checkpoint("legacy use recorded")
        os.unlink(self.journal)
        sync_dir(self.state)
        self.checkpoint("journal removed")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)

    # -- the operator, on the command line only ------------------------------

    def legacy_correct(self, path: Any, sha256: Any, old_text: Any, new_text: Any) -> dict[str, Any]:
        """Correct one capture from before the ledger. Works once; the note gets no owner a client could use."""
        self._texts(old_text, new_text)
        with self._locked():
            self._recover()
            self._synced()
            if os.path.exists(self.legacy_used):
                raise Refused("the one legacy correction was already used")
            if not isinstance(path, str) or not self._inbox_name(path):
                raise Refused("only a note directly in the Inbox")
            try:
                known = self._load(path)
            except Damaged:
                known = None
            if known and known["author"] != OPERATOR:
                raise Refused("this note is in the ledger; its author can correct it")
            inbox = self._inbox()
            try:
                data, info = self._read(inbox, self._inbox_name(path))
            finally:
                os.close(inbox)
            if digest(data) != sha256:
                raise Refused("sha256 is not the hash of the note as it is now")
            head = _FRONTMATTER.match(data)
            if not head or not re.search(rb"(?m)^type: capture[ \t]*\r?$", head[0]):
                raise Refused("this note is not a capture")
            self._edit(data, old_text, new_text)
            record = {"id": uuid.uuid4().hex, "author": OPERATOR, "path": path, "ino": info.st_ino, "sha": sha256}
            record |= {"captured": self.clock(), "corrections": 0, "last": "", "undo": []}
            self._save(record)
            return self._change("legacy", record, sha256, lambda now: self._edit(now, old_text, new_text))

    def legacy_undo(self, path: Any, sha256: Any) -> dict[str, Any]:
        with self._locked():
            self._recover()
            self._synced()
            return self._undo(self._owned(OPERATOR, path), sha256)

    def overview(self) -> dict[str, Any]:
        """Counts for the operator. No names of notes."""
        stuck = False
        with contextlib.suppress(FileNotFoundError, ValueError), open(self.journal, encoding="utf-8") as handle:
            stuck = bool(json.load(handle).get("stuck"))
        return {
            "authors": sorted(self.cfg.authors),
            "entries": len(os.listdir(os.path.join(self.state, "ledger"))),
            "versions": len(os.listdir(os.path.join(self.state, "versions"))),
            "unfinished_change": os.path.exists(self.journal),
            "needs_a_person": stuck,
            "legacy_used": os.path.exists(self.legacy_used),
        }


def main(argv: list[str]) -> int:
    from .config import correction_settings, load_config

    os.umask(0o022)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    corrections = Corrections(correction_settings(load_config(require_webui=False)))
    try:
        if argv == ["status"]:
            answer = corrections.overview()
        elif argv in (["legacy-correct"], ["legacy-undo"]):
            fields = ("path", "sha256") + (("old_text", "new_text") if argv == ["legacy-correct"] else ())
            asked = json.load(sys.stdin)
            if not isinstance(asked, dict) or set(asked) != set(fields):
                raise Refused(f"the request must have exactly these fields: {', '.join(fields)}")
            call = corrections.legacy_correct if argv == ["legacy-correct"] else corrections.legacy_undo
            answer = call(**asked)
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except (Refused, OSError, ValueError) as exc:
        print(f"Refused: {exc.strerror if isinstance(exc, OSError) else exc}", file=sys.stderr)
        return 1
    print(json.dumps(answer, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
