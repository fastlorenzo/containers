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
}
