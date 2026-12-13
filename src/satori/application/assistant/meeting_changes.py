"""Chronology of a change to one confirmed meeting in a single private dialogue."""

# ruff: noqa: RUF001 - Russian owner-visible text and literal Telegram vocabulary.

import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, time
from typing import Literal
from zoneinfo import ZoneInfo

from satori.application.assistant.calendar_chat_lexing import (
    calendar_clock_spans,
    calendar_date_spans,
    calendar_duration_until,
    parse_calendar_duration,
    resolve_calendar_day,
)
from satori.application.assistant.source_answer_contracts import SourceObservation


def meeting_may_have_changed(text: str) -> bool:
    value = " ".join(text.lower().replace("ё", "е").strip(" .!?").split())
    return (
        value in {"нет", "пас", "я пас"}
        or bool(
            re.fullmatch(r"давай(?:те)? в .+", value)
            and len(calendar_clock_spans(value)) == 1
            and not calendar_date_spans(value)
        )
        or bool(
            re.search(
                r"\b(?:отмен\w*|отбой|передума\w*|отказыва\w*|отказ\w*|перенос\w*|перенес\w*|"
                r"вместо|лучше в|давай позже|не (?:иду|идем|пойду|пойдем|смогу|сможем|получится|"
                r"буду|будет|приду|придем|состоится|договорились|встречаемся|подтвержден\w*))\b",
                value,
            )
        )
    )


_ATTENDANCE = r"(?:(?:я )?(?:буду|приду|пойду)|подтверждаю|договорились)"
_ACKNOWLEDGEMENT = rf"(?:{_ATTENDANCE}|да|окей|ок|я за)"
_PURE_REPLY = re.compile(rf"{_ACKNOWLEDGEMENT}(?:[,.! ]+{_ACKNOWLEDGEMENT}){{0,3}}[.! ]*")


def pure_acknowledgement(text: str) -> bool:
    """A short, unqualified reply may support the cited proposal without a new clock."""
    return _PURE_REPLY.fullmatch(" ".join(text.casefold().split())) is not None


def confirms_meeting(text: str) -> bool:
    if pure_acknowledgement(text) and re.search(rf"\b{_ATTENDANCE}\b", text, re.IGNORECASE):
        return True
    if re.search(r"\b(?:но|если|вместо|только|позже)\b", text, re.IGNORECASE):
        return False
    return "?" not in text and bool(
        re.search(
            r"\b(?:договорились|подтверждаю|встречаемся|увидимся|я буду|я приду|я пойду|"
            r"записал(?:ся|ись)|зарегистрировал(?:ся|ись))\b",
            text.casefold(),
        )
    )


def message_slot(text: str, anchor: date) -> tuple[date, time] | None:
    # Require adjacent, literal day and start. Never use a message timestamp as its start.
    if re.search(
        r"\b(?:не|вместо|перенос\w*|отмен\w*|отбой|прошл\w*|следующ\w*)\b",
        text,
        re.IGNORECASE,
    ):
        return None
    resolved = resolve_calendar_day(text, anchor_date=anchor)
    clocks = calendar_clock_spans(text)
    if resolved.status != "resolved" or len(resolved.spans) != 1 or len(clocks) != 1:
        return None
    day, clock = resolved.spans[0], clocks[0]
    prefix = text[: day.start].strip(" ,").casefold()
    if _TIME_QUALIFIER.search(prefix):
        return None
    # «в другую / любую / каждую пятницу» supplies no exact week. A plain
    # weekday in a sentence must be adjacent to its own preposition.
    literal = day.value.casefold()
    if (
        literal.isalpha()
        and literal not in {"сегодня", "завтра", "послезавтра"}
        and prefix
        and prefix.split()[-1] not in {"в", "на"}
    ):
        return None
    if (
        clock.status != "resolved"
        or clock.role != "start"
        or day.end > clock.start
        or text[day.end : clock.start].strip(" ,")
    ):
        return None
    return date.fromisoformat(resolved.day), time.fromisoformat(clock.value)


Slot = tuple[date, time]
ChangeStatus = Literal[
    "confirmed",
    "proposed_move",
    "confirmed_move",
    "proposed_cancel",
    "cancelled",
    "unchanged",
    "unclear",
]


@dataclass(frozen=True)
class MeetingChange:
    original: Slot
    agreed: Slot
    status: ChangeStatus
    target: Slot | None
    proposed_by_owner: bool
    evidence: tuple[str, ...]
    topic: str = ""
    duration_minutes: int | None = None

    @property
    def calendar_slot(self) -> Slot:
        return self.target or self.agreed

    def description(self) -> str:
        def display(slot: Slot) -> str:
            return f"{slot[0]:%d.%m} в {slot[1]:%H:%M}"

        if self.status == "confirmed":
            return f"Обе стороны согласовали встречу на {display(self.agreed)}."
        actor = "Ты предлагаешь" if self.proposed_by_owner else "Собеседник предлагает"
        if self.status == "proposed_move" and self.target is not None:
            return (
                f"{actor} перенести встречу на {display(self.target)}. "
                "Вторая сторона пока не подтвердила перенос. "
                f"Предыдущее согласованное время — {display(self.agreed)}."
            )
        if self.status == "confirmed_move" and self.target is not None:
            return (
                f"Обе стороны подтвердили перенос. Новая договорённость — {display(self.target)}. "
                f"Первоначальное время — {display(self.original)}."
            )
        if self.status == "proposed_cancel":
            return (
                f"{actor} отменить встречу на {display(self.agreed)}. "
                "Вторая сторона пока не подтвердила отмену."
            )
        if self.status == "cancelled":
            return f"Встреча на {display(self.agreed)} отменена по переписке."
        if self.status == "unchanged":
            return (
                "Последнее предложение отклонено. "
                f"Ранее согласованное время — {display(self.agreed)}."
            )
        return (
            "В переписке обсуждали изменение встречи. "
            "Последнюю договорённость не удалось однозначно установить."
        )


_INVITATION = re.compile(
    r"^(?:давай(?:те)? (?:на|в|встретимся|созвонимся|сходим|увидимся)|"
    r"пойд[её]м|сходим|встречаемся|встретимся|увидимся|созвонимся|приглашаю|договорились)\b",
    re.IGNORECASE,
)
# Keep the complete topic before the day. A separate temporal clause must never
# be silently consumed as the title of a confirmed invitation.
_TOPIC_WORD = r"[а-яё]+(?:-[а-яё]+)?"
_SIMPLE_INVITATION = re.compile(
    r"(?:(?:давай(?:те)? )?(?:встретимся|встречаемся|увидимся|созвонимся|сходим)|"
    r"давай(?:те)?|пойд[её]м|приглашаю|договорились)"
    rf"(?: (?:в|на) {_TOPIC_WORD}(?: {_TOPIC_WORD}){{0,5}})?"
)
_TIME_QUALIFIER = re.compile(
    r"\b(?:через|спустя|после|до|перед|между|по|кроме|раньше|позже|"
    r"приблизительно|примерно|около|кажд\w*|еженедел\w*|недел\w*|"
    r"предстоящ\w*|следующ\w*|прошл\w*|ближайш\w*|будущ\w*|"
    r"часов\w*|времен[иа]|время|utc|gmt|мск)\b",
    re.IGNORECASE,
)


_MOVE = re.compile(
    r"(?:давай(?:те)?|лучше|может(?: быть)?|перенес[её]м(?: встречу)?|"
    r"предлагаю перенести(?: встречу)?|переносим(?: встречу)?)\s+"
)
_CANCEL_REQUEST = re.compile(
    r"(?:(?:может|давай(?:те)?|предлагаю)\s+(?:вс[её] |тогда )?"
    r"(?:отменим|отменить|отменять)(?: встречу)?|отменим(?: встречу)?)"
)
_CANCELLED = re.compile(
    r"(?:(?:нет|вс[её])[, ]+)?(?:отбой|отмена(?: встречи)?|(?:встреча )?отменена|"
    r"отменя[юе]м?(?: встречу)?|"
    r"(?:я )?не (?:смогу прийти|приду|иду|пойду))"
)
_OLD = re.compile(
    r"(?:(?:нет[, ]+)?(?:оставим|оставляем)(?: (?:вс[её] )?как (?:было|есть))?|"
    r"(?:нет[, ]+)?не (?:отменяем|переносим))"
)
_TOPIC = re.compile(
    r"(?:(?:давай(?:те)? |пойд[её]м |ид[её]м )?(?:на )?)?([\w-]+(?: [\w-]+){0,5})", re.IGNORECASE
)


def _topic(text: str, anchor: date) -> str:
    day = resolve_calendar_day(text, anchor_date=anchor)
    if not day.spans:
        return ""
    before = text[: day.spans[0].start].strip(" ,.!?")
    before = re.sub(r"\s+(?:в|на)$", "", before, flags=re.IGNORECASE)
    matched = _TOPIC.fullmatch(before)
    if not matched:
        return ""
    title = matched[1].strip().casefold()
    if title in {"встреча", "встречаемся", "давай", "договорились", "предлагаю", "давай в", "в"}:
        return ""
    return title


def _move_slot(text: str, previous: Slot, anchor: date) -> Slot | None:
    # Allow one literal clock, optionally with one absolute/relative day. Exact
    # grammar avoids turning "давай в 20 обсудим перенос" into an agreement.
    prefix = _MOVE.match(text)
    if not prefix:
        return None
    rest = text[prefix.end() :]
    if rest.startswith("на "):
        rest = rest[3:]
    if re.match(r"\d", rest) and ":" in rest and len(rest.split()) == 1:
        rest = "в " + rest
    clocks = calendar_clock_spans(rest)
    if len(clocks) != 1 or clocks[0].status != "resolved" or clocks[0].role != "start":
        return None
    clock = clocks[0]
    if rest[clock.end :].strip(" ,"):
        return None
    day = resolve_calendar_day(rest, anchor_date=anchor)
    before = rest[: clock.start].strip(" ,")
    if day.status == "missing" and not before:
        target_day = previous[0]
    elif (
        day.status == "resolved"
        and len(day.spans) == 1
        and (
            re.fullmatch(
                r"(?:в |на )?" + re.escape(rest[day.spans[0].start : day.spans[0].end]), before
            )
        )
    ):
        target_day = date.fromisoformat(day.day)
    else:
        return None
    return target_day, time.fromisoformat(clock.value)


def _turn(text: str) -> str:
    return " ".join(text.casefold().strip().strip(".!?").split())


def assess_meeting_change(
    dialogue: tuple[SourceObservation, ...],
    citations: tuple[str, ...],
    timezone: str,
    *,
    include_initial: bool = False,
) -> MeetingChange | None:
    """Read a named peer's complete, current selection. Return only a witnessed change.

    Two different authors must first agree on one dated invitation. A new proposal
    never confirms itself. Unrelated turns break implicit adjacency. Citations tie
    the selected conversation to the question; no model-generated time is trusted.
    """
    if not dialogue or any(item.source != "telegram" or item.event_at is None for item in dialogue):
        return None
    chats = {item.telegram_chat_index for item in dialogue}
    if len(chats) != 1 or None in chats:
        return None
    zone = ZoneInfo(timezone)
    rows = sorted(dialogue, key=lambda item: item.event_at or item.observed_at)
    timestamp_counts = Counter(row.event_at for row in rows)
    anchors = []
    for index, proposal in enumerate(rows[:-1]):
        ack = rows[index + 1]
        assert proposal.event_at is not None
        anchor = proposal.event_at.astimezone(zone).date()
        invitation = proposal.text.strip().rstrip(" .!?").casefold()
        # A single trailing duration or end belongs to the explicitly dated invitation.
        head, separator, tail = invitation.rpartition(" на ")
        minutes = parse_calendar_duration(tail) if separator else None
        if minutes is not None:
            invitation = head
        body, until, end_text = invitation.rpartition(" до ")
        if until:
            invitation = body
        dates = calendar_date_spans(invitation)
        if include_initial and (
            len(dates) != 1
            or not _SIMPLE_INVITATION.fullmatch(
                invitation[: dates[0].start].strip(" ,").removesuffix(" в")
            )
        ):
            continue
        origin = message_slot(invitation, anchor)
        clocks = calendar_clock_spans(invitation)
        if until:
            if minutes is not None or origin is None:
                continue
            minutes = calendar_duration_until(origin[0], origin[1], end_text, timezone)
            if minutes is None:
                continue
        if (
            origin is not None
            and not invitation[clocks[0].end :].strip(" .!?")
            and _INVITATION.match(proposal.text.strip())
            and not re.search(r"\b(?:если|возможно|наверное|вроде)\b", proposal.text.casefold())
            and proposal.completeness == ack.completeness == "complete"
            and proposal.telegram_outgoing is not None
            and ack.telegram_outgoing is not None
            and proposal.telegram_outgoing != ack.telegram_outgoing
            and proposal.telegram_reply_to_ref is None
            and ack.telegram_reply_to_ref in {None, proposal.source_ref}
            and timestamp_counts[proposal.event_at] == timestamp_counts[ack.event_at] == 1
            and "?" not in ack.text
            and pure_acknowledgement(ack.text)
        ):
            anchors.append((index, origin, minutes))
    if not anchors:
        return None
    start, original, minutes = anchors[0]
    first = rows[start]
    assert first.event_at is not None
    refs = (first.source_ref, rows[start + 1].source_ref)
    change = MeetingChange(
        original,
        original,
        "confirmed",
        None,
        bool(first.telegram_outgoing),
        refs,
        _topic(first.text, first.event_at.astimezone(zone).date()),
        minutes,
    )
    witnessed = False
    interrupted = False
    for index in range(start + 2, len(rows)):
        item = rows[index]
        assert item.event_at is not None
        text = _turn(item.text)
        if text in {"спасибо", "благодарю", "отлично", "супер", "класс", "до встречи"}:
            continue
        target = _move_slot(text, change.agreed, item.event_at.astimezone(zone).date())
        cancellation = bool(_CANCEL_REQUEST.fullmatch(text))
        withdrawal = bool(_CANCELLED.fullmatch(text) and "?" not in item.text)
        decline = bool(_OLD.fullmatch(text) or text == "нет")
        acknowledgement = bool(pure_acknowledgement(item.text) and "?" not in item.text)
        pending = change.status in {"proposed_move", "proposed_cancel"}
        change_words = bool(
            meeting_may_have_changed(text) or (_MOVE.match(text) and calendar_clock_spans(text))
        )
        if not (
            target
            or cancellation
            or withdrawal
            or change_words
            or (pending and (decline or acknowledgement))
        ):
            if (
                acknowledgement
                and item.telegram_outgoing is not None
                and item.completeness == "complete"
            ):
                continue
            interrupted = True
            continue
        reply_ref = item.telegram_reply_to_ref
        if reply_ref is not None:
            if pending and (acknowledgement or decline) and reply_ref != change.evidence[-1]:
                # A reply to the old proposal cannot confirm or reject the new one.
                continue
            if reply_ref not in change.evidence:
                continue
        witnessed = True
        evidence = (*change.evidence, item.source_ref)
        if (
            (interrupted and reply_ref is None)
            or item.telegram_outgoing is None
            or item.completeness != "complete"
            or timestamp_counts[item.event_at] > 1
            or change.status == "cancelled"
        ):
            change = replace(change, status="unclear", target=None, evidence=evidence)
            break
        interrupted = False
        if target and target != change.agreed:
            change = replace(
                change,
                status="proposed_move",
                target=target,
                proposed_by_owner=item.telegram_outgoing,
                evidence=evidence,
            )
        elif cancellation:
            change = replace(
                change,
                status="proposed_cancel",
                target=None,
                proposed_by_owner=item.telegram_outgoing,
                evidence=evidence,
            )
        elif withdrawal:
            change = replace(
                change,
                status="cancelled",
                target=None,
                proposed_by_owner=item.telegram_outgoing,
                evidence=evidence,
            )
        elif pending and (acknowledgement or decline):
            if item.telegram_outgoing == change.proposed_by_owner:
                continue
            if decline:
                change = replace(change, status="unchanged", target=None, evidence=evidence)
            elif change.status == "proposed_move" and change.target is not None:
                change = replace(
                    change, status="confirmed_move", agreed=change.target, evidence=evidence
                )
            else:
                change = replace(change, status="cancelled", evidence=evidence)
        else:
            change = replace(change, status="unclear", target=None, evidence=evidence)
            break
    if not witnessed and (not include_initial or interrupted or len(anchors) != 1):
        return None
    return change if set(citations).intersection(change.evidence) else None
