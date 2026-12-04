import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest

from autokey import build_info, common


@pytest.fixture(autouse=True)
def clear_cache():
    build_info.build_description.cache_clear()
    yield
    build_info.build_description.cache_clear()


def git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"] + list(args),
        check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "file").write_text("one")
    git(tmp_path, "add", "file")
    git(tmp_path, "commit", "-q", "-m", "one")
    git(tmp_path, "tag", "v1.2.3")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "two")
    return tmp_path


def test_describes_commits_after_a_tag(checkout):
    description = build_info.describe_checkout(checkout)
    assert description.startswith("v1.2.3-1-g")
    assert "dirty" not in description


def test_flags_uncommitted_changes(checkout):
    (checkout / "file").write_text("two")
    assert "-dirty, " in build_info.describe_checkout(checkout)


def test_does_not_describe_an_enclosing_repository(checkout):
    inner = checkout / "inner"
    inner.mkdir()
    assert build_info.describe_checkout(inner) == ""


@pytest.mark.parametrize("error", [
    FileNotFoundError("git"),
    subprocess.CalledProcessError(128, "git"),
    subprocess.TimeoutExpired("git", 5),
])
def test_git_failure_is_ignored(checkout, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(build_info.subprocess, "run", fail)
    assert build_info.describe_checkout(checkout) == ""


def test_installed_copy_reports_the_build_stamp(tmp_path, monkeypatch):
    stamp = types.ModuleType("autokey._build_stamp")
    stamp.BUILD_DESCRIPTION = "v9.9.9, some date"
    monkeypatch.setitem(sys.modules, "autokey._build_stamp", stamp)
    monkeypatch.setattr(build_info, "SOURCE_ROOT", tmp_path)
    assert build_info.version_string() == "{} (v9.9.9, some date)".format(common.VERSION)


def test_version_alone_when_nothing_is_known(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "autokey._build_stamp", None)
    monkeypatch.setattr(build_info, "SOURCE_ROOT", tmp_path)
    assert build_info.version_string() == common.VERSION
