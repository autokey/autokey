# Copyright (C) 2018 Thomas Hess <thomas.hess@udo.edu>

# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

import typing

import pytest
import unittest
from hamcrest import *

import autokey.iomediator.constants as iomediator_constants
from autokey.iomediator.iomediator import IoMediator
import autokey.model.key
import autokey.common
from autokey.model.phrase import SendMode
from unittest.mock import MagicMock

from autokey.model.key import Key, MODIFIERS
from autokey.model.button import Button


def generate_tests_for_key_split_re():
    """Yields test_input_str, expected_split_list"""
    # Values taken from original test code
    yield "<ctrl>+y", ["", "<ctrl>+", "y"]
    yield "asdf <ctrl>+y asdf ", ["asdf ", "<ctrl>+", "y asdf "]
    yield "<table><ctrl>+y</table>", ["", "<table>", "", "<ctrl>+", "y", "</table>", ""]
    yield "<!<alt_gr>+8CDATA<alt_gr>+8", ["<!", "<alt_gr>+", "8CDATA", "<alt_gr>+", "8"]
    yield "<ctrl>y", ["", "<ctrl>", "y"]
    yield "Test<tab>More text", ["Test", "<tab>", "More text"]


@pytest.mark.parametrize("input_string, expected_split", list(generate_tests_for_key_split_re()))
def test_key_split_re(input_string: str, expected_split: typing.List[str]):
    assert_that(
        autokey.model.key.KEY_SPLIT_RE.split(input_string),
        has_items(*expected_split)
    )


class MockInterface():
    def __init__(self):
        self.received = []
        self.modifiers = []

    def get_result(self):
        return "|".join(self.received)
    def get_modifiers(self):
        return self.modifiers

    def send_modified_key(self, string, mods):
        self.received.append("+".join(mods))
        self.modifiers.append(mods)
        self.received.append(string)

    def send_key(self, key):
        self.received.append(key)

    def send_string(self, s):
        self.received.append(s)





@pytest.mark.parametrize("inpt, failmsg", [
    ["hello this string is a test", "iomediator doesn't send a normal string properly"],
    ["", "iomediator doesn't send a blank string properly"],
    ["---", "iomediator doesn't send all dashes properly"],
    ["- -", "iomediator doesn't send this properly"],
])
def test_send_string(inpt: str, failmsg):
    interface = unittest.mock.Mock(wraps=MockInterface())
    IoMediator._send_string(inpt, interface)
    assert_that(
        interface.get_result(),
        is_(equal_to(inpt)),
        failmsg
    )


@pytest.mark.parametrize("inpt, result, mods, failmsg", [
    ["i want <ctrl>+a", "i want |<ctrl>|a", [["<ctrl>"]], "iomediator doesn't send a modified string properly"],
    ["i want <ctrl>+a and <alt>+<super>+t", "i want |<ctrl>|a| and |<alt>+<super>|t", [["<ctrl>"], ["<alt>", "<super>"]], "iomediator doesn't send a modified string properly"],
])
def test_send_string_modified(inpt: str, result: typing.List[str], mods: typing.List[str], failmsg):
    interface = unittest.mock.Mock(wraps=MockInterface())
    IoMediator._send_string(inpt, interface)
    assert_that(
        interface.get_result(),
        is_(equal_to(result)),
        failmsg
    )
    assert_that(
        interface.get_modifiers(),
        is_(equal_to(mods)),
        failmsg
    )


@pytest.mark.parametrize("ui_type", ["QT", "GTK"])
def test_send_string_clipboard_marshals_onto_toolkit_main_thread(ui_type):
    """
    Regression test for a bug where GTK's clipboard-paste path was called
    directly on a background thread instead of being marshaled onto the
    GTK main thread via exec_in_main() -- unlike Qt, which already did
    this correctly. On a real GNOME Wayland session this caused an
    indefinite hang, because GTK's Wayland clipboard backend requires its
    synchronous calls (e.g. Gtk.Clipboard.wait_for_text()) to happen on
    the thread running the GLib main loop. Both toolkits must route
    through exec_in_main(); only "headless" (no toolkit main loop to
    marshal onto) may call directly.
    """
    original_ui_type = autokey.common.USED_UI_TYPE
    autokey.common.USED_UI_TYPE = ui_type
    try:
        mediator = IoMediator.__new__(IoMediator)
        mediator.app = unittest.mock.Mock()
        mediator.send_string_clipboard("some text", SendMode.CB_CTRL_V)
        mediator.app.exec_in_main.assert_called_once()
    finally:
        autokey.common.USED_UI_TYPE = original_ui_type


def test_send_string_clipboard_headless_calls_directly():
    """headless has no toolkit main loop, so it must not use exec_in_main()."""
    original_ui_type = autokey.common.USED_UI_TYPE
    autokey.common.USED_UI_TYPE = "headless"
    try:
        mediator = IoMediator.__new__(IoMediator)
        mediator.app = unittest.mock.Mock()
        mediator.clipboard = unittest.mock.Mock(text="")
        mediator.interface = unittest.mock.Mock()
        with unittest.mock.patch.object(IoMediator, "send_string"), \
             unittest.mock.patch.object(IoMediator, "_wait_responsively"):
            mediator.send_string_clipboard("some text", SendMode.CB_CTRL_V)
        mediator.app.exec_in_main.assert_not_called()
    finally:
        autokey.common.USED_UI_TYPE = original_ui_type


def test_clear_modifiers_releases_via_xtest_not_xsendevent():
    """
    Held modifiers must be released through IoMediator.release_key(), which routes
    to interface.fake_keyup() and XTEST.

    interface.release_key() sends an XSendEvent instead. That is delivered to a
    client but never enters the server's input pipeline, so the server's key state
    and XKB modifier state are untouched: the modifier the user is physically
    holding is not cleared, and every character of the expansion arrives with it
    still applied. That was the behaviour in 0.96.0; 2ad54f5 fixed it here without
    a test, so nothing currently stops it regressing.
    """
    mediator = MagicMock()
    mediator.releasedModifiers = []
    mediator.modifiers = {Key.CONTROL: True, Key.HYPER: True, Key.SHIFT: False}

    IoMediator._clear_modifiers(mediator)

    assert_that(mediator.releasedModifiers, contains_inanyorder(Key.CONTROL, Key.HYPER))
    assert_that(mediator.release_key.call_count, is_(2))
    mediator.interface.release_key.assert_not_called()


def test_capslock_and_numlock_are_not_cleared():
    mediator = MagicMock()
    mediator.releasedModifiers = []
    mediator.modifiers = {Key.CAPSLOCK: True, Key.NUMLOCK: True, Key.CONTROL: True}

    IoMediator._clear_modifiers(mediator)

    assert_that(mediator.releasedModifiers, is_([Key.CONTROL]))


def test_modifier_keysyms_resolve_to_the_left_hand_variant():
    """
    XK_TO_AK_MAP maps both variants of each modifier onto a single Key, so simply
    inverting it keeps whichever came last -- the right-hand one. Releasing Hyper_R
    does not clear a Hyper_L the user is holding, so the explicit overrides below
    the inversion are load-bearing, not cosmetic.
    """
    from Xlib import XK
    from autokey.interface import AK_TO_XK_MAP

    assert_that(AK_TO_XK_MAP[Key.SHIFT], is_(XK.XK_Shift_L))
    assert_that(AK_TO_XK_MAP[Key.CONTROL], is_(XK.XK_Control_L))
    assert_that(AK_TO_XK_MAP[Key.ALT], is_(XK.XK_Alt_L))
    assert_that(AK_TO_XK_MAP[Key.SUPER], is_(XK.XK_Super_L))
    assert_that(AK_TO_XK_MAP[Key.HYPER], is_(XK.XK_Hyper_L))
    assert_that(AK_TO_XK_MAP[Key.META], is_(XK.XK_Meta_L))
def test_send_string_selection_restore_uses_wait_responsively():
    """
    Regression test: _send_string_selection() (SendMode.SELECTION,
    middle-click paste) runs inside a callback dispatched via
    exec_in_main() on the toolkit's main thread, same as the clipboard
    path above. Its restore step previously called a plain time.sleep(1)
    instead of _wait_responsively(1), which blocks that same main loop
    for the whole second -- including its ability to answer the X
    SelectionRequest that the middle-click it just sent is expected to
    trigger. That request then only gets serviced once the callback
    returns, by which point the selection has already been restored to
    the backup value, so the pasting application receives the backup
    content instead of the intended string. Confirmed live on a real X11
    session: middle-click paste always pasted empty/stale content until
    fixed. _wait_responsively() pumps the toolkit's event loop instead of
    blocking it, matching the fix already applied to the clipboard path's
    __restore_clipboard_text().
    """
    mediator = IoMediator.__new__(IoMediator)
    mediator.clipboard = unittest.mock.Mock(selection="backup text")
    mediator.interface = unittest.mock.Mock(mouse_location=lambda: (1, 2))
    with unittest.mock.patch.object(IoMediator, "_wait_responsively") as wait_responsively, \
         unittest.mock.patch("autokey.iomediator.iomediator.time.sleep") as sleep:
        mediator._send_string_selection("some text")
    wait_responsively.assert_called_once_with(1)
    sleep.assert_not_called()


def test_send_string_selection_clicks_synchronously_not_via_the_queue():
    """
    Regression test: _send_string_selection() previously called the
    queued send_mouse_click() (@queue_method-decorated on both the X11
    and uinput interfaces). That decorator only enqueues the call and
    returns immediately -- the click itself only runs once the CURRENT
    __eventLoop iteration returns control to queue.get(). But
    _send_string_selection() itself runs synchronously on that same
    __eventLoop thread (invoked from handle_keypress()'s processing of
    the hotkey that triggered this phrase), so the enqueued click could
    never actually fire before this method's own call chain returned --
    by which point __restore_clipboard_selection() below had already
    overwritten the selection back to its backup value. Confirmed live
    (AcreetionOS/XLibre, real X11 session): the paste always delivered
    the backup content instead of the intended string, no matter how
    long a delay was inserted before the restore, since the enqueued
    task was never given a chance to run at all. Fixed by calling the
    non-queued path (_click_at_pointer_now()) instead, mirroring the
    existing move_cursor()/_move_cursor_now() split in
    uinput_interface.py for the identical reason.
    """
    mediator = IoMediator.__new__(IoMediator)
    mediator.clipboard = unittest.mock.Mock(selection="backup text")
    mediator.interface = unittest.mock.Mock(mouse_location=lambda: (1, 2))
    with unittest.mock.patch.object(IoMediator, "_wait_responsively"):
        mediator._send_string_selection("some text")
    mediator.interface._click_at_pointer_now.assert_called_once_with(Button.MIDDLE)
    mediator.interface.send_mouse_click.assert_not_called()


def test_send_string_selection_on_uinput_never_asks_for_the_mouse_location(monkeypatch):
    """
    Issue #1352: this runs on the UI's main thread, where KWin's reply cannot
    arrive, so the paste must not depend on any answer from the desktop.
    """
    from autokey import uinput_interface

    interface = uinput_interface.UInputInterface.__new__(uinput_interface.UInputInterface)
    interface.btn_map = {Button.MIDDLE: (274, 0x90003)}
    interface.ui = MagicMock()
    interface.syn_raw = MagicMock()
    interface.mediator = MagicMock()
    interface.mouse_location = MagicMock(side_effect=AssertionError("must not be called"))
    monkeypatch.setattr(uinput_interface.time, "sleep", lambda seconds: None)
    mediator = IoMediator.__new__(IoMediator)
    mediator.clipboard = unittest.mock.Mock(selection="backup text")
    mediator.interface = interface

    with unittest.mock.patch.object(IoMediator, "_wait_responsively"):
        mediator._send_string_selection("some text")

    assert not interface.mediator.windowInterface.method_calls
    events = [c.args[1:] for c in interface.ui.write.call_args_list if c.args[1] == 274]
    assert events == [(274, 1), (274, 0)]
    assert mediator.clipboard.selection == "backup text"


def test_x11_click_at_pointer_clicks_at_the_pointer_location():
    from autokey.interface import XInterfaceBase

    interface = unittest.mock.Mock(mouse_location=lambda: [12, 34])

    XInterfaceBase._click_at_pointer_now(interface, Button.MIDDLE)

    interface._send_mouse_click_now.assert_called_once_with(12, 34, Button.MIDDLE, False)


def test_reapply_modifiers_does_not_press_released_modifiers():
    """
    Regression test for #1226: _reapply_modifiers() must not press anything.

    press_key() is a real XTEST press. If the user let go of the modifier while
    the expansion was typing, re-pressing it leaves it down with no physical
    release to follow, and the keyboard stays in shift or control until the user
    clears it by hand.
    """
    mediator = unittest.mock.MagicMock()
    mediator.releasedModifiers = [autokey.model.key.Key.CONTROL, autokey.model.key.Key.HYPER]

    IoMediator._reapply_modifiers(mediator)

    mediator.press_key.assert_not_called()
    mediator.interface.press_key.assert_not_called()
    mediator.interface.fake_keydown.assert_not_called()
    assert_that(mediator.releasedModifiers, is_([]))


@pytest.mark.parametrize("string, types_characters", [
    # Special keys and explicit combinations type nothing.
    ["<ctrl>+<np_page_up>", False],
    ["<ctrl>+<shift>+<f5>", False],
    ["<ctrl>+v", False],
    ["<enter>", False],
    ["<ctrl>+c<ctrl>+v", False],
    # Anything with literal text does.
    ["2026-09-18", True],
    ["hello <ctrl>+a there", True],
    ["<ctrl>+ab", True],
    ["<enter>x", True],
])
def test_types_characters(string, types_characters):
    assert_that(IoMediator._types_characters(string), is_(types_characters))


@pytest.mark.parametrize("string, clears", [
    ["<ctrl>+<np_page_up>", False],
    ["hello", True],
])
def test_send_string_clears_held_modifiers_only_for_text(string, clears):
    """
    Regression test for #1229: releasing a modifier the user is holding just
    before a synthetic key combination makes applications drop or delay that key,
    and a string that types nothing has no text for the modifier to corrupt.
    """
    mediator = unittest.mock.MagicMock()
    mediator.interface.held_modifiers_apply_to_sent_keys = False

    IoMediator.send_string(mediator, string)

    assert_that(mediator._clear_modifiers.called, is_(clears))


@pytest.mark.parametrize("string", ["<ctrl>+<np_page_up>", "<home><enter><down>", "hello"])
def test_send_string_clears_held_modifiers_where_they_apply_to_sent_keys(string):
    mediator = unittest.mock.MagicMock()
    mediator.interface.held_modifiers_apply_to_sent_keys = True

    IoMediator.send_string(mediator, string)

    mediator._clear_modifiers.assert_called_once_with()


def test_only_the_uinput_interface_applies_held_modifiers_to_sent_keys():
    from autokey.interface import AtSpiInterface, XRecordInterface
    from autokey.uinput_interface import UInputInterface

    assert UInputInterface.held_modifiers_apply_to_sent_keys
    assert not XRecordInterface.held_modifiers_apply_to_sent_keys
    assert not AtSpiInterface.held_modifiers_apply_to_sent_keys


def test_held_modifier_is_released_before_a_special_key_on_uinput():
    """
    Issue #1276: on Wayland a hotkey's held <alt> turned <home> into <alt>+<home>.
    """
    from autokey import uinput_interface
    from autokey.uinput_interface import UInputInterface

    #  The module's own ecodes: another test module replaces evdev in sys.modules.
    e = uinput_interface.e
    interface = UInputInterface.__new__(UInputInterface)
    interface.ui = MagicMock()
    interface.syn_raw = MagicMock()
    interface.inv_map = {"KEY_LEFTALT": e.KEY_LEFTALT, "KEY_HOME": e.KEY_HOME}
    mediator = IoMediator.__new__(IoMediator)
    mediator.interface = interface
    mediator.modifiers = {key: False for key in MODIFIERS}
    mediator.modifiers[Key.LEFTALT] = True
    pending = UInputInterface.queue
    while not pending.empty():
        pending.get_nowait()

    mediator.send_string("<home>")
    while not pending.empty():
        method, args = pending.get_nowait()
        method(*args)

    events = [c.args[1:] for c in interface.ui.write.call_args_list if c.args[0] == e.EV_KEY]
    assert events == [(e.KEY_LEFTALT, 0), (e.KEY_HOME, 1), (e.KEY_HOME, 0)]


# ---------------------------------------------------------------------------
# Issue #1334: the interfaces report Key.LEFTSHIFT / Key.RIGHTSHIFT, never the
# universal Key.SHIFT, so shifted characters (e.g. the "!" in "cl!") were
# looked up unshifted and abbreviations containing them never matched.
# ---------------------------------------------------------------------------

import queue as _queue


def _run_one_keypress(modifier_state):
    """Feed one key code through IoMediator.run() and return the 'shifted' flag passed to lookup_string()."""
    mediator = MagicMock()
    mediator.queue = _queue.Queue()
    mediator.modifiers = {key: False for key in MODIFIERS}
    mediator.modifiers.update(modifier_state)
    mediator._get_modifiers_on.return_value = []
    mediator._keypress_targets.return_value = []
    mediator.queue.put((10, "window"))
    mediator.queue.put((None, None))

    IoMediator.run(mediator)

    # First lookup_string() call is the shifted one; the second is the "raw key" lookup.
    return mediator.interface.lookup_string.call_args_list[0][0][1]


@pytest.mark.parametrize("shift_key", [Key.LEFTSHIFT, Key.RIGHTSHIFT, Key.SHIFT])
def test_either_shift_key_shifts_the_looked_up_character(shift_key):
    assert_that(_run_one_keypress({shift_key: True}), is_(True))


def test_no_shift_key_leaves_the_character_unshifted():
    assert_that(_run_one_keypress({}), is_(False))


def test_capslock_and_shift_cancel_out():
    assert_that(_run_one_keypress({Key.CAPSLOCK: True, Key.LEFTSHIFT: True}), is_(False))


def test_capslock_alone_shifts():
    assert_that(_run_one_keypress({Key.CAPSLOCK: True}), is_(True))


def _shutdown_mediator(window_interface):
    mediator = IoMediator.__new__(IoMediator)
    mediator.interface = MagicMock()
    mediator.windowInterface = window_interface
    mediator.queue = MagicMock()
    mediator.join = MagicMock()
    return mediator


def test_shutdown_cancels_the_window_interface():
    # The KDE window interface runs a non-daemon DBus thread that keeps the process (and the grabbed
    # keyboards under Wayland) alive unless it is stopped (#1338).
    window_interface = MagicMock()
    mediator = _shutdown_mediator(window_interface)

    mediator.shutdown()

    mediator.interface.cancel.assert_called_once_with()
    window_interface.cancel.assert_called_once_with()


def test_shutdown_tolerates_a_window_interface_without_cancel():
    mediator = _shutdown_mediator(object())
    mediator.shutdown()
    mediator.join.assert_called_once_with()


def test_shutdown_completes_when_the_window_interface_cancel_fails():
    window_interface = MagicMock()
    window_interface.cancel.side_effect = RuntimeError("boom")
    mediator = _shutdown_mediator(window_interface)

    mediator.shutdown()

    mediator.join.assert_called_once_with()


@pytest.mark.parametrize("held, expected", [
    # Meta must not be released on its own, or the desktop opens its launcher.
    (["LEFTMETA"], [("KEY_LEFTCTRL", 1), ("KEY_LEFTCTRL", 0), ("KEY_LEFTMETA", 0)]),
    (["RIGHTMETA"], [("KEY_LEFTCTRL", 1), ("KEY_LEFTCTRL", 0), ("KEY_RIGHTMETA", 0)]),
    (["LEFTALT"], [("KEY_LEFTALT", 0)]),
    ([], []),
])
def test_uinput_taps_ctrl_before_releasing_a_held_meta_key(held, expected):
    from autokey import uinput_interface
    from autokey.uinput_interface import UInputInterface

    e = uinput_interface.e
    names = ("KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_LEFTMETA", "KEY_RIGHTMETA")
    interface = UInputInterface.__new__(UInputInterface)
    interface.ui = MagicMock()
    interface.syn_raw = MagicMock()
    interface.inv_map = {name: getattr(e, name) for name in names}
    mediator = IoMediator.__new__(IoMediator)
    mediator.interface = interface
    mediator.modifiers = {key: False for key in MODIFIERS}
    for name in held:
        mediator.modifiers[getattr(Key, name)] = True
    pending = UInputInterface.queue
    while not pending.empty():
        pending.get_nowait()

    mediator._clear_modifiers()
    while not pending.empty():
        method, args = pending.get_nowait()
        method(*args)

    events = [c.args[1:] for c in interface.ui.write.call_args_list if c.args[0] == e.EV_KEY]
    assert events == [(getattr(e, name), value) for name, value in expected]


@pytest.mark.parametrize("released, restored", [
    [[], False],
    [[autokey.model.key.Key.LEFTALT], True],
])
def test_reapply_modifiers_leaves_the_decision_to_the_interface(released, restored):
    mediator = unittest.mock.MagicMock()
    mediator.releasedModifiers = list(released)

    IoMediator._reapply_modifiers(mediator)

    assert_that(mediator.interface.restore_modifiers.called, is_(restored))
