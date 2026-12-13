"""Assemble the Linux bundle from one Git revision and hash-verified CPython 3.12 wheels."""

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import tarfile
import tomllib
from pathlib import Path
from urllib.request import urlopen

PIP_WHEEL = "pip-26.1.2-py3-none-any.whl"
PIP_URL = (
    "https://files.pythonhosted.org/packages/5d/95/"
    "6b5cb3461ea5673ba0995989746db58eb18b91b54dbf331e72f569540946/" + PIP_WHEEL
)
PIP_SHA256 = "382ff9f685ee3bc25864f820aa50505825f10f5458ffff07e30a6d96e5715cab"
RELEASE_FILES = (
    "satori_service.py",
    "satori-mobile.service",
    "install.sh",
    "README.md",
    "smoke.py",
)


def digest(b):
    return hashlib.sha256(b).hexdigest()


def wheel_bytes(path, url, expected, *, download):
    if path.is_file():
        data = path.read_bytes()
    elif download:
        if not url.startswith("https://files.pythonhosted.org/packages/"):
            raise ValueError("unexpected wheel host")
        with urlopen(url, timeout=60) as response:
            data = response.read(32 * 1024**2)
    else:
        raise FileNotFoundError(f"missing {path.name}, pass --download to fill the cache")
    if digest(data) != expected:
        raise ValueError("wheel hash mismatch " + path.name)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
    return data


def locked_dependencies(files, lock, names, cache, *, download):
    wheels = {
        w["url"].rsplit("/", 1)[1]: w
        for package in lock["package"]
        for w in package.get("wheels", [])
    }
    if len(set(names)) != 12 or len(names) != 12:
        raise ValueError("dependency count changed")
    requirements = []
    for name in names:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.whl", name) or name not in wheels:
            raise ValueError("wheel missing from uv.lock")
        item = wheels[name]
        checksum = item["hash"].removeprefix("sha256:")
        target = "wheelhouse/" + name
        files[target] = wheel_bytes(cache / target, item["url"], checksum, download=download)
        requirements.append(f"./{target} --hash=sha256:{checksum}\n")
    files["requirements-linux.txt"] = "".join(requirements).encode()
    bootstrap = "bootstrap/" + PIP_WHEEL
    files[bootstrap] = wheel_bytes(cache / bootstrap, PIP_URL, PIP_SHA256, download=download)


def build(checkout, old, out, *, download=False):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(checkout), *args])

    rev = git("rev-parse", "HEAD").decode().strip()
    tree = git("rev-parse", rev + "^{tree}").decode().strip()
    # Keep the launcher, installer, wheel selection and code on the same immutable revision.
    snapshot = git(
        "archive",
        "--format=tar",
        rev,
        "src/satori",
        "deployment/mobile-linux",
        "uv.lock",
        "migrations",
        "alembic.ini",
    )
    files = {}
    with tarfile.open(fileobj=io.BytesIO(snapshot), mode="r:") as source:

        def read(name):
            entry = source.getmember(name)
            if not entry.isfile():
                raise ValueError("non-regular release input " + name)
            return source.extractfile(entry).read()

        for member in source:
            name = member.name
            p = Path(name)
            module = (
                name.startswith("src/satori/")
                and p.suffix == ".py"
                and all(s.isidentifier() for s in p.with_suffix("").parts)
            )
            migration = (
                name.startswith("migrations/") and p.suffix in {".py", ".mako"} and " " not in name
            )
            if not (
                module
                or migration
                or name in {"alembic.ini", "src/satori/resources/seeds/satori-v1.json"}
            ):
                continue
            data = read(name)
            if re.search(
                rb'/Users/(?!Shared/)[^ /"\']+/Documents/|'
                rb"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----|"
                rb"sk-proj-[A-Za-z0-9_-]{25,}",
                data,
            ):
                raise RuntimeError(f"private-looking source value in {name}")
            files["code/" + name] = data
        for name in RELEASE_FILES:
            files[name] = read("deployment/mobile-linux/" + name)
        names = read("deployment/mobile-linux/linux-wheels.txt").decode().splitlines()
        lock = tomllib.loads(read("uv.lock").decode())
    locked_dependencies(files, lock, names, old, download=download)
    files["SOURCE.json"] = (
        json.dumps(
            {
                "commit": rev,
                "tree": tree,
                "files_in_code": sum(n.startswith("code/") for n in files),
                "target": "CPython 3.12 glibc Linux x86_64",
            },
            indent=2,
        )
        + "\n"
    ).encode()
    files["SHA256SUMS"] = b"".join(
        (digest(content) + "  " + name + "\n").encode() for name, content in sorted(files.items())
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".partial")
    with (
        tmp.open("wb") as stream,
        gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as gz,
        tarfile.open(mode="w", fileobj=gz) as tar,
    ):
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo("satori-mobile/" + name)
            info.size = len(data)
            info.mode = 0o755 if name == "install.sh" else 0o644
            tar.addfile(info, io.BytesIO(data))
    tmp.replace(out)
    print(
        json.dumps(
            {
                "sha256": digest(out.read_bytes()),
                "bytes": out.stat().st_size,
                "files": len(files),
                "commit": rev,
                "tree": tree,
            }
        )
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for n in ("checkout", "old", "out"):
        p.add_argument(n, type=Path)
    p.add_argument(
        "--download", action="store_true", help="fetch missing pinned wheels into the cache"
    )
    a = p.parse_args()
    build(a.checkout, a.old, a.out, download=a.download)
