"""The two things the gateway does: open/update a pull request, and read files.

Write flow (one request, one token, serialised by a lock):
  1. validate everything that needs no GitHub (rules.py)
  2. mint a token for that one repository (contents + pull_requests: write)
  3. default branch head; does hermes/<name> exist? if so it must be ours
     (every commit since the default branch is the App's, with our trailer)
  4. cap on open gateway PRs (only when this opens a new one)
  5. walk the base tree for every path: no symlink/submodule on the way,
     the caller's expected_sha must match what is there now
  6. tree -> commit -> create the ref, or fast-forward it (force: false)
  7. open the PR against the default branch and label it, or update its body
  8. revoke the token (github.Session, always)
"""

import base64
import threading
from dataclasses import dataclass, field

from .github import GitHub, GitHubError, Session
from .rules import (
    BRANCH_PREFIX,
    MODE_DIR,
    MODE_EXEC,
    MODE_FILE,
    Limits,
    Refused,
    check_body,
    check_branch,
    check_existing_entry,
    check_files,
    check_parent_entry,
    check_path,
    check_ref,
    check_repo,
    check_title,
)

TRAILER = "Opened-by: pr-gateway for hermes-web"
WRITE_KEYS = {"repo", "branch", "title", "body", "files"}


@dataclass(frozen=True)
class Settings:
    allowed_repos: frozenset[str]
    limits: Limits = field(default_factory=Limits)
    max_open_prs: int = 3
    label: str = "hermes-gateway"
    read_max_bytes: int = 1024 * 1024


def footer(caller: str) -> str:
    return (
        "\n\n---\n"
        f"Opened by pr-gateway for hermes-web (caller `{caller}`). "
        "The gateway never merges: review the change and the Flux Diff before merging.\n"
    )


class Gateway:
    def __init__(self, gh: GitHub, settings: Settings):
        self.gh = gh
        self.settings = settings
        self._write_lock = threading.Lock()
        self._bot_lock = threading.Lock()

    def bot_login(self) -> str:
        with self._bot_lock:
            return self.gh.bot_login or self.gh.load_bot_login()

    # --- write --------------------------------------------------------------

    def open_pr(self, caller: str, req: object, audit: dict) -> dict:
        if not isinstance(req, dict):
            raise Refused("request body must be a JSON object")
        if unknown := set(req) - WRITE_KEYS:
            raise Refused(f"unknown fields: {sorted(unknown)}")
        # What was asked for goes into the audit line before any check, so a
        # refusal records it too.
        audit["repo"] = str(req.get("repo"))[:100]
        audit["branch"] = str(req.get("branch"))[:100]
        if isinstance(req.get("files"), list):
            audit["files"] = [str(f.get("path"))[:200] for f in req["files"][:50] if isinstance(f, dict)]
        repo = check_repo(req.get("repo"), self.settings.allowed_repos)
        branch = check_branch(req.get("branch"))
        title = check_title(req.get("title"))
        body = check_body(req.get("body"), self.settings.limits)
        files = check_files(req.get("files"), self.settings.limits)
        bot = self.bot_login()

        with self._write_lock, self.gh.token(repo, write=True, audit=audit) as s:
            default = s.call("GET", "")["default_branch"]
            if branch == default or not branch.startswith(BRANCH_PREFIX):
                raise Refused("never writes to the default branch", 403)
            base_sha = self._ref_sha(s, default)
            if base_sha is None:
                raise Refused(f"default branch {default} not found", 502)
            head_sha = self._ref_sha(s, branch)
            if head_sha is not None:
                self._check_owned(s, default, branch, bot)
            parent = head_sha or base_sha
            open_pr = self._open_pr_for(s, branch)
            if open_pr is None:
                self._check_open_cap(s, bot)

            root_tree = s.call("GET", f"/git/commits/{parent}")["tree"]["sha"]
            walker = TreeWalker(s)
            entries = []
            for change in files:
                mode, sha = walker.lookup(root_tree, change.path)
                write_mode = check_existing_entry(change.path, mode, sha, change.expected_sha)
                entries.append({"path": change.path, "mode": write_mode, "type": "blob", "content": change.content})
            tree = s.call("POST", "/git/trees", {"base_tree": root_tree, "tree": entries})
            if tree["sha"] == root_tree:
                raise Refused("the change is identical to the branch: nothing to commit")
            commit = s.call(
                "POST", "/git/commits",
                {"message": f"{title}\n\n{TRAILER}\n", "tree": tree["sha"], "parents": [parent]},
            )
            if head_sha is None:
                s.call("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
            else:
                s.call("PATCH", f"/git/refs/heads/{branch}", {"sha": commit["sha"], "force": False})
            audit["commit"] = commit["sha"]

            pr_body = body + footer(caller)
            if open_pr is not None:
                pr = s.call("PATCH", f"/pulls/{open_pr['number']}", {"title": title, "body": pr_body})
                result = "updated"
            else:
                pr = s.call("POST", "/pulls", {"title": title, "head": branch, "base": default, "body": pr_body})
                result = "created"
            if self.settings.label:
                # The PR exists by now: a label failure is recorded, not fatal. The
                # PR stays recognisable by its author, its hermes/ head and the footer.
                try:
                    s.call("POST", f"/issues/{pr['number']}/labels", {"labels": [self.settings.label]})
                    audit["label"] = self.settings.label
                except GitHubError as err:
                    audit["label"] = f"failed: GitHub {err.status}"
            audit["pr"] = pr["html_url"]
            return {
                "result": result,
                "repo": repo,
                "branch": branch,
                "base": default,
                "commit": commit["sha"],
                "pr_number": pr["number"],
                "pr_url": pr["html_url"],
            }

    def _ref_sha(self, s: Session, branch: str) -> str | None:
        try:
            ref = s.call("GET", f"/git/ref/heads/{branch}")
        except GitHubError as err:
            if err.status == 404:
                return None
            raise
        if not isinstance(ref, dict) or ref.get("ref") != f"refs/heads/{branch}":
            return None  # a prefix match (several refs) is not this branch
        return ref["object"]["sha"]

    def _check_owned(self, s: Session, default: str, branch: str, bot: str) -> None:
        """An existing hermes/ branch is updated only if the gateway made every commit on it."""
        cmp = s.call("GET", f"/compare/{default}...{branch}")
        commits = cmp.get("commits") or []
        ahead = int(cmp.get("ahead_by") or 0)
        if ahead == 0 or ahead != len(commits) or ahead > 250:
            raise Refused(f"{branch} exists and is not a gateway branch (ahead {ahead})", 403)
        # A commit made through the API with the App's token is authored by
        # the bot, committed by GitHub (web-flow) and signed by GitHub. A
        # local commit with the bot's e-mail pushed by anyone else is not
        # verified, so it cannot pass for one of ours.
        for c in commits:
            author = (c.get("author") or {}).get("login")
            committer = (c.get("committer") or {}).get("login")
            commit = c.get("commit") or {}
            verified = (commit.get("verification") or {}).get("verified") is True
            if author != bot or committer != "web-flow" or not verified or TRAILER not in commit.get("message", ""):
                raise Refused(f"{branch} has commits the gateway did not make; refusing to touch it", 403)

    def _open_pr_for(self, s: Session, branch: str) -> dict | None:
        owner = s.repo.split("/", 1)[0]
        pulls = s.call("GET", "/pulls", query={"state": "open", "head": f"{owner}:{branch}", "per_page": 10})
        return pulls[0] if pulls else None

    def _check_open_cap(self, s: Session, bot: str) -> None:
        pulls = s.call("GET", "/pulls", query={"state": "open", "per_page": 100})
        mine = [
            p for p in pulls
            if (p.get("user") or {}).get("login") == bot
            and str((p.get("head") or {}).get("ref", "")).startswith(BRANCH_PREFIX)
        ]
        if len(mine) >= self.settings.max_open_prs:
            raise Refused(
                f"{len(mine)} gateway pull requests already open on {s.repo} "
                f"(cap {self.settings.max_open_prs}); close or merge one first", 429)

    # --- read ---------------------------------------------------------------

    def _read_commit(self, s: Session, ref: str | None) -> tuple[str, str]:
        if ref is None:
            ref = s.call("GET", "")["default_branch"]
            sha = self._ref_sha(s, ref)
        elif ref.startswith(BRANCH_PREFIX):
            sha = self._ref_sha(s, ref)
        else:
            sha = ref
        if sha is None:
            raise Refused(f"ref {ref} not found", 404)
        return ref, sha

    def read_file(self, repo: object, path: object, ref: object, audit: dict) -> dict:
        repo = audit["repo"] = check_repo(repo, self.settings.allowed_repos)
        path = check_path(path, for_read=True)
        audit["files"] = [path]
        ref = check_ref(ref)
        with self.gh.token(repo, write=False, audit=audit) as s:
            ref, commit = self._read_commit(s, ref)
            tree = s.call("GET", f"/git/commits/{commit}")["tree"]["sha"]
            mode, sha, size = TreeWalker(s).lookup(tree, path, with_size=True)
            if mode is None:
                raise Refused(f"{path} not found at {ref}", 404)
            if mode not in (MODE_FILE, MODE_EXEC):
                raise Refused(f"{path} is not a regular file (mode {mode}); not served", 403)
            if size is not None and size > self.settings.read_max_bytes:
                raise Refused(f"{path} is {size} bytes, over the read limit", 413)
            blob = s.call("GET", f"/git/blobs/{sha}")
            raw = base64.b64decode(blob.get("content", "")) if blob.get("encoding") == "base64" else b""
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise Refused(f"{path} is binary; not served", 415) from None
            if "\x00" in text:
                raise Refused(f"{path} is binary; not served", 415)
            return {"repo": repo, "ref": ref, "commit": commit, "path": path, "sha": sha,
                    "size": len(raw), "content": text}

    def list_tree(self, repo: object, path: object, ref: object, audit: dict) -> dict:
        repo = audit["repo"] = check_repo(repo, self.settings.allowed_repos)
        path = "" if path in (None, "") else check_path(path, for_read=True)
        audit["files"] = [path or "/"]
        ref = check_ref(ref)
        with self.gh.token(repo, write=False, audit=audit) as s:
            ref, commit = self._read_commit(s, ref)
            tree_sha = s.call("GET", f"/git/commits/{commit}")["tree"]["sha"]
            if path:
                mode, tree_sha = TreeWalker(s).lookup(tree_sha, path)
                if mode != MODE_DIR:
                    raise Refused(f"{path} is not a directory at {ref}", 404)
            tree = s.call("GET", f"/git/trees/{tree_sha}")
            kinds = {"100644": "file", "100755": "file", "040000": "dir", "120000": "symlink", "160000": "submodule"}
            entries = [
                {"name": e["path"], "path": f"{path}/{e['path']}" if path else e["path"],
                 "type": kinds.get(e.get("mode"), "other"), "sha": e.get("sha"), "size": e.get("size")}
                for e in tree.get("tree", [])
            ]
            return {"repo": repo, "ref": ref, "commit": commit, "path": path, "entries": entries,
                    "truncated": bool(tree.get("truncated"))}


class TreeWalker:
    """Resolve a path one directory at a time (no recursive listing, which GitHub truncates)."""

    def __init__(self, s: Session):
        self.s = s
        self._cache: dict[str, dict[str, dict]] = {}

    def _entries(self, sha: str) -> dict[str, dict]:
        if sha not in self._cache:
            tree = self.s.call("GET", f"/git/trees/{sha}")
            if tree.get("truncated"):
                raise Refused("directory too large to inspect safely", 413)
            self._cache[sha] = {e["path"]: e for e in tree.get("tree", [])}
        return self._cache[sha]

    def lookup(self, root: str, path: str, with_size: bool = False):
        """(mode, sha[, size]) of `path`, or Nones if it does not exist. Refuses symlinked parents."""
        parts = path.split("/")
        tree = root
        for i, part in enumerate(parts):
            entry = self._entries(tree).get(part)
            if entry is None:
                return (None, None, None) if with_size else (None, None)
            if i == len(parts) - 1:
                mode = entry["mode"]
                if mode == "40000":
                    mode = MODE_DIR
                return (mode, entry["sha"], entry.get("size")) if with_size else (mode, entry["sha"])
            mode = MODE_DIR if entry["mode"] in ("040000", "40000") else entry["mode"]
            check_parent_entry(path, "/".join(parts[: i + 1]), mode)
            tree = entry["sha"]
        raise AssertionError("unreachable")
