import types

import autokey.wayland_checks as wayland_checks


def test_wayland_checks_passes_without_session_type(monkeypatch):
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)

    assert wayland_checks.waylandChecks() is True


def test_wayland_checks_passes_on_x11(monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")

    assert wayland_checks.waylandChecks() is True


def test_wayland_checks_handles_missing_desktop_name(monkeypatch):
    messages = []
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.delenv("XDG_SESSION_DESKTOP", raising=False)
    monkeypatch.delenv("DESKTOP_SESSION", raising=False)
    monkeypatch.delenv("GNOME_DESKTOP_SESSION_ID", raising=False)
    monkeypatch.setattr(
        wayland_checks,
        "__show_popup",
        lambda title, message: messages.append((title, message)),
    )

    assert wayland_checks.waylandChecks() is False
    assert messages
    assert '"unknown"' in messages[0][1]


def test_wayland_checks_uses_noninteractive_user_lookup(monkeypatch):
    class InputGroup:
        gr_mem = ["autokey-user"]

    def run_gnome_extensions(*args, **kwargs):
        return types.SimpleNamespace(stdout=b"Enabled: Yes")

    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("XDG_SESSION_DESKTOP", "gnome")
    monkeypatch.setattr(wayland_checks.subprocess, "run", run_gnome_extensions)
    monkeypatch.setattr(wayland_checks.os, "getlogin", lambda: (_ for _ in ()).throw(OSError("no tty")))
    monkeypatch.setattr(wayland_checks.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(wayland_checks.os, "access", lambda path, mode: True)
    monkeypatch.setattr(wayland_checks.getpass, "getuser", lambda: "autokey-user")
    monkeypatch.setattr(wayland_checks.grp, "getgrnam", lambda group: InputGroup())

    assert wayland_checks.waylandChecks() is True


def test_wayland_checks_reports_missing_input_group(monkeypatch):
    messages = []

    def run_gnome_extensions(*args, **kwargs):
        return types.SimpleNamespace(stdout=b"Enabled: Yes")

    def missing_group(group):
        raise KeyError(group)

    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("XDG_SESSION_DESKTOP", "gnome")
    monkeypatch.setattr(wayland_checks.subprocess, "run", run_gnome_extensions)
    monkeypatch.setattr(wayland_checks.os, "access", lambda path, mode: True)
    monkeypatch.setattr(wayland_checks.getpass, "getuser", lambda: "autokey-user")
    monkeypatch.setattr(wayland_checks.grp, "getgrnam", missing_group)
    monkeypatch.setattr(
        wayland_checks,
        "__show_popup",
        lambda title, message: messages.append((title, message)),
    )

    assert wayland_checks.waylandChecks() is False
    assert messages
    assert "input" in messages[0][1]


def run_checks(monkeypatch, desktop="kde", in_group=True, can_write=True, extension=True):
    """Run waylandChecks() on a faked Wayland system and return the popup messages."""
    messages = []

    def run_gnome_extensions(*args, **kwargs):
        return types.SimpleNamespace(stdout=b"Enabled: Yes" if extension else b"Enabled: No")

    def fail_gnome_extensions(*args, **kwargs):
        raise OSError("no extension")

    group = types.SimpleNamespace(gr_mem=["autokey-user"] if in_group else [])
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("XDG_SESSION_DESKTOP", desktop)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    monkeypatch.delenv("GNOME_DESKTOP_SESSION_ID", raising=False)
    monkeypatch.setattr(wayland_checks.subprocess, "run",
                        run_gnome_extensions if extension else fail_gnome_extensions)
    monkeypatch.setattr(wayland_checks.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(wayland_checks.os, "access", lambda path, mode: can_write)
    monkeypatch.setattr(wayland_checks.getpass, "getuser", lambda: "autokey-user")
    monkeypatch.setattr(wayland_checks.grp, "getgrnam", lambda name: group)
    monkeypatch.setattr(wayland_checks, "__show_popup",
                        lambda title, message: messages.append(message))

    assert wayland_checks.waylandChecks() is not bool(messages)
    return messages


def test_popup_for_blocked_uinput_installs_the_udev_rule(monkeypatch):
    [message] = run_checks(monkeypatch, can_write=False)

    assert f'sudo cp "{wayland_checks._find_udev_rule()}" /etc/udev/rules.d/' in message
    assert "sudo udevadm trigger --sysname-match=uinput" in message
    assert "usermod" not in message
    assert "gnome-extensions" not in message
    assert wayland_checks.WAYLAND_HELP_URL in message


def test_popup_for_missing_group_only_adds_the_user(monkeypatch):
    [message] = run_checks(monkeypatch, in_group=False)

    assert 'sudo usermod -a -G "input" "autokey-user"' in message
    assert "udevadm" not in message
    assert wayland_checks.WAYLAND_HELP_URL in message


def test_popup_for_missing_extension_needs_no_sudo(monkeypatch):
    [message] = run_checks(monkeypatch, desktop="gnome", extension=False)

    assert "gnome-extensions install --force" in message
    assert "sudo" not in message
    assert wayland_checks.WAYLAND_HELP_URL in message


def test_popup_without_a_udev_rule_file_still_links_to_help(monkeypatch):
    monkeypatch.setattr(wayland_checks, "_find_udev_rule", lambda: None)

    [message] = run_checks(monkeypatch, can_write=False)

    assert "sudo" not in message
    assert wayland_checks.WAYLAND_HELP_URL in message


def test_udev_rule_is_found_in_a_source_tree():
    rule = wayland_checks._find_udev_rule()

    assert rule is not None
    assert 'KERNEL=="uinput"' in rule.read_text()


def test_wayland_checks_reports_outdated_extension(monkeypatch):
    messages = []
    commands = []

    def run_gnome_extensions(command, **kwargs):
        commands.append(command)
        return types.SimpleNamespace(stdout=b"  Enabled: No\n  State: OUT OF DATE\n")

    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("XDG_SESSION_DESKTOP", "gnome")
    monkeypatch.setattr(wayland_checks.subprocess, "run", run_gnome_extensions)
    monkeypatch.setattr(
        wayland_checks,
        "__show_popup",
        lambda title, message: messages.append((title, message)),
    )

    assert wayland_checks.waylandChecks() is False
    assert "does not support this version of GNOME Shell" in messages[0][1]
    # Enabling an out of date extension would not load it
    assert not any("enable" in command for command in commands)
