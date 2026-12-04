"""Sorta.Fit team companion server.

A self-hostable HTTP server that ingests events from local runner instances and
serves an aggregated multi-machine dashboard. Access is controlled by shared
team access tokens configured on the server (``TEAM_SERVER_TOKENS``).

Modules:
    db        — driver-agnostic event store (SQLite default, Postgres opt-in)
    auth      — shared team-token bearer authentication
    handlers  — pure handler functions for ingest, dashboard, healthz
    server    — stdlib HTTP server wiring + entry point
"""
