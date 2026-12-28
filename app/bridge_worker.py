#!/usr/bin/env python3
"""One-shot bridge for wechatauto-replica.

The long-running local HTTP process never imports the UI/database package.  Each
request is handled in a short-lived child so library logging/stdout side effects
and process-memory access remain bounded to that operation.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import sys
import time
import traceback
import unicodedata
from contextlib import contextmanager
from pathlib import Path


RESULT_PREFIX = "__WECHAT_GATEWAY_RESULT__="
RUNTIME_HOME = Path(os.environ.get("WECHAT_GATEWAY_HOME", Path(__file__).resolve().parent.parent)).resolve()
DB_WORKDIR = RUNTIME_HOME / "state" / "wechatauto-db"
DB_WORKDIR.mkdir(parents=True, exist_ok=True)
BRIDGE_LOCK_PATH = RUNTIME_HOME / "state" / "bridge-worker.lock"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
MAX_DECOMPRESSED_TEXT = 64 * 1024
GROUP_SESSION_SCROLL_STEPS = 200
# Each scroll step posts this many wheel notches.  One notch moves the Weixin
# session list by about one cell and the viewport shows several cells, so a
# three-notch step cannot jump over a target.
GROUP_SESSION_WHEEL_NOTCHES = 3
# Upper bound for searching the session list, leaving the rest of the
# gateway's 75 s send budget for input, dispatch and profile readback.
GROUP_SESSION_SCROLL_BUDGET_S = 35.0
# 2026-11-09 (Weixin 4.2.0.9): pinned chats may be folded under one
# "N个置顶" mmui::ChatStickyFoldCell; folding back while a folded chat is open
# closes that chat, so a send expands once and folds back only at the very end.
CONTACT_PIN_FLAG = 0x800
CONTACT_FOLDED_FLAG = 0x10000000  # chat folded into 「折叠的聊天」: no cell of its own
STICKY_FOLD_CLASS = "mmui::ChatStickyFoldCell"
STICKY_FOLD_BUDGET_S = 20.0
# Fold state of the last background_send_text in this process (also when it
# raised), so send_text_preflight can fail when the fold was not put back.
_LAST_STICKY_FOLD = None
# Observed 2026-10-23: Weixin 4.1.15 appends its voice-input hint to an empty chat
# input's accessible Name ("<title>按住鼠标 语音输入文字").  The hint is not part
# of the chat title, so strip exactly these suffixes before comparing titles.
CHAT_INPUT_NAME_HINTS = ("按住鼠标 语音输入文字", "长按鼠标 语音输入")
# Left navigation tab that shows the chat session list (Weixin 4.1: 微信).
CHAT_NAV_TAB_NAMES = ("微信", "聊天")
CHAT_LIST_CELL_CLASSES = frozenset({"mmui::ChatSessionCell", "mmui::ChatStickyFoldCell"})
SEARCH_BUTTON_NAME = "搜索"
SEARCH_BUTTON_MAX_DEPTH = 24
SEARCH_BUTTON_SKIP_AIDS = frozenset({"session_list", "chat_message_list"})
MEDIA_TYPE_NAMES = {"图片", "语音", "视频", "动画表情", "文件/链接/卡片"}
MEDIA_MD5_RE = re.compile(rb"(?i)(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])")
MEDIA_NAME_RE = re.compile(
    r"(?:filename|file_name|name|title)\s*[=:\"]+\s*([^\"<>]{1,240})",
    re.IGNORECASE,
)


class SendOperationError(RuntimeError):
    """A send failure with enough stage data to make retries idempotent."""

    def __init__(self, message: str, *, stage: str, dispatch_attempted: bool = False):
        super().__init__(message)
        self.stage = stage
        self.dispatch_attempted = bool(dispatch_attempted)


# Depth of exclusive_bridge_lock held by *this* process.  main() already runs
# every operation under the lock; helpers such as agentx_ui may wrap their UI
# work in the lock again.  A second msvcrt lock through a new handle of the same
# file would wait on ourselves until it timed out, so nested use is re-entrant.
_BRIDGE_LOCK_DEPTH = 0


@contextmanager
def exclusive_bridge_lock(timeout: float = 120.0):
    """Serialize cache/UI access across all short-lived bridge processes."""
    global _BRIDGE_LOCK_DEPTH
    if _BRIDGE_LOCK_DEPTH > 0:
        _BRIDGE_LOCK_DEPTH += 1
        try:
            yield
        finally:
            _BRIDGE_LOCK_DEPTH -= 1
        return
    BRIDGE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = open(BRIDGE_LOCK_PATH, "a+b")
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + timeout
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            while time.monotonic() < deadline:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            import fcntl

            while time.monotonic() < deadline:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    time.sleep(0.05)
        if not locked:
            raise TimeoutError("Timed out waiting for the exclusive WeChat bridge lock")
        _BRIDGE_LOCK_DEPTH = 1
        yield
    finally:
        if locked:
            _BRIDGE_LOCK_DEPTH = 0
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def canonical_text(value: str) -> str:
    """Match the line-ending semantics used by the native Weixin editor."""
    return str(value).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


_PREPARED_EMOTICON_CHAR = "\ufffc"
_WX_EMOTICON_SHORTCODE_RE = re.compile(r"\[[^\[\]\x00-\x1f\x7f\ufffc]{1,24}\]")


def matches_prepared_text(actual: str, expected: str) -> bool:
    """Compare Weixin chat-input text against the text prepared via SetValue.

    Fix 2026-12-04: Weixin 4.2's Qt rich-text editor asynchronously renders
    ``[shortcode]`` emoticon tokens (e.g. ``[微笑]``, ``[Facepalm]``,
    ``[Thumbs Up]``) as ``U+FFFC`` object-replacement glyphs while leaving
    every other character untouched.  Fast-path exact ``canonical_text``
    equality; otherwise require every non-emoticon character to match
    byte-for-byte and each ``U+FFFC`` in ``actual`` to align with either a
    literal ``U+FFFC`` or a single non-nested, single-line ``[shortcode]``
    token (1..24 trimmed inner chars) in ``expected`` (O(len(expected)) scan).
    """
    ca = canonical_text(actual)
    ce = canonical_text(expected)
    if ca == ce:
        return True
    if _PREPARED_EMOTICON_CHAR not in ca or "[" not in ce:
        return False
    i = 0
    j = 0
    na = len(ca)
    ne = len(ce)
    while i < na:
        ch = ca[i]
        if ch == _PREPARED_EMOTICON_CHAR:
            if j < ne and ce[j] == _PREPARED_EMOTICON_CHAR:
                i += 1
                j += 1
            elif j < ne and ce[j] == "[":
                match = _WX_EMOTICON_SHORTCODE_RE.match(ce, j)
                if match is None:
                    return False
                inner = match.group(0)[1:-1]
                if not inner.strip() or inner != inner.strip():
                    return False
                i += 1
                j = match.end()
            else:
                return False
        else:
            if j >= ne or ch != ce[j]:
                return False
            i += 1
            j += 1
    return j == ne


def canonical_text_bytes(value: str) -> tuple[str, bytes]:
    text = canonical_text(value)
    raw = text.encode("utf-8", "strict")
    if raw.decode("utf-8", "strict") != text:
        raise ValueError("text failed strict UTF-8 round-trip")
    return text, raw


def decode_message_content(content, message_type: str = "文本") -> str:
    """Decode bounded Weixin text, including real Zstandard frames."""
    if isinstance(content, str):
        return content
    if not isinstance(content, (bytes, bytearray, memoryview)):
        return str(content or "")
    raw = bytes(content)
    if raw.startswith(ZSTD_MAGIC):
        try:
            import zstandard

            with zstandard.ZstdDecompressor().stream_reader(raw) as reader:
                decoded = reader.read(MAX_DECOMPRESSED_TEXT + 1)
            if len(decoded) > MAX_DECOMPRESSED_TEXT:
                return f"[{message_type}]"
            raw = decoded
        except ImportError as exc:
            raise RuntimeError(
                "zstandard is required to verify compressed Weixin text"
            ) from exc
        except Exception:
            return f"[{message_type}]"
    try:
        return raw.decode("utf-8").rstrip("\x00")
    except UnicodeDecodeError:
        return f"[{message_type}]"


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def json_safe(value):
    if isinstance(value, bytes):
        return {"bytes": len(value), "hexPrefix": value[:16].hex()}
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# B1 (2026-11-09): after Weixin (re)starts, e.g. on every auto-update, Qt's
# accessibility byte is 0 and the mmui tree is missing, so detection falls back
# to OCR and the gateway refuses UI writes.  The probe wakes it through the
# driver's gated entry point (unique anchored scan, sha256 pin, byte must read
# 0, readback, confirm-or-revert).  At most once per Weixin pid per interval,
# only when the bridge lock is free (a running write wakes it by itself), and
# never while a login window is showing.  Kill switch: state/ACCESSIBILITY_WAKE_DISABLED.
ACCESSIBILITY_WAKE_STATE = RUNTIME_HOME / "state" / "accessibility-wake.json"
ACCESSIBILITY_WAKE_DISABLED = RUNTIME_HOME / "state" / "ACCESSIBILITY_WAKE_DISABLED"
ACCESSIBILITY_WAKE_INTERVAL = 20.0  # 2026-11-12: 4.2.0.13 drops the mmui tree ~30s after a wake (was 600.0)


def _write_wake_state(state: dict) -> None:
    try:
        ACCESSIBILITY_WAKE_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ACCESSIBILITY_WAKE_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(json_safe(state), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, ACCESSIBILITY_WAKE_STATE)
    except OSError:
        pass


def _probe_accessibility_wake(driver, pid, now=None) -> dict:
    """Try the gated accessibility wake once; never raises."""
    if ACCESSIBILITY_WAKE_DISABLED.exists():
        return {"attempted": False, "reason": "disabled"}
    if not hasattr(driver, "wake_accessibility_if_needed"):
        return {"attempted": False, "reason": "driver_without_gate"}
    now = time.time() if now is None else float(now)
    try:
        last = json.loads(ACCESSIBILITY_WAKE_STATE.read_text(encoding="utf-8"))
        if not isinstance(last, dict):
            last = {}
    except (OSError, ValueError):
        last = {}
    try:
        last_at = float(last.get("at") or 0)
    except (TypeError, ValueError):
        last_at = 0.0
    if pid and last.get("pid") == pid and 0 <= now - last_at < ACCESSIBILITY_WAKE_INTERVAL:
        return {"attempted": False, "reason": "throttled", "last": last.get("result")}
    try:
        with exclusive_bridge_lock(timeout=0.5):
            # Mark first, so a worker killed mid-wake cannot retry every probe.
            _write_wake_state({"pid": pid, "at": now, "result": {"reason": "started"}})
            try:
                result = driver.wake_accessibility_if_needed()
            except Exception as exc:
                result = {"woke": False, "mmuiTree": False,
                          "reason": f"error: {type(exc).__name__}: {exc}"[:200]}
    except TimeoutError:
        return {"attempted": False, "reason": "bridge_busy"}
    result = dict(result) if isinstance(result, dict) else {"woke": False, "reason": "bad_result"}
    _write_wake_state({"pid": pid, "at": now, "result": result})
    return {"attempted": True, **result}


def detect_native_session() -> dict:
    """Use UI Automation first and reserve screenshot OCR for a true fallback."""
    import ctypes

    import win32gui
    import win32process

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass

    candidates = []

    def collect(hwnd, _):
        # A logged-in Weixin window may be minimized to the off-screen desktop
        # while its UIA tree remains usable.  Do not require foreground focus
        # or a non-minimized rectangle for the background API path.
        if not win32gui.IsWindowVisible(hwnd):
            return
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            process = __import__("psutil").Process(pid)
            if (process.name() or "").casefold() != "weixin.exe":
                return
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right - left > 0 and bottom - top > 0:
                candidates.append((hwnd, (left, top, right, bottom)))
        except Exception:
            return

    win32gui.EnumWindows(collect, None)
    if not candidates:
        return {"state": "window_unavailable", "windowVisible": False, "markers": []}

    wake = None
    try:
        from wechatauto.uia_driver import WeChatUIA

        driver = WeChatUIA(timeout=1.5)
        main = driver._find_main()
        if main is not None:
            return {
                "state": "chat_ui",
                "windowVisible": not bool(win32gui.IsIconic(main.NativeWindowHandle)),
                "windowMinimized": bool(win32gui.IsIconic(main.NativeWindowHandle)),
                "markers": ["uia-main-window"],
                "detectionBackend": "uia",
                "hwnd": int(main.NativeWindowHandle or 0),
            }
        login = driver._login_window()
        if login is not None:
            return {
                "state": "awaiting_scan",
                "windowVisible": not bool(win32gui.IsIconic(login.NativeWindowHandle)),
                "windowMinimized": bool(win32gui.IsIconic(login.NativeWindowHandle)),
                "markers": ["uia-login-window"],
                "detectionBackend": "uia",
                "hwnd": int(login.NativeWindowHandle or 0),
            }
        try:
            _, wake_pid = win32process.GetWindowThreadProcessId(
                max(candidates, key=lambda item: (item[1][2] - item[1][0]) * (item[1][3] - item[1][1]))[0])
        except Exception:
            wake_pid = None
        wake = _probe_accessibility_wake(driver, wake_pid)
        if wake.get("attempted"):
            main = driver._find_main()
            if main is not None:
                return {
                    "state": "chat_ui",
                    "windowVisible": not bool(win32gui.IsIconic(main.NativeWindowHandle)),
                    "windowMinimized": bool(win32gui.IsIconic(main.NativeWindowHandle)),
                    "markers": ["uia-main-window", "accessibility-wake"],
                    "detectionBackend": "uia",
                    "hwnd": int(main.NativeWindowHandle or 0),
                    "accessibilityWake": wake,
                }
    except Exception:
        pass

    from PIL import ImageGrab
    from wechatauto.guia import ScreenOCR

    hwnd, rect = max(candidates, key=lambda item: (item[1][2] - item[1][0]) * (item[1][3] - item[1][1]))
    image = ImageGrab.grab(bbox=rect, all_screens=True)
    words = [str(item[0]).strip() for item in ScreenOCR.recognize(image) if str(item[0]).strip()]
    text = " ".join(words)
    qr_markers = [marker for marker in ("扫码登录", "仅传输文件", "登录微信") if marker in text]
    state = "awaiting_scan" if qr_markers else ("chat_ui" if words else "unknown")
    return {
        "state": state,
        "windowVisible": True,
        "markers": qr_markers,
        "ocrWordCount": len(words),
        "detectionBackend": "ocr-fallback",
        "hwnd": int(hwnd),
        **({"accessibilityWake": wake} if wake else {}),
    }


def database():
    from wechatauto import WeChatDB

    keys_file = DB_WORKDIR / "keys.json"
    cached = {}
    if keys_file.exists():
        try:
            cached = json.loads(keys_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = {}
    # v1.1.8 accepts a 4.1.13.12 cfg candidate even when it derives zero valid
    # database keys, which prevents its valid cached-key fallback.  Once a
    # HMAC-verified cache exists, bypass only that broken master-key branch.
    original_extract_master = WeChatDB.extract_master_key
    if cached:
        WeChatDB.extract_master_key = lambda self: None
    try:
        db = WeChatDB(workdir=str(DB_WORKDIR))
    finally:
        WeChatDB.extract_master_key = original_extract_master
    # On Weixin 4.1.13 the first Config.Cipher scan can run before all child
    # process objects are visible.  A fresh scan in the same login session is
    # deterministic and HMAC-verifies every candidate before it is accepted.
    for _ in range(2):
        if not db.unkeyed:
            break
        time.sleep(0.25)
        db._keys.update(db.extract_keys())
        db._save_keys()
        db.unkeyed = [rel for rel, _, _ in db._db_files if not db._key_works(rel)]
    _install_unchanged_copy_fast_path(db)
    return db


def _open_unchanged_copy(db, rel: str):
    """Open the decrypted copy directly when its source has not changed.

    wechatauto 1.1.x writes the stamp mtimes with "%f" (microseconds) but
    compares them with the raw float.  NTFS mtimes carry 100 ns, so a file
    whose 7th decimal is not 0 never matches and is fully re-decrypted on every
    open (2026-10-27: message_1.db / message_2.db, 400+ MB, ~3.5 s each, on
    every multi-shard read).  Same signals as the library (source and WAL
    mtime/size), compared at microsecond precision; anything else -> None and
    the caller uses the library's own rebuild/merge path.
    """
    try:
        from wechatauto import db as wechat_db

        if rel not in getattr(db, "_keys", {}):
            return None
        src = db._db_path(rel)
        dst = os.path.join(db.workdir, rel.replace(os.sep, "__"))
        with open(dst + ".stamp", "r", encoding="ascii") as handle:
            parts = handle.read().split(",")
        if len(parts) < 6 or int(parts[0]) != int(getattr(wechat_db, "STAMP_VERSION", -1)):
            return None
        wal = db._wal_path(rel)
        src_size = os.path.getsize(src)
        wal_size = os.path.getsize(wal) if wal else 0
        if src_size != int(parts[2]) or wal_size != int(parts[4]):
            return None
        if abs(os.path.getmtime(src) - float(parts[1])) > 1e-6:
            return None
        if abs((os.path.getmtime(wal) if wal else 0.0) - float(parts[3])) > 1e-6:
            return None
        if os.path.getsize(dst) < src_size:
            return None
        import sqlite3

        conn = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.text_factory = wechat_db._sqlite_text_factory
        return conn
    except Exception:
        return None


def _install_unchanged_copy_fast_path(db) -> None:
    original = db._open

    def open_profile_db(rel):
        conn = _open_unchanged_copy(db, rel)
        return conn if conn is not None else original(rel)

    db._open = open_profile_db


def all_contacts(db, query: str | None, limit: int):
    needle = (query or "").casefold()
    rows = []
    for rel, path, _ in db._db_files:
        if os.path.basename(path) != "contact.db" or rel in set(db.unkeyed):
            continue
        conn = db._open(rel)
        try:
            # Limit matching results, not the source rows: contacts after the
            # former 20,000-row scan window must remain searchable. Iterate the
            # cursor so even a large contact database is not loaded into memory.
            for row in conn.execute(
                "SELECT username, alias, nick_name, remark FROM contact"
            ):
                item = {
                    "username": row["username"],
                    "alias": row["alias"],
                    "nick_name": row["nick_name"],
                    "remark": row["remark"],
                }
                if not needle or any(
                    needle in str(value).casefold()
                    for value in item.values() if value is not None
                ):
                    rows.append(item)
                    if len(rows) >= limit:
                        return rows
        finally:
            conn.close()
        break
    return rows


def chats(db, limit: int, include_counts: bool = False):
    sessions = db.get_sessions(limit)
    counts = {}
    if include_counts:
        users = [row.get("username") for row in sessions if row.get("username")]
        locations = _message_table_locations(db, users)
        by_rel = {}
        for user, location in locations.items():
            by_rel.setdefault(location[0], []).append((user, location[1]))
        for rel, items in by_rel.items():
            conn = db._open(rel)
            try:
                for user, table in items:
                    counts[user] = int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
            finally:
                conn.close()
    output = []
    for session in sessions:
        user = session.get("username")
        merged = dict(session)
        merged["chatId"] = user
        merged["name"] = db.get_nickname(user) if user else ""
        merged["messageCount"] = counts.get(user, 0) if include_counts else None
        merged["messageCountComputed"] = include_counts
        output.append(merged)
    return output


def groups(db, limit: int, include_members: bool = False):
    """Return group sessions plus bounded member metadata, without messages."""
    output = []
    requested = max(1, min(int(limit), 1000))
    # ``limit`` applies to returned groups, not to the mixed session list.
    # Fetch enough sessions before filtering; otherwise a small limit can
    # incorrectly report zero groups when recent direct chats come first.
    for session in db.get_sessions(1000):
        group_id = str(session.get("username") or "")
        if not group_id.endswith("@chatroom"):
            continue
        snapshot = _group_readback(db, group_id)
        if snapshot is None:
            continue
        item = {
            "groupId": group_id,
            "name": db.get_nickname(group_id) or group_id,
            "memberCount": snapshot.get("memberCount", 0),
            "unread": session.get("unread"),
            "lastTime": session.get("last_time"),
            "memberCoverage": snapshot.get("memberCoverage", "local-profile-best-effort"),
        }
        if include_members:
            item["members"] = snapshot.get("members", [])
        output.append(item)
        if len(output) >= requested:
            break
    return output


def _message_table_name(user: str) -> str:
    return "Msg_" + hashlib.md5(
        user.encode("utf-8"), usedforsecurity=False
    ).hexdigest()


def _message_table_locations(db, users: list[str]) -> dict[str, tuple[str, str]]:
    wanted = {_message_table_name(user): user for user in users if user}
    found = {}
    if not wanted:
        return found
    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                )
                if row[0] in wanted
            }
        finally:
            conn.close()
        for table in names:
            found[wanted[table]] = (rel, table)
        if len(found) == len(wanted):
            break
    return found


def _open_message_table(db, user: str, preferred_rel: str | None = None):
    table = _message_table_name(user)
    rels = db._message_dbs()
    if preferred_rel in rels:
        rels = [preferred_rel, *[rel for rel in rels if rel != preferred_rel]]
    for rel in rels:
        conn = db._open(rel)
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if row:
                return conn, rel, table
        except Exception:
            conn.close()
            raise
        conn.close()
    return None, None, table


@contextmanager
def _open_message_shards(db, user: str, only: set | None = None):
    """Every message shard holding this chat's Msg_ table, as (rel, conn).

    Weixin 4.x splits one chat across message_N.db by time (2026-10-27: one
    shard per year, each with its start time in TimeStamp; the current year
    is message_0).  sort_seq is the millisecond timestamp, so rows from
    different shards merge by sort_seq.  ``only`` restricts the shard set.
    """
    table = _message_table_name(user)
    opened = []
    try:
        for rel in db._message_dbs():
            if only is not None and rel not in only:
                continue
            conn = db._open(rel)
            try:
                found = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
            except Exception:
                conn.close()
                raise
            if found:
                opened.append((rel, conn))
            else:
                conn.close()
        yield opened, table
    finally:
        for _, conn in opened:
            conn.close()


_SHARD_NO_RE = re.compile(r"message_(\d+)\.db$")
_HISTORY_CURSOR_RE = re.compile(r"(?:s:)?(\d{1,20})(?::(\d{1,4}):(\d{1,20}))?")
_KEY_AFTER_ALL = (10 ** 6, 10 ** 30)


def _shard_no(rel: str) -> int:
    match = _SHARD_NO_RE.search(str(rel).replace("\\", "/"))
    return int(match.group(1)) if match else 0


# ---------------------------------------------------------------------------
# Fix 2026-11-09 (audit R4): /v1/media, /v1/attachments, /v1/files and
# /v1/media/file read only the first shard holding the chat's Msg_ table, so a
# new message_N.db hid the newest rows.  They now read every shard.  local_id
# is per shard: rows carry their shard number, and a localId lookup that hits
# several shards is resolved by an explicit ``shard`` (payload), else by the
# expected message kind; if several shards still hold a row of that kind it
# is refused (409 ambiguous_local_id) rather than guessing the first shard,
# because the merged listings now expose secondary-shard localIds.
# ---------------------------------------------------------------------------
def _payload_shard(payload) -> int | None:
    raw = payload.get("shard")
    if raw in (None, ""):
        return None
    if isinstance(raw, bool):
        raise ValueError("shard must be a message shard number")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("shard must be a message shard number") from exc
    if not 0 <= value <= 9999:
        raise ValueError("shard must be a message shard number")
    return value


def _rows_by_local_id(db, user: str, local_id: int, columns: str, shard: int | None = None):
    """Every row with this local_id in the chat's shards: (hits, primary, has_table).

    hits = [(shard number, rel, row)] in db._message_dbs() order; primary is
    the first shard holding the table (the one the old single-shard readers
    and WeChatDB._msg_conn use).  ``shard`` restricts the lookup.
    """
    hits = []
    primary = None
    with _open_message_shards(db, user) as (shards, table):
        for rel, conn in shards:
            number = _shard_no(rel)
            if primary is None:
                primary = number
            if shard is not None and number != shard:
                continue
            row = conn.execute(
                f'SELECT {columns} FROM "{table}" WHERE local_id=? LIMIT 1', (int(local_id),)
            ).fetchone()
            if row is not None:
                hits.append((number, rel, row))
    return hits, primary, primary is not None


def _pick_local_id_hit(hits, primary, accept):
    """(hit, reason): choose the one row a localId means.

    reason is None on success, "not_found" (no row), "wrong_kind" (rows exist
    but none is the expected kind) or "ambiguous" (several shards hold a row
    of the expected kind).  An ambiguous localId is never resolved to the
    primary-shard row: a caller that took the localId from a secondary-shard
    listing item would otherwise get another message's bytes with no signal.
    ``primary`` is unused for the choice; it is kept for callers' error detail.
    """
    if not hits:
        return None, "not_found"
    wanted = [hit for hit in hits if accept(hit[2])]
    if len(wanted) == 1:
        return wanted[0], None
    if not wanted:
        return None, "wrong_kind"
    return None, "ambiguous"


@contextmanager
def _prefer_message_shard(db, rel: str):
    """Make first-shard readers (WeChatDB._msg_conn and what uses it) see ``rel`` first."""
    rels = list(db._message_dbs())
    if rel not in rels or rels[0] == rel:
        yield
        return
    ordered = [rel, *[item for item in rels if item != rel]]
    instance = getattr(db, "__dict__", {})
    had_own = "_message_dbs" in instance
    previous = instance.get("_message_dbs")
    db._message_dbs = lambda: list(ordered)
    try:
        yield
    finally:
        if had_own:
            db._message_dbs = previous
        else:
            try:
                del db._message_dbs
            except AttributeError:
                pass


def parse_history_cursor(value, *, forward: bool):
    """GW6 (fix 2026-10-28): cursor -> total-order key (sort_seq, shard, local_id).

    ``s:<sort_seq>:<shard>:<local_id>`` names one row exactly.  A plain
    sort_seq keeps its old meaning: forward = strictly after that sort_seq,
    backward = strictly before it.
    """
    match = _HISTORY_CURSOR_RE.fullmatch(str(value).strip())
    if not match:
        raise ValueError("cursor must be s:<sort_seq>[:<shard>:<local_id>] or a sort_seq")
    seq = int(match.group(1))
    if match.group(2) is None:
        return (seq, *_KEY_AFTER_ALL) if forward else (seq, -1, -1)
    return (seq, int(match.group(2)), int(match.group(3)))


def format_history_cursor(key) -> str:
    return f"s:{int(key[0])}:{int(key[1])}:{int(key[2])}"


def _row_key(item: dict) -> tuple:
    return tuple(item["_key"])


def _message_rows(db, user: str, limit: int, preferred_rel: str | None = None,
                  after_sequence: int | None = None, before_sequence: int | None = None,
                  after_key: tuple | None = None, before_key: tuple | None = None):
    """One chat's rows merged across every shard in (sort_seq, shard, local_id) order.

    Default: newest ``limit`` rows, descending.  ``after_*``: rows after the
    cursor, ascending (forward).  ``before_*``: rows before it, descending
    (backward paging).  Keys compare (sort_seq, shard number, local_id), so
    rows sharing one sort_seq are never skipped at a page boundary (GW6 fix
    2026-10-28).  Each returned item carries ``cursor`` (its exact key).  Sender
    usernames are resolved with each row's own shard Name2Id.  The returned rel
    is the shard holding the chat's newest row.
    """
    if after_sequence is not None:
        after_key = (int(after_sequence), *_KEY_AFTER_ALL)
    if before_sequence is not None:
        before_key = (int(before_sequence), -1, -1)
    if after_key is not None and before_key is not None:
        raise ValueError("use either after_sequence or before_sequence")
    order = "ASC" if after_key is not None else "DESC"
    output = []
    newest_rel, newest_seq = None, None
    with _open_message_shards(db, user) as (shards, table):
        if not shards:
            return [], None
        for rel, conn in shards:
            number = _shard_no(rel)
            if after_key is not None:
                seq, shard, local = after_key
                if number < shard:
                    where, params = " WHERE sort_seq > ?", [seq]
                elif number > shard:
                    where, params = " WHERE sort_seq >= ?", [seq]
                else:
                    where, params = " WHERE (sort_seq > ? OR (sort_seq = ? AND local_id > ?))", [seq, seq, local]
            elif before_key is not None:
                seq, shard, local = before_key
                if number < shard:
                    where, params = " WHERE sort_seq <= ?", [seq]
                elif number > shard:
                    where, params = " WHERE sort_seq < ?", [seq]
                else:
                    where, params = " WHERE (sort_seq < ? OR (sort_seq = ? AND local_id < ?))", [seq, seq, local]
            else:
                where, params = "", []
            top = conn.execute(f'SELECT MAX(sort_seq) FROM "{table}"').fetchone()
            top_seq = int(top[0]) if top and top[0] is not None else -1
            if newest_seq is None or top_seq > newest_seq:
                newest_rel, newest_seq = rel, top_seq
            rows = conn.execute(
                "SELECT local_id, local_type, real_sender_id, create_time, "
                "message_content, source, packed_info_data, sort_seq "
                f'FROM "{table}"{where} ORDER BY sort_seq {order}, local_id {order} LIMIT ?',
                [*params, int(limit)],
            ).fetchall()
            senders = _shard_sender_names(conn, [row["real_sender_id"] for row in rows])
            for row in rows:
                item = db._msg_row_to_dict(row)
                item["content"] = decode_message_content(row["message_content"], item.get("type") or "文本")
                item["typeCode"] = int(row["local_type"] or 0)
                _apply_shard_sender(item, row, senders)
                media = _media_metadata(row, item)
                if media:
                    item["media"] = media
                key = (int(row["sort_seq"] or 0), number, int(row["local_id"]))
                item["_key"] = key
                item["cursor"] = format_history_cursor(key)
                output.append(item)
    output.sort(key=_row_key, reverse=(order == "DESC"))
    output = output[:int(limit)]
    for item in output:
        item.pop("_key", None)
    return output, newest_rel


def _item_key(item: dict) -> tuple:
    return parse_history_cursor(item["cursor"], forward=True)


_WRITE_SHARD_UNSET = object()


def _message_write_shard(db):
    """The shard new messages land in: the one with the newest TimeStamp start.

    Computed once per worker process (cached on the db object).  None when a
    shard has no TimeStamp table - callers then fall back to every shard.
    """
    cached = getattr(db, "_gw_write_shard", _WRITE_SHARD_UNSET)
    if cached is not _WRITE_SHARD_UNSET:
        return cached
    best = None
    try:
        for rel in db._message_dbs():
            conn = db._open(rel)
            try:
                row = conn.execute("SELECT timestamp FROM TimeStamp LIMIT 1").fetchone()
            finally:
                conn.close()
            if not row or row[0] is None:
                best = None
                break
            if best is None or int(row[0]) > best[1]:
                best = (rel, int(row[0]))
    except Exception:
        best = None
    result = best[0] if best else None
    try:
        db._gw_write_shard = result
    except Exception:
        pass
    return result


def _shard_sender_names(conn, sender_ids) -> dict:
    """Map real_sender_id -> username with the shard's own Name2Id table.

    real_sender_id is a rowid of Name2Id in the *same* message_N.db; the
    library's global SenderName2Id lookup returns unrelated users (2026-10-15
    review F4).  Missing table or ids simply leave the old value in place.
    """
    ids = sorted({int(value) for value in sender_ids if value})
    names = {}
    try:
        for start in range(0, len(ids), 500):
            part = ids[start:start + 500]
            marks = ",".join("?" * len(part))
            for rowid, user_name in conn.execute(
                f"SELECT rowid, user_name FROM Name2Id WHERE rowid IN ({marks})", part
            ):
                if user_name:
                    names[int(rowid)] = str(user_name)
    except Exception:
        return {}
    return names


def _apply_shard_sender(item: dict, row, senders: dict) -> None:
    try:
        sender_id = int(row["real_sender_id"] or 0)
    except (TypeError, ValueError, IndexError, KeyError):
        return
    name = senders.get(sender_id)
    if name:
        item["sender_username"] = name
        item["senderSource"] = "shard-name2id"


def _send_readback_rows(db, user: str, after_sequence: int,
                        preferred_rel: str | None = None, limit: int = 50):
    """Read only server-confirmed, locally-originated text rows after a send.

    Polls the shard Weixin writes new messages to (newest TimeStamp start),
    re-checking for the chat's table on every poll, so a send to a chat whose
    history only lives in an older shard is still seen once Weixin creates
    the table in the current shard (the pre-2026-10-27 code kept polling the
    old shard).  If the shard layout is unknown, every shard is polled.
    """
    output = []
    found_rel = None
    write_rel = _message_write_shard(db)
    with _open_message_shards(db, user, {write_rel} if write_rel else None) as (shards, table):
        if not shards:
            return [], preferred_rel
        for rel, conn in shards:
            rows = conn.execute(
                "SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                "message_content, source, packed_info_data, sort_seq, status, origin_source "
                f'FROM "{table}" WHERE sort_seq > ? AND local_type=1 '
                "AND origin_source=1 AND status=2 AND COALESCE(server_id,0)<>0 "
                "ORDER BY sort_seq ASC LIMIT ?",
                (int(after_sequence), int(limit)),
            ).fetchall()
            for row in rows:
                item = db._msg_row_to_dict(row)
                item["content"] = decode_message_content(
                    row["message_content"], item.get("type") or "文本"
                )
                for field in ("local_id", "server_id", "sort_seq", "status", "origin_source"):
                    item[field] = int(row[field] or 0)
                item["messageShard"] = rel
                output.append(item)
            if rows and found_rel is None:
                found_rel = rel
        if found_rel is None:
            found_rel = preferred_rel if preferred_rel in {rel for rel, _ in shards} else shards[0][0]
    output.sort(key=lambda item: item["sort_seq"])
    output = output[:int(limit)]
    if output:
        found_rel = output[0].pop("messageShard", found_rel)
        for item in output:
            item.pop("messageShard", None)
    return output, found_rel


def filter_messages(rows, chat_id, query, before, after):
    out = []
    needle = (query or "").casefold()
    for row in rows:
        ts = int(row.get("create_time") or 0)
        if before and ts >= int(before):
            continue
        if after and ts <= int(after):
            continue
        if needle and needle not in str(row.get("content") or "").casefold():
            continue
        item = dict(row)
        item["chatId"] = chat_id
        item["timestamp"] = ts
        out.append(item)
    return out


def _media_metadata(row, item: dict) -> dict | None:
    """Expose bounded attachment metadata without raw XML, paths, or bytes."""
    message_type = str(item.get("type") or "")
    blobs = []
    content_raw = None
    for key in ("message_content", "packed_info_data", "source"):
        value = row[key]
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            blobs.append(raw)
            if key == "message_content":
                content_raw = raw
        elif value:
            raw = str(value).encode("utf-8", "ignore")
            blobs.append(raw)
            if key == "message_content":
                content_raw = raw
    if message_type not in MEDIA_TYPE_NAMES and not blobs:
        return None
    md5 = None
    filename = None
    for blob in blobs:
        match = MEDIA_MD5_RE.search(blob)
        if md5 is None and match:
            md5 = match.group(1).decode("ascii").lower()
        if filename is None:
            text = blob.decode("utf-8", "ignore")
            match = MEDIA_NAME_RE.search(text)
            if match:
                filename = match.group(1).strip()[:240]
    if message_type not in MEDIA_TYPE_NAMES and not md5:
        return None
    result = {
        "kind": message_type or "unknown",
        "typeCode": int(row["local_type"] or 0),
        "localId": int(row["local_id"] or 0),
        "availableLocally": True,
        "metadataOnly": True,
        "downloadable": False,
    }
    if content_raw is not None:
        result["storedContentSizeBytes"] = len(content_raw)
        result["storedContentSha256"] = hashlib.sha256(content_raw).hexdigest()
        result["hashScope"] = "stored-message-content"
    if md5:
        result["md5"] = md5
    if filename:
        result["filename"] = filename
    return result


def history_page(db, payload):
    """Return history plus an exact per-chat cursor for remote agents.

    Cursors (fix 2026-10-28, GW6) are ``s:<sort_seq>:<shard>:<local_id>``;
    plain sort_seq values are still accepted.  A page boundary inside a group
    of rows sharing one sort_seq no longer drops the rest of the group.
    """
    chat_id = payload.get("chatId") or None
    limit = max(1, min(int(payload.get("limit") or 50), 200))
    query = payload.get("query") or None
    before = payload.get("before") or None
    after = payload.get("after") or None
    cursor_raw = payload.get("cursor")
    cursor = None
    if cursor_raw not in (None, ""):
        if not chat_id:
            raise ValueError("chatId is required when using cursor")
        cursor = parse_history_cursor(cursor_raw, forward=True)
    before_raw = payload.get("beforeSeq")
    before_key = None
    if before_raw not in (None, ""):
        if not chat_id:
            raise ValueError("chatId is required when using beforeSeq")
        if cursor is not None:
            raise ValueError("use either cursor (forward) or beforeSeq (backward), not both")
        before_key = parse_history_cursor(before_raw, forward=False)
    if chat_id and before_key is not None:
        # Backward paging: rows strictly older than beforeSeq, newest first,
        # merged across every shard.  prevCursor resumes right below the oldest
        # returned row when matches were cut off by limit, otherwise below the
        # oldest *scanned* row so filtered polls advance.
        fetch_limit = min(max(limit + 1, limit * 2), 800)
        scanned, _ = _message_rows(db, chat_id, fetch_limit, before_key=before_key)
        rows = filter_messages(scanned, chat_id, query, before, after)
        data = rows[:limit]
        truncated = len(rows) > limit
        if truncated:
            prev_key = _item_key(data[-1])
        else:
            prev_key = min((_item_key(row) for row in scanned), default=None)
        has_more = len(scanned) >= fetch_limit or truncated
        return {
            "data": data,
            "count": len(data),
            "prevCursor": format_history_cursor(prev_key) if prev_key is not None else None,
            "nextCursor": format_history_cursor(max(_item_key(row) for row in data)) if data else None,
            "hasMore": has_more,
            "hasMoreBefore": has_more,
            "direction": "backward",
            "beforeSeq": str(before_raw),
            "cursorType": "sort_seq:shard:local_id",
            "chatId": chat_id,
            "coverage": "local-profile-best-effort",
            "shardCoverage": "all-message-shards",
        }
    if chat_id:
        fetch_limit = min(max(limit + 1, limit * 2), 800)
        scanned, _ = _message_rows(db, chat_id, fetch_limit, after_key=cursor)
        # Advance over every scanned row, including rows filtered by q/time;
        # otherwise a filtered poll can return the same non-matching rows on
        # every request and never make progress.
        scanned_key = max((_item_key(row) for row in scanned), default=cursor)
        rows = filter_messages(scanned, chat_id, query, before, after)
        data = rows[:limit]
        next_key = scanned_key
        truncated = len(rows) > limit
        if cursor is not None and truncated:
            # Forward paging: resume right after the last returned row.
            next_key = _item_key(data[-1])
        page = {
            "data": data,
            "count": len(data),
            "nextCursor": (format_history_cursor(next_key) if data and next_key is not None
                           else (str(cursor_raw) if cursor is not None else None)),
            "hasMore": len(scanned) >= fetch_limit or (cursor is not None and truncated),
            "direction": "forward" if cursor is not None else "latest",
            "cursorType": "sort_seq:shard:local_id",
            "chatId": chat_id,
            "coverage": "local-profile-best-effort",
            "shardCoverage": "all-message-shards",
        }
        if cursor is None:
            # Latest page (newest first): prevCursor feeds beforeSeq= to page
            # further back.  Same rule as backward paging.
            if truncated:
                prev_key = _item_key(data[-1])
            else:
                prev_key = min((_item_key(row) for row in scanned), default=None)
            page["prevCursor"] = format_history_cursor(prev_key) if prev_key is not None else None
            page["hasMoreBefore"] = len(scanned) >= fetch_limit or truncated
        return page
    rows = history(db, payload)
    return {
        "data": rows,
        "count": len(rows),
        "nextCursor": None,
        "hasMore": False,
        "cursorType": None,
        "coverage": "local-profile-best-effort",
    }


def media(db, payload):
    """List attachment metadata for one chat; never returns attachment bytes."""
    chat_id = str(payload.get("chatId") or "").strip()
    if not chat_id:
        raise ValueError("chatId is required for media metadata")
    limit = max(1, min(int(payload.get("limit") or 50), 200))
    cursor_raw = payload.get("cursor")
    cursor = None if cursor_raw in (None, "") else int(cursor_raw)
    if cursor is not None and cursor < 0:
        raise ValueError("cursor must be a non-negative sort_seq")
    # Fix 2026-11-09 (R4): every shard holding the chat, merged by
    # (sort_seq, shard, local_id); the cursor stays a plain sort_seq.
    merged = []
    with _open_message_shards(db, chat_id) as (shards, table):
        if not shards:
            return {"data": [], "count": 0, "nextCursor": str(cursor) if cursor is not None else None,
                    "hasMore": False, "cursorType": "sort_seq", "chatId": chat_id,
                    "mediaOnly": True, "coverage": "local-profile-best-effort"}
        where = "WHERE (local_type & 255) IN (3,34,43,47,49)"
        params = []
        if cursor is not None:
            where += " AND sort_seq > ?"
            params.append(cursor)
        for rel, conn in shards:
            number = _shard_no(rel)
            rows = conn.execute(
                "SELECT local_id, local_type, real_sender_id, create_time, message_content, "
                "source, packed_info_data, sort_seq "
                f'FROM "{table}" {where} ORDER BY sort_seq ASC, local_id ASC LIMIT ?',
                [*params, limit + 1],
            ).fetchall()
            for row in rows:
                merged.append(((int(row["sort_seq"] or 0), number, int(row["local_id"] or 0)), number, row))
    merged.sort(key=lambda entry: entry[0])
    merged = merged[:limit + 1]
    data = []
    for _, number, row in merged:
        item = db._msg_row_to_dict(row)
        item["content"] = decode_message_content(row["message_content"], item.get("type") or "文本")
        item["typeCode"] = int(row["local_type"] or 0)
        metadata = _media_metadata(row, item)
        if metadata:
            item["media"] = metadata
            item["chatId"] = chat_id
            item["timestamp"] = int(row["create_time"] or 0)
            item["shard"] = number
            data.append(item)
    data = data[:limit]
    next_cursor = max((int(row.get("sort_seq") or 0) for row in data), default=cursor or 0)
    return {
        "data": data,
        "count": len(data),
        "nextCursor": str(next_cursor) if data else (str(cursor) if cursor is not None else None),
        "hasMore": len(merged) > limit,
        "cursorType": "sort_seq",
        "chatId": chat_id,
        "mediaOnly": True,
        "coverage": "local-profile-best-effort",
        "shardCoverage": "all-message-shards",
    }


def history(db, payload):
    chat_id = payload.get("chatId") or None
    limit = max(1, min(int(payload.get("limit") or 50), 200))
    query = payload.get("query") or None
    before = payload.get("before") or None
    after = payload.get("after") or None
    if chat_id:
        rows, _ = _message_rows(db, chat_id, min(max(limit * 4, limit), 800))
        return filter_messages(rows, chat_id, query, before, after)[:limit]
    output = []
    for session in db.get_sessions(40):
        user = session.get("username")
        if not user:
            continue
        rows, _ = _message_rows(db, user, min(max(limit, 20), 200))
        output.extend(filter_messages(rows, user, query, before, after))
        if len(output) >= limit * 3:
            break
    output.sort(key=lambda row: int(row.get("timestamp") or 0), reverse=True)
    return output[:limit]


SEARCH_DEFAULT_DAYS = 30
SEARCH_MAX_WINDOW_DAYS = 366
SEARCH_BUDGET_SECONDS = 70.0
SEARCH_SNIPPET_CHARS = 4000


def _chat_directory(db) -> dict:
    """Msg_<md5(username)> table name -> {chatId, name} from contact.db."""
    directory = {}
    for rel, path, _ in getattr(db, "_db_files", []):
        if os.path.basename(path) != "contact.db" or rel in set(getattr(db, "unkeyed", [])):
            continue
        conn = db._open(rel)
        try:
            for row in conn.execute("SELECT username, nick_name, remark FROM contact"):
                user = row["username"]
                if not user:
                    continue
                name = row["remark"] or row["nick_name"] or ""
                directory[_message_table_name(user)] = {"chatId": user, "chatName": name}
        finally:
            conn.close()
        break
    return directory


def search_messages(db, payload):
    """Keyword search over every local chat inside a time window (read-only).

    /v1/history?q= only filters the newest few hundred rows of one chat, and
    the chatId-less form only looks at 40 sessions.  This scans every Msg_
    table in every message shard for rows in [after, before), decodes them and
    matches q case-insensitively (text, file names, card titles, quoted and
    merged-forward XML).  Optional exact chatId / sender filters.  Bounded by a
    time budget; ``complete`` says whether every table was scanned.
    """
    query = str(payload.get("query") or "").strip()
    sender = str(payload.get("sender") or "").strip()
    if not query and not sender:
        raise ValueError("q or sender is required")
    needle = query.casefold()
    now = int(time.time())
    after = int(payload.get("after") or (now - SEARCH_DEFAULT_DAYS * 86400))
    before = int(payload.get("before") or (now + 86400))
    if before <= after:
        raise ValueError("before must be later than after")
    if before - after > SEARCH_MAX_WINDOW_DAYS * 86400:
        raise ValueError(f"time window must be at most {SEARCH_MAX_WINDOW_DAYS} days")
    limit = max(1, min(int(payload.get("limit") or 50), 200))
    chat_id = str(payload.get("chatId") or "").strip() or None
    budget = max(1.0, min(float(payload.get("budgetSeconds") or SEARCH_BUDGET_SECONDS), SEARCH_BUDGET_SECONDS))
    started = time.monotonic()
    directory = _chat_directory(db)
    wanted_table = _message_table_name(chat_id) if chat_id else None
    matches = []
    scanned_tables = scanned_rows = 0
    complete = True
    for rel in db._message_dbs():
        if not complete:
            break
        conn = db._open(rel)
        try:
            tables = [
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                )
            ]
            if wanted_table:
                tables = [name for name in tables if name == wanted_table]
            for table in tables:
                if time.monotonic() - started > budget:
                    complete = False
                    break
                rows = conn.execute(
                    "SELECT local_id, local_type, real_sender_id, create_time, "
                    "message_content, source, packed_info_data, sort_seq "
                    f'FROM "{table}" WHERE create_time >= ? AND create_time < ? '
                    "ORDER BY sort_seq DESC",
                    (after, before),
                ).fetchall()
                scanned_tables += 1
                scanned_rows += len(rows)
                if not rows:
                    continue
                senders = _shard_sender_names(conn, [row["real_sender_id"] for row in rows])
                chat = directory.get(table) or {}
                for row in rows:
                    type_name = _message_type_name(db, int(row["local_type"] or 0))
                    content = decode_message_content(row["message_content"], type_name)
                    if needle and needle not in content.casefold():
                        continue
                    sender_name = senders.get(int(row["real_sender_id"] or 0), "")
                    if sender:
                        prefix = content.split(":\n", 1)[0] if ":\n" in content[:80] else ""
                        if sender not in (sender_name, prefix):
                            continue
                    item = {
                        "chatId": chat.get("chatId"),
                        "chatName": chat.get("chatName"),
                        "table": None if chat.get("chatId") else table,
                        "local_id": int(row["local_id"] or 0),
                        "sort_seq": int(row["sort_seq"] or 0),
                        "create_time": int(row["create_time"] or 0),
                        "timestamp": int(row["create_time"] or 0),
                        "type": type_name,
                        "typeCode": int(row["local_type"] or 0),
                        "sender_id": int(row["real_sender_id"] or 0),
                        "sender_username": sender_name,
                        "senderSource": "shard-name2id" if sender_name else None,
                        "content": content[:SEARCH_SNIPPET_CHARS],
                        "contentTruncated": len(content) > SEARCH_SNIPPET_CHARS,
                    }
                    media = _media_metadata(row, {"type": type_name})
                    if media:
                        item["media"] = media
                    matches.append(item)
        finally:
            conn.close()
    matches.sort(key=lambda item: (item["create_time"], item["sort_seq"]), reverse=True)
    return {
        "data": matches[:limit],
        "count": min(len(matches), limit),
        "totalMatches": len(matches),
        "hasMore": len(matches) > limit,
        "complete": complete,
        "scannedTables": scanned_tables,
        "scannedRows": scanned_rows,
        "window": {"after": after, "before": before},
        "elapsedMs": _elapsed_ms_monotonic(started),
        "coverage": "local-profile-best-effort",
    }


def _elapsed_ms_monotonic(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# The local profile's ``sort_seq`` is monotonic per chat and is a better
# polling cursor than ``create_time`` (which can collide for several messages
# and is occasionally corrected by Weixin).  Keep this endpoint read-only and
# bounded so another machine can poll it without rescanning a whole shard.
def message_changes(db, payload):
    chat_id = str(payload.get("chatId") or "").strip()
    if not chat_id:
        raise ValueError("chatId is required for a stable message cursor")
    if len(chat_id) > 160:
        raise ValueError("chatId is too long")
    raw_cursor = payload.get("afterSeq", payload.get("cursor", 0))
    if isinstance(raw_cursor, str) and raw_cursor.startswith("s:"):
        raw_cursor = raw_cursor[2:]
    try:
        after_seq = max(0, int(raw_cursor or 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("afterSeq/cursor must be an integer sort_seq") from exc
    limit = max(1, min(int(payload.get("limit") or 100), 500))
    rows, shard = _message_rows(
        db, chat_id, limit + 1, after_sequence=after_seq
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    for row in rows:
        row["chatId"] = chat_id
        row["timestamp"] = int(row.get("create_time") or 0)
    next_cursor = after_seq
    if rows:
        next_cursor = max(int(row.get("sort_seq") or 0) for row in rows)
    watermark, _ = _latest_sort_sequence(db, chat_id)
    return {
        "chatId": chat_id,
        "data": rows,
        "count": len(rows),
        "cursor": f"s:{next_cursor}",
        "nextCursor": f"s:{next_cursor}",
        "watermark": f"s:{watermark}",
        "hasMore": has_more,
        "messageShard": shard,
        "coverage": "local-profile-best-effort",
    }


_TEXT_MESSAGE_TYPES = {
    "文本", "系统消息", "未知", "撤回消息", "引用消息", "消息",
}


def _message_type_name(db, local_type: int) -> str:
    converter = getattr(db, "_msg_type_name", None)
    if converter is None:
        try:
            from wechatauto.db import WeChatDB

            converter = WeChatDB._msg_type_name
        except Exception:
            converter = None
    if converter is not None:
        try:
            return str(converter(int(local_type)))
        except Exception:
            pass
    return f"type:{int(local_type)}"


def _blob_size(value) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    try:
        return len(bytes(value))
    except Exception:
        return len(str(value).encode("utf-8"))


def _blob_sha256(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.encode("utf-8")
    else:
        try:
            raw = bytes(value)
        except Exception:
            raw = str(value).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _attachment_rows(db, chat_id: str, limit: int,
                     after_sequence: int | None = None):
    """Read attachment metadata without returning encrypted/media payloads.

    Fix 2026-11-09 (R4): reads every shard holding the chat, merged by
    (sort_seq, shard, local_id).  Returns (rows, rel of the shard holding the
    chat's newest row, watermark = newest sort_seq over all shards).  A shard
    without the required columns is skipped (all skipped -> [] as before).
    """
    wanted = [
        "local_id", "local_type", "server_id", "real_sender_id",
        "create_time", "message_content", "source", "packed_info_data",
        "compress_content", "sort_seq",
    ]
    required = {"local_id", "local_type", "create_time", "sort_seq"}
    where = " WHERE sort_seq > ?" if after_sequence is not None else ""
    params = (int(after_sequence), int(limit)) if after_sequence is not None else (int(limit),)
    order = "ASC" if after_sequence is not None else "DESC"
    merged = []
    watermark = 0
    newest_rel, newest_seq = None, None
    with _open_message_shards(db, chat_id) as (shards, table):
        if not shards:
            return [], None, 0
        multi_shard = len(shards) > 1
        first_rel = shards[0][0]
        for rel, conn in shards:
            columns = {
                str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')
            }
            if not required.issubset(columns):
                continue
            selected = [name for name in wanted if name in columns]
            rows = conn.execute(
                "SELECT " + ", ".join(f'"{name}"' for name in selected) +
                f' FROM "{table}"{where} ORDER BY sort_seq {order}, local_id {order} LIMIT ?',
                params,
            ).fetchall()
            watermark_row = conn.execute(
                f'SELECT MAX(sort_seq) AS watermark FROM "{table}"'
            ).fetchone()
            shard_watermark = int(watermark_row["watermark"] or 0) if watermark_row else 0
            if newest_seq is None or shard_watermark > newest_seq:
                newest_rel, newest_seq = rel, shard_watermark
            watermark = max(watermark, shard_watermark)
            number = _shard_no(rel)
            for row in rows:
                key = (int(row["sort_seq"] or 0), number, int(row["local_id"] or 0))
                merged.append((key, number, row, columns))
    if newest_rel is None:
        return [], first_rel, 0
    merged.sort(key=lambda entry: entry[0], reverse=(order == "DESC"))
    merged = merged[:int(limit)]
    output = []
    file_budget = _FileLookupBudget(FILE_LISTING_HASH_BUDGET_BYTES)
    for _, number, row, columns in merged:
        local_type = int(row["local_type"] or 0)
        type_name = _message_type_name(db, local_type)
        if type_name in _TEXT_MESSAGE_TYPES:
            continue
        content = row["message_content"] if "message_content" in columns else None
        source = row["source"] if "source" in columns else None
        packed = row["packed_info_data"] if "packed_info_data" in columns else None
        compressed = row["compress_content"] if "compress_content" in columns else None
        raw_content = bytes(content) if isinstance(content, (bytes, bytearray, memoryview)) else None
        md5 = None
        if raw_content:
            match = re.search(rb'(?i)md5[=:\\"]+([0-9a-f]{32})', raw_content)
            if match:
                md5 = match.group(1).decode("ascii").lower()
        output.append({
            "chatId": chat_id,
            "localId": int(row["local_id"] or 0),
            "shard": number,
            "serverId": int(row["server_id"] or 0) if "server_id" in columns else 0,
            "type": type_name,
            "typeCode": local_type,
            "senderId": int(row["real_sender_id"] or 0) if "real_sender_id" in columns else 0,
            "createTime": int(row["create_time"] or 0),
            "sortSeq": int(row["sort_seq"] or 0),
            "sizeBytes": _blob_size(content),
            # This is the hash of the stored message_content column, not
            # a claim about the decrypted/downloaded attachment bytes.
            "storedContentSha256": _blob_sha256(content),
            "hashScope": "stored-message-content",
            "payloadMd5": md5,
            "sourceSizeBytes": _blob_size(source),
            "packedInfoSizeBytes": _blob_size(packed),
            "compressedSizeBytes": _blob_size(compressed),
            "hasPayload": content is not None,
            "metadataOnly": True,
            "downloadable": False,
        })
        try:
            _annotate_file_attachment(db, output[-1], content, file_budget)
        except Exception as exc:
            output[-1]["file"] = {"available": False, "reason": f"lookup_error:{type(exc).__name__}"}
        fetch = (output[-1].get("file") or {}).get("fetch")
        if multi_shard and fetch:
            # localId is per shard: name the shard when the chat has several.
            output[-1]["file"]["fetch"] = f"{fetch}&shard={number}"
    return output, newest_rel, watermark


def attachments(db, payload):
    chat_id = str(payload.get("chatId") or "").strip()
    if not chat_id:
        raise ValueError("chatId is required to list attachment metadata")
    if len(chat_id) > 160:
        raise ValueError("chatId is too long")
    raw_cursor = payload.get("afterSeq", payload.get("cursor"))
    if isinstance(raw_cursor, str) and raw_cursor.startswith("s:"):
        raw_cursor = raw_cursor[2:]
    after_seq = None
    if raw_cursor not in (None, ""):
        try:
            after_seq = max(0, int(raw_cursor))
        except (TypeError, ValueError) as exc:
            raise ValueError("afterSeq/cursor must be an integer sort_seq") from exc
    limit = max(1, min(int(payload.get("limit") or 100), 500))
    rows, shard, watermark = _attachment_rows(db, chat_id, limit + 1, after_seq)
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = after_seq or 0
    if rows:
        next_cursor = max(int(row["sortSeq"]) for row in rows)
    return {
        "chatId": chat_id,
        "data": rows,
        "count": len(rows),
        "cursor": f"s:{next_cursor}",
        "nextCursor": f"s:{next_cursor}",
        "watermark": f"s:{watermark}",
        "hasMore": has_more,
        "messageShard": shard,
        "coverage": "local-profile-best-effort",
        "shardCoverage": "all-message-shards",
        "payload": "metadata-only",
    }


# ---------------------------------------------------------------------------
# Received files (read-only).  Weixin saves a received file under
# <account>/msg/file/<YYYY-MM>/<title>, renaming repeats to "stem(n).ext".  The
# appmsg title is untrusted input: it is only compared against real directory
# entries of those month folders and is never joined into a path.  A file is
# reported only when its bytes match the message md5 (or, when the message
# carries no md5, its exact totallen); anything else is a refusal with a reason.
# ---------------------------------------------------------------------------
FILE_FETCH_MAX_BYTES = 50 * 1024 * 1024
FILE_LISTING_HASH_BUDGET_BYTES = 256 * 1024 * 1024
FILE_LOOKUP_MAX_CANDIDATES = 64
FILE_CHAT_ID_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
FILE_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_HEX_MD5_RE = re.compile(r"[0-9a-f]{32}")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class _FileLookupBudget:
    """Per-call md5 memo, directory cache and optional hashing budget."""

    def __init__(self, limit_bytes: int | None = None):
        self.limit_bytes = limit_bytes
        self.hashed_bytes = 0
        self._md5: dict[str, str] = {}
        self._dirs: dict[str, list] = {}

    def md5(self, path: str, size: int) -> str | None:
        key = os.path.normcase(path)
        if key in self._md5:
            return self._md5[key]
        if self.limit_bytes is not None and self.hashed_bytes + size > self.limit_bytes:
            return None
        digest = hashlib.md5(usedforsecurity=False)
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        self.hashed_bytes += size
        self._md5[key] = digest.hexdigest()
        return self._md5[key]

    def entries(self, directory: str) -> list:
        key = os.path.normcase(directory)
        if key not in self._dirs:
            rows = []
            try:
                with os.scandir(directory) as scan:
                    for entry in scan:
                        try:
                            stat = entry.stat(follow_symlinks=False)
                            regular = entry.is_file(follow_symlinks=False)
                            link = entry.is_symlink()
                        except OSError:
                            continue
                        reparse = bool(
                            getattr(stat, "st_file_attributes", 0)
                            & _FILE_ATTRIBUTE_REPARSE_POINT
                        )
                        rows.append((entry.name, entry.path, int(stat.st_size),
                                     regular and not link and not reparse))
            except OSError:
                rows = []
            self._dirs[key] = rows
        return self._dirs[key]


def _path_within(path: str, root: str) -> bool:
    """True when the resolved path is strictly inside the resolved root."""
    try:
        real_path = os.path.normcase(os.path.realpath(path))
        real_root = os.path.normcase(os.path.realpath(root))
        return real_path != real_root and os.path.commonpath([real_path, real_root]) == real_root
    except (OSError, ValueError):
        return False


def _file_message_info(content) -> dict | None:
    """Parse an appmsg body into {appType,title,md5,totalLen}; None if not appmsg."""
    import xml.etree.ElementTree as ElementTree

    text = decode_message_content(content, "文件")
    starts = [index for index in (text.find("<?xml"), text.find("<msg"), text.find("<appmsg"))
              if index >= 0]
    if not starts:
        return None
    # Group rows carry a "sender:\n" prefix before the XML document.
    body = text[min(starts):]
    root = None
    for candidate in (body, body[:body.rfind("</msg>") + 6] if "</msg>" in body else None):
        if not candidate:
            continue
        try:
            root = ElementTree.fromstring(candidate)
            break
        except ElementTree.ParseError:
            continue
    if root is None:
        return None
    appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        return None
    md5 = (appmsg.findtext("md5") or "").strip().lower()
    total = None
    attach = appmsg.find("appattach")
    if attach is not None:
        raw_total = (attach.findtext("totallen") or "").strip()
        if raw_total.isdigit():
            total = int(raw_total)
    return {
        "appType": (appmsg.findtext("type") or "").strip(),
        "title": (appmsg.findtext("title") or "").strip(),
        "md5": md5 if _HEX_MD5_RE.fullmatch(md5) else None,
        "totalLen": total,
    }


def _file_month_dirs(create_time: int) -> list[str]:
    """The message's local month first, then the previous and next month."""
    local = time.localtime(int(create_time))
    months = []
    for delta in (0, -1, 1):
        year, month = local.tm_year, local.tm_mon + delta
        if month == 0:
            year, month = year - 1, 12
        elif month == 13:
            year, month = year + 1, 1
        months.append(f"{year:04d}-{month:02d}")
    return months


def _file_refusal(status: int, reason: str, message: str, **extra) -> dict:
    return {"found": False, "status": status, "reason": reason, "message": message, **extra}


def _locate_message_file(db, create_time: int, info: dict,
                         budget: _FileLookupBudget) -> dict:
    """Find the one local file whose bytes match a type=6 appmsg."""
    title = str(info.get("title") or "")
    expected_md5 = info.get("md5")
    total = info.get("totalLen")
    base = {"fileName": title or None, "expectedSizeBytes": total}
    if (not title or len(title) > 240 or FILE_UNSAFE_NAME_RE.search(title)
            or title.strip(" .") == "" or title != title.rstrip(" .")):
        return _file_refusal(404, "unsafe_file_name",
                             "The message file name cannot be mapped to a local file safely", **base)
    if total is not None and total > FILE_FETCH_MAX_BYTES:
        return _file_refusal(413, "too_large",
                             f"The file is {total} bytes; the limit is {FILE_FETCH_MAX_BYTES}", **base)
    if not expected_md5 and total is None:
        return _file_refusal(404, "no_checksum",
                             "The message has neither md5 nor totallen, so a local file cannot be verified", **base)
    account_dir = getattr(db, "account_dir", None)
    if not account_dir:
        return _file_refusal(503, "profile_unavailable", "The Weixin account folder is unknown", **base)
    root = os.path.realpath(os.path.join(str(account_dir), "msg", "file"))
    months = _file_month_dirs(create_time)
    base["searchedMonths"] = months
    stem, ext = os.path.splitext(title)
    pattern = re.compile(
        re.escape(stem.casefold()) + r"(?:\((\d{1,4})\))?" + re.escape(ext.casefold())
    )
    candidates = []
    unsafe = 0
    for rank, month in enumerate(months):
        directory = os.path.join(root, month)
        if not os.path.isdir(directory) or not _path_within(directory, root):
            continue
        for name, path, size, regular in budget.entries(directory):
            match = pattern.fullmatch(name.casefold())
            if not match:
                continue
            if not regular or not _path_within(path, root):
                unsafe += 1
                continue
            variant = int(match.group(1)) if match.group(1) else 0
            candidates.append((rank, variant, month, name, path, size))
    if len(candidates) > FILE_LOOKUP_MAX_CANDIDATES:
        return _file_refusal(404, "ambiguous",
                             f"{len(candidates)} same-name files exist; refusing to pick one",
                             candidates=len(candidates), **base)
    if not candidates:
        if unsafe:
            return _file_refusal(404, "unsafe_candidate",
                                 "Only links or reparse points carry this name; they are never read",
                                 **base)
        return _file_refusal(404, "not_downloaded",
                             "No local copy under msg/file for this message; Weixin has not downloaded it",
                             candidates=0, **base)
    matches, mismatched, oversize, skipped, unreadable = [], 0, [], 0, 0
    for rank, variant, month, name, path, size in sorted(candidates):
        if size > FILE_FETCH_MAX_BYTES:
            if total is None or size == total:
                oversize.append(size)
            else:
                mismatched += 1
            continue
        if total is not None and size != total:
            mismatched += 1
            continue
        try:
            digest = budget.md5(path, size)
        except OSError:
            unreadable += 1
            continue
        if digest is None:
            skipped += 1
            continue
        if expected_md5 and digest != expected_md5:
            mismatched += 1
            continue
        matches.append({"storedName": name, "month": month, "sizeBytes": size,
                        "md5": digest, "path": path})
    if matches and not expected_md5 and (unreadable or skipped):
        # Size-only matching needs every same-size candidate hashed to rule
        # out a second copy with different contents.
        return _file_refusal(503, "unreadable" if unreadable else "verification_skipped",
                             "Not every same-size local file could be hashed; retry or fetch directly",
                             candidates=len(candidates), **base)
    if matches:
        if len({item["md5"] for item in matches}) > 1:
            return _file_refusal(404, "ambiguous",
                                 f"{len(matches)} local files match the message size with different contents",
                                 candidates=len(candidates), **base)
        chosen = matches[0]
        return {
            "found": True,
            "fileName": title,
            "storedName": chosen["storedName"],
            "month": chosen["month"],
            "sizeBytes": chosen["sizeBytes"],
            "md5": chosen["md5"],
            "matchedBy": "md5" if expected_md5 else "size",
            "identicalCopies": len(matches),
            "candidates": len(candidates),
            "path": chosen["path"],
            "fileRoot": root,
        }
    if oversize:
        return _file_refusal(413, "too_large",
                             f"The local file is {max(oversize)} bytes; the limit is {FILE_FETCH_MAX_BYTES}",
                             **base)
    if unreadable:
        return _file_refusal(503, "unreadable",
                             f"{unreadable} same-name local file(s) could not be read; retry later",
                             candidates=len(candidates), **base)
    if skipped:
        return _file_refusal(503, "verification_skipped",
                             "Hash budget for this listing was spent; fetch the file directly",
                             candidates=len(candidates), **base)
    return _file_refusal(404, "checksum_mismatch",
                         f"{mismatched} local file(s) carry this name but none matches the message "
                         + ("md5" if expected_md5 else "size"),
                         candidates=len(candidates), **base)


def _validate_file_chat_id(chat_id: str) -> str:
    chat_id = str(chat_id or "").strip()
    if not FILE_CHAT_ID_RE.fullmatch(chat_id) or ".." in chat_id:
        raise ValueError("chatId must be an exact Weixin chat id")
    return chat_id


MEDIA_FETCH_DIR = RUNTIME_HOME / "state" / "media-fetch"
MEDIA_KINDS = {3: "image", 34: "voice", 43: "video"}


def _image_aes_key(md, db):
    """Image AES key without the library's 120 s "open an image" memory wait.

    Order: persisted key -> cfgDword derivation (deterministic, verified on a real
    .dat header) -> give up.  A derived key is persisted for later calls.
    """
    key = md._load_persisted_key()
    if key:
        return key
    from wechatauto import db as dbmod
    for pid in db._find_weixin_pids():
        try:
            found = dbmod.extract_master_key_from_cfg(pid)
        except Exception:
            found = None
        if not found or not found[1] or found[2] != db.wxid:
            continue
        aes_key, _ = md.derive_image_keys(found[1], db.wxid)
        if md._validate_key(aes_key):
            md._persist_key(aes_key)
            return aes_key
    return None


HEVC_START_CODE = b"\x00\x00\x00\x01"
HEVC_NAL_VPS = 32


def _wxgf_primary_hevc(data: bytes):
    """Return the main HEVC Annex-B stream inside a wxgf container.

    A wxgf picture may hold several independent streams, each starting with a
    VPS NAL.  Observed 2026-10-27 on Weixin 4.1.15: PNG screenshots stored as
    [~200-byte stream][real picture stream]; decoding from the first start code
    yields a blank white frame.  Pick the largest VPS-delimited stream.
    """
    data = bytes(data or b"")
    first = data.find(HEVC_START_CODE)
    if first < 0:
        return None
    starts = []
    index = first
    while index >= 0:
        if index + 4 < len(data) and ((data[index + 4] >> 1) & 0x3F) == HEVC_NAL_VPS:
            starts.append(index)
        index = data.find(HEVC_START_CODE, index + 4)
    if len(starts) <= 1:
        return data[first:]
    bounds = starts + [len(data)]
    segments = [data[a:b] for a, b in zip(bounds, bounds[1:])]
    return max(segments, key=len)


def media_fetch(db, payload):
    """Materialise one received image/voice/video message into MEDIA_FETCH_DIR."""
    from wechatauto import MediaDownloader

    chat_id = _validate_file_chat_id(payload.get("chatId"))
    try:
        local_id = int(payload.get("localId"))
    except (TypeError, ValueError) as exc:
        raise ValueError("localId must be a positive integer") from exc
    if local_id < 1:
        raise ValueError("localId must be a positive integer")
    ids = {"chatId": chat_id, "localId": local_id}
    MEDIA_FETCH_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in MEDIA_FETCH_DIR.iterdir():
        try:
            if old.is_file() and now - old.stat().st_mtime > 600:
                old.unlink()
        except OSError:
            pass
    # Fix 2026-11-09 (R4): find the row in every shard; the library reads the
    # first shard only, so a row in another shard is served with that shard
    # moved to the front (and verified through the library's own lookup).
    shard = _payload_shard(payload)
    hits, primary, _ = _rows_by_local_id(
        db, chat_id, local_id, "local_id, local_type, create_time, server_id", shard)
    hit, reason = _pick_local_id_hit(
        hits, primary, lambda found: int(found["local_type"] or 0) in MEDIA_KINDS)
    if reason == "not_found":
        return {"found": False, "status": 404, "reason": "message_not_found", **ids}
    if reason == "wrong_kind":
        first = next((item for item in hits if item[0] == primary), hits[0])
        return {"found": False, "status": 404, "reason": "not_media_message",
                "localType": int(first[2]["local_type"] or 0), **ids}
    if reason == "ambiguous":
        return {"found": False, "status": 409, "reason": "ambiguous_local_id",
                "candidateShards": sorted(item[0] for item in hits), **ids}
    number, rel, chosen = hit
    shard_info = {"shard": number}
    if len(hits) > 1:
        # Other shards hold this localId too (as a different kind).
        shard_info["candidateShards"] = sorted(item[0] for item in hits)
    with _prefer_message_shard(db, rel):
        return _media_fetch_row(db, MediaDownloader, chat_id, local_id, chosen, ids, shard_info)


def _media_fetch_row(db, MediaDownloader, chat_id, local_id, chosen, ids, shard_info):
    row = db.get_message_row(chat_id, local_id)
    if not row:
        return {"found": False, "status": 404, "reason": "message_not_found", **ids}
    if (int(row["local_type"] or 0) != int(chosen["local_type"] or 0)
            or int(row["create_time"] or 0) != int(chosen["create_time"] or 0)
            or int(row["server_id"] or 0) != int(chosen["server_id"] or 0)):
        # The library resolved a different row than the shard lookup did.
        return {"found": False, "status": 409, "reason": "shard_mismatch", **shard_info, **ids}
    local_type = int(row["local_type"] or 0)
    kind = MEDIA_KINDS.get(local_type)
    if kind is None:
        return {"found": False, "status": 404, "reason": "not_media_message", "localType": local_type, **ids}
    md = MediaDownloader(db, save_dir=str(MEDIA_FETCH_DIR))
    # wxgf screenshots carry two HEVC streams (a tiny mask/alpha layer first,
    # then the picture); the library decoded the first one into a blank image.
    md._extract_hevc = _wxgf_primary_hevc
    out_dir = str(MEDIA_FETCH_DIR)
    if kind == "image":
        aes_key = _image_aes_key(md, db)
        if not aes_key:
            return {"found": False, "status": 503, "reason": "image_key_unavailable", "kind": kind, **ids}
        path = md.download_image(chat_id, local_id, out_dir, aes_key=aes_key)
    elif kind == "video":
        path = md.download_video(chat_id, local_id, out_dir)
    else:
        path = md.download_voice(chat_id, local_id, out_dir)
    if not path or not os.path.isfile(path):
        return {"found": False, "status": 404, "reason": "not_downloaded", "kind": kind, **ids}
    with open(path, "rb") as handle:
        digest = hashlib.md5(handle.read(), usedforsecurity=False).hexdigest()
    name = os.path.basename(path)
    return {
        "found": True, "path": path, "kind": kind, "fileName": name,
        "thumbnail": "_thumb" in name, "sizeBytes": os.path.getsize(path), "md5": digest,
        "createTime": int(row["create_time"] or 0), **shard_info, **ids,
    }


def file_lookup(db, payload):
    """Resolve one received type=6 file message to a verified local file."""
    chat_id = _validate_file_chat_id(payload.get("chatId"))
    try:
        local_id = int(payload.get("localId"))
    except (TypeError, ValueError) as exc:
        raise ValueError("localId must be a positive integer") from exc
    if local_id < 1:
        raise ValueError("localId must be a positive integer")
    ids = {"chatId": chat_id, "localId": local_id}
    shard = _payload_shard(payload)
    # The message is looked up only inside this chat's own tables (every shard,
    # fix 2026-11-09), so the caller's chatId is necessarily its chat.
    hits, primary, has_table = _rows_by_local_id(
        db, chat_id, local_id, "local_id, local_type, create_time, message_content", shard)
    if not has_table:
        return _file_refusal(404, "chat_not_found", "The chat has no local message table", **ids)

    def file_info(row):
        if (int(row["local_type"] or 0) & 0xFF) != 49:
            return None
        info = _file_message_info(row["message_content"])
        return info if info and info.get("appType") == "6" else None

    hit, reason = _pick_local_id_hit(hits, primary, lambda row: file_info(row) is not None)
    if reason == "not_found":
        return _file_refusal(404, "message_not_found", "No message with this localId in this chat", **ids)
    if reason == "wrong_kind":
        return _file_refusal(404, "not_file_message", "The message is not a type=6 file message", **ids)
    if reason == "ambiguous":
        return _file_refusal(409, "ambiguous_local_id",
                             "This localId names file messages in several shards; pass shard",
                             candidateShards=sorted(item[0] for item in hits), **ids)
    number, _, row = hit
    info = file_info(row)
    result = _locate_message_file(db, int(row["create_time"] or 0), info, _FileLookupBudget())
    result.update(ids)
    result["createTime"] = int(row["create_time"] or 0)
    result["shard"] = number
    if len(hits) > 1:
        result["candidateShards"] = sorted(item[0] for item in hits)
    return result


def _annotate_file_attachment(db, item: dict, content, budget: _FileLookupBudget) -> None:
    """Mark a listed type=6 file downloadable once its local copy verifies."""
    from urllib.parse import quote

    if not getattr(db, "account_dir", None) or (int(item.get("typeCode") or 0) & 0xFF) != 49:
        return
    info = _file_message_info(content)
    if not info or info.get("appType") != "6":
        return
    found = _locate_message_file(db, int(item.get("createTime") or 0), info, budget)
    item["fileName"] = info.get("title") or None
    if found.get("found"):
        item["downloadable"] = True
        item["file"] = {
            key: found[key]
            for key in ("fileName", "storedName", "sizeBytes", "md5", "matchedBy")
        }
        item["file"]["fetch"] = (
            f"/v1/files?chatId={quote(str(item['chatId']), safe='@')}&localId={int(item['localId'])}"
        )
    else:
        item["file"] = {
            "fileName": found.get("fileName"),
            "available": False,
            "reason": found.get("reason"),
        }


GROUP_TITLE_SEPARATOR = "、"


def _group_title_parts(title) -> list[str]:
    """Split the first line of a Weixin chat title on 、, stripping whitespace.

    Session cells carry a multi-line Name (title, flags, preview, time), so
    only the first line is the title.  Empty parts are kept so that a title
    such as ``甲、、乙`` or a trailing separator never matches.
    """
    lines = str(title or "").splitlines()
    first_line = lines[0] if lines else ""
    return [part.strip() for part in first_line.split(GROUP_TITLE_SEPARATOR)]


def _split_group_title(title) -> set[str]:
    """The set of names in an unnamed-group title such as ``甲、乙、丙``."""
    return set(_group_title_parts(title))


def _group_title_matches(title, member_names) -> bool:
    """Exact, order-insensitive identity for an unnamed group title (C-01).

    The title must name exactly the expected members: no superset, no subset,
    no truncation, no substring overlap.  The multiset check also keeps a
    duplicated display name from matching a smaller group.
    """
    expected = [str(name).strip() for name in member_names]
    if len(set(expected)) < 2:
        return False
    parts = _group_title_parts(title)
    return _split_group_title(title) == set(expected) and sorted(parts) == sorted(expected)


def _group_identity_names(target: dict) -> list[str]:
    """Validate a group target before any UI action, failing closed.

    A named group is identified by its exact title; an unnamed group by the
    exact set of its other members' names (C-01).
    """
    if "groupTitle" in target:
        title = str(target.get("groupTitle") or "").strip()
        if not title or "\n" in title:
            raise SendOperationError(
                "group identity not exact: the group title is empty",
                stage="target_identity",
                dispatch_attempted=False,
            )
        conflict = target.get("identityConflict")
        if conflict:
            raise SendOperationError(
                f"group identity ambiguous: {conflict}",
                stage="target_identity",
                dispatch_attempted=False,
            )
        return []
    raw = [str(item) for item in (target.get("memberNames") or [])]
    names = [item.strip() for item in raw]
    if not names or any(not name or GROUP_TITLE_SEPARATOR in name for name in names):
        raise SendOperationError(
            "group identity not exact: a member display name is empty or contains 、",
            stage="target_identity",
            dispatch_attempted=False,
        )
    if len(set(names)) < 2:
        raise SendOperationError(
            "two-person group identity ambiguous: an unnamed group needs at least "
            "two distinct other member names to be told apart from a personal chat",
            stage="target_identity",
            dispatch_attempted=False,
        )
    conflict = target.get("identityConflict")
    if conflict:
        raise SendOperationError(
            f"group identity ambiguous: {conflict}",
            stage="target_identity",
            dispatch_attempted=False,
        )
    return names


def _chat_input_title(name) -> str:
    """The chat title in a chat input's Name, without Weixin's input hint."""
    name = str(name or "")
    for hint in CHAT_INPUT_NAME_HINTS:
        if name.endswith(hint) and len(name) > len(hint):
            return name[:-len(hint)]
    return name


def _chat_title_matches(name, expected) -> bool:
    """Exact personal-chat identity check for a chat input Name (fix 2026-11-09).

    Navigation (_open_chat_window_message / _find_exact_search_item) compares
    _norm_name forms; target_verify used to compare the raw title, so a remark
    with outer whitespace or U+FE0F opened correctly and was then refused.
    Both sides now get the same _norm_name normalisation.  Still whole-string
    equality only (no substring/prefix match), and an empty title never matches.
    """
    wanted = _name_forms(expected)
    return bool(wanted) and _norm_name(_chat_input_title(name)) in wanted


def _personal_title_matches(name, target: dict) -> bool:
    """True when the open chat input is this personal target.

    Session cells often show the remark while the chat input Name shows the
    nickname (2026-12-01).  ``expectedNames`` therefore adds the nickname, but
    resolve_send_target records it only when no other chat can carry it.
    """
    names = [target.get("expectedName")]
    names.extend(target.get("expectedNames") or [])
    seen = set()
    for expected in names:
        key = _norm_name(expected)
        if not key or key in seen:
            continue
        seen.add(key)
        if _chat_title_matches(name, expected):
            return True
    return False


NAV_DEBUG_MAX_BYTES = 1024 * 1024  # the diagnostics hold contact names: start over beyond this


def _debug_nav_dump(driver, window, target, **extra) -> None:
    """Write one navigate diagnostic (titles only; never message text)."""
    try:
        from datetime import datetime, timezone
        home = Path(os.environ.get("WECHAT_GATEWAY_HOME") or Path(__file__).resolve().parent.parent)
        path = home / "state" / "nav-debug.jsonl"
        rec = {"ts": datetime.now(timezone.utc).isoformat(), **extra}
        rec["expectedName"] = target.get("expectedName")
        rec["expectedNames"] = target.get("expectedNames")
        fresh = driver._chat_input(window) if driver is not None and window is not None else None
        if fresh is None:
            rec["input"] = None
        else:
            raw = str(fresh.Name or "")
            rec["input"] = {
                "name": raw,
                "hex": raw.encode("utf-8").hex(),
                "title": _chat_input_title(raw),
                "className": str(fresh.ClassName or ""),
                "automationId": str(fresh.AutomationId or ""),
                "personalMatch": _personal_title_matches(raw, target),
            }
        path.parent.mkdir(parents=True, exist_ok=True)
        full = path.exists() and path.stat().st_size >= NAV_DEBUG_MAX_BYTES
        with path.open("w" if full else "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        return


def _group_target_matches(title, target: dict) -> bool:
    """Exact identity of a Weixin chat title (cell or input Name) for a group target."""
    if "groupTitle" in target:
        lines = str(title or "").splitlines()
        first_line = lines[0].strip() if lines else ""
        return bool(first_line) and first_line == str(target.get("groupTitle") or "").strip()
    return _group_title_matches(title, _group_identity_names(target))


def _name_used_elsewhere(conn, username: str, name: str) -> bool:
    """True when another contact or group has ``name`` as its remark or nickname.

    Names are compared the way titles are (_name_forms).  A nickname counts even
    behind a remark, because a chat input may show it.
    """
    wanted = _name_forms(name)
    return any(
        not wanted.isdisjoint(_name_forms(row[0]) | _name_forms(row[1]))
        for row in conn.execute("SELECT remark, nick_name FROM contact WHERE username<>?", (username,))
    )


def _named_group_conflict(conn, receiver: str, title: str, self_username=None):
    """Why a named group's title cannot identify ``receiver`` uniquely, or None.

    Any other chat (person or group) shown under the same title would make the
    session cell and the open chat ambiguous.  Lookup failures fail closed.
    """
    try:
        if _name_used_elsewhere(conn, receiver, title):
            return "another chat has the same title"
        if _titles_unnamed_group(conn, title, self_username):
            return "an unnamed group is titled with the same member names"
    except Exception as exc:
        return f"identity collision check failed ({type(exc).__name__})"
    return None


def _group_identity_conflict(conn, receiver: str, room_id, display_names, self_username):
    """Why the unnamed-group title cannot identify ``receiver`` uniquely, or None.

    Weixin titles an unnamed group with its other members' names joined by 、.
    Another group with the same member names, or a chat whose own name splits
    into the same names, shows the same title, so the UI cannot tell them
    apart.  Any lookup failure is reported as a conflict (fail closed).
    """
    expected = sorted(str(name).strip() for name in display_names)
    try:
        members_by_room = {}
        for item in conn.execute(
            "SELECT m.room_id, c.username, c.nick_name, c.remark "
            "FROM chatroom_member m JOIN contact c ON c.id=m.member_id"
        ):
            if item["room_id"] == room_id or item["username"] == self_username:
                continue
            members_by_room.setdefault(item["room_id"], []).append(
                str(item["remark"] or item["nick_name"] or item["username"]).strip()
            )
        for names in members_by_room.values():
            if sorted(names) == expected:
                return "another group has the same member names"
        for item in conn.execute(
            "SELECT username, nick_name, remark FROM contact "
            "WHERE username<>? AND (remark LIKE ? OR nick_name LIKE ?)",
            (receiver, "%" + GROUP_TITLE_SEPARATOR + "%", "%" + GROUP_TITLE_SEPARATOR + "%"),
        ):
            for title in (item["remark"], item["nick_name"]):
                if title and sorted(_group_title_parts(title)) == expected:
                    return "another chat is titled with the same member names"
    except Exception as exc:
        return f"identity collision check failed ({type(exc).__name__})"
    return None


# Custom WeChat IDs (微信号): a username that is not an auto-assigned wxid_
# is the account's own searchable ID.  Only callers that later verify the
# profile card's 微信号 (agentx profile-dialog writes) may search by it.
CUSTOM_WECHAT_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{4,19}")
NON_SEARCHABLE_USERNAMES = frozenset({
    "filehelper", "weixin", "fmessage", "medianote", "floatbottle", "qmessage",
    "qqmail", "tmessage", "newsapp", "notifymessage", "officialaccounts",
})


def custom_wechat_id(username) -> str:
    """Return ``username`` when it is a user-chosen 微信号, else ""."""
    user = str(username or "")
    if (not user or user.startswith(("wxid_", "gh_")) or "@" in user
            or user.lower() in NON_SEARCHABLE_USERNAMES
            or not CUSTOM_WECHAT_ID_RE.fullmatch(user)):
        return ""
    return user


def _usernames_with_session(db, usernames) -> set[str] | None:
    """Which of ``usernames`` have a chat session; None when session.db cannot tell."""
    users = list(usernames)
    found = None
    for rel, path, _ in db._db_files:
        if os.path.basename(path) != "session.db" or rel in set(db.unkeyed):
            continue
        sconn = None
        try:
            sconn = db._open(rel)
            marks = ",".join("?" * len(users))
            rows = sconn.execute(
                f"SELECT username FROM SessionTable WHERE username IN ({marks})", users).fetchall()
        except Exception:  # unreadable session.db, sqlcipher or schema differences: stay strict
            return None
        finally:
            if sconn is not None:
                sconn.close()
        found = (found or set()) | {str(row[0]) for row in rows}
    return found


def _titles_unnamed_group(conn, name: str, self_username) -> bool:
    """True when a group without a name of its own is titled ``name`` (unreadable = True).

    Weixin titles such a group with its other members' names joined by 、.  A
    person's nickname or the name of another group may read the same.
    """
    wanted = [sorted(_group_title_parts(form)) for form in _name_forms(name) if GROUP_TITLE_SEPARATOR in form]
    if not wanted:
        return False
    try:
        rooms = {}
        for room_id, member, remark, nickname in conn.execute(
            "SELECT m.room_id, c.username, c.remark, c.nick_name FROM chatroom_member m "
            "JOIN contact c ON c.id=m.member_id JOIN chat_room r ON r.id=m.room_id "
            "LEFT JOIN contact g ON g.username=r.username "
            "WHERE COALESCE(NULLIF(g.remark,''),g.nick_name,'')=''"
        ):
            if member != self_username:  # a member's own name may contain 、 too
                rooms.setdefault(room_id, []).extend(_group_title_parts(_norm_name(remark or nickname or member)))
        return any(sorted(parts) in wanted for parts in rooms.values())
    except Exception:
        return True


def _names_other_chats_use(db, conn, username: str, names) -> tuple[set[str], set[str]]:
    """Which of ``names`` another chat could be titled with: (shown, hidden).

    Right before a send the title of the open chat is the only proof of who it
    is, so a name counts as proof only while no other chat can carry it.  Names
    are compared the way titles are (_name_forms).  ``shown``: another contact or
    group is displayed under the name (a group without a name of its own shows
    its members' names).  ``hidden``: somebody displayed under a
    remark has it as nickname or 微信号, which a chat input may show instead.
    Group members who are not friends (local_type 3) and have no session have no
    chat window and do not count; if that cannot be read, everybody counts.
    """
    wanted = {name: _name_forms(name) for name in names}
    forms_of_interest = set().union(*wanted.values())
    typed = "local_type" in {row[1] for row in conn.execute("PRAGMA table_info(contact)")}
    hits = []  # (name, displayed under it, username when a non-friend group member)
    for row in conn.execute(
        "SELECT username, remark, nick_name, alias, " + ("local_type" if typed else "NULL")
        + " FROM contact WHERE username<>?", (username,)
    ):
        others = [value for value in row[1:4] if str(value or "").strip()]
        stranger = str(row[0]) if int(row[4] or 0) == 3 else None
        for index, other in enumerate(others):
            forms = _name_forms(other)
            if forms.isdisjoint(forms_of_interest):
                continue
            hits.extend((name, index == 0, stranger) for name, mine in wanted.items() if forms & mine)
    strangers = {user for _, _, user in hits if user}
    sessions = _usernames_with_session(db, strangers) if strangers else set()
    windowless = set() if sessions is None else strangers - sessions
    shown = {name for name, displayed, user in hits if displayed and user not in windowless}
    listed = [name for name in names if GROUP_TITLE_SEPARATOR in name]
    if listed:
        try:
            self_username = db.get_self_info().get("username")
        except Exception:  # without it no group title can be worked out: every one may match
            shown |= set(listed)
        else:
            shown |= {name for name in listed if _titles_unnamed_group(conn, name, self_username)}
    hidden = {name for name, displayed, user in hits if not displayed and user not in windowless}
    return shown, hidden


def _only_searchable_with_name(db, conn, username: str, display: str) -> bool:
    """True when ``username`` is a friend and every other contact shown as ``display``
    (trimmed) is a non-friend group member (local_type 3) with no chat session.

    Weixin search lists friends under 联系人 and chats under 最常使用/最近使用; such a
    group member appears in neither.  Any other kind of clash, an unreadable
    session.db, or a contact.db without local_type keeps the strict refusal.
    """
    name = str(display or "").strip()
    if not name:
        return False
    try:
        rows = conn.execute(
            "SELECT username, local_type FROM contact "
            "WHERE TRIM(COALESCE(NULLIF(remark,''),nick_name))=?", (name,),
        ).fetchall()
    except Exception:  # sqlcipher or schema differences: stay strict
        return False
    mine = [r for r in rows if r["username"] == username]
    others = [r["username"] for r in rows if r["username"] != username]
    if len(mine) != 1 or int(mine[0]["local_type"] or 0) != 1 or not others:
        return False
    if any(int(r["local_type"] or 0) != 3 for r in rows if r["username"] != username):
        return False
    return _usernames_with_session(db, others) == set()


FILEHELPER_PREPARED_PATH = RUNTIME_HOME / "state" / "last-filehelper-prepared.json"
DRAFT_BACKUP_DIR = RUNTIME_HOME / "state" / "draft-backups"
ARCHIVE_DB_PATH = RUNTIME_HOME / "state" / "wechat-archive.sqlite3"
FILEHELPER_PREPARED_MAX = 8


def _filehelper_sha256_variants(text: str) -> list[str]:
    norm_nl = text.replace("\r\n", "\n").replace("\r", "\n")
    vals = [text] if norm_nl == text else [text, norm_nl]
    return [hashlib.sha256(v.encode("utf-8")).hexdigest() for v in vals]


def _record_filehelper_prepared(text: str) -> None:
    """Persist the last few gateway-prepared filehelper texts for safe stale-draft recovery."""
    try:
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        items = []
        if FILEHELPER_PREPARED_PATH.exists():
            try:
                loaded = json.loads(FILEHELPER_PREPARED_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    items = [x for x in loaded if isinstance(x, dict)]
            except Exception:
                items = []
        items = [x for x in items if x.get("sha256") != sha]
        items.append({"sha256": sha, "text": text, "at": now_iso})
        items = items[-FILEHELPER_PREPARED_MAX:]
        FILEHELPER_PREPARED_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = FILEHELPER_PREPARED_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, FILEHELPER_PREPARED_PATH)
    except Exception:
        pass


def _match_gateway_filehelper_draft(draft: str) -> dict | None:
    """Return match metadata iff ``draft`` exactly matches a gateway-prepared filehelper message.

    User-typed notes in filehelper will never match and remain strictly protected.
    """
    if not draft:
        return None
    hashes = _filehelper_sha256_variants(draft)
    hash_set = set(hashes)
    try:
        if FILEHELPER_PREPARED_PATH.exists():
            loaded = json.loads(FILEHELPER_PREPARED_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                for entry in reversed(loaded):
                    if not isinstance(entry, dict):
                        continue
                    prev_text = str(entry.get("text") or "")
                    prev_sha = str(entry.get("sha256") or "")
                    if prev_sha in hash_set or (prev_text and matches_prepared_text(draft, prev_text)):
                        return {"source": "last-filehelper-prepared", "sha256": prev_sha or hashes[0], "at": entry.get("at")}
    except Exception:
        pass
    try:
        if ARCHIVE_DB_PATH.exists():
            import sqlite3
            con = sqlite3.connect(f"file:{ARCHIVE_DB_PATH}?mode=ro", uri=True, timeout=1.0)
            try:
                placeholders = ",".join("?" for _ in hashes)
                row = con.execute(
                    f"SELECT idempotency_key, body_sha256, updated_at FROM outbound_requests "
                    f"WHERE receiver='filehelper' AND status='indeterminate' AND body_sha256 IN ({placeholders}) "
                    f"ORDER BY updated_at DESC LIMIT 1",
                    hashes,
                ).fetchone()
                if row is not None:
                    return {"source": "outbound_indeterminate", "key": str(row[0]), "sha256": str(row[1]), "at": str(row[2] or "")}
            finally:
                con.close()
    except Exception:
        pass
    return None


def _backup_and_clear_filehelper_draft(input_control, draft: str, reason: str, match: dict | None = None) -> dict:
    """Backup a verified gateway-originated filehelper draft and clear the compose box."""
    sha = hashlib.sha256(draft.encode("utf-8")).hexdigest()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    safe_reason = re.sub(r"[^a-zA-Z0-9_-]+", "-", reason)[:24] or "draft"
    backup_name = f"filehelper-draft-{stamp}-{safe_reason}-{sha[:8]}.txt"
    try:
        DRAFT_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        (DRAFT_BACKUP_DIR / backup_name).write_text(draft, encoding="utf-8")
        meta = {
            "backedUpAt": stamp, "reason": reason, "sha256": sha,
            "length": len(draft), "match": match,
        }
        (DRAFT_BACKUP_DIR / (backup_name + ".json")).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        backup_name = ""
    cleared = False
    try:
        input_control.GetLegacyIAccessiblePattern().SetValue("")
        vr = input_control.GetValuePattern()
        deadline = time.time() + 0.6
        while time.time() < deadline:
            if vr.Value == "":
                cleared = True
                break
            time.sleep(0.05)
    except Exception:
        cleared = False
    return {
        "cleared": cleared, "backup": backup_name, "sha256": sha[:16],
        "reason": reason, "source": (match or {}).get("source"),
    }


def _display_name_clash(db, username: str, display: str) -> bool:
    """True when another contact/group may be titled ``display`` (unreadable = True)."""
    checked = False
    files = getattr(db, "_db_files", None)
    if files is None:  # test doubles without a profile
        return False
    for rel, path, _ in files:
        if os.path.basename(path) != "contact.db" or rel in set(getattr(db, "unkeyed", ()) or ()):
            continue
        conn = None
        try:
            conn = db._open(rel)
            if _name_used_elsewhere(conn, username, display):
                return True
            checked = True
        except Exception:
            return True
        finally:
            if conn is not None:
                conn.close()
    return not checked


def resolve_send_target(db, receiver: str, *, allow_id_search: bool = False) -> dict:
    """Pick the Weixin search string for ``receiver``.

    ``allow_id_search`` (profile-dialog writes only): when no unique display
    name or alias exists, search by the custom 微信号 (non-wxid_ username).
    The returned ``verifyProfileId`` must then equal the profile card's 微信号
    before anything is edited; message sends never take this path.
    """
    if receiver == "filehelper":
        # Weixin 4.1.15 lists it under 「功能」 as search_item_function_文件传输助手
        # (probe 2026-10-28), not under 联系人/最常使用/最近使用.
        target = {
            "query": "文件传输助手", "expectedName": "文件传输助手",
            "alwaysSearch": False, "functionItem": True,
        }
        # Review 2026-11-09: never reuse an open chat merely titled 文件传输助手
        # when any other contact/group is displayed under that name; go through
        # the 功能 search item instead.
        if _display_name_clash(db, "filehelper", "文件传输助手"):
            target["alwaysSearch"] = True
            target["nameClash"] = True
        else:
            target["uniqueDisplay"] = True
            pinned = False
            files = getattr(db, "_db_files", None) or ()
            unkeyed = set(getattr(db, "unkeyed", ()) or ())
            for rel, path, _ in files:
                if os.path.basename(path) != "contact.db" or rel in unkeyed:
                    continue
                conn = None
                try:
                    conn = db._open(rel)
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(contact)")}
                    if "flag" in cols:
                        r = conn.execute("SELECT flag FROM contact WHERE username='filehelper' LIMIT 1").fetchone()
                        if r is not None:
                            pinned = bool(int(r[0] or 0) & CONTACT_PIN_FLAG)
                except Exception:
                    pinned = False
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                break
            if pinned:
                target["pinned"] = True
                target["pinnedTotal"] = _pinned_session_count(db)
                target["hasSession"] = _session_unread(db, "filehelper") != SESSION_NO_ROW
        return target
    if receiver.endswith("@chatroom"):
        display_names = []
        identity_conflict = None
        group_title = ""
        pinned = False
        self_username = db.get_self_info().get("username")
        for rel, path, _ in db._db_files:
            if os.path.basename(path) != "contact.db" or rel in set(db.unkeyed):
                continue
            conn = db._open(rel)
            try:
                row = conn.execute(
                    "SELECT id FROM chat_room WHERE username=? LIMIT 1",
                    (receiver,),
                ).fetchone()
                if row is not None:
                    member_rows = conn.execute(
                        "SELECT c.username, c.nick_name, c.remark "
                        "FROM chatroom_member m JOIN contact c ON c.id=m.member_id "
                        "WHERE m.room_id=?",
                        (row["id"],),
                    ).fetchall()
                    display_names = sorted(
                        str(item["remark"] or item["nick_name"] or item["username"])
                        for item in member_rows
                        if item["username"] != self_username
                    )
                    titled = conn.execute(
                        "SELECT remark, nick_name FROM contact WHERE username=? LIMIT 1",
                        (receiver,),
                    ).fetchone()
                    try:
                        # Pinned groups may sit in the 4.2 "N个置顶" fold; a missing
                        # column only disables the fold handling, never the send.
                        flag_row = conn.execute(
                            "SELECT flag FROM contact WHERE username=? LIMIT 1", (receiver,)).fetchone()
                        pinned = bool(flag_row is not None and int(flag_row[0] or 0) & CONTACT_PIN_FLAG)
                    except Exception:
                        pinned = False
                    if titled is not None:
                        # Weixin shows a group's remark, else its name; an
                        # unnamed group has neither and is titled by members.
                        group_title = str(titled["remark"] or titled["nick_name"] or "").strip()
                    if group_title and (group_title == receiver
                                        or _group_title_matches(group_title, display_names)):
                        group_title = ""
                    if group_title:
                        identity_conflict = _named_group_conflict(conn, receiver, group_title, self_username)
                    else:
                        identity_conflict = _group_identity_conflict(
                            conn, receiver, row["id"], display_names, self_username
                        )
            finally:
                conn.close()
            if row is None:
                raise ValueError("Group receiver is not present in the local profile")
            if group_title:
                return {
                    "query": receiver, "expectedName": group_title,
                    "isGroup": True, "groupTitle": group_title,
                    "memberNames": display_names,
                    "alwaysSearch": True, "identityConflict": identity_conflict,
                    "pinned": pinned, "pinnedTotal": _pinned_session_count(db) if pinned else None,
                    "hasSession": (_session_unread(db, receiver) != SESSION_NO_ROW) if pinned else None,
                }
            display = "、".join(name for name in display_names if name)
            if not display:
                raise ValueError("Group receiver has no searchable display name")
            return {
                "query": receiver, "expectedName": display,
                "isGroup": True, "memberNames": display_names,
                "alwaysSearch": True, "identityConflict": identity_conflict,
                "pinned": pinned, "pinnedTotal": _pinned_session_count(db) if pinned else None,
                "hasSession": (_session_unread(db, receiver) != SESSION_NO_ROW) if pinned else None,
            }
        raise ValueError("Group receiver is not present in the local profile")
    for rel, path, _ in db._db_files:
        if os.path.basename(path) != "contact.db" or rel in set(db.unkeyed):
            continue
        conn = db._open(rel)
        try:
            row = conn.execute(
                "SELECT username, alias, nick_name, remark FROM contact "
                "WHERE username=? LIMIT 1", (receiver,),
            ).fetchone()
            if row is None:
                matches = conn.execute(
                    "SELECT username, alias, nick_name, remark FROM contact "
                    "WHERE alias=? LIMIT 2", (receiver,),
                ).fetchall()
                if len(matches) == 1:
                    row = matches[0]
                elif len(matches) > 1:
                    raise ValueError("Receiver alias is ambiguous in the local profile")
            if row is not None:
                display = row["remark"] or row["nick_name"] or row["alias"]
                # Resolve a unique local display name from the exact receiver.
                # Weixin search may not expose an otherwise valid contact alias.
                trimmed_unique = True
                if display and display != display.strip():
                    # Search results and chat titles show the name trimmed: it must
                    # stay unique after trimming, or the exact-name checks could
                    # accept a different contact.
                    trimmed_unique = int(conn.execute(
                        "SELECT count(*) FROM contact "
                        "WHERE TRIM(COALESCE(NULLIF(remark,''),nick_name))=?", (display.strip(),),
                    ).fetchone()[0]) == 1
                nickname = row["nick_name"]
                shown, hidden = _names_other_chats_use(
                    db, conn, row["username"], [name for name in (display, nickname) if name])
                # Another chat shown under a name that compares equal (「Tom.」 and 「Tom」)
                # leaves nothing to tell them apart before a send; a profile write goes on,
                # because the profile card's 微信号 is checked before anything is edited.
                if display and trimmed_unique and (allow_id_search or display not in shown):
                    display_count = conn.execute(
                        "SELECT count(*) FROM contact "
                        "WHERE COALESCE(NULLIF(remark,''),nick_name)=?", (display,),
                    ).fetchone()[0]
                    if int(display_count) == 1:
                        result = {
                            "query": display, "expectedName": display,
                            "alwaysSearch": False, "uniqueDisplay": True,
                        }
                        if display in shown or display in hidden:
                            # An open chat with this title may be somebody else's: never
                            # reuse it, go through the session list or search instead.
                            result["alwaysSearch"] = True
                            result["nameClash"] = True
                        if (nickname and _norm_name(nickname) not in ("", _norm_name(display))
                                and nickname not in shown and nickname not in hidden):
                            # The chat input may show the nickname (2026-12-01).
                            result["expectedNames"] = [display, nickname]
                        # Fallbacks also apply to message sends (2026-12-01): Weixin
                        # search may not find a unique remark that ends with a period.
                        # Try a period-stripped form, then nickname and 微信号; only a
                        # result row that shows ``display`` is ever clicked.
                        extra = []
                        stripped = str(display or "").rstrip().rstrip(".。．").rstrip()
                        if stripped and _norm_name(stripped) != _norm_name(display) and stripped not in extra:
                            extra.append(stripped)
                        for value in (row["nick_name"], row["alias"]):
                            value = str(value or "")
                            if value.strip() and _norm_name(value) != _norm_name(display) and value not in extra:
                                extra.append(value)
                        if extra:
                            result["fallbackQueries"] = extra
                        return result
                if row["alias"]:
                    alias_count = conn.execute(
                        "SELECT count(*) FROM contact WHERE alias=?", (row["alias"],)
                    ).fetchone()[0]
                    if int(alias_count) != 1:
                        raise ValueError("Receiver alias is ambiguous in the local profile")
                    return {
                        "query": row["alias"], "expectedName": display,
                        "alwaysSearch": True,
                    }
                custom_id = custom_wechat_id(row["username"]) if allow_id_search else ""
                if custom_id and display and not row["alias"]:
                    id_clash = conn.execute(
                        "SELECT count(*) FROM contact WHERE alias=? OR username=?",
                        (custom_id, custom_id),
                    ).fetchone()[0]
                    if int(id_clash) == 1:
                        return {
                            "query": custom_id, "expectedName": display,
                            "alwaysSearch": True, "idSearch": True,
                            "verifyProfileId": custom_id,
                        }
                if allow_id_search and display and _only_searchable_with_name(db, conn, row["username"], display):
                    # Profile-dialog writes only (2026-10-30, 「Dana」): the other contacts with
                    # this name are group members who are not friends and have no chat session,
                    # so 联系人/最常使用/最近使用 can only list this one.  The profile card's
                    # 微信号 is still checked against the wxid before anything is edited.
                    # Always search (never reuse an open chat with this title) and no
                    # uniqueDisplay shortcut: the name is unique among searchable rows only.
                    return {
                        "query": display, "expectedName": display,
                        "alwaysSearch": True, "friendOnlyName": True,
                    }
                raise ValueError("Receiver has no unique searchable alias; refusing an ambiguous UI send")
        finally:
            conn.close()
        break
    for rel, path, _ in db._db_files:
        if os.path.basename(path) != "session.db" or rel in set(db.unkeyed):
            continue
        conn = db._open(rel)
        try:
            row = conn.execute(
                "SELECT username FROM SessionTable WHERE username=? LIMIT 1", (receiver,)
            ).fetchone()
        finally:
            conn.close()
        if row:
            display = db.get_nickname(receiver)
            if display and display != receiver:
                if _display_name_clash(db, receiver, display):
                    raise ValueError("Another chat may have the receiver's name; refusing an ambiguous UI send")
                return {
                    "query": display, "expectedName": display,
                    "alwaysSearch": True,
                }
            raise ValueError("Receiver is present but has no exact searchable display name")
        break
    raise ValueError("Receiver is not present in the local profile")


def _control_hwnd(control) -> int:
    """Return the nearest real HWND that owns a virtual Qt UIA control."""
    current = control
    for _ in range(16):
        hwnd = int(getattr(current, "NativeWindowHandle", 0) or 0)
        if hwnd:
            return hwnd
        current = current.GetParentControl()
        if current is None:
            break
    raise RuntimeError("UIA control has no owning window")


def _post_control_click(control) -> None:
    """Click a Qt virtual control through its window queue, never the host cursor."""
    _post_window_click(_control_hwnd(control), control)


def _post_window_click(hwnd: int, control) -> None:
    """Click ``control`` through ``hwnd``'s queue when the control has no HWND chain."""
    import win32con
    import win32gui

    rect = control.BoundingRectangle
    screen_x = int((rect.left + rect.right) / 2)
    screen_y = int((rect.top + rect.bottom) / 2)
    client_x, client_y = win32gui.ScreenToClient(hwnd, (screen_x, screen_y))
    lparam = ((client_y & 0xFFFF) << 16) | (client_x & 0xFFFF)
    win32gui.SendMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
    win32gui.SendMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
    win32gui.SendMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)


def _post_wheel(hwnd: int, screen_x: int, screen_y: int, direction: int) -> None:
    """Scroll the Qt view under a screen point by one notch through the window queue.

    ``direction`` -1 scrolls toward the top of the view and +1 toward the bottom.
    WM_MOUSEWHEEL carries screen coordinates, so the host cursor never moves.
    """
    import win32con
    import win32gui

    delta = -120 if direction > 0 else 120
    wparam = (delta & 0xFFFF) << 16
    lparam = ((screen_y & 0xFFFF) << 16) | (screen_x & 0xFFFF)
    win32gui.PostMessage(hwnd, win32con.WM_MOUSEWHEEL, wparam, lparam)


def _is_chat_session_list(session_list) -> bool:
    """True when the ``session_list`` shows chat cells (or is still empty)."""
    try:
        children = session_list.GetChildren()
    except Exception:
        return False
    if not children:
        return True
    for child in children[:40]:
        try:
            if (child.ClassName or "") in CHAT_LIST_CELL_CLASSES:
                return True
        except Exception:
            continue
    return False


def _chat_nav_tab(window):
    for index, name in enumerate(CHAT_NAV_TAB_NAMES):
        tab = window.ButtonControl(ClassName="mmui::XTabBarItem", Name=name)
        if tab.Exists(1.0 if index == 0 else 0.3, 0.2):
            return tab
    return None


def _invoke_control(control) -> bool:
    """UIA Invoke (no mouse, no keys); False when the control has no Invoke pattern."""
    try:
        pattern = control.GetInvokePattern()
    except Exception:
        return False
    if pattern is None:
        return False
    try:
        pattern.Invoke()
    except Exception:
        return False
    return True


WIDE_WINDOW_MIN_PX = 1100
WIDE_WINDOW_TARGET_PX = 1400


def _ensure_wide_window(window) -> bool:
    """Widen a narrow Weixin main window so the session list is on screen.

    Below roughly 1000 px Weixin switches to a single-pane layout that shows
    either the chat or the session list; UIA still reports the list but it is
    not drawn, posted wheel messages do nothing and every group lookup fails
    with "group chat is not present in the current session list"
    (2026-12-08).  Resize only; no focus change, no input.  Best effort.
    """
    try:
        import win32api
        import win32con
        import win32gui

        hwnd = int(window.NativeWindowHandle)
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right - left >= WIDE_WINDOW_MIN_PX:
            return False
        mon = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST))
        wl, wt, wr, wb = mon["Work"]
        width = min(WIDE_WINDOW_TARGET_PX, wr - wl)
        new_left = max(wl, min(left - (width - (right - left)) // 2, wr - width))
        win32gui.SetWindowPos(hwnd, 0, new_left, top, width, bottom - top,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        time.sleep(0.8)
        return True
    except Exception:
        return False


def _session_list(window):
    """Return the native chat session list, bringing the main window back to it.

    Weixin shows the chat list only on its 微信 tab; another tab (通讯录,
    收藏, ...) or a narrow window shows something else there.  When the list
    is missing or is not the chat list, the left-nav 微信 tab is activated by
    UIA Invoke (no keystrokes); a posted click on the tab is the fallback when
    the tab has no Invoke pattern or invoking it did not bring the list back.
    """
    _ensure_wide_window(window)
    session_list = window.ListControl(AutomationId="session_list")
    if session_list.Exists(1.0, 0.2) and _is_chat_session_list(session_list):
        return session_list
    tab = _chat_nav_tab(window)
    if tab is None:
        return session_list if session_list.Exists(0, 0) else None
    if _invoke_control(tab):
        session_list = window.ListControl(AutomationId="session_list")
        if session_list.Exists(2.0, 0.2) and _is_chat_session_list(session_list):
            return session_list
    _post_control_click(tab)
    session_list = window.ListControl(AutomationId="session_list")
    if session_list.Exists(2.0, 0.2):
        return session_list
    return None


def _control_rect(control):
    try:
        rect = control.BoundingRectangle
    except Exception:
        return None
    if rect is None or rect.right <= rect.left or rect.bottom <= rect.top:
        return None
    return rect


def _left_of_session_list_edge(control, session_list) -> bool:
    """The control ends at or before the session list's right edge (toolbar side)."""
    rect, bounds = _control_rect(control), _control_rect(session_list)
    return rect is not None and bounds is not None and rect.right <= bounds.right


def _click_main_window_control(window, control) -> None:
    """Posted click through the control's owning window, else the main window."""
    try:
        hwnd = _control_hwnd(control)
    except RuntimeError:
        hwnd = int(window.NativeWindowHandle)
    _post_window_click(hwnd, control)


def _right_of_session_list(control, session_list) -> bool:
    """The control lies entirely in the right pane (chat, 公众号 feed, web page)."""
    if control is None or session_list is None:
        return False
    rect, bounds = _control_rect(control), _control_rect(session_list)
    return rect is not None and bounds is not None and rect.left >= bounds.right


def _chat_search_button(window, session_list):
    """The one 搜索 button left of the session list's right edge (the toolbar one).

    With the 公众号 feed (or another page) open in the right pane, the main
    window has more 搜索 buttons; a lookup by name found the feed's first, it
    has no owning HWND within reach and the send failed with "UIA control has
    no owning window" (2026-10-28).  Same rule as agentx_ui's official search.
    """
    bounds = _control_rect(session_list) if session_list is not None else None
    if bounds is None:
        return None
    hits = []

    def walk(node, depth):
        if depth > SEARCH_BUTTON_MAX_DEPTH:
            return
        try:
            children = node.GetChildren()
        except Exception:
            return
        for child in children:
            try:
                rect = _control_rect(child)
                if rect is not None and rect.left >= bounds.right:
                    continue  # right pane: never searched
                if (child.ControlTypeName == "ButtonControl"
                        and (child.Name or "") == SEARCH_BUTTON_NAME
                        and rect is not None and rect.right <= bounds.right):
                    hits.append(child)
                if (child.AutomationId or "") in SEARCH_BUTTON_SKIP_AIDS:
                    continue
            except Exception:
                continue
            walk(child, depth + 1)

    walk(window, 0)
    return hits[0] if len(hits) == 1 else None


def _find_group_session_cell(window, session_list, member_names: list[str],
                             max_steps: int = GROUP_SESSION_SCROLL_STEPS,
                             title_matches=None):
    """Find the one session cell for a group, scrolling the virtualized list.

    The list exposes only the cells near the viewport and has no ScrollPattern,
    so scroll it with posted wheel messages: first toward the newest sessions,
    then toward the oldest, until the target is clickable, the view stops
    moving at each end, or the time budget runs out.
    """
    if title_matches is None:
        def title_matches(title):
            return _group_title_matches(title, member_names)
    hwnd = int(window.NativeWindowHandle)
    bounds = session_list.BoundingRectangle
    centre_x = int((bounds.left + bounds.right) / 2)
    centre_y = int((bounds.top + bounds.bottom) / 2)
    started = time.monotonic()

    def scan():
        clickable, nudge = [], 0
        for control in session_list.GetChildren():
            try:
                if ((control.ClassName or "") != "mmui::ChatSessionCell"
                        or not title_matches(control.Name)):
                    continue
                rect = control.BoundingRectangle
                middle = (rect.top + rect.bottom) / 2
            except Exception:
                continue
            if bounds.top <= middle <= bounds.bottom:
                clickable.append(control)
            else:
                # Recycled cells just outside the viewport stay in the tree.
                nudge = -1 if middle < bounds.top else 1
        if len(clickable) > 1:
            raise ValueError("Exact group target is ambiguous in Weixin session list")
        return (clickable[0] if clickable else None), nudge

    def signature():
        items = []
        for control in session_list.GetChildren():
            try:
                items.append((control.AutomationId or "", control.BoundingRectangle.top))
            except Exception:
                continue
        return tuple(items)

    cell, nudge = scan()
    if cell is not None:
        return cell
    for direction in (-1, 1):
        previous = signature()
        for _ in range(max_steps):
            if time.monotonic() - started > GROUP_SESSION_SCROLL_BUDGET_S:
                return None
            if nudge:
                # The target sits just outside the viewport: one notch.
                _post_wheel(hwnd, centre_x, centre_y, nudge)
            else:
                for _notch in range(GROUP_SESSION_WHEEL_NOTCHES):
                    _post_wheel(hwnd, centre_x, centre_y, direction)
            time.sleep(0.2)
            cell, nudge = scan()
            if cell is not None:
                return cell
            current = signature()
            if current == previous:
                break
            previous = current
    return None


def _post_text(hwnd: int, text: str) -> None:
    import win32con
    import win32gui

    for char in text:
        win32gui.PostMessage(hwnd, win32con.WM_CHAR, ord(char), 1)


def _post_enter(hwnd: int) -> None:
    import win32con
    import win32gui

    win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, win32con.VK_RETURN, 0x001C0001)
    win32gui.PostMessage(hwnd, win32con.WM_CHAR, 13, 0x001C0001)
    win32gui.PostMessage(hwnd, win32con.WM_KEYUP, win32con.VK_RETURN, 0xC01C0001)


def _restore_foreground(hwnd: int) -> bool:
    """Return focus to the window that was active before the bounded send."""
    import win32api
    import win32con
    import win32gui
    import win32process

    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    current_thread = win32api.GetCurrentThreadId()
    foreground = win32gui.GetForegroundWindow()
    foreground_thread = win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
    # Fix 2026-10-28 (GW9): once Weixin took the foreground (search popover),
    # SetForegroundWindow raises error (0, 'SetForegroundWindow').  This runs in
    # a finally block, so the exception used to mask the real send outcome
    # (verified send reported as an error, or a dispatch failure as
    # "indeterminate").  Never raise; fall back to UIA SetFocus (agentx_ui does
    # the same) and report the result.
    try:
        try:
            if foreground_thread:
                win32process.AttachThreadInput(current_thread, foreground_thread, True)
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if foreground_thread:
                try:
                    win32process.AttachThreadInput(current_thread, foreground_thread, False)
                except Exception:
                    pass
    except Exception:
        pass
    try:
        if win32gui.GetForegroundWindow() == hwnd:
            return True
        import uiautomation as auto

        control = auto.ControlFromHandle(hwnd)
        if control is not None:
            control.SetFocus()
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return False


FUNCTION_SECTION = "\u529f\u80fd"  # 功能
FUNCTION_ITEM_SECTIONS = frozenset({
    FUNCTION_SECTION,
    "\u6700\u5e38\u4f7f\u7528",  # 最常使用
    "\u6700\u8fd1\u4f7f\u7528",  # 最近使用
})


def _function_item_matches(child, section, expected_name: str) -> bool:
    """The built-in 文件传输助手 entry: aid search_item_function_<name> in 功能/最常使用/最近使用."""
    name = (child.Name or "").splitlines()[0].strip()
    return (section in FUNCTION_ITEM_SECTIONS
            and name == expected_name
            and (child.AutomationId or "") == "search_item_function_" + expected_name
            and (child.ClassName or "") in ("mmui::XTableCell", "mmui::SearchContentCellView"))


DEACTIVATED_CHAT_TITLE = "\u5df2\u505c\u7528\u7684\u5fae\u4fe1\u7528\u6237"  # 已停用的微信用户


def _norm_name(text) -> str:
    """Comparison form of a search-result / chat-title name: NFC, no emoji variation
    selectors, outer whitespace trimmed.  Weixin shows the remark 「测试员 abc 」 as
    「测试员 abc」 in search results and chat titles (2026-10-30), so an exact comparison
    with the stored remark never matched.  Uniqueness of the trimmed name is checked
    in resolve_send_target before any UI step."""
    value = unicodedata.normalize("NFC", str(text or ""))
    for ch in ("\ufe0e", "\ufe0f"):
        value = value.replace(ch, "")
    return value.strip()


def _name_forms(text) -> set[str]:
    """Exact comparison forms for a personal name, plus one trailing period.

    Weixin search and some chat titles drop a final ASCII/fullwidth period
    (2026-12-01: a remark ending in a period was not found as a search query /
    did not match the result title).  Whitespace is already handled by
    _norm_name.  An empty form is never used as a match.
    """
    base = _norm_name(text)
    forms = {base} if base else set()
    if base.endswith((".", "。", "．")):
        stripped = base[:-1].rstrip()
        if stripped:
            forms.add(stripped)
    return forms


def _find_exact_search_item(driver, query: str, expected_name: str, timeout: float = 7.0,
                            function_item: bool = False):
    """Return one exact personal result from ???/usage sections only.

    ``function_item`` (filehelper only): accept exactly the 功能-section entry
    ``search_item_function_<expected_name>`` instead.
    """
    allowed_sections = {"\u8054\u7cfb\u4eba", "\u6700\u5e38\u4f7f\u7528", "\u6700\u8fd1\u4f7f\u7528"}
    if function_item:
        allowed_sections = set(FUNCTION_ITEM_SECTIONS)
    wanted = _name_forms(query) | _name_forms(expected_name)
    deadline = time.time() + timeout
    while time.time() < deadline:
        search_list = driver._find_search_list(0.4)
        matches = []
        def walk(control, depth=0, section=None):
            if depth > 12:
                return
            try:
                children = control.GetChildren()
            except Exception:
                return
            current_section = section
            for child in children:
                try:
                    name = (child.Name or "").splitlines()[0].strip()
                    aid = child.AutomationId or ""
                    cls = child.ClassName or ""
                    if not aid and cls == "mmui::XTableCell" and name in allowed_sections:
                        current_section = name
                    elif not aid and cls == "mmui::XTableCell":
                        current_section = None  # any other section header ends ours
                    elif function_item:
                        if _function_item_matches(child, current_section, expected_name):
                            matches.append(child)
                    elif (aid.startswith("search_item_")
                          and aid == "search_item_" + name
                          and _norm_name(name) in wanted
                          and current_section in allowed_sections
                          and cls == "mmui::SearchContentCellView"):
                        matches.append(child)
                except Exception:
                    pass
                walk(child, depth + 1, current_section)
        if search_list is not None:
            walk(search_list)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            by_aid = {}
            for item in matches:
                by_aid.setdefault(item.AutomationId or "", []).append(item)
            if len(by_aid) == 1:
                return matches[0]
            raise ValueError("Exact target is ambiguous in Weixin search results")
        time.sleep(0.2)
    raise RuntimeError("Exact target was not found in Weixin search results")


def _walk_controls(control, max_depth: int = 12):
    """Yield a bounded UIA subtree without reading chat text beyond control names."""
    def walk(node, depth):
        if depth > max_depth:
            return
        try:
            children = node.GetChildren()
        except Exception:
            return
        for child in children:
            yield child
            yield from walk(child, depth + 1)

    yield from walk(control, 0)


def _find_control(root, predicate, timeout: float = 4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        matches = []
        for control in _walk_controls(root):
            try:
                if predicate(control):
                    matches.append(control)
            except Exception:
                pass
        if matches:
            return matches[0]
        time.sleep(0.1)
    return None


def _group_picker_window(timeout: float = 5.0):
    import uiautomation as auto

    deadline = time.time() + timeout
    while time.time() < deadline:
        picker = auto.WindowControl(
            searchDepth=0xFFFFFFFF,
            ClassName="mmui::SessionPickerWindow",
            Name="微信发起群聊",
        )
        if picker.Exists(0.4, 0.1):
            return picker
        time.sleep(0.1)
    return None


def _open_group_picker(window):
    import uiautomation as auto

    shortcut = window.ButtonControl(Name="快捷操作")
    if not shortcut.Exists(1.0, 0.2):
        shortcut = _find_control(
            window,
            lambda c: (c.ClassName or "") == "mmui::XButton"
            and (c.Name or "") == "快捷操作",
            timeout=1.5,
        )
    if shortcut is None or not shortcut.Exists(0.2, 0.1):
        raise RuntimeError("Weixin quick actions control is unavailable")
    _post_control_click(shortcut)
    entry = _find_control(
        auto.GetRootControl(),
        lambda c: (c.ClassName or "") == "mmui::ChatMoreCellView"
        and (c.Name or "") == "发起群聊",
        timeout=3.0,
    )
    if entry is None:
        raise RuntimeError("Weixin group action is unavailable")
    _post_control_click(entry)
    picker = _group_picker_window(timeout=5.0)
    if picker is None:
        raise RuntimeError("Weixin group picker did not open")
    return picker


def _group_picker_search(picker, query: str):
    search = _find_control(
        picker,
        lambda c: (c.ClassName or "") == "mmui::XValidatorTextEdit"
        and (c.Name or "") == "搜索",
        timeout=3.0,
    )
    if search is None:
        raise RuntimeError("Weixin group picker search control is unavailable")
    search.GetValuePattern().SetValue(query)
    time.sleep(0.6)


def _group_picker_candidates(picker, expected_name: str, timeout: float = 4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = []
        for control in _walk_controls(picker):
            try:
                if (
                    (control.ClassName or "") == "mmui::SearchContactCellView"
                    and (control.Name or "") == expected_name
                ):
                    rows.append(control)
            except Exception:
                pass
        if len(rows) == 1:
            return rows
        if len(rows) > 1:
            raise ValueError(f"Group member target is ambiguous: {expected_name}")
        time.sleep(0.15)
    raise ValueError(f"Group member target was not found: {expected_name}")


def _group_selected_count(picker) -> int | None:
    selected = _find_control(
        picker,
        lambda c: (c.AutomationId or "") == "sp_choice_contact_list",
        timeout=1.0,
    )
    if selected is None:
        return None
    match = re.search(r"(\d+)", selected.Name or "")
    return int(match.group(1)) if match else None


def _require_group_selection_count(picker, expected: int) -> int:
    """Require Weixin's picker to expose the expected selected-member count."""
    count = _group_selected_count(picker)
    if count is None:
        raise RuntimeError("Weixin group picker did not expose a verifiable selected-member count")
    if count != expected:
        raise RuntimeError(
            f"Weixin group picker selection mismatch: expected {expected}, got {count}"
        )
    return count


def _group_picker_confirm(picker):
    import uiautomation as auto

    confirm = _find_control(
        picker,
        lambda c: (c.AutomationId or "") == "confirm_btn"
        or (c.ClassName or "") == "mmui::XButton" and (c.Name or "") == "完成",
        timeout=2.0,
    )
    if confirm is None:
        raise RuntimeError("Weixin group picker confirm control is unavailable")
    # Value/Invoke patterns are exposed by this Qt build but do not commit the
    # modal action.  Dispatch the click through the owning window message queue.
    _post_control_click(confirm)
    deadline = time.time() + 8.0
    create_new_clicked = False
    while time.time() < deadline:
        # Some builds create the chat immediately after 完成; in that path the
        # picker closes and there is no same-member confirmation modal.
        try:
            if not picker.Exists(0.1, 0.05):
                return
        except Exception:
            return
        if not create_new_clicked:
            create_new = _find_control(
                picker,
                lambda c: (c.ClassName or "") == "mmui::XButton"
                and (c.Name or "") == "创建新群",
                timeout=0.4,
            )
            if create_new is not None:
                _post_control_click(create_new)
                create_new_clicked = True
                time.sleep(0.2)
                continue
        dialog = _find_control(
            picker,
            lambda c: (c.ClassName or "") == "mmui::SPNewChatConfirmDialog",
            timeout=0.4,
        )
        if dialog is None:
            # Once 创建新群 has been clicked, the modal may be represented by
            # a transient top-level window or may not be exposed by UIA at all.
            # The legacy flow treats the absence of that optional dialog as a
            # completed transition, so return here after the click.  If no
            # optional button was present, keep waiting for direct picker
            # closure instead of guessing that the write succeeded.
            if create_new_clicked:
                return
            time.sleep(0.2)
            continue
        time.sleep(0.2)
    raise RuntimeError("Weixin group creation confirmation did not complete")


def _group_readback(db, group_id: str):
    """Read group membership metadata from contact.db without message content."""
    for rel, path, _ in db._db_files:
        if os.path.basename(path) != "contact.db" or rel in set(db.unkeyed):
            continue
        conn = db._open(rel)
        try:
            room = conn.execute(
                "SELECT id, username, owner FROM chat_room WHERE username=? LIMIT 1",
                (group_id,),
            ).fetchone()
            if room is None:
                return None
            member_rows = conn.execute(
                "SELECT c.username, c.nick_name, c.remark "
                "FROM chatroom_member m JOIN contact c ON c.id=m.member_id "
                "WHERE m.room_id=? ORDER BY m.member_id",
                (room["id"],),
            ).fetchall()
            members = [
                {
                    "username": row["username"],
                    "name": row["remark"] or row["nick_name"] or row["username"],
                }
                for row in member_rows
            ]
            return {
                "groupId": room["username"],
                "owner": room["owner"],
                "memberCount": len(members),
                "members": members,
                "memberCoverage": "local-profile-best-effort",
            }
        finally:
            conn.close()
    return None


def background_create_group(members: list[dict]) -> dict:
    """Create one group through the logged-in Weixin UIA session, without host input."""
    import win32gui
    from wechatauto.uia_driver import WeChatUIA

    if not members or len(members) > 40:
        raise ValueError("A group must contain 1 to 40 explicit members")
    normalized = []
    seen = set()
    for item in members:
        if not isinstance(item, dict):
            raise ValueError("Each group member must be an object")
        username = str(item.get("username") or item.get("userId") or "").strip()
        query = str(item.get("query") or "").strip()
        expected_name = str(item.get("expectedName") or item.get("name") or "").strip()
        if not username or not query or not expected_name:
            raise ValueError("Each group member requires username, query and expectedName")
        if username in seen:
            raise ValueError(f"Duplicate group member username: {username}")
        seen.add(username)
        normalized.append({
            "username": username,
            "query": query,
            "expectedName": expected_name,
        })

    session = detect_native_session()
    if session.get("state") != "chat_ui":
        raise SendOperationError(
            f"WeChat native session is not ready for group creation: {session.get('state')}",
            stage="native_preflight",
        )
    previous_foreground = int(win32gui.GetForegroundWindow() or 0)
    dispatch_attempted = False
    try:
        driver = WeChatUIA(timeout=5)
        window = driver._find_main()
        if window is None:
            raise SendOperationError(
                "Weixin UI Automation main window is unavailable",
                stage="uia_attach",
            )
        driver._win = window
        before_db = database()
        # Bind every requested display label to the exact local contact ID
        # before touching the picker.  UI search is only a navigation aid; it
        # is never the identity proof for a group member.
        contacts_by_username = {}
        for rel, path, _ in before_db._db_files:
            if os.path.basename(path) != "contact.db" or rel in set(before_db.unkeyed):
                continue
            conn = before_db._open(rel)
            try:
                rows = conn.execute(
                    "SELECT username, alias, nick_name, remark FROM contact "
                    "WHERE username IN ({})".format(
                        ",".join("?" for _ in normalized)
                    ),
                    tuple(item["username"] for item in normalized),
                ).fetchall()
                contacts_by_username.update({str(row["username"]): row for row in rows})
            finally:
                conn.close()
            if len(contacts_by_username) == len(normalized):
                break
        for item in normalized:
            row = contacts_by_username.get(item["username"])
            if row is None:
                raise ValueError(
                    f"Group member username is not present in the local profile: {item['username']}"
                )
            bound_name = str(row["remark"] or row["nick_name"] or row["alias"] or row["username"])
            if bound_name != item["expectedName"]:
                raise ValueError(
                    f"Group member identity mismatch for {item['username']}: "
                    f"expected {item['expectedName']!r}, local profile has {bound_name!r}"
                )
        before_groups = {
            row.get("username")
            for row in before_db.get_sessions(1000)
            if str(row.get("username") or "").endswith("@chatroom")
        }
        picker = _open_group_picker(window)
        _require_group_selection_count(picker, 0)
        for member_index, member in enumerate(normalized, start=1):
            _group_picker_search(picker, member["query"])
            row = _group_picker_candidates(picker, member["expectedName"])[0]
            toggle = row.GetTogglePattern()
            state = getattr(toggle, "ToggleState", None)
            if state not in (1, True, "On"):
                # Qt's virtual checkbox exposes TogglePattern metadata but the
                # provider does not dispatch Toggle(); use the owning window's
                # message queue, which keeps the host cursor and keyboard idle.
                _post_control_click(row)
            deadline = time.time() + 1.5
            selected_count = None
            while time.time() < deadline:
                selected_count = _group_selected_count(picker)
                if selected_count == member_index:
                    break
                time.sleep(0.1)
            _require_group_selection_count(picker, member_index)
        _require_group_selection_count(picker, len(normalized))
        dispatch_attempted = True
        _group_picker_confirm(picker)

        deadline = time.time() + 15.0
        group_row = None
        group_members = None
        expected_usernames = {item["username"] for item in normalized}
        self_username = str(before_db.get_self_info().get("username") or "")
        expected_usernames_with_self = expected_usernames | ({self_username} if self_username else set())
        while time.time() < deadline:
            try:
                fresh = database()
                rows = fresh.get_sessions(1000)
                for row in rows:
                    username = str(row.get("username") or "")
                    if username.endswith("@chatroom") and username not in before_groups:
                        snapshot = _group_readback(fresh, username)
                        actual_usernames = {
                            str(item["username"])
                            for item in (snapshot or {}).get("members", [])
                            if item.get("username")
                        }
                        if snapshot and actual_usernames == expected_usernames_with_self:
                            group_row = dict(row)
                            group_row["name"] = fresh.get_nickname(username)
                            group_members = snapshot
                            break
                if group_row and group_members:
                    break
            except Exception:
                pass
            time.sleep(0.4)
        if not group_row:
            raise SendOperationError(
                "Group creation was dispatched but local profile readback did not verify it",
                stage="readback",
                dispatch_attempted=True,
            )
        return {
            "verified": True,
            "dispatched": True,
            "backend": "uia-valuepattern-windowmessage",
            "group": {
                "groupId": group_row.get("username"),
                "name": group_row.get("name") or group_row.get("username"),
                "lastTime": group_row.get("last_timestamp"),
            },
            "groupReadback": group_members,
            "members": normalized,
            "usesClipboard": False,
            "usesSendInput": False,
            "usesHostCursor": False,
        }
    except SendOperationError:
        raise
    except Exception as exc:
        # Preserve the external-write boundary for the gateway archive.  A
        # generic UIA/DB error after the confirm click is indeterminate and
        # must never be retried automatically as a fresh group creation.
        raise SendOperationError(
            str(exc),
            stage="group_create",
            dispatch_attempted=dispatch_attempted,
        ) from exc
    finally:
        _restore_foreground(previous_foreground)


def _post_search_shortcut(hwnd: int, vk: int) -> None:
    """Open Weixin global search through the target window message queue."""
    import win32con
    import win32gui
    ctrl = 0x11
    try:
        scan = int(win32gui.MapVirtualKey(vk, 0)) & 0xFF
        cscan = int(win32gui.MapVirtualKey(ctrl, 0)) & 0xFF
    except Exception:
        scan = cscan = 0
    down = 0x00000001 | (scan << 16)
    up = down | (1 << 30) | (1 << 31)
    cdown = 0x00000001 | (cscan << 16)
    cup = cdown | (1 << 30) | (1 << 31)
    win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, ctrl, cdown)
    win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, vk, down)
    win32gui.PostMessage(hwnd, win32con.WM_KEYUP, vk, up)
    win32gui.PostMessage(hwnd, win32con.WM_KEYUP, ctrl, cup)


def _find_personal_session_cell(session_list, expected_name: str, max_steps: int = 40):
    """Find one exact personal session cell, including virtualized list pages."""
    bounds = session_list.BoundingRectangle
    hwnd = _control_hwnd(session_list)
    cx = int((bounds.left + bounds.right) / 2)
    cy = int((bounds.top + bounds.bottom) / 2)
    wanted = _name_forms(expected_name)
    def scan():
        hits = []
        for control in session_list.GetChildren():
            try:
                name = _norm_name((control.Name or "").splitlines()[0])
                rect = control.BoundingRectangle
                if ((control.ClassName or "") == "mmui::ChatSessionCell"
                        and wanted and name in wanted
                        and bounds.top <= (rect.top + rect.bottom) / 2 <= bounds.bottom):
                    hits.append(control)
            except Exception:
                continue
        if len(hits) > 1:
            raise ValueError("Exact personal target is ambiguous in Weixin session list")
        return hits[0] if hits else None
    hit = scan()
    if hit is not None:
        return hit
    for direction in (-1, 1):
        previous = None
        for _ in range(max_steps):
            try:
                signature = tuple((c.AutomationId or "", c.BoundingRectangle.top)
                                  for c in session_list.GetChildren())
            except Exception:
                signature = None
            if signature == previous:
                break
            previous = signature
            _post_wheel(hwnd, cx, cy, direction)
            time.sleep(0.25)
            hit = scan()
            if hit is not None:
                return hit
    return None


def _list_signature(session_list) -> tuple:
    items = []
    for control in session_list.GetChildren():
        try:
            items.append((control.AutomationId or "", control.BoundingRectangle.top))
        except Exception:
            continue
    return tuple(items)


def _visible_sticky_fold(session_list):
    """The pinned-section fold cell if it is inside the list viewport, else None."""
    bounds = session_list.BoundingRectangle
    for control in session_list.GetChildren():
        try:
            if (control.ClassName or "") != STICKY_FOLD_CLASS:
                continue
            box = control.BoundingRectangle
        except Exception:
            continue
        if bounds.top <= (box.top + box.bottom) / 2 <= bounds.bottom:
            return control
    return None


def _scroll_session_list(window, session_list, direction: int, notches: int) -> None:
    hwnd = int(window.NativeWindowHandle)
    bounds = session_list.BoundingRectangle
    x = int((bounds.left + bounds.right) / 2)
    y = int((bounds.top + bounds.bottom) / 2)
    for _ in range(notches):
        _post_wheel(hwnd, x, y, direction)
    time.sleep(0.25)


def _session_list_to_top(window, session_list, deadline: float) -> bool:
    """Scroll to the top; True only when the list was seen to stop there."""
    previous = None
    while time.monotonic() < deadline:
        _scroll_session_list(window, session_list, -1, 10)
        current = _list_signature(session_list)
        if current == previous:
            return True
        previous = current
    return False


def _settle_session_list(session_list, timeout: float = 1.5) -> bool:
    """Wait until the list stops moving (smooth scrolling swallows clicks)."""
    deadline = time.monotonic() + timeout
    previous = _list_signature(session_list)
    while time.monotonic() < deadline:
        time.sleep(0.15)
        current = _list_signature(session_list)
        if current == previous:
            return True
        previous = current
    return False


# A fold measurement that could not be taken at the settled top of the list.
FOLD_UNKNOWN = "unknown"
FOLD_MEASURE_BUDGET_S = 6.0


def _fold_state_at_top(window, session_list, deadline: float = None):
    """At the settled top of the list: (above, signature).

    above = chat cells above the in-view fold cell, None when the fold cell is
    out of view (expanded past the viewport), or FOLD_UNKNOWN when the top
    was not reached, the list kept moving or a control could not be read.
    Every measurement gets its own budget, never a caller's leftover.
    """
    budget = time.monotonic() + FOLD_MEASURE_BUDGET_S
    if not _session_list_to_top(window, session_list, budget):
        return FOLD_UNKNOWN, None
    if not any(_settle_session_list(session_list) for _ in range(3)):
        return FOLD_UNKNOWN, None
    signature = _list_signature(session_list)
    try:
        bounds = session_list.BoundingRectangle
        children = list(session_list.GetChildren())
        fold_top = None
        for control in children:
            if (control.ClassName or "") != STICKY_FOLD_CLASS:
                continue
            box = control.BoundingRectangle
            if bounds.top <= (box.top + box.bottom) / 2 <= bounds.bottom:
                fold_top = box.top
                break
        if fold_top is None:
            return None, signature
        above = sum(1 for control in children
                    if (control.ClassName or "") == "mmui::ChatSessionCell"
                    and control.BoundingRectangle.top < fold_top)
    except Exception:
        return FOLD_UNKNOWN, None
    return above, signature


def _click_sticky_fold(window, session_list, deadline: float) -> bool:
    """Bring the fold cell fully into view (from the top), settle, click once.

    Never clicks a list that keeps moving, after the deadline, or when the
    fold cell moved between the last read and the click.
    """
    if not _session_list_to_top(window, session_list, deadline):
        return False
    previous = None
    while time.monotonic() < deadline:
        if not any(_settle_session_list(session_list) for _ in range(3)):
            return False
        fold = _visible_sticky_fold(session_list)
        if fold is not None:
            bounds, box = session_list.BoundingRectangle, fold.BoundingRectangle
            if box.top < bounds.top or box.bottom > bounds.bottom:
                _scroll_session_list(window, session_list, 1 if box.bottom > bounds.bottom else -1, 1)
                if not any(_settle_session_list(session_list) for _ in range(3)):
                    return False
                fold = _visible_sticky_fold(session_list)
                if fold is None:
                    continue
                box = fold.BoundingRectangle
            again = _visible_sticky_fold(session_list)
            if (again is None or time.monotonic() >= deadline
                    or abs(again.BoundingRectangle.top - box.top) > 4):
                return False
            _post_control_click(again)
            time.sleep(0.8)
            return True
        _scroll_session_list(window, session_list, 1, GROUP_SESSION_WHEEL_NOTCHES)
        current = _list_signature(session_list)
        if current == previous:
            return False
        previous = current
    return False


def _fold_layout(above, total):
    """'expanded' / 'folded' / 'unknown' for a measurement taken at the top.

    above: chat cells above the in-view fold (None = fold out of view, i.e.
    expanded past the viewport; FOLD_UNKNOWN = not measurable).  total:
    pinned chats with their own cell.  Which pinned chats show above a folded
    fold changes with new messages and the selected chat, so only the total
    tells a folded list from an expanded one while the fold is in view.
    """
    if above == FOLD_UNKNOWN:
        return "unknown"
    if above is None:
        return "expanded"
    if total is None:
        return "unknown"
    return "expanded" if above >= total else "folded"


STICKY_FOLD_MARKER = RUNTIME_HOME / "state" / "sticky-fold-expanded.json"


def _mark_fold(state: dict | None) -> None:
    """Write (state) or remove (None) the 'we expanded the pinned fold' marker,
    so a worker killed between expand and fold-back leaves a trace."""
    try:
        if state is None:
            STICKY_FOLD_MARKER.unlink(missing_ok=True)
        else:
            STICKY_FOLD_MARKER.parent.mkdir(parents=True, exist_ok=True)
            STICKY_FOLD_MARKER.write_text(json.dumps(json_safe(state), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _expand_sticky_fold_for(window, session_list, target: dict, nav: dict) -> bool:
    """Expand the pinned fold for a pinned group whose cell is folded away.

    Clicks only when the list is provably folded (measured at the settled
    top, fewer cells above the fold than pinned chats) and the target's cell
    is not shown.  The expansion counts only when verified the same way; an
    observed change that disagrees with the total is recorded as unknown.
    """
    if not target.get("pinned") or nav.get("stickyFold") or target.get("hasSession") is False:
        return False
    total = target.get("pinnedTotal")
    deadline = time.monotonic() + STICKY_FOLD_BUDGET_S
    before, before_sig = _fold_state_at_top(window, session_list)
    if _fold_layout(before, total) != "folded":
        return False  # expanded already, or not provably folded: never click
    for control in session_list.GetChildren():
        try:
            if (control.ClassName or "") == "mmui::ChatSessionCell":
                if target.get("isGroup"):
                    if _group_target_matches(control.Name, target):
                        return False
                else:
                    cell_name = _norm_name((control.Name or "").splitlines()[0])
                    if cell_name in _name_forms(target.get("expectedName") or ""):
                        return False
        except Exception:
            continue
    state = {"foldedAbove": before, "pinnedTotal": total}
    nav["stickyFold"] = state
    _mark_fold({"at": time.time(), "pid": os.getpid(), "query": target.get("query"), **state})
    state["clicked"] = bool(_click_sticky_fold(window, session_list, deadline))
    if not state["clicked"]:
        state["expanded"] = False
        _mark_fold(None)
        return False
    after, after_sig = _fold_state_at_top(window, session_list)
    state["expandedAbove"] = after if after != FOLD_UNKNOWN else None
    layout = _fold_layout(after, total)
    if layout == "expanded":
        state["expanded"] = True
    elif layout == "folded" and after == before and after_sig == before_sig:
        state["expanded"] = False  # the click visibly changed nothing
        _mark_fold(None)
    else:
        # Not measurable, or a change the total does not explain: unknown.
        state["expanded"] = None
        state["layoutChanged"] = after != before
    return state["expanded"] is True


def _fold_back(window, nav: dict | None, driver=None) -> None:
    """Undo an expansion made by this operation (never raises).

    restored is True only when the folded layout is measured again at the
    settled top.  Unknown layouts are never clicked; a second click happens
    only on proof that the first one changed nothing (same top signature, fold
    still out of view).  With ``driver`` it records whether a chat is open.
    """
    state = (nav or {}).get("stickyFold")
    if not state or "restored" in state or not state.get("clicked"):
        return
    try:
        session_list = _session_list(window)
        if session_list is None:
            state["restored"] = False
            state["error"] = "session list unavailable"
            return
        total = state.get("pinnedTotal")
        deadline = time.monotonic() + STICKY_FOLD_BUDGET_S
        current, current_sig = _fold_state_at_top(window, session_list)
        if (state.get("layoutChanged") and state.get("expanded") is None
                and current not in (None, FOLD_UNKNOWN) and current == state.get("expandedAbove")):
            state["restored"] = False
            state["error"] = "expand changed the layout but the pinned total disagrees; not clicked"
            return
        for attempt in range(2):
            layout = _fold_layout(current, total)
            if layout == "folded":
                state["restored"] = True
                state["attempts"] = attempt
                return
            if layout != "expanded":
                state["restored"] = False
                state["error"] = "fold state unknown; not clicked"
                return
            if not _click_sticky_fold(window, session_list, deadline):
                break
            measured, measured_sig = _fold_state_at_top(window, session_list)
            if _fold_layout(measured, total) == "folded":
                state["restored"] = True
                state["attempts"] = attempt + 1
                return
            if not (measured is None and current is None and measured_sig == current_sig):
                state["restored"] = False
                state["error"] = "fold state after the click is not provably unchanged; not clicked again"
                return
            current, current_sig = measured, measured_sig  # provably swallowed: once more
        state["restored"] = _fold_layout(current, total) == "folded"
        if not state["restored"]:
            state["error"] = "folded layout not seen again"
    except Exception as exc:
        state["restored"] = False
        state["error"] = f"{type(exc).__name__}: {exc}"[:200]
    finally:
        if state is not None:
            if state.get("restored") is True:
                _mark_fold(None)
            if driver is not None:
                try:
                    state["chatOpenAfter"] = driver._chat_input(window) is not None
                except Exception:
                    state["chatOpenAfter"] = None


def _pinned_session_count(db):
    """Pinned chats that have a session-list row, or None when unreadable."""
    pinned, sessions = None, None
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    try:
        for rel, path, _ in getattr(db, "_db_files", []) or []:
            name = os.path.basename(path)
            if rel in unkeyed or name not in ("contact.db", "session.db"):
                continue
            conn = db._open(rel)
            try:
                if name == "contact.db" and pinned is None:
                    # Only chats with their own cell in the pinned section: a
                    # starred official account (verify_flag) or a chat folded
                    # into 折叠的聊天 also carries 0x800 but has no such cell.
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(contact)")}
                    verify = "COALESCE(verify_flag, 0)" if "verify_flag" in cols else "0"
                    pinned = {str(r[0]) for r in conn.execute(
                        f"SELECT username FROM contact WHERE (flag & ?) != 0 AND (flag & ?) = 0 AND {verify} = 0",
                        (CONTACT_PIN_FLAG, CONTACT_FOLDED_FLAG))}
                elif name == "session.db" and sessions is None:
                    try:
                        rows = conn.execute(
                            "SELECT username FROM SessionTable WHERE COALESCE(is_hidden, 0) = 0").fetchall()
                    except Exception:
                        rows = conn.execute("SELECT username FROM SessionTable").fetchall()
                    sessions = {str(r[0]) for r in rows}
            finally:
                conn.close()
    except Exception:
        return None
    if pinned is None or sessions is None:
        return None
    return len(pinned & sessions)


def _open_chat_window_message(driver, window, target: dict, nav: dict | None = None) -> bool:
    query = target["query"]
    expected_name = target["expectedName"]
    if target.get("isGroup"):
        # C-01: refuse an unnamed-group target whose title cannot be exact
        # before touching the UI; never fall through to substring matching.
        member_names = _group_identity_names(target)
    current = driver._chat_input(window)
    if target.get("isGroup"):
        current_name = _chat_input_title(current.Name) if current is not None else ""
        if _group_target_matches(current_name, target):
            return False
        # Bind to the native session list: in Weixin 4.1 the cells sit below
        # the depth a bounded main-window traversal reaches.
        session_list = _session_list(window)
        # nav (bridge sends only): a pinned group folded under "N个置顶" has no
        # cell until the fold is expanded; the caller folds back at the end.
        expanded_now = False
        if session_list is not None and nav is not None:
            expanded_now = _expand_sticky_fold_for(window, session_list, target, nav)
        # Right after an expansion every pinned row sits at the top: a short
        # search keeps expand + search + fold-back well inside the send budget.
        steps = (int(target.get("pinnedTotal") or 12) // GROUP_SESSION_WHEEL_NOTCHES + 3
                 if expanded_now else GROUP_SESSION_SCROLL_STEPS)
        session = (_find_group_session_cell(
                       window, session_list, member_names, max_steps=steps,
                       title_matches=lambda title: _group_target_matches(title, target))
                   if session_list is not None else None)
        if session is not None:
            # A click while the list still moves (smooth scroll, a new message
            # reordering it) lands on another row: settle, then locate again.
            if not any(_settle_session_list(session_list) for _ in range(3)):
                raise RuntimeError("Weixin session list kept moving; refusing to click")
            session = _find_group_session_cell(
                window, session_list, member_names, max_steps=0,
                title_matches=lambda title: _group_target_matches(title, target))
            if session is None:
                raise RuntimeError("Weixin group cell moved before it could be clicked")
            _post_control_click(session)
            deadline = time.time() + 4.0
            while time.time() < deadline:
                fresh = driver._chat_input(window)
                if fresh is not None and _group_target_matches(
                        _chat_input_title(fresh.Name), target):
                    return True
                time.sleep(0.2)
            raise RuntimeError("Weixin did not open the exact requested group chat")
        raise RuntimeError("Weixin group chat is not present in the current session list")
    if (not target.get("alwaysSearch")
            and current is not None and _personal_title_matches(current.Name, target)):
        return False
    if target.get("uniqueDisplay") and not target.get("isGroup"):
        _debug_nav_dump(driver, window, target, stage="before_session_search",
                        alreadyOpen=False,
                        currentName=str(current.Name or "") if current is not None else None)
    # Reuse exact-session navigation only for a DB-unique personal name.
    if target.get("uniqueDisplay") and not target.get("isGroup"):
        session_matches = []
        # Bind to the native session list, not a depth-limited main-window
        # traversal that may stop before the list or enter embedded webpages.
        session_list = _session_list(window)
        if session_list is not None:
            quick_steps = 6 if (nav is not None and target.get("pinned")) else 40
            found = _find_personal_session_cell(session_list, expected_name, max_steps=quick_steps)
            if found is None and nav is not None and target.get("pinned"):
                expanded_now = _expand_sticky_fold_for(window, session_list, target, nav)
                steps = (int(target.get("pinnedTotal") or 12) // GROUP_SESSION_WHEEL_NOTCHES + 4
                         if expanded_now else 40)
                found = _find_personal_session_cell(session_list, expected_name, max_steps=steps)
            if found is not None:
                session_matches.append(found)
        if len(session_matches) > 1:
            raise ValueError("Exact personal target is ambiguous in Weixin session list")
        if len(session_matches) == 1:
            # Settle and locate again (no scrolling) right before the click (see
            # the group path); a list that keeps moving is not clicked at all.
            settled = any(_settle_session_list(session_list) for _ in range(3))
            fresh = (_find_personal_session_cell(session_list, expected_name, max_steps=0)
                     if settled else None)
            session_matches = [fresh] if fresh is not None else []
        if len(session_matches) == 1:
            _post_control_click(session_matches[0])
            deadline = time.time() + 4.0
            while time.time() < deadline:
                fresh = driver._chat_input(window)
                if fresh is not None and _personal_title_matches(fresh.Name, target):
                    return True
                time.sleep(0.2)
            cell_name = ""
            try:
                cell_name = str(session_matches[0].Name or "")
            except Exception:
                cell_name = ""
            _debug_nav_dump(driver, window, target, stage="personal_session_title_failed",
                            cellName=cell_name)
            raise RuntimeError("Weixin did not open the exact requested personal chat")
    # Before searching, make sure the main window shows the chat list (a
    # 通讯录/收藏 tab or a narrow window hides it); the search controls are
    # then chosen only to the left of its right edge, never in the right pane
    # (公众号 feed, web pages, 2026-10-28).
    chat_list = _session_list(window)

    def own_search(candidate):
        return None if _right_of_session_list(candidate, chat_list) else candidate

    search = own_search(driver._search_box(window))
    if search is None:
        # Weixin 4.1.15 exposes the already-open global search editor as a
        # virtual edit with a stable AutomationId instead of the legacy class
        # and Name pair used by older builds.
        try:
            candidate = window.EditControl(AutomationId="weixin-search-input")
            if candidate.Exists(1.0, 0.2):
                search = own_search(candidate)
        except Exception:
            search = None
    if search is None:
        # Weixin 4.1.15 keeps the search editor behind a toolbar button.
        # Older builds expose the editor immediately, so preserve that fast
        # path and only open the panel when the direct lookup is absent.
        search_button = _chat_search_button(window, chat_list)
        if search_button is None:
            # The old first-match lookup, kept as a fallback but under the same
            # rule: with a chat list only a button left of its right edge, and
            # never one whose owning window is out of reach.
            legacy = window.ButtonControl(Name=SEARCH_BUTTON_NAME)
            if legacy.Exists(1.0, 0.2) and (
                    chat_list is None or _left_of_session_list_edge(legacy, chat_list)):
                try:
                    _control_hwnd(legacy)
                    search_button = legacy
                except RuntimeError:
                    search_button = None
        if search_button is not None:
            _click_main_window_control(window, search_button)
            time.sleep(0.35)
            search = own_search(driver._search_box(window))
    if search is None:
        # 4.1.15 renders the search editor in a top-level popover rather than
        # under mmui::MainWindow.  Use a bounded global UIA lookup for that
        # editor after the toolbar button has opened it.
        try:
            # The bundled uiautomation package exposes constructors at the
            # package root; importing a non-existent ``automation`` symbol
            # silently disabled the global search popover fallback.
            import uiautomation as auto
            candidate = auto.EditControl(
                searchDepth=0xFFFFFFFF,
                ClassName="mmui::XValidatorTextEdit",
                Name="搜索",
            )
            if candidate.Exists(1.0, 0.2):
                search = own_search(candidate)
        except Exception:
            search = None
    if search is None:
        for shortcut in (0x4B, 0x46):
            try:
                _post_search_shortcut(int(window.NativeWindowHandle), shortcut)
                time.sleep(0.5)
                search = own_search(driver._search_box(window))
                if search is not None:
                    break
            except Exception:
                pass
        if search is None:
            raise RuntimeError("Weixin search control is unavailable")
    value = search.GetValuePattern()
    queries = [query] + [q for q in (target.get("fallbackQueries") or []) if q and q != query]
    item = None
    try:
        for index, current in enumerate(queries):
            value.SetValue(current)
            time.sleep(0.6)
            try:
                # A fallback query (nickname / 微信号) may equal someone else's name: then only
                # the expected display name is accepted, never the query text itself.
                item = _find_exact_search_item(driver, current if index == 0 else expected_name, expected_name,
                                               timeout=7.0 if index == 0 else 5.0,
                                               function_item=bool(target.get("functionItem")))
                break
            except RuntimeError:
                if index == len(queries) - 1:
                    raise
    except (RuntimeError, ValueError):
        # No exact (or an ambiguous) result: never leave the contact's name
        # typed in the global search box (review 2026-11-09).
        try:
            value.SetValue("")
        except Exception:
            pass
        raise
    _post_control_click(item)
    # Closing the search box after the click is what lets the opened chat's
    # input become visible (2026-12-01: a unique remark ending in a period was
    # found in search, but the overlay stayed up and title verification failed).
    try:
        value.SetValue("")
    except Exception:
        pass
    deadline = time.time() + 6.0
    while time.time() < deadline:
        fresh = driver._chat_input(window)
        title = _chat_input_title(fresh.Name) if fresh is not None else ""
        if fresh is not None and _personal_title_matches(fresh.Name, target):
            return True
        if title == DEACTIVATED_CHAT_TITLE:
            # The contact row still exists but the account is gone; nothing can be edited.
            raise RuntimeError("Contact account is deactivated (" + DEACTIVATED_CHAT_TITLE + ")")
        time.sleep(0.2)
    raise RuntimeError("Weixin did not open the exact requested chat")


SAME_TITLE_SETTLE_S = 2.0  # time for Weixin to switch chats when the title cannot show that it did


def _open_send_target(driver, window, target: dict, nav: dict) -> bool:
    """_open_chat_window_message for a send, where the title alone proves who is open.

    If another chat can have the target's title and a chat with that title is
    open, a click that Weixin ignores would look like success.  So File Transfer
    is opened first, and nothing is sent while the title stays the same.  For
    File Transfer itself there is no neutral chat to open first (any other chat
    would be marked as read), so a possible double only gets time to go away.
    """
    if target.get("alwaysSearch") and not target.get("isGroup") and not target.get("functionItem"):
        def same_title():
            current = driver._chat_input(window)
            return current is not None and _personal_title_matches(current.Name, target)

        if same_title():
            _open_chat_window_message(driver, window, {
                "query": "文件传输助手", "expectedName": "文件传输助手",
                "alwaysSearch": True, "functionItem": True,
            })
            if same_title():
                raise SendOperationError("The open chat has the same title and may be somebody else's",
                                         stage="navigate", dispatch_attempted=False)
    opened = _open_chat_window_message(driver, window, target, nav)
    if target.get("functionItem") and target.get("nameClash"):
        time.sleep(SAME_TITLE_SETTLE_S)
    return opened


def _personal_control_hwnd(control) -> int:
    """Resolve the native owner through Weixin's observed deep virtual tree."""
    current = control
    for _ in range(32):
        hwnd = int(getattr(current, "NativeWindowHandle", 0) or 0)
        if hwnd:
            return hwnd
        current = current.GetParentControl()
        if current is None:
            break
    raise SendOperationError("Personal control has no bounded native owner",
                             stage="send_control_preflight")


def _personal_send_control(input_control, window):
    """Bind one semantic Send button to this exact personal input and native window."""
    input_id = tuple(input_control.GetRuntimeId())
    container = input_control
    for _ in range(10):
        if (container.ClassName or "") == "mmui::ChatInputView":
            break
        container = container.GetParentControl()
        if container is None:
            raise SendOperationError("Exact input has no chat input container", stage="send_control_preflight")
    else:
        raise SendOperationError("Exact input container is too far away", stage="send_control_preflight")
    window_hwnd = int(window.NativeWindowHandle)
    if _personal_control_hwnd(input_control) != window_hwnd or _personal_control_hwnd(container) != window_hwnd:
        raise SendOperationError("Input is outside the verified native window", stage="send_control_preflight")
    matches = []
    inspected = [0]
    def walk(control, depth=0):
        if depth > 8 or inspected[0] >= 200:
            raise SendOperationError("Chat input control tree exceeded safe bounds", stage="send_control_preflight")
        inspected[0] += 1
        if (control.ControlTypeName == "ButtonControl"
                and (control.Name or "") in {"发送", "发送(S)", "发送(s)", "发送 (S)", "Send", "Send(S)", "Send (S)"}):
            matches.append(control)
        for child in control.GetChildren():
            walk(child, depth + 1)
    walk(container)
    if len(matches) != 1:
        raise SendOperationError("Exact chat input has no unique Send button", stage="send_control_preflight")
    button = matches[0]
    if _personal_control_hwnd(button) != window_hwnd:
        raise SendOperationError("Send button is outside the verified native window", stage="send_control_preflight")
    invoker = button.GetInvokePattern()
    if invoker is None:
        raise SendOperationError("Exact Send button has no Invoke pattern", stage="send_control_preflight")
    return {
        "inputId": input_id,
        "containerId": tuple(container.GetRuntimeId()),
        "buttonId": tuple(button.GetRuntimeId()),
        "button": button,
        "invoke": invoker,
        "windowHwnd": window_hwnd,
    }


def background_send_text(target: dict, text: str, *, probe_only: bool = False) -> dict:
    """Send without clipboard, SetCursorPos, mouse_event, keybd_event or SendInput.

    ``probe_only`` (send_text_preflight, 2026-11-09): run navigation, target
    verification, the Send-control binding (personal) and the draft guard,
    then return before anything is typed, clicked or dispatched.
    """
    if target.get("isGroup"):
        # C-01: an unnamed group must be identifiable by its exact title.
        # Refuse before any UI module is loaded or any window is touched.
        _group_identity_names(target)
    import win32gui
    from wechatauto.uia_driver import WeChatUIA

    timings = {}
    stage = "native_preflight"
    dispatch_attempted = False
    preflight_started = time.perf_counter()
    try:
        session = detect_native_session()
        timings["nativePreflightMs"] = _elapsed_ms(preflight_started)
        if session.get("state") != "chat_ui":
            raise SendOperationError(
                f"WeChat native session is not ready for send: {session.get('state')}",
                stage=stage,
            )

        previous_foreground = int(win32gui.GetForegroundWindow() or 0)
        stage = "uia_attach"
        attach_started = time.perf_counter()
        driver = WeChatUIA(timeout=5)
        window = driver._find_main()
        if window is None:
            driver._wake_accessibility()
            time.sleep(0.3)
            window = driver._find_main()
        timings["uiaAttachMs"] = _elapsed_ms(attach_started)
        if window is None:
            raise SendOperationError(
                "Weixin UI Automation main window is unavailable",
                stage=stage,
            )
        driver._win = window
    except SendOperationError:
        raise
    except Exception as exc:
        raise SendOperationError(str(exc), stage=stage) from exc

    input_control = None
    input_value = None
    dispatched = False
    nav = {}
    try:
        stage = "navigate"
        navigation_started = time.perf_counter()
        navigation_required = _open_send_target(driver, window, target, nav)
        timings["navigateMs"] = _elapsed_ms(navigation_started)
        stage = "target_verify"
        input_control = driver._chat_input(window)
        if input_control is None:
            raise SendOperationError("Exact target verification failed before send", stage=stage)
        if target.get("isGroup"):
            _group_identity_names(target)
            if not _group_target_matches(_chat_input_title(input_control.Name), target):
                raise SendOperationError(
                    "Exact group target verification failed before send: group identity not exact",
                    stage=stage,
                    dispatch_attempted=False,
                )
        elif not _personal_title_matches(input_control.Name, target):
            raise SendOperationError("Exact target verification failed before send", stage=stage)
        if target.get("isGroup"):
            # Fix 2026-11-09: never overwrite the user's group draft either
            # (SetValue(text) replaced it and the failure path cleared it to
            # ""), same rule as the personal, file and @ paths.  Checked before
            # the focus click so a refused send touches nothing.
            stage = "existing_draft_guard"
            if input_control.GetValuePattern().Value != "":
                raise SendOperationError("Exact chat already contains a draft", stage=stage,
                                         dispatch_attempted=False)
            if not probe_only:
                # Opening a group from its session cell leaves Qt keyboard focus in
                # the session list, where the posted Enter is ignored.  The virtual
                # editor has no HWND chain, so click it through the main window.
                stage = "focus_input"
                _post_window_click(int(window.NativeWindowHandle), input_control)
                time.sleep(0.15)
        # LegacyIAccessible.SetValue updates the Qt edit without activating the
        # Weixin window. Navigation uses window messages; personal dispatch
        # invokes only the verified chat's Send button.
        personal_binding = None
        if not target.get("isGroup"):
            stage = "send_control_preflight"
            personal_binding = _personal_send_control(input_control, window)
            # Never overwrite an existing draft, including whitespace or placeholders
            # — except in filehelper when the text cryptographically matches a prior
            # gateway-prepared/indeterminate self-push draft (backed up before clearing).
            stage = "existing_draft_guard"
            existing_draft = input_control.GetValuePattern().Value
            if existing_draft != "":
                cleared_stale = False
                if target.get("functionItem") and not probe_only:
                    match = _match_gateway_filehelper_draft(existing_draft)
                    if match is not None:
                        info = _backup_and_clear_filehelper_draft(
                            input_control, existing_draft, "stale-guard", match
                        )
                        timings["clearedStaleGatewayDraft"] = info
                        cleared_stale = bool(info.get("cleared"))
                if not cleared_stale:
                    raise SendOperationError("Exact chat already contains a draft", stage=stage)
        if probe_only:
            probe = {
                "probeOnly": True,
                "dispatched": False,
                "chatNavigationRequired": navigation_required,
                "inputFound": True,
                "draftEmpty": True,
                "isGroup": bool(target.get("isGroup")),
                "usesClipboard": False,
                "usesSendInput": False,
                "usesHostCursor": False,
                "timings": timings,
            }
            if personal_binding is not None:
                button = personal_binding["button"]
                probe["sendControl"] = {
                    "name": str(button.Name or ""),
                    "className": str(button.ClassName or ""),
                    "hasInvoke": personal_binding["invoke"] is not None,
                    "ownerHwndMatches": True,
                }
            return probe
        stage = "prepare_text"
        if target.get("functionItem"):
            _record_filehelper_prepared(text)
        input_value = input_control.GetLegacyIAccessiblePattern()
        input_value.SetValue(text)
        time.sleep(0.1)
        value_reader = input_control.GetValuePattern()
        if not matches_prepared_text(value_reader.Value, text):
            raise SendOperationError("Weixin input did not accept the complete text", stage=stage)
        if personal_binding is not None:
            stage = "send_control_verify"
            fresh_input = driver._chat_input(window)
            if (fresh_input is None
                    or not _personal_title_matches(fresh_input.Name, target)
                    or tuple(fresh_input.GetRuntimeId()) != personal_binding["inputId"]):
                raise SendOperationError("Exact input changed before dispatch", stage=stage)
            fresh_binding = _personal_send_control(fresh_input, window)
            if any(fresh_binding[key] != personal_binding[key]
                   for key in ("inputId", "containerId", "buttonId", "windowHwnd")):
                raise SendOperationError("Exact Send control changed before dispatch", stage=stage)
            if not fresh_binding["button"].IsEnabled:
                raise SendOperationError("Exact Send button is disabled", stage=stage)
            if not matches_prepared_text(fresh_input.GetValuePattern().Value, text):
                raise SendOperationError("Exact input text changed before dispatch", stage=stage)
        stage = "dispatch"
        dispatch_started = time.perf_counter()
        dispatch_attempted = True
        if personal_binding is not None:
            # Exactly one action: never fall back to Enter after an Invoke error.
            fresh_binding["invoke"].Invoke()
        else:
            _post_enter(int(window.NativeWindowHandle))
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if value_reader.Value == "":
                dispatched = True
                break
            time.sleep(0.1)
        dispatch_method = "invoke" if personal_binding is not None else "enter"
        if not dispatched and personal_binding is not None:
            # Fix 2026-10-28 (GW9): this Weixin build ignores UIA Invoke on the
            # personal Send button (probe: Invoke left the text, a posted Enter
            # sent it).  Weixin empties the input synchronously when it sends,
            # so text still unchanged after 3 s means nothing was sent: send
            # once with Enter, the group path's action, in the same verified chat.
            stage = "dispatch_enter_fallback"
            fresh_input = driver._chat_input(window)
            if (fresh_input is not None
                    and _personal_title_matches(fresh_input.Name, target)
                    and tuple(fresh_input.GetRuntimeId()) == personal_binding["inputId"]
                    and matches_prepared_text(fresh_input.GetValuePattern().Value, text)):
                _post_window_click(int(window.NativeWindowHandle), fresh_input)
                time.sleep(0.15)
                _post_enter(int(window.NativeWindowHandle))
                dispatch_method = "invoke+enter-fallback"
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    if value_reader.Value == "":
                        dispatched = True
                        break
                    time.sleep(0.1)
            stage = "dispatch"
        timings["dispatchMs"] = _elapsed_ms(dispatch_started)
        timings["dispatchMethod"] = dispatch_method
        if not dispatched:
            # After semantic dispatch, preserve evidence and any in-flight text
            # for real personal contacts. For filehelper self-pushes, backup and
            # clear only if the editor still holds our exact unconsumed text so
            # future assistant notifications are not permanently deadlocked.
            if target.get("isGroup"):
                input_value.SetValue("")
            elif target.get("functionItem"):
                try:
                    cur_val = input_control.GetValuePattern().Value
                    if cur_val and matches_prepared_text(cur_val, text):
                        timings["clearedUnconsumedFilehelperDraft"] = _backup_and_clear_filehelper_draft(
                            input_control, cur_val, "dispatch-unconsumed"
                        )
                except Exception:
                    pass
            raise SendOperationError(
                "Weixin did not consume the prepared text",
                stage=stage,
                dispatch_attempted=True,
            )
        return {
            "backend": ("uia-invokepattern-sendbutton" if dispatch_method == "invoke"
                        else "uia-invoke-then-windowmessage-enter" if personal_binding is not None
                        else "uia-valuepattern-windowmessage"),
            "dispatched": True,
            "foregroundNavigationRequired": False,
            "chatNavigationRequired": navigation_required,
            "usesClipboard": False,
            "usesSendInput": False,
            "usesHostCursor": False,
            "timings": timings,
        }
    except SendOperationError:
        raise
    except Exception as exc:
        raise SendOperationError(
            str(exc), stage=stage, dispatch_attempted=dispatch_attempted
        ) from exc
    finally:
        if (not dispatched and input_value is not None
                and (target.get("isGroup") or target.get("functionItem") or not dispatch_attempted)):
            try:
                # Clear only our unchanged draft in the still-verified target.
                name_matches = (
                    _group_target_matches(_chat_input_title(input_control.Name), target)
                    if target.get("isGroup") else
                    _chat_title_matches(input_control.Name, target["expectedName"])
                )
                cur_val = input_control.GetValuePattern().Value if name_matches else ""
                if name_matches and cur_val and matches_prepared_text(cur_val, text):
                    if target.get("functionItem") and dispatch_attempted:
                        _backup_and_clear_filehelper_draft(input_control, cur_val, "finally-unconsumed")
                    else:
                        input_value.SetValue("")
            except Exception:
                pass
        # Last UI step: folding back closes a folded chat, so never before the
        # send, its readback-relevant checks and the draft cleanup above.
        global _LAST_STICKY_FOLD
        _fold_back(window, nav, driver)
        _LAST_STICKY_FOLD = dict(nav["stickyFold"]) if nav.get("stickyFold") else None
        if nav.get("stickyFold"):
            timings["stickyFold"] = dict(nav["stickyFold"])
        _restore_foreground(previous_foreground)


# ---------------------------------------------------------------------------
# File send through the exact chat's "发送文件" dialog (2026-11-08, revised
# 2026-11-09 after an adversarial review).
# Weixin auto-updated to 4.2.0.9 on 2026-11-04; the native cgi220-222 file
# backend is pinned to 4.1.15.13 and now refuses (unsupported_build).  This
# path drives the chat UI instead: posted click on the verified chat's 发送文件
# button, WM_SETTEXT into the common dialog's file-name edit (control 1148),
# IDOK, exactly one attachment (U+FFFC) must then be in the input, and ONE
# dispatch action (click the input + posted Enter, the action probed to work).
# No clipboard, no SendInput, no host cursor.
#
# Safety rules (review 2026-11-09):
# * Only Weixin builds listed in native-files\state\uia-verified-builds.json
#   (default 4.2.0.9) may use it; a filehelper self-test may run on any build.
# * The logged-in account must equal the caller's expectedWxid.
# * Once IDOK is posted the file may be in a chat input: a later failure is
#   "not dispatched" only if the attachment is proven absent or was cleared
#   and read back empty; otherwise it is reported as dispatch_attempted=True
#   (indeterminate, never retried automatically).
# * Readback accepts only a locally originated (origin_source=1), server
#   confirmed (status=2, server_id<>0) appmsg type 6 row after the baseline
#   whose title and md5 equal the staged file.
# * The staged file is held open deny-write/deny-delete until the op returns.
# ---------------------------------------------------------------------------
FILE_SEND_ROOT = RUNTIME_HOME / "native-files" / "uploads"
FILE_SEND_MAX_BYTES = 50 * 1024 * 1024
FILE_SEND_EXTENSIONS = frozenset({"pdf", "zip", "docx", "xlsx", "pptx", "txt", "csv", "md"})
FILE_SEND_IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp"})
FILE_UIA_BUILDS_PATH = RUNTIME_HOME / "native-files" / "state" / "uia-verified-builds.json"
FILE_UIA_DEFAULT_BUILDS = {"4.2.0.9": {"images": False, "source": "probe 2026-11-08"}}
FILE_DIALOG_STATE_PATH = RUNTIME_HOME / "state" / "uia-file-dialogs.json"
FILE_ATTACHMENT_CHAR = "￼"
FILE_DIALOG_EDIT_ID = 1148
FILE_DIALOG_TITLES = frozenset({"选择文件", "打开", "Open"})
FILE_BUTTON_NAMES = frozenset({"发送文件", "Send File", "Send file"})
APPMSG_TYPE_MASK = 0xFFFFFFFF


def uia_verified_builds() -> dict:
    """{build: {"images": bool, ...}} from the allowlist file (default 4.2.0.9)."""
    try:
        value = json.loads(FILE_UIA_BUILDS_PATH.read_text(encoding="utf-8"))
        if isinstance(value, dict) and isinstance(value.get("builds"), dict):
            return {str(k): (v if isinstance(v, dict) else {}) for k, v in value["builds"].items()}
    except FileNotFoundError:
        pass
    except Exception:
        return {}
    return dict(FILE_UIA_DEFAULT_BUILDS)


def weixin_build(pid: int | None = None) -> str | None:
    """FileVersion of the running Weixin.exe (e.g. '4.2.0.9'), None if unknown."""
    try:
        import psutil
        import win32api
        exe = None
        if pid:
            exe = psutil.Process(int(pid)).exe()
        else:
            for proc in psutil.process_iter(["name", "exe"]):
                if (proc.info.get("name") or "").lower() == "weixin.exe" and proc.info.get("exe"):
                    exe = proc.info["exe"]
                    break
        if not exe:
            return None
        info = win32api.GetFileVersionInfo(exe, "\\")
        ms, ls = int(info["FileVersionMS"]), int(info["FileVersionLS"])
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return None


class _StagedFileGuard:
    """Hold the staged file open deny-write/deny-delete (FILE_SHARE_READ only)."""

    def __init__(self, path: str):
        self.path = path
        self.handle = None

    def __enter__(self):
        try:
            import win32file
            self.handle = win32file.CreateFile(
                self.path, 0x80000000, 0x00000001, None, 3, 0x80, None)  # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING
        except ImportError:
            self.handle = None  # non-Windows unit tests
        except Exception as exc:
            raise SendOperationError(f"staged file cannot be locked for sending: {type(exc).__name__}",
                                     stage="validation", dispatch_attempted=False) from exc
        return self

    def __exit__(self, *unused):
        if self.handle is not None:
            try:
                self.handle.Close()
            except Exception:
                pass
        return False


def _validate_send_file(path_text: str, expected_sha256: str, expected_name: str,
                        allow_images: bool = False) -> dict:
    def refuse(message):
        return SendOperationError(message, stage="validation", dispatch_attempted=False)
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256 or ""):
        raise refuse("sha256 (lowercase hex) is required")
    try:
        root = FILE_SEND_ROOT.resolve(strict=True)
        original = Path(path_text)
        resolved = original.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise refuse(f"file is not a staged upload: {type(exc).__name__}") from exc
    if (not path_text or not original.is_absolute() or resolved == root
            or root not in resolved.parents or original.is_symlink() or not resolved.is_file()
            or str(resolved) != path_text):
        raise refuse("file must be a staged upload under native-files\\uploads (exact resolved path)")
    name = resolved.name
    if expected_name and name != expected_name:
        raise refuse("staged file name differs from the request")
    extension = Path(name).suffix.lower().lstrip(".")
    allowed = FILE_SEND_EXTENSIONS | (FILE_SEND_IMAGE_EXTENSIONS if allow_images else frozenset())
    if (not name or name.startswith(".") or name != name.strip() or name[-1:] == "."
            or "%" in path_text or re.search(r'[\x00-\x1f\x7f<>:"/\\|?*]', name)
            or extension not in allowed):
        raise refuse("unsupported file name or extension for the UI file route")
    size = resolved.stat().st_size
    if not 0 < size <= FILE_SEND_MAX_BYTES:
        raise refuse("file size out of range")
    digest, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    with resolved.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
            md5.update(chunk)
    if digest.hexdigest() != expected_sha256:
        raise refuse("staged file sha256 differs from the request")
    return {"path": str(resolved), "name": name, "size": size,
            "sha256": digest.hexdigest(), "md5": md5.hexdigest()}


def _window_pid(hwnd: int) -> int:
    import win32process
    return int(win32process.GetWindowThreadProcessId(hwnd)[1])


def _weixin_dialogs(pid: int) -> list:
    """Visible top-level #32770 windows (file dialogs / message boxes) of Weixin."""
    import win32gui
    found = []

    def callback(hwnd, _):
        try:
            if (win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == "#32770"
                    and _window_pid(hwnd) == pid):
                found.append(int(hwnd))
        except Exception:
            pass
        return True
    win32gui.EnumWindows(callback, None)
    return found


def _file_dialog_name_edit(dialog: int):
    import win32gui
    matches = []

    def callback(hwnd, _):
        try:
            if (win32gui.GetClassName(hwnd) == "Edit"
                    and win32gui.GetDlgCtrlID(hwnd) == FILE_DIALOG_EDIT_ID):
                parent = win32gui.GetParent(hwnd)
                grand = win32gui.GetParent(parent) if parent else 0
                if (parent and win32gui.GetClassName(parent) == "ComboBox"
                        and grand and win32gui.GetClassName(grand) == "ComboBoxEx32"):
                    matches.append(int(hwnd))
        except Exception:
            pass
        return True
    win32gui.EnumChildWindows(dialog, callback, None)
    return matches[0] if len(matches) == 1 else None


def _edit_text(edit: int) -> str:
    import win32con
    import win32gui
    length = int(win32gui.SendMessage(edit, win32con.WM_GETTEXTLENGTH, 0, 0))
    buffer = win32gui.PyMakeBuffer((length + 1) * 2)
    copied = int(win32gui.SendMessage(edit, win32con.WM_GETTEXT, length + 1, buffer))
    return bytes(buffer)[:copied * 2].decode("utf-16-le", "replace")


def _dialog_text(dialog: int) -> str:
    try:
        import uiautomation as auto
        parts = []

        def walk(control, depth=0):
            if depth > 5 or len(parts) > 12:
                return
            for child in control.GetChildren():
                if child.ControlTypeName == "TextControl" and child.Name:
                    parts.append(child.Name)
                walk(child, depth + 1)
        walk(auto.ControlFromHandle(dialog))
        return " | ".join(parts)[:300]
    except Exception:
        return ""


def _window_gone(hwnd: int, timeout: float) -> bool:
    import win32gui
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if not (win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd)):
                return True
        except Exception:
            return True
        time.sleep(0.1)
    try:
        return not (win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd))
    except Exception:
        return True


def _dismiss_dialog(dialog: int, timeout: float = 2.5) -> bool:
    """Cancel a file dialog or a message box by window messages; True once it is gone.

    Unknown boxes are cancelled (取消/Cancel/close), never accepted; a box with
    a single 确定/OK button is acknowledged with BM_CLICK on that button.
    """
    import win32con
    import win32gui
    try:
        if not win32gui.IsWindow(dialog):
            return True
        if _file_dialog_name_edit(dialog):
            win32gui.PostMessage(dialog, win32con.WM_COMMAND, (win32con.BN_CLICKED << 16) | 2,
                                 win32gui.GetDlgItem(dialog, 2))
            return _window_gone(dialog, timeout)
        buttons = []

        def callback(hwnd, _):
            try:
                if win32gui.GetClassName(hwnd) == "Button" and win32gui.IsWindowVisible(hwnd):
                    buttons.append((int(hwnd), win32gui.GetWindowText(hwnd).replace("&", "")))
            except Exception:
                pass
            return True
        win32gui.EnumChildWindows(dialog, callback, None)
        cancel = [b for b in buttons if b[1] in {"取消", "Cancel", "否", "No"}]
        if cancel:
            win32gui.PostMessage(cancel[0][0], win32con.BM_CLICK, 0, 0)
        elif len(buttons) == 1 and buttons[0][1] in {"确定", "OK"}:
            win32gui.PostMessage(buttons[0][0], win32con.BM_CLICK, 0, 0)
        else:
            win32gui.PostMessage(dialog, win32con.WM_CLOSE, 0, 0)
        if _window_gone(dialog, timeout):
            return True
        win32gui.PostMessage(dialog, win32con.WM_CLOSE, 0, 0)
        return _window_gone(dialog, 1.0)
    except Exception:
        return False


def _remember_dialog(hwnd: int, pid: int, opened: bool) -> None:
    """Track only the file dialogs this worker opened (so a sweep never closes the user's)."""
    try:
        try:
            data = json.loads(FILE_DIALOG_STATE_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                data = []
        except Exception:
            data = []
        data = [d for d in data if isinstance(d, dict) and d.get("hwnd") != hwnd][-20:]
        if opened:
            data.append({"hwnd": int(hwnd), "pid": int(pid), "at": time.time()})
        FILE_DIALOG_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FILE_DIALOG_STATE_PATH.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def _clear_own_stale_dialogs(pid: int) -> list:
    """Close file dialogs THIS route opened earlier (and message boxes they own)."""
    import win32gui
    try:
        tracked = json.loads(FILE_DIALOG_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        tracked = []
    ours = {int(d["hwnd"]) for d in tracked if isinstance(d, dict) and d.get("pid") == pid and d.get("hwnd")}
    closed = []
    for _ in range(3):
        stale = []
        for hwnd in _weixin_dialogs(pid):
            try:
                owner = win32gui.GetWindow(hwnd, 4)  # GW_OWNER
            except Exception:
                owner = 0
            if hwnd in ours or owner in ours:
                stale.append(hwnd)
        if not stale:
            break
        # message boxes (owned by our dialog) first, then the dialogs themselves
        stale.sort(key=lambda h: 0 if h not in ours else 1)
        for hwnd in stale:
            if _dismiss_dialog(hwnd):
                closed.append(hwnd)
    for hwnd in ours:
        try:
            if not (win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd)):
                _remember_dialog(hwnd, pid, opened=False)
        except Exception:
            _remember_dialog(hwnd, pid, opened=False)
    return closed


def _chat_file_button(input_control, window):
    container = input_control
    for _ in range(10):
        if (container.ClassName or "") == "mmui::ChatInputView":
            break
        container = container.GetParentControl()
        if container is None:
            raise SendOperationError("Exact input has no chat input container", stage="file_button_preflight")
    else:
        raise SendOperationError("Exact input container is too far away", stage="file_button_preflight")
    matches = []
    inspected = [0]

    def walk(control, depth=0):
        if depth > 8 or inspected[0] >= 300:
            raise SendOperationError("Chat input control tree exceeded safe bounds",
                                     stage="file_button_preflight")
        inspected[0] += 1
        if control.ControlTypeName == "ButtonControl" and (control.Name or "") in FILE_BUTTON_NAMES:
            matches.append(control)
        for child in control.GetChildren():
            walk(child, depth + 1)
    walk(container)
    if len(matches) != 1:
        raise SendOperationError("Exact chat input has no unique 发送文件 button", stage="file_button_preflight")
    if _personal_control_hwnd(matches[0]) != int(window.NativeWindowHandle):
        raise SendOperationError("发送文件 button is outside the verified native window",
                                 stage="file_button_preflight")
    return matches[0]


def _wait_input_value(reader, expected: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if reader.Value == expected:
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def background_send_file(target: dict, file_path: str, *, dry_run: bool = False) -> dict:
    """Attach one staged file through the verified chat's file dialog, then dispatch once.

    ``dry_run`` (self-test / preflight): open the dialog, verify the path, CANCEL,
    and confirm nothing was attached.  Never sends.
    """
    if target.get("isGroup"):
        _group_identity_names(target)
    import win32con
    import win32gui
    from wechatauto.uia_driver import WeChatUIA

    timings = {}
    stage = "native_preflight"
    started = time.perf_counter()
    try:
        session = detect_native_session()
        if session.get("state") != "chat_ui":
            raise SendOperationError(
                f"WeChat native session is not ready for send: {session.get('state')}", stage=stage)
        previous_foreground = int(win32gui.GetForegroundWindow() or 0)
        stage = "uia_attach"
        driver = WeChatUIA(timeout=5)
        window = driver._find_main()
        if window is None:
            driver._wake_accessibility()
            time.sleep(0.3)
            window = driver._find_main()
        if window is None:
            raise SendOperationError("Weixin UI Automation main window is unavailable", stage=stage)
        driver._win = window
    except SendOperationError:
        raise
    except Exception as exc:
        raise SendOperationError(str(exc), stage=stage) from exc
    timings["preflightMs"] = _elapsed_ms(started)
    hwnd = int(window.NativeWindowHandle)
    pid = _window_pid(hwnd)
    state = {"dialog": None, "clickPosted": False, "confirmPosted": False,
             "dispatchAttempted": False, "dispatched": False, "before": set()}

    def title_ok(control) -> bool:
        if control is None:
            return False
        if target.get("isGroup"):
            return _group_target_matches(_chat_input_title(control.Name), target)
        return _chat_title_matches(control.Name, target["expectedName"])

    def settle_after_confirm() -> str:
        """After IDOK and before any dispatch: 'clear' (nothing left), else a reason."""
        deadline = time.time() + 5.0
        seen_attachment = False
        while time.time() < deadline:
            fresh = driver._chat_input(window)
            if fresh is None or not title_ok(fresh):
                return "chat_changed"
            value = fresh.GetValuePattern().Value
            if value == FILE_ATTACHMENT_CHAR:
                seen_attachment = True
                fresh.GetLegacyIAccessiblePattern().SetValue("")
                if _wait_input_value(fresh.GetValuePattern(), "", 2.0):
                    return "clear"
                return "attachment_not_cleared"
            if value not in ("", None):
                return "unexpected_input_value"
            time.sleep(0.25)
        return "clear" if not seen_attachment else "attachment_not_cleared"

    nav = {}
    try:
        stage = "dialog_preflight"
        stale = _clear_own_stale_dialogs(pid)
        if stale:
            timings["ownStaleDialogsClosed"] = len(stale)
        if _weixin_dialogs(pid):
            raise SendOperationError("Another Weixin dialog is open", stage=stage)
        stage = "navigate"
        navigation_started = time.perf_counter()
        navigation_required = _open_send_target(driver, window, target, nav)
        timings["navigateMs"] = _elapsed_ms(navigation_started)
        stage = "target_verify"
        input_control = driver._chat_input(window)
        if not title_ok(input_control):
            raise SendOperationError("Exact target verification failed before file send", stage=stage)
        stage = "existing_draft_guard"
        if input_control.GetValuePattern().Value != "":
            raise SendOperationError("Exact chat already contains a draft", stage=stage)
        stage = "file_button_preflight"
        button = _chat_file_button(input_control, window)
        stage = "open_file_dialog"
        dialog_started = time.perf_counter()
        state["before"] = set(_weixin_dialogs(pid))
        # UIA Invoke on this Qt button does not open the dialog (probe
        # 2026-11-08); a click posted to the main window does.
        state["clickPosted"] = True
        _post_window_click(hwnd, button)
        deadline = time.time() + 8.0
        while time.time() < deadline and state["dialog"] is None:
            for candidate in _weixin_dialogs(pid):
                if candidate not in state["before"] and _file_dialog_name_edit(candidate):
                    state["dialog"] = candidate
                    _remember_dialog(candidate, pid, opened=True)
                    break
            if state["dialog"] is None:
                time.sleep(0.15)
        if state["dialog"] is None:
            raise SendOperationError("Weixin file dialog did not open", stage=stage)
        dialog = state["dialog"]
        time.sleep(0.3)
        stage = "file_dialog_path"
        edit = _file_dialog_name_edit(dialog)
        if not edit:
            raise SendOperationError("File dialog has no unique file-name edit", stage=stage)
        win32gui.SendMessage(edit, win32con.WM_SETTEXT, 0, file_path)
        if _edit_text(edit) != file_path:
            raise SendOperationError("File dialog did not accept the exact path", stage=stage)
        time.sleep(0.25)
        if _edit_text(edit) != file_path or _file_dialog_name_edit(dialog) != edit:
            raise SendOperationError("File dialog path changed before confirmation", stage=stage)
        if dry_run:
            stage = "dry_run_cancel"
            closed = _dismiss_dialog(dialog)
            if closed:
                _remember_dialog(dialog, pid, opened=False)
                state["dialog"] = None
            fresh = driver._chat_input(window)
            value = fresh.GetValuePattern().Value if fresh is not None else None
            if not closed or value != "":
                raise SendOperationError("Dry run left a dialog or input behind", stage=stage)
            timings["fileDialogMs"] = _elapsed_ms(dialog_started)
            return {"backend": "uia-file-dialog", "dryRun": True, "dispatched": False,
                    "chatNavigationRequired": navigation_required, "timings": timings}
        stage = "file_dialog_confirm"
        before_ok = set(_weixin_dialogs(pid))
        state["confirmPosted"] = True
        win32gui.PostMessage(dialog, win32con.WM_COMMAND, (win32con.BN_CLICKED << 16) | 1,
                             win32gui.GetDlgItem(dialog, 1))
        if not _window_gone(dialog, 10.0):
            extra = [h for h in _weixin_dialogs(pid) if h not in before_ok]
            message = "; ".join(_dialog_text(h) for h in extra)
            raise SendOperationError(f"File dialog did not close: {message}"[:300], stage=stage)
        _remember_dialog(dialog, pid, opened=False)
        state["dialog"] = None
        timings["fileDialogMs"] = _elapsed_ms(dialog_started)
        stage = "attachment_verify"
        fresh = driver._chat_input(window)
        if not title_ok(fresh):
            raise SendOperationError("Chat changed after file selection", stage=stage)
        reader = fresh.GetValuePattern()
        attached = _wait_input_value(reader, FILE_ATTACHMENT_CHAR, 8.0)
        popups = _weixin_dialogs(pid)
        if popups:
            message = "; ".join(_dialog_text(h) for h in popups)
            raise SendOperationError(f"Weixin showed a dialog after file selection: {message}"[:300],
                                     stage=stage)
        if not attached:
            raise SendOperationError("Weixin input does not hold exactly one attachment", stage=stage)
        input_control = driver._chat_input(window)
        if not title_ok(input_control) or input_control.GetValuePattern().Value != FILE_ATTACHMENT_CHAR:
            raise SendOperationError("Chat or attachment changed before dispatch", stage=stage)
        # Exactly ONE dispatch action (review 2026-11-09): the probed working
        # action is a click on the verified input + a posted Enter.  UIA Invoke
        # on 发送 is ignored by this build; it is not used, so there is never a
        # second action after an unobserved first one.
        stage = "dispatch"
        dispatch_started = time.perf_counter()
        _post_window_click(hwnd, input_control)
        time.sleep(0.15)
        if not title_ok(driver._chat_input(window)):
            raise SendOperationError("Chat changed while focusing the input", stage=stage)
        state["dispatchAttempted"] = True
        _post_enter(hwnd)
        state["dispatched"] = _wait_input_value(reader, "", 6.0)
        timings["dispatchMs"] = _elapsed_ms(dispatch_started)
        timings["dispatchMethod"] = "click+enter"
        if not state["dispatched"]:
            raise SendOperationError("Weixin did not consume the attached file", stage=stage,
                                     dispatch_attempted=True)
        return {
            "backend": "uia-file-dialog",
            "dispatched": True,
            "chatNavigationRequired": navigation_required,
            "usesClipboard": False,
            "usesSendInput": False,
            "usesHostCursor": False,
            "timings": timings,
        }
    except SendOperationError as exc:
        exc.dispatch_attempted = exc.dispatch_attempted or state["dispatchAttempted"]
        if state["confirmPosted"] and not state["dispatchAttempted"]:
            outcome = "unknown"
            try:
                for popup in _weixin_dialogs(pid):
                    _dismiss_dialog(popup)
                outcome = settle_after_confirm()
            except Exception as settle_exc:
                outcome = f"settle_error:{type(settle_exc).__name__}"
            if outcome != "clear" or _weixin_dialogs(pid):
                # The file may be (or become) a draft in some chat: never call this retryable.
                exc.dispatch_attempted = True
                exc.stage = f"{exc.stage}:post_confirm_{outcome}"
        raise
    except Exception as exc:
        raise SendOperationError(str(exc), stage=stage,
                                 dispatch_attempted=state["dispatchAttempted"] or state["confirmPosted"]) from exc
    finally:
        try:
            if state["dialog"] is not None:
                if _dismiss_dialog(state["dialog"]):
                    _remember_dialog(state["dialog"], pid, opened=False)
            elif state["clickPosted"] and not state["confirmPosted"]:
                # A dialog that opened after we gave up must not stay modal.
                late_deadline = time.time() + 5.0
                while time.time() < late_deadline:
                    late = [h for h in _weixin_dialogs(pid)
                            if h not in state["before"] and _file_dialog_name_edit(h)]
                    if late:
                        for h in late:
                            _remember_dialog(h, pid, opened=True)
                            if _dismiss_dialog(h):
                                _remember_dialog(h, pid, opened=False)
                        break
                    time.sleep(0.25)
        except Exception:
            pass
        # Last UI step (folding back closes a folded chat; see background_send_text).
        _fold_back(window, nav, driver)
        if nav.get("stickyFold"):
            timings["stickyFold"] = dict(nav["stickyFold"])
        _restore_foreground(previous_foreground)


def _image_message_info(content) -> dict | None:
    """Parse a local_type=3 image XML body into {md5, originSourceMd5, hdMd5, length, hdLength}."""
    import xml.etree.ElementTree as ElementTree

    text = decode_message_content(content, "图片")
    starts = [index for index in (text.find("<?xml"), text.find("<msg"), text.find("<img"))
              if index >= 0]
    if not starts:
        return None
    body = text[min(starts):]
    root = None
    for candidate in (body, body[:body.rfind("</msg>") + 6] if "</msg>" in body else None):
        if not candidate:
            continue
        try:
            root = ElementTree.fromstring(candidate)
            break
        except ElementTree.ParseError:
            continue
    if root is None:
        return None
    img = root if root.tag == "img" else root.find("img")
    if img is None:
        return None

    def _clean_md5(value) -> str | None:
        cleaned = str(value or "").strip().lower()
        return cleaned if _HEX_MD5_RE.fullmatch(cleaned) else None

    def _clean_int(value) -> int | None:
        cleaned = str(value or "").strip()
        return int(cleaned) if cleaned.isdigit() else None

    return {
        "md5": _clean_md5(img.attrib.get("md5") or root.findtext(".//md5")),
        "originSourceMd5": _clean_md5(img.attrib.get("originsourcemd5")),
        "hdMd5": _clean_md5(img.attrib.get("hdmd5") or root.findtext(".//hdmd5")),
        "length": _clean_int(img.attrib.get("length")),
        "hdLength": _clean_int(img.attrib.get("hdlength")),
    }


def _file_send_readback(db, receiver: str, file_name: str, md5: str, baseline_sequence: int,
                        wait: float = 10.0) -> dict:
    """Poll for OUR sent file or image after ``baseline_sequence``.

    Documents must match appmsg type 6 (local_type=49) with exact title and md5.
    Images (``FILE_SEND_IMAGE_EXTENSIONS``) may be stored by Weixin as either
    local_type=3 (native image message, matching md5/originsourcemd5/hdmd5 or
    re-encoded locally originated server-confirmed image after baseline) or
    local_type=49 appmsg type 6.  Read-only, short.
    """
    is_image = Path(file_name).suffix.lower().lstrip(".") in FILE_SEND_IMAGE_EXTENSIONS
    type_clause = (
        f"(local_type & {APPMSG_TYPE_MASK}) IN (3, 49)"
        if is_image else
        f"(local_type & {APPMSG_TYPE_MASK})=49"
    )
    deadline = time.monotonic() + max(0.0, wait)
    polls = 0
    pending = None
    last_error = None
    last_fallback_candidates = []
    write_rel = _message_write_shard(db)
    while True:
        polls += 1
        pending = None
        fallback_candidates = []
        try:
            with _open_message_shards(db, receiver, {write_rel} if write_rel else None) as (shards, table):
                for rel, conn in shards:
                    rows = conn.execute(
                        "SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                        "message_content, sort_seq, status, origin_source "
                        f'FROM "{table}" WHERE sort_seq > ? AND {type_clause} '
                        "AND origin_source=1 ORDER BY sort_seq ASC LIMIT 200",
                        (int(baseline_sequence),),
                    ).fetchall()
                    for row in rows:
                        row_type = int(row["local_type"] or 0) & APPMSG_TYPE_MASK
                        server_id = int(row["server_id"] or 0)
                        status_val = int(row["status"] or 0)
                        if row_type == 49:
                            info = _file_message_info(row["message_content"])
                            if not info or info.get("appType") != "6" or info.get("title") != file_name:
                                continue
                            if (info.get("md5") or "") != md5:
                                continue
                            if status_val == 2 and server_id != 0:
                                return {"verified": True, "kind": "file", "matchedBy": "md5",
                                        "localId": int(row["local_id"]),
                                        "serverId": str(server_id), "sortSeq": int(row["sort_seq"]),
                                        "createTime": int(row["create_time"] or 0), "fileName": file_name,
                                        "md5": md5, "messageShard": rel, "pollCount": polls}
                            pending = {"localId": int(row["local_id"]), "status": status_val,
                                       "serverId": str(server_id), "messageShard": rel}
                        elif is_image and row_type == 3:
                            img_info = _image_message_info(row["message_content"]) or {}
                            hashes = {h for h in (img_info.get("md5"), img_info.get("originSourceMd5"),
                                                  img_info.get("hdMd5")) if h}
                            exact_md5 = md5 in hashes
                            if status_val == 2 and server_id != 0:
                                hit = {
                                    "verified": True, "kind": "image",
                                    "matchedBy": "md5" if exact_md5 else "image_origin_after_baseline",
                                    "localId": int(row["local_id"]),
                                    "serverId": str(server_id), "sortSeq": int(row["sort_seq"]),
                                    "createTime": int(row["create_time"] or 0), "fileName": file_name,
                                    "md5": md5, "imageMd5": img_info.get("md5"),
                                    "messageShard": rel, "pollCount": polls,
                                }
                                if exact_md5:
                                    return hit
                                fallback_candidates.append(hit)
                            else:
                                pending = {"localId": int(row["local_id"]), "status": status_val,
                                           "serverId": str(server_id), "kind": "image", "messageShard": rel}
            last_fallback_candidates = fallback_candidates
        except Exception as exc:
            last_fallback_candidates = []
            last_error = f"{type(exc).__name__}: {exc}"[:200]
        if time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    # Accept a non-exact (re-encoded) image only after polling to deadline,
    # when there is exactly one candidate and no pending row.
    if is_image and len(last_fallback_candidates) == 1 and pending is None:
        return last_fallback_candidates[0]
    return {"verified": False, "pending": pending, "pollCount": polls, "lastError": last_error}


def _latest_sort_sequence(db, receiver: str) -> tuple[int, str | None]:
    """Newest sort_seq of a chat over every shard, and the shard holding it."""
    best, best_rel = 0, None
    with _open_message_shards(db, receiver) as (shards, table):
        for rel, conn in shards:
            row = conn.execute(
                f'SELECT sort_seq FROM "{table}" ORDER BY sort_seq DESC LIMIT 1'
            ).fetchone()
            sequence = int(row[0]) if row and row[0] is not None else 0
            if best_rel is None or sequence > best:
                best, best_rel = sequence, rel
    return best, best_rel


def _verify_new_text(db, receiver: str, text: str, baseline_sequence: int,
                     preferred_rel: str | None, timeout: float = 8.0):
    deadline = time.monotonic() + timeout
    last_error = None
    poll_count = 0
    expected = canonical_text(text)
    cursor = baseline_sequence
    while time.monotonic() < deadline:
        poll_count += 1
        try:
            rows, preferred_rel = _send_readback_rows(
                db, receiver, cursor, preferred_rel, limit=50
            )
            for row in rows:
                sequence = int(row.get("sort_seq") or 0)
                content = canonical_text(str(row.get("content") or ""))
                if content == expected:
                    return {
                        "local_id": int(row.get("local_id") or 0),
                        "contentSha256": hashlib.sha256(
                            content.encode("utf-8", "strict")
                        ).hexdigest(),
                        "server_id": int(row.get("server_id") or 0),
                        "sort_seq": sequence,
                        "origin_source": int(row.get("origin_source") or 0),
                        "status": int(row.get("status") or 0),
                        "timestamp": int(row.get("create_time") or 0),
                        "type": str(row.get("type") or ""),
                        "pollCount": poll_count,
                        "messageShard": preferred_rel,
                    }
                cursor = max(cursor, sequence)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.25)
    if last_error:
        raise RuntimeError(f"Profile readback did not verify send; last error: {last_error}")
    raise RuntimeError("Profile readback did not verify send")


# ---------------------------------------------------------------------------
# wechat-agent (2026-10-27): read views live in agentx_reads.py, native UI
# writes (pin / remark) in agentx_ui.py.  Both are imported lazily so a missing
# or broken module never affects the existing operations.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Contract ops (2026-11-09): read-only preflights and the key self-check.  They
# run under the bridge lock (never in LOCK_FREE_OPERATIONS), type nothing,
# send nothing and return {"ok", "op", "stage", "checks", "changed": False}.
# ---------------------------------------------------------------------------
AGENTX_PREFLIGHT_OPS = frozenset({
    "pin", "mute", "remark", "labels", "phone", "create_label", "send_at", "official_star",
})
GROUP_PICKER_CANCEL_NAMES = frozenset({"取消", "Cancel"})


class _PreflightChecks:
    def __init__(self, op: str):
        self.op = op
        self.checks = []

    def add(self, name: str, ok: bool, detail="") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": str(detail or "")[:300]})
        return bool(ok)

    def result(self, ok: bool, stage: str, **extra) -> dict:
        ok = bool(ok) and all(item["ok"] for item in self.checks)
        return {"ok": ok, "op": self.op, "stage": stage, "checks": self.checks,
                "changed": False, **extra}


SESSION_NO_ROW = "no_session_row"


def _session_unread(db, username: str):
    """SessionTable.unread_count of one chat.

    Returns an int, SESSION_NO_ROW when the chat has no session-list row
    (opening it would add one), or None when session.db is unreadable
    (missing, unkeyed, or the query fails).
    """
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    try:
        for rel, path, _ in getattr(db, "_db_files", []) or []:
            if os.path.basename(path) != "session.db" or rel in unkeyed:
                continue
            conn = db._open(rel)
            try:
                row = conn.execute(
                    "SELECT unread_count FROM SessionTable WHERE username=? LIMIT 1", (username,)
                ).fetchone()
            finally:
                conn.close()
            return int(row[0] or 0) if row else SESSION_NO_ROW
    except Exception:
        return None
    return None


def agentx_preflight(db, payload: dict) -> dict:
    """Contract op ``agentx_preflight``: delegate to agentx_ui.preflight (owner P8)."""
    op = str(payload.get("op") or "")
    checks = _PreflightChecks(op)
    if op not in AGENTX_PREFLIGHT_OPS:
        raise ValueError("op must be one of " + ", ".join(sorted(AGENTX_PREFLIGHT_OPS)))
    target = payload.get("target")
    if target is not None:
        target = str(target).strip()
        if not AGENTX_ID_RE.fullmatch(target):
            raise ValueError("target must be an exact Weixin id or null")
    try:
        ui = _agentx_module("agentx_ui")
    except ImportError as exc:
        checks.add("agentx_ui", False, f"{type(exc).__name__}: {exc}")
        return checks.result(False, "not_available")
    preflight = getattr(ui, "preflight", None)
    if not callable(preflight):
        checks.add("agentx_ui.preflight", False, "agentx_ui has no preflight()")
        return checks.result(False, "not_available")
    try:
        result = preflight(db, {"op": op, "target": target})
    except Exception as exc:
        # The UI state after an exception is unknown: never report it as clean.
        checks.add("agentx_ui.preflight", False, f"{type(exc).__name__}: {exc}")
        return checks.result(False, "unsafe_state")
    if not isinstance(result, dict):
        checks.add("agentx_ui.preflight", False, "preflight returned no object")
        return checks.result(False, "unsafe_state")
    result = dict(result)
    result["op"] = op
    result.setdefault("checks", [])
    if result.get("changed"):
        result.update(ok=False, stage="unsafe_state", reportedChanged=True)
    result["changed"] = False
    reported_ok = bool(result.get("ok"))
    result["ok"] = reported_ok and all(
        bool(item.get("ok")) for item in result["checks"] if isinstance(item, dict))
    result.setdefault("stage", "done" if result["ok"] else "failed")
    if reported_ok and not result["ok"] and result["stage"] == "done":
        # ok=true with a failed check is not a pass.
        result["stage"] = "failed"
    return result


def send_text_preflight(db, payload: dict) -> dict:
    """Contract op ``send_text_preflight``: the send path up to the draft guard, typing nothing."""
    receiver = str(payload.get("receiver") or "").strip()
    checks = _PreflightChecks("send_text")
    if not receiver or not AGENTX_ID_RE.fullmatch(receiver):
        raise ValueError("receiver must be an exact Weixin id")
    try:
        target = resolve_send_target(db, receiver)
    except ValueError as exc:
        checks.add("resolve_target", False, exc)
        return checks.result(False, "validation", receiver=receiver)
    checks.add("resolve_target", True, "group" if target.get("isGroup") else "personal")
    extra = {"receiver": receiver, "isGroup": bool(target.get("isGroup")),
             "writesBlockReason": _writes_block_reason("send", receiver)}
    if receiver != "filehelper":
        unread = _session_unread(db, receiver)
        if unread == SESSION_NO_ROW:
            # Navigating to a chat that is not in the session list (main-window
            # search) adds a session entry: a lasting change a preflight must
            # not make.
            checks.add("session_row", False, "receiver is not in the Weixin session list")
            return checks.result(False, "no_session", **extra)
        # Opening a chat marks it read; a preflight must not.
        if not checks.add("unread_guard", unread == 0,
                          "unknown" if unread is None else f"unread={unread}"):
            return checks.result(False, "unread_guard", **extra)
    global _LAST_STICKY_FOLD
    _LAST_STICKY_FOLD = None

    def fold_left_changed():
        """A pinned fold this probe expanded and could not verifiably fold back."""
        fold = _LAST_STICKY_FOLD
        if not fold or not (fold.get("expanded") or fold.get("clicked")):
            return False
        ok = fold.get("restored") is True
        checks.add("foldRestored", ok, "pinned-section fold put back" if ok
                   else (fold.get("error") or "pinned-section fold left expanded"))
        extra["stickyFold"] = dict(fold)
        return not ok

    try:
        probe = background_send_text(target, "", probe_only=True)
    except SendOperationError as exc:
        checks.add(exc.stage, False, exc)
        if fold_left_changed():
            return checks.result(False, "unsafe_state", **extra)
        return checks.result(False, exc.stage, **extra)
    except Exception as exc:
        checks.add("ui", False, f"{type(exc).__name__}: {exc}")
        fold_left_changed()
        return checks.result(False, "unsafe_state", **extra)
    if fold_left_changed():
        return checks.result(False, "unsafe_state", probe=probe, **extra)
    checks.add("navigate", True, "navigated" if probe.get("chatNavigationRequired") else "already open")
    checks.add("target_verify", True, "exact title")
    if probe.get("sendControl"):
        checks.add("send_control", bool(probe["sendControl"].get("hasInvoke")),
                   probe["sendControl"].get("className"))
    checks.add("existing_draft_guard", bool(probe.get("draftEmpty")), "input empty")
    # The UI path is healthy, but a send_text to this receiver would still be
    # refused while the kill switch blocks it: report that as a failed check.
    blocked = extra["writesBlockReason"]
    if not checks.add("writes_allowed", blocked is None, blocked or "not paused"):
        return checks.result(False, "writes_paused", probe=probe, **extra)
    return checks.result(True, "done", probe=probe, **extra)


def _group_picker_cancel(picker, main_hwnd: int) -> bool:
    """Close the 发起群聊 picker without creating anything; True once it is gone."""
    import win32con
    import win32gui

    def gone(timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if not picker.Exists(0.1, 0.05):
                    return True
            except Exception:
                return True
            time.sleep(0.15)
        try:
            return not picker.Exists(0.1, 0.05)
        except Exception:
            return True

    cancel = _find_control(
        picker,
        lambda c: (c.AutomationId or "") == "cancel_btn"
        or (c.ControlTypeName == "ButtonControl" and (c.Name or "") in GROUP_PICKER_CANCEL_NAMES),
        timeout=1.5,
    )
    if cancel is not None:
        try:
            _post_control_click(cancel)
        except Exception:
            pass
        if gone(3.0):
            return True
    hwnd = int(getattr(picker, "NativeWindowHandle", 0) or 0)
    if hwnd and hwnd != int(main_hwnd):
        # WM_CLOSE to the picker's own top-level window; never to the main window.
        try:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        except Exception:
            return False
        return gone(3.0)
    return False


def create_group_preflight(db, payload: dict) -> dict:
    """Contract op ``create_group_preflight``: open the picker, find the member, CANCEL.

    Never toggles a candidate and never presses 完成; the picker is always
    cancelled.  If it cannot be proven closed the result is unsafe_state.
    """
    member = str(payload.get("memberWxid") or "").strip()
    checks = _PreflightChecks("create_group")
    if not member or not AGENTX_ID_RE.fullmatch(member) or member.endswith("@chatroom"):
        raise ValueError("memberWxid must be one exact contact username")
    row = None
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    for rel, path, _ in db._db_files:
        if os.path.basename(path) != "contact.db" or rel in unkeyed:
            continue
        conn = db._open(rel)
        try:
            row = conn.execute(
                "SELECT username, alias, nick_name, remark FROM contact WHERE username=? LIMIT 1",
                (member,),
            ).fetchone()
        finally:
            conn.close()
        if row is not None:
            break
    if row is None:
        checks.add("member_profile", False, "username is not present in the local profile")
        return checks.result(False, "validation", memberWxid=member)
    # Byte-identical to background_create_group's bound_name.  That path strips
    # the caller's expectedName and requires bound_name == expectedName, so a
    # name with outer whitespace can never be created: refuse it here too.
    expected_name = str(row["remark"] or row["nick_name"] or row["alias"] or row["username"])
    extra = {"memberWxid": member, "writesBlockReason": _writes_block_reason("group", member)}
    if not expected_name.strip():
        checks.add("member_profile", False, "local contact row has no name")
        return checks.result(False, "validation", **extra)
    if expected_name != expected_name.strip():
        checks.add("member_profile", False,
                   "display name has outer whitespace; create_group would refuse it")
        return checks.result(False, "validation", **extra)
    checks.add("member_profile", True, "bound to local contact row")

    import win32gui
    from wechatauto.uia_driver import WeChatUIA

    session = detect_native_session()
    if not checks.add("native_preflight", session.get("state") == "chat_ui", session.get("state")):
        return checks.result(False, "native_preflight", **extra)
    previous_foreground = int(win32gui.GetForegroundWindow() or 0)
    picker = None
    stage = "uia_attach"
    try:
        driver = WeChatUIA(timeout=5)
        window = driver._find_main()
        if not checks.add("uia_attach", window is not None, "main window"):
            return checks.result(False, stage, **extra)
        driver._win = window
        main_hwnd = int(window.NativeWindowHandle)
        stage = "picker_preflight"
        already_open = _group_picker_window(timeout=0.3) is not None
        if not checks.add("no_open_picker", not already_open,
                          "a 发起群聊 picker is already open" if already_open else "none open"):
            # Someone else's picker: do not touch it.
            return checks.result(False, stage, **extra)
        stage = "open_picker"
        try:
            picker = _open_group_picker(window)
        except Exception as exc:
            # Look again, longer: a picker that opened late is still
            # cancelled in the finally.
            picker = _group_picker_window(timeout=4.0)
            if "quick actions control is unavailable" not in str(exc):
                # 快捷操作 may have been clicked: its popup (or a slow picker)
                # may still be open and is never closed by guesswork (no Esc),
                # so the UI is not proven unchanged.
                stage = "unsafe_state"
            raise
        checks.add("open_picker", True, "mmui::SessionPickerWindow")
        stage = "selection_count"
        _require_group_selection_count(picker, 0)
        checks.add("selection_count", True, "0 selected")
        stage = "picker_search"
        _group_picker_search(picker, expected_name)
        checks.add("picker_search", True, "search box accepted the name")
        stage = "candidate"
        rows = _group_picker_candidates(picker, expected_name)
        checks.add("candidate", len(rows) == 1, f"{len(rows)} exact row(s)")
        state = getattr(rows[0].GetTogglePattern(), "ToggleState", None)
        checks.add("candidate_unselected", state not in (1, True, "On"), f"toggle={state}")
        _require_group_selection_count(picker, 0)
        checks.add("selection_unchanged", True, "0 selected")
        stage = "done"
    except Exception as exc:
        checks.add("open_picker" if stage == "unsafe_state" else stage, False,
                   f"{type(exc).__name__}: {exc}")
    finally:
        if picker is not None:
            closed = _group_picker_cancel(picker, main_hwnd)
            checks.add("cancel_picker", closed, "picker closed" if closed else "picker still open")
            if not closed:
                stage = "unsafe_state"
        _restore_foreground(previous_foreground)
    return checks.result(stage == "done", stage, **extra)


def _keys_file_digest():
    try:
        return hashlib.sha256((DB_WORKDIR / "keys.json").read_bytes()).hexdigest()
    except OSError:
        return None


def key_selfcheck(db) -> dict:
    """Contract op ``key_selfcheck``: wechatauto's read-only key self-check (owner P4)."""
    check = getattr(db, "key_selfcheck", None)
    if not callable(check):
        try:
            from wechatauto import db as dbmod
            module_check = getattr(dbmod, "key_selfcheck", None)
        except Exception:
            module_check = None
        check = (lambda: module_check(db)) if callable(module_check) else None
    if check is None:
        return {"ok": False, "stage": "not_available", "checked": 0, "mismatched": [],
                "unverifiable": [], "detail": "wechatauto.db has no key_selfcheck"}
    before = _keys_file_digest()
    try:
        result = check()
        result = dict(result) if isinstance(result, dict) else {"detail": "self-check returned no object"}
        output = {
            **result,
            "ok": bool(result.get("ok")),
            "checked": int(result.get("checked") or 0),
            "mismatched": list(result.get("mismatched") or []),
            "unverifiable": list(result.get("unverifiable") or []),
            "detail": str(result.get("detail") or ""),
        }
    except Exception as exc:
        output = {"ok": False, "stage": "error", "checked": 0, "mismatched": [],
                  "unverifiable": [], "detail": f"{type(exc).__name__}: {exc}"[:500]}
    if _keys_file_digest() != before:
        # The self-check must never replace keys.json.
        output.update(ok=False, keysFileChanged=True,
                      detail=(output["detail"] + "; keys.json changed during self-check").lstrip("; "))
    return output


AGENTX_READ_OPERATIONS = {
    "agentx_people": "people",
    "agentx_pins": "pins",
    "agentx_unreplied": "unreplied",
    "agentx_stats": "stats",
}
AGENTX_UI_OPERATIONS = {
    "agentx_pin": "set_pin",
    "agentx_remark": "set_remark",
    # wave 2 (2026-10-28): GW17/GW20/GW21/GW23/GW24 + remark capability probe
    "agentx_labels": "set_labels",
    "agentx_create_label": "create_label",
    "agentx_phone": "set_phone",
    "agentx_mute": "set_mute",
    "agentx_send_at": "send_text_with_at",
    "agentx_remark_caps": "remark_capabilities",
}
# Kill-switch kind (agentx_admin.writes_block_reason) of every UI write op;
# remark_caps only types probe values and cancels, so it is not a write.
AGENTX_UI_WRITE_KINDS = {
    "agentx_pin": "pin", "agentx_remark": "remark", "agentx_labels": "labels",
    "agentx_create_label": "labelCreate", "agentx_phone": "phone",
    "agentx_mute": "mute", "agentx_send_at": "send",
}
# wave 2 (2026-10-28): further read/maintenance modules, all (db, payload).
AGENTX_CONTACTS_OPERATIONS = frozenset({
    "agentx_people_page", "agentx_contacts_export", "agentx_contacts_diff",
    "agentx_contacts_snapshot", "agentx_contacts_changes",
    "agentx_contacts_origin", "agentx_contacts_origins",
})
AGENTX_EVENTS_OPERATIONS = frozenset({
    "agentx_events_scan", "agentx_events", "agentx_filehelper_commands",
    "agentx_unreplied_ext", "agentx_history_ext", "agentx_group_nicknames",
    "agentx_command_check",
})
AGENTX_ADMIN_OPERATIONS = {"agentx_admin_probe": "db_probe", "agentx_send_readback": "send_readback"}
SOCIAL_OPERATIONS = frozenset({"social_plan", "social_preflight", "social_execute", "social_readback",
                               "social_cleanup", "social_probe"})
AGENTX_SEARCH_OPERATIONS = {
    "agentx_search_index": "index_step",
    "agentx_search": "search",
    "agentx_search_status": "status",
}
AGENTX_ID_RE = re.compile(r"[A-Za-z0-9_@.\-]{1,160}")
LOCK_FREE_OPERATIONS = frozenset({"probe"})
# GW17 (fix 2026-10-28): the user's 12 original labels are never written,
# whatever allowExisting says (same ids as gateway.AGENTX_FROZEN_LABEL_IDS).
FROZEN_LABEL_IDS = frozenset(range(1, 13))


def _agentx_module(name: str):
    import importlib

    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module(name)


def agentx_read(db, operation: str, payload: dict):
    reads = _agentx_module("agentx_reads")
    return getattr(reads, AGENTX_READ_OPERATIONS[operation])(db, payload)


def _writes_block_reason(kind: str, target: str | None):
    """Defense in depth: honour state\\WRITES_PAUSED even if a caller skipped the gateway gate.

    Same rule as agentx_admin.writes_block_reason (any flag file = paused; the
    owner's own filehelper pushes stay allowed), without importing it.
    """
    flag = RUNTIME_HOME / "state" / "WRITES_PAUSED"
    if not flag.exists():
        return None
    if kind == "send" and target == "filehelper":
        return None
    reason = "flag file present"
    try:
        data = json.loads(flag.read_text(encoding="utf-8").strip() or "{}")
        if isinstance(data, dict) and data.get("reason"):
            reason = str(data["reason"])[:200]
    except Exception:
        pass
    return "writes paused: " + reason


def _managed_label_guard(db, payload: dict):
    """GW17 / D21: a label write may only touch managed (assistant-created) label ids.

    ``managedLabelIds`` comes from the gateway (never from the HTTP body);
    ``allowExisting`` is honoured only when the gateway passed it through for a
    direct full-key request.  Returns a refusal result or None.
    """
    import unicodedata

    ui = _agentx_module("agentx_ui")
    managed = {int(i) for i in (payload.get("managedLabelIds") or []) if str(i).isdigit()}
    table = ui.label_table(db)  # id -> name
    by_name = {}
    for label_id, name in table.items():
        by_name.setdefault(name, []).append(int(label_id))
    names = [n for n in list(payload.get("add") or []) + list(payload.get("remove") or [])
             if isinstance(n, str)]
    unmanaged, unknown = [], []
    for name in names:
        ids = by_name.get(unicodedata.normalize("NFC", name)) or by_name.get(name)
        if not ids:
            unknown.append(name)
            continue
        if not any(i in managed for i in ids):
            unmanaged.append({"name": name, "labelIds": sorted(ids),
                              "frozen": any(i in ui.FROZEN_LABELS for i in ids)})
    frozen = [item for item in unmanaged
              if item["frozen"] or any(i in FROZEN_LABEL_IDS for i in item["labelIds"])]
    if frozen:
        # unconditional: allowExisting never reaches the user's 12 labels
        return {
            "username": payload.get("username"), "verified": False, "changed": False,
            "dispatchAttempted": False, "stage": "managed_label_guard", "httpStatus": 403,
            "forbidden": True, "frozen": True, "unmanagedLabels": unmanaged,
            "managedLabelIds": sorted(managed),
            "error": "the user's original labels (ids 1-12) are frozen; no write may add or remove them",
        }
    if unmanaged and payload.get("allowExisting") is not True:
        return {
            "username": payload.get("username"), "verified": False, "changed": False,
            "dispatchAttempted": False, "stage": "managed_label_guard", "httpStatus": 403,
            "forbidden": True, "unmanagedLabels": unmanaged,
            "managedLabelIds": sorted(managed),
            "error": "label writes may only add/remove managed labels; "
                     "existing labels need allowExisting=true with the full key",
        }
    if unknown:
        return {
            "username": payload.get("username"), "verified": False, "changed": False,
            "dispatchAttempted": False, "stage": "label_lookup", "httpStatus": 422,
            "unknownLabels": unknown,
            "error": "label does not exist (create it with POST /v1/labels first)",
        }
    return None


def agentx_ui_write(db, operation: str, payload: dict):
    """Pre-check a UI write against contact.db, then call agentx_ui.

    No-ops (already pinned / same remark) and expectedRemark conflicts are
    answered here without touching the Weixin UI.
    """
    kind = AGENTX_UI_WRITE_KINDS.get(operation)
    if kind is not None:
        target = payload.get("chatId") or payload.get("username") or payload.get("groupId")
        blocked = _writes_block_reason(kind, str(target) if target else None)
        if blocked:
            raise SendOperationError(blocked, stage="writes_paused", dispatch_attempted=False)
    if operation == "agentx_labels":
        refusal = _managed_label_guard(db, payload)
        if refusal is not None:
            return refusal
    if operation not in ("agentx_pin", "agentx_remark"):
        try:
            ui = _agentx_module("agentx_ui")
            function = getattr(ui, AGENTX_UI_OPERATIONS[operation])
        except (ImportError, AttributeError) as exc:
            raise SendOperationError(
                f"agentx_ui is not available ({type(exc).__name__}: {exc})",
                stage="agentx_ui_missing", dispatch_attempted=False,
            ) from exc
        clean = {k: v for k, v in payload.items() if k != "managedLabelIds"}
        try:
            return function(db, clean)
        except ValueError as exc:
            raise SendOperationError(f"rejected before any UI action: {exc}",
                                     stage="validation", dispatch_attempted=False) from exc
    reads = _agentx_module("agentx_reads")
    if operation == "agentx_pin":
        target = str(payload.get("chatId") or "")
        if not AGENTX_ID_RE.fullmatch(target):
            raise SendOperationError("chatId must be one exact wxid or chatroom id",
                                     stage="validation", dispatch_attempted=False)
        if not isinstance(payload.get("pinned"), bool):
            raise SendOperationError("pinned must be true or false",
                                     stage="validation", dispatch_attempted=False)
        current = reads.contact_state(db, target)
        if current is None:
            raise SendOperationError("chatId is not in the local contact table",
                                     stage="target_lookup", dispatch_attempted=False)
        wanted = payload["pinned"]
        if current["pinned"] == wanted:
            return {
                "chatId": target, "requested": wanted, "before": wanted, "after": wanted,
                "changed": False, "verified": True, "menuItem": None,
                "dispatchAttempted": False, "precheck": "already-in-state",
            }
    else:
        target = str(payload.get("username") or "")
        if not AGENTX_ID_RE.fullmatch(target):
            raise SendOperationError("username must be one exact wxid",
                                     stage="validation", dispatch_attempted=False)
        if not isinstance(payload.get("remark"), str):
            raise SendOperationError("remark must be a string",
                                     stage="validation", dispatch_attempted=False)
        current = reads.contact_state(db, target)
        if current is None:
            raise SendOperationError("username is not in the local contact table",
                                     stage="target_lookup", dispatch_attempted=False)
        before = {"remark": current["remark"], "description": current["description"]}
        expected = payload.get("expectedRemark")
        if expected is not None and current["remark"] != expected:
            return {
                "username": target, "conflict": True, "verified": False, "changed": False,
                "dispatchAttempted": False, "before": before,
                "error": "expectedRemark does not match the current remark; not overwritten",
            }
        description = payload.get("description")
        if current["remark"] == payload["remark"] and (
            description is None or current["description"] == description
        ):
            return {
                "username": target, "before": before, "after": dict(before),
                "changed": False, "verified": True, "dispatchAttempted": False,
                "precheck": "already-in-state",
            }
    try:
        ui = _agentx_module("agentx_ui")
        function = getattr(ui, AGENTX_UI_OPERATIONS[operation])
    except (ImportError, AttributeError) as exc:
        raise SendOperationError(
            f"agentx_ui is not available ({type(exc).__name__}: {exc}); "
            "native pin/remark writes are disabled",
            stage="agentx_ui_missing",
            dispatch_attempted=False,
        ) from exc
    try:
        return function(db, payload)
    except ValueError as exc:
        # agentx_ui raises ValueError only while validating, before any UI
        # action; failures after a click come back as result dicts.
        raise SendOperationError(f"rejected before any UI action: {exc}",
                                 stage="validation", dispatch_attempted=False) from exc


def execute(operation: str, payload: dict):
    if operation == "probe":
        import psutil
        from wechatauto import list_accounts

        running = any((p.info.get("name") or "").lower() == "weixin.exe" for p in psutil.process_iter(["name"]))
        accounts = list_accounts()
        session = detect_native_session() if running else {"state": "not_running", "windowVisible": False, "markers": []}
        cached_accounts = accounts
        if session.get("state") != "chat_ui":
            accounts = []
        return {
            "processRunning": running,
            "accounts": accounts,
            "cachedAccounts": cached_accounts,
            "nativeSession": session,
        }

    db_started = time.perf_counter()
    db = database()
    db_init_ms = _elapsed_ms(db_started)
    if operation == "self":
        return db.get_self_info()
    if operation == "contacts":
        return all_contacts(db, payload.get("query"), max(1, min(int(payload.get("limit") or 100), 5000)))
    if operation == "chats":
        return chats(
            db,
            max(1, min(int(payload.get("limit") or 100), 1000)),
            bool(payload.get("includeCounts", False)),
        )
    if operation == "groups":
        return groups(
            db,
            max(1, min(int(payload.get("limit") or 100), 1000)),
            bool(payload.get("includeMembers", False)),
        )
    if operation == "group_members":
        group_id = str(payload.get("groupId") or "").strip()
        if not group_id.endswith("@chatroom"):
            raise ValueError("groupId must be an exact chatroom id")
        snapshot = _group_readback(db, group_id)
        if snapshot is None:
            raise ValueError("Group is not present in the local profile")
        return snapshot
    if operation == "history_page":
        return history_page(db, payload)
    if operation == "media":
        return media(db, payload)
    if operation in ("history", "recent"):
        return history(db, payload)
    if operation == "search":
        return search_messages(db, payload)
    if operation == "message_changes":
        return message_changes(db, payload)
    if operation == "attachments":
        return attachments(db, payload)
    if operation in AGENTX_CONTACTS_OPERATIONS:
        return _agentx_module("agentx_contacts").run(db, operation, payload)
    if operation in AGENTX_EVENTS_OPERATIONS:
        return _agentx_module("agentx_events").BRIDGE_OPERATIONS[operation](db, payload)
    if operation in AGENTX_ADMIN_OPERATIONS:
        admin = _agentx_module("agentx_admin")
        return getattr(admin, AGENTX_ADMIN_OPERATIONS[operation])(db, payload)
    if operation in AGENTX_SEARCH_OPERATIONS:
        search = _agentx_module("agentx_search")
        return getattr(search, AGENTX_SEARCH_OPERATIONS[operation])(db, payload)
    if operation in AGENTX_READ_OPERATIONS:
        return agentx_read(db, operation, payload)
    if operation in AGENTX_UI_OPERATIONS:
        return agentx_ui_write(db, operation, payload)
    if operation in SOCIAL_OPERATIONS:
        # 2026-12-03: friend requests from a card / group invites (agentx_social_ui)
        return _agentx_module("agentx_social_ui").run(db, operation, payload)
    if operation == "file_lookup":
        return file_lookup(db, payload)
    if operation == "media_fetch":
        return media_fetch(db, payload)
    if operation == "databases":
        unkeyed = set(db.unkeyed)
        return [
            {"relativePath": rel, "name": os.path.basename(path), "readable": rel not in unkeyed}
            for rel, path, _ in db._db_files
        ]
    if operation == "send_text":
        operation_started = time.perf_counter()
        timings = {"dbInitMs": db_init_ms}
        receiver = str(payload.get("receiver") or "")
        text, text_bytes = canonical_text_bytes(str(payload.get("text") or ""))
        expected_sha256 = str(payload.get("textSha256") or "").casefold()
        actual_sha256 = hashlib.sha256(text_bytes).hexdigest()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise SendOperationError("textSha256 is required for UTF-8 write verification",
                                     stage="validation", dispatch_attempted=False)
        if expected_sha256 != actual_sha256:
            raise SendOperationError("textSha256 does not match worker input",
                                     stage="validation", dispatch_attempted=False)
        blocked = _writes_block_reason("send", receiver)
        if blocked:
            raise SendOperationError(blocked, stage="writes_paused", dispatch_attempted=False)
        resolve_started = time.perf_counter()
        try:
            target = resolve_send_target(db, receiver)
        except ValueError as exc:
            # GW9 (fix 2026-10-28): an unknown/ambiguous receiver is refused
            # before any UI action; never "indeterminate", never a quota slot.
            raise SendOperationError(f"receiver rejected before any UI action: {exc}",
                                     stage="validation", dispatch_attempted=False) from exc
        timings["resolveMs"] = _elapsed_ms(resolve_started)
        baseline_started = time.perf_counter()
        baseline_sequence, message_rel = _latest_sort_sequence(db, receiver)
        timings["baselineMs"] = _elapsed_ms(baseline_started)
        dispatch_started = time.perf_counter()
        dispatch = background_send_text(target, text)
        dispatch["inputSha256"] = actual_sha256
        dispatch["inputUtf8Bytes"] = len(text_bytes)
        timings["dispatchTotalMs"] = _elapsed_ms(dispatch_started)
        readback_started = time.perf_counter()
        try:
            readback = _verify_new_text(
                db, receiver, text, baseline_sequence, message_rel
            )
        except Exception as exc:
            timings["readbackMs"] = _elapsed_ms(readback_started)
            timings["operationTotalMs"] = _elapsed_ms(operation_started)
            return {
                "receiver": receiver,
                "textSha256": actual_sha256,
                "inputUtf8Bytes": len(text_bytes),
                "resolvedTarget": target["expectedName"],
                "searchTarget": target["query"],
                "verified": False,
                "dispatched": True,
                "dispatch": dispatch,
                "readbackError": f"{type(exc).__name__}: {exc}",
                "timings": timings,
            }
        timings["readbackMs"] = _elapsed_ms(readback_started)
        timings["operationTotalMs"] = _elapsed_ms(operation_started)
        return {
            "receiver": receiver,
            "inputSha256": actual_sha256,
            "inputUtf8Bytes": len(text_bytes),
            "resolvedTarget": target["expectedName"],
            "searchTarget": target["query"],
            "verified": True,
            "dispatched": True,
            "dispatch": dispatch,
            "readback": readback,
            "timings": timings,
        }
    if operation in ("send_file", "send_file_dry_run"):
        dry_run = operation == "send_file_dry_run"
        operation_started = time.perf_counter()
        timings = {"dbInitMs": db_init_ms}
        receiver = str(payload.get("receiver") or "")
        self_test = bool(payload.get("selfTest")) and receiver == "filehelper"
        guard = None
        try:
            if not dry_run:
                blocked = _writes_block_reason("file", receiver)
                if blocked:
                    raise SendOperationError(blocked, stage="writes_paused", dispatch_attempted=False)
            expected_wxid = str(payload.get("expectedWxid") or "")
            own = str((db.get_self_info() or {}).get("username") or "")
            if not expected_wxid or own != expected_wxid:
                raise SendOperationError("logged-in Weixin account differs from expectedWxid",
                                         stage="account_gate", dispatch_attempted=False)
            build = weixin_build()
            builds = uia_verified_builds()
            allow_weixin4 = bool(payload.get("allowWeixin4")) and bool(build and build.startswith("4."))
            if build not in builds and not (self_test or dry_run or allow_weixin4):
                raise SendOperationError(f"Weixin build {build} is not verified for the UI file route",
                                         stage="build_gate", dispatch_attempted=False)
            allow_images = bool(payload.get("allowImages")) or bool((builds.get(build) or {}).get("images"))
            info = _validate_send_file(str(payload.get("path") or ""),
                                       str(payload.get("sha256") or "").casefold(),
                                       str(payload.get("fileName") or ""), allow_images=allow_images)
            guard = _StagedFileGuard(info["path"]).__enter__()
            try:
                target = resolve_send_target(db, receiver)
            except ValueError as exc:
                raise SendOperationError(f"receiver rejected before any UI action: {exc}",
                                         stage="validation", dispatch_attempted=False) from exc
            baseline_sequence, _message_rel = _latest_sort_sequence(db, receiver)
        except SendOperationError:
            if guard is not None:
                guard.__exit__(None, None, None)
            raise
        except Exception as exc:
            if guard is not None:
                guard.__exit__(None, None, None)
            raise SendOperationError(f"pre-UI failure: {type(exc).__name__}: {exc}"[:300],
                                     stage="pre_ui", dispatch_attempted=False) from exc
        try:
            dispatch_started = time.perf_counter()
            dispatch = background_send_file(target, info["path"], dry_run=dry_run)
            timings["dispatchTotalMs"] = _elapsed_ms(dispatch_started)
            common = {
                "receiver": receiver, "fileName": info["name"], "size": info["size"],
                "sha256": info["sha256"], "md5": info["md5"], "weixinBuild": build,
                "baselineSeq": int(baseline_sequence),
                "resolvedTarget": target["expectedName"], "dispatched": not dry_run, "dispatch": dispatch,
            }
            if dry_run:
                timings["operationTotalMs"] = _elapsed_ms(operation_started)
                return {**common, "dryRun": True, "verified": False, "timings": timings}
            wait = max(0.0, min(float(payload.get("readbackWait") or 10.0), 12.0))
            readback = _file_send_readback(db, receiver, info["name"], info["md5"],
                                           baseline_sequence, wait=wait)
            timings["operationTotalMs"] = _elapsed_ms(operation_started)
            return {**common, "verified": bool(readback.get("verified")),
                    "readback": readback, "timings": timings}
        finally:
            guard.__exit__(None, None, None)
    if operation == "file_send_readback":
        receiver = str(payload.get("receiver") or "")
        file_name = str(payload.get("fileName") or "")
        md5 = str(payload.get("md5") or "").casefold()
        if not receiver or not file_name or not re.fullmatch(r"[0-9a-f]{32}", md5):
            raise ValueError("receiver, fileName and md5 are required")
        wait = max(0.0, min(float(payload.get("waitSec") or 8.0), 10.0))
        return _file_send_readback(db, receiver, file_name, md5, int(payload.get("baselineSeq") or 0),
                                   wait=wait)
    if operation == "create_group":
        blocked = _writes_block_reason("group", None)
        if blocked:
            raise SendOperationError(blocked, stage="writes_paused", dispatch_attempted=False)
        members = payload.get("members") or []
        return background_create_group(members)
    # Contract ops 2026-11-09: under the bridge lock (not LOCK_FREE_OPERATIONS).
    if operation == "agentx_preflight":
        return agentx_preflight(db, payload)
    if operation == "send_text_preflight":
        return send_text_preflight(db, payload)
    if operation == "create_group_preflight":
        return create_group_preflight(db, payload)
    if operation == "key_selfcheck":
        return key_selfcheck(db)
    raise ValueError(f"Unsupported operation: {operation}")


def main():
    operation = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if operation in LOCK_FREE_OPERATIONS:
            # GW1 (fix 2026-10-28): process/window/account-directory facts only;
            # no decrypted profile, no clicks, so it never waits behind a UI write.
            result = {"ok": True, "data": json_safe(execute(operation, payload))}
        else:
            with exclusive_bridge_lock(timeout=15.0):
                result = {"ok": True, "data": json_safe(execute(operation, payload))}
    except TimeoutError as exc:
        result = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "data": {
                "operation": operation,
                "stage": "bridge_lock",
                "dispatchAttempted": False,
            },
            "traceback": traceback.format_exc(limit=8),
        }
    except SendOperationError as exc:
        result = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "data": {
                "operation": operation,
                "stage": exc.stage,
                "dispatchAttempted": exc.dispatch_attempted,
            },
            "traceback": traceback.format_exc(limit=8),
        }
    except BaseException as exc:
        result = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(limit=8),
        }
    line = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    # The gateway splits stdout with str.splitlines(), which also breaks on
    # U+0085/U+2028/U+2029; json.dumps(ensure_ascii=False) leaves them raw.
    for raw, escaped in (("\x85", "\\u0085"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        line = line.replace(raw, escaped)
    print(RESULT_PREFIX + line)


if __name__ == "__main__":
    # Helpers imported during an operation (agentx_ui) may "import
    # bridge_worker"; give them this running module (same lock depth, same
    # state) instead of a second copy.
    sys.modules.setdefault("bridge_worker", sys.modules[__name__])
    main()
