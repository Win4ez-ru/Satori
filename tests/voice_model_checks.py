"""Preservation checks shared by both local voice model installers."""

import os
from pathlib import Path


def assert_destination_unchanged(path: Path, before: os.stat_result) -> None:
    # Reading a directory may change atime. Compare identity and write metadata at full precision.
    after = path.lstat()
    assert after.st_dev == before.st_dev
    assert after.st_ino == before.st_ino
    assert after.st_mode == before.st_mode
    assert after.st_nlink == before.st_nlink
    assert after.st_uid == before.st_uid
    assert after.st_gid == before.st_gid
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_ctime_ns == before.st_ctime_ns
