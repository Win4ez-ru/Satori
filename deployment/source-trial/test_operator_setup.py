"""Exercise the owner's interactive choices without using a network or an account."""

import io
import json
import subprocess
import tarfile

import connect
import pytest


@pytest.mark.parametrize("lost_response", [False, True])
def test_phone_setup_can_reauthenticate_before_one_dispatch(monkeypatch, tmp_path, lost_response):
    argv = connect.admin.base("192.0.2.1", "operator", tmp_path / "expired-socket")
    conn = argv, "operator@192.0.2.1"
    calls = []

    def transport(cmd, **kwargs):
        calls.append(cmd)
        # Let the installed SSH client resolve the options without making a connection.
        options = subprocess.check_output([cmd[0], "-G", *cmd[1:-1]], text=True)
        effective = dict(line.split(" ", 1) for line in options.splitlines() if " " in line)
        assert effective["batchmode"] in {"no", "false"}
        assert effective["controlmaster"] == "auto"
        assert effective["controlpersist"] == "300"
        assert effective["controlpath"] == str(tmp_path / "expired-socket")
        assert effective["stricthostkeychecking"] in {"yes", "true"}
        assert json.loads(kwargs["input"]) == {"op": "phone-setup", "password": "fixture-only"}
        assert all("fixture-only" not in arg for arg in cmd)
        if lost_response:
            raise subprocess.CalledProcessError(255, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b'{"ok":true}')

    monkeypatch.setattr(connect.admin, "run", transport)
    if lost_response:
        with pytest.raises(connect.UserError, match="SSH"):
            connect.rpc(conn, "phone-setup", password="fixture-only")
    else:
        assert connect.rpc(conn, "phone-setup", password="fixture-only") == {"ok": True}
    assert len(calls) == 1


def test_repairs_selected_chat_on_existing_server_without_reenrolling(monkeypatch, tmp_path):
    result = {"meeting": "no_confirmed_evidence"}
    replies = iter(
        [
            {"release": "a" * 64, "telegram_configured": True},
            connect.UserError("telegram_createPrivateChat_400"),
            {"restored": True},
            result,
        ]
    )
    operations = []

    def rpc(_conn, op, **fields):
        operations.append(op)
        response = next(replies)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(connect, "rpc", rpc)
    monkeypatch.setattr("builtins.input", lambda _: "@fixture")
    connect.run(None, "recover-chat", tmp_path)
    assert operations == ["ping", "tg-meeting", "tg-recover", "tg-meeting"]
    assert (tmp_path / "telegram-read-trial.json").is_file()


@pytest.mark.parametrize("write", [False, True])
def test_phone_grants_selected_calendars_and_separate_write_target(monkeypatch, write):
    replies = {
        "endpoint": {"endpoint": "fixture", "sha256": "fixture"},
        "device": {"deviceID": "phone"},
        "sessions": {"sessions": [{"session_id": "session"}]},
        "calendar-catalog": {
            "catalog_id": "catalog",
            "calendars": [{"index": 1, "title": "Дом"}, {"index": 2, "title": "Работа"}],
        },
    }
    sent = []

    def rpc(_conn, op, *, command):
        assert op == "phone-command"
        sent.append(command)
        return replies.get(command["operation"], {})

    inputs = iter(["1, 2", "да", "да" if write else "нет", *(["2"] if write else [])])
    monkeypatch.setattr("builtins.input", lambda _: next(inputs))
    monkeypatch.setattr(connect, "rpc", rpc)
    connect.phone_trial(None, {"phone_configured": True})
    grant = sent[-1]
    assert all(command["operation"] != "pair-meeting" for command in sent)
    assert grant["indices"] == [1, 2]
    assert grant["allow_meeting_create"] is write
    assert grant.get("create_target_index") == (2 if write else None)


def test_phone_checks_again_without_replacing_code_until_requested(monkeypatch):
    paired = False
    codes = []

    def control(operation):
        if operation == "device":
            if paired:
                return {"deviceID": "phone"}
            raise connect.UserError("phone_pairing_required")
        assert operation == "pair-meeting"
        codes.append(len(codes) + 1)
        return {"code": f"{codes[-1]:06d}"}

    inputs = iter([(0, ""), (1, ""), (1, "код"), (2, "")])

    def answer(_prompt):
        nonlocal paired
        issued, text = next(inputs)
        assert len(codes) == issued
        paired = issued == 2
        return text

    monkeypatch.setattr("builtins.input", answer)
    assert connect.pair_phone(control) == {"deviceID": "phone"}
    assert len(codes) == 2


def test_phone_does_not_open_pairing_window_after_gateway_error():
    def control(operation):
        assert operation == "device"
        raise connect.UserError("phone_core_unavailable")

    with pytest.raises(connect.UserError, match="phone_core_unavailable"):
        connect.pair_phone(control)


def test_qualified_release_contains_the_reviewed_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(connect, "ART", tmp_path / "no-local-artifacts")
    core = (connect.HERE / "core-base.sha256").read_text().splitlines()
    expected = {line.split("  ", 1)[1] for line in core}
    expected.update((connect.HERE / "core-added.txt").read_text().splitlines())
    assert "src/satori/application/assistant/meeting_create.py" in expected
    assert "src/satori/server/mobile_meeting_create.py" in expected
    bundle = connect.archive()
    assert connect.archive() == bundle
    with tarfile.open(fileobj=io.BytesIO(bundle)) as release:
        assert {"stage_core.py", "core-layouts.sha256", "core-overlay.sha256"} <= set(
            release.getnames()
        )
        overlay = {
            name.removeprefix("overlay/")
            for name in release.getnames()
            if name.startswith("overlay/")
        }
        assert overlay == expected
        for name in overlay:
            assert (
                release.extractfile("overlay/" + name).read() == (connect.ROOT / name).read_bytes()
            )


def test_release_rejects_changed_core_before_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(connect, "ROOT", tmp_path)
    for line in (connect.HERE / "core-overlay.sha256").read_text().splitlines():
        target = tmp_path / line.split("  ", 1)[1]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"unreviewed content")
    with pytest.raises(connect.UserError, match="SHA-256"):
        connect.archive()


def test_release_rejects_path_outside_reviewed_core(tmp_path, monkeypatch):
    import shutil

    stage = tmp_path / "copy"
    shutil.copytree(connect.HERE, stage)
    monkeypatch.setattr(connect, "HERE", stage)
    with (stage / "core-added.txt").open("a") as added:
        added.write("src/satori/../../private.py\n")
    with pytest.raises(connect.UserError, match="список"):
        connect.archive()


@pytest.mark.parametrize("agree", [False, True])
def test_reselect_existing_server_reads_only_after_confirmed_new_choice(
    monkeypatch, tmp_path, agree
):
    operations = []

    def rpc(_conn, op, **fields):
        operations.append(op)
        if op == "ping":
            return {"release": "b" * 64, "telegram_configured": True}
        if op == "tg-chats":
            return {"choices": [{"id": 123, "title": "Собеседник"}]}
        if op == "tg-select":
            assert fields == {"handle": 123}
            return {"selected": True}
        if op == "tg-meeting":
            return {"meeting": "no_confirmed_evidence"}
        raise AssertionError(op)

    monkeypatch.setattr(connect, "rpc", rpc)
    inputs = iter(["", "1", "да" if agree else "нет", "нет"])
    monkeypatch.setattr("builtins.input", lambda _: next(inputs))
    connect.run(None, "select-chat", tmp_path)
    assert operations == ["ping", "tg-chats"] + (["tg-select", "tg-meeting"] if agree else [])
    assert (tmp_path / "telegram-read-trial.json").exists() is agree


def test_reselect_invalid_username_allows_another_choice_without_history(monkeypatch):
    calls = []

    def rpc(_conn, op, **fields):
        calls.append((op, fields))
        if fields.get("handle") == "@unknown_user":
            raise connect.UserError("telegram_searchPublicChat_400")
        assert fields.get("handle") == "@chosen_user"
        return {"selected": True}

    monkeypatch.setattr(connect, "rpc", rpc)
    inputs = iter(["@unknown_user", "да", "https://t.me/chosen_user", "да"])
    monkeypatch.setattr("builtins.input", lambda _: next(inputs))
    assert connect.select_peer(None)
    assert [op for op, _ in calls] == ["tg-select", "tg-select"]
