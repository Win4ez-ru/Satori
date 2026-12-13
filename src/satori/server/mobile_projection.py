"""Bounded mobile views over owner receipts, without GUI or source access."""

from collections.abc import Mapping
from datetime import UTC, timedelta
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from satori.application.assistant.read_service import AssistantReadResult

from satori.desktop.mobile_gateway.contracts import BridgeCall, GatewayFault
from satori.desktop.mobile_gateway.wire import (
    ChatData,
    HistoryData,
    NewSessionData,
    SessionsData,
    StatusData,
)


def identifier(value: object) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > 128
        or value != value.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise GatewayFault("invalid_request")
    return value


def _rows(value: object, maximum: int) -> list[dict[str, object]]:
    if not isinstance(value, list) or len(value) > maximum:
        raise GatewayFault("operation_failed", 502)
    if any(type(row) is not dict for row in value):
        raise GatewayFault("operation_failed", 502)
    return cast(list[dict[str, object]], value)


def project(call: BridgeCall, receipt: Mapping[str, object]) -> dict[str, object]:
    """Validate the same v1 wire shape as the existing native phone client."""
    if call.operation == "status":
        state = receipt.get("state")
        if state not in {"ready", "closing", "closed", "unknown"}:
            raise GatewayFault("operation_failed", 502)
        return StatusData.model_validate(
            {
                "ready": state == "ready",
                "coreState": "ready" if state == "ready" else "stopped",
                "profileID": call.scope.profile_id,
                "sessionID": None,
                "sourceStatuses": [
                    {"id": source, "connection": "connected", "capabilities": ["read"]}
                    if source == "calendar"
                    and receipt.get("calendar_ready") is True
                    and "source.calendar" in call.capabilities
                    else {"id": source, "connection": "disconnected", "capabilities": []}
                    for source in ("calendar", "gmail", "telegram")
                ],
            }
        ).model_dump()
    if call.operation in {"sessions", "history"}:
        truncated = receipt.get("truncated")
        if type(truncated) is not bool:
            raise GatewayFault("operation_failed", 502)
        if call.operation == "sessions":
            rows = _rows(receipt.get("sessions"), 1000)
            return SessionsData.model_validate(
                {
                    "activeSessionID": None,
                    "sessions": [
                        {
                            "id": identifier(row.get("session_id")),
                            "startedAt": row.get("started_at"),
                            "status": row.get("status"),
                        }
                        for row in rows[-100:]
                    ],
                    "truncated": truncated or len(rows) > 100,
                }
            ).model_dump()
        session = identifier(call.payload.get("sessionID"))
        interactions = _rows(receipt.get("interactions"), 200)
        messages: list[dict[str, object]] = []
        for row in interactions:
            if row.get("session_id") != session:
                raise GatewayFault("operation_failed", 502)
            ident = identifier(row.get("interaction_id"))
            status = row.get("status")
            if status not in {"completed", "pending", "failed"}:
                raise GatewayFault("operation_failed", 502)
            messages.append(
                {
                    "id": ident + ":user",
                    "role": "user",
                    "text": row.get("user_text"),
                    "createdAt": row.get("started_at"),
                    "status": status,
                }
            )
            if status == "completed":
                messages.append(
                    {
                        "id": ident + ":assistant",
                        "role": "assistant",
                        "text": row.get("assistant_text"),
                        "createdAt": row.get("started_at"),
                        "status": "completed",
                    }
                )
        return HistoryData.model_validate(
            {
                "sessionID": session,
                "messages": messages[-64:],
                "truncated": truncated or len(messages) > 64,
            }
        ).model_dump()
    if call.operation == "new_session":
        return NewSessionData(
            requestID=identifier(call.request_id),
            state="completed",
            sessionID=identifier(receipt.get("session_id")),
        ).model_dump()
    session = identifier(call.payload.get("sessionID"))
    if receipt.get("session_id") != session or receipt.get("client_request_id") != call.request_id:
        raise GatewayFault("operation_failed", 502)
    state = receipt.get("state", "completed" if call.operation == "chat" else None)
    if state not in {"completed", "pending", "failed", "unknown"}:
        raise GatewayFault("operation_failed", 502)
    return ChatData.model_validate(
        {
            "requestID": call.request_id,
            "state": state,
            "kind": "conversation",
            "sessionID": session,
            "text": receipt.get("text") if state == "completed" else "",
            "interactionID": identifier(receipt.get("interaction_id"))
            if state == "completed"
            else None,
            "card": None,
        }
    ).model_dump()


def _meeting_preview(result: "AssistantReadResult") -> dict[str, object] | None:
    from satori.application.assistant.dialogue_tools import occurrence_interval
    from satori.application.assistant.schedule_contracts import local_instant

    check, answer = result.meeting, result.answer
    if not check or not answer or not check.change or check.change.status != "confirmed":
        return None
    if not check.start or check.disputed or answer.proposal.day != check.day:
        return None
    try:
        start = local_instant(check.day, check.start, check.timezone)
    except ValueError:
        return None
    start = start.astimezone(UTC)
    minutes = check.change.duration_minutes
    end = start + timedelta(minutes=minutes) if minutes else None
    window = answer.receipt.read_window
    overlap = None
    availability = "unavailable"
    if (
        answer.answer_kind == "agenda"
        and answer.receipt.status in {"ok", "empty"}
        and window.starts_at <= start < window.ends_at
        and start > answer.receipt.received_at
    ):
        if end is None:
            availability = "duration_needed"
        elif end <= window.ends_at:
            availability = "free"
            for event in answer.agenda:
                interval = occurrence_interval(event)
                left, right = max(interval.starts_at, start), min(interval.ends_at, end)
                if event.status != "cancelled" and left < right:
                    availability = "conflict"
                    overlap = {
                        "title": event.title or "(без названия)",
                        "start": left.isoformat(),
                        "end": right.isoformat(),
                    }
                    break
    return {
        "title": check.change.topic.capitalize() or "Встреча",
        "peer": check.peer_label,
        "start": start.isoformat(),
        "end": end.isoformat() if end else None,
        "timezone": check.timezone,
        "availability": availability,
        "overlap": overlap,
        "canAdd": availability == "free" and result.offer_creation,
    }


def project_assistant(call: BridgeCall, result: "AssistantReadResult") -> dict[str, object]:
    """Return source text only in the existing transient card wire surface."""
    answer = result.answer
    card: dict[str, object]
    if result.kind == "meeting_action" and result.action is not None:
        card = {
            "type": "calendar",
            "title": "Запись встречи в календарь",
            "body": result.action.body,
            "source": "telegram+calendar",
            "observedAt": None,
            "expiresAt": None,
            "status": result.action.status,
            "calendarWriteConfirmed": result.action.status == "completed",
        }
    elif result.kind == "calendar" and answer is not None:
        from satori.application.assistant.read_rendering import calendar_read_text

        receipt = answer.receipt
        body, presentation_partial = calendar_read_text(answer)
        if result.meeting is not None:
            from satori.application.assistant.meeting_calendar import meeting_calendar_summary

            body = meeting_calendar_summary(
                answer, result.meeting, mobile_create=result.offer_creation
            )
        card = {
            "type": "calendar",
            "title": "Встреча из Telegram" if result.meeting else "События в выбранных календарях",
            "body": body,
            "meeting": _meeting_preview(result),
            "source": "telegram+calendar" if result.meeting else receipt.source_kind,
            "observedAt": receipt.observed_at.isoformat() if receipt.observed_at else None,
            "expiresAt": receipt.fresh_until.isoformat() if receipt.fresh_until else None,
            "status": "partial"
            if receipt.status == "partial" or (presentation_partial and not result.meeting)
            else "empty"
            if receipt.status == "empty"
            else "completed",
        }
    else:
        card = {
            "type": "clarification" if result.kind == "clarification" else "connection_required",
            "title": "Нужно уточнение" if result.kind == "clarification" else "Источник недоступен",
            "body": result.clarification
            or (
                "Занятость проверить не удалось. Источник недоступен. "
                "Отсутствие событий не установлено."
            ),
            "source": None,
            "observedAt": None,
            "expiresAt": None,
            "status": "completed" if result.kind == "clarification" else "permission_required",
        }
    return ChatData.model_validate(
        {
            "requestID": call.request_id,
            "state": "completed",
            "kind": "assistant",
            "sessionID": call.payload.get("sessionID"),
            "text": "",
            "interactionID": None,
            "card": card,
        }
    ).model_dump()
