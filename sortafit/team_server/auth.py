"""Shared-token bearer authentication for the team companion server.

The operator configures one or more team access tokens on the server:

    TEAM_SERVER_TOKENS=core:<token>,mobile:<token>   # one token per team
    TEAM_SERVER_TOKEN=<token>                         # shorthand for team "default"

Runners send their team's token as ``Authorization: Bearer <token>`` (from
``SORTA_TEAM_SERVER_TOKEN``) and dashboard users paste the same token into the
sign-in form. A matching token resolves to its team id, which scopes every
read and write on the server — one team can never see another team's events.

Authentication outcomes:
    200 — the bearer token matches a configured token; the team id is returned.
    401 — header missing or malformed, the token doesn't match any configured
          token, or no tokens are configured at all (fail closed).

Tokens are never logged or echoed in error messages. Every configured token
is compared with ``secrets.compare_digest`` on every request (no early exit
on the first match), and both sides are hashed first so the comparison time
doesn't depend on token length either.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from typing import Mapping


DEFAULT_TEAM_ID = "default"

TOKENS_ENV_VAR = "TEAM_SERVER_TOKENS"
SINGLE_TOKEN_ENV_VAR = "TEAM_SERVER_TOKEN"

# Team ids are shown in the dashboard and stored on every event row, so keep
# them to a conservative, URL- and log-safe character set.
_VALID_TEAM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def extract_bearer(headers: Mapping[str, str]) -> str | None:
    """Pull a bearer token out of an ``Authorization`` header, case-insensitive.

    Returns ``None`` when the header is missing, empty, or doesn't start with
    ``Bearer ``.
    """
    if headers is None:
        return None
    raw = ""
    for key, value in headers.items():
        if key and key.lower() == "authorization":
            raw = value or ""
            break
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2:
        return None
    scheme, token = parts
    expected = b"bearer"
    actual = scheme.lower().encode("ascii", errors="ignore")
    if not secrets.compare_digest(actual, expected):
        return None
    token = token.strip()
    if not token:
        return None
    return token


def _digest(value: str) -> bytes:
    """Fixed-length digest so ``compare_digest`` never sees differing lengths."""
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).digest()


def authenticate(
    headers: Mapping[str, str],
    tokens: Mapping[str, str] | None,
) -> tuple[int, str | None]:
    """Match the request's bearer token against the configured team tokens.

    Args:
        headers: Request headers (any case for ``Authorization``).
        tokens: Mapping of ``team_id -> token`` loaded at server startup.

    Returns:
        (200, team_id) when the bearer token matches a configured token.
        (401, None) when the header is missing/malformed, the token doesn't
            match, or no tokens are configured.
    """
    presented = extract_bearer(headers)
    if presented is None or not tokens:
        return 401, None

    presented_digest = _digest(presented)
    matched: str | None = None
    # Compare against every configured token — no early exit — so response
    # timing doesn't reveal which (or whether an earlier) entry matched.
    for team_id, expected in tokens.items():
        is_match = secrets.compare_digest(presented_digest, _digest(expected))
        if is_match and matched is None:
            matched = team_id

    if matched is None:
        return 401, None
    return 200, matched


def parse_tokens(spec: str) -> dict[str, str]:
    """Parse a ``team_id:token[,team_id:token...]`` spec into a team -> token map.

    Whitespace around entries, team ids, and tokens is ignored, as are empty
    entries (e.g. a trailing comma). The token is everything after the first
    ``:`` so tokens may themselves contain colons.

    Raises:
        ValueError: for a malformed entry, an invalid or duplicate team id,
            an empty token, or the same token assigned to two teams. Messages
            identify entries by position / team id and never include a token.
    """
    result: dict[str, str] = {}
    if not spec:
        return result
    for index, raw_entry in enumerate(spec.split(","), start=1):
        entry = raw_entry.strip()
        if not entry:
            continue
        team_id, sep, token = entry.partition(":")
        team_id = team_id.strip()
        token = token.strip()
        if not sep:
            raise ValueError(
                f"entry {index} is not in team_id:token form (missing ':')"
            )
        if not team_id:
            raise ValueError(f"entry {index} has an empty team id")
        if not _VALID_TEAM_ID.match(team_id):
            raise ValueError(
                f"entry {index} has an invalid team id; use letters, digits, "
                "'.', '_' or '-' (starting with a letter or digit)"
            )
        if not token:
            raise ValueError(f"team {team_id!r} has an empty token")
        if team_id in result:
            raise ValueError(f"team {team_id!r} is defined more than once")
        if any(secrets.compare_digest(_digest(token), _digest(existing))
               for existing in result.values()):
            raise ValueError(
                f"team {team_id!r} reuses another team's token; "
                "every team needs its own token"
            )
        result[team_id] = token
    return result


def load_tokens(
    cli_spec: str | None,
    env: Mapping[str, str],
) -> dict[str, str]:
    """Resolve the server's team -> token map from the CLI flag or environment.

    Precedence:
        1. ``cli_spec`` (the ``--tokens`` flag) when given — used on its own.
        2. Otherwise ``TEAM_SERVER_TOKENS`` (``team_id:token`` pairs) merged
           with ``TEAM_SERVER_TOKEN`` (a single token for team ``default``).

    Returns an empty dict when nothing is configured; the caller decides how
    to fail (the server refuses to start).

    Raises:
        ValueError: when the configuration is malformed or ambiguous.
    """
    if cli_spec is not None:
        return parse_tokens(cli_spec)

    tokens = parse_tokens(env.get(TOKENS_ENV_VAR, "") or "")
    single = (env.get(SINGLE_TOKEN_ENV_VAR, "") or "").strip()
    if single:
        if DEFAULT_TEAM_ID in tokens:
            raise ValueError(
                f"{SINGLE_TOKEN_ENV_VAR} maps to team {DEFAULT_TEAM_ID!r}, which "
                f"{TOKENS_ENV_VAR} already defines; set only one of them"
            )
        if any(secrets.compare_digest(_digest(single), _digest(existing))
               for existing in tokens.values()):
            raise ValueError(
                f"{SINGLE_TOKEN_ENV_VAR} reuses a token from {TOKENS_ENV_VAR}; "
                "every team needs its own token"
            )
        tokens[DEFAULT_TEAM_ID] = single
    return tokens
