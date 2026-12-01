# pinned: `docker manifest inspect ghcr.io/goauthentik/server:latest` answers «manifest unknown»,
# the vendor publishes release tags only
ARG AUTHENTIK_TAG=2026.8.5
FROM ghcr.io/goauthentik/server:${AUTHENTIK_TAG}
COPY --chown=1000:1000 blueprints /blueprints/custom
USER 1000:1000
