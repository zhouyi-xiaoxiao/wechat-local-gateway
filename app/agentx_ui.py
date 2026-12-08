"""Native Weixin 4.1.15 UI writes for wechat-agent.

Entry points (wired by ``bridge_worker.execute``; the caller already holds
``bridge_worker.exclusive_bridge_lock`` -- it is not re-entrant, so nothing in
this module acquires it).  Every function is ``(db, payload) -> dict``:

    set_pin(db, {"chatId", "pinned": bool})
    set_mute(db, {"chatId", "muted": bool, "explicitUserCommand": true})
    set_remark(db, {"username", "remark", "description"?, "expectedRemark"?,
                    "expectedDescription"?, "allowMarkRead"?})
    remark_capabilities(db, {"username"?, "live"?: bool})
    set_labels(db, {"username", "add": [name], "remove": [name],
                    "expectedLabels"?: [name], "allowExisting"?: bool, "allowMarkRead"?})
    create_label(db, {"name", "viaUsername", "allowMarkRead"?})
    set_phone(db, {"username", "phones": [digits], "expectedPhones"?: [digits], "allowMarkRead"?})
    send_text_with_at(db, {"groupId", "text", "atUsernames": [wxid], "acceptUnverifiedUi"?})
    preflight(db, {"op": pin|mute|remark|labels|phone|create_label|send_at|official_star,
                   "target": id or None, "depth"?: official_star only})
        -> {"ok", "op", "stage", "checks": [{"name", "ok", "detail"}], "changed": False}
        Locates the controls the real op uses, clicks/types nothing that
        changes data, closes what it opened and verifies the UI is as found.

Technique: UI Automation for discovery plus messages posted to the owning
window queue for clicks, keys and wheel (no host cursor, keyboard, clipboard or
SendInput), the same principle as the existing send path.

UI facts used here (observed 2026-10-27/28 on Weixin 4.1.15.13):
* Session cells are ``mmui::ChatSessionCell`` children of ListControl
  ``session_list``; the first line of ``Name`` is the display title.  One wheel
  notch moves the list by about one cell.
* With many pinned chats the pinned section ends in an unnamed
  ``mmui::ChatStickyFoldCell``.  When folded, only part of the pinned chats are
  listed and a ``bottom_sticky_folder`` button reads "N个置顶聊天".  A click on
  the fold cell toggles folded/expanded.
* A posted right click on a cell opens a top-level ``mmui::XMenu`` popup whose
  ``MenuItemControl``/``mmui::XMenuView`` items are (state dependent)
  置顶|取消置顶, 标为已读|标为未读, 消息免打扰|允许消息通知, 收进「折叠的聊天」(muted only),
  独立窗口显示, 不显示, 删除.  Only 置顶/取消置顶 (set_pin) and
  消息免打扰/允许消息通知 (set_mute) are ever clicked.
* Group mute lives in ``contact.chat_room_notify``: 0 = muted (menu offers
  允许消息通知), 1 = notifications on.  Personal-chat mute is ``flag & 0x200``.
* Remark/description/labels/phones: chat title bar ``聊天信息`` ->
  ``single_chat_member_cell`` -> ``ContactHeadView`` opens the profile popup
  (``mmui::ProfileView``); its ``更多`` menu item ``设置备注和标签`` opens a dialog
  (``mmui::ProfileSettingMainView``) with ``mmui::XLineEdit`` "修改备注名"
  (weight <= 32: ASCII 1, other UTF-16 units 2; longer values are rejected),
  button "修改标签", button "添加电话" (adds a row ``num_view.self`` with an
  ``XLineEdit`` that accepts digits only and a "删除电话" button),
  ``mmui::XValidatorTextEdit`` "修改描述" (<= 200 UTF-16 units, newlines ok)
  and buttons 完成/取消.  Nothing is saved before 完成; 取消 discards.
* "修改标签" opens an owned ``mmui::LabelPopover`` window: search edit "搜索",
  list "标签" of ``CheckBoxControl``/``mmui::LabelCellView`` named by label
  (ToggleState 1 = on).  Searching hides labels already on, and shows a
  ``ListItemControl`` ``创建新标签"<name>"`` for a new name; clicking it creates
  the label in ``contact_label`` immediately (it survives 取消) and ticks it for
  the open contact (which 取消 discards).  Labels are ``extra_buffer`` field 30
  ("13" or "1,13"); phones are field 14 {1: count, 2: [{1: digits}]}.
* The session list has no ScrollPattern and its smooth scroller coalesces
  posted wheel notches (400 single notches moved ~6 cells); WM_MOUSEWHEEL
  messages of 8 notches each, 40 ms apart, move ~1 cell per notch, so deep
  chats are reached by seeking with DB-ordered anchor titles (rank 2796 in 21 s).
* Never press Esc inside a remark editor: the inline profile editor clears the
  text on Esc and commits the empty remark on focus loss.

Failure results carry ``verified: False``, ``error``, ``stage`` and
``dispatchAttempted`` (True once the final menu item / 完成 / Enter was posted;
such a call must not be retried blindly).  Conflicts carry ``httpStatus: 409``
and ``conflict: True``; refusals of the user's frozen labels carry
``httpStatus: 403``.  ``notInSessionList: True`` marks chats that are not in the
native session list (no session, hidden, or not found in the list).
"""

from __future__ import annotations

import os
import re
import sys
import time
import unicodedata


PIN_FLAG = 0x800
# contact.flag bit on chats folded into 「折叠的聊天」 (seen 2026-10-28: 0x10000002 on a
# folded group); such chats have no cell of their own in the session list.
FOLDED_CHAT_FLAG = 0x10000000
PERSON_MUTE_FLAG = 0x200
MENU_PIN = "置顶"
MENU_UNPIN = "取消置顶"
MENU_MUTE = "消息免打扰"
MENU_UNMUTE = "允许消息通知"
PINNED_CELL_MARK = "已置顶"     # second line of a pinned session cell's Name
# Official accounts (contact.verify_flag != 0): flag 0x800 is the account's
# 星标 (Weixin renamed 置顶公众号 to 星标 in 2018).  4.1.15 PC route, observed
# 2026-10-28: global search -> 公众号/服务号 section item -> the account opens in
# its own Weixin window -> title-bar button 公众号主页 -> profile web page in
# WeChatAppEx.exe -> ··· (js_profile_dropdown) -> 私信|推荐给朋友|取消星标|不再关注.
OFFICIAL_SEARCH_SECTIONS = ("公众号", "服务号")
OFFICIAL_HOME_BUTTON = "公众号主页"
OFFICIAL_STAR_ON = "设为星标"
OFFICIAL_STAR_OFF = "取消星标"
OFFICIAL_DROPDOWN_CLASS = "js_profile_dropdown"
OFFICIAL_MENU_ITEM_CLASS = "context-menu__item"
OFFICIAL_NICK_CLASS = "profile_details__title__info"
APPEX_PROCESS = "wechatappex.exe"
OFFICIAL_OPEN_TIMEOUT_S = 8.0
# A common name (示例大学, 25 followed matches) is not among the first three
# results of its section: the section footer 查看全部(N) expands it in place
# (it then reads 收起) and the virtualised list is walked with posted wheel
# notches.  Rows scrolled past their header inherit the section seen earlier.
OFFICIAL_SEARCH_MORE_PREFIX = "查看全部"
OFFICIAL_SEARCH_LESS = "收起"
OFFICIAL_SEARCH_SETTLE_S = 1.5
OFFICIAL_SEARCH_MAX_STEPS = 40
OFFICIAL_SEARCH_WHEEL_NOTCHES = 3
OFFICIAL_PAGE_TIMEOUT_S = 12.0
MENU_REMARK_DIALOG = "设置备注和标签"
CHAT_INFO_BUTTON = "聊天信息"
PROFILE_MORE_BUTTON = "更多"
DIALOG_DONE = "完成"
DIALOG_CANCEL = "取消"
REMARK_EDIT_NAME = "修改备注名"
DESC_EDIT_NAME = "修改描述"
LABEL_BUTTON_NAME = "修改标签"
LABEL_SEARCH_NAME = "搜索"
PHONE_ADD_NAME = "添加电话"
PHONE_DELETE_NAME = "删除电话"
PHONE_ROW_AID = "num_view.self"
ALIAS_LABEL = "微信号："

SESSION_CELL_CLASS = "mmui::ChatSessionCell"
FOLD_CELL_CLASS = "mmui::ChatStickyFoldCell"
MENU_ROOT_CLASS = "mmui::XMenu"
MENU_ITEM_CLASS = "mmui::XMenuView"
LABEL_POPOVER_CLASS = "mmui::LabelPopover"
LABEL_CELL_CLASS = "mmui::LabelCellView"

# Observed 2026-10-28: Weixin flushed contact.db 0.1-7.8 s after the UI action
# most times but 10.4 s (unpin) and 10.5 s (remark) in two runs, so readback
# waits up to 20 s; the gateway worker timeout for these ops should be >= 150 s.
READBACK_TIMEOUT_S = 20.0
REMARK_READBACK_TIMEOUT_S = READBACK_TIMEOUT_S
READBACK_INTERVAL_S = 0.4
PIN_SCAN_BUDGET_S = 45.0
SEEK_BUDGET_S = 75.0
SEEK_MAX_JUMP = 400
SEEK_BRACKET = 2
# Titles are compared after normalize_title(): NFC and no emoji presentation
# selectors.  Nothing else is folded, so distinct titles stay distinct.
TITLE_DROP_CHARS = ("\ufe0e", "\ufe0f")
SCROLL_NOTCHES_PER_STEP = 3
SCROLL_SETTLE_S = 0.2

# Field limits measured on the 设置备注和标签 dialog (2026-10-28).
REMARK_MAX_WEIGHT = 32          # ASCII = 1, any other UTF-16 unit = 2
REMARK_MAX_CHARS = REMARK_MAX_WEIGHT
DESCRIPTION_MAX_UNITS = 200     # UTF-16 code units; newlines allowed
DESCRIPTION_MAX_CHARS = DESCRIPTION_MAX_UNITS
PHONE_RE = re.compile(r"[0-9]{3,32}")
PHONE_MAX_COUNT = 5
LABEL_NAME_MAX_WEIGHT = 32

# The user's 12 labels as of 2026-10-27 (DESIGN.md §C / D20): frozen.  Writes
# that would add or remove any of them are always refused (fix 2026-10-28:
# allowExisting no longer bypasses this; it only admits unmanaged non-frozen ids).
FROZEN_LABELS = {
    1: "家人", 2: "可爱的朋友们", 3: "好友们", 4: "大学同学", 5: "同学群", 6: "兴趣群",
    7: "转运", 8: "示例大学海外", 9: "英国", 10: "代写", 11: "转运1", 12: "gc",
}
FROZEN_LABEL_NAMES = set(FROZEN_LABELS.values())

# @-mentions.  Weixin separates a picked mention from the following text with
# U+2005; a plain space would mean the picker did not insert a real mention.
NOTIFY_ALL = "notify@all"
NOTIFY_ALL_NAMES = ("所有人",)
AT_SEPARATORS = (" ",)
AT_MENTION_TOKEN = "\ufffc"  # Weixin UIA exposes a picked mention as U+FFFC
# send_text_with_at is not live-verified: the only groups the user owns alone
# have no other member, and there a posted "@" reached the input but Weixin
# showed no member picker (2026-10-28), so the call stopped before Enter and
# cleared its draft.  Until a supervised run in a real group passes, callers
# must opt in with acceptUnverifiedUi=true.
AT_SEND_LIVE_VERIFIED = False
AT_TEXT_MAX_CHARS = 2000

# Display titles Weixin uses for system sessions whose contact row has no
# usable remark/nickname of its own.
SYSTEM_TITLES = {"filehelper": "文件传输助手"}

BRIDGE = None  # tests may inject a fake bridge module


class UiStepError(RuntimeError):
    """A bounded UI step failed; ``stage`` names it for the result."""

    def __init__(self, message: str, stage: str):
        super().__init__(message)
        self.stage = stage


# ---------------------------------------------------------------- pure logic

def _bridge():
    if BRIDGE is not None:
        return BRIDGE
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "_open_chat_window_message") and hasattr(main, "database"):
        return main
    import bridge_worker  # noqa: PLC0415 - imported lazily, Windows only
    return bridge_worker


def first_line(name) -> str:
    text = str(name or "")
    return text.splitlines()[0].strip() if text else ""


def normalize_title(text) -> str:
    """Comparison form of a session title (DB display title or UIA cell name).

    NFC, without the emoji variation selectors U+FE0E/U+FE0F (Weixin and the
    contact row may disagree on "2⃣️" vs "2⃣"), outer whitespace trimmed.  ZWJ
    sequences, skin tones and every other code point are kept, so two chats
    that differ in anything visible still differ; callers refuse when a
    normalised title matches more than one chat or cell.
    """
    value = unicodedata.normalize("NFC", str(text or ""))
    for ch in TITLE_DROP_CHARS:
        value = value.replace(ch, "")
    return value.strip()


def utf16_units(text: str) -> int:
    return len(str(text).encode("utf-16-le")) // 2


def remark_weight(text: str) -> int:
    """Weight the remark field enforces: ASCII 1, every other UTF-16 unit 2."""
    weight = 0
    for ch in str(text):
        weight += 1 if ord(ch) < 0x80 else 2 * (2 if ord(ch) > 0xFFFF else 1)
    return weight


def pin_menu_names(pinned: bool) -> tuple[str, str]:
    """Return (item to click, item that proves the opposite state)."""
    return (MENU_PIN, MENU_UNPIN) if pinned else (MENU_UNPIN, MENU_PIN)


def mute_menu_names(muted: bool) -> tuple[str, str]:
    return (MENU_MUTE, MENU_UNMUTE) if muted else (MENU_UNMUTE, MENU_MUTE)


def _choose_toggle_item(names, want: str, other: str) -> int:
    names = [str(n) if n is not None else "" for n in names]
    hits = [i for i, n in enumerate(names) if n == want]
    if other in names:
        raise UiStepError(
            f"context menu offers {other!r}: cell state disagrees with the profile", "menu_state")
    if len(hits) != 1:
        raise UiStepError(f"context menu has {len(hits)} exact {want!r} items", "menu_item")
    return hits[0]


def choose_pin_menu_item(names, pinned: bool) -> int:
    """Index of the only menu item that may be clicked for ``pinned``.

    Names must match exactly.  The opposite item proves the cell is already in
    the requested state (or is a different chat), so it is refused.
    """
    return _choose_toggle_item(names, *pin_menu_names(pinned))


def choose_mute_menu_item(names, muted: bool, section=None) -> int:
    """Index of 消息免打扰/允许消息通知; with ``section`` the menu must also prove it."""
    section_menu_item(names, section)
    return _choose_toggle_item(names, *mute_menu_names(muted))


def section_menu_item(names, rule):
    """The pin item that proves a same-title target's section in this context menu.

    None when no rule applies (the title is unique).  A target in the pinned
    section must offer exactly one 取消置顶 and no 置顶, one in the unpinned
    section the reverse; anything else is refused before any item is clicked.
    Pin/unpin prove this with their own item already, but mute/unmute only look
    at 消息免打扰/允许消息通知, so without this check a same-title twin in the
    other section could be muted by mistake (2026-10-28 review).
    """
    if not rule:
        return None
    if rule not in ("pinned", "unpinned"):
        raise UiStepError(f"unknown section rule {rule!r}", "menu_section")
    want, other = (MENU_UNPIN, MENU_PIN) if rule == "pinned" else (MENU_PIN, MENU_UNPIN)
    names = [str(n) if n is not None else "" for n in names]
    if other in names or names.count(want) != 1:
        raise UiStepError(
            f"context menu does not prove the target's {rule} section (needs one {want!r} and no "
            f"{other!r}); refusing a same-title write", "menu_section")
    return want


def step_notches(visible_count: int) -> int:
    """Wheel notches per scan step: one notch moves about one cell, keep 2 cells overlap."""
    return max(1, min(6, int(visible_count) - 2))


def choose_exact(names, wanted: str, stage: str) -> int:
    names = [str(n) if n is not None else "" for n in names]
    hits = [i for i, n in enumerate(names) if n == wanted]
    if len(hits) != 1:
        raise UiStepError(f"expected exactly one {wanted!r}, found {len(hits)}", stage)
    return hits[0]


def poll_until(read, done, timeout: float = READBACK_TIMEOUT_S, interval: float = READBACK_INTERVAL_S,
               sleep=time.sleep, clock=time.monotonic):
    """Call ``read`` until ``done(value)`` or timeout; return (value, ok, elapsed_ms)."""
    started = clock()
    value = None
    while True:
        try:
            value = read()
        except Exception:  # a merge race while Weixin writes; retry until timeout
            value = None
        if value is not None and done(value):
            return value, True, int((clock() - started) * 1000)
        if clock() - started >= timeout:
            return value, False, int((clock() - started) * 1000)
        sleep(interval)


def seek_delta(anchors, target_index: int, visible_count: int, bracket: int = SEEK_BRACKET):
    """Plan one seek step from (position_in_view, session_index) anchors.

    Returns ``None`` when anchors on both sides prove the target is absent from
    the list, else the signed number of cells (wheel notches) to move.
    """
    below = [idx for _, idx in anchors if idx <= target_index - bracket]
    above = [idx for _, idx in anchors if idx >= target_index + bracket]
    if below and above:
        return None
    if not anchors:
        return step_notches(visible_count)
    offsets = sorted(idx - pos for pos, idx in anchors)
    first = offsets[len(offsets) // 2]
    delta = target_index - (first + max(0, visible_count) // 2)
    if delta == 0:
        delta = -1 if above else 1
    return max(-SEEK_MAX_JUMP, min(SEEK_MAX_JUMP, delta))


class SeekPlanner:
    """Wheel moves for _SessionList.seek that always converge.

    Jumps use seek_delta (DB index distance).  The UI can never show more
    cells between two anchors than the index distance, so a jump may overshoot
    but never undershoots by much.  After the first overshoot (the view moved
    from one side of the target to the other) every further move is half the
    previous one in the direction the current view points to (bisection on the
    wheel axis); once that is no bigger than one overlapping page step the
    planner pages with overlap, and crossing the target again while paging
    proves the target has no cell there (None).  2026-10-28: the old damping
    recomputed the DB distance after an overshoot and cycled for 80 steps
    (["session list seek did not converge"], 示例家庭群🫶 at index 148).
    """

    def __init__(self, target_index: int, bracket: int = SEEK_BRACKET):
        self.target = int(target_index)
        self.bracket = bracket
        self.last_move = 0
        self.span = None
        self.paging = False

    def next_move(self, anchors, visible_count: int):
        anchors = list(anchors)
        page = step_notches(visible_count)
        if anchors:
            delta = seek_delta(anchors, self.target, visible_count, self.bracket)
            if delta is None:
                return None
            direction = 1 if delta > 0 else -1
        else:  # nothing to orient by: keep going the same way
            delta = None
            direction = (1 if self.last_move > 0 else -1) if self.last_move else 1
        crossed = bool(anchors) and bool(self.last_move) and (direction > 0) != (self.last_move > 0)
        if crossed:
            if self.paging:
                return None  # overlapping pages on both sides of the target
            if self.span is None:
                self.span = abs(self.last_move)
        if self.span is not None:
            self.span = max(1, self.span // 2)
            if self.span <= page:
                self.paging = True
            size = page if self.paging else self.span
        else:
            size = abs(delta) if delta is not None else page
        move = direction * max(1, min(SEEK_MAX_JUMP, int(size)))
        self.last_move = move
        return move


# ---------------------------------------------------------------- protobuf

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
            value, pos = data[pos:pos + 4], pos + 4
        elif wire == 1:
            value, pos = data[pos:pos + 8], pos + 8
        else:
            raise ValueError(f"unsupported wire type {wire}")
        if pos > len(data):
            raise ValueError("truncated fixed field")
        fields.append((number, wire, value))
    return fields


LABEL_LIST_RE = re.compile(r"\d{1,6}(?:,\d{1,6})*,?")


def decode_label_ids(extra_buffer):
    """Label ids from contact.extra_buffer field 30, or None when undecodable."""
    try:
        ids = []
        for number, wire, value in parse_protobuf(extra_buffer):
            if number == 30 and wire == 2:
                text = bytes(value).decode("utf-8", "strict").strip()
                if text:
                    if not LABEL_LIST_RE.fullmatch(text):
                        return None
                    ids.extend(int(part) for part in text.split(",") if part)
    except (ValueError, UnicodeDecodeError):
        return None
    seen = []
    for label_id in ids:
        if label_id not in seen:
            seen.append(label_id)
    return seen


def decode_phones(extra_buffer):
    """Phone numbers from contact.extra_buffer field 14, or None when undecodable."""
    try:
        phones = []
        for number, wire, value in parse_protobuf(extra_buffer):
            if number != 14 or wire != 2:
                continue
            for sub_number, sub_wire, sub_value in parse_protobuf(value):
                if sub_number == 2 and sub_wire == 2:
                    for leaf_number, leaf_wire, leaf_value in parse_protobuf(sub_value):
                        if leaf_number == 1 and leaf_wire == 2:
                            phones.append(bytes(leaf_value).decode("utf-8", "strict"))
    except (ValueError, UnicodeDecodeError):
        return None
    return phones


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
                    user = bytes(sub_value).decode("utf-8", "strict")
                elif sub_number == 2:
                    display = bytes(sub_value).decode("utf-8", "strict")
            if user and display:
                names[user] = display
    except (ValueError, UnicodeDecodeError):
        return {}
    return names


# ---------------------------------------------------------------- database reads

def _dbs(db, basename: str):
    unkeyed = set(getattr(db, "unkeyed", []) or [])
    for rel, path, _ in db._db_files:
        if os.path.basename(path) == basename and rel not in unkeyed:
            yield rel


def _contact_dbs(db):
    return _dbs(db, "contact.db")


def _session_dbs(db):
    return _dbs(db, "session.db")


def _contact_rel(db) -> str:
    for rel in _contact_dbs(db):
        return rel
    raise RuntimeError("contact.db is not readable")


def read_contact(db, username: str):
    conn = db._open(_contact_rel(db))
    try:
        row = conn.execute("SELECT * FROM contact WHERE username=? LIMIT 1", (username,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def pinned_usernames(db) -> set:
    conn = db._open(_contact_rel(db))
    try:
        return {str(r[0]) for r in conn.execute(
            "SELECT username FROM contact WHERE (flag & ?) != 0", (PIN_FLAG,))}
    finally:
        conn.close()


def is_muted(row: dict) -> bool:
    if str(row.get("username") or "").endswith("@chatroom"):
        return int(row.get("chat_room_notify") or 0) == 0
    return bool(int(row.get("flag") or 0) & PERSON_MUTE_FLAG)


def mute_snapshot(db) -> dict:
    conn = db._open(_contact_rel(db))
    try:
        cols = {r[1] for r in conn.execute('PRAGMA table_info("contact")')}
        notify = "chat_room_notify" if "chat_room_notify" in cols else "0"
        return {str(r[0]): is_muted({"username": r[0], "flag": r[1], "chat_room_notify": r[2]})
                for r in conn.execute(f"SELECT username, flag, {notify} FROM contact")}
    finally:
        conn.close()


def label_table(db) -> dict:
    """label id -> name from contact_label."""
    conn = db._open(_contact_rel(db))
    try:
        return {int(r[0]): str(r[1] or "") for r in conn.execute(
            "SELECT label_id_, label_name_ FROM contact_label")}
    finally:
        conn.close()


def contact_profile(db, username: str):
    """remark/description/label ids/phones of one contact (None when missing)."""
    row = read_contact(db, username)
    if row is None:
        return None
    extra = row.get("extra_buffer")
    return {"remark": str(row.get("remark") or ""), "description": str(row.get("description") or ""),
            "labelIds": decode_label_ids(extra), "phones": decode_phones(extra), "row": row}


def session_row(db, username: str):
    for rel in _session_dbs(db):
        conn = db._open(rel)
        try:
            row = conn.execute("SELECT * FROM SessionTable WHERE username=? LIMIT 1", (username,)).fetchone()
        finally:
            conn.close()
        return None if row is None else {key: row[key] for key in row.keys()}
    return None


def own_cell_absence(contact) -> str | None:
    """Why a contact row never gets a session cell of its own, or None.

    Probe 2026-10-28 (Weixin 4.1.15, 161 sessions compared cell by cell): every
    official account (contact.verify_flag != 0, gh_* and a few wxid_*) is only
    reachable inside the 公众号/服务号 entry, pinned ones included (the pinned
    section never lists them, folded or expanded), and chats with
    FOLDED_CHAT_FLAG sit inside 「折叠的聊天」.  The holder sessions themselves
    (brandsessionholder, brandservicesessionholder, @placeholder_foldgroup)
    have no contact row and do show as cells.
    """
    if not contact:
        return None
    if int(contact.get("verify_flag") or 0):
        return ("official account: Weixin lists it only inside the 公众号/服务号 entry, "
                "not as its own session cell (change it on the phone)")
    if int(contact.get("flag") or 0) & FOLDED_CHAT_FLAG:
        return "chat is folded into 折叠的聊天, not shown as its own session cell"
    return None


def session_absence(db, username: str):
    """Why a chat cannot be in the native session list, or None."""
    row = session_row(db, username)
    if row is None:
        return "no session for this chat"
    if int(row.get("is_hidden") or 0):
        return "session is hidden (不显示)"
    return own_cell_absence(read_contact(db, username))


def display_title(row: dict) -> str:
    username = str(row.get("username") or "")
    if username in SYSTEM_TITLES and not (row.get("remark") or "").strip():
        return SYSTEM_TITLES[username]
    return str(row.get("remark") or row.get("nick_name") or row.get("alias") or username)


def _visible_sessions(db) -> list:
    """Non-hidden sessions, newest first (as the native list orders them)."""
    for rel in _session_dbs(db):
        conn = db._open(rel)
        try:
            cols = {r[1] for r in conn.execute('PRAGMA table_info("SessionTable")')}
            sql = "SELECT username FROM SessionTable"
            if "is_hidden" in cols:
                sql += " WHERE COALESCE(is_hidden,0)=0"
            if "sort_timestamp" in cols:
                sql += " ORDER BY sort_timestamp DESC"
            return [str(r[0]) for r in conn.execute(sql)]
        finally:
            conn.close()
    return []


def _contact_titles(db) -> dict:
    conn = db._open(_contact_rel(db))
    try:
        cols = {r[1] for r in conn.execute('PRAGMA table_info("contact")')}
        verify = "verify_flag" if "verify_flag" in cols else "0 AS verify_flag"
        return {str(r["username"]): ({k: r[k] for k in r.keys()})
                for r in conn.execute(f"SELECT username, alias, remark, nick_name, flag, {verify} FROM contact")}
    finally:
        conn.close()


def session_title_count(db, title: str) -> int:
    """How many visible sessions would show ``title`` (normalised) in the list.

    Deliberately counts every non-hidden session, official accounts and folded
    chats included, so the ambiguity refusal never gets weaker.
    """
    sessions = set(_visible_sessions(db))
    if not sessions:
        return 0
    rows = _contact_titles(db)
    wanted = normalize_title(title)
    return sum(1 for user in sessions
               if user in rows and normalize_title(display_title(rows[user])) == wanted)


def same_title_sessions(db, title: str, exclude: str = "") -> list:
    """Other visible sessions whose normalised title equals ``title``.

    [{"username", "pinned", "ownCell"}]; like session_title_count it keeps
    official accounts and folded chats (``ownCell`` False) so a caller can only
    get stricter.
    """
    sessions = set(_visible_sessions(db))
    if not sessions:
        return []
    rows = _contact_titles(db)
    wanted = normalize_title(title)
    out = []
    for user in sorted(sessions):
        row = rows.get(user)
        if user == exclude or row is None or normalize_title(display_title(row)) != wanted:
            continue
        out.append({"username": user, "pinned": bool(int(row.get("flag") or 0) & PIN_FLAG),
                    "ownCell": own_cell_absence(row) is None})
    return out


def title_section_rule(db, chat_id: str, row: dict, title: str):
    """Which list section must hold the target's cell when its title is shared.

    None: the title is unique.  "pinned"/"unpinned": every other session with
    this title sits in the other section (by contact.flag & 0x800), so only
    cells of the target's own section (fold position + the cell's "已置顶"
    line) may be used, and the context menu (取消置顶 vs 置顶) proves it again.
    Raises when another session with the title is in the same section.
    2026-10-28: 示例用户 (self chat, pinned) shares its title with the user's
    own official account gh_example00001 (unpinned); 王五 某大 ABC 课程群B
    (pinned) with the person's second account wxid_friend000001 (unpinned).
    """
    others = same_title_sessions(db, title, exclude=chat_id)
    if not others:
        return None
    pinned = bool(int(row.get("flag") or 0) & PIN_FLAG)
    if any(o["pinned"] == pinned for o in others):
        raise UiStepError("another visible session in the same (pinned/unpinned) section shows the same "
                          "title; refusing an ambiguous write", "resolve")
    return "pinned" if pinned else "unpinned"


def cell_shows_pinned(name) -> bool:
    """A pinned session cell's accessible Name has "已置顶" as its second line.

    Only the line right after the title counts; later lines are the message
    preview and time, which may say anything (2026-10-28 review).
    """
    lines = str(name or "").splitlines()
    return len(lines) > 1 and lines[1].strip() == PINNED_CELL_MARK


def section_cell_filter(rule):
    if rule == "pinned":
        return cell_shows_pinned
    if rule == "unpinned":
        return lambda name: not cell_shows_pinned(name)
    return None


def session_layout(db) -> dict:
    """Order of the unpinned section as the native list shows it, and seek anchors.

    Sessions without a cell of their own (own_cell_absence) are left out, so an
    index counts cells; anchors are normalised titles shown by exactly one cell.
    """
    rows = _contact_titles(db)
    order = [u for u in _visible_sessions(db) if own_cell_absence(rows.get(u)) is None]
    titles = {}
    counts = {}
    for user in order:
        row = rows.get(user)
        title = normalize_title(display_title(row)) if row else None
        titles[user] = title
        if title:
            counts[title] = counts.get(title, 0) + 1
    unpinned = [u for u in order if not (int((rows.get(u) or {}).get("flag") or 0) & PIN_FLAG)]
    index = {u: i for i, u in enumerate(unpinned)}
    anchors = {titles[u]: i for u, i in index.items() if titles.get(u) and counts.get(titles[u]) == 1}
    return {"unpinned": unpinned, "index": index, "anchors": anchors}


# ---------------------------------------------------------------- validation

def _clean_text(value, field: str, max_chars: int, allow_newline: bool) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    text = unicodedata.normalize("NFC", value)
    for ch in text:
        if ch == "\n" and allow_newline:
            continue
        if unicodedata.category(ch) in ("Cc", "Cs") or ch in ("\u2028", "\u2029"):
            raise ValueError(f"{field} contains a control character")
    if text != text.strip():
        raise ValueError(f"{field} must not start or end with whitespace")
    if len(text) > max_chars:
        raise ValueError(f"{field} is longer than {max_chars} characters")
    return text


def _personal_username(payload: dict, field: str = "username") -> str:
    username = str((payload or {}).get(field) or "").strip()
    if (not username or len(username) > 160 or any(c.isspace() for c in username)
            or username.endswith("@chatroom") or username.startswith("gh_")
            or username in SYSTEM_TITLES):
        raise ValueError(f"{field} must be an exact personal contact id")
    return username


def _chat_id(payload: dict) -> str:
    chat_id = str((payload or {}).get("chatId") or "").strip()
    if not chat_id or len(chat_id) > 160 or any(c.isspace() for c in chat_id):
        raise ValueError("chatId must be an exact username or chatroom id")
    return chat_id


def validate_pin_payload(payload: dict) -> tuple[str, bool]:
    chat_id = _chat_id(payload)
    pinned = (payload or {}).get("pinned")
    if not isinstance(pinned, bool):
        raise ValueError("pinned must be true or false")
    return chat_id, pinned


def validate_mute_payload(payload: dict) -> tuple[str, bool]:
    chat_id = _chat_id(payload)
    muted = (payload or {}).get("muted")
    if not isinstance(muted, bool):
        raise ValueError("muted must be true or false")
    if (payload or {}).get("explicitUserCommand") is not True:
        raise ValueError("set_mute runs only on an explicit user command (explicitUserCommand=true)")
    return chat_id, muted


def validate_remark_payload(payload: dict) -> dict:
    payload = payload or {}
    username = _personal_username(payload)
    if "remark" not in payload:
        raise ValueError("remark is required")
    remark = _clean_text(payload.get("remark"), "remark", 10 * REMARK_MAX_WEIGHT, False)
    if remark_weight(remark) > REMARK_MAX_WEIGHT:
        raise ValueError(f"remark is longer than the Weixin limit ({REMARK_MAX_WEIGHT} ASCII / 16 CJK)")
    out = {"username": username, "remark": remark,
           "description": None, "expectedRemark": None, "expectedDescription": None,
           "allowMarkRead": bool(payload.get("allowMarkRead", False))}
    if payload.get("description") is not None:
        description = _clean_text(payload.get("description"), "description", 10 * DESCRIPTION_MAX_UNITS, True)
        if utf16_units(description) > DESCRIPTION_MAX_UNITS:
            raise ValueError(f"description is longer than the Weixin limit ({DESCRIPTION_MAX_UNITS} UTF-16 units)")
        out["description"] = description
    for key in ("expectedRemark", "expectedDescription"):
        if payload.get(key) is not None:
            if not isinstance(payload.get(key), str):
                raise ValueError(f"{key} must be a string")
            out[key] = payload.get(key)
    return out


def _name_list(value, field: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{field} must be a list of strings")
    out = []
    for item in value:
        name = unicodedata.normalize("NFC", item)
        if not name or name != name.strip() or "," in name or "\n" in name:
            raise ValueError(f"{field} has an invalid label name")
        if name not in out:
            out.append(name)
    return out


def validate_labels_payload(payload: dict) -> dict:
    payload = payload or {}
    username = _personal_username(payload)
    add = _name_list(payload.get("add"), "add")
    remove = _name_list(payload.get("remove"), "remove")
    if not add and not remove:
        raise ValueError("add or remove must name at least one label")
    if set(add) & set(remove):
        raise ValueError("a label cannot be both added and removed")
    expected = payload.get("expectedLabels")
    return {"username": username, "add": add, "remove": remove,
            "expectedLabels": None if expected is None else _name_list(expected, "expectedLabels"),
            "allowExisting": payload.get("allowExisting") is True,
            "allowMarkRead": bool(payload.get("allowMarkRead", False))}


def validate_label_name(name) -> str:
    if not isinstance(name, str):
        raise ValueError("name must be a string")
    name = unicodedata.normalize("NFC", name)
    if not name or name != name.strip() or "," in name or '"' in name:
        raise ValueError("label name must be non-empty, trimmed, without comma or quote")
    for ch in name:
        if unicodedata.category(ch) in ("Cc", "Cs"):
            raise ValueError("label name contains a control character")
    if remark_weight(name) > LABEL_NAME_MAX_WEIGHT:
        raise ValueError("label name is too long")
    return name


def validate_phone_payload(payload: dict) -> dict:
    payload = payload or {}
    username = _personal_username(payload)

    def phone_list(value, field):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{field} must be a list of digit strings")
        out = []
        for phone in value:
            if not PHONE_RE.fullmatch(phone):
                raise ValueError(f"{field}: Weixin accepts digits only (3-32)")
            if phone not in out:
                out.append(phone)
        if len(out) > PHONE_MAX_COUNT:
            raise ValueError(f"{field}: at most {PHONE_MAX_COUNT} numbers")
        return out

    if "phones" not in payload:
        raise ValueError("phones is required (the complete wanted list)")
    expected = payload.get("expectedPhones")
    return {"username": username, "phones": phone_list(payload.get("phones"), "phones"),
            "expectedPhones": None if expected is None else phone_list(expected, "expectedPhones"),
            "allowMarkRead": bool(payload.get("allowMarkRead", False))}


def validate_at_payload(payload: dict) -> dict:
    payload = payload or {}
    group = str(payload.get("groupId") or "").strip()
    if not group.endswith("@chatroom") or len(group) > 160 or any(c.isspace() for c in group):
        raise ValueError("groupId must be an exact chatroom id")
    text = payload.get("text")
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    text = unicodedata.normalize("NFC", text)
    for ch in text:
        if unicodedata.category(ch) in ("Cc", "Cs"):
            raise ValueError("text must be one line without control characters")
    if "@" in text or "＠" in text:
        raise ValueError("text must not contain @ (mentions go in atUsernames)")
    if len(text) > AT_TEXT_MAX_CHARS:
        raise ValueError("text is too long")
    users = payload.get("atUsernames")
    if not isinstance(users, list) or not users or not all(isinstance(u, str) and u for u in users):
        raise ValueError("atUsernames must be a non-empty list of usernames")
    if len(set(users)) != len(users) or len(users) > 10:
        raise ValueError("atUsernames must be distinct (at most 10)")
    return {"groupId": group, "text": text, "atUsernames": list(users),
            "acceptUnverifiedUi": payload.get("acceptUnverifiedUi") is True}


def profile_identity_ok(alias_text, row: dict) -> bool:
    """The profile card's 微信号 must equal the DB alias, or the wxid when none."""
    shown = (alias_text or "").strip()
    if not shown:
        return False
    return shown in {str(row.get("alias") or "").strip() or None, str(row.get("username") or "")}


def profile_shows_search_id(alias_text, target: dict) -> bool:
    """A 微信号 search (target ``verifyProfileId``) must land on a card showing exactly that ID."""
    wanted = str(target.get("verifyProfileId") or "")
    if not wanted:
        return True
    return (alias_text or "").strip() == wanted


def field_norm(text) -> str:
    """Comparison form of a dialog field vs contact.db: CRLF/CR as LF, then
    normalize_title (NFC, no emoji variation selectors, outer whitespace trimmed).
    Inner text, line breaks and every visible character must still match."""
    return normalize_title(str(text or "").replace("\r\n", "\n").replace("\r", "\n"))


def dialog_remark_matches(shown, row: dict) -> bool:
    """The dialog prefill must be this contact's remark (or its nickname/empty when unset).
    Compared in field_norm form: the dialog shows 「测试员 abc」 for the stored 「测试员 abc 」.
    A remark set on the phone may exceed the dialog limit; the dialog then shows only its
    first REMARK_MAX_CHARS characters (2026-10-30: 33 stored, 32 shown), accepted as a prefix."""
    remark = field_norm(row.get("remark"))
    shown = field_norm(shown)
    if remark:
        if shown == remark:
            return True
        return (remark_weight(remark) > REMARK_MAX_WEIGHT and len(shown) >= REMARK_MAX_CHARS - 2
                and remark.startswith(shown))
    return shown in ("", field_norm(row.get("nick_name")))


WX_EMOJI_CODE = re.compile(r"\[[^\[\]\s]{1,6}\]")   # 「[握手]」「[愉快]」: Weixin text emoji codes


def description_prefill_matches(shown, stored) -> bool:
    """The description box renders each Weixin emoji code such as 「[握手]」 as one image
    character, so 「...[握手]...」 in contact.db shows one character shorter per code letter
    (2026-10-30: 45 stored / 36 shown with three codes).  Everything else must match."""
    a, b = field_norm(shown), field_norm(stored)
    if a == b:
        return True
    codes = WX_EMOJI_CODE.findall(b)
    if not codes:
        return False
    parts = WX_EMOJI_CODE.split(b)
    pattern = ""
    for i, part in enumerate(parts):
        pattern += re.escape(part)
        if i < len(codes):
            pattern += "(?:" + re.escape(codes[i]) + "|.)"
    return re.fullmatch(pattern, a, flags=re.S) is not None


def mismatch_hint(shown, stored) -> str:
    """Lengths and first differing position only (no content) for a prefill mismatch."""
    a, b = str(shown or ""), str(stored or "")
    i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
    return f" (shown {len(a)} chars, stored {len(b)}, first difference at {i})"


def plan_labels(current_ids, table: dict, add, remove):
    """(wanted id list, add ids, remove ids) or raise ValueError."""
    by_name = {}
    for label_id, name in table.items():
        by_name.setdefault(name, []).append(label_id)
    ids = {}
    for name in list(add) + list(remove):
        found = by_name.get(name, [])
        if len(found) != 1:
            raise ValueError(f"label {name!r} {'does not exist' if not found else 'is ambiguous'}")
        ids[name] = found[0]
    add_ids = [ids[n] for n in add if ids[n] not in current_ids]
    remove_ids = [ids[n] for n in remove if ids[n] in current_ids]
    wanted = [i for i in current_ids if i not in remove_ids] + add_ids
    return wanted, add_ids, remove_ids


def frozen_touch(table: dict, names) -> list:
    hits = []
    for name in names:
        ids = [i for i, n in table.items() if n == name]
        if name in FROZEN_LABEL_NAMES or any(i in FROZEN_LABELS for i in ids):
            hits.append(name)
    return hits


def expected_mention_values(prefix: str, names, separators=AT_SEPARATORS) -> set:
    # The 4.1 UIA ValuePattern reports the picked mention as an object
    # replacement character.  Older builds exposed the rendered @name plus a
    # U+2005 separator, so retain those forms for compatibility.
    return ({prefix + AT_MENTION_TOKEN}
            | {prefix + "@" + name + sep for name in names for sep in separators}
            | {prefix + "@" + name for name in names})


def pin_result(chat_id, requested, before, after=None, *, changed=False, verified=False,
               menu_item=None, timings=None, error=None, stage=None, dispatch_attempted=False,
               extra=None) -> dict:
    result = {"chatId": chat_id, "requested": bool(requested), "before": before, "after": after,
              "changed": bool(changed), "verified": bool(verified), "menuItem": menu_item,
              "timings": dict(timings or {})}
    if error is not None:
        result.update({"error": str(error), "stage": stage, "dispatchAttempted": bool(dispatch_attempted)})
    if extra:
        result.update(extra)
    return result


def remark_result(username, before, after=None, *, changed=False, verified=False,
                  description_supported=True, timings=None, error=None, stage=None,
                  dispatch_attempted=False, extra=None) -> dict:
    result = {"username": username, "before": before, "after": after, "changed": bool(changed),
              "verified": bool(verified), "descriptionSupported": bool(description_supported),
              "timings": dict(timings or {})}
    if error is not None:
        result.update({"error": str(error), "stage": stage, "dispatchAttempted": bool(dispatch_attempted)})
    if extra:
        result.update(extra)
    return result


def write_result(key: str, value, before, after=None, *, changed=False, verified=False, timings=None,
                 error=None, stage=None, dispatch_attempted=False, extra=None) -> dict:
    result = {key: value, "before": before, "after": after, "changed": bool(changed),
              "verified": bool(verified), "timings": dict(timings or {})}
    if error is not None:
        result.update({"error": str(error), "stage": stage, "dispatchAttempted": bool(dispatch_attempted)})
    if extra:
        result.update(extra)
    return result


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


# ---------------------------------------------------------------- UI plumbing

def _weixin_top_windows() -> list:
    import psutil
    import win32gui
    import win32process

    found = []

    def collect(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if (psutil.Process(pid).name() or "").casefold() == "weixin.exe":
                found.append(int(hwnd))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(collect, None)
    return found


def _visible(hwnd: int) -> bool:
    import win32gui
    try:
        return bool(hwnd and win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd))
    except Exception:
        return False


def _center(control) -> tuple[int, int]:
    rect = control.BoundingRectangle
    return int((rect.left + rect.right) / 2), int((rect.top + rect.bottom) / 2)


def _post_mouse(hwnd: int, screen_x: int, screen_y: int, right: bool = False) -> None:
    """Queue move/down/up at a screen point; never moves the host cursor.

    PostMessage (not SendMessage) so a popup that runs its own modal loop can
    never block this worker.
    """
    import win32con
    import win32gui

    client_x, client_y = win32gui.ScreenToClient(hwnd, (screen_x, screen_y))
    lparam = ((client_y & 0xFFFF) << 16) | (client_x & 0xFFFF)
    down, up, flag = ((win32con.WM_RBUTTONDOWN, win32con.WM_RBUTTONUP, win32con.MK_RBUTTON) if right
                      else (win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP, win32con.MK_LBUTTON))
    win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
    win32gui.PostMessage(hwnd, down, flag, lparam)
    win32gui.PostMessage(hwnd, up, 0, lparam)


def _post_click(hwnd: int, control, right: bool = False) -> None:
    x, y = _center(control)
    _post_mouse(hwnd, x, y, right=right)


def _post_wheel_at(hwnd: int, control, direction: int, notches: int = 1) -> None:
    x, y = _center(control)
    for _ in range(max(1, notches)):
        _bridge()._post_wheel(hwnd, x, y, direction)


WHEEL_MAX_NOTCHES_PER_MESSAGE = 270  # |delta| must fit a signed 16-bit word
WHEEL_NOTCHES_PER_MESSAGE = 8
WHEEL_MESSAGE_GAP_S = 0.04


def _post_wheel_delta(hwnd: int, screen_x: int, screen_y: int, direction: int, notches: int) -> None:
    """One WM_MOUSEWHEEL worth ``notches`` detents (screen coordinates; no cursor move)."""
    import win32con
    import win32gui

    notches = max(1, min(WHEEL_MAX_NOTCHES_PER_MESSAGE, int(notches)))
    delta = -120 * notches if direction > 0 else 120 * notches
    wparam = (delta & 0xFFFF) << 16
    lparam = ((screen_y & 0xFFFF) << 16) | (screen_x & 0xFFFF)
    win32gui.PostMessage(hwnd, win32con.WM_MOUSEWHEEL, wparam, lparam)


# HWNDs that must never receive a posted Esc (the Weixin main window hides to
# the tray on Esc).  preflight() registers the main window here for its run.
_ESC_FORBIDDEN = set()


def _post_escape(hwnd: int) -> None:
    import win32con
    import win32gui
    if int(hwnd or 0) in _ESC_FORBIDDEN:
        raise UiStepError("refusing to post Esc to the Weixin main window", "esc_guard")
    try:
        scan = int(win32gui.MapVirtualKey(win32con.VK_ESCAPE, 0)) & 0xFF
    except Exception:
        scan = 1
    down = 0x00000001 | (scan << 16)
    win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, win32con.VK_ESCAPE, down)
    win32gui.PostMessage(hwnd, win32con.WM_KEYUP, win32con.VK_ESCAPE, down | (1 << 30) | (1 << 31))


def _find_all(root, predicate, max_depth: int = 48,
              skip_aids=("session_list", "chat_message_list")) -> list:
    """Bounded depth-first search that never descends into message/session lists."""
    found = []

    def walk(node, depth):
        if depth > max_depth:
            return
        try:
            children = node.GetChildren()
        except Exception:
            return
        for child in children:
            try:
                if predicate(child):
                    found.append(child)
                if (child.AutomationId or "") in skip_aids:
                    continue
            except Exception:
                continue
            walk(child, depth + 1)

    walk(root, 0)
    return found


def _wait_find(root, predicate, timeout: float, max_depth: int = 48) -> list:
    deadline = time.monotonic() + timeout
    while True:
        found = _find_all(root, predicate, max_depth=max_depth)
        if found or time.monotonic() >= deadline:
            return found
        time.sleep(0.15)


def _wait_new_top(before: set, timeout: float, accept=None) -> list:
    """New visible Weixin top-level windows (optionally filtered by UIA root)."""
    import uiautomation as auto

    deadline = time.monotonic() + timeout
    while True:
        fresh = [h for h in _weixin_top_windows() if h not in before]
        if accept is not None:
            kept = []
            for hwnd in fresh:
                try:
                    if accept(auto.ControlFromHandle(hwnd)):
                        kept.append(hwnd)
                except Exception:
                    pass
            fresh = kept
        if fresh or time.monotonic() >= deadline:
            return fresh
        time.sleep(0.1)


def _wait_gone(hwnd: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while _visible(hwnd):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _restore_foreground(previous: int) -> bool:
    """Best effort: bridge helper first, then UIA SetFocus (SetForegroundWindow is
    refused once a Weixin popup has taken the foreground)."""
    import win32gui

    if not previous:
        return False
    try:
        if not win32gui.IsWindow(previous):
            return False
    except Exception:
        return False
    try:
        if _bridge()._restore_foreground(previous):
            return True
    except Exception:
        pass
    try:
        import uiautomation as auto
        auto.ControlFromHandle(previous).SetFocus()
        time.sleep(0.15)
    except Exception:
        pass
    try:
        return win32gui.GetForegroundWindow() == previous
    except Exception:
        return False


def _attach(bw):
    from wechatauto.uia_driver import WeChatUIA

    session = bw.detect_native_session()
    if session.get("state") != "chat_ui":
        raise UiStepError(f"WeChat native session is not ready: {session.get('state')}", "native_preflight")
    driver = WeChatUIA(timeout=5)
    window = driver._find_main()
    if window is None:
        driver._wake_accessibility()
        time.sleep(0.3)
        window = driver._find_main()
    if window is None:
        raise UiStepError("Weixin UI Automation main window is unavailable", "uia_attach")
    driver._win = window
    return driver, window


def _close_menu(hwnd: int) -> bool:
    """Close a context menu we opened (Esc is safe on menus, never on editors)."""
    if not _visible(hwnd):
        return True
    _post_escape(hwnd)
    return _wait_gone(hwnd, 1.5)


def _menu_items(menu_hwnd: int) -> list:
    import uiautomation as auto

    root = auto.ControlFromHandle(menu_hwnd)
    if (root.ClassName or "") != MENU_ROOT_CLASS:
        raise UiStepError("popup is not a Weixin context menu", "menu_open")
    return [child for child in root.GetChildren()
            if child.ControlTypeName == "MenuItemControl" and (child.ClassName or "") == MENU_ITEM_CLASS]


def _is_menu_root(control) -> bool:
    return (control.ClassName or "") == MENU_ROOT_CLASS


def _is_mention_picker(control) -> bool:
    """Return true for Weixin's @-mention popover, including a reused one.

    On Weixin 4.1 the mention list is an ``mmui::XPopover`` owned by the main
    window, not a new ``SessionPickerWindow``.  A failed send can leave that
    popover alive; the next send reuses its HWND, so a new-top-level-only
    check misses it even though the @ list is visible and usable.
    """
    try:
        if (control.ClassName or "") != "mmui::XPopover":
            return False
        return bool(_find_all(
            control,
            lambda c: (c.ClassName or "") == "mmui::ChatMentionList"
            or (c.AutomationId or "") == "chat_mention_list",
            max_depth=8,
        ))
    except Exception:
        return False


def _mention_pickers() -> list:
    """Visible Weixin @-mention popovers, whether newly created or reused."""
    import uiautomation as auto

    found = []
    for hwnd in _weixin_top_windows():
        try:
            if _is_mention_picker(auto.ControlFromHandle(hwnd)):
                found.append(hwnd)
        except Exception:
            continue
    return found


def _wait_mention_picker(before: set, timeout: float) -> list:
    """Wait for the one mention popover, accepting a safely identifiable reuse."""
    deadline = time.monotonic() + timeout
    while True:
        current = _mention_pickers()
        fresh = [hwnd for hwnd in current if hwnd not in before]
        if fresh:
            return fresh
        # A prior failed operation may have left the exact mention popover
        # open.  After this request has typed '@', reusing that one HWND is
        # the normal Weixin behaviour; the caller still enforces len == 1.
        if len(current) == 1:
            return current
        if time.monotonic() >= deadline:
            return []
        time.sleep(0.1)


def _leftover_menus(before: set) -> list:
    """Weixin context menus that appeared since ``before`` and are still open."""
    import uiautomation as auto

    left = []
    for hwnd in _weixin_top_windows():
        if hwnd in before:
            continue
        try:
            if _is_menu_root(auto.ControlFromHandle(hwnd)):
                left.append(hwnd)
        except Exception:
            continue
    return left


# ---------------------------------------------------------------- session list

class _SessionList:
    def __init__(self, bw, window):
        self.bw = bw
        self.window = window
        self.hwnd = int(window.NativeWindowHandle)
        self.control = bw._session_list(window)
        self.trace = []
        self.cell_ok = None  # optional predicate on a cell's full Name (section rule)
        if self.control is None:
            raise UiStepError("Weixin session list is unavailable", "session_list")

    def bounds(self):
        return self.control.BoundingRectangle

    def visible(self) -> list:
        rect = self.bounds()
        cells = []
        for child in self.control.GetChildren():
            try:
                box = child.BoundingRectangle
                if rect.top <= (box.top + box.bottom) / 2 <= rect.bottom:
                    cells.append((box.top, len(cells), child))
            except Exception:
                continue
        return [child for _, _, child in sorted(cells, key=lambda item: item[:2])]

    def signature(self):
        items = []
        for child in self.control.GetChildren():
            try:
                items.append((child.AutomationId or "", child.BoundingRectangle.top))
            except Exception:
                continue
        return tuple(items)

    def scroll(self, direction: int, notches: int = SCROLL_NOTCHES_PER_STEP) -> None:
        rect = self.bounds()
        x = int((rect.left + rect.right) / 2)
        y = int((rect.top + rect.bottom) / 2)
        if notches <= SCROLL_NOTCHES_PER_STEP * 2:
            for _ in range(notches):
                self.bw._post_wheel(self.hwnd, x, y, direction)
        else:
            # Many single notches are coalesced by the smooth scroller (400
            # posted notches moved ~6 cells, 2026-10-28); one message carrying
            # a multi-notch delta moves the whole distance.
            remaining = notches
            while remaining > 0:
                part = min(remaining, WHEEL_NOTCHES_PER_MESSAGE)
                _post_wheel_delta(self.hwnd, x, y, direction, part)
                remaining -= part
                time.sleep(WHEEL_MESSAGE_GAP_S)
        time.sleep(SCROLL_SETTLE_S)

    def settle(self, timeout: float = 2.0) -> bool:
        """Wait until the list stops moving (smooth scrolling swallows clicks)."""
        deadline = time.monotonic() + timeout
        previous = self.signature()
        while time.monotonic() < deadline:
            time.sleep(0.15)
            current = self.signature()
            if current == previous:
                return True
            previous = current
        return False

    def accepts(self, name) -> bool:
        check = getattr(self, "cell_ok", None)
        return check is None or bool(check(name))

    def visible_match(self, matches):
        hits = [c for c in self.visible() if (c.ClassName or "") == SESSION_CELL_CLASS
                and matches(first_line(c.Name)) and self.accepts(c.Name)]
        if len(hits) > 1:
            raise UiStepError("target title is ambiguous in the session list", "locate")
        return hits[0] if hits else None

    def to_top(self, max_steps: int = 40) -> None:
        previous = None
        for _ in range(max_steps):
            self.scroll(-1, SEEK_MAX_JUMP)
            self.settle(1.5)
            current = self.signature()
            if current == previous:
                return
            previous = current

    def fold_cell(self):
        for child in self.visible():
            if (child.ClassName or "") == FOLD_CELL_CLASS:
                return child
        return None

    def locate(self, matches, want_pinned: bool, deadline: float):
        """Find the one visible cell whose title ``matches`` in the wanted section.

        Returns (cell, scanned_titles).  Cells on the other side of the fold are
        ignored; with no fold cell in view the context menu decides.
        """
        self.to_top()
        previous = None
        fold_passed = False
        scanned = 0
        while time.monotonic() < deadline:
            cells = self.visible()
            fold = next((c for c in cells if (c.ClassName or "") == FOLD_CELL_CLASS), None)
            fold_top = fold.BoundingRectangle.top if fold is not None else None
            hits = []
            for cell in cells:
                try:
                    if (cell.ClassName or "") != SESSION_CELL_CLASS:
                        continue
                    title = first_line(cell.Name)
                    if not matches(title) or not self.accepts(cell.Name):
                        continue
                    top = cell.BoundingRectangle.top
                except Exception:
                    continue
                if fold_top is not None:
                    in_pinned = top < fold_top
                else:
                    in_pinned = not fold_passed
                if fold_top is not None or fold_passed:
                    if in_pinned != want_pinned:
                        continue
                hits.append(cell)
            scanned += len(cells)
            if len(hits) > 1:
                raise UiStepError("target title is ambiguous in the session list", "locate")
            if hits:
                return hits[0], scanned
            if fold is not None and want_pinned:
                return None, scanned  # end of the pinned section
            if fold is not None:
                fold_passed = True
            self.scroll(1, step_notches(len(cells)))
            current = self.signature()
            if current == previous:
                return None, scanned
            previous = current
        raise UiStepError("session list scan budget exhausted", "locate")

    def seek(self, matches, target_index: int, anchors: dict, deadline: float, max_iter: int = 80):
        """Find an unpinned chat by jumping toward its position in the list.

        ``anchors`` maps unique session titles to their index in the unpinned
        order and ``target_index`` is the target's index there.  Visible anchors
        give the current position; the list is scrolled by the difference.
        Returns the cell, or None when anchors on both sides of the target's
        index are in view without it (not in the list) or the list cannot move.
        """
        self.to_top()
        previous = None
        stuck = 0
        planner = SeekPlanner(target_index)
        for _ in range(max_iter):
            if time.monotonic() >= deadline:
                raise UiStepError("session list scan budget exhausted", "locate")
            cells = self.visible()
            fold = next((c for c in cells if (c.ClassName or "") == FOLD_CELL_CLASS), None)
            fold_top = fold.BoundingRectangle.top if fold is not None else None
            hits, found_anchors = [], []
            for pos, cell in enumerate(cells):
                try:
                    if (cell.ClassName or "") != SESSION_CELL_CLASS:
                        continue
                    title = first_line(cell.Name)
                    top = cell.BoundingRectangle.top
                except Exception:
                    continue
                if fold_top is not None and top < fold_top:
                    continue  # pinned section above the fold
                if matches(title) and self.accepts(cell.Name):
                    hits.append(cell)
                index = anchors.get(normalize_title(title))
                if index is not None:
                    found_anchors.append((pos, index))
            if len(hits) > 1:
                raise UiStepError("target title is ambiguous in the session list", "locate")
            if hits:
                return hits[0]
            delta = planner.next_move(found_anchors, len(cells))
            self.trace.append((len(cells), [i for _, i in found_anchors][:3], delta))
            if delta is None:
                return None
            sign = 1 if delta > 0 else -1
            self.scroll(sign, abs(delta))
            self.settle(3.0 if abs(delta) > 20 else 1.5)
            current = self.signature()
            if current == previous:
                stuck += 1
                if stuck >= 2:
                    return None
            else:
                stuck = 0
            previous = current
        raise UiStepError("session list seek did not converge", "locate")

    def toggle_fold(self, deadline: float) -> bool:
        """Click the pinned-section fold cell once (bring it into view first)."""
        self.to_top()
        previous = None
        while time.monotonic() < deadline:
            fold = self.fold_cell()
            if fold is not None:
                rect = self.bounds()
                box = fold.BoundingRectangle
                if box.top < rect.top or box.bottom > rect.bottom:
                    self.scroll(1, 1)
                    fold = self.fold_cell()
                if fold is None:
                    continue
                box = fold.BoundingRectangle
                # Smooth scrolling swallows clicks: settle, re-read, then click.
                if not self.settle(1.5):
                    continue
                again = self.fold_cell()
                if again is None or abs(again.BoundingRectangle.top - box.top) > 4:
                    continue
                _post_click(self.hwnd, again)
                time.sleep(0.8)
                return True
            self.scroll(1)
            current = self.signature()
            if current == previous:
                return False
            previous = current
        return False


def _find_session_cell(db, session_list, chat_id: str, row: dict, matches, deadline: float, state: dict):
    """The chat's cell (pinned section via the fold, unpinned via seek) or None.

    ``state['foldToggled']`` is set when the fold was expanded (caller folds back).
    """
    pinned = bool(int(row.get("flag") or 0) & PIN_FLAG)
    if pinned:
        cell, _ = session_list.locate(matches, want_pinned=True, deadline=deadline)
        if cell is None and session_list.fold_cell() is not None:
            # Pinned chats are folded: expand once, look again, fold back later.
            state["foldToggled"] = session_list.toggle_fold(deadline)
            if state["foldToggled"]:
                cell, _ = session_list.locate(matches, want_pinned=True, deadline=deadline)
        return cell
    layout = session_layout(db)
    index = layout["index"].get(chat_id)
    if index is None:
        return None
    state["seekIndex"] = index
    return session_list.seek(matches, index, layout["anchors"], deadline)


# ---------------------------------------------------------------- context menu writes

def _pin_target(bw, db, chat_id: str, row: dict):
    """(matches, title, section_rule) for the chat's session cell.

    A title shared with another visible session is accepted only when every
    such session sits in the other list section (title_section_rule); the
    returned rule then restricts the cell to the target's section.
    """
    if chat_id.endswith("@chatroom"):
        target = bw.resolve_send_target(db, chat_id)
        if target.get("identityConflict"):
            raise UiStepError("group title is not unique in the local profile", "resolve")
        group_title = str(target.get("groupTitle") or "").strip()
        if group_title:
            # Named group: compare normalised first lines; a same-title session
            # in the same section makes the write ambiguous.
            rule = title_section_rule(db, chat_id, row, group_title)
            wanted = normalize_title(group_title)
            return ((lambda title: bool(wanted) and normalize_title(first_line(title)) == wanted),
                    target.get("expectedName"), rule)
        return (lambda title: bw._group_target_matches(title, target)), target.get("expectedName"), None
    title = display_title(row)
    rule = title_section_rule(db, chat_id, row, title)
    wanted = normalize_title(title)
    return (lambda candidate: bool(wanted) and normalize_title(first_line(candidate)) == wanted), title, rule


def _pin_matcher(bw, db, chat_id: str, row: dict):
    matches, title, _ = _pin_target(bw, db, chat_id, row)
    return matches, title


def _menu_write(db, chat_id: str, row: dict, *, choose, item_name: str, readback_ok,
                side_effects, timings: dict, extra: dict, probe_only: bool = False,
                seek_budget: float | None = None):
    """Locate the chat's cell, open its context menu, click exactly one item.

    Returns (current_row, readback_ok, side_effect_list, dispatched).  UI errors
    raise UiStepError; ``extra['dispatched']`` tells whether the item was posted.
    ``probe_only`` (preflight): stop once the exact item is proven, click
    nothing, return (None, None, None); the finally closes the menu.
    ``seek_budget`` (preflight) caps the cell search instead of 45/75 s.
    """
    bw = _bridge()
    menu_hwnd = 0
    session_list = None
    state = {"foldToggled": False}
    extra["dispatched"] = False
    tops_before = set(_weixin_top_windows())
    try:
        matches, title, rule = _pin_target(bw, db, chat_id, row)
        extra["cellTitle"] = title
        if rule:
            extra["sectionRule"] = rule
        _, window = _attach(bw)
        session_list = _SessionList(bw, window)
        session_list.cell_ok = section_cell_filter(rule)
        t0 = time.perf_counter()
        pinned = bool(int(row.get("flag") or 0) & PIN_FLAG)
        budget = PIN_SCAN_BUDGET_S if pinned else SEEK_BUDGET_S
        if seek_budget is not None:
            budget = min(budget, seek_budget)
        cell = _find_session_cell(db, session_list, chat_id, row, matches, time.monotonic() + budget, state)
        timings["locateMs"] = _ms(t0)
        if "seekIndex" in state:
            extra["seekIndex"] = state["seekIndex"]
        if cell is None:
            extra["notInSessionList"] = True
            raise UiStepError("chat is not present in the Weixin session list", "notInSessionList")
        t0 = time.perf_counter()
        menus = []
        initial_tops = set(_weixin_top_windows())
        attempt = 0
        for attempt in range(3):
            # A right click while the list is still smooth-scrolling is swallowed
            # (observed: first live attempt opened no menu), so settle and retry.
            session_list.settle()
            menus = _wait_new_top(initial_tops, 0.0, accept=_is_menu_root)
            if menus:
                break  # a late menu from the previous attempt
            cell = session_list.visible_match(matches)
            if cell is None:
                raise UiStepError("session cell moved out of view before the right click", "menu_open")
            _post_click(session_list.hwnd, cell, right=True)
            menus = _wait_new_top(initial_tops, 2.0, accept=_is_menu_root)
            if menus:
                break
        extra["menuAttempts"] = attempt + 1
        if len(menus) != 1:
            for hwnd in menus:
                _close_menu(hwnd)
            raise UiStepError(f"expected one context menu, found {len(menus)}", "menu_open")
        menu_hwnd = menus[0]
        items = _menu_items(menu_hwnd)
        names = [item.Name or "" for item in items]
        extra["menuItems"] = names
        if rule:
            # Same-title twin in the other section: the menu's pin item must
            # prove this is the target's section (mute paths depend on it).
            extra["sectionMenuItem"] = section_menu_item(names, rule)
        index = choose(names)
        item = items[index]
        if (item.Name or "") != item_name:
            raise UiStepError("menu item changed before click", "menu_item")
        if probe_only:
            # menu_hwnd stays set: the finally closes the menu (Esc on the
            # popup itself, never on the main window), folds back, to_top.
            extra["probeItem"] = item_name
            timings["menuMs"] = _ms(t0)
            return None, None, None
        extra["dispatched"] = True
        _post_click(menu_hwnd, item)
        timings["menuMs"] = _ms(t0)
        if not _wait_gone(menu_hwnd, 1.5):
            _close_menu(menu_hwnd)
        menu_hwnd = 0
        t0 = time.perf_counter()
        current, ok, _ = poll_until(lambda: read_contact(db, chat_id), readback_ok,
                                    timeout=READBACK_TIMEOUT_S, interval=READBACK_INTERVAL_S)
        timings["readbackMs"] = _ms(t0)
        return current, ok, side_effects()
    finally:
        if menu_hwnd:
            try:
                extra["menuClosed"] = _close_menu(menu_hwnd)
            except Exception:
                pass
        if session_list is not None:
            try:
                if state.get("foldToggled"):
                    extra["foldToggled"] = True
                    extra["foldRestored"] = session_list.toggle_fold(time.monotonic() + 20.0)
                session_list.to_top()
            except Exception:
                extra["foldRestored"] = False
        try:
            leftovers = _leftover_menus(tops_before)
            for hwnd in leftovers:
                _close_menu(hwnd)
            extra["leftoverMenus"] = len(_leftover_menus(tops_before))
        except Exception:
            pass


# ---------------------------------------------------------------- official accounts (星标)

def official_menu_names(pinned: bool) -> tuple[str, str]:
    """(item to click, item that proves the opposite state) on the profile ··· menu."""
    return (OFFICIAL_STAR_ON, OFFICIAL_STAR_OFF) if pinned else (OFFICIAL_STAR_OFF, OFFICIAL_STAR_ON)


def choose_official_menu_item(names, pinned: bool) -> int:
    """Index of the only profile-menu item that may be invoked (never 不再关注/私信/推荐给朋友)."""
    return _choose_toggle_item(names, *official_menu_names(pinned))


def official_search_name(db, row: dict) -> str:
    """The exact name Weixin search lists for this official account.

    Refuses when the account carries a different remark, or when another
    official account in contact.db has the same normalised name (the PC
    profile page shows neither the gh_ id nor the 微信号, so the name has to be
    unique among official accounts).
    """
    nick = str(row.get("nick_name") or "").strip()
    remark = str(row.get("remark") or "").strip()
    if not nick:
        raise UiStepError("official account has no name to search for", "resolve")
    if remark and normalize_title(remark) != normalize_title(nick):
        raise UiStepError("official account has a remark that differs from its name", "resolve")
    wanted = normalize_title(nick)
    conn = db._open(_contact_rel(db))
    try:
        count = sum(1 for r in conn.execute(
            "SELECT nick_name, remark FROM contact WHERE COALESCE(verify_flag,0) != 0")
            if normalize_title(r[1] or r[0]) == wanted)
    finally:
        conn.close()
    if count != 1:
        raise UiStepError(f"{count} official accounts carry this name; refusing an ambiguous write", "resolve")
    return nick


def _search_footer(cls: str, aid: str, text: str) -> bool:
    return (not aid and cls == "mmui::XTableCell"
            and (text.startswith(OFFICIAL_SEARCH_MORE_PREFIX) or text == OFFICIAL_SEARCH_LESS))


def official_search_layout(entries, name: str, known: dict = None) -> dict:
    """Sections of a (possibly scrolled) flattened search list.

    Like ``official_search_hits`` but a footer (查看全部(N) / 收起) closes no
    section, and rows above the first visible header take the section their
    aid had in an earlier snapshot (``known``: aid -> set of sections, updated
    in place) when that is unambiguous.  Returns ``hits`` (exact official
    results), ``more`` (indexes of official-section 查看全部 footers, with the
    section) and ``pastOfficial`` (a later, non-official header is in view).
    """
    known = {} if known is None else known
    section = None
    seen_official = False
    out = {"hits": [], "more": [], "pastOfficial": False}
    for index, (cls, aid, text) in enumerate(entries):
        cls, aid, text = cls or "", aid or "", (text or "").strip()
        if _search_footer(cls, aid, text):
            if section in OFFICIAL_SEARCH_SECTIONS and text.startswith(OFFICIAL_SEARCH_MORE_PREFIX):
                out["more"].append((index, section))
            continue
        if not aid and cls == "mmui::XTableCell":
            section = text
            if section in OFFICIAL_SEARCH_SECTIONS:
                seen_official = True
            elif seen_official:
                out["pastOfficial"] = True
            continue
        if not aid:
            continue
        if section is None:
            prior = known.get(aid) or set()
            if len(prior) == 1:
                section = next(iter(prior))
                seen_official = seen_official or section in OFFICIAL_SEARCH_SECTIONS
            else:
                continue
        known.setdefault(aid, set()).add(section)
        if (cls == "mmui::SearchContentCellView" and aid == "search_item_" + name
                and text == name and section in OFFICIAL_SEARCH_SECTIONS):
            out["hits"].append(index)
    return out


def official_search_hits(entries, name: str) -> list:
    """Indexes of exact official-account results in a flattened search list.

    ``entries`` are (class, automation id, first line) in list order; section
    headers are aid-less ``mmui::XTableCell`` rows.  Only a
    ``mmui::SearchContentCellView`` with aid ``search_item_<name>`` and text
    ``name`` inside a 公众号/服务号 section counts (never 联系人, 群聊, 聊天记录,
    搜一搜 or network results).
    """
    section = None
    hits = []
    for index, (cls, aid, text) in enumerate(entries):
        cls, aid, text = cls or "", aid or "", (text or "").strip()
        if not aid and cls == "mmui::XTableCell":
            section = text
            continue
        if (cls == "mmui::SearchContentCellView" and aid == "search_item_" + name
                and text == name and section in OFFICIAL_SEARCH_SECTIONS):
            hits.append(index)
    return hits


def _appex_windows() -> list:
    """Visible top-level windows of WeChatAppEx.exe (Weixin's embedded browser)."""
    import psutil
    import win32gui
    import win32process

    found = []

    def collect(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if (psutil.Process(pid).name() or "").casefold() == APPEX_PROCESS:
                found.append(int(hwnd))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(collect, None)
    return found


def _invoke(control) -> None:
    """Activate a Chromium accessibility node (no mouse, no keys)."""
    try:
        control.GetInvokePattern().Invoke()
        return
    except Exception:
        pass
    control.GetLegacyIAccessiblePattern().DoDefaultAction()


def _do_default(control) -> None:
    control.GetLegacyIAccessiblePattern().DoDefaultAction()


APPEX_TAB_CLASS = "Tab"         # one PaneControl per page tab (children: 重新加载/更多/关闭)
APPEX_TAB_CLOSE = "关闭"
APPEX_TAB_CLOSE_TIMEOUT_S = 3.0


def _appex_tabs(hwnd: int) -> list:
    """The page tabs of one WeChatAppEx window (tab strip order)."""
    import uiautomation as auto

    root = auto.ControlFromHandle(hwnd)
    return _find_all(root, lambda c: c.ControlTypeName == "PaneControl"
                     and (c.ClassName or "") == APPEX_TAB_CLASS, max_depth=16, skip_aids=())


def _appex_page_names(hwnd: int) -> list:
    """Names of the web documents a WeChatAppEx window shows (its active page)."""
    import uiautomation as auto

    root = auto.ControlFromHandle(hwnd)
    return [(d.Name or "") for d in _find_all(root, lambda c: c.ControlTypeName == "DocumentControl",
                                              max_depth=12, skip_aids=())]


def _runtime_key(control):
    """UIA runtime id as a tuple (stable for the life of a Chromium view), or None."""
    try:
        key = tuple(int(x) for x in (control.GetRuntimeId() or ()))
    except Exception:
        return None
    return key or None


class _OfficialProfile:
    """search -> account window -> 公众号主页 -> profile page ··· menu (one item).

    Nothing changes before ``invoke`` (the star item).  ``close`` folds the
    menu back, closes the one profile tab and the account window when this
    call opened them (a browser window the user already had keeps its other
    tabs), clears a search query the account window did not consume, and
    lists in ``leftOpen`` whatever it could not close.
    """

    def __init__(self, bw, row, name: str, timings: dict, extra: dict):
        self.bw, self.row, self.name = bw, row, name
        self.timings, self.extra = timings, extra
        self.window = self.driver = None
        self.hwnd = 0
        self.search = None
        self.search_used = False
        self.search_list = None
        self.search_t0 = time.perf_counter()
        self.search_tops_before = set()
        self.account_hwnd = 0
        self.account_opened = False
        self.appex_hwnd = 0
        self.appex_new = False
        self.appex_tabs_before = {}  # hwnd -> [runtime key] of tabs open before 公众号主页
        self.home_clicked = False
        self.doc = None
        self.target = None
        self.menu_open = False
        self.stage = "official_search"

    # -- search
    def _search_box(self):
        bw, driver, window = self.bw, self.driver, self.window
        search = driver._search_box(window)
        if search is None:
            try:
                candidate = window.EditControl(AutomationId="weixin-search-input")
                if candidate.Exists(1.0, 0.2):
                    search = candidate
            except Exception:
                search = None
        if search is None:
            # Only the toolbar button above the session list: with the 公众号
            # feed open, the main window has a second 搜索 button that has no
            # owning HWND (2026-10-28).
            session_list = bw._session_list(window)
            right = session_list.BoundingRectangle.right if session_list is not None else None
            buttons = _find_all(window, lambda c: c.ControlTypeName == "ButtonControl"
                                and (c.Name or "") == "搜索"
                                and (right is None or c.BoundingRectangle.right <= right))
            if len(buttons) != 1:
                raise UiStepError(f"expected one Weixin search button, found {len(buttons)}", self.stage)
            bw._post_window_click(self.hwnd, buttons[0])
            time.sleep(0.4)
            search = driver._search_box(window)
        if search is None:
            import uiautomation as auto
            candidate = auto.EditControl(searchDepth=0xFFFFFFFF, ClassName="mmui::XValidatorTextEdit", Name="搜索")
            if candidate.Exists(1.0, 0.2):
                search = candidate
        if search is None:
            raise UiStepError("Weixin search control is unavailable", self.stage)
        return search

    def _search_entries(self):
        search_list = self.driver._find_search_list(0.4)
        self.search_list = search_list
        if search_list is None:
            return [], []
        entries, controls = [], []

        def walk(node, depth):
            if depth > 12:
                return
            try:
                children = node.GetChildren()
            except Exception:
                return
            for child in children:
                try:
                    entries.append((child.ClassName or "", child.AutomationId or "", first_line(child.Name)))
                    controls.append(child)
                except Exception:
                    continue
                walk(child, depth + 1)

        walk(search_list, 0)
        return entries, controls

    def _row_in_view(self, control) -> bool:
        if self.search_list is None:
            return False
        try:
            box, row = self.search_list.BoundingRectangle, control.BoundingRectangle
        except Exception:
            return False
        return row.bottom > row.top and row.top >= box.top and row.bottom <= box.bottom

    def _wheel_target(self) -> tuple:
        """The Weixin window under the search list centre (the popover is its own Qt window)."""
        import psutil
        import win32gui
        import win32process

        x, y = _center(self.search_list)
        hwnd = win32gui.GetAncestor(win32gui.WindowFromPoint((x, y)), 2)  # GA_ROOT
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            owner = (psutil.Process(pid).name() or "").casefold()
        except Exception:
            owner = ""
        if not hwnd or owner != "weixin.exe":
            raise UiStepError("the search list is covered by another window", self.stage)
        return int(hwnd), x, y

    def _find_search_item(self):
        """The exact official result: first page, else expand 查看全部 and walk the list.

        Only rows fully inside the list are clicked.  Ambiguity anywhere refuses.
        """
        bw = self.bw
        deadline = time.monotonic() + 7.0
        first_seen = None
        known = {}
        while True:
            entries, controls = self._search_entries()
            layout = official_search_layout(entries, self.name, known)
            hits = layout["hits"]
            if len(hits) > 1:
                raise UiStepError("official account is ambiguous in Weixin search results", self.stage)
            if hits and self._row_in_view(controls[hits[0]]):
                return controls[hits[0]]
            now = time.monotonic()
            if entries and first_seen is None:
                first_seen = now
            if first_seen is not None and now - first_seen >= OFFICIAL_SEARCH_SETTLE_S:
                break
            if now >= deadline:
                raise UiStepError("official account not found in the 公众号/服务号 search section", self.stage)
            time.sleep(0.25)
        expanded = set()
        previous = None
        for _ in range(OFFICIAL_SEARCH_MAX_STEPS):
            entries, controls = self._search_entries()
            layout = official_search_layout(entries, self.name, known)
            hits = layout["hits"]
            if len(hits) > 1:
                raise UiStepError("official account is ambiguous in Weixin search results", self.stage)
            if hits and self._row_in_view(controls[hits[0]]):
                self.extra["searchScrolled"] = True
                self.extra["searchExpanded"] = sorted(expanded)
                return controls[hits[0]]
            more = [(i, sec) for i, sec in layout["more"]
                    if sec not in expanded and self._row_in_view(controls[i])]
            if more:
                index, section = more[0]
                bw._post_control_click(controls[index])
                expanded.add(section)
                previous = None
                time.sleep(0.8)
                continue
            snapshot = tuple(entries)
            if not hits and layout["pastOfficial"] and not any(sec not in expanded for _, sec in layout["more"]):
                break  # past every official section with nothing left to expand
            if snapshot == previous:
                break  # the list stopped moving: its end
            previous = snapshot
            hwnd, x, y = self._wheel_target()
            _post_wheel_delta(hwnd, x, y, +1, OFFICIAL_SEARCH_WHEEL_NOTCHES)
            time.sleep(0.6)
        raise UiStepError("official account not found in the 公众号/服务号 search section", self.stage)

    def find_account_item(self):
        """Search the name and return the exact 公众号/服务号 result (nothing clicked)."""
        self.stage = "uia_attach"
        self.driver, self.window = _attach(self.bw)
        self.hwnd = int(self.window.NativeWindowHandle)
        self.stage = "official_search"
        self.search_t0 = time.perf_counter()
        self.search = self._search_box()
        self.search_tops_before = set(_weixin_top_windows())
        self.search.GetValuePattern().SetValue(self.name)
        self.search_used = True
        item = self._find_search_item()
        self.extra["searchSection"] = True
        return item

    def open_account(self, item=None):
        import uiautomation as auto
        import win32gui

        bw = self.bw
        if item is None:
            item = self.find_account_item()
        t0, tops_before = self.search_t0, self.search_tops_before
        self.stage = "official_open"
        bw._post_control_click(item)
        deadline = time.monotonic() + OFFICIAL_OPEN_TIMEOUT_S
        while True:
            candidates = []
            for hwnd in _weixin_top_windows():
                if hwnd == self.hwnd:
                    continue
                try:
                    if win32gui.GetWindowText(hwnd) != self.name:
                        continue
                    root = auto.ControlFromHandle(hwnd)
                    brands = _find_all(root, lambda c: (c.ClassName or "") == "mmui::ChatTitleBarChatBrandView",
                                       max_depth=8)
                    if len(brands) != 1:
                        continue
                    titles = _find_all(brands[0], lambda c: c.ControlTypeName == "TextControl"
                                       and (c.ClassName or "") == "mmui::XTextView"
                                       and (c.Name or "") == self.name, max_depth=14)
                    if titles:
                        candidates.append((hwnd, brands[0]))
                except Exception:
                    continue
            if len(candidates) > 1:
                raise UiStepError("more than one account window shows this name", self.stage)
            if candidates:
                break
            if time.monotonic() >= deadline:
                raise UiStepError("the official account window did not open", self.stage)
            time.sleep(0.25)
        self.search_used = False  # the popover closed on the click and the window is up
        self.account_hwnd, brand = candidates[0]
        self.account_opened = self.account_hwnd not in tops_before
        self.extra["accountWindowOpened"] = self.account_opened
        self.timings["openMs"] = _ms(t0)
        return brand

    def open_profile(self, brand):
        import uiautomation as auto

        self.stage = "official_profile"
        t0 = time.perf_counter()
        home = _find_all(brand, lambda c: c.ControlTypeName == "ButtonControl"
                         and (c.Name or "") == OFFICIAL_HOME_BUTTON, max_depth=16)
        if len(home) != 1:
            raise UiStepError(f"expected one {OFFICIAL_HOME_BUTTON} button, found {len(home)}", self.stage)
        appex_before = set(_appex_windows())
        self.appex_tabs_before = {}
        for hwnd in appex_before:
            # Remember the tabs an already-open browser window has, so close()
            # can tell the one tab this call opens from the user's own tabs.
            try:
                self.appex_tabs_before[hwnd] = [_runtime_key(t) for t in _appex_tabs(hwnd)]
            except Exception:
                self.appex_tabs_before[hwnd] = None
        self.home_clicked = True
        _post_click(self.account_hwnd, home[0])
        deadline = time.monotonic() + OFFICIAL_PAGE_TIMEOUT_S
        while True:
            pages = []
            for hwnd in _appex_windows():
                try:
                    root = auto.ControlFromHandle(hwnd)
                    for doc in _find_all(root, lambda c: c.ControlTypeName == "DocumentControl", max_depth=12,
                                         skip_aids=()):
                        if (doc.Name or "") == self.name:
                            pages.append((hwnd, doc))
                except Exception:
                    continue
            if len(pages) > 1:
                raise UiStepError("more than one profile page shows this name", self.stage)
            if len(pages) == 1:
                hwnd, doc = pages[0]
                targets = _find_all(doc, lambda c: OFFICIAL_DROPDOWN_CLASS in (c.ClassName or "").split(),
                                    max_depth=30, skip_aids=())
                nick = [t for g in _find_all(doc, lambda c: OFFICIAL_NICK_CLASS in (c.ClassName or "").split(),
                                             max_depth=30, skip_aids=())
                        for t in _find_all(g, lambda c: c.ControlTypeName == "TextControl", max_depth=4,
                                           skip_aids=())]
                if len(targets) == 1 and nick:
                    break
            if time.monotonic() >= deadline:
                raise UiStepError("the profile page did not load", self.stage)
            time.sleep(0.4)
        self.appex_hwnd, self.doc = hwnd, doc
        self.appex_new = hwnd not in appex_before
        self.stage = "official_identity"
        names = [(t.Name or "").strip() for t in nick]
        self.extra["profileName"] = names[0] if names else None
        if names != [self.name]:
            raise UiStepError("profile page name does not match the official account", self.stage)
        self.target = targets[0]
        self.timings["profileMs"] = _ms(t0)

    def _menu_items(self):
        return _find_all(self.doc, lambda c: c.ControlTypeName == "ListItemControl"
                         and OFFICIAL_MENU_ITEM_CLASS in (c.ClassName or "").split(), max_depth=30, skip_aids=())

    def open_menu(self) -> list:
        self.stage = "menu_open"
        _do_default(self.target)
        self.menu_open = True
        deadline = time.monotonic() + 3.0
        while True:
            items = self._menu_items()
            if items or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if not items:
            raise UiStepError("profile ··· menu did not open", self.stage)
        names = [item.Name or "" for item in items]
        self.extra["menuItems"] = names
        return items

    def invoke(self, item, want: str) -> None:
        if (item.Name or "") != want:
            raise UiStepError("menu item changed before click", "menu_item")
        self.extra["dispatched"] = True
        _do_default(item)
        self.menu_open = False

    def _new_tabs(self, hwnd: int):
        """(tabs, new_tabs) of a WeChatAppEx window compared with the pre-click snapshot.

        A window that did not exist before has only new tabs.  A tab whose
        runtime id is unknown (now or before) counts as new, so it can only
        make the identification ambiguous, never pick a tab of the user's.
        """
        tabs = _appex_tabs(hwnd)
        if hwnd not in self.appex_tabs_before:
            return tabs, list(tabs)
        before = self.appex_tabs_before.get(hwnd)
        if before is None:
            return tabs, list(tabs)
        known = {k for k in before if k is not None}
        new = []
        for tab in tabs:
            key = _runtime_key(tab)
            if key is None or key not in known:
                new.append(tab)
        return tabs, new

    def _close_profile_page(self) -> dict:
        """Close the one profile tab this call opened; report what stays open.

        Identity: a tab that was not in its window before 公众号主页 was clicked
        (runtime id), in the window whose page is titled with the account name
        (and, when the tab exposes a title, that title).  A new window holding
        only that tab closes with it; in a window that was already open only
        that tab is closed and the user's other tabs stay.
        """
        out = {}
        if not self.home_clicked:
            return out
        hwnd = self.appex_hwnd
        if not hwnd:
            # open_profile failed before it settled on one page: close nothing
            # unidentified, but say whether a new tab is lying around.
            fresh = 0
            for candidate in _appex_windows():
                try:
                    fresh += len(self._new_tabs(candidate)[1])
                except Exception:
                    fresh += 1
            if fresh:
                out.update({"profileClosed": False, "profileNewTabs": fresh,
                            "profileLeftOpenReason": "the profile page was never identified; "
                                                     "new browser tab(s) left open"})
            else:
                out["profileOpened"] = False
            return out
        window_new = hwnd not in self.appex_tabs_before
        out["profileWindowNew"] = window_new
        if not _visible(hwnd):
            out["profileClosed"] = True  # the browser window is already gone
            return out
        tabs, new = self._new_tabs(hwnd)
        before = self.appex_tabs_before.get(hwnd)
        out["profileTabsBefore"] = 0 if window_new else (None if before is None else len(before))
        out["profileTabsNow"] = len(tabs)

        def refuse(reason: str) -> dict:
            out["profileClosed"] = False
            out["profileLeftOpenReason"] = reason
            return out

        if len(new) != 1:
            return refuse(f"{len(new)} new tabs in the profile window; closing none")
        tab = new[0]
        title = first_line(tab.Name).strip()
        if title and normalize_title(title) != normalize_title(self.name):
            return refuse("the new tab's title is not the account name")
        if not window_new and normalize_title(self.name) not in {
                normalize_title(n) for n in _appex_page_names(hwnd)}:
            # The user's window: the new tab must still be the account page.
            return refuse("the profile window no longer shows the account page")
        closes = [c for c in tab.GetChildren()
                  if c.ControlTypeName == "ButtonControl" and (c.Name or "") == APPEX_TAB_CLOSE]
        if len(closes) != 1:
            return refuse(f"the profile tab has {len(closes)} close buttons")
        key = _runtime_key(tab)
        _invoke(closes[0])
        if len(tabs) == 1:
            out["profileClosed"] = out["profileWindowClosed"] = _wait_gone(hwnd, APPEX_TAB_CLOSE_TIMEOUT_S)
            return out
        # Other tabs remain: the window must stay, without this tab and page.
        deadline = time.monotonic() + APPEX_TAB_CLOSE_TIMEOUT_S
        wanted = normalize_title(self.name)
        while True:
            alive = _visible(hwnd)
            remaining = _appex_tabs(hwnd) if alive else []
            if key is not None:
                closed = key not in [_runtime_key(t) for t in remaining]
            else:
                closed = (len(remaining) == len(tabs) - 1 and alive
                          and wanted not in {normalize_title(n) for n in _appex_page_names(hwnd)})
            if closed or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        out["profileTabsAfter"] = len(remaining)
        out["profileWindowKept"] = alive
        out["profileClosed"] = bool(closed)
        if not out["profileClosed"]:
            out["profileLeftOpenReason"] = "the profile tab did not close"
        return out

    def close(self) -> dict:
        """Undo every UI change this call made; each step is tried on its own.

        ``leftOpen`` lists what this call opened and could not close:
        "profileMenu", "profilePage", "accountWindow", "searchQuery".
        """
        cleanup = {}
        left = []
        if self.menu_open and self.target is not None:
            try:
                if self._menu_items():
                    _do_default(self.target)
                    time.sleep(0.4)
                cleanup["menuClosed"] = not self._menu_items()
            except Exception as exc:
                cleanup["menuClosed"] = False
                cleanup["menuError"] = f"{type(exc).__name__}: {exc}"
        try:
            cleanup.update(self._close_profile_page())
        except Exception as exc:
            cleanup["profileClosed"] = False
            cleanup["profileError"] = f"{type(exc).__name__}: {exc}"
        if self.home_clicked and cleanup.get("profileClosed") is False:
            left.append("profilePage")
            if cleanup.get("menuClosed") is False:
                left.append("profileMenu")
        if self.account_hwnd and self.account_opened:
            try:
                if _visible(self.account_hwnd):
                    import uiautomation as auto

                    root = auto.ControlFromHandle(self.account_hwnd)
                    bars = _find_all(root, lambda c: (c.ClassName or "") == "mmui::TitleBar", max_depth=4)
                    buttons = [c for b in bars for c in b.GetChildren()
                               if c.ControlTypeName == "ButtonControl" and (c.Name or "") == "关闭"]
                    if len(buttons) == 1:
                        _post_click(self.account_hwnd, buttons[0])
                        cleanup["accountWindowClosed"] = _wait_gone(self.account_hwnd, 3.0)
                    else:
                        cleanup["accountWindowClosed"] = False
                else:
                    cleanup["accountWindowClosed"] = True
            except Exception as exc:
                cleanup["accountWindowClosed"] = False
                cleanup["accountError"] = f"{type(exc).__name__}: {exc}"
            if not cleanup.get("accountWindowClosed"):
                left.append("accountWindow")
        elif self.account_hwnd:
            cleanup["accountWindowPreexisting"] = True  # not opened by this call: left as found
        if self.search_used and self.search is not None:
            try:
                self.search.GetValuePattern().SetValue("")
                cleanup["searchCleared"] = True
            except Exception as exc:
                cleanup["searchCleared"] = False
                cleanup["searchError"] = f"{type(exc).__name__}: {exc}"
                left.append("searchQuery")
        cleanup["leftOpen"] = left
        return cleanup


def _set_official_pin(db, chat_id: str, row: dict, pinned: bool, before: bool, started: float) -> dict:
    """Star/unstar an official account from its PC profile page (flag 0x800 readback)."""
    timings = {}
    extra = {"route": "officialProfile"}
    want = official_menu_names(pinned)[0]
    result = None
    import win32gui

    previous_fg = int(win32gui.GetForegroundWindow() or 0)
    profile = None
    try:
        name = official_search_name(db, row)
        extra["accountName"] = name
        pinned_before = pinned_usernames(db)
        profile = _OfficialProfile(_bridge(), row, name, timings, extra)
        brand = profile.open_account()
        profile.open_profile(brand)
        t0 = time.perf_counter()
        items = profile.open_menu()
        index = choose_official_menu_item([item.Name or "" for item in items], pinned)
        profile.invoke(items[index], want)
        timings["menuMs"] = _ms(t0)
        t0 = time.perf_counter()
        current, ok, _ = poll_until(lambda: read_contact(db, chat_id),
                                    lambda r: bool(int(r.get("flag") or 0) & PIN_FLAG) == pinned,
                                    timeout=READBACK_TIMEOUT_S, interval=READBACK_INTERVAL_S)
        timings["readbackMs"] = _ms(t0)
        others = sorted((pinned_usernames(db) ^ pinned_before) - {chat_id})
        after = None if current is None else bool(int(current.get("flag") or 0) & PIN_FLAG)
        if others:
            extra["unexpectedPinChanges"] = others
        if not ok or others:
            error = ("pin flag readback did not reach the requested state" if not ok
                     else "other chats changed pin state during the operation")
            result = pin_result(chat_id, pinned, before, after, changed=after != before, verified=False,
                                menu_item=want, timings=timings, error=error, stage="readback",
                                dispatch_attempted=True, extra=extra)
        else:
            result = pin_result(chat_id, pinned, before, after, changed=True, verified=True,
                                menu_item=want, timings=timings, extra=extra)
        return result
    except UiStepError as exc:
        dispatched = bool(extra.get("dispatched"))
        result = pin_result(chat_id, pinned, before, None, menu_item=want if dispatched else None,
                            timings=timings, error=exc, stage=exc.stage, dispatch_attempted=dispatched,
                            extra=extra)
        return result
    except Exception as exc:
        dispatched = bool(extra.get("dispatched"))
        result = pin_result(chat_id, pinned, before, None, menu_item=want if dispatched else None,
                            timings=timings, error=f"{type(exc).__name__}: {exc}", stage="ui",
                            dispatch_attempted=dispatched, extra=extra)
        return result
    finally:
        if profile is not None:
            extra["cleanup"] = profile.close()
            if extra["cleanup"].get("leftOpen"):
                extra["leftOpen"] = list(extra["cleanup"]["leftOpen"])
        extra["foregroundRestored"] = _restore_foreground(previous_fg)
        if result is not None:
            extra.pop("dispatched", None)
            result.pop("dispatched", None)
            result.update({k: v for k, v in extra.items() if k not in result})
            result["timings"]["totalMs"] = _ms(started)


def set_pin(db, payload: dict) -> dict:
    chat_id, pinned = validate_pin_payload(payload)
    timings = {}
    started = time.perf_counter()
    row = read_contact(db, chat_id)
    if row is None:
        raise ValueError("chatId is not present in contact.db")
    before = bool(int(row.get("flag") or 0) & PIN_FLAG)
    if before == pinned:
        return pin_result(chat_id, pinned, before, before, changed=False, verified=True,
                          timings={"totalMs": _ms(started)})
    if int(row.get("verify_flag") or 0):
        # Official accounts have no session cell of their own; their 0x800 is
        # the 星标 toggled on the profile page (works without a session row).
        return _set_official_pin(db, chat_id, row, pinned, before, started)
    absent = session_absence(db, chat_id)
    if absent:
        return pin_result(chat_id, pinned, before, before, timings={"totalMs": _ms(started)},
                          error=absent, stage="notInSessionList",
                          extra={"notInSessionList": True})
    pinned_before = pinned_usernames(db)
    menu_item = pin_menu_names(pinned)[0]

    import win32gui

    previous_fg = int(win32gui.GetForegroundWindow() or 0)
    extra = {}
    result = None
    try:
        current, ok, others = _menu_write(
            db, chat_id, row,
            choose=lambda names: choose_pin_menu_item(names, pinned), item_name=menu_item,
            readback_ok=lambda r: bool(int(r.get("flag") or 0) & PIN_FLAG) == pinned,
            side_effects=lambda: sorted((pinned_usernames(db) ^ pinned_before) - {chat_id}),
            timings=timings, extra=extra)
        after = None if current is None else bool(int(current.get("flag") or 0) & PIN_FLAG)
        if others:
            extra["unexpectedPinChanges"] = others
        if not ok or others:
            error = ("pin flag readback did not reach the requested state" if not ok
                     else "other chats changed pin state during the operation")
            result = pin_result(chat_id, pinned, before, after, changed=after != before, verified=False,
                                menu_item=menu_item, timings=timings, error=error, stage="readback",
                                dispatch_attempted=True, extra=extra)
        else:
            result = pin_result(chat_id, pinned, before, after, changed=True, verified=True,
                                menu_item=menu_item, timings=timings, extra=extra)
        return result
    except UiStepError as exc:
        dispatched = bool(extra.get("dispatched"))
        result = pin_result(chat_id, pinned, before, None, menu_item=menu_item if dispatched else None,
                            timings=timings, error=exc, stage=exc.stage, dispatch_attempted=dispatched,
                            extra=extra)
        return result
    except Exception as exc:
        dispatched = bool(extra.get("dispatched"))
        result = pin_result(chat_id, pinned, before, None, menu_item=menu_item if dispatched else None,
                            timings=timings, error=f"{type(exc).__name__}: {exc}", stage="ui",
                            dispatch_attempted=dispatched, extra=extra)
        return result
    finally:
        extra["foregroundRestored"] = _restore_foreground(previous_fg)
        if result is not None:
            extra.pop("dispatched", None)
            result.pop("dispatched", None)
            result.update({k: v for k, v in extra.items() if k not in result})
            result["timings"]["totalMs"] = _ms(started)


def set_mute(db, payload: dict) -> dict:
    """Mute/unmute one chat via its session-cell menu (explicit user command only)."""
    chat_id, muted = validate_mute_payload(payload)
    timings = {}
    started = time.perf_counter()
    row = read_contact(db, chat_id)
    if row is None:
        raise ValueError("chatId is not present in contact.db")
    before = is_muted(row)

    def result_of(after, **kw):
        out = write_result("chatId", chat_id, before, after, timings=timings, **kw)
        out["requested"] = muted
        return out

    if before == muted:
        out = result_of(before, changed=False, verified=True)
        out["menuItem"] = None
        return out
    absent = session_absence(db, chat_id)
    if absent:
        return result_of(before, error=absent, stage="notInSessionList",
                         extra={"notInSessionList": True})
    mutes_before = mute_snapshot(db)
    pinned_before = pinned_usernames(db)
    menu_item = mute_menu_names(muted)[0]

    def side_effects():
        now = mute_snapshot(db)
        changed = sorted(u for u in set(now) | set(mutes_before)
                         if u != chat_id and now.get(u) != mutes_before.get(u))
        pins = sorted(pinned_usernames(db) ^ pinned_before)
        return changed + [f"pin:{u}" for u in pins]

    import win32gui

    previous_fg = int(win32gui.GetForegroundWindow() or 0)
    extra = {"menuItem": None}
    result = None
    try:
        current, ok, others = _menu_write(
            db, chat_id, row,
            choose=lambda names: choose_mute_menu_item(names, muted), item_name=menu_item,
            readback_ok=lambda r: is_muted(r) == muted, side_effects=side_effects,
            timings=timings, extra=extra)
        extra["menuItem"] = menu_item
        after = None if current is None else is_muted(current)
        if others:
            extra["unexpectedChanges"] = others
        if not ok or others:
            error = ("mute readback did not reach the requested state" if not ok
                     else "other chats changed mute/pin state during the operation")
            result = result_of(after, changed=after != before, error=error, stage="readback",
                               dispatch_attempted=True, extra=extra)
        else:
            result = result_of(after, changed=True, verified=True, extra=extra)
        return result
    except UiStepError as exc:
        result = result_of(None, error=exc, stage=exc.stage,
                           dispatch_attempted=bool(extra.get("dispatched")), extra=extra)
        return result
    except Exception as exc:
        result = result_of(None, error=f"{type(exc).__name__}: {exc}", stage="ui",
                           dispatch_attempted=bool(extra.get("dispatched")), extra=extra)
        return result
    finally:
        extra["foregroundRestored"] = _restore_foreground(previous_fg)
        if result is not None:
            result.pop("dispatched", None)
            result.update({k: v for k, v in extra.items() if k not in result and k != "dispatched"})
            if extra.get("dispatched") and result.get("menuItem") is None:
                result["menuItem"] = menu_item
            result["timings"]["totalMs"] = _ms(started)


# ---------------------------------------------------------------- profile dialog

def _profile_text_after(profile_root, label: str):
    texts = _find_all(profile_root, lambda c: c.ControlTypeName == "TextControl", max_depth=30)
    for index, control in enumerate(texts):
        if (control.Name or "") == label and index + 1 < len(texts):
            return texts[index + 1].Name or ""
    return None


def _editor_has_focus(root) -> bool:
    for edit in _find_all(root, lambda c: c.ControlTypeName == "EditControl", max_depth=30):
        try:
            if edit.HasKeyboardFocus:
                return True
        except Exception:
            continue
    return False


def _chat_info_button(window):
    found = _find_all(window, lambda c: (c.ClassName or "") == "mmui::XButton"
                      and (c.Name or "") == CHAT_INFO_BUTTON
                      and (c.AutomationId or "").endswith("more_button"))
    return found[0] if len(found) == 1 else None


def _member_cells(window, timeout: float = 0.0) -> list:
    predicate = lambda c: (c.AutomationId or "") == "single_chat_member_cell"  # noqa: E731
    return _wait_find(window, predicate, timeout) if timeout else _find_all(window, predicate)


class _ProfileDialog:
    """chat -> 聊天信息 -> avatar -> profile card -> 更多 -> 设置备注和标签 dialog.

    Nothing in the dialog is saved before ``commit`` (完成); ``close`` cancels
    with 取消 and closes the profile card and the chat-info panel.
    """

    def __init__(self, bw, db, row, timings: dict, extra: dict):
        self.bw, self.db, self.row = bw, db, row
        self.timings, self.extra = timings, extra
        self.window = None
        self.hwnd = 0
        self.profile_hwnd = self.menu_hwnd = self.dialog_hwnd = 0
        self.panel_opened = False
        # preflight: close() leaves a chat-info panel it did not open
        self.keep_foreign_panel = False
        self.dispatch = False
        self.stage = "resolve"

    # -- open
    def open(self):
        self.open_profile_card()
        return self.open_dialog()

    def more_buttons(self, profile) -> list:
        return _find_all(profile, lambda c: (c.ClassName or "") == "mmui::XButton"
                         and (c.Name or "") == PROFILE_MORE_BUTTON, max_depth=20)

    def open_profile_card(self):
        """chat -> 聊天信息 -> avatar -> verified profile card; returns its UIA root."""
        import uiautomation as auto

        bw, row = self.bw, self.row
        self.stage = "resolve"
        # allow_id_search: a contact with no unique name/alias may be searched by
        # its custom 微信号; the profile card must then show exactly that ID.
        target = dict(bw.resolve_send_target(self.db, row["username"], allow_id_search=True))
        target.pop("uniqueDisplay", None)  # go straight to search; no long list scan
        if target.get("idSearch"):
            self.extra["searchBy"] = "customWechatId"
        display = display_title(row)
        self.stage = "uia_attach"
        driver, window = _attach(bw)
        self.window = window
        self.hwnd = int(window.NativeWindowHandle)
        self.stage = "navigate"
        t0 = time.perf_counter()
        self.extra["chatNavigationRequired"] = bool(bw._open_chat_window_message(driver, window, target))
        chat_input = driver._chat_input(window)
        if chat_input is None or normalize_title(bw._chat_input_title(chat_input.Name)) != \
                normalize_title(target["expectedName"]):
            raise UiStepError("Weixin did not open the exact contact chat", self.stage)
        self.timings["navigateMs"] = _ms(t0)

        self.stage = "chat_info"
        t0 = time.perf_counter()
        cells = _member_cells(window)
        if not cells:
            button = _chat_info_button(window)
            if button is None:
                raise UiStepError("chat info button not found", self.stage)
            bw._post_window_click(self.hwnd, button)
            self.panel_opened = True
            cells = _member_cells(window, timeout=3.0)
        if len(cells) != 1 or normalize_title(first_line(cells[0].Name)) != normalize_title(display):
            raise UiStepError("chat info panel does not show exactly this contact", self.stage)
        heads = _find_all(cells[0], lambda c: (c.ClassName or "") == "mmui::ContactHeadView", max_depth=6)
        if len(heads) != 1:
            raise UiStepError("contact avatar not found in chat info", self.stage)

        self.stage = "profile_open"
        before_tops = set(_weixin_top_windows())
        bw._post_window_click(self.hwnd, heads[0])
        profiles = _wait_new_top(before_tops, 3.0, accept=lambda r: bool(
            _find_all(r, lambda c: (c.ClassName or "") == "mmui::ProfileView", max_depth=4)))
        if len(profiles) != 1:
            raise UiStepError(f"expected one profile card, found {len(profiles)}", self.stage)
        self.profile_hwnd = profiles[0]
        profile = auto.ControlFromHandle(self.profile_hwnd)
        self.stage = "profile_identity"
        alias_text = _profile_text_after(profile, ALIAS_LABEL)
        self.extra["profileId"] = alias_text
        if not profile_identity_ok(alias_text, row):
            raise UiStepError("profile card 微信号 does not match the contact", self.stage)
        if not profile_shows_search_id(alias_text, target):
            raise UiStepError("profile card 微信号 is not the searched WeChat ID", self.stage)
        self.timings["profileMs"] = _ms(t0)
        return profile

    def open_dialog(self):
        """profile card -> 更多 -> 设置备注和标签 dialog (after open_profile_card)."""
        import uiautomation as auto

        profile = auto.ControlFromHandle(self.profile_hwnd)
        self.stage = "dialog_open"
        t0 = time.perf_counter()
        more = self.more_buttons(profile)
        if len(more) != 1:
            raise UiStepError("profile 更多 button not unique", self.stage)
        before_tops = set(_weixin_top_windows())
        _post_click(self.profile_hwnd, more[0])
        menus = _wait_new_top(before_tops, 3.0, accept=_is_menu_root)
        if len(menus) != 1:
            raise UiStepError(f"expected one profile menu, found {len(menus)}", self.stage)
        self.menu_hwnd = menus[0]
        items = _menu_items(self.menu_hwnd)
        item = items[choose_exact([i.Name or "" for i in items], MENU_REMARK_DIALOG, self.stage)]
        before_tops = set(_weixin_top_windows())
        _post_click(self.menu_hwnd, item)
        dialogs = _wait_new_top(before_tops - {self.menu_hwnd}, 4.0, accept=lambda r: bool(
            _find_all(r, lambda c: (c.ClassName or "") == "mmui::ProfileSettingMainView", max_depth=3)))
        dialogs = [h for h in dialogs if h != self.menu_hwnd]
        if len(dialogs) != 1:
            raise UiStepError(f"expected one remark dialog, found {len(dialogs)}", self.stage)
        self.dialog_hwnd = dialogs[0]
        _wait_gone(self.menu_hwnd, 1.0)
        if not _visible(self.menu_hwnd):
            self.menu_hwnd = 0
        self.timings["dialogMs"] = _ms(t0)
        return self.dialog()

    # -- dialog helpers
    def dialog(self):
        import uiautomation as auto
        return auto.ControlFromHandle(self.dialog_hwnd)

    def find(self, predicate, depth: int = 30) -> list:
        return _find_all(self.dialog(), predicate, max_depth=depth)

    def unique(self, predicate, what: str, timeout: float = 0.0):
        found = (_wait_find(self.dialog(), predicate, timeout, max_depth=30) if timeout
                 else self.find(predicate))
        if len(found) != 1:
            raise UiStepError(f"{what} not unique in dialog ({len(found)})", self.stage)
        return found[0]

    def button(self, name: str):
        return self.unique(lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == name,
                           f"button {name!r}")

    def remark_edit(self, timeout: float = 2.0):
        return self.unique(lambda c: c.ControlTypeName == "EditControl"
                           and (c.ClassName or "") == "mmui::XLineEdit"
                           and (c.Name or "") == REMARK_EDIT_NAME, "remark field", timeout)

    def desc_edits(self) -> list:
        return self.find(lambda c: c.ControlTypeName == "EditControl"
                         and (c.ClassName or "") == "mmui::XValidatorTextEdit"
                         and (c.Name or "") == DESC_EDIT_NAME)

    def phone_rows(self) -> list:
        """[(row, edit, delete_button)] for every phone row in the dialog."""
        rows = []
        for row in self.find(lambda c: (c.AutomationId or "") == PHONE_ROW_AID):
            edits = _find_all(row, lambda c: c.ControlTypeName == "EditControl"
                              and (c.ClassName or "") == "mmui::XLineEdit", max_depth=8)
            deletes = _find_all(row, lambda c: c.ControlTypeName == "ButtonControl"
                                and (c.Name or "") == PHONE_DELETE_NAME, max_depth=4)
            if len(edits) != 1 or len(deletes) != 1:
                raise UiStepError("phone row does not have exactly one field and one 删除电话", "phone_rows")
            rows.append((row, edits[0], deletes[0]))
        return rows

    def click(self, control) -> None:
        _post_click(self.dialog_hwnd, control)

    # -- label popover
    def open_labels(self):
        self.click(self.button(LABEL_BUTTON_NAME))
        pops = _wait_find(self.dialog(), lambda c: (c.ClassName or "") == LABEL_POPOVER_CLASS, 3.0,
                          max_depth=3)
        if len(pops) != 1:
            raise UiStepError(f"expected one label popover, found {len(pops)}", "label_popover")
        hwnd = int(pops[0].NativeWindowHandle or 0)
        if not hwnd:
            raise UiStepError("label popover has no window", "label_popover")
        return _LabelPopover(hwnd)

    # -- commit / close
    def commit(self) -> None:
        done = self.button(DIALOG_DONE)
        self.stage = "dialog_commit"
        self.dispatch = True
        self.click(done)
        if not _wait_gone(self.dialog_hwnd, 4.0):
            raise UiStepError("dialog did not close after 完成", self.stage)
        self.dialog_hwnd = 0

    def close(self) -> dict:
        import uiautomation as auto

        cleanup = {}
        try:
            if self.dialog_hwnd and _visible(self.dialog_hwnd):
                cancel = _find_all(self.dialog(), lambda c: c.ControlTypeName == "ButtonControl"
                                   and (c.Name or "") == DIALOG_CANCEL
                                   and (c.ClassName or "") == "mmui::XOutlineButton", max_depth=10)
                if len(cancel) == 1:
                    _post_click(self.dialog_hwnd, cancel[0])
                cleanup["dialogClosed"] = _wait_gone(self.dialog_hwnd, 2.0)
            if self.menu_hwnd:
                cleanup["menuClosed"] = _close_menu(self.menu_hwnd)
            if self.profile_hwnd and _visible(self.profile_hwnd):
                profile = auto.ControlFromHandle(self.profile_hwnd)
                if not _editor_has_focus(profile):
                    _post_escape(self.profile_hwnd)
                cleanup["profileClosed"] = _wait_gone(self.profile_hwnd, 1.5)
            if (self.window is not None and (self.panel_opened or not self.keep_foreign_panel)
                    and _member_cells(self.window)):
                button = _chat_info_button(self.window)
                if button is not None:
                    self.bw._post_window_click(self.hwnd, button)
                    time.sleep(0.5)
                cleanup["panelClosed"] = not _member_cells(self.window)
        except Exception as exc:
            cleanup["error"] = f"{type(exc).__name__}: {exc}"
        cleanup["panelOpenedByUs"] = self.panel_opened
        return cleanup


class _LabelPopover:
    """The label picker owned by the 设置备注和标签 dialog."""

    def __init__(self, hwnd: int):
        self.hwnd = hwnd

    def root(self):
        import uiautomation as auto
        return auto.ControlFromHandle(self.hwnd)

    def search_edits(self) -> list:
        return _find_all(self.root(), lambda c: c.ControlTypeName == "EditControl"
                         and (c.Name or "") == LABEL_SEARCH_NAME, max_depth=8)

    def search(self, text: str) -> None:
        edits = self.search_edits()
        if len(edits) != 1:
            raise UiStepError("label search field not unique", "label_search")
        edits[0].GetValuePattern().SetValue(text)
        time.sleep(0.7)

    def _list(self):
        lists = _find_all(self.root(), lambda c: c.ControlTypeName == "ListControl", max_depth=6)
        return lists[0] if len(lists) == 1 else None

    def visible_cells(self) -> list:
        return _find_all(self.root(), lambda c: (c.ClassName or "") == LABEL_CELL_CLASS, max_depth=6)

    def checkboxes(self, name: str) -> list:
        return [c for c in self.visible_cells()
                if c.ControlTypeName == "CheckBoxControl" and (c.Name or "") == name]

    def create_items(self, name: str) -> list:
        wanted = f'创建新标签"{name}"'
        return [c for c in self.visible_cells()
                if c.ControlTypeName == "ListItemControl" and (c.Name or "") == wanted]

    @staticmethod
    def state(cell) -> int:
        return int(cell.GetTogglePattern().ToggleState)

    def scan_states(self, max_steps: int = 30) -> dict:
        """name -> toggle state of every label, scrolling the list if it is long."""
        states = {}
        listing = self._list()
        if listing is None:
            raise UiStepError("label list not found", "label_scan")
        _post_wheel_at(self.hwnd, listing, -1, 30)
        time.sleep(0.4)
        previous = None
        for _ in range(max_steps):
            names = []
            for cell in self.visible_cells():
                if cell.ControlTypeName != "CheckBoxControl":
                    continue
                name = cell.Name or ""
                names.append(name)
                state = self.state(cell)
                if name in states and states[name] != state:
                    raise UiStepError(f"label {name!r} state changed while scanning", "label_scan")
                states[name] = state
            signature = tuple(names)
            if signature == previous:
                break
            previous = signature
            _post_wheel_at(self.hwnd, listing, 1, 3)
            time.sleep(0.35)
        _post_wheel_at(self.hwnd, listing, -1, 30)
        time.sleep(0.3)
        return states

    def find_checkbox(self, name: str, max_steps: int = 30):
        listing = self._list()
        if listing is None:
            raise UiStepError("label list not found", "label_scan")
        previous = None
        for _ in range(max_steps):
            hits = self.checkboxes(name)
            if len(hits) > 1:
                raise UiStepError(f"label {name!r} appears twice", "label_toggle")
            if hits:
                return hits[0]
            signature = tuple(c.Name for c in self.visible_cells())
            if signature == previous:
                return None
            previous = signature
            _post_wheel_at(self.hwnd, listing, 1, 3)
            time.sleep(0.35)
        return None

    def toggle(self, name: str, want: int) -> None:
        """Set one label checkbox (exact name) to ``want``; never clicks 创建新标签."""
        if want:
            self.search(name)  # unticked labels are listed by search
            cell = self.find_checkbox(name, max_steps=1)
        else:
            self.search("")  # ticked labels are hidden from search results
            cell = self.find_checkbox(name)
        if cell is None:
            raise UiStepError(f"label {name!r} checkbox not found", "label_toggle")
        if self.state(cell) == want:
            return
        if cell.ControlTypeName != "CheckBoxControl" or (cell.Name or "") != name:
            raise UiStepError("label cell changed before click", "label_toggle")
        _post_click(self.hwnd, cell)
        time.sleep(0.5)
        if want:
            self.search("")
        cell = self.find_checkbox(name)
        if cell is None or self.state(cell) != want:
            raise UiStepError(f"label {name!r} did not toggle", "label_toggle")


def _dialog_guard(db, username: str, allow_mark_read: bool):
    """Unread guard shared by the dialog writes: opening the chat marks it read."""
    session = session_row(db, username) or {}
    unread = int(session.get("unread_count") or 0)
    if unread and not allow_mark_read:
        return unread
    return 0


def _friend_row(db, username: str) -> dict:
    row = read_contact(db, username)
    if row is None:
        raise ValueError("username is not present in contact.db")
    if int(row.get("local_type") or 0) != 1:
        raise ValueError("only saved friends (local_type=1) have an editable remark dialog")
    return row


def _run_dialog(db, row, timings: dict, extra: dict, action):
    """Open the dialog, run ``action(dialog)``, always clean up and restore focus.

    Returns (action value, dispatch flag, cleanup dict); re-raises errors as
    UiStepError carrying the dispatch flag in ``extra['dispatch']``.
    """
    import win32gui

    bw = _bridge()
    previous_fg = int(win32gui.GetForegroundWindow() or 0)
    dialog = _ProfileDialog(bw, db, row, timings, extra)
    cleanup = {}
    try:
        dialog.open()
        value = action(dialog)
        return value, dialog.dispatch, cleanup
    except UiStepError:
        extra["dispatch"] = dialog.dispatch
        raise
    except Exception as exc:
        extra["dispatch"] = dialog.dispatch
        raise UiStepError(f"{type(exc).__name__}: {exc}", dialog.stage) from exc
    finally:
        cleanup.update(dialog.close())
        cleanup["foregroundRestored"] = _restore_foreground(previous_fg)
        extra["cleanup"] = cleanup


# ---------------------------------------------------------------- set_remark

def set_remark(db, payload: dict) -> dict:
    request = validate_remark_payload(payload)
    username = request["username"]
    remark = request["remark"]
    description = request["description"]
    timings = {}
    started = time.perf_counter()
    row = _friend_row(db, username)
    before = {"remark": str(row.get("remark") or ""), "description": str(row.get("description") or "")}
    if request["expectedRemark"] is not None and request["expectedRemark"] != before["remark"]:
        return remark_result(username, before, before, error="current remark differs from expectedRemark",
                             stage="expected_remark", timings={"totalMs": _ms(started)},
                             extra={"conflict": True, "httpStatus": 409})
    if (request["expectedDescription"] is not None
            and request["expectedDescription"] != before["description"]):
        return remark_result(username, before, before,
                             error="current description differs from expectedDescription",
                             stage="expected_description", timings={"totalMs": _ms(started)},
                             extra={"conflict": True, "httpStatus": 409})
    wanted = {"remark": remark, "description": before["description"] if description is None else description}
    if wanted == before:
        return remark_result(username, before, before, changed=False, verified=True,
                             timings={"totalMs": _ms(started)})
    unread = _dialog_guard(db, username, request["allowMarkRead"])
    if unread:
        return remark_result(username, before, before,
                             error=f"chat has {unread} unread message(s); opening it would mark them read",
                             stage="unread_guard", timings={"totalMs": _ms(started)},
                             extra={"unread": unread})
    before_profile = contact_profile(db, username)
    extra = {}
    result = None

    def fill(dialog):
        dialog.stage = "dialog_fill"
        remark_edit = dialog.remark_edit()
        desc_edits = dialog.desc_edits()
        extra["descriptionField"] = len(desc_edits) == 1
        if description is not None and len(desc_edits) != 1:
            raise UiStepError("description field not available in dialog", dialog.stage)
        remark_value = remark_edit.GetValuePattern()
        if not dialog_remark_matches(remark_value.Value, row):
            raise UiStepError("dialog prefill does not match this contact's remark"
                              + mismatch_hint(remark_value.Value, row.get("remark")), dialog.stage)
        if description is not None:
            shown_desc = desc_edits[0].GetValuePattern().Value
            if not description_prefill_matches(shown_desc, before["description"]):
                raise UiStepError("dialog description prefill does not match contact.db"
                                  + mismatch_hint(shown_desc, before["description"]), dialog.stage)
        if remark_value.Value != remark:
            remark_value.SetValue(remark)
        if description is not None:
            desc_value = desc_edits[0].GetValuePattern()
            if desc_value.Value != description:
                desc_value.SetValue(description)
        time.sleep(0.2)
        if remark_value.Value != remark:
            raise UiStepError("remark field did not accept the new value", dialog.stage)
        if description is not None and desc_edits[0].GetValuePattern().Value != description:
            raise UiStepError("description field did not accept the new value", dialog.stage)
        dialog.commit()

    try:
        _run_dialog(db, row, timings, extra, fill)
        t0 = time.perf_counter()
        current, ok, _ = poll_until(
            lambda: contact_profile(db, username),
            lambda p: p["remark"] == wanted["remark"] and p["description"] == wanted["description"],
            timeout=REMARK_READBACK_TIMEOUT_S, interval=READBACK_INTERVAL_S)
        timings["readbackMs"] = _ms(t0)
        after = None if current is None else {"remark": current["remark"], "description": current["description"]}
        untouched = (current is not None and before_profile is not None
                     and current["labelIds"] == before_profile["labelIds"]
                     and current["phones"] == before_profile["phones"])
        if ok and not untouched:
            result = remark_result(username, before, after, changed=True, verified=False, timings=timings,
                                   error="labels or phones changed during a remark write", stage="readback",
                                   dispatch_attempted=True, extra=extra)
        elif not ok:
            result = remark_result(username, before, after, changed=after != before, verified=False,
                                   timings=timings, error="contact.db readback did not match",
                                   stage="readback", dispatch_attempted=True, extra=extra)
        else:
            result = remark_result(username, before, after, changed=True, verified=True,
                                   timings=timings, extra=extra)
        return result
    except UiStepError as exc:
        result = remark_result(username, before, None, timings=timings, error=exc, stage=exc.stage,
                               dispatch_attempted=bool(extra.pop("dispatch", False)), extra=extra)
        return result
    finally:
        if result is not None:
            result.pop("dispatch", None)
            result["timings"]["totalMs"] = _ms(started)


def remark_capabilities(db, payload: dict) -> dict:
    """What the 设置备注和标签 dialog supports.

    Without ``live`` this returns the limits measured on Weixin 4.1.15.13
    (2026-10-28).  With ``live: true`` and a friend ``username`` it opens the
    dialog, types probe values into the fields WITHOUT saving, reads back what
    the fields accepted, cancels, and proves contact.db is unchanged.
    """
    payload = payload or {}
    caps = {"descSupported": True, "descMaxLen": DESCRIPTION_MAX_UNITS, "descLenUnit": "utf16",
            "multiline": True, "remarkMaxWeight": REMARK_MAX_WEIGHT,
            "remarkWeightRule": "ASCII=1, other UTF-16 unit=2 (16 CJK)",
            "labelsSupported": True, "phonesSupported": True, "phoneCharset": "digits",
            "source": "measured-2026-10-28"}
    if not payload.get("live"):
        return caps
    username = _personal_username(payload)
    row = _friend_row(db, username)
    timings, extra = {}, {}
    started = time.perf_counter()
    unread = _dialog_guard(db, username, bool(payload.get("allowMarkRead", False)))
    if unread:
        return dict(caps, verified=False, stage="unread_guard", unread=unread,
                    error="opening the chat would mark unread messages read")
    before = contact_profile(db, username)
    measured = {}

    def probe(dialog):
        dialog.stage = "probe"
        remark_value = dialog.remark_edit().GetValuePattern()
        original = remark_value.Value
        accepted = 0
        for n in range(REMARK_MAX_WEIGHT - 2, REMARK_MAX_WEIGHT + 4):
            remark_value.SetValue("y" * n)
            time.sleep(0.12)
            if remark_value.Value == "y" * n:
                accepted = n
        remark_value.SetValue(original)
        time.sleep(0.12)
        if remark_value.Value != original:
            raise UiStepError("could not restore the remark field before cancelling", dialog.stage)
        measured["remarkMaxWeight"] = accepted
        desc = dialog.desc_edits()
        measured["descSupported"] = len(desc) == 1
        if len(desc) == 1:
            desc_value = desc[0].GetValuePattern()
            original_desc = desc_value.Value
            desc_value.SetValue("测" * (DESCRIPTION_MAX_UNITS * 2))
            time.sleep(0.3)
            measured["descMaxLen"] = utf16_units(desc_value.Value)
            desc_value.SetValue("第一行\n第二行")
            time.sleep(0.2)
            measured["multiline"] = desc_value.Value == "第一行\n第二行"
            desc_value.SetValue(original_desc)
        measured["labelsSupported"] = len(dialog.find(lambda c: c.ControlTypeName == "ButtonControl"
                                                      and (c.Name or "") == LABEL_BUTTON_NAME)) == 1
        measured["phonesSupported"] = len(dialog.find(lambda c: c.ControlTypeName == "ButtonControl"
                                                      and (c.Name or "") == PHONE_ADD_NAME)) == 1

    try:
        _run_dialog(db, row, timings, extra, probe)
    except UiStepError as exc:
        return dict(caps, verified=False, stage=exc.stage, error=str(exc), cleanup=extra.get("cleanup"),
                    dispatchAttempted=False)
    time.sleep(1.0)
    after = contact_profile(db, username)
    unchanged = (after is not None and before is not None
                 and all(after[k] == before[k] for k in ("remark", "description", "labelIds", "phones")))
    timings["totalMs"] = _ms(started)
    out = dict(caps)
    out.update(measured)
    out.update({"source": "live-probe", "username": username, "verified": unchanged,
                "contactUnchanged": unchanged, "cleanup": extra.get("cleanup"), "timings": timings,
                "dispatchAttempted": False})
    if not unchanged:
        out["error"] = "contact.db changed during a cancelled probe"
        out["stage"] = "readback"
    return out


# ---------------------------------------------------------------- labels

def _label_names(ids, table: dict) -> list:
    return [table.get(i, f"#{i}") for i in ids]


def set_labels(db, payload: dict) -> dict:
    request = validate_labels_payload(payload)
    username = request["username"]
    timings = {}
    started = time.perf_counter()
    row = _friend_row(db, username)
    table = label_table(db)
    profile = contact_profile(db, username)
    if profile["labelIds"] is None:
        return write_result("username", username, None, error="contact labels could not be decoded",
                            stage="labels_decode", timings={"totalMs": _ms(started)},
                            extra={"labelsDecoded": False})
    current_ids = list(profile["labelIds"])
    before = _label_names(current_ids, table)
    touched = frozen_touch(table, request["add"] + request["remove"])
    if touched:
        return write_result("username", username, before, before, timings={"totalMs": _ms(started)},
                            error="refusing to add/remove the user's existing labels", stage="label_guard",
                            extra={"httpStatus": 403, "forbidden": True, "frozenLabels": touched})
    if request["expectedLabels"] is not None and set(request["expectedLabels"]) != set(before):
        return write_result("username", username, before, before, timings={"totalMs": _ms(started)},
                            error="current labels differ from expectedLabels", stage="expected_labels",
                            extra={"conflict": True, "httpStatus": 409})
    wanted_ids, add_ids, remove_ids = plan_labels(current_ids, table, request["add"], request["remove"])
    wanted = _label_names(wanted_ids, table)
    if not add_ids and not remove_ids:
        return write_result("username", username, before, before, changed=False, verified=True,
                            timings={"totalMs": _ms(started)})
    unread = _dialog_guard(db, username, request["allowMarkRead"])
    if unread:
        return write_result("username", username, before, before, timings={"totalMs": _ms(started)},
                            error=f"chat has {unread} unread message(s); opening it would mark them read",
                            stage="unread_guard", extra={"unread": unread})
    extra = {"add": _label_names(add_ids, table), "remove": _label_names(remove_ids, table)}
    result = None

    def edit(dialog):
        dialog.stage = "label_popover"
        popover = dialog.open_labels()
        states = popover.scan_states()
        ticked = {name for name, state in states.items() if state}
        if ticked != set(before):
            raise UiStepError("label picker does not match contact.db labels", "label_prefill")
        for name in extra["add"]:
            popover.toggle(name, 1)
        for name in extra["remove"]:
            popover.toggle(name, 0)
        dialog.stage = "label_verify"
        states = popover.scan_states()
        ticked = {name for name, state in states.items() if state}
        if ticked != set(wanted):
            raise UiStepError("label picker state differs from the wanted labels", dialog.stage)
        dialog.commit()

    try:
        _run_dialog(db, row, timings, extra, edit)
        t0 = time.perf_counter()
        current, ok, _ = poll_until(lambda: contact_profile(db, username),
                                    lambda p: p["labelIds"] is not None
                                    and sorted(p["labelIds"]) == sorted(wanted_ids),
                                    timeout=READBACK_TIMEOUT_S, interval=READBACK_INTERVAL_S)
        timings["readbackMs"] = _ms(t0)
        after = None if current is None or current["labelIds"] is None else _label_names(current["labelIds"], table)
        untouched = (current is not None and current["remark"] == profile["remark"]
                     and current["description"] == profile["description"] and current["phones"] == profile["phones"])
        if not ok or not untouched:
            error = ("label readback did not match" if not ok
                     else "remark/description/phones changed during a label write")
            result = write_result("username", username, before, after, changed=after != before,
                                  timings=timings, error=error, stage="readback",
                                  dispatch_attempted=True, extra=extra)
        else:
            result = write_result("username", username, before, after, changed=True, verified=True,
                                  timings=timings, extra=extra)
        return result
    except UiStepError as exc:
        result = write_result("username", username, before, None, timings=timings, error=exc,
                              stage=exc.stage, dispatch_attempted=bool(extra.pop("dispatch", False)),
                              extra=extra)
        return result
    finally:
        if result is not None:
            result.pop("dispatch", None)
            result["timings"]["totalMs"] = _ms(started)


def create_label(db, payload: dict) -> dict:
    """Create one label (never deletes).

    Weixin 4.1 creates labels from a friend's 设置备注和标签 picker
    (创建新标签"name"); the label exists as soon as it is clicked.  The dialog is
    then cancelled, so ``viaUsername`` (any saved friend) is left unchanged,
    which the readback proves.
    """
    payload = payload or {}
    name = validate_label_name(payload.get("name"))
    if "viaUsername" not in payload:
        raise ValueError("viaUsername is required: labels are created inside a friend's "
                         "设置备注和标签 picker and the friend is left unchanged")
    via = _personal_username(payload, "viaUsername")
    timings = {}
    started = time.perf_counter()
    table = label_table(db)
    existing = [i for i, n in table.items() if n == name]
    if existing:
        return {"name": name, "labelId": existing[0], "created": False, "changed": False, "verified": True,
                "timings": {"totalMs": _ms(started)}}
    row = _friend_row(db, via)
    unread = _dialog_guard(db, via, bool(payload.get("allowMarkRead", False)))
    if unread:
        return {"name": name, "created": False, "changed": False, "verified": False, "stage": "unread_guard",
                "error": "opening the via chat would mark unread messages read", "dispatchAttempted": False,
                "unread": unread, "timings": {"totalMs": _ms(started)}}
    host_before = contact_profile(db, via)
    extra = {"via": via}
    state = {}

    def create(dialog):
        dialog.stage = "label_popover"
        popover = dialog.open_labels()
        popover.search(name)
        if popover.checkboxes(name):
            raise UiStepError("label already listed in the picker", "label_create")
        items = popover.create_items(name)
        if len(items) != 1:
            raise UiStepError(f"expected one 创建新标签 item, found {len(items)}", "label_create")
        dialog.stage = "label_create"
        dialog.dispatch = True
        _post_click(popover.hwnd, items[0])
        t0 = time.perf_counter()
        _, ok, _ = poll_until(lambda: [i for i, n in label_table(db).items() if n == name],
                              lambda ids: len(ids) == 1, timeout=READBACK_TIMEOUT_S,
                              interval=READBACK_INTERVAL_S)
        timings["createReadbackMs"] = _ms(t0)
        state["created"] = ok
        # leave without 完成: the cancelled dialog discards the tick on the host

    try:
        _run_dialog(db, row, timings, extra, create)
    except UiStepError as exc:
        return {"name": name, "created": False, "changed": False, "verified": False, "stage": exc.stage,
                "error": str(exc), "dispatchAttempted": bool(extra.get("dispatch")), **extra,
                "timings": dict(timings, totalMs=_ms(started))}
    ids = [i for i, n in label_table(db).items() if n == name]
    _, host_ok, _ = poll_until(lambda: contact_profile(db, via),
                               lambda p: all(p[k] == host_before[k] for k in
                                             ("remark", "description", "labelIds", "phones")),
                               timeout=3.0, interval=READBACK_INTERVAL_S)
    verified = bool(state.get("created")) and len(ids) == 1 and host_ok
    out = {"name": name, "labelId": ids[0] if len(ids) == 1 else None, "created": len(ids) == 1,
           "changed": len(ids) == 1, "verified": verified, "hostUnchanged": host_ok,
           "dispatchAttempted": True, **extra, "timings": dict(timings, totalMs=_ms(started))}
    if not verified:
        out["stage"] = "readback"
        out["error"] = ("label not found in contact_label after 创建新标签" if not ids
                        else "via contact changed although the dialog was cancelled")
    return out


# ---------------------------------------------------------------- phones

def set_phone(db, payload: dict) -> dict:
    request = validate_phone_payload(payload)
    username = request["username"]
    wanted = request["phones"]
    timings = {}
    started = time.perf_counter()
    row = _friend_row(db, username)
    profile = contact_profile(db, username)
    if profile["phones"] is None:
        return write_result("username", username, None, error="contact phones could not be decoded",
                            stage="phones_decode", timings={"totalMs": _ms(started)})
    before = list(profile["phones"])
    if request["expectedPhones"] is not None and sorted(request["expectedPhones"]) != sorted(before):
        return write_result("username", username, before, before, timings={"totalMs": _ms(started)},
                            error="current phones differ from expectedPhones", stage="expected_phones",
                            extra={"conflict": True, "httpStatus": 409})
    if sorted(wanted) == sorted(before):
        return write_result("username", username, before, before, changed=False, verified=True,
                            timings={"totalMs": _ms(started)})
    unread = _dialog_guard(db, username, request["allowMarkRead"])
    if unread:
        return write_result("username", username, before, before, timings={"totalMs": _ms(started)},
                            error=f"chat has {unread} unread message(s); opening it would mark them read",
                            stage="unread_guard", extra={"unread": unread})
    extra = {}
    result = None

    def edit(dialog):
        dialog.stage = "phone_prefill"
        rows = dialog.phone_rows()
        shown = [edit_.GetValuePattern().Value for _, edit_, _ in rows]
        if sorted(shown) != sorted(before):
            raise UiStepError("dialog phone rows do not match contact.db", dialog.stage)
        dialog.stage = "phone_edit"
        # Fix 2026-10-28 (GW21): deleting a row re-lays out the dialog, so the
        # remaining delete buttons of the first snapshot go stale.  Re-read the
        # rows after every delete and remove one unwanted row at a time.
        for _attempt in range(PHONE_MAX_COUNT * 2 + 2):
            current_rows = dialog.phone_rows()
            unwanted = [(edit_, delete) for _, edit_, delete in current_rows
                        if edit_.GetValuePattern().Value not in wanted]
            if not unwanted:
                break
            count = len(current_rows)
            dialog.click(unwanted[0][1])
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                time.sleep(0.2)
                if len(dialog.phone_rows()) < count:
                    break
            time.sleep(0.2)
        else:
            raise UiStepError("unwanted phone rows remain after repeated deletes", dialog.stage)
        for phone in wanted:
            values = [e.GetValuePattern().Value for _, e, _ in dialog.phone_rows()]
            if phone in values:
                continue
            count = len(values)
            dialog.click(dialog.button(PHONE_ADD_NAME))
            deadline = time.monotonic() + 2.0
            empty = []
            while time.monotonic() < deadline:
                rows = dialog.phone_rows()
                empty = [e for _, e, _ in rows if e.GetValuePattern().Value == ""]
                if len(rows) == count + 1 and len(empty) == 1:
                    break
                time.sleep(0.15)
            if len(empty) != 1:
                raise UiStepError("添加电话 did not add exactly one empty row", dialog.stage)
            value = empty[0].GetValuePattern()
            value.SetValue(phone)
            time.sleep(0.2)
            if value.Value != phone:
                raise UiStepError("phone field did not accept the number", dialog.stage)
        dialog.stage = "phone_verify"
        values = [e.GetValuePattern().Value for _, e, _ in dialog.phone_rows()]
        if sorted(values) != sorted(wanted):
            raise UiStepError("dialog phone rows differ from the wanted list", dialog.stage)
        dialog.commit()

    try:
        _run_dialog(db, row, timings, extra, edit)
        t0 = time.perf_counter()
        current, ok, _ = poll_until(lambda: contact_profile(db, username),
                                    lambda p: p["phones"] is not None and sorted(p["phones"]) == sorted(wanted),
                                    timeout=READBACK_TIMEOUT_S, interval=READBACK_INTERVAL_S)
        timings["readbackMs"] = _ms(t0)
        after = None if current is None else current["phones"]
        untouched = (current is not None and current["remark"] == profile["remark"]
                     and current["description"] == profile["description"]
                     and current["labelIds"] == profile["labelIds"])
        if not ok or not untouched:
            result = write_result("username", username, before, after, changed=after != before, timings=timings,
                                  error=("phone readback did not match" if not ok
                                         else "remark/description/labels changed during a phone write"),
                                  stage="readback", dispatch_attempted=True, extra=extra)
        else:
            # readback order = request order (Weixin stores the rows newest
            # first); the stored order is reported separately
            extra["storedOrder"] = list(after)
            result = write_result("username", username, before, list(wanted), changed=True,
                                  verified=True, timings=timings, extra=extra)
        return result
    except UiStepError as exc:
        result = write_result("username", username, before, None, timings=timings, error=exc,
                              stage=exc.stage, dispatch_attempted=bool(extra.pop("dispatch", False)),
                              extra=extra)
        return result
    finally:
        if result is not None:
            result.pop("dispatch", None)
            result["timings"]["totalMs"] = _ms(started)


# ---------------------------------------------------------------- @-mention send

def group_members(db, group_id: str):
    """(owner, {username: {"room","remark","nick"}}) for one group."""
    conn = db._open(_contact_rel(db))
    try:
        room = conn.execute("SELECT id, owner, ext_buffer FROM chat_room WHERE username=? LIMIT 1",
                            (group_id,)).fetchone()
        if room is None:
            raise ValueError("groupId is not present in the local profile")
        display = room_display_names(room["ext_buffer"])
        members = {}
        for item in conn.execute(
                "SELECT c.username, c.remark, c.nick_name FROM chatroom_member m "
                "JOIN contact c ON c.id=m.member_id WHERE m.room_id=?", (room["id"],)):
            user = str(item["username"])
            members[user] = {"room": display.get(user, ""), "remark": str(item["remark"] or ""),
                             "nick": str(item["nick_name"] or "")}
        return str(room["owner"] or ""), members
    finally:
        conn.close()


def mention_candidates(user: str, members: dict, me: str) -> list:
    """Picker names that identify ``user`` unambiguously among the other members."""
    if user == NOTIFY_ALL:
        return list(NOTIFY_ALL_NAMES)
    info = members.get(user)
    if info is None:
        raise ValueError(f"{user} is not a member of this group")
    if user == me:
        raise ValueError("cannot @ yourself")
    out = []
    for key in ("room", "nick", "remark"):
        name = info.get(key) or ""
        if not name or name in out:
            continue
        clash = any(other != user and name in (o.get("room"), o.get("nick"), o.get("remark"))
                    for other, o in members.items())
        if not clash:
            out.append(name)
    if not out:
        raise ValueError(f"{user} has no unambiguous display name in this group")
    return out


def _message_source_rows(db, group_id: str, after_seq: int, limit: int = 50) -> list:
    """Own text rows in the group after ``after_seq`` with decoded content and source."""
    bw = _bridge()
    write_rel = bw._message_write_shard(db)
    rows = []
    with bw._open_message_shards(db, group_id, {write_rel} if write_rel else None) as (shards, table):
        for _, conn in shards:
            for row in conn.execute(
                    "SELECT local_id, server_id, sort_seq, message_content, source, status, origin_source "
                    f'FROM "{table}" WHERE sort_seq > ? AND local_type=1 AND origin_source=1 '
                    "ORDER BY sort_seq ASC LIMIT ?", (int(after_seq), int(limit))):
                rows.append({"localId": int(row["local_id"] or 0), "serverId": int(row["server_id"] or 0),
                             "sortSeq": int(row["sort_seq"] or 0), "status": int(row["status"] or 0),
                             "content": bw.decode_message_content(row["message_content"], "文本"),
                             "source": _decode_blob(row["source"])})
    return rows


def _decode_blob(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raw = bytes(value)
    if raw.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            import zstandard
            with zstandard.ZstdDecompressor().stream_reader(raw) as reader:
                raw = reader.read(256 * 1024)
        except Exception:
            return ""
    return raw.decode("utf-8", "replace").rstrip("\x00")


ATUSER_RE = re.compile(r"<atuserlist>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</atuserlist>", re.S)


def atuserlist(source: str) -> list:
    match = ATUSER_RE.search(source or "")
    if not match:
        return []
    return [part.strip() for part in match.group(1).split(",") if part.strip()]


def _post_chars(hwnd: int, text: str) -> None:
    import win32con
    import win32gui

    for ch in text:
        code = ord(ch)
        if code > 0xFFFF:  # surrogate pair for WM_CHAR
            code -= 0x10000
            win32gui.PostMessage(hwnd, win32con.WM_CHAR, 0xD800 + (code >> 10), 1)
            win32gui.PostMessage(hwnd, win32con.WM_CHAR, 0xDC00 + (code & 0x3FF), 1)
        else:
            win32gui.PostMessage(hwnd, win32con.WM_CHAR, code, 1)


def _bring_group_into_view(bw, db, driver, window, group_id: str, target: dict, nav: dict,
                           budget: float = SEEK_BUDGET_S) -> None:
    """Scroll the group's cell into view unless the group is already open.

    The verified navigation (bw._open_chat_window_message) then finds it at
    once.  ``nav`` = {"list": None, "state": {}}; restore with
    _restore_session_list.
    """
    current = driver._chat_input(window)
    if current is None or not bw._group_target_matches(bw._chat_input_title(current.Name), target):
        row = read_contact(db, group_id) or {"username": group_id, "flag": 0}
        session_list = nav["list"] = _SessionList(bw, window)
        matches = lambda title: bw._group_target_matches(title, target)  # noqa: E731
        cell = _find_session_cell(db, session_list, group_id, row, matches,
                                  time.monotonic() + budget, nav["state"])
        if cell is None:
            raise UiStepError("group is not present in the Weixin session list", "notInSessionList")
        session_list.settle()


def _restore_session_list(nav: dict, extra: dict) -> None:
    """Fold back what _bring_group_into_view expanded and scroll the list to the top."""
    if nav.get("list") is None:
        return
    try:
        if nav["state"].get("foldToggled"):
            extra["foldRestored"] = nav["list"].toggle_fold(time.monotonic() + 20.0)
        nav["list"].to_top()
    except Exception:
        extra["foldRestored"] = False


def _open_group_verified(bw, db, driver, window, group_id: str, target: dict, nav: dict, bnav: dict,
                         budget: float = SEEK_BUDGET_S) -> bool:
    """Open a group.  Pinned groups go through the bridge's verified fold
    handling (bnav; folded back with _fold_back_verified), others through the
    session-list seek (nav; restored with _restore_session_list)."""
    if target.get("pinned") and hasattr(bw, "_fold_back"):
        return bool(bw._open_chat_window_message(driver, window, target, bnav))
    _bring_group_into_view(bw, db, driver, window, group_id, target, nav, budget=budget)
    return bool(bw._open_chat_window_message(driver, window, target))


def _fold_back_verified(bw, window, driver, nav: dict, bnav: dict, extra: dict) -> bool:
    """Undo what _open_group_verified changed; False when a fold change was not
    verifiably undone (the caller reports foldRestored)."""
    fold = bnav.get("stickyFold")
    if fold:
        bw._fold_back(window, bnav, driver)
        extra["stickyFold"] = dict(fold)
        if fold.get("clicked"):
            extra["foldRestored"] = fold.get("restored") is True
            return extra["foldRestored"]
        return True
    _restore_session_list(nav, extra)
    return not (nav["state"].get("foldToggled") and extra.get("foldRestored") is not True)


def send_text_with_at(db, payload: dict) -> dict:
    """Send one group text that @-mentions members picked in Weixin's member picker.

    Wrong-chat safety: the group is opened only through the bridge's verified
    group navigation, and the input title is re-checked against the exact group
    identity before typing, after every mention and immediately before Enter.
    The input must be empty at the start (a user draft is never overwritten);
    on any failure before Enter the draft we typed is cleared.
    """
    request = validate_at_payload(payload)
    group_id, text, users = request["groupId"], request["text"], request["atUsernames"]
    if not AT_SEND_LIVE_VERIFIED and not request["acceptUnverifiedUi"]:
        return {"groupId": group_id, "verified": False, "dispatched": False, "dispatchAttempted": False,
                "stage": "not_live_verified", "httpStatus": 503,
                "error": "send_text_with_at has not passed a supervised live run; "
                         "pass acceptUnverifiedUi=true for that run"}
    bw = _bridge()
    me = db.get_self_info().get("username")
    owner, members = group_members(db, group_id)
    others = {u for u in members if u != me}
    if NOTIFY_ALL in users and (others or owner != me or len(users) != 1):
        raise ValueError("@所有人 is allowed only in a group you own alone (test path)")
    candidates = {user: mention_candidates(user, members, me) for user in users}
    target = bw.resolve_send_target(db, group_id)
    if not target.get("isGroup"):
        raise ValueError("groupId did not resolve to a group")
    timings = {}
    started = time.perf_counter()
    extra = {"mentions": []}
    stage = "native_preflight"
    dispatched = False
    typed = False
    input_control = None
    window = None
    previous_fg = 0
    result = None
    nav = {"list": None, "state": {}}
    bnav = {}

    def fail(error, stage_, attempted=False):
        return {"groupId": group_id, "verified": False, "dispatched": dispatched,
                "dispatchAttempted": attempted, "stage": stage_, "error": str(error),
                "timings": timings, **extra}

    try:
        import win32gui
        import uiautomation as auto

        previous_fg = int(win32gui.GetForegroundWindow() or 0)
        bw._group_identity_names(target)
        if target.get("identityConflict"):
            raise UiStepError("group identity is ambiguous", "target_identity")
        baseline, _ = bw._latest_sort_sequence(db, group_id)
        stage = "uia_attach"
        driver, window = _attach(bw)
        hwnd = int(window.NativeWindowHandle)
        stage = "navigate"
        t0 = time.perf_counter()
        extra["chatNavigationRequired"] = _open_group_verified(bw, db, driver, window, group_id, target, nav, bnav)
        timings["navigateMs"] = _ms(t0)

        def verify_title(where):
            fresh = driver._chat_input(window)
            if fresh is None or not bw._group_target_matches(bw._chat_input_title(fresh.Name), target):
                raise UiStepError(f"open chat is not the exact group ({where})", "target_verify")
            return fresh

        stage = "target_verify"
        input_control = verify_title("before typing")
        value_reader = input_control.GetValuePattern()
        if value_reader.Value != "":
            raise UiStepError("group input already contains a draft", "existing_draft_guard")
        stage = "focus_input"
        bw._post_window_click(hwnd, input_control)
        time.sleep(0.2)
        expected = ""
        for user in users:
            stage = "mention"
            tops = set(_weixin_top_windows())
            typed = True
            _post_chars(hwnd, "@")
            pickers = _wait_mention_picker(tops, 2.5)
            if len(pickers) != 1:
                extra["inputAfterAt"] = len(value_reader.Value or "")
                raise UiStepError(f"expected one member picker, found {len(pickers)}", stage)
            try:
                proot = auto.ControlFromHandle(pickers[0])
                extra["pickerClass"] = [proot.ClassName, [(c.ControlTypeName, c.ClassName) for c in
                                                          proot.GetChildren()][:5]]
            except Exception:
                pass
            picker = pickers[0]
            names = candidates[user]

            def picker_hits():
                root = auto.ControlFromHandle(picker)
                found = _find_all(root, lambda c: c.ControlTypeName in (
                    "ListItemControl", "ButtonControl", "DataItemControl")
                    and first_line(c.Name) in names, max_depth=12)
                return found

            hits = picker_hits()
            if not hits:
                _post_chars(hwnd, names[0])  # filter the picker by the expected name
                time.sleep(0.8)
                hits = picker_hits()
            if len(hits) != 1:
                try:
                    extra["pickerItems"] = [(c.ControlTypeName, first_line(c.Name)[:20]) for c in _find_all(
                        auto.ControlFromHandle(picker), lambda c: c.ControlTypeName in (
                            "ListItemControl", "ButtonControl", "DataItemControl"), max_depth=12)][:12]
                except Exception:
                    pass
                raise UiStepError(f"member picker shows {len(hits)} exact items for {user}", stage)
            picked = first_line(hits[0].Name)
            _post_click(picker, hits[0])
            time.sleep(0.5)
            if _visible(picker):
                raise UiStepError("member picker stayed open after the pick", stage)
            verify_title("after mention")
            value = value_reader.Value
            options = expected_mention_values(expected, names)
            if value not in options:
                raise UiStepError("input does not hold the picked mention token", stage)
            expected = value
            extra["mentions"].append({"username": user, "pickerName": picked})
        stage = "type_text"
        _post_chars(hwnd, text)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and value_reader.Value != expected + text:
            time.sleep(0.1)
        expected = expected + text
        if value_reader.Value != expected:
            raise UiStepError("input text differs from the expected message", stage)
        stage = "dispatch_verify"
        verify_title("before Enter")
        stage = "dispatch"
        dispatched = True
        bw._post_enter(hwnd)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and value_reader.Value != "":
            time.sleep(0.1)
        if value_reader.Value != "":
            raise UiStepError("Weixin did not consume the prepared text", stage)
        typed = False
        stage = "readback"
        t0 = time.perf_counter()
        want = bw.canonical_text(text)

        def find_row():
            for row in _message_source_rows(db, group_id, baseline):
                content = bw.canonical_text(row["content"])
                listed = atuserlist(row["source"])
                if (content == want or content.endswith(":\n" + want)
                        or (all(user in listed for user in users) and content.endswith(want))):
                    return row
            return None

        row, ok, _ = poll_until(find_row, lambda r: r is not None and r.get("serverId"), timeout=15.0,
                                interval=0.5)
        timings["readbackMs"] = _ms(t0)
        if row is None:
            result = fail("sent message not found in the group readback", stage, True)
            return result
        listed = atuserlist(row["source"])
        missing = [u for u in users if u not in listed]
        result = {"groupId": group_id, "verified": ok and not missing, "dispatched": True,
                  "dispatchAttempted": True, "text": text, "atUserList": listed,
                  "message": {"localId": row["localId"], "serverId": row["serverId"], "sortSeq": row["sortSeq"]},
                  "timings": timings, **extra}
        if missing:
            result.update({"stage": "readback", "error": f"atuserlist lacks {missing}"})
        return result
    except UiStepError as exc:
        result = fail(exc, exc.stage, dispatched)
        return result
    except Exception as exc:
        result = fail(f"{type(exc).__name__}: {exc}", stage, dispatched)
        return result
    finally:
        if typed and not dispatched and input_control is not None:
            try:
                # clear only our own draft, in the still-verified group
                if bw._group_target_matches(bw._chat_input_title(input_control.Name), target):
                    input_control.GetLegacyIAccessiblePattern().SetValue("")
                    extra["draftCleared"] = input_control.GetValuePattern().Value == ""
            except Exception:
                extra["draftCleared"] = False
        if not _fold_back_verified(bw, window, driver, nav, bnav, extra) and result is not None:
            result["foldRestored"] = False
        try:
            extra["foregroundRestored"] = _restore_foreground(previous_fg)
        except Exception:
            pass
        if result is not None:
            result.update({k: v for k, v in extra.items() if k not in result})
            result.setdefault("timings", timings)["totalMs"] = _ms(started)


# ---------------------------------------------------------------- preflight (2026-11-09)
#
# preflight(db, {"op", "target"}) proves that the controls a UI write uses can
# still be located on the running Weixin build, without changing anything:
# no menu item is clicked, nothing is typed into a field, a chat or a group,
# every menu/dialog/window it opens is closed again, and the UI is verified to
# be as found (same chat open, same top-level windows) together with
# contact.db (pins, mutes, labels, the target's profile).  ``changed`` is
# always False; when anything may have changed the result is ok=False with
# stage "unsafe_state".

PREFLIGHT_OPS = ("pin", "mute", "remark", "labels", "phone", "create_label", "send_at", "official_star")
PREFLIGHT_MENU_DEFAULT_TARGET = "filehelper"
# The owner's own official account: the only one official_star ever probes.
PREFLIGHT_OFFICIAL_TARGET = "gh_example00001"
# No "search" depth: only clicking the result closes the global search popover
# (Esc on the main window is forbidden), so a search-only probe cannot clean up.
OFFICIAL_PREFLIGHT_DEPTHS = ("account", "profile", "menu")
PREFLIGHT_SETTLE_S = 1.0          # let a stray contact.db flush land before the after-snapshot
PREFLIGHT_WINDOW_SETTLE_S = 3.5   # closed popups may take a moment to disappear
# Time budget: the op steps stop starting new work after PREFLIGHT_BUDGET_S and
# every session-list seek is capped at PREFLIGHT_SEEK_BUDGET_S (the real ops
# allow 45/75 s).  Cleanup always runs.  Worst case for the whole call is about
# 150 s, so the gateway worker timeout for agentx_preflight must be >= 180 s.
PREFLIGHT_BUDGET_S = 45.0
PREFLIGHT_SEEK_BUDGET_S = 20.0
# A result that proved only part of the route: ok=False, stage "partial", and
# ``scope`` / ``notVerified`` name what was not reached (a self-test records
# it as skip, never pass).
PREFLIGHT_PARTIAL = "partial"
PREFLIGHT_DIALOG_STEPS = {
    "remark": ["remarkDialog", "remarkField", "descriptionField", "doneButton"],
    "labels": ["remarkDialog", "labelPopover", "labelSearchField", "labelPrefill", "doneButton"],
    "create_label": ["remarkDialog", "labelPopover", "labelSearchField", "labelList", "doneButton"],
    "phone": ["remarkDialog", "phoneRows", "addPhoneButton", "doneButton"],
}
PREFLIGHT_OFFICIAL_STEPS = ("accountWindow", "profilePage", "profileMenu")
PREFLIGHT_DETAIL_MAX = 300
PREFLIGHT_AT_BLOCKER = ("the @ member picker only appears after '@' is typed into the group input; "
                        "a preflight never types into a real group")


class _PreflightReport:
    def __init__(self, op: str):
        self.op = op
        self.target = None
        self.checks = []
        self.info = {}
        self.ui_touched = False

    def check(self, name, ok, detail="") -> bool:
        self.checks.append({"name": str(name), "ok": bool(ok),
                            "detail": str(detail)[:PREFLIGHT_DETAIL_MAX]})
        return bool(ok)

    def result(self, stage: str, error=None) -> dict:
        failed = [c["name"] for c in self.checks if not c["ok"]]
        ok = stage == "complete" and not failed
        if stage in ("complete", PREFLIGHT_PARTIAL) and failed:
            stage = failed[0]
        out = {"ok": ok, "op": self.op, "stage": stage, "checks": list(self.checks), "changed": False}
        if self.target is not None:
            out["target"] = self.target
        if error:
            out["error"] = str(error)
        out.update({k: v for k, v in self.info.items() if k not in out})
        out["changed"] = False
        return out


def _preflight_target(op: str, raw):
    """Validated target id for ``op`` or None (each op then uses its safe default)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str):
        raise ValueError("target must be a string id or null")
    if op in ("pin", "mute"):
        # Only the owner's filehelper: a context menu that fails to close must
        # never be left open on someone else's chat.
        target = _chat_id({"chatId": raw})
        if target != PREFLIGHT_MENU_DEFAULT_TARGET:
            raise ValueError(f"{op} preflight probes only {PREFLIGHT_MENU_DEFAULT_TARGET}'s session cell")
        return target
    if op in ("remark", "labels", "phone", "create_label"):
        return _personal_username({"target": raw}, "target")
    if op == "send_at":
        target = _chat_id({"chatId": raw})
        if not target.endswith("@chatroom"):
            raise ValueError("send_at target must be a group id (...@chatroom)")
        return target
    target = raw.strip()
    if target != PREFLIGHT_OFFICIAL_TARGET:
        raise ValueError("official_star preflight probes only the owner's own official account "
                         + PREFLIGHT_OFFICIAL_TARGET)
    return target


def _preflight_snapshot(db, target) -> dict:
    """DB state a UI action could change: pins, mutes, labels, the target's
    profile, and which sessions are visible (opening a chat that has no
    visible session would add or un-hide one)."""
    snap = {"pinned": sorted(pinned_usernames(db)), "muted": mute_snapshot(db), "labels": label_table(db),
            "visibleSessions": sorted(_visible_sessions(db))}
    if target:
        profile = contact_profile(db, target)
        if profile is None:
            snap["target"] = None
        else:
            row = profile["row"]
            snap["target"] = {
                "remark": profile["remark"], "description": profile["description"],
                "labelIds": profile["labelIds"], "phones": profile["phones"],
                "flag": int(row.get("flag") or 0), "verify_flag": int(row.get("verify_flag") or 0),
                "local_type": int(row.get("local_type") or 0),
                "chat_room_notify": int(row.get("chat_room_notify") or 0),
            }
    return snap


def _same_title(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return normalize_title(a) == normalize_title(b)


def _chat_restore_plan(bw, db, title):
    """(username, navigation target) that re-opens the chat titled ``title``.

    Planned before a preflight navigates away; refuses (stage restore_plan)
    unless exactly one visible non-official session shows that title.
    """
    if title is None:
        raise UiStepError("no chat is open; a preflight that opens a chat could not put the view back",
                          "restore_plan")
    wanted = normalize_title(title)
    rows = _contact_titles(db)
    hits = []
    for user in _visible_sessions(db):
        row = rows.get(user)
        if row is None or int(row.get("verify_flag") or 0):
            continue
        if normalize_title(display_title(row)) == wanted:
            hits.append(user)
    if len(hits) != 1:
        raise UiStepError(f"the open chat's title matches {len(hits)} sessions; cannot plan its restore",
                          "restore_plan")
    user = hits[0]
    try:
        target = dict(bw.resolve_send_target(db, user))
    except Exception as exc:
        raise UiStepError(f"the open chat cannot be re-resolved ({type(exc).__name__}: {exc})",
                          "restore_plan") from exc
    if target.get("identityConflict"):
        raise UiStepError("the open chat's group identity is ambiguous", "restore_plan")
    return user, target


class _PreflightFrame:
    """Snapshot of the UI before a preflight and the checks that it is as found after."""

    def __init__(self, bw, db, report: _PreflightReport):
        self.bw, self.db, self.report = bw, db, report
        self.timings, self.extra = {}, {}
        self.driver = self.window = None
        self.hwnd = 0
        self.previous_fg = 0
        self.tops0, self.appex0 = set(), set()
        self.chat0 = None
        self.list0 = None  # visible session-list titles at attach (scroll position proxy)
        self.restore_plan = None
        self.deadline = None
        self.bad = []  # names of failed cleanups (any => unsafe_state)

    def attach(self) -> None:
        import win32gui

        self.previous_fg = int(win32gui.GetForegroundWindow() or 0)
        self.driver, self.window = _attach(self.bw)
        self.deadline = time.monotonic() + PREFLIGHT_BUDGET_S
        self.hwnd = int(self.window.NativeWindowHandle)
        _ESC_FORBIDDEN.add(self.hwnd)
        self.tops0 = set(_weixin_top_windows())
        self.appex0 = set(_appex_windows())
        self.chat0 = self.chat_title()
        self.list0 = self.list_view()

    def chat_title(self):
        control = self.driver._chat_input(self.window)
        return None if control is None else self.bw._chat_input_title(control.Name)

    def list_view(self):
        """First lines of the visible session cells, top to bottom (None if unreadable)."""
        try:
            return tuple(first_line(c.Name or "") for c in _SessionList(self.bw, self.window).visible())
        except Exception:
            return None

    def step(self, name: str) -> None:
        """Refuse to start ``name`` once the preflight's time budget is used up."""
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise UiStepError(f"preflight time budget ({PREFLIGHT_BUDGET_S:.0f}s) used up before {name}",
                              "time_budget")

    def seek_budget(self) -> float:
        """Seconds a session-list seek may take now (never above PREFLIGHT_SEEK_BUDGET_S)."""
        left = PREFLIGHT_SEEK_BUDGET_S if self.deadline is None else self.deadline - time.monotonic()
        return max(1.0, min(PREFLIGHT_SEEK_BUDGET_S, left))

    def reopen(self) -> tuple:
        """Re-open the planned chat: (landed on its title, pinned fold put back or None)."""
        user, target = self.restore_plan
        nav = {"list": None, "state": {}}
        fold = {}
        try:
            if target.get("isGroup"):
                # Cleanup gets its own capped seek, not what is left of the op's budget.
                _bring_group_into_view(self.bw, self.db, self.driver, self.window, user, target, nav,
                                       budget=PREFLIGHT_SEEK_BUDGET_S)
            self.bw._open_chat_window_message(self.driver, self.window, target)
        finally:
            _restore_session_list(nav, fold)
            fold_ok = (fold.get("foldRestored") is True) if nav["state"].get("foldToggled") else None
            if fold_ok is not None:
                self.extra["reopenFoldRestored"] = fold_ok
        return _same_title(self.chat_title(), self.chat0), fold_ok

    def finish(self) -> list:
        """Put the previous chat back, verify windows, restore focus; failed check names."""
        report = self.report
        bad = list(self.bad)
        try:
            try:
                now = self.chat_title()
                # A title match alone is not proof: when the previous chat is
                # another session and the op navigated, re-open it anyway.
                navigated = self.restore_plan is not None and bool(self.extra.get("chatNavigationRequired"))
                if _same_title(now, self.chat0) and not navigated:
                    report.check("sameChatOpen", True, "the chat open before is still open")
                else:
                    restored, detail = False, "the open chat changed and no restore was planned"
                    if self.restore_plan is not None:
                        fold_ok = None
                        try:
                            restored, fold_ok = self.reopen()
                            detail = ("re-opened the chat that was open before" if restored
                                      else "re-open did not land on the previous chat")
                        except Exception as exc:
                            detail = f"re-open failed: {type(exc).__name__}: {exc}"
                            fold_ok = self.extra.get("reopenFoldRestored")
                        if fold_ok is False:
                            report.check("reopenFoldRestored", False,
                                         "pinned-section fold expanded while re-opening was not folded back")
                            bad.append("reopenFoldRestored")
                    if not report.check("chatRestored", restored, detail):
                        bad.append("chatRestored")
            except Exception as exc:
                report.check("sameChatOpen", False, f"{type(exc).__name__}: {exc}")
                bad.append("sameChatOpen")
            if self.list0 is not None:
                # Every list seek starts with to_top(), so a list the owner had
                # scrolled cannot be put back exactly: report it, don't hide it.
                ok = self.list_view() == self.list0
                report.check("sessionListPosition", ok,
                             "session list shows the same cells as before" if ok else
                             "session list shows other cells than before (it was scrolled away from the "
                             "top before the preflight, or a new message reordered it)")
            try:
                deadline = time.monotonic() + PREFLIGHT_WINDOW_SETTLE_S
                while True:
                    tops, appex = set(_weixin_top_windows()), set(_appex_windows())
                    diff = (tops - self.tops0, self.tops0 - tops, appex - self.appex0, self.appex0 - appex)
                    if not any(diff) or time.monotonic() >= deadline:
                        break
                    time.sleep(0.2)
                ok = not any(diff)
                detail = ("no window opened or closed" if ok else
                          "Weixin windows new {} / gone {}, browser windows new {} / gone {}".format(
                              *(len(d) for d in diff)))
                if not report.check("windowsAsFound", ok, detail):
                    bad.append("windowsAsFound")
            except Exception as exc:
                report.check("windowsAsFound", False, f"{type(exc).__name__}: {exc}")
                bad.append("windowsAsFound")
        finally:
            _ESC_FORBIDDEN.discard(self.hwnd)
            try:
                report.info["foregroundRestored"] = _restore_foreground(self.previous_fg)
            except Exception:
                report.info["foregroundRestored"] = False
        return bad


def _run_preflight(db, report: _PreflightReport, body, *, target=None, opens_chat=None, after_checks=None):
    """Snapshot, attach, ``body(frame)``, then prove the UI and contact.db are as found.

    ``opens_chat(title)``: True when the open chat's title is the one ``body``
    navigates to.  A title is not an identity: whenever ``opens_chat`` is
    given, the open chat is resolved to exactly one visible session first
    (else stage restore_plan, nothing touched).  Only when that session is
    ``target`` itself is no restore needed; a title match on another session
    is refused (restore_plan); otherwise the restore is planned and finish()
    re-opens it.  ``body`` may return a stage name.
    """
    bw = _bridge()
    started = time.perf_counter()
    before = _preflight_snapshot(db, target)
    frame = _PreflightFrame(bw, db, report)
    report.info["timings"] = frame.timings
    report.info["details"] = frame.extra
    stage, error, attached, bad = "complete", None, False, []
    try:
        report.ui_touched = True
        frame.attach()
        attached = True
        report.check("uiaAttach", True, "Weixin main window attached")
        if opens_chat is not None:
            plan = _chat_restore_plan(bw, db, frame.chat0)
            looks_open = opens_chat(frame.chat0)
            if looks_open and plan[0] == target:
                report.check("targetAlreadyOpen", True, "the open chat is the target's own session")
            elif looks_open:
                # Same title, other session: the bridge's title check could
                # skip navigation and the op would act on the wrong chat.
                raise UiStepError("the open chat shows the target's title but is another session",
                                  "restore_plan")
            else:
                frame.restore_plan = plan
                report.check("restorePlan", True, "the chat open now can be re-opened afterwards")
        returned = body(frame)
        if returned:
            stage = returned
    except UiStepError as exc:
        stage, error = exc.stage, str(exc)
        report.check(exc.stage, False, error)
    except Exception as exc:
        stage, error = "ui", f"{type(exc).__name__}: {exc}"
        report.check("ui", False, error)
    finally:
        if attached:
            bad = frame.finish()
        else:
            _ESC_FORBIDDEN.discard(frame.hwnd)
            bad = list(frame.bad)
    if attached and PREFLIGHT_SETTLE_S:
        time.sleep(PREFLIGHT_SETTLE_S)
    try:
        after = _preflight_snapshot(db, target)
        diff = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    except Exception as exc:
        diff = [f"after-snapshot failed ({type(exc).__name__})"]
    if not report.check("dbUnchanged", not diff,
                        "contact.db pins/mutes/labels/target unchanged" if not diff
                        else "changed: " + ", ".join(diff)):
        bad.append("dbUnchanged")
    if after_checks is not None:
        bad.extend(after_checks())
    if frame.extra.get("dispatched"):
        bad.append("dispatched")  # defensive: no preflight path ever dispatches
    if bad:
        first = f"; first failure: {error}" if error else ""
        stage, error = "unsafe_state", "UI or contact.db not as found after the preflight: " + ", ".join(bad) + first
    frame.timings["totalMs"] = _ms(started)
    return report.result(stage, error=error)


# -- pin / mute: session-cell context menu

def _preflight_menu(db, op: str, target, report: _PreflightReport) -> dict:
    chat_id = target or PREFLIGHT_MENU_DEFAULT_TARGET
    report.target = chat_id
    row = read_contact(db, chat_id)
    if row is None:
        return report.result("resolve", error="target is not present in contact.db")
    if int(row.get("verify_flag") or 0):
        return report.result("official_account",
                             error="official accounts have no session cell; use op official_star")
    absent = session_absence(db, chat_id)
    if absent:
        report.info["notInSessionList"] = True
        return report.result("notInSessionList", error=absent)
    if op == "pin":
        current = bool(int(row.get("flag") or 0) & PIN_FLAG)
        item = pin_menu_names(not current)[0]
        choose = lambda names: choose_pin_menu_item(names, not current)  # noqa: E731
    else:
        current = is_muted(row)
        item = mute_menu_names(not current)[0]
        choose = lambda names: choose_mute_menu_item(names, not current)  # noqa: E731
    state = "pinned" if op == "pin" else "muted"
    report.check("dbState", True, f"{state}={current}; the menu must offer {item!r} and not its opposite")

    target_pinned = bool(int(row.get("flag") or 0) & PIN_FLAG)

    def body(frame):
        extra = frame.extra
        # Pinned targets may expand and re-fold "N个置顶", which in Weixin 4.2 closes
        # an open folded chat. Plan a best-effort restore so finish() can put it back.
        if target_pinned and frame.restore_plan is None and frame.chat0 is not None:
            try:
                frame.restore_plan = _chat_restore_plan(frame.bw, db, frame.chat0)
            except UiStepError:
                pass
        try:
            _menu_write(db, chat_id, row, choose=choose, item_name=item, readback_ok=lambda r: False,
                        side_effects=lambda: [], timings=frame.timings, extra=extra, probe_only=True,
                        seek_budget=frame.seek_budget())
            report.check("sessionCell", True, f"cell {extra.get('cellTitle')!r} located")
            report.check("menuItem", True, f"{item!r} offered and its opposite absent: consistent with contact.db "
                                           "(not clicked)")
        finally:
            if "menuItems" in extra:
                report.check("contextMenu", True, " | ".join(extra["menuItems"]))
                if not report.check("menuClosed", extra.get("menuClosed") is True,
                                    "context menu closed without clicking an item"):
                    frame.bad.append("menuClosed")
            if extra.get("leftoverMenus"):
                frame.bad.append("leftoverMenus")
                report.check("noLeftoverMenus", False, f"{extra['leftoverMenus']} context menu(s) still open")
            if extra.get("foldToggled"):
                if not report.check("foldRestored", extra.get("foldRestored") is True,
                                    "pinned-section fold toggled back"):
                    frame.bad.append("foldRestored")

    return _run_preflight(db, report, body, target=chat_id)


# -- remark / labels / phone / create_label: 设置备注和标签 dialog

def _probe_remark(dialog, row, profile, table, report) -> None:
    shown = dialog.remark_edit().GetValuePattern().Value
    report.check("remarkField", True, "修改备注名 located (nothing typed)")
    ok = dialog_remark_matches(shown, row)
    report.check("remarkPrefill", ok, "prefill matches contact.db" if ok
                 else "prefill differs" + mismatch_hint(shown, row.get("remark")))
    descs = dialog.desc_edits()
    report.check("descriptionField", len(descs) == 1, f"{len(descs)} 修改描述 field(s)")
    if len(descs) == 1:
        shown = descs[0].GetValuePattern().Value
        stored = str(row.get("description") or "")
        ok = description_prefill_matches(shown, stored)
        report.check("descriptionPrefill", ok, "prefill matches contact.db" if ok
                     else "prefill differs" + mismatch_hint(shown, stored))


def _probe_labels(dialog, row, profile, table, report) -> None:
    popover = dialog.open_labels()
    report.check("labelPopover", True, "修改标签 opened the label picker")
    edits = popover.search_edits()
    report.check("labelSearchField", len(edits) == 1, f"{len(edits)} 搜索 field(s) (nothing typed)")
    if profile is None or profile["labelIds"] is None:
        report.check("labelPrefill", False, "contact labels could not be decoded")
        return
    states = popover.scan_states()
    ticked = {name for name, state in states.items() if state}
    wanted = set(_label_names(profile["labelIds"], table))
    report.check("labelPrefill", ticked == wanted,
                 f"{len(ticked)} label(s) ticked in the picker, {len(wanted)} in contact.db")


def _probe_create_label(dialog, row, profile, table, report) -> None:
    popover = dialog.open_labels()
    report.check("labelPopover", True, "修改标签 opened the label picker")
    edits = popover.search_edits()
    report.check("labelSearchField", len(edits) == 1, f"{len(edits)} 搜索 field(s) (nothing typed)")
    report.check("labelList", popover._list() is not None, "label list located")
    report.info["notVerified"] = ['创建新标签"<name>" appears only after a name is typed; not typed']


def _probe_phone(dialog, row, profile, table, report) -> None:
    rows = dialog.phone_rows()
    shown = sorted(edit.GetValuePattern().Value for _, edit, _ in rows)
    stored = None if profile is None else profile["phones"]
    report.check("phonePrefill", stored is not None and shown == sorted(stored),
                 f"{len(rows)} phone row(s) in the dialog, "
                 f"{'undecodable' if stored is None else len(stored)} in contact.db")
    adds = dialog.find(lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == PHONE_ADD_NAME)
    full = stored is not None and len(stored) >= PHONE_MAX_COUNT
    report.check("addPhoneButton", len(adds) == 1 or (full and not adds),
                 f"{len(adds)} 添加电话 button(s) (not clicked)")


_PREFLIGHT_DIALOG_PROBES = {"remark": _probe_remark, "labels": _probe_labels,
                            "create_label": _probe_create_label, "phone": _probe_phone}


def _preflight_profile(db, op: str, target, report: _PreflightReport) -> dict:
    """With a target: open its 设置备注和标签 dialog, locate the op's controls, 取消.

    Without one: walk the same entry points (chat -> 聊天信息 -> avatar ->
    profile card -> 更多 button) on the owner's own profile, then close; that
    proves only part of the route, so it ends ok=False, stage "partial" with
    ``scope``/``notVerified``.  Either route needs the chat's own visible
    session (else notInSessionList, nothing touched).
    """
    bw = _bridge()
    self_route = target is None
    if self_route:
        user = str((db.get_self_info() or {}).get("username") or "").strip()
        if not user:
            return report.result("resolve", error="the owner's own wxid is unavailable")
        report.target = user
        report.info["route"] = "ownProfile"
        row = read_contact(db, user)
        if row is None:
            return report.result("resolve", error="the owner's own contact row is missing")
    else:
        user = target
        report.target = user
        report.info["route"] = "remarkDialog"
        try:
            row = _friend_row(db, user)
        except ValueError as exc:
            return report.result("validation", error=str(exc))
    # Opening a chat with no visible session (search) would add or un-hide
    # its session cell: refuse before the UI.  The owner rarely has a chat
    # with themself, so the null-target route usually stops here.
    absent = session_absence(db, user)
    if absent:
        report.info["notInSessionList"] = True
        return report.result("notInSessionList", error=absent)
    unread = _dialog_guard(db, user, False)
    if unread:
        report.info["unread"] = unread
        return report.result("unread_guard",
                             error=f"chat has {unread} unread message(s); opening it would mark them read")
    try:
        nav_target = bw.resolve_send_target(db, user, allow_id_search=True)
    except Exception as exc:
        return report.result("resolve", error=f"{type(exc).__name__}: {exc}")
    expected = normalize_title(nav_target.get("expectedName") or "")
    profile_before = contact_profile(db, user)
    table = label_table(db)

    def body(frame):
        dialog = _ProfileDialog(bw, db, row, frame.timings, frame.extra)
        dialog.keep_foreign_panel = True
        try:
            card = dialog.open_profile_card()
            report.check("profileCard", True, "profile card opened and its 微信号 matches the contact")
            if self_route:
                more = dialog.more_buttons(card)
                # 2026-11-09 live (4.2.0.9): the owner's own card has no 更多
                # button (no remark for yourself), so its count is reported
                # as information only, never as a failed check.
                report.info["profileMoreButtons"] = len(more)
                # Entry points only: the dialog, where a new build usually
                # breaks, was never opened.  Never reported as a pass.
                report.info["scope"] = "entryPoints"
                report.info["notVerified"] = list(PREFLIGHT_DIALOG_STEPS[op])
                return PREFLIGHT_PARTIAL
            frame.step("remarkDialog")
            dialog.open_dialog()
            report.check("remarkDialog", True, "设置备注和标签 dialog opened")
            frame.step("dialogProbe")
            _PREFLIGHT_DIALOG_PROBES[op](dialog, row, profile_before, table, report)
            done = dialog.find(lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == DIALOG_DONE)
            report.check("doneButton", len(done) == 1, f"{len(done)} 完成 button(s) (not clicked)")
            cancel = dialog.find(lambda c: c.ControlTypeName == "ButtonControl"
                                 and (c.Name or "") == DIALOG_CANCEL
                                 and (c.ClassName or "") == "mmui::XOutlineButton", depth=10)
            report.check("cancelButton", len(cancel) == 1, f"{len(cancel)} 取消 button(s)")
            return None
        finally:
            cleanup = dialog.close()
            frame.extra["cleanup"] = cleanup
            failed = [k for k in ("dialogClosed", "menuClosed", "profileClosed", "panelClosed")
                      if cleanup.get(k) is False]
            if cleanup.get("error"):
                failed.append("error")
            if not report.check("dialogCancelled", not failed,
                                "dialog cancelled, profile card and panel closed" if not failed
                                else "not closed: " + ", ".join(failed)):
                frame.bad.append("dialogCancelled")

    return _run_preflight(db, report, body, target=user,
                          opens_chat=lambda title: title is not None and normalize_title(title) == expected)


# -- send_at: group input (the @ picker itself needs a typed "@")

def _preflight_send_at(db, op: str, target, report: _PreflightReport) -> dict:
    if target is None:
        report.check("mentionPicker", False, PREFLIGHT_AT_BLOCKER + "; no group given, nothing opened")
        return report.result("requires_typing", error=PREFLIGHT_AT_BLOCKER)
    bw = _bridge()
    report.target = target
    try:
        nav_target = bw.resolve_send_target(db, target)
        if not nav_target.get("isGroup"):
            raise ValueError("target did not resolve to a group")
        bw._group_identity_names(nav_target)
    except Exception as exc:
        return report.result("target_identity", error=f"{type(exc).__name__}: {exc}")
    if nav_target.get("identityConflict"):
        return report.result("target_identity", error="group identity is ambiguous")
    absent = session_absence(db, target)
    if absent:
        report.info["notInSessionList"] = True
        return report.result("notInSessionList", error=absent)
    unread = _dialog_guard(db, target, False)
    if unread:
        report.info["unread"] = unread
        return report.result("unread_guard",
                             error=f"group has {unread} unread message(s); opening it would mark them read")
    try:
        baseline, _ = bw._latest_sort_sequence(db, target)
    except Exception as exc:
        return report.result("readback_baseline", error=f"{type(exc).__name__}: {exc}")

    def matches(title):
        return title is not None and bw._group_target_matches(title, nav_target)

    def body(frame):
        nav = {"list": None, "state": {}}
        bnav = {}
        try:
            frame.step("openGroup")
            frame.extra["chatNavigationRequired"] = _open_group_verified(
                bw, db, frame.driver, frame.window, target, nav_target, nav, bnav, budget=frame.seek_budget())
            # Verify while the group is still open: on Weixin 4.2.0.9 folding
            # the pinned section back closes a folded chat (live 2026-11-09),
            # so the fold is restored only after the checks, like the real op.
            control = frame.driver._chat_input(frame.window)
            if control is None or not matches(bw._chat_input_title(control.Name)):
                raise UiStepError("open chat is not the exact group", "target_verify")
            report.check("groupInput", True, "group input located and its title is the exact group")
            draft = control.GetValuePattern().Value
            report.check("draftEmpty", draft == "", "input is empty" if draft == ""
                         else "input holds a draft (the real op refuses; left untouched)")
            pickers = _mention_pickers()
            report.check("mentionPicker", False,
                         f"{PREFLIGHT_AT_BLOCKER}; {len(pickers)} picker(s) visible now")
            return "requires_typing"
        finally:
            if not _fold_back_verified(bw, frame.window, frame.driver, nav, bnav, frame.extra):
                frame.bad.append("foldRestored")

    def after():
        try:
            rows = _message_source_rows(db, target, baseline)
        except Exception as exc:
            report.check("noOwnMessage", False, f"own-message readback failed: {type(exc).__name__}")
            return ["noOwnMessage"]
        ok = not rows
        report.check("noOwnMessage", ok, "no own message in the group since the preflight began" if ok
                     else f"{len(rows)} own message(s) appeared in the group")
        return [] if ok else ["noOwnMessage"]

    return _run_preflight(db, report, body, target=target, opens_chat=matches, after_checks=after)


# -- official_star: search -> account window -> profile page -> ··· menu (no item)

def _preflight_official(db, op: str, target, payload: dict, report: _PreflightReport) -> dict:
    chat_id = target or PREFLIGHT_OFFICIAL_TARGET
    report.target = chat_id
    depth = str(payload.get("depth") or "menu")
    if depth not in OFFICIAL_PREFLIGHT_DEPTHS:
        return report.result("validation", error="depth must be one of " + ", ".join(OFFICIAL_PREFLIGHT_DEPTHS))
    report.info["depth"] = depth
    report.info["route"] = "officialProfile"
    row = read_contact(db, chat_id)
    if row is None or not int(row.get("verify_flag") or 0):
        return report.result("resolve", error="target is not an official account in contact.db")
    try:
        name = official_search_name(db, row)
    except UiStepError as exc:
        return report.result(exc.stage, error=str(exc))
    starred = bool(int(row.get("flag") or 0) & PIN_FLAG)
    want = official_menu_names(not starred)[0]
    report.check("dbState", True, f"starred={starred}; the menu must offer {want!r} and not its opposite")
    unread = _dialog_guard(db, chat_id, False)
    if unread:
        report.info["unread"] = unread
        return report.result("unread_guard",
                             error=f"account has {unread} unread message(s); opening it would mark them read")
    bw = _bridge()

    def partial(reached):
        steps = PREFLIGHT_OFFICIAL_STEPS
        report.info["scope"] = "depth:" + depth
        report.info["notVerified"] = list(steps[steps.index(reached) + 1:]) + ["menuItem"]
        return PREFLIGHT_PARTIAL

    def body(frame):
        profile = _OfficialProfile(bw, row, name, frame.timings, frame.extra)
        try:
            item = profile.find_account_item()
            report.check("searchResult", True, "exact result in the 公众号/服务号 search section")
            # Clicking the result is what closes the search popover: never stop before it.
            brand = profile.open_account(item)
            report.check("accountWindow", True, "account window shows the name and 公众号主页")
            if depth == "account":
                return partial("accountWindow")
            frame.step("profilePage")
            profile.open_profile(brand)
            report.check("profilePage", True, "profile page loaded and shows the account name")
            if depth == "profile":
                return partial("profilePage")
            frame.step("profileMenu")
            items = profile.open_menu()
            choose_official_menu_item([i.Name or "" for i in items], not starred)
            report.check("menuItem", True, f"{want!r} offered and its opposite absent: consistent with contact.db "
                                           "(no item invoked)")
            return None
        finally:
            cleanup = profile.close()
            frame.extra["cleanup"] = cleanup
            left = list(cleanup.get("leftOpen") or [])
            if cleanup.get("menuClosed") is False and "profileMenu" not in left:
                left.append("profileMenu")
            if not report.check("closedEverything", not left, "menu, tab, account window and search closed"
                                if not left else "left open: " + ", ".join(left)):
                frame.bad.append("closedEverything")

    return _run_preflight(db, report, body, target=chat_id)


def preflight(db, payload: dict) -> dict:
    """Bridge op ``agentx_preflight``: prove one UI write's controls can be located.

    Returns {"ok", "op", "stage", "checks": [{"name", "ok", "detail"}],
    "changed": False} plus target/timings/details.  Never clicks a menu item,
    never types into a field, chat or group, closes everything it opened and
    reports stage "unsafe_state" when the UI or contact.db is not as found.
    Targets: pin/mute only filehelper (null = filehelper);
    remark/labels/phone/create_label a saved friend with a visible session
    (null: entry points on the owner's own profile card only -> "partial");
    send_at a group (always ends in "requires_typing"); official_star only
    gh_example00001 (``depth`` account|profile -> "partial", menu = full,
    the default).  Bounded by PREFLIGHT_BUDGET_S (+ cleanup); call it with
    a worker timeout of at least 180 s.
    """
    payload = payload if isinstance(payload, dict) else {}
    op = str(payload.get("op") or "")
    report = _PreflightReport(op)
    if op not in PREFLIGHT_OPS:
        return report.result("validation", error="op must be one of " + ", ".join(PREFLIGHT_OPS))
    try:
        target = _preflight_target(op, payload.get("target"))
    except ValueError as exc:
        return report.result("validation", error=str(exc))
    try:
        if op in ("pin", "mute"):
            return _preflight_menu(db, op, target, report)
        if op in _PREFLIGHT_DIALOG_PROBES:
            return _preflight_profile(db, op, target, report)
        if op == "send_at":
            return _preflight_send_at(db, op, target, report)
        return _preflight_official(db, op, target, payload, report)
    except Exception as exc:
        # _run_preflight handles everything after the UI is touched; this is a
        # DB/resolve error before it, unless a frame was already started.
        stage = "unsafe_state" if report.ui_touched else "preflight_error"
        return report.result(stage, error=f"{type(exc).__name__}: {exc}")
