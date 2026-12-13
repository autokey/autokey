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

import os

import pytest

from autokey import common
from autokey.configmanager import autostart

DESKTOP_FILE_NAME = "autokey-test-dummy.desktop"


def _create_desktop_file(data_dir):
    desktop_file = data_dir / "applications" / DESKTOP_FILE_NAME
    desktop_file.parent.mkdir(parents=True)
    desktop_file.write_text("[Desktop Entry]\nExec=autokey-gtk\n")
    return desktop_file


@pytest.fixture
def data_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "XDG_DATA_HOME", str(tmp_path / "home"))
    first, second = tmp_path / "first", tmp_path / "second"
    monkeypatch.setattr(common, "XDG_DATA_DIRS", os.pathsep.join([str(first), "", str(second)]))
    return first, second


def test_get_source_desktop_file_searches_xdg_data_dirs(data_dirs):
    first, second = data_dirs
    desktop_file = _create_desktop_file(second)
    assert autostart.get_source_desktop_file(DESKTOP_FILE_NAME) == desktop_file


def test_get_source_desktop_file_uses_first_match_in_xdg_data_dirs(data_dirs):
    first, second = data_dirs
    expected = _create_desktop_file(first)
    _create_desktop_file(second)
    assert autostart.get_source_desktop_file(DESKTOP_FILE_NAME) == expected


def test_get_source_desktop_file_prefers_xdg_data_home(data_dirs, tmp_path):
    first, second = data_dirs
    expected = _create_desktop_file(tmp_path / "home")
    _create_desktop_file(first)
    assert autostart.get_source_desktop_file(DESKTOP_FILE_NAME) == expected


def test_get_source_desktop_file_not_found(data_dirs):
    with pytest.raises(FileNotFoundError):
        autostart.get_source_desktop_file(DESKTOP_FILE_NAME)
