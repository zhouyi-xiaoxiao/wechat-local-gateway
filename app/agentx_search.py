"""GW15 full-text message search over every message shard (wechat-agent wave 2, 2026-10-27).

An incremental SQLite FTS5 *trigram* index of every row in every
``message\\message_N.db`` shard, kept in ``<home>\\state\\agentx-search.sqlite3``
(``<home>`` = ``WECHAT_GATEWAY_HOME`` or the gateway folder, same rule as
``bridge_worker``).  The index holds every message row's metadata (chat,
shard, local_id, sort_seq, time, type, sender, fromSelf) plus the searchable
text of the rows that have any, so a query - including its 2 messages of
context before/after - never touches the encrypted profile.

Bridge operations (plain functions, ``(db, payload)``, run by
``bridge_worker.execute``; ``db`` is ``bridge_worker.database()``):

* ``index_step(db, payload)``  -> op ``agentx_search_index``.  One bounded
  slice of index work (``budgetSeconds``, default 8, max 60): first the
  contact/name cache, then every shard whose source file changed since its
  last complete pass, table by table, new rows by ``local_id``.  Detects
  deleted rows (count mismatch -> that table is re-indexed) and edits/recalls
  of the last 15 minutes in the shard Weixin currently writes to.  Resumable:
  progress is committed per batch, so a killed worker loses at most a batch.
  ``{"rebuild": true}`` drops the index and starts over.
* ``search(db, payload)``      -> op ``agentx_search``.  Index ready -> indexed
  query; otherwise the pre-existing ``bridge_worker.search_messages`` scan
  (30-day default window, at most 366 days) with ``complete:false``.
* ``status(db, payload)``      -> op ``agentx_search_status`` (db unused).

Functions that need no ``db`` (safe inside the resident gateway process,
stdlib only): ``query(payload, path=None)``, ``index_status(path=None)``.

Gateway hook: ``SearchIndexer(archive, config, run_worker=state._worker,
is_busy=..., is_connected=...)`` with ``start()`` / ``stop()``.  A daemon
thread calls the ``agentx_search_index`` worker op: back to back (with a short
pause) until the first build is complete, then every ``intervalSeconds``
(default 30) so new messages are searchable within 2 minutes (measured
2026-10-27: 5-52 s at a 60 s interval; 172-177 s only while another process
held the bridge lock for ~2 minutes).  It skips a
round while a send / group / UI write is in progress.  ``SearchIndexer.search``
answers from the index in-process (no worker, no bridge lock) and falls back
to the worker op while the index is not ready.

Query payload (all optional, at least one of q / sender / chatId / types):
``q`` (whitespace-separated terms, all must occur; "double quotes" keep a
phrase; case-insensitive substring), ``chatId`` (comma list), ``sender``
(comma list of wxids or exact remark/nickname/alias; ``self`` = my messages),
``fromSelf`` (0/1), ``since``/``until`` (epoch seconds, ``after``/``before``
are accepted aliases; ``days=N`` = since now-N days), ``types`` (comma list
of numeric base types or text,image,voice,video,emoji,location,call,system,
namecard,app,file,link,quote,transfer,redpacket,record,miniprogram,channels,
pat,notice), ``limit`` (default 50, max 200), ``offset`` (max 10000),
``context`` (rows before/after each hit, default 2, max 5), ``budgetMs``
(default 2500, max 20000).

Terms of three or more characters go through the trigram index.  Trigrams
cannot match one- or two-character terms, so those are checked with LIKE:
on the FTS candidates when the query also has a long term, otherwise as one
sequential scan of the compact text table (about 1M rows, measured ~1 s on
the live profile 2026-10-27).
"""

from __future__ import annotations

import hashlib
import heapq
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

SCHEMA_VERSION = "1"
INDEX_FILENAME = "agentx-search.sqlite3"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
MAX_DECODED_BYTES = 256 * 1024
MAX_INDEXED_CHARS = 20000
SNIPPET_CHARS = 4000
DISPLAY_CHARS = 300
BATCH_ROWS = 2000
HOT_WINDOW_SECONDS = 900
HOT_ROWS = 200
CONTACT_REFRESH_MIN_SECONDS = 600
STALE_AFTER_SECONDS = 600
DEFAULT_STEP_BUDGET = 8.0
DEFAULT_QUERY_BUDGET_MS = 2500
MAX_TERMS = 8
MAX_TERM_CHARS = 100
SELF_FALLBACK = "wxid_owner0000001"
USERNAME_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
TABLE_RE = re.compile(r"Msg_[0-9a-f]{32}")
GROUP_PREFIX_RE = re.compile(r"^([A-Za-z0-9_@.\-]{2,80}):\n")
TITLE_RE = re.compile(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.S)
DES_RE = re.compile(r"<des>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</des>", re.S)
APPTYPE_RE = re.compile(r"<type>\s*(\d+)\s*</type>")
REFER_RE = re.compile(r"<refermsg>(.*?)</refermsg>", re.S)
REFER_CONTENT_RE = re.compile(r"<content>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</content>", re.S)
DATADESC_RE = re.compile(r"<datadesc>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</datadesc>", re.S)
RECORDITEM_RE = re.compile(r"<recorditem>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</recorditem>", re.S)
ATTR_RE = {
    name: re.compile(name + r'\s*=\s*"([^"]{0,500})"')
    for name in ("label", "poiname", "nickname")
}
TAG_RE = re.compile(r"<[^>]{0,400}>")

TYPE_NAMES = {
    1: "文本", 3: "图片", 34: "语音", 42: "名片", 43: "视频", 47: "动画表情",
    48: "位置", 49: "文件/链接/卡片", 50: "通话", 10000: "系统消息", 10002: "系统消息",
}
TYPE_LABELS = {
    3: "图片", 34: "语音", 42: "名片", 43: "视频", 47: "表情", 48: "位置",
    50: "通话", 66: "企业微信名片",
}
APP_LABELS = {
    2000: "转账", 2001: "红包", 6: "文件", 5: "链接", 19: "聊天记录", 33: "小程序",
    36: "小程序", 51: "视频号", 57: "引用", 4: "链接", 3: "音乐", 8: "表情",
    53: "接龙", 62: "拍一拍", 74: "文件", 87: "群公告",
}
BASE_KINDS = {
    1: "text", 3: "image", 34: "voice", 42: "namecard", 43: "video", 47: "emoji",
    48: "location", 50: "call", 10000: "system", 10002: "system",
}
APP_KINDS = {
    6: "file", 74: "file", 5: "link", 4: "link", 57: "quote", 2000: "transfer",
    2001: "redpacket", 19: "record", 33: "miniprogram", 36: "miniprogram",
    51: "channels", 62: "pat", 87: "notice",
}
TYPE_FILTERS = {
    "text": ("base", (1,)), "image": ("base", (3,)), "voice": ("base", (34,)),
    "namecard": ("base", (42,)), "video": ("base", (43,)), "emoji": ("base", (47,)),
    "location": ("base", (48,)), "call": ("base", (50,)), "system": ("base", (10000, 10002)),
    "app": ("base", (49,)), "card": ("base", (49,)),
    "file": ("app", (6, 74)), "link": ("app", (4, 5)), "quote": ("app", (57,)),
    "transfer": ("app", (2000,)), "redpacket": ("app", (2001,)), "record": ("app", (19,)),
    "miniprogram": ("app", (33, 36)), "channels": ("app", (51,)), "pat": ("app", (62,)),
    "notice": ("app", (87,)),
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS chats(tid INTEGER PRIMARY KEY, tbl TEXT NOT NULL UNIQUE, chat TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chats_chat ON chats(chat);
CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS msg(
  id INTEGER PRIMARY KEY,
  tid INTEGER NOT NULL,
  shard INTEGER NOT NULL,
  local_id INTEGER NOT NULL,
  sort_seq INTEGER NOT NULL,
  create_time INTEGER NOT NULL,
  ltype INTEGER NOT NULL,
  subtype INTEGER NOT NULL,
  sender INTEGER NOT NULL,
  from_self INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS msg_src ON msg(tid, shard, local_id);
CREATE INDEX IF NOT EXISTS msg_seq ON msg(tid, sort_seq);
CREATE INDEX IF NOT EXISTS msg_sender ON msg(sender, create_time);
CREATE TABLE IF NOT EXISTS txt(id INTEGER PRIMARY KEY, text TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  text, content='txt', content_rowid='id', tokenize='trigram'
);
CREATE TABLE IF NOT EXISTS shard_state(
  shard INTEGER PRIMARY KEY, rel TEXT, sig TEXT, synced INTEGER NOT NULL DEFAULT 0,
  synced_at REAL, tables INTEGER
);
CREATE TABLE IF NOT EXISTS table_state(
  shard INTEGER NOT NULL, tid INTEGER NOT NULL, max_local_id INTEGER NOT NULL,
  n INTEGER NOT NULL, PRIMARY KEY(shard, tid)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS contact(
  username TEXT PRIMARY KEY, remark TEXT, nick TEXT, alias TEXT, local_type INTEGER,
  chat_name TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS room_nick(
  room TEXT NOT NULL, username TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(room, username)
) WITHOUT ROWID;
"""


# --------------------------------------------------------------------------
# paths and small helpers
# --------------------------------------------------------------------------

def runtime_home() -> Path:
    """Same rule as bridge_worker / gateway: WECHAT_GATEWAY_HOME or the gateway folder."""
    return Path(os.environ.get("WECHAT_GATEWAY_HOME", Path(__file__).resolve().parent.parent)).resolve()


def index_path(state_dir=None) -> Path:
    base = Path(state_dir).resolve() if state_dir else runtime_home() / "state"
    return base / INDEX_FILENAME


def table_name(user: str) -> str:
    return "Msg_" + hashlib.md5(user.encode("utf-8"), usedforsecurity=False).hexdigest()


def is_group(user: str) -> bool:
    return str(user or "").endswith("@chatroom")


def shard_number(rel: str) -> int:
    match = re.search(r"message_(\d+)\.db$", str(rel).replace("\\", "/"))
    if not match:
        raise ValueError(f"not a message shard: {rel!r}")
    return int(match.group(1))


def _flag(value, name: str):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be 0 or 1")


def _first(payload: dict, *keys):
    """First non-empty value among aliases (gateway passes absent params as None)."""
    for key in keys:
        value = payload.get(key)
        if value is not None and value != "":
            return value
    return None


def _int(value, name: str, default, low, high):
    if value is None or value == "":
        return default
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if result < low or result > high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return result


def decode_text(value, limit: int = MAX_DECODED_BYTES) -> str:
    """TEXT/BLOB column -> str, including Zstandard frames, bounded."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.rstrip("\x00")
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
    return raw[:limit].decode("utf-8", "replace").rstrip("\x00")


def self_username(db) -> str:
    try:
        value = str(getattr(db, "wxid", "") or "")
    except Exception:
        value = ""
    return value if value and USERNAME_RE.fullmatch(value) else SELF_FALLBACK


# --------------------------------------------------------------------------
# text extraction (also the definition used by the brute-force recall check)
# --------------------------------------------------------------------------

def _clean(value: str) -> str:
    return html.unescape(value or "").strip()


def extract(local_type: int, content: str, group: bool) -> tuple:
    """(group sender prefix or '', searchable text, appmsg subtype) of one row.

    Text messages index their body; appmsg (49) index title, description,
    a quoted text message and the item texts of a merged chat record;
    location / name card / system notices index their human-readable parts;
    images, voice, video, emoji and calls have no text ('').
    """
    base = int(local_type or 0) & 0xFFFFFFFF
    low = base & 0xFFFF
    body = content or ""
    prefix = ""
    if group:
        match = GROUP_PREFIX_RE.match(body)
        if match:
            prefix = match.group(1)
            body = body[match.end():]
    subtype = 0
    text = ""
    if low == 1:
        text = body
    elif low == 49:
        subtype = (int(local_type or 0) >> 32) & 0xFFFFFFFF
        if not subtype:
            match = APPTYPE_RE.search(body)
            subtype = int(match.group(1)) if match else 0
        outer = REFER_RE.sub("", body)
        parts = []
        title = TITLE_RE.search(outer)
        if title:
            parts.append(_clean(title.group(1)))
        des = DES_RE.search(outer)
        if des:
            parts.append(_clean(des.group(1)))
        refer = REFER_RE.search(body)
        if refer:
            ref_type = APPTYPE_RE.search(refer.group(1))
            ref_content = REFER_CONTENT_RE.search(refer.group(1))
            if ref_content and (not ref_type or ref_type.group(1) == "1"):
                quoted = _clean(ref_content.group(1))
                quoted_prefix = GROUP_PREFIX_RE.match(quoted)
                if quoted_prefix:
                    quoted = quoted[quoted_prefix.end():]
                parts.append(quoted)
        if subtype == 19:
            record = RECORDITEM_RE.search(outer)
            if record:
                inner = html.unescape(record.group(1))
                parts.extend(_clean(item) for item in DATADESC_RE.findall(inner))
        text = "\n".join(part for part in parts if part)
    elif low == 10000:
        text = TAG_RE.sub("", body)
    elif low == 48:
        text = " ".join(
            _clean(m.group(1)) for key in ("poiname", "label")
            for m in [ATTR_RE[key].search(body)] if m
        )
    elif low == 42:
        match = ATTR_RE["nickname"].search(body)
        text = _clean(match.group(1)) if match else ""
    text = text.replace("\x00", "").strip()
    if len(text) > MAX_INDEXED_CHARS:
        text = text[:MAX_INDEXED_CHARS]
    return prefix, text, subtype


def kind_of(ltype: int, subtype: int) -> str:
    low = int(ltype or 0) & 0xFFFF
    if low == 49:
        return APP_KINDS.get(int(subtype or 0), "app")
    return BASE_KINDS.get(low, "other")


def display_text(ltype: int, subtype: int, text: str) -> str:
    low = int(ltype or 0) & 0xFFFF
    text = text or ""
    if low in (1, 10000, 10002):
        shown = text
    elif low == 49:
        first = text.split("\n", 1)[0]
        if int(subtype or 0) == 57:
            shown = first or "[引用]"
        else:
            shown = f"[{APP_LABELS.get(int(subtype or 0), '卡片')}] {first}".strip()
    else:
        label = TYPE_LABELS.get(low, "消息")
        shown = f"[{label}] {text}".strip() if text else f"[{label}]"
    shown = shown.strip()
    if len(shown) > DISPLAY_CHARS:
        shown = shown[:DISPLAY_CHARS] + "…"
    return shown


def type_name(ltype: int) -> str:
    low = int(ltype or 0) & 0xFFFF
    return TYPE_NAMES.get(int(ltype or 0), TYPE_NAMES.get(low, f"type:{int(ltype or 0)}"))


# --------------------------------------------------------------------------
# index store
# --------------------------------------------------------------------------

def _connect(path: Path, *, write: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    if write:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-65536")
    else:
        conn.execute("PRAGMA query_only=1")
        conn.execute("PRAGMA cache_size=-32768")
    conn.execute("PRAGMA temp_store=MEMORY")
    try:
        conn.execute("PRAGMA mmap_size=536870912")
    except sqlite3.DatabaseError:
        pass
    return conn


def _remove_index(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(str(path) + suffix)
        except FileNotFoundError:
            pass


def _meta(conn) -> dict:
    try:
        return {k: v for k, v in conn.execute("SELECT k, v FROM meta")}
    except sqlite3.DatabaseError:
        return {}


def _set_meta(conn, **values) -> None:
    conn.executemany(
        "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        [(k, None if v is None else str(v)) for k, v in values.items()],
    )


def open_index(path: Path | None = None, *, rebuild: bool = False) -> sqlite3.Connection:
    """Open (creating or rebuilding when needed) the index for writing."""
    path = Path(path or index_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    if rebuild:
        _remove_index(path)
    for attempt in range(2):
        try:
            conn = _connect(path, write=True)
            meta = _meta(conn)
            if meta and meta.get("schema") != SCHEMA_VERSION:
                conn.close()
                _remove_index(path)
                continue
            conn.executescript(SCHEMA_SQL)
            if not meta:
                with conn:
                    _set_meta(conn, schema=SCHEMA_VERSION, created_at=time.time(),
                              build_complete=0, build_work_seconds=0)
            return conn
        except sqlite3.DatabaseError:
            if attempt:
                raise
            try:
                conn.close()
            except Exception:
                pass
            broken = Path(str(path) + f".corrupt-{int(time.time())}")
            try:
                os.replace(path, broken)
            except OSError:
                _remove_index(path)
            for suffix in ("-wal", "-shm"):
                try:
                    os.remove(str(path) + suffix)
                except FileNotFoundError:
                    pass
    raise RuntimeError("search index could not be opened")


class _Ids:
    """chat table -> tid and username -> uid caches backed by the index."""

    def __init__(self, conn):
        self.conn = conn
        self.tids = {tbl: (tid, chat) for tid, tbl, chat in conn.execute("SELECT tid, tbl, chat FROM chats")}
        self.uids = {name: uid for uid, name in conn.execute("SELECT uid, username FROM users")}

    def tid(self, tbl: str, chat: str) -> int:
        known = self.tids.get(tbl)
        if known:
            if known[1] != chat and not chat.startswith("Msg_") and known[1].startswith("Msg_"):
                self.conn.execute("UPDATE chats SET chat=? WHERE tid=?", (chat, known[0]))
                self.tids[tbl] = (known[0], chat)
            return known[0]
        cur = self.conn.execute("INSERT INTO chats(tbl, chat) VALUES(?, ?)", (tbl, chat))
        self.tids[tbl] = (cur.lastrowid, chat)
        return cur.lastrowid

    def uid(self, username: str) -> int:
        username = username or ""
        known = self.uids.get(username)
        if known is not None:
            return known
        cur = self.conn.execute("INSERT INTO users(username) VALUES(?)", (username,))
        self.uids[username] = cur.lastrowid
        return cur.lastrowid


# --------------------------------------------------------------------------
# profile access helpers (decrypted copies via the WeChatDB object)
# --------------------------------------------------------------------------

def _profile_rel(db, basename: str):
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    for rel, path, _ in getattr(db, "_db_files", []):
        if os.path.basename(path) == basename and rel not in unkeyed:
            return rel
    return None


def _source_path(db, rel: str):
    try:
        return db._db_path(rel)
    except Exception:
        for item_rel, path, _ in getattr(db, "_db_files", []):
            if item_rel == rel:
                return path
    return None


def source_signature(db, rel: str) -> str:
    """mtime/size of the encrypted source and its WAL (the change signal)."""
    path = _source_path(db, rel)
    parts = []
    for candidate in (path, (path + "-wal") if path else None):
        try:
            stat = os.stat(candidate) if candidate else None
        except OSError:
            stat = None
        parts.append(f"{stat.st_mtime_ns}:{stat.st_size}" if stat else "-")
    return "|".join(parts)


def _name2id(conn) -> dict:
    try:
        return {int(rowid): str(name or "") for rowid, name in conn.execute("SELECT rowid, user_name FROM Name2Id")}
    except sqlite3.DatabaseError:
        return {}


def _write_shard(db, rels) -> str | None:
    best = None
    for rel in rels:
        conn = db._open(rel)
        try:
            row = conn.execute("SELECT timestamp FROM TimeStamp LIMIT 1").fetchone()
        except Exception:
            row = None
        finally:
            conn.close()
        if not row or row[0] is None:
            return None
        if best is None or int(row[0]) > best[1]:
            best = (rel, int(row[0]))
    return best[0] if best else None


def _refresh_contacts(db, conn) -> int:
    """Copy names (remark, nickname, alias, group nicknames) into the index."""
    rel = _profile_rel(db, "contact.db")
    if rel is None:
        return 0
    source = db._open(rel)
    try:
        columns = {row[1] for row in source.execute("PRAGMA table_info(contact)")}
        wanted = [c for c in ("id", "username", "remark", "nick_name", "alias", "local_type") if c in columns]
        records = {}
        by_id = {}
        for row in source.execute("SELECT " + ", ".join(wanted) + " FROM contact"):
            item = dict(zip(wanted, tuple(row)))
            user = str(item.get("username") or "")
            if not user:
                continue
            records[user] = item
            if item.get("id") is not None:
                by_id[int(item["id"])] = user
        rooms = {}
        try:
            for row in source.execute("SELECT id, username, ext_buffer FROM chat_room"):
                rooms[str(row[1])] = {"id": int(row[0]), "ext": row[2], "members": []}
            members = {}
            for room_id, member_id in source.execute("SELECT room_id, member_id FROM chatroom_member"):
                members.setdefault(int(room_id), []).append(int(member_id))
            for info in rooms.values():
                info["members"] = members.get(info["id"], [])
        except Exception:
            rooms = {}
    finally:
        source.close()
    try:
        reads = sys.modules.get("agentx_reads")
        if reads is None:
            import agentx_reads as reads  # noqa: F811 - same app folder
        room_display_names = reads.room_display_names
    except Exception:
        room_display_names = None
    me = self_username(db)

    def name_of(user):
        rec = records.get(user) or {}
        return str(rec.get("remark") or rec.get("nick_name") or "")

    rows = []
    for user, rec in records.items():
        chat_name = name_of(user)
        if not chat_name and is_group(user) and user in rooms:
            parts = [name_of(by_id[m]) for m in rooms[user]["members"]
                     if m in by_id and by_id[m] != me and name_of(by_id[m])][:3]
            if parts:
                more = len(rooms[user]["members"]) > len(parts) + 1
                chat_name = "、".join(parts) + ("…" if more else "")
        rows.append((user, str(rec.get("remark") or ""), str(rec.get("nick_name") or ""),
                     str(rec.get("alias") or ""), int(rec.get("local_type") or 0), chat_name))
    nicks = []
    if room_display_names is not None:
        for room, info in rooms.items():
            for user, display in (room_display_names(info.get("ext")) or {}).items():
                if user and display:
                    nicks.append((room, user, display))
    with conn:
        conn.execute("DELETE FROM contact")
        conn.executemany("INSERT OR REPLACE INTO contact VALUES(?,?,?,?,?,?)", rows)
        conn.execute("DELETE FROM room_nick")
        conn.executemany("INSERT OR REPLACE INTO room_nick VALUES(?,?,?)", nicks)
        # chats first seen before their contact row existed
        known = {table_name(user): user for user in records}
        for tid, tbl in conn.execute("SELECT tid, tbl FROM chats WHERE chat LIKE 'Msg_%'").fetchall():
            if tbl in known:
                conn.execute("UPDATE chats SET chat=? WHERE tid=?", (known[tbl], tid))
    return len(rows)


# --------------------------------------------------------------------------
# bridge op: agentx_search_index
# --------------------------------------------------------------------------

class _Budget:
    def __init__(self, seconds: float):
        self.started = time.monotonic()
        self.deadline = self.started + seconds

    def over(self) -> bool:
        return time.monotonic() >= self.deadline

    def hard_over(self) -> bool:
        return time.monotonic() >= self.deadline + 2 * (self.deadline - self.started)

    def elapsed(self) -> float:
        return time.monotonic() - self.started


def _should_stop(budget: _Budget, counters: dict) -> bool:
    """Stop when the budget is spent, but only after this step changed
    something (a step that only re-checks already-synced tables must reach
    new work, or the build could stall), unless 3x the budget is gone."""
    if not budget.over():
        return False
    return bool(counters["rowsAdded"] or counters["rowsDeleted"] or budget.hard_over())


def _delete_rows(conn, ids_texts) -> None:
    ids_texts = list(ids_texts)
    if not ids_texts:
        return
    conn.executemany(
        "INSERT INTO fts(fts, rowid, text) VALUES('delete', ?, ?)",
        [(i, t) for i, t in ids_texts if t is not None],
    )
    conn.executemany("DELETE FROM txt WHERE id=?", [(i,) for i, _ in ids_texts])
    conn.executemany("DELETE FROM msg WHERE id=?", [(i,) for i, _ in ids_texts])


def _drop_table_rows(conn, shard: int, tid: int) -> int:
    rows = conn.execute(
        "SELECT m.id, t.text FROM msg m LEFT JOIN txt t ON t.id=m.id WHERE m.tid=? AND m.shard=?",
        (tid, shard),
    ).fetchall()
    _delete_rows(conn, rows)
    conn.execute("DELETE FROM table_state WHERE shard=? AND tid=?", (shard, tid))
    return len(rows)


def _save_table_state(conn, shard: int, tid: int, max_local_id: int, n: int) -> None:
    conn.execute(
        "INSERT INTO table_state(shard, tid, max_local_id, n) VALUES(?,?,?,?) "
        "ON CONFLICT(shard, tid) DO UPDATE SET max_local_id=excluded.max_local_id, n=excluded.n",
        (shard, tid, int(max_local_id), int(n)),
    )


class _ShardCtx:
    def __init__(self, shard, conn, self_id, names, chat_of):
        self.shard = shard
        self.conn = conn
        self.self_id = self_id
        self.names = names
        self.chat_of = chat_of


def _row_values(ctx: _ShardCtx, chat: str, row, me: str) -> tuple:
    local_id, ltype, sender_id, create_time, sort_seq, content = row
    group = is_group(chat)
    prefix, text, subtype = extract(int(ltype or 0), decode_text(content), group)
    sender_id = int(sender_id or 0)
    from_self = 1 if (ctx.self_id > 0 and sender_id == ctx.self_id) else 0
    if from_self:
        sender = me
    else:
        sender = ctx.names.get(sender_id) or prefix or ("" if group else chat)
        if sender == me:
            from_self = 1
    low = int(ltype or 0) & 0xFFFF
    if low in (10000, 10002):
        sender, from_self = "", 0
    return (int(local_id), int(sort_seq or 0), int(create_time or 0), int(ltype or 0),
            int(subtype or 0), sender, from_self, text)


def _append_rows(conn, ids: _Ids, ctx: _ShardCtx, tid: int, chat: str, tbl: str, rows, me: str,
                 next_id: list) -> int:
    msg_rows, txt_rows = [], []
    for row in rows:
        local_id, sort_seq, create_time, ltype, subtype, sender, from_self, text = _row_values(ctx, chat, row, me)
        next_id[0] += 1
        rid = next_id[0]
        msg_rows.append((rid, tid, ctx.shard, local_id, sort_seq, create_time, ltype, subtype,
                         ids.uid(sender), from_self))
        if text:
            txt_rows.append((rid, text))
    conn.executemany("INSERT INTO msg VALUES(?,?,?,?,?,?,?,?,?,?)", msg_rows)
    if txt_rows:
        conn.executemany("INSERT INTO txt(id, text) VALUES(?, ?)", txt_rows)
        conn.executemany("INSERT INTO fts(rowid, text) VALUES(?, ?)", txt_rows)
    return len(msg_rows)


def _refresh_hot(conn, ids: _Ids, ctx: _ShardCtx, tid: int, chat: str, tbl: str, me: str,
                 since: int, upto: int) -> int:
    """Re-read the newest already-indexed rows of the last minutes (recalls
    rewrite a row in place) and fix the ones that changed.  Only the last
    HOT_ROWS rows by local_id are looked at, so this is a short PK range."""
    rows = ctx.conn.execute(
        "SELECT local_id, local_type, real_sender_id, create_time, sort_seq, message_content "
        f'FROM "{tbl}" WHERE local_id > ? AND local_id <= ? AND create_time >= ?',
        (int(upto) - HOT_ROWS, int(upto), int(since)),
    ).fetchall()
    changed = 0
    for row in rows:
        local_id, sort_seq, create_time, ltype, subtype, sender, from_self, text = _row_values(ctx, chat, row, me)
        found = conn.execute(
            "SELECT m.id, m.ltype, m.sort_seq, t.text FROM msg m LEFT JOIN txt t ON t.id=m.id "
            "WHERE m.tid=? AND m.shard=? AND m.local_id=?",
            (tid, ctx.shard, local_id),
        ).fetchone()
        if not found:
            continue
        rid, old_type, old_seq, old_text = found
        if old_type == ltype and (old_text or "") == text and old_seq == sort_seq:
            continue
        if old_text is not None:
            conn.execute("INSERT INTO fts(fts, rowid, text) VALUES('delete', ?, ?)", (rid, old_text))
            conn.execute("DELETE FROM txt WHERE id=?", (rid,))
        if text:
            conn.execute("INSERT INTO txt(id, text) VALUES(?, ?)", (rid, text))
            conn.execute("INSERT INTO fts(rowid, text) VALUES(?, ?)", (rid, text))
        conn.execute(
            "UPDATE msg SET ltype=?, subtype=?, sort_seq=?, create_time=?, sender=?, from_self=? WHERE id=?",
            (ltype, subtype, sort_seq, create_time, ids.uid(sender), from_self, rid),
        )
        changed += 1
    return changed


def _sync_shard(db, conn, ids: _Ids, rel: str, me: str, budget: _Budget, is_write: bool,
                known_chats: dict, next_id: list, counters: dict) -> bool:
    """Bring one shard's index up to date.  True when every table is in sync."""
    shard = shard_number(rel)
    source = db._open(rel)
    try:
        names = _name2id(source)
        self_id = next((rowid for rowid, name in names.items() if name == me), -1)
        chat_of = dict(known_chats)
        for name in names.values():
            if name and USERNAME_RE.fullmatch(name):
                chat_of.setdefault(table_name(name), name)
        ctx = _ShardCtx(shard, source, self_id, names, chat_of)
        tables = sorted(
            row[0] for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ) if TABLE_RE.fullmatch(row[0])
        )
        state = {
            tid: (max_id, n) for tid, max_id, n in conn.execute(
                "SELECT tid, max_local_id, n FROM table_state WHERE shard=?", (shard,)
            )
        }
        present = set()
        now = int(time.time())
        for tbl in tables:
            if _should_stop(budget, counters):
                return False
            chat = chat_of.get(tbl, tbl)
            with conn:
                tid = ids.tid(tbl, chat)
            present.add(tid)
            src_max, src_n = source.execute(f'SELECT max(local_id), count(*) FROM "{tbl}"').fetchone()
            src_max, src_n = int(src_max or 0), int(src_n or 0)
            idx_max, idx_n = state.get(tid, (0, 0))
            counters["tablesChecked"] += 1
            if is_write and idx_max and src_max >= idx_max:
                with conn:
                    counters["rowsUpdated"] += _refresh_hot(
                        conn, ids, ctx, tid, chat, tbl, me, now - HOT_WINDOW_SECONDS, idx_max)
            if (src_max, src_n) == (idx_max, idx_n):
                continue
            for attempt in range(2):
                if src_max < idx_max or src_n < idx_n:
                    # rows deleted (or the table recreated): re-index this table
                    with conn:
                        counters["rowsDeleted"] += _drop_table_rows(conn, shard, tid)
                    idx_max, idx_n = 0, 0
                    counters["tablesReindexed"] += 1
                while True:
                    rows = source.execute(
                        "SELECT local_id, local_type, real_sender_id, create_time, sort_seq, message_content "
                        f'FROM "{tbl}" WHERE local_id > ? ORDER BY local_id LIMIT ?',
                        (idx_max, BATCH_ROWS),
                    ).fetchall()
                    if not rows:
                        break
                    with conn:
                        added = _append_rows(conn, ids, ctx, tid, chat, tbl, rows, me, next_id)
                        idx_max = int(rows[-1][0])
                        idx_n += added
                        _save_table_state(conn, shard, tid, idx_max, idx_n)
                    counters["rowsAdded"] += added
                    if len(rows) < BATCH_ROWS:
                        break
                    if _should_stop(budget, counters):
                        return False
                if idx_n == src_n:
                    break
                if attempt == 0:
                    # rows deleted below the watermark: force a clean re-index
                    idx_max, idx_n = src_max + 1, src_n + 1
                    continue
                counters["countMismatch"] += 1
            if (idx_max, idx_n) != state.get(tid):
                with conn:
                    _save_table_state(conn, shard, tid, idx_max, idx_n)
        gone = [tid for tid in state if tid not in present]
        for tid in gone:
            with conn:
                counters["rowsDeleted"] += _drop_table_rows(conn, shard, tid)
        counters["tablesInShard"][str(shard)] = len(tables)
        return True
    finally:
        source.close()


def index_step(db, payload: dict | None = None) -> dict:
    """One bounded slice of index work.  See the module docstring."""
    payload = payload or {}
    budget = _Budget(float(_int(payload.get("budgetSeconds"), "budgetSeconds", int(DEFAULT_STEP_BUDGET), 1, 60)))
    path = index_path()
    conn = open_index(path, rebuild=bool(_flag(payload.get("rebuild"), "rebuild")))
    counters = {"rowsAdded": 0, "rowsDeleted": 0, "rowsUpdated": 0, "tablesChecked": 0,
                "tablesReindexed": 0, "countMismatch": 0, "shardsSynced": [], "shardsSkipped": [], "tablesInShard": {}}
    try:
        meta = _meta(conn)
        if not meta.get("build_started_at"):
            with conn:
                _set_meta(conn, build_started_at=time.time())
        me = self_username(db)
        contact_rel = _profile_rel(db, "contact.db")
        contact_sig = source_signature(db, contact_rel) if contact_rel else "-"
        contacts = None
        contacts_ms = None
        contacts_age = time.time() - float(meta.get("contacts_at") or 0)
        if not meta.get("contacts_at") or (
            contact_sig != meta.get("contact_sig") and contacts_age >= CONTACT_REFRESH_MIN_SECONDS
        ):
            contacts_started = time.monotonic()
            contacts = _refresh_contacts(db, conn)
            contacts_ms = int((time.monotonic() - contacts_started) * 1000)
            with conn:
                _set_meta(conn, contact_sig=contact_sig, contacts_at=time.time(), me=me)
        known_chats = {tbl: chat for tbl, chat in (
            (table_name(u), u) for (u,) in conn.execute("SELECT username FROM contact")
        )}
        ids = _Ids(conn)
        next_id = [int(conn.execute("SELECT coalesce(max(id), 0) FROM msg").fetchone()[0])]
        rels = list(db._message_dbs())
        write_rel = _write_shard(db, rels)
        ordered = ([write_rel] if write_rel in rels else []) + [r for r in rels if r != write_rel]
        shard_rows = {int(s): (sig, synced) for s, sig, synced in conn.execute(
            "SELECT shard, sig, synced FROM shard_state")}
        pass_started = time.time()
        all_synced = True
        for rel in ordered:
            shard = shard_number(rel)
            sig = source_signature(db, rel)
            prev = shard_rows.get(shard)
            if prev and prev[1] and prev[0] == sig:
                counters["shardsSkipped"].append(shard)
                continue
            if _should_stop(budget, counters):
                all_synced = False
                break
            done = _sync_shard(db, conn, ids, rel, me, budget, rel == write_rel, known_chats,
                               next_id, counters)
            with conn:
                conn.execute(
                    "INSERT INTO shard_state(shard, rel, sig, synced, synced_at, tables) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(shard) DO UPDATE SET rel=excluded.rel, sig=excluded.sig, "
                    "synced=excluded.synced, synced_at=excluded.synced_at, tables=excluded.tables",
                    (shard, rel, sig if done else None, 1 if done else 0, time.time() if done else None,
                     counters["tablesInShard"].get(str(shard))),
                )
            if not done:
                all_synced = False
                break
            counters["shardsSynced"].append(shard)
        # shards that disappeared from the profile
        current = {shard_number(rel) for rel in rels}
        for (shard,) in conn.execute("SELECT shard FROM shard_state").fetchall():
            if shard not in current:
                with conn:
                    for (tid,) in conn.execute("SELECT tid FROM table_state WHERE shard=?", (shard,)).fetchall():
                        _drop_table_rows(conn, shard, tid)
                    conn.execute("DELETE FROM shard_state WHERE shard=?", (shard,))
        meta = _meta(conn)
        work = float(meta.get("build_work_seconds") or 0)
        updates = {}
        if all_synced:
            updates["synced_at"] = pass_started
        if meta.get("build_complete") != "1":
            work += budget.elapsed()
            updates["build_work_seconds"] = round(work, 3)
            if all_synced:
                updates.update(build_complete=1, build_completed_at=time.time())
        if updates:
            with conn:
                _set_meta(conn, **updates)
        optimized = None
        if all_synced and _flag(payload.get("optimize"), "optimize"):
            optimized = _optimize(conn)
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.DatabaseError:
            pass
        result = _status_from_conn(conn, path)
        result.update({
            "step": {
                "elapsedMs": int(budget.elapsed() * 1000),
                "more": not all_synced,
                "contactsRefreshed": contacts,
                "contactsMs": contacts_ms,
                "writeShard": write_rel,
                "optimizeSeconds": optimized,
                **counters,
            }
        })
        return result
    finally:
        conn.close()


def _optimize(conn) -> float:
    started = time.monotonic()
    with conn:
        conn.execute("INSERT INTO fts(fts) VALUES('optimize')")
        _set_meta(conn, optimized_at=time.time())
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.DatabaseError:
        pass
    return round(time.monotonic() - started, 3)


def optimize(path=None) -> dict:
    """Merge the FTS segments into one (smaller, faster).  Touches only the
    index file, so the gateway hook runs it outside the bridge lock, once,
    after the first build."""
    path = Path(path or index_path())
    conn = open_index(path)
    try:
        seconds = _optimize(conn)
        return {"optimizeSeconds": seconds, **_status_from_conn(conn, path)}
    finally:
        conn.close()


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------

def _status_from_conn(conn, path: Path, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    meta = _meta(conn)
    ready = meta.get("build_complete") == "1" and meta.get("schema") == SCHEMA_VERSION
    synced_at = float(meta["synced_at"]) if meta.get("synced_at") else None
    lag = round(now - synced_at, 1) if synced_at else None
    shards = conn.execute("SELECT count(*), coalesce(sum(synced), 0) FROM shard_state").fetchone()
    rows = conn.execute("SELECT coalesce(sum(n), 0) FROM table_state").fetchone()[0]
    size = 0
    for suffix in ("", "-wal"):
        try:
            size += os.path.getsize(str(path) + suffix)
        except OSError:
            pass
    started = float(meta["build_started_at"]) if meta.get("build_started_at") else None
    completed = float(meta["build_completed_at"]) if meta.get("build_completed_at") else None
    return {
        "state": "ready" if ready else "building",
        "ready": ready,
        "schema": meta.get("schema"),
        "rows": int(rows or 0),
        "shards": {"known": int(shards[0] or 0), "synced": int(shards[1] or 0)},
        "syncedAt": synced_at,
        "lagSeconds": lag,
        "stale": bool(ready and (lag is None or lag > STALE_AFTER_SECONDS)),
        "buildStartedAt": started,
        "buildCompletedAt": completed,
        "buildWallSeconds": round(completed - started, 1) if started and completed else None,
        "buildWorkSeconds": float(meta["build_work_seconds"]) if meta.get("build_work_seconds") else None,
        "sizeBytes": size,
        "optimizedAt": float(meta["optimized_at"]) if meta.get("optimized_at") else None,
        "path": str(path),
    }


def index_status(path=None) -> dict:
    path = Path(path or index_path())
    if not path.exists():
        return {"state": "missing", "ready": False, "rows": 0, "path": str(path), "stale": False}
    try:
        conn = _connect(path, write=False)
    except sqlite3.DatabaseError as exc:
        return {"state": "error", "ready": False, "error": f"{type(exc).__name__}: {exc}", "path": str(path)}
    try:
        return _status_from_conn(conn, path)
    except sqlite3.DatabaseError as exc:
        return {"state": "error", "ready": False, "error": f"{type(exc).__name__}: {exc}", "path": str(path)}
    finally:
        conn.close()


def status(db=None, payload: dict | None = None) -> dict:
    """Bridge op ``agentx_search_status`` (db unused)."""
    return index_status()


# --------------------------------------------------------------------------
# query
# --------------------------------------------------------------------------

def parse_terms(q) -> list:
    text = str(q or "").strip()
    if not text:
        return []
    terms = []
    for match in re.finditer(r'"([^"]*)"|(\S+)', text):
        term = (match.group(1) if match.group(1) is not None else match.group(2)).strip()
        if term:
            terms.append(term)
    if len(terms) > MAX_TERMS:
        raise ValueError(f"at most {MAX_TERMS} search terms")
    for term in terms:
        if len(term) > MAX_TERM_CHARS:
            raise ValueError(f"a search term may have at most {MAX_TERM_CHARS} characters")
    return terms


def _like_escape(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _csv(value) -> list:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value).split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def _type_clause(tokens) -> tuple:
    bases, apps = set(), set()
    for token in tokens:
        key = token.casefold()
        if key.isdigit():
            bases.add(int(key) & 0xFFFF)
        elif key in TYPE_FILTERS:
            kind, values = TYPE_FILTERS[key]
            (bases if kind == "base" else apps).update(values)
        else:
            raise ValueError(f"unknown message type {token!r}")
    parts, params = [], []
    if bases:
        parts.append(f"(m.ltype & 65535) IN ({','.join('?' * len(bases))})")
        params.extend(sorted(bases))
    if apps:
        parts.append(f"((m.ltype & 65535) = 49 AND m.subtype IN ({','.join('?' * len(apps))}))")
        params.extend(sorted(apps))
    return "(" + " OR ".join(parts) + ")", params


def _resolve_senders(conn, tokens) -> tuple:
    """-> (uids, wants_self, resolved usernames)."""
    uids, wants_self, resolved = set(), False, []
    for token in tokens:
        if token.casefold() in {"self", "me", "我"}:
            wants_self = True
            continue
        found = conn.execute("SELECT uid FROM users WHERE username=?", (token,)).fetchone()
        if found:
            uids.add(int(found[0]))
            resolved.append(token)
            continue
        folded = token.casefold()
        names = [row[0] for row in conn.execute(
            "SELECT username FROM contact WHERE lower(remark)=? OR lower(nick)=? OR lower(alias)=?",
            (folded, folded, folded),
        )]
        names += [row[0] for row in conn.execute(
            "SELECT DISTINCT username FROM room_nick WHERE lower(name)=?", (folded,))]
        for name in dict.fromkeys(names):
            row = conn.execute("SELECT uid FROM users WHERE username=?", (name,)).fetchone()
            if row:
                uids.add(int(row[0]))
                resolved.append(name)
    return uids, wants_self, resolved


class _Names:
    def __init__(self, conn, me: str):
        self.conn = conn
        self.me = me
        self.cache = {}
        self.room_cache = {}

    def contact(self, user: str) -> tuple:
        if user not in self.cache:
            row = self.conn.execute(
                "SELECT remark, nick, chat_name FROM contact WHERE username=?", (user,)).fetchone()
            self.cache[user] = tuple(row) if row else ("", "", "")
        return self.cache[user]

    def chat_name(self, chat: str) -> str:
        remark, nick, chat_name = self.contact(chat)
        return chat_name or remark or nick or chat

    def sender_name(self, sender: str, chat: str) -> str:
        if not sender:
            return ""
        if sender == self.me:
            return "我"
        remark, nick, _ = self.contact(sender)
        if remark:
            return remark
        if is_group(chat):
            key = (chat, sender)
            if key not in self.room_cache:
                row = self.conn.execute(
                    "SELECT name FROM room_nick WHERE room=? AND username=?", key).fetchone()
                self.room_cache[key] = row[0] if row else ""
            if self.room_cache[key]:
                return self.room_cache[key]
        return nick or sender


_ROW_SQL = (
    "SELECT m.id, m.tid, m.shard, m.local_id, m.sort_seq, m.create_time, m.ltype, m.subtype, "
    "m.from_self, u.username, t.text FROM msg m LEFT JOIN users u ON u.uid=m.sender "
    "LEFT JOIN txt t ON t.id=m.id"
)


def _row_dict(row, chat: str, names: _Names, *, full: bool) -> dict:
    rid, tid, shard, local_id, sort_seq, create_time, ltype, subtype, from_self, sender, text = row
    sender = sender or ""
    item = {
        "time": int(create_time),
        "sortSeq": int(sort_seq),
        "localId": int(local_id),
        "shard": f"message_{int(shard)}",
        "fromSelf": bool(from_self),
        "sender": sender,
        "senderName": names.sender_name(sender, chat),
        "type": type_name(ltype),
        "typeCode": int(ltype),
        "kind": kind_of(ltype, subtype),
        "text": display_text(ltype, subtype, text or ""),
    }
    if full:
        content = text or ""
        item.update({
            "chatId": chat,
            "chatName": names.chat_name(chat),
            "isGroup": is_group(chat),
            "local_id": int(local_id),
            "sort_seq": int(sort_seq),
            "create_time": int(create_time),
            "timestamp": int(create_time),
            "sender_username": sender,
            "content": content[:SNIPPET_CHARS],
            "contentTruncated": len(content) > SNIPPET_CHARS,
        })
    return item


def _sent_text_sha256(text: str) -> str | None:
    """Hash exactly like the gateway's send ledger (canonical newlines, UTF-8)."""
    canonical = str(text).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    try:
        return hashlib.sha256(canonical.encode("utf-8", "strict")).hexdigest()
    except UnicodeError:
        return None


def gateway_sent_ids(conn, exclude_sent) -> list:
    """GW15 (fix 2026-10-28): index row ids of the gateway's own filehelper pushes.

    ``exclude_sent`` is the send ledger as {sha256: [(start, end)]} time
    windows (agentx_events._outbound_hashes) or a plain set of hashes.  Only
    owner-sent text rows in filehelper are candidates.
    """
    if not exclude_sent:
        return []
    row = conn.execute("SELECT tid FROM chats WHERE chat='filehelper'").fetchone()
    if row is None:
        return []
    windows = exclude_sent if isinstance(exclude_sent, dict) else None
    hashes = set(exclude_sent)
    ids = []
    for rid, create_time, text in conn.execute(
            "SELECT m.id, m.create_time, t.text FROM msg m JOIN txt t ON t.id = m.id "
            "WHERE m.tid = ? AND m.from_self = 1", (row[0],)):
        digest = _sent_text_sha256(text or "")
        if digest is None or digest not in hashes:
            continue
        if windows is not None and not any(
                start <= int(create_time) <= end for start, end in windows.get(digest, ())):
            continue
        ids.append(int(rid))
    return ids


def _context(conn, tid: int, sort_seq: int, rid: int, chat: str, names: _Names, n: int,
             excluded_sql: str = "") -> dict:
    before = conn.execute(
        _ROW_SQL + " WHERE m.tid=? AND (m.sort_seq, m.id) < (?, ?)" + excluded_sql
        + " ORDER BY m.sort_seq DESC, m.id DESC LIMIT ?",
        (tid, sort_seq, rid, n),
    ).fetchall()
    after = conn.execute(
        _ROW_SQL + " WHERE m.tid=? AND (m.sort_seq, m.id) > (?, ?)" + excluded_sql
        + " ORDER BY m.sort_seq ASC, m.id ASC LIMIT ?",
        (tid, sort_seq, rid, n),
    ).fetchall()
    return {
        "before": [_row_dict(row, chat, names, full=False) for row in reversed(before)],
        "after": [_row_dict(row, chat, names, full=False) for row in after],
    }


def query(payload: dict | None = None, path=None, *, now: float | None = None,
          require_ready: bool = True, exclude_sent=None) -> dict | None:
    """Answer a search from the index.  None when the index is not ready.

    Stdlib only; safe in the resident gateway process.  Raises ValueError for
    bad parameters (-> 400).
    """
    payload = payload or {}
    started = time.monotonic()
    path = Path(path or index_path())
    if not path.exists():
        return None
    now = time.time() if now is None else float(now)
    terms = parse_terms(_first(payload, "q", "query"))
    limit = _int(payload.get("limit"), "limit", 50, 1, 200)
    offset = _int(payload.get("offset"), "offset", 0, 0, 10000)
    context_n = _int(payload.get("context"), "context", 2, 0, 5)
    budget_ms = _int(payload.get("budgetMs"), "budgetMs", DEFAULT_QUERY_BUDGET_MS, 0, 20000)
    since = _int(_first(payload, "since", "after"), "since", None, 0, 2**40)
    until = _int(_first(payload, "until", "before"), "until", None, 0, 2**40)
    days = _int(payload.get("days"), "days", None, 1, 36500)
    if days is not None:
        since = max(since or 0, int(now) - days * 86400)
    if since is not None and until is not None and until <= since:
        raise ValueError("until must be later than since")
    from_self = _flag(payload.get("fromSelf"), "fromSelf")
    chat_ids = _csv(payload.get("chatId"))
    if len(chat_ids) > 50:
        raise ValueError("at most 50 chatId values")
    for chat in chat_ids:
        if not USERNAME_RE.fullmatch(chat):
            raise ValueError("chatId has an invalid format")
    sender_tokens = _csv(payload.get("sender"))
    if len(sender_tokens) > 20:
        raise ValueError("at most 20 sender values")
    type_tokens = _csv(payload.get("types"))
    if not terms and not sender_tokens and not chat_ids and not type_tokens:
        raise ValueError("q, sender, chatId or types is required")
    type_sql = _type_clause(type_tokens) if type_tokens else None

    conn = _connect(path, write=False)
    try:
        status_info = _status_from_conn(conn, path, now)
        if require_ready and not status_info["ready"]:
            return None
        meta = _meta(conn)
        me = meta.get("me") or SELF_FALLBACK
        names = _Names(conn, me)
        where, params = [], []
        sent_ids = gateway_sent_ids(conn, exclude_sent)
        excluded_sql = ""
        if sent_ids:
            # ids are integers from our own index: safe to inline
            excluded_sql = " AND m.id NOT IN (" + ",".join(str(i) for i in sent_ids) + ")"
            where.append("m.id NOT IN (" + ",".join(str(i) for i in sent_ids) + ")")
        if chat_ids:
            tids = [row[0] for row in conn.execute(
                f"SELECT tid FROM chats WHERE chat IN ({','.join('?' * len(chat_ids))}) "
                f"OR tbl IN ({','.join('?' * len(chat_ids))})",
                [*chat_ids, *[table_name(c) for c in chat_ids]],
            )]
            if not tids:
                tids = [-1]
            where.append(f"m.tid IN ({','.join('?' * len(tids))})")
            params.extend(tids)
        resolved = None
        if sender_tokens:
            uids, wants_self, resolved = _resolve_senders(conn, sender_tokens)
            ors = []
            if uids:
                ors.append(f"m.sender IN ({','.join('?' * len(uids))})")
                params.extend(sorted(uids))
            if wants_self:
                ors.append("m.from_self = 1")
            where.append("(" + " OR ".join(ors) + ")" if ors else "0")
        if from_self is not None:
            where.append("m.from_self = ?")
            params.append(1 if from_self else 0)
        if since is not None:
            where.append("m.create_time >= ?")
            params.append(since)
        if until is not None:
            where.append("m.create_time < ?")
            params.append(until)
        if type_sql:
            where.append(type_sql[0])
            params.extend(type_sql[1])
        long_terms = [t for t in terms if len(t) >= 3]
        short_terms = [t for t in terms if len(t) < 3]
        narrow = bool(chat_ids or sender_tokens)
        if long_terms:
            engine = "fts5-trigram" + ("+like" if short_terms else "")
            # CROSS JOIN keeps the FTS cursor outermost: with a plain JOIN and
            # a chatId filter SQLite may probe "fts MATCH ? AND rowid=?" once
            # per row of the chat, re-running the full-text query each time.
            sql = "SELECT m.id, m.create_time, m.sort_seq FROM fts CROSS JOIN msg m ON m.id = fts.rowid"
            if short_terms:
                sql += " JOIN txt t ON t.id = m.id"
            conds = ["fts MATCH ?"] + [r"t.text LIKE ? ESCAPE '\'" for _ in short_terms]
            cparams = [" AND ".join(_fts_phrase(t) for t in long_terms)] + [_like_escape(t) for t in short_terms]
        elif short_terms:
            engine = "like-scan"
            sql = ("SELECT m.id, m.create_time, m.sort_seq FROM msg m JOIN txt t ON t.id = m.id" if narrow else
                   "SELECT m.id, m.create_time, m.sort_seq FROM txt t CROSS JOIN msg m ON m.id = t.id")
            conds = [r"t.text LIKE ? ESCAPE '\'" for _ in short_terms]
            cparams = [_like_escape(t) for t in short_terms]
        else:
            engine = "filter-scan"
            sql = "SELECT m.id, m.create_time, m.sort_seq FROM msg m"
            conds, cparams = [], []
        all_conds = conds + where
        if all_conds:
            sql += " WHERE " + " AND ".join(all_conds)
        keep = offset + limit
        heap = []
        total = 0
        truncated = False
        deadline = started + budget_ms / 1000.0
        cursor = conn.execute(sql, cparams + params)
        while True:
            chunk = cursor.fetchmany(5000)
            if not chunk:
                break
            for rid, create_time, sort_seq in chunk:
                total += 1
                key = (int(create_time), int(sort_seq), int(rid))
                if len(heap) < keep:
                    heapq.heappush(heap, key)
                elif key > heap[0]:
                    heapq.heapreplace(heap, key)
            if time.monotonic() > deadline:
                truncated = True
                break
        ordered = sorted(heap, reverse=True)[offset:offset + limit]
        data = []
        for create_time, sort_seq, rid in ordered:
            row = conn.execute(_ROW_SQL + " WHERE m.id=?", (rid,)).fetchone()
            if not row:
                continue
            chat = conn.execute("SELECT chat FROM chats WHERE tid=?", (row[1],)).fetchone()[0]
            item = _row_dict(row, chat, names, full=True)
            if context_n:
                item["context"] = _context(conn, row[1], row[4], rid, chat, names, context_n,
                                           excluded_sql)
            data.append(item)
        result = {
            "data": data,
            "count": len(data),
            "totalMatches": total,
            "totalIsLowerBound": truncated,
            "hasMore": truncated or total > offset + len(data),
            "offset": offset,
            "limit": limit,
            "nextOffset": offset + len(data) if (truncated or total > offset + len(data)) else None,
            "complete": not truncated and not status_info.get("stale"),
            "truncated": truncated,
            "engine": engine,
            "terms": {"indexed": long_terms, "scanned": short_terms},
            "filters": {
                "chatId": chat_ids or None, "sender": sender_tokens or None,
                "senderResolved": resolved, "fromSelf": from_self,
                "since": since, "until": until, "types": type_tokens or None,
            },
            "context": context_n,
            "index": {k: status_info.get(k) for k in (
                "state", "rows", "syncedAt", "lagSeconds", "stale")},
            "elapsedMs": int((time.monotonic() - started) * 1000),
            "gatewaySentRowsExcluded": len(sent_ids),
            "coverage": "local-profile-index",
            "shardCoverage": "all-message-shards",
        }
        if since is not None or until is not None:
            result["window"] = {"after": since, "before": until}
        return result
    finally:
        conn.close()


# --------------------------------------------------------------------------
# bridge op: agentx_search (index or legacy fallback)
# --------------------------------------------------------------------------

LEGACY_DEFAULT_DAYS = 30
LEGACY_MAX_DAYS = 366


def _bridge():
    module = sys.modules.get("bridge_worker")
    if module is None:
        import importlib

        module = importlib.import_module("bridge_worker")
    return module


def legacy_search(db, payload: dict, index_info: dict | None = None) -> dict:
    """The pre-index scan (bridge_worker.search_messages), same window rules."""
    payload = payload or {}
    terms = parse_terms(_first(payload, "q", "query"))
    sender_tokens = _csv(payload.get("sender"))
    if not terms and not sender_tokens:
        raise ValueError("q or sender is required while the search index is building")
    now = int(time.time())
    since = _int(_first(payload, "since", "after"), "since", None, 0, 2**40)
    until = _int(_first(payload, "until", "before"), "until", None, 0, 2**40)
    days = _int(payload.get("days"), "days", None, 1, 36500)
    if days is not None:
        since = max(since or 0, now - days * 86400)
    until = until or (now + 86400)
    since = since if since is not None else until - LEGACY_DEFAULT_DAYS * 86400
    clamped = False
    if until - since > LEGACY_MAX_DAYS * 86400:
        since = until - LEGACY_MAX_DAYS * 86400
        clamped = True
    limit = _int(payload.get("limit"), "limit", 50, 1, 200)
    from_self = _flag(payload.get("fromSelf"), "fromSelf")
    type_tokens = _csv(payload.get("types"))
    chat_ids = _csv(payload.get("chatId"))
    if len(chat_ids) > 1:
        raise ValueError("only one chatId is supported while the search index is building")
    legacy_payload = {
        # the legacy scan matches one substring; the longest term narrows best
        "query": max(terms, key=len) if terms else "",
        "sender": sender_tokens[0] if len(sender_tokens) == 1 else "",
        "chatId": chat_ids[0] if chat_ids else None,
        "after": since, "before": until,
        "limit": 200 if (from_self is not None or type_tokens or len(terms) > 1
                         or len(sender_tokens) > 1) else limit,
    }
    result = _bridge().search_messages(db, legacy_payload)
    me = self_username(db)
    rows = result.get("data") or []
    if len(terms) > 1:
        folded = [t.casefold() for t in terms]
        rows = [r for r in rows if all(t in str(r.get("content") or "").casefold() for t in folded)]
    if from_self is not None:
        rows = [r for r in rows if (r.get("sender_username") == me) == from_self]
    if type_tokens:
        bases, apps = set(), set()
        for token in type_tokens:
            key = token.casefold()
            if key.isdigit():
                bases.add(int(key) & 0xFFFF)
            elif key in TYPE_FILTERS:
                kind, values = TYPE_FILTERS[key]
                (bases if kind == "base" else apps).update(values)
            else:
                raise ValueError(f"unknown message type {token!r}")

        def keep(row):
            code = int(row.get("typeCode") or 0)
            return (code & 0xFFFF) in bases or ((code & 0xFFFF) == 49 and (code >> 32) in apps)

        rows = [r for r in rows if keep(r)]
    if len(sender_tokens) > 1:
        wanted = set(sender_tokens)
        rows = [r for r in rows if r.get("sender_username") in wanted]
    for row in rows:
        row["fromSelf"] = row.get("sender_username") == me
    result["data"] = rows[:limit]
    result["count"] = len(result["data"])
    result["complete"] = False
    result["engine"] = "legacy-scan"
    result["windowClamped"] = clamped
    result["context"] = None
    result["index"] = index_info or index_status()
    return result


def search(db, payload: dict | None = None) -> dict:
    """Bridge op ``agentx_search``: indexed query, or the legacy scan while building."""
    payload = payload or {}
    if not _flag(payload.get("forceLegacy"), "forceLegacy"):
        result = query(payload)
        if result is not None:
            return result
    return legacy_search(db, payload)


# --------------------------------------------------------------------------
# gateway hook
# --------------------------------------------------------------------------

class SearchIndexer:
    """Resident scheduler for the search index (runs inside gateway.py).

    ``archive``: the gateway's ``Archive`` (only ``archive.path`` is used: the
    index lives next to it in ``state\\``).  ``config``: the gateway config
    dict; optional ``config["search"]`` keys ``enabled`` (default true),
    ``intervalSeconds`` (30, 10..600), ``buildChunkSeconds`` (8, 1..30),
    ``buildPauseSeconds`` (2), ``workerTimeoutSeconds`` (chunk + 60).
    ``run_worker(operation, payload, timeout=...)``: ``GatewayState._worker``.
    ``is_busy()``: true while a send / group / UI write is running (skip a
    round).  ``is_connected()``: false while Weixin is logged out (wait).
    """

    def __init__(self, archive=None, config=None, *, run_worker, is_busy=None,
                 is_connected=None, state_dir=None, logger=None):
        options = dict((config or {}).get("search") or {})
        self.enabled = bool(options.get("enabled", True))
        self.interval = float(min(600, max(10, float(options.get("intervalSeconds", 30)))))
        self.chunk = float(min(30, max(1, float(options.get("buildChunkSeconds", DEFAULT_STEP_BUDGET)))))
        self.pause = float(min(60, max(0.2, float(options.get("buildPauseSeconds", 2)))))
        self.worker_timeout = int(options.get("workerTimeoutSeconds", self.chunk + 60))
        self.optimize_after_build = bool(options.get("optimizeAfterBuild", True))
        if state_dir is None and archive is not None and getattr(archive, "path", None):
            state_dir = Path(archive.path).parent
        self.path = index_path(state_dir)
        self.run_worker = run_worker
        self.is_busy = is_busy or (lambda: False)
        self.is_connected = is_connected or (lambda: True)
        self.log = logger
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._rebuild = False
        self._lock = threading.Lock()
        self.last_step = None
        self.last_error = None
        self.last_error_at = None
        self.failures = 0
        self.steps = 0
        self.last_optimize = None

    # -- lifecycle -------------------------------------------------------
    def start(self):
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="AgentxSearchIndexer", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 10.0):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def request_rebuild(self) -> dict:
        with self._lock:
            self._rebuild = True
        self._wake.set()
        return {"accepted": True, "rebuildRequested": True}

    def wake(self):
        self._wake.set()

    def _sleep(self, seconds: float):
        self._wake.wait(seconds)
        self._wake.clear()

    def _loop(self):
        while not self._stop.is_set():
            try:
                if not self.is_connected():
                    self._sleep(30)
                    continue
                if self.is_busy():
                    self._sleep(5)
                    continue
            except Exception:
                self._sleep(30)
                continue
            with self._lock:
                rebuild, self._rebuild = self._rebuild, False
            payload = {"budgetSeconds": int(self.chunk)}
            if rebuild:
                payload["rebuild"] = True
            try:
                result = self.run_worker("agentx_search_index", payload, timeout=self.worker_timeout)
                self.last_step = {"at": time.time(), **(result or {})}
                self.failures = 0
                self.steps += 1
                more = bool(((result or {}).get("step") or {}).get("more")) or not (result or {}).get("ready")
                if (not more and self.optimize_after_build and (result or {}).get("ready")
                        and not (result or {}).get("optimizedAt")):
                    try:
                        self.last_optimize = optimize(self.path)
                    except Exception as exc:  # retried after the next step
                        self.last_error = f"optimize: {type(exc).__name__}: {exc}"[:500]
                        self.last_error_at = time.time()
                self._sleep(self.pause if more else self.interval)
            except Exception as exc:  # worker timeout / lock contention / logged out
                if rebuild:
                    with self._lock:
                        self._rebuild = True
                self.failures += 1
                self.last_error = f"{type(exc).__name__}: {exc}"[:500]
                self.last_error_at = time.time()
                if self.log is not None:
                    try:
                        self.log.warning("search index step failed: %s", self.last_error)
                    except Exception:
                        pass
                # first retry soon: the usual cause is a send / UI write holding
                # the bridge lock past the worker's 15 s lock wait
                self._sleep(min(300, 5 * (2 ** min(self.failures - 1, 6))))

    # -- requests --------------------------------------------------------
    def search(self, payload: dict | None = None) -> dict:
        """Indexed answer in-process; worker op (legacy scan) while building."""
        try:
            result = query(payload or {}, self.path)
        except sqlite3.DatabaseError as exc:  # index being rebuilt / locked
            self.last_error = f"query: {type(exc).__name__}: {exc}"[:500]
            result = None
        if result is not None:
            return result
        return self.run_worker("agentx_search", payload or {}, timeout=110)

    def status(self) -> dict:
        info = index_status(self.path)
        info["indexer"] = {
            "enabled": self.enabled,
            "running": bool(self._thread and self._thread.is_alive()),
            "intervalSeconds": self.interval,
            "steps": self.steps,
            "failures": self.failures,
            "lastError": self.last_error,
            "lastErrorAt": self.last_error_at,
            "lastStep": (self.last_step or {}).get("step"),
            "lastStepAt": (self.last_step or {}).get("at"),
            "lastOptimize": {k: (self.last_optimize or {}).get(k) for k in ("optimizeSeconds", "sizeBytes")}
            if self.last_optimize else None,
        }
        return info

    def capabilities(self) -> dict:
        info = index_status(self.path)
        return {
            "search": {
                "engine": "fts5-trigram",
                "indexState": info.get("state"),
                "filters": ["q", "chatId", "sender", "fromSelf", "since", "until", "days", "types"],
                "context": {"default": 2, "max": 5},
                "shortTerms": "like-scan",
                "senderName": "remark>group-nickname>nickname",
                "freshnessSeconds": int(self.interval) + int(self.chunk),
                "legacyFallback": True,
            }
        }


__all__ = [
    "index_step", "search", "status", "query", "index_status", "legacy_search", "optimize",
    "SearchIndexer", "extract", "parse_terms", "index_path",
]
