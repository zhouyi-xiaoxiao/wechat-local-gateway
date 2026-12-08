"""Pure-logic tests for agentx_ui (menu matching, readback polling, result shapes).

Run in a staging copy with WECHAT_GATEWAY_HOME pointing at a temp directory.
No test touches the Weixin UI: every UI helper is replaced by a fake.
"""

import importlib.util
import os
import pathlib
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parent
TARGET = ROOT.parent / "agentx_ui.py"
SPEC = importlib.util.spec_from_file_location("agentx_ui_under_test", TARGET)
ax = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ax)

PIN = "置顶"
UNPIN = "取消置顶"
CONTEXT_MENU = [PIN, "标为已读", "消息免打扰",
                "独立窗口显示", "不显示", "删除"]


class FakeDB:
    """Mimics the wechatauto WeChatDB surface agentx_ui uses."""

    def __init__(self, directory):
        self.dir = pathlib.Path(directory)
        self.contact = self.dir / "contact.db"
        self.session = self.dir / "session.db"
        self._db_files = [("contact\\contact.db", str(self.contact), None),
                          ("session\\session.db", str(self.session), None)]
        self.unkeyed = []
        conn = sqlite3.connect(self.contact)
        conn.execute("CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, alias TEXT, flag INTEGER, "
                     "remark TEXT, nick_name TEXT, description TEXT, local_type INTEGER, "
                     "chat_room_notify INTEGER DEFAULT 0, extra_buffer BLOB, verify_flag INTEGER DEFAULT 0)")
        conn.execute("CREATE TABLE contact_label (label_id_ INTEGER, label_name_ TEXT, sort_order_ INTEGER)")
        conn.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT, ext_buffer BLOB)")
        conn.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")
        for label_id, name in sorted(ax.FROZEN_LABELS.items()):
            conn.execute("INSERT INTO contact_label VALUES(?,?,?)", (label_id, name, label_id - 1))
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.session)
        conn.execute("CREATE TABLE SessionTable (username TEXT, unread_count INTEGER, is_hidden INTEGER, "
                     "sort_timestamp INTEGER DEFAULT 0)")
        conn.commit()
        conn.close()
        self.opens = 0

    def add(self, username, *, alias="", flag=3, remark="", nick="", desc="", local_type=1,
            session=True, unread=0, hidden=0, notify=0, extra=b"", ts=0, verify=0, contact=True):
        conn = sqlite3.connect(self.contact)
        if contact:
            conn.execute("INSERT INTO contact(username, alias, flag, remark, nick_name, description, local_type, "
                         "chat_room_notify, extra_buffer, verify_flag) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (username, alias, flag, remark, nick, desc, local_type, notify, extra, verify))
        conn.commit()
        conn.close()
        if session:
            conn = sqlite3.connect(self.session)
            conn.execute("INSERT INTO SessionTable VALUES(?,?,?,?)", (username, unread, hidden, ts))
            conn.commit()
            conn.close()

    def add_label(self, label_id, name):
        conn = sqlite3.connect(self.contact)
        conn.execute("INSERT INTO contact_label VALUES(?,?,?)", (label_id, name, label_id))
        conn.commit()
        conn.close()

    def add_room(self, username, owner, members):
        conn = sqlite3.connect(self.contact)
        cur = conn.execute("INSERT INTO chat_room(username, owner, ext_buffer) VALUES(?,?,?)",
                           (username, owner, b""))
        room_id = cur.lastrowid
        for member in members:
            row = conn.execute("SELECT id FROM contact WHERE username=?", (member,)).fetchone()
            conn.execute("INSERT INTO chatroom_member VALUES(?,?)", (room_id, row[0]))
        conn.commit()
        conn.close()

    def set(self, username, **cols):
        conn = sqlite3.connect(self.contact)
        for key, value in cols.items():
            conn.execute(f"UPDATE contact SET {key}=? WHERE username=?", (value, username))
        conn.commit()
        conn.close()

    def _open(self, rel):
        self.opens += 1
        path = self.contact if rel.endswith("contact.db") else self.session
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def fake_win32gui():
    module = types.ModuleType("win32gui")
    module.GetForegroundWindow = lambda: 4242
    module.IsWindow = lambda hwnd: True
    return module


class MenuMatchingTests(unittest.TestCase):
    def test_pin_and_unpin_pick_only_the_exact_item(self):
        self.assertEqual(ax.choose_pin_menu_item(CONTEXT_MENU, True), 0)
        unpin_menu = [UNPIN] + CONTEXT_MENU[1:]
        self.assertEqual(ax.choose_pin_menu_item(unpin_menu, False), 0)

    def test_opposite_item_means_state_mismatch(self):
        with self.assertRaises(ax.UiStepError) as ctx:
            ax.choose_pin_menu_item([UNPIN] + CONTEXT_MENU[1:], True)
        self.assertEqual(ctx.exception.stage, "menu_state")
        with self.assertRaises(ax.UiStepError):
            ax.choose_pin_menu_item(CONTEXT_MENU, False)

    def test_near_misses_and_duplicates_are_refused(self):
        for names in ([PIN + "聊天", "删除"], [" " + PIN], [PIN + " "],
                      ["删除", "不显示"], [PIN, PIN], [], [None]):
            with self.assertRaises(ax.UiStepError, msg=repr(names)):
                ax.choose_pin_menu_item(names, True)

    def test_dangerous_items_are_never_selected(self):
        for wanted in (True, False):
            names = list(CONTEXT_MENU) if wanted else [UNPIN] + CONTEXT_MENU[1:]
            index = ax.choose_pin_menu_item(names, wanted)
            self.assertIn(names[index], (PIN, UNPIN))

    def test_choose_exact_for_remark_dialog_item(self):
        names = ["设置备注和标签", "设置朋友权限",
                 "加入黑名单", "删除联系人"]
        self.assertEqual(ax.choose_exact(names, ax.MENU_REMARK_DIALOG, "dialog_open"), 0)
        with self.assertRaises(ax.UiStepError):
            ax.choose_exact(names[1:], ax.MENU_REMARK_DIALOG, "dialog_open")

    def test_step_notches_keeps_overlap(self):
        self.assertEqual(ax.step_notches(0), 1)
        self.assertEqual(ax.step_notches(3), 1)
        self.assertEqual(ax.step_notches(9), 6)
        self.assertEqual(ax.step_notches(40), 6)


class PollingTests(unittest.TestCase):
    def test_poll_until_success_and_elapsed(self):
        clock = FakeClock()
        values = iter([1, 2, 3])
        value, ok, elapsed = ax.poll_until(lambda: next(values), lambda v: v == 3, timeout=10,
                                           interval=0.5, sleep=clock.sleep, clock=clock)
        self.assertEqual((value, ok, elapsed), (3, True, 1000))

    def test_poll_until_timeout_returns_last_value(self):
        clock = FakeClock()
        value, ok, elapsed = ax.poll_until(lambda: 7, lambda v: False, timeout=2, interval=0.5,
                                           sleep=clock.sleep, clock=clock)
        self.assertEqual((value, ok), (7, False))
        self.assertGreaterEqual(elapsed, 2000)

    def test_poll_until_retries_read_errors(self):
        clock = FakeClock()
        calls = {"n": 0}

        def read():
            calls["n"] += 1
            if calls["n"] < 3:
                raise sqlite3.DatabaseError("merge race")
            return "ok"

        value, ok, _ = ax.poll_until(read, lambda v: v == "ok", timeout=5, interval=0.1,
                                     sleep=clock.sleep, clock=clock)
        self.assertTrue(ok)
        self.assertEqual(calls["n"], 3)


class ValidationTests(unittest.TestCase):
    def test_pin_payload(self):
        self.assertEqual(ax.validate_pin_payload({"chatId": "filehelper", "pinned": True}),
                         ("filehelper", True))
        for bad in ({"chatId": "", "pinned": True}, {"chatId": "a b", "pinned": True},
                    {"chatId": "x", "pinned": "true"}, {"chatId": "x"}, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ax.validate_pin_payload(bad)

    def test_remark_payload(self):
        ok = ax.validate_remark_payload({"username": "wxid_a", "remark": "A B", "description": "x\ny"})
        self.assertEqual((ok["remark"], ok["description"]), ("A B", "x\ny"))
        for bad in ({"username": "1@chatroom", "remark": "x"}, {"username": "gh_1", "remark": "x"},
                    {"username": "filehelper", "remark": "x"}, {"username": "wxid_a"},
                    {"username": "wxid_a", "remark": " x"}, {"username": "wxid_a", "remark": "a\nb"},
                    {"username": "wxid_a", "remark": "a\x07"}, {"username": "wxid_a", "remark": 5},
                    {"username": "wxid_a", "remark": "x" * (ax.REMARK_MAX_CHARS + 1)},
                    {"username": "wxid_a", "remark": "x", "description": "\x00"},
                    {"username": "wxid_a", "remark": "x", "expectedRemark": 3}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ax.validate_remark_payload(bad)

    def test_profile_must_show_searched_wechat_id(self):
        self.assertTrue(ax.profile_shows_search_id("anything", {"query": "Alpha"}))
        target = {"query": "feixiang-3", "verifyProfileId": "feixiang-3", "idSearch": True}
        self.assertTrue(ax.profile_shows_search_id(" feixiang-3 ", target))
        self.assertFalse(ax.profile_shows_search_id("feixiang-33", target))
        self.assertFalse(ax.profile_shows_search_id("", target))
        self.assertFalse(ax.profile_shows_search_id(None, target))
        row = {"username": "feixiang-3", "alias": "", "remark": "", "nick_name": "Halo"}
        self.assertTrue(ax.profile_identity_ok("feixiang-3", row))
        self.assertFalse(ax.profile_identity_ok("wxid_other", row))

    def test_profile_identity_and_dialog_prefill(self):
        row = {"username": "wxid_a", "alias": "liang", "remark": "R", "nick_name": "N"}
        self.assertTrue(ax.profile_identity_ok("liang", row))
        self.assertTrue(ax.profile_identity_ok("wxid_a", row))
        self.assertFalse(ax.profile_identity_ok("other", row))
        self.assertFalse(ax.profile_identity_ok(None, row))
        self.assertFalse(ax.profile_identity_ok("", {"username": "wxid_a", "alias": ""}))
        self.assertTrue(ax.dialog_remark_matches("R", row))
        self.assertFalse(ax.dialog_remark_matches("N", row))
        unset = dict(row, remark="")
        self.assertTrue(ax.dialog_remark_matches("", unset))
        self.assertTrue(ax.dialog_remark_matches("N", unset))
        self.assertFalse(ax.dialog_remark_matches("X", unset))
        # 2026-10-30: the dialog shows a stored trailing-space remark trimmed
        spaced = dict(row, remark="测试员 abc ")
        self.assertTrue(ax.dialog_remark_matches("测试员 abc", spaced))
        self.assertFalse(ax.dialog_remark_matches("测试员 abcx", spaced))
        self.assertEqual(ax.field_norm("a\r\nb "), "a\nb")
        self.assertNotEqual(ax.field_norm("a\nb"), ax.field_norm("a b"))
        self.assertEqual(ax.mismatch_hint("abcX", "abcY"), " (shown 4 chars, stored 4, first difference at 3)")
        # a phone-set remark longer than the dialog limit shows truncated (33 stored, 32 shown)
        long_r = dict(row, remark="陈四（City math） phd abc 数学 siam")
        self.assertTrue(ax.dialog_remark_matches(long_r["remark"][:32], long_r))
        self.assertFalse(ax.dialog_remark_matches(long_r["remark"][:20], long_r))
        self.assertFalse(ax.dialog_remark_matches("X" + long_r["remark"][1:32], long_r))
        short_r = dict(row, remark="短备注 abc")
        self.assertFalse(ax.dialog_remark_matches("短备注 ab", short_r))   # within the limit: no prefix pass

    def test_description_prefill_with_emoji_codes(self):
        stored = "工作[愉快]快乐 电话123"
        self.assertTrue(ax.description_prefill_matches("工作\ufffc快乐 电话123", stored))   # image placeholder
        self.assertTrue(ax.description_prefill_matches(stored, stored))
        self.assertFalse(ax.description_prefill_matches("工作\ufffc快乐 电话124", stored))
        self.assertFalse(ax.description_prefill_matches("工作快乐 电话123", stored))          # code must take one char
        self.assertFalse(ax.description_prefill_matches("工作xx快乐 电话123", stored))
        self.assertFalse(ax.description_prefill_matches("abc", "abd"))


class DatabaseReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.db.add("filehelper", flag=2051, nick="文件传输助手")
        self.db.add("wxid_a", flag=2051, remark="Alpha", nick="a")
        self.db.add("wxid_b", flag=3, nick="Beta")
        self.db.add("wxid_c", flag=3, nick="Beta")
        self.db.add("wxid_d", flag=3, nick="Beta", session=False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads(self):
        self.assertEqual(ax.read_contact(self.db, "wxid_a")["remark"], "Alpha")
        self.assertIsNone(ax.read_contact(self.db, "missing"))
        self.assertEqual(ax.pinned_usernames(self.db), {"filehelper", "wxid_a"})
        self.assertEqual(ax.display_title(ax.read_contact(self.db, "filehelper")),
                         "文件传输助手")
        self.assertEqual(ax.session_title_count(self.db, "Beta"), 2)
        self.assertEqual(ax.session_title_count(self.db, "Alpha"), 1)
        self.assertEqual(ax.session_row(self.db, "wxid_a")["unread_count"], 0)


class FakeBridge:
    def __init__(self):
        self.calls = []

    def resolve_send_target(self, db, username, *, allow_id_search=False):
        return {"query": "Alpha", "expectedName": "Alpha", "uniqueDisplay": True}

    def _restore_foreground(self, hwnd):
        return True


class FakeCell:
    ClassName = ax.SESSION_CELL_CLASS

    def __init__(self, name):
        self.Name = name


class FakeItem:
    def __init__(self, name):
        self.Name = name


class FakeSessionList:
    instances = []

    def __init__(self, bw, window):
        self.hwnd = 77
        self.toggles = 0
        FakeSessionList.instances.append(self)

    def locate(self, matches, want_pinned, deadline):
        return FakeCell("文件传输助手"), 1

    def fold_cell(self):
        return None

    def toggle_fold(self, deadline):
        self.toggles += 1
        return True

    def settle(self, timeout=2.0):
        return True

    def visible_match(self, matches):
        return FakeCell("文件传输助手")

    def to_top(self):
        return None


class SetPinFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.db.add("filehelper", flag=2051, nick="文件传输助手")
        self.db.add("wxid_other", flag=2051, nick="Other")
        self.clicks = []
        patches = [
            mock.patch.object(ax, "BRIDGE", FakeBridge()),
            mock.patch.dict(sys.modules, {"win32gui": fake_win32gui()}),
            mock.patch.object(ax, "_attach", lambda bw: (object(), object())),
            mock.patch.object(ax, "_SessionList", FakeSessionList),
            mock.patch.object(ax, "_weixin_top_windows", lambda: [1]),
            # the context menu exists only after a right click was posted
            mock.patch.object(ax, "_wait_new_top", lambda before, timeout, accept=None:
                              [900] if any(c[2] for c in self.clicks) else []),
            mock.patch.object(ax, "_wait_gone", lambda hwnd, timeout: True),
            mock.patch.object(ax, "_close_menu", self.close_menu),
            mock.patch.object(ax, "_restore_foreground", lambda hwnd: True),
            mock.patch.object(ax, "READBACK_TIMEOUT_S", 0.3),
            mock.patch.object(ax, "READBACK_INTERVAL_S", 0.05),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.closed = []
        self.menu = [UNPIN] + CONTEXT_MENU[1:]

    def tearDown(self):
        self.tmp.cleanup()

    def close_menu(self, hwnd):
        self.closed.append(hwnd)
        return True

    def install_click(self, on_item):
        def post_click(hwnd, control, right=False):
            self.clicks.append((hwnd, getattr(control, "Name", None), right))
            if hwnd == 900:
                on_item(control.Name)
        ax_patch = mock.patch.object(ax, "_post_click", post_click)
        ax_patch.start()
        self.addCleanup(ax_patch.stop)
        items = mock.patch.object(ax, "_menu_items", lambda hwnd: [FakeItem(n) for n in self.menu])
        items.start()
        self.addCleanup(items.stop)

    def test_noop_when_already_in_state(self):
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            result = ax.set_pin(self.db, {"chatId": "filehelper", "pinned": True})
        self.assertEqual(result["changed"], False)
        self.assertEqual(result["verified"], True)
        self.assertEqual((result["before"], result["after"]), (True, True))

    def test_unpin_verified_shape(self):
        self.install_click(lambda name: self.db.set("filehelper", flag=3))
        result = ax.set_pin(self.db, {"chatId": "filehelper", "pinned": False})
        for key in ("chatId", "requested", "before", "after", "changed", "verified", "menuItem", "timings"):
            self.assertIn(key, result)
        self.assertEqual((result["before"], result["after"], result["changed"], result["verified"]),
                         (True, False, True, True))
        self.assertEqual(result["menuItem"], UNPIN)
        self.assertNotIn("error", result)
        self.assertIn("totalMs", result["timings"])
        self.assertTrue(result["foregroundRestored"])
        menu_clicks = [c for c in self.clicks if c[0] == 900]
        self.assertEqual(menu_clicks, [(900, UNPIN, False)])
        self.assertEqual([c for c in self.clicks if c[2]], [(77, "文件传输助手", True)])

    def test_menu_state_mismatch_never_clicks_and_closes_menu(self):
        self.menu = list(CONTEXT_MENU)  # offers 置顶 while we expect 取消置顶
        self.install_click(lambda name: self.fail("menu item clicked"))
        result = ax.set_pin(self.db, {"chatId": "filehelper", "pinned": False})
        self.assertFalse(result["verified"])
        self.assertEqual(result["stage"], "menu_state")
        self.assertFalse(result["dispatchAttempted"])
        self.assertEqual(self.closed, [900])

    def test_readback_timeout_reports_dispatch(self):
        self.install_click(lambda name: None)
        result = ax.set_pin(self.db, {"chatId": "filehelper", "pinned": False})
        self.assertFalse(result["verified"])
        self.assertTrue(result["dispatchAttempted"])
        self.assertEqual(result["stage"], "readback")

    def test_other_pin_change_is_not_verified(self):
        def flip(name):
            self.db.set("filehelper", flag=3)
            self.db.set("wxid_other", flag=3)
        self.install_click(flip)
        result = ax.set_pin(self.db, {"chatId": "filehelper", "pinned": False})
        self.assertFalse(result["verified"])
        self.assertEqual(result["unexpectedPinChanges"], ["wxid_other"])

    def test_unknown_chat_is_a_value_error(self):
        with self.assertRaises(ValueError):
            ax.set_pin(self.db, {"chatId": "wxid_missing", "pinned": True})


class SetRemarkGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.db.add("wxid_a", alias="alpha", flag=2051, remark="Alpha", nick="a", desc="")
        self.db.add("wxid_u", flag=3, remark="U", nick="u", unread=4)
        self.db.add("wxid_s", flag=3, nick="stranger", local_type=3)
        patcher = mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched"))
        patcher.start()
        self.addCleanup(patcher.stop)
        bridge = mock.patch.object(ax, "BRIDGE", FakeBridge())
        bridge.start()
        self.addCleanup(bridge.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_expected_remark_conflict_is_409(self):
        result = ax.set_remark(self.db, {"username": "wxid_a", "remark": "New", "expectedRemark": "Old"})
        self.assertEqual(result["httpStatus"], 409)
        self.assertTrue(result["conflict"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["dispatchAttempted"])
        self.assertEqual(result["before"], {"remark": "Alpha", "description": ""})

    def test_noop_when_unchanged(self):
        result = ax.set_remark(self.db, {"username": "wxid_a", "remark": "Alpha", "expectedRemark": "Alpha"})
        self.assertEqual((result["changed"], result["verified"]), (False, True))
        self.assertTrue(result["descriptionSupported"])

    def test_unread_guard_refuses_before_ui(self):
        result = ax.set_remark(self.db, {"username": "wxid_u", "remark": "U2"})
        self.assertEqual(result["stage"], "unread_guard")
        self.assertEqual(result["unread"], 4)
        self.assertFalse(result["dispatchAttempted"])

    def test_non_friend_is_refused(self):
        with self.assertRaises(ValueError):
            ax.set_remark(self.db, {"username": "wxid_s", "remark": "x"})
        with self.assertRaises(ValueError):
            ax.set_remark(self.db, {"username": "wxid_missing", "remark": "x"})

    def test_result_shape(self):
        result = ax.remark_result("wxid_a", {"remark": "a", "description": ""},
                                  {"remark": "b", "description": ""}, changed=True, verified=True)
        for key in ("username", "before", "after", "verified", "changed", "descriptionSupported", "timings"):
            self.assertIn(key, result)
        self.assertNotIn("error", result)


# ---------------------------------------------------------------- wave 2

def pb_varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def pb_field(number, wire, payload):
    key = pb_varint((number << 3) | wire)
    if wire == 0:
        return key + pb_varint(payload)
    return key + pb_varint(len(payload)) + payload


def extra_buffer(label_ids=(), phones=()):
    """contact.extra_buffer as Weixin 4.1.15 writes fields 14 (phones) and 30 (labels)."""
    phone_msg = pb_field(1, 0, len(phones))
    for phone in phones:
        phone_msg += pb_field(2, 2, pb_field(1, 2, phone.encode()))
    data = pb_field(2, 0, 2) + pb_field(14, 2, phone_msg)
    data += pb_field(30, 2, ",".join(str(i) for i in label_ids).encode())
    return data


MUTE = "消息免打扰"
UNMUTE = "允许消息通知"
GROUP_MENU_MUTED = [UNPIN, "标为未读", UNMUTE, "收进「折叠的聊天」", "独立窗口显示", "不显示", "删除"]
GROUP_MENU_UNMUTED = [UNPIN, "标为未读", MUTE, "独立窗口显示", "不显示", "删除"]


class LimitTests(unittest.TestCase):
    def test_remark_weight_matches_the_dialog(self):
        accepted = ["y" * 32, "测" * 16, "测" * 15 + "ab", "测" * 10 + "a" * 12, "😀" * 8, "ＵｏＢ　测"]
        rejected = ["y" * 33, "测" * 17, "测" * 15 + "abc", "测" * 10 + "a" * 13, "😀" * 9]
        for text in accepted:
            self.assertLessEqual(ax.remark_weight(text), ax.REMARK_MAX_WEIGHT, text)
            ax.validate_remark_payload({"username": "wxid_a", "remark": text})
        for text in rejected:
            self.assertGreater(ax.remark_weight(text), ax.REMARK_MAX_WEIGHT, text)
            with self.assertRaises(ValueError):
                ax.validate_remark_payload({"username": "wxid_a", "remark": text})

    def test_description_limit_is_200_utf16_units(self):
        ok = ax.validate_remark_payload({"username": "wxid_a", "remark": "x",
                                         "description": "测" * 99 + "\n" + "测" * 100})
        self.assertEqual(ax.utf16_units(ok["description"]), 200)
        ax.validate_remark_payload({"username": "wxid_a", "remark": "x", "description": "😀" * 100})
        for bad in ("测" * 201, "😀" * 101, "a" * 199 + "😀"):
            with self.assertRaises(ValueError):
                ax.validate_remark_payload({"username": "wxid_a", "remark": "x", "description": bad})

    def test_line_separators_are_refused(self):
        for bad in ("a b", "a b"):
            with self.assertRaises(ValueError):
                ax.validate_remark_payload({"username": "wxid_a", "remark": bad})

    def test_static_capabilities(self):
        caps = ax.remark_capabilities(None, {})
        self.assertEqual((caps["descSupported"], caps["descMaxLen"], caps["multiline"]), (True, 200, True))
        self.assertEqual(caps["remarkMaxWeight"], 32)


class ProtobufTests(unittest.TestCase):
    def test_observed_bytes(self):
        # field 14 / field 30 exactly as read back on 2026-10-28
        self.assertEqual(ax.decode_phones(bytes.fromhex("72" + "11" + "0801120d0a0b3132333435363738393031")),
                         ["12345678901"])
        self.assertEqual(ax.decode_phones(bytes.fromhex("72020800")), [])
        self.assertEqual(ax.decode_label_ids(bytes.fromhex("f201023133")), [13])
        self.assertEqual(ax.decode_label_ids(bytes.fromhex("f20100")), [])

    def test_round_trip_and_garbage(self):
        buf = extra_buffer([1, 13, 13], ["123", "456"])
        self.assertEqual(ax.decode_label_ids(buf), [1, 13])
        self.assertEqual(ax.decode_phones(buf), ["123", "456"])
        self.assertIsNone(ax.decode_label_ids(b"\xff\xff\xff"))
        self.assertIsNone(ax.decode_label_ids(pb_field(30, 2, b"a,b")))
        self.assertEqual(ax.decode_label_ids(None), [])

    def test_atuserlist(self):
        src = "<msgsource><atuserlist><![CDATA[wxid_a,notify@all]]></atuserlist></msgsource>"
        self.assertEqual(ax.atuserlist(src), ["wxid_a", "notify@all"])
        self.assertEqual(ax.atuserlist("<msgsource/>"), [])


class SeekTests(unittest.TestCase):
    def test_bracketed_target_is_absent(self):
        self.assertIsNone(ax.seek_delta([(0, 98), (5, 103)], 100, 9))

    def test_jump_toward_target(self):
        self.assertEqual(ax.seek_delta([(0, 10), (1, 11)], 100, 9), 100 - (10 + 4))
        self.assertEqual(ax.seek_delta([(3, 450)], 100, 9), 100 - (447 + 4))
        self.assertEqual(ax.seek_delta([(0, 0)], 5000, 9), ax.SEEK_MAX_JUMP)

    def test_no_anchor_steps_linearly(self):
        self.assertEqual(ax.seek_delta([], 100, 9), ax.step_notches(9))

    def test_zero_delta_still_moves(self):
        self.assertNotEqual(ax.seek_delta([(4, 100)], 100, 9), 0)

    def test_layout_orders_unpinned_and_unique_anchors(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = FakeDB(tmp.name)
        db.add("wxid_p", flag=2051, nick="Pinned", ts=900)
        db.add("wxid_a", nick="A", ts=800)
        db.add("wxid_b", nick="Same", ts=700)
        db.add("wxid_c", nick="Same", ts=600)
        db.add("wxid_h", nick="Hidden", ts=500, hidden=1)
        layout = ax.session_layout(db)
        self.assertEqual(layout["unpinned"], ["wxid_a", "wxid_b", "wxid_c"])
        self.assertEqual(layout["anchors"], {"A": 0})


# ---------------------------------------------------------------- seekfix 2026-10-28

class NormalizeTitleTests(unittest.TestCase):
    def test_variation_selectors_and_nfc(self):
        self.assertEqual(ax.normalize_title("留学生群💰4️⃣"), "留学生群💰4⃣")
        self.assertEqual(ax.normalize_title("2⃣️群"), ax.normalize_title("2⃣群"))
        self.assertEqual(ax.normalize_title("Café"), "Café")
        self.assertEqual(ax.normalize_title("  示例家庭群🫶 "), "示例家庭群🫶")
        self.assertEqual(ax.normalize_title(None), "")

    def test_visible_differences_are_kept(self):
        # emoji, ZWJ sequences, skin tones, flags and full-width punctuation all survive
        for a, b in [("示例家庭群🫶", "示例家庭群"), ("👵🏻👨‍👩‍👧👪家", "👵👨👩👧👪家"),
                     ("👨‍👩‍👧", "👨👩👧"), ("🇬🇧群", "群"), ("昵称甲（kenny）", "昵称甲(kenny)")]:
            self.assertNotEqual(ax.normalize_title(a), ax.normalize_title(b), (a, b))

    def test_own_cell_absence(self):
        self.assertIsNone(ax.own_cell_absence(None))
        self.assertIsNone(ax.own_cell_absence({"flag": 2, "verify_flag": 0}))
        self.assertIn("official account", ax.own_cell_absence({"flag": 2049, "verify_flag": 24}))
        self.assertIn("official account", ax.own_cell_absence({"flag": 3, "verify_flag": 8}))
        self.assertIn("折叠的聊天", ax.own_cell_absence({"flag": 0x10000002, "verify_flag": 0}))


class SeekLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = FakeDB(self.tmp.name)

    def test_layout_skips_cells_weixin_does_not_show(self):
        db = self.db
        db.add("gh_pinned", flag=2049, nick="课程群A", verify=8, ts=990)
        db.add("wxid_p", flag=2051, nick="Pinned", ts=980)
        db.add("brandsessionholder", contact=False, ts=900)
        db.add("gh_a", nick="另一大学", verify=24, ts=850)
        db.add("wxid_a", nick="masic", ts=800)
        db.add("gh_b", nick="示例号A", verify=8, ts=790)
        db.add("90000000005@chatroom", flag=2, nick="示例家庭群🫶", local_type=2, ts=780)
        db.add("90000000006@chatroom", flag=0x10000002, nick="业主群", local_type=2, ts=770)
        db.add("@placeholder_foldgroup", contact=False, ts=760)
        db.add("wxid_vs", nick="某城4️⃣München", ts=750)
        layout = ax.session_layout(db)
        self.assertEqual(layout["unpinned"], ["brandsessionholder", "wxid_a", "90000000005@chatroom",
                                              "@placeholder_foldgroup", "wxid_vs"])
        self.assertEqual(layout["index"]["90000000005@chatroom"], 2)
        self.assertEqual(layout["anchors"], {"masic": 1, "示例家庭群🫶": 2, "某城4⃣München": 4})

    def test_folded_chats_are_not_in_session_list_before_any_ui(self):
        db = self.db
        db.add("gh_example00002", flag=2049, nick="课程群A", verify=8)
        db.add("90000000006@chatroom", flag=0x10000002, nick="业主群", local_type=2)
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")), \
                mock.patch.dict(sys.modules, {"win32gui": fake_win32gui()}):
            result = ax.set_pin(db, {"chatId": "90000000006@chatroom", "pinned": True})
            self.assertTrue(result["notInSessionList"], result)
            self.assertEqual(result["stage"], "notInSessionList")
            self.assertFalse(result["dispatchAttempted"])
            self.assertIn("公众号", ax.session_absence(db, "gh_example00002"))

    def test_official_accounts_take_the_profile_route_not_the_session_list(self):
        db = self.db
        db.add("gh_example00002", flag=2049, nick="课程群A", verify=8)
        db.add("gh_example00003", flag=2049, nick="示例笔记", verify=8, session=False)
        seen = []

        def fake(db_, chat_id, row, pinned, before, started):
            seen.append((chat_id, pinned, before))
            return {"route": "officialProfile"}

        with mock.patch.object(ax, "_SessionList", side_effect=AssertionError("session list used")), \
                mock.patch.object(ax, "_set_official_pin", fake):
            for chat in ("gh_example00002", "gh_example00003"):
                self.assertEqual(ax.set_pin(db, {"chatId": chat, "pinned": False})["route"], "officialProfile")
        self.assertEqual(seen, [("gh_example00002", False, True), ("gh_example00003", False, True)])

    def test_title_count_and_person_matcher_use_normalised_titles(self):
        db = self.db
        db.add("wxid_a", nick="某城4️⃣München", ts=10)
        db.add("wxid_b", nick="某城4⃣München", ts=9)
        db.add("wxid_c", nick="示例家庭群🫶", ts=8)
        self.assertEqual(ax.session_title_count(db, "某城4⃣München"), 2)
        with self.assertRaises(ax.UiStepError):
            ax._pin_matcher(FakeBridge(), db, "wxid_a", ax.read_contact(db, "wxid_a"))
        matches, title = ax._pin_matcher(FakeBridge(), db, "wxid_c", ax.read_contact(db, "wxid_c"))
        self.assertEqual(title, "示例家庭群🫶")
        self.assertTrue(matches("示例家庭群🫶\n[3条] 妈妈: 好\n16:20"))
        self.assertTrue(matches("示例家庭群🫶️"))
        self.assertFalse(matches("示例家庭群"))
        self.assertFalse(matches("示例家庭群🫶🫶"))

    def test_named_group_matcher_normalises_and_refuses_ambiguity(self):
        db = self.db
        db.add("90000000005@chatroom", flag=2, nick="示例家庭群🫶", local_type=2, ts=10)
        db.add("90000000007@chatroom", flag=2, nick="留学生群💰4⃣", local_type=2, ts=9)

        class GroupBridge(FakeBridge):
            def resolve_send_target(self, db_, username):
                title = ax.display_title(ax.read_contact(db_, username))
                return {"expectedName": title, "groupTitle": title, "identityConflict": None}

            def _group_target_matches(self, title, target):
                raise AssertionError("named groups use the normalised matcher")

        matches, _ = ax._pin_matcher(GroupBridge(), db, "90000000005@chatroom",
                                     ax.read_contact(db, "90000000005@chatroom"))
        self.assertTrue(matches("示例家庭群🫶\nsummary"))
        self.assertFalse(matches("示例家庭群\nsummary"))
        matches, _ = ax._pin_matcher(GroupBridge(), db, "90000000007@chatroom",
                                     ax.read_contact(db, "90000000007@chatroom"))
        self.assertTrue(matches("留学生群💰4️⃣"))
        db.add("wxid_same", nick="留学生群💰4️⃣", ts=8)
        with self.assertRaises(ax.UiStepError):
            ax._pin_matcher(GroupBridge(), db, "90000000007@chatroom",
                            ax.read_contact(db, "90000000007@chatroom"))


class _Rect:
    def __init__(self, top):
        self.top = top
        self.bottom = top + 60
        self.left, self.right = 0, 300


class _SimCell:
    def __init__(self, name, top, cls=ax.SESSION_CELL_CLASS):
        self.Name = name
        self.ClassName = cls
        self.BoundingRectangle = _Rect(top)
        self.AutomationId = name


class SimSessionList(ax._SessionList):
    """The unpinned section as Weixin shows it: one notch moves one cell."""

    def __init__(self, titles, visible=10, notch_scale=1.0):
        self.titles = list(titles)
        self.offset = 0
        self.size = visible
        self.scale = notch_scale
        self.trace = []
        self.moves = 0

    def visible(self):
        return [_SimCell(t + "\nsummary", i * 60) for i, t in
                enumerate(self.titles[self.offset:self.offset + self.size])]

    def signature(self):
        return (self.offset,)

    def scroll(self, direction, notches=ax.SCROLL_NOTCHES_PER_STEP):
        self.moves += 1
        step = max(1, int(round(notches * self.scale)))
        self.offset = max(0, min(len(self.titles) - self.size, self.offset + direction * step))

    def settle(self, timeout=2.0):
        return True

    def to_top(self, max_steps=40):
        self.offset = 0


def _sim_db_order(n=1200, every=3, target_at=148, target="示例家庭群🫶"):
    """DB order where 2 of every 3 sessions are official accounts (no own cell)."""
    order = []
    for i in range(n):
        if i == target_at:
            order.append(("group", target))
        elif i % every:
            order.append(("gh", f"公众号{i}"))
        else:
            order.append(("person", f"人{i}"))
    return order


class SeekConvergenceTests(unittest.TestCase):
    def run_seek(self, order, target, include_hidden_in_index, scale=1.0, target_present=True):
        shown = [t for kind, t in order if kind != "gh" and (target_present or t != target)]
        counted = [t for kind, t in order if include_hidden_in_index or kind != "gh"]
        anchors = {ax.normalize_title(t): i for i, t in enumerate(counted) if t != target}
        index = counted.index(target)
        sl = SimSessionList(shown, notch_scale=scale)
        wanted = ax.normalize_title(target)
        matches = lambda t: ax.normalize_title(ax.first_line(t)) == wanted  # noqa: E731
        with mock.patch.object(ax.time, "monotonic", lambda: 0.0):
            cell = sl.seek(matches, index, anchors, deadline=1.0)
        return cell, sl

    def test_emoji_group_found_with_cell_counted_index(self):
        cell, sl = self.run_seek(_sim_db_order(), "示例家庭群🫶", include_hidden_in_index=False)
        self.assertIsNotNone(cell)
        self.assertEqual(ax.first_line(cell.Name), "示例家庭群🫶")
        self.assertLessEqual(sl.moves, 3)

    def test_converges_even_when_hidden_sessions_inflate_the_index(self):
        # the 2026-10-28 failure: index 148 counted ~2/3 sessions Weixin folds away
        for target_at in (148, 600, 1100):
            for scale in (1.0, 0.8, 1.25):
                order = _sim_db_order(target_at=target_at)
                cell, sl = self.run_seek(order, "示例家庭群🫶", include_hidden_in_index=True, scale=scale)
                self.assertIsNotNone(cell, (target_at, scale, sl.trace[-5:]))
                self.assertLess(len(sl.trace), 40, (target_at, scale))

    def test_absent_target_returns_none_instead_of_cycling(self):
        for hidden in (False, True):
            cell, sl = self.run_seek(_sim_db_order(), "示例家庭群🫶", include_hidden_in_index=hidden,
                                     target_present=False)
            self.assertIsNone(cell)
            self.assertLess(len(sl.trace), 40)

    def test_ambiguous_visible_cells_are_refused(self):
        sl = SimSessionList(["a", "示例家庭群🫶", "示例家庭群🫶️", "b"] + [f"x{i}" for i in range(30)])
        wanted = ax.normalize_title("示例家庭群🫶")
        with mock.patch.object(ax.time, "monotonic", lambda: 0.0):
            with self.assertRaises(ax.UiStepError):
                sl.seek(lambda t: ax.normalize_title(ax.first_line(t)) == wanted, 1, {"a": 0, "b": 3}, 1.0)

    def test_planner_bisects_after_overshoot_then_pages(self):
        planner = ax.SeekPlanner(148)
        self.assertEqual(planner.next_move([(0, 5), (1, 6)], 10), 148 - (5 + 5))
        # landed far past the target: half the last jump back
        self.assertEqual(planner.next_move([(0, 470), (1, 471)], 10), -(138 // 2))
        # now short of it: keep halving toward the target
        self.assertEqual(planner.next_move([(0, 100)], 10), 34)
        self.assertEqual(planner.next_move([(0, 200)], 10), -17)
        self.assertEqual(planner.next_move([(0, 120)], 10), 8)
        self.assertFalse(planner.paging)
        # 8 // 2 = 4 is within one overlapping page (6 notches for 10 cells): page from here
        self.assertEqual(planner.next_move([(0, 140)], 10), ax.step_notches(10))
        self.assertTrue(planner.paging)
        self.assertIsNone(planner.next_move([(0, 150), (9, 160)], 10))  # crossed while paging


# Unpinned session order of the live profile on 2026-10-28, one letter per
# session as SessionTable sorts it: s = own cell, a = aggregate holder cell
# (公众号/服务号/折叠的聊天), b = official account, f = folded chat (b/f have
# no cell), T = 示例家庭群🫶.  The old seek cycled 80 steps on this layout.
LIVE_MASK_20261028 = (
    "sssabbbssbbbbbbbssssssbsafsssssssbbsbssssbssssbssssbabsbssssssbsssssssbsbssssssssssbssssssbsssssssss"
    "sbbbbbbbsssbsbsbbbssbbbbbbbbbbsbbbsbbbsbbbbbbbbbbsbTbbbbbbbbbbbsbbbbbbbbfbbbbbbbbbfbbbbbsbfbbbbbbbbb"
    "bbbbsbbbsbbbbbbbbfbssbbbbbbbsfbbbssbsbbbbbbbbbbbbbbbbbbbbbsbbbsbbbbbbbbbbbbbbbbbbbbbbsssssbbsssssbbb"
    "bbbbsbssbbbbbbbbbbbbssbbbbfbsbbbbbsbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbssbsbbbbbbbbbbbbbb"
    "bbbsbbbbbbbbbsbbbbbsbbbbbbbbbbbbbbbbbbbbbbbbbbbbbsbbbbbbbbbbbbbbbbbbbbbbsbssbbssbbbbbbbbbbbbbsbbbbbs"
    "bbsbbbbbbsbsbsbbbsbsbsbbbsbbbbsbbbbbbsbsbbbssssbbbbfbfbbbssbbbbbbbbbsbbssbbbbbbsbsbbssbbsbbbbbssbbsb"
    "bbbbbbbbbbbbbbbbbsssbsbsbsbbbbbbbbbbbbsbbbbsbssssssssbsssssbbsbbbssbbsbsbbbsssbbbbbbsbsbbssssbbbbsbs"
    "bbbssbbbbbsbssssbsssbbssbbssssbsbbbbsbsbsbbbbbbsbsbbssssssbssbbssbssbbssbbbbsbsbssssssssssbsssssssss"
    "bbbbssbbfssbbbbbsssbssbbbbbsbbbbbbbssssbsbsbbssbsssfsssbsbsssssssbbbsbssssssssssssssbsssssssssbsfsss"
    "sssssssssssssssssssssbssbssbssssssssbbsbbssssssbsbbssbsbssbbsssbssssbsbbbssssbbbbsssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "sssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssfssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "sssssssssssfsssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssfssssssssssss"
    "sssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssfssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssasssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "sssssssssssssssssssssssssssssssssssssssassssssssfsssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "assssssssssssssssssssssssssssssssssssssssssssassssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "sssssssssssssssssssssssssssssssssssssssssssssssassssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssfsssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
    "ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss"
)


class LiveMaskSeekTests(unittest.TestCase):
    def seek(self, mask, cell_counted, scale=1.0, present=True):
        names = [("T" if k == "T" else f"c{i}") for i, k in enumerate(mask)]
        shown = [n for n, k in zip(names, mask) if k in "sa" or (k == "T" and present)]
        counted = [n for n, k in zip(names, mask) if k in "saT" or not cell_counted]
        anchors = {n: i for i, n in enumerate(counted) if n != "T"}
        sl = SimSessionList(shown, notch_scale=scale)
        with mock.patch.object(ax.time, "monotonic", lambda: 0.0):
            cell = sl.seek(lambda t: ax.first_line(t) == "T", counted.index("T"), anchors, 1.0)
        return cell, sl

    def test_live_layout_target(self):
        for cell_counted in (False, True):
            cell, sl = self.seek(LIVE_MASK_20261028, cell_counted)
            self.assertIsNotNone(cell, sl.trace)
            self.assertLessEqual(len(sl.trace), 1 if cell_counted else 12)

    def test_any_position_in_live_layout(self):
        base = LIVE_MASK_20261028.replace("T", "")
        for pos in range(0, len(base), 53):
            mask = base[:pos] + "T" + base[pos:]
            for cell_counted in (False, True):
                for scale in (0.9, 1.0, 1.1):
                    cell, sl = self.seek(mask, cell_counted, scale)
                    self.assertIsNotNone(cell, (pos, cell_counted, scale, sl.trace[-4:]))
                    self.assertLessEqual(len(sl.trace), 20)
            cell, sl = self.seek(mask, True, present=False)
            self.assertIsNone(cell)
            self.assertLessEqual(len(sl.trace), 20)


class MuteLogicTests(unittest.TestCase):
    def test_menu_choice(self):
        self.assertEqual(GROUP_MENU_MUTED[ax.choose_mute_menu_item(GROUP_MENU_MUTED, False)], UNMUTE)
        self.assertEqual(GROUP_MENU_UNMUTED[ax.choose_mute_menu_item(GROUP_MENU_UNMUTED, True)], MUTE)
        with self.assertRaises(ax.UiStepError) as ctx:
            ax.choose_mute_menu_item(GROUP_MENU_MUTED, True)
        self.assertEqual(ctx.exception.stage, "menu_state")
        for names in ([MUTE + " "], [MUTE, MUTE], ["删除"], ["收进「折叠的聊天」"]):
            with self.assertRaises(ax.UiStepError):
                ax.choose_mute_menu_item(names, True)

    def test_mute_fields(self):
        self.assertTrue(ax.is_muted({"username": "1@chatroom", "chat_room_notify": 0}))
        self.assertFalse(ax.is_muted({"username": "1@chatroom", "chat_room_notify": 1}))
        self.assertTrue(ax.is_muted({"username": "wxid_a", "flag": 0x203}))
        self.assertFalse(ax.is_muted({"username": "wxid_a", "flag": 0x803}))

    def test_requires_explicit_user_command(self):
        with self.assertRaises(ValueError):
            ax.validate_mute_payload({"chatId": "1@chatroom", "muted": True})
        with self.assertRaises(ValueError):
            ax.validate_mute_payload({"chatId": "1@chatroom", "muted": "yes", "explicitUserCommand": True})
        self.assertEqual(ax.validate_mute_payload({"chatId": "1@chatroom", "muted": True,
                                                   "explicitUserCommand": True}), ("1@chatroom", True))


class MenuFlowBase(unittest.TestCase):
    menu = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.clicks = []
        self.closed = []
        self.on_item = lambda name: None
        patches = [
            mock.patch.object(ax, "BRIDGE", FakeBridge()),
            mock.patch.dict(sys.modules, {"win32gui": fake_win32gui()}),
            mock.patch.object(ax, "_attach", lambda bw: (object(), object())),
            mock.patch.object(ax, "_SessionList", FakeSessionList),
            mock.patch.object(ax, "_weixin_top_windows", lambda: [1]),
            mock.patch.object(ax, "_wait_new_top", lambda before, timeout, accept=None:
                              [900] if any(c[2] for c in self.clicks) else []),
            mock.patch.object(ax, "_wait_gone", lambda hwnd, timeout: True),
            mock.patch.object(ax, "_close_menu", lambda hwnd: self.closed.append(hwnd) or True),
            mock.patch.object(ax, "_leftover_menus", lambda before: []),
            mock.patch.object(ax, "_restore_foreground", lambda hwnd: True),
            mock.patch.object(ax, "_menu_items", lambda hwnd: [FakeItem(n) for n in self.menu]),
            mock.patch.object(ax, "_post_click", self.post_click),
            mock.patch.object(ax, "_pin_matcher", lambda bw, db, chat_id, row: (lambda t: True, "T")),
            mock.patch.object(ax, "READBACK_TIMEOUT_S", 0.3),
            mock.patch.object(ax, "READBACK_INTERVAL_S", 0.05),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def post_click(self, hwnd, control, right=False):
        self.clicks.append((hwnd, getattr(control, "Name", None), right))
        if hwnd == 900:
            self.on_item(control.Name)


class SetMuteFlowTests(MenuFlowBase):
    def setUp(self):
        super().setUp()
        self.db.add("90000000008@chatroom", flag=2050, nick="25-26 新生群", local_type=2, notify=0)
        self.db.add("90000000009@chatroom", flag=2, nick="other", local_type=2, notify=1)
        self.payload = {"chatId": "90000000008@chatroom", "explicitUserCommand": True}

    def test_unmute_then_verified(self):
        self.menu = GROUP_MENU_MUTED
        self.on_item = lambda name: self.db.set("90000000008@chatroom", chat_room_notify=1)
        result = ax.set_mute(self.db, dict(self.payload, muted=False))
        self.assertTrue(result["verified"], result)
        self.assertEqual((result["before"], result["after"], result["menuItem"]), (True, False, UNMUTE))
        self.assertEqual([c for c in self.clicks if c[0] == 900], [(900, UNMUTE, False)])
        self.assertNotIn("dispatched", result)

    def test_noop(self):
        result = ax.set_mute(self.db, dict(self.payload, muted=True))
        self.assertEqual((result["changed"], result["verified"]), (False, True))
        self.assertEqual(self.clicks, [])

    def test_state_mismatch_closes_menu_without_click(self):
        self.menu = GROUP_MENU_UNMUTED  # UI says unmuted although db says muted
        result = ax.set_mute(self.db, dict(self.payload, muted=False))
        self.assertEqual(result["stage"], "menu_state")
        self.assertFalse(result["dispatchAttempted"])
        self.assertEqual([c for c in self.clicks if c[0] == 900], [])
        self.assertEqual(self.closed, [900])

    def test_side_effect_on_other_chat_is_not_verified(self):
        self.menu = GROUP_MENU_MUTED

        def flip(name):
            self.db.set("90000000008@chatroom", chat_room_notify=1)
            self.db.set("90000000009@chatroom", chat_room_notify=0)
        self.on_item = flip
        result = ax.set_mute(self.db, dict(self.payload, muted=False))
        self.assertFalse(result["verified"])
        self.assertEqual(result["unexpectedChanges"], ["90000000009@chatroom"])

    def test_not_in_session_list(self):
        self.db.add("1@chatroom", nick="nosession", local_type=2, notify=1, session=False)
        result = ax.set_mute(self.db, {"chatId": "1@chatroom", "muted": True, "explicitUserCommand": True})
        self.assertTrue(result["notInSessionList"])
        self.assertEqual(result["stage"], "notInSessionList")
        self.assertEqual(self.clicks, [])


class SetPinWave2Tests(MenuFlowBase):
    def test_not_in_session_list_before_any_ui(self):
        self.db.add("wxid_n", flag=3, nick="N", session=False)
        self.db.add("wxid_h", flag=3, nick="H", hidden=1)
        for chat in ("wxid_n", "wxid_h"):
            with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
                result = ax.set_pin(self.db, {"chatId": chat, "pinned": True})
            self.assertTrue(result["notInSessionList"])
            self.assertEqual(result["stage"], "notInSessionList")
            self.assertFalse(result["dispatchAttempted"])

    def test_not_found_in_list_is_not_in_session_list(self):
        self.db.add("wxid_x", flag=3, nick="X")
        with mock.patch.object(ax, "_find_session_cell", lambda *a, **k: None):
            result = ax.set_pin(self.db, {"chatId": "wxid_x", "pinned": True})
        self.assertTrue(result["notInSessionList"])
        self.assertFalse(result["dispatchAttempted"])

    def test_pin_group_from_unpinned_section(self):
        self.db.add("90000000010@chatroom", flag=2, nick="XYZ", local_type=2)
        self.menu = [PIN, "标为已读", MUTE, "独立窗口显示", "不显示", "删除"]
        self.on_item = lambda name: self.db.set("90000000010@chatroom", flag=2050)
        with mock.patch.object(ax, "_find_session_cell", lambda *a, **k: FakeCell("XYZ")):
            result = ax.set_pin(self.db, {"chatId": "90000000010@chatroom", "pinned": True})
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["menuItem"], PIN)
        self.assertEqual(result["leftoverMenus"], 0)


class LabelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.db.add_label(13, "微信助理测试")
        self.db.add_label(14, "示例公司")
        self.db.add("wxid_t", alias="t", remark="T", nick="t", extra=extra_buffer([1], ["123"]))
        self.db.add("wxid_u", alias="u", remark="U", nick="u", unread=2, extra=extra_buffer([]))
        patcher = mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched"))
        patcher.start()
        self.addCleanup(patcher.stop)
        bridge = mock.patch.object(ax, "BRIDGE", FakeBridge())
        bridge.start()
        self.addCleanup(bridge.stop)
        for name, value in (("READBACK_TIMEOUT_S", 0.3), ("READBACK_INTERVAL_S", 0.05)):
            p = mock.patch.object(ax, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_frozen_labels_are_403_without_ui(self):
        for payload in ({"add": ["家人"]}, {"remove": ["家人"]}, {"add": ["代写", "微信助理测试"]}):
            result = ax.set_labels(self.db, dict(payload, username="wxid_t"))
            self.assertEqual(result["httpStatus"], 403, payload)
            self.assertTrue(result["forbidden"])
            self.assertFalse(result["dispatchAttempted"])

    def test_expected_labels_conflict(self):
        result = ax.set_labels(self.db, {"username": "wxid_t", "add": ["微信助理测试"], "expectedLabels": []})
        self.assertEqual(result["httpStatus"], 409)
        result_ok_guard = ax.set_labels(self.db, {"username": "wxid_u", "add": ["微信助理测试"],
                                                  "expectedLabels": []})
        self.assertEqual(result_ok_guard["stage"], "unread_guard")

    def test_unknown_label_and_bad_payloads(self):
        with self.assertRaises(ValueError):
            ax.set_labels(self.db, {"username": "wxid_t", "add": ["不存在"]})
        for bad in ({"username": "wxid_t"}, {"username": "wxid_t", "add": ["a"], "remove": ["a"]},
                    {"username": "wxid_t", "add": [" a"]}, {"username": "wxid_t", "add": "a"},
                    {"username": "1@chatroom", "add": ["a"]}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ax.validate_labels_payload(bad)

    def test_noop(self):
        result = ax.set_labels(self.db, {"username": "wxid_t", "remove": ["微信助理测试"]})
        self.assertEqual((result["changed"], result["verified"]), (False, True))

    def test_plan_labels(self):
        table = ax.label_table(self.db)
        wanted, add, remove = ax.plan_labels([1, 13], table, ["示例公司"], ["微信助理测试"])
        self.assertEqual((wanted, add, remove), ([1, 14], [14], [13]))

    def test_flow_readback_and_untouched_fields(self):
        def fake_run(db, row, timings, extra, action):
            self.db.set("wxid_t", extra_buffer=extra_buffer([1, 13], ["123"]))
            return None, True, {}
        with mock.patch.object(ax, "_run_dialog", fake_run):
            result = ax.set_labels(self.db, {"username": "wxid_t", "add": ["微信助理测试"],
                                             "expectedLabels": ["家人"], "allowExisting": False})
        self.assertTrue(result["verified"], result)
        self.assertEqual((result["before"], result["after"]), (["家人"], ["家人", "微信助理测试"]))

    def test_frozen_labels_refused_even_with_allow_existing(self):
        """GW17 (fix 2026-10-28): allowExisting never reaches labels 1-12."""
        with mock.patch.object(ax, "_run_dialog", side_effect=AssertionError("UI touched")):
            for payload in ({"add": ["家人"], "expectedLabels": ["家人"]},
                            {"remove": ["家人"], "expectedLabels": ["家人"]},
                            {"add": ["代写"], "expectedLabels": ["家人"]}):
                result = ax.set_labels(self.db, {"username": "wxid_t", "allowExisting": True, **payload})
                self.assertEqual((result["httpStatus"], result["stage"]), (403, "label_guard"), payload)
                self.assertFalse(result["dispatchAttempted"])

    def test_flow_detects_phone_side_effect(self):
        def fake_run(db, row, timings, extra, action):
            self.db.set("wxid_t", extra_buffer=extra_buffer([1, 13], []))
            return None, True, {}
        with mock.patch.object(ax, "_run_dialog", fake_run):
            result = ax.set_labels(self.db, {"username": "wxid_t", "add": ["微信助理测试"]})
        self.assertFalse(result["verified"])
        self.assertTrue(result["dispatchAttempted"])

    def test_create_label_guards(self):
        result = ax.create_label(self.db, {"name": "微信助理测试", "viaUsername": "wxid_t"})
        self.assertEqual((result["created"], result["changed"], result["labelId"]), (False, False, 13))
        with self.assertRaises(ValueError):
            ax.create_label(self.db, {"name": "新标签"})
        for bad in ("", " x", "a,b", 'a"b', "x" * 33, 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ax.validate_label_name(bad)


class PhoneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.db.add("wxid_t", alias="t", remark="T", nick="t", extra=extra_buffer([], ["123"]))
        for name, value in (("READBACK_TIMEOUT_S", 0.3), ("READBACK_INTERVAL_S", 0.05)):
            p = mock.patch.object(ax, name, value)
            p.start()
            self.addCleanup(p.stop)
        bridge = mock.patch.object(ax, "BRIDGE", FakeBridge())
        bridge.start()
        self.addCleanup(bridge.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_validation(self):
        for bad in ({"username": "wxid_t"}, {"username": "wxid_t", "phones": ["+447700900123"]},
                    {"username": "wxid_t", "phones": ["12 34"]}, {"username": "wxid_t", "phones": "123"},
                    {"username": "wxid_t", "phones": [str(i) * 3 for i in range(6)]}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ax.validate_phone_payload(bad)

    def test_conflict_and_noop(self):
        result = ax.set_phone(self.db, {"username": "wxid_t", "phones": [], "expectedPhones": []})
        self.assertEqual(result["httpStatus"], 409)
        result = ax.set_phone(self.db, {"username": "wxid_t", "phones": ["123"]})
        self.assertEqual((result["changed"], result["verified"]), (False, True))

    def test_flow(self):
        def fake_run(db, row, timings, extra, action):
            self.db.set("wxid_t", extra_buffer=extra_buffer([], ["123", "12345678901"]))
            return None, True, {}
        with mock.patch.object(ax, "_run_dialog", fake_run):
            result = ax.set_phone(self.db, {"username": "wxid_t", "phones": ["123", "12345678901"],
                                            "expectedPhones": ["123"]})
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["after"], ["123", "12345678901"])

    def test_clearing_several_numbers_rereads_rows_after_each_delete(self):
        """GW21 (fix 2026-10-28): delete buttons are positional; a stale snapshot misses rows."""
        self.db.set("wxid_t", extra_buffer=extra_buffer([], ["07700900123", "8613800138000"]))

        class Edit:
            def __init__(self, dialog, index):
                self.dialog, self.index = dialog, index

            def GetValuePattern(self):
                dialog, index = self.dialog, self.index

                class Value:
                    @property
                    def Value(self):
                        return dialog.values[index] if index < len(dialog.values) else "<stale>"

                    def SetValue(self, text):
                        dialog.values[index] = text
                return Value()

        class Dialog:
            stage = None

            def __init__(self, values):
                self.values, self.committed = list(values), False

            def phone_rows(self):
                return [(None, Edit(self, i), ("delete", i)) for i in range(len(self.values))]

            def click(self, control):
                if control == "add":
                    self.values.append("")
                elif control[1] < len(self.values):  # a stale position deletes nothing
                    del self.values[control[1]]

            def button(self, name):
                return "add"

            def commit(self):
                self.committed = True

        dialogs = []

        def fake_run(db, row, timings, extra, action):
            dialog = Dialog(["8613800138000", "07700900123"])
            dialogs.append(dialog)
            action(dialog)
            self.db.set("wxid_t", extra_buffer=extra_buffer([], list(dialog.values)))
            return None, True, {}
        with mock.patch.object(ax, "_run_dialog", fake_run), mock.patch.object(ax.time, "sleep"):
            result = ax.set_phone(self.db, {"username": "wxid_t", "phones": []})
        self.assertTrue(result["verified"], result)
        self.assertEqual((dialogs[0].values, dialogs[0].committed), ([], True))
        with mock.patch.object(ax, "_run_dialog", fake_run), mock.patch.object(ax.time, "sleep"):
            self.db.set("wxid_t", extra_buffer=extra_buffer([], ["07700900123", "8613800138000"]))
            result = ax.set_phone(self.db, {"username": "wxid_t", "phones": ["123", "4567"]})
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["after"], ["123", "4567"])  # request order
        self.assertEqual(sorted(dialogs[1].values), ["123", "4567"])


class RemarkWave2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.db.add("wxid_a", alias="alpha", remark="Alpha", nick="a", desc="old")
        bridge = mock.patch.object(ax, "BRIDGE", FakeBridge())
        bridge.start()
        self.addCleanup(bridge.stop)
        patcher = mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_expected_description_conflict(self):
        result = ax.set_remark(self.db, {"username": "wxid_a", "remark": "Alpha2", "description": "new",
                                         "expectedRemark": "Alpha", "expectedDescription": "other"})
        self.assertEqual((result["httpStatus"], result["stage"]), (409, "expected_description"))
        self.assertFalse(result["dispatchAttempted"])


class MentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = FakeDB(self.tmp.name)
        self.db.get_self_info = lambda: {"username": "wxid_me"}
        self.db.add("wxid_me", nick="me")
        self.db.add("wxid_a", nick="Amy", remark="A同学")
        self.db.add("wxid_b", nick="Bob")
        self.db.add("wxid_c", nick="Bob")
        self.db.add("1@chatroom", nick="G", local_type=2)
        self.db.add("2@chatroom", nick="Solo", local_type=2)
        self.db.add_room("1@chatroom", "wxid_me", ["wxid_me", "wxid_a", "wxid_b", "wxid_c"])
        self.db.add_room("2@chatroom", "wxid_me", ["wxid_me"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_validation(self):
        ok = {"groupId": "1@chatroom", "text": "hi", "atUsernames": ["wxid_a"]}
        ax.validate_at_payload(ok)
        for bad in (dict(ok, groupId="wxid_a"), dict(ok, text="a\nb"), dict(ok, text="hi @x"),
                    dict(ok, text="hi ＠x"), dict(ok, atUsernames=[]), dict(ok, atUsernames=["a", "a"]),
                    dict(ok, text=5)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ax.validate_at_payload(bad)

    def test_refused_until_live_verified(self):
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            result = ax.send_text_with_at(self.db, {"groupId": "1@chatroom", "text": "hi",
                                                    "atUsernames": ["wxid_a"]})
        self.assertEqual((result["stage"], result["dispatchAttempted"]), ("not_live_verified", False))

    def test_candidates(self):
        owner, members = ax.group_members(self.db, "1@chatroom")
        self.assertEqual(owner, "wxid_me")
        self.assertEqual(ax.mention_candidates("wxid_a", members, "wxid_me"), ["Amy", "A同学"])
        with self.assertRaises(ValueError):
            ax.mention_candidates("wxid_b", members, "wxid_me")  # two members named Bob
        with self.assertRaises(ValueError):
            ax.mention_candidates("wxid_me", members, "wxid_me")
        with self.assertRaises(ValueError):
            ax.mention_candidates("wxid_zzz", members, "wxid_me")

    def test_notify_all_only_in_solo_owned_group(self):
        payload = {"groupId": "1@chatroom", "text": "hi", "atUsernames": [ax.NOTIFY_ALL],
                   "acceptUnverifiedUi": True}
        with mock.patch.object(ax, "BRIDGE", FakeBridge()):
            with self.assertRaises(ValueError):
                ax.send_text_with_at(self.db, payload)

    def test_expected_mention_values(self):
        # 4.1+: the picked mention reads back as U+FFFC; the older rendered
        # "@name" (with or without the U+2005 separator) is still accepted.
        self.assertEqual(ax.expected_mention_values("", ["Amy"]),
                         {"\ufffc", "@Amy", "@Amy\u2005"})
        # A typed ASCII space is not Weixin's mention separator.
        self.assertNotIn("@Amy ", ax.expected_mention_values("", ["Amy"]))
        # Every accepted form keeps the text already in the input as prefix.
        values = ax.expected_mention_values("hi ", ["Amy", "Bo"])
        self.assertEqual(values, {"hi \ufffc", "hi @Amy", "hi @Amy\u2005",
                                  "hi @Bo", "hi @Bo\u2005"})
        self.assertNotIn("\ufffc", values)


# ---------------------------------------------------------------- unpinfix 2026-10-28

class SectionRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = FakeDB(self.tmp.name)

    def rule(self, chat):
        row = ax.read_contact(self.db, chat)
        return ax.title_section_rule(self.db, chat, row, ax.display_title(row))

    def test_unique_title_has_no_rule(self):
        self.db.add("wxid_a", flag=2051, nick="Alpha")
        self.assertIsNone(self.rule("wxid_a"))

    def test_self_chat_pinned_vs_own_official_account(self):
        # 示例用户: self chat pinned, the user's official account (no own cell) unpinned
        self.db.add("wxid_owner0000001", flag=2049, nick="示例用户", ts=5)
        self.db.add("gh_example00001", flag=3, nick="示例用户", verify=8, ts=9)
        self.assertEqual(self.rule("wxid_owner0000001"), "pinned")
        others = ax.same_title_sessions(self.db, "示例用户", exclude="wxid_owner0000001")
        self.assertEqual(others, [{"username": "gh_example00001", "pinned": False, "ownCell": False}])

    def test_two_accounts_same_remark_in_different_sections(self):
        self.db.add("wxid_friend000003", flag=2051, remark="王五 某大 ABC 课程群B", nick="aWEI")
        self.db.add("wxid_friend000001", flag=3, remark="王五 某大 ABC 课程群B", nick="away")
        self.assertEqual(self.rule("wxid_friend000003"), "pinned")
        self.assertEqual(self.rule("wxid_friend000001"), "unpinned")  # pinning the other one

    def test_same_section_duplicates_are_refused(self):
        self.db.add("wxid_a", flag=2051, nick="Twin")
        self.db.add("wxid_b", flag=2051, nick="Twin")
        self.db.add("wxid_c", flag=3, nick="Twin2")
        self.db.add("wxid_d", flag=3, nick="Twin2")
        for chat in ("wxid_a", "wxid_b", "wxid_c", "wxid_d"):
            with self.assertRaises(ax.UiStepError) as ctx:
                self.rule(chat)
            self.assertEqual(ctx.exception.stage, "resolve")

    def test_three_way_title_with_one_pinned_twin_is_refused(self):
        self.db.add("wxid_a", flag=2051, nick="Tri")
        self.db.add("wxid_b", flag=3, nick="Tri")
        self.db.add("wxid_c", flag=2051, nick="Tri")
        with self.assertRaises(ax.UiStepError):
            self.rule("wxid_a")
        self.assertEqual(self.rule("wxid_b"), "unpinned")  # alone in its section

    def test_hidden_duplicate_does_not_count(self):
        self.db.add("wxid_a", flag=2051, nick="Solo")
        self.db.add("wxid_b", flag=2051, nick="Solo", hidden=1)
        self.db.add("wxid_c", flag=2051, nick="Solo", session=False)
        self.assertIsNone(self.rule("wxid_a"))

    def test_pin_target_returns_rule_and_matcher_still_raises_same_section(self):
        self.db.add("wxid_owner0000001", flag=2049, nick="示例用户")
        self.db.add("gh_example00001", flag=3, nick="示例用户", verify=8)
        row = ax.read_contact(self.db, "wxid_owner0000001")
        matches, title, rule = ax._pin_target(FakeBridge(), self.db, "wxid_owner0000001", row)
        self.assertEqual((title, rule), ("示例用户", "pinned"))
        self.assertTrue(matches("示例用户\n已置顶\nhi"))
        self.assertEqual(ax._pin_matcher(FakeBridge(), self.db, "wxid_owner0000001", row)[1], "示例用户")

    def test_named_group_rule(self):
        db = self.db
        db.add("1@chatroom", flag=2050, nick="同名", local_type=2, ts=10)
        db.add("wxid_same", flag=3, nick="同名", ts=9)

        class GroupBridge(FakeBridge):
            def resolve_send_target(self, db_, username):
                title = ax.display_title(ax.read_contact(db_, username))
                return {"expectedName": title, "groupTitle": title, "identityConflict": None}

        _, _, rule = ax._pin_target(GroupBridge(), db, "1@chatroom", ax.read_contact(db, "1@chatroom"))
        self.assertEqual(rule, "pinned")
        db.set("wxid_same", flag=2051)
        with self.assertRaises(ax.UiStepError):
            ax._pin_target(GroupBridge(), db, "1@chatroom", ax.read_contact(db, "1@chatroom"))


class PinnedCellMarkTests(unittest.TestCase):
    def test_mark(self):
        self.assertTrue(ax.cell_shows_pinned("1周八\n已置顶\n[1条] \nok\n星期五\n"))
        self.assertFalse(ax.cell_shows_pinned("公众号\n[15条] 示例号B: x\n21:31"))
        self.assertFalse(ax.cell_shows_pinned("已置顶"))  # a title alone is not the mark
        self.assertFalse(ax.cell_shows_pinned("x\n已置顶了吗\n"))
        self.assertIsNone(ax.section_cell_filter(None))
        self.assertTrue(ax.section_cell_filter("pinned")("a\n已置顶\nb"))
        self.assertFalse(ax.section_cell_filter("pinned")("a\nb"))
        self.assertTrue(ax.section_cell_filter("unpinned")("a\nb"))
        self.assertFalse(ax.section_cell_filter("unpinned")("a\n已置顶"))


class _SectionSim(ax._SessionList):
    """Pinned block, fold cell, unpinned block; everything fits in one view."""

    def __init__(self, pinned, unpinned, fold=True):
        cells = [_SimCell(n, i * 60) for i, n in enumerate(pinned)]
        top = len(cells) * 60
        if fold:
            cells.append(_SimCell("", top, cls=ax.FOLD_CELL_CLASS))
            top += 60
        cells += [_SimCell(n, top + i * 60) for i, n in enumerate(unpinned)]
        self.cells = cells
        self.trace = []
        self.cell_ok = None

    def visible(self):
        return list(self.cells)

    def signature(self):
        return (len(self.cells),)

    def scroll(self, direction, notches=ax.SCROLL_NOTCHES_PER_STEP):
        return None

    def settle(self, timeout=2.0):
        return True

    def to_top(self, max_steps=40):
        return None


class SectionLocateTests(unittest.TestCase):
    def matcher(self, title):
        wanted = ax.normalize_title(title)
        return lambda t: ax.normalize_title(ax.first_line(t)) == wanted

    def test_visible_match_resolved_by_section_filter(self):
        sl = _SectionSim(["示例用户\n已置顶\nhi"], ["示例用户\n[1条] AI 时代\n18:00"])
        m = self.matcher("示例用户")
        with self.assertRaises(ax.UiStepError):
            sl.visible_match(m)
        sl.cell_ok = ax.section_cell_filter("pinned")
        self.assertIn("已置顶", sl.visible_match(m).Name)
        sl.cell_ok = ax.section_cell_filter("unpinned")
        self.assertNotIn("已置顶", sl.visible_match(m).Name)

    def test_locate_without_fold_cell_uses_the_mark(self):
        # no fold cell in view: the old rule treats every cell as pinned and
        # would see two hits; the mark keeps only the pinned one
        sl = _SectionSim(["王五 某大 ABC 课程群B\n已置顶\n好呢好呢"], ["王五 某大 ABC 课程群B\nhey"],
                         fold=False)
        m = self.matcher("王五 某大 ABC 课程群B")
        with mock.patch.object(ax.time, "monotonic", lambda: 0.0):
            with self.assertRaises(ax.UiStepError):
                sl.locate(m, want_pinned=True, deadline=1.0)
            sl.cell_ok = ax.section_cell_filter("pinned")
            cell, _ = sl.locate(m, want_pinned=True, deadline=1.0)
        self.assertIn("已置顶", cell.Name)

    def test_locate_refuses_unmarked_cell_in_pinned_block(self):
        sl = _SectionSim(["示例用户\nhi"], ["x\ny"])
        sl.cell_ok = ax.section_cell_filter("pinned")
        with mock.patch.object(ax.time, "monotonic", lambda: 0.0):
            cell, _ = sl.locate(self.matcher("示例用户"), want_pinned=True, deadline=1.0)
        self.assertIsNone(cell)

    def test_seek_skips_pinned_twin_for_a_pin(self):
        sl = _SectionSim(["Twin\n已置顶\nx"], ["a\n1", "Twin\nhello", "b\n2"], fold=False)
        sl.cell_ok = ax.section_cell_filter("unpinned")
        with mock.patch.object(ax.time, "monotonic", lambda: 0.0):
            cell = sl.seek(self.matcher("Twin"), 1, {"a": 0, "b": 2}, 1.0)
        self.assertEqual(cell.Name, "Twin\nhello")


class SectionPinFlowTests(SetPinFlowTests):
    """set_pin end to end with a same-title twin in the other section."""

    def setUp(self):
        super().setUp()
        self.db.add("wxid_owner0000001", flag=2049, nick="示例用户")
        self.db.add("gh_example00001", flag=3, nick="示例用户", verify=8)
        FakeSessionList.instances.clear()

    def test_self_chat_unpin_uses_pinned_section(self):
        self.install_click(lambda name: self.db.set("wxid_owner0000001", flag=1))
        result = ax.set_pin(self.db, {"chatId": "wxid_owner0000001", "pinned": False})
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["sectionRule"], "pinned")
        check = FakeSessionList.instances[-1].cell_ok
        self.assertTrue(check("示例用户\n已置顶\nhi"))
        self.assertFalse(check("示例用户\nAI 时代"))

    def test_same_section_twin_refused_before_ui(self):
        self.db.set("gh_example00001", flag=2049)
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            self.install_click(lambda name: self.fail("clicked"))
            result = ax.set_pin(self.db, {"chatId": "wxid_owner0000001", "pinned": False})
        self.assertFalse(result["verified"])
        self.assertEqual(result["stage"], "resolve")
        self.assertFalse(result["dispatchAttempted"])
        self.assertEqual(self.clicks, [])


class OfficialLogicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = FakeDB(self.tmp.name)

    def test_menu_choice(self):
        menu = ["私信", "推荐给朋友", "取消星标", "不再关注"]
        self.assertEqual(ax.choose_official_menu_item(menu, False), 2)
        with self.assertRaises(ax.UiStepError) as ctx:
            ax.choose_official_menu_item(["私信", "推荐给朋友", "设为星标", "不再关注"], False)
        self.assertEqual(ctx.exception.stage, "menu_state")
        self.assertEqual(ax.choose_official_menu_item(["私信", "设为星标", "不再关注"], True), 1)
        for bad in (["私信", "不再关注"], ["取消星标 ", "不再关注"], ["取消星标", "取消星标"]):
            with self.assertRaises(ax.UiStepError):
                ax.choose_official_menu_item(bad, False)
        for pinned in (True, False):
            self.assertNotIn("不再关注", ax.official_menu_names(pinned))

    def test_search_name_must_be_unique_among_official_accounts(self):
        self.db.add("gh_1", flag=2049, nick="课程群A", verify=8)
        self.db.add("wxid_p", flag=3, nick="课程群A")  # a person: other search section
        self.assertEqual(ax.official_search_name(self.db, ax.read_contact(self.db, "gh_1")), "课程群A")
        self.db.add("gh_2", flag=1, nick="课程群A", verify=24)
        with self.assertRaises(ax.UiStepError):
            ax.official_search_name(self.db, ax.read_contact(self.db, "gh_1"))
        self.db.add("gh_3", flag=2049, nick="示例大学", remark="ABCU", verify=24)
        with self.assertRaises(ax.UiStepError):
            ax.official_search_name(self.db, ax.read_contact(self.db, "gh_3"))
        self.db.add("gh_4", flag=2049, nick="", verify=24)
        with self.assertRaises(ax.UiStepError):
            ax.official_search_name(self.db, ax.read_contact(self.db, "gh_4"))

    def test_search_hits_only_in_official_sections(self):
        cell, item = "mmui::XTableCell", "mmui::SearchContentCellView"
        entries = [(cell, "", "搜索网络结果"), (cell, "", "课程群A"), (cell, "", "联系人"),
                   (item, "search_item_课程群A", "课程群A"), (cell, "", "公众号"),
                   (item, "search_item_课程群A", "课程群A"),
                   (item, "search_item_课程群A2", "课程群A2"), (cell, "", "聊天记录"),
                   ("mmui::SearchMessageCellView", "", "课程群A")]
        self.assertEqual(ax.official_search_hits(entries, "课程群A"), [5])
        self.assertEqual(ax.official_search_hits(entries[:5], "课程群A"), [])
        twice = entries[:6] + [(cell, "", "服务号"), (item, "search_item_课程群A", "课程群A")]
        self.assertEqual(ax.official_search_hits(twice, "课程群A"), [5, 7])
        wrong_aid = [(cell, "", "公众号"), (item, "search_item_x", "课程群A")]
        self.assertEqual(ax.official_search_hits(wrong_aid, "课程群A"), [])

    # 2026-10-28 leftover: 示例大学 is the 11th of 25 followed 公众号 results.
    CELL, ITEM = "mmui::XTableCell", "mmui::SearchContentCellView"

    def rows(self, *spec):
        out = []
        for text in spec:
            if text.startswith("#"):
                out.append((self.CELL, "", text[1:]))
            else:
                out.append((self.ITEM, "search_item_" + text, text))
        return out

    def test_layout_footer_keeps_section_and_reports_more(self):
        first = self.rows("#联系人", "示例大学 钱二", "#查看全部(42)", "#群聊", "示例校友会群",
                          "#查看全部(70)", "#公众号", "示例大学学生会", "示例大学数学学院", "示例大学未来技术学院",
                          "#查看全部(25)", "#服务号", "示例大学财务处")
        layout = ax.official_search_layout(first, "示例大学")
        self.assertEqual(layout["hits"], [])
        self.assertEqual(layout["more"], [(10, "公众号")])
        self.assertFalse(layout["pastOfficial"])
        # the old reader treats footers as headers; the expanded list keeps the section across 收起
        tail = self.rows("#公众号", "示例大学教务处", "示例大学", "#收起", "#服务号", "示例大学财务处",
                         "#查看全部(5)", "#最近使用过的小程序", "#", "#聊天记录")
        layout = ax.official_search_layout(tail, "示例大学")
        self.assertEqual(layout["hits"], [2])
        self.assertEqual(layout["more"], [(6, "服务号")])
        self.assertTrue(layout["pastOfficial"])

    def test_layout_inherits_section_after_header_scrolled_away(self):
        known = {}
        top = self.rows("#公众号", "示例大学学生会", "示例大学数学学院", "示例大学理学院", "示例大学宣怀学院")
        self.assertEqual(ax.official_search_layout(top, "示例大学", known)["hits"], [])
        scrolled = self.rows("示例大学理学院", "示例大学宣怀学院", "示例大学教务处", "示例大学", "示例大学招生办")
        # without the earlier snapshot nothing above the first header has a section
        self.assertEqual(ax.official_search_layout(scrolled, "示例大学")["hits"], [])
        self.assertEqual(ax.official_search_hits(scrolled, "示例大学"), [])
        self.assertEqual(ax.official_search_layout(scrolled, "示例大学", known)["hits"], [3])
        self.assertEqual(known["search_item_示例大学"], {"公众号"})

    def test_layout_refuses_ambiguous_or_foreign_inheritance(self):
        known = {"search_item_示例大学理学院": {"公众号", "联系人"}}
        scrolled = self.rows("示例大学理学院", "示例大学")
        self.assertEqual(ax.official_search_layout(scrolled, "示例大学", known)["hits"], [])
        known = {"search_item_示例大学理学院": {"联系人"}}
        self.assertEqual(ax.official_search_layout(scrolled, "示例大学", known)["hits"], [])
        # a contact with the same display name never counts, even when it was seen first
        known = {}
        contacts = self.rows("#联系人", "示例大学")
        ax.official_search_layout(contacts, "示例大学", known)
        later = self.rows("示例大学", "#公众号", "示例大学学生会")
        self.assertEqual(ax.official_search_layout(later, "示例大学", known)["hits"], [])

    def test_layout_two_exact_rows_in_view_are_both_reported(self):
        both = self.rows("#公众号", "示例大学", "#服务号", "示例大学")
        self.assertEqual(ax.official_search_layout(both, "示例大学")["hits"], [1, 3])


class FindSearchItemTests(unittest.TestCase):
    """_OfficialProfile._find_search_item over scripted search-list snapshots."""

    def make(self, frames, in_view=lambda c: True):
        prof = ax._OfficialProfile.__new__(ax._OfficialProfile)
        prof.name, prof.extra, prof.stage = "示例大学", {}, "official_search"
        prof.search_list = object()
        clicks, wheels = [], []
        state = {"i": 0}

        def entries():
            frame = frames[min(state["i"], len(frames) - 1)]
            return [e for e, _ in frame], [c for _, c in frame]

        prof._search_entries = entries
        prof._row_in_view = in_view
        prof._wheel_target = lambda: (7, 1, 2)
        prof.bw = types.SimpleNamespace(_post_control_click=lambda c: (clicks.append(c), state.__setitem__("i", state["i"] + 1)))

        def wheel(hwnd, x, y, direction, notches):
            wheels.append((hwnd, direction, notches))
            state["i"] += 1

        return prof, clicks, wheels, wheel

    @staticmethod
    def frame(*spec):
        out = []
        for text in spec:
            if text.startswith("#"):
                out.append((("mmui::XTableCell", "", text[1:]), "cell:" + text[1:]))
            else:
                out.append((("mmui::SearchContentCellView", "search_item_" + text, text), "item:" + text))
        return out

    def run_find(self, prof, wheel):
        with mock.patch.object(ax, "_post_wheel_delta", wheel), \
                mock.patch.object(ax.time, "sleep", lambda s: None), \
                mock.patch.object(ax, "OFFICIAL_SEARCH_SETTLE_S", 0.0):
            return prof._find_search_item()

    def test_first_page_hit_needs_no_scroll(self):
        frames = [self.frame("#公众号", "示例大学", "示例大学学生会")]
        prof, clicks, wheels, wheel = self.make(frames)
        self.assertEqual(self.run_find(prof, wheel), "item:示例大学")
        self.assertEqual((clicks, wheels), ([], []))

    def test_expands_official_section_then_scrolls_to_the_row(self):
        frames = [
            self.frame("#群聊", "某群", "#查看全部(70)", "#公众号", "示例大学学生会", "示例大学数学学院",
                       "示例大学未来技术学院", "#查看全部(25)"),
            self.frame("#公众号", "示例大学学生会", "示例大学数学学院", "示例大学理学院"),
            self.frame("示例大学理学院", "示例大学教务处", "示例大学", "示例大学招生办"),
        ]
        prof, clicks, wheels, wheel = self.make(frames)
        self.assertEqual(self.run_find(prof, wheel), "item:示例大学")
        self.assertEqual(clicks, ["cell:查看全部(25)"])  # never 查看全部(70) of 群聊
        self.assertEqual(wheels, [(7, +1, ax.OFFICIAL_SEARCH_WHEEL_NOTCHES)])
        self.assertEqual(prof.extra["searchExpanded"], ["公众号"])

    def test_partially_visible_row_is_scrolled_into_view_first(self):
        frames = [self.frame("#公众号", "示例大学学生会", "示例大学"),
                  self.frame("示例大学学生会", "示例大学", "示例大学教务处")]
        seen = {"n": 0}

        def in_view(control):
            if control == "item:示例大学":
                seen["n"] += 1
                return seen["n"] > 2  # cut off by the list edge in the first frame
            return True

        prof, clicks, wheels, wheel = self.make(frames, in_view)
        self.assertEqual(self.run_find(prof, wheel), "item:示例大学")
        self.assertEqual(len(wheels), 1)

    def test_not_found_after_official_sections_and_at_list_end(self):
        frames = [self.frame("#公众号", "示例大学学生会", "#服务号", "示例大学财务处", "#聊天记录")]
        prof, clicks, wheels, wheel = self.make(frames)
        with self.assertRaises(ax.UiStepError) as cm:
            self.run_find(prof, wheel)
        self.assertIn("not found", str(cm.exception))
        self.assertEqual((clicks, wheels), ([], []))
        stuck = [self.frame("#联系人", "示例大学 钱二")]
        prof, clicks, wheels, wheel = self.make(stuck)
        with self.assertRaises(ax.UiStepError):
            self.run_find(prof, wheel)
        self.assertEqual(len(wheels), 1)  # one wheel, the list did not move: end

    def test_two_exact_rows_refuse(self):
        frames = [self.frame("#公众号", "示例大学", "#服务号", "示例大学")]
        prof, clicks, wheels, wheel = self.make(frames)
        with self.assertRaises(ax.UiStepError) as cm:
            self.run_find(prof, wheel)
        self.assertIn("ambiguous", str(cm.exception))


class FakeOfficialProfile:
    instances = []
    menu = ["私信", "推荐给朋友", "取消星标", "不再关注"]
    on_invoke = None
    fail_at = None

    def __init__(self, bw, row, name, timings, extra):
        self.name, self.extra = name, extra
        self.invoked = []
        self.closed = 0
        FakeOfficialProfile.instances.append(self)

    def open_account(self):
        if self.fail_at == "open":
            raise ax.UiStepError("the official account window did not open", "official_open")
        return "brand"

    def open_profile(self, brand):
        assert brand == "brand"

    def open_menu(self):
        self.extra["menuItems"] = list(self.menu)
        return [FakeItem(n) for n in self.menu]

    def invoke(self, item, want):
        if item.Name != want:
            raise ax.UiStepError("menu item changed before click", "menu_item")
        self.extra["dispatched"] = True
        self.invoked.append(item.Name)
        if FakeOfficialProfile.on_invoke:
            FakeOfficialProfile.on_invoke(item.Name)

    def close(self):
        self.closed += 1
        return {"profileClosed": True, "accountWindowClosed": True}


class OfficialPinFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = FakeDB(self.tmp.name)
        self.db.add("gh_example00002", flag=2049, nick="课程群A", verify=8)
        self.db.add("gh_example00003", flag=2049, nick="示例笔记", verify=8, session=False)
        self.db.add("wxid_other", flag=2051, nick="Other")
        FakeOfficialProfile.instances.clear()
        FakeOfficialProfile.menu = ["私信", "推荐给朋友", "取消星标", "不再关注"]
        FakeOfficialProfile.on_invoke = None
        FakeOfficialProfile.fail_at = None
        for patcher in (mock.patch.object(ax, "BRIDGE", FakeBridge()),
                        mock.patch.dict(sys.modules, {"win32gui": fake_win32gui()}),
                        mock.patch.object(ax, "_OfficialProfile", FakeOfficialProfile),
                        mock.patch.object(ax, "_SessionList", side_effect=AssertionError("session list")),
                        mock.patch.object(ax, "_restore_foreground", lambda hwnd: True),
                        mock.patch.object(ax, "READBACK_TIMEOUT_S", 0.3),
                        mock.patch.object(ax, "READBACK_INTERVAL_S", 0.05)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_unstar_verified(self):
        FakeOfficialProfile.on_invoke = lambda name: self.db.set("gh_example00002", flag=1)
        result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertTrue(result["verified"], result)
        self.assertEqual((result["before"], result["after"], result["changed"]), (True, False, True))
        self.assertEqual(result["menuItem"], "取消星标")
        self.assertEqual(result["route"], "officialProfile")
        self.assertEqual(result["accountName"], "课程群A")
        self.assertNotIn("error", result)
        self.assertNotIn("dispatched", result)
        prof = FakeOfficialProfile.instances[-1]
        self.assertEqual((prof.invoked, prof.closed), (["取消星标"], 1))
        self.assertEqual(result["cleanup"], {"profileClosed": True, "accountWindowClosed": True})

    def test_account_without_session_row_still_works(self):
        FakeOfficialProfile.on_invoke = lambda name: self.db.set("gh_example00003", flag=1)
        result = ax.set_pin(self.db, {"chatId": "gh_example00003", "pinned": False})
        self.assertTrue(result["verified"], result)
        self.assertNotIn("notInSessionList", result)

    def test_state_mismatch_never_invokes(self):
        FakeOfficialProfile.menu = ["私信", "推荐给朋友", "设为星标", "不再关注"]
        result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertFalse(result["verified"])
        self.assertEqual(result["stage"], "menu_state")
        self.assertFalse(result["dispatchAttempted"])
        self.assertIsNone(result["menuItem"])
        self.assertEqual(FakeOfficialProfile.instances[-1].invoked, [])
        self.assertEqual(FakeOfficialProfile.instances[-1].closed, 1)

    def test_readback_timeout_reports_dispatch(self):
        result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertFalse(result["verified"])
        self.assertTrue(result["dispatchAttempted"])
        self.assertEqual(result["stage"], "readback")

    def test_side_effect_on_another_chat_is_not_verified(self):
        def flip(name):
            self.db.set("gh_example00002", flag=1)
            self.db.set("wxid_other", flag=3)
        FakeOfficialProfile.on_invoke = flip
        result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertFalse(result["verified"])
        self.assertEqual(result["unexpectedPinChanges"], ["wxid_other"])

    def test_open_failure_is_retryable_and_cleans_up(self):
        FakeOfficialProfile.fail_at = "open"
        result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertEqual(result["stage"], "official_open")
        self.assertFalse(result["dispatchAttempted"])
        self.assertEqual(FakeOfficialProfile.instances[-1].closed, 1)

    def test_ambiguous_name_refused_before_ui(self):
        self.db.add("gh_dup", flag=1, nick="课程群A", verify=24)
        result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertEqual(result["stage"], "resolve")
        self.assertFalse(result["dispatchAttempted"])
        self.assertEqual(FakeOfficialProfile.instances, [])

    def test_noop_when_already_unstarred(self):
        self.db.set("gh_example00002", flag=1)
        result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertTrue(result["verified"])
        self.assertFalse(result["changed"])
        self.assertEqual(FakeOfficialProfile.instances, [])



# ---------------------------------------------------------------- leftovers 2026-10-28

class SectionMenuItemTests(unittest.TestCase):
    def test_section_proof(self):
        self.assertIsNone(ax.section_menu_item([MUTE], None))
        self.assertEqual(ax.section_menu_item([UNPIN, "标为未读", MUTE], "pinned"), UNPIN)
        self.assertEqual(ax.section_menu_item([PIN, "标为未读", MUTE], "unpinned"), PIN)
        for names, rule in (([PIN, MUTE], "pinned"), ([UNPIN, MUTE], "unpinned"),
                            ([MUTE], "pinned"), ([MUTE], "unpinned"),
                            ([UNPIN, PIN, MUTE], "pinned"), ([UNPIN, UNPIN, MUTE], "pinned"),
                            ([UNPIN + " ", MUTE], "pinned"), ([UNPIN, MUTE], "elsewhere")):
            with self.assertRaises(ax.UiStepError) as ctx:
                ax.section_menu_item(names, rule)
            self.assertEqual(ctx.exception.stage, "menu_section")

    def test_mute_chooser_with_section(self):
        names = [UNPIN, "标为未读", MUTE, "独立窗口显示", "不显示", "删除"]
        self.assertEqual(names[ax.choose_mute_menu_item(names, True, "pinned")], MUTE)
        self.assertEqual(names[ax.choose_mute_menu_item(names, True)], MUTE)
        with self.assertRaises(ax.UiStepError):
            ax.choose_mute_menu_item(names, True, "unpinned")


class PinnedMarkSecondLineTests(unittest.TestCase):
    def test_only_the_line_after_the_title_counts(self):
        self.assertTrue(ax.cell_shows_pinned("示例用户\n已置顶\nhi\n18:00"))
        self.assertTrue(ax.cell_shows_pinned("a\n 已置顶 "))
        # a later line is message preview / time, whatever it says
        self.assertFalse(ax.cell_shows_pinned("示例用户\nAI 时代\n已置顶\n18:00"))
        self.assertFalse(ax.cell_shows_pinned("a\n[2条] x\n已置顶"))
        self.assertTrue(ax.section_cell_filter("unpinned")("a\nhello\n已置顶"))
        self.assertFalse(ax.section_cell_filter("pinned")("a\nhello\n已置顶"))


class MuteSectionFlowTests(MenuFlowBase):
    """set_mute with a same-title twin in the other section (menu must prove it)."""

    SELF = "wxid_owner0000001"

    def setUp(self):
        super().setUp()
        FakeSessionList.instances.clear()
        finder = mock.patch.object(ax, "_find_session_cell", lambda *a, **k: FakeCell("示例用户"))
        finder.start()
        self.addCleanup(finder.stop)
        self.db.add(self.SELF, flag=2049, nick="示例用户", ts=5)
        self.db.add("gh_example00001", flag=3, nick="示例用户", verify=8, ts=9)
        self.db.add("wxid_friend000003", flag=2051, remark="王五 某大 ABC 课程群B", nick="aWEI")
        self.db.add("wxid_friend000001", flag=3, remark="王五 某大 ABC 课程群B", nick="away")
        self.db.add("wxid_solo", flag=3, nick="Solo")

    def mute(self, chat, muted=True):
        return ax.set_mute(self.db, {"chatId": chat, "muted": muted, "explicitUserCommand": True})

    def menu_clicks(self):
        return [c for c in self.clicks if c[0] == 900]

    def test_pinned_target_muted_when_menu_offers_unpin(self):
        self.menu = [UNPIN, "标为未读", MUTE, "独立窗口显示", "不显示", "删除"]
        self.on_item = lambda name: self.db.set(self.SELF, flag=2049 | ax.PERSON_MUTE_FLAG)
        result = self.mute(self.SELF)
        self.assertTrue(result["verified"], result)
        self.assertEqual((result["sectionRule"], result["sectionMenuItem"]), ("pinned", UNPIN))
        self.assertEqual(self.menu_clicks(), [(900, MUTE, False)])
        check = FakeSessionList.instances[-1].cell_ok
        self.assertTrue(check("示例用户\n已置顶\nhi"))
        self.assertFalse(check("示例用户\nAI 时代\n已置顶"))

    def test_twin_menu_in_other_section_is_refused_without_click(self):
        self.menu = [PIN, "标为未读", MUTE, "独立窗口显示", "不显示", "删除"]  # the unpinned twin's menu
        self.on_item = lambda name: self.fail("menu item clicked")
        result = self.mute(self.SELF)
        self.assertFalse(result["verified"])
        self.assertEqual(result["stage"], "menu_section")
        self.assertFalse(result["dispatchAttempted"])
        self.assertIsNone(result["menuItem"])
        self.assertEqual(self.menu_clicks(), [])
        self.assertEqual(self.closed, [900])

    def test_menu_without_pin_item_is_refused(self):
        self.menu = ["标为未读", MUTE, "独立窗口显示", "不显示", "删除"]
        result = self.mute(self.SELF)
        self.assertEqual(result["stage"], "menu_section")
        self.assertEqual(self.menu_clicks(), [])

    def test_unpinned_target_with_pinned_twin(self):
        self.menu = [UNPIN, "标为未读", MUTE, "独立窗口显示", "不显示", "删除"]
        result = self.mute("wxid_friend000001")
        self.assertEqual(result["stage"], "menu_section")
        self.assertEqual(self.menu_clicks(), [])
        self.clicks.clear()
        self.closed.clear()
        self.menu = [PIN, "标为未读", MUTE, "独立窗口显示", "不显示", "删除"]
        self.on_item = lambda name: self.db.set("wxid_friend000001", flag=3 | ax.PERSON_MUTE_FLAG)
        result = self.mute("wxid_friend000001")
        self.assertTrue(result["verified"], result)
        self.assertEqual((result["sectionRule"], result["sectionMenuItem"]), ("unpinned", PIN))

    def test_unmute_also_needs_the_proof(self):
        self.db.set(self.SELF, flag=2049 | ax.PERSON_MUTE_FLAG)
        self.menu = [PIN, "标为未读", UNMUTE, "独立窗口显示", "不显示", "删除"]
        result = self.mute(self.SELF, muted=False)
        self.assertEqual(result["stage"], "menu_section")
        self.assertEqual(self.menu_clicks(), [])

    def test_unique_title_needs_no_pin_item(self):
        self.menu = ["标为未读", MUTE, "独立窗口显示", "不显示", "删除"]
        self.on_item = lambda name: self.db.set("wxid_solo", flag=3 | ax.PERSON_MUTE_FLAG)
        result = self.mute("wxid_solo")
        self.assertTrue(result["verified"], result)
        self.assertNotIn("sectionRule", result)
        self.assertNotIn("sectionMenuItem", result)


class _Ctl:
    """Minimal UIA control for the official-profile tests."""

    def __init__(self, ctype, name="", cls="", children=(), rid=None, aid=""):
        self.ControlTypeName, self.Name, self.ClassName = ctype, name, cls
        self.AutomationId = aid
        self.children = list(children)
        self.rid = rid

    def GetChildren(self):
        return list(self.children)

    def GetRuntimeId(self):
        if self.rid is None:
            raise RuntimeError("no runtime id")
        return list(self.rid)


def _tab(rid, name=""):
    return _Ctl("PaneControl", name, ax.APPEX_TAB_CLASS, rid=rid,
                children=[_Ctl("ButtonControl", "重新加载", "ReloadButton"),
                          _Ctl("ButtonControl", "更多", "AppMenuButton"),
                          _Ctl("ButtonControl", ax.APPEX_TAB_CLOSE, "ImageButton")])


class _AppexWorld:
    """WeChatAppEx windows: hwnd -> {"tabs": [...], "pages": [...]}."""

    def __init__(self, test, windows):
        self.windows = windows
        self.invoked = []
        for name, value in (("_appex_windows", lambda: list(self.windows)),
                            ("_appex_tabs", lambda h: list(self.windows[h]["tabs"])),
                            ("_appex_page_names", lambda h: list(self.windows[h]["pages"])),
                            ("_visible", lambda h: h in self.windows),
                            ("_wait_gone", lambda h, t: h not in self.windows),
                            ("_invoke", self.invoke)):
            patcher = mock.patch.object(ax, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)
        patcher = mock.patch.object(ax.time, "sleep", lambda s: None)
        patcher.start()
        test.addCleanup(patcher.stop)

    def invoke(self, button):
        self.invoked.append(button)
        for hwnd, win in list(self.windows.items()):
            for tab in list(win["tabs"]):
                if button in tab.children:
                    win["tabs"].remove(tab)
                    win["pages"] = ["其他页面"] if win["tabs"] else []
                    if not win["tabs"]:
                        del self.windows[hwnd]
                    return


class OfficialProfileCloseTests(unittest.TestCase):
    NAME = "示例大学"

    def profile(self, hwnd, before):
        prof = ax._OfficialProfile(None, {}, self.NAME, {}, {})
        prof.home_clicked = True
        prof.appex_hwnd = hwnd
        prof.appex_tabs_before = before
        return prof

    def test_new_window_with_only_our_tab_is_closed(self):
        world = _AppexWorld(self, {91: {"tabs": [_tab((42, 7))], "pages": [self.NAME]}})
        cleanup = self.profile(91, {}).close()
        self.assertEqual(len(world.invoked), 1)
        self.assertTrue(cleanup["profileClosed"])
        self.assertTrue(cleanup["profileWindowClosed"])
        self.assertTrue(cleanup["profileWindowNew"])
        self.assertEqual(cleanup["leftOpen"], [])

    def test_existing_window_closes_only_the_tab_this_call_opened(self):
        mine, theirs = _tab((42, 8)), _tab((42, 3))
        world = _AppexWorld(self, {77: {"tabs": [theirs, mine], "pages": [self.NAME]}})
        cleanup = self.profile(77, {77: [(42, 3)]}).close()
        self.assertEqual(world.invoked, [mine.children[2]])
        self.assertEqual(world.windows[77]["tabs"], [theirs])
        self.assertTrue(cleanup["profileClosed"])
        self.assertTrue(cleanup["profileWindowKept"])
        self.assertFalse(cleanup["profileWindowNew"])
        self.assertEqual((cleanup["profileTabsBefore"], cleanup["profileTabsNow"],
                          cleanup["profileTabsAfter"]), (1, 2, 1))
        self.assertEqual(cleanup["leftOpen"], [])

    def test_two_new_tabs_close_nothing_and_say_so(self):
        world = _AppexWorld(self, {77: {"tabs": [_tab((42, 3)), _tab((42, 8)), _tab((42, 9))],
                                        "pages": [self.NAME]}})
        cleanup = self.profile(77, {77: [(42, 3)]}).close()
        self.assertEqual(world.invoked, [])
        self.assertFalse(cleanup["profileClosed"])
        self.assertIn("2 new tabs", cleanup["profileLeftOpenReason"])
        self.assertEqual(cleanup["leftOpen"], ["profilePage"])

    def test_unknown_runtime_ids_never_pick_a_user_tab(self):
        world = _AppexWorld(self, {77: {"tabs": [_tab(None), _tab(None)], "pages": [self.NAME]}})
        cleanup = self.profile(77, {77: [None]}).close()
        self.assertEqual(world.invoked, [])
        self.assertEqual(cleanup["leftOpen"], ["profilePage"])

    def test_existing_window_not_showing_the_account_page_is_left(self):
        world = _AppexWorld(self, {77: {"tabs": [_tab((42, 3)), _tab((42, 8))], "pages": ["别的页面"]}})
        cleanup = self.profile(77, {77: [(42, 3)]}).close()
        self.assertEqual(world.invoked, [])
        self.assertIn("no longer shows", cleanup["profileLeftOpenReason"])
        self.assertEqual(cleanup["leftOpen"], ["profilePage"])

    def test_tab_title_when_exposed_must_be_the_account(self):
        world = _AppexWorld(self, {77: {"tabs": [_tab((42, 3)), _tab((42, 8), "示例大学学生会")],
                                        "pages": [self.NAME]}})
        cleanup = self.profile(77, {77: [(42, 3)]}).close()
        self.assertEqual(world.invoked, [])
        self.assertEqual(cleanup["leftOpen"], ["profilePage"])
        world.windows[77]["tabs"][1].Name = self.NAME
        cleanup = self.profile(77, {77: [(42, 3)]}).close()
        self.assertEqual(len(world.invoked), 1)
        self.assertEqual(cleanup["leftOpen"], [])

    def test_tab_that_does_not_close_is_reported(self):
        world = _AppexWorld(self, {77: {"tabs": [_tab((42, 3)), _tab((42, 8))], "pages": [self.NAME]}})
        with mock.patch.object(ax, "_invoke", lambda button: None), \
                mock.patch.object(ax, "APPEX_TAB_CLOSE_TIMEOUT_S", 0.0):
            cleanup = self.profile(77, {77: [(42, 3)]}).close()
        self.assertFalse(cleanup["profileClosed"])
        self.assertEqual(cleanup["profileLeftOpenReason"], "the profile tab did not close")
        self.assertEqual(cleanup["leftOpen"], ["profilePage"])

    def test_page_never_identified(self):
        world = _AppexWorld(self, {77: {"tabs": [_tab((42, 3)), _tab((42, 8))], "pages": [""]}})
        cleanup = self.profile(0, {77: [(42, 3)]}).close()
        self.assertEqual(world.invoked, [])
        self.assertEqual((cleanup["profileClosed"], cleanup["profileNewTabs"]), (False, 1))
        self.assertEqual(cleanup["leftOpen"], ["profilePage"])
        world.windows[77]["tabs"].pop()
        cleanup = self.profile(0, {77: [(42, 3)]}).close()
        self.assertEqual(cleanup["profileOpened"], False)
        self.assertEqual(cleanup["leftOpen"], [])

    def test_nothing_reported_before_the_home_click(self):
        _AppexWorld(self, {77: {"tabs": [_tab((42, 3))], "pages": ["x"]}})
        prof = ax._OfficialProfile(None, {}, self.NAME, {}, {})
        self.assertEqual(prof.close(), {"leftOpen": []})


class _FakeSearch:
    def __init__(self):
        self.values = []

    def GetValuePattern(self):
        return self

    def SetValue(self, value):
        self.values.append(value)


class OfficialOpenAccountSearchTests(unittest.TestCase):
    """search_used stays set until the account window is confirmed (review a)."""

    NAME = "课程群A"

    def setUp(self):
        self.tops = [5]
        win32gui = fake_win32gui()
        win32gui.GetWindowText = lambda hwnd: self.NAME if hwnd == 9 else "微信"
        brand = _Ctl("GroupControl", "", "mmui::ChatTitleBarChatBrandView",
                     children=[_Ctl("TextControl", self.NAME, "mmui::XTextView")])
        auto = types.ModuleType("uiautomation")
        auto.ControlFromHandle = lambda hwnd: _Ctl("WindowControl", children=[brand])
        window = types.SimpleNamespace(NativeWindowHandle=5)
        for patcher in (mock.patch.dict(sys.modules, {"win32gui": win32gui, "uiautomation": auto}),
                        mock.patch.object(ax, "_attach", lambda bw: (object(), window)),
                        mock.patch.object(ax, "_weixin_top_windows", lambda: list(self.tops)),
                        mock.patch.object(ax, "OFFICIAL_OPEN_TIMEOUT_S", 0.05),
                        mock.patch.object(ax.time, "sleep", lambda s: None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.search = _FakeSearch()
        self.clicked = []
        bw = types.SimpleNamespace(_post_control_click=lambda c: self.clicked.append(c))
        self.prof = ax._OfficialProfile(bw, {}, self.NAME, {}, {})
        self.prof._search_box = lambda: self.search
        self.prof._find_search_item = lambda: "item"

    def test_failure_at_official_open_still_clears_the_search_box(self):
        with self.assertRaises(ax.UiStepError) as ctx:
            self.prof.open_account()
        self.assertEqual(ctx.exception.stage, "official_open")
        self.assertEqual(self.clicked, ["item"])
        self.assertTrue(self.prof.search_used)
        cleanup = self.prof.close()
        self.assertEqual(self.search.values, [self.NAME, ""])
        self.assertTrue(cleanup["searchCleared"])
        self.assertEqual(cleanup["leftOpen"], [])

    def test_confirmed_window_releases_the_search_box(self):
        self.prof._find_search_item = lambda: (self.tops.append(9), "item")[1]
        brand = self.prof.open_account()
        self.assertEqual(brand.ClassName, "mmui::ChatTitleBarChatBrandView")
        self.assertFalse(self.prof.search_used)
        self.assertTrue(self.prof.account_opened)
        with mock.patch.object(ax, "_visible", lambda h: False):
            cleanup = self.prof.close()
        self.assertEqual(self.search.values, [self.NAME])
        self.assertNotIn("searchCleared", cleanup)
        self.assertEqual(cleanup["leftOpen"], [])

    def test_failed_search_clear_is_reported(self):
        with self.assertRaises(ax.UiStepError):
            self.prof.open_account()

        def broken(value):
            raise RuntimeError("editor gone")
        self.search.SetValue = broken
        cleanup = self.prof.close()
        self.assertFalse(cleanup["searchCleared"])
        self.assertEqual(cleanup["leftOpen"], ["searchQuery"])


class OfficialOpenProfileTabTests(unittest.TestCase):
    """open_profile in a browser window that was already open, then close()."""

    NAME = "示例大学"

    def test_snapshot_then_close_only_the_new_tab(self):
        theirs, mine = _tab((42, 3)), _tab((42, 8))
        world = _AppexWorld(self, {77: {"tabs": [theirs], "pages": ["用户自己的页面"]}})
        doc = _Ctl("DocumentControl", self.NAME, children=[
            _Ctl("GroupControl", "", "js_profile_dropdown other"),
            _Ctl("GroupControl", "", ax.OFFICIAL_NICK_CLASS,
                 children=[_Ctl("TextControl", self.NAME)])])
        auto = types.ModuleType("uiautomation")
        auto.ControlFromHandle = lambda hwnd: _Ctl("PaneControl", children=[doc])

        def home_click(hwnd, control, right=False):
            self.assertEqual(control.Name, ax.OFFICIAL_HOME_BUTTON)
            world.windows[77]["tabs"].append(mine)
            world.windows[77]["pages"] = [self.NAME]

        brand = _Ctl("GroupControl", children=[_Ctl("ButtonControl", ax.OFFICIAL_HOME_BUTTON)])
        with mock.patch.dict(sys.modules, {"uiautomation": auto}), \
                mock.patch.object(ax, "_post_click", home_click):
            prof = ax._OfficialProfile(None, {}, self.NAME, {}, {})
            prof.account_hwnd = 12
            prof.open_profile(brand)
            self.assertEqual(prof.appex_tabs_before, {77: [(42, 3)]})
            self.assertFalse(prof.appex_new)
            cleanup = prof.close()
        self.assertEqual(world.invoked, [mine.children[2]])
        self.assertEqual(world.windows[77]["tabs"], [theirs])
        self.assertTrue(cleanup["profileClosed"])
        self.assertTrue(cleanup["accountWindowPreexisting"])
        self.assertEqual(cleanup["leftOpen"], [])


class OfficialLeftOpenResultTests(OfficialPinFlowTests):
    def test_left_open_is_surfaced_in_the_result(self):
        FakeOfficialProfile.on_invoke = lambda name: self.db.set("gh_example00002", flag=1)
        with mock.patch.object(FakeOfficialProfile, "close",
                               lambda self: {"profileClosed": False, "leftOpen": ["profilePage"]}):
            result = ax.set_pin(self.db, {"chatId": "gh_example00002", "pinned": False})
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["leftOpen"], ["profilePage"])


if __name__ == "__main__":
    unittest.main()
