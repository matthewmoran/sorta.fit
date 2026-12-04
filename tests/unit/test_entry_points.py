"""Entry-point scripts force UTF-8 stdio before handing off to their main().

When the setup wizard launches the runner with stdout redirected to a log
file, Windows Python falls back to cp1252 and logging an arrow or emoji
raises UnicodeEncodeError. Every top-level script reconfigures stdio first.
"""
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("script, target", [
    ("run.py", "sortafit.__main__.main"),
    ("setup_wizard.py", "sortafit.setup.server.main"),
    ("dashboard.py", "sortafit.setup.server.main"),
    ("team-dashboard.py", "sortafit.team_server.server.main"),
])
def test_script_configures_utf8_stdio_then_runs_main(script, target):
    calls = []
    with patch("sortafit.utils.configure_utf8_stdio",
               side_effect=lambda: calls.append("stdio")) as mock_stdio, \
            patch(target, side_effect=lambda *a, **k: calls.append("main")) as mock_main:
        runpy.run_path(str(REPO_ROOT / script), run_name="__main__")
    mock_stdio.assert_called()
    mock_main.assert_called_once()
    assert calls.index("stdio") < calls.index("main")


def test_dashboard_script_runs_dashboard_only():
    with patch("sortafit.utils.configure_utf8_stdio"), \
            patch("sortafit.setup.server.main") as mock_main:
        runpy.run_path(str(REPO_ROOT / "dashboard.py"), run_name="__main__")
    mock_main.assert_called_once_with(dashboard_only=True)
