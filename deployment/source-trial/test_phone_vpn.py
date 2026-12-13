import base64
import io
import shlex
import subprocess
from contextlib import nullcontext

import phone_vpn
import pytest


@pytest.mark.parametrize("key", ["", "x" * 44, "x; echo test", "A" * 43 + "="])
def test_rejects_invalid_peer_key(key):
    with pytest.raises(ValueError, match="WireGuard"):
        phone_vpn.public_key(key)


@pytest.mark.parametrize("mode", [None, "--status", "--diagnose"])
def test_owner_launcher(monkeypatch, mode):
    key = base64.b64encode(bytes(range(32))).decode()
    calls = []
    monkeypatch.setattr(phone_vpn.sys, "argv", ["vpn", mode] if mode else ["vpn"])
    terminal = io.StringIO("" if mode else key + "\n")
    monkeypatch.setattr(terminal, "isatty", lambda: True)
    monkeypatch.setattr(phone_vpn.sys, "stdin", terminal)
    monkeypatch.setattr(phone_vpn.admin, "host_profile", lambda _: ("192.0.2.1", "fixture"))
    monkeypatch.setattr(phone_vpn.admin, "session", lambda *_: nullcontext(None))
    monkeypatch.setattr(phone_vpn.admin, "remote", lambda _, cmd, **kw: calls.append((cmd, kw)))
    phone_vpn.main()
    ((cmd, options),) = calls
    args = shlex.split(cmd)
    assert args[:5] == ["sudo", "-k", "--", "/bin/bash", "-c"]
    expected = ["satori-phone", "fixture", "192.0.2.1", "" if mode else key]
    if mode == "--diagnose":
        expected.append("diagnose")
    assert args[6:] == expected
    assert options == {"interactive": True}
    subprocess.run(["/bin/bash", "-n"], input=args[5], text=True, check=True)
