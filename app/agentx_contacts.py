"""Contact directory, snapshots, change feed and add-origin (wechat-agent wave 2).

Capabilities (DESIGN.md section H):

* GW7  ``people``   - every contact page by page (keyset cursor or offset), with
                      cross-shard statistics incl. ``days7`` and common groups.
* GW8  ``export``   - full restorable snapshot of remark, description, labels,
                      flag, pin, mute and phone numbers, with a hash per row and
                      for the whole snapshot.  ``diff`` compares a saved
                      snapshot with the current profile.
* GW14 ``snapshot`` / ``changes`` - a change ledger kept under
                      ``<WECHAT_GATEWAY_HOME>/state/agentx-contacts``: new and
                      removed friends, remark / description / label / pin /
                      mute / phone / nickname / alias / flag changes with
                      before and after values.
* GW18 ``origin`` / ``origins`` - when and how a friend was added, decoded
                      from ``contact.extra_buffer`` and the add/greeting system
                      messages; ``null`` whenever there is no evidence.

Per-call operations are plain functions ``fn(db, payload) -> dict`` that run
inside ``bridge_worker`` (``db`` = ``bridge_worker.database()``, the bridge
lock is already held by ``bridge_worker.main``).  ``OPERATIONS`` maps the
bridge operation names to them, ``normalize(operation, params)`` validates
HTTP query/body values and may be called in the gateway process first (it
raises ``ValueError`` -> HTTP 400).  Inside the worker, invalid input raises
``ValueError`` and an unknown contact raises ``LookupError``.

``ContactsWatcher`` is the only resident part: a daemon thread in the gateway
process that asks the bridge for ``agentx_contacts_snapshot`` every
``contactsSnapshotIntervalSeconds`` (default 300 s) while the bridge is idle.

Facts this module relies on (verified 2026-10-28 against Weixin 4.1.15.13):

* ``contact.extra_buffer`` (protobuf): field 8 = add scene code, field 41 =
  time the friendship was established (matched the "you added / added you"
  system message within 60 s for 1,720 of 1,727 friends that have one),
  field 14 = phone numbers ``{1: count, 2: [{1: "number"}]}``, field 30 =
  label ids (see agentx_reads).
* Scene codes with a known meaning: 3 WeChat-ID search, 14 group chat (82 % of
  them share a group with the owner; greetings "我是群聊“X”的Y"), 15 phone
  search, 17 contact card, 30 QR scan.  Other codes are returned raw with
  ``label: null``.
* ``general.db FMessageTable`` (friend requests) is empty; greetings live in
  the private chat as the messages right before the "以上是打招呼的…" notice.
"""

from __future__ import annotations

import base64
import binascii
import calendar
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

MODULE_VERSION = "agentx_contacts/2026-10-28.1"

OPERATIONS = {
    "agentx_people_page": "people",
    "agentx_contacts_export": "export",
    "agentx_contacts_diff": "diff",
    "agentx_contacts_snapshot": "snapshot",
    "agentx_contacts_changes": "changes",
    "agentx_contacts_origin": "origin",
    "agentx_contacts_origins": "origins",
}
# Worker timeouts (seconds) the gateway should pass to _worker().
TIMEOUTS = {
    "agentx_people_page": 90,
    "agentx_contacts_export": 90,
    "agentx_contacts_diff": 90,
    "agentx_contacts_snapshot": 60,
    "agentx_contacts_changes": 60,
    "agentx_contacts_origin": 60,
    "agentx_contacts_origins": 120,
}

PINNED_FLAG = 0x800
PERSON_MUTE_FLAG = 0x200


def is_muted(user: str, record: dict) -> bool:
    """Group: chat_room_notify == 0 (verified live 2026-10-28); person: flag & 0x200."""
    if str(user or "").endswith("@chatroom"):
        notify = record.get("chat_room_notify")
        return notify is not None and int(notify) == 0
    return bool(int(record.get("flag") or 0) & PERSON_MUTE_FLAG)
USERNAME_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
SNAPSHOT_ID_RE = re.compile(r"contacts-\d{8}T\d{6}Z-[0-9a-f]{12}")
LEDGER_SCHEMA = 1
EXPORT_VERSION = 1
# Meaning of the derived fields (fix 2026-10-28, GW14): 2 = group mute is
# chat_room_notify == 0 (verified live 2026-10-28), person mute is flag & 0x200.
SEMANTICS_VERSION = 2
RETENTION_DAYS = 180
DEFAULT_TZ = "Europe/London"
DAYS_WINDOW = 7
BUCKET_SECONDS = 900  # 15 min: every real UTC offset is a multiple of it
MAX_PAGE = 5000
TEXT_FIELDS = ("remark", "description", "nickName", "alias")
TEXT_COLUMNS = {"remark": "remark", "description": "description",
                "nickName": "nick_name", "alias": "alias"}
# Characters that str.splitlines() treats as line breaks but json.dumps(...,
# ensure_ascii=False) leaves unescaped.  bridge_worker prints one JSON line
# that the gateway splits with splitlines(), so such strings cannot travel in
# the plain field; the exact bytes go to row["b64"] instead.
LINE_BREAKERS = ("\x85", " ", " ")
PHONE_RE = re.compile(r"\+?[0-9][0-9 ()\-]{2,30}")
SCENE_LABELS = {
    3: "搜索微信号",
    14: "群聊",
    15: "搜索手机号",
    17: "名片分享",
    30: "扫一扫",
}
GROUP_GREETING_RES = (
    re.compile(r"我是群聊[“\"「『](.{1,80}?)[”\"」』]的"),
    re.compile(r"from (?:the )?group chat [“\"](.{1,80}?)[”\"]", re.I),
)
ADD_EVENT_RES = (
    ("peer_accepted_my_request", re.compile(r"通过了你的朋友验证请求|accepted your friend request", re.I)),
    ("peer_added_me", re.compile(r"刚刚把你添加到通讯录|just added you to their contacts", re.I)),
    ("i_added_peer", re.compile(r"^\s*(?:你已添加了|You've added|You have added)", re.I)),
    ("greeting_marker", re.compile(r"以上是打招呼的|Greetings (?:are )?shown above", re.I)),
)
# Text message WeChat sends on the acceptor's behalf right after the notice
# (seen 2026-10: "I've accepted your friend request. Now let's chat!").  Its
# sender is the one who accepted, so the other side sent the request.
AUTO_ACCEPT_RE = re.compile(
    r"^\s*(?:I've accepted your friend request|我通过了你的朋友验证请求)", re.I)
AUTO_ACCEPT_WINDOW = 600
GREETING_MAX_MESSAGES = 5
GREETING_MAX_AGE = 30 * 86400
ORIGIN_EVENT_LIMIT = 10
TEXT_LIMIT = 300


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _reads():
    import agentx_reads

    return agentx_reads


def _flag(value, default: bool) -> bool:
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


def _int(value, default, low, high, name):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if result < low or result > high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return result


def _exact_id(value, name: str, required: bool = True):
    text = str(value or "").strip()
    if not text:
        if required:
            raise ValueError(f"{name} is required")
        return None
    if not USERNAME_RE.fullmatch(text):
        raise ValueError(f"{name} must be one exact wxid or chatroom id")
    return text


def _time_param(value, name: str):
    """Unix seconds (int/str) or ISO-8601 -> int seconds, or None."""
    if value is None or value == "":
        return None
    text = str(value).strip()
    if re.fullmatch(r"\d{1,11}", text):
        return int(text)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be unix seconds or ISO-8601") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def row_hash(row: dict) -> str:
    """sha256 of the canonical JSON of the row without its rowHash."""
    return _sha256(_canonical({k: v for k, v in row.items() if k != "rowHash"}))


def snapshot_hash(rows) -> str:
    """sha256 over "username<TAB>rowHash" lines, rows sorted by username."""
    lines = sorted(f"{row['username']}\t{row['rowHash']}" for row in rows)
    return _sha256("\n".join(lines))


def mask_phone(number: str) -> str:
    digits = re.sub(r"\D", "", number or "")
    if len(digits) <= 4:
        return "*" * len(digits)
    head = digits[:3] if len(digits) >= 10 else ""
    return head + "*" * (len(digits) - len(head) - 4) + digits[-4:]


def _profile_rel(db, basename: str):
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    for rel, path, _ in getattr(db, "_db_files", []):
        if os.path.basename(path) == basename and rel not in unkeyed:
            return rel
    return None


def _columns(conn, table: str) -> set:
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def state_dir() -> Path:
    override = os.environ.get("AGENTX_CONTACTS_STATE_DIR")
    if override:
        path = Path(override)
    else:
        home = os.environ.get("WECHAT_GATEWAY_HOME") or Path(__file__).resolve().parent.parent
        path = Path(home) / "state" / "agentx-contacts"
    path.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------------------------------------------------------
# time zones without tzdata (the Windows venv has no tzdata package)
# --------------------------------------------------------------------------

def _last_sunday(year: int, month: int) -> int:
    last = calendar.monthrange(year, month)[1]
    weekday = date(year, month, last).weekday()  # Monday = 0
    return last - ((weekday - 6) % 7)


def _europe_london_offset(ts: int) -> int:
    year = datetime.fromtimestamp(ts, timezone.utc).year
    start = calendar.timegm((year, 3, _last_sunday(year, 3), 1, 0, 0))
    end = calendar.timegm((year, 10, _last_sunday(year, 10), 1, 0, 0))
    return 3600 if start <= ts < end else 0


def tz_offset_function(name: str | None, offset_minutes=None):
    """-> (canonical name, fn(utc_ts) -> offset seconds)."""
    if offset_minutes not in (None, ""):
        minutes = _int(offset_minutes, 0, -14 * 60, 14 * 60, "tzOffsetMinutes")
        if minutes % 15:
            raise ValueError("tzOffsetMinutes must be a multiple of 15")
        return f"UTC{minutes:+d}min", (lambda ts, s=minutes * 60: s)
    name = (name or DEFAULT_TZ).strip()
    if name in ("UTC", "Etc/UTC", "GMT"):
        return "UTC", (lambda ts: 0)
    if name in ("Europe/London",):
        return name, _europe_london_offset
    if name in ("Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "Asia/Singapore"):
        return name, (lambda ts: 8 * 3600)
    try:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(name)
    except Exception as exc:
        raise ValueError(f"unsupported tz {name!r}; use Europe/London, UTC, Asia/Shanghai "
                         "or tzOffsetMinutes") from exc
    return name, (lambda ts: int(datetime.fromtimestamp(ts, zone).utcoffset().total_seconds()))


def _local_date(ts: int, offset_fn) -> date:
    return datetime.fromtimestamp(ts + offset_fn(ts), timezone.utc).date()


def _local_midnight_utc(day: date, offset_fn) -> int:
    naive = calendar.timegm((day.year, day.month, day.day, 0, 0, 0))
    guess = naive - offset_fn(naive)
    return naive - offset_fn(guess)


def day_window(now: int, offset_fn, days: int = DAYS_WINDOW):
    """(start_utc, set of the last `days` local dates ending today)."""
    today = _local_date(now, offset_fn)
    dates = {today - timedelta(days=i) for i in range(days)}
    return _local_midnight_utc(today - timedelta(days=days - 1), offset_fn), dates


# --------------------------------------------------------------------------
# protobuf helpers for contact.extra_buffer
# --------------------------------------------------------------------------

def decode_phones(field_value):
    """Phone numbers from extra_buffer field 14, [] or None if undecodable."""
    reads = _reads()
    try:
        numbers = []
        for number, wire, value in reads.parse_protobuf(field_value):
            if number != 2 or wire != 2:
                continue
            for sub_number, sub_wire, sub_value in reads.parse_protobuf(value):
                if sub_number == 1 and sub_wire == 2:
                    text = bytes(sub_value).decode("utf-8", "strict").strip()
                    if not PHONE_RE.fullmatch(text):
                        return None
                    if text not in numbers:
                        numbers.append(text)
        return numbers
    except (ValueError, UnicodeDecodeError):
        return None


PROFILE_KEYS = ("gender", "signature", "country", "province", "city")


def decode_extra(buf, label_names: dict, person: bool = True) -> dict:
    """Everything this module reads from contact.extra_buffer.

    labelIds/labels/phones are None when their field does not decode; the
    whole buffer failing to parse gives ``ok: False`` and all None.  The
    person-only fields (add time, scene, phones) are skipped for groups and
    official accounts, whose buffers use the numbers differently.
    """
    reads = _reads()
    result = {"ok": True, "labelIds": [], "labels": [], "phones": [], "addedAt": None,
              "scene": None, "profile": None}
    raw = bytes(buf or b"")
    if not raw:
        return result
    try:
        fields = reads.parse_protobuf(raw)
    except ValueError:
        return {"ok": False, "labelIds": None, "labels": None, "phones": None,
                "addedAt": None, "scene": None, "profile": None}
    labels = reads.decode_contact_extra(raw, label_names)
    if labels is None:
        result["labelIds"] = result["labels"] = None
    else:
        result["labelIds"] = labels["labelIds"]
        result["labels"] = labels["labels"]
        result["profile"] = {key: labels[key] for key in PROFILE_KEYS}
    if not person:
        result["phones"] = []
        return result
    for number, wire, value in fields:
        if number == 41 and wire == 0 and 946684800 <= value <= 4102444800:
            result["addedAt"] = int(value)
        elif number == 8 and wire == 0 and value:
            result["scene"] = int(value)
        elif number == 14 and wire == 2:
            phones = decode_phones(value)
            if phones is None:
                result["phones"] = None
            elif result["phones"] is not None:
                result["phones"].extend(p for p in phones if p not in result["phones"])
    return result


def scene_info(code):
    if not code:
        return None
    return {"code": int(code), "label": SCENE_LABELS.get(int(code))}


# --------------------------------------------------------------------------
# GW7 people
# --------------------------------------------------------------------------

def _encode_cursor(username: str) -> str:
    return "c1." + base64.urlsafe_b64encode(username.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> str:
    text = str(cursor or "")
    if not text.startswith("c1."):
        raise ValueError("cursor is not a people cursor")
    body = text[3:]
    try:
        user = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("cursor is malformed") from exc
    if not USERNAME_RE.fullmatch(user):
        raise ValueError("cursor is malformed")
    return user


def _normalize_people(params: dict) -> dict:
    query = str(params.get("q") or params.get("query") or "").strip()
    if len(query) > 64:
        raise ValueError("q must be at most 64 characters")
    username = _exact_id(params.get("username"), "username", required=False)
    cursor = str(params.get("cursor") or "").strip() or None
    if cursor:
        _decode_cursor(cursor)
    offset = _int(params.get("offset"), 0, 0, 1_000_000, "offset")
    paging = bool(cursor or params.get("offset") not in (None, "") or _flag(params.get("all"), False))
    order = str(params.get("order") or ("username" if paging or not (query or username) else "relevance"))
    if order not in ("username", "relevance"):
        raise ValueError("order must be username or relevance")
    if cursor and order != "username":
        raise ValueError("cursor paging requires order=username")
    if cursor and offset:
        raise ValueError("use either cursor or offset")
    tz_name, _ = tz_offset_function(params.get("tz"), params.get("tzOffsetMinutes"))
    return {
        "q": query,
        "username": username,
        "cursor": cursor,
        "offset": offset,
        "order": order,
        "limit": _int(params.get("limit"), 200 if paging else 20, 1, MAX_PAGE, "limit"),
        "friendsOnly": _flag(params.get("friendsOnly"), False),
        "withStats": _flag(params.get("withStats"), True),
        "withGroups": _flag(params.get("withGroups"), True),
        "groupsLimit": _int(params.get("groupsLimit"), 30 if username else 5, 0, 200, "groupsLimit"),
        "tz": tz_name if params.get("tzOffsetMinutes") in (None, "") else None,
        "tzOffsetMinutes": params.get("tzOffsetMinutes") if params.get("tzOffsetMinutes") not in (None, "") else None,
        "now": _int(params.get("now"), 0, 0, 4102444800, "now") or None,
    }


_STATS_SQL = (
    "SELECT count(*), total(real_sender_id=?), min(create_time), max(create_time), "
    "max(CASE WHEN real_sender_id=? THEN create_time END), "
    "max(CASE WHEN real_sender_id<>? THEN create_time END), "
    "total(create_time>?), total(create_time>? AND real_sender_id=?), "
    "total(create_time>?), total(create_time>? AND real_sender_id=?), "
    "total(create_time>?), total(create_time>? AND real_sender_id=?), "
    "group_concat(DISTINCT CASE WHEN create_time>=? "
    f"THEN (create_time/{BUCKET_SECONDS})*2 + (real_sender_id=?) END) "
    'FROM "{table}" WHERE {filter}'
)
_LAST_SQL = 'SELECT real_sender_id, sort_seq, local_type FROM "{table}" WHERE {filter} ORDER BY sort_seq DESC LIMIT 1'


def collect_people_stats(db, users, *, me: str, now: int, offset_fn) -> dict:
    """agentx_reads-compatible stats per user plus days7 / days7Self / days7In / days7Both.

    Same message filter as /v1/stats (system notices and pats excluded),
    merged over every message_N.db shard.  days7* count local calendar days
    (today and the 6 days before, in the requested time zone).
    """
    reads = _reads()
    type_filter = reads.TYPE_FILTER_SQL
    start, dates = day_window(now, offset_fn)
    wanted = {reads.table_name(user): user for user in users if user}
    output = {user: reads.empty_stats() for user in users if user}
    buckets = {user: set() for user in output}
    best_seq = {}
    w30, w90, w365 = now - 30 * 86400, now - 90 * 86400, now - 365 * 86400
    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            row = conn.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (me,)).fetchone()
            self_id = int(row[0]) if row else -1
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")]
            for table in tables:
                user = wanted.get(table)
                if not user:
                    continue
                agg = conn.execute(
                    _STATS_SQL.format(table=table, filter=type_filter),
                    (self_id, self_id, self_id, w30, w30, self_id, w90, w90, self_id,
                     w365, w365, self_id, start, self_id),
                ).fetchone()
                if not agg or not agg[0]:
                    continue
                target = output[user]
                part = {
                    "n": int(agg[0]), "nSelf": int(agg[1] or 0),
                    "n30": int(agg[6] or 0), "n30Self": int(agg[7] or 0),
                    "n90": int(agg[8] or 0), "n90Self": int(agg[9] or 0),
                    "n365": int(agg[10] or 0), "n365Self": int(agg[11] or 0),
                }
                for key, value in part.items():
                    target[key] += value
                first, last, last_out, last_in = (int(agg[2] or 0), int(agg[3] or 0),
                                                  int(agg[4] or 0), int(agg[5] or 0))
                if first and (not target["first"] or first < target["first"]):
                    target["first"] = first
                for key, value in (("last", last), ("lastOut", last_out), ("lastIn", last_in)):
                    if value > target[key]:
                        target[key] = value
                if agg[12]:
                    for piece in str(agg[12]).split(","):
                        if piece.strip().lstrip("-").isdigit():
                            buckets[user].add(int(piece))
                tail = conn.execute(_LAST_SQL.format(table=table, filter=type_filter)).fetchone()
                if tail and int(tail[1] or 0) >= best_seq.get(user, -1):
                    best_seq[user] = int(tail[1] or 0)
                    target["lastFromSelf"] = int(tail[0] or 0) == self_id
                    target["lastType"] = int(tail[2] or 0) & 0xFFFFFFFF
        finally:
            conn.close()
    for user, values in buckets.items():
        any_days, self_days, in_days = set(), set(), set()
        for value in values:
            ts = (value >> 1) * BUCKET_SECONDS
            day = _local_date(ts, offset_fn)
            if day not in dates:
                continue
            any_days.add(day)
            (self_days if value & 1 else in_days).add(day)
        stats = output[user]
        stats["days7"] = len(any_days)
        stats["days7Self"] = len(self_days)
        stats["days7In"] = len(in_days)
        stats["days7Both"] = len(self_days & in_days)
    return output


class _Groups:
    """Common-group index over chatroom_member (built once per call)."""

    def __init__(self, profile):
        self.profile = profile
        self.rooms_of = {}
        for room, info in profile.rooms.items():
            for member in info.get("members") or []:
                self.rooms_of.setdefault(int(member), set()).add(room)
        me = profile.contacts.get(profile.me) or {}
        self.mine = self.rooms_of.get(int(me["id"]), set()) if me.get("id") is not None else set()
        self._names = {}

    def name(self, room: str) -> str:
        if room not in self._names:
            self._names[room] = self.profile.room_name(room)
        return self._names[room]

    def common(self, user: str, limit: int):
        record = self.profile.contacts.get(user) or {}
        if record.get("id") is None or not self.mine:
            return [], 0
        rooms = list(self.rooms_of.get(int(record["id"]), set()) & self.mine)
        sessions = self.profile.sessions
        rooms.sort(key=lambda r: (-int((sessions.get(r) or {}).get("lastTime") or 0), r))
        return [
            {"chatId": room, "name": self.name(room),
             "memberCount": len(self.profile.member_ids(room)),
             "lastTime": int((sessions.get(room) or {}).get("lastTime") or 0)}
            for room in rooms[:limit]
        ], len(rooms)


def _is_person(user: str) -> bool:
    return not user.endswith("@chatroom") and not user.startswith("gh_")


def _person(profile, user: str, decoded: list) -> dict:
    reads = _reads()
    record = profile.contacts.get(user) or {}
    extra = decode_extra(record.get("extra_buffer"), profile.labels, _is_person(user))
    if extra["labelIds"] is None:
        decoded[0] = False
    session = profile.sessions.get(user) or {}
    group = reads.is_group(user)
    item = {
        "username": user,
        "alias": str(record.get("alias") or ""),
        "nickName": str(record.get("nick_name") or ""),
        "remark": str(record.get("remark") or ""),
        "description": str(record.get("description") or ""),
        "labels": extra["labels"],
        "labelIds": extra["labelIds"],
        "localType": int(record.get("local_type") or 0) if record else None,
        "isFriend": profile.is_friend(user),
        "isGroup": group,
        "isOfficial": profile.is_official(user),
        "inContacts": bool(record),
        "pinned": profile.pinned(user),
        "muted": profile.muted(user),
        "lastSessionTime": int(session.get("lastTime") or 0),
        "unread": int(session.get("unread") or 0),
        "addedAt": extra["addedAt"],
        "addScene": scene_info(extra["scene"]),
    }
    if group:
        item["name"] = profile.room_name(user)
        item["memberCount"] = len(profile.member_ids(user))
    elif extra["profile"] is not None:
        item["profile"] = extra["profile"]
    return item


def people(db, payload: dict) -> dict:
    """GW7: contact profiles, paginated.

    Paging: ``order=username`` (default once ``cursor``/``offset``/``all=1``
    is given) is stable across calls; pass ``nextCursor`` back as ``cursor``
    until it is null.  ``offset`` also works with either order.
    """
    started = time.monotonic()
    p = _normalize_people(payload or {})
    reads = _reads()
    now = int(p["now"] or time.time())
    tz_name, offset_fn = tz_offset_function(p["tz"], p["tzOffsetMinutes"])
    profile = reads.Profile(db)
    needle = p["q"].casefold()

    def kind_rank(user):
        if profile.is_friend(user):
            return 0
        if reads.is_group(user):
            return 1
        return 2 if user.endswith("@openim") else 3

    def exact(record):
        return bool(needle) and any(
            str(record.get(field) or "").casefold() == needle
            for field in ("remark", "nick_name", "alias", "username"))

    if p["username"]:
        user = p["username"]
        candidates = [user] if (user in profile.contacts or user in profile.sessions) else []
    else:
        candidates = []
        for user, record in profile.contacts.items():
            if p["friendsOnly"] and not profile.is_friend(user):
                continue
            if needle and not exact(record) and not any(
                    needle in str(record.get(field) or "").casefold()
                    for field in reads.SEARCH_FIELDS):
                continue
            candidates.append(user)
    total = len(candidates)
    if p["order"] == "username":
        candidates.sort()
        if p["cursor"]:
            after = _decode_cursor(p["cursor"])
            candidates = [user for user in candidates if user > after]
    else:
        candidates.sort(key=lambda user: (
            0 if exact(profile.contacts.get(user) or {}) else 1, kind_rank(user),
            -int((profile.sessions.get(user) or {}).get("lastTime") or 0), user))
    remaining = len(candidates)
    selected = candidates[p["offset"]:p["offset"] + p["limit"]]
    more = p["offset"] + len(selected) < remaining
    decoded = [True]
    data = [_person(profile, user, decoded) for user in selected]
    if p["withStats"] and data:
        stats = collect_people_stats(db, selected, me=profile.me, now=now, offset_fn=offset_fn)
        for item in data:
            item["stats"] = stats[item["username"]]
    if p["withGroups"] and data:
        groups = _Groups(profile)
        for item in data:
            if item["isGroup"]:
                continue
            item["commonGroups"], item["commonGroupCount"] = groups.common(
                item["username"], p["groupsLimit"])
    start, _ = day_window(now, offset_fn)
    result = {
        "data": data,
        "count": len(data),
        "total": total,
        "matched": total,
        "order": p["order"],
        "offset": p["offset"],
        "nextOffset": (p["offset"] + len(selected)) if more else None,
        "nextCursor": _encode_cursor(selected[-1]) if more and selected and p["order"] == "username" else None,
        "hasMore": more,
        "labelsDecoded": decoded[0],
        "labelSource": "contact.extra_buffer#30",
        "days7Window": {"tz": tz_name, "from": start, "now": now, "days": DAYS_WINDOW},
        "self": profile.me,
        "generatedAt": now,
        "coverage": "local-profile-all-shards",
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
    return result


# --------------------------------------------------------------------------
# GW8 export / contact rows
# --------------------------------------------------------------------------

def _raw_text(value):
    """(display str, exact b64 or None) for a TEXT column read as BLOB."""
    if value is None:
        return "", None
    raw = bytes(value) if not isinstance(value, str) else value.encode("utf-8", "surrogatepass")
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace"), base64.b64encode(raw).decode("ascii")
    if any(ch in text for ch in LINE_BREAKERS):
        safe = text
        for ch in LINE_BREAKERS:
            safe = safe.replace(ch, "�")
        return safe, base64.b64encode(raw).decode("ascii")
    return text, None


def _scope_filter(scope: str):
    def keep(record, friend: bool) -> bool:
        local_type = int(record.get("local_type") or 0)
        if scope == "all":
            return True
        if scope == "friends":
            return friend
        return (local_type in (1, 2) or bool(record.get("remark_raw")) or bool(record.get("description_raw"))
                or bool(int(record.get("flag") or 0) & PINNED_FLAG)
                or is_muted(str(record.get("username") or ""), record))
    return keep


def contact_rows(db, *, scope: str = "saved", include_phones: bool = True, profile=None):
    """Restorable rows for every kept contact, sorted by username.

    Returns (rows, meta).  Text fields come from CAST(col AS BLOB) so they
    are the exact stored bytes; see ``_raw_text`` for the b64 fallback.
    """
    reads = _reads()
    if scope not in ("saved", "friends", "all"):
        raise ValueError("scope must be saved, friends or all")
    profile = profile or reads.Profile(db)
    rel = _profile_rel(db, "contact.db")
    if rel is None:
        raise RuntimeError("contact.db is not readable in the local profile")
    conn = db._open(rel)
    raw = {}
    try:
        available = _columns(conn, "contact")
        selected = [column for column in ("username", "remark", "description", "nick_name", "alias")
                    if column in available]
        sql = "SELECT " + ", ".join(
            "username" if c == "username" else f"CAST({c} AS BLOB) AS {c}" for c in selected
        ) + " FROM contact"
        for row in conn.execute(sql):
            user = row["username"]
            if isinstance(user, (bytes, bytearray)):
                user = bytes(user).decode("utf-8", "replace")
            if user:
                raw[str(user)] = {c: row[c] for c in selected if c != "username"}
    finally:
        conn.close()
    keep = _scope_filter(scope)
    rows = []
    stats = {"labelsUndecoded": 0, "phonesUndecoded": 0, "withPhones": 0, "b64Fields": 0,
             "astral": 0, "fullwidth": 0, "multiline": 0}
    for user in sorted(profile.contacts):
        record = profile.contacts[user]
        exact = raw.get(user, {})
        probe = dict(record)
        probe["remark_raw"] = exact.get("remark")
        probe["description_raw"] = exact.get("description")
        friend = profile.is_friend(user)
        if not keep(probe, friend):
            continue
        extra = decode_extra(record.get("extra_buffer"), profile.labels, _is_person(user))
        flag_value = int(record.get("flag") or 0)
        row = {
            "username": user,
            "localType": int(record.get("local_type") or 0),
            "isFriend": friend,
            "isGroup": reads.is_group(user),
            "flag": flag_value,
            "pinned": bool(flag_value & PINNED_FLAG),
            "muted": is_muted(user, record),
            "chatRoomNotify": int(record.get("chat_room_notify") or 0),
            "verifyFlag": int(record.get("verify_flag") or 0),
            "labelIds": extra["labelIds"],
            "labels": extra["labels"],
            "addedAt": extra["addedAt"],
            "addScene": extra["scene"],
        }
        b64 = {}
        for field in TEXT_FIELDS:
            text, exact_b64 = _raw_text(exact.get(TEXT_COLUMNS[field]))
            row[field] = text
            if exact_b64 is not None:
                b64[field] = exact_b64
            if field in ("remark", "description") and text:
                if any(ord(ch) > 0xFFFF for ch in text):
                    stats["astral"] += 1
                if any(0xFF01 <= ord(ch) <= 0xFF5E or 0x3000 <= ord(ch) <= 0x303F for ch in text):
                    stats["fullwidth"] += 1
                if "\n" in text or "\r" in text:
                    stats["multiline"] += 1
        if b64:
            row["b64"] = b64
            stats["b64Fields"] += len(b64)
        if include_phones:
            row["phones"] = extra["phones"]
        if extra["labelIds"] is None:
            stats["labelsUndecoded"] += 1
        if extra["phones"] is None:
            stats["phonesUndecoded"] += 1
        elif extra["phones"]:
            stats["withPhones"] += 1
        row["rowHash"] = row_hash(row)
        rows.append(row)
    meta = {
        "self": profile.me,
        "labelNames": {str(k): v for k, v in sorted(profile.labels.items())},
        "stats": stats,
        "friends": sum(1 for row in rows if row["isFriend"]),
    }
    return rows, meta


def _normalize_export(params: dict) -> dict:
    scope = str(params.get("scope") or "saved")
    if scope not in ("saved", "friends", "all"):
        raise ValueError("scope must be saved, friends or all")
    return {
        "scope": scope,
        "includePhones": _flag(params.get("includePhones"), True),
        "save": _flag(params.get("save"), False),
        "verify": _flag(params.get("verify"), False),
        "rows": _flag(params.get("rows"), True),
    }


def verify_rows(db, rows) -> dict:
    """Byte-exact check: rows -> JSON text -> parsed -> UTF-8 == stored bytes."""
    transported = json.loads(json.dumps(rows, ensure_ascii=False))
    rel = _profile_rel(db, "contact.db")
    conn = db._open(rel)
    stored = {}
    try:
        for row in conn.execute(
            "SELECT username, CAST(remark AS BLOB), CAST(description AS BLOB), "
            "CAST(nick_name AS BLOB), CAST(alias AS BLOB) FROM contact"
        ):
            stored[str(row[0])] = tuple(bytes(v) if v is not None else b"" for v in row[1:])
    finally:
        conn.close()
    fields = checked = mismatches = hash_errors = 0
    examples = []
    for row in transported:
        expected = stored.get(row["username"])
        if expected is None:
            mismatches += 1
            continue
        if row_hash(row) != row["rowHash"]:
            hash_errors += 1
        for index, field in enumerate(TEXT_FIELDS):
            exact_b64 = (row.get("b64") or {}).get(field)
            value = base64.b64decode(exact_b64) if exact_b64 else row[field].encode("utf-8")
            fields += 1
            if value != expected[index]:
                mismatches += 1
                if len(examples) < 5:
                    examples.append({"username": row["username"], "field": field})
        checked += 1
    return {"rowsChecked": checked, "fieldsChecked": fields, "byteMismatches": mismatches,
            "rowHashErrors": hash_errors, "snapshotHashRecomputed": snapshot_hash(transported),
            "examples": examples}


def _exports_dir() -> Path:
    path = state_dir() / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json_atomic(path: Path, value) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _prune_exports(now: int) -> int:
    removed = 0
    cutoff = now - RETENTION_DAYS * 86400
    for path in _exports_dir().glob("contacts-*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def export(db, payload: dict) -> dict:
    """GW8: full restorable snapshot.

    Restore rule: for each text field use ``base64decode(row.b64[field])``
    when present, otherwise ``row[field]`` encoded as UTF-8.  ``rowHash`` =
    sha256(canonical JSON of the row without rowHash; canonical =
    json.dumps(sort_keys=True, ensure_ascii=True, separators=(",", ":"))).
    ``snapshotHash`` = sha256("\\n".join(sorted(username + "\\t" + rowHash))).
    """
    started = time.monotonic()
    p = _normalize_export(payload or {})
    now = int(time.time())
    rows, meta = contact_rows(db, scope=p["scope"], include_phones=p["includePhones"])
    digest = snapshot_hash(rows)
    result = {
        "version": EXPORT_VERSION,
        "semanticsVersion": SEMANTICS_VERSION,
        "generatedAt": now,
        "scope": p["scope"],
        "phonesIncluded": p["includePhones"],
        "count": len(rows),
        "friends": meta["friends"],
        "snapshotHash": digest,
        "hashAlgo": {
            "rowHash": "sha256(json.dumps(row - rowHash, sort_keys=True, ensure_ascii=True, separators=(',',':')))",
            "snapshotHash": "sha256('\\n'.join(sorted(username + '\\t' + rowHash)))",
        },
        "restore": "text = base64decode(row.b64[field]) if field in row.b64 else row[field] (UTF-8)",
        "labelNames": meta["labelNames"],
        "labelsDecoded": meta["stats"]["labelsUndecoded"] == 0,
        "stats": meta["stats"],
        "self": meta["self"],
        "data": rows if p["rows"] else [],
    }
    if p["verify"]:
        result["verification"] = verify_rows(db, rows)
    if p["save"]:
        stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        snapshot_id = f"contacts-{stamp}-{digest[:12]}"
        stored = dict(result, data=rows)
        stored.pop("verification", None)
        _write_json_atomic(_exports_dir() / f"{snapshot_id}.json", stored)
        result["snapshotId"] = snapshot_id
        result["prunedExports"] = _prune_exports(now)
    result["elapsedMs"] = int((time.monotonic() - started) * 1000)
    return result


# --------------------------------------------------------------------------
# diff engine (shared by GW8 diff and GW14 ledger)
# --------------------------------------------------------------------------

def _row_muted(row: dict) -> bool:
    """Recompute mute from the raw fields (GW14 fix 2026-10-28).

    Exports written before SEMANTICS_VERSION 2 stored an inverted group mute;
    the raw chatRoomNotify / flag they also carry give the current meaning.
    """
    user = str(row.get("username") or "")
    if user.endswith("@chatroom") or row.get("isGroup"):
        if "chatRoomNotify" in row and row.get("chatRoomNotify") is not None:
            return int(row.get("chatRoomNotify") or 0) == 0
        return bool(row.get("muted"))
    if "flag" in row:
        return bool(int(row.get("flag") or 0) & PERSON_MUTE_FLAG)
    return bool(row.get("muted"))


def tracked_state(row: dict) -> dict:
    """The part of an export row the change feed tracks (phones masked)."""
    phones = row.get("phones")
    return {
        "username": row["username"],
        "remark": row.get("remark", ""),
        "description": row.get("description", ""),
        "nickName": row.get("nickName", ""),
        "alias": row.get("alias", ""),
        "labelIds": row.get("labelIds"),
        "labels": row.get("labels"),
        "pinned": bool(int(row.get("flag") or 0) & PINNED_FLAG) if "flag" in row else bool(row.get("pinned")),
        "muted": _row_muted(row),
        "flag": int(row.get("flag") or 0),
        "localType": int(row.get("localType") or 0),
        "isFriend": bool(row.get("isFriend")),
        "isGroup": bool(row.get("isGroup")),
        "addedAt": row.get("addedAt"),
        "addScene": row.get("addScene"),
        "phonesMasked": None if phones is None else [mask_phone(p) for p in phones],
        "phonesHash": None if phones is None else _sha256("\n".join(sorted(phones))),
        "b64": row.get("b64") or {},
    }


def _summary(state: dict | None):
    if state is None:
        return None
    return {key: state.get(key) for key in (
        "remark", "description", "nickName", "alias", "labels", "pinned", "muted",
        "localType", "flag", "isFriend")}


def diff_states(old: dict, new: dict) -> list:
    """old/new: username -> tracked_state.  -> list of change dicts."""
    out = []
    for user in sorted(set(old) | set(new)):
        before, after = old.get(user), new.get(user)
        was_friend = bool(before and before["isFriend"])
        is_friend = bool(after and after["isFriend"])
        group = bool((after or before)["isGroup"])
        if was_friend != is_friend:
            out.append({
                "username": user,
                "kind": "friend_added" if is_friend else "friend_removed",
                "field": None,
                "before": _summary(before), "after": _summary(after),
                "changedAt": after.get("addedAt") if is_friend and after else None,
            })
            continue
        if before is None or after is None:
            prefix = "group" if group else "contact"
            out.append({
                "username": user,
                "kind": f"{prefix}_added" if before is None else f"{prefix}_removed",
                "field": None,
                "before": _summary(before), "after": _summary(after), "changedAt": None,
            })
            continue
        for field in ("remark", "description", "nickName", "alias"):
            old_value = (before.get("b64") or {}).get(field) or before.get(field)
            new_value = (after.get("b64") or {}).get(field) or after.get(field)
            if old_value != new_value:
                out.append({"username": user, "kind": field, "field": field,
                            "before": before.get(field), "after": after.get(field), "changedAt": None})
        if before.get("labelIds") != after.get("labelIds"):
            out.append({"username": user, "kind": "labels", "field": "labels",
                        "before": {"ids": before.get("labelIds"), "names": before.get("labels")},
                        "after": {"ids": after.get("labelIds"), "names": after.get("labels")},
                        "changedAt": None})
        for field in ("pinned", "muted"):
            if before.get(field) != after.get(field):
                out.append({"username": user, "kind": field, "field": field,
                            "before": before.get(field), "after": after.get(field), "changedAt": None})
        if before.get("phonesHash") != after.get("phonesHash"):
            out.append({"username": user, "kind": "phones", "field": "phones",
                        "before": before.get("phonesMasked"), "after": after.get("phonesMasked"),
                        "changedAt": None})
        other_bits = (before["flag"] ^ after["flag"]) & ~(PINNED_FLAG | PERSON_MUTE_FLAG)
        if other_bits or before["localType"] != after["localType"]:
            out.append({"username": user, "kind": "flag", "field": "flag",
                        "before": {"flag": before["flag"], "localType": before["localType"]},
                        "after": {"flag": after["flag"], "localType": after["localType"]},
                        "changedBits": hex(other_bits), "changedAt": None})
    return out


def _normalize_diff(params: dict) -> dict:
    snapshot_id = str(params.get("snapshotId") or params.get("from") or "").strip()
    if not SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise ValueError("snapshotId must name a saved export (contacts-YYYYMMDDTHHMMSSZ-<hash12>)")
    users = params.get("usernames")
    if isinstance(users, str):
        users = [u for u in users.split(",") if u.strip()]
    if users is not None:
        if not isinstance(users, list) or len(users) > 5000:
            raise ValueError("usernames must be a list of at most 5000 ids")
        users = [_exact_id(u, "usernames") for u in users]
    return {"snapshotId": snapshot_id, "usernames": users}


def diff(db, payload: dict) -> dict:
    """GW8 helper: saved export -> current profile changes (no ledger write).

    With ``usernames`` the response also says whether the changed set equals
    that target set (DESIGN I4 step 7: changed set must equal the batch).
    """
    started = time.monotonic()
    p = _normalize_diff(payload or {})
    path = _exports_dir() / f"{p['snapshotId']}.json"
    if not path.exists():
        raise LookupError(f"snapshot {p['snapshotId']} is not saved on this gateway")
    saved = json.loads(path.read_text(encoding="utf-8"))
    rows, _ = contact_rows(db, scope=saved.get("scope") or "saved",
                           include_phones=bool(saved.get("phonesIncluded", True)))
    old = {row["username"]: tracked_state(row) for row in saved.get("data") or []}
    new = {row["username"]: tracked_state(row) for row in rows}
    changes = diff_states(old, new)
    changed = sorted({c["username"] for c in changes})
    result = {
        "snapshotId": p["snapshotId"],
        "snapshotAt": saved.get("generatedAt"),
        "snapshotHash": saved.get("snapshotHash"),
        "currentHash": snapshot_hash(rows),
        "data": changes,
        "count": len(changes),
        "changedUsers": changed,
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
    if p["usernames"] is not None:
        target = set(p["usernames"])
        result["target"] = {
            "equal": set(changed) == target,
            "unexpected": sorted(set(changed) - target),
            "missing": sorted(target - set(changed)),
        }
    return result


# --------------------------------------------------------------------------
# GW14 change ledger
# --------------------------------------------------------------------------

def _ledger():
    path = state_dir() / "ledger.sqlite3"
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          taken_at INTEGER NOT NULL,
          snapshot_hash TEXT NOT NULL,
          rows INTEGER NOT NULL,
          friends INTEGER NOT NULL,
          changes INTEGER NOT NULL,
          trigger TEXT,
          elapsed_ms INTEGER
        );
        CREATE TABLE IF NOT EXISTS current (
          username TEXT PRIMARY KEY,
          state_hash TEXT NOT NULL,
          state_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS changes (
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          snapshot_id INTEGER NOT NULL,
          detected_at INTEGER NOT NULL,
          username TEXT NOT NULL,
          kind TEXT NOT NULL,
          field TEXT,
          before_json TEXT,
          after_json TEXT,
          changed_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS changes_detected ON changes(detected_at);
        CREATE INDEX IF NOT EXISTS changes_user ON changes(username, seq);
        """
    )
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', ?)", (str(LEDGER_SCHEMA),))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('semanticsVersion', ?)",
                 (str(SEMANTICS_VERSION),))
    return conn


def _meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))


def _normalize_snapshot(params: dict) -> dict:
    trigger = str(params.get("trigger") or "manual")
    if trigger not in ("manual", "watcher", "changes"):
        raise ValueError("trigger must be manual, watcher or changes")
    return {"trigger": trigger, "force": _flag(params.get("force"), False)}


def take_snapshot(db, *, trigger: str = "manual", force: bool = False, now: int | None = None) -> dict:
    started = time.monotonic()
    now = int(now or time.time())
    rows, meta = contact_rows(db, scope="saved", include_phones=True)
    new = {row["username"]: tracked_state(row) for row in rows}
    digest = snapshot_hash(rows)
    conn = _ledger()
    try:
        with conn:
            old = {r["username"]: json.loads(r["state_json"]) for r in conn.execute(
                "SELECT username, state_json FROM current")}
            baseline = _meta(conn, "baseline_at") is None
            old_friends = sum(1 for s in old.values() if s.get("isFriend"))
            new_friends = meta["friends"]
            if (not baseline and not force and old_friends >= 50
                    and new_friends < old_friends * 0.9 and old_friends - new_friends > 20):
                _set_meta(conn, "last_error", f"{now} suspicious_shrink {old_friends}->{new_friends}")
                return {"ok": False, "error": "suspicious_shrink", "takenAt": now,
                        "friendsBefore": old_friends, "friendsAfter": new_friends,
                        "note": "contact.db read looks partial; nothing recorded (force=1 overrides)"}
            changes = [] if baseline else diff_states(old, new)
            snapshot_id = None
            if baseline or changes or _meta(conn, "last_hash") != digest:
                cur = conn.execute(
                    "INSERT INTO snapshots(taken_at, snapshot_hash, rows, friends, changes, trigger, elapsed_ms) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (now, digest, len(rows), new_friends, len(changes), trigger, 0))
                snapshot_id = cur.lastrowid
                for change in changes:
                    conn.execute(
                        "INSERT INTO changes(snapshot_id, detected_at, username, kind, field, before_json, "
                        "after_json, changed_at) VALUES(?,?,?,?,?,?,?,?)",
                        (snapshot_id, now, change["username"], change["kind"], change.get("field"),
                         json.dumps(change.get("before"), ensure_ascii=False),
                         json.dumps({"value": change.get("after"), "changedBits": change.get("changedBits")}
                                    if change["kind"] == "flag" else change.get("after"), ensure_ascii=False),
                         change.get("changedAt")))
                stored_hashes = {r[0]: r[1] for r in conn.execute("SELECT username, state_hash FROM current")}
                for user, state in new.items():
                    state_digest = _sha256(_canonical(state))
                    if stored_hashes.get(user) != state_digest:
                        conn.execute(
                            "INSERT INTO current(username, state_hash, state_json) VALUES(?,?,?) "
                            "ON CONFLICT(username) DO UPDATE SET state_hash=excluded.state_hash, "
                            "state_json=excluded.state_json",
                            (user, state_digest, json.dumps(state, ensure_ascii=False)))
                gone = [user for user in stored_hashes if user not in new]
                for start in range(0, len(gone), 500):
                    part = gone[start:start + 500]
                    conn.execute(f"DELETE FROM current WHERE username IN ({','.join('?' * len(part))})", part)
            if baseline:
                _set_meta(conn, "baseline_at", now)
            _set_meta(conn, "last_snapshot_at", now)
            _set_meta(conn, "last_hash", digest)
            _set_meta(conn, "last_friends", new_friends)
            conn.execute("DELETE FROM meta WHERE key='last_error'")
            conn.execute("DELETE FROM changes WHERE detected_at < ?", (now - RETENTION_DAYS * 86400,))
            elapsed = int((time.monotonic() - started) * 1000)
            if snapshot_id is not None:
                conn.execute("UPDATE snapshots SET elapsed_ms=? WHERE id=?", (elapsed, snapshot_id))
            last_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
    finally:
        conn.close()
    return {
        "ok": True, "takenAt": now, "baseline": baseline, "snapshotId": snapshot_id,
        "snapshotHash": digest, "rows": len(rows), "friends": meta["friends"],
        "changes": len(changes), "lastSeq": int(last_seq), "trigger": trigger,
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }


def snapshot(db, payload: dict) -> dict:
    """GW14: take one snapshot now and append detected changes to the ledger."""
    p = _normalize_snapshot(payload or {})
    return take_snapshot(db, trigger=p["trigger"], force=p["force"])


def _normalize_changes(params: dict) -> dict:
    refresh = str(params.get("refresh") or "auto").strip().casefold()
    if refresh in ("1", "true", "yes"):
        refresh = "always"
    elif refresh in ("0", "false", "no"):
        refresh = "never"
    if refresh not in ("auto", "always", "never"):
        raise ValueError("refresh must be auto, 1 or 0")
    kinds = params.get("kinds") or params.get("kind")
    if isinstance(kinds, str):
        kinds = [k.strip() for k in kinds.split(",") if k.strip()]
    allowed = {"friend_added", "friend_removed", "group_added", "group_removed", "contact_added",
               "contact_removed", "remark", "description", "nickName", "alias", "labels", "pinned",
               "muted", "phones", "flag"}
    if kinds:
        bad = [k for k in kinds if k not in allowed]
        if bad:
            raise ValueError(f"unknown kinds: {', '.join(bad)}")
    return {
        "afterSeq": _int(params.get("afterSeq"), 0, 0, 2**62, "afterSeq"),
        "since": _time_param(params.get("since"), "since"),
        "username": _exact_id(params.get("username"), "username", required=False),
        "kinds": kinds or None,
        "limit": _int(params.get("limit"), 500, 1, 5000, "limit"),
        "refresh": refresh,
        "maxAgeSeconds": _int(params.get("maxAgeSeconds"), 300, 0, 86400, "maxAgeSeconds"),
    }


def changes(db, payload: dict) -> dict:
    """GW14: change feed.  ``afterSeq`` (preferred) or ``since`` (unix/ISO).

    ``refresh=auto`` first takes a snapshot when the last one is older than
    ``maxAgeSeconds`` (default 300), so a change made on the phone shows up
    here within minutes even if the resident watcher is not running.
    """
    started = time.monotonic()
    p = _normalize_changes(payload or {})
    refreshed = None
    if p["refresh"] != "never":
        conn = _ledger()
        try:
            last = int(_meta(conn, "last_snapshot_at", 0) or 0)
        finally:
            conn.close()
        if p["refresh"] == "always" or int(time.time()) - last >= p["maxAgeSeconds"]:
            refreshed = take_snapshot(db, trigger="changes")
    conn = _ledger()
    try:
        where, args = ["seq > ?"], [p["afterSeq"]]
        if p["since"] is not None:
            where.append("detected_at > ?")
            args.append(p["since"])
        if p["username"]:
            where.append("username = ?")
            args.append(p["username"])
        if p["kinds"]:
            where.append(f"kind IN ({','.join('?' * len(p['kinds']))})")
            args.extend(p["kinds"])
        rows = conn.execute(
            "SELECT * FROM changes WHERE " + " AND ".join(where) + " ORDER BY seq LIMIT ?",
            (*args, p["limit"] + 1)).fetchall()
        more = len(rows) > p["limit"]
        rows = rows[:p["limit"]]
        names = {}
        wanted = sorted({r["username"] for r in rows})
        for start in range(0, len(wanted), 500):
            part = wanted[start:start + 500]
            for row in conn.execute("SELECT username, state_json FROM current WHERE username IN ("
                                    + ",".join("?" * len(part)) + ")", part):
                state = json.loads(row["state_json"])
                names[row["username"]] = state.get("remark") or state.get("nickName") or ""
        data = []
        for row in rows:
            after = json.loads(row["after_json"]) if row["after_json"] is not None else None
            item = {
                "seq": int(row["seq"]),
                "detectedAt": int(row["detected_at"]),
                "changedAt": row["changed_at"],
                "username": row["username"],
                "name": names.get(row["username"], ""),
                "kind": row["kind"],
                "field": row["field"],
                "before": json.loads(row["before_json"]) if row["before_json"] is not None else None,
                "after": after,
            }
            if row["kind"] == "flag" and isinstance(after, dict) and "value" in after:
                item["after"] = after["value"]
                item["changedBits"] = after.get("changedBits")
            data.append(item)
        baseline_at = _meta(conn, "baseline_at")
        last_at = _meta(conn, "last_snapshot_at")
        last_error = _meta(conn, "last_error")
        last_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
    finally:
        conn.close()
    result = {
        "data": data,
        "count": len(data),
        "hasMore": more,
        "nextAfterSeq": data[-1]["seq"] if data else p["afterSeq"],
        "lastSeq": int(last_seq),
        "baselineAt": int(baseline_at) if baseline_at else None,
        "lastSnapshotAt": int(last_at) if last_at else None,
        "complete": bool(baseline_at) and (p["since"] is None or p["since"] >= int(baseline_at)),
        "lastError": last_error,
        "refreshed": refreshed,
        "detectionNote": "changes are detected by snapshot diff; detectedAt is the snapshot time, "
                         "changedAt is only known for friend_added (contact.extra_buffer#41)",
        "elapsedMs": int((time.monotonic() - started) * 1000),
    }
    return result


# --------------------------------------------------------------------------
# GW18 origin
# --------------------------------------------------------------------------

def _event_kinds(text: str) -> list:
    return [kind for kind, pattern in ADD_EVENT_RES if pattern.search(text or "")]


def _clip(text: str) -> str:
    text = (text or "").strip()
    return text[:TEXT_LIMIT] + "…" if len(text) > TEXT_LIMIT else text


def _greeting_run(conn, table: str, self_id: int, marker_seq: int, marker_time: int) -> list:
    """Text messages of one sender right before a greeting notice.

    Walking back from the notice, other add notices are stepped over (the
    order differs between client versions), any other system message, a
    non-text message, a sender change or a 30-day gap ends the run.
    """
    reads = _reads()
    rows = conn.execute(
        f'SELECT local_type, real_sender_id, create_time, sort_seq, message_content FROM "{table}" '
        "WHERE sort_seq < ? ORDER BY sort_seq DESC LIMIT 16", (marker_seq,)).fetchall()
    run, sender = [], None
    for row in rows:
        base = int(row[0] or 0) & 0xFFFFFFFF
        if base in (10000, 10002):
            if not run and _event_kinds(reads.decode_text(row[4])):
                continue
            break
        if (base & 0xFFFF) != 1 or marker_time - int(row[2] or 0) > GREETING_MAX_AGE:
            break
        text = reads.decode_text(row[4])
        if AUTO_ACCEPT_RE.search(text):
            break
        who = int(row[1] or 0)
        if sender is None:
            sender = who
        elif who != sender:
            break
        run.append({"time": int(row[2] or 0), "fromSelf": who == self_id, "text": _clip(text)})
        if len(run) >= GREETING_MAX_MESSAGES:
            break
    run.reverse()
    return run


def _auto_accept(conn, table: str, self_id: int, marker_seq: int, marker_time: int):
    """The acceptor's automatic first message right after a greeting notice."""
    reads = _reads()
    for row in conn.execute(
        f'SELECT local_type, real_sender_id, create_time, message_content FROM "{table}" '
        "WHERE sort_seq > ? ORDER BY sort_seq LIMIT 6", (marker_seq,)
    ):
        if int(row[2] or 0) - marker_time > AUTO_ACCEPT_WINDOW:
            break
        if (int(row[0] or 0) & 0xFFFF) != 1:
            continue
        text = reads.decode_text(row[3])
        if AUTO_ACCEPT_RE.search(text):
            return {"time": int(row[2] or 0), "fromSelf": int(row[1] or 0) == self_id,
                    "text": _clip(text)}
    return None


def _group_by_name(profile, name: str):
    matches = []
    for room in profile.rooms:
        record = profile.contacts.get(room) or {}
        if name in (str(record.get("remark") or ""), str(record.get("nick_name") or "")):
            matches.append(room)
    if not matches:
        for user, record in profile.contacts.items():
            if user.endswith("@chatroom") and user not in profile.rooms and name in (
                    str(record.get("remark") or ""), str(record.get("nick_name") or "")):
                matches.append(user)
    return sorted(set(matches))


def _origin_for(profile, shards, groups, user: str) -> dict:
    reads = _reads()
    record = profile.contacts.get(user)
    if record is None:
        raise LookupError(f"{user} is not in the local contact table")
    extra = decode_extra(record.get("extra_buffer"), profile.labels, _is_person(user))
    added_at = extra["addedAt"]
    events = []
    greeting = []
    markers = []
    for rel, conn, self_id, table in shards.holding(user):
        for row in conn.execute(
            f'SELECT sort_seq, create_time, message_content FROM "{table}" '
            "WHERE local_type=10000 ORDER BY sort_seq"
        ):
            text = reads.decode_text(row[2])
            kinds = _event_kinds(text)
            if not kinds:
                continue
            event = {"time": int(row[1] or 0), "kinds": kinds,
                     "text": re.sub(r"<[^>]{1,200}>", "", text).strip()[:120]}
            events.append(event)
            if "greeting_marker" in kinds:
                markers.append((event, conn, table, self_id, int(row[0] or 0)))
    events.sort(key=lambda e: e["time"])

    def distance(event):
        return abs(event["time"] - added_at) if added_at else -event["time"]

    anchor = min(events, key=distance) if events else None
    accepted = None
    for event, conn, table, self_id, seq in sorted(markers, key=lambda m: distance(m[0])):
        if not greeting:
            greeting = _greeting_run(conn, table, self_id, seq, event["time"])
        if accepted is None:
            accepted = _auto_accept(conn, table, self_id, seq, event["time"])
        if greeting and accepted:
            break
    # Who sent the request.  Each source is direct evidence; if two of them
    # disagree the answer is null rather than a pick.
    votes = []
    if any("peer_accepted_my_request" in e["kinds"] for e in events
           if not added_at or abs(e["time"] - added_at) <= 86400):
        votes.append(("self", "system:peer_accepted_my_request"))
    if accepted:
        votes.append(("peer" if accepted["fromSelf"] else "self", "auto-accept-message"))
    if greeting:
        votes.append(("self" if greeting[0]["fromSelf"] else "peer", "greeting-sender"))
    initiator, initiator_source = None, None
    if votes and len({vote for vote, _ in votes}) == 1:
        initiator = votes[0][0]
        initiator_source = "+".join(source for _, source in votes)
    source_group = None
    for message in greeting:
        for pattern in GROUP_GREETING_RES:
            match = pattern.search(message["text"])
            if match:
                name = match.group(1).strip()
                rooms = _group_by_name(profile, name)
                source_group = {
                    "name": name,
                    "chatId": rooms[0] if len(rooms) == 1 else None,
                    "matches": len(rooms),
                    "source": "verify-message",
                }
                break
        if source_group:
            break
    common, common_count = groups.common(user, 0) if groups else ([], 0)
    scene = scene_info(extra["scene"])
    evidence = []
    if added_at:
        evidence.append("contact.extra_buffer#41")
    if scene:
        evidence.append("contact.extra_buffer#8")
    if events:
        evidence.append("system-messages")
    if greeting:
        evidence.append("greeting-messages")
    if accepted:
        evidence.append("auto-accept-message")
    return {
        "username": user,
        "name": profile.contact_name(user) or user,
        "isFriend": profile.is_friend(user),
        "addedAt": added_at,
        "addedAtSource": "contact.extra_buffer#41" if added_at else None,
        "addEventAt": anchor["time"] if anchor else None,
        "addedAtConsistent": (abs(anchor["time"] - added_at) <= 120) if (anchor and added_at) else None,
        "scene": scene,
        "initiator": initiator,
        "initiatorSource": initiator_source,
        "initiatorConflict": len({vote for vote, _ in votes}) > 1,
        "verifyMessage": "\n".join(m["text"] for m in greeting) if greeting else None,
        "verifyMessages": greeting,
        "sourceGroup": source_group,
        "commonGroupCount": common_count,
        "events": events[-ORIGIN_EVENT_LIMIT:],
        "evidence": evidence,
    }


def _normalize_origin(params: dict) -> dict:
    return {"username": _exact_id(params.get("username"), "username")}


def origin(db, payload: dict) -> dict:
    """GW18: add time, scene, source group and verify message of one contact."""
    started = time.monotonic()
    p = _normalize_origin(payload or {})
    reads = _reads()
    profile = reads.Profile(db)
    if p["username"] not in profile.contacts:
        raise LookupError(f"{p['username']} is not in the local contact table")
    with reads.Shards(db, profile.me) as shards:
        result = _origin_for(profile, shards, _Groups(profile), p["username"])
    result["elapsedMs"] = int((time.monotonic() - started) * 1000)
    return result


def _normalize_origins(params: dict) -> dict:
    users = params.get("usernames")
    if isinstance(users, str):
        users = [u for u in users.split(",") if u.strip()]
    if users:
        if len(users) > 500:
            raise ValueError("at most 500 usernames")
        users = [_exact_id(u, "usernames") for u in users]
    return {
        "usernames": users or None,
        "addedSince": _time_param(params.get("addedSince"), "addedSince"),
        "limit": _int(params.get("limit"), 100, 1, 1000, "limit"),
    }


def origins(db, payload: dict) -> dict:
    """GW18 batch: origins of the newest friends (``addedSince``) or a list."""
    started = time.monotonic()
    p = _normalize_origins(payload or {})
    reads = _reads()
    profile = reads.Profile(db)
    if p["usernames"]:
        users = [u for u in p["usernames"] if u in profile.contacts]
        missing = [u for u in p["usernames"] if u not in profile.contacts]
    else:
        missing = []
        dated = []
        for user, record in profile.contacts.items():
            if not profile.is_friend(user):
                continue
            added = decode_extra(record.get("extra_buffer"), profile.labels)["addedAt"] or 0
            if p["addedSince"] is None or added >= p["addedSince"]:
                dated.append((-added, user))
        dated.sort()
        users = [user for _, user in dated]
    total = len(users)
    users = users[:p["limit"]]
    groups = _Groups(profile)
    with reads.Shards(db, profile.me) as shards:
        data = [_origin_for(profile, shards, groups, user) for user in users]
    summary = {
        "withAddedAt": sum(1 for d in data if d["addedAt"]),
        "addedAtConsistent": sum(1 for d in data if d["addedAtConsistent"]),
        "withScene": sum(1 for d in data if d["scene"]),
        "sceneLabeled": sum(1 for d in data if d["scene"] and d["scene"]["label"]),
        "withInitiator": sum(1 for d in data if d["initiator"]),
        "withVerifyMessage": sum(1 for d in data if d["verifyMessage"]),
        "withSourceGroup": sum(1 for d in data if d["sourceGroup"]),
        "sourceGroupResolved": sum(1 for d in data if d["sourceGroup"] and d["sourceGroup"]["chatId"]),
        "scenes": {},
    }
    for item in data:
        key = str(item["scene"]["code"]) if item["scene"] else "null"
        summary["scenes"][key] = summary["scenes"].get(key, 0) + 1
    return {"data": data, "count": len(data), "total": total, "missing": missing,
            "summary": summary, "elapsedMs": int((time.monotonic() - started) * 1000)}


# --------------------------------------------------------------------------
# HTTP parameter validation shared by gateway and worker
# --------------------------------------------------------------------------

_NORMALIZERS = {
    "agentx_people_page": _normalize_people,
    "agentx_contacts_export": _normalize_export,
    "agentx_contacts_diff": _normalize_diff,
    "agentx_contacts_snapshot": _normalize_snapshot,
    "agentx_contacts_changes": _normalize_changes,
    "agentx_contacts_origin": _normalize_origin,
    "agentx_contacts_origins": _normalize_origins,
}


def normalize(operation: str, params: dict) -> dict:
    """Validate HTTP query/body values for ``operation``; ValueError -> 400.

    Returns the payload to pass to the worker (the worker normalizes again,
    so passing the raw query dict is also safe).
    """
    if operation not in _NORMALIZERS:
        raise ValueError(f"unknown agentx_contacts operation {operation!r}")
    return _NORMALIZERS[operation](dict(params or {}))


def run(db, operation: str, payload: dict):
    """bridge_worker.execute() hook: ``return agentx_contacts.run(db, op, payload)``."""
    return globals()[OPERATIONS[operation]](db, payload or {})


# --------------------------------------------------------------------------
# resident part (gateway process)
# --------------------------------------------------------------------------

class ContactsWatcher:
    """Periodic GW14 snapshots from inside the resident gateway.

    Wiring (gateway.py, GatewayState)::

        import agentx_contacts
        self.contacts_watcher = agentx_contacts.ContactsWatcher(
            run_worker=self._worker,             # (operation, payload, timeout) -> data
            config=self.config,                  # reads contactsSnapshot* keys
            is_busy=lambda: (self.send_in_progress.is_set() or self.group_in_progress.is_set()
                             or self.agentx_in_progress.is_set() or self.worker_lock.locked()),
            is_ready=lambda: self.phase in ("connected", "profile_cached"),
            log=LOG,
        )
        # in initialize_async():   self.contacts_watcher.start()
        # on shutdown:             self.contacts_watcher.stop()
        # in status():             "contactsWatcher": self.contacts_watcher.status()

    Config keys: ``contactsSnapshotEnabled`` (default true),
    ``contactsSnapshotIntervalSeconds`` (default 300, clamped 60..3600),
    ``contactsSnapshotBusyRetrySeconds`` (default 20).
    The thread never blocks a send: it skips while the bridge is busy and
    retries after the busy delay; failures back off up to the interval.
    """

    OPERATION = "agentx_contacts_snapshot"

    def __init__(self, run_worker, config: dict | None = None, *, is_busy=None, is_ready=None,
                 log=None, archive=None, clock=time.monotonic, wall=time.time):
        config = config or {}
        self.run_worker = run_worker
        self.archive = archive  # accepted for symmetry with other hooks; unused
        self.enabled = bool(config.get("contactsSnapshotEnabled", True))
        self.interval = min(3600, max(60, int(config.get("contactsSnapshotIntervalSeconds", 300) or 300)))
        self.busy_retry = min(300, max(5, int(config.get("contactsSnapshotBusyRetrySeconds", 20) or 20)))
        self.is_busy = is_busy or (lambda: False)
        self.is_ready = is_ready or (lambda: True)
        self.log = log
        self.clock = clock
        self.wall = wall
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self.next_due = 0.0
        self.failures = 0
        self.last_ok_at = None
        self.last_attempt_at = None
        self.last_error = None
        self.last_result = None
        self.skipped_busy = 0
        self.started_wall = None

    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return False
        self._stop.clear()
        self.started_wall = self.wall()
        self.next_due = self.clock() + 30  # let the gateway settle after start
        self._thread = threading.Thread(target=self._loop, name="AgentxContactsWatcher", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout)
        self._thread = None

    def _loop(self):
        while not self._stop.is_set():
            wait = self.next_due - self.clock()
            if wait > 0:
                self._stop.wait(min(wait, 5.0))
                continue
            self.tick()

    def tick(self) -> str:
        """One attempt; returns ok | busy | not_ready | error | shrink."""
        with self._lock:
            now = self.clock()
            if not self.is_ready():
                self.next_due = now + self.busy_retry
                return "not_ready"
            if self.is_busy() and not self.overdue():
                self.skipped_busy += 1
                self.next_due = now + self.busy_retry
                return "busy"
            self.last_attempt_at = int(self.wall())
            try:
                result = self.run_worker(self.OPERATION, {"trigger": "watcher"}, TIMEOUTS[self.OPERATION])
            except Exception as exc:  # BridgeWorkerError, timeouts, lock waits
                self.failures += 1
                self.last_error = f"{type(exc).__name__}: {exc}"[:500]
                self.next_due = now + min(self.interval, 30 * (2 ** min(self.failures - 1, 5)))
                if self.log:
                    self.log.warning("contacts snapshot failed (%s): %s", self.failures, self.last_error)
                return "error"
            self.last_result = {k: (result or {}).get(k) for k in (
                "ok", "takenAt", "baseline", "rows", "friends", "changes", "lastSeq", "elapsedMs", "error")}
            if result and result.get("ok") is False:
                self.failures += 1
                self.last_error = str(result.get("error"))
                self.next_due = now + self.interval
                return "shrink"
            self.failures = 0
            self.last_error = None
            self.last_ok_at = int(self.wall())
            self.next_due = now + self.interval
            if self.log and result and result.get("changes"):
                self.log.info("contacts snapshot: %s change(s), lastSeq=%s",
                              result.get("changes"), result.get("lastSeq"))
            return "ok"

    def overdue(self) -> bool:
        """No good snapshot for 2x the interval: stop yielding to busy bridges (GW14 fix)."""
        reference = self.last_ok_at if self.last_ok_at is not None else self.started_wall
        return reference is not None and self.wall() - reference > 2 * self.interval

    def status(self) -> dict:
        last = self.last_ok_at if self.last_ok_at is not None else None
        return {
            "enabled": self.enabled,
            "running": bool(self._thread and self._thread.is_alive()),
            "stale": self.overdue(),
            "lastOkAgeSeconds": None if last is None else max(0, int(self.wall() - last)),
            "semanticsVersion": SEMANTICS_VERSION,
            "intervalSeconds": self.interval,
            "lastOkAt": self.last_ok_at,
            "lastAttemptAt": self.last_attempt_at,
            "lastError": self.last_error,
            "consecutiveFailures": self.failures,
            "skippedBusy": self.skipped_busy,
            "nextDueInSeconds": max(0, int(self.next_due - self.clock())) if self._thread else None,
            "lastResult": self.last_result,
        }
