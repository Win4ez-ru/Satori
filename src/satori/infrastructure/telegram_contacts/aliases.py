"""Account- and profile-scoped private contact settings with atomic writes."""

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from satori.application.assistant.telegram_contact_aliases import (
    MAX_ALIASES,
    AliasStatus,
    AliasView,
    label_forms,
    owner_label,
)


class TelegramContactAliases:
    def __init__(self, profile: Path, profile_id: UUID) -> None:
        self.path = profile / "telegram-contacts" / "aliases.sqlite3"
        self.profile_id = str(profile_id)

    @contextmanager
    def _open(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        path = self.path
        if not path.is_absolute() or any(p.is_symlink() for p in path.parents):
            raise ValueError("contact_alias_path_invalid")
        if write:
            path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.parent.exists():
            directory = path.parent.lstat()
            if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
                raise ValueError("contact_alias_directory_invalid")
        flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT | os.O_RDWR if write else os.O_RDONLY)
        try:
            fd = os.open(path, flags, 0o600)
        except FileNotFoundError:
            if write:
                raise
            yield None
            return
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("contact_alias_file_invalid")
            db = sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True)
            try:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS aliases (profile TEXT NOT NULL, "
                        "account INTEGER NOT NULL, binding TEXT PRIMARY KEY, label TEXT NOT NULL, "
                        "title TEXT NOT NULL, peer INTEGER NOT NULL, "
                        "UNIQUE(profile, account, label))"
                    )
                yield db
                if write:
                    db.commit()
            finally:
                db.close()
        finally:
            os.close(fd)

    def _rows(self, db: sqlite3.Connection, account: int) -> list[tuple[AliasView, int]]:
        if type(account) is not int or not 0 < account < (1 << 53):
            raise ValueError("contact_alias_account_invalid")
        rows = db.execute(
            "SELECT binding, label, title, peer FROM aliases WHERE profile=? AND account=? "
            "ORDER BY label LIMIT ?",
            (self.profile_id, account, MAX_ALIASES + 1),
        ).fetchall()
        if len(rows) > MAX_ALIASES:
            raise ValueError("contact_alias_limit")
        result = []
        for binding, label, title, peer in rows:
            if type(peer) is not int or peer == account or not 0 < peer < (1 << 53):
                raise ValueError("contact_alias_peer_invalid")
            result.append((AliasView(binding_id=UUID(binding), label=label, title=title), peer))
        return result

    def list(self, account: int) -> tuple[AliasView, ...]:
        with self._open() as db:
            return () if db is None else tuple(view for view, _ in self._rows(db, account))

    def resolve(self, account: int, query: str) -> int | None:
        with self._open() as db:
            if db is None:
                return None
            key = query.casefold()
            peers = {
                peer for view, peer in self._rows(db, account) if key in label_forms(view.label)
            }
            if len(peers) > 1:
                raise ValueError("contact_alias_conflict")
            return next(iter(peers), None)

    def bind(self, account: int, peer: int, label: str, title: str) -> AliasStatus:
        if type(peer) is not int or not 0 < peer < (1 << 53) or peer == account:
            raise ValueError("contact_alias_peer_invalid")
        entry = AliasView(binding_id=uuid4(), label=owner_label(label), title=title)
        forms = label_forms(entry.label)
        with self._open(write=True) as db:
            assert db is not None
            rows = self._rows(db, account)
            for old, target in rows:
                if forms & label_forms(old.label):
                    if old.label.casefold() == entry.label.casefold() and target == peer:
                        return "saved"
                    return "conflict"
            if len(rows) >= MAX_ALIASES:
                return "limit"
            db.execute(
                "INSERT INTO aliases (profile, account, binding, label, title, peer) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (self.profile_id, account, str(entry.binding_id), entry.label, entry.title, peer),
            )
        return "saved"

    def forget(self, account: int, binding_id: UUID) -> AliasStatus:
        with self._open(write=True) as db:
            assert db is not None
            deleted = db.execute(
                "DELETE FROM aliases WHERE profile=? AND account=? AND binding=?",
                (self.profile_id, account, str(binding_id)),
            )
            return "removed" if deleted.rowcount == 1 else "unavailable"
