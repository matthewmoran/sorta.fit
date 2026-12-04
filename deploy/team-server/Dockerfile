FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TEAM_SERVER_PORT=8787 \
    TEAM_SERVER_HOST=0.0.0.0

# Authentication: the server refuses to start without at least one team access
# token. Supply TEAM_SERVER_TOKENS=team_id:token[,team_id:token...] (or
# TEAM_SERVER_TOKEN=<token> for a single team) at runtime via `docker run -e`,
# docker-compose, or `fly secrets set` — never bake tokens into the image.
# Generate a token with:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"

# Set INSTALL_EXTRAS=team-server-postgres at build time to pull in psycopg
# for a Postgres DATABASE_URL. The default install handles SQLite only:
#   docker build --build-arg INSTALL_EXTRAS=team-server-postgres .
ARG INSTALL_EXTRAS=""

WORKDIR /srv/sortafit

COPY pyproject.toml /srv/sortafit/pyproject.toml
COPY sortafit /srv/sortafit/sortafit

RUN if [ -n "$INSTALL_EXTRAS" ]; then \
        pip install ".[${INSTALL_EXTRAS}]"; \
    else \
        pip install .; \
    fi

# Defense-in-depth: the long-lived server runs as the unprivileged `app` user
# (uid/gid 10001), never as root.
#
# There is deliberately no `USER app` line. Fly volumes and host bind mounts
# are mounted owned by root, so a container that started as `app` could not
# create the SQLite database. Instead the container starts as root only long
# enough for entrypoint.py to chown the data directory (TEAM_SERVER_DATA_DIR)
# to APP_UID:APP_GID; it then drops to that uid/gid and execs CMD, and exits
# rather than run the server as root if the drop fails. A Docker named volume
# (docker-compose) is seeded from the image directory below and already has
# the right owner, so there the chown is a no-op. To skip the root step
# entirely, run with `--user 10001:10001` on a volume that is already
# writable by that uid.
ENV APP_UID=10001 \
    APP_GID=10001 \
    TEAM_SERVER_DATA_DIR=/srv/sortafit/.sorta

RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /srv/sortafit/.sorta \
 && chown -R app:app /srv/sortafit

COPY deploy/team-server/entrypoint.py /usr/local/bin/sortafit-team-server-entrypoint

EXPOSE 8787

VOLUME ["/srv/sortafit/.sorta"]

ENTRYPOINT ["python", "/usr/local/bin/sortafit-team-server-entrypoint"]
CMD ["python", "-m", "sortafit.team_server"]
