import json
import os
from datetime import UTC, datetime

import pytest
from accounts import Gmail, SourceError, Vault
from cryptography.fernet import InvalidToken
from telegram_source import Native, Telegram, UnknownPeer, describe_meeting, meeting_change
from tests.test_gmail_http import Response

from satori.infrastructure.gmail.contracts import GMAIL_SCOPES
from satori.infrastructure.gmail.http import (
    PROFILE_URL,
    REVOKE_URL,
    TOKEN_URL,
    USERINFO_URL,
    GoogleHTTP,
)

TOKEN = {
    "scope": " ".join(GMAIL_SCOPES),
    "token_type": "Bearer",
    "expires_in": 3600,
    "access_token": "fixture-access",
    "refresh_token": "fixture-refresh",
}
FORM = {
    "client_id": "fixture.apps.googleusercontent.com",
    "client_secret": "fixture-client-secret",
    "grant_type": "authorization_code",
    "redirect_uri": "http://127.0.0.1:11111/oauth/fixture",
    "code": "fixture-code",
    "code_verifier": "fixture-verifier",
}
STAMP = int(datetime(2026, 11, 25, 9, tzinfo=UTC).timestamp())


class Google:
    def __init__(self):
        self.subject = "123"
        self.token = TOKEN.copy()
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append(url)
        data = (
            {
                TOKEN_URL: self.token,
                USERINFO_URL: {"sub": self.subject},
                PROFILE_URL + "?fields=emailAddress": {"emailAddress": "test@example.invalid"},
                REVOKE_URL: {},
            }
        )[url]
        return json.dumps(data).encode()


def message(mid, who, text, ts=STAMP):
    return {
        "@type": "message",
        "id": mid,
        "chat_id": 123,
        "date": ts,
        "sender_id": {"@type": "messageSenderUser", "user_id": who},
        "is_outgoing": who == 456,
        "content": {"@type": "messageText", "text": {"text": text, "entities": []}},
        "can_be_saved": True,
        "auto_delete_in": 0,
    }


class TDFixture:
    def __init__(self):
        self.account = 456
        self.authorized = False
        self.params = None
        self.calls = []

    def rpc(self, method, **fields):
        self.calls.append(method)
        if method == "getAuthorizationState":
            return {
                "@type": (
                    "authorizationStateWaitTdlibParameters"
                    if self.params is None
                    else "authorizationStateReady"
                    if self.authorized
                    else "authorizationStateWaitPhoneNumber"
                )
            }
        if method == "setTdlibParameters":
            self.params = fields
        if method == "getMe":
            return {"@type": "user", "id": self.account, "type": {"@type": "userTypeRegular"}}
        if method in {"searchPublicChat", "getChat"}:
            return {
                "@type": "chat",
                "id": 123,
                "type": {"@type": "chatTypePrivate", "user_id": 123},
                "has_protected_content": False,
            }
        if method == "getUser":
            return {"@type": "user", "id": 123, "type": {"@type": "userTypeRegular"}}
        return {"@type": "ok"}

    def close(self):
        pass


@pytest.fixture
def storage(tmp_path):
    key = os.urandom(32)
    return tmp_path, key


def test_gmail_real_vault_restart_rotation_and_revocation(storage):
    root, key = storage
    store = Vault(root, key)
    http = Google()
    auth = Gmail(store, http, lambda _: TOKEN)
    assert auth.enroll(FORM, "test@example.invalid")["account"] == "test@example.invalid"
    content = (root / "accounts.v1").read_bytes()
    assert all(
        v.encode() not in content for v in ("fixture-refresh", "fixture-client-secret", "123")
    )
    assert (root / "accounts.v1").stat().st_mode & 0o777 == 0o600
    with pytest.raises(InvalidToken):
        Vault(root, os.urandom(32))

    def rotate(form):
        assert form["refresh_token"] == "fixture-refresh"
        return {**TOKEN, "refresh_token": "fixture-rotated"}

    assert Gmail(Vault(root, key), http, rotate).check()["account"] == "test@example.invalid"
    assert Vault(root, key).values["gmail"]["refresh_token"] == "fixture-rotated"

    def revoked(_):
        raise SourceError("gmail_reauthorization_required")

    with pytest.raises(SourceError, match="reauthorization"):
        Gmail(Vault(root, key), http, revoked).check()
    assert "gmail" not in Vault(root, key).values


def test_enroll_check_and_disconnect_through_actual_google_transport(storage):
    provider = Google()

    class Endpoints:
        def open(self, request, *, timeout):
            url = request.full_url
            body = provider.request(request.get_method(), url)
            return Response(url=url, body=body)

    gmail = Gmail(Vault(*storage), GoogleHTTP(opener=Endpoints()), lambda _: TOKEN)
    assert gmail.enroll(FORM, "test@example.invalid") == gmail.check()
    assert gmail.disconnect()["provider_revocation_confirmed"]
    assert provider.calls == [
        TOKEN_URL,
        USERINFO_URL,
        PROFILE_URL + "?fields=emailAddress",
        USERINFO_URL,
        PROFILE_URL + "?fields=emailAddress",
        REVOKE_URL,
    ]


def test_native_td_error_reports_only_operation_and_status():
    class Wire:
        def td_send(self, client, data):
            self.tag = json.loads(data)["@extra"]

        def td_receive(self, timeout):
            return json.dumps(
                {
                    "@client_id": 7,
                    "@extra": self.tag,
                    "@type": "error",
                    "code": 403,
                    "message": "private diagnostic never shown",
                }
            ).encode()

    native = Native.__new__(Native)
    native.lib, native.client = Wire(), 7
    with pytest.raises(SourceError, match=r"^telegram_getChatHistory_403$"):
        native.rpc("getChatHistory")


def test_cold_selected_chat_recovers_verified_identity_and_reads_paged_history(storage):
    stamp = int(datetime.now(UTC).timestamp()) - 4
    sample = [
        message(2, 456, "Договорились", stamp + 1),
        message(1, 123, "Давай на покер завтра в 19:00?", stamp),
    ]

    class ColdTD(TDFixture):
        warm = False
        resolved = 123

        def rpc(self, method, **fields):
            if method == "getChat" and not self.warm:
                raise UnknownPeer("telegram_getChat_400")
            if method == "createPrivateChat" and not self.warm:
                # Exact operator-safe failure recorded after the real server restart.
                raise SourceError("telegram_createPrivateChat_400")
            if method == "searchPublicChat":
                self.warm = True
                result = super().rpc(method, **fields)
                return {**result, "id": self.resolved}
            if method == "getChatHistory":
                assert fields["chat_id"] == 123
                self.calls.append(method)
                pages = {0: sample[:1], 2: sample, 1: sample[1:]}
                return {"@type": "messages", "messages": pages[fields["from_message_id"]]}
            return super().rpc(method, **fields)

    first = Telegram(Vault(*storage), TDFixture)
    first.enroll(123, "a" * 32)
    first.client.authorized = True
    first.select("@fixture")
    native = ColdTD()
    native.authorized = True
    second = Telegram(Vault(*storage), lambda: native)
    assert second.read_meeting()["time"] == "19:00"
    assert native.calls.count("getChatHistory") == 3
    native.warm, native.resolved = False, 999
    native.calls.clear()
    with pytest.raises(SourceError, match="telegram_peer_changed"):
        second.read_meeting()
    assert "getChatHistory" not in native.calls

    original = second.configured()
    old = {k: v for k, v in original.items() if k not in {"username", "restore_from_list"}}
    second.vault.set("telegram", old)
    native.warm = False
    with pytest.raises(SourceError, match="telegram_selected_peer_unavailable"):
        second.read_meeting()
    assert "getChats" not in native.calls
    native.resolved = 123
    assert second.recover("@fixture")["restored"]
    assert second.configured()["selection"] == old["selection"]


def test_other_gmail_address_cannot_be_enrolled(storage):
    with pytest.raises(SourceError, match="wrong_test_gmail_selected"):
        Gmail(Vault(*storage), Google()).enroll(FORM, "other@example.invalid")
    assert not Vault(*storage).values


def test_wrong_google_subject_does_not_read_gmail(storage):
    store = Vault(*storage)
    http = Google()
    gmail = Gmail(store, http, lambda _: TOKEN)
    gmail.enroll(FORM, "test@example.invalid")
    http.subject = "different"
    http.calls.clear()
    with pytest.raises(SourceError, match="account_mismatch"):
        gmail.check()
    assert http.calls == [USERINFO_URL]


@pytest.mark.parametrize(
    "delta", [{"scope": "https://mail.google.com/"}, {"expires_in": 0}, {"token_type": "Basic"}]
)
def test_broad_or_invalid_google_tokens_never_persist(storage, delta):
    http = Google()
    http.token.update(delta)
    with pytest.raises(SourceError):
        Gmail(Vault(*storage), http).enroll(FORM, "test@example.invalid")
    assert not Vault(*storage).values


def test_temporary_google_error_preserves_the_connection(storage):
    store = Vault(*storage)
    http = Google()

    def offline(_):
        raise ConnectionError("offline")

    gmail = Gmail(store, http, offline)
    gmail.enroll(FORM, "test@example.invalid")
    with pytest.raises(ConnectionError, match="offline"):
        gmail.check()
    assert "gmail" in Vault(*storage).values


def test_telegram_new_worker_same_account_peer_and_tdlib_key(storage):
    native = TDFixture()
    tg = Telegram(Vault(*storage), lambda: native)
    assert tg.enroll(123, "a" * 32)["state"] == "phone"
    native.authorized = True
    assert tg.state()["state"] == "ready"
    tg.select("@fixture")
    restored = TDFixture()
    restored.authorized = True
    restart = Telegram(Vault(*storage), lambda: restored)
    assert restart.state() == tg.state()
    assert restart.state()["selection"] is not None
    assert restored.params["database_encryption_key"] == native.params["database_encryption_key"]
    assert restored.params["database_directory"] == native.params["database_directory"]
    assert not restored.params["use_message_database"]
    restored.account = 999
    with pytest.raises(SourceError, match="account_mismatch"):
        restart.state()
    restored.authorized = False
    with pytest.raises(SourceError, match="reauthorization"):
        restart.read_meeting()
    assert "getChatHistory" not in restored.calls
    restart.disconnect()
    assert "telegram" not in Vault(*storage).values


def test_meeting_has_two_authors_and_no_raw_content():
    def meeting(*args):
        return describe_meeting(meeting_change(*args, evidence_key=b"Q" * 32))

    invite = message(1, 123, "Давай на покер в пятницу в 19:00?")
    ack = message(2, 456, "Договорились", STAMP + 1)
    now = datetime.fromtimestamp(STAMP + 10, UTC)
    assert meeting([invite], 456, 123, now) == {"meeting": "no_confirmed_evidence"}
    result = meeting([ack, invite], 456, 123, now)
    assert result == {
        "meeting": "confirmed",
        "day": "2026-11-27",
        "time": "19:00",
        "timezone": "Europe/Moscow",
    }
    assert meeting(
        [{**ack, "forward_info": {"@type": "messageForwardInfo"}}, invite], 456, 123, now
    ) == {"meeting": "no_confirmed_evidence"}
    with pytest.raises(SourceError, match="inconsistent"):
        meeting([{**ack, "chat_id": 321}, invite], 456, 123, now)


def test_same_source_reproduces_private_meeting_evidence_and_changes_break_it():
    rows = [
        message(2, 456, "Договорились", STAMP + 1),
        message(1, 123, "Давай на покер в пятницу в 19:00?"),
    ]
    now = datetime.fromtimestamp(STAMP + 3, UTC)

    def evidence(messages, key):
        return meeting_change(messages, 456, 123, now, evidence_key=key).evidence

    key = b"Q" * 32
    original = evidence(rows, key)
    assert len(original) == len(set(original)) == 2
    assert evidence(rows, key) == original
    assert evidence(rows, b"B" * 32) != original
    assert (
        evidence(
            [
                rows[0],
                {
                    **rows[1],
                    "content": {
                        "@type": "messageText",
                        "text": {"text": "Давай на кофе в пятницу в 19:00?"},
                    },
                },
            ],
            key,
        )
        != original
    )


def test_socket_rejects_unrecognized_operations_or_extra_fields():
    from source_service import dispatch

    for command in (
        {"op": "sendMessage"},
        {"op": "tg-meeting", "chat_id": 1},
        {"op": "gmail-send"},
    ):
        with pytest.raises(SourceError, match="invalid_command"):
            dispatch(command, None, None)


def test_saved_dialog_absent_from_cold_list_can_recover_by_its_display_name(storage):
    class Dialogs(TDFixture):
        def __init__(self):
            super().__init__()
            self.loaded = False
            self.found = [999]
            self.contacts = [999]

        def rpc(self, method, **fields):
            if method == "getChats":
                assert 1 <= fields["limit"] <= 20
                return {"@type": "chats", "chat_ids": [999] if self.loaded else []}
            if method == "loadChats":
                self.loaded = True
                raise SourceError("telegram_loadChats_404")
            if method == "searchChatsOnServer":
                assert fields == {"query": "Тестовый друг", "limit": 20}
                return {"@type": "chats", "chat_ids": self.found}
            if method == "searchContacts":
                assert fields == {"query": "Тестовый друг", "limit": 20}
                return {"@type": "users", "user_ids": self.contacts}
            if method == "createPrivateChat":
                assert self.contacts == [123]
                assert fields == {"user_id": 123, "force": False}
                return super().rpc("getChat", chat_id=123)
            self.calls.append((method, fields))
            return super().rpc(method, **fields)

    native = Dialogs()
    tg = Telegram(Vault(*storage), lambda: native)
    tg.enroll(123, "a" * 32)
    native.authorized = True
    tg.select("@fixture")
    selected = tg.configured()["selection"]
    with pytest.raises(SourceError, match="telegram_selected_peer_not_in_recent"):
        tg.recover("")
    assert native.loaded
    with pytest.raises(SourceError, match="telegram_selected_peer_not_in_search"):
        tg.recover("Тестовый друг")
    native.found = [999, 123]
    assert tg.recover("Тестовый друг")["restored"]
    assert tg.configured()["selection"] == selected
    assert tg.configured()["peer"] == 123
    assert "Тестовый друг".encode() not in (storage[0] / "accounts.v1").read_bytes()
    assert ("getChat", {"chat_id": 999}) not in native.calls
    assert "getChatHistory" not in native.calls
    native.found, native.contacts = [], [123]
    assert tg.recover("Тестовый друг")["restored"]
    assert tg.configured()["peer"] == 123


def test_telegram_native_reply_acknowledges_the_same_stable_invitation():
    invitation = message(10, 123, "Давай на покер в пятницу в 19?")
    agreement = {
        **message(11, 456, "Договорились", STAMP + 1),
        "reply_to": {"@type": "messageReplyToMessage", "chat_id": 123, "message_id": 10},
    }
    now = datetime.fromtimestamp(STAMP + 10, UTC)
    actual = meeting_change([agreement, invitation], 456, 123, now, evidence_key=b"K" * 32)
    assert actual is not None
    assert actual.status == "confirmed"
    assert len(actual.evidence) == 2
    assert all(len(ref.removeprefix("telegram:")) == 64 for ref in actual.evidence)

    # Replying to a message outside the selected history cannot confirm this invitation.
    agreement["reply_to"]["message_id"] = 9
    assert meeting_change([agreement, invitation], 456, 123, now, evidence_key=b"K" * 32) is None


def test_unexpected_history_error_reports_stage_without_provider_data(storage):
    class Malformed(TDFixture):
        def rpc(self, method, **fields):
            if method == "getChatHistory":
                raise RuntimeError("fixture private conversation")
            return super().rpc(method, **fields)

    native = Malformed()
    tg = Telegram(Vault(*storage), lambda: native)
    tg.enroll(123, "a" * 32)
    native.authorized = True
    tg.select("@fixture")
    with pytest.raises(
        SourceError, match=r"^telegram_history_decode_failed_telegram_source_[0-9]+$"
    ):
        tg.read_meeting()
