"""Print a read-only resource receipt for the existing Studio host. Uses the system Python."""

import datetime
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path


def run(*args):
    try:
        value = subprocess.run(args, capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return value.stdout.strip() if value.returncode == 0 else None


def mem():
    return {
        k.rstrip(":"): int(v) // 1024
        for k, v, *_ in (line.split() for line in Path("/proc/meminfo").read_text().splitlines())
    }


def cpu():
    row = Path("/proc/stat").read_text().splitlines()[0].split()
    values = [int(count) for count in row[1:9]]
    return sum(values), values[3] + values[4]


def snapshot():
    state = mem()
    total, idle = cpu()
    return state["MemAvailable"], state["SwapFree"], total, idle


def main():
    hostname = platform.node()
    services = (
        run(
            "systemctl",
            "list-units",
            "--type=service",
            "--state=running",
            "--no-legend",
            "--plain",
            "--no-pager",
            "ai-studio*.service",
        )
        or ""
    )
    units = sorted(row.split()[0] for row in services.splitlines() if row.strip())
    studio_marker = (
        Path("/etc/ai-studio/edis-live").exists() or Path("/opt/ai-studio/releases").is_dir()
    )
    must_identify = (
        len(sys.argv) == 2
        and (hostname == sys.argv[1] or studio_marker)
        and any(
            unit in units
            for unit in (
                "ai-studio-api.service",
                "ai-studio-worker.service",
                "ai-studio-dashboard.service",
            )
        )
    )
    measured = [snapshot()]
    for _ in range(4):
        time.sleep(2)
        measured.append(snapshot())
    idle_rates = [
        round(100 * (b[3] - a[3]) / max(1, b[2] - a[2]), 1)
        for a, b in zip(measured, measured[1:])  # noqa: B905, RUF007 runs on the server system Python
    ]
    free_mib = min(sample[0] for sample in measured)
    core_count = os.cpu_count() or 1
    storage = {
        p: shutil.disk_usage(p).free // (1024 * 1024)
        for p in ("/opt", "/var/lib", "/tmp")
        if Path(p).is_dir()
    }
    # The bundle creates its venv with --without-pip and supplies its own pip wheel.
    python = run(
        "python3.12",
        "-I",
        "-B",
        "-c",
        "import sqlite3, ssl, sys, venv; print('.'.join(map(str, sys.version_info[:2])))",
    )
    load = [round(v, 2) for v in os.getloadavg()]
    systemd = run("systemctl", "--version")
    receipt = {
        "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),  # noqa: UP017 runs on the server system Python
        "host": hostname,
        "studio_layout_identified": studio_marker,
        "studio_units_active": units,
        "studio_host_confirmed": must_identify,
        "architecture": platform.machine(),
        "systemd": systemd.splitlines()[0] if systemd else None,
        "systemd_booted": Path("/run/systemd/system").is_dir(),
        "runtime_python312": python == "3.12",
        "openssl": run("/usr/bin/openssl", "version"),
        "cpu_count": core_count,
        "load_1_5_15": load,
        "cpu_idle_percent_samples": idle_rates,
        "memory_total_mib": mem()["MemTotal"],
        "memory_available_min_mib": free_mib,
        "swap_free_min_mib": min(v[1] for v in measured),
        "disk_available_mib": storage,
    }
    # The envelope is a deployment choice for a calendar-only trial.
    # It is never a live CPU/RAM guarantee.
    checks = {
        "studio_identity": must_identify,
        "tested_platform": platform.system() == "Linux"
        and platform.machine() == "x86_64"
        and bool(systemd)
        and receipt["systemd_booted"],
        "python_and_openssl": python == "3.12" and bool(receipt["openssl"]),
        "memory_headroom": free_mib >= 640,
        "storage_headroom": bool(storage) and min(storage.values()) >= 1536,
        "cpu_headroom": min(idle_rates) >= 30 and load[1] <= max(1, core_count),
    }
    receipt["trial_checks"] = checks
    receipt["all_trial_checks_passed"] = all(checks.values())
    print(json.dumps(receipt, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
