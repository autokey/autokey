"""
Restoring a held modifier after an expansion (#1252) without bringing back stuck
keys (#1226).
"""
import unittest.mock

import pytest
from hamcrest import assert_that, is_
from Xlib import X

import autokey.interface
import autokey.x11_key_state
from autokey.interface import XInterfaceBase
from autokey.model.key import Key

KEYCODES = {Key.LEFTALT: 64, Key.LEFTSHIFT: 50, Key.LEFTCONTROL: 37, Key.RIGHTCONTROL: 105}
PRESS, RELEASE = X.KeyPress, X.KeyRelease


@pytest.mark.parametrize("keycode, expected", [(64, True), (65, False)])
def test_key_is_down_skips_other_classes(keycode, expected):
    button_class = bytes([1, 36]) + bytes(34)
    bitmap = bytearray(32)
    bitmap[8] = 1
    key_class = bytes([0, 36, 248, 0]) + bytes(bitmap)

    assert_that(autokey.x11_key_state.key_is_down(button_class + key_class, 2, keycode), is_(expected))


def restore(modifiers, held):
    """
    Run restore_modifiers() and return the XTEST events. held maps a keycode to the
    successive answers to "is it physically held?", the last of which repeats.
    """
    def is_held(_display, keycode):
        answers = held.get(keycode, [False])
        return answers.pop(0) if len(answers) > 1 else answers[0]

    interface = unittest.mock.MagicMock()
    interface._XInterfaceBase__restored_keycodes = set()
    interface._XInterfaceBase__lookupKeyCode = KEYCODES.get
    for name in ("_XInterfaceBase__release_if_let_go", "_XInterfaceBase__tap_control"):
        method = getattr(XInterfaceBase, name)
        setattr(interface, name, method.__get__(interface))

    with unittest.mock.patch.object(autokey.interface.x11_key_state, "is_physically_held", is_held), \
            unittest.mock.patch.object(autokey.interface.xtest, "fake_input") as fake_input:
        XInterfaceBase.restore_modifiers.__wrapped__(interface, modifiers)
    return [call.args[1:] for call in fake_input.call_args_list]


def test_a_modifier_that_was_let_go_is_not_pressed():
    assert_that(restore([Key.LEFTALT], {}), is_([]))


def test_a_held_alt_is_pressed_and_followed_by_a_control_tap():
    assert_that(restore([Key.LEFTALT], {64: [True]}), is_([(PRESS, 64), (PRESS, 37), (RELEASE, 37)]))


def test_no_control_tap_while_the_user_holds_control():
    assert_that(restore([Key.LEFTALT], {64: [True], 105: [True]}), is_([(PRESS, 64)]))


def test_a_held_shift_needs_no_control_tap():
    assert_that(restore([Key.LEFTSHIFT], {50: [True]}), is_([(PRESS, 50)]))


def test_a_modifier_let_go_during_the_press_is_released_again():
    assert_that(restore([Key.LEFTALT], {64: [True, False]}), is_([(PRESS, 64), (RELEASE, 64)]))
