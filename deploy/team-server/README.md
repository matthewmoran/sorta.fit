# Sorta.Fit team companion server — deployment

The team companion server is a single Python process that ingests events from
local sorta.fit runners and serves the team dashboard. It is shipped as part of
the main repository under `sortafit/team_server/`.

* `python -m sortafit.team_server` — start in-place
* `team-dashboard.bat` / `team-dashboard.py` — convenience launchers
* `sortafit-team-server` — installed as a console script when the package is
  installed (`pip install .`)

Authentication: every API request must carry `Authorization: Bearer <token>`,
where `<token>` is one of the team access tokens you configure on the server.
Each token belongs to a team id, and every event and dashboard query is scoped
to that team. The server **refuses to start** when no token is configured — it
never runs unauthenticated.

## Team access tokens

Generate one random token per team:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Then give them to the server in one of two forms:

```bash
# Several teams on one server: comma-separated team_id:token pairs
TEAM_SERVER_TOKENS=core:your-team-token-here,mobile:your-other-team-token-here

# Or a single team: one token, mapped to the team id "default"
TEAM_SERVER_TOKEN=your-team-token-here
```

* Team ids may contain letters, digits, `.`, `_` and `-` (starting with a
  letter or digit). They are shown in the dashboard header.
* Every team needs its own token; reusing a token, repeating a team id, or a
  malformed entry stops the server at startup with an error (tokens are never
  echoed in the message).
* If both variables are set they are merged, unless `TEAM_SERVER_TOKENS`
  already defines a team called `default`.
* To rotate a token, change it on the server, restart, and update the runners
  and dashboard users of that team.

Each runner machine on a team sets the same token as
`SORTA_TEAM_SERVER_TOKEN` (see below); dashboard users paste it into the
sign-in form.

## Configuration

| Variable             | Default                              | Purpose |
|----------------------|--------------------------------------|---------|
| `TEAM_SERVER_TOKENS` | _(none)_                             | `team_id:token` pairs, comma-separated. Required unless `TEAM_SERVER_TOKEN` is set. |
| `TEAM_SERVER_TOKEN`  | _(none)_                             | A single token for team `default`. |
| `TEAM_SERVER_HOST`   | `127.0.0.1`                          | Bind address. The Dockerfile / `docker-compose.yml` / `fly.toml` set this to `0.0.0.0` for containers; explicitly override when self-hosting on a non-loopback interface. |
| `TEAM_SERVER_PORT`   | `8787`                               | Bind port.    |
| `DATABASE_URL`       | `sqlite://.sorta/team-server.db`     | `sqlite://...` (default) or `postgres://user:pass@host/db`. |
| `TEAM_SERVER_DATA_DIR` | (unset; the image sets `/srv/sortafit/.sorta`) | Directory for the SQLite database (`team-server.db`) when `DATABASE_URL` is unset. The container entrypoint chowns this directory. |

CLI flags (override the env vars when both are present):

```text
sortafit-team-server --help
  --data-dir PATH      Pin the SQLite default location to <PATH>/.sorta/...
                       instead of the current working directory. Useful when
                       running the server ad-hoc from a shell that isn't sitting
                       inside the repo.
  --host HOST          Bind host. Overrides TEAM_SERVER_HOST.
  --port PORT          Bind port. Overrides TEAM_SERVER_PORT.
  --database-url URL   Overrides DATABASE_URL.
  --tokens TEAM_ID:TOKEN[,...]
                       Overrides TEAM_SERVER_TOKENS and TEAM_SERVER_TOKEN.
                       Prefer the env vars: command-line arguments are
                       visible to other local users.
```

> Note: the server reads its configuration from the **environment** of the
> process that launched it, not from a `.env` file. Use the CLI flags or the
> `env_file:` directive in `docker-compose.yml` / `fly secrets` for managed
> deployments. Native self-hosters running `sortafit-team-server` from a shell
> should `export` the values before launch.

## Local self-host with Docker Compose

From the repository root, put the tokens in an env file that stays out of
version control:

```bash
# deploy/team-server/.env
TEAM_SERVER_TOKENS=core:your-team-token-here
```

```bash
docker compose --env-file deploy/team-server/.env \
  -f deploy/team-server/docker-compose.yml up --build
```

(Exporting `TEAM_SERVER_TOKENS` in your shell before `docker compose up` works
too.) If neither `TEAM_SERVER_TOKENS` nor `TEAM_SERVER_TOKEN` reaches the
container, the server logs an error and exits; check
`docker compose -f deploy/team-server/docker-compose.yml logs team-server`.

The default image installs sortafit with the SQLite driver only (no extras).
To use Postgres in the container, rebuild with the `team-server-postgres`
extra so `psycopg` is available:

```bash
docker build \
  --build-arg INSTALL_EXTRAS=team-server-postgres \
  -f deploy/team-server/Dockerfile \
  -t sortafit-team-server:postgres .
```

Or override the build args in `docker-compose.yml`:

```yaml
services:
  team-server:
    build:
      context: ../..
      dockerfile: deploy/team-server/Dockerfile
      args:
        INSTALL_EXTRAS: team-server-postgres
```

Then point a runner instance at it:

```bash
# In .env on the runner machine
SORTA_TEAM_SERVER_URL=http://<host>:8787
SORTA_TEAM_SERVER_TOKEN=your-team-token-here
```

The dashboard is served at `http://<host>:8787/dashboard`. Sign in with your
team's access token — by default it is stored in `sessionStorage` (cleared
when the tab closes); checking "Remember on this device" promotes the token to
`localStorage`. The token is never logged or rendered into the page
server-side.

## Fly.io

Pick the variant that matches your storage choice — the manifests differ in
whether they declare a `[[mounts]]` block. Fly rejects `fly deploy` if the
manifest references a volume that hasn't been created, so keep the SQLite and
Postgres flows separate.

### SQLite (default — events.db on a Fly volume)

```bash
cp deploy/team-server/fly.sqlite.toml fly.toml
fly launch --copy-config --no-deploy --dockerfile deploy/team-server/Dockerfile
fly volumes create teamdata --size 1
fly secrets set TEAM_SERVER_TOKENS=core:your-team-token-here
fly deploy
```

### Postgres (managed DB; no Fly volume)

```bash
cp deploy/team-server/fly.postgres.toml fly.toml
fly launch --copy-config --no-deploy --dockerfile deploy/team-server/Dockerfile
fly secrets set DATABASE_URL=postgres://USER:PASS@HOST/DB
fly secrets set TEAM_SERVER_TOKENS=core:your-team-token-here
fly deploy
```

Fly mounts the `teamdata` volume owned by root, while the server runs as the
unprivileged `app` user (uid/gid 10001). The image's entrypoint
(`deploy/team-server/entrypoint.py`) handles this: the container starts as
root, the entrypoint chowns `/srv/sortafit/.sorta` (override with
`TEAM_SERVER_DATA_DIR`) to `APP_UID:APP_GID`, then drops to that user before
starting the server — and exits instead of running as root if it can't. No
manual `chown` or `fly ssh` step is needed. The same applies to host bind
mounts with plain `docker run -v /host/dir:/srv/sortafit/.sorta`. If you
start the container with `--user 10001:10001`, the entrypoint skips the root
step, so the mounted directory must already be writable by that uid.

The Postgres manifest omits the `[[mounts]]` block on purpose — the server
never touches the local filesystem when `DATABASE_URL` is set. If you start
from `fly.sqlite.toml` and switch to Postgres later, remove the `[[mounts]]`
block (and run `fly volumes destroy teamdata` if you no longer need it),
otherwise `fly deploy` will fail with `Volume teamdata not found`.

## Railway

1. Connect the repo, set the build command to use
   `deploy/team-server/Dockerfile`.
2. Add a Postgres add-on. Railway exposes `DATABASE_URL` automatically.
3. Add a `TEAM_SERVER_TOKENS` variable (e.g. `core:your-team-token-here`).
4. Set the public port to `8787`.

## Vercel

Vercel's serverless model doesn't fit a long-running stdlib HTTP server with a
shared in-process queue. We don't recommend Vercel as a primary target. If you
must use it, you'll need to wrap each route in a serverless function and use a
managed Postgres for `DATABASE_URL` because Vercel has no persistent local
filesystem.

## Operational notes

* Front the server with TLS in production (Caddy, Cloudflare, Fly's HTTPS) —
  bearer tokens travel in every request header.
* Tokens are never written to logs. At startup the server logs only the
  configured team ids.
* Every configured token is compared on every request with
  `secrets.compare_digest` (over fixed-length SHA-256 digests, with no early
  exit on the first match) to avoid timing leaks.
* Team scoping is enforced server-side: the team id comes from the matched
  token, never from the request body, and every query filters on it.
* The `/healthz` endpoint is unauthenticated and intended for liveness checks.
* The container never runs the server as root: the entrypoint only uses root
  to fix the data directory's ownership, then switches to uid/gid 10001.
* Upgrading is migration-free: on startup the server adds any missing column
  (`event_uuid`, used to ignore re-sent events) and index to an existing
  SQLite or Postgres database.
