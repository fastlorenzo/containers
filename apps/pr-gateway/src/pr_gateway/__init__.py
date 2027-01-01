"""pr-gateway: the only path from hermes-web to a pull request.

hermes-web holds no GitHub credential that can write. It sends this service a
change (whole-file contents plus its analysis); the service checks it against
fixed rules, mints a GitHub App installation token for that one repository,
writes a commit on a `hermes/<name>` branch, opens (or updates) a pull request
against the default branch, and revokes the token. It also serves read-only
file and directory listings of the same repositories.

Modules: rules (pure checks), github (App auth + an endpoint allowlist),
service (the write/read flows), server (HTTP, caller auth, audit log).
"""

__version__ = "0.1.0"
