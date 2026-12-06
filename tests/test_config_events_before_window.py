"""
The file monitor thread is started by AutokeyApplication.__init__, before the
GTK and Qt front ends have created their configuration window. On a first run
AutoKey writes its default config files during that start-up, so the monitor
can deliver a file event before ``configWindow`` is assigned. The handlers
used to raise AttributeError and the monitor thread died, so no further config
changes were noticed for the rest of the session.
"""
from unittest.mock import MagicMock, patch

import pytest

import autokey.gtkapp


def _qt_application():
    #  The Qt front end needs PyQt5 with QScintilla, which not every test environment has.
    pytest.importorskip("PyQt5.Qsci")
    import autokey.qtapp
    return autokey.qtapp.Application


APPLICATIONS = [
    pytest.param(lambda: autokey.gtkapp.Application, id="gtk"),
    pytest.param(_qt_application, id="qt"),
]


def _make_app(get_app_class):
    """An application as it is while AutokeyApplication.__init__ is still running: no UI set up yet."""
    app_class = get_app_class()
    app = app_class.__new__(app_class)
    #  Not plain attribute assignment, which a Qt application refuses before its __init__() has run.
    app.__dict__["configManager"] = MagicMock()
    return app


@pytest.mark.parametrize("get_app_class", APPLICATIONS)
def test_created_or_modified_event_before_config_window_exists(get_app_class):
    app = _make_app(get_app_class)
    with patch("autokey.UI_common_functions.time.sleep"):
        app.path_created_or_modified("/tmp/some-new-phrase.txt")
    app.configManager.path_created_or_modified.assert_called_once_with("/tmp/some-new-phrase.txt")


@pytest.mark.parametrize("get_app_class", APPLICATIONS)
def test_removed_event_before_config_window_exists(get_app_class):
    app = _make_app(get_app_class)
    with patch("autokey.UI_common_functions.time.sleep"):
        app.path_removed("/tmp/some-old-phrase.txt")
    app.configManager.path_removed.assert_called_once_with("/tmp/some-old-phrase.txt")
