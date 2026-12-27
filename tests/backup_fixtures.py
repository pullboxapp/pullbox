"""Small real Pullbox schemas for ZIP backup and restore tests."""

from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

from pullbox.services.migration_upgrade import _upgrade


@cache
def _empty_library(revision: str) -> bytes:
    with TemporaryDirectory() as folder:
        path = Path(folder) / "template.db"
        _upgrade(path, revision)
        return path.read_bytes()


def create_backup_db(path: Path, revision: str = "head") -> Path:
    path.write_bytes(_empty_library(revision))
    return path
