"""
Identify which AutoKey code is running, beyond the release number in common.VERSION.

A git checkout is asked directly. A package built from a checkout carries the
answer in autokey/_build_stamp.py, which setup.py writes at build time.

setup.py loads this file on its own, so it must only import the standard library
at module level.
"""

import functools
import subprocess
from pathlib import Path

# lib/autokey/build_info.py -> the top of a source checkout
SOURCE_ROOT = Path(__file__).resolve().parents[2]


def describe_checkout(root: Path) -> str:
    """
    Describe the commit checked out in root, for example
    "v0.97.0-beta.0-38-g0e6f120, 2026-12-01 14:02:11 -0500".

    Returns an empty string if root is not the top of a git checkout or git
    cannot answer. Never raises, so it cannot stop AutoKey from starting.
    """
    # Without this check, git would search upwards and could describe an unrelated repository.
    if not (root / ".git").exists():
        return ""
    git = ["git", "--git-dir", str(root / ".git"), "--work-tree", str(root)]

    def ask(*args: str) -> str:
        return subprocess.run(
            git + list(args), check=True, capture_output=True, text=True, timeout=5
        ).stdout.strip()

    try:
        commit = ask("describe", "--tags", "--match", "v*.*.*", "--always", "--dirty")
        date = ask("log", "-1", "--format=%ci")
    except (OSError, subprocess.SubprocessError):
        return ""
    return "{}, {}".format(commit, date)


@functools.lru_cache(maxsize=None)
def build_description() -> str:
    """The commit this AutoKey runs from or was built from, or an empty string if unknown."""
    if (SOURCE_ROOT / ".git").exists():
        return describe_checkout(SOURCE_ROOT)
    try:
        from autokey._build_stamp import BUILD_DESCRIPTION
    except ImportError:
        return ""
    return BUILD_DESCRIPTION


def version_string() -> str:
    """common.VERSION, followed by the commit in parentheses when it is known."""
    from autokey import common

    description = build_description()
    if description:
        return "{} ({})".format(common.VERSION, description)
    return common.VERSION
