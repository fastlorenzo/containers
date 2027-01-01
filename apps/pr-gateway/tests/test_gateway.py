"""Unit tests for pr-gateway: one or more per rule, refusals included.

Run from apps/pr-gateway:  python -m pytest
Needs only cryptography and pytest; GitHub is the in-memory fake in
fakegithub.py and the gateway runs as a real HTTP server on 127.0.0.1.
"""

import io
import json
import os
import sys
import threading
import urllib.error
import urllib.request

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, HERE)

from fakegithub import BOT, FakeGitHub  # noqa: E402
from pr_gateway import github, rules, server  # noqa: E402
from pr_gateway.service import TRAILER  # noqa: E402

CALLER_TOKEN = "c" * 40
REPOS = "fastlorenzo/k8s-home,fastlorenzo/k8s-infra,fastlorenzo/infra"


@pytest.fixture(scope="session")
def app_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("app")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (d / "PRIVATE_KEY").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (d / "APP_ID").write_text("123\n")
    (d / "INSTALLATION_ID").write_text("456\n")
    return str(d)


class Harness:
    def __init__(self, app_dir, **env):
        self.gh = FakeGitHub("k8s-home", "k8s-infra", "infra", "other")
        self.log = io.StringIO()
        server.setup_logging(self.log)
        environ = {"GITHUB_APP_DIR": app_dir, "PR_GATEWAY_ALLOWED_REPOS": REPOS,
                   "PR_GATEWAY_TOKEN_HERMES_WEB": CALLER_TOKEN, **env}
        self.app = server.build_app(environ, transport=self.gh)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.app))
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def request(self, method, path, payload=None, token=CALLER_TOKEN):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def pull(self, **over):
        payload = {"repo": "fastlorenzo/infra", "branch": "hermes/fix-one", "title": "fix: one thing",
                   "body": "Alert: X\nRoot cause: Y", "files": [{"path": "docs/a.md", "content": "hello\n",
                                                                  "expected_sha": None}]}
        payload.update(over)
        return self.request("POST", "/v1/pulls", payload)

    def audit(self):
        return [json.loads(line) for line in self.log.getvalue().splitlines() if line.strip()]

    def repo(self, name="infra"):
        return self.gh.repos[f"fastlorenzo/{name}"]

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def h(app_dir):
    harness = Harness(app_dir)
    yield harness
    harness.close()


def files_of(change):
    return [{"path": p, "content": c, "expected_sha": None} for p, c in change.items()]


# --- happy path: PR against the default branch, labelled, body + footer ---------

def test_opens_pr_against_default_branch_labelled_with_body_and_footer(h):
    main_before = h.repo().refs["main"]
    status, out = h.pull()
    assert status == 201, out
    assert out["result"] == "created" and out["base"] == "main" and out["branch"] == "hermes/fix-one"
    pr = h.repo().pulls[0]
    assert pr["base"]["ref"] == "main" and pr["head"]["ref"] == "hermes/fix-one"
    assert pr["body"].startswith("Alert: X\nRoot cause: Y")
    assert "Opened by pr-gateway for hermes-web" in pr["body"]
    assert h.repo().labels[1] == ["hermes-gateway"]
    assert h.repo().refs["main"] == main_before
    assert h.repo().read("hermes/fix-one", "docs/a.md") == b"hello\n"
    assert TRAILER in h.repo().commits[h.repo().refs["hermes/fix-one"]]["message"]


# --- branches -------------------------------------------------------------------

@pytest.mark.parametrize("branch", ["main", "feature/x", "hermes/", "hermes/A", "hermes/a/b", "hermes/../main",
                                    "hermes/a.lock", "refs/heads/hermes/a", "Hermes/a", "hermes/-a", None])
def test_refuses_branches_outside_hermes_prefix(h, branch):
    status, out = h.pull(branch=branch)
    assert status == 403, out
    assert h.gh.write_calls() == []


def test_never_writes_default_branch_even_if_named_like_hermes(h):
    h.repo().default = "hermes/main"
    h.repo().refs["hermes/main"] = h.repo().refs["main"]
    before = h.repo().refs["hermes/main"]
    status, out = h.pull(branch="hermes/main")
    assert status == 403 and "default branch" in out["reason"]
    assert h.repo().refs["hermes/main"] == before


def test_refuses_existing_branch_it_did_not_create(h):
    h.repo().commit_files("hermes/fix-one", {"x.md": ("100644", b"human\n")}, author="fastlorenzo")
    before = h.repo().refs["hermes/fix-one"]
    status, out = h.pull()
    assert status == 403 and "did not make" in out["reason"]
    assert h.repo().refs["hermes/fix-one"] == before


def test_refuses_branch_with_an_unverified_commit_claiming_to_be_the_bot(h):
    assert h.pull()[0] == 201
    h.repo().commit_files("hermes/fix-one", {"x.md": ("100644", b"x")}, author=BOT, message=f"forged\n\n{TRAILER}")
    # Bot e-mail as author, but pushed from a clone: GitHub shows the bot as
    # author, yet the committer is not web-flow and the commit is unverified.
    head = h.repo().refs["hermes/fix-one"]
    h.repo().commits[head]["pushed_locally"] = True
    status, out = h.pull(branch="hermes/fix-one", files=files_of({"docs/b.md": "y\n"}))
    assert status == 403 and "did not make" in out["reason"]
    assert h.repo().refs["hermes/fix-one"] == head


def test_refuses_existing_branch_with_no_commits_of_its_own(h):
    h.repo().refs["hermes/fix-one"] = h.repo().refs["main"]
    status, out = h.pull()
    assert status == 403 and "not a gateway branch" in out["reason"]


def test_updates_own_branch_fast_forward_only(h):
    assert h.pull()[0] == 201
    sha = h.repo().blob_sha("hermes/fix-one", "docs/a.md")
    first = h.repo().refs["hermes/fix-one"]
    status, out = h.pull(files=[{"path": "docs/a.md", "content": "hello again\n", "expected_sha": sha}],
                         body="Second analysis")
    assert status == 200 and out["result"] == "updated", out
    patches = [c for c in h.gh.calls if c[0] == "PATCH" and "/git/refs/" in c[1]]
    assert patches and all(c[2]["force"] is False for c in patches)
    assert h.repo().commits[h.repo().refs["hermes/fix-one"]]["parents"] == [first]
    assert h.repo().pulls[0]["body"].startswith("Second analysis") and len(h.repo().pulls) == 1


def test_allowlist_blocks_delete_merge_approve_force_and_foreign_refs():
    blocked = [
        ("DELETE", "/repos/o/r/git/refs/heads/hermes/x", None),
        ("DELETE", "/repos/o/r", None),
        ("PUT", "/repos/o/r/pulls/1/merge", {}),
        ("POST", "/repos/o/r/pulls/1/reviews", {"event": "APPROVE"}),
        ("PUT", "/repos/o/r/contents/README.md", {}),
        ("POST", "/repos/o/r/merges", {}),
        ("PATCH", "/repos/o/r/git/refs/heads/main", {"sha": "a" * 40, "force": False}),
        ("PATCH", "/repos/o/r/git/refs/heads/hermes/x", {"sha": "a" * 40, "force": True}),
        ("POST", "/repos/o/r/git/refs", {"ref": "refs/heads/main", "sha": "a" * 40}),
        ("POST", "/repos/o/r/git/refs", {"ref": "refs/tags/v1", "sha": "a" * 40}),
        ("PATCH", "/repos/o/r/pulls/1", {"state": "closed"}),
        ("PATCH", "/repos/o/r/pulls/1", {"base": "other"}),
        ("POST", "/repos/o/r/pulls", {"head": "main", "base": "x"}),
        ("POST", "/app/installations/1/access_tokens", {"repositories": ["a", "b"],
                                                        "permissions": github.WRITE_PERMISSIONS}),
        ("POST", "/app/installations/1/access_tokens", {"repositories": ["a"],
                                                        "permissions": {"contents": "write", "checks": "write"}}),
    ]
    for method, path, body in blocked:
        auth = "jwt" if path.startswith("/app/") else "token"
        with pytest.raises(github.NotAllowed):
            github._check_allowed(method, path, auth, body)


# --- paths and content ----------------------------------------------------------

@pytest.mark.parametrize("path", [".github/workflows/ci.yaml", ".GitHub/CODEOWNERS", "sub/.github/x.yaml",
                                  ".github"])
def test_refuses_github_dir(h, path):
    status, out = h.pull(files=files_of({path: "x\n"}))
    assert status == 403, out
    assert h.gh.write_calls() == []


@pytest.mark.parametrize("path", ["cluster/apps/x/app/x.sops.yaml", "a/b.SOPS.yml", ".sops.yaml", "certs/tls.key",
                                  "x/id_ed25519", "a/.env", "prod.env", "cluster/x/cluster-secrets.yaml",
                                  "kubeconfig", "a/credentials.json", "a/mint-token.sh", "ca.pem"])
def test_refuses_secret_looking_files(h, path):
    status, out = h.pull(files=files_of({path: "x\n"}))
    assert status == 403, out


@pytest.mark.parametrize("path", [".mise.toml", ".mise/config.toml", "Taskfile.yaml", "justfile", "AGENTS.md",
                                  "k8s-home/CLAUDE.md", ".vscode/tasks.json", ".pre-commit-config.yaml",
                                  ".gitmodules", ".envrc", ".renovaterc.json5", ".codex/x.md", "Makefile"])
def test_refuses_repo_tooling_and_agent_instruction_files(h, path):
    status, out = h.pull(files=files_of({path: "x\n"}))
    assert status == 403, out


@pytest.mark.parametrize("content,label", [
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n", "private key"),
    ("password: ENC[AES256_GCM,data:abc]\n", "SOPS"),
    ("apiVersion: v1\nkind: Secret\nstringData:\n  a: b\n", "Kubernetes Secret"),
    ("token: ghp_" + "a" * 36 + "\n", "GitHub token"),
    ("AGE-SECRET-KEY-1" + "Q" * 58 + "\n", "age"),
])
def test_refuses_secret_looking_content(h, content, label):
    status, out = h.pull(files=files_of({"docs/a.md": content}))
    assert status == 403 and label in out["reason"], out


@pytest.mark.parametrize("content", ["a\x00b", "\x7fELF", "ok\x1b[31m"])
def test_refuses_binary_content(h, content):
    status, out = h.pull(files=files_of({"docs/a.md": content}))
    assert status == 422 and "binary" in out["reason"], out


def test_refuses_non_string_content(h):
    status, out = h.pull(files=[{"path": "docs/a.md", "content": [1, 2], "expected_sha": None}])
    assert status == 422 and "string" in out["reason"]


def test_refuses_extra_file_fields_such_as_mode_or_delete(h):
    status, _ = h.pull(files=[{"path": "docs/a.md", "content": "x", "expected_sha": None, "mode": "120000"}])
    assert status == 422
    status, _ = h.pull(files=[{"path": "docs/a.md", "delete": True}])
    assert status == 422


def test_refuses_writing_over_a_symlink(h):
    h.repo().commit_files("main", {"docs/link.md": ("120000", b"../README.md")})
    sha = h.repo().blob_sha("main", "docs/link.md")
    status, out = h.pull(files=[{"path": "docs/link.md", "content": "x\n", "expected_sha": sha}])
    assert status == 403 and "symlink" in out["reason"], out
    assert not any(c[1].endswith("/git/trees") for c in h.gh.write_calls())


def test_refuses_writing_through_a_symlinked_directory(h):
    h.repo().commit_files("main", {"linkdir": ("120000", b"/etc")})
    status, out = h.pull(files=files_of({"linkdir/notes.md": "x\n"}))
    assert status == 403 and "symlink" in out["reason"], out


def test_refuses_writing_over_a_submodule(h):
    repo = h.repo()
    tree = repo.write_path(repo.commits[repo.refs["main"]]["tree"], "k8s-home", "160000", target="b" * 40)
    repo.refs["main"] = repo.put_commit(tree, [repo.refs["main"]], "sub", "fastlorenzo")
    status, out = h.pull(files=[{"path": "k8s-home", "content": "x\n", "expected_sha": "b" * 40}])
    assert status == 403 and "submodule" in out["reason"], out


@pytest.mark.parametrize("path", ["../etc/passwd", "/etc/passwd", "a/../../b", "a//b", "./a", "a/./b", "a\\b",
                                  "a/", "", "a/\x01b", ".git/config", "a/.git/hooks/pre-commit",
                                  "\u0435vil.md", "docs/ a.md"])
def test_refuses_paths_outside_the_repository(h, path):
    status, out = h.pull(files=files_of({path: "x\n"}))
    assert status in (403, 422), out
    assert h.gh.write_calls() == []


def test_refuses_oversized_changes(app_dir):
    h = Harness(app_dir, PR_GATEWAY_MAX_FILE_BYTES="100", PR_GATEWAY_MAX_TOTAL_BYTES="150", PR_GATEWAY_MAX_FILES="3")
    try:
        assert h.pull(files=files_of({"a.md": "x" * 101}))[0] == 413
        assert h.pull(files=files_of({"a.md": "x" * 80, "b.md": "x" * 80}))[0] == 413
        assert h.pull(files=files_of({f"{i}.md": "x" for i in range(4)}))[0] == 413
        assert h.pull(body="x" * 70_000)[0] == 413
        assert h.gh.write_calls() == []
    finally:
        h.close()


def test_refuses_stale_or_missing_expected_sha(h):
    h.repo().commit_files("main", {"docs/a.md": ("100644", b"current\n")})
    status, out = h.pull()  # expected_sha None but the file exists
    assert status == 409 and "expected_sha" in out["reason"]
    status, out = h.pull(files=[{"path": "docs/a.md", "content": "new\n", "expected_sha": "0" * 40}])
    assert status == 409 and "stale" in out["reason"]


def test_refuses_a_change_identical_to_the_branch(h):
    h.repo().commit_files("main", {"docs/a.md": ("100644", b"hello\n")})
    sha = h.repo().blob_sha("main", "docs/a.md")
    status, out = h.pull(files=[{"path": "docs/a.md", "content": "hello\n", "expected_sha": sha}])
    assert status == 422 and "nothing to commit" in out["reason"]
    assert "hermes/fix-one" not in h.repo().refs


# --- repositories, caps, rate --------------------------------------------------

@pytest.mark.parametrize("repo", ["fastlorenzo/other", "fastlorenzo/containers", "infra", "evil/infra",
                                  "fastlorenzo/infra/../other"])
def test_refuses_repositories_outside_the_list(h, repo):
    status, out = h.pull(repo=repo)
    assert status == 403, out
    assert not any("access_tokens" in c[1] for c in h.gh.calls)


def test_cap_on_open_gateway_prs_per_repository(app_dir):
    h = Harness(app_dir, PR_GATEWAY_MAX_OPEN_PRS="2")
    try:
        assert h.pull(branch="hermes/a")[0] == 201
        assert h.pull(branch="hermes/b")[0] == 201
        status, out = h.pull(branch="hermes/c")
        assert status == 429 and "cap 2" in out["reason"]
        assert "hermes/c" not in h.repo().refs
        assert h.pull(branch="hermes/x", repo="fastlorenzo/k8s-home")[0] == 201  # per repository
        h.repo().pulls[0]["state"] = "closed"
        assert h.pull(branch="hermes/c")[0] == 201
    finally:
        h.close()


def test_requests_per_hour(app_dir):
    h = Harness(app_dir, PR_GATEWAY_WRITES_PER_HOUR="2", PR_GATEWAY_READS_PER_HOUR="3")
    try:
        assert h.pull(branch="hermes/a")[0] == 201
        assert h.pull(branch="main")[0] == 403  # refusals count too
        status, out = h.pull(branch="hermes/b")
        assert status == 429 and "per hour" in out["reason"]
        for _ in range(3):
            assert h.request("GET", "/v1/tree?repo=fastlorenzo/infra")[0] == 200
        assert h.request("GET", "/v1/tree?repo=fastlorenzo/infra")[0] == 429
    finally:
        h.close()


def test_rate_limiter_window_slides():
    now = [0.0]
    limiter = rules.RateLimiter(2, clock=lambda: now[0])
    limiter.hit("w")
    limiter.hit("w")
    with pytest.raises(rules.Refused):
        limiter.hit("w")
    now[0] = 3600.0
    limiter.hit("w")


# --- the installation token -----------------------------------------------------

def test_token_is_minted_per_request_for_one_repo_with_contents_and_pull_requests_only(h):
    h.pull()
    h.pull(branch="hermes/two", repo="fastlorenzo/k8s-home")
    mints = [c[2] for c in h.gh.calls if c[1].endswith("/access_tokens")]
    assert mints == [
        {"repositories": ["infra"], "permissions": {"contents": "write", "pull_requests": "write"}},
        {"repositories": ["k8s-home"], "permissions": {"contents": "write", "pull_requests": "write"}},
    ]
    assert all("checks" not in m["permissions"] for m in mints)


def test_token_is_revoked_after_success_and_after_refusal(h):
    h.pull()
    h.repo().commit_files("hermes/human", {"x.md": ("100644", b"x")})
    assert h.pull(branch="hermes/human")[0] == 403
    assert h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=docs/missing.md")[0] == 404
    assert len(h.gh.tokens) == 3 and all(t["revoked"] for t in h.gh.tokens.values())


def test_token_wider_than_requested_is_refused_and_revoked(h):
    h.gh.widen_tokens = True
    status, out = h.pull()
    assert status == 502 and "wider" in out["reason"]
    assert all(t["revoked"] for t in h.gh.tokens.values())
    assert "hermes/fix-one" not in h.repo().refs


def test_token_never_returned_or_logged(h):
    responses = [h.pull(), h.pull(branch="main"), h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=docs/a.md",
                                                             token=None)]
    responses.append(h.request("GET", "/v1/tree?repo=fastlorenzo/infra"))
    blob = json.dumps(responses) + h.log.getvalue()
    for token in h.gh.tokens:
        assert token not in blob
    assert "ghs_" not in blob and "eyJ" not in blob and CALLER_TOKEN not in blob


def test_log_redacts_token_shaped_strings(h):
    server.audit_log({"reason": "x ghs_" + "A" * 36 + " Bearer abc.def eyJhbGciOi.eyJpc3Mi.sig"})
    line = h.log.getvalue()
    assert "ghs_" not in line and "abc.def" not in line and "eyJ" not in line


# --- audit log and caller auth --------------------------------------------------

def test_every_request_and_refusal_is_logged(h):
    h.pull()
    h.pull(files=files_of({".github/workflows/x.yaml": "x"}))
    h.request("POST", "/v1/pulls", {"repo": "fastlorenzo/infra"}, token="wrong" * 10)
    h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=docs/a.md&ref=hermes/fix-one")
    entries = h.audit()
    assert [e["result"] for e in entries] == ["ok", "refused", "refused", "ok"]
    ok, refused, unauth, read = entries
    assert ok["caller"] == "hermes-web" and ok["repo"] == "fastlorenzo/infra" and ok["branch"] == "hermes/fix-one"
    assert ok["files"] == ["docs/a.md"] and ok["pr"].endswith("/pull/1") and ok["status"] == 201
    assert ok["token_revoked"] is True and read["token_revoked"] is True and ok["label"] == "hermes-gateway"
    assert refused["files"] == [".github/workflows/x.yaml"] and ".github" in refused["reason"]
    assert unauth["caller"] is None and unauth["status"] == 401
    h.pull(branch="main")
    aimed = h.audit()[-1]
    assert aimed["result"] == "refused" and aimed["branch"] == "main" and aimed["files"] == ["docs/a.md"]
    assert read["route"] == "/v1/file" and read["files"] == ["docs/a.md"]
    assert "hello" not in h.log.getvalue()  # contents are never logged


@pytest.mark.parametrize("token", [None, "", "x" * 40, CALLER_TOKEN[:-1]])
def test_callers_must_present_a_known_token(h, token):
    status, out = h.request("POST", "/v1/pulls", {"repo": "fastlorenzo/infra"}, token=token)
    assert status == 401, out
    status, out = h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=a.md", token=token)
    assert status == 401, out
    assert h.gh.calls == []  # not a single GitHub call, not even a token mint


def test_short_or_missing_caller_tokens_do_not_start(app_dir):
    with pytest.raises(ValueError):
        server.build_app({"GITHUB_APP_DIR": app_dir, "PR_GATEWAY_TOKEN_X": "short"}, transport=FakeGitHub())


def test_unknown_routes_and_methods_are_refused(h):
    assert h.request("DELETE", "/v1/pulls")[0] == 404
    assert h.request("PUT", "/v1/pulls", {})[0] == 404
    assert h.request("GET", "/v1/merge")[0] == 404


# --- read path --------------------------------------------------------------------

def test_reads_files_and_trees_with_a_read_only_token(h):
    h.repo().commit_files("main", {"cluster/a.yaml": ("100644", b"a: 1\n")})
    status, out = h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=cluster/a.yaml")
    assert status == 200 and out["content"] == "a: 1\n" and out["ref"] == "main"
    assert out["sha"] == h.repo().blob_sha("main", "cluster/a.yaml")
    status, out = h.request("GET", "/v1/tree?repo=fastlorenzo/infra&path=cluster")
    assert status == 200 and out["entries"][0]["name"] == "a.yaml" and out["entries"][0]["type"] == "file"
    mints = [c[2] for c in h.gh.calls if c[1].endswith("/access_tokens")]
    assert mints and all(m["permissions"] == {"contents": "read"} for m in mints)
    assert h.gh.write_calls() == [c for c in h.gh.write_calls() if c[1].endswith(("/access_tokens", "/token"))]


def test_read_refuses_secret_files_symlinks_other_repos_and_odd_refs(h):
    h.repo().commit_files("main", {"docs/link.md": ("120000", b"../x"), "s.sops.yaml": ("100644", b"x")})
    assert h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=s.sops.yaml")[0] == 403
    assert h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=docs/link.md")[0] == 403
    assert h.request("GET", "/v1/file?repo=fastlorenzo/other&path=a")[0] == 403
    assert h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=a&ref=feature/x")[0] == 403
    assert h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=../x")[0] == 403
    assert h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=a&path=b")[0] == 422


def test_read_allows_workflow_files(h):
    h.repo().commit_files("main", {".github/workflows/ci.yaml": ("100644", b"on: push\n")})
    status, out = h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=.github/workflows/ci.yaml")
    assert status == 200 and out["content"] == "on: push\n"


def test_read_refuses_binary_files(h):
    h.repo().commit_files("main", {"img.png": ("100644", b"\x89PNG\x00\xff")})
    assert h.request("GET", "/v1/file?repo=fastlorenzo/infra&path=img.png")[0] == 415


def test_label_failure_is_recorded_not_fatal(h):
    h.gh.fail_labels = True
    status, out = h.pull()
    assert status == 201 and out["pr_url"].endswith("/pull/1")
    assert h.audit()[-1]["label"] == "failed: GitHub 403"


def test_bot_login_is_the_apps(h):
    h.pull()
    assert h.app.gateway.bot_login() == BOT
