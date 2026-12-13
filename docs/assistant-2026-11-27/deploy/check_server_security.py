"""Read local host configuration over the existing pinned SSH connection."""

import datetime
import ipaddress
import json
import os
import platform
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


def read_command(*args):
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=10, env={**os.environ, "LC_ALL": "C"}
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def file_mode(path):
    try:
        info = Path(path).lstat()
    except OSError:
        return None
    return {"uid": info.st_uid, "gid": info.st_gid, "mode": oct(stat.S_IMODE(info.st_mode))}


def listeners():
    rows = read_command("ss", "-H", "-lntu")
    if rows is None:
        return None
    found = set()
    for row in rows.splitlines():
        proto, _, _, _, address, *_ = row.split()
        host, port = address.rsplit(":", 1)
        host = host.strip("[]").split("%")[0]
        scope = "wildcard"
        if host != "*":
            ip = ipaddress.ip_address(host)
            if not ip.is_unspecified:
                scope = "loopback" if ip.is_loopback else "non_loopback"
        found.add((proto, int(port), scope))
    return [
        {"protocol": proto, "port": port, "bind": scope} for proto, port, scope in sorted(found)
    ]


def ssh_policy(user="root"):
    peer = os.environ.get("SSH_CONNECTION", "").split()
    args = ["/usr/sbin/sshd", "-T"]
    if len(peer) == 4:
        args += ["-C", f"user={user},addr={peer[0]},host={peer[0]},laddr={peer[2]},lport={peer[3]}"]
    config = read_command(*args)
    if config is None:
        return None
    keys = {
        "permitrootlogin",
        "passwordauthentication",
        "pubkeyauthentication",
        "kbdinteractiveauthentication",
        "authenticationmethods",
    }
    return {
        k.lower(): v
        for k, v in (line.split(maxsplit=1) for line in config.splitlines() if " " in line)
        if k.lower() in keys
    }


def unit(name):
    import grp

    fields = "ActiveState,User,Group,MainPID,NoNewPrivileges,ProtectSystem,ProtectHome"
    output = read_command("systemctl", "show", name, "--property=" + fields)
    if not output:
        return None
    settings = dict(row.split("=", 1) for row in output.splitlines() if "=" in row)
    pid = settings.pop("MainPID", "")
    if pid.isdigit() and int(pid) > 0:
        try:
            status = Path(f"/proc/{pid}/status").read_text().splitlines()
            for row in status:
                if row.startswith("Uid:"):
                    settings["effective_uid"] = int(row.split()[2])
                if row.startswith("CapEff:"):
                    settings["effective_capabilities_hex"] = row.split()[1]
                if row.startswith("Groups:"):
                    memberships = {int(gid) for gid in row.split()[1:]}
                    settings["privileged_supplementary_groups"] = [
                        group.gr_name
                        for group in grp.getgrall()
                        if group.gr_gid in memberships
                        and group.gr_name
                        in {"root", "sudo", "docker", "lxd", "incus-admin", "disk"}
                    ]
        except OSError:
            pass
    return settings


def studio_account(user):
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
        return None

    # Check access bits as the service account, without reading any profile bytes.
    def permits(flag, path):
        try:
            probe = subprocess.run(
                ["/usr/sbin/runuser", "-u", user, "--", "/usr/bin/test", flag, path],
                capture_output=True,
                timeout=5,
            )
            if probe.returncode in (0, 1) and not probe.stderr:
                return probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None

    sudo = None
    try:
        rules = subprocess.run(
            ["/usr/bin/sudo", "-n", "-l", "-U", user],
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
            timeout=5,
        )
        if rules.returncode == 0 and "may run the following commands" in rules.stdout:
            sudo = True
        elif "not allowed to run sudo" in rules.stdout + rules.stderr:
            sudo = False
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {
        "can_enter_satori_profile": permits("-x", "/var/lib/satori-mobile/profile"),
        "can_connect_satori_control_by_file_mode": permits("-w", "/run/satori-mobile/control.sock"),
        "can_write_docker_socket": permits("-w", "/var/run/docker.sock"),
        "sudo_rule_listed": sudo,
    }


def audit(expected):
    if platform.system() != "Linux" or socket.gethostname() != expected:
        raise ValueError("Сервер не совпал с сохранённым профилем")  # noqa: RUF001 Russian text
    ufw = read_command("/usr/sbin/ufw", "status", "verbose")
    nft = read_command("/usr/sbin/nft", "-j", "list", "ruleset")
    chains = None
    if nft:
        chains = [
            {"family": c.get("family"), "policy": c.get("policy")}
            for entry in json.loads(nft)["nftables"]
            for c in [entry.get("chain", {})]
            if c.get("hook") == "input"
        ]
    apt = read_command("apt-config", "shell", "scheduled", "APT::Periodic::Unattended-Upgrade")
    running = read_command(
        "systemctl",
        "list-units",
        "--type=service",
        "--state=running",
        "--plain",
        "--no-legend",
        "--no-pager",
        "ai-studio*.service",
    )
    studio = [row.split()[0] for row in (running or "").splitlines() if row.strip()]
    studio_units = {name: unit(name) for name in studio}
    users = {values.get("User") or "root" for values in studio_units.values() if values}
    return {
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),  # noqa: UP017 runs on the server system Python
        "satori": unit("satori-mobile.service"),
        "studio": studio_units if running is not None else None,
        "studio_account_checks": {user: studio_account(user) for user in sorted(users)},
        "satori_paths": {
            path: file_mode(path)
            for path in (
                "/var/lib/satori-mobile",
                "/var/lib/satori-mobile/profile",
                "/run/satori-mobile/control.sock",
            )
        },
        "local_listeners": listeners(),
        "ssh_root_from_this_connection": ssh_policy(),
        "ssh_admin_from_this_connection": ssh_policy("satori-admin"),
        "ufw": None
        if ufw is None
        else [row for row in ufw.splitlines() if row.startswith(("Status:", "Default:"))],
        "nft_input_chains": chains,
        "apt_periodic_unattended_upgrade": apt,
        "apt_daily_upgrade_timer": read_command(
            "systemctl", "show", "apt-daily-upgrade.timer", "-p", "ActiveState", "--value"
        ),
        "reboot_requested": Path("/var/run/reboot-required").exists(),
    }


def from_mac():
    entry_dir = Path(__file__).resolve().parent
    folder = (
        entry_dir
        if (entry_dir / "ssh-target.json").is_file()
        else (
            entry_dir.parents[2] / "var/artifacts/daily-assistant-20261118/studio-server-20261127"
        )
    )
    profile = json.loads((folder / "ssh-target.json").read_text())
    if (folder / "ssh-admin-verified.json").is_file() or profile.get("user") == "satori-admin":
        entry = Path(__file__).with_name("admin_ssh.py")
        subprocess.run(
            [sys.executable, "-I", "-B", str(entry), "audit", "--folder", str(folder)], check=True
        )
        return
    user, address, expected = (profile[k] for k in ("user", "address", "hostname"))
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", user) or not all(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", v) for v in (address, expected)
    ):
        raise ValueError("Неверный профиль проекта")
    ssh = [
        "/usr/bin/ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "ConnectTimeout=6",
        "-i",
        str(Path.home() / ".ssh/studio_key"),
        user + "@" + address,
    ]
    result = subprocess.run(
        [*ssh, "/usr/bin/python3 -I -B - --on-server " + shlex.quote(expected)],
        input=Path(__file__).read_bytes(),
        stdout=subprocess.PIPE,
        timeout=90,
        check=True,
    )
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not data.get("checked_at") or "local_listeners" not in data:
        raise ValueError("Сервер не вернул отчёт")
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as out:
        json.dump(data, out, indent=2)
        out.write("\n")
    os.replace(out.name, folder / "host-security.json")
    print("Проверка завершена. Результат сохранён в проекте Сатори.")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--on-server":
            print(json.dumps(audit(sys.argv[2])))
        else:
            from_mac()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Проверка не завершена ({type(exc).__name__}).")
