"""Persistent authorizations for the isolated Satori test service."""

import base64
import hashlib
import http.client
import json
import os
import re
import ssl
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlencode

from cryptography.fernet import Fernet
from pydantic import SecretStr

from satori.infrastructure.gmail.contracts import GMAIL_SCOPES, GmailError
from satori.infrastructure.gmail.http import (
    PROFILE_URL,
    REVOKE_URL,
    TOKEN_URL,
    USERINFO_URL,
    GoogleHTTP,
)


class SourceError(ValueError):
    """Only fixed, operator-safe codes may cross the service boundary."""


def need(ok, code):
    if not ok:
        raise SourceError(code)


def secret(value):
    need(
        type(value) is str and 0 < len(value) <= 8192 and all(33 <= ord(c) <= 126 for c in value),
        "invalid_provider_response",
    )
    return value


class Vault:
    def __init__(self, root, key):
        self.root = root
        need(
            root.is_dir()
            and not root.is_symlink()
            and root.stat().st_uid == os.geteuid()
            and not root.stat().st_mode & 0o077,
            "private_state_required",
        )
        self.path = root / "accounts.v1"
        need(len(key) == 32, "missing_vault_key")
        self.cipher = Fernet(base64.urlsafe_b64encode(key))
        self.values = {}
        if self.path.exists():
            need(not self.path.is_symlink() and self.path.stat().st_size <= 131072, "invalid_vault")
            self.values = json.loads(self.cipher.decrypt(self.path.read_bytes()))
            need(isinstance(self.values, dict), "invalid_vault")

    def set(self, name, value):
        updated = self.values.copy()
        if value is None:
            updated.pop(name, None)
        else:
            updated[name] = value
        encrypted = self.cipher.encrypt(json.dumps(updated).encode())
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as handle:
            tmp = Path(handle.name)
            try:
                handle.write(encrypted)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(tmp, self.path)
                self.values = updated
                fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                tmp.unlink(missing_ok=True)


def refresh_grant(form):
    # Dedicated refresh endpoint. The foreground desktop transport retains its original allowlist.
    conn = http.client.HTTPSConnection(
        "oauth2.googleapis.com", timeout=12, context=ssl.create_default_context()
    )
    try:
        conn.request(
            "POST", "/token", urlencode(form), {"Content-Type": "application/x-www-form-urlencoded"}
        )
        response = conn.getresponse()
        raw = response.read(32769)
        need(len(raw) <= 32768, "invalid_provider_response")
        if response.status == 400 and json.loads(raw).get("error") == "invalid_grant":
            raise SourceError("gmail_reauthorization_required")
        need(response.status == 200, "google_temporarily_unavailable")
        return json.loads(raw)
    finally:
        conn.close()


class Gmail:
    def __init__(self, vault, http=None, refresh=refresh_grant):
        self.vault, self.http, self.refresh = vault, http or GoogleHTTP(), refresh

    def request(self, method, url, **kwargs):
        try:
            raw = self.http.request(
                method, url, cancel=threading.Event(), max_bytes=32768, **kwargs
            )
        except GmailError as exc:
            stage = {TOKEN_URL: "token", USERINFO_URL: "identity", REVOKE_URL: "revoke"}.get(
                url, "mailbox"
            )
            raise SourceError(f"gmail_{stage}_{exc.code}") from None
        return json.loads(raw) if raw else {}

    def identity(self, response, *, initial):
        need(
            response.get("token_type") == "Bearer"
            and type(response.get("expires_in")) is int
            and 0 < response["expires_in"] <= 86400,
            "invalid_provider_response",
        )
        # OAuth allows scope to be omitted when it is unchanged on refresh, RFC 6749 §5.1.
        if initial or "scope" in response:
            scopes = {
                "email" if s == "https://www.googleapis.com/auth/userinfo.email" else s
                for s in str(response.get("scope", "")).split()
            }
            need(scopes == GMAIL_SCOPES, "gmail_scope_rejected")
        access = SecretStr(secret(response.get("access_token")))
        user = self.request("GET", USERINFO_URL, token=access)
        sub = user.get("sub")
        need(
            isinstance(sub, str)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,255}", sub)
            and user.get("iss", "accounts.google.com")
            in {"accounts.google.com", "https://accounts.google.com"},
            "gmail_account_mismatch",
        )
        return sub, access

    def mailbox(self, access):
        result = self.request("GET", PROFILE_URL + "?fields=emailAddress", token=access)
        address = result.get("emailAddress")
        need(
            type(address) is str
            and len(address) <= 320
            and re.fullmatch(r"[^\s@\x00-\x1f]+@[^\s@\x00-\x1f]+", address),
            "gmail_profile_invalid",
        )
        return address

    def enroll(self, form, expected_account):
        need("gmail" not in self.vault.values, "gmail_already_connected")
        need(
            isinstance(expected_account, str) and 0 < len(expected_account) <= 320,
            "gmail_account_required",
        )
        need(
            type(form) is dict
            and set(form)
            == {"client_id", "client_secret", "grant_type", "redirect_uri", "code", "code_verifier"}
            and form["grant_type"] == "authorization_code",
            "invalid_enrollment",
        )
        data = self.request("POST", TOKEN_URL, form=form)
        sub, access = self.identity(data, initial=True)
        address = self.mailbox(access)
        need(address.casefold() == expected_account.strip().casefold(), "wrong_test_gmail_selected")
        grant = {
            "sub": sub,
            "client_id": form["client_id"],
            "client_secret": form["client_secret"],
            "refresh_token": secret(data.get("refresh_token")),
        }
        self.vault.set("gmail", grant)
        return {"account": address}

    def check(self):
        grant = self.vault.values.get("gmail")
        need(grant, "gmail_not_connected")
        try:
            data = self.refresh(
                {k: grant[k] for k in ("client_id", "client_secret", "refresh_token")}
                | {"grant_type": "refresh_token"}
            )
        except SourceError as exc:
            if exc.args == ("gmail_reauthorization_required",):
                self.vault.set("gmail", None)
            raise
        sub, access = self.identity(data, initial=False)
        need(sub == grant["sub"], "gmail_account_mismatch")
        if "refresh_token" in data:
            self.vault.set("gmail", {**grant, "refresh_token": secret(data["refresh_token"])})
        return {"account": self.mailbox(access)}

    def disconnect(self):
        grant = self.vault.values.get("gmail")
        self.vault.set("gmail", None)
        if grant:
            try:
                self.request("POST", REVOKE_URL, form={"token": grant["refresh_token"]})
            except Exception:
                return {"disconnected": True, "provider_revocation_confirmed": False}
        return {"disconnected": True, "provider_revocation_confirmed": bool(grant)}


def binding_id(value):
    return hashlib.sha256(str(value).encode()).hexdigest()
