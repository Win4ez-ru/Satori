"""Plain-text presentation for transient portable Calendar agenda answers."""

# ruff: noqa: RUF001 - intentional Russian presentation text.

from zoneinfo import ZoneInfo

from satori.application.assistant.dialogue_contracts import GroundedCalendarAnswer


def calendar_read_text(answer: GroundedCalendarAnswer) -> tuple[str, bool]:
    receipt, proposal = answer.receipt, answer.proposal
    zone = ZoneInfo(receipt.timezone)
    names = {item.source: f"{item.account_title} / {item.title}" for item in answer.calendars}
    rows = [f"{proposal.day:%d.%m.%Y} · {receipt.timezone}"]
    if receipt.status == "partial":
        rows.append("Ответ неполный. Отсутствие других событий не установлено.")
    elif receipt.status == "empty":
        rows.append("Событий в выбранных календарях за этот день не найдено.")
    footer = "Покрытие: только выбранные календари; это не полная личная доступность."
    truncated = False
    for index, event in enumerate(answer.agenda):
        if event.starts_at is not None and event.ends_at is not None:
            start, end = event.starts_at.astimezone(zone), event.ends_at.astimezone(zone)
            if start.date() != proposal.day or end.date() != proposal.day:
                when = f"{start:%d.%m %H:%M}–{end:%d.%m %H:%M}"
            else:
                when = f"{start:%H:%M}–{end:%H:%M}"
        else:
            when = "Весь день"
        row = f"{when} · {event.title} · {names[event.source]}"
        # Leave room for the explicit omission count and coverage in the v1 card bound.
        if len("\n".join([*rows, row, footer])) > 23_700:
            rows.append(
                f"Не показано событий: {len(answer.agenda) - index}. "
                "Ответ неполный из-за ограничения размера карточки."
            )
            truncated = True
            break
        rows.append(row)
    rows.append(footer)
    return "\n".join(rows), truncated
