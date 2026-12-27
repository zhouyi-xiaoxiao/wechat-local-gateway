"""Read-only agent views of the local Weixin 4.x profile (wechat-agent, 2026-10-27).

Operations (forwarded by ``bridge_worker.execute``):

* ``people``    - contact profiles (remark, nickname, labels, pin/mute state,
                  cross-shard message statistics, common groups).
* ``pins``      - every pinned session (``contact.flag & 0x800``).
* ``unreplied`` - chats where someone wrote and the account owner has not
                  answered yet (private chats), or groups where someone
                  mentioned / quoted the owner after the owner last spoke.
* ``stats``     - per-chat message statistics.

Every function takes an opened ``WeChatDB`` (``bridge_worker.database()``) and
a payload dict, and only reads the decrypted local copies.  A chat's
``Msg_<md5(username)>`` table is split across ``message_N.db`` shards by time,
and ``real_sender_id`` is a rowid of the *same* shard's ``Name2Id`` table, so
everything here is computed shard by shard and merged by ``sort_seq``.

Contact labels live in ``contact.extra_buffer`` (protobuf): field 30 is the
comma-separated label id list ("4,5"), resolved through ``contact_label``.
Fields 2/4/5/6/7 are gender, signature, country, province and city.  A buffer
that does not parse is reported as ``labels: null`` - never guessed.
"""

from __future__ import annotations

import hashlib
import os
import re
import time

SELF_FALLBACK = "wxid_owner0000001"
PINNED_FLAG = 0x800
PERSON_MUTE_FLAG = 0x200
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
MAX_DECODED_BYTES = 256 * 1024
# 10000 = system notice, 10002 = sysmsg XML (revoke etc.), and the appmsg
# "pat" (拍一拍, local_type = 62 << 32 | 49).  None of them is conversational:
# they are left out of statistics and never count as "someone wrote to me".
PAT_LOCAL_TYPE = (62 << 32) | 49
TYPE_FILTER_SQL = (
    f"(local_type & 4294967295) NOT IN (10000, 10002) AND local_type <> {PAT_LOCAL_TYPE}"
)
SYSTEM_USERS = frozenset({
    "filehelper", "weixin", "notifymessage", "brandsessionholder",
    "brandservicesessionholder", "qqmail", "fmessage", "medianote",
    "floatbottle", "newsapp", "tmessage", "qmessage", "qqsync", "blogapp",
    "voipapp", "mphelper", "opencustomerservicemsg", "notification_messages",
    "exmail_tool", "lbsapp", "shakeapp", "voiceinputapp", "masssendapp",
    "feedsapp", "linkedinplugin", "qqfriend", "officialaccounts",
    "helper_entry", "appbrand_notify_message", "weixinreminder", "wxitil",
    "userexperience_alarm", "conversationbox", "@placeholder_foldgroup",
    "facebookapp", "googlecontact", "cardpackage", "newsplugin",
})
USERNAME_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
GROUP_PREFIX_RE = re.compile(r"^([A-Za-z0-9_@.\-]{2,80}):\n")
ATUSER_RE = re.compile(
    r"<atuserlist>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</atuserlist>", re.S
)
TITLE_RE = re.compile(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.S)
APPTYPE_RE = re.compile(r"<type>\s*(\d+)\s*</type>")
STATS_FIELDS = ("n", "nSelf", "n30", "n30Self", "n90", "n90Self", "n365", "n365Self")
LAST_MESSAGES = 6
TEXT_CHARS = 300


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def table_name(user: str) -> str:
    return "Msg_" + hashlib.md5(user.encode("utf-8"), usedforsecurity=False).hexdigest()


def decode_text(value, limit: int = MAX_DECODED_BYTES) -> str:
    """Decode a TEXT/BLOB column, including Zstandard frames, bounded."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if not isinstance(value, (bytes, bytearray, memoryview)):
        return str(value)
    raw = bytes(value)
    if raw.startswith(ZSTD_MAGIC):
        try:
            import zstandard

            with zstandard.ZstdDecompressor().stream_reader(raw) as reader:
                raw = reader.read(limit)
        except Exception:
            return ""
    return raw.decode("utf-8", "replace").rstrip("\x00")


def flag(value, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Expected a boolean flag, got {value!r}")


def bounded(value, default, low, high, cast=int):
    if value is None or value == "":
        return default
    try:
        result = cast(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected a number, got {value!r}") from exc
    if result != result or result < low or result > high:  # NaN-safe
        raise ValueError(f"Value must be between {low} and {high}")
    return result


def self_username(db) -> str:
    try:
        value = str(getattr(db, "wxid", "") or "")
    except Exception:
        value = ""
    return value if value and USERNAME_RE.fullmatch(value) else SELF_FALLBACK


def is_group(username: str) -> bool:
    return str(username or "").endswith("@chatroom")


def _profile_rel(db, basename: str):
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    for rel, path, _ in getattr(db, "_db_files", []):
        if os.path.basename(path) == basename and rel not in unkeyed:
            return rel
    return None


def _columns(conn, table: str) -> set:
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


# --------------------------------------------------------------------------
# protobuf (contact.extra_buffer, chat_room.ext_buffer)
# --------------------------------------------------------------------------

def _varint(buf: bytes, pos: int):
    result = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, pos


def parse_protobuf(buf) -> list:
    """Top-level fields as (number, wire_type, value).  Raises ValueError."""
    data = bytes(buf or b"")
    fields = []
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise ValueError("field number 0")
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 2:
            size, pos = _varint(data, pos)
            if pos + size > len(data):
                raise ValueError("truncated length-delimited field")
            value = data[pos:pos + size]
            pos += size
        elif wire == 5:
            if pos + 4 > len(data):
                raise ValueError("truncated fixed32")
            value = data[pos:pos + 4]
            pos += 4
        elif wire == 1:
            if pos + 8 > len(data):
                raise ValueError("truncated fixed64")
            value = data[pos:pos + 8]
            pos += 8
        else:
            raise ValueError(f"unsupported wire type {wire}")
        fields.append((number, wire, value))
    return fields


def _pb_text(value) -> str:
    try:
        return bytes(value).decode("utf-8", "strict")
    except (UnicodeDecodeError, TypeError):
        raise ValueError("field is not UTF-8 text")


LABEL_LIST_RE = re.compile(r"\d{1,6}(?:,\d{1,6})*,?")


def decode_contact_extra(buf, label_names: dict):
    """Labels and public profile fields from contact.extra_buffer, or None."""
    if buf is None or not bytes(buf):
        return {"labelIds": [], "labels": [], "gender": None, "signature": "",
                "country": "", "province": "", "city": ""}
    try:
        fields = parse_protobuf(buf)
        label_ids = []
        profile = {"gender": None, "signature": "", "country": "", "province": "", "city": ""}
        for number, wire, value in fields:
            if number == 30 and wire == 2:
                text = _pb_text(value).strip()
                if text:
                    if not LABEL_LIST_RE.fullmatch(text):
                        raise ValueError("label field is not an id list")
                    label_ids.extend(int(part) for part in text.split(",") if part)
            elif number == 2 and wire == 0:
                profile["gender"] = int(value)
            elif wire == 2 and number in (4, 5, 6, 7):
                key = {4: "signature", 5: "country", 6: "province", 7: "city"}[number]
                profile[key] = bytes(value).decode("utf-8", "replace")
    except ValueError:
        return None
    seen = []
    for label_id in label_ids:
        if label_id not in seen:
            seen.append(label_id)
    return {
        "labelIds": seen,
        "labels": [label_names[i] for i in seen if i in label_names],
        **profile,
    }


def room_display_names(buf) -> dict:
    """username -> in-group display name from chat_room.ext_buffer (best effort)."""
    names = {}
    if not buf:
        return names
    try:
        for number, wire, value in parse_protobuf(buf):
            if number != 1 or wire != 2:
                continue
            user = display = ""
            for sub_number, sub_wire, sub_value in parse_protobuf(value):
                if sub_wire != 2:
                    continue
                if sub_number == 1:
                    user = _pb_text(sub_value)
                elif sub_number == 2:
                    display = _pb_text(sub_value)
            if user and display:
                names[user] = display
    except ValueError:
        return {}
    return names


# --------------------------------------------------------------------------
# contact / session snapshots
# --------------------------------------------------------------------------

CONTACT_WANTED = (
    "id", "username", "local_type", "alias", "flag", "verify_flag", "delete_flag",
    "remark", "nick_name", "quan_pin", "pin_yin_initial", "remark_quan_pin",
    "remark_pin_yin_initial", "description", "chat_room_notify", "extra_buffer",
)
SEARCH_FIELDS = (
    "remark", "nick_name", "alias", "username", "description", "quan_pin",
    "pin_yin_initial", "remark_quan_pin", "remark_pin_yin_initial",
)


class Profile:
    """One read of contact.db + session.db, shared by an operation."""

    def __init__(self, db):
        self.db = db
        self.me = self_username(db)
        self.contacts = {}
        self.by_id = {}
        self.labels = {}
        self.rooms = {}
        self.sessions = {}
        rel = _profile_rel(db, "contact.db")
        if rel is None:
            raise RuntimeError("contact.db is not readable in the local profile")
        conn = db._open(rel)
        try:
            available = _columns(conn, "contact")
            selected = [name for name in CONTACT_WANTED if name in available]
            for row in conn.execute("SELECT " + ", ".join(selected) + " FROM contact"):
                record = {name: row[name] for name in selected}
                user = str(record.get("username") or "")
                if not user:
                    continue
                self.contacts[user] = record
                if record.get("id") is not None:
                    self.by_id[int(record["id"])] = user
            try:
                for label_id, label_name in conn.execute(
                    "SELECT label_id_, label_name_ FROM contact_label"
                ):
                    self.labels[int(label_id)] = str(label_name or "")
            except Exception:
                self.labels = {}
            try:
                for row in conn.execute("SELECT id, username, owner, ext_buffer FROM chat_room"):
                    self.rooms[str(row["username"])] = {
                        "id": int(row["id"]),
                        "owner": row["owner"],
                        "ext": row["ext_buffer"],
                    }
                members = {}
                for room_id, member_id in conn.execute(
                    "SELECT room_id, member_id FROM chatroom_member"
                ):
                    members.setdefault(int(room_id), []).append(int(member_id))
                for room in self.rooms.values():
                    room["members"] = members.get(room["id"], [])
            except Exception:
                pass
        finally:
            conn.close()
        if self.me not in self.contacts and SELF_FALLBACK in self.contacts:
            self.me = SELF_FALLBACK
        rel = _profile_rel(db, "session.db")
        if rel is not None:
            conn = db._open(rel)
            try:
                available = _columns(conn, "SessionTable")
                hidden = "is_hidden" if "is_hidden" in available else "0"
                for row in conn.execute(
                    f"SELECT username, unread_count, {hidden} AS hidden, last_timestamp, "
                    "sort_timestamp FROM SessionTable"
                ):
                    user = str(row["username"] or "")
                    if user:
                        self.sessions[user] = {
                            "unread": int(row["unread_count"] or 0),
                            "hidden": bool(row["hidden"]),
                            "lastTime": int(row["last_timestamp"] or 0),
                            "sortTime": int(row["sort_timestamp"] or 0),
                        }
            finally:
                conn.close()
        self._room_names = {}

    # -- names -------------------------------------------------------------
    def contact_name(self, user: str) -> str:
        record = self.contacts.get(user) or {}
        return str(record.get("remark") or record.get("nick_name") or "")

    def room_name(self, room: str) -> str:
        name = self.contact_name(room)
        if name:
            return name
        info = self.rooms.get(room)
        if not info:
            return ""
        parts = []
        for member_id in info.get("members", []):
            user = self.by_id.get(member_id)
            if not user or user == self.me:
                continue
            label = self.contact_name(user)
            if label:
                parts.append(label)
            if len(parts) >= 3:
                break
        if not parts:
            return ""
        more = len(info.get("members", [])) > len(parts) + 1
        return "、".join(parts) + ("…" if more else "")

    def chat_name(self, user: str) -> str:
        return (self.room_name(user) if is_group(user) else self.contact_name(user)) or user

    def room_names(self, room: str) -> dict:
        if room not in self._room_names:
            info = self.rooms.get(room) or {}
            self._room_names[room] = room_display_names(info.get("ext"))
        return self._room_names[room]

    def sender_name(self, sender: str, room: str | None) -> str:
        if not sender:
            return ""
        if sender == self.me:
            return "我"
        record = self.contacts.get(sender) or {}
        if record.get("remark"):
            return str(record["remark"])
        if room:
            display = self.room_names(room).get(sender)
            if display:
                return display
        return str(record.get("nick_name") or sender)

    # -- classification --------------------------------------------------
    def is_friend(self, user: str) -> bool:
        record = self.contacts.get(user)
        if not record or is_group(user) or user.startswith("gh_") or user in SYSTEM_USERS:
            return False
        return int(record.get("local_type") or 0) == 1 and not int(record.get("verify_flag") or 0)

    def pinned(self, user: str) -> bool:
        record = self.contacts.get(user) or {}
        return bool(int(record.get("flag") or 0) & PINNED_FLAG)

    def muted(self, user: str) -> bool:
        # Verified live 2026-10-28 (agentx_ui wave 2): a group is muted when
        # contact.chat_room_notify == 0 (1 = notifications on); a person when
        # flag & 0x200.  Wave 1 had the group case inverted.
        record = self.contacts.get(user)
        if not record:
            return False
        if is_group(user):
            notify = record.get("chat_room_notify")
            return notify is not None and int(notify) == 0
        return bool(int(record.get("flag") or 0) & PERSON_MUTE_FLAG)

    def is_official(self, user: str) -> bool:
        if user.endswith("@openim"):
            return False
        if user.startswith("gh_"):
            return True
        record = self.contacts.get(user) or {}
        return bool(int(record.get("verify_flag") or 0))

    def is_system(self, user: str) -> bool:
        return (
            not user or user in SYSTEM_USERS or user.startswith("@")
            or "$" in user or not USERNAME_RE.fullmatch(user)
        )

    def member_ids(self, room: str) -> list:
        return (self.rooms.get(room) or {}).get("members", [])


# --------------------------------------------------------------------------
# message shards
# --------------------------------------------------------------------------

class Shards:
    """All message_N.db shards opened once; closes on exit."""

    def __init__(self, db, me: str):
        self.items = []  # (rel, conn, self_id, tables)
        try:
            for rel in db._message_dbs():
                conn = db._open(rel)
                try:
                    row = conn.execute(
                        "SELECT rowid FROM Name2Id WHERE user_name=?", (me,)
                    ).fetchone()
                    self_id = int(row[0]) if row else -1
                except Exception:
                    self_id = -1
                tables = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                    )
                }
                self.items.append((rel, conn, self_id, tables))
        except Exception:
            self.close()
            raise

    def holding(self, user: str):
        table = table_name(user)
        return [(rel, conn, self_id, table) for rel, conn, self_id, tables in self.items
                if table in tables]

    def close(self):
        for _, conn, _, _ in self.items:
            try:
                conn.close()
            except Exception:
                pass
        self.items = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def empty_stats() -> dict:
    return {
        "n": 0, "nSelf": 0, "n30": 0, "n30Self": 0, "n90": 0, "n90Self": 0,
        "n365": 0, "n365Self": 0, "first": 0, "last": 0, "lastIn": 0, "lastOut": 0,
        "lastFromSelf": None, "lastType": None,
    }


_STATS_SQL = (
    "SELECT count(*), total(real_sender_id=?), min(create_time), max(create_time), "
    "max(CASE WHEN real_sender_id=? THEN create_time END), "
    "max(CASE WHEN real_sender_id<>? THEN create_time END), "
    "total(create_time>?), total(create_time>? AND real_sender_id=?), "
    "total(create_time>?), total(create_time>? AND real_sender_id=?), "
    "total(create_time>?), total(create_time>? AND real_sender_id=?) "
    'FROM "{table}" WHERE ' + TYPE_FILTER_SQL
)
_LAST_SQL = (
    'SELECT real_sender_id, sort_seq, local_type FROM "{table}" WHERE '
    + TYPE_FILTER_SQL + " ORDER BY sort_seq DESC LIMIT 1"
)


def _table_stats(conn, table: str, self_id: int, now: int) -> tuple:
    w30, w90, w365 = now - 30 * 86400, now - 90 * 86400, now - 365 * 86400
    row = conn.execute(
        _STATS_SQL.format(table=table),
        (self_id, self_id, self_id, w30, w30, self_id, w90, w90, self_id,
         w365, w365, self_id),
    ).fetchone()
    if not row or not row[0]:
        return None, None
    last = conn.execute(_LAST_SQL.format(table=table)).fetchone()
    stats = {
        "n": int(row[0]), "nSelf": int(row[1] or 0),
        "first": int(row[2] or 0), "last": int(row[3] or 0),
        "lastOut": int(row[4] or 0), "lastIn": int(row[5] or 0),
        "n30": int(row[6] or 0), "n30Self": int(row[7] or 0),
        "n90": int(row[8] or 0), "n90Self": int(row[9] or 0),
        "n365": int(row[10] or 0), "n365Self": int(row[11] or 0),
    }
    last_info = None
    if last:
        last_info = (int(last[1] or 0), int(last[0] or 0) == self_id, int(last[2] or 0))
    return stats, last_info


def _merge_stats(target: dict, part: dict, last_info, best_seq: dict, user: str) -> None:
    for key in STATS_FIELDS:
        target[key] += part[key]
    for key in ("last", "lastIn", "lastOut"):
        if part[key] and part[key] > target[key]:
            target[key] = part[key]
    if part["first"] and (not target["first"] or part["first"] < target["first"]):
        target["first"] = part["first"]
    if last_info and last_info[0] >= best_seq.get(user, -1):
        best_seq[user] = last_info[0]
        target["lastFromSelf"] = last_info[1]
        target["lastType"] = last_info[2] & 0xFFFFFFFF


def collect_stats(db, users=None, *, me: str | None = None, now: int | None = None,
                  extra_names=()) -> dict:
    """username -> stats over every message shard (system notices excluded).

    ``users=None`` aggregates every Msg_ table whose md5 maps to a known
    username (contacts, sessions, extra_names and each shard's Name2Id).
    """
    me = me or self_username(db)
    now = int(now or time.time())
    if users is not None:
        wanted = {table_name(user): user for user in users if user}
    else:
        wanted = {table_name(user): user for user in extra_names if user}
    output = {}
    best_seq = {}
    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            row = conn.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (me,)).fetchone()
            self_id = int(row[0]) if row else -1
            tables = [
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                )
            ]
            mapping = wanted
            if users is None:
                mapping = dict(wanted)
                try:
                    for (name,) in conn.execute("SELECT user_name FROM Name2Id"):
                        if name:
                            mapping.setdefault(table_name(str(name)), str(name))
                except Exception:
                    pass
            for table in tables:
                user = mapping.get(table)
                if not user:
                    continue
                part, last_info = _table_stats(conn, table, self_id, now)
                if part is None:
                    continue
                target = output.setdefault(user, empty_stats())
                _merge_stats(target, part, last_info, best_seq, user)
        finally:
            conn.close()
    if users is not None:
        for user in users:
            if user:
                output.setdefault(user, empty_stats())
    return output


# --------------------------------------------------------------------------
# message rendering
# --------------------------------------------------------------------------

TYPE_LABELS = {
    3: "图片", 34: "语音", 42: "名片", 43: "视频", 47: "表情", 48: "位置",
    50: "通话", 66: "企业微信名片",
}
APP_LABELS = {
    2000: "转账", 2001: "红包", 6: "文件", 5: "链接", 19: "聊天记录", 33: "小程序",
    36: "小程序", 51: "视频号", 57: "引用", 4: "链接", 3: "音乐", 8: "表情",
    53: "接龙", 62: "拍一拍", 74: "文件", 87: "群公告",
}


def message_text(local_type: int, content: str, group: bool) -> tuple:
    """(sender prefix or '', short human text) for one message."""
    sender = ""
    body = content or ""
    if group:
        match = GROUP_PREFIX_RE.match(body)
        if match:
            sender = match.group(1)
            body = body[match.end():]
    base = int(local_type or 0) & 0xFFFFFFFF
    low = base & 0xFFFF
    if low == 1:
        text = body
    elif low == 49:
        title_match = TITLE_RE.search(body)
        title = title_match.group(1).strip() if title_match else ""
        type_match = APPTYPE_RE.search(body)
        app_type = int(type_match.group(1)) if type_match else (int(local_type or 0) >> 32)
        label = APP_LABELS.get(app_type, "卡片")
        if app_type == 57 or "<refermsg>" in body:
            text = title or "[引用]"
        else:
            text = f"[{label}] {title}".strip()
    else:
        text = f"[{TYPE_LABELS.get(low, '消息')}]"
    text = text.strip()
    if len(text) > TEXT_CHARS:
        text = text[:TEXT_CHARS] + "…"
    return sender, text


def _row_item(profile: Profile, chat: str, row, from_self: bool, sender: str) -> dict:
    group = is_group(chat)
    content = decode_text(row["message_content"])
    prefix, text = message_text(int(row["local_type"] or 0), content, group)
    sender = sender or prefix or ("" if group else chat)
    if from_self:
        sender = profile.me
    return {
        "time": int(row["create_time"] or 0),
        "sortSeq": int(row["sort_seq"] or 0),
        "fromSelf": bool(from_self),
        "sender": sender,
        "senderName": profile.sender_name(sender, chat if group else None),
        "type": int(row["local_type"] or 0) & 0xFFFFFFFF,
        "text": text,
    }


def _sender_names(conn, ids) -> dict:
    ids = sorted({int(value) for value in ids if value})
    names = {}
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        marks = ",".join("?" * len(part))
        try:
            for rowid, user_name in conn.execute(
                f"SELECT rowid, user_name FROM Name2Id WHERE rowid IN ({marks})", part
            ):
                if user_name:
                    names[int(rowid)] = str(user_name)
        except Exception:
            return {}
    return names


def _recent_rows(holding, limit: int):
    """Newest non-system rows across shards: (row, from_self, sender)."""
    merged = []
    for rel, conn, self_id, table in holding:
        rows = conn.execute(
            "SELECT local_id, local_type, real_sender_id, create_time, sort_seq, "
            f'message_content FROM "{table}" WHERE {TYPE_FILTER_SQL} '
            "ORDER BY sort_seq DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        names = _sender_names(conn, [row["real_sender_id"] for row in rows])
        for row in rows:
            sender_id = int(row["real_sender_id"] or 0)
            merged.append((row, sender_id == self_id, names.get(sender_id, "")))
    merged.sort(key=lambda item: int(item[0]["sort_seq"] or 0), reverse=True)
    return merged[:limit]


def _last_outbound(holding):
    best = None
    for rel, conn, self_id, table in holding:
        if self_id < 0:
            continue
        row = conn.execute(
            f'SELECT sort_seq, create_time FROM "{table}" WHERE real_sender_id=? AND '
            f"{TYPE_FILTER_SQL} ORDER BY sort_seq DESC LIMIT 1",
            (self_id,),
        ).fetchone()
        if row and (best is None or int(row[0] or 0) > best[0]):
            best = (int(row[0] or 0), int(row[1] or 0))
    return best


# --------------------------------------------------------------------------
# operations
# --------------------------------------------------------------------------

def _person_item(profile: Profile, user: str, decoded_holder: list) -> dict:
    record = profile.contacts.get(user) or {}
    extra = decode_contact_extra(record.get("extra_buffer"), profile.labels)
    if extra is None:
        decoded_holder[0] = False
    session = profile.sessions.get(user) or {}
    group = is_group(user)
    item = {
        "username": user,
        "alias": str(record.get("alias") or ""),
        "nickName": str(record.get("nick_name") or ""),
        "remark": str(record.get("remark") or ""),
        "description": str(record.get("description") or ""),
        "labels": extra["labels"] if extra is not None else None,
        "labelIds": extra["labelIds"] if extra is not None else None,
        "localType": int(record.get("local_type") or 0) if record else None,
        "isFriend": profile.is_friend(user),
        "isGroup": group,
        "isOfficial": profile.is_official(user),
        "inContacts": bool(record),
        "pinned": profile.pinned(user),
        "muted": profile.muted(user),
        "lastSessionTime": int(session.get("lastTime") or 0),
        "unread": int(session.get("unread") or 0),
    }
    if group:
        item["name"] = profile.room_name(user)
        item["memberCount"] = len(profile.member_ids(user))
    if extra is not None and not group:
        item["profile"] = {
            key: extra[key] for key in ("gender", "signature", "country", "province", "city")
        }
    return item


def _common_groups(profile: Profile, user: str, limit: int = 30) -> tuple:
    record = profile.contacts.get(user) or {}
    me_record = profile.contacts.get(profile.me) or {}
    if record.get("id") is None or me_record.get("id") is None:
        return [], 0
    target_id, my_id = int(record["id"]), int(me_record["id"])
    rooms = []
    for room, info in profile.rooms.items():
        members = info.get("members") or []
        if target_id in members and my_id in members:
            rooms.append(room)
    rooms.sort(key=lambda room: (profile.sessions.get(room) or {}).get("lastTime", 0), reverse=True)
    output = [
        {
            "chatId": room,
            "name": profile.room_name(room),
            "memberCount": len(profile.member_ids(room)),
            "lastTime": int((profile.sessions.get(room) or {}).get("lastTime") or 0),
        }
        for room in rooms[:limit]
    ]
    return output, len(rooms)


def people(db, payload: dict) -> dict:
    started = time.monotonic()
    query = str(payload.get("q") or payload.get("query") or "").strip()
    username = str(payload.get("username") or "").strip()
    if username and not USERNAME_RE.fullmatch(username):
        raise ValueError("username must be one exact wxid or chatroom id")
    if len(query) > 64:
        raise ValueError("q must be at most 64 characters")
    limit = bounded(payload.get("limit"), 20, 1, 500)
    friends_only = flag(payload.get("friendsOnly"), False)
    with_stats = flag(payload.get("withStats"), True)
    profile = Profile(db)
    needle = query.casefold()

    def kind_rank(user: str) -> int:
        if profile.is_friend(user):
            return 0
        if is_group(user):
            return 1
        if user.endswith("@openim"):
            return 2
        return 3

    if username:
        candidates = [username] if (username in profile.contacts or username in profile.sessions) else []
    else:
        candidates = []
        for user, record in profile.contacts.items():
            if friends_only and not profile.is_friend(user):
                continue
            if needle:
                exact = any(
                    str(record.get(field) or "").casefold() == needle
                    for field in ("remark", "nick_name", "alias", "username")
                )
                if not exact and not any(
                    needle in str(record.get(field) or "").casefold() for field in SEARCH_FIELDS
                ):
                    continue
            candidates.append(user)
    matched = len(candidates)

    def sort_key(user: str):
        record = profile.contacts.get(user) or {}
        exact = needle and any(
            str(record.get(field) or "").casefold() == needle
            for field in ("remark", "nick_name", "alias", "username")
        )
        last = (profile.sessions.get(user) or {}).get("lastTime", 0)
        return (0 if exact else 1, kind_rank(user), -int(last or 0), user)

    candidates.sort(key=sort_key)
    selected = candidates[:limit]
    decoded = [True]
    data = [_person_item(profile, user, decoded) for user in selected]
    if with_stats and data:
        stats = collect_stats(db, selected, me=profile.me)
        for item in data:
            item["stats"] = stats.get(item["username"]) or empty_stats()
    if username and data:
        groups, total = _common_groups(profile, username)
        data[0]["commonGroups"] = groups
        data[0]["commonGroupCount"] = total
    return {
        "data": data,
        "count": len(data),
        "matched": matched,
        "labelsDecoded": decoded[0],
        "labelSource": "contact.extra_buffer#30",
        "self": profile.me,
        "coverage": "local-profile",
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }


def pins(db, payload: dict) -> dict:
    started = time.monotonic()
    with_stats = flag(payload.get("withStats"), True)
    profile = Profile(db)
    users = [user for user in profile.contacts if profile.pinned(user)]
    stats = collect_stats(db, users, me=profile.me) if with_stats and users else {}
    data = []
    for user in users:
        session = profile.sessions.get(user) or {}
        item = {
            "chatId": user,
            "name": profile.chat_name(user),
            "remark": str((profile.contacts.get(user) or {}).get("remark") or ""),
            "isGroup": is_group(user),
            "isFriend": profile.is_friend(user),
            "muted": profile.muted(user),
            "pinned": True,
            "lastTime": int(session.get("lastTime") or 0),
            "unread": int(session.get("unread") or 0),
            "sessionHidden": bool(session.get("hidden")),
        }
        if with_stats:
            item["stats"] = stats.get(user) or empty_stats()
            if not item["lastTime"]:
                item["lastTime"] = item["stats"]["last"]
        data.append(item)
    data.sort(key=lambda item: (item["lastTime"], item["chatId"]), reverse=True)
    return {
        "data": data,
        "count": len(data),
        "pinFlag": "contact.flag & 0x800",
        "coverage": "local-profile",
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }


def stats(db, payload: dict) -> dict:
    started = time.monotonic()
    chat_id = str(payload.get("chatId") or "").strip()
    now = int(time.time())
    if chat_id:
        if not USERNAME_RE.fullmatch(chat_id):
            raise ValueError("chatId must be one exact wxid or chatroom id")
        result = collect_stats(db, [chat_id], now=now)
        return {
            "chatId": chat_id,
            "stats": result.get(chat_id) or empty_stats(),
            "data": {chat_id: result.get(chat_id) or empty_stats()},
            "count": 1,
            "generatedAt": now,
            "coverage": "local-profile-all-shards",
            "elapsedMs": int((time.monotonic() - started) * 1000),
        }
    profile = Profile(db)
    names = set(profile.contacts) | set(profile.sessions)
    result = collect_stats(db, None, me=profile.me, now=now, extra_names=names)
    return {
        "data": result,
        "count": len(result),
        "generatedAt": now,
        "coverage": "local-profile-all-shards",
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }


def contact_state(db, username: str):
    """Current pin flag / remark / description of one contact, or None."""
    rel = _profile_rel(db, "contact.db")
    if rel is None:
        raise RuntimeError("contact.db is not readable in the local profile")
    conn = db._open(rel)
    try:
        row = conn.execute(
            "SELECT flag, remark, description FROM contact WHERE username=? LIMIT 1",
            (username,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    flag_value = int(row[0] or 0)
    return {
        "flag": flag_value,
        "pinned": bool(flag_value & PINNED_FLAG),
        "remark": str(row[1] or ""),
        "description": str(row[2] or ""),
    }


# -- unreplied ------------------------------------------------------------

def _mention_kind(row, me: str, needles: tuple):
    source = decode_text(row["source"], 64 * 1024) if row["source"] is not None else ""
    if source and me in source:
        match = ATUSER_RE.search(source)
        if match and me in [part.strip() for part in match.group(1).split(",")]:
            return "at"
    content = decode_text(row["message_content"])
    body = GROUP_PREFIX_RE.sub("", content, count=1)
    if (int(row["local_type"] or 0) & 0xFF) == 49 and "<refermsg>" in body:
        ref = body[body.find("<refermsg>"):]
        end = ref.find("</refermsg>")
        if end >= 0:
            ref = ref[:end]
        if f"<chatusr>{me}</chatusr>" in ref or f"<fromusr>{me}</fromusr>" in ref:
            return "quote"
    if "@" in body:
        for needle in needles:
            if needle and needle in body:
                return "text"
    return None


def _private_entry(profile: Profile, user: str, holding, lo: int, hi: int):
    recent = _recent_rows(holding, 40)
    if not recent:
        return None, "empty"
    last_row, last_self, _ = recent[0]
    if last_self:
        return None, "replied"
    last_in = int(last_row["create_time"] or 0)
    if last_in < lo:
        return None, "too_old"
    if last_in > hi:
        return None, "too_recent"
    out = _last_outbound(holding)
    # WeCom (@openim) contacts are work contacts (DESIGN E2: P1) even when
    # never answered; only other never-replied non-friends are dropped.
    if out is None and not profile.is_friend(user) and not user.endswith("@openim"):
        return None, "never_replied_non_friend"
    out_seq = out[0] if out else -1
    pending = 0
    for rel, conn, self_id, table in holding:
        row = conn.execute(
            f'SELECT count(*) FROM "{table}" WHERE sort_seq > ? AND real_sender_id <> ? '
            f"AND {TYPE_FILTER_SQL}",
            (out_seq, self_id),
        ).fetchone()
        pending += int(row[0] or 0)
    messages = [
        _row_item(profile, user, row, from_self, sender)
        for row, from_self, sender in reversed(recent[:LAST_MESSAGES])
    ]
    return {
        "lastInTime": last_in,
        "lastOutTime": out[1] if out else 0,
        "pendingCount": pending,
        "mentionsMe": False,
        "lastMessages": messages,
    }, "match"


def _group_entry(profile: Profile, room: str, holding, lo: int, hi: int, deadline: float):
    out = _last_outbound(holding)
    out_seq = out[0] if out else -1
    me_record = profile.contacts.get(profile.me) or {}
    nick = str(me_record.get("nick_name") or "")
    needles = set()  # the logged-in account nickname and group nickname are added below
    if nick:
        needles.add("@" + nick)
    display = profile.room_names(room).get(profile.me)
    if display and len(display) >= 2:
        needles.add("@" + display)
    needles = tuple(sorted(needles, key=len, reverse=True))
    mentions = []
    scanned = 0
    for rel, conn, self_id, table in holding:
        cursor = conn.execute(
            "SELECT local_id, local_type, real_sender_id, create_time, sort_seq, "
            f'message_content, source FROM "{table}" WHERE sort_seq > ? AND create_time >= ? '
            f"AND real_sender_id <> ? AND {TYPE_FILTER_SQL} ORDER BY sort_seq",
            (out_seq, lo, self_id),
        )
        names = None
        for row in cursor:
            scanned += 1
            if scanned % 512 == 0 and time.monotonic() > deadline:
                return None, "budget", scanned
            kind = _mention_kind(row, profile.me, needles)
            if not kind:
                continue
            if names is None:
                names = {}
            sender_id = int(row["real_sender_id"] or 0)
            if sender_id not in names:
                names.update(_sender_names(conn, [sender_id]))
            mentions.append((row, kind, names.get(sender_id, "")))
    if not mentions:
        return None, "no_mention", scanned
    mentions.sort(key=lambda item: int(item[0]["sort_seq"] or 0))
    if not any(int(row["create_time"] or 0) <= hi for row, _, _ in mentions):
        return None, "too_recent", scanned
    recent = _recent_rows(holding, LAST_MESSAGES)
    mention_items = []
    for row, kind, sender in mentions[-5:]:
        item = _row_item(profile, room, row, False, sender)
        item["mention"] = kind
        mention_items.append(item)
    return {
        "lastInTime": int(mentions[-1][0]["create_time"] or 0),
        "lastOutTime": out[1] if out else 0,
        "pendingCount": len(mentions),
        "mentionsMe": True,
        "mentionKinds": sorted({kind for _, kind, _ in mentions}),
        "mentions": mention_items,
        "lastMessages": [
            _row_item(profile, room, row, from_self, sender)
            for row, from_self, sender in reversed(recent)
        ],
    }, "match", scanned


def unreplied(db, payload: dict) -> dict:
    started = time.monotonic()
    min_hours = bounded(payload.get("minHours"), 2.0, 0.0, 24.0 * 60, float)
    max_days = bounded(payload.get("maxDays"), 14.0, 0.01, 90.0, float)
    include_groups = flag(payload.get("includeGroups"), True)
    include_hidden = flag(payload.get("includeHidden"), False)
    limit = bounded(payload.get("limit"), 100, 1, 500)
    budget = bounded(payload.get("budgetSeconds"), 60.0, 1.0, 120.0, float)
    now = int(payload.get("now") or time.time())
    lo = int(now - max_days * 86400)
    hi = int(now - min_hours * 3600)
    if hi < lo:
        raise ValueError("minHours must be shorter than maxDays")
    deadline = started + budget
    profile = Profile(db)
    reasons = {}
    candidates = []
    for user, session in profile.sessions.items():
        if session["lastTime"] < lo:
            continue
        if session["hidden"] and not include_hidden:
            reasons["hidden"] = reasons.get("hidden", 0) + 1
            continue
        if profile.is_system(user) or profile.is_official(user):
            reasons["system_or_official"] = reasons.get("system_or_official", 0) + 1
            continue
        if is_group(user) and not include_groups:
            continue
        candidates.append(user)
    candidates.sort(key=lambda user: profile.sessions[user]["lastTime"], reverse=True)
    data = []
    complete = True
    scanned_rows = 0
    with Shards(db, profile.me) as shards:
        for user in candidates:
            if time.monotonic() > deadline:
                complete = False
                break
            holding = shards.holding(user)
            if not holding:
                reasons["no_messages"] = reasons.get("no_messages", 0) + 1
                continue
            if is_group(user):
                entry, reason, scanned = _group_entry(profile, user, holding, lo, hi, deadline)
                scanned_rows += scanned
                if reason == "budget":
                    complete = False
                    break
            else:
                entry, reason = _private_entry(profile, user, holding, lo, hi)
            if entry is None:
                reasons[reason] = reasons.get(reason, 0) + 1
                continue
            session = profile.sessions.get(user) or {}
            data.append({
                "chatId": user,
                "name": profile.chat_name(user),
                "isGroup": is_group(user),
                "isFriend": profile.is_friend(user),
                "pinned": profile.pinned(user),
                "muted": profile.muted(user),
                "unread": int(session.get("unread") or 0),
                **entry,
            })
    data.sort(key=lambda item: (item["lastInTime"], item["chatId"]), reverse=True)
    return {
        "data": data[:limit],
        "count": min(len(data), limit),
        "total": len(data),
        "complete": complete,
        "candidates": len(candidates),
        "skipped": reasons,
        "scannedGroupRows": scanned_rows,
        "window": {"from": lo, "to": hi, "now": now, "minHours": min_hours, "maxDays": max_days},
        "self": profile.me,
        "coverage": "local-profile-all-shards",
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
