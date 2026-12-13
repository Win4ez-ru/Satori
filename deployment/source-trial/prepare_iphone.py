"""Prepare a separate Xcode app identity, preserving the owner's existing iPhone pairing."""

import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ORIGINAL = ROOT / "clients/ios"
TARGET = ROOT / "var/artifacts/daily-assistant-20261118/ios-source-trial"


def project_revision():
    digest = hashlib.sha256()
    project = ORIGINAL / "Satori.xcodeproj"
    for source in [
        ORIGINAL / "App/Info.plist",
        project / "project.pbxproj",
        *sorted((project / "xcshareddata").rglob("*")),
    ]:
        if source.is_file():
            digest.update(
                source.relative_to(ORIGINAL).as_posix().encode() + b"\0" + source.read_bytes()
            )
    # App entries are linked individually. A new resource also needs a link.
    for entry in sorted((ORIGINAL / "App").iterdir()):
        if not entry.name.startswith("."):
            digest.update(entry.name.encode() + b"\0")
    return digest.hexdigest()


def prepare(target):
    revision = project_revision()
    marker = target / ".satori-source-trial"
    if marker.is_file() and marker.read_text().strip() != revision:
        # Preserve signing settings and manual changes in earlier Xcode projects.
        target = target.with_name(f"{target.name}-{revision[:12]}")
    project = target / "Satori.xcodeproj"
    # actool needs the actual asset catalog directory on device builds.
    catalog = os.path.relpath(ORIGINAL / "App/Assets.xcassets", target.resolve() / "App")
    asset_ref = f'path = "{catalog}";'
    if target.exists():
        if not (target / ".satori-source-trial").is_file():
            raise ValueError("Unrecognized test project directory")
        settings = project / "project.pbxproj"
        current = settings.read_text()
        if "path = Assets.xcassets;" in current:
            with tempfile.NamedTemporaryFile(mode="w", dir=project, delete=False) as updated:
                updated.write(current.replace("path = Assets.xcassets;", asset_ref))
            os.replace(updated.name, settings)
        return project
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / "trial"
        stage.mkdir()
        for name in ("Package.swift", "Sources", "Tests", "AppTests", "UITests"):
            (stage / name).symlink_to(ORIGINAL / name)
        app = stage / "App"
        app.mkdir()
        for entry in (ORIGINAL / "App").iterdir():
            if entry.name == "Info.plist":
                info = plistlib.loads(entry.read_bytes())
                info["CFBundleDisplayName"] = "Сатори Тест"
                (app / entry.name).write_bytes(plistlib.dumps(info))
            elif not entry.name.startswith("."):
                (app / entry.name).symlink_to(entry)
        source = ORIGINAL / project.name
        dest = stage / project.name
        dest.mkdir()
        shutil.copytree(source / "xcshareddata", dest / "xcshareddata")
        pbx = (source / "project.pbxproj").read_text()
        if "local.satori.schedule" not in pbx:
            raise ValueError("Unrecognized project identifier")
        (dest / "project.pbxproj").write_text(
            pbx.replace("local.satori.schedule", "local.satori.sourcestrial").replace(
                "path = Assets.xcassets;", asset_ref
            )
        )
        (stage / ".satori-source-trial").write_text(revision + "\n")
        os.rename(stage, target)
    return project


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    path = prepare(TARGET)
    if args.open:
        subprocess.run(["/usr/bin/open", "-a", "Xcode", str(path)], check=True)
    else:
        print(path)
