"""
Hypervisor control for the AutoKey test VMs: one small interface with a
VirtualBox backend and a libvirt/KVM backend, so checklist.py does not care
which one a given VM lives on.

libvirt VMs are driven in *session* mode (qemu:///session), which runs QEMU as
the invoking user. See ~/code/autokey/kvm/README.md for how the VMs were
converted and why.

Typing: libvirt has no equivalent of VBoxManage keyboardputstring, so
LibvirtVM.type_text() maps characters to Linux KEY_* names (US layout) and
sends them with `virsh send-key`. `chars_to_keystrokes()` is the pure part and
is unit tested without a hypervisor.
"""
from __future__ import annotations

import subprocess
import time
from typing import Optional

LIBVIRT_URI = "qemu:///session"

# --------------------------------------------------------------------------
# Character -> key mapping (US layout) for LibvirtVM.type_text
# --------------------------------------------------------------------------

_UNSHIFTED = {
    " ": "KEY_SPACE", "\n": "KEY_ENTER", "\t": "KEY_TAB",
    "-": "KEY_MINUS", "=": "KEY_EQUAL", "[": "KEY_LEFTBRACE", "]": "KEY_RIGHTBRACE",
    "\\": "KEY_BACKSLASH", ";": "KEY_SEMICOLON", "'": "KEY_APOSTROPHE",
    "`": "KEY_GRAVE", ",": "KEY_COMMA", ".": "KEY_DOT", "/": "KEY_SLASH",
}
_SHIFTED = {
    "_": "KEY_MINUS", "+": "KEY_EQUAL", "{": "KEY_LEFTBRACE", "}": "KEY_RIGHTBRACE",
    "|": "KEY_BACKSLASH", ":": "KEY_SEMICOLON", '"': "KEY_APOSTROPHE",
    "~": "KEY_GRAVE", "<": "KEY_COMMA", ">": "KEY_DOT", "?": "KEY_SLASH",
    "!": "KEY_1", "@": "KEY_2", "#": "KEY_3", "$": "KEY_4", "%": "KEY_5",
    "^": "KEY_6", "&": "KEY_7", "*": "KEY_8", "(": "KEY_9", ")": "KEY_0",
}


def chars_to_keystrokes(text: str) -> list[list[str]]:
    """Return one key chord (list of KEY_ names, shift first) per character."""
    chords = []
    for ch in text:
        if ch in _UNSHIFTED:
            chords.append([_UNSHIFTED[ch]])
        elif ch in _SHIFTED:
            chords.append(["KEY_LEFTSHIFT", _SHIFTED[ch]])
        elif ch.isascii() and ch.isdigit():
            chords.append([f"KEY_{ch}"])
        elif ch.isascii() and ch.islower():
            chords.append([f"KEY_{ch.upper()}"])
        elif ch.isascii() and ch.isupper():
            chords.append(["KEY_LEFTSHIFT", f"KEY_{ch}"])
        else:
            raise ValueError(f"cannot type {ch!r}: only printable US-ASCII is supported")
    return chords


_ALIASES = {
    "ctrl": "KEY_LEFTCTRL", "control": "KEY_LEFTCTRL", "alt": "KEY_LEFTALT",
    "shift": "KEY_LEFTSHIFT", "super": "KEY_LEFTMETA", "meta": "KEY_LEFTMETA",
    "enter": "KEY_ENTER", "return": "KEY_ENTER", "esc": "KEY_ESC", "escape": "KEY_ESC",
    "tab": "KEY_TAB", "space": "KEY_SPACE", "backspace": "KEY_BACKSPACE",
    "delete": "KEY_DELETE", "up": "KEY_UP", "down": "KEY_DOWN",
    "left": "KEY_LEFT", "right": "KEY_RIGHT", "home": "KEY_HOME", "end": "KEY_END",
}


def normalize_key(name: str) -> str:
    """'ctrl' -> KEY_LEFTCTRL, 'f7' -> KEY_F7, 'a' -> KEY_A, 'KEY_Z' -> KEY_Z."""
    if name.startswith("KEY_"):
        return name
    low = name.lower()
    return _ALIASES.get(low) or f"KEY_{name.upper()}"


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------

class VMError(RuntimeError):
    pass


class HypervisorVM:
    """Interface. All methods block until the hypervisor call returns."""

    backend = "?"

    def __init__(self, name: str):
        self.name = name

    def is_running(self) -> bool: raise NotImplementedError
    def start(self) -> None: raise NotImplementedError
    def poweroff(self) -> None: raise NotImplementedError
    def snapshot_restore(self, snapshot: str) -> None: raise NotImplementedError
    def snapshot_create(self, snapshot: str) -> None: raise NotImplementedError
    def screenshot(self, path: str) -> bool: raise NotImplementedError
    def send_keys(self, *keys: str, hold_ms: int = 100) -> None: raise NotImplementedError
    def type_text(self, text: str) -> None: raise NotImplementedError

    def revert_and_start(self, snapshot: str) -> None:
        """Power off if running, restore the snapshot, make sure it is running."""
        if self.is_running():
            self.poweroff()
            time.sleep(3)
        self.snapshot_restore(snapshot)
        if not self.is_running():
            self.start()


def _run(cmd: list, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


class VirtualBoxVM(HypervisorVM):
    backend = "virtualbox"

    def _vbox(self, *args, timeout: int = 180):
        return _run(["VBoxManage", *args], timeout=timeout)

    def _check(self, result, what: str):
        if result.returncode != 0:
            raise VMError(f"{what} failed: {result.stderr.strip()}")

    def is_running(self) -> bool:
        return f'"{self.name}"' in self._vbox("list", "runningvms").stdout

    def start(self) -> None:
        self._check(self._vbox("startvm", self.name, "--type", "headless"), "startvm")

    def poweroff(self) -> None:
        self._vbox("controlvm", self.name, "poweroff")

    def snapshot_restore(self, snapshot: str) -> None:
        # Cannot restore while running; revert_and_start() powers off first.
        self._check(self._vbox("snapshot", self.name, "restore", snapshot), "snapshot restore")

    def snapshot_create(self, snapshot: str) -> None:
        self._check(self._vbox("snapshot", self.name, "take", snapshot), "snapshot take")

    def screenshot(self, path: str) -> bool:
        return self._vbox("controlvm", self.name, "screenshotpng", path).returncode == 0

    def type_text(self, text: str) -> None:
        self._check(self._vbox("controlvm", self.name, "keyboardputstring", text), "keyboardputstring")

    def send_keys(self, *keys: str, hold_ms: int = 100) -> None:
        raise NotImplementedError(
            "VirtualBox key chords need raw set-1 scancodes (controlvm keyboardputscancode); "
            "not wrapped. Use a libvirt VM or call VBoxManage directly."
        )


class LibvirtVM(HypervisorVM):
    backend = "libvirt"

    def __init__(self, name: str, uri: str = LIBVIRT_URI):
        super().__init__(name)
        self.uri = uri

    def _virsh(self, *args, timeout: int = 180):
        return _run(["virsh", "-c", self.uri, *args], timeout=timeout)

    def _check(self, result, what: str):
        if result.returncode != 0:
            raise VMError(f"{what} failed: {(result.stderr or result.stdout).strip()}")

    def state(self) -> str:
        r = self._virsh("domstate", self.name)
        return r.stdout.strip() if r.returncode == 0 else "undefined"

    def is_running(self) -> bool:
        return self.state() in ("running", "paused", "in shutdown")

    def start(self) -> None:
        self._check(self._virsh("start", self.name), "start")

    def poweroff(self) -> None:
        self._virsh("destroy", self.name)

    def shutdown(self, timeout: int = 90) -> None:
        """Clean ACPI shutdown; falls back to destroy after `timeout` seconds."""
        self._virsh("shutdown", self.name)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.state() == "shut off":
                return
            time.sleep(2)
        self.poweroff()

    def snapshot_restore(self, snapshot: str) -> None:
        self._check(self._virsh("snapshot-revert", self.name, snapshot), "snapshot-revert")

    def snapshot_create(self, snapshot: str) -> None:
        self._check(self._virsh("snapshot-create-as", self.name, snapshot), "snapshot-create-as")

    def screenshot(self, path: str) -> bool:
        return self._virsh("screenshot", self.name, path).returncode == 0

    def send_keys(self, *keys: str, hold_ms: int = 100) -> None:
        names = [normalize_key(k) for k in keys]
        self._check(
            self._virsh("send-key", self.name, "--holdtime", str(hold_ms), *names),
            "send-key",
        )

    def type_text(self, text: str, delay: float = 0.15) -> None:
        # One virsh call per character. Batching several characters into one
        # send-key call is not possible: send-key presses all its keys
        # simultaneously, which would turn "ll" into a single press.
        for chord in chars_to_keystrokes(text):
            self._check(self._virsh("send-key", self.name, "--holdtime", "40", *chord), "send-key")
            time.sleep(delay)


def get_vm(backend: Optional[str], name: Optional[str]) -> Optional[HypervisorVM]:
    """Factory used by checklist.py. name=None means 'not a managed VM'."""
    if not name:
        return None
    if backend in (None, "virtualbox"):
        return VirtualBoxVM(name)
    if backend == "libvirt":
        return LibvirtVM(name)
    raise ValueError(f"unknown backend {backend!r}")
