#!/usr/bin/env python3
"""Sorta.Fit — Start the polling loop."""
from sortafit.utils import configure_utf8_stdio

if __name__ == "__main__":
    configure_utf8_stdio()
    from sortafit.__main__ import main

    main()
