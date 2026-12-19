"""An in-memory GitHub for the gateway tests: refs, trees, commits, blobs, pulls, App tokens.

It implements only what the gateway's allowlist permits, and records every
call (method, path, body) so a test can assert what was, and was not, sent.
"""

import base64
import hashlib
import json
import urllib.parse

BOT = "alix-ai-ops[bot]"


def _sha(kind: str, payload) -> str:
    return hashlib.sha1(f"{kind}:{json.dumps(payload, sort_keys=True)}".encode()).hexdigest()


class Repo:
    def __init__(self, full_name: str, default: str = "main"):
        self.full_name = full_name
        self.default = default
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, dict]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.pulls: list[dict] = []
        self.labels: dict[int, list[str]] = {}
        empty = self.put_tree({})
        root = self.put_commit(empty, [], "init", "fastlorenzo")
        self.refs[default] = root

    def put_blob(self, data: bytes) -> str:
        sha = _sha("blob", base64.b64encode(data).decode())
        self.blobs[sha] = data
        return sha

    def put_tree(self, entries: dict[str, dict]) -> str:
        sha = _sha("tree", entries)
        self.trees[sha] = entries
        return sha

    def put_commit(self, tree: str, parents: list[str], message: str, author: str) -> str:
        sha = _sha("commit", [tree, parents, message, author, len(self.commits)])
        self.commits[sha] = {"tree": tree, "parents": parents, "message": message, "author": author}
        return sha

    def write_path(self, tree_sha: str, path: str, mode: str, data: bytes | None = None, target: str | None = None) -> str:
        """Return a new tree with `path` set (blob from data, or an explicit sha for links/submodules)."""
        parts = path.split("/")
        entries = dict(self.trees[tree_sha])
        if len(parts) == 1:
            sha = target if target else self.put_blob(data or b"")
            entry = {"path": parts[0], "mode": mode, "type": "commit" if mode == "160000" else "blob", "sha": sha}
            if mode in ("100644", "100755", "120000"):
                entry["size"] = len(self.blobs.get(sha, b""))
            entries[parts[0]] = entry
        else:
            sub = entries.get(parts[0])
            sub_sha = sub["sha"] if sub and sub["mode"] == "040000" else self.put_tree({})
            new_sub = self.write_path(sub_sha, "/".join(parts[1:]), mode, data, target)
            entries[parts[0]] = {"path": parts[0], "mode": "040000", "type": "tree", "sha": new_sub}
        return self.put_tree(entries)

    def commit_files(self, branch: str, files: dict[str, tuple[str, bytes]], author: str = "fastlorenzo",
                     message: str = "change", base: str | None = None) -> str:
        parent = self.refs.get(branch) or self.refs[base or self.default]
        tree = self.commits[parent]["tree"]
        for path, (mode, data) in files.items():
            if mode == "120000":
                tree = self.write_path(tree, path, mode, data)
            else:
                tree = self.write_path(tree, path, mode, data)
        sha = self.put_commit(tree, [parent], message, author)
        self.refs[branch] = sha
        return sha

    def ancestors(self, sha: str) -> set[str]:
        seen, stack = set(), [sha]
        while stack:
            s = stack.pop()
            if s not in seen:
                seen.add(s)
                stack.extend(self.commits[s]["parents"])
        return seen

    def blob_sha(self, ref: str, path: str) -> str:
        tree = self.commits[self.refs[ref]]["tree"]
        for part in path.split("/"):
            entry = self.trees[tree][part]
            tree = entry["sha"]
        return entry["sha"]

    def read(self, ref: str, path: str) -> bytes:
        return self.blobs[self.blob_sha(ref, path)]


class FakeGitHub:
    def __init__(self, *names: str, owner: str = "fastlorenzo"):
        self.repos = {f"{owner}/{n}": Repo(f"{owner}/{n}") for n in names}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.tokens: dict[str, dict] = {}
        self.widen_tokens = False
        self.fail_labels = False
        self.issued = 0

    # --- helpers for tests ----------------------------------------------------
    def write_calls(self):
        return [c for c in self.calls if c[0] != "GET"]

    # --- transport ------------------------------------------------------------
    def __call__(self, method: str, url: str, headers: dict, data: bytes | None, timeout: float):
        parts = urllib.parse.urlsplit(url)
        path = parts.path
        query = dict(urllib.parse.parse_qsl(parts.query))
        body = json.loads(data) if data else None
        self.calls.append((method, path, body))
        auth = headers.get("Authorization", "")[len("Bearer "):]

        if path == "/app" and method == "GET":
            return 200, {"slug": "alix-ai-ops"}
        if path.startswith("/app/installations/") and path.endswith("/access_tokens"):
            if not auth.startswith("eyJ"):
                return 401, {"message": "JWT required"}
            self.issued += 1
            token = f"ghs_{'T' * 30}{self.issued:06d}"
            name = body["repositories"][0]
            repo = f"fastlorenzo/{name}"
            perms = dict(body["permissions"])
            if self.widen_tokens:
                perms["checks"] = "write"
            self.tokens[token] = {"repo": repo, "perms": perms, "revoked": False}
            return 201, {"token": token, "permissions": {**perms, "metadata": "read"},
                         "repository_selection": "selected", "repositories": [{"full_name": repo}]}
        if path == "/installation/token" and method == "DELETE":
            self.tokens[auth]["revoked"] = True
            return 204, None

        tok = self.tokens.get(auth)
        if tok is None or tok["revoked"]:
            return 401, {"message": "Bad credentials"}
        segs = path.split("/")
        full = f"{segs[2]}/{segs[3]}"
        if full != tok["repo"]:
            return 404, {"message": "Not Found"}
        repo = self.repos[full]
        rest = "/" + "/".join(segs[4:]) if len(segs) > 4 else ""
        writes = method != "GET"
        if writes and tok["perms"].get("contents") != "write":
            return 403, {"message": "Resource not accessible by integration"}

        if rest == "" and method == "GET":
            return 200, {"full_name": full, "default_branch": repo.default}
        if rest.startswith("/git/ref/heads/") and method == "GET":
            name = rest[len("/git/ref/heads/"):]
            if name not in repo.refs:
                return 404, {"message": "Not Found"}
            return 200, {"ref": f"refs/heads/{name}", "object": {"sha": repo.refs[name], "type": "commit"}}
        if rest.startswith("/git/commits/") and method == "GET":
            c = repo.commits[segs[-1]]
            return 200, {"sha": segs[-1], "tree": {"sha": c["tree"]}, "parents": [{"sha": p} for p in c["parents"]]}
        if rest.startswith("/git/trees/") and method == "GET":
            entries = repo.trees.get(segs[-1])
            if entries is None:
                return 404, {"message": "Not Found"}
            return 200, {"sha": segs[-1], "tree": list(entries.values()), "truncated": False}
        if rest.startswith("/git/blobs/") and method == "GET":
            data = repo.blobs[segs[-1]]
            return 200, {"sha": segs[-1], "encoding": "base64", "content": base64.b64encode(data).decode(),
                         "size": len(data)}
        if rest.startswith("/compare/"):
            base, head = rest[len("/compare/"):].split("...")
            base_anc = repo.ancestors(repo.refs[base])
            commits, stack = [], [repo.refs[head]]
            while stack:
                s = stack.pop()
                if s in base_anc or any(c["sha"] == s for c in commits):
                    continue
                c = repo.commits[s]
                api = c["author"] == BOT and not c.get("pushed_locally")
                commits.append({"sha": s, "author": {"login": c["author"]},
                                "committer": {"login": "web-flow" if api else c["author"]},
                                "commit": {"message": c["message"], "verification": {"verified": api}}})
                stack.extend(c["parents"])
            return 200, {"ahead_by": len(commits), "commits": list(reversed(commits))}
        if rest == "/pulls" and method == "GET":
            pulls = [p for p in repo.pulls if p["state"] == query.get("state", "open")]
            if "head" in query:
                pulls = [p for p in pulls if f"fastlorenzo:{p['head']['ref']}" == query["head"]]
            return 200, pulls
        if rest == "/git/trees" and method == "POST":
            tree = body["base_tree"]
            for e in body["tree"]:
                tree = repo.write_path(tree, e["path"], e["mode"], e["content"].encode())
            return 201, {"sha": tree}
        if rest == "/git/commits" and method == "POST":
            sha = repo.put_commit(body["tree"], body["parents"], body["message"], BOT)
            return 201, {"sha": sha}
        if rest == "/git/refs" and method == "POST":
            name = body["ref"][len("refs/heads/"):]
            if name in repo.refs:
                return 422, {"message": "Reference already exists"}
            repo.refs[name] = body["sha"]
            return 201, {"ref": body["ref"], "object": {"sha": body["sha"]}}
        if rest.startswith("/git/refs/heads/") and method == "PATCH":
            name = rest[len("/git/refs/heads/"):]
            if body["sha"] != repo.refs[name] and repo.refs[name] not in repo.ancestors(body["sha"]):
                if not body.get("force"):
                    return 422, {"message": "Update is not a fast forward"}
            repo.refs[name] = body["sha"]
            return 200, {"ref": f"refs/heads/{name}", "object": {"sha": body["sha"]}}
        if rest == "/pulls" and method == "POST":
            if tok["perms"].get("pull_requests") != "write":
                return 403, {"message": "Resource not accessible by integration"}
            n = len(repo.pulls) + 1
            pr = {"number": n, "state": "open", "title": body["title"], "body": body["body"],
                  "head": {"ref": body["head"]}, "base": {"ref": body["base"]}, "user": {"login": BOT},
                  "html_url": f"https://github.com/{full}/pull/{n}"}
            repo.pulls.append(pr)
            return 201, pr
        if rest.startswith("/pulls/") and method == "PATCH":
            pr = repo.pulls[int(segs[-1]) - 1]
            pr.update(body)
            return 200, pr
        if rest.startswith("/issues/") and rest.endswith("/labels"):
            if self.fail_labels:
                return 403, {"message": "Resource not accessible by integration"}
            repo.labels.setdefault(int(segs[-2]), []).extend(body["labels"])
            return 200, [{"name": n} for n in body["labels"]]
        return 404, {"message": f"fake: no route for {method} {rest}"}
