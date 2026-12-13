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
}
