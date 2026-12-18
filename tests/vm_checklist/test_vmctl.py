"""Unit tests for the pure parts of vmctl (no hypervisor needed)."""
import pytest

import vmctl


def test_lowercase_and_digits():
    assert vmctl.chars_to_keystrokes("a1") == [["KEY_A"], ["KEY_1"]]


def test_uppercase_uses_shift():
    assert vmctl.chars_to_keystrokes("K") == [["KEY_LEFTSHIFT", "KEY_K"]]


def test_symbols():
    assert vmctl.chars_to_keystrokes("_") == [["KEY_LEFTSHIFT", "KEY_MINUS"]]
    assert vmctl.chars_to_keystrokes("-") == [["KEY_MINUS"]]
    assert vmctl.chars_to_keystrokes("?") == [["KEY_LEFTSHIFT", "KEY_SLASH"]]
    assert vmctl.chars_to_keystrokes("\n") == [["KEY_ENTER"]]


def test_repeated_letters_stay_separate_chords():
    assert vmctl.chars_to_keystrokes("ll") == [["KEY_L"], ["KEY_L"]]


def test_every_printable_ascii_char_maps():
    chords = vmctl.chars_to_keystrokes("".join(chr(c) for c in range(32, 127)))
    assert len(chords) == 95
    assert all(1 <= len(c) <= 2 for c in chords)


def test_non_ascii_rejected():
    with pytest.raises(ValueError):
        vmctl.chars_to_keystrokes("é")


@pytest.mark.parametrize("given,expected", [
    ("ctrl", "KEY_LEFTCTRL"), ("f7", "KEY_F7"), ("a", "KEY_A"),
    ("KEY_Z", "KEY_Z"), ("Escape", "KEY_ESC"),
])
def test_normalize_key(given, expected):
    assert vmctl.normalize_key(given) == expected


def test_factory():
    assert vmctl.get_vm("libvirt", "x").backend == "libvirt"
    assert vmctl.get_vm(None, "x").backend == "virtualbox"
    assert vmctl.get_vm("libvirt", None) is None
    with pytest.raises(ValueError):
        vmctl.get_vm("xen", "x")
