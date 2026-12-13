"""Read-only comparison of an owner-specified meeting with a current agenda."""

# ruff: noqa: RUF001 - Russian owner questions and calendar result text.

import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from satori.application.assistant.calendar_chat_lexing import (
    calendar_clock_spans,
    parse_calendar_clock,
    resolve_calendar_day,
)
from satori.application.assistant.dialogue_contracts import GroundedCalendarAnswer
from satori.application.assistant.dialogue_tools import occurrence_interval
from satori.application.assistant.meeting_changes import (
    MeetingChange,
    assess_meeting_change,
    confirms_meeting,
    meeting_may_have_changed,
    message_slot,
    pure_acknowledgement,
)
from satori.application.assistant.schedule_contracts import local_instant
from satori.application.assistant.source_answer_contracts import (
    SourceObservation,
    SourceSearchPlan,
    SourceTaskRequest,
    SourceTaskSnapshot,
)


@dataclass(frozen=True)
class MeetingCalendarCheck:
    day: date
    timezone: str
    start: time | None
    from_message: bool = False
    offer_creation: bool = True
    disputed: bool = False
    change: MeetingChange | None = None
    peer_label: str | None = None


def _meeting_dialogue(
    cited: tuple[SourceObservation, ...],
    observations: tuple[SourceObservation, ...],
    *,
    named_peer: bool,
) -> tuple[SourceObservation, ...]:
    """Compare source references only inside one chat of the current snapshot."""
    telegram = tuple(item for item in observations if item.source == "telegram")
    chats = {item.telegram_chat_index for item in cited}
    if len(chats) != 1:
        return ()
    chat = chats.pop()
    if chat is None or any(item.telegram_chat_index is None for item in telegram):
        # Older projections carry no chat index. Only a one-peer read or a single
        # observation can establish their common origin; display names are ambiguous.
        return telegram if named_peer or len(telegram) == 1 else ()
    return tuple(item for item in telegram if item.telegram_chat_index == chat)


def cited_meeting_slot(
    answer: str,
    observations: tuple[SourceObservation, ...],
    anchor: date,
    timezone: str,
) -> tuple[date, time] | None:
    """Use a corroborated literal; separate, unambiguous acknowledgements may accompany it."""
    proposed = message_slot(answer, anchor)
    if proposed is None:
        return None
    found = False
    for item in observations:
        if item.source != "telegram" or item.event_at is None or item.completeness != "complete":
            return None
        if pure_acknowledgement(item.text):
            continue
        literal = message_slot(item.text, item.event_at.astimezone(ZoneInfo(timezone)).date())
        if literal != proposed:
            return None
        found = True
    return proposed if found else None


def newer_slot_disagrees(
    proposed: tuple[date, time] | None,
    cited: tuple[SourceObservation, ...],
    observations: tuple[SourceObservation, ...],
    timezone: str,
) -> bool:
    if proposed is None:
        return False
    first_cited = min((item.event_at for item in cited if item.event_at), default=None)
    for item in observations:
        if item.source != "telegram" or item in cited or item.event_at is None:
            continue
        if first_cited is not None and item.event_at < first_cited:
            continue
        alternate = message_slot(item.text, item.event_at.astimezone(ZoneInfo(timezone)).date())
        if alternate is not None and alternate != proposed:
            return True
    return False


def owner_meeting_check(
    query: str,
    followup: str,
    *,
    anchor: date,
    timezone: str,
    awaiting_time: bool,
    cited_slot: tuple[date, time] | None = None,
    offer_creation: bool = True,
    disputed: bool = False,
) -> MeetingCalendarCheck | None:
    """Bind one explicit conflict question or clock clarification to a resolved day."""
    text = " ".join(followup.casefold().strip(" ?!.").split())
    question = re.fullmatch(
        r"(?:а )?(?:это |встреча |она )?(?:не )?(?:пересекается|совпадает)"
        r"(?: (?:с (?:моими )?планами|с (?:моим )?расписанием|с чем-нибудь"
        r"(?: в календаре)?))?",
        text,
    )
    clock = parse_calendar_clock(text.removeprefix("в ")) if awaiting_time else None
    if not question and not (clock and clock[2]):
        return None
    if disputed:
        cited_slot = None
    resolution = resolve_calendar_day(query, anchor_date=anchor)
    if resolution.status == "missing" and cited_slot is not None:
        day = cited_slot[0]
    elif resolution.status == "resolved":
        day = date.fromisoformat(resolution.day)
    else:
        return None
    if re.search(
        r"\b(?:прошл\w*|минувш\w*|следующ\w*|через|позапрошл\w*)\b",
        query,
        re.IGNORECASE,
    ):
        return None
    clocks = calendar_clock_spans(query)
    start = None
    if clock is not None and clock[2]:
        start = time(clock[0], clock[1])
    elif len(clocks) == 1 and clocks[0].role == "start" and clocks[0].status == "resolved":
        start = time.fromisoformat(clocks[0].value)
    elif not clocks and cited_slot is not None and cited_slot[0] == day:
        return MeetingCalendarCheck(
            day, timezone, cited_slot[1], from_message=True, offer_creation=offer_creation
        )
    return MeetingCalendarCheck(
        day, timezone, start, offer_creation=offer_creation and not disputed, disputed=disputed
    )


def cited_meeting_change(
    request: SourceTaskRequest,
    plan: SourceSearchPlan,
    snapshot: SourceTaskSnapshot,
    citations: tuple[str, ...],
) -> MeetingChange | None:
    if (
        request.sources != ("telegram",)
        or plan.telegram_match != "peer_dialogue"
        or snapshot.request_id != request.request_id
        or snapshot.scope != request.scope
        or snapshot.plan_digest != plan.digest
        or not any(
            c.source == "telegram"
            and (
                c.status == "searched"
                or (
                    c.status == "partial"
                    and c.more
                    and c.detail in {"peer_dialogue_recent", "peer_dialogue"}
                )
            )
            for c in snapshot.coverage
        )
        or any(item.completeness != "complete" for item in snapshot.items)
    ):
        return None
    cited = tuple(
        item
        for item in snapshot.items
        if item.source == "telegram" and item.source_ref in citations
    )
    if not cited:
        return None
    dialogue = _meeting_dialogue(cited, snapshot.items, named_peer=True)
    return assess_meeting_change(dialogue, citations, request.scope.timezone)


def grounded_meeting_followup(
    request: SourceTaskRequest,
    plan: SourceSearchPlan,
    snapshot: SourceTaskSnapshot,
    *,
    answer: str,
    citations: tuple[str, ...],
    followup: str,
    awaiting_time: bool,
) -> MeetingCalendarCheck | None:
    """Interpret the live source result without depending on a desktop card or UI."""
    if (
        snapshot.request_id != request.request_id
        or snapshot.scope != request.scope
        or snapshot.plan_digest != plan.digest
    ):
        return None
    cited = tuple(
        item
        for item in snapshot.items
        if item.source == "telegram" and item.source_ref in citations
    )
    if not cited:
        return None
    timezone = request.scope.timezone
    anchor = request.created_at.astimezone(ZoneInfo(timezone)).date()
    dialogue = _meeting_dialogue(
        cited, snapshot.items, named_peer=plan.telegram_match in {"peer", "peer_dialogue"}
    )
    if not dialogue:
        cited = ()
    change = cited_meeting_change(request, plan, snapshot, citations)
    if change is not None:
        # The owner may have originally asked about Friday. A confirmed move to
        # Saturday must compare Saturday's agenda even when Friday is still in the query.
        check = owner_meeting_check(
            request.user_text,
            followup,
            anchor=anchor,
            timezone=timezone,
            awaiting_time=awaiting_time,
            cited_slot=change.calendar_slot,
            offer_creation=False,
            disputed=change.status == "unclear",
        )
        if check is None:
            return None
        if change.status == "unclear":
            return replace(check, change=change)
        return replace(
            check,
            day=change.calendar_slot[0],
            start=change.calendar_slot[1],
            from_message=True,
            offer_creation=False,
            change=change,
        )
    proposed = cited_meeting_slot(answer, cited, anchor, timezone)
    return owner_meeting_check(
        request.user_text,
        followup,
        anchor=anchor,
        timezone=timezone,
        awaiting_time=awaiting_time,
        cited_slot=proposed,
        offer_creation=any(confirms_meeting(item.text) for item in cited),
        disputed=any(c.detail == "peer_dialogue_incomplete" for c in snapshot.coverage)
        or newer_slot_disagrees(proposed, cited, dialogue, timezone)
        or meeting_may_have_changed(answer)
        or any(meeting_may_have_changed(item.text) for item in dialogue),
    )


def meeting_calendar_summary(
    answer: GroundedCalendarAnswer,
    check: MeetingCalendarCheck,
    *,
    as_of: datetime | None = None,
    offer_on_conflict: bool = False,
    mobile_create: bool | None = None,
) -> str:
    if answer.proposal.day != check.day or answer.proposal.timezone != check.timezone:
        return ""
    if answer.answer_kind != "agenda" or answer.receipt.status not in {"empty", "ok"}:
        return "Полной картины занятости за этот день пока нет."
    if check.start is None:
        if check.disputed:
            return "Планы могли измениться. На какое время проверить возможный вариант?"
        return (
            f"Проверила выбранные календари за {check.day:%d.%m}. На какое время сверить встречу?"
        )
    try:
        instant = local_instant(check.day, check.start, check.timezone).astimezone(UTC)
    except ValueError:
        return "В этот день местное время начала неоднозначно или отсутствует. Уточни время."
    window = answer.receipt.read_window
    if not window.starts_at <= instant < window.ends_at:
        return "Время встречи за пределами проверенного периода."
    change = check.change
    existing = None
    if change is not None and change.topic:
        candidates = [
            entry
            for entry in answer.agenda
            if entry.status != "cancelled"
            and entry.starts_at is not None
            and entry.title.strip().casefold() == change.topic
            and (
                entry.starts_at.astimezone(ZoneInfo(check.timezone)).date(),
                entry.starts_at.astimezone(ZoneInfo(check.timezone)).time(),
            )
            == change.original
        ]
        if len(candidates) == 1:
            existing = candidates[0]
    note = ""
    if change is not None:
        note = change.description() + " "
    # A receipt can arrive after the intended start, or the start can pass while rendering.
    checked_at = answer.receipt.received_at
    if as_of is not None:
        checked_at = max(checked_at, as_of)
    consider_original_separately = (
        existing is not None
        and change is not None
        and change.status == "confirmed_move"
        and instant > checked_at
    )
    agreed_end = (
        instant + timedelta(minutes=change.duration_minutes)
        if mobile_create is not None
        and change is not None
        and change.status == "confirmed"
        and change.duration_minutes is not None
        and instant > checked_at
        else None
    )
    local_window = f"в {check.start:%H:%M}"
    if agreed_end is not None:
        local_end = agreed_end.astimezone(ZoneInfo(check.timezone))
        local_window = f"с {check.start:%H:%M} до {local_end:%H:%M}"
        if local_end.date() != check.day:
            local_window += f" {local_end:%d.%m}"
    upcoming = []
    conflicts = []
    for event in answer.agenda:
        if event.status == "cancelled" or (consider_original_separately and event == existing):
            continue
        interval = occurrence_interval(event)
        if interval.starts_at <= instant < interval.ends_at or (
            agreed_end is not None and instant < interval.starts_at < agreed_end
        ):
            conflicts.append(event.title or "(без названия)")
        elif interval.starts_at > instant:
            upcoming.append(interval.starts_at)
    prefix = (
        "Если рассматривать это как возможное время, "
        if check.disputed
        else ""
        if change is not None
        else "Если речь о времени из сообщения, "
        if check.from_message
        else ""
    )
    if instant <= checked_at:
        elapsed = note + (prefix + f"время начала {check.start:%H:%M} уже наступило. ").capitalize()
        if conflicts:
            return (
                elapsed
                + "На этот момент в выбранных календарях были записи: "
                + ", ".join(conflicts)
            )
        return elapsed + "На момент начала пересечений в выбранных календарях не было."
    if change is not None and change.status in {"confirmed_move", "cancelled"}:
        if existing is None:
            note += (
                "Исходную запись не удалось однозначно определить по этому календарному ответу. "
            )
        else:
            note += (
                f"Нашла запись «{existing.title}» на {change.original[0]:%d.%m} "
                f"в {change.original[1]:%H:%M}. "
            )
            if change.status == "cancelled":
                note += "Если это та встреча, её можно отменить вручную в календаре. "
            else:
                note += "Если это та встреча, её можно перенести вручную в календаре. "
                interval = occurrence_interval(existing)
                if interval.starts_at <= instant < interval.ends_at:
                    note += "Сейчас эта запись занимает новое время. "
                note += "Остальные записи проверила отдельно. "
    if conflicts:
        label = (prefix + f"{local_window} в выбранных календарях уже стоит: ").capitalize()
        text = note + label + ", ".join(conflicts)
        if offer_on_conflict and check.offer_creation:
            text += ". Всё равно добавить встречу на это время?"
        return text
    label = f"на {check.start:%H:%M}"
    if agreed_end is not None and agreed_end <= window.ends_at:
        label = local_window
    summary = (
        prefix
        + f"{label} "
        + ("других " if consider_original_separately else "")
        + "пересечений в выбранных календарях нет."
    ).capitalize()
    if upcoming:
        next_start = min(upcoming).astimezone(ZoneInfo(check.timezone))
        summary += f" Ближайшая следующая запись в этот день в {next_start:%H:%M}."
    if agreed_end is not None and agreed_end > window.ends_at:
        summary += " Часть встречи приходится на следующий день. Его ещё нужно проверить."
    if check.offer_creation and mobile_create is True:
        summary += " Чтобы записать встречу, напиши «добавь»."
    elif check.offer_creation and mobile_create is None:
        summary += " Добавить встречу? В «Добавить событие» уточни время окончания."
    return note + summary
