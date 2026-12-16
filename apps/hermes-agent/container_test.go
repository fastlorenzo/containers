package main

import (
	"testing"

	helpers "github.com/home-operations/containers/tests"
)

func Test(t *testing.T) {
	image := helpers.GetTestImage("ghcr.io/fastlorenzo/hermes-agent:rolling")

	helpers.RequireCommandSucceeds(t, image, nil, "claude", "--version")
	// Hermes services run as hermes (UID 10000) under s6: the CLI must work
	// for that user too. HOME=/tmp keeps it away from root's home.
	helpers.RequireCommandSucceeds(t, image, nil, "/command/s6-setuidgid", "hermes", "/usr/bin/env", "HOME=/tmp", "claude", "--version")
}
