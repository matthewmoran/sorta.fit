#!/usr/bin/env python3
"""Sorta.Fit — Launch the dashboard."""
from sortafit.utils import configure_utf8_stdio

if __name__ == "__main__":
    configure_utf8_stdio()
    from sortafit.setup.server import main

    main(dashboard_only=True)
