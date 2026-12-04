#!/usr/bin/env python3
"""Sorta.Fit — Launch the team companion server (cloud dashboard)."""
from sortafit.utils import configure_utf8_stdio

if __name__ == "__main__":
    configure_utf8_stdio()
    from sortafit.team_server.server import main

    main()
