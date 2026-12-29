ARG VERSION=latest

FROM docker.io/nousresearch/hermes-agent:${VERSION}

# The upstream image starts as root on purpose (s6-overlay /init fixes
# /opt/data ownership, then drops every service to user hermes, UID 10000).
# Keep that: no USER change at the end.
# hadolint ignore=DL3002
USER root

# Claude Code CLI for the claude-subscription-directsdk Hermes provider
# plugin, which has no credentials of its own and drives the official
# `claude` binary. Logins live on the data volume (CLAUDE_CONFIG_DIR), never
# in the image. The plugin needs >= 2.1.321 for Fable 5.2.
#
# Installed into /usr/local (on the PATH s6 gives the hermes user, and one of
# the plugin's lookup dirs), root-owned, so the CLI cannot replace itself at
# runtime; the deployment also sets DISABLE_AUTOUPDATER.
#
# The upstream image ships npm 12, which skips install scripts by default and
# so leaves the package without its native binary ("claude native binary not
# installed", seen 2026-12-16). Run the package's own install.cjs explicitly,
# and fail the build if `claude --version` does not answer.
# renovate: datasource=npm depName=@anthropic-ai/claude-code
ARG CLAUDE_CODE_VERSION=2.1.358
RUN npm install -g --prefix /usr/local --no-audit --no-fund --ignore-scripts \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" && \
    node "$(npm root -g --prefix /usr/local)/@anthropic-ai/claude-code/install.cjs" && \
    claude --version && \
    npm cache clean --force && \
    rm -rf /root/.npm /root/.claude /root/.claude.json /tmp/*

# GitHub CLI, one static binary from the release tarball. Checked against the
# release's own checksums file, so a version bump needs no second edit; that
# catches a damaged or swapped download, not a compromised cli/cli release.
# Root-owned like Claude Code. No login here: `gh` takes its token at runtime.
# HOME points at the scratch folder so `gh --version` leaves nothing in /root.
# renovate: datasource=github-releases depName=cli/cli
ARG GH_VERSION=v2.108.0
RUN tmp="$(mktemp -d)" && \
    name="gh_${GH_VERSION#v}_linux_$(dpkg --print-architecture)" && \
    url="https://github.com/cli/cli/releases/download/${GH_VERSION}" && \
    curl -fsSL --retry 3 -o "${tmp}/gh.tar.gz" "${url}/${name}.tar.gz" && \
    curl -fsSL --retry 3 -o "${tmp}/sums" "${url}/gh_${GH_VERSION#v}_checksums.txt" && \
    sum="$(sed -n "s/  ${name}\.tar\.gz\$//p" "${tmp}/sums")" && \
    echo "${sum}  ${tmp}/gh.tar.gz" | sha256sum -c - && \
    tar -xzf "${tmp}/gh.tar.gz" -C "${tmp}" --no-same-owner "${name}/bin/gh" && \
    install -o root -g root -m 0755 "${tmp}/${name}/bin/gh" /usr/local/bin/gh && \
    HOME="${tmp}" gh --version | tee "${tmp}/version" && \
    grep -qF "gh version ${GH_VERSION#v} " "${tmp}/version" && \
    rm -rf "${tmp}"

# WhatsApp bridge (Baileys, scripts/whatsapp-bridge): its dependencies are
# baked here, so the pod never runs npm. Upstream leaves node_modules out of
# the image, and the gateway, `hermes whatsapp` and dashboard pairing would
# each run `npm install` on first use, which the pod's egress does not allow.
#
# - `npm ci` installs exactly upstream's package-lock.json (versions and
#   integrity hashes; Baileys 7.0.0-rc13 in v1.0.7), so every Hermes bump
#   brings its own pinned set. --ignore-scripts matches npm 12's default; the
#   two skipped scripts are Baileys' Node >= 20 check (run explicitly below)
#   and a protobufjs CLI notice.
# - .hermes-pkg-hash is the gateway's "installed" stamp: the first 16 hex of
#   sha256(package.json) (adapter _ensure_bridge_deps). The CLI compares
#   node_modules/.package-lock.json with the lockfile; the dashboard only
#   checks that node_modules exists.
# - The directory itself (not its files) belongs to hermes. Hermes uses the
#   bridge in place only when the user can write there (it creates its
#   install lock next to package.json). Otherwise it copies it once to
#   $HERMES_HOME/scripts/whatsapp-bridge and never refreshes that copy's
#   node_modules, so the next Baileys bump would npm install again. The
#   runtime user gains nothing it does not already have: the bridge runs as
#   hermes, and the container layer resets on restart.
WORKDIR /opt/hermes/scripts/whatsapp-bridge
RUN npm ci --no-audit --no-fund --ignore-scripts && \
    node node_modules/@whiskeysockets/baileys/engine-requirements.js && \
    printf '%.16s\n' "$(sha256sum package.json)" > node_modules/.hermes-pkg-hash && \
    chown hermes:hermes . && \
    npm cache clean --force && \
    rm -rf /root/.npm /tmp/*
WORKDIR /opt/hermes
