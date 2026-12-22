package main

import (
	"testing"

	helpers "github.com/home-operations/containers/tests"
)

func Test(t *testing.T) {
	image := helpers.GetTestImage("ghcr.io/fastlorenzo/alerta-web:rolling")

	helpers.RequireFileExists(t, image, "/venv/bin/alerta")
	helpers.RequireCommandSucceeds(t, image, nil, "/venv/bin/python", "-c", "import alerta_prometheus_cluster")
	helpers.RequireCommandSucceeds(t, image, nil, "/venv/bin/python", "-c", "import alerta_object_resource")
	// The entrypoint must not print API keys to the pod log (Dockerfile sed).
	helpers.RequireCommandSucceeds(t, image, nil, "grep", "-qx", "  alertad key --all >/dev/null", "/usr/local/bin/docker-entrypoint.sh")
}
