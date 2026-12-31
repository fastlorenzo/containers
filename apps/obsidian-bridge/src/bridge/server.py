"""HTTP surface: OpenAPI for Open WebUI, MCP for OpenClaw.

The same three operations are exposed over two protocols because the two
consumers speak different ones — Open WebUI registers OpenAPI tool servers,
OpenClaw registers MCP servers.
"""

import asyncio
import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from . import vault
from .config import DEFAULT_MCP_ALLOWED_HOSTS, DEFAULT_MCP_ALLOWED_ORIGINS, INBOX_DIR, Config
from .corrections import Corrections, Refused
from .locking import LockUnavailable, vault_lock
from .state import State
from .webui import WebUIClient

LOG = logging.getLogger("obsidian-bridge.server")

# Routes reachable without a bearer token. Everything else — capture and the
# whole MCP surface — is authenticated, since the service is exposed through
# the LAN gateway (Open WebUI, Hermes) and in-mesh (hermes-web).
_PUBLIC_PATHS = frozenset({"/healthz", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"})


class Runtime:
    """Process-wide handles the request handlers need."""

    def __init__(self) -> None:
        self.cfg: Config | None = None
        self.client: WebUIClient | None = None
        self.state: State | None = None
        self.corrections: Corrections | None = None

    def require(self) -> tuple[Config, WebUIClient, State]:
        if self.cfg is None or self.client is None or self.state is None:
            raise HTTPException(status_code=503, detail="bridge is still starting")
        return self.cfg, self.client, self.state


RUNTIME = Runtime()
mcp = FastMCP(name="second-brain", stateless_http=True, streamable_http_path="/")


class CaptureRequest(BaseModel):
    title: str = Field(description="Short title for the note.")
    content: str = Field(description="Markdown body of the note.")
    source_url: str | None = Field(
        default=None, description="Optional URL this was captured from."
    )


class CaptureResponse(BaseModel):
    path: str
    created: bool


async def _resolve_kid(client: WebUIClient, state: State, name: str) -> str:
    """Find a collection id by name without creating it.

    Never creates: a typo'd collection name from a tool call should be an
    error, not a new empty collection that silently returns nothing.
    """
    entry = state.collections.get(name)
    if entry and entry.kid and entry.kid != "dry-run":
        return entry.kid

    for candidate in await client.list_knowledge():
        if candidate.get("name") == name:
            return str(candidate["id"])

    raise ValueError(f"no collection named {name!r}")


def match_token(tokens: tuple[tuple[str, str], ...], presented: str) -> str | None:
    """Return the name of the token that matches `presented`, or None.

    Every configured token is compared, each with hmac.compare_digest, so
    the response time reveals neither which token matched nor how much of a
    wrong one was right.
    """
    candidate = presented.encode()
    matched: str | None = None
    for name, value in tokens:
        if hmac.compare_digest(candidate, value.encode()) and matched is None:
            matched = name
    return matched


def transport_security(cfg: Config | None) -> TransportSecuritySettings:
    """DNS-rebinding protection for the MCP transport, always on.

    Only the allowlist comes from config: the gateway host and the Service
    names must be listed, or the SDK answers 421 after the token check passed.
    """
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(cfg.mcp_allowed_hosts if cfg else DEFAULT_MCP_ALLOWED_HOSTS),
        allowed_origins=list(cfg.mcp_allowed_origins if cfg else DEFAULT_MCP_ALLOWED_ORIGINS),
    )


def _caller(request: Any) -> str | None:
    """The name of the token this request was admitted with, or None.

    Set by the middleware in the request's own scope, which no client can
    reach. Nothing in a body, a header or a note can change it.
    """
    return getattr(getattr(request, "state", None), "token_name", None)


def _tool_caller(ctx: Context | None) -> str | None:
    """The same, from inside an MCP tool call. No HTTP request, no name."""
    try:
        return _caller(ctx.request_context.request) if ctx is not None else None
    except ValueError:  # called outside a request
        return None


async def _capture(
    cfg: Config, title: str, content: str, source_url: str | None, caller: str | None
) -> str:
    """Capture under the shared write lock, in a thread because it may wait for it."""
    if not cfg.shared_path:
        return _write_capture(cfg, title, content, source_url, caller)
    return await asyncio.to_thread(_write_capture, cfg, title, content, source_url, caller)


def _write_capture(
    cfg: Config, title: str, content: str, source_url: str | None, caller: str | None
) -> str:
    """Write a new note to the Inbox. Never edits an existing file.

    The vault's two-writer rule keeps Alix and the user from clobbering each
    other; capture stays inside it by only ever creating.
    """
    now = datetime.now(tz=timezone.utc)
    filename = f"{now.date().isoformat()} {vault.slugify(title)}.md"

    front = [
        "---",
        "type: capture",
        f"created: {now.date().isoformat()}",
        "tags: [capture, inbox]",
    ]
    if source_url:
        front.append(f"source: {source_url}")
    front += ["---", "", f"# {title.strip()}", "", content.strip(), ""]
    note = "\n".join(front)

    with vault_lock(cfg.shared_path):
        if RUNTIME.corrections is not None:
            relpath = RUNTIME.corrections.create(vault.free_names(filename), note.encode(), caller)
        else:
            relpath = vault.unique_path(cfg.vault_path, f"{INBOX_DIR}/{filename}")
            vault.write_note(cfg.vault_path, relpath, note)
    LOG.info("captured %s", relpath)
    return relpath


# -- MCP tools -------------------------------------------------------------


@mcp.tool()
async def second_brain_search(
    query: str,
    k: int = 6,
    collection: str = "",
) -> list[dict[str, Any]]:
    """Search the second brain and return matching notes with their vault paths.

    Defaults to curated notes. Pass the conversations collection to search
    past chat transcripts instead — those record what was said, not what is
    known, and should be cited as such.
    """
    cfg, client, state = RUNTIME.require()
    name = collection or cfg.collection_vault
    kid = await _resolve_kid(client, state, name)

    payload = await client.query_collection(kid, query, k=max(k * 2, 8), k_reranker=k)

    documents = (payload.get("documents") or [[]])[0]
    metadatas = (payload.get("metadatas") or [[]])[0]
    distances = (payload.get("distances") or [[]])[0]

    results: list[dict[str, Any]] = []
    for index, text in enumerate(documents):
        meta = metadatas[index] if index < len(metadatas) else {}
        name_field = ""
        if isinstance(meta, dict):
            name_field = str(meta.get("name") or meta.get("source") or "")
        results.append(
            {
                "path": name_field.replace("__", "/"),
                "score": distances[index] if index < len(distances) else None,
                "content": text,
                "collection": name,
            }
        )
    return results


@mcp.tool()
async def second_brain_read(path: str) -> str:
    """Read a whole note from the vault by its vault-relative path.

    Search returns chunks; this returns the entire note. Use it to follow a
    link by name or to read a note that was split across chunks.
    """
    cfg, _, _ = RUNTIME.require()
    try:
        full = vault.resolve_in_vault(cfg.vault_path, path)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if not os.path.isfile(full):
        raise ValueError(f"no such note: {path!r}")
    with open(full, encoding="utf-8", errors="replace") as handle:
        return handle.read()


@mcp.tool()
async def second_brain_capture(
    title: str, content: str, source_url: str = "", ctx: Context | None = None
) -> str:
    """Save a new note to the Inbox for later triage. Returns its vault path."""
    cfg, _, _ = RUNTIME.require()
    return await _capture(cfg, title, content, source_url or None, _tool_caller(ctx))


# Registered by create_app() only while the feature is on (CORRECTIONS_AUTHORS).


async def _ask(ctx: Context | None, name: str, *args: Any) -> dict[str, Any]:
    """Run one call on RUNTIME.corrections as the caller of this request."""
    caller = _tool_caller(ctx)
    try:
        if RUNTIME.corrections is None:
            raise Refused("corrections are switched off")
        return await asyncio.to_thread(getattr(RUNTIME.corrections, name), caller, *args)
    except Refused as exc:
        # No path: a refused one may be the title of someone else's note.
        LOG.info("refused by=%s call=%s why=%s", caller, name, exc)
        raise ValueError(f"Refused: {exc}") from None
    except OSError as exc:
        LOG.error("failed by=%s call=%s why=%s", caller, name, exc.strerror)
        raise ValueError("Failed: read the note again to see whether it changed") from None


async def second_brain_correction_status(path: str, ctx: Context | None = None) -> dict[str, Any]:
    """The current sha256 of a note you captured yourself, and whether you can still correct it.

    Only for your own recent captures that nobody has changed. Read the note
    after this call, then pass the hash to second_brain_correct.
    """
    return await _ask(ctx, "status", path)


async def second_brain_correct(
    path: str, sha256: str, old_text: str, new_text: str, ctx: Context | None = None
) -> dict[str, Any]:
    """Replace one exact piece of text in a note you captured yourself, while it lies untouched in the Inbox.

    old_text must be in the note exactly once. sha256 is the hash from
    second_brain_correction_status. The frontmatter can't be changed. The
    earlier text is kept and second_brain_undo_correction brings it back.
    """
    return await _ask(ctx, "correct", path, sha256, old_text, new_text)


async def second_brain_undo_correction(
    path: str, sha256: str, ctx: Context | None = None
) -> dict[str, Any]:
    """Take back your last correction of a note, while the note is exactly as that correction left it."""
    return await _ask(ctx, "undo", path, sha256)


CORRECTION_TOOLS = (
    second_brain_correction_status,
    second_brain_correct,
    second_brain_undo_correction,
)


# -- HTTP app --------------------------------------------------------------


def create_app(lifespan: Any) -> FastAPI:
    app = FastAPI(
        title="Second Brain Bridge",
        description="Search and capture against Lorenzo's Obsidian vault.",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def require_token(request: Request, call_next: Any) -> Any:
        cfg = RUNTIME.cfg
        request.state.token_name = None
        if request.url.path in _PUBLIC_PATHS or cfg is None or not cfg.tokens:
            return await call_next(request)

        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        name = match_token(cfg.tokens, token) if token else None
        if name is None:
            # Never log the presented value, not even a prefix.
            LOG.warning("auth rejected %s %s", request.method, request.url.path)
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        LOG.info("auth ok token=%s %s %s", name, request.method, request.url.path)
        request.state.token_name = name
        return await call_next(request)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/capture", response_model=CaptureResponse, operation_id="capture_note")
    async def capture(request: Request, payload: CaptureRequest = Body(...)) -> CaptureResponse:
        """Save a note to the second brain's Inbox for later triage."""
        cfg, _, _ = RUNTIME.require()
        try:
            relpath = await _capture(
                cfg, payload.title, payload.content, payload.source_url, _caller(request)
            )
        except LockUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return CaptureResponse(path=relpath, created=True)

    if RUNTIME.corrections is not None:
        for tool in CORRECTION_TOOLS:
            mcp.add_tool(tool)

    # Must precede streamable_http_app(): its session manager is built on the
    # first call and copies the security settings then.
    mcp.settings.transport_security = transport_security(RUNTIME.cfg)
    LOG.info("mcp allowed hosts: %s", ", ".join(mcp.settings.transport_security.allowed_hosts))
    app.mount("/mcp", mcp.streamable_http_app())
    return app
