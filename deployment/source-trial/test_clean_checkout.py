"""A clean checkout has neither a simulator app nor an old artifacts directory."""

import subprocess
from pathlib import Path

import prepare_iphone
import pytest


@pytest.mark.parametrize("name", ["Connect-HTTPS-iPhone.command", "Connect-Test-Accounts.command"])
def test_operator_help_from_outside_checkout_without_local_venv(tmp_path, name):
    entry = Path(__file__).resolve().with_name(name)
    result = subprocess.run(
        [entry, "--help"], cwd=tmp_path, text=True, capture_output=True, check=True
    )
    assert "usage:" in result.stdout


def test_phone_preparation_creates_only_new_output_directories(tmp_path):
    target = tmp_path / "clean" / "derived" / "project"
    project = prepare_iphone.prepare(target)
    assert (project / "project.pbxproj").is_file()
    assert prepare_iphone.prepare(target) == project


def test_simulator_builds_from_current_checkout_without_booting_a_device(tmp_path):
    root = Path(__file__).resolve().parents[2]
    output = tmp_path / "new build"
    result = subprocess.run(
        [root / "clients/ios/scripts/Open-Satori.command", "build", output],
        text=True,
        capture_output=True,
        check=True,
    )
    bundle = output / "Build/Products/Debug-iphonesimulator/Satori.app"
    assert result.stdout.strip().splitlines()[-1] == str(bundle)
    assert (bundle / "Info.plist").is_file()
    subprocess.run(["codesign", "--verify", "--strict", bundle], check=True)
