"""GitHub access: App JWT, one narrowed installation token per request, and an
endpoint allowlist that is the only way any code here can reach the API.

The allowlist is the server-side guarantee behind "never deletes, never
merges, never approves, never force-moves": those endpoints are simply not
in it, ref writes must target refs/heads/hermes/..., and a ref update must
carry force=false. Anything else raises before a byte leaves the process.

The installation token lives in a local variable for one request, goes only
into the Authorization header, and is revoked (DELETE /installation/token)
when the request ends. It is never returned, logged or put in an exception.
"""

import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .rules import BRANCH_PREFIX, BRANCH_RE, Refused

API = "https://api.github.com"
API_VERSION = "2022-11-28"

_R = r"[A-Za-z0-9_.-]+"  # owner or repository name
_SHA = r"[0-9a-f]{40}"
_REPO = rf"/repos/{_R}/{_R}"

# (method, path regex, auth kind). Query strings are checked separately.
ALLOWED = (
    ("POST", re.compile(r"^/app/installations/[0-9]+/access_tokens$"), "jwt"),
    ("GET", re.compile(r"^/app$"), "jwt"),
    ("DELETE", re.compile(r"^/installation/token$"), "token"),
    ("GET", re.compile(rf"^{_REPO}$"), "token"),
    ("GET", re.compile(rf"^{_REPO}/git/ref/heads/[A-Za-z0-9._/-]+$"), "token"),
    ("GET", re.compile(rf"^{_REPO}/git/commits/{_SHA}$"), "token"),
    ("GET", re.compile(rf"^{_REPO}/git/trees/{_SHA}$"), "token"),
    ("GET", re.compile(rf"^{_REPO}/git/blobs/{_SHA}$"), "token"),
    ("GET", re.compile(rf"^{_REPO}/compare/[A-Za-z0-9._/-]+\.\.\.hermes/[a-z0-9-]+$"), "token"),
    ("GET", re.compile(rf"^{_REPO}/pulls$"), "token"),
    ("POST", re.compile(rf"^{_REPO}/git/trees$"), "token"),
    ("POST", re.compile(rf"^{_REPO}/git/commits$"), "token"),
    ("POST", re.compile(rf"^{_REPO}/git/refs$"), "token"),
    ("PATCH", re.compile(rf"^{_REPO}/git/refs/heads/hermes/[a-z0-9-]+$"), "token"),
    ("POST", re.compile(rf"^{_REPO}/pulls$"), "token"),
    ("PATCH", re.compile(rf"^{_REPO}/pulls/[0-9]+$"), "token"),
    ("POST", re.compile(rf"^{_REPO}/issues/[0-9]+/labels$"), "token"),
)

WRITE_PERMISSIONS = {"contents": "write", "pull_requests": "write"}
READ_PERMISSIONS = {"contents": "read"}


class GitHubError(Exception):
    """A GitHub API failure. Carries the status and GitHub's message, never headers."""

    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub {status}: {message}")
        self.status = status
        self.message = message


class NotAllowed(Exception):
    """A call outside the endpoint allowlist: a bug in the gateway, never sent."""


def _check_allowed(method: str, path: str, auth: str, body: dict | None) -> None:
    for m, regex, kind in ALLOWED:
        if m == method and kind == auth and regex.match(path):
            break
    else:
        raise NotAllowed(f"{method} {path} ({auth}) is not on the gateway's allowlist")
    # Body rules for the writes that touch refs and pull requests.
    if method == "POST" and path.endswith("/git/refs"):
        ref = (body or {}).get("ref", "")
        if not ref.startswith("refs/heads/" + BRANCH_PREFIX) or not BRANCH_RE.match(ref[len("refs/heads/") :]):
            raise NotAllowed(f"ref create outside refs/heads/hermes/: {ref!r}")
    if method == "PATCH" and "/git/refs/" in path:
        if not body or set(body) != {"sha", "force"} or body["force"] is not False:
            raise NotAllowed("ref update must be exactly {sha, force: false}")
    if method == "POST" and path.endswith("/pulls"):
        if not str((body or {}).get("head", "")).startswith(BRANCH_PREFIX):
            raise NotAllowed("pull request head must be a hermes/ branch")
    if method == "PATCH" and "/pulls/" in path:
        if not body or set(body) - {"title", "body"}:
            raise NotAllowed("pull request update may only set title and body")
    if method == "POST" and path.endswith("/access_tokens"):
        perms = (body or {}).get("permissions")
        repos = (body or {}).get("repositories")
        if perms not in (WRITE_PERMISSIONS, READ_PERMISSIONS) or not isinstance(repos, list) or len(repos) != 1:
            raise NotAllowed("token request must name one repository and the gateway's permissions")


def urllib_transport(method: str, url: str, headers: dict, data: bytes | None, timeout: float):
    """Real HTTP. Returns (status, parsed JSON or None). Redirects are not followed for writes."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return err.code, payload


@dataclass(frozen=True)
class AppCredentials:
    app_id: str
    installation_id: str
    private_key_pem: bytes

    @classmethod
    def from_dir(cls, path: str) -> "AppCredentials":
        def read(name: str) -> bytes:
            with open(f"{path}/{name}", "rb") as fh:
                return fh.read().strip()

        app_id = read("APP_ID").decode()
        installation_id = read("INSTALLATION_ID").decode()
        if not app_id.isdigit() or not installation_id.isdigit():
            raise ValueError("APP_ID and INSTALLATION_ID must be numeric")
        return cls(app_id, installation_id, read("PRIVATE_KEY"))


class GitHub:
    """The only object that talks to GitHub. `transport` is injectable for tests."""

    def __init__(self, creds: AppCredentials, transport=urllib_transport, api: str = API,
                 timeout: float = 20.0, clock=time.time):
        self.creds = creds
        self.transport = transport
        self.api = api
        self.timeout = timeout
        self.clock = clock
        key = serialization.load_pem_private_key(creds.private_key_pem, password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("the App private key must be RSA")
        self._key = key
        self.bot_login: str | None = None

    # --- App authentication -------------------------------------------------

    def _jwt(self) -> str:
        def b64(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        now = int(self.clock())
        header = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        payload = b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.creds.app_id}).encode())
        signing_input = f"{header}.{payload}".encode()
        signature = self._key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{header}.{payload}.{b64(signature)}"

    def _call(self, method: str, path: str, auth: str, credential: str, body: dict | None = None,
              query: dict | None = None, ok=(200, 201)):
        _check_allowed(method, path, auth, body)
        url = self.api + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "pr-gateway",
            "Authorization": f"Bearer {credential}",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, payload = self.transport(method, url, headers, data, self.timeout)
        if status not in ok:
            message = payload.get("message", "") if isinstance(payload, dict) else ""
            raise GitHubError(status, str(message)[:300])
        return status, payload

    def load_bot_login(self) -> str:
        """`<app-slug>[bot]`: the login the App's commits and pull requests carry."""
        _, app = self._call("GET", "/app", "jwt", self._jwt())
        self.bot_login = f"{app['slug']}[bot]"
        return self.bot_login

    @contextmanager
    def token(self, repo: str, write: bool, audit: dict | None = None):
        """Mint a token for exactly `repo` with the gateway's permissions; revoke it on exit.

        GitHub narrows an installation token on request (repositories +
        permissions in the body). The response is checked: a token that came
        back wider than asked for is revoked and the request refused.
        """
        owner, name = repo.split("/", 1)
        wanted = WRITE_PERMISSIONS if write else READ_PERMISSIONS
        _, resp = self._call(
            "POST", f"/app/installations/{self.creds.installation_id}/access_tokens", "jwt", self._jwt(),
            body={"repositories": [name], "permissions": dict(wanted)},
        )
        token = resp.get("token") if isinstance(resp, dict) else None
        if not token:
            raise GitHubError(502, "no token in the access_tokens response")
        session = Session(self, repo, token)
        try:
            granted = dict(resp.get("permissions") or {})
            granted.pop("metadata", None)  # always included, read-only
            repos = [r.get("full_name") for r in resp.get("repositories") or []]
            if granted != wanted or repos != [repo] or resp.get("repository_selection") != "selected":
                raise Refused("GitHub returned a token wider than requested; refused", 502)
            yield session
        finally:
            session.revoke()
            if audit is not None:
                audit["token_revoked"] = not session.revoke_failed
            del token


class Session:
    """One repository, one token, one request."""

    def __init__(self, gh: GitHub, repo: str, token: str):
        self._gh = gh
        self.repo = repo
        self._token = token
        self.revoked = False
        self.revoke_failed = False

    def __repr__(self) -> str:  # never show the token, even in a traceback's locals
        return f"Session(repo={self.repo!r}, revoked={self.revoked})"

    def call(self, method: str, subpath: str, body: dict | None = None, query: dict | None = None, ok=(200, 201)):
        if self.revoked:
            raise NotAllowed("session already revoked")
        return self._gh._call(method, f"/repos/{self.repo}{subpath}", "token", self._token, body, query, ok)[1]

    def revoke(self) -> None:
        if self.revoked:
            return
        self.revoked = True
        try:
            self._gh._call("DELETE", "/installation/token", "token", self._token, ok=(204,))
        except Exception:  # expires within the hour anyway; the caller logs the failure
            self.revoke_failed = True
        finally:
            self._token = None
