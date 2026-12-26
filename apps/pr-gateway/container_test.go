package main

import (
	"testing"

	helpers "github.com/home-operations/containers/tests"
)

// refusesWithoutCallers asserts the server will not start without a caller token: an App key and
// no PR_GATEWAY_TOKEN_<NAME> is a ValueError, before any socket is opened.
const refusesWithoutCallers = `import os, tempfile
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pr_gateway import server
d = tempfile.mkdtemp()
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
open(d + "/PRIVATE_KEY", "wb").write(key.private_bytes(serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
open(d + "/APP_ID", "w").write("1")
open(d + "/INSTALLATION_ID", "w").write("2")
try:
    server.build_app({"GITHUB_APP_DIR": d})
except ValueError:
    raise SystemExit(0)
raise SystemExit(1)`

// rulesRefuse asserts the path rules in the shipped image refuse .github/, SOPS files, tooling,
// traversal and plaintext Secrets, and that the endpoint allowlist has no merge or delete.
const rulesRefuse = `from pr_gateway import rules, github
for p in (".github/workflows/x.yaml", "a/b.sops.yaml", ".mise.toml", "../x", "/x", "a//b"):
    try:
        rules.check_path(p)
    except rules.Refused:
        continue
    raise SystemExit("accepted " + p)
try:
    rules.check_content("a.yaml", "kind: Secret\n", rules.Limits())
    raise SystemExit("accepted a Secret")
except rules.Refused:
    pass
for method, path in (("PUT", "/repos/o/r/pulls/1/merge"), ("DELETE", "/repos/o/r/git/refs/heads/hermes/x")):
    try:
        github._check_allowed(method, path, "token", None)
        raise SystemExit("allowlisted " + path)
    except github.NotAllowed:
        pass`

func Test(t *testing.T) {
	image := helpers.GetTestImage("ghcr.io/fastlorenzo/pr-gateway:rolling")

	app := &helpers.ContainerConfig{Env: map[string]string{"PYTHONPATH": "/app"}}

	helpers.RequireCommandSucceeds(t, image, app, "python", "-c",
		"import pr_gateway.server, pr_gateway.service, pr_gateway.github, pr_gateway.rules")
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", refusesWithoutCallers)
	helpers.RequireCommandSucceeds(t, image, app, "python", "-c", rulesRefuse)
}
