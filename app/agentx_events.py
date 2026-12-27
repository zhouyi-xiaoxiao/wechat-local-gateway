"""Incremental message events, filehelper commands, unreplied extension,
history enrichment and group nicknames (wechat-agent wave 2, 2026-10-27).

DESIGN.md capabilities: GW3 (/v1/events), GW4 (/v1/filehelper/commands),
GW5 (/v1/unreplied extension), GW6 (history enrichment helpers) and GW16
(group nicknames).  Read-only against the decrypted Weixin profile; the only
file this module writes is its own event ledger.

Two kinds of entry points
-------------------------
1. Per-call bridge operations: plain functions ``fn(db, payload) -> dict``
   where ``db`` is ``bridge_worker.database()``.  They run inside the
   short-lived bridge worker (which already holds ``exclusive_bridge_lock``):

   ==========================  =======================  ======================
   operation (suggested name)  function                 purpose
   ==========================  =======================  ======================
   agentx_events_scan          scan(db, payload)        advance the ledger
   agentx_events               events(db, payload)      scan + read, no wait
   agentx_filehelper_commands  filehelper_commands(..)  GW4
   agentx_unreplied_ext        unreplied_ext(db, p)     GW5
   agentx_history_ext          history_ext(db, p)       GW6
   agentx_group_nicknames      group_nicknames(db, p)   GW16
   ==========================  =======================  ======================

2. ``EventFeed`` - lives in the resident gateway process.  One background
   thread watches the profile's message/session files (os.stat only), runs
   ``agentx_events_scan`` through the gateway's own worker runner when they
   change (and every ``idleScanSeconds`` anyway), and wakes long-poll readers.
   ``EventFeed.read(payload)`` answers ``GET /v1/events`` straight from the
   ledger file, so a 50 s long poll never holds the bridge lock or a worker.

Event ledger (``<home>/state/agentx-events.sqlite3``)
----------------------------------------------------
Every ``Msg_<md5(chat)>`` table is ``local_id INTEGER PRIMARY KEY
AUTOINCREMENT`` and each ``message_N.db`` shard has ``sqlite_sequence``, so the
newest local_id of every table is one cheap query per shard.  The ledger keeps
a per-(shard, table) local_id watermark; a scan reads SessionTable to see which
chats changed, reconciles that with ``sqlite_sequence`` (exact, catches rows
SessionTable does not reflect), and reads only ``local_id > watermark`` rows of
the changed tables.  Each new row gets a ledger ``seq`` (AUTOINCREMENT), and
rows plus watermarks commit in one transaction: a crash either keeps both or
neither, so there are no gaps and no duplicates, and the cursor survives
gateway restarts.  ``msgId`` (``<chatId>/<shardNo>/<local_id>``) is UNIQUE.

* First scan = baseline: watermarks are set to the current maxima and nothing
  is emitted (``bootstrapHours`` > 0 back-fills that many recent hours).
* Rows whose ``create_time`` is older than ``maxLagHours`` (default 168) at
  ingestion are skipped (counted as ``suppressedOld``) - this keeps a history
  import or a re-keyed old shard from flooding the feed.
* Events older than ``retentionDays`` (default 14) are pruned; a reader whose
  cursor fell behind gets ``gap: true``.  If the ledger file is recreated, its
  ``ledgerId`` changes and an ``afterSeq`` beyond the head returns
  ``reset: true``.

``sort_seq`` is NOT unique inside a chat (2026-10-27: 422 duplicates in
message_0, mostly multi-image sends), so nothing here uses it as an identity;
the filehelper cursor is ``s:<sort_seq>:<shardNo>:<local_id>``.

Privacy: the ledger stores the same <=300-character previews the API returns,
never transfer amounts (``des``/``feedesc`` are not read).
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import agentx_reads as reads

SCHEMA_VERSION = 1
TEXT_CHARS = 300
QUOTE_CHARS = 200
COMMAND_CHARS = 2000
DEFAULT_MAX_LAG_HOURS = 168.0
DEFAULT_RETENTION_DAYS = 14.0
DEFAULT_MAX_ROWS = 3000
LATE_SECONDS = 600
FILEHELPER = "filehelper"
AT_ALL = "notify@all"
TRANSFER_LOCAL_TYPE = (2000 << 32) | 49
CALL_TYPE = 50
SHARD_RE = re.compile(r"message_(\d+)\.db$")
GROUP_PREFIX_RE = reads.GROUP_PREFIX_RE
CURSOR_RE = re.compile(r"^(?:s:)?(\d{1,20})(?::(\d{1,4}):(\d{1,20}))?$")
USERNAME_RE = reads.USERNAME_RE


def _xml_field(name: str):
    return re.compile(
        rf"<{name}>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</{name}>", re.S
    )


XML_TITLE = _xml_field("title")
XML_TYPE = _xml_field("type")
XML_MSG = _xml_field("msg")
XML_REPLACE = _xml_field("replacemsg")
XML_ATUSERS = _xml_field("atuserlist")
REF_FIELDS = {
    name: _xml_field(name)
    for name in ("type", "svrid", "fromusr", "chatusr", "displayname", "content", "createtime")
}
PAY_FIELDS = {
    name: _xml_field(name)
    for name in ("paysubtype", "transferid", "invalidtime", "begintransfertime",
                 "payer_username", "receiver_username")
}
VOICE_LEN_RE = re.compile(r'voicelength\s*=\s*"(\d{1,9})"')
CALL_CONNECTED_RE = re.compile(
    r"^(?:duration|通话时长)|answered elsewhere|其它设备接听|其他设备接听", re.I
)

TYPE_KINDS = {
    1: "text", 3: "image", 34: "voice", 35: "mail", 37: "friend-request", 42: "card",
    43: "video", 47: "sticker", 48: "location", 50: "call", 62: "video", 66: "card",
    10000: "system", 10002: "system",
}
APP_KINDS = {
    57: "quote", 2000: "transfer", 2001: "redpacket", 6: "file", 74: "file",
    5: "link", 4: "link", 19: "chat-record", 33: "miniprogram", 36: "miniprogram",
    51: "channels", 62: "pat", 8: "sticker", 3: "music", 53: "solitaire",
    87: "announcement",
}
KIND_LABELS = {
    "image": "图片", "voice": "语音", "card": "名片", "mail": "邮件", "friend-request": "好友申请", "video": "视频", "sticker": "表情",
    "location": "位置", "call": "通话", "transfer": "转账", "redpacket": "红包",
    "file": "文件", "link": "链接", "chat-record": "聊天记录", "miniprogram": "小程序",
    "channels": "视频号", "pat": "拍一拍", "music": "音乐", "solitaire": "接龙",
    "announcement": "群公告", "app": "卡片", "other": "消息", "system": "系统消息",
}
# E1 "收尾话": short, no question, one of these (or laughter / emoji only).
CLOSING_WORDS = frozenset({
    "好的", "好", "好滴", "好嘞", "好哒", "好哦", "好呀", "好啊", "好吧", "好的呢", "好的哈",
    "好哈", "嗯", "嗯嗯", "嗯呢", "嗯好", "嗯嗯好", "恩", "恩恩", "收到", "收到了", "收到啦",
    "谢谢", "谢谢你", "谢谢啦", "多谢", "感谢", "谢啦", "ok", "okay", "okk", "okok", "ok的",
    "行", "行的", "可以", "没问题", "哈哈", "晚安", "拜拜", "再见", "88", "知道了", "了解",
    "明白", "明白了", "辛苦了", "辛苦", "thx", "thanks", "thank you", "np", "noted",
})
CLOSING_RE = re.compile(r"^(?:哈|嘿|呵|嘻|嗯|恩|好|ok|拜)+$", re.I)
WECHAT_EMOJI_RE = re.compile(r"\[[^\[\]\s]{1,8}\]")
EMOJI_CHARS_RE = re.compile(
    "[\U0001F000-\U0001FAFF☀-➿️‍\U0001F3FB-\U0001F3FF]+"
)
TRAILING_PUNCT_RE = re.compile(r"[\s!！~～。.,，、…]+$")


# --------------------------------------------------------------------------
# paths, payload helpers
# --------------------------------------------------------------------------

def runtime_home(home=None) -> Path:
    if home:
        return Path(home)
    value = os.environ.get("WECHAT_GATEWAY_HOME")
    return Path(value) if value else Path(__file__).resolve().parent.parent


def ledger_path(home=None) -> Path:
    """Event ledger file.  AGENTX_EVENTS_LEDGER (env only) overrides it."""
    override = os.environ.get("AGENTX_EVENTS_LEDGER")
    if override:
        return Path(override)
    return runtime_home(home) / "state" / "agentx-events.sqlite3"


def archive_path(home=None) -> Path:
    """The gateway Archive (outbound ledger lives in outbound_requests)."""
    return runtime_home(home) / "state" / "wechat-archive.sqlite3"


flag = reads.flag
bounded = reads.bounded


def shard_no(rel: str) -> int:
    match = SHARD_RE.search(str(rel).replace("/", "\\"))
    return int(match.group(1)) if match else -1


def _now(payload) -> int:
    value = payload.get("now") if isinstance(payload, dict) else None
    return int(value) if value not in (None, "") else int(time.time())


def text_sha256(text: str) -> str:
    """Same canonical form and hash as gateway.text_sha256 / X-Text-SHA256."""
    canonical = str(text).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text[:limit] + "…" if len(text) > limit else text


def _unxml(value: str) -> str:
    return html.unescape(value or "")


def _field(regex, body: str) -> str:
    match = regex.search(body or "")
    return match.group(1).strip() if match else ""


def _int_or_none(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# message parsing (shared by events, history and unreplied)
# --------------------------------------------------------------------------

def parse_at_users(source: str) -> list:
    match = XML_ATUSERS.search(source or "")
    if not match:
        return []
    users = []
    for part in match.group(1).split(","):
        part = part.strip()
        if part and part not in users and len(part) <= 160:
            users.append(part)
    return users


def classify_call(body: str, from_self: bool) -> dict:
    status = _field(XML_MSG, body)
    connected = bool(CALL_CONNECTED_RE.search(status))
    duration = None
    match = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", status)
    if connected and match:
        parts = [int(x) for x in match.groups() if x is not None]
        duration = parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]
    return {
        "status": _clip(status, 60),
        "connected": connected,
        "missed": (not from_self) and not connected,
        "durationSeconds": duration,
        "direction": "out" if from_self else "in",
    }


def parse_transfer(body: str) -> dict:
    """Transfer state without any amount (des/feedesc are never read)."""
    values = {name: _field(regex, body) for name, regex in PAY_FIELDS.items()}
    transfer_id = values["transferid"]
    return {
        "paySubType": _int_or_none(values["paysubtype"]),
        "transferKey": hashlib.sha256(transfer_id.encode("utf-8")).hexdigest()[:16]
        if transfer_id else None,
        "expiresAt": _int_or_none(values["invalidtime"]),
        "startedAt": _int_or_none(values["begintransfertime"]),
        "payer": values["payer_username"] or None,
        "receiver": values["receiver_username"] or None,
    }


def _quote_text(ref_type, content: str) -> str:
    content = _unxml(content)
    base = (ref_type or 0) & 0xFFFF
    if base == 1 or ref_type is None:
        content = GROUP_PREFIX_RE.sub("", content, count=1)
        return _clip(content, QUOTE_CHARS)
    if base == 49:
        title = _unxml(_field(XML_TITLE, content))
        sub = _int_or_none(_field(XML_TYPE, content))
        label = KIND_LABELS.get(APP_KINDS.get(sub or 0, "app"), "卡片")
        if sub == 57:
            return _clip(title, QUOTE_CHARS)
        return _clip(f"[{label}] {title}".strip(), QUOTE_CHARS)
    return f"[{KIND_LABELS.get(TYPE_KINDS.get(base, 'other'), '消息')}]"


def parse_quote(body: str, me: str) -> dict | None:
    start = body.find("<refermsg>")
    if start < 0:
        return None
    end = body.find("</refermsg>", start)
    block = body[start:end if end >= 0 else len(body)]
    values = {name: _field(regex, block) for name, regex in REF_FIELDS.items()}
    from_user = values["fromusr"]
    sender = values["chatusr"] or ("" if reads.is_group(from_user) else from_user)
    ref_type = _int_or_none(values["type"])
    server_id = values["svrid"] if values["svrid"].isdigit() else None
    return {
        "serverId": server_id,
        "seq": None,
        "msgId": None,
        "sender": sender,
        "senderName": _clip(_unxml(values["displayname"]), 64),
        "fromSelf": bool(sender) and sender == me,
        "type": ref_type,
        "text": _quote_text(ref_type, values["content"]),
        "time": _int_or_none(values["createtime"]),
    }


def is_closing_phrase(text: str) -> bool:
    """E1: <=6 chars, no question, a closing word, laughter or emoji only."""
    value = (text or "").strip()
    if not value or any(mark in value for mark in "?？") or "吗" in value:
        return False
    if value.endswith("么"):
        return False
    stripped = EMOJI_CHARS_RE.sub("", WECHAT_EMOJI_RE.sub("", value))
    stripped = TRAILING_PUNCT_RE.sub("", stripped).strip()
    if not stripped:
        return True  # emoji / [OK] codes only
    limit = 12 if stripped.isascii() else 6
    if len(stripped) > limit:
        return False
    lowered = stripped.casefold()
    return lowered in CLOSING_WORDS or bool(CLOSING_RE.fullmatch(lowered))


def parse_message(local_type, content, source, *, group: bool, from_self: bool,
                  me: str) -> dict:
    """Kind, text (<=300), mentions, quote, call/transfer/voice details."""
    local_type = int(local_type or 0)
    body = reads.decode_text(content)
    prefix = ""
    if group:
        match = GROUP_PREFIX_RE.match(body)
        if match:
            prefix = match.group(1)
            body = body[match.end():]
    base = local_type & 0xFFFFFFFF
    low = base & 0xFFFF
    result = {"type": base, "subType": None, "kind": "other", "text": "",
              "prefixSender": prefix}
    if local_type == reads.PAT_LOCAL_TYPE:
        result.update(kind="pat", subType=62, text="[拍一拍]")
    elif low == 1:
        result.update(kind="text", text=_clip(body, TEXT_CHARS))
    elif low == 49:
        sub = local_type >> 32 or _int_or_none(_field(XML_TYPE, body)) or 0
        kind = APP_KINDS.get(sub, "app")
        if "<refermsg>" in body and kind in ("app", "link"):
            kind = "quote"
        title = _unxml(_field(XML_TITLE, body))
        result["subType"] = sub
        result["kind"] = kind
        if kind == "quote":
            result["text"] = _clip(title or "[引用]", TEXT_CHARS)
            result["quote"] = parse_quote(body, me)
        elif kind == "transfer":
            result["text"] = "[转账]"
            result["transfer"] = parse_transfer(body)
        else:
            result["text"] = _clip(f"[{KIND_LABELS.get(kind, '卡片')}] {title}".strip(), TEXT_CHARS)
    elif low == CALL_TYPE:
        call = classify_call(body, from_self)
        result.update(kind="call", call=call, text=_clip(f"[通话] {call['status']}".strip(), TEXT_CHARS))
    elif low == 34:
        match = VOICE_LEN_RE.search(body)
        seconds = round(int(match.group(1)) / 1000) if match else None
        result.update(kind="voice", voiceSeconds=seconds,
                      text=f"[语音] {seconds}秒" if seconds is not None else "[语音]")
    elif base == 10000:
        result.update(kind="system", text=_clip(re.sub(r"<[^>]+>", "", body), TEXT_CHARS))
    elif base == 10002:
        replace = _unxml(_field(XML_REPLACE, body))
        result.update(kind="system", text=_clip(replace or "[系统消息]", TEXT_CHARS))
    else:
        kind = TYPE_KINDS.get(low, "other")
        result.update(kind=kind, text=f"[{KIND_LABELS.get(kind, '消息')}]")
    if result["kind"] == "text" and is_closing_phrase(result["text"]):
        result["closingPhrase"] = True
    at_users = parse_at_users(reads.decode_text(source, 64 * 1024)) if source is not None else []
    result["atUserList"] = at_users
    return result


def message_id(chat_id: str, rel: str, local_id: int, generation: int = 0) -> str:
    """Stable identity from insertion on: <chatId>/<shardNo>/<local_id>."""
    value = f"{chat_id}/{shard_no(rel)}/{int(local_id)}"
    return value + (f"~g{generation}" if generation else "")


def _mention_needles(me: str, my_nick: str, room_nick: str) -> tuple:
    needles = set()  # the logged-in account nickname and group nickname are added below
    for name in (my_nick, room_nick):
        if name and len(name) >= 2:
            needles.add("@" + name)
    return tuple(sorted(needles, key=len, reverse=True))


def _extras(row, chat_id: str, rel: str, me: str, sender, names, generation: int):
    def col(name, default=None):
        try:
            return row[name]
        except (KeyError, IndexError):
            return default

    group = reads.is_group(chat_id)
    from_self = bool(sender) and sender == me
    parsed = parse_message(col("local_type"), col("message_content"), col("source"),
                           group=group, from_self=from_self, me=me)
    if not sender and parsed.get("prefixSender"):
        sender = parsed["prefixSender"]
    at_users = parsed["atUserList"] if group else []
    mentions_me = me in at_users
    if group and not mentions_me and not from_self and "@" in (parsed["text"] or ""):
        nick = names.my_nick() if names else ""
        room_nick = names.room_nicks(chat_id).get(me, "") if names else ""
        mentions_me = any(needle in parsed["text"]
                          for needle in _mention_needles(me, nick, room_nick))
    server_id = col("server_id")
    extras = {
        "msgId": message_id(chat_id, rel, int(col("local_id") or 0), generation),
        "kind": parsed["kind"],
        "subType": parsed["subType"],
        "atUserList": at_users,
        "mentionsMe": bool(mentions_me) and not from_self,
        "mentionsAll": AT_ALL in at_users and not from_self,
        "quote": parsed.get("quote"),
        "serverId": str(int(server_id)) if server_id not in (None, 0, "0", "") else None,
    }
    for key in ("call", "transfer", "voiceSeconds", "closingPhrase"):
        if key in parsed:
            extras[key] = parsed[key]
    return extras, parsed, sender or ""


def message_extras(row, chat_id: str, rel: str, me: str, *, sender: str | None = None,
                   names: "NameBook | None" = None, generation: int = 0) -> dict:
    """GW6 fields for one raw Msg_ row (sqlite3.Row or dict with the columns
    local_id, local_type, sort_seq, message_content, source and optionally
    server_id).  ``sender`` is the row's wxid when known (Name2Id of the
    row's own shard); ``names`` (a NameBook) enables group-nickname @ checks.

    Returns msgId, kind, subType, atUserList, mentionsMe, mentionsAll, quote,
    serverId (+ call / transfer / voiceSeconds / closingPhrase when present).
    Integrator hint: inside bridge_worker._message_rows' per-row loop,
    ``item.update(agentx_events.message_extras(row, user, rel, me, sender=
    item.get("sender_username")))`` - add ``server_id`` to that SELECT.
    """
    return _extras(row, chat_id, rel, me, sender, names, generation)[0]


# --------------------------------------------------------------------------
# names (light: only the contacts / rooms a scan actually needs)
# --------------------------------------------------------------------------

def decode_room_members(buf) -> tuple:
    """chat_room.ext_buffer -> ({wxid: {displayName, inviter}}, failures).

    Observed layout (Weixin 4.1.15, 2026-10-27): repeated field 1 = member
    {1: wxid, 2: in-group nickname (only when set), 3: flags, 4: inviter}.
    A member entry that does not parse is skipped, not the whole room.
    """
    members = {}
    failures = 0
    if not buf:
        return members, failures
    try:
        top = reads.parse_protobuf(buf)
    except ValueError:
        return members, 1
    for number, wire, value in top:
        if number != 1 or wire != 2:
            continue
        try:
            user = display = inviter = ""
            for sub_number, sub_wire, sub_value in reads.parse_protobuf(value):
                if sub_wire != 2:
                    continue
                if sub_number == 1:
                    user = bytes(sub_value).decode("utf-8", "strict")
                elif sub_number == 2:
                    display = bytes(sub_value).decode("utf-8", "strict")
                elif sub_number == 4:
                    inviter = bytes(sub_value).decode("utf-8", "strict")
        except (ValueError, UnicodeDecodeError):
            failures += 1
            continue
        if user:
            members[user] = {"displayName": display, "inviter": inviter or None}
    return members, failures


class NameBook:
    """Lazy remark / nickname / group-nickname lookups from contact.db."""

    def __init__(self, db, me: str):
        self.db = db
        self.me = me
        self._conn = None
        self._contacts = {}
        self._rooms = {}
        self._rel = reads._profile_rel(db, "contact.db")

    def _open(self):
        if self._conn is None and self._rel is not None:
            self._conn = self.db._open(self._rel)
        return self._conn

    def prefetch(self, users) -> None:
        missing = sorted({u for u in users if u and u not in self._contacts})
        conn = self._open()
        for user in missing:
            self._contacts[user] = ("", "")
        if conn is None or not missing:
            return
        for start in range(0, len(missing), 500):
            part = missing[start:start + 500]
            marks = ",".join("?" * len(part))
            for row in conn.execute(
                f"SELECT username, remark, nick_name FROM contact WHERE username IN ({marks})", part
            ):
                self._contacts[str(row[0])] = (str(row[1] or ""), str(row[2] or ""))

    def contact(self, user: str) -> tuple:
        if user not in self._contacts:
            self.prefetch([user])
        return self._contacts.get(user, ("", ""))

    def my_nick(self) -> str:
        return self.contact(self.me)[1]

    def room_nicks(self, room: str) -> dict:
        if room not in self._rooms:
            names = {}
            conn = self._open()
            if conn is not None and reads.is_group(room):
                try:
                    row = conn.execute(
                        "SELECT ext_buffer FROM chat_room WHERE username=? LIMIT 1", (room,)
                    ).fetchone()
                except sqlite3.Error:
                    row = None
                if row is not None:
                    members, _ = decode_room_members(row[0])
                    names = {u: m["displayName"] for u, m in members.items() if m["displayName"]}
            self._rooms[room] = names
        return self._rooms[room]

    def sender_name(self, sender: str, room: str | None) -> str:
        if not sender:
            return ""
        if sender == self.me:
            return "我"
        remark, nick = self.contact(sender)
        if remark:
            return remark
        if room:
            display = self.room_nicks(room).get(sender)
            if display:
                return display
        return nick or sender

    def chat_name(self, chat: str) -> str:
        remark, nick = self.contact(chat)
        return remark or nick or ""

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


# --------------------------------------------------------------------------
# event ledger
# --------------------------------------------------------------------------

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cursors(
  shard TEXT NOT NULL, tbl TEXT NOT NULL, chat_id TEXT,
  last_local_id INTEGER NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL, PRIMARY KEY(shard, tbl));
CREATE TABLE IF NOT EXISTS sessions(
  username TEXT PRIMARY KEY, last_timestamp INTEGER, last_local_id INTEGER);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  msg_id TEXT NOT NULL UNIQUE,
  chat_id TEXT NOT NULL,
  create_time INTEGER NOT NULL,
  ingested_at INTEGER NOT NULL,
  from_self INTEGER NOT NULL,
  kind TEXT NOT NULL,
  is_command INTEGER NOT NULL DEFAULT 0,
  body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_chat ON events(chat_id, seq);
CREATE INDEX IF NOT EXISTS events_ingested ON events(ingested_at);
"""


def open_ledger(path=None, *, readonly: bool = False):
    path = Path(path or ledger_path())
    if readonly:
        if not path.exists():
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10,
                               check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(LEDGER_SCHEMA)
    return conn


def _meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _set_meta(conn, key, value) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def _head(conn) -> tuple:
    row = conn.execute("SELECT max(seq), min(seq), count(*) FROM events").fetchone()
    seq_row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
    head = int(seq_row[0]) if seq_row and seq_row[0] is not None else int(row[0] or 0)
    return head, (int(row[1]) if row[1] is not None else None), int(row[2] or 0)


def _outbound_hashes(receiver: str | None = None, home=None) -> dict:
    """sha256 -> [(start, end)] windows of gateway sends (outbound_requests)."""
    path = archive_path(home)
    found = {}
    if not path.exists():
        return found
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return found
    try:
        query = ("SELECT body_sha256, created_at, COALESCE(completed_at, updated_at, created_at) "
                 "FROM outbound_requests")
        params = ()
        if receiver:
            query += " WHERE receiver=?"
            params = (receiver,)
        for digest, created, done in conn.execute(query, params):
            try:
                start = datetime.fromisoformat(str(created)).timestamp()
                end = datetime.fromisoformat(str(done)).timestamp()
            except (TypeError, ValueError):
                continue
            found.setdefault(str(digest).casefold(), []).append((start - 120, end + 600))
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return found


def _gateway_sent(digest: str, create_time: int, hashes: dict) -> bool:
    return any(start <= create_time <= end for start, end in hashes.get(digest, ()))


def _session_rows(db) -> dict:
    rel = reads._profile_rel(db, "session.db")
    if rel is None:
        return {}
    conn = db._open(rel)
    try:
        return {
            str(row[0]): (int(row[1] or 0), int(row[2] or 0))
            for row in conn.execute(
                "SELECT username, last_timestamp, last_msg_locald_id FROM SessionTable"
            ) if row[0]
        }
    finally:
        conn.close()


def _watch_paths(db) -> list:
    paths = []
    rels = list(db._message_dbs())
    session_rel = reads._profile_rel(db, "session.db")
    if session_rel:
        rels.append(session_rel)
    for rel in rels:
        for getter in ("_db_path", "_wal_path"):
            try:
                value = getattr(db, getter)(rel)
            except Exception:
                value = None
            if value:
                paths.append(str(value))
    return paths


def _sequence_rows(conn) -> list:
    """(Msg_ table, newest local_id) for every message table of one shard.

    sqlite_sequence only exists once the shard has an AUTOINCREMENT table
    (a brand-new shard may have none yet).
    """
    try:
        return [(str(name), int(seq or 0)) for name, seq in conn.execute(
            "SELECT name, seq FROM sqlite_sequence WHERE name LIKE 'Msg_%'")]
    except sqlite3.OperationalError:
        return []


def _shard_start(conn):
    try:
        row = conn.execute("SELECT timestamp FROM TimeStamp LIMIT 1").fetchone()
        return int(row[0]) if row and row[0] is not None else None
    except sqlite3.Error:
        return None


_ROW_SQL = (
    "SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, "
    'status, origin_source, source, message_content FROM "{table}" '
    "WHERE local_id > ? ORDER BY local_id LIMIT ?"
)


def _build_event(row, chat_id: str, rel: str, generation: int, me: str, self_id: int,
                 senders: dict, names: NameBook, now: int, hashes: dict) -> dict:
    sender_id = int(row["real_sender_id"] or 0)
    from_self = self_id >= 0 and sender_id == self_id
    group = reads.is_group(chat_id)
    sender = me if from_self else senders.get(sender_id, "")
    if not sender and not group:
        sender = chat_id
    extras, parsed, sender = _extras(row, chat_id, rel, me, sender or None, names, generation)
    create_time = int(row["create_time"] or 0)
    event = {
        "msgId": extras["msgId"],
        "chatId": chat_id,
        "chatName": names.chat_name(chat_id),
        "isGroup": group,
        "time": create_time,
        "sortSeq": int(row["sort_seq"] or 0),
        "serverId": extras["serverId"],
        "sender": sender,
        "senderName": names.sender_name(sender, chat_id if group else None),
        "fromSelf": from_self,
        "type": parsed["type"],
        "subType": extras["subType"],
        "kind": extras["kind"],
        "text": parsed["text"],
        "atUserList": extras["atUserList"],
        "mentionsMe": extras["mentionsMe"],
        "mentionsAll": extras["mentionsAll"],
        "quote": extras["quote"],
        "origin": int(row["origin_source"] or 0),
        "status": int(row["status"] or 0),
        "shard": shard_no(rel),
        "localId": int(row["local_id"]),
        "ingestedAt": now,
        "late": now - create_time > LATE_SECONDS,
    }
    for key in ("call", "transfer", "voiceSeconds", "closingPhrase"):
        if key in extras:
            event[key] = extras[key]
    if chat_id == FILEHELPER and from_self and extras["kind"] == "text":
        full = reads.decode_text(row["message_content"])
        canonical = full.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        digest = text_sha256(canonical)
        sent = _gateway_sent(digest, create_time, hashes)
        event["textSha256"] = digest
        event["gatewaySent"] = sent
        event["isCommand"] = (not sent) and canonical.lstrip()[:1] in ("/", "／")
    return event


def _resolve_tables(conn, tables, known_users) -> dict:
    """Msg_ table -> chat username via sessions/contacts plus the shard Name2Id."""
    wanted = set(tables)
    mapping = {}
    for user in known_users:
        name = reads.table_name(user)
        if name in wanted:
            mapping[name] = user
    if len(mapping) < len(wanted):
        try:
            for (user,) in conn.execute("SELECT user_name FROM Name2Id"):
                if user:
                    name = reads.table_name(str(user))
                    if name in wanted and name not in mapping:
                        mapping[name] = str(user)
        except sqlite3.Error:
            pass
    return mapping


def scan(db, payload: dict | None = None) -> dict:
    """Advance the event ledger (bridge op ``agentx_events_scan``).

    payload: maxRows (default 3000), maxLagHours (168), retentionDays (14),
    bootstrapHours (0, only on the first scan), now (tests).
    """
    payload = payload or {}
    started = time.monotonic()
    now = _now(payload)
    max_rows = bounded(payload.get("maxRows"), DEFAULT_MAX_ROWS, 1, 50000)
    max_lag = bounded(payload.get("maxLagHours"), DEFAULT_MAX_LAG_HOURS, 0.1, 24.0 * 90, float)
    retention = bounded(payload.get("retentionDays"), DEFAULT_RETENTION_DAYS, 0.5, 90.0, float)
    bootstrap = bounded(payload.get("bootstrapHours"), 0.0, 0.0, 72.0, float)
    me = reads.self_username(db)
    conn = open_ledger(ledger_path())
    names = NameBook(db, me)
    stats = {"added": 0, "duplicates": 0, "suppressedOld": 0, "scannedTables": 0,
             "scannedRows": 0, "changedSessions": 0, "sequenceOnlyTables": 0,
             "sessionOnlyChats": 0, "newTables": 0, "recreatedTables": 0,
             "unresolvedTables": 0, "unresolvedRows": 0, "pruned": 0}
    has_more = False
    timings = {}
    try:
        sessions = _session_rows(db)
        timings["sessionMs"] = int((time.monotonic() - started) * 1000)
        ledger_self = _meta(conn, "self")
        baseline = _meta(conn, "baselineAt") is None or (ledger_self not in (None, me))
        if baseline:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if ledger_self not in (None, me):
                    conn.execute("DELETE FROM cursors")
                    conn.execute("DELETE FROM sessions")
                    conn.execute("DELETE FROM events")
                _set_meta(conn, "schemaVersion", SCHEMA_VERSION)
                _set_meta(conn, "ledgerId", uuid.uuid4().hex)
                _set_meta(conn, "self", me)
                _set_meta(conn, "baselineAt", now)
                shards = []
                for rel in db._message_dbs():
                    shard = db._open(rel)
                    try:
                        shards.append(rel)
                        tables = _sequence_rows(shard)
                        mapping = _resolve_tables(shard, [t for t, _ in tables], sessions)
                        conn.executemany(
                            "INSERT OR REPLACE INTO cursors(shard, tbl, chat_id, last_local_id, "
                            "generation, updated_at) VALUES(?, ?, ?, ?, 0, ?)",
                            [(rel, t, mapping.get(t), int(s or 0), now) for t, s in tables],
                        )
                    finally:
                        shard.close()
                _set_meta(conn, "shards", json.dumps(shards))
                conn.executemany(
                    "INSERT OR REPLACE INTO sessions(username, last_timestamp, last_local_id) "
                    "VALUES(?, ?, ?)", [(u, v[0], v[1]) for u, v in sessions.items()],
                )
                if bootstrap > 0:
                    _bootstrap(db, conn, sessions, me, names, now, now - int(bootstrap * 3600),
                               stats, max_rows)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            head, oldest, count = _head(conn)
            return _scan_result(conn, db, stats, head, oldest, count, False, True, started,
                                timings)

        known_shards = set(json.loads(_meta(conn, "shards", "[]")))
        baseline_at = int(_meta(conn, "baselineAt", now))
        previous = {
            str(r[0]): (int(r[1] or 0), int(r[2] or 0))
            for r in conn.execute("SELECT username, last_timestamp, last_local_id FROM sessions")
        }
        changed = {u for u, v in sessions.items() if previous.get(u) != v}
        stats["changedSessions"] = len(changed)
        changed_tables = {reads.table_name(u): u for u in changed}
        cursors = {
            (str(r[0]), str(r[1])): (r[2], int(r[3]), int(r[4]))
            for r in conn.execute(
                "SELECT shard, tbl, chat_id, last_local_id, generation FROM cursors"
            )
        }
        hashes = _outbound_hashes(FILEHELPER)
        lag_floor = now - int(max_lag * 3600)
        remaining = max_rows
        touched_chats = set()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for rel in db._message_dbs():
                shard = db._open(rel)
                try:
                    seq_rows = _sequence_rows(shard)
                    new_shard = rel not in known_shards
                    if new_shard:
                        start_ts = _shard_start(shard)
                        known_shards.add(rel)
                        _set_meta(conn, "shards", json.dumps(sorted(known_shards)))
                        silent = start_ts is not None and start_ts < baseline_at - 86400
                    else:
                        silent = False
                    todo = []
                    for table, seq in seq_rows:
                        seq = int(seq or 0)
                        cursor = cursors.get((rel, table))
                        if cursor is None:
                            if silent:
                                conn.execute(
                                    "INSERT OR REPLACE INTO cursors VALUES(?, ?, NULL, ?, 0, ?)",
                                    (rel, table, seq, now),
                                )
                                continue
                            stats["newTables"] += 1
                            cursor = (None, 0, 0)
                        chat, last, generation = cursor
                        if seq < last:
                            stats["recreatedTables"] += 1
                            generation += 1
                            last = 0
                        if seq > last:
                            todo.append((table, chat, last, generation))
                    if not todo:
                        continue
                    self_row = shard.execute(
                        "SELECT rowid FROM Name2Id WHERE user_name=?", (me,)
                    ).fetchone()
                    self_id = int(self_row[0]) if self_row else -1
                    unresolved = [t for t, chat, _, _ in todo if not chat]
                    mapping = _resolve_tables(shard, unresolved, list(sessions) + [me, FILEHELPER]) \
                        if unresolved else {}
                    for table, chat, last, generation in todo:
                        chat = chat or mapping.get(table)
                        if table not in changed_tables:
                            stats["sequenceOnlyTables"] += 1
                        if remaining <= 0:
                            has_more = True
                            break
                        stats["scannedTables"] += 1
                        rows = shard.execute(_ROW_SQL.format(table=table),
                                             (last, remaining + 1)).fetchall()
                        if len(rows) > remaining:
                            rows = rows[:remaining]
                            has_more = True
                        if not rows:
                            continue
                        remaining -= len(rows)
                        stats["scannedRows"] += len(rows)
                        senders = reads._sender_names(shard, [r["real_sender_id"] for r in rows])
                        if not chat:
                            stats["unresolvedTables"] += 1
                        else:
                            touched_chats.add(chat)
                        for row in rows:
                            create_time = int(row["create_time"] or 0)
                            if not chat:
                                stats["unresolvedRows"] += 1
                                continue
                            if create_time < lag_floor:
                                stats["suppressedOld"] += 1
                                continue
                            event = _build_event(row, chat, rel, generation, me, self_id,
                                                 senders, names, now, hashes)
                            inserted = conn.execute(
                                "INSERT OR IGNORE INTO events(msg_id, chat_id, create_time, "
                                "ingested_at, from_self, kind, is_command, body) "
                                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                                (event["msgId"], chat, create_time, now, int(event["fromSelf"]),
                                 event["kind"], int(bool(event.get("isCommand"))),
                                 json.dumps(event, ensure_ascii=False, separators=(",", ":"))),
                            )
                            if inserted.rowcount:
                                stats["added"] += 1
                            else:
                                stats["duplicates"] += 1
                        conn.execute(
                            "INSERT OR REPLACE INTO cursors(shard, tbl, chat_id, last_local_id, "
                            "generation, updated_at) VALUES(?, ?, ?, ?, ?, ?)",
                            (rel, table, chat, int(rows[-1]["local_id"]), generation, now),
                        )
                finally:
                    shard.close()
            stats["sessionOnlyChats"] = len(
                {u for u in changed if u not in touched_chats and u in sessions}
            )
            conn.executemany(
                "INSERT OR REPLACE INTO sessions(username, last_timestamp, last_local_id) "
                "VALUES(?, ?, ?)", [(u, sessions[u][0], sessions[u][1]) for u in changed],
            )
            pruned = conn.execute(
                "DELETE FROM events WHERE ingested_at < ?", (now - int(retention * 86400),)
            )
            stats["pruned"] = pruned.rowcount or 0
            _set_meta(conn, "lastScanAt", now)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        head, oldest, count = _head(conn)
        return _scan_result(conn, db, stats, head, oldest, count, has_more, False, started,
                            timings)
    finally:
        names.close()
        conn.close()


def _bootstrap(db, conn, sessions, me, names, now, cutoff, stats, max_rows) -> None:
    """Back-fill rows newer than ``cutoff`` for chats active since then."""
    active = [u for u, v in sessions.items() if v[0] >= cutoff]
    hashes = _outbound_hashes(FILEHELPER)
    remaining = max_rows
    with reads.Shards(db, me) as shards:
        for user in active:
            for rel, shard, self_id, table in shards.holding(user):
                if remaining <= 0:
                    return
                rows = shard.execute(
                    "SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, "
                    f'status, origin_source, source, message_content FROM "{table}" '
                    "WHERE sort_seq >= ? AND create_time >= ? ORDER BY local_id LIMIT ?",
                    (cutoff * 1000 - 1000, cutoff, remaining),
                ).fetchall()
                if not rows:
                    continue
                cursor = conn.execute("SELECT last_local_id FROM cursors WHERE shard=? AND tbl=?",
                                      (rel, table)).fetchone()
                limit_id = int(cursor[0]) if cursor else None
                senders = reads._sender_names(shard, [r["real_sender_id"] for r in rows])
                for row in rows:
                    if limit_id is not None and int(row["local_id"]) > limit_id:
                        continue  # left for the first incremental scan
                    event = _build_event(row, user, rel, 0, me, self_id, senders, names, now,
                                         hashes)
                    inserted = conn.execute(
                        "INSERT OR IGNORE INTO events(msg_id, chat_id, create_time, ingested_at, "
                        "from_self, kind, is_command, body) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                        (event["msgId"], user, event["time"], now, int(event["fromSelf"]),
                         event["kind"], int(bool(event.get("isCommand"))),
                         json.dumps(event, ensure_ascii=False, separators=(",", ":"))),
                    )
                    stats["added"] += 1 if inserted.rowcount else 0
                    remaining -= 1


def _scan_result(conn, db, stats, head, oldest, count, has_more, baseline, started, timings):
    timings["totalMs"] = int((time.monotonic() - started) * 1000)
    return {
        **stats,
        "baseline": baseline,
        "hasMore": has_more,
        "headSeq": head,
        "oldestSeq": oldest,
        "retained": count,
        "ledgerId": _meta(conn, "ledgerId"),
        "baselineAt": int(_meta(conn, "baselineAt", 0) or 0),
        "watch": _watch_paths(db),
        "timings": timings,
        "elapsedMs": timings["totalMs"],
    }


# --------------------------------------------------------------------------
# reading the ledger (shared by the bridge op and the resident EventFeed)
# --------------------------------------------------------------------------

EVENT_KINDS = frozenset(set(TYPE_KINDS.values()) | set(APP_KINDS.values()) | {"app", "other"})


def parse_event_query(payload: dict) -> dict:
    """Validate GET /v1/events parameters (raises ValueError -> 400)."""
    after = payload.get("afterSeq", payload.get("cursor"))
    if after in (None, ""):
        after = None
    else:
        try:
            after = int(str(after).removeprefix("e:"))
        except ValueError as exc:
            raise ValueError("afterSeq must be a non-negative integer event seq") from exc
        if after < 0:
            raise ValueError("afterSeq must be a non-negative integer event seq")
    chat_id = str(payload.get("chatId") or "").strip() or None
    if chat_id and not USERNAME_RE.fullmatch(chat_id):
        raise ValueError("chatId must be one exact wxid or chatroom id")
    kinds = payload.get("kinds") or payload.get("kind")
    if isinstance(kinds, str):
        kinds = [part.strip() for part in kinds.split(",") if part.strip()]
    kinds = list(kinds or [])
    unknown = [kind for kind in kinds if kind not in EVENT_KINDS]
    if unknown:
        raise ValueError(f"unknown kinds: {','.join(unknown[:5])}")
    from_self = payload.get("fromSelf")
    from_self = None if from_self in (None, "") else flag(from_self)
    return {
        "after": after,
        "wait": bounded(payload.get("wait"), 0.0, 0.0, 50.0, float),
        "limit": bounded(payload.get("limit"), 200, 1, 1000),
        "chatId": chat_id,
        "kinds": kinds,
        "fromSelf": from_self,
        "commandsOnly": flag(payload.get("commandsOnly"), False),
        "includeSystem": flag(payload.get("includeSystem"), True),
    }


def read_events(conn, query: dict) -> dict:
    """One consistent page of the ledger (no waiting)."""
    if conn is None:
        return {"data": [], "count": 0, "nextSeq": query["after"] or 0, "headSeq": 0,
                "oldestSeq": None, "ledgerId": None, "gap": False, "reset": False,
                "ledger": "not-initialized"}
    conn.execute("BEGIN")
    try:
        head, oldest, _ = _head(conn)
        ledger_id = _meta(conn, "ledgerId")
        after = query["after"]
        reset = False
        if after is None:
            after = head
        elif after > head:
            reset = True
            after = head
        where = ["seq > ?", "seq <= ?"]
        params = [after, head]
        if query["chatId"]:
            where.append("chat_id = ?")
            params.append(query["chatId"])
        if query["fromSelf"] is not None:
            where.append("from_self = ?")
            params.append(int(query["fromSelf"]))
        if query["kinds"]:
            where.append("kind IN (%s)" % ",".join("?" * len(query["kinds"])))
            params.extend(query["kinds"])
        if not query["includeSystem"]:
            where.append("kind NOT IN ('system', 'pat')")
        if query["commandsOnly"]:
            where.append("is_command = 1")
        rows = conn.execute(
            f"SELECT seq, body FROM events WHERE {' AND '.join(where)} ORDER BY seq LIMIT ?",
            [*params, query["limit"]],
        ).fetchall()
    finally:
        conn.execute("COMMIT")
    data = []
    for seq, body in rows:
        item = json.loads(body)
        item["seq"] = int(seq)
        data.append(item)
    # Fewer rows than the limit means every row up to head was considered.
    next_seq = data[-1]["seq"] if len(data) >= query["limit"] else head
    return {
        "data": data,
        "count": len(data),
        "nextSeq": next_seq,
        "headSeq": head,
        "oldestSeq": oldest,
        "ledgerId": ledger_id,
        "gap": bool(query["after"] is not None and oldest is not None and after < oldest - 1),
        "reset": reset,
        "hasMore": len(data) >= query["limit"],
    }


def events(db, payload: dict | None = None) -> dict:
    """Bridge op ``agentx_events``: scan (unless scan=0) then read, no wait.

    For gateways without the resident EventFeed; ``wait`` is ignored here.
    """
    payload = payload or {}
    query = parse_event_query(payload)
    result = {}
    if flag(payload.get("scan"), True):
        result = scan(db, {k: payload[k] for k in ("maxRows", "now") if k in payload})
    conn = open_ledger(ledger_path(), readonly=True)
    try:
        page = read_events(conn, query)
    finally:
        if conn is not None:
            conn.close()
    page["scan"] = {k: result.get(k) for k in ("added", "baseline", "hasMore", "elapsedMs")} \
        if result else None
    page["coverage"] = "agentx-events-ledger"
    return page


# --------------------------------------------------------------------------
# resident long-poll feed (runs inside gateway.py)
# --------------------------------------------------------------------------

class EventFeed:
    """Background scanner + long-poll reader for GET /v1/events.

    Wiring (gateway.py)::

        import agentx_events
        self.events = agentx_events.EventFeed(
            run_worker=self._worker,                      # (op, payload, timeout=)
            config=self.config, home=RUNTIME_HOME, log=LOG,
            busy=lambda: self.send_in_progress.is_set()
                 or self.group_in_progress.is_set() or self.agentx_in_progress.is_set(),
            ready=lambda: self.phase == "connected")
        self.events.start()        # in initialize_async()
        self.events.stop()         # on shutdown (optional; daemon thread)
        self.events.trigger()      # optional nudge, e.g. after a send verified
        # GET /v1/events -> self.events.read(query_dict)  (ValueError -> 400)
        # /v1/status     -> "events": self.events.status()

    The worker op it runs is ``agentx_events_scan`` (bridge_worker.execute ->
    agentx_events.scan).  Config keys (all optional): eventsEnabled (true),
    eventsPollSeconds (1.0), eventsIdleScanSeconds (30), eventsMinGapSeconds
    (2.0, caps worker usage when messages stream in), eventsScanTimeout (45),
    eventsMaxRows, eventsMaxLagHours, eventsRetentionDays, eventsBootstrapHours.
    """

    OPERATION = "agentx_events_scan"

    def __init__(self, run_worker, *, config: dict | None = None, home=None, log=None,
                 busy=None, ready=None, clock=time.monotonic):
        config = config or {}
        self.run_worker = run_worker
        self.home = home
        self.path = ledger_path(home)
        self.log = log
        self.busy = busy or (lambda: False)
        self.ready = ready or (lambda: True)
        self.clock = clock
        self.enabled = bool(config.get("eventsEnabled", True))
        self.poll_seconds = float(config.get("eventsPollSeconds", 1.0))
        self.idle_seconds = float(config.get("eventsIdleScanSeconds", 30.0))
        self.min_gap = float(config.get("eventsMinGapSeconds", 2.0))
        self.scan_timeout = int(config.get("eventsScanTimeout", 45))
        self.max_backoff = float(config.get("eventsMaxBackoffSeconds", 5.0))
        # skip a scan while a UI write runs only if the last good scan is this fresh
        self.busy_skip_seconds = float(config.get("eventsBusySkipSeconds", 10.0))
        self.scan_payload = {
            key: config[name]
            for key, name in (("maxRows", "eventsMaxRows"), ("maxLagHours", "eventsMaxLagHours"),
                              ("retentionDays", "eventsRetentionDays"),
                              ("bootstrapHours", "eventsBootstrapHours"))
            if config.get(name) is not None
        }
        self._cond = threading.Condition()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._watch = []
        self._signature = None
        self._has_more = False
        self._failures = 0
        self._backoff_until = 0.0
        self._last_scan_at = None
        self._waiters = 0
        self._last_read = 0.0
        self.state = {
            "enabled": self.enabled, "running": False, "scans": 0, "headSeq": None,
            "ledgerId": None, "lastScanAt": None, "lastScanMs": None, "lastAdded": None,
            "failures": 0, "lastError": None, "lastErrorAt": None, "skippedBusy": 0,
        }

    # -- lifecycle -----------------------------------------------------
    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="AgentxEventFeed", daemon=True)
        self._thread.start()
        self.state["running"] = True
        return self

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        self._wake.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread:
            self._thread.join(timeout)
        self.state["running"] = False

    def trigger(self):
        self._wake.set()

    # -- scanning ------------------------------------------------------
    def _signature_now(self):
        signature = []
        for path in self._watch:
            try:
                info = os.stat(path)
                signature.append((path, info.st_mtime_ns, info.st_size))
            except OSError:
                signature.append((path, None, None))
        return tuple(signature)

    def _due(self, signature) -> bool:
        if self._last_scan_at is None:
            return True
        if self.clock() - self._last_scan_at < (0.0 if self._has_more else self.min_gap):
            return False
        if self._has_more:
            return True
        if signature != self._signature:
            return True
        idle = self.idle_seconds
        if self._waiters == 0 and self.clock() - self._last_read > 300:
            idle = max(idle, 300.0)
        return self.clock() - self._last_scan_at >= idle

    def scan_once(self) -> dict | None:
        """Run one scan now (also used by tests); returns the worker result."""
        signature = self._signature_now()  # taken *before*: later writes re-trigger
        started = self.clock()
        try:
            result = self.run_worker(self.OPERATION, dict(self.scan_payload),
                                     timeout=self.scan_timeout)
        except Exception as exc:  # worker busy/timeout/profile error
            self._failures += 1
            # fix 2026-10-28 (GW3): a lock timeout is not a profile failure;
            # retry within ~5 s instead of backing off for up to a minute
            self._backoff_until = self.clock() + min(self.max_backoff, 2.0 ** min(self._failures, 6))
            self.state.update(failures=self._failures, lastError=f"{type(exc).__name__}: {exc}"[:300],
                              lastErrorAt=int(time.time()))
            if self.log:
                self.log.warning("agentx events scan failed: %s", self.state["lastError"])
            return None
        self._failures = 0
        self._last_scan_at = self.clock()
        result = result or {}
        watch = list(result.get("watch") or [])
        more = bool(result.get("hasMore"))
        if watch and watch != self._watch:
            # first scan / shard layout changed: start watching now and scan
            # once more so nothing written during this scan is missed
            self._watch = watch
            self._signature = self._signature_now()
            more = True
        else:
            self._signature = signature
        self._has_more = more
        self.state.update(
            scans=self.state["scans"] + 1, headSeq=result.get("headSeq"),
            ledgerId=result.get("ledgerId"), lastScanAt=int(time.time()),
            lastScanMs=int((self.clock() - started) * 1000), lastAdded=result.get("added"),
            failures=0, baseline=result.get("baseline"),
        )
        with self._cond:
            self._cond.notify_all()
        return result

    def _loop(self):
        while not self._stop.is_set():
            try:
                woken = self._wake.is_set()
                self._wake.clear()
                signature = self._signature_now() if self._watch else None
                if (woken or self._due(signature)) and self.clock() >= self._backoff_until:
                    if not self.ready():
                        pass
                    elif self.busy() and self._last_scan_at is not None and (
                            self.clock() - self._last_scan_at < self.busy_skip_seconds):
                        self.state["skippedBusy"] += 1
                    else:
                        # overdue: queue for the bridge (hook priority, behind
                        # sends and UI writes, ahead of on-demand reads)
                        self.scan_once()
            except Exception as exc:  # never let the thread die
                self.state.update(lastError=f"{type(exc).__name__}: {exc}"[:300],
                                  lastErrorAt=int(time.time()))
            self._wake.wait(0.05 if self._has_more else self.poll_seconds)

    # -- reading -------------------------------------------------------
    def read(self, payload: dict) -> dict:
        """GET /v1/events.  Raises ValueError for bad parameters (-> 400)."""
        query = parse_event_query(payload)
        started = self.clock()
        deadline = started + query["wait"]
        self._last_read = started
        if query["wait"] > 0 and (self._last_scan_at is None
                                  or started - self._last_scan_at > 3.0):
            self.trigger()
        conn = open_ledger(self.path, readonly=True)
        if conn is not None and query["after"] is None:
            query["after"] = _head(conn)[0]  # "from now": long-poll for new events only
        try:
            with self._cond:
                self._waiters += 1
            while True:
                if conn is None:
                    conn = open_ledger(self.path, readonly=True)
                page = read_events(conn, query)
                remaining = deadline - self.clock()
                if page["data"] or page["reset"] or remaining <= 0 or self._stop.is_set():
                    break
                with self._cond:
                    self._cond.wait(min(remaining, 5.0))
        finally:
            with self._cond:
                self._waiters -= 1
            if conn is not None:
                conn.close()
        page["waitedMs"] = int((self.clock() - started) * 1000)
        page["scanner"] = self.status()
        page["coverage"] = "agentx-events-ledger"
        return page

    def status(self) -> dict:
        last = self.state.get("lastScanAt")
        lag = None if last is None else max(0, int(time.time()) - int(last))
        return {**self.state, "waiters": self._waiters, "watching": len(self._watch),
                "ledger": str(self.path.name), "scanLagSeconds": lag,
                "scanStale": lag is None or lag > max(60.0, 4 * self.idle_seconds)}


# --------------------------------------------------------------------------
# GW4: filehelper commands
# --------------------------------------------------------------------------

def parse_cursor(value):
    """'s:<sort_seq>[:<shard>:<local_id>]' or a plain sort_seq -> tuple or None."""
    if value in (None, ""):
        return None
    match = CURSOR_RE.fullmatch(str(value).strip())
    if not match:
        raise ValueError("afterSeq must be s:<sort_seq>[:<shard>:<local_id>] or a sort_seq")
    seq = int(match.group(1))
    if match.group(2) is None:
        return (seq, 10 ** 6, 10 ** 30)  # strictly after this sort_seq
    return (seq, int(match.group(2)), int(match.group(3)))


def format_cursor(sort_seq: int, shard: int, local_id: int) -> str:
    return f"s:{int(sort_seq)}:{int(shard)}:{int(local_id)}"


QUOTE_REPLY_SUBTYPE = 57


def command_text(local_type, content) -> str | None:
    """Text of a filehelper message that may carry a command, else None.

    Plain text (type 1) is the text itself.  A quote reply (type 49, appmsg
    type 57; fix 2026-10-28, GW4) carries the typed text in <title>, the quoted
    message only inside <refermsg>, which is never treated as the command.
    """
    value = int(local_type or 0)
    low = value & 0xFFFF
    if (value & 0xFFFFFFFF) == 1:
        return reads.decode_text(content)
    if low != 49:
        return None
    body = reads.decode_text(content)
    sub = value >> 32 or _int_or_none(_field(XML_TYPE, body.split("<refermsg>", 1)[0])) or 0
    if sub != QUOTE_REPLY_SUBTYPE or "<refermsg>" not in body:
        return None
    head = body.split("<refermsg>", 1)[0]
    title = _unxml(_field(XML_TITLE, head))
    return title or None


MUTE_VERBS = {"/免打扰": True, "/取消免打扰": False}


def command_check(db, payload: dict | None = None) -> dict:
    """GW24: is ``seq`` a hand-typed '/免打扰 <name>' (or '/取消免打扰') for ``chatId``?

    payload: seq (full s:<sort_seq>:<shard>:<local_id> from GW4), chatId,
    muted (bool), maxAgeSeconds (600).  Read-only.  Returns ok + reason.
    """
    payload = payload or {}
    started = time.monotonic()
    now = _now(payload)
    chat = str(payload.get("chatId") or "")
    if not USERNAME_RE.fullmatch(chat):
        raise ValueError("chatId must be one exact id")
    muted = payload.get("muted")
    if not isinstance(muted, bool):
        raise ValueError("muted must be true or false")
    max_age = bounded(payload.get("maxAgeSeconds"), 600, 30, 3600)
    raw = str(payload.get("seq") or "").strip()
    match = CURSOR_RE.fullmatch(raw)

    def refuse(reason: str, **extra) -> dict:
        return {"ok": False, "reason": reason, "seq": raw, "chatId": chat,
                "elapsedMs": int((time.monotonic() - started) * 1000), **extra}

    if not match or match.group(2) is None:
        return refuse("seq must be the exact s:<sort_seq>:<shard>:<local_id> of a "
                      "/v1/filehelper/commands entry")
    sort_seq, shard, local_id = int(match.group(1)), int(match.group(2)), int(match.group(3))
    me = reads.self_username(db)
    row, from_self, rel = None, False, None
    with reads.Shards(db, me) as shards:
        for shard_rel, conn, self_id, table in shards.holding(FILEHELPER):
            if shard_no(shard_rel) != shard:
                continue
            row = conn.execute(
                "SELECT local_id, local_type, sort_seq, real_sender_id, create_time, "
                f'message_content FROM "{table}" WHERE local_id = ? AND sort_seq = ? LIMIT 1',
                (local_id, sort_seq),
            ).fetchone()
            if row is not None:
                from_self = int(row["real_sender_id"] or 0) == self_id
                rel = shard_rel
                break
    if row is None:
        return refuse("no filehelper message at this seq")
    if not from_self:
        return refuse("the message at this seq was not typed by the owner")
    text = command_text(row["local_type"], row["message_content"])
    if text is None:
        return refuse("the message at this seq is not a text command")
    canonical = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    digest = text_sha256(canonical)
    created = int(row["create_time"] or 0)
    if _gateway_sent(digest, created, _outbound_hashes(FILEHELPER)):
        return refuse("the message at this seq was sent by the gateway, not typed by the owner")
    age = now - created
    if age > max_age or age < -120:
        return refuse(f"the command is {int(age)} s old (limit {max_age} s)", ageSeconds=int(age))
    stripped = canonical.strip().replace("／", "/", 1)
    verb, _, rest = stripped.partition(" ")
    if verb not in MUTE_VERBS:
        # "/免打扰群名" without a space: split on the longest known verb
        for known in sorted(MUTE_VERBS, key=len, reverse=True):
            if stripped.startswith(known):
                verb, rest = known, stripped[len(known):]
                break
    if verb not in MUTE_VERBS:
        return refuse("the command is not /免打扰 or /取消免打扰")
    if MUTE_VERBS[verb] != muted:
        return refuse(f"the command {verb} does not ask for muted={str(muted).lower()}")
    name = rest.strip()
    if not name:
        return refuse("the command does not name a chat")
    names = NameBook(db, me)
    try:
        remark, nick = names.contact(chat)
        alias = ""
        conn = names._open()
        if conn is not None:
            found = conn.execute("SELECT alias FROM contact WHERE username=? LIMIT 1",
                                 (chat,)).fetchone()
            alias = str(found[0] or "") if found else ""
    finally:
        names.close()
    fold = name.casefold()
    exact = {chat.casefold()} | {v.casefold() for v in (remark, nick, alias) if v}
    if fold in exact:
        how = "exact"
    elif len(name) >= 2 and any(fold in v.casefold() for v in (remark, nick) if v):
        how = "substring"
    else:
        return refuse("the command names a different chat")
    return {
        "ok": True, "seq": format_cursor(sort_seq, shard, local_id), "chatId": chat,
        "muted": muted, "verb": verb, "nameMatch": how, "time": created,
        "ageSeconds": int(age), "textSha256": digest,
        "msgId": message_id(FILEHELPER, rel, local_id),
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }


def filehelper_commands(db, payload: dict | None = None) -> dict:
    """GW4: texts I typed into filehelper, minus anything the gateway sent.

    payload: afterSeq (cursor from a previous nextSeq; omitted -> returns only
    the current head cursor, never a backlog), limit (50, <=200), all=1 to
    include non-command texts, now (tests).
    """
    payload = payload or {}
    started = time.monotonic()
    after = parse_cursor(payload.get("afterSeq", payload.get("cursor")))
    limit = bounded(payload.get("limit"), 50, 1, 200)
    include_all = flag(payload.get("all"), False)
    now = _now(payload)
    me = reads.self_username(db)
    hashes = _outbound_hashes(FILEHELPER)
    excluded = {"notSelf": 0, "nonText": 0, "gatewaySent": 0, "notCommand": 0}
    scanned = []
    with reads.Shards(db, me) as shards:
        holding = shards.holding(FILEHELPER)
        if after is None:
            head = None
            for rel, conn, _, table in holding:
                row = conn.execute(
                    f'SELECT sort_seq, local_id FROM "{table}" ORDER BY sort_seq DESC, '
                    "local_id DESC LIMIT 1"
                ).fetchone()
                if row:
                    key = (int(row[0]), shard_no(rel), int(row[1]))
                    head = key if head is None or key > head else head
            return {
                "data": [], "count": 0,
                "nextSeq": format_cursor(*head) if head else "s:0",
                "initialized": True, "chatId": FILEHELPER,
                "note": "afterSeq omitted: returning the head cursor only (no backlog)",
                "elapsedMs": int((time.monotonic() - started) * 1000),
            }
        fetch = limit * 4 + 50
        safe_until = None  # rows past a truncated shard's last row are unknown
        for rel, conn, self_id, table in holding:
            rows = conn.execute(
                "SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, "
                f'status, origin_source, message_content FROM "{table}" WHERE sort_seq >= ? '
                "ORDER BY sort_seq, local_id LIMIT ?",
                (after[0], fetch),
            ).fetchall()
            number = shard_no(rel)
            keys = [(int(row["sort_seq"] or 0), number, int(row["local_id"])) for row in rows]
            if len(rows) >= fetch:
                safe_until = keys[-1] if safe_until is None else min(safe_until, keys[-1])
            for key, row in zip(keys, rows):
                if key > after:
                    scanned.append((key, row, self_id, rel))
    scanned.sort(key=lambda item: item[0])
    truncated = False
    if safe_until is not None:
        truncated = True
        scanned = [item for item in scanned if item[0] <= safe_until]
    data = []
    last_key = None
    for index, (key, row, self_id, rel) in enumerate(scanned):
        if len(data) >= limit:
            truncated = True
            break
        last_key = key
        if int(row["real_sender_id"] or 0) != self_id:
            excluded["notSelf"] += 1
            continue
        text = command_text(row["local_type"], row["message_content"])
        if text is None:
            excluded["nonText"] += 1
            continue
        canonical = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        digest = text_sha256(canonical)
        create_time = int(row["create_time"] or 0)
        if _gateway_sent(digest, create_time, hashes):
            excluded["gatewaySent"] += 1
            continue
        is_command = canonical.lstrip()[:1] in ("/", "／")
        if not is_command and not include_all:
            excluded["notCommand"] += 1
            continue
        data.append({
            "seq": format_cursor(*key),
            "sortSeq": key[0],
            "msgId": message_id(FILEHELPER, rel, key[2]),
            "time": create_time,
            "ageSeconds": max(0, now - create_time),
            "text": canonical[:COMMAND_CHARS],
            "truncated": len(canonical) > COMMAND_CHARS,
            "textSha256": digest,
            "isCommand": is_command,
            "origin": int(row["origin_source"] or 0),
            "quoteReply": (int(row["local_type"] or 0) & 0xFFFF) == 49,
        })
    raw_after = payload.get("afterSeq", payload.get("cursor"))
    return {
        "data": data,
        "count": len(data),
        "nextSeq": format_cursor(*last_key) if last_key else str(raw_after),
        "hasMore": truncated,
        "excluded": excluded,
        "ledgerEntries": sum(len(v) for v in hashes.values()),
        "chatId": FILEHELPER,
        "coverage": "local-profile-all-shards",
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }


# --------------------------------------------------------------------------
# GW5: unreplied extension
# --------------------------------------------------------------------------

_RUN_SQL = (
    "SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, "
    'source, message_content FROM "{table}" WHERE sort_seq > ? AND '
    + reads.TYPE_FILTER_SQL + " ORDER BY sort_seq DESC LIMIT ?"
)


def _pending_run(holding, out_seq: int, me: str, chat: str, limit: int = 200) -> list:
    """Messages after my last outbound (newest first): (row, rel, from_self, sender)."""
    merged = []
    for rel, conn, self_id, table in holding:
        rows = conn.execute(_RUN_SQL.format(table=table), (out_seq, limit)).fetchall()
        senders = reads._sender_names(conn, [r["real_sender_id"] for r in rows])
        for row in rows:
            sender_id = int(row["real_sender_id"] or 0)
            from_self = sender_id == self_id
            sender = me if from_self else senders.get(sender_id, "") or (
                "" if reads.is_group(chat) else chat)
            merged.append((row, rel, from_self, sender))
    merged.sort(key=lambda item: (int(item[0]["sort_seq"] or 0), int(item[0]["local_id"])),
                reverse=True)
    return merged[:limit]


def _previous_activity(holding, before_seq: int):
    best = None
    for rel, conn, self_id, table in holding:
        row = conn.execute(
            f'SELECT max(create_time) FROM "{table}" WHERE sort_seq < ? AND '
            + reads.TYPE_FILTER_SQL, (before_seq,),
        ).fetchone()
        if row and row[0] and (best is None or int(row[0]) > best):
            best = int(row[0])
    return best


def _last_kind(parsed: dict) -> str:
    kind = parsed["kind"]
    if kind == "text" and parsed.get("closingPhrase"):
        return "closing-phrase"
    if kind == "quote":
        return "closing-phrase" if is_closing_phrase(parsed["text"]) else "text"
    return kind


def _transfers(holding, me: str, chat: str, lo: int, now: int) -> list:
    """Pending incoming transfers in [lo, now]: no follow-up, not expired."""
    chains = {}
    for rel, conn, self_id, table in holding:
        rows = conn.execute(
            "SELECT local_id, sort_seq, real_sender_id, create_time, message_content "
            f'FROM "{table}" WHERE local_type = ? AND sort_seq >= ? ORDER BY sort_seq',
            (TRANSFER_LOCAL_TYPE, (lo - 86400 * 2) * 1000),
        ).fetchall()
        for row in rows:
            body = GROUP_PREFIX_RE.sub("", reads.decode_text(row["message_content"]), count=1)
            info = parse_transfer(body)
            key = info["transferKey"] or f"{rel}:{row['local_id']}"
            from_self = int(row["real_sender_id"] or 0) == self_id
            chains.setdefault(key, []).append((int(row["sort_seq"] or 0), from_self,
                                               int(row["create_time"] or 0), info, rel,
                                               int(row["local_id"])))
    pending = []
    for key, chain in chains.items():
        chain.sort(key=lambda item: item[0])
        first = chain[0]
        _, from_self, created, info, rel, local_id = first
        if from_self or len(chain) > 1 or created < lo:
            continue
        receiver = info.get("receiver")
        if receiver and receiver != me:
            continue
        expires = info.get("expiresAt")
        if expires is not None and expires <= now:
            continue
        pending.append({
            "time": created, "expiresAt": expires,
            "expiresInHours": round((expires - now) / 3600, 1) if expires else None,
            "msgId": message_id(chat, rel, local_id), "sortSeq": first[0],
            "paySubType": info.get("paySubType"),
        })
    pending.sort(key=lambda item: item["time"])
    return pending


def _at_all(holding, out_seq: int, lo: int, deadline: float) -> list:
    hits = []
    for rel, conn, self_id, table in holding:
        cursor = conn.execute(
            "SELECT local_id, local_type, sort_seq, real_sender_id, create_time, source, "
            f'message_content FROM "{table}" WHERE sort_seq > ? AND create_time >= ? AND '
            f"real_sender_id <> ? AND {reads.TYPE_FILTER_SQL} ORDER BY sort_seq",
            (out_seq, lo, self_id),
        )
        for index, row in enumerate(cursor):
            if index % 256 == 0 and time.monotonic() > deadline:
                return hits
            source = reads.decode_text(row["source"], 64 * 1024) if row["source"] is not None else ""
            if AT_ALL in source and AT_ALL in parse_at_users(source):
                hits.append((row, rel, conn))
                continue
            low = int(row["local_type"] or 0) & 0xFFFF
            if low == 1:
                body = GROUP_PREFIX_RE.sub("", reads.decode_text(row["message_content"]), count=1)
                if "@所有人" in body:
                    hits.append((row, rel, conn))
    return hits


def unreplied_ext(db, payload: dict | None = None) -> dict:
    """GW5: agentx_reads.unreplied plus per-entry lastInKind, missedCall,
    pendingTransfer{expiresAt} (never an amount), quotesMe, mentionsMe,
    mentionsAll, silentDays, lastInSortSeq/lastInMsgId (E3 dedupe key) and
    myGroupNickname; adds chats with a pending transfer or an @所有人 the base
    view does not list.  Extra payload: includeTransfers (1), includeAtAll (1).
    """
    payload = dict(payload or {})
    started = time.monotonic()
    include_transfers = flag(payload.pop("includeTransfers", None), True)
    include_at_all = flag(payload.pop("includeAtAll", None), True)
    limit = bounded(payload.get("limit"), 100, 1, 500)
    base_payload = dict(payload)
    base_payload["limit"] = 500
    base = reads.unreplied(db, base_payload)
    base_ms = int((time.monotonic() - started) * 1000)
    window = base["window"]
    lo, hi, now = int(window["from"]), int(window["to"]), int(window["now"])
    deadline = started + bounded(payload.get("budgetSeconds"), 60.0, 1.0, 120.0, float)
    profile = reads.Profile(db)
    me = profile.me
    names = NameBook(db, me)
    entries = {item["chatId"]: item for item in base["data"]}
    counters = {"pendingTransferChats": 0, "atAllChats": 0, "missedCallChats": 0}
    complete = bool(base.get("complete", True))
    try:
        with reads.Shards(db, me) as shards:
            for chat, entry in entries.items():
                holding = shards.holding(chat)
                _enrich_entry(entry, holding, me, chat, names, profile, now)
                if entry.get("missedCall"):
                    counters["missedCallChats"] += 1
            if include_transfers or include_at_all:
                candidates = []
                for user, session in profile.sessions.items():
                    if session["lastTime"] < lo or session.get("hidden"):
                        continue
                    if profile.is_system(user) or profile.is_official(user):
                        continue
                    if reads.is_group(user) and not flag(payload.get("includeGroups"), True):
                        continue
                    candidates.append(user)
                candidates.sort(key=lambda u: profile.sessions[u]["lastTime"], reverse=True)
                for user in candidates:
                    if time.monotonic() > deadline:
                        complete = False
                        break
                    holding = shards.holding(user)
                    if not holding:
                        continue
                    if include_transfers:
                        pending = [p for p in _transfers(holding, me, user, lo, now)
                                   if p["time"] <= hi]
                        if pending:
                            counters["pendingTransferChats"] += 1
                            entry = entries.get(user)
                            if entry is None:
                                entry = _new_entry(profile, user, "pending_transfer")
                                entries[user] = entry
                                _enrich_entry(entry, holding, me, user, names, profile, now)
                            entry["pendingTransfer"] = {
                                "expiresAt": pending[-1]["expiresAt"],
                                "expiresInHours": pending[-1]["expiresInHours"],
                                "time": pending[-1]["time"], "count": len(pending),
                                "msgId": pending[-1]["msgId"],
                            }
                            entry["lastInTime"] = max(entry.get("lastInTime") or 0,
                                                      pending[-1]["time"])
                    if include_at_all and reads.is_group(user):
                        out = reads._last_outbound(holding)
                        hits = _at_all(holding, out[0] if out else -1, lo, deadline)
                        hits = [h for h in hits if int(h[0]["create_time"] or 0) <= hi]
                        if hits:
                            counters["atAllChats"] += 1
                            entry = entries.get(user)
                            if entry is None:
                                entry = _new_entry(profile, user, "at_all")
                                entry["lastOutTime"] = out[1] if out else 0
                                entries[user] = entry
                            row, rel, conn = hits[-1]
                            sender = reads._sender_names(conn, [row["real_sender_id"]]).get(
                                int(row["real_sender_id"] or 0), "")
                            entry["mentionsAll"] = True
                            entry.setdefault("mentionKinds", [])
                            if "all" not in entry["mentionKinds"]:
                                entry["mentionKinds"] = sorted(set(entry["mentionKinds"]) | {"all"})
                            entry["atAll"] = {
                                "count": len(hits), "time": int(row["create_time"] or 0),
                                "sender": sender,
                                "senderName": names.sender_name(sender, user),
                                "text": parse_message(row["local_type"], row["message_content"],
                                                      None, group=True, from_self=False,
                                                      me=me)["text"],
                                "msgId": message_id(user, rel, int(row["local_id"])),
                            }
                            if entry.get("reason") == "at_all":
                                run_items = []
                                for hit_row, hit_rel, hit_conn in hits[-RUN_LIMIT:]:
                                    hit_sender = reads._sender_names(
                                        hit_conn, [hit_row["real_sender_id"]]).get(
                                        int(hit_row["real_sender_id"] or 0), "")
                                    item = _run_item(hit_row, hit_rel, user, parse_message(
                                        hit_row["local_type"], hit_row["message_content"], None,
                                        group=True, from_self=False, me=me), hit_sender)
                                    item["mention"] = "all"
                                    run_items.append(item)
                                entry["run"] = run_items
                                entry["runTruncated"] = len(hits) > len(run_items)
                                entry.update(
                                    lastInKind=_last_kind(parse_message(
                                        row["local_type"], row["message_content"], None,
                                        group=True, from_self=False, me=me)),
                                    lastInText=entry["atAll"]["text"],
                                    lastInSortSeq=int(row["sort_seq"] or 0),
                                    lastInMsgId=entry["atAll"]["msgId"],
                                    lastInSender=sender, pendingCount=len(hits),
                                    myGroupNickname=names.room_nicks(user).get(me) or None,
                                    quotesMe=False, pendingKinds=None)
                            entry["lastInTime"] = max(entry.get("lastInTime") or 0,
                                                      int(row["create_time"] or 0))
    finally:
        names.close()
    data = sorted(entries.values(), key=lambda item: (item.get("lastInTime") or 0, item["chatId"]),
                  reverse=True)
    result = dict(base)
    result.update({
        "data": data[:limit],
        "count": min(len(data), limit),
        "total": len(data),
        "complete": complete,
        "extension": {**counters, "baseMs": base_ms,
                      "elapsedMs": int((time.monotonic() - started) * 1000)},
        "elapsedMs": int((time.monotonic() - started) * 1000),
    })
    return result


def _new_entry(profile, user: str, reason: str) -> dict:
    session = profile.sessions.get(user) or {}
    return {
        "chatId": user, "name": profile.chat_name(user), "isGroup": reads.is_group(user),
        "isFriend": profile.is_friend(user), "pinned": profile.pinned(user),
        "muted": profile.muted(user), "unread": int(session.get("unread") or 0),
        "lastInTime": 0, "lastOutTime": 0, "pendingCount": 0, "mentionsMe": False,
        "quotesMe": False, "mentionsAll": False, "missedCall": False, "silentDays": None,
        "lastInKind": None, "pendingKinds": None, "run": [], "runTruncated": False,
        "runScope": "mentions" if reads.is_group(user) else "all-incoming",
        "lastMessages": [], "reason": reason,
    }


RUN_LIMIT = 50


def _run_item(row, rel: str, chat: str, parsed: dict, sender: str = "") -> dict:
    """One message of a pending run: no amounts, text <= 300."""
    item = {
        "msgId": message_id(chat, rel, int(row["local_id"])),
        "sortSeq": int(row["sort_seq"] or 0),
        "time": int(row["create_time"] or 0),
        "type": parsed["type"] & 0xFFFF,
        "subType": parsed.get("subType"),
        "kind": parsed["kind"],
        "text": _clip(parsed.get("text") or "", TEXT_CHARS),
    }
    if sender:
        item["sender"] = sender
    if parsed["kind"] == "quote":
        quote = parsed.get("quote") or {}
        item["quote"] = {"fromSelf": bool(quote.get("fromSelf"))}
    if parsed["kind"] == "call":
        call = parsed.get("call") or {}
        item["call"] = {"missed": bool(call.get("missed")), "status": call.get("status")}
    if parsed["kind"] == "transfer":
        info = parsed.get("transfer") or {}
        item["transfer"] = {"expiresAt": info.get("expiresAt"), "paySubType": info.get("paySubType")}
    if parsed["kind"] == "voice" and parsed.get("voiceSeconds") is not None:
        item["voiceSeconds"] = parsed["voiceSeconds"]
    if parsed.get("closingPhrase"):
        item["closingPhrase"] = True
    return item


def _lastmessage_subtypes(entry: dict, holding, me: str, chat: str) -> None:
    """Add subType to the base view's lastMessages (appmsg type of 49 rows, else None)."""
    for message in entry.get("lastMessages") or []:
        message.setdefault("subType", None)
        if (int(message.get("type") or 0) & 0xFFFF) != 49 or not holding:
            continue
        found = []
        for rel, conn, self_id, table in holding:
            found.extend(conn.execute(
                f'SELECT local_type, message_content FROM "{table}" WHERE sort_seq = ? LIMIT 3',
                (int(message.get("sortSeq") or 0),)).fetchall())
        if len(found) != 1:
            continue
        parsed = parse_message(found[0]["local_type"], found[0]["message_content"], None,
                               group=reads.is_group(chat), from_self=bool(message.get("fromSelf")),
                               me=me)
        message["subType"] = parsed.get("subType")


def _row_by_seq(holding, sort_seq: int, incoming_only: bool = True):
    for rel, conn, self_id, table in holding:
        row = conn.execute(
            "SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, "
            f'source, message_content FROM "{table}" WHERE sort_seq = ? '
            + ("AND real_sender_id <> ? " if incoming_only else "")
            + "ORDER BY local_id DESC LIMIT 1",
            (sort_seq, self_id) if incoming_only else (sort_seq,),
        ).fetchone()
        if row is not None:
            return row, rel
    return None, None


def _enrich_entry(entry: dict, holding, me: str, chat: str, names: NameBook, profile, now: int):
    group = reads.is_group(chat)
    entry.setdefault("reason", "unreplied")
    entry["mentionsAll"] = bool(entry.get("mentionsAll"))
    entry.setdefault("lastInKind", None)
    entry.setdefault("missedCall", False)
    entry.setdefault("silentDays", None)
    entry.setdefault("run", [])
    entry.setdefault("runTruncated", False)
    entry["runScope"] = "mentions" if group else "all-incoming"
    try:
        _lastmessage_subtypes(entry, holding, me, chat)
    except sqlite3.Error:
        pass
    if group:
        nick = names.room_nicks(chat).get(me, "")
        entry["myGroupNickname"] = nick or None
        kinds = set(entry.get("mentionKinds") or [])
        entry["quotesMe"] = "quote" in kinds
        # fix 2026-10-28 (GW5): a quote alone is quotesMe, not mentionsMe
        entry["mentionsMe"] = bool(kinds & {"at", "text"})
        entry["pendingKinds"] = None  # other members' chatter is not owed a reply
        mentions = entry.get("mentions") or []
        if not mentions or not holding:
            return
        run = []
        for mention in mentions[-RUN_LIMIT:]:
            hit, hit_rel = _row_by_seq(holding, int(mention.get("sortSeq") or 0))
            if hit is None:
                continue
            parsed = parse_message(hit["local_type"], hit["message_content"], None,
                                   group=True, from_self=False, me=me)
            item = _run_item(hit, hit_rel, chat, parsed, mention.get("sender") or "")
            item["mention"] = mention.get("mention")
            run.append(item)
        entry["run"] = run
        entry["runTruncated"] = int(entry.get("pendingCount") or 0) > len(run)
        last = mentions[-1]
        row, rel = _row_by_seq(holding, int(last.get("sortSeq") or 0))
        entry["lastInSortSeq"] = int(last.get("sortSeq") or 0)
        entry["lastInSender"] = last.get("sender") or ""
        entry["lastInText"] = last.get("text") or ""
        if row is not None:
            parsed = parse_message(row["local_type"], row["message_content"], None,
                                   group=True, from_self=False, me=me)
            entry["lastInKind"] = _last_kind(parsed)
            entry["lastInMsgId"] = message_id(chat, rel, int(row["local_id"]))
        return
    entry.setdefault("quotesMe", False)
    if not holding:
        return
    out = reads._last_outbound(holding)
    run = _pending_run(holding, out[0] if out else -1, me, chat)
    incoming = [item for item in run if not item[2]]
    if not incoming:
        return
    run_items = []
    for row_, rel_, _, sender_ in reversed(incoming[:RUN_LIMIT]):
        info_ = parse_message(row_["local_type"], row_["message_content"], row_["source"],
                              group=False, from_self=False, me=me)
        if info_["kind"] == "system":
            continue
        run_items.append(_run_item(row_, rel_, chat, info_))
    entry["run"] = run_items
    entry["runTruncated"] = len(incoming) > RUN_LIMIT
    row, rel, _, sender = incoming[0]
    parsed = parse_message(row["local_type"], row["message_content"], row["source"],
                           group=False, from_self=False, me=me)
    entry["lastInKind"] = _last_kind(parsed)
    entry["lastInText"] = parsed["text"]
    entry["lastInSortSeq"] = int(row["sort_seq"] or 0)
    entry["lastInMsgId"] = message_id(chat, rel, int(row["local_id"]))
    entry["lastInSender"] = sender
    kinds = []
    missed = False
    quotes_me = False
    for item in incoming:
        info = parse_message(item[0]["local_type"], item[0]["message_content"], None,
                             group=False, from_self=False, me=me)
        kinds.append(_last_kind(info))
        if info["kind"] == "call" and info["call"]["missed"]:
            missed = True
        if info["kind"] == "quote" and (info.get("quote") or {}).get("fromSelf"):
            quotes_me = True
    entry["pendingKinds"] = sorted(set(kinds))
    entry["missedCall"] = missed
    entry["quotesMe"] = quotes_me
    entry["mentionsMe"] = bool(entry.get("mentionsMe"))
    first = incoming[-1]
    previous = _previous_activity(holding, int(first[0]["sort_seq"] or 0))
    first_time = int(first[0]["create_time"] or 0)
    entry["silentDays"] = int((first_time - previous) // 86400) if previous else None


# --------------------------------------------------------------------------
# GW6: history enrichment
# --------------------------------------------------------------------------

def _bridge():
    module = sys.modules.get("bridge_worker")
    if module is None:
        import importlib

        module = importlib.import_module("bridge_worker")
    return module


def enrich_rows(db, chat_id: str, rows: list, me: str | None = None) -> int:
    """Add GW6 fields to history_page/message_changes row dicts in place.

    Rows need ``sort_seq`` and ``local_id``; they are matched to their shard
    by (sort_seq, local_id).  Returns how many rows were enriched.
    """
    if not chat_id or not rows:
        return 0
    me = me or reads.self_username(db)
    wanted = {}
    for item in rows:
        try:
            wanted[(int(item.get("sort_seq")), int(item.get("local_id")))] = item
        except (TypeError, ValueError):
            continue
    seqs = sorted({key[0] for key in wanted})
    names = NameBook(db, me)
    done = 0
    try:
        with reads.Shards(db, me) as shards:
            for rel, conn, self_id, table in shards.holding(chat_id):
                for start in range(0, len(seqs), 400):
                    part = seqs[start:start + 400]
                    marks = ",".join("?" * len(part))
                    found = conn.execute(
                        "SELECT local_id, server_id, local_type, sort_seq, real_sender_id, "
                        f'source, message_content FROM "{table}" WHERE sort_seq IN ({marks})',
                        part,
                    ).fetchall()
                    senders = reads._sender_names(conn, [r["real_sender_id"] for r in found])
                    for row in found:
                        item = wanted.get((int(row["sort_seq"]), int(row["local_id"])))
                        if item is None or "msgId" in item:
                            continue
                        sender_id = int(row["real_sender_id"] or 0)
                        sender = me if sender_id == self_id else senders.get(sender_id) or None
                        extras = message_extras(row, chat_id, rel, me, sender=sender, names=names)
                        item.update(extras)
                        item["fromSelf"] = sender_id == self_id
                        done += 1
    finally:
        names.close()
    return done


def resolve_quotes(db, chat_id: str, items: list) -> int:
    """Fill quote.seq / quote.msgId by looking up quote.serverId (indexed)."""
    pending = [item["quote"] for item in items
               if isinstance(item.get("quote"), dict) and item["quote"].get("serverId")]
    if not pending:
        return 0
    resolved = 0
    me = reads.self_username(db)
    with reads.Shards(db, me) as shards:
        holding = shards.holding(chat_id)
        for quote in pending:
            for rel, conn, _, table in holding:
                row = conn.execute(
                    f'SELECT local_id, sort_seq FROM "{table}" WHERE server_id = ? LIMIT 1',
                    (int(quote["serverId"]),),
                ).fetchone()
                if row:
                    quote["seq"] = int(row["sort_seq"])
                    quote["msgId"] = message_id(chat_id, rel, int(row["local_id"]))
                    resolved += 1
                    break
    return resolved


def history_ext(db, payload: dict | None = None) -> dict:
    """GW6 bridge op: bridge_worker.history_page + msgId/atUserList/quote/kind."""
    payload = payload or {}
    page = _bridge().history_page(db, payload)
    chat_id = str(payload.get("chatId") or "")
    rows = page.get("data") or []
    if chat_id:
        page["enriched"] = enrich_rows(db, chat_id, rows)
        page["quotesResolved"] = resolve_quotes(db, chat_id, rows)
    else:
        page["enriched"] = 0
    return page


# --------------------------------------------------------------------------
# GW16: group nicknames
# --------------------------------------------------------------------------

def group_nicknames(db, payload: dict | None = None) -> dict:
    """GW16.  chatId=<room>: members with their in-group nicknames and mine;
    no chatId: every group's myNickname / nickname counts.
    """
    payload = payload or {}
    started = time.monotonic()
    chat_id = str(payload.get("chatId") or "").strip()
    if chat_id and (not USERNAME_RE.fullmatch(chat_id) or not reads.is_group(chat_id)):
        raise ValueError("chatId must be one exact …@chatroom id")
    limit = bounded(payload.get("limit"), 500, 1, 5000)
    me = reads.self_username(db)
    rel = reads._profile_rel(db, "contact.db")
    if rel is None:
        raise RuntimeError("contact.db is not readable in the local profile")
    conn = db._open(rel)
    names = NameBook(db, me)
    try:
        if chat_id:
            row = conn.execute("SELECT ext_buffer FROM chat_room WHERE username=? LIMIT 1",
                               (chat_id,)).fetchone()
            if row is None:
                raise ValueError("chatId is not a group in the local profile")
            members, failures = decode_room_members(row[0])
            users = list(members)
            names.prefetch(users + [chat_id])
            data = []
            for user in users[:limit]:
                remark, nick = names.contact(user)
                data.append({"username": user, "displayName": members[user]["displayName"],
                             "remark": remark, "nickName": nick, "isSelf": user == me,
                             "inviter": members[user]["inviter"]})
            return {
                "chatId": chat_id, "name": names.chat_name(chat_id),
                "memberCount": len(members), "myNickname": (members.get(me) or {}).get("displayName") or None,
                "inGroup": me in members, "nicknameCount": sum(1 for m in members.values() if m["displayName"]),
                "data": data, "count": len(data), "decodeFailures": failures,
                "source": "contact.chat_room.ext_buffer#1.2",
                "elapsedMs": int((time.monotonic() - started) * 1000),
            }
        rooms = conn.execute("SELECT username, ext_buffer FROM chat_room").fetchall()
        names.prefetch([str(r[0]) for r in rooms])
        data = []
        failures = 0
        for user, buf in rooms:
            members, bad = decode_room_members(buf)
            failures += bad
            mine = (members.get(me) or {}).get("displayName") or None
            data.append({"chatId": str(user), "name": names.chat_name(str(user)),
                         "memberCount": len(members), "inGroup": me in members,
                         "myNickname": mine,
                         "nicknameCount": sum(1 for m in members.values() if m["displayName"])})
        data.sort(key=lambda item: (item["myNickname"] is None, item["chatId"]))
        return {
            "data": data[:limit], "count": min(len(data), limit), "total": len(data),
            "withMyNickname": sum(1 for item in data if item["myNickname"]),
            "decodeFailures": failures, "self": me,
            "source": "contact.chat_room.ext_buffer#1.2",
            "elapsedMs": int((time.monotonic() - started) * 1000),
        }
    finally:
        names.close()
        conn.close()


def my_group_nicknames(db) -> dict:
    """room -> my in-group nickname (only rooms where I set one)."""
    result = group_nicknames(db, {"limit": 5000})
    return {item["chatId"]: item["myNickname"] for item in result["data"] if item["myNickname"]}


# operation name -> function, for bridge_worker.execute wiring
BRIDGE_OPERATIONS = {
    "agentx_events_scan": scan,
    "agentx_events": events,
    "agentx_filehelper_commands": filehelper_commands,
    "agentx_unreplied_ext": unreplied_ext,
    "agentx_history_ext": history_ext,
    "agentx_group_nicknames": group_nicknames,
    "agentx_command_check": command_check,
}
