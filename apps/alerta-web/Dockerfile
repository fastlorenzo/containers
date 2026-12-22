ARG VERSION=latest

FROM docker.io/alerta/alerta-web:${VERSION}

USER root

# Copy our custom Prometheus Cluster Webhook plugin into the image
COPY ./webhook /tmp/alerta-prometheus-cluster-webhook

# Install our custom Prometheus Cluster Webhook plugin into the image
RUN /venv/bin/pip install \
      --no-cache-dir \
      /tmp/alerta-prometheus-cluster-webhook \
    && rm -rf /tmp/alerta-prometheus-cluster-webhook

# The upstream entrypoint runs `alertad key --all` and `alertad key --username
# ... --key "${ADMIN_KEY}"` on every start, and both print the admin API key
# in clear text to stdout, i.e. into the pod log (readable by anything with
# pods/log, and shipped to log storage). Send that output to /dev/null. The
# keys are still created. The build fails if upstream changes those lines.
# The ${...} in the patterns are literal entrypoint text, not build args.
# hadolint ignore=SC2016
RUN f=/usr/local/bin/docker-entrypoint.sh \
    && sed -i \
      -e 's#^\(  alertad key --all\)$#\1 >/dev/null#' \
      -e 's#^\(    alertad key --username "${ADMIN_USER}" --key "${ADMIN_KEY}" --duration "${MAXAGE}"\) || true$#\1 >/dev/null || true#' \
      "$f" \
    && grep -qx '  alertad key --all >/dev/null' "$f" \
    && grep -qF -- '--duration "${MAXAGE}" >/dev/null || true' "$f" \
    && [ "$(grep -c '^ *alertad key ' "$f")" = 2 ]


USER 1001
