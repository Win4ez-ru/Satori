"""Passive, session-scoped meeting observation on the existing Telegram receive lane."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time
from typing import Any, Literal, TypeGuard
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from satori.application.assistant.meeting_changes import assess_meeting_change
from satori.application.assistant.source_answer_contracts import SourceObservation
from satori.desktop.telegram_authorship import directly_authored

WATCH_ZONE = "Europe/Moscow"
MAX_ROWS = 32
WatchStatus = Literal[
    "confirmed",
    "proposed_move",
    "confirmed_move",
    "proposed_cancel",
    "cancelled",
    "unchanged",
    "unclear",
]


class MeetingNotice(BaseModel):
    """Only the derived status and civil slots leave the worker."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    status: WatchStatus
    agreed: tuple[date, time]
    original: tuple[date, time]
    target: tuple[date, time] | None
    proposed_by_owner: bool

    @property
    def slot(self) -> tuple[date, time]:
        return self.target or self.agreed

    def upcoming(self, now: datetime) -> bool:
        return datetime.combine(*self.slot, ZoneInfo(WATCH_ZONE)) > now


def quiet_time(instant: datetime) -> bool:
    return not 8 <= instant.astimezone(ZoneInfo(WATCH_ZONE)).hour < 23


def _id(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 < value < 2**53


class NativeMeetingWatch:
    """One explicit grant. No RPC, persistence, native message actions or model calls."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.token: str | None = None
        self.peer = self.account = 0
        self.start = self.deadline = 0.0
        self.rows: dict[int, SourceObservation] = {}
        self.highest_id = 0
        self.last: MeetingNotice | None = None

    def _emit(self, kind: str, notice: MeetingNotice | None = None) -> None:
        e = self.engine
        e.event_seq += 1
        packet: dict[str, Any] = {
            "v": 6,
            "event_seq": e.event_seq,
            "type": kind,
            "watch_id": self.token,
        }
        if notice is not None:
            packet["notice"] = notice.model_dump(mode="json")
        try:
            e.emit_sink(packet)
        except OSError:
            e.output_lost = True
            e.interrupted.set()

    def stop(self, *, notify: bool = True) -> None:
        try:
            if self.token and notify and not self.engine.output_lost:
                self._emit("watch_stopped")
        finally:
            self.rows.clear()
            self.last = None
            self.token = None
            self.peer = self.account = 0
            self.highest_id = 0
            self.start = self.deadline = 0

    def _break_sequence(self) -> None:
        self.rows.clear()
        if self.last is not None:
            self.last = None
            self._emit("watch_cleared")

    def command(self, command: dict[str, Any]) -> None:
        e = self.engine
        token = command.get("watch_id")
        if not isinstance(token, str) or UUID(token).hex != token or not UUID(token).int:
            raise ValueError("invalid_watch")
        if command.get("command") == "stop" and set(command) == {"v", "watch_id", "command"}:
            if token == self.token:
                self.stop()
            return
        allowed = {"v", "watch_id", "command", "selected", "consent"}
        if (
            set(command) != allowed
            or command["command"] != "start"
            or command["consent"] is not True
        ):
            raise ValueError("invalid_watch")
        peer = e.selected_chat
        now = e.clock()
        if (
            self.token
            or not e.account_confirmed
            or e.auth_state != "authorizationStateReady"
            or not peer
            or not _id(e.account_id)
            or not _id(peer.get("id"))
            or peer["id"] != peer.get("user_id")
            or peer["id"] == e.account_id
            or not e.selected_token
            or e.selected_token != command["selected"]
            or not math.isfinite(now)
            or not now < min(e.session_until, e.grant_until)
            or e.closing
            or e.output_lost
            or e.interrupted.is_set()
            or e.stopped
        ):
            raise ValueError("watch_scope_unavailable")
        self.token, self.peer, self.account = token, peer["id"], e.account_id
        self.start, self.deadline = e.wall(), min(e.session_until, now + 86400)
        self._emit("watch_started")

    def tick(self) -> None:
        e = self.engine
        if self.token and (
            not e.account_confirmed
            or e.account_id != self.account
            or e.auth_state != "authorizationStateReady"
            or not e.clock() < self.deadline
            or e.closing
            or e.stopped
            or e.output_lost
            or e.interrupted.is_set()
        ):
            self.stop()

    def observe(self, event: dict[str, Any]) -> None:
        self.tick()
        if not self.token:
            return
        kind = event.get("@type")
        if (
            kind == "updateAuthorizationState"
            and event.get("authorization_state", {}).get("@type") != "authorizationStateReady"
        ):
            self.stop()
            return
        peer_change = (
            (kind == "updateChat" and event.get("chat", {}).get("id") == self.peer)
            or (kind == "updateUser" and event.get("user", {}).get("id") == self.peer)
            or (
                event.get("chat_id") == self.peer
                and kind
                in {
                    "updateChatHasProtectedContent",
                    "updateChatMessageAutoDeleteTime",
                    "updateChatTitle",
                    "updateDeleteMessages",
                    "updateMessageContent",
                    "updateMessageEdited",
                }
            )
        )
        if peer_change:
            self.stop()
            return
        msg = event.get("message")
        if (
            kind not in {"updateNewMessage", "updateMessageSendSucceeded"}
            or not isinstance(msg, dict)
            or msg.get("chat_id") != self.peer
        ):
            return
        msg_id = msg.get("id")
        if msg.get("sending_state") is not None:
            return
        if not _id(msg_id):
            self.stop()
            return
        if msg_id <= self.highest_id:
            return
        sender, content = msg.get("sender_id"), msg.get("content")
        outgoing, timestamp = msg.get("is_outgoing"), msg.get("date")
        if not _id(timestamp):
            self._break_sequence()
            return
        if timestamp < math.floor(self.start):
            return
        if not directly_authored(msg):
            # Scheduled messages can use a different sequence of IDs; do not move
            # the delivered-message cursor past subsequent ordinary conversation.
            self._break_sequence()
            return
        self.highest_id = msg_id
        observed = datetime.fromtimestamp(self.engine.wall(), UTC)
        if (
            msg.get("@type") != "message"
            or not isinstance(sender, dict)
            or not isinstance(content, dict)
            or sender.get("@type") != "messageSenderUser"
            or type(outgoing) is not bool
            or not _id(sender.get("user_id"))
            or sender.get("user_id") != (self.account if outgoing else self.peer)
            or content.get("@type") != "messageText"
            or not isinstance(content.get("text"), dict)
            or msg.get("can_be_saved") is not True
            or msg.get("is_secret") is True
            or msg.get("forward_info")
            or msg.get("edit_date")
            or msg.get("self_destruct_type")
            or type(msg.get("auto_delete_in")) not in {int, float}
            or msg.get("auto_delete_in") != 0
            or msg.get("self_destruct_in")
            or timestamp > observed.timestamp() + 5
        ):
            self._break_sequence()
            return
        if len(self.rows) >= MAX_ROWS:
            self._break_sequence()
        body = content["text"].get("text")
        if not isinstance(body, str) or not body.strip() or len(body) > 4000:
            self._break_sequence()
            return
        reply = msg.get("reply_to")
        parent_ref = None
        if reply is not None:
            if (
                not isinstance(reply, dict)
                or reply.get("@type") != "messageReplyToMessage"
                or reply.get("chat_id") != self.peer
                or not _id(reply.get("message_id"))
                or reply["message_id"] not in self.rows
            ):
                self._break_sequence()
                return
            parent_ref = self.rows[reply["message_id"]].source_ref
        self.rows[msg_id] = SourceObservation(
            source="telegram",
            source_ref=f"telegram:{uuid4().hex}",
            telegram_reply_to_ref=parent_ref,
            telegram_chat_index=1,
            telegram_outgoing=outgoing,
            event_at=datetime.fromtimestamp(timestamp, UTC),
            observed_at=observed,
            text=body,
            completeness="complete",
        )
        dialogue = tuple(self.rows.values())
        change = assess_meeting_change(
            dialogue, tuple(row.source_ref for row in dialogue), WATCH_ZONE, include_initial=True
        )
        if change is None:
            if self.last is not None:
                self._emit("watch_cleared")
                self.last = None
            return
        notice = MeetingNotice(
            status=change.status,
            agreed=change.agreed,
            original=change.original,
            target=change.target,
            proposed_by_owner=change.proposed_by_owner,
        )
        if notice != self.last:
            self.last = notice
            self._emit("watch_notice", notice)
