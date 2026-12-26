"""The gateway's rules as pure functions: no network, no clock except where passed in.

Every check raises Refused(reason, status) instead of returning False, so a
caller cannot forget to act on a result. The deny lists err on refusing:
the gateway is the only thing between an AI agent and a branch Flux applies.
"""

import fnmatch
import re
import threading
import time
from collections import deque
from dataclasses import dataclass

# hermes/<name>: one level, lower-case letters, digits and dashes. No dots
# (no "..", no ".lock"), no further slashes, nothing git would reinterpret.
BRANCH_RE = re.compile(r"^hermes/[a-z0-9][a-z0-9-]{0,62}$")
BRANCH_PREFIX = "hermes/"
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BLOB_SHA_RE = COMMIT_SHA_RE

# Path segments: ASCII only (no look-alike Unicode for ".github"), no
# leading or trailing space.
SEGMENT_RE = re.compile(r"^[A-Za-z0-9._+@=,~-](?:[A-Za-z0-9 ._+@=,~-]*[A-Za-z0-9._+@=,~-])?$")
MAX_PATH_LEN = 256
MAX_TITLE_LEN = 120

# Directories refused at any depth (compared lower-case). .github: workflows,
# CI scripts, CODEOWNERS and Renovate config. The rest is repo tooling that
# runs code on a checkout (mise runs in this repo's pull_request CI with the
# CI bot's token, VS Code tasks run on folder open) or instructions other
# agents read and follow.
DENIED_DIRS = frozenset(
    {
        ".github",
        ".git",
        ".mise",
        ".vscode",
        ".devcontainer",
        ".taskfiles",
        ".husky",
        ".codex",
        ".claude",
        ".opencode",
        ".cursor",
        ".entire",
        ".lore",
        ".specify",
    }
)

# File names refused at any depth (fnmatch, lower-case).
DENIED_TOOLING_NAMES = (
    ".mise.toml",
    "mise.toml",
    ".mise.*.toml",
    "mise.*.toml",
    ".tool-versions",
    ".envrc",
    ".pre-commit-config.yaml",
    ".pre-commit-config.yml",
    ".lefthook.toml",
    "lefthook.yml",
    "lefthook.yaml",
    ".gitmodules",
    ".gitattributes",
    ".sops.yaml",
    "codeowners",
    "justfile",
    ".justfile",
    "taskfile.yml",
    "taskfile.yaml",
    "makefile",
    "agents.md",
    "claude.md",
    ".cursorrules",
    "renovate.json",
    "renovate.json5",
    ".renovaterc",
    ".renovaterc.json",
    ".renovaterc.json5",
)

# Secret-looking file names (fnmatch, lower-case).
DENIED_SECRET_NAMES = (
    "*.sops.*",
    "*.pem",
    "*.key",
    "*.crt",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.age",
    "*.gpg",
    "*.asc",
    "*.kdbx",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    ".env",
    ".env.*",
    "*.env",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "*secret*",
    "*credential*",
    "*password*",
    "*passwd*",
    "*token*",
    "kubeconfig*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".dockerconfigjson",
)

# Secret-looking content. A plaintext Kubernetes Secret is refused too: in
# these repos every Secret is a SOPS file, so a `kind: Secret` in a gateway
# change can only be a plaintext secret on its way to Git.
SECRET_CONTENT_RES = (
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("SOPS ciphertext", re.compile(r"ENC\[AES256_GCM,")),
    ("age secret key", re.compile(r"AGE-SECRET-KEY-1[0-9A-Z]{20,}")),
    ("GitHub token", re.compile(r"\b(gh[opsur]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("AWS access key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("Kubernetes Secret", re.compile(r"^\s*kind:\s*[\"']?Secret[\"']?\s*(#.*)?$", re.MULTILINE)),
)

# C0 controls other than tab, LF, CR; and DEL. Text files only.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class Refused(Exception):
    """A request the gateway will not carry out. `reason` goes to the caller and the log."""

    def __init__(self, reason: str, status: int = 422):
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class Limits:
    max_files: int = 20
    max_file_bytes: int = 256 * 1024
    max_total_bytes: int = 1024 * 1024
    max_body_bytes: int = 60_000


@dataclass(frozen=True)
class FileChange:
    path: str
    content: str
    expected_sha: str | None  # blob sha the caller read; None = the file must not exist yet


def check_repo(repo: object, allowed: frozenset[str]) -> str:
    """`owner/name`, exactly one of the configured repositories."""
    if not isinstance(repo, str) or repo not in allowed:
        raise Refused(f"repository not allowed: {str(repo)[:100]!r}", 403)
    return repo


def check_branch(branch: object) -> str:
    """Only `hermes/<name>` branches are ever created or updated."""
    if not isinstance(branch, str) or not BRANCH_RE.match(branch):
        raise Refused(
            f"branch must match {BRANCH_RE.pattern} (got {str(branch)[:100]!r})", 403
        )
    return branch


def check_ref(ref: object) -> str | None:
    """A read ref: absent (the default branch), a hermes/ branch, or a full commit sha."""
    if ref is None or ref == "":
        return None
    if isinstance(ref, str) and (BRANCH_RE.match(ref) or COMMIT_SHA_RE.match(ref)):
        return ref
    raise Refused("ref must be empty (default branch), a hermes/ branch or a 40-hex commit", 403)


def check_path(path: object, *, for_read: bool = False) -> str:
    """A repository-relative path that stays inside the repository and is not denied.

    Reads skip the tooling deny list (reading a workflow or AGENTS.md is
    harmless) but keep the secret-looking one and the containment rules.
    """
    if not isinstance(path, str) or not path:
        raise Refused("path must be a non-empty string")
    if len(path) > MAX_PATH_LEN:
        raise Refused(f"path longer than {MAX_PATH_LEN} characters")
    if CONTROL_RE.search(path) or "\\" in path or "\x00" in path:
        raise Refused("path contains a control character or a backslash")
    if path.startswith("/") or path.endswith("/"):
        raise Refused(f"path must be relative and name a file: {path!r}", 403)
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise Refused(f"path leaves the repository or is not normalised: {path!r}", 403)
    if not all(SEGMENT_RE.match(p) for p in parts):
        raise Refused(f"path has characters outside [A-Za-z0-9 ._+@=,~-]: {path!r}")
    lower = [p.lower() for p in parts]
    if ".git" in lower:
        raise Refused(f"path inside .git: {path!r}", 403)
    if not for_read:
        for part in lower[:-1]:
            if part in DENIED_DIRS:
                raise Refused(f"changes under {part}/ are not allowed: {path!r}", 403)
        name = lower[-1]
        if name in DENIED_DIRS:
            raise Refused(f"changes to {name} are not allowed: {path!r}", 403)
        for pattern in DENIED_TOOLING_NAMES:
            if fnmatch.fnmatchcase(name, pattern):
                raise Refused(f"repository tooling file, not allowed: {path!r}", 403)
    for part in lower:
        for pattern in DENIED_SECRET_NAMES:
            if fnmatch.fnmatchcase(part, pattern):
                raise Refused(f"secret-looking file, not allowed: {path!r}", 403)
    return path


def check_content(path: str, content: object, limits: Limits) -> bytes:
    """UTF-8 text, no binary, under the size limit, nothing secret-looking. Returns the bytes."""
    if not isinstance(content, str):
        raise Refused(f"content of {path} must be a string (text files only)")
    if CONTROL_RE.search(content):
        raise Refused(f"binary content refused: {path}")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise Refused(f"content of {path} is not valid UTF-8") from None
    if len(data) > limits.max_file_bytes:
        raise Refused(f"{path} is {len(data)} bytes, over the {limits.max_file_bytes} limit", 413)
    for label, regex in SECRET_CONTENT_RES:
        if regex.search(content):
            raise Refused(f"secret-looking content ({label}) refused: {path}", 403)
    return data


def check_title(title: object) -> str:
    if not isinstance(title, str) or not title.strip():
        raise Refused("title is required")
    if len(title) > MAX_TITLE_LEN or "\n" in title or CONTROL_RE.search(title):
        raise Refused(f"title must be one line of at most {MAX_TITLE_LEN} characters")
    return title.strip()


def check_body(body: object, limits: Limits) -> str:
    if not isinstance(body, str) or not body.strip():
        raise Refused("body (the analysis) is required")
    if len(body.encode("utf-8")) > limits.max_body_bytes:
        raise Refused(f"body over {limits.max_body_bytes} bytes", 413)
    if CONTROL_RE.search(body):
        raise Refused("body contains control characters")
    for label, regex in SECRET_CONTENT_RES[:-1]:  # a body may mention `kind: Secret`
        if regex.search(body):
            raise Refused(f"secret-looking content ({label}) in body", 403)
    return body


def check_files(files: object, limits: Limits) -> list[FileChange]:
    """The whole change set: count, per-file and total size, unique paths."""
    if not isinstance(files, list) or not files:
        raise Refused("files must be a non-empty list")
    if len(files) > limits.max_files:
        raise Refused(f"{len(files)} files, over the {limits.max_files} limit", 413)
    out: list[FileChange] = []
    seen: set[str] = set()
    total = 0
    for item in files:
        if not isinstance(item, dict) or set(item) - {"path", "content", "expected_sha"}:
            raise Refused("each file is {path, content, expected_sha}; nothing else (no mode, no delete)")
        path = check_path(item.get("path"))
        if path.lower() in seen:
            raise Refused(f"duplicate path: {path}")
        seen.add(path.lower())
        total += len(check_content(path, item.get("content"), limits))
        expected = item.get("expected_sha")
        if expected is not None and not (isinstance(expected, str) and BLOB_SHA_RE.match(expected)):
            raise Refused(f"expected_sha of {path} must be null or a 40-hex blob sha")
        out.append(FileChange(path, item["content"], expected))
    if total > limits.max_total_bytes:
        raise Refused(f"change is {total} bytes, over the {limits.max_total_bytes} limit", 413)
    return out


# Tree entry modes (git): only regular files may be replaced, and the path's
# parents must all be plain directories. A symlink anywhere on the path, or a
# submodule, is refused; the gateway itself only ever writes mode 100644 (or
# keeps an existing 100755).
MODE_FILE = "100644"
MODE_EXEC = "100755"
MODE_DIR = "040000"
MODE_SYMLINK = "120000"
MODE_SUBMODULE = "160000"


def check_existing_entry(path: str, mode: str | None, sha: str | None, expected: str | None) -> str:
    """Decide the mode to write for `path`, given what the base tree has there now."""
    if mode is None:
        if expected is not None:
            raise Refused(f"{path} does not exist on the branch, but expected_sha was given", 409)
        return MODE_FILE
    if mode == MODE_SYMLINK:
        raise Refused(f"{path} is a symlink; symlinks are never written", 403)
    if mode == MODE_SUBMODULE:
        raise Refused(f"{path} is a submodule; not allowed", 403)
    if mode not in (MODE_FILE, MODE_EXEC):
        raise Refused(f"{path} is not a regular file (mode {mode})", 403)
    if expected is None:
        raise Refused(f"{path} already exists: send the expected_sha you read", 409)
    if expected != sha:
        raise Refused(f"{path} changed since it was read (stale expected_sha)", 409)
    return mode


def check_parent_entry(path: str, parent: str, mode: str) -> None:
    if mode == MODE_SYMLINK:
        raise Refused(f"{parent} (on the path of {path}) is a symlink", 403)
    if mode != MODE_DIR:
        raise Refused(f"{parent} (on the path of {path}) is not a directory", 403)


class RateLimiter:
    """Sliding one-hour window per key, in memory (a restart resets it: no database)."""

    def __init__(self, per_hour: int, clock=time.monotonic):
        self.per_hour = per_hour
        self.clock = clock
        self._events: dict[str, deque] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> None:
        now = self.clock()
        with self._lock:
            q = self._events.setdefault(key, deque())
            while q and now - q[0] >= 3600:
                q.popleft()
            if len(q) >= self.per_hour:
                raise Refused(f"rate limit: {self.per_hour} requests per hour ({key})", 429)
            q.append(now)
