"""Sorta.Fit notifications package.

Cross-cutting notification dispatcher. Runners call ``notify(config,
event_type, **fields)`` and the dispatcher fans out to every enabled
backend (Slack and Microsoft Teams today; HITL approval gates will land
here as siblings).

Each backend is responsible for its own failure tolerance — the dispatcher
catches any exception per backend so one bad backend cannot poison another.
Backends are also responsible for honoring ``config.dry_run``.
"""
from __future__ import annotations

from sortafit.config import Config
from sortafit.notifications.slack import notify_slack
from sortafit.notifications.teams import notify_teams

__all__ = ["notify", "notify_slack", "notify_teams"]


def notify(config: Config, event_type: str, **fields: object) -> None:
    """Dispatch a notification event to every enabled backend.

    Each backend is invoked inside its own try/except so a misbehaving
    backend cannot interrupt the runner loop or block sibling backends.
    """
    try:
        notify_slack(config, event_type, **fields)
    except Exception:
        # notify_slack is itself failure-tolerant; this is defense-in-depth.
        pass
    try:
        notify_teams(config, event_type, **fields)
    except Exception:
        # notify_teams is itself failure-tolerant; this is defense-in-depth.
        pass
