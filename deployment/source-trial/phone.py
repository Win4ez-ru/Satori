"""Owner-enabled private test gateway using the normal Satori mobile HTTPS protocol."""

import asyncio
import hashlib
import ipaddress
import json
import os
import ssl
import threading
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from accounts import SourceError, need

from satori.application.assistant.meeting_calendar import MeetingCalendarCheck
from satori.desktop.backend import DesktopBackend
from satori.desktop.mobile_gateway.contracts import GatewayFault
from satori.desktop.mobile_gateway.tls import TLSIdentity, allowed_bind
from satori.infrastructure.assistant.caldav_transport import (
    CalDAVCredentials,
    ICloudHTTPSCalDAVTransport,
)
from satori.server.mobile_operator import MobileOperator
from satori.server.runtime import HeadlessRuntime


def forwarded_identity():
    host = os.environ.get("SATORI_HTTPS_HOST")
    if host is None:
        return None
    address = ipaddress.IPv4Address(host)
    need(address.is_global and not address.is_multicast, "invalid_https_host")
    folder = Path(os.environ["CREDENTIALS_DIRECTORY"])
    certificate = folder / "https-server-cert"
    der = ssl.PEM_cert_to_DER_cert(certificate.read_text(encoding="ascii"))
    return TLSIdentity(
        certificate,
        folder / "https-server-key",
        str(address),
        hashlib.sha256(der).hexdigest(),
        folder / "https-client-ca",
    )


class Phone:
    def __init__(self, vault, telegram, lock, code):
        self.vault, self.telegram, self.lock, self.code = vault, telegram, lock, code
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.operator = None
        self.runtime = None

    def wait(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=65)

    def selection(self):
        selected = self.telegram.configured()
        need(selected["account"] and selected["peer"], "telegram_select_chat_first")

        def guard():
            # All local changes replace the entire immutable-by-convention stored record.
            need(self.vault.values.get("telegram") is selected, "telegram_selection_changed")

        def read_source(check):
            with self.lock:
                guard()
                change = self.telegram.read_change(check)
                guard()
                if change is None:
                    return None
                day, clock = change.calendar_slot
                return MeetingCalendarCheck(
                    day,
                    "Europe/Moscow",
                    clock,
                    from_message=True,
                    change=change,
                    peer_label=selected.get("search_title") or selected.get("username"),
                    disputed=change.status.startswith("proposed_"),
                    offer_creation=change.status == "confirmed",
                )

        async def read(before_read):
            loop = asyncio.get_running_loop()
            valid = threading.Event()
            valid.set()

            async def admit():
                need(valid.is_set(), "meeting_request_retired")
                before_read()

            def check():
                asyncio.run_coroutine_threadsafe(admit(), loop).result(timeout=4)

            try:
                return await asyncio.to_thread(read_source, check)
            finally:
                valid.clear()

        return read, guard

    async def start(self, config, *, first):
        if self.operator is not None:
            return self.operator.gateway.endpoint()
        profile = self.vault.root / "phone-profile"
        if not profile.exists():
            need(first, "existing_phone_profile_required")
            profile.mkdir(mode=0o700)
        if not (profile / "satori.db").exists():
            need(first and not any(profile.iterdir()), "existing_phone_profile_required")
            backend = DesktopBackend(profile, self.code)
            try:
                backend.open()
                backend.activate()
                backend.new_session()
            finally:
                await backend.close()
        credentials = CalDAVCredentials(config["user"], config["password"])
        credentials.authorization()
        runtime = HeadlessRuntime(profile, self.code, mobile_calendar_only=True)
        await runtime.start()
        try:
            identity = forwarded_identity()
            namespace = "gateway-" + UUID(config["namespace"]).hex + ("-https" if identity else "")
            operator = MobileOperator(
                runtime,
                profile / namespace,
                timezone="Europe/Moscow",
                private_bind="127.0.0.1" if identity else config["bind"],
                port=18767 if identity else 18766,
                forwarded_identity=identity,
                calendar_http=(
                    str(uuid5(NAMESPACE_URL, "satori/icloud/" + credentials.username.casefold())),
                    ICloudHTTPSCalDAVTransport(lambda: credentials),
                ),
                meeting_selection=self.selection,
            )
            operator.gateway.start()
        except BaseException:
            await runtime.close()
            raise
        self.runtime, self.operator = runtime, operator
        return operator.gateway.endpoint()

    def configure(self, bind, user, password):
        address = allowed_bind(bind, lan_enabled=bind != "127.0.0.1")
        need("phone" not in self.vault.values, "phone_already_configured")
        config = {"bind": address, "user": user, "password": password, "namespace": uuid4().hex}
        endpoint = self.wait(self.start(config, first=True))
        self.vault.set("phone", config)
        return endpoint

    def resume(self):
        config = self.vault.values.get("phone")
        need(config, "phone_not_configured")
        return self.wait(self.start(config, first=False))

    def command(self, data):
        allowed = {
            "endpoint",
            "sessions",
            "device",
            "pair-meeting",
            "calendar-catalog",
            "calendar-enable",
            "calendar-disable",
            "revoke-device",
        }
        need(isinstance(data, dict) and data.get("operation") in allowed, "invalid_phone_command")
        self.resume()
        try:
            return self.wait(self.operator.execute(json.dumps(data)))
        except GatewayFault as exc:
            if data["operation"] == "device" and exc.code in {"device_revoked", "device_expired"}:
                raise SourceError("phone_pairing_required") from None
            raise SourceError("phone_" + exc.code) from None

    async def halt(self):
        if self.operator is not None:
            self.operator.revoke_calendar()
            await self.operator.gateway.close()
            await self.runtime.close()
            self.operator = self.runtime = None

    def close(self):
        try:
            self.wait(self.halt())
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)
            if not self.thread.is_alive():
                self.loop.close()
