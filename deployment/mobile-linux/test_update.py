"""Failure cases at the filesystem switch and recovery boundaries."""

import json

import pytest
from update import BASE, CANDIDATE, LAUNCHER, Releases, install_lock, write_record


class FakeService:
    def __init__(self, releases):
        self.releases = releases
        self.failed = set()
        self.restarts = 0

    def restart(self):
        self.restarts += 1

    def health(self, version, launcher):
        if version in self.failed:
            raise RuntimeError("synthetic startup failure")
        assert self.releases.current() == version
        assert self.releases.runner.read_bytes() == launcher
        return {"endpoint": "https://127.0.0.1:18001", "sha256": "b" * 64}


class TestUpdate:
    @pytest.fixture(autouse=True)
    def prepare(self, tmp_path):
        self.root = tmp_path
        old = {LAUNCHER: b"# old", "code/alembic.ini": b"schema"}
        self.old = old
        self.new = {**old, LAUNCHER: b"# new"}
        for name, content in old.items():
            p = self.root / name
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(content)
        self.releases = Releases(self.root, old, self.new, CANDIDATE)
        self.service = FakeService(self.releases)

    def test_failed_candidate_rolls_back_without_another_attempt(self):
        self.service.failed.add(CANDIDATE)
        with pytest.raises(RuntimeError):
            self.releases.switch(CANDIDATE, self.service)
        assert self.releases.current() == BASE
        assert not self.releases.pending.exists()
        assert self.service.restarts == 2

    def test_interrupted_transition_recovers_on_next_invocation(self):
        identity = self.service.health(BASE, self.old[LAUNCHER])
        write_record(self.releases.pending, {"previous": BASE, "endpoint": identity})
        self.releases.select(CANDIDATE)
        self.releases.switch(BASE, self.service)
        assert self.releases.current() == BASE
        assert not self.releases.pending.exists()
        assert self.service.restarts == 1

    def test_failed_recovery_keeps_journal_for_retry(self):
        record = {"previous": BASE, "endpoint": self.service.health(BASE, self.old[LAUNCHER])}
        write_record(self.releases.pending, record)
        self.releases.select(CANDIDATE)
        self.service.failed.add(BASE)
        with pytest.raises(RuntimeError):
            self.releases.switch(BASE, self.service)
        assert json.loads(self.releases.pending.read_text()) == record
        self.service.failed.clear()
        self.releases.switch(BASE, self.service)
        assert not self.releases.pending.exists()

    def test_changed_tls_is_rejected_even_if_new_binary_started(self):
        original_health = self.service.health
        self.service.health = lambda v, b: (
            original_health(v, b)
            if v == BASE
            else {"endpoint": "https://127.0.0.1:18001", "sha256": "c" * 64}
        )
        with pytest.raises(ValueError, match="certificate changed"):
            self.releases.switch(CANDIDATE, self.service)
        assert self.releases.current() == BASE

    def test_repeat_is_idempotent(self):
        self.releases.switch(CANDIDATE, self.service)
        self.releases.switch(CANDIDATE, self.service)
        assert self.service.restarts == 1

    def test_schema_change_is_refused_before_selection(self):
        with pytest.raises(ValueError, match="not qualified"):
            Releases(
                self.root, self.old, {**self.new, "code/alembic.ini": b"new schema"}, CANDIDATE
            )
        assert self.releases.current() == BASE

    def test_tampered_staged_code_never_starts(self):
        self.releases.prepare(CANDIDATE)
        (self.releases.directory / CANDIDATE / "code/alembic.ini").write_text("changed")
        with pytest.raises(ValueError, match="differs from qualified"):
            self.releases.switch(CANDIDATE, self.service)
        assert self.service.restarts == 0

    def test_another_run_cannot_share_the_lock(self):
        lock_path = self.root / "lock"
        with install_lock(lock_path), pytest.raises(BlockingIOError), install_lock(lock_path):
            pytest.fail("second process was admitted")
