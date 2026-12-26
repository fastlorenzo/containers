"""HTTP front: caller authentication, rate limits, routing, and the audit log.

Endpoints (JSON in, JSON out):
  GET  /healthz                              no auth, no GitHub call
  GET  /v1/file?repo=&path=&ref=             read one text file
  GET  /v1/tree?repo=&path=&ref=             list one directory
  POST /v1/pulls                             {repo, branch, title, body, files}

Callers: `Authorization: Bearer <token>`, matched in constant time against
PR_GATEWAY_TOKEN_<NAME> (the name is what the audit log records as "who").
In the cluster the mesh adds the second factor: the waypoint admits only
hermes-web's service account to this Service (k8s-home pr-gateway app).

Every request, refusal and error is one JSON line on stdout: who, repo,
branch, files, result. File contents, the analysis and tokens are never
logged; a redaction filter is a backstop for anything token-shaped.
"""

import hmac
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .github import AppCredentials, GitHub, GitHubError, NotAllowed
from .rules import Limits, RateLimiter, Refused
from .service import Gateway, Settings

LOG = logging.getLogger("pr_gateway")
DEFAULT_REPOS = "fastlorenzo/k8s-home,fastlorenzo/k8s-infra,fastlorenzo/infra"
MAX_REQUEST_BYTES = 3 * 1024 * 1024

_REDACT = re.compile(
    r"(gh[opsur]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}[A-Za-z0-9_.-]*"
    r"|(?i:bearer)\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return _REDACT.sub("[REDACTED]", super().format(record))


def setup_logging(stream=None) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(RedactingFormatter("%(message)s"))
    LOG.handlers[:] = [handler]
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    return handler


def audit_log(entry: dict) -> None:
    LOG.info(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **entry}, sort_keys=True))


def load_tokens(environ) -> dict[str, str]:
    """PR_GATEWAY_TOKEN_<NAME>=<value> -> {"<name>": value}; empty and short values are ignored."""
    tokens = {}
    for key, value in environ.items():
        if key.startswith("PR_GATEWAY_TOKEN_") and len(value) >= 32:
            tokens[key[len("PR_GATEWAY_TOKEN_"):].lower().replace("_", "-")] = value
    return tokens


def match_token(tokens: dict[str, str], presented: str) -> str | None:
    found = None
    for name, value in tokens.items():
        if hmac.compare_digest(value.encode(), presented.encode()):
            found = name
    return found


class App:
    """Everything a request handler needs; built once in main() or a test."""

    def __init__(self, gateway: Gateway, tokens: dict[str, str], reads_per_hour: int, writes_per_hour: int,
                 clock=time.monotonic):
        if not tokens:
            raise ValueError("no caller tokens configured (PR_GATEWAY_TOKEN_<NAME>)")
        self.gateway = gateway
        self.tokens = tokens
        self.reads = RateLimiter(reads_per_hour, clock)
        self.writes = RateLimiter(writes_per_hour, clock)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"pr-gateway/{__version__}"
        sys_version = ""

        def log_message(self, format, *args):  # noqa: A002 - the audit line replaces the access log
            pass

        def _send(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _caller(self) -> str | None:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return None
            return match_token(app.tokens, auth[len("Bearer "):].strip())

        def _handle(self, method: str) -> None:
            url = urllib.parse.urlsplit(self.path)
            if method == "GET" and url.path == "/healthz":
                return self._send(200, {"ok": True, "version": __version__})
            audit = {"event": "request", "method": method, "route": url.path, "peer": self.client_address[0],
                     "caller": None, "repo": None, "branch": None, "files": []}
            status, payload = 500, {"error": "internal"}
            try:
                route = (method, url.path)
                if route not in {("GET", "/v1/file"), ("GET", "/v1/tree"), ("POST", "/v1/pulls")}:
                    raise Refused("not found", 404)
                caller = self._caller()
                if caller is None:
                    raise Refused("unauthenticated", 401)
                audit["caller"] = caller
                if method == "POST":
                    app.writes.hit("write")
                    body = self._read_json()
                    payload = app.gateway.open_pr(caller, body, audit)
                else:
                    app.reads.hit("read")
                    q = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                    if any(len(v) > 1 for v in q.values()) or set(q) - {"repo", "path", "ref"}:
                        raise Refused("query takes repo, path and ref, once each")
                    args = {k: v[0] for k, v in q.items()}
                    fn = app.gateway.read_file if url.path == "/v1/file" else app.gateway.list_tree
                    payload = fn(args.get("repo"), args.get("path"), args.get("ref"), audit)
                status = 200 if payload.get("result") != "created" else 201
                audit.update(result="ok", status=status, outcome=payload.get("result", "read"))
            except Refused as err:
                status, payload = err.status, {"error": "refused", "reason": err.reason}
                audit.update(result="refused", status=status, reason=err.reason)
            except GitHubError as err:
                status, payload = 502, {"error": "github", "status": err.status, "reason": err.message}
                audit.update(result="error", status=status, reason=f"GitHub {err.status}: {err.message}")
            except NotAllowed as err:
                status, payload = 500, {"error": "refused", "reason": "internal allowlist violation"}
                audit.update(result="error", status=status, reason=f"allowlist: {err}")
            except Exception as err:  # noqa: BLE001 - one line per request, whatever happens
                audit.update(result="error", status=500, reason=type(err).__name__)
            audit_log(audit)
            self._send(status, payload)

        def _read_json(self):
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                raise Refused("Content-Type must be application/json", 415)
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise Refused("Content-Length required", 411) from None
            if length < 0 or length > MAX_REQUEST_BYTES:
                raise Refused(f"request over {MAX_REQUEST_BYTES} bytes", 413)
            try:
                return json.loads(self.rfile.read(length))
            except ValueError:
                raise Refused("body is not valid JSON") from None

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def _other(self):
            self._handle(self.command)

        do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _other

    return Handler


def build_app(environ=os.environ, transport=None) -> App:
    repos = frozenset(r.strip() for r in environ.get("PR_GATEWAY_ALLOWED_REPOS", DEFAULT_REPOS).split(",") if r.strip())
    settings = Settings(
        allowed_repos=repos,
        limits=Limits(
            max_files=int(environ.get("PR_GATEWAY_MAX_FILES", "20")),
            max_file_bytes=int(environ.get("PR_GATEWAY_MAX_FILE_BYTES", str(256 * 1024))),
            max_total_bytes=int(environ.get("PR_GATEWAY_MAX_TOTAL_BYTES", str(1024 * 1024))),
        ),
        max_open_prs=int(environ.get("PR_GATEWAY_MAX_OPEN_PRS", "3")),
        label=environ.get("PR_GATEWAY_LABEL", "hermes-gateway"),
    )
    creds = AppCredentials.from_dir(environ.get("GITHUB_APP_DIR", "/run/secrets/github-app"))
    gh = GitHub(creds, **({"transport": transport} if transport else {}))
    return App(
        Gateway(gh, settings),
        load_tokens(environ),
        reads_per_hour=int(environ.get("PR_GATEWAY_READS_PER_HOUR", "600")),
        writes_per_hour=int(environ.get("PR_GATEWAY_WRITES_PER_HOUR", "10")),
    )


def main() -> None:
    setup_logging()
    app = build_app()
    bind = os.environ.get("PR_GATEWAY_BIND", "0.0.0.0")
    port = int(os.environ.get("PR_GATEWAY_PORT", "8080"))
    settings = app.gateway.settings
    audit_log({"event": "start", "version": __version__, "repos": sorted(settings.allowed_repos),
               "callers": sorted(app.tokens), "max_open_prs": settings.max_open_prs,
               "writes_per_hour": app.writes.per_hour, "reads_per_hour": app.reads.per_hour,
               "label": settings.label})
    ThreadingHTTPServer((bind, port), make_handler(app)).serve_forever()


if __name__ == "__main__":
    main()
