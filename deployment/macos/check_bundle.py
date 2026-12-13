"""Run the packaged worker on an empty temporary profile, without a provider request."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path


def check(bundle: Path) -> None:
    subprocess.run(["codesign", "--verify", "--deep", "--strict", bundle], check=True)
    contents = bundle.resolve(strict=True) / "Contents"
    commands = ("initialize", "shutdown")
    frames = "".join(json.dumps({"id": name, "command": name}) + "\n" for name in commands)
    with tempfile.TemporaryDirectory(prefix="satori-bundle-check-") as tmp:
        worker = subprocess.run(
            [
                contents / "MacOS/Satori",
                "--worker",
                "--repository-directory",
                contents / "Resources",
                "--data-directory",
                Path(tmp).resolve() / "empty",
                "--runtime-provider",
                "local",
            ],
            cwd=tmp,
            input=frames,
            text=True,
            capture_output=True,
            check=True,
            timeout=90,
        )
        replies = [json.loads(line) for line in worker.stdout.splitlines()]
        for name, reply in zip(commands, replies, strict=True):
            if reply.get("event") != "result" or reply.get("id") != name:
                raise RuntimeError(f"worker failed at {name}")
        if replies[0]["data"]["activated"] or not replies[1]["data"]["closed"]:
            raise RuntimeError("unexpected temporary profile lifecycle")
    print("Verified signature, fresh profile startup and worker shutdown.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    check(parser.parse_args().bundle)
