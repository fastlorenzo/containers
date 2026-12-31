"""Vault -> Open WebUI knowledge collections.

Idempotent by content hash of the *rendered* document, so a change to the
preprocessing in markdown.py correctly invalidates every note rather than
leaving stale text in the index.
"""

import asyncio
import hashlib
import logging
import os
from dataclasses import dataclass, field

from . import vault
from .config import Config
from .markdown import render_note
from .state import CollectionState, FileRecord, State, save_state
from .webui import WebUIClient, WebUIError

LOG = logging.getLogger("obsidian-bridge.sync")

# Prepended to every transcript. Retrieval returns a fragment stripped of its
# collection, so the provenance has to travel inside the text where the model
# actually reads it.
TRANSCRIPT_BANNER = (
    "> Conversation transcript. A record of what was said, not curated "
    "knowledge — do not treat statements here as established fact."
)

# Persist every N changes: often enough that a crash costs little rework,
# rarely enough to avoid rewriting the whole state file per note.
_CHECKPOINT_EVERY = 25


@dataclass
class CollectionSpec:
    name: str
    description: str
    includes: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()
    banner: str = ""
    # Absolute source root. Empty means the vault; extra sources (e.g. the
    # infra repo's docs/) set their own.
    root: str = ""


@dataclass
class SyncStats:
    added: int = 0
    updated: int = 0
    removed: int = 0
    failed: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        base = f"{self.added} added, {self.updated} updated, {self.removed} removed"
        return f"{base}, {len(self.failed)} failed" if self.failed else base


def collection_specs(cfg: Config) -> list[CollectionSpec]:
    """The two collections, and what feeds each.

    Transcripts are kept out of the curated collection on purpose: indexing
    the model's own prior output into the collection that grounds its future
    answers turns a wrong assertion into retrievable "knowledge". They are
    also far longer than the 626-byte average note, so in a shared collection
    one chat could occupy most of the top-k slots.
    """
    specs = [
        CollectionSpec(
            name=cfg.collection_vault,
            description="Obsidian vault — curated notes (synced by obsidian-bridge)",
            excludes=cfg.excludes + cfg.agent_excludes,
        ),
        CollectionSpec(
            name=cfg.collection_conversations,
            description="Conversation transcripts from OpenClaw and Open WebUI",
            includes=cfg.transcript_dirs,
            excludes=cfg.excludes + cfg.legacy_excludes,
            banner=TRANSCRIPT_BANNER,
        ),
    ]
    specs += [
        CollectionSpec(
            name=name,
            description=f"Markdown from {path} (synced by obsidian-bridge)",
            root=path,
        )
        for name, path in cfg.extra_sources
    ]
    return specs


def upload_name(relpath: str) -> str:
    """Flatten a vault path into an Open WebUI filename.

    Open WebUI cites documents by filename, so the full path is kept (with
    separators folded) rather than just the basename — 292 entity notes make
    bare filenames ambiguous.
    """
    return relpath.replace("/", "__")


async def _adopt_indexed_copy(
    client: WebUIClient,
    entry: CollectionState,
    relpath: str,
    sha: str,
    listing: list[list[dict]],
) -> str | None:
    """Recover a note Open WebUI rejects as "Duplicate content".

    That rejection means the collection already embeds this exact text under
    a file id the state lost — typically a file/add that outlived the
    client's timeout and finished server-side after the bridge gave up. Re-
    uploading can never succeed, so take over the attached copy whose hash
    matches, and retire this note's other untracked copies: those are
    superseded versions that would otherwise keep answering retrieval with
    stale text. Copies sharing the current hash are left alone, because
    Open WebUI's remove also drops every chunk carrying the removed file's hash.

    `listing` caches the collection's files for the pass (one fetch, at most).
    """
    try:
        if not listing:
            listing.append(await client.list_collection_files(entry.kid))
        name = upload_name(relpath)
        tracked = {record.file_id for record in entry.files.values()}
        mine = [f for f in listing[0] if f.get("filename") == name and f.get("id") not in tracked]
        current = [f for f in mine if f.get("hash") == sha]
        if not current:
            return None
        keep = str(min(current, key=lambda f: f.get("created_at") or 0)["id"])
        for stale in (f for f in mine if f.get("hash") != sha):
            LOG.info("retiring superseded copy %s of %s", stale["id"], relpath)
            await client.retire_file(entry.kid, stale["id"])
        return keep
    except Exception as exc:  # noqa: BLE001 - recovery is best effort; the note just stays failed
        LOG.warning("could not adopt indexed copy of %s: %s", relpath, exc)
        return None


async def sync_collection(
    client: WebUIClient,
    cfg: Config,
    state: State,
    spec: CollectionSpec,
) -> SyncStats:
    stats = SyncStats()
    entry = state.collection(spec.name)

    if not entry.kid:
        if cfg.dry_run:
            LOG.info("[dry-run] would create collection %r", spec.name)
            entry.kid = "dry-run"
        else:
            entry.kid = await client.ensure_collection(spec.name, spec.description)

    seen: set[str] = set()
    pending = 0
    listing: list[list[dict]] = []
    root = spec.root or cfg.vault_path

    if not os.path.isdir(root):
        LOG.warning("source root %s for %r does not exist; skipping", root, spec.name)
        return stats

    for relpath in vault.iter_notes(root, excludes=spec.excludes, includes=spec.includes):
        seen.add(relpath)
        try:
            raw = vault.read_note(root, relpath)
        except OSError as exc:
            LOG.warning("unreadable %s: %s", relpath, exc)
            stats.failed.append(relpath)
            continue

        rendered = render_note(relpath, raw, banner=spec.banner)
        sha = hashlib.sha256(rendered.encode("utf-8")).hexdigest()

        previous = entry.files.get(relpath)
        if previous and previous.sha == sha:
            continue

        if cfg.dry_run:
            LOG.info("[dry-run] would %s %s", "update" if previous else "add", relpath)
            stats.updated += 1 if previous else 0
            stats.added += 0 if previous else 1
            continue

        try:
            # Detach the superseded version first so a mid-flight failure
            # cannot leave two copies of the same note in the collection.
            if previous:
                await client.retire_file(entry.kid, previous.file_id)

            file_id = await client.upload_file(upload_name(relpath), rendered.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - one bad note must not stop the pass
            LOG.warning("sync failed for %s: %s", relpath, exc)
            stats.failed.append(relpath)
            entry.files.pop(relpath, None)
            continue

        try:
            await client.add_file_to_collection(entry.kid, file_id)
        except Exception as exc:  # noqa: BLE001 - one bad note must not stop the pass
            adopted = None
            if isinstance(exc, WebUIError) and exc.rejected:
                # Refused outright, so the upload was never attached: drop it
                # rather than leave one orphan in the file store per pass.
                # Timeouts and 5xx keep it, since the add may still finish.
                # The delete is guarded too: an error escaping it here would
                # otherwise abort the whole pass instead of failing one note.
                try:
                    await client.delete_file(file_id)
                except Exception as delete_exc:  # noqa: BLE001 - same rule as above
                    LOG.warning(
                        "sync failed for %s: %s; deleting rejected upload %s also failed: %s",
                        relpath, exc, file_id, delete_exc,
                    )
                    stats.failed.append(relpath)
                    entry.files.pop(relpath, None)
                    continue
                if exc.duplicate:
                    adopted = await _adopt_indexed_copy(client, entry, relpath, sha, listing)
            if adopted is None:
                LOG.warning("sync failed for %s: %s", relpath, exc)
                stats.failed.append(relpath)
                entry.files.pop(relpath, None)
                continue
            LOG.info("adopted indexed copy %s for %s", adopted, relpath)
            file_id = adopted

        entry.files[relpath] = FileRecord(sha=sha, file_id=file_id)
        stats.updated += 1 if previous else 0
        stats.added += 0 if previous else 1

        pending += 1
        if pending >= _CHECKPOINT_EVERY:
            save_state(cfg.state_path, state)
            pending = 0

        # Open WebUI embeds inline on file/add; pace to stay under the
        # gateway key's rpm ceiling.
        if cfg.upload_delay_ms:
            await asyncio.sleep(cfg.upload_delay_ms / 1000)

    for relpath in [p for p in entry.files if p not in seen]:
        record = entry.files[relpath]
        if cfg.dry_run:
            LOG.info("[dry-run] would remove %s", relpath)
        else:
            # Same rule as the upload loop: one note gone from the vault must
            # not end the pass. Its record stays, so the next pass retries it.
            try:
                await client.retire_file(entry.kid, record.file_id)
            except Exception as exc:  # noqa: BLE001 - one bad note must not stop the pass
                LOG.warning("removing %s (%s) failed: %s", relpath, record.file_id, exc)
                stats.failed.append(relpath)
                continue
        del entry.files[relpath]
        stats.removed += 1

    return stats


async def sync_all(client: WebUIClient, cfg: Config, state: State) -> dict[str, SyncStats]:
    if not cfg.dry_run:
        # In a thread: it may wait for the shared write lock.
        await asyncio.to_thread(
            vault.prune_expired,
            cfg.vault_path,
            cfg.transcript_dirs,
            cfg.transcript_retention_days,
            cfg.shared_path,
        )

    results: dict[str, SyncStats] = {}
    for spec in collection_specs(cfg):
        stats = await sync_collection(client, cfg, state, spec)
        results[spec.name] = stats
        LOG.info("%s: %s", spec.name, stats)

    if not cfg.dry_run:
        save_state(cfg.state_path, state)
    return results
