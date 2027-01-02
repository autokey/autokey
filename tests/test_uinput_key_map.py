"""
Every special key that scripts and hotkeys can name has to be known to the uinput interface (#1396).
"""

from unittest.mock import MagicMock

import pytest
from evdev import ecodes as e

from autokey.model.key import Key
from autokey.uinput_interface import UInputInterface

# evdev defines no key codes above F24
NO_EVDEV_CODE = {Key("<f{}>".format(n)) for n in range(25, 36)}

# Special keys, other than modifiers, that must be recognised when typed, e.g. for hotkeys
READABLE_KEYS = [
    Key.LEFT, Key.RIGHT, Key.UP, Key.DOWN, Key.BACKSPACE, Key.TAB, Key.ENTER, Key.ESCAPE,
    Key.INSERT, Key.DELETE, Key.HOME, Key.END, Key.PAGE_UP, Key.PAGE_DOWN,
    Key.SCROLL_LOCK, Key.PRINT_SCREEN, Key.PAUSE, Key.MENU,
] + [Key("<f{}>".format(n)) for n in range(1, 25)]


def _make_interface():
    interface = UInputInterface.__new__(UInputInterface)
    interface.inv_map = {}
    for code, names in e.keys.items():
        for name in [names] if isinstance(names, str) else names:
            interface.inv_map[name] = code
    interface.ui = MagicMock()
    return interface


@pytest.mark.parametrize("key", [key for key in Key if key not in NO_EVDEV_CODE], ids=str)
def test_every_key_translates_to_an_evdev_code(key):
    interface = _make_interface()

    code, _ = interface.translate_to_evdev(key.value)

    assert code != e.KEY_RESERVED
    assert code == getattr(e, interface.autokey_map[key])


@pytest.mark.parametrize("key", READABLE_KEYS, ids=str)
def test_typed_special_key_is_recognised(key):
    interface = _make_interface()
    code, _ = interface.translate_to_evdev(key.value)

    assert interface.lookup_string((code, False), False, False, False) == key
