package main

import (
	"testing"

	helpers "github.com/home-operations/containers/tests"
)

// configRequiresCredentials asserts load_config() exits rather than starting up unconfigured.
const configRequiresCredentials = `import bridge.config, sys
try:
 bridge.config.load_config()
except SystemExit:
 sys.exit(0)
sys.exit(1)`

// renderNoteStripsQueries asserts dataview blocks are stripped and wikilinks flattened, while
// frontmatter and trailing content survive. The fence markers are spliced in because a Go raw
// string cannot contain a backtick; the \n sequences are deliberately literal, for Python to
// interpret.
const renderNoteStripsQueries = `from bridge.markdown import render_note
out = render_note("6. Entities/People/Someone.md",
                  "---\ntype: person\n---\nSees [[Acme Corp|Acme]].\n"
                  "` + "```" + `dataview\nLIST\n` + "```" + `\ntail\n")
assert "dataview" not in out and "LIST" not in out, out
assert "Acme." in out and "[[" not in out, out
assert "type: person" in out, out
assert "tail" in out, out`

// tokensAndAgentDir asserts several named bearer tokens load (empty ones skipped), match in
// constant time by name, and that the agent folder is configurable while its former name stays
// excluded from both collections.
const tokensAndAgentDir = `import os
os.environ.update(WEBUI_URL="http://x", WEBUI_KEY="k", BRAIN_CAPTURE_TOKEN="c1",
                  BRAIN_TOKEN_HERMES="h1", BRAIN_TOKEN_EMPTY="")
from bridge.config import load_config
from bridge.server import match_token
from bridge.sync import collection_specs
cfg = load_config()
assert dict(cfg.tokens) == {"capture": "c1", "hermes": "h1"}, cfg.tokens
assert match_token(cfg.tokens, "h1") == "hermes"
assert match_token(cfg.tokens, "c1") == "capture"
assert match_token(cfg.tokens, "h") is None and match_token(cfg.tokens, "") is None
assert cfg.agent_dir == "8. Agents", cfg.agent_dir
assert cfg.webui_sessions_dir == "8. Agents/sessions/webui"
curated, convo = collection_specs(cfg)[:2]
assert "8. Agents" in curated.excludes and "8. OpenClaw" in curated.excludes, curated.excludes
assert "8. OpenClaw" in convo.excludes, convo.excludes
assert convo.includes == ("8. Agents/sessions/openclaw", "8. Agents/sessions/webui"), convo.includes
os.environ["AGENT_DIR"] = "8. Bots/"
assert load_config().transcript_dirs[0] == "8. Bots/sessions/openclaw"`

// mcpHostAllowlist asserts DNS-rebinding protection stays on with an env allowlist: a listed
// Host (exact or `name:*` with a port) passes, loopback always passes, an unlisted Host gets 421
// and an unlisted Origin 403. Each POST is a bare MCP initialize, which needs no Open WebUI.
const mcpHostAllowlist = `import os
from contextlib import asynccontextmanager
os.environ.update(WEBUI_URL="http://x", WEBUI_KEY="k", BRAIN_TOKEN_TEST="t",
                  MCP_ALLOWED_HOSTS="brain.example.lan, bridge.ns.svc:*",
                  MCP_ALLOWED_ORIGINS="https://brain.example.lan")
from fastapi.testclient import TestClient
from bridge.config import load_config
from bridge.server import RUNTIME, create_app, mcp
cfg = RUNTIME.cfg = load_config()
assert cfg.mcp_allowed_hosts[:2] == ("127.0.0.1:*", "localhost:*"), cfg.mcp_allowed_hosts
assert "bridge.ns.svc:*" in cfg.mcp_allowed_hosts, cfg.mcp_allowed_hosts
@asynccontextmanager
async def lifespan(_app):
    async with mcp.session_manager.run():
        yield
init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
headers = {"authorization": "Bearer t", "accept": "application/json, text/event-stream"}
with TestClient(create_app(lifespan)) as client:
    def status(host, **extra):
        return client.post("/mcp/", json=init, headers={**headers, "host": host, **extra}).status_code
    assert status("evil.example") == 421
    assert status("bridge.ns.svc") == 421
    assert status("brain.example.lan") == 200
    assert status("bridge.ns.svc:8770") == 200
    assert status("127.0.0.1:8770") == 200
    assert status("localhost:8770") == 200
    assert status("brain.example.lan", origin="https://evil.example") == 403
    assert status("brain.example.lan", origin="https://brain.example.lan") == 200`

// duplicateContentAdoptsIndexedCopy asserts that a note Open WebUI rejects as "Duplicate content"
// (its current text is already embedded under a file id the state lost) is adopted rather than
// failing forever: the matching attached copy is recorded, a superseded copy of the same note is
// retired, unrelated files are untouched, and rejected uploads are deleted instead of left
// orphaned in the file store on every pass. Open WebUI is an httpx MockTransport.
const duplicateContentAdoptsIndexedCopy = `import asyncio, hashlib, json, os, tempfile, types
import httpx
from bridge.markdown import render_note
from bridge.state import State
from bridge.sync import CollectionSpec, sync_collection, upload_name
from bridge.webui import WebUIClient
vault = tempfile.mkdtemp()
os.makedirs(os.path.join(vault, "7. Meetings"))
for note in ("a", "b"):
    with open(os.path.join(vault, "7. Meetings", note + ".md"), "w") as fh:
        fh.write("met\n")
sha = hashlib.sha256(render_note("7. Meetings/a.md", "met\n").encode()).hexdigest()
name = upload_name("7. Meetings/a.md")
attached = [{"id": "kept", "filename": name, "hash": sha},
            {"id": "older", "filename": name, "hash": "0" * 64},
            {"id": "manual", "filename": "Civadis event.md", "hash": "1" * 64}]
uploads, removed, deleted = [], [], []
def handler(req):
    path = req.url.path
    if req.method == "POST" and path == "/api/v1/files/":
        uploads.append(("a" if name.encode() in req.content else "b") + str(len(uploads)))
        return httpx.Response(200, json={"id": uploads[-1]})
    if path.endswith("/file/add"):
        if json.loads(req.content)["file_id"].startswith("b"):
            return httpx.Response(400, json={"detail": "400: The content provided is empty."})
        return httpx.Response(400, json={"detail": "400: Duplicate content detected. Please provide unique content to proceed."})
    if path.endswith("/file/remove"):
        removed.append(json.loads(req.content)["file_id"])
    if req.method == "DELETE":
        deleted.append(path.rsplit("/", 1)[-1])
    if path == "/api/v1/knowledge/kid/files":
        page = int(req.url.params.get("page", "1"))
        return httpx.Response(200, json={"items": attached[(page - 1) * 2:page * 2], "total": len(attached)})
    return httpx.Response(200, json={})
client = WebUIClient("http://webui", "k")
client._client = httpx.AsyncClient(base_url="http://webui", transport=httpx.MockTransport(handler))
cfg = types.SimpleNamespace(dry_run=False, vault_path=vault, upload_delay_ms=0, state_path=vault + "/.s")
state = State()
state.collection("SB").kid = "kid"
spec = CollectionSpec(name="SB", description="d")
stats = asyncio.run(sync_collection(client, cfg, state, spec))
files = state.collection("SB").files
# a: Open WebUI already holds its current text under an untracked id -> adopt it, retire the
# superseded copy, drop the rejected upload. b: a plain rejection still fails, without leaking.
assert stats.failed == ["7. Meetings/b.md"], stats
assert files["7. Meetings/a.md"].file_id == "kept", files
assert removed == ["older"], removed
# "older" left with its remove (which deletes the file too); only the rejected uploads need a DELETE.
assert sorted(deleted) == ["a0", "b1"], deleted
before = len(uploads)
asyncio.run(sync_collection(client, cfg, state, spec))
assert [u[0] for u in uploads[before:]] == ["b"], uploads`

// rejectedUploadDeleteFailureFailsOneNote asserts that when Open WebUI rejects a note's file/add
// and deleting that rejected upload then fails too, only that note is counted as failed: the pass
// goes on and syncs the notes after it. delete_file is replaced so the error reaches sync.py
// whatever the client itself swallows. Open WebUI is an httpx MockTransport.
const rejectedUploadDeleteFailureFailsOneNote = `import asyncio, json, os, tempfile, types
import httpx
from bridge.state import State
from bridge.sync import CollectionSpec, sync_collection
from bridge.webui import WebUIClient, WebUIError
vault = tempfile.mkdtemp()
os.makedirs(os.path.join(vault, "7. Meetings"))
for note in ("a", "b", "c"):
    with open(os.path.join(vault, "7. Meetings", note + ".md"), "w") as fh:
        fh.write(note + "\n")
uploads = []
def handler(req):
    if req.method == "POST" and req.url.path == "/api/v1/files/":
        uploads.append("up" + str(len(uploads)))
        return httpx.Response(200, json={"id": uploads[-1]})
    if req.url.path.endswith("/file/add") and json.loads(req.content)["file_id"] == "up0":
        return httpx.Response(400, json={"detail": "400: The content provided is empty."})
    return httpx.Response(200, json={})
client = WebUIClient("http://webui", "k")
client._client = httpx.AsyncClient(base_url="http://webui", transport=httpx.MockTransport(handler))
async def delete_file(file_id):
    raise WebUIError("DELETE /api/v1/files/" + file_id + " -> 503", status=503)
client.delete_file = delete_file
cfg = types.SimpleNamespace(dry_run=False, vault_path=vault, upload_delay_ms=0, state_path=vault + "/.s")
state = State()
state.collection("SB").kid = "kid"
stats = asyncio.run(sync_collection(client, cfg, state, CollectionSpec(name="SB", description="d")))
files = state.collection("SB").files
assert stats.failed == ["7. Meetings/a.md"], stats
assert stats.added == 2, stats
assert sorted(files) == ["7. Meetings/b.md", "7. Meetings/c.md"], files`

// removalFailureFailsOneNote asserts that when retiring a note gone from the vault raises, the
// end-of-pass removal loop counts only that note as failed and keeps its record (retried next
// pass), while the other vanished note is still removed and the pass returns normally.
// remove_file_from_collection is replaced so the error reaches sync.py whatever the client swallows.
const removalFailureFailsOneNote = `import asyncio, os, tempfile, types
import httpx
from bridge.state import FileRecord, State
from bridge.sync import CollectionSpec, sync_collection
from bridge.webui import WebUIClient
vault = tempfile.mkdtemp()
os.makedirs(os.path.join(vault, "7. Meetings"))
with open(os.path.join(vault, "7. Meetings", "kept.md"), "w") as fh:
    fh.write("kept\n")
def handler(req):
    return httpx.Response(200, json={"id": "up"} if req.url.path == "/api/v1/files/" else {})
client = WebUIClient("http://webui", "k")
client._client = httpx.AsyncClient(base_url="http://webui", transport=httpx.MockTransport(handler))
retired = []
async def remove_file_from_collection(kid, file_id):
    if file_id == "f-bad":
        raise RuntimeError("unexpected client error")
    retired.append(file_id)
    return True
client.remove_file_from_collection = remove_file_from_collection
cfg = types.SimpleNamespace(dry_run=False, vault_path=vault, upload_delay_ms=0, state_path=vault + "/.s")
state = State()
entry = state.collection("SB")
entry.kid = "kid"
entry.files["7. Meetings/gone-bad.md"] = FileRecord(sha="0", file_id="f-bad")
entry.files["7. Meetings/gone-ok.md"] = FileRecord(sha="0", file_id="f-ok")
stats = asyncio.run(sync_collection(client, cfg, state, CollectionSpec(name="SB", description="d")))
assert stats.failed == ["7. Meetings/gone-bad.md"], stats
assert stats.removed == 1 and stats.added == 1, stats
assert retired == ["f-ok"], retired
assert sorted(entry.files) == ["7. Meetings/gone-bad.md", "7. Meetings/kept.md"], entry.files`

// updateRetiresWithoutRedundantDelete asserts that an updated note's previous version is retired
// with one file/remove (delete_file=true, which deletes the file too) and no follow-up DELETE,
// which on Open WebUI only 404s and logs a warning per update. If the remove fails (the file was
// already detached), the DELETE still runs so the old file cannot stay orphaned.
const updateRetiresWithoutRedundantDelete = `import asyncio, json, os, tempfile, types
import httpx
from bridge.state import FileRecord, State
from bridge.sync import CollectionSpec, sync_collection
vault = tempfile.mkdtemp()
os.makedirs(os.path.join(vault, "7. Meetings"))
for note in ("a", "b"):
    with open(os.path.join(vault, "7. Meetings", note + ".md"), "w") as fh:
        fh.write(note + " v2\n")
removes, deletes, uploads = [], [], []
def handler(req):
    path = req.url.path
    if req.method == "POST" and path == "/api/v1/files/":
        uploads.append("new" + str(len(uploads)))
        return httpx.Response(200, json={"id": uploads[-1]})
    if path.endswith("/file/remove"):
        fid = json.loads(req.content)["file_id"]
        removes.append((fid, req.url.params.get("delete_file")))
        if fid == "old-b":
            return httpx.Response(400, json={"detail": "file not found in knowledge"})
    if req.method == "DELETE":
        deletes.append(path.rsplit("/", 1)[-1])
        return httpx.Response(404, json={"detail": "not found"})
    return httpx.Response(200, json={})
from bridge.webui import WebUIClient
client = WebUIClient("http://webui", "k")
client._client = httpx.AsyncClient(base_url="http://webui", transport=httpx.MockTransport(handler))
cfg = types.SimpleNamespace(dry_run=False, vault_path=vault, upload_delay_ms=0, state_path=vault + "/.s")
state = State()
entry = state.collection("SB")
entry.kid = "kid"
entry.files["7. Meetings/a.md"] = FileRecord(sha="0", file_id="old-a")
entry.files["7. Meetings/b.md"] = FileRecord(sha="0", file_id="old-b")
stats = asyncio.run(sync_collection(client, cfg, state, CollectionSpec(name="SB", description="d")))
assert stats.updated == 2 and not stats.failed, stats
assert removes == [("old-a", "true"), ("old-b", "true")], removes
assert deletes == ["old-b"], deletes`

// correctionsInTheFinishedImage asserts that the corrections of a client's own captures are off without
// settings, and that with them the exchange of two files (renameat2, called through libc) works in this image:
// capture, correct, undo, and a refusal for another client. The full tests run while the image is built.
const correctionsInTheFinishedImage = `import os, pathlib, tempfile
os.environ.update(WEBUI_URL="http://x", WEBUI_KEY="k", BRAIN_TOKEN_WEB="w" * 40)
from bridge.config import load_config
from bridge.main import start_corrections
assert start_corrections(load_config()) is None
d = pathlib.Path(tempfile.mkdtemp())
(d / "vault").mkdir()
(d / "connected").touch()
os.environ.update(VAULT_PATH=str(d / "vault"), STATE_PATH=str(d / "state/state.json"), SHARED_PATH=str(d / "shared"),
                  SYNC_MARKER=str(d / "connected"), VAULT_FILER="parked", CORRECTIONS_AUTHORS="web")
c = start_corrections(load_config())
path = c.create(iter(["a.md"]), b"boils at 90", "web")
done = c.correct("web", path, c.status("web", path)["sha256"], "90", "100")
assert (d / "vault" / path).read_bytes() == b"boils at 100"
from bridge.corrections import Refused
try:
    c.undo("other", path, done["sha256"])
except Refused:
    pass
else:
    raise SystemExit("another client could undo")
c.undo("web", path, done["sha256"])
assert (d / "vault" / path).read_bytes() == b"boils at 90"`

func Test(t *testing.T) {
	image := helpers.GetTestImage("ghcr.io/fastlorenzo/obsidian-bridge:rolling")

	app := &helpers.ContainerConfig{Env: map[string]string{"PYTHONPATH": "/app"}}

	helpers.RequireCommandSucceeds(t, image, app, "python", "-c",
		"import bridge.main, bridge.server, bridge.sync, bridge.chats")
	helpers.RequireCommandSucceeds(t, image, nil, "python", "-c",
		"import fastapi, uvicorn, httpx, yaml, mcp")
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", configRequiresCredentials)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", renderNoteStripsQueries)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", tokensAndAgentDir)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", mcpHostAllowlist)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", duplicateContentAdoptsIndexedCopy)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", rejectedUploadDeleteFailureFailsOneNote)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", removalFailureFailsOneNote)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", updateRetiresWithoutRedundantDelete)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", correctionsInTheFinishedImage)
}
