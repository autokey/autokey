"""
Unit tests for uinput_interface.py's mouse click handling.
"""

import re
from unittest.mock import MagicMock, patch

from evdev import AbsInfo
from evdev import ecodes as e

from autokey import uinput_interface
from autokey.model.button import Button


def _make_interface():
    interface = uinput_interface.UInputInterface.__new__(uinput_interface.UInputInterface)
    interface.btn_map = {Button.LEFT: (272, 0x90001)}
    interface.ui = MagicMock()
    interface._move_cursor_now = MagicMock()
    interface.syn_raw = MagicMock()
    return interface


def test_send_mouse_click_settles_between_move_press_and_release(monkeypatch):
    """
    A button-down immediately followed by button-up, with no settling time
    after the cursor move or between the two, was confirmed to be silently
    dropped (not registered as a click at all) by a real GNOME Wayland
    session. There must be a delay both after the move and between press
    and release.
    """
    interface = _make_interface()

    events = []
    interface.ui.write.side_effect = lambda *args: events.append(("write", args))
    interface.syn_raw.side_effect = lambda: events.append(("syn_raw",))
    monkeypatch.setattr(uinput_interface.time, "sleep", lambda seconds: events.append(("sleep", seconds)))

    uinput_interface.UInputInterface.send_mouse_click.__wrapped__(
        interface, 10, 20, Button.LEFT, False
    )

    interface._move_cursor_now.assert_called_once_with(10, 20, False)

    event_types = [event[0] for event in events]
    assert event_types.count("sleep") == 2
    assert event_types.count("syn_raw") == 2

    # A sleep must occur before the first syn_raw (settling after the move
    # and/or before the button-down), and another sleep must occur between
    # the two syn_raw calls (between button-down and button-up).
    first_syn_index = event_types.index("syn_raw")
    assert "sleep" in event_types[:first_syn_index]

    second_syn_index = event_types.index("syn_raw", first_syn_index + 1)
    assert "sleep" in event_types[first_syn_index + 1:second_syn_index]


def test_send_mouse_click_does_not_call_queued_move_cursor():
    """
    move_cursor() is @queue_method-decorated: calling it from inside an
    already-dequeued method (like send_mouse_click, which runs on the
    queue's worker thread) doesn't block for the move -- it just
    re-enqueues a new task and returns immediately. That silently broke
    click positioning (the click fired at the cursor's stale, pre-move
    position; the real move only happened afterward, too late).
    send_mouse_click() must call the non-queued _move_cursor_now()
    directly so the move actually completes first.
    """
    interface = _make_interface()
    interface.move_cursor = MagicMock()

    uinput_interface.UInputInterface.send_mouse_click.__wrapped__(
        interface, 10, 20, Button.LEFT, False
    )

    interface.move_cursor.assert_not_called()
    interface._move_cursor_now.assert_called_once_with(10, 20, False)


def test_mouse_press_and_release_do_not_call_queued_move_cursor():
    interface = _make_interface()
    interface.move_cursor = MagicMock()

    uinput_interface.UInputInterface.mouse_press.__wrapped__(interface, 10, 20, Button.LEFT)
    uinput_interface.UInputInterface.mouse_release.__wrapped__(interface, 10, 20, Button.LEFT)

    interface.move_cursor.assert_not_called()
    assert interface._move_cursor_now.call_count == 2
    interface._move_cursor_now.assert_any_call(10, 20)


def test_mouse_press_and_release_settle_before_writing(monkeypatch):
    """
    mouse_press()/mouse_release() are typically called back-to-back with a
    real move_cursor() task in between (e.g. from Mouse.select_area()),
    with no other delay separating them on the queue's worker thread. A
    button event written the instant the cursor arrives, with zero
    elapsed time, was confirmed to be silently dropped by a real GNOME
    Wayland session (the same failure mode as send_mouse_click()).
    """
    interface = _make_interface()

    for method in (uinput_interface.UInputInterface.mouse_press, uinput_interface.UInputInterface.mouse_release):
        events = []
        interface.ui.write.side_effect = lambda *args: events.append(("write", args))
        interface.syn_raw.side_effect = lambda: events.append(("syn_raw",))
        monkeypatch.setattr(uinput_interface.time, "sleep", lambda seconds: events.append(("sleep", seconds)))

        method.__wrapped__(interface, 10, 20, Button.LEFT)

        assert events[0] == ("sleep", 0.2)
        assert events[-1] == ("syn_raw",)


def test_translate_to_evdev_maps_side_and_extra_buttons():
    """
    BTN_SIDE/BTN_EXTRA were missing from inv_btn_map (only LEFT/RIGHT/MIDDLE
    were present), so a Side or Extra mouse button release fell through to
    the keyboard key-release path and raised an uncaught KeyError inside
    translate_to_evdev(), logged (and swallowed) on every press -- confirmed
    live on a real KDE Wayland session with a physical 5-button mouse.
    """
    interface = uinput_interface.UInputInterface.__new__(uinput_interface.UInputInterface)
    interface.inv_btn_map = uinput_interface.UInputInterface.inv_btn_map

    assert interface.translate_to_evdev("BTN_SIDE") == (Button.BACKWARD, False)
    assert interface.translate_to_evdev("BTN_EXTRA") == (Button.FORWARD, False)


def test_btn_map_and_inv_btn_map_cover_the_same_buttons():
    """inv_btn_map (evdev name -> Button) and btn_map (Button -> evdev code) must agree on which buttons are supported, or one direction silently drops a button the other claims to handle."""
    assert set(uinput_interface.UInputInterface.inv_btn_map.values()) == set(
        uinput_interface.UInputInterface.btn_map.keys()
    )


def _fake_device(capabilities):
    dev = MagicMock()
    dev.capabilities.return_value = capabilities
    return dev


def test_merge_uinput_capabilities_fixes_zero_abs_resolution():
    """
    A grabbed device (e.g. a VM's guest-integration mouse) with an
    ABS_X/ABS_Y resolution of 0 makes libinput reject the resulting
    combined device outright ("libinput bug: missing tablet
    capabilities: resolution"). evdev.UInput.from_device() copies that
    zero verbatim; the merge must not.
    """
    zero_res = AbsInfo(value=0, min=0, max=65535, fuzz=0, flat=0, resolution=0)
    device = _fake_device({
        e.EV_KEY: [e.KEY_A],
        e.EV_ABS: [(e.ABS_X, zero_res), (e.ABS_Y, zero_res)],
    })

    with patch.object(uinput_interface.evdev, "InputDevice", return_value=device), \
         patch.object(uinput_interface.evdev, "UInput") as mock_uinput:
        uinput_interface._merge_uinput_capabilities(["/dev/input/eventX"], "autokey mouse and keyboard")

    merged = mock_uinput.call_args.kwargs["events"]
    for code, absinfo in merged[e.EV_ABS]:
        assert absinfo.resolution != 0


def test_merge_uinput_capabilities_drops_digitizer_button_codes():
    """
    Digitizer/stylus button codes (BTN_TOOL_PEN, BTN_STYLUS, BTN_TOUCH...)
    combined with ABS axes make libinput classify the merged device as a
    graphics tablet, routing its EV_KEY events through the tablet input
    path instead of the normal keyboard path -- so real key presses never
    reach any window even once the zero-resolution issue is fixed. AutoKey
    has no legitimate use for these codes, so the merge must drop them.
    """
    device = _fake_device({
        e.EV_KEY: [e.KEY_A, e.BTN_LEFT, e.BTN_TOOL_PEN, e.BTN_STYLUS, e.BTN_TOUCH],
    })

    with patch.object(uinput_interface.evdev, "InputDevice", return_value=device), \
         patch.object(uinput_interface.evdev, "UInput") as mock_uinput:
        uinput_interface._merge_uinput_capabilities(["/dev/input/eventX"], "autokey mouse and keyboard")

    merged_keys = mock_uinput.call_args.kwargs["events"][e.EV_KEY]
    assert merged_keys == {e.KEY_A, e.BTN_LEFT}


def test_merge_uinput_capabilities_filters_syn_and_ff():
    """evdev.UInput.from_device() also excludes EV_SYN/EV_FF; the merge must too."""
    device = _fake_device({
        e.EV_KEY: [e.KEY_A],
        e.EV_SYN: [0],
        e.EV_FF: [0],
    })

    with patch.object(uinput_interface.evdev, "InputDevice", return_value=device), \
         patch.object(uinput_interface.evdev, "UInput") as mock_uinput:
        uinput_interface._merge_uinput_capabilities(["/dev/input/eventX"], "autokey mouse and keyboard")

    merged = mock_uinput.call_args.kwargs["events"]
    assert e.EV_SYN not in merged
    assert e.EV_FF not in merged


def _letter_keycodes(count):
    """The first `count` letter keycodes, in a-z order, for boundary tests."""
    import string
    return [getattr(e, "KEY_" + ch) for ch in string.ascii_uppercase[:count]]


def test_is_keyboard_by_capabilities_detects_full_letter_set():
    """A real keyboard reporting all 26 letters must be detected (issue #1003)."""
    device = _fake_device({e.EV_KEY: _letter_keycodes(26)})
    assert uinput_interface._is_keyboard_by_capabilities(device) is True


def test_is_keyboard_by_capabilities_at_threshold_boundary():
    """
    Exactly the threshold count of letters must pass, one fewer must not --
    pins the boundary so a future edit to the threshold is a visible,
    deliberate change rather than an accidental off-by-one.
    """
    at_threshold = _fake_device({e.EV_KEY: _letter_keycodes(uinput_interface._KEYBOARD_LETTER_THRESHOLD)})
    below_threshold = _fake_device({e.EV_KEY: _letter_keycodes(uinput_interface._KEYBOARD_LETTER_THRESHOLD - 1)})

    assert uinput_interface._is_keyboard_by_capabilities(at_threshold) is True
    assert uinput_interface._is_keyboard_by_capabilities(below_threshold) is False


def test_is_keyboard_by_capabilities_rejects_media_remote():
    """
    A device with only a handful of buttons (e.g. a media remote or a
    volume-knob accessory) must not be misclassified as a full keyboard.
    """
    device = _fake_device({e.EV_KEY: [e.KEY_VOLUMEUP, e.KEY_VOLUMEDOWN, e.KEY_MUTE, e.KEY_PLAYPAUSE]})
    assert uinput_interface._is_keyboard_by_capabilities(device) is False


def test_is_keyboard_by_capabilities_handles_device_with_no_ev_key():
    """A device that reports no EV_KEY capability at all (e.g. a pure pointer) must not match."""
    device = _fake_device({e.EV_REL: [e.REL_X, e.REL_Y]})
    assert uinput_interface._is_keyboard_by_capabilities(device) is False


def test_is_mouse_by_capabilities_detects_real_mouse():
    """A real mouse reporting BTN_LEFT plus relative X/Y motion must be detected (issue #1003)."""
    device = _fake_device({
        e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
        e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL],
    })
    assert uinput_interface._is_mouse_by_capabilities(device) is True


def test_is_mouse_by_capabilities_rejects_touchpad():
    """
    A touchpad reports absolute positioning (EV_ABS), not relative motion --
    this must stay unmatched, the same scope as the existing name-based
    mouse check (which also never matched touchpads).
    """
    abs_info = AbsInfo(value=0, min=0, max=1000, fuzz=0, flat=0, resolution=1)
    device = _fake_device({
        e.EV_KEY: [e.BTN_LEFT, e.BTN_TOOL_FINGER],
        e.EV_ABS: [(e.ABS_X, abs_info), (e.ABS_Y, abs_info)],
    })
    assert uinput_interface._is_mouse_by_capabilities(device) is False


def test_is_mouse_by_capabilities_rejects_relative_device_without_click_button():
    """A relative-motion device with no left-click button (e.g. a scroll-only widget) must not match."""
    device = _fake_device({e.EV_REL: [e.REL_X, e.REL_Y]})
    assert uinput_interface._is_mouse_by_capabilities(device) is False


class _StubItem:
    """A hotkey-bearing item as __isAutoKeyHotkey() actually reads it."""

    def __init__(self, hot_key, modifiers, regex=None, is_inverted=False):
        self.hotKey = hot_key
        self.modifiers = modifiers
        self.windowInfoRegex = re.compile(regex) if regex is not None else None
        self.isInverted = is_inverted


def _make_hotkey_interface(hot_keys, window_title):
    """
    An interface with just enough real state for __isAutoKeyHotkey() to run
    its actual key-translation and window-filter logic unmocked.
    """
    interface = uinput_interface.UInputInterface.__new__(uinput_interface.UInputInterface)
    interface.inv_map = interface._UInputInterface__reverse_mapping(e.keys)
    interface.app = MagicMock()
    interface.app.configManager.hotKeys = hot_keys
    interface.app.configManager.globalHotkeys = []
    interface.mediator = MagicMock()
    interface.mediator.windowInterface.get_window_info.return_value = MagicMock(wm_title=window_title)
    return interface


def _held(*evdev_key_names):
    """A `held` list shaped like __flush_events() builds it: [(anything, code), ...]."""
    return [(None, e.ecodes[name]) for name in evdev_key_names]


class TestIsAutoKeyHotkeyWindowFilter:
    """
    Regression tests for the invert-unaware window-filter check found live-
    testing PR #1223 on Wayland/uinput: an inverted filter's whole point is
    to apply everywhere *except* a regex match, but this check only ever
    asked "does the regex match", so an inverted item was still treated as
    applying in the one window it was meant to exclude. The keystroke got
    blocked there -- with no phrase firing to replace it, since the model's
    own trigger-matching logic (elsewhere) correctly declines to fire --
    while every other, non-excluded window worked fine. Confirmed live via
    the manual VM test in this PR's discussion, on both synthetic and real
    physical keyboard input.
    """

    def test_uninverted_filter_blocks_only_in_the_matching_window(self):
        item = _StubItem("z", ["<ctrl>"], regex="Excluded", is_inverted=False)

        matching = _make_hotkey_interface([item], "Excluded")
        other = _make_hotkey_interface([item], "Other")

        assert matching._UInputInterface__isAutoKeyHotkey(_held("KEY_LEFTCTRL", "KEY_Z")) is True
        assert other._UInputInterface__isAutoKeyHotkey(_held("KEY_LEFTCTRL", "KEY_Z")) is False

    def test_inverted_filter_does_not_block_in_the_excluded_window(self):
        """The exact scenario from #1223: this must NOT block here anymore."""
        item = _StubItem("z", ["<ctrl>"], regex="Excluded", is_inverted=True)

        excluded = _make_hotkey_interface([item], "Excluded")

        assert excluded._UInputInterface__isAutoKeyHotkey(_held("KEY_LEFTCTRL", "KEY_Z")) is False

    def test_inverted_filter_still_blocks_everywhere_else(self):
        item = _StubItem("z", ["<ctrl>"], regex="Excluded", is_inverted=True)

        elsewhere = _make_hotkey_interface([item], "Some Other Window")

        assert elsewhere._UInputInterface__isAutoKeyHotkey(_held("KEY_LEFTCTRL", "KEY_Z")) is True

    def test_no_window_filter_is_unaffected(self):
        item = _StubItem("z", ["<ctrl>"], regex=None, is_inverted=False)

        interface = _make_hotkey_interface([item], "Anything")

        assert interface._UInputInterface__isAutoKeyHotkey(_held("KEY_LEFTCTRL", "KEY_Z")) is True


# ---------------------------------------------------------------------------
# Issue #1333: hotplug handling must never leave AutoKey with a closed output
# device, and a dead output device must not leave the keyboards grabbed.
# ---------------------------------------------------------------------------

import threading


class _FakeUI:
    """Stands in for evdev.UInput: writing after close() fails like the real thing (fd == -1)."""

    def __init__(self):
        self.closed = False
        self.written = []

    def write(self, type_, code, value):
        if self.closed:
            raise ValueError("file descriptor cannot be a negative integer (-1)")
        self.written.append((type_, code, value))

    def close(self):
        self.closed = True


def _make_hotplug_interface():
    interface = uinput_interface.UInputInterface.__new__(uinput_interface.UInputInterface)
    interface._ui_lock = threading.RLock()
    interface._ui_write_failures = 0
    interface.ui = _FakeUI()
    interface.device_paths = []
    interface.keyboards = []
    interface.mice = []
    interface.shutdown = False
    interface.app = MagicMock()
    return interface


def _event():
    return MagicMock(type=e.EV_KEY, code=30, value=1)


def test_replace_ui_creates_new_device_before_closing_old(monkeypatch):
    interface = _make_hotplug_interface()
    old_ui = interface.ui
    new_ui = _FakeUI()

    def merge(paths, name):
        assert not old_ui.closed, "the old device must stay open until the new one exists"
        return new_ui

    monkeypatch.setattr(uinput_interface, "_merge_uinput_capabilities", merge)
    interface._UInputInterface__replace_ui()

    assert interface.ui is new_ui
    assert old_ui.closed
    assert not new_ui.closed


def test_replace_ui_keeps_old_device_when_creation_fails(monkeypatch):
    interface = _make_hotplug_interface()
    old_ui = interface.ui

    def merge(paths, name):
        raise OSError("boom")

    monkeypatch.setattr(uinput_interface, "_merge_uinput_capabilities", merge)
    try:
        interface._UInputInterface__replace_ui()
    except OSError:
        pass

    assert interface.ui is old_ui
    assert not old_ui.closed


def test_grab_multiple_devices_does_not_close_the_live_output_device():
    interface = _make_hotplug_interface()
    own = MagicMock()
    own.name = "autokey mouse and keyboard"
    own.path = "/dev/input/event99"
    keyboard = MagicMock(fd=5)
    mouse = MagicMock(fd=6)
    interface.keyboards = [keyboard]
    interface.mice = [mouse]
    interface.get_devices = MagicMock(return_value=[own])

    interface.grab_multiple_devices()

    assert not interface.ui.closed


def test_pass_through_retries_once_after_the_device_is_replaced():
    interface = _make_hotplug_interface()
    interface.ui.close()  # the stale reference a racing writer would hit first
    replacement = _FakeUI()

    class _SwapOnFirstFailure(_FakeUI):
        pass

    # Simulate the swap happening between the two attempts.
    original_write = interface.ui.write

    def write_then_swap(*args):
        try:
            original_write(*args)
        except ValueError:
            interface.ui = replacement
            raise

    interface.ui.write = write_then_swap
    interface._UInputInterface__pass_through_event(_event())

    assert replacement.written == [(e.EV_KEY, 30, 1)]
    assert interface._ui_write_failures == 0
    interface.app.show_error_dialog.assert_not_called()


def test_pass_through_releases_keyboards_after_repeated_failures():
    interface = _make_hotplug_interface()
    interface.ui.close()
    keyboard = MagicMock()
    interface.keyboards = [keyboard]

    for _ in range(uinput_interface.UInputInterface.MAX_PASS_THROUGH_FAILURES - 1):
        interface._UInputInterface__pass_through_event(_event())
    keyboard.ungrab.assert_not_called()
    assert not interface.shutdown

    interface._UInputInterface__pass_through_event(_event())

    keyboard.ungrab.assert_called_once()
    assert interface.shutdown
    interface.app.show_error_dialog.assert_called_once()


def test_pass_through_success_resets_the_failure_count():
    interface = _make_hotplug_interface()
    interface._ui_write_failures = 3
    interface._UInputInterface__pass_through_event(_event())
    assert interface._ui_write_failures == 0


def test_replacing_the_device_while_typing_never_fails(monkeypatch):
    """Regression test for #1333: keystrokes racing hotplug-driven device swaps must all get through."""
    interface = _make_hotplug_interface()
    monkeypatch.setattr(uinput_interface, "_merge_uinput_capabilities", lambda paths, name: _FakeUI())
    all_uis = [interface.ui]
    stop = threading.Event()

    def hotplug():
        while not stop.is_set():
            interface._UInputInterface__replace_ui()
            all_uis.append(interface.ui)

    thread = threading.Thread(target=hotplug)
    thread.start()
    try:
        for _ in range(2000):
            interface._UInputInterface__pass_through_event(_event())
    finally:
        stop.set()
        thread.join()

    assert interface._ui_write_failures == 0
    interface.app.show_error_dialog.assert_not_called()
    assert sum(len(ui.written) for ui in all_uis) == 2000


def test_validate_raises_with_instructions_when_uinput_is_not_writable(monkeypatch):
    interface = _make_hotplug_interface()
    monkeypatch.setattr(uinput_interface.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(uinput_interface.os, "access", lambda path, mode: False)
    try:
        interface.validate()
    except Exception as ex:
        assert "/dev/uinput" in str(ex)
        assert "wayland-setup" in str(ex)
    else:
        raise AssertionError("validate() should have raised")


def test_validate_passes_when_uinput_is_writable_even_if_not_in_input_group(monkeypatch):
    interface = _make_hotplug_interface()
    monkeypatch.setattr(uinput_interface.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(uinput_interface.os, "access", lambda path, mode: True)
    interface.validate()


# ---------------------------------------------------------------------------
# cancel() must give the grabbed keyboards back even if the process lingers (#1338).
# ---------------------------------------------------------------------------
def test_cancel_ungrabs_the_keyboards():
    interface = _make_hotplug_interface()
    keyboards = [MagicMock(), MagicMock()]
    interface.keyboards = keyboards
    interface.queue = MagicMock()
    interface.udev_observer = MagicMock()
    interface.listenerThread = MagicMock()
    interface.eventThread = MagicMock()
    interface.join = MagicMock()

    interface.cancel()

    for keyboard in keyboards:
        keyboard.ungrab.assert_called_once_with()
    assert interface.shutdown


def test_cancel_ungrabs_remaining_keyboards_when_one_fails():
    interface = _make_hotplug_interface()
    broken, healthy = MagicMock(), MagicMock()
    broken.ungrab.side_effect = OSError("gone")
    interface.keyboards = [broken, healthy]
    interface.queue = MagicMock()
    interface.udev_observer = MagicMock()
    interface.listenerThread = MagicMock()
    interface.eventThread = MagicMock()
    interface.join = MagicMock()

    interface.cancel()

    healthy.ungrab.assert_called_once_with()


# ---------------------------------------------------------------------------
# lookup_string() must return the shifted symbol for a shifted key, not just
# upper-case the unshifted one ("1".upper() is "1"), or abbreviations with
# symbols such as "cl!" can never match under Wayland (#1334).
# ---------------------------------------------------------------------------

import pytest


def _lookup(evdev_key_name, shifted):
    interface = uinput_interface.UInputInterface.__new__(uinput_interface.UInputInterface)
    interface.translate_to_evdev = lambda key: (e.ecodes[evdev_key_name], False)
    return interface.lookup_string((e.ecodes[evdev_key_name], False), shifted, False, False)


@pytest.mark.parametrize("key_name, plain, shifted_symbol", [
    ("KEY_1", "1", "!"), ("KEY_2", "2", "@"), ("KEY_3", "3", "#"), ("KEY_4", "4", "$"),
    ("KEY_5", "5", "%"), ("KEY_6", "6", "^"), ("KEY_7", "7", "&"), ("KEY_8", "8", "*"),
    ("KEY_9", "9", "("), ("KEY_0", "0", ")"),
    ("KEY_APOSTROPHE", "'", '"'), ("KEY_DOT", ".", ">"), ("KEY_COMMA", ",", "<"),
    ("KEY_SEMICOLON", ";", ":"), ("KEY_LEFTBRACE", "[", "{"), ("KEY_RIGHTBRACE", "]", "}"),
    ("KEY_SLASH", "/", "?"), ("KEY_EQUAL", "=", "+"), ("KEY_MINUS", "-", "_"),
    ("KEY_GRAVE", "`", "~"), ("KEY_BACKSLASH", "\\", "|"),
])
def test_lookup_string_returns_shifted_symbol(key_name, plain, shifted_symbol):
    assert _lookup(key_name, True) == shifted_symbol
    assert _lookup(key_name, False) == plain


def test_lookup_string_still_upper_cases_letters_when_shifted():
    assert _lookup("KEY_A", True) == "A"
    assert _lookup("KEY_A", False) == "a"


def test_every_shifted_char_is_reachable_through_lookup_string():
    """The send-side table and the lookup must agree, so typing what AutoKey sends round-trips."""
    for symbol, key_name in uinput_interface.UInputInterface.shifted_chars.items():
        assert _lookup(key_name, True) == symbol

def test_handle_mouseclick_forwards_without_coordinates_when_kwin_does_not_reply(caplog):
    """
    On KDE Wayland the mouse location comes from KWin, which returns None
    when its DBus listener times out (see issue #1333). handle_mouseclick()
    used to unpack that None and log a TypeError traceback at ERROR level on
    every click while the listener was unresponsive. The click must still be
    forwarded, with no coordinates, and only one warning -- no traceback --
    must be logged.
    """
    interface = _make_interface()
    interface.mediator = MagicMock()
    interface.mediator.windowInterface.get_window_info.return_value = ("title", "class")
    interface.mouse_location = MagicMock(return_value=None)
    interface.relative_mouse_location = MagicMock(side_effect=RuntimeError("unavailable"))

    with patch.object(uinput_interface.time, "sleep", lambda seconds: None):
        uinput_interface.UInputInterface.handle_mouseclick.__wrapped__(
            interface, Button.LEFT
        )

    interface.mediator.handle_mouse_click.assert_called_once()
    args = interface.mediator.handle_mouse_click.call_args[0]
    assert args[0] is None and args[1] is None
    assert (args[2], args[3]) == (None, None)

    # relative_mouse_location() queries KWin again, so after an unanswered
    # mouse_location() it must not be called at all: that second query is what
    # produced the `None - winx` TypeError on every click (#1333).
    interface.relative_mouse_location.assert_not_called()

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errors == []


def test_handle_mouseclick_uses_kwin_coordinates_when_available():
    """The None-guard must not change the normal path: KWin's reply is used as-is."""
    interface = _make_interface()
    interface.mediator = MagicMock()
    interface.mediator.windowInterface.get_window_info.return_value = ("title", "class")
    interface.mouse_location = MagicMock(return_value=[12, 34])
    interface.relative_mouse_location = MagicMock(return_value=(1, 2))

    with patch.object(uinput_interface.time, "sleep", lambda seconds: None):
        uinput_interface.UInputInterface.handle_mouseclick.__wrapped__(
            interface, Button.LEFT
        )

    args = interface.mediator.handle_mouse_click.call_args[0]
    assert (args[0], args[1]) == (12, 34)


def _make_walking_interface(*locations):
    """An interface whose real _move_cursor_now() sees the given pointer locations in turn."""
    interface = _make_interface()
    del interface._move_cursor_now
    interface.mediator = MagicMock()
    interface.mediator.windowInterface.get_screen_size.return_value = [1920, 1080]
    interface.supports_rel = MagicMock(return_value=True)
    interface.mouse_location = MagicMock(side_effect=list(locations))
    return interface


def test_move_cursor_raises_a_clear_error_without_a_starting_location():
    interface = _make_walking_interface(None)

    with pytest.raises(RuntimeError, match="Mouse location unavailable"):
        interface._move_cursor_now(10, 20)

    interface.ui.write.assert_not_called()


def test_move_cursor_stops_when_the_location_is_lost_during_the_walk():
    interface = _make_walking_interface([0, 0], None)

    with pytest.raises(RuntimeError, match="Mouse location unavailable"):
        interface._move_cursor_now(500, 500)

    # One step on each axis from the known start, and nothing after the location was lost.
    assert interface.ui.write.call_count == 2
    assert interface.mouse_location.call_count == 2


def test_send_mouse_click_does_not_click_when_the_move_fails(monkeypatch):
    interface = _make_walking_interface(None)
    monkeypatch.setattr(uinput_interface.time, "sleep", lambda seconds: None)

    with pytest.raises(RuntimeError):
        uinput_interface.UInputInterface.send_mouse_click.__wrapped__(interface, 10, 20, Button.LEFT, False)

    interface.ui.write.assert_not_called()


def test_send_mouse_click_relative_raises_without_a_location():
    interface = _make_interface()
    interface.mouse_location = MagicMock(return_value=None)
    interface.send_mouse_click = MagicMock()

    with pytest.raises(RuntimeError, match="Mouse location unavailable"):
        interface.send_mouse_click_relative(5, 5, Button.LEFT)

    interface.send_mouse_click.assert_not_called()


def test_send_mouse_click_relative_clicks_at_the_offset_from_the_pointer(monkeypatch):
    """
    Run the queued click for real: a mocked send_mouse_click() would not notice
    a call with the wrong arguments, which only fails on the queue's thread (#1351).
    """
    interface = _make_interface()
    interface.mouse_location = MagicMock(return_value=[100, 200])
    monkeypatch.setattr(uinput_interface.time, "sleep", lambda seconds: None)
    pending = uinput_interface.UInputInterface.queue
    while not pending.empty():
        pending.get_nowait()

    interface.send_mouse_click_relative(5, -10, Button.LEFT)
    method, args = pending.get_nowait()
    method(*args)

    interface._move_cursor_now.assert_called_once_with(105, 190, False)
    written = [c.args[2] for c in interface.ui.write.call_args_list if c.args[0] == e.EV_KEY]
    assert written == [1, 0]


def test_relative_mouse_location_returns_none_without_a_location():
    interface = _make_interface()
    interface.mediator = MagicMock()
    interface.mouse_location = MagicMock(return_value=None)

    assert interface.relative_mouse_location() is None
    interface.mediator.windowInterface.get_active_window.assert_not_called()


def test_handle_mouseclick_tolerates_the_relative_lookup_returning_none():
    interface = _make_interface()
    interface.mediator = MagicMock()
    interface.mouse_location = MagicMock(return_value=[12, 34])
    interface.relative_mouse_location = MagicMock(return_value=None)

    with patch.object(uinput_interface.time, "sleep", lambda seconds: None):
        uinput_interface.UInputInterface.handle_mouseclick.__wrapped__(interface, Button.LEFT)

    args = interface.mediator.handle_mouse_click.call_args[0]
    assert args[:4] == (12, 34, None, None)


@pytest.mark.parametrize("method, args, values", [
    ("_send_mouse_click_now", (None, None, Button.LEFT, False), [1, 0]),
    ("mouse_press", (None, None, Button.LEFT), [1]),
    ("mouse_release", (None, None, Button.LEFT), [0]),
])
def test_button_events_without_coordinates_do_not_move_the_pointer(monkeypatch, method, args, values):
    interface = _make_interface()
    monkeypatch.setattr(uinput_interface.time, "sleep", lambda seconds: None)
    function = getattr(uinput_interface.UInputInterface, method)

    getattr(function, "__wrapped__", function)(interface, *args)

    interface._move_cursor_now.assert_not_called()
    written = [c.args[2] for c in interface.ui.write.call_args_list if c.args[0] == e.EV_KEY]
    assert written == values


def test_mouse_release_releases_the_button_even_if_the_move_fails(monkeypatch):
    interface = _make_walking_interface(None)
    monkeypatch.setattr(uinput_interface.time, "sleep", lambda seconds: None)

    with pytest.raises(RuntimeError):
        uinput_interface.UInputInterface.mouse_release.__wrapped__(interface, 10, 20, Button.LEFT)

    interface.ui.write.assert_any_call(e.EV_KEY, 272, 0)


def _uinput_without_device_node():
    """What evdev.UInput looks like when it could not find or open its device node."""
    ui = MagicMock()
    ui.capabilities.side_effect = uinput_interface.evdev.uinput.UInputError(
        "input device not opened - cannot read capabilities")
    return ui


def _interface_with_capabilities(capabilities):
    interface = uinput_interface.UInputInterface.__new__(uinput_interface.UInputInterface)
    interface.capabilities = capabilities
    return interface


def test_uinput_capabilities_uses_the_device_when_it_can_be_read():
    ui = MagicMock()
    assert uinput_interface._uinput_capabilities(ui, ["/dev/input/eventX"]) is ui.capabilities.return_value
    ui.capabilities.assert_called_once_with(verbose=True)


def test_uinput_capabilities_falls_back_when_the_device_node_was_not_found():
    """
    evdev gives up after two seconds if udev has not made the new device's node accessible, and then cannot
    answer capabilities(). That made AutoKey fail to start ("Unable to create UInput device"), although
    the device itself had been created and works through its file descriptor.
    """
    absinfo = AbsInfo(value=0, min=0, max=65535, fuzz=0, flat=0, resolution=1)
    device = _fake_device({
        e.EV_KEY: [e.KEY_A, e.BTN_LEFT],
        e.EV_REL: [e.REL_X, e.REL_Y],
        e.EV_ABS: [(e.ABS_X, absinfo), (e.ABS_Y, absinfo)],
    })

    with patch.object(uinput_interface.evdev, "InputDevice", return_value=device):
        capabilities = uinput_interface._uinput_capabilities(_uinput_without_device_node(), ["/dev/input/eventX"])

    interface = _interface_with_capabilities(capabilities)
    assert interface.supports_abs()
    assert interface.supports_rel()


def test_uinput_capabilities_fallback_reports_missing_axes():
    device = _fake_device({e.EV_KEY: [e.KEY_A]})

    with patch.object(uinput_interface.evdev, "InputDevice", return_value=device):
        capabilities = uinput_interface._uinput_capabilities(_uinput_without_device_node(), ["/dev/input/eventX"])

    interface = _interface_with_capabilities(capabilities)
    assert not interface.supports_abs()
    assert not interface.supports_rel()


# ---------------------------------------------------------------------------
# A missing keyboard or mouse must not stop AutoKey (#1387).
# ---------------------------------------------------------------------------

def _named_device(name, fd, capabilities):
    device = _fake_device(capabilities)
    device.name = name
    device.path = "/dev/input/event{}".format(fd)
    device.fd = fd
    return device


def _make_grabbing_interface(devices):
    interface = _make_hotplug_interface()
    interface.get_devices = MagicMock(return_value=devices)
    interface.grab_device = lambda found, name: next(d for d in found if d.name == name)
    interface._UInputInterface__grab_keyboard_when_idle = MagicMock()
    return interface


def test_keyboard_without_a_mouse_is_accepted_with_a_warning(caplog):
    # A trackball that declares a full set of keys is taken as a keyboard, leaving no mouse.
    trackball = _named_device("Logitech MX Ergo", 6, {
        e.EV_KEY: [e.BTN_LEFT] + _letter_keycodes(26), e.EV_REL: [e.REL_X, e.REL_Y]})
    interface = _make_grabbing_interface([trackball])

    interface.grab_multiple_devices()

    assert interface.devices == {6: trackball}
    assert "No mouse recognised" in caplog.text
    assert "Logitech MX Ergo" in caplog.text
    interface.app.show_error_dialog.assert_not_called()


def test_no_input_devices_is_accepted_with_a_warning(caplog):
    interface = _make_grabbing_interface([])

    interface.grab_multiple_devices()

    assert interface.devices == {}
    assert "No keyboard or mouse recognised" in caplog.text
    interface.app.show_error_dialog.assert_not_called()


def test_removing_the_last_device_keeps_autokey_running(monkeypatch):
    interface = _make_hotplug_interface()
    keyboard = _named_device("Keyboard", 5, {})
    keyboard.path = "/nonexistent/input/event5"
    interface.keyboards = [keyboard]
    interface.devices = {5: keyboard}
    interface.device_paths = [keyboard.path]
    interface._keys_down = {}
    new_ui = _FakeUI()
    monkeypatch.setattr(uinput_interface.select, "select", lambda *args: ([5], [], []))
    monkeypatch.setattr(uinput_interface, "_merge_uinput_capabilities", lambda paths, name: new_ui)

    interface._UInputInterface__flush_events()

    assert not interface.shutdown
    assert interface.devices == {}
    assert interface.keyboards == []
    assert interface.device_paths == []
    assert interface.ui is new_ui
    interface.app.show_error_dialog.assert_not_called()


def test_pointer_motion_is_passed_through_while_sending():
    interface = _make_hotplug_interface()
    interface.sending = True
    interface._send_lock = threading.Lock()
    interface._keys_passed_through = set()
    interface._releases_during_send = []

    for event_type, code, value in (
            (e.EV_REL, e.REL_X, 4),
            (e.EV_KEY, e.KEY_A, 1),
            (e.EV_SYN, e.SYN_REPORT, 0),
    ):
        interface._UInputInterface__forward_physical_event(MagicMock(type=event_type, code=code, value=value))

    assert interface.ui.written == [(e.EV_REL, e.REL_X, 4), (e.EV_SYN, e.SYN_REPORT, 0)]
