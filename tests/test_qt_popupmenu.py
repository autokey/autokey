# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import os
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt5.QtWidgets")

from PyQt5.QtCore import QPoint, Qt  # noqa: E402
from PyQt5.QtTest import QTest  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from autokey.model.folder import Folder  # noqa: E402
from autokey.model.phrase import Phrase  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    return app


@pytest.fixture
def popupmenu(monkeypatch):
    import autokey.common
    monkeypatch.setattr(autokey.common, "USING_QT", True)
    from autokey.qtui import popupmenu
    return popupmenu


def _folder_with_phrase():
    folder = Folder("Test Folder")
    folder.items.append(Phrase("hello", "hello world"))
    return folder


def _cancel_action(menu):
    actions = [action for action in menu.actions() if action.text() == "Cancel"]
    assert len(actions) == 1
    return actions[0]


def test_desktop_folder_menu_has_cancel_action(qapp, popupmenu):
    service = MagicMock()
    service.lastStackState = None
    menu = popupmenu.PopupMenu(service, [_folder_with_phrase()], [], True)

    assert menu.actions()[-1].text() == "Cancel"


def test_cancel_closes_menu_without_selecting_item(qapp, popupmenu):
    service = MagicMock()
    service.lastStackState = None
    menu = popupmenu.PopupMenu(service, [_folder_with_phrase()], [], True)

    menu.popup(QPoint(0, 0))
    qapp.processEvents()
    assert menu.isVisible()

    _cancel_action(menu).trigger()
    qapp.processEvents()

    assert not menu.isVisible()
    service.item_selected.assert_not_called()


def test_escape_closes_menu_without_selecting_item(qapp, popupmenu):
    service = MagicMock()
    service.lastStackState = None
    menu = popupmenu.PopupMenu(service, [_folder_with_phrase()], [], True)

    menu.popup(QPoint(0, 0))
    qapp.processEvents()
    assert menu.isVisible()

    QTest.keyClick(menu, Qt.Key_Escape)
    qapp.processEvents()

    assert not menu.isVisible()
    service.item_selected.assert_not_called()


def test_non_desktop_menu_has_no_cancel_action(qapp, popupmenu):
    service = MagicMock()
    menu = popupmenu.PopupMenu(service, [_folder_with_phrase()], [], False)

    assert all(action.text() != "Cancel" for action in menu.actions())


def _wait_for(predicate, timeout_ms=1000):
    waited = 0
    while not predicate() and waited < timeout_ms:
        QTest.qWait(10)
        waited += 10


def test_key_release_gate_shows_immediately_without_keys_pressed(qapp, popupmenu):
    shown = []
    gate = popupmenu.KeyReleaseGate(
        lambda: shown.append(True), lambda: False, timeout_ms=600, interval_ms=10)
    gate.start()
    assert shown == [True]


def test_key_release_gate_waits_for_key_release(qapp, popupmenu):
    shown = []
    pressed = [True]
    gate = popupmenu.KeyReleaseGate(
        lambda: shown.append(True), lambda: pressed[0], timeout_ms=1000, interval_ms=10)

    gate.start()
    QTest.qWait(60)
    assert shown == []

    pressed[0] = False
    _wait_for(lambda: shown)
    assert shown == [True]


def test_key_release_gate_shows_menu_after_timeout(qapp, popupmenu):
    shown = []
    gate = popupmenu.KeyReleaseGate(
        lambda: shown.append(True), lambda: True, timeout_ms=50, interval_ms=10)

    gate.start()
    assert shown == []
    _wait_for(lambda: shown)
    assert shown == [True]


def test_key_release_gate_cancel_does_not_show_menu(qapp, popupmenu):
    shown = []
    gate = popupmenu.KeyReleaseGate(
        lambda: shown.append(True), lambda: True, timeout_ms=30, interval_ms=10)

    gate.start()
    gate.cancel()
    QTest.qWait(80)
    assert shown == []
