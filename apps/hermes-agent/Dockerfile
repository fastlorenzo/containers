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
ARG CLAUDE_CODE_VERSION=2.1.348
RUN npm install -g --prefix /usr/local --no-audit --no-fund --ignore-scripts \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" && \
    node "$(npm root -g --prefix /usr/local)/@anthropic-ai/claude-code/install.cjs" && \
    claude --version && \
    npm cache clean --force && \
    rm -rf /root/.npm /root/.claude /root/.claude.json /tmp/*
