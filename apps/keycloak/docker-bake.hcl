target "docker-metadata-action" {}

variable "APP" {
  default = "keycloak"
}

variable "VERSION" {
  // A minor Keycloak bump migrates the database schema one way: k8s-infra
  // never auto-merges this image (.github/renovate/autoMerge.json5 there).
  // renovate: datasource=docker depName=quay.io/keycloak/keycloak
  default = "26.8.3"
}

variable "SOURCE" {
  default = "https://github.com/keycloak/keycloak"
}

group "default" {
  targets = ["image-local"]
}

target "image" {
  inherits = ["docker-metadata-action"]
  args = {
    VERSION = "${VERSION}"
  }
  labels = {
    "org.opencontainers.image.source" = "${SOURCE}"
  }
}

target "image-local" {
  inherits = ["image"]
  output = ["type=docker"]
  tags = ["${APP}:${VERSION}"]
}

target "image-all" {
  inherits = ["image"]
  platforms = [
    "linux/amd64"
  ]
}
