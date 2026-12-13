"""Local operator controls for one paired phone and a selected, temporary iCloud read."""

import asyncio
import json
import os
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, TextIO
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field

from satori.application.assistant.calendar import CalendarAccessCoordinator
from satori.application.assistant.calendar_actions_contracts import CalendarActionScope
from satori.application.assistant.contracts import LocalPrincipal
from satori.application.assistant.dialogue_contracts import CalendarDialogueAudit
from satori.application.assistant.meeting_calendar import MeetingCalendarCheck
from satori.application.assistant.read_service import CalendarReadBinding
from satori.desktop.mobile_gateway.contracts import GatewayFault, ScopeBinding
from satori.desktop.mobile_gateway.tls import TLSIdentity
from satori.infrastructure.assistant.caldav import ICloudCalDAVAdapter
from satori.infrastructure.assistant.caldav_transport import (
    CalDAVCredentials,
    CalDAVHTTP,
    ICloudHTTPSCalDAVTransport,
)
from satori.server.mobile_gateway import LoopbackMobileGateway
from satori.server.mobile_meeting_create import MobileMeetingWriter
from satori.server.runtime import HeadlessCommand, HeadlessError, HeadlessRuntime


class CalendarSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    operation: Literal["calendar-enable"]
    catalog_id: UUID
    device_id: UUID
    session_id: UUID
    indices: list[int] = Field(min_length=1, max_length=32)
    minutes: int = Field(ge=1, le=60)
    with_meeting: bool = False
    allow_meeting_create: bool = False
    create_target_index: int | None = Field(default=None, ge=1)


def icloud_http() -> tuple[str, CalDAVHTTP]:
    credentials = CalDAVCredentials(
        os.environ.get("SATORI_ICLOUD_USERNAME", ""),
        os.environ.get("SATORI_ICLOUD_APP_PASSWORD", ""),
    )
    credentials.authorization()
    account = str(uuid5(NAMESPACE_URL, "satori/icloud/" + credentials.username.casefold()))
    return account, ICloudHTTPSCalDAVTransport(lambda: credentials)


class MobileOperator:
    """Trusted private IPC. The network handler cannot call these account controls."""

    def __init__(
        self,
        runtime: HeadlessRuntime,
        namespace: Path,
        *,
        timezone: str,
        port: int,
        private_bind: str | None,
        calendar_http: tuple[str, CalDAVHTTP] | None,
        meeting_selection: Callable[
            [],
            tuple[
                Callable[[Callable[[], None]], Awaitable[MeetingCalendarCheck | None]],
                Callable[[], None],
            ],
        ]
        | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        forwarded_identity: TLSIdentity | None = None,
    ) -> None:
        identity, profile = runtime.operator_identity()
        scope = ScopeBinding("server:" + str(identity), str(profile), 0)
        self.gateway = LoopbackMobileGateway(
            runtime,
            lambda: scope,
            namespace,
            timezone=timezone,
            port=port,
            private_bind=private_bind,
            meeting_enabled=meeting_selection is not None,
            forwarded_identity=forwarded_identity,
        )
        self._runtime, self._timezone = runtime, timezone
        self._meeting_selection = meeting_selection
        self._clock = clock
        self._principal = LocalPrincipal(os_uid=os.getuid(), profile_id=profile, session_id=uuid4())
        self._reads = CalendarAccessCoordinator(self._principal, clock=clock)
        self._journal = namespace.parent / "meeting-actions.sqlite3"
        self._write_scope: CalendarActionScope | None = None
        self._adapter = (
            ICloudCalDAVAdapter(
                calendar_http[0],
                calendar_http[1],
                clock=clock,
                read_admission=self._require_write_scope,
            )
            if calendar_http is not None
            else None
        )
        self._catalog_id: UUID | None = None
        self._audits: deque[CalendarDialogueAudit] = deque(maxlen=64)

    def _require_write_scope(self, scope: CalendarActionScope) -> None:
        grant = self._reads.grant
        if grant is None or grant.grant_id != scope.generation or self._write_scope != scope:
            raise ValueError("meeting_create_scope_retired")

    def revoke_calendar(self) -> None:
        self._write_scope = None
        self._runtime.set_calendar_read(None)
        self._reads.revoke()
        self._catalog_id = None

    async def execute(self, line: str) -> dict[str, object]:
        if len(line) > 8192:
            raise ValueError("invalid_command")
        data = json.loads(line)
        if not isinstance(data, dict):
            raise ValueError("invalid_command")
        if data.get("operation") == "calendar-enable":
            return self._enable(CalendarSelection.model_validate_json(line))
        if set(data) != {"operation"}:
            raise ValueError("invalid_command")
        match data["operation"]:
            case "endpoint":
                return self.gateway.endpoint()
            case "pair" | "pair-calendar" | "pair-meeting":
                capabilities = {"status", "chat", "history"}
                if data["operation"] in {"pair-calendar", "pair-meeting"}:
                    if self._adapter is None:
                        raise ValueError("calendar_not_configured")
                    capabilities.add("source.calendar")
                if data["operation"] == "pair-meeting":
                    if self._meeting_selection is None:
                        raise ValueError("telegram_not_configured")
                    self._meeting_selection()
                    capabilities.add("source.telegram")
                return {"code": self.gateway.begin_pairing(capabilities), **self.gateway.endpoint()}
            case "device":
                return {"deviceID": self.gateway.paired_device().device_id}
            case "sessions":
                result = await self._runtime.execute(HeadlessCommand(operation="sessions"))
                return {"sessions": result["sessions"], "truncated": result["truncated"]}
            case "calendar-catalog":
                return await self._catalog()
            case "calendar-disable":
                self.revoke_calendar()
                return {"calendar": "disabled"}
            case "revoke-device":
                self.revoke_calendar()
                self.gateway.revoke_all()
                return {"device": "revoked"}
            case _:
                raise ValueError("invalid_command")

    async def _catalog(self) -> dict[str, object]:
        if self._adapter is None:
            raise ValueError("calendar_not_configured")
        self.revoke_calendar()

        # A retired Core must not dispatch discovery after the queue or a network wait.
        def require_owner() -> None:
            self._runtime.operator_identity()

        catalog = await self._adapter.discover(uuid4(), before_read=require_owner)
        require_owner()
        items = self._reads.accept_catalog(catalog)
        self._catalog_id = uuid4()
        return {
            "catalog_id": str(self._catalog_id),
            "calendars": [{"index": n, "title": item.title} for n, item in enumerate(items, 1)],
        }

    def _enable(self, selection: CalendarSelection) -> dict[str, object]:
        if self._adapter is None or selection.catalog_id != self._catalog_id:
            raise ValueError("catalog_required")
        device = self.gateway.paired_device()
        if (
            str(selection.device_id) != device.device_id
            or "source.calendar" not in device.capabilities
        ):
            raise GatewayFault("forbidden", 403)
        scope = self._runtime.operator_session(selection.session_id, timezone=self._timezone)
        catalog = self._reads.catalog
        if len(set(selection.indices)) != len(selection.indices) or any(
            i < 1 or i > len(catalog) for i in selection.indices
        ):
            raise ValueError("invalid_selection")
        meeting = None
        require_meeting = None
        if selection.with_meeting:
            if self._meeting_selection is None or "source.telegram" not in device.capabilities:
                raise GatewayFault("forbidden", 403)
            meeting, require_meeting = self._meeting_selection()
            require_meeting()
        target_index = selection.create_target_index
        if selection.allow_meeting_create:
            if meeting is None or require_meeting is None:
                raise ValueError("meeting_read_required")
            if target_index is None and len(selection.indices) == 1:
                target_index = selection.indices[0]
            if target_index not in selection.indices or target_index is None:
                raise ValueError("select_one_write_target")
            if catalog[target_index - 1].write_capability != "writable":
                raise ValueError("calendar_not_writable")
        elif target_index is not None:
            raise ValueError("meeting_create_permission_required")
        grant = self._reads.issue(
            tuple(catalog[i - 1].source for i in selection.indices),
            lifetime=timedelta(minutes=selection.minutes),
        )

        def require_current() -> None:
            if self._reads.grant != grant:
                raise ValueError("calendar_grant_retired")

        writer = None
        self._write_scope = None
        if target_index is not None:
            target = catalog[target_index - 1].source
            self._write_scope = CalendarActionScope(
                identity_id=scope.identity_id,
                profile_id=scope.profile_id,
                session_id=scope.session_id,
                generation=grant.grant_id,
                timezone=scope.timezone,
                provider="caldav",
                account_id=target.account_id,
                calendar_id=target.calendar_id,
            )
            writer = MobileMeetingWriter(
                self._adapter, self._reads, self._write_scope, self._journal, self._clock
            )

        binding = CalendarReadBinding(
            reads=self._reads,
            read_events=self._adapter.read_events,
            scope=scope.model_copy(update={"generation": grant.grant_id}),
            grant=grant,
            device_id=device.device_id,
            require_live=require_current,
            audit=self._audits.append,
            meeting=meeting,
            require_meeting=require_meeting,
            create_meeting=writer,
        )
        self._runtime.set_calendar_read(binding)
        self._catalog_id = None
        return {
            "calendar": "enabled",
            "expires_at": grant.expires_at.isoformat(),
            "count": len(grant.resources),
        }

    async def serve(self, source: TextIO, destination: TextIO) -> None:
        self.gateway.start()
        try:
            destination.write(json.dumps(self.gateway.endpoint()) + "\n")
            destination.flush()
            while True:
                line = await asyncio.to_thread(source.readline, 8193)
                if not line:
                    return
                try:
                    if len(line) > 8192 or not line.endswith("\n"):
                        while line and not line.endswith("\n"):
                            line = await asyncio.to_thread(source.readline, 8193)
                        raise ValueError("invalid_command")
                    result = await self.execute(line)
                except (GatewayFault, HeadlessError) as exc:
                    result = {"error": exc.code}
                except Exception:
                    result = {"error": "operator_request_rejected"}
                destination.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
                destination.flush()
        finally:
            self.revoke_calendar()
            await self.gateway.close()
