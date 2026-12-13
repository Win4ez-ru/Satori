"""Switch compatible Satori runtimes. The persistent profile has no write path here."""

import argparse
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

BASE = "507775e21254e7e3ffb24c88f498243350070f044f63aeb8589782195d5dcdf8"
CANDIDATE = "236225728582d3cc9d1b9ff07a18abbdc3a2f7f80c8ab3b22354ff8bce5f8c75"
LAUNCHER = "satori_service.py"
INSTALL = Path("/opt/satori-mobile")
CONTROL = Path("/run/satori-mobile/control.sock")
UNIT = "satori-mobile.service"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_bundle(path, expected):
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "archive checksum")
        stream.seek(0)
        files = {}
        total = 0
        with tarfile.open(fileobj=stream, mode="r:gz") as archive:
            for member in archive:
                prefix = "satori-mobile/"
                name = member.name.removeprefix(prefix)
                total += member.size
                require(
                    member.name.startswith(prefix)
                    and member.isfile()
                    and all(
                        re.fullmatch(r"[A-Za-z0-9_.-]+", p) and p not in {".", ".."}
                        for p in name.split("/")
                    )
                    and name not in files
                    and total <= 100 * 1024**2
                    and len(files) < 4000,
                    "unexpected archive member",
                )
                files[name] = archive.extractfile(member).read()
    manifest = files.pop("SHA256SUMS")
    calculated = b"".join(f"{sha(data)}  {name}\n".encode() for name, data in sorted(files.items()))
    require(manifest == calculated, "release manifest mismatch")
    return files, sha(manifest)


def synced(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_record(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(value).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    synced(path.parent)


def runtime_files(files):
    return {k: v for k, v in files.items() if k == LAUNCHER or k.startswith("code/")}


def verify_runtime(path, files, *, legacy=False):
    require(path.is_dir() and not path.is_symlink(), "invalid release directory")
    code = path / "code"
    require(code.is_dir() and not code.is_symlink(), "invalid code directory")
    expected = runtime_files(files)
    paths = list(code.rglob("*"))
    require(all(not p.is_symlink() for p in paths), "unexpected symlink in code")
    require(
        {str(p.relative_to(path)) for p in paths if not p.is_dir()}
        == {k for k in expected if k != LAUNCHER},
        "installed module set differs",
    )
    for name, data in expected.items():
        if legacy and name == LAUNCHER:
            continue
        item = path / name
        require(
            item.is_file() and not item.is_symlink() and item.read_bytes() == data,
            "installed runtime differs from qualified release",
        )


class Releases:
    def __init__(self, install, base_files, candidate_files, candidate):
        self.install = install
        self.directory = install / "releases"
        if not self.directory.exists():
            self.directory.mkdir(mode=0o755)
            self.directory.chmod(0o755)
        require(not self.directory.is_symlink(), "unexpected releases directory")
        self.runner = install / LAUNCHER
        self.pending = self.directory / "pending.json"
        self.candidate = candidate
        self.files = {BASE: base_files, candidate: candidate_files}
        # This first qualified transition changes the launcher only. Broader code,
        # migration or dependency changes need their own compatibility rehearsal.
        require(base_files[LAUNCHER] != candidate_files[LAUNCHER], "identical launchers")
        for group in (base_files, candidate_files):
            require(group.keys() == base_files.keys(), "file layout changed")
        require(
            all(
                candidate_files[n] == v
                for n, v in base_files.items()
                if n not in {LAUNCHER, "README.md"}
            ),
            "transition not qualified",
        )
        verify_runtime(install, base_files, legacy=True)

    def prepare(self, version):
        target = self.directory / version
        files = self.files[version]
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=self.directory) as stage:
                tree = Path(stage) / "runtime"
                tree.mkdir(mode=0o755)
                for name, data in runtime_files(files).items():
                    out = tree / name
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with out.open("xb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fchmod(stream.fileno(), 0o644)
                        os.fsync(stream.fileno())
                for folder, _, _ in os.walk(tree, topdown=False):
                    Path(folder).chmod(0o755)
                    synced(folder)
                tree.rename(target)
            synced(self.directory)
        verify_runtime(target, files)

    def current(self):
        if not self.runner.is_symlink():
            require(
                self.runner.is_file() and self.runner.read_bytes() == self.files[BASE][LAUNCHER],
                "unrecognized installed launcher",
            )
            return BASE
        require(
            self.runner.readlink() == Path("releases") / self.candidate / LAUNCHER,
            "unrecognized active release",
        )
        return self.candidate

    def select(self, version):
        self.prepare(version)
        with tempfile.TemporaryDirectory(dir=self.install) as stage:
            tmp = Path(stage) / "next"
            if version == BASE:
                os.link(self.directory / BASE / LAUNCHER, tmp)
            else:
                tmp.symlink_to(Path("releases") / version / LAUNCHER)
            os.replace(tmp, self.runner)
        synced(self.install)

    def switch(self, target, service):
        require(target in self.files, "unqualified target")
        self.prepare(target)
        current = self.current()
        self.prepare(current)
        if self.pending.exists():
            pending = json.loads(self.pending.read_bytes())
            self.restore(pending, service)
            current = self.current()
        identity = service.health(current, self.files[current][LAUNCHER])
        if current == target:
            return
        record = {"previous": current, "endpoint": identity}
        write_record(self.pending, record)
        try:
            self.select(target)
            service.restart()
            require(
                service.health(target, self.files[target][LAUNCHER]) == identity,
                "endpoint or certificate changed",
            )
        except BaseException:
            self.restore(record, service)
            raise
        self.pending.unlink()
        synced(self.directory)

    def restore(self, record, service):
        old = record["previous"]
        self.select(old)
        service.restart()
        require(
            service.health(old, self.files[old][LAUNCHER]) == record["endpoint"],
            "recovery needs operator attention",
        )
        self.pending.unlink()
        synced(self.directory)


def control(path, operation):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        client.sendall((json.dumps({"operation": operation}) + "\n").encode())
        with client.makefile("rb") as reader:
            return json.loads(reader.readline(100000))


def pinned_endpoint(endpoint):
    url = urlsplit(endpoint["endpoint"])
    require(
        url.scheme == "https"
        and ipaddress.ip_address(url.hostname).is_private
        and re.fullmatch("[0-9a-f]{64}", endpoint["sha256"]),
        "invalid local endpoint",
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection((url.hostname, url.port), timeout=3) as sock,
        context.wrap_socket(sock, server_hostname=url.hostname) as tls,
    ):
        require(sha(tls.getpeercert(binary_form=True)) == endpoint["sha256"], "TLS mismatch")
    return endpoint


class Service:
    def __init__(self, control_path):
        self.control = control_path

    def restart(self):
        try:
            subprocess.run(["systemctl", "restart", UNIT], check=True, timeout=150)
        except subprocess.CalledProcessError:
            result = subprocess.check_output(
                ["systemctl", "show", "--value", "--property=Result", UNIT], text=True
            ).strip()
            if result != "start-limit-hit":
                raise
            subprocess.run(["systemctl", "reset-failed", UNIT], check=True)
            subprocess.run(["systemctl", "restart", UNIT], check=True, timeout=150)

    def command(self, operation):
        return control(self.control, operation)

    def health(self, version, launcher):
        for _ in range(100):
            try:
                endpoint = pinned_endpoint(self.command("endpoint"))
                reported = self.command("release")
                expected = (
                    {"error": "operator_request_rejected"}
                    if version == BASE
                    else {"launcher_sha256": sha(launcher)}
                )
                require(reported == expected, "running launcher mismatch")
                return endpoint
            except (ValueError, KeyError, OSError):
                time.sleep(0.2)
        raise RuntimeError("running release did not confirm its version and TLS endpoint")


@contextlib.contextmanager
def install_lock(path):
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("update", "rollback"))
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    require(
        os.geteuid() == 0 and args.sha256 == CANDIDATE,
        "requires administrator and the qualified candidate digest",
    )
    old, fingerprint = read_bundle(args.baseline, BASE)
    new, _ = read_bundle(args.candidate, args.sha256)
    with install_lock(Path("/run/lock/satori-mobile-installer.lock")):
        require(
            (INSTALL / ".satori-install").read_text().strip() == fingerprint
            and (INSTALL / ".studio-deployment").read_text().strip() == BASE
            and (INSTALL / "install-complete").is_file(),
            "unknown base install",
        )
        require(Path("/etc/systemd/system", UNIT).read_bytes() == old[UNIT], "base unit differs")
        profile = Path("/var/lib/satori-mobile/profile")
        require(
            profile.resolve() == profile and profile.is_dir() and (profile / "satori.db").is_file(),
            "existing profile required",
        )
        versions = Releases(INSTALL, old, new, args.sha256)
        target = BASE if args.operation == "rollback" else args.sha256
        versions.switch(target, Service(CONTROL))
        print(json.dumps({"active_release_sha256": target, "tls_verified": True}))


if __name__ == "__main__":
    main()
