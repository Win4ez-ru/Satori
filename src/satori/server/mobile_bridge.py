"""Thread-safe mobile submission into one existing non-Qt Core event loop."""

import asyncio
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from satori.application.assistant.read_service import AssistantReadResult
from satori.desktop.mobile_gateway.contracts import (
    BridgeCall,
    BridgeResult,
    GatewayFault,
    ScopeBinding,
)
from satori.server.mobile_projection import identifier, project, project_assistant
from satori.server.runtime import (
    AssistantReadContext,
    HeadlessCommand,
    HeadlessError,
    HeadlessRuntime,
)


class HeadlessMobileBridge:
    """One bounded lane; callbacks cannot cancel or replay an admitted Core operation.

    Construction does not open Core or a listener. The trusted host supplies the already
    running owner, its event loop and qualified scope; this is no profile-binding authority.
    """

    def __init__(
        self,
        runtime: HeadlessRuntime,
        scope_provider: Callable[[], ScopeBinding],
        *,
        timezone: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        ZoneInfo(timezone)
        self._runtime = runtime
        self._scope = scope_provider
        self._timezone = timezone
        self._clock = clock
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._reserved = False
        self._closed = False
        self._tasks: set[asyncio.Task[None]] = set()

    def submit(self, call: BridgeCall, complete: Callable[[BridgeResult], None]) -> None:
        with self._lock:
            if self._closed:
                raise GatewayFault("core_unavailable", 503)
            if self._reserved:
                raise GatewayFault("busy", 409)
            if not isinstance(call, BridgeCall) or not callable(complete):
                raise GatewayFault("invalid_request")
            self._reserved = True
        try:
            submitted_at = self._clock() if call.operation == "chat" else None
            self._loop.call_soon_threadsafe(self._schedule, call, complete, submitted_at)
        except Exception:
            with self._lock:
                self._reserved = False
            raise GatewayFault("core_unavailable", 503) from None

    def _schedule(
        self,
        call: BridgeCall,
        complete: Callable[[BridgeResult], None],
        submitted_at: datetime | None,
    ) -> None:
        task = self._loop.create_task(self._run(call, complete, submitted_at))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _guard(self, call: BridgeCall) -> None:
        with self._lock:
            if self._closed:
                raise GatewayFault("core_unavailable", 503)
        if self._scope() != call.scope:
            raise GatewayFault("profile_changed", 403)
        if self._loop.time() >= call.deadline_monotonic:
            raise GatewayFault("deadline_exceeded", 408)
        call.dispatch_guard()

    def _live(self, call: BridgeCall) -> None:
        self._result_live(call)
        if call.live_guard is None:
            raise GatewayFault("source_grant_required", 403)
        call.live_guard()

    def _result_live(self, call: BridgeCall) -> None:
        with self._lock:
            if self._closed:
                raise GatewayFault("core_unavailable", 503)
        if self._scope() != call.scope:
            raise GatewayFault("profile_changed", 403)
        if self._loop.time() >= call.deadline_monotonic:
            raise GatewayFault("deadline_exceeded", 408)

    def _result_guard(self, validate: Callable[[], None]) -> Callable[[], None]:
        def guard() -> None:
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is self._loop:
                validate()
                return

            async def on_owner() -> None:
                validate()

            if self._loop.is_closed() or not self._loop.is_running():
                raise GatewayFault("core_unavailable", 503)
            pending = asyncio.run_coroutine_threadsafe(on_owner(), self._loop)
            try:
                pending.result(timeout=5)
            except BaseException:
                pending.cancel()
                raise GatewayFault("source_grant_required", 403) from None

        return guard

    async def _run(
        self,
        call: BridgeCall,
        complete: Callable[[BridgeResult], None],
        submitted_at: datetime | None,
    ) -> None:
        data: dict[str, object] | None = None
        error: str | None = None
        result_guard: Callable[[], None] | None = None
        guarded_result = False
        try:
            command = self._command(call, submitted_at=submitted_at)
            receipt = await self._runtime.execute(
                command,
                dispatch_guard=lambda: self._guard(call),
                live_guard=lambda: self._live(call),
                result_guard=lambda: self._result_live(call),
            )
            assistant = receipt.get("assistant_read")
            if isinstance(assistant, AssistantReadResult):
                data = project_assistant(call, assistant)
                if assistant.kind == "calendar" or assistant.require_result is not None:
                    guarded_result = True
                    if assistant.require_result is not None:
                        result_guard = self._result_guard(assistant.require_result)
            else:
                if call.operation == "status":
                    receipt["calendar_ready"] = self._runtime.mobile_calendar_ready(
                        call.device_id, call.capabilities
                    )
                data = project(call, receipt)
        except GatewayFault as fault:
            error = fault.code
        except HeadlessError as fault:
            error = "busy" if fault.code == "busy" else "core_unavailable"
        except Exception:
            error = "operation_failed"
        finally:
            with self._lock:
                self._reserved = False
            # The broker owns reconciliation. A failed callback never replays a command.
            with suppress(Exception):
                complete(
                    BridgeResult(
                        call.call_id,
                        call.request_id,
                        call.scope,
                        call.device_id,
                        data,
                        error,
                        result_guard=result_guard,
                        guarded_result=guarded_result,
                    )
                )

    def _command(
        self, call: BridgeCall, *, submitted_at: datetime | None = None
    ) -> HeadlessCommand:
        operation = call.operation
        if operation in {"status", "sessions"}:
            if call.payload or call.request_id is not None:
                raise GatewayFault("invalid_request")
            return HeadlessCommand(operation="status" if operation == "status" else "sessions")
        if operation == "history":
            if set(call.payload) != {"sessionID"} or call.request_id is not None:
                raise GatewayFault("invalid_request")
            return HeadlessCommand(
                operation="history", session_id=identifier(call.payload.get("sessionID"))
            )
        request_id = str(UUID(identifier(call.request_id)))
        if operation == "new_session":
            if call.payload:
                raise GatewayFault("invalid_request")
            return HeadlessCommand(operation="new_session", request_id=request_id)
        if operation == "reconcile":
            if (
                set(call.payload) != {"requestID", "sessionID"}
                or call.payload["requestID"] != request_id
            ):
                raise GatewayFault("invalid_request")
            if call.payload["sessionID"] is None:
                raise GatewayFault("request_unknown", 404)
            return HeadlessCommand(
                operation="reconcile",
                session_id=identifier(call.payload["sessionID"]),
                request_id=request_id,
            )
        if operation != "chat" or set(call.payload) != {"sessionID", "text"}:
            raise GatewayFault("not_supported")
        text = call.payload["text"]
        if type(text) is not str or not text.strip() or len(text) > 8000 or "\x00" in text:
            raise GatewayFault("invalid_request")
        session = identifier(call.payload["sessionID"])
        now = submitted_at if submitted_at is not None else self._clock()
        if now.tzinfo is None or now.utcoffset() != UTC.utcoffset(now):
            raise GatewayFault("operation_failed", 503)
        try:
            profile_id = UUID(call.scope.profile_id)
        except ValueError:
            # Opaque legacy profile labels can route conversation; they grant no source scope.
            profile_id = uuid5(NAMESPACE_URL, call.scope.profile_id)
        return HeadlessCommand(
            operation="assistant_read",
            session_id=session,
            request_id=request_id,
            text=text,
            read_context=AssistantReadContext(
                profile_id=profile_id,
                device_id=call.device_id,
                capabilities=call.capabilities,
                timezone=self._timezone,
                created_at=now,
                deadline_monotonic=call.deadline_monotonic,
            ),
        )

    async def close(self) -> None:
        """Stop admission and wait for dispatched owner work; never cancel it."""
        if asyncio.get_running_loop() is not self._loop:
            raise GatewayFault("core_unavailable", 503)
        with self._lock:
            self._closed = True
        # A thread may have reserved a call whose scheduling callback is not run yet.
        await asyncio.sleep(0)
        if self._tasks:
            await asyncio.shield(asyncio.gather(*tuple(self._tasks)))
