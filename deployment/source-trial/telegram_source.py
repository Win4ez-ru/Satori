"""Single-owner TDLib session for one explicitly selected private test chat."""

import base64
import contextlib
import hmac
import json
import os
import re
import shutil
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

from accounts import SourceError, binding_id, need
from pydantic import ValidationError

from satori.application.assistant.meeting_changes import assess_meeting_change
from satori.application.assistant.source_answer_contracts import SourceObservation
from satori.desktop.telegram_authorship import directly_authored


def number(value):
    return type(value) is int and 0 < value < 2**53


def username(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", value)


class UnknownPeer(SourceError):
    """The exact user or chat is absent from TDLib's current lookup state."""


@contextlib.contextmanager
def read_stage(failure_code):
    try:
        yield
    except SourceError:
        raise
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        location = errors[0].get("loc", ()) if errors else ()
        field = location[0] if location else None
        if field in {"telegram_reply_to_ref", "event_at", "source_ref", "observed_at", "text"}:
            raise SourceError(failure_code + "_" + field) from None
        raise SourceError(failure_code + "_validation") from None
    except Exception as exc:
        # Validation and native exceptions can contain the entire private message.
        location = ""
        trace = exc.__traceback__
        while trace is not None:
            module = trace.tb_frame.f_globals.get("__name__", "")
            if module in {
                __name__,
                "satori.application.assistant.calendar_chat_lexing",
                "satori.application.assistant.meeting_changes",
            }:
                location = "_" + module.rsplit(".", 1)[-1] + "_" + str(trace.tb_lineno)
            trace = trace.tb_next
        raise SourceError(failure_code + location) from None


def meeting_change(messages, account, peer, now, *, evidence_key):
    key = hmac.digest(evidence_key, b"satori/telegram/meeting-evidence/v1", "sha256")
    rows = {}
    last = 0
    previous_stamp = 0
    for msg in reversed(messages):
        mid, ts = msg.get("id"), msg.get("date")
        need(
            msg.get("chat_id") == peer
            and number(mid)
            and mid > last
            and number(ts)
            and previous_stamp <= ts <= now.timestamp() + 5,
            "telegram_history_inconsistent",
        )
        last, previous_stamp = mid, ts
        sender, content = msg.get("sender_id"), msg.get("content")
        outgoing = msg.get("is_outgoing")
        text = (
            ((content or {}).get("text") or {}).get("text")
            if (
                isinstance(content, dict)
                and content.get("@type") == "messageText"
                and isinstance(content.get("text"), dict)
            )
            else None
        )
        reply = msg.get("reply_to")
        if (
            msg.get("@type") != "message"
            or not isinstance(sender, dict)
            or sender.get("@type") != "messageSenderUser"
            or type(outgoing) is not bool
            or sender.get("user_id") != (account if outgoing else peer)
            or not directly_authored(msg)
            or msg.get("forward_info")
            or msg.get("edit_date")
            or msg.get("can_be_saved") is not True
            or msg.get("is_secret")
            or msg.get("self_destruct_type")
            or msg.get("auto_delete_in") != 0
            or msg.get("self_destruct_in")
            or not isinstance(text, str)
            or not 0 < len(text.strip()) <= 4000
            or now.timestamp() - ts > 7 * 86400
            or (
                reply is not None
                and not (
                    isinstance(reply, dict)
                    and reply.get("@type") == "messageReplyToMessage"
                    and reply.get("chat_id") == peer
                    and reply.get("message_id") in rows
                )
            )
        ):
            rows.clear()
            continue
        evidence = json.dumps(
            [
                account,
                peer,
                mid,
                ts,
                sender["user_id"],
                reply["message_id"] if reply else None,
                text,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        rows[mid] = SourceObservation(
            source="telegram",
            source_ref="telegram:" + hmac.digest(key, evidence, "sha256").hex(),
            telegram_chat_index=1,
            telegram_outgoing=outgoing,
            telegram_reply_to_ref=rows[reply["message_id"]].source_ref if reply else None,
            event_at=datetime.fromtimestamp(ts, UTC),
            observed_at=now,
            text=text,
            completeness="complete",
        )
    values = tuple(rows.values())
    return assess_meeting_change(
        values, tuple(x.source_ref for x in values), "Europe/Moscow", include_initial=True
    )


def describe_meeting(change):
    if change is None:
        return {"meeting": "no_confirmed_evidence"}
    day, clock = change.target or change.agreed
    return {
        "meeting": change.status,
        "day": day.isoformat(),
        "time": clock.strftime("%H:%M"),
        "timezone": "Europe/Moscow",
    }


class Native:
    def __init__(self):
        import tdjson

        self.lib = tdjson
        for logging in (
            {"@type": "setLogStream", "log_stream": {"@type": "logStreamEmpty"}},
            {"@type": "setLogVerbosityLevel", "new_verbosity_level": 0},
        ):
            need(
                json.loads(tdjson.td_execute(json.dumps(logging).encode()))["@type"] == "ok",
                "telegram_log_settings_failed",
            )
        self.client = tdjson.td_create_client_id()

    def rpc(self, method, **fields):
        marker = uuid4().hex
        self.lib.td_send(
            self.client, json.dumps({"@type": method, "@extra": marker, **fields}).encode()
        )
        end = time.monotonic() + 20
        while time.monotonic() < end:
            raw = self.lib.td_receive(min(0.25, end - time.monotonic()))
            if raw:
                need(len(raw) <= 8 * 1024 * 1024, "telegram_response_too_large")
                result = json.loads(raw)
                if result.get("@extra") == marker and result.get("@client_id") == self.client:
                    if result.get("@type") == "error":
                        code = result.get("code")
                        code = code if type(code) is int and 100 <= code <= 599 else 0
                        reason = str(result.get("message", "")).strip().casefold()
                        error = f"telegram_{method}_{code}"
                        if method in {"getChat", "getUser"} and (
                            code == 404
                            or (
                                code == 400
                                and reason
                                in {
                                    "chat not found",
                                    "user not found",
                                    "chat_not_found",
                                    "user_not_found",
                                    "peer_id_invalid",
                                    "user_id_invalid",
                                }
                            )
                        ):
                            raise UnknownPeer(error)
                        raise SourceError(error)
                    return result
        raise SourceError("telegram_timeout")

    def close(self):
        self.rpc("close")
        end = time.monotonic() + 8
        while time.monotonic() < end:
            raw = self.lib.td_receive(0.2)
            if raw:
                row = json.loads(raw)
                if (
                    row.get("@client_id") == self.client
                    and (row.get("authorization_state") or {}).get("@type")
                    == "authorizationStateClosed"
                ):
                    return


class Telegram:
    def __init__(self, vault, factory=Native):
        self.vault, self.factory, self.client = vault, factory, None
        self._before_read = None

    def call(self, method, **fields):
        if self._before_read is not None:
            self._before_read()
        return self.client.rpc(method, **fields)

    def enroll(self, api_id, api_hash):
        need("telegram" not in self.vault.values, "telegram_already_configured")
        need(
            type(api_id) is int
            and 0 < api_id < 2**31
            and isinstance(api_hash, str)
            and re.fullmatch("[0-9a-fA-F]{32}", api_hash),
            "telegram_api_invalid",
        )
        self.vault.set(
            "telegram",
            {
                "api_id": api_id,
                "api_hash": api_hash,
                "directory": uuid4().hex,
                "db_key": base64.b64encode(os.urandom(32)).decode(),
                "account": None,
                "peer": None,
            },
        )
        return self.state()

    def configured(self):
        cfg = self.vault.values.get("telegram")
        need(cfg, "telegram_not_connected")
        return cfg

    def auth(self, cfg=None):
        cfg = self.configured() if cfg is None else cfg
        if self.client is None:
            self.client = self.factory()
        call = self.call
        state = call("getAuthorizationState")["@type"]
        if state == "authorizationStateWaitTdlibParameters":
            folder = self.vault.root / UUID(cfg["directory"]).hex
            folder.mkdir(mode=0o700, exist_ok=True)
            need(not folder.is_symlink(), "invalid_session_path")
            call(
                "setTdlibParameters",
                use_test_dc=False,
                database_directory=str(folder / "database"),
                files_directory=str(folder / "files"),
                database_encryption_key=cfg["db_key"],
                use_file_database=False,
                use_chat_info_database=False,
                use_message_database=False,
                use_secret_chats=False,
                api_id=cfg["api_id"],
                api_hash=cfg["api_hash"],
                system_language_code="ru",
                device_model="Satori server test",
                system_version="Linux",
                application_version="1",
            )
            state = call("getAuthorizationState")["@type"]
        return state

    def state(self):
        cfg = self.configured()
        state = self.auth()
        if state == "authorizationStateReady":
            user = self.call("getMe")
            need(
                user.get("@type") == "user"
                and number(user.get("id"))
                and user.get("type", {}).get("@type") == "userTypeRegular",
                "telegram_account_invalid",
            )
            if cfg["account"] is None:
                self.vault.set("telegram", {**cfg, "account": user["id"]})
            need(self.configured()["account"] == user["id"], "telegram_account_mismatch")
            return {
                "state": "ready",
                "selected": bool(self.configured()["peer"]),
                "selection": self.configured().get("selection"),
                "identity": binding_id(user["id"]),
            }
        if cfg["account"] is not None:
            raise SourceError("telegram_reauthorization_required")
        values = {
            "authorizationStateWaitPhoneNumber": "phone",
            "authorizationStateWaitCode": "code",
            "authorizationStateWaitPassword": "password",
        }
        need(state in values, "telegram_login_state_unsupported")
        return {"state": values[state]}

    def login(self, field, value):
        spec = {
            "phone": ("setAuthenticationPhoneNumber", "phone_number"),
            "code": ("checkAuthenticationCode", "code"),
            "password": ("checkAuthenticationPassword", "password"),
        }
        need(
            field in spec
            and self.state()["state"] == field
            and type(value) is str
            and 0 < len(value) <= 1024,
            "telegram_login_invalid",
        )
        method, name = spec[field]
        self.call(method, **{name: value})
        return self.state()

    def verify_peer(self, chat, *, expected=None):
        ident = chat.get("id")
        if expected is not None:
            need(ident == expected, "telegram_peer_changed")
        need(
            chat.get("@type") == "chat"
            and number(ident)
            and chat.get("type", {}).get("@type") == "chatTypePrivate"
            and chat["type"].get("user_id") == ident
            and ident != self.configured()["account"]
            and chat.get("has_protected_content") is False,
            "telegram_private_peer_required",
        )
        user = self.call("getUser", user_id=ident)
        need(
            user.get("@type") == "user"
            and user.get("id") == ident
            and user.get("type", {}).get("@type") == "userTypeRegular",
            "telegram_private_peer_required",
        )
        return user

    def recent_ids(self):
        group = {"@type": "chatListMain"}

        def page():
            result = self.call("getChats", chat_list=group, limit=20)
            ids = result.get("chat_ids")
            need(
                result.get("@type") == "chats" and isinstance(ids, list) and len(ids) <= 20,
                "telegram_chat_list_invalid",
            )
            return ids

        ids = page()
        for _ in range(3):
            if len(ids) == 20:
                break
            exhausted = False
            try:
                self.call("loadChats", chat_list=group, limit=20 - len(ids))
            except SourceError as exc:
                if str(exc) != "telegram_loadChats_404":
                    raise
                exhausted = True
            ids = page()
            if exhausted:
                break
        return ids

    def chats(self):
        need(self.state()["state"] == "ready", "telegram_not_ready")
        rows = []
        for ident in self.recent_ids():
            if number(ident) and ident != self.configured()["account"]:
                chat = self.call("getChat", chat_id=ident)
                try:
                    self.verify_peer(chat)
                except SourceError:
                    continue
                title = "".join(c for c in str(chat.get("title", ""))[:80] if c.isprintable())
                rows.append({"id": ident, "title": title})
        return {"choices": rows}

    def select(self, handle):
        need(self.state()["state"] == "ready", "telegram_not_ready")
        if number(handle):
            chat = self.call("getChat", chat_id=handle)
        else:
            need(
                type(handle) is str and re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", handle),
                "telegram_username_required",
            )
            chat = self.call("searchPublicChat", username=handle[1:])
        user = self.verify_peer(chat)
        names = (user.get("usernames") or {}).get("active_usernames") or []
        hint = (
            handle[1:] if isinstance(handle, str) else next((n for n in names if username(n)), None)
        )
        self.vault.set(
            "telegram",
            {
                **self.configured(),
                "peer": user["id"],
                "search_title": (
                    chat.get("title")
                    if not hint
                    and isinstance(chat.get("title"), str)
                    and 1 < len(chat["title"]) <= 80
                    and chat["title"].isprintable()
                    else None
                ),
                "selection": uuid4().hex,
                "username": hint,
                "restore_from_list": number(handle),
            },
        )
        return {"selected": True}

    def restore_peer(self, cfg, handle, title=None):
        peer = cfg["peer"]
        if title:
            need(
                isinstance(title, str) and 1 < len(title) <= 80 and title.isprintable(),
                "telegram_chat_title_invalid",
            )
            hits = self.call("searchChatsOnServer", query=title, limit=20)
            ids = hits.get("chat_ids")
            need(
                hits.get("@type") == "chats" and isinstance(ids, list) and len(ids) <= 20,
                "telegram_chat_list_invalid",
            )
            if peer in ids:
                chat = self.call("getChat", chat_id=peer)
            else:
                contacts = self.call("searchContacts", query=title, limit=20)
                users = contacts.get("user_ids")
                need(
                    contacts.get("@type") == "users"
                    and isinstance(users, list)
                    and len(users) <= 20,
                    "telegram_chat_list_invalid",
                )
                need(peer in users, "telegram_selected_peer_not_in_search")
                # TDLib now knows this exact contact; ask for its existing private chat.
                chat = self.call("createPrivateChat", user_id=peer, force=False)
        elif handle is None:
            need(peer in self.recent_ids(), "telegram_selected_peer_not_in_recent")
            chat = self.call("getChat", chat_id=peer)
        else:
            need(username(handle), "telegram_username_required")
            chat = self.call("searchPublicChat", username=handle)
        self.verify_peer(chat, expected=peer)

    def recover(self, handle):
        need(self.state()["state"] == "ready", "telegram_not_ready")
        cfg = self.configured()
        need(number(cfg["peer"]), "telegram_select_chat_first")
        need(isinstance(handle, str), "telegram_username_required")
        hint = handle[1:] if handle.startswith("@") else None
        title = handle if handle and hint is None else None
        self.restore_peer(cfg, hint, title)
        self.vault.set(
            "telegram",
            {**cfg, "username": hint, "search_title": title, "restore_from_list": not handle},
        )
        return {"restored": True}

    def check_selected_peer(self, cfg):
        peer = cfg["peer"]
        try:
            self.verify_peer(self.call("getChat", chat_id=peer), expected=peer)
            return
        except UnknownPeer:
            pass
        if cfg.get("username") or cfg.get("search_title"):
            try:
                self.restore_peer(cfg, cfg.get("username"), cfg.get("search_title"))
                return
            except SourceError as err:
                if not cfg.get("restore_from_list") or str(err) not in {
                    "telegram_searchPublicChat_400",
                    "telegram_searchPublicChat_404",
                    "telegram_selected_peer_not_in_search",
                    "telegram_peer_changed",
                }:
                    raise
        if cfg.get("restore_from_list"):
            self.restore_peer(cfg, None)
            return
        raise SourceError("telegram_selected_peer_unavailable")

    def read_change(self, before_read=None):
        self._before_read = before_read
        try:
            return self._read_change()
        finally:
            self._before_read = None

    def _read_change(self):
        with read_stage("telegram_selection_check_failed"):
            need(self.state()["state"] == "ready", "telegram_not_ready")
            cfg = self.configured()
            peer = cfg["peer"]
            need(number(peer), "telegram_select_chat_first")
            self.check_selected_peer(cfg)
        now = datetime.now(UTC)
        with read_stage("telegram_history_decode_failed"):
            rows = self.history(peer, now)
        with read_stage("telegram_meeting_analysis_failed"):
            return meeting_change(
                rows,
                cfg["account"],
                peer,
                now,
                evidence_key=base64.b64decode(cfg["db_key"], validate=True),
            )

    def history(self, peer, now):
        rows = []
        cursor = 0
        while len(rows) < 32:
            remaining = 32 - len(rows)
            history = self.call(
                "getChatHistory",
                chat_id=peer,
                from_message_id=cursor,
                offset=0,
                limit=remaining,
                only_local=False,
            )
            page = history.get("messages")
            need(
                history.get("@type") == "messages"
                and isinstance(page, list)
                and len(page) <= remaining,
                "telegram_history_invalid",
            )
            if cursor and page and page[0].get("id") == cursor:
                page = page[1:]
            if not page:
                break
            for row in page:
                mid = row.get("id")
                need(
                    number(mid)
                    and row.get("chat_id") == peer
                    and (not cursor or mid < cursor)
                    and number(row.get("date")),
                    "telegram_history_inconsistent",
                )
                cursor = mid
                rows.append(row)
            if page[-1]["date"] < now.timestamp() - 7 * 86400:
                break
        return rows

    def read_meeting(self):
        change = self.read_change()
        with read_stage("telegram_meeting_result_invalid"):
            return describe_meeting(change)

    def close(self):
        if self.client is not None:
            try:
                self.client.close()
            finally:
                self.client = None

    def disconnect(self):
        cfg = self.configured()
        self.vault.set("telegram", None)
        confirmed = False
        try:
            self.auth(cfg)
            self.call("logOut")
            confirmed = True
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                self.close()
            shutil.rmtree(self.vault.root / UUID(cfg["directory"]).hex, ignore_errors=True)
        return {"disconnected": True, "provider_logout_accepted": confirmed}
