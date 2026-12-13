"""TDLib delivery metadata used when attributing a meeting decision to a person."""

from collections.abc import Mapping


def directly_authored(row: Mapping[str, object]) -> bool:
    """Exclude automated or undelivered text even when sender_id is the account's own ID."""
    if any(
        row.get(field) is not None
        for field in ("sending_state", "scheduling_state", "import_info", "guest_bot_caller_id")
    ):
        return False
    if row.get("is_from_offline", False) is not False:
        return False
    for field in ("via_bot_user_id", "sender_business_bot_user_id"):
        identifier = row.get(field, 0)
        if type(identifier) is not int or identifier != 0:
            return False
    return True
