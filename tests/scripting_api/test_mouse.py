"""
Tests for the mouse scripting API when the desktop does not report the pointer location (issue #1347).
"""

from unittest.mock import MagicMock

import pytest

from autokey.model.button import Button
from autokey.scripting.mouse import Mouse


def _make_mouse(location):
    mouse = Mouse(MagicMock())
    mouse.interface.mouse_location.return_value = location
    return mouse


@pytest.mark.parametrize("method, interface_method", [
    ("press_button", "mouse_press"),
    ("release_button", "mouse_release"),
])
@pytest.mark.parametrize("location, coordinates", [
    ([12, 34], (12, 34)),
    (None, (None, None)),
])
def test_press_and_release_work_with_or_without_a_location(method, interface_method, location, coordinates):
    mouse = _make_mouse(location)

    getattr(mouse, method)(Button.LEFT)

    getattr(mouse.interface, interface_method).assert_called_once_with(*coordinates, Button.LEFT)


def test_select_area_raises_before_acting_when_it_cannot_restore_the_pointer():
    mouse = _make_mouse(None)

    with pytest.raises(RuntimeError, match="Mouse location unavailable"):
        mouse.select_area(1, 2, 3, 4, Button.LEFT)

    mouse.interface.move_cursor.assert_not_called()
    mouse.interface.mouse_press.assert_not_called()


def test_select_area_without_warp_does_not_need_the_starting_location():
    mouse = _make_mouse(None)

    mouse.select_area(1, 2, 3, 4, Button.LEFT, warp=False)

    mouse.interface.mouse_location.assert_not_called()
    mouse.interface.mouse_release.assert_called_once_with(3, 4, Button.LEFT)
