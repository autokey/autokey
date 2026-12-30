import json
import socket
from unittest.mock import MagicMock

import pytest

from autokey.gnome_interface import GnomeExtensionWindowInterface
from autokey.scripting.window_gnome import Window


def _window(window_id, title, wm_class="app", workspace=0, focus=False, current_workspace=0):
    return {
        "id": window_id, "wm_title": title, "wm_class": wm_class, "workspace": workspace, "focus": focus,
        "current_workspace": current_workspace, "x": 10, "y": 20, "width": 300, "height": 200,
    }


WINDOWS = [
    _window(1, None, wm_class=None),  # GNOME reports no title or class for some windows
    _window(2, "Text Editor", wm_class="gnome-text-editor", focus=True),
    _window(3, "Terminal (~)", wm_class="Gnome-terminal", workspace=1),
]


def _make_window(windows=WINDOWS):
    """A Window on a real GnomeExtensionWindowInterface, with the extension's D-Bus object mocked."""
    interface = GnomeExtensionWindowInterface.__new__(GnomeExtensionWindowInterface)
    interface.dbus_interface = MagicMock()
    interface.dbus_interface.List.return_value = json.dumps(windows)
    interface.dbus_interface.ScreenSize.return_value = (1920, 1080)
    mediator = MagicMock(windowInterface=interface)
    return Window(mediator), interface.dbus_interface


def test_get_window_list_returns_the_documented_tuples():
    window, _ = _make_window()
    host = socket.gethostname()

    assert window.get_window_list()[1:] == [(2, 0, host, "Text Editor"), (3, 1, host, "Terminal (~)")]
    assert window.get_window_list(filter_desktop=1) == [(3, 1, host, "Terminal (~)")]


def test_window_lookup_and_geometry():
    window, _ = _make_window()

    assert window.get_window_hex("text editor") == 2
    assert window.get_window_geometry("terminal") == (10, 20, 300, 200)
    assert window.get_active_geometry() == (10, 20, 300, 200)
    assert window.get_window_hex("no such window") is None
    assert window.wait_for_exist("Terminal", timeOut=0.1)
    assert window.wait_for_focus("Text", timeOut=0.1)
    assert not window.wait_for_focus("Terminal", timeOut=0.1)


def test_resize_move_keeps_the_values_left_at_their_default():
    window, dbus = _make_window()

    window.resize_move("Terminal", xOrigin=50, height=400)

    dbus.MoveResize.assert_called_once_with(3, 50, 20, 300, 400)


def test_center_window():
    window, dbus = _make_window()

    window.center_window(win_width=800, win_height=600)

    dbus.MoveResize.assert_called_once_with(2, 560, 240, 800, 600)


def test_move_to_desktop():
    window, dbus = _make_window()

    window.move_to_desktop("Text", 2)

    dbus.MoveToWorkspace.assert_called_once_with(2, 2)


def test_activate_brings_the_window_to_the_current_workspace():
    window, dbus = _make_window()

    window.activate("Terminal")

    dbus.MoveToWorkspace.assert_called_once_with(3, 0)
    dbus.Activate.assert_called_once_with(3)


def test_activate_with_switch_desktop_leaves_the_window_where_it_is():
    window, dbus = _make_window()

    window.activate("Gnome-terminal", switchDesktop=True, matchClass=True)

    dbus.MoveToWorkspace.assert_not_called()
    dbus.Activate.assert_called_once_with(3)


def test_activate_works_with_an_extension_that_does_not_report_the_current_workspace():
    windows = [{key: value for key, value in item.items() if key != "current_workspace"} for item in WINDOWS]
    window, dbus = _make_window(windows)

    window.activate("Terminal")

    dbus.MoveToWorkspace.assert_not_called()
    dbus.Activate.assert_called_once_with(3)


def test_close_by_window_id():
    window, dbus = _make_window()

    window.close(3, by_hex=True)

    dbus.Close.assert_called_once_with(3)


@pytest.mark.parametrize("call", [
    lambda window: window.switch_desktop(1),
    lambda window: window.set_property("Text", "add", "above"),
])
def test_methods_needing_a_newer_extension_are_not_implemented(call):
    window, _ = _make_window()

    with pytest.raises(NotImplementedError):
        call(window)
