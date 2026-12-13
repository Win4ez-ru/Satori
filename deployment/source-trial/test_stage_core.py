"""Check both supported server layouts without installing a service or accessing a profile."""

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


@pytest.mark.parametrize(
    "layout",
    [
        "legacy",
        "current",
        "partial",
        "unknown",
        "tampered",
        "extra",
        "linked-parent",
        "linked-overlay",
        "unlisted-code",
        "altered-other",
        "joined-paths",
    ],
)
def test_stage_only_known_server_layouts(tmp_path, layout):
    source = tmp_path / "server"
    target = tmp_path / "prepared"
    module = Path("src/satori/app.py")
    added = Path("src/satori/new.py")
    (source / module.parent).mkdir(parents=True)
    other = Path("src/satori/__init__.py")
    (source / other).write_bytes(b"altered" if layout == "altered-other" else b"stable")
    (tmp_path / "overlay" / module.parent).mkdir(parents=True)
    (source / module).write_bytes(b"new" if layout == "current" else b"old")
    if layout in {"current", "partial"}:
        (source / added).write_bytes(b"added")
    if layout == "unknown":
        (source / module).write_bytes(b"unreviewed")
    (tmp_path / "overlay" / module).write_bytes(b"bad" if layout == "tampered" else b"new")
    (tmp_path / "overlay" / added).write_bytes(b"added")
    if layout == "extra":
        (tmp_path / "overlay" / "unregistered.py").write_bytes(b"not reviewed")
    if layout == "unlisted-code":
        (source / "src/satori/extra.py").write_bytes(b"extra")
    if layout in {"linked-parent", "linked-overlay"}:
        parent = (source if layout == "linked-parent" else tmp_path / "overlay") / module.parent
        outside = tmp_path / "outside"
        parent.rename(outside)
        parent.symlink_to(outside, target_is_directory=True)

    def pin(path, content):
        return f"{hashlib.sha256(content).hexdigest()}  {path}\n"

    (tmp_path / "core-base.sha256").write_text(pin(module, b"old"))
    (tmp_path / "core-overlay.sha256").write_text(pin(module, b"new") + pin(added, b"added"))
    (tmp_path / "core-added.txt").write_text(f"{added}\n")
    second = Path("src/satori/__main__.py")
    stable = pin(other, b"stable") + pin(second, b"entry")
    if layout == "joined-paths":
        # A newline can turn one file name into two lines in a checksum manifest.
        merged = source / f"{other}\n{pin(second, b'entry').rstrip()}"
        merged.parent.mkdir(parents=True)
        (source / other).rename(merged)
    else:
        (source / second).write_bytes(b"entry")
    legacy = stable + pin(module, b"old")
    current = stable + pin(module, b"new") + pin(added, b"added")
    (tmp_path / "core-layouts.sha256").write_text(
        pin("legacy", legacy.encode()) + pin("current", current.encode())
    )
    original = (source / module).read_bytes()
    result = subprocess.run(
        [sys.executable, "-I", "-B", HERE / "stage_core.py", source, target], cwd=tmp_path
    )
    assert (source / module).read_bytes() == original
    if layout == "linked-parent":
        assert not (outside / added.name).exists()
    if layout in {"legacy", "current", "extra"}:
        assert result.returncode == 0
        assert (target / module).read_bytes() == b"new"
        assert (target / added).read_bytes() == b"added"
        assert (target / other).read_bytes() == b"stable"
        assert not (target / "unregistered.py").exists()
    else:
        assert result.returncode != 0
        assert not target.exists()
