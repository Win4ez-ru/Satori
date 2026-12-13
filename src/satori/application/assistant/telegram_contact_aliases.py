"""Owner-chosen contact labels. They resolve identities, never authorize a read."""

# ruff: noqa: RUF001 - Russian inflection and Unicode names.
import re
import unicodedata
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_ALIASES = 64
AliasOperation = Literal["list", "bind", "forget"]
AliasStatus = Literal["listed", "saved", "removed", "conflict", "unavailable", "limit"]


def owner_label(value: str) -> str:
    value = unicodedata.normalize("NFC", value.strip())
    if not 1 <= len(value) <= 64 or not re.fullmatch(r"[^\W\d_]+(?:[ ’'-][^\W\d_]+){0,3}", value):
        raise ValueError("contact_alias_name_invalid")
    return value


def label_forms(label: str) -> frozenset[str]:
    """Recognize common Russian instrumental forms for known contact labels."""
    key = owner_label(label).casefold()
    forms = {key}
    if re.fullmatch("[а-яё]{2,32}", key):
        stem = key[:-1]
        if key.endswith(("й", "ь")):
            forms.add(stem + "ем")
        elif key.endswith("я"):
            forms.update((stem + "ей", stem + "ёй"))
        elif key.endswith("а"):
            forms.add(stem + ("ей" if stem.endswith(("ж", "ш", "ч", "щ", "ц")) else "ой"))
        elif key[-1] in "бвгджзклмнпрстфхцчшщ":
            forms.add(key + "ом")
    return frozenset(forms)


class _AliasDTO(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class AliasView(_AliasDTO):
    binding_id: UUID = Field(repr=False)
    label: str = Field(repr=False)
    title: str = Field(min_length=1, max_length=160, repr=False)

    _label = field_validator("label")(owner_label)

    @field_validator("title")
    @classmethod
    def plain_title(cls, value: str) -> str:
        if any(unicodedata.category(ch).startswith("C") for ch in value):
            raise ValueError("contact_alias_title_invalid")
        return value


class AliasCommand(_AliasDTO):
    v: Literal[4] = 4
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    operation: AliasOperation
    selection: str | None = Field(default=None, min_length=1, max_length=80, repr=False)
    label: str | None = Field(default=None, repr=False)
    binding_id: UUID | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def check_fields(self) -> "AliasCommand":
        if self.operation == "bind":
            if not self.selection or self.label is None or self.binding_id is not None:
                raise ValueError("contact_alias_command_invalid")
            if owner_label(self.label) != self.label:
                raise ValueError("contact_alias_name_invalid")
        elif (
            self.selection is not None
            or self.label is not None
            or ((self.operation == "forget") != (self.binding_id is not None))
        ):
            raise ValueError("contact_alias_command_invalid")
        return self


class AliasResult(_AliasDTO):
    v: Literal[4] = 4
    event_seq: int = Field(gt=0)
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    status: AliasStatus
    aliases: tuple[AliasView, ...] = Field(max_length=MAX_ALIASES, repr=False)
