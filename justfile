# containers recipes: `just --list`. Same flow as CI (app-builder.yaml) and `mise run local-build`:
# bake the app's `image-local` target into the local docker image store, then run its Go tests.

set shell := ["bash", "-euo", "pipefail", "-c"]

root := justfile_directory()
cache := root / ".cache"

[private]
default:
    @just --list

[doc("List the apps that can be built")]
apps:
    @find {{ quote(root / "apps") }} -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort

# Builds from apps/<app>/ (its docker-bake.hcl + Dockerfile), loads the image into docker tagged
# <app>:<VERSION> and writes the bake metadata to .cache/<app>-bake.json for `just test`.
# Extra args go straight to `docker buildx bake`, e.g. --no-cache, --progress=plain, --set=*.args.VERSION=x.
[doc("Build an app image locally: just build <app> [bake flags]")]
build app *flags: (_check app)
    #!/usr/bin/env bash
    set -euo pipefail
    command -v docker >/dev/null || { echo "docker not found (Docker Desktop WSL integration off?)" >&2; exit 1; }
    mkdir -p {{ quote(cache) }}
    cd {{ quote(root / "apps" / app) }}
    docker buildx bake --load --metadata-file {{ quote(cache / app + "-bake.json") }} {{ flags }} image-local
    echo "built $(just --justfile {{ quote(justfile()) }} _image {{ quote(app) }})"

[doc("Run an app's Go tests against the image from the last `just build <app>`")]
test app: (_check app)
    #!/usr/bin/env bash
    set -euo pipefail
    cd {{ quote(root) }}
    image=$(just --justfile {{ quote(justfile()) }} _image {{ quote(app) }})
    echo "testing $image"
    TEST_IMAGE="$image" mise exec -- go test -v ./apps/{{ app }}/...

[doc("Build then test an app (what CI does on a PR): just local-build <app> [bake flags]")]
local-build app *flags: (build app flags) (test app)

# Image name from the bake metadata, minus the docker.io/library/ prefix docker adds.
[private]
_image app:
    #!/usr/bin/env bash
    set -euo pipefail
    meta={{ quote(cache / app + "-bake.json") }}
    [[ -f $meta ]] || { echo "no build metadata for {{ app }}: run 'just build {{ app }}' first" >&2; exit 1; }
    jq -er '."image-local"."image.name" | split(",")[0] | sub("^docker.io/library/"; "")' "$meta"

[private]
_check app:
    @[[ -f {{ quote(root / "apps" / app / "docker-bake.hcl") }} ]] || { echo "unknown app '{{ app }}'; try: just apps" >&2; exit 1; }
