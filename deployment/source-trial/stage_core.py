"""Prepare a private copy from a known server tree before importing any of its code."""

import hashlib
import re
import sys
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a regular code directory")
    files = {}

    def visit(directory):
        for path in directory.iterdir():
            # Match the bundle format and keep each checksum on exactly one line.
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", path.name):
                raise ValueError("invalid server file name")
            if path.is_symlink():
                raise ValueError("links are forbidden in server code")
            if path.is_dir():
                visit(path)
            elif path.is_file():
                files[path.relative_to(root).as_posix()] = path.read_bytes()
            else:
                raise ValueError("non-regular server file")

    visit(root)
    return files


def fingerprint(files):
    manifest = "".join(f"{digest(data)}  {name}\n" for name, data in sorted(files.items()))
    return digest(manifest.encode())


def pins(name):
    result = {}
    for line in Path(name).read_text().splitlines():
        expected, path = line.split("  ", 1)
        if not path or path in result:
            raise ValueError("invalid server manifest")
        result[path] = expected
    return result


def stage(source, target):
    files = snapshot(source)
    layouts = pins("core-layouts.sha256")
    version = fingerprint(files)
    if version not in (layouts["legacy"], layouts["current"]):
        raise ValueError("unknown server tree")

    overlay = snapshot(Path("overlay"))
    reviewed = pins("core-overlay.sha256")
    base = pins("core-base.sha256")
    added = set(Path("core-added.txt").read_text().splitlines())
    if set(reviewed) != set(base) | added or set(base) & added:
        raise ValueError("inconsistent server manifests")
    if version == layouts["legacy"] and (
        added.intersection(files) or any(digest(files[k]) != v for k, v in base.items())
    ):
        raise ValueError("unexpected legacy code")
    for name, expected in reviewed.items():
        if digest(overlay[name]) != expected:
            raise ValueError("unreviewed overlay")
        if version == layouts["current"] and files[name] != overlay[name]:
            raise ValueError("current code differs from overlay")
        files[name] = overlay[name]

    # Only materialize verified bytes. Never preserve or follow links from the source tree.
    target.mkdir(mode=0o700)
    for name, data in files.items():
        output = target / name
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as stream:
            stream.write(data)
    if snapshot(target) != files:
        raise ValueError("staged code verification failed")


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path(sys.argv[2]))
