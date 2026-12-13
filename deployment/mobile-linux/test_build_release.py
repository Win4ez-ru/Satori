"""Exercise the release input boundary with tiny, offline wheels and an isolated Git tree."""

import hashlib
import io
import json
import subprocess
from pathlib import Path

import build_release
import pytest
from update import read_bundle


def sha(data):
    return hashlib.sha256(data).hexdigest()


def test_wheel_cache_is_checked_before_use_and_after_download(tmp_path, monkeypatch):
    wheel = tmp_path / "wheelhouse" / "example.whl"
    url = "https://files.pythonhosted.org/packages/example.whl"
    monkeypatch.setattr(build_release, "urlopen", lambda *a, **kw: io.BytesIO(b"wrong"))
    with pytest.raises(ValueError, match="hash mismatch"):
        build_release.wheel_bytes(wheel, url, sha(b"correct"), download=True)
    assert not wheel.exists()
    with pytest.raises(FileNotFoundError):
        build_release.wheel_bytes(wheel, url, sha(b"correct"), download=False)
    monkeypatch.setattr(build_release, "urlopen", lambda *a, **kw: io.BytesIO(b"correct"))
    assert build_release.wheel_bytes(wheel, url, sha(b"correct"), download=True) == b"correct"
    wheel.write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        build_release.wheel_bytes(wheel, url, sha(b"correct"), download=True)


def test_release_is_built_entirely_from_one_revision(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    packaging = checkout / "deployment/mobile-linux"
    packaging.mkdir(parents=True)
    (checkout / "src/satori").mkdir(parents=True)
    (checkout / "src/satori/app.py").write_text("version = 1")
    (checkout / "migrations").mkdir()
    (checkout / "migrations/env.py").write_text("version = 1")
    (checkout / "alembic.ini").write_text("[alembic]")
    (checkout / "src/satori/private.db").write_bytes(b"private")
    for name in (
        "satori_service.py",
        "satori-mobile.service",
        "install.sh",
        "README.md",
        "smoke.py",
    ):
        (packaging / name).write_text("from commit")
    cache = tmp_path / "cache"
    names = [f"helper{i}-1-py3-none-any.whl" for i in range(12)]
    (packaging / "linux-wheels.txt").write_text("\n".join(names))
    (checkout / "uv.lock").write_text(
        "".join(
            f'[[package]]\n[[package.wheels]]\nurl = "https://files.pythonhosted.org/packages/{n}"'
            f'\nhash = "sha256:{sha(n.encode())}"\n'
            for n in names
        )
    )

    def git(*args):
        return subprocess.check_output(["git", "-C", checkout, *args], text=True).strip()

    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    (packaging / "install.sh").write_text("uncommitted")
    (checkout / "src/satori/app.py").write_text("version = 2")
    monkeypatch.setattr(build_release, "PIP_SHA256", sha(b"pip"))

    def download(url, **_):
        return io.BytesIO(b"pip" if "/pip-" in url else Path(url).name.encode())

    monkeypatch.setattr(build_release, "urlopen", download)
    out = tmp_path / "bundle.tar.gz"
    build_release.build(checkout, cache, out, download=True)
    captured = out.read_bytes()
    files, _ = read_bundle(out, sha(captured))
    assert files["install.sh"] == b"from commit"
    assert files["code/src/satori/app.py"] == b"version = 1"
    assert files["code/migrations/env.py"] == b"version = 1"
    assert "code/src/satori/private.db" not in files
    assert json.loads(files["SOURCE.json"])["commit"] == git("rev-parse", "HEAD")
    build_release.build(checkout, cache, out)
    assert out.read_bytes() == captured
