package main

import (
	"os"
	"regexp"
	"testing"

	helpers "github.com/home-operations/containers/tests"
)

const bridgeDir = "/opt/hermes/scripts/whatsapp-bridge"

// asHermes runs a shell script as the runtime user (UID 10000, as s6 does)
// with a throwaway HOME/HERMES_HOME, npm forced offline: anything that
// would still try to install bridge dependencies fails instead of
// downloading them.
func asHermes(script string, args ...string) []string {
	return append([]string{
		"hermes", "/usr/bin/env",
		"HOME=/tmp", "HERMES_HOME=/tmp/hermes-home",
		"npm_config_offline=true", "npm_config_registry=http://127.0.0.1:9/",
		"/bin/sh", "-c", script, "sh",
	}, args...)
}

// Every Hermes check that decides whether to npm install the WhatsApp bridge
// says "installed": the gateway's stamp, the CLI's lockfile comparison and
// the dashboard's node_modules test, with the bridge used in place (not
// mirrored to HERMES_HOME). Uses Hermes's own functions.
const bridgeDepsCheck = `
import os
import sys
from pathlib import Path

expected = Path(sys.argv[1])
sys.path.insert(0, os.getcwd())

from gateway.platforms.whatsapp_common import resolve_whatsapp_bridge_dir
from hermes_cli.main_platform_setup import _whatsapp_bridge_dependencies_current
from plugins.platforms.whatsapp.adapter import _file_content_hash

bridge = resolve_whatsapp_bridge_dir()
problems = []
if bridge != expected:
    problems.append(f"bridge dir is {bridge}, expected {expected}")
stamp = bridge / "node_modules" / ".hermes-pkg-hash"
want = _file_content_hash(bridge / "package.json")
have = stamp.read_text(encoding="utf-8-sig").strip() if stamp.is_file() else ""
if not want or have != want:
    problems.append(f"gateway stamp {have!r} != package.json hash {want!r}")
if not _whatsapp_bridge_dependencies_current(bridge):
    problems.append("CLI says bridge dependencies are not current")
if not (bridge / "node_modules").is_dir():
    problems.append("no node_modules (dashboard pairing would npm install)")
for p in problems:
    print("FAIL", p)
if problems:
    sys.exit(1)
print(f"OK bridge={bridge} stamp={have}")
`

// The bridge loads every dependency (ESM imports resolve before any code
// runs) and starts pairing: the "started" event comes right before it
// connects to WhatsApp for a QR. The test does not depend on reaching
// WhatsApp; the QR payload is never printed, only event names.
const bridgeStart = `
set -eu
session=$(mktemp -d)/session
cd "$1"
out=$(timeout 20 node bridge.js --pair-only --pair-json --session "$session" 2>&1 || true)
printf '%s\n' "$out" | grep -o '"event":"[a-z_]*"' | sort | uniq -c
printf '%s\n' "$out" | grep -q '"event":"started"'
if printf '%s\n' "$out" | grep -qiE 'cannot find (module|package)|ERR_MODULE_NOT_FOUND'; then
  echo "missing module"; exit 1
fi
`

const ghCheck = `
set -eu
gh --version
gh --version | grep -qF "gh version $1 "
test "$(command -v gh)" = /usr/local/bin/gh
test "$(stat -c %U:%G:%a /usr/local/bin/gh)" = root:root:755
`

// pinnedGhVersion reads GH_VERSION from the Dockerfile next to this test, so
// a Renovate bump needs no second edit here.
func pinnedGhVersion(t *testing.T) string {
	t.Helper()
	dockerfile, err := os.ReadFile("Dockerfile")
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`(?m)^ARG GH_VERSION=v(\S+)$`).FindSubmatch(dockerfile)
	if m == nil {
		t.Fatal("no ARG GH_VERSION=v... in the Dockerfile")
	}
	return string(m[1])
}

func Test(t *testing.T) {
	image := helpers.GetTestImage("ghcr.io/fastlorenzo/hermes-agent:rolling")

	helpers.RequireCommandSucceeds(t, image, nil, "claude", "--version")
	// Hermes services run as hermes (UID 10000) under s6: the CLI must work
	// for that user too. HOME=/tmp keeps it away from root's home.
	helpers.RequireCommandSucceeds(t, image, nil, "/command/s6-setuidgid", "hermes", "/usr/bin/env", "HOME=/tmp", "claude", "--version")

	// GitHub CLI: the version pinned in the Dockerfile, root-owned, and
	// usable by the runtime user.
	helpers.RequireCommandSucceeds(t, image, nil, "/command/s6-setuidgid",
		asHermes(ghCheck, pinnedGhVersion(t))...)

	// WhatsApp bridge dependencies are baked (Dockerfile): nothing to install
	// at pod start, and the bridge starts as the runtime user.
	helpers.RequireCommandSucceeds(t, image, nil, "/command/s6-setuidgid",
		asHermes(`cd /opt/hermes && exec /opt/hermes/.venv/bin/python -c "$1" "$2"`, bridgeDepsCheck, bridgeDir)...)
	helpers.RequireCommandSucceeds(t, image, nil, "/command/s6-setuidgid",
		asHermes(bridgeStart, bridgeDir)...)
}
