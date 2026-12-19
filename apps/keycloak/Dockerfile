# syntax=docker/dockerfile:1

ARG VERSION
FROM quay.io/keycloak/keycloak:${VERSION}

# The befritco theme (login, account, admin, welcome), pinned by commit and
# checksum. The Bitnami deployment downloaded it from the branch head at every
# pod start, so nothing pinned what got loaded and Keycloak could not start
# while GitHub was down.
ARG THEME_COMMIT=4b26f8b76e4533bedc9803b7997b414bac9e9963
ADD --chown=1000:0 --chmod=0644 \
    --checksum=sha256:1b013408aa99d546d68a598cef77cb1173daf590744509458511088ffdef71c3 \
    https://raw.githubusercontent.com/fastlorenzo/keycloak-theme/${THEME_COMMIT}/befritco-theme.jar \
    /opt/keycloak/providers/befritco-theme.jar

# Build-time options, persisted into the image so the server starts with
# `start --optimized` (no re-augmentation at every start). The runtime values
# for these options must match, or the optimized start refuses to run.
# scim-api is on by default since 26.8 and unused here. http-relative-path is
# set explicitly because the keycloakx chart always passes KC_HTTP_RELATIVE_PATH,
# and an explicit value differing from the (unset) persisted one stops the
# optimized start.
RUN /opt/keycloak/bin/kc.sh build \
      --db=postgres \
      --health-enabled=true \
      --metrics-enabled=true \
      --http-relative-path=/ \
      --features-disabled=scim-api
