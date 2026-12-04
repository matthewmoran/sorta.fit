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

# Defense-in-depth: drop privileges before running the long-lived server.
# The .sorta volume mount needs to be writable by this user — the
# docker-compose / fly.toml configs already mount with matching permissions,
# and `chown` here covers the fresh-build case where the volume hasn't been
# materialized yet.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /srv/sortafit/.sorta \
 && chown -R app:app /srv/sortafit

USER app

EXPOSE 8787

VOLUME ["/srv/sortafit/.sorta"]

CMD ["python", "-m", "sortafit.team_server"]
