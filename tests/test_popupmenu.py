"""
Tests for placing the GTK popup menu (issue #1347).
"""

from unittest.mock import MagicMock, patch

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "3.0")
    from autokey.gtkui import popupmenu
except (ImportError, ValueError) as error:
    pytest.skip("GTK is not available: {}".format(error), allow_module_level=True)


def _show(location):
    menu = MagicMock()
    menu.service.mediator.interface.mouse_location.return_value = location
    with patch.object(popupmenu, "Gdk"), patch.object(popupmenu.time, "sleep"):
        popupmenu.PopupMenu.show_on_desktop(menu)
    menu.popup.assert_called_once()
    return menu.popup.call_args[0]


def test_popup_is_placed_at_the_mouse_location():
    position = _show([12, 34])[2]

    assert position(None, 0, 0, None) == (12, 34, True)


def test_popup_is_left_to_gtk_without_a_mouse_location():
    assert _show(None)[2] is None
