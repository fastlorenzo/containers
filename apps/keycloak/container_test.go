package main

import (
	"testing"

	helpers "github.com/home-operations/containers/tests"
)

func Test(t *testing.T) {
	image := helpers.GetTestImage("ghcr.io/fastlorenzo/keycloak:rolling")

	helpers.RequireFileExists(t, image, "/opt/keycloak/providers/befritco-theme.jar")

	// The image is pre-built (`kc.sh build`): show-config needs no database and
	// prints the persisted build-time options. A server start would need
	// PostgreSQL, which this harness cannot provide. bash only, because the
	// ubi-micro base has no grep.
	helpers.RequireCommandSucceeds(t, image, nil, "/bin/bash", "-c", `
out="$(/opt/keycloak/bin/kc.sh show-config)" || exit 1
for want in "kc.db" "postgres" "kc.health-enabled" "kc.metrics-enabled" "kc.http-relative-path" "kc.features-disabled" "scim-api"; do
  [[ "$out" == *"$want"* ]] || { echo "missing in show-config: $want"; echo "$out"; exit 1; }
done
`)
}
