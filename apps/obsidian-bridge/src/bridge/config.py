"""Configuration for the Obsidian <-> Open WebUI bridge.

Import-safe: no environment reads or side effects happen at import time.
All configuration parsing happens inside load_config().
"""

import logging
import os
from dataclasses import dataclass, field

from .corrections import Settings, usable_authors

LOG = logging.getLogger("obsidian-bridge.config")

# Vault-relative directories that never reach any collection: Obsidian's own
# state, deleted notes, unrendered Templater sources, and runbook drafts.
DEFAULT_EXCLUDES = (
    ".obsidian",
    ".trash",
    "Templates",
    "4. Projects/Runbooks/drafts",
)

# Agent plumbing (AGENT_DIR). Excluded from the curated collection wholesale;
# its transcript subdirectories are routed to the conversations collection
# instead. Keep in sync with "<AGENT_DIR>/README.md" in the vault.
DEFAULT_AGENT_DIR = "8. Agents"

# Former names of the agent folder (LEGACY_AGENT_DIRS). Still excluded from
# every collection, so a device that re-creates the old folder during a
# rename cannot leak agent plumbing into the curated index.
DEFAULT_LEGACY_AGENT_DIRS = ("8. OpenClaw",)

# Transcript producers. Each is a subdirectory of `<AGENT_DIR>/sessions/`
# feeding the conversations collection.
TRANSCRIPT_SOURCES = ("openclaw", "webui")

# Bearer tokens: BRAIN_CAPTURE_TOKEN (name "capture", the original variable)
# plus one BRAIN_TOKEN_<NAME>=<value> per client, so each client can be
# rotated or revoked on its own and logs can say which one was used.
CAPTURE_TOKEN_ENV = "BRAIN_CAPTURE_TOKEN"
TOKEN_ENV_PREFIX = "BRAIN_TOKEN_"

# Quick capture. The Guide defines this as "Unsorted. Emptied weekly."
INBOX_DIR = "0. Inbox"

# MCP DNS-rebinding protection (MCP_ALLOWED_HOSTS / MCP_ALLOWED_ORIGINS).
# The SDK only trusts localhost by default, which rejects the gateway host
# and the in-cluster Service name with 421. These loopback entries are always
# kept, so the colocated OpenClaw (127.0.0.1) cannot be locked out by an
# override; the env adds to them. `name:*` matches the name with any port.
DEFAULT_MCP_ALLOWED_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
DEFAULT_MCP_ALLOWED_ORIGINS = ("http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_sources(name: str) -> tuple[tuple[str, str], ...]:
    """Parse `Collection Name=/abs/path` entries, one per line or comma."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return ()

    sources = []
    for chunk in raw.replace(",", "\n").splitlines():
        entry = chunk.strip()
        if not entry:
            continue
        collection, sep, path = entry.partition("=")
        if not sep or not collection.strip() or not path.strip():
            raise SystemExit(f"{name} entries must be 'Collection=/abs/path', got {entry!r}")
        sources.append((collection.strip(), path.strip()))
    return tuple(sources)


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Comma- or newline-separated list; unset keeps the default, empty clears it."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return tuple(item.strip() for item in raw.replace(",", "\n").splitlines() if item.strip())


def _env_allowlist(name: str, defaults: tuple[str, ...]) -> tuple[str, ...]:
    """The defaults plus a comma- or newline-separated env list, deduplicated in order."""
    return tuple(dict.fromkeys(defaults + _env_list(name, ())))


def _is_placeholder(value: str) -> bool:
    return "REPLACE_ME" in value.upper()


def _env_tokens() -> tuple[tuple[str, str], ...]:
    """Collect (name, value) bearer tokens from the environment.

    Empty values are skipped so an unset optional key in a Secret does not
    become a valid empty token. The same goes for a placeholder
    (REPLACE_ME...): it is written in a repository, so it must admit nobody.
    Values are never logged.
    """
    tokens: list[tuple[str, str]] = []
    capture = os.environ.get(CAPTURE_TOKEN_ENV, "").strip()
    if capture and not _is_placeholder(capture):
        tokens.append(("capture", capture))
    for key in sorted(os.environ):
        if not key.startswith(TOKEN_ENV_PREFIX) or len(key) == len(TOKEN_ENV_PREFIX):
            continue
        value = os.environ[key].strip()
        if _is_placeholder(value):
            LOG.warning("token %s is a placeholder; ignored", key[len(TOKEN_ENV_PREFIX) :].lower())
        elif value:
            tokens.append((key[len(TOKEN_ENV_PREFIX) :].lower(), value))
    return tuple(tokens)


@dataclass
class Config:
    vault_path: str
    state_path: str

    webui_url: str
    webui_key: str

    collection_vault: str
    collection_conversations: str

    sync_interval: int
    upload_delay_ms: int
    max_retries: int

    export_chats: bool
    chat_min_turns: int
    transcript_retention_days: int

    # (name, value) pairs accepted as bearer tokens on /capture and /mcp.
    # Empty means auth is off (local development only).
    tokens: tuple[tuple[str, str], ...]
    bind_host: str
    bind_port: int

    dry_run: bool
    # Markdown trees outside the vault that should also be searchable, as
    # (collection name, absolute path). OpenClaw's qmd indexed the infra repo's
    # docs/ alongside the vault, so dropping qmd without this would silently
    # lose that source.
    extra_sources: tuple[tuple[str, str], ...] = ()
    excludes: tuple[str, ...] = field(default=DEFAULT_EXCLUDES)
    agent_dir: str = DEFAULT_AGENT_DIR
    legacy_agent_dirs: tuple[str, ...] = DEFAULT_LEGACY_AGENT_DIRS
    # Host / Origin header values the MCP transport accepts (`name:*` = any
    # port). Anything else gets 421 (Host) or 403 (Origin).
    mcp_allowed_hosts: tuple[str, ...] = DEFAULT_MCP_ALLOWED_HOSTS
    mcp_allowed_origins: tuple[str, ...] = DEFAULT_MCP_ALLOWED_ORIGINS

    # Folder on the vault's volume, outside the vault, with the lock every
    # writer of the vault takes (locking.py). Empty = no lock, as before 0.3.0.
    shared_path: str = ""
    # Touched by obsidian-sync while it is connected and up to date.
    sync_marker: str = ""
    # Token names that may correct their own recent captures (corrections.py).
    # Empty = the feature is off: no ledger, no tools.
    correction_authors: tuple[str, ...] = ()
    corrections_max_age: int = 86400
    corrections_per_note: int = 5
    corrections_per_day: int = 20
    vault_filer_parked: bool = False

    @property
    def agent_excludes(self) -> tuple[str, ...]:
        """The agent folder plus its former names, for the curated collection."""
        return (self.agent_dir,) + tuple(d for d in self.legacy_agent_dirs if d != self.agent_dir)

    @property
    def legacy_excludes(self) -> tuple[str, ...]:
        """Former agent folder names only, kept out of every collection."""
        return tuple(d for d in self.legacy_agent_dirs if d != self.agent_dir)

    @property
    def transcript_dirs(self) -> tuple[str, ...]:
        """Transcript sources, one per producer, under the current agent folder."""
        return tuple(f"{self.agent_dir}/sessions/{source}" for source in TRANSCRIPT_SOURCES)

    @property
    def webui_sessions_dir(self) -> str:
        """Where Open WebUI chat exports land before the sync loop picks them up."""
        return f"{self.agent_dir}/sessions/webui"


def correction_settings(cfg: Config) -> Settings:
    """What corrections.py needs. Its state lies beside the sync state, so in the same backup."""
    return Settings(
        vault=cfg.vault_path,
        state=os.path.join(os.path.dirname(cfg.state_path) or ".", "corrections"),
        shared=cfg.shared_path,
        marker=cfg.sync_marker,
        authors=usable_authors(cfg.tokens, cfg.correction_authors),
        max_age=cfg.corrections_max_age,
        per_note=cfg.corrections_per_note,
        per_day=cfg.corrections_per_day,
        filer_parked=cfg.vault_filer_parked,
    )


def load_config(*, require_webui: bool = True) -> Config:
    """Build config from the environment.

    `require_webui` is relaxed for dry runs, which render the vault locally
    and never call Open WebUI, so they need no credentials.
    """
    webui_url = os.environ.get("WEBUI_URL", "").rstrip("/")
    if not webui_url and require_webui:
        raise SystemExit("WEBUI_URL is required")

    webui_key = os.environ.get("WEBUI_KEY", "")
    if not webui_key and require_webui:
        raise SystemExit("WEBUI_KEY is required (Open WebUI > Settings > Account > API keys)")

    return Config(
        vault_path=os.environ.get("VAULT_PATH", "/home/node/.openclaw/workspace/obsidian"),
        state_path=os.environ.get(
            # Deliberately outside the vault: anything under VAULT_PATH is
            # replicated to every Obsidian device by `ob sync --continuous`,
            # and two syncers sharing a state file would fight over file ids.
            "STATE_PATH",
            "/home/node/.openclaw/state/obsidian-bridge/state.json",
        ),
        webui_url=webui_url,
        webui_key=webui_key,
        collection_vault=os.environ.get("COLLECTION_VAULT", "Second Brain"),
        collection_conversations=os.environ.get("COLLECTION_CONVERSATIONS", "Conversations"),
        sync_interval=_env_int("SYNC_INTERVAL", 900),
        # Open WebUI embeds synchronously on file/add, one request per file,
        # and the open-webui gateway key is capped at rpm 120. 600ms between
        # uploads keeps a full 529-note pass under that ceiling.
        upload_delay_ms=_env_int("UPLOAD_DELAY_MS", 600),
        max_retries=_env_int("MAX_RETRIES", 5),
        export_chats=_env_bool("EXPORT_CHATS", True),
        chat_min_turns=_env_int("CHAT_MIN_TURNS", 4),
        transcript_retention_days=_env_int("TRANSCRIPT_RETENTION_DAYS", 90),
        tokens=_env_tokens(),
        bind_host=os.environ.get("BIND_HOST", "0.0.0.0"),
        bind_port=_env_int("BIND_PORT", 8770),
        dry_run=_env_bool("DRY_RUN", False),
        extra_sources=_env_sources("EXTRA_SOURCES"),
        agent_dir=(os.environ.get("AGENT_DIR", "").strip().strip("/") or DEFAULT_AGENT_DIR),
        legacy_agent_dirs=_env_list("LEGACY_AGENT_DIRS", DEFAULT_LEGACY_AGENT_DIRS),
        mcp_allowed_hosts=_env_allowlist("MCP_ALLOWED_HOSTS", DEFAULT_MCP_ALLOWED_HOSTS),
        mcp_allowed_origins=_env_allowlist("MCP_ALLOWED_ORIGINS", DEFAULT_MCP_ALLOWED_ORIGINS),
        shared_path=os.environ.get("SHARED_PATH", "").strip(),
        sync_marker=os.environ.get("SYNC_MARKER", "").strip(),
        correction_authors=tuple(n.lower() for n in _env_list("CORRECTIONS_AUTHORS", ())),
        corrections_max_age=_env_int("CORRECTIONS_MAX_AGE_HOURS", 24) * 3600,
        corrections_per_note=_env_int("CORRECTIONS_PER_NOTE", 5),
        corrections_per_day=_env_int("CORRECTIONS_PER_DAY", 20),
        # Anything but the word "parked" means vault-filer must say what it is
        # working on.
        vault_filer_parked=os.environ.get("VAULT_FILER", "").strip().lower() == "parked",
    )
