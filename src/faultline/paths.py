"""Locate data shared by the source checkout and the installed package."""

from pathlib import Path


def find_repo_root() -> Path:
    parents = Path(__file__).resolve().parents
    for parent in parents:
        if (parent / "examples").is_dir():
            return parent
    return parents[2]


REPO_ROOT = find_repo_root()
