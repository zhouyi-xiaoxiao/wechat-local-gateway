"""Tests for agentx_ui.preflight (P8, 2026-11-09).

Pure decision logic over fakes: no test touches the Weixin UI, every Windows
module and UI helper is replaced.  The module under test is found next to
this file (../agentx_ui.py, ../app/agentx_ui.py) or via AGENTX_UI_PATH.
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
_CANDIDATES = [os.environ.get("AGENTX_UI_PATH") or "", ROOT.parent / "agentx_ui.py",
               ROOT.parent / "app" / "agentx_ui.py"]
TARGET = next(pathlib.Path(p) for p in _CANDIDATES if p and pathlib.Path(p).is_file())
SPEC = importlib.util.spec_from_file_location("agentx_ui_preflight_under_test", TARGET)
ax = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ax)

PIN, UNPIN, MUTE, UNMUTE = "置顶", "取消置顶", "消息免打扰", "允许消息通知"
OWNER = "wxid_owner0000001"
OFFICIAL = "gh_example00001"


class FakeDB:
    def __init__(self, directory):
        d = pathlib.Path(directory)
        self.contact, self.session = d / "contact.db", d / "session.db"
        self._db_files = [("contact\\contact.db", str(self.contact), None),
                          ("session\\session.db", str(self.session), None)]
        self.unkeyed = []
        conn = sqlite3.connect(self.contact)
        conn.execute("CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, alias TEXT, flag INTEGER, "
                     "remark TEXT, nick_name TEXT, description TEXT, local_type INTEGER, "
                     "chat_room_notify INTEGER DEFAULT 0, extra_buffer BLOB, verify_flag INTEGER DEFAULT 0)")
        conn.execute("CREATE TABLE contact_label (label_id_ INTEGER, label_name_ TEXT, sort_order_ INTEGER)")
        for label_id, name in sorted(ax.FROZEN_LABELS.items()):
            conn.execute("INSERT INTO contact_label VALUES(?,?,?)", (label_id, name, label_id))
        conn.commit()
        conn.close()
        conn = sqlite3.connect(self.session)
        conn.execute("CREATE TABLE SessionTable (username TEXT, unread_count INTEGER, is_hidden INTEGER, "
                     "sort_timestamp INTEGER DEFAULT 0)")
        conn.commit()
        conn.close()

    def get_self_info(self):
        return {"username": OWNER}

    def add(self, username, *, flag=3, remark="", nick="", desc="", local_type=1, session=True,
            unread=0, notify=1, extra=b"", verify=0, ts=0):
        conn = sqlite3.connect(self.contact)
        conn.execute("INSERT INTO contact(username, alias, flag, remark, nick_name, description, local_type, "
                     "chat_room_notify, extra_buffer, verify_flag) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (username, "", flag, remark, nick, desc, local_type, notify, extra, verify))
        conn.commit()
        conn.close()
        if session:
            conn = sqlite3.connect(self.session)
            conn.execute("INSERT INTO SessionTable VALUES(?,?,?,?)", (username, unread, 0, ts))
            conn.commit()
            conn.close()

    def set(self, username, **cols):
        conn = sqlite3.connect(self.contact)
        for key, value in cols.items():
            conn.execute(f"UPDATE contact SET {key}=? WHERE username=?", (value, username))
        conn.commit()
        conn.close()

    def _open(self, rel):
        path = self.contact if rel.endswith("contact.db") else self.session
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn


class World:
    """What the fake Weixin shows: open chat, input draft, top-level windows."""

    def __init__(self, chat="Bravo"):
        self.chat = chat
        self.draft = ""
        self.tops = [5]
        self.appex = []
        self.nav = []
        self.typed = []
        self.list = ("文件传输助手", "Alpha", "Bravo")


class FakeValue:
    def __init__(self, value, world=None):
        self.Value = value
        self.world = world

    def SetValue(self, value):
        raise AssertionError(f"preflight typed {value!r}")


class FakeInput:
    def __init__(self, world):
        self.world = world
        self.Name = world.chat

    def GetValuePattern(self):
        return FakeValue(self.world.draft)


class FakeDriver:
    def __init__(self, world):
        self.world = world

    def _chat_input(self, window):
        return None if self.world.chat is None else FakeInput(self.world)


class PFBridge:
    def __init__(self, world, targets):
        self.world, self.targets = world, targets

    def resolve_send_target(self, db, username, *, allow_id_search=False):
        if username not in self.targets:
            raise ValueError("unknown receiver")
        return dict(self.targets[username])

    def _chat_input_title(self, name):
        return str(name or "")

    def _open_chat_window_message(self, driver, window, target):
        self.world.nav.append(target["expectedName"])
        self.world.chat = target["expectedName"]
        return True

    def _group_target_matches(self, title, target):
        return ax.first_line(title) == target.get("groupTitle")

    def _group_identity_names(self, target):
        return []

    def _latest_sort_sequence(self, db, receiver):
        return 10, None

    def _restore_foreground(self, hwnd):
        return True


def fake_win32gui():
    module = types.ModuleType("win32gui")
    module.GetForegroundWindow = lambda: 4242
    module.IsWindow = lambda hwnd: True
    return module


TARGETS = {
    "filehelper": {"query": "文件传输助手", "expectedName": "文件传输助手", "functionItem": True},
    "wxid_a": {"query": "Alpha", "expectedName": "Alpha", "uniqueDisplay": True},
    "wxid_b": {"query": "Bravo", "expectedName": "Bravo", "uniqueDisplay": True},
    OWNER: {"query": "示例用户", "expectedName": "示例用户", "alwaysSearch": True},
    "1@chatroom": {"query": "1@chatroom", "expectedName": "G1", "isGroup": True, "groupTitle": "G1",
                   "alwaysSearch": True, "identityConflict": None},
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = FakeDB(self.tmp.name)
        self.db.add("filehelper", flag=2051, nick="文件传输助手", ts=9)
        self.db.add("wxid_a", flag=3, nick="Alpha", desc="desc A", ts=8)
        self.db.add("wxid_b", flag=3, nick="Bravo", ts=7)
        self.db.add(OWNER, flag=2049, nick="示例用户", ts=6)
        self.db.add(OFFICIAL, flag=3, nick="示例用户的号", verify=8, session=False)
        self.db.add("1@chatroom", flag=2, nick="G1", local_type=2, ts=5)
        self.world = World()
        self.bridge = PFBridge(self.world, TARGETS)
        self.window = types.SimpleNamespace(NativeWindowHandle=5)
        patches = [
            mock.patch.object(ax, "BRIDGE", self.bridge),
            mock.patch.dict(sys.modules, {"win32gui": fake_win32gui()}),
            mock.patch.object(ax, "_attach", lambda bw: (FakeDriver(self.world), self.window)),
            mock.patch.object(ax, "_weixin_top_windows", lambda: list(self.world.tops)),
            mock.patch.object(ax, "_appex_windows", lambda: list(self.world.appex)),
            mock.patch.object(ax, "_restore_foreground", lambda hwnd: True),
            mock.patch.object(ax, "_mention_pickers", lambda: []),
            mock.patch.object(ax, "_post_chars", self.no_typing),
            mock.patch.object(ax, "PREFLIGHT_SETTLE_S", 0.0),
            mock.patch.object(ax, "PREFLIGHT_WINDOW_SETTLE_S", 0.0),
            mock.patch.object(ax._PreflightFrame, "list_view", lambda frame: tuple(self.world.list)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def no_typing(self, hwnd, text):
        raise AssertionError(f"preflight typed {text!r}")

    def check(self, result, name):
        hits = [c for c in result["checks"] if c["name"] == name]
        self.assertEqual(len(hits), 1, (name, result))
        return hits[0]

    def assertShape(self, result):
        self.assertEqual(set(result) >= {"ok", "op", "stage", "checks", "changed"}, True, result)
        self.assertIs(result["changed"], False)
        for c in result["checks"]:
            self.assertEqual(set(c), {"name", "ok", "detail"})
        self.assertEqual(ax._ESC_FORBIDDEN, set())


# ---------------------------------------------------------------- validation

class ValidationTests(Base):
    def test_unknown_op_and_bad_targets(self):
        for payload, stage in (({"op": "delete"}, "validation"), (None, "validation"),
                               ({"op": "remark", "target": "1@chatroom"}, "validation"),
                               ({"op": "remark", "target": "filehelper"}, "validation"),
                               ({"op": "send_at", "target": "wxid_a"}, "validation"),
                               ({"op": "official_star", "target": "gh_other"}, "validation"),
                               ({"op": "pin", "target": "a b"}, "validation"),
                               ({"op": "pin", "target": "wxid_a"}, "validation"),
                               ({"op": "mute", "target": "1@chatroom"}, "validation"),
                               ({"op": "official_star", "depth": "search"}, "validation"),
                               ({"op": "pin", "target": 5}, "validation")):
            with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
                result = ax.preflight(self.db, payload)
            self.assertShape(result)
            self.assertFalse(result["ok"])
            self.assertEqual(result["stage"], stage, payload)

    def test_result_rules(self):
        report = ax._PreflightReport("pin")
        report.check("a", True)
        self.assertEqual((report.result("complete")["ok"], report.result("complete")["stage"]), (True, "complete"))
        report.check("b", False, "x" * 1000)
        out = report.result("complete")
        self.assertEqual((out["ok"], out["stage"]), (False, "b"))
        self.assertEqual(len(out["checks"][1]["detail"]), ax.PREFLIGHT_DETAIL_MAX)
        report.info["changed"] = True  # nothing may claim a change
        self.assertIs(report.result("complete")["changed"], False)


# ---------------------------------------------------------------- pin / mute

class FakeCell:
    ClassName = ax.SESSION_CELL_CLASS

    def __init__(self, name):
        self.Name = name


class FakeItem:
    def __init__(self, name):
        self.Name = name


class FakeSessionList:
    def __init__(self, bw, window):
        self.hwnd = 77
        self.cell_ok = None

    def locate(self, matches, want_pinned, deadline):
        return FakeCell("文件传输助手\n已置顶"), 1

    def fold_cell(self):
        return None

    def toggle_fold(self, deadline):
        return True

    def settle(self, timeout=2.0):
        return True

    def visible_match(self, matches):
        return FakeCell("文件传输助手\n已置顶")

    def seek(self, *a, **k):
        return FakeCell("x")

    def to_top(self):
        return None


class MenuPreflightTests(Base):
    def setUp(self):
        super().setUp()
        self.clicks, self.closed = [], []
        self.menu = [UNPIN, "标为已读", MUTE, "独立窗口显示", "不显示", "删除"]
        self.on_right_click = lambda: None
        for patcher in (
                mock.patch.object(ax, "_SessionList", FakeSessionList),
                mock.patch.object(ax, "_wait_new_top", self.wait_new_top),
                mock.patch.object(ax, "_menu_items", lambda hwnd: [FakeItem(n) for n in self.menu]),
                mock.patch.object(ax, "_post_click", self.post_click),
                mock.patch.object(ax, "_close_menu", self.close_menu),
                mock.patch.object(ax, "_wait_gone", lambda hwnd, timeout: True),
                mock.patch.object(ax, "_leftover_menus", lambda before: [])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def wait_new_top(self, before, timeout, accept=None):
        return [900] if 900 in self.world.tops else []

    def post_click(self, hwnd, control, right=False):
        self.clicks.append((hwnd, control.Name, right))
        if hwnd == 900:
            raise AssertionError("menu item clicked")
        if right:
            self.world.tops.append(900)
            self.on_right_click()

    def close_menu(self, hwnd):
        self.closed.append(hwnd)
        if hwnd in self.world.tops:
            self.world.tops.remove(hwnd)
        return True

    def test_pin_on_filehelper_proves_item_and_clicks_nothing(self):
        result = ax.preflight(self.db, {"op": "pin", "target": None})
        self.assertShape(result)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["stage"], result["target"]), ("complete", "filehelper"))
        self.assertEqual([c for c in self.clicks if c[0] == 900], [])
        self.assertEqual([c for c in self.clicks if c[2]], [(77, "文件传输助手\n已置顶", True)])
        self.assertEqual(self.closed, [900])
        for name in ("menuItem", "menuClosed", "sameChatOpen", "windowsAsFound", "dbUnchanged"):
            self.assertTrue(self.check(result, name)["ok"], name)
        self.assertEqual(result["details"]["probeItem"], UNPIN)

    def test_mute_on_filehelper(self):
        result = ax.preflight(self.db, {"op": "mute"})
        self.assertTrue(result["ok"], result)
        self.assertIn(MUTE, self.check(result, "dbState")["detail"])

    def test_menu_disagreeing_with_db_fails_closed_without_click(self):
        self.menu = [PIN, "标为已读", MUTE]  # DB says pinned, menu says unpinned
        result = ax.preflight(self.db, {"op": "pin"})
        self.assertShape(result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "menu_state")
        self.assertEqual(self.closed, [900])
        self.assertEqual([c for c in self.clicks if c[0] == 900], [])

    def test_unmuted_db_but_menu_offers_unmute(self):
        self.menu = [UNPIN, UNMUTE]
        result = ax.preflight(self.db, {"op": "mute"})
        self.assertEqual(result["stage"], "menu_state")

    def test_db_change_during_preflight_is_unsafe_state(self):
        self.on_right_click = lambda: self.db.set("wxid_b", flag=3 | ax.PIN_FLAG)
        result = ax.preflight(self.db, {"op": "pin"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "unsafe_state")
        self.assertIn("pinned", self.check(result, "dbUnchanged")["detail"])

    def test_menu_that_does_not_close_is_unsafe_state(self):
        with mock.patch.object(ax, "_close_menu", lambda hwnd: False):
            result = ax.preflight(self.db, {"op": "pin"})
        self.assertEqual(result["stage"], "unsafe_state")
        self.assertFalse(self.check(result, "menuClosed")["ok"])
        self.assertFalse(self.check(result, "windowsAsFound")["ok"])

    def test_other_targets_and_hidden_filehelper_never_touch_ui(self):
        self.db.add("wxid_gone", nick="Gone", session=False)
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            official = ax.preflight(self.db, {"op": "pin", "target": OFFICIAL})
            gone = ax.preflight(self.db, {"op": "mute", "target": "wxid_gone"})
            friend = ax.preflight(self.db, {"op": "pin", "target": "wxid_b"})
            explicit = None
            conn = sqlite3.connect(self.db.session)
            conn.execute("UPDATE SessionTable SET is_hidden=1 WHERE username='filehelper'")
            conn.commit()
            conn.close()
            explicit = ax.preflight(self.db, {"op": "mute", "target": "filehelper"})
        for result in (official, gone, friend):
            self.assertEqual(result["stage"], "validation", result)
            self.assertIn("filehelper", result["error"])
        self.assertEqual(explicit["stage"], "notInSessionList")
        self.assertEqual(self.clicks, [])

    def test_seek_is_capped_by_the_preflight_budget(self):
        seen = []
        real = ax._menu_write

        def spy(*a, **k):
            seen.append(k.get("seek_budget"))
            return real(*a, **k)
        with mock.patch.object(ax, "_menu_write", spy):
            result = ax.preflight(self.db, {"op": "pin"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(seen[0], ax.PREFLIGHT_SEEK_BUDGET_S)

    def test_session_list_moved_is_reported_not_hidden(self):
        self.world.list = ("Alpha", "Bravo", "Charlie")  # owner had scrolled down

        def scrolled_to_top():
            self.world.list = ("文件传输助手", "Alpha", "Bravo")
        self.on_right_click = scrolled_to_top
        result = ax.preflight(self.db, {"op": "pin"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "sessionListPosition")
        self.assertFalse(self.check(result, "sessionListPosition")["ok"])

    def test_attach_failure_reports_stage(self):
        with mock.patch.object(ax, "_attach", side_effect=ax.UiStepError("not ready", "native_preflight")):
            result = ax.preflight(self.db, {"op": "pin"})
        self.assertShape(result)
        self.assertEqual(result["stage"], "native_preflight")


    def test_probe_only_returns_before_click_and_closes(self):
        extra, timings = {}, {}
        out = ax._menu_write(self.db, "filehelper", ax.read_contact(self.db, "filehelper"),
                             choose=lambda n: ax.choose_pin_menu_item(n, False), item_name=UNPIN,
                             readback_ok=lambda r: self.fail("readback"), side_effects=lambda: self.fail("fx"),
                             timings=timings, extra=extra, probe_only=True)
        self.assertEqual(out, (None, None, None))
        self.assertFalse(extra["dispatched"])
        self.assertTrue(extra["menuClosed"])
        self.assertEqual(self.closed, [900])


# ---------------------------------------------------------------- Esc guard

class EscGuardTests(unittest.TestCase):
    def test_registered_main_window_never_gets_esc(self):
        posted = []
        win32gui = types.ModuleType("win32gui")
        win32gui.MapVirtualKey = lambda vk, kind: 1
        win32gui.PostMessage = lambda *a: posted.append(a)
        win32con = types.ModuleType("win32con")
        win32con.VK_ESCAPE, win32con.WM_KEYDOWN, win32con.WM_KEYUP = 27, 256, 257
        with mock.patch.dict(sys.modules, {"win32gui": win32gui, "win32con": win32con}):
            ax._ESC_FORBIDDEN.add(5)
            try:
                with self.assertRaises(ax.UiStepError) as ctx:
                    ax._post_escape(5)
                self.assertEqual(ctx.exception.stage, "esc_guard")
                ax._post_escape(900)  # a menu popup: allowed
            finally:
                ax._ESC_FORBIDDEN.discard(5)
        self.assertEqual([a[0] for a in posted], [900, 900])


# ---------------------------------------------------------------- profile dialog ops

class FakePopover:
    def __init__(self, owner):
        self.owner = owner
        self.hwnd = 61

    def search_edits(self):
        return [object()]

    def search(self, text):
        raise AssertionError("label search typed")

    def toggle(self, *a):
        raise AssertionError("label toggled")

    def scan_states(self):
        return dict(self.owner.label_states)

    def _list(self):
        return object()


class FakeEdit:
    def __init__(self, value):
        self.value = value

    def GetValuePattern(self):
        return FakeValue(self.value)


class FakeButton:
    ControlTypeName = "ButtonControl"

    def __init__(self, name, cls="mmui::XButton"):
        self.Name, self.ClassName = name, cls


class FakeDialog:
    """Stands in for _ProfileDialog; records what the preflight did."""

    instances = []
    remark = ""
    desc = "desc A"
    phones = []
    label_states = {}
    buttons = None
    close_result = None
    fail_at = None

    def __init__(self, bw, db, row, timings, extra):
        self.bw, self.row, self.extra = bw, row, extra
        self.calls = []
        self.keep_foreign_panel = False
        FakeDialog.instances.append(self)

    def open_profile_card(self):
        self.calls.append("card")
        if self.fail_at == "card":
            raise ax.UiStepError("chat info panel does not show exactly this contact", "chat_info")
        target = self.bw.resolve_send_target(None, self.row["username"])
        self.extra["chatNavigationRequired"] = bool(self.bw._open_chat_window_message(None, None, target))
        self.bw.world.tops.append(300)  # profile card
        return "card"

    def more_buttons(self, card):
        return [FakeButton(ax.PROFILE_MORE_BUTTON)]

    def open_dialog(self):
        self.calls.append("dialog")
        self.bw.world.tops.append(400)
        return "dialog"

    def open(self):
        raise AssertionError("preflight must use open_profile_card/open_dialog")

    def commit(self):
        raise AssertionError("完成 clicked")

    def remark_edit(self, timeout=2.0):
        return FakeEdit(self.remark)

    def desc_edits(self):
        return [FakeEdit(self.desc)]

    def phone_rows(self):
        return [(None, FakeEdit(p), None) for p in self.phones]

    def open_labels(self):
        self.calls.append("labels")
        return FakePopover(self)

    def find(self, predicate, depth=30):
        buttons = self.buttons if self.buttons is not None else [
            FakeButton(ax.DIALOG_DONE), FakeButton(ax.DIALOG_CANCEL, "mmui::XOutlineButton"),
            FakeButton(ax.PHONE_ADD_NAME), FakeButton(ax.LABEL_BUTTON_NAME)]
        return [b for b in buttons if predicate(b)]

    def close(self):
        self.calls.append("close")
        for hwnd in (300, 400):
            if hwnd in self.bw.world.tops:
                self.bw.world.tops.remove(hwnd)
        return dict(self.close_result or {"dialogClosed": True, "profileClosed": True})


class ProfilePreflightTests(Base):
    def setUp(self):
        super().setUp()
        FakeDialog.instances = []
        FakeDialog.remark, FakeDialog.desc, FakeDialog.phones = "", "desc A", []
        FakeDialog.label_states, FakeDialog.buttons = {}, None
        FakeDialog.close_result, FakeDialog.fail_at = None, None
        patcher = mock.patch.object(ax, "_ProfileDialog", FakeDialog)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_remark_opens_dialog_locates_fields_cancels_and_restores_chat(self):
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertShape(result)
        self.assertTrue(result["ok"], result)
        dialog = FakeDialog.instances[-1]
        self.assertEqual(dialog.calls, ["card", "dialog", "close"])
        self.assertTrue(dialog.keep_foreign_panel)
        self.assertEqual(self.world.nav, ["Alpha", "Bravo"])  # target, then back
        self.assertEqual(self.world.chat, "Bravo")
        for name in ("restorePlan", "remarkField", "remarkPrefill", "descriptionPrefill", "doneButton",
                     "cancelButton", "dialogCancelled", "chatRestored", "windowsAsFound", "dbUnchanged"):
            self.assertTrue(self.check(result, name)["ok"], name)

    def test_target_already_open_needs_no_navigation_or_restore(self):
        self.world.chat = "Alpha"
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertTrue(result["ok"], result)
        self.assertNotIn("restorePlan", [c["name"] for c in result["checks"]])
        self.assertTrue(self.check(result, "sameChatOpen")["ok"])

    def test_prefill_mismatch_fails_but_still_cancels(self):
        FakeDialog.remark = "someone else"
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "remarkPrefill")
        self.assertNotIn("someone else", self.check(result, "remarkPrefill")["detail"])
        self.assertEqual(FakeDialog.instances[-1].calls[-1], "close")
        self.assertEqual(self.world.chat, "Bravo")

    def test_unplannable_restore_refuses_before_opening_anything(self):
        self.db.add("wxid_b2", nick="Bravo", ts=1)  # two sessions titled Bravo
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual(result["stage"], "restore_plan")
        self.assertEqual(FakeDialog.instances, [])
        self.assertEqual(self.world.nav, [])

    def test_no_open_chat_refuses_navigation(self):
        self.world.chat = None
        result = ax.preflight(self.db, {"op": "phone", "target": "wxid_a"})
        self.assertEqual(result["stage"], "restore_plan")
        self.assertEqual(FakeDialog.instances, [])

    def test_unread_and_non_friend_never_touch_ui(self):
        self.db.add("wxid_u", nick="U", unread=3)
        self.db.add("wxid_s", nick="S", local_type=3)
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            unread = ax.preflight(self.db, {"op": "labels", "target": "wxid_u"})
            stranger = ax.preflight(self.db, {"op": "labels", "target": "wxid_s"})
        self.assertEqual((unread["stage"], unread["unread"]), ("unread_guard", 3))
        self.assertEqual(stranger["stage"], "validation")

    def test_own_profile_route_stops_at_more_button_and_is_only_partial(self):
        result = ax.preflight(self.db, {"op": "create_label", "target": None})
        self.assertShape(result)
        self.assertEqual((result["ok"], result["stage"]), (False, "partial"), result)
        self.assertEqual((result["target"], result["route"], result["scope"]), (OWNER, "ownProfile", "entryPoints"))
        self.assertIn("remarkDialog", result["notVerified"])
        self.assertIn("labelPopover", result["notVerified"])
        self.assertEqual(FakeDialog.instances[-1].calls, ["card", "close"])
        self.assertTrue(all(c["ok"] for c in result["checks"]), result["checks"])
        self.assertEqual(self.world.chat, "Bravo")

    def test_own_card_without_more_button_is_still_partial(self):
        # 4.2.0.9 live: the owner's own card has no 更多 button; the count is
        # information only.
        with mock.patch.object(FakeDialog, "more_buttons", lambda self, card: []):
            result = ax.preflight(self.db, {"op": "remark", "target": None})
        self.assertEqual((result["ok"], result["stage"]), (False, "partial"), result)
        self.assertEqual(result["profileMoreButtons"], 0)
        self.assertNotIn("profileMoreButton", [c["name"] for c in result["checks"]])

    def test_partial_with_a_failed_check_reports_the_failure(self):
        with mock.patch.object(FakeDialog, "close", lambda self: {"profileClosed": False}):
            result = ax.preflight(self.db, {"op": "remark", "target": None})
        self.assertFalse(result["ok"])
        self.assertNotEqual(result["stage"], "partial")
        self.assertIn("dialogCancelled", [c["name"] for c in result["checks"] if not c["ok"]])

    def test_target_without_visible_session_never_touches_ui(self):
        self.db.add("wxid_n", nick="NoSession", session=False)
        conn = sqlite3.connect(self.db.session)
        conn.execute("DELETE FROM SessionTable WHERE username=?", (OWNER,))
        conn.execute("UPDATE SessionTable SET is_hidden=1 WHERE username='wxid_b'")
        conn.commit()
        conn.close()
        self.world.chat = "Alpha"
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            for payload in ({"op": "remark", "target": "wxid_n"}, {"op": "labels", "target": "wxid_b"},
                            {"op": "phone", "target": None}):
                result = ax.preflight(self.db, payload)
                self.assertEqual(result["stage"], "notInSessionList", payload)
                self.assertTrue(result["notInSessionList"])
        self.assertEqual(FakeDialog.instances, [])

    def test_unhidden_session_is_caught_by_the_db_snapshot(self):
        conn = sqlite3.connect(self.db.session)
        conn.execute("INSERT INTO SessionTable VALUES('wxid_x', 0, 1, 0)")
        conn.commit()
        conn.close()
        real_open = FakeDialog.open_profile_card

        def unhide(dialog):
            c = sqlite3.connect(self.db.session)
            c.execute("UPDATE SessionTable SET is_hidden=0 WHERE username='wxid_x'")
            c.commit()
            c.close()
            return real_open(dialog)
        with mock.patch.object(FakeDialog, "open_profile_card", unhide):
            result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual(result["stage"], "unsafe_state")
        self.assertIn("visibleSessions", self.check(result, "dbUnchanged")["detail"])

    def test_same_title_other_chat_open_refuses(self):
        # wxid_c is open and titled "Alpha" like the target wxid_a: the title
        # alone cannot tell them apart, so nothing may be opened.
        self.db.add("wxid_c", nick="Alpha", ts=1)
        self.world.chat = "Alpha"
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual((result["ok"], result["stage"]), (False, "restore_plan"))
        self.assertEqual(FakeDialog.instances, [])
        self.assertEqual(self.world.nav, [])

    def test_open_chat_with_targets_title_but_other_identity_refuses(self):
        # Navigation would expect "Alpha" for wxid_a, but the only visible
        # session titled "Alpha" is wxid_c: never trust the title.
        self.db.set("wxid_a", nick_name="Alpha (a)")
        self.db.add("wxid_c", nick="Alpha", ts=1)
        self.bridge.targets = dict(TARGETS, wxid_c={"query": "Alpha", "expectedName": "Alpha"})
        self.world.chat = "Alpha"
        result = ax.preflight(self.db, {"op": "phone", "target": "wxid_a"})
        self.assertEqual((result["ok"], result["stage"]), (False, "restore_plan"))
        self.assertIn("another session", result["error"])
        self.assertEqual((FakeDialog.instances, self.world.nav), ([], []))

    def test_same_title_but_navigated_reopens_previous_chat(self):
        # After the op the open chat's title compares equal to the one found
        # (simulated), but the op navigated away from another session: the
        # title match is not trusted and the previous chat is re-opened.
        with mock.patch.object(ax, "_same_title", lambda a, b: True):
            result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertTrue(self.check(result, "restorePlan")["ok"])
        self.assertTrue(self.check(result, "chatRestored")["ok"], result)
        self.assertNotIn("sameChatOpen", [c["name"] for c in result["checks"]])
        self.assertEqual(self.world.nav, ["Alpha", "Bravo"])

    def test_target_already_open_by_identity_needs_no_restore(self):
        self.world.chat = "Alpha"
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.check(result, "targetAlreadyOpen")["ok"])
        self.assertEqual(self.world.chat, "Alpha")

    def test_time_budget_stops_new_steps_but_cleanup_runs(self):
        with mock.patch.object(ax, "PREFLIGHT_BUDGET_S", -1.0):
            result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual((result["ok"], result["stage"]), (False, "time_budget"))
        self.assertEqual(FakeDialog.instances[-1].calls, ["card", "close"])
        self.assertTrue(self.check(result, "chatRestored")["ok"])
        self.assertEqual(self.world.chat, "Bravo")

    def test_fold_not_restored_while_reopening_previous_group_is_unsafe(self):
        self.world.chat = "G1"  # a pinned group was open before
        fold_list = types.SimpleNamespace(toggle_fold=lambda deadline: False, to_top=lambda: None)
        budgets = []

        def bring(bw, db, driver, window, group_id, target, nav, budget=ax.SEEK_BUDGET_S):
            budgets.append(budget)
            nav["list"] = fold_list
            nav["state"]["foldToggled"] = True
        with mock.patch.object(ax, "_bring_group_into_view", bring):
            result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual(self.world.chat, "G1")
        self.assertTrue(self.check(result, "chatRestored")["ok"])
        self.assertFalse(self.check(result, "reopenFoldRestored")["ok"])
        self.assertEqual(result["stage"], "unsafe_state")
        self.assertEqual(budgets, [ax.PREFLIGHT_SEEK_BUDGET_S])

    def test_labels_compares_picker_with_db_without_typing(self):
        self.db.set("wxid_a", extra_buffer=bytes([0xF2, 0x01, 0x04]) + b"1,13")  # field 30 = "1,13"
        conn = sqlite3.connect(self.db.contact)
        conn.execute("INSERT INTO contact_label VALUES(13, 'managed', 13)")
        conn.commit()
        conn.close()
        FakeDialog.label_states = {"家人": 1, "managed": 1, "好友们": 0}
        result = ax.preflight(self.db, {"op": "labels", "target": "wxid_a"})
        self.assertTrue(result["ok"], result)
        FakeDialog.label_states = {"家人": 1}
        result = ax.preflight(self.db, {"op": "labels", "target": "wxid_a"})
        self.assertEqual(result["stage"], "labelPrefill")

    def test_create_label_locates_picker_only(self):
        result = ax.preflight(self.db, {"op": "create_label", "target": "wxid_a"})
        self.assertTrue(result["ok"], result)
        self.assertIn("labels", FakeDialog.instances[-1].calls)
        self.assertTrue(result["notVerified"])

    def test_phone_rows_and_add_button(self):
        result = ax.preflight(self.db, {"op": "phone", "target": "wxid_a"})
        self.assertTrue(result["ok"], result)
        FakeDialog.phones = ["123456"]
        result = ax.preflight(self.db, {"op": "phone", "target": "wxid_a"})
        self.assertEqual(result["stage"], "phonePrefill")
        FakeDialog.phones = []
        FakeDialog.buttons = [FakeButton(ax.DIALOG_DONE), FakeButton(ax.DIALOG_CANCEL, "mmui::XOutlineButton")]
        result = ax.preflight(self.db, {"op": "phone", "target": "wxid_a"})
        self.assertEqual(result["stage"], "addPhoneButton")

    def test_dialog_left_open_is_unsafe_state(self):
        FakeDialog.close_result = {"dialogClosed": True, "profileClosed": False}
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual(result["stage"], "unsafe_state")
        self.assertFalse(self.check(result, "dialogCancelled")["ok"])

    def test_open_failure_reports_stage_and_restores(self):
        FakeDialog.fail_at = "card"
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual(result["stage"], "chat_info")
        self.assertEqual(FakeDialog.instances[-1].calls, ["card", "close"])

    def test_failed_restore_is_unsafe_state(self):
        original = self.bridge._open_chat_window_message

        def stuck(driver, window, target):
            if target["expectedName"] == "Bravo":
                raise RuntimeError("search failed")
            return original(driver, window, target)
        self.bridge._open_chat_window_message = stuck
        result = ax.preflight(self.db, {"op": "remark", "target": "wxid_a"})
        self.assertEqual(result["stage"], "unsafe_state")
        self.assertIn("search failed", self.check(result, "chatRestored")["detail"])


class ProfileDialogSplitTests(unittest.TestCase):
    def test_open_is_card_then_dialog(self):
        order = []
        dialog = ax._ProfileDialog.__new__(ax._ProfileDialog)
        dialog.open_profile_card = lambda: order.append("card") or "card"
        dialog.open_dialog = lambda: order.append("dialog") or "dlg"
        self.assertEqual(dialog.open(), "dlg")
        self.assertEqual(order, ["card", "dialog"])


class ProfileDialogCloseTests(unittest.TestCase):
    """The real _ProfileDialog.close(): which chat-info panels it closes."""

    def run_close(self, panel_opened, keep_foreign_panel):
        clicks = []
        state = {"cells": ["cell"]}
        bw = types.SimpleNamespace(_post_window_click=lambda hwnd, button: (clicks.append(button),
                                                                           state.update(cells=[])))
        dialog = ax._ProfileDialog(bw, None, {"username": "wxid_a"}, {}, {})
        dialog.window, dialog.hwnd = object(), 5
        dialog.panel_opened, dialog.keep_foreign_panel = panel_opened, keep_foreign_panel
        with mock.patch.dict(sys.modules, {"uiautomation": types.ModuleType("uiautomation")}), \
                mock.patch.object(ax, "_member_cells", lambda window, timeout=0.0: list(state["cells"])), \
                mock.patch.object(ax, "_chat_info_button", lambda window: "info-button"), \
                mock.patch.object(ax.time, "sleep", lambda s: None):
            cleanup = dialog.close()
        return clicks, cleanup

    def test_foreign_panel_is_kept_in_preflight(self):
        clicks, cleanup = self.run_close(False, True)
        self.assertEqual(clicks, [])
        self.assertNotIn("panelClosed", cleanup)
        self.assertFalse(cleanup["panelOpenedByUs"])

    def test_panel_we_opened_is_closed_in_preflight(self):
        clicks, cleanup = self.run_close(True, True)
        self.assertEqual(clicks, ["info-button"])
        self.assertTrue(cleanup["panelClosed"])

    def test_default_closes_any_open_panel_as_before(self):
        clicks, cleanup = self.run_close(False, False)
        self.assertEqual(clicks, ["info-button"])
        self.assertTrue(cleanup["panelClosed"])


class FrameListViewTests(unittest.TestCase):
    def test_list_view_reads_first_lines_and_tolerates_missing_list(self):
        frame = ax._PreflightFrame(None, None, ax._PreflightReport("pin"))
        frame.window = object()
        fake = types.SimpleNamespace(visible=lambda: [FakeCell("A\n12:00"), FakeCell("B\n已置顶")])
        with mock.patch.object(ax, "_SessionList", lambda bw, window: fake):
            self.assertEqual(frame.list_view(), ("A", "B"))
        with mock.patch.object(ax, "_SessionList", side_effect=ax.UiStepError("no list", "session_list")):
            self.assertIsNone(frame.list_view())


# ---------------------------------------------------------------- send_at

class SendAtPreflightTests(Base):
    def setUp(self):
        super().setUp()
        self.own_rows = []
        for patcher in (mock.patch.object(ax, "_SessionList", FakeSessionList),
                        mock.patch.object(ax, "_find_session_cell", lambda *a, **k: FakeCell("G1")),
                        mock.patch.object(ax, "_message_source_rows", lambda db, g, after: list(self.own_rows))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_without_target_nothing_is_opened(self):
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            result = ax.preflight(self.db, {"op": "send_at", "target": None})
        self.assertShape(result)
        self.assertEqual((result["ok"], result["stage"]), (False, "requires_typing"))

    def test_group_input_located_then_requires_typing_and_restored(self):
        result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertShape(result)
        self.assertEqual((result["ok"], result["stage"]), (False, "requires_typing"))
        self.assertEqual(self.world.nav, ["G1", "Bravo"])
        self.assertEqual(self.world.chat, "Bravo")
        for name in ("groupInput", "draftEmpty", "chatRestored", "windowsAsFound", "dbUnchanged", "noOwnMessage"):
            self.assertTrue(self.check(result, name)["ok"], name)
        self.assertFalse(self.check(result, "mentionPicker")["ok"])

    def test_fold_back_that_closes_the_chat_comes_after_the_checks(self):
        # Weixin 4.2.0.9 (live 2026-11-09): folding the pinned section back
        # closes a folded chat, so verification must happen before it.
        world = self.world
        calls = []

        def closing_restore(nav, extra):
            if nav.get("list") is None:  # like the real one: nothing was expanded
                return
            calls.append(world.chat)
            world.chat = None
            extra["foldRestored"] = True

        with mock.patch.object(ax, "_restore_session_list", closing_restore):
            result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertEqual(calls[0], "G1")
        self.assertEqual(result["stage"], "requires_typing", result)
        self.assertTrue(self.check(result, "groupInput")["ok"])
        self.assertTrue(self.check(result, "draftEmpty")["ok"])

    def _pinned_bridge(self, restored):
        world = self.world
        calls = []

        def open_chat(driver, window, target, nav=None):
            calls.append(("open", nav is not None))
            if nav is not None:
                nav["stickyFold"] = {"clicked": True, "expanded": True}
            world.nav.append(target["expectedName"])
            world.chat = target["expectedName"]
            return True

        def fold_back(window, nav, driver=None):
            calls.append(("fold_back",))
            nav["stickyFold"]["restored"] = restored
            world.chat = None  # folding back closes the folded group

        self.bridge._open_chat_window_message = open_chat
        self.bridge._fold_back = fold_back
        self.bridge.targets = dict(TARGETS, **{"1@chatroom": dict(TARGETS["1@chatroom"], pinned=True)})
        return calls

    def test_pinned_group_uses_the_bridge_verified_fold(self):
        calls = self._pinned_bridge(restored=True)
        with mock.patch.object(ax, "_bring_group_into_view", side_effect=AssertionError("P8 fold toggle used")):
            result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertEqual(result["stage"], "requires_typing", result)
        self.assertIn(("open", True), calls)
        self.assertIn(("fold_back",), calls)
        self.assertTrue(result["details"]["foldRestored"] if "details" in result else True)
        self.assertTrue(self.check(result, "groupInput")["ok"])

    def test_pinned_group_fold_not_restored_is_unsafe(self):
        self._pinned_bridge(restored=False)
        result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertEqual(result["stage"], "unsafe_state", result)

    def test_group_seek_is_capped_by_the_preflight_budget(self):
        budgets = []
        real = ax._bring_group_into_view

        def spy(*a, **k):
            budgets.append(k.get("budget"))
            return real(*a, **k)
        with mock.patch.object(ax, "_bring_group_into_view", spy):
            result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertEqual(result["stage"], "requires_typing")
        self.assertEqual(len(budgets), 1)
        self.assertLessEqual(budgets[0], ax.PREFLIGHT_SEEK_BUDGET_S)

    def test_existing_draft_is_reported_not_touched(self):
        self.world.draft = "user draft"
        result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertEqual(result["stage"], "requires_typing")
        self.assertFalse(self.check(result, "draftEmpty")["ok"])

    def test_own_message_appearing_is_unsafe_state(self):
        self.own_rows = [{"localId": 1}]
        result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertEqual(result["stage"], "unsafe_state")

    def test_identity_conflict_and_unread_refuse_before_ui(self):
        targets = dict(TARGETS)
        targets["1@chatroom"] = dict(TARGETS["1@chatroom"], identityConflict="another chat has the same title")
        self.bridge.targets = targets
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            result = ax.preflight(self.db, {"op": "send_at", "target": "1@chatroom"})
        self.assertEqual(result["stage"], "target_identity")
        self.bridge.targets = TARGETS
        self.db.add("2@chatroom", nick="G2", local_type=2, unread=4)
        self.bridge.targets = dict(TARGETS, **{"2@chatroom": dict(TARGETS["1@chatroom"], groupTitle="G2",
                                                                    expectedName="G2")})
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            result = ax.preflight(self.db, {"op": "send_at", "target": "2@chatroom"})
        self.assertEqual(result["stage"], "unread_guard")


# ---------------------------------------------------------------- official_star

class FakeOfficial:
    instances = []
    menu = ["私信", "推荐给朋友", "设为星标", "不再关注"]
    left_open = []

    def __init__(self, bw, row, name, timings, extra):
        self.bw, self.name, self.extra = bw, name, extra
        self.calls = []
        FakeOfficial.instances.append(self)

    def find_account_item(self):
        self.calls.append("search")
        return "item"

    def open_account(self, item=None):
        assert item == "item"
        self.calls.append("account")
        self.bw.world.tops.append(700)
        return "brand"

    def open_profile(self, brand):
        self.calls.append("profile")
        self.bw.world.appex.append(800)

    def open_menu(self):
        self.calls.append("menu")
        return [FakeItem(n) for n in self.menu]

    def invoke(self, item, want):
        raise AssertionError("official menu item invoked")

    def close(self):
        self.calls.append("close")
        if not self.left_open:
            for hwnd in (700,):
                if hwnd in self.bw.world.tops:
                    self.bw.world.tops.remove(hwnd)
            if 800 in self.bw.world.appex:
                self.bw.world.appex.remove(800)
        return {"leftOpen": list(self.left_open)}


class OfficialPreflightTests(Base):
    def setUp(self):
        super().setUp()
        FakeOfficial.instances = []
        FakeOfficial.menu = ["私信", "推荐给朋友", "设为星标", "不再关注"]
        FakeOfficial.left_open = []
        patcher = mock.patch.object(ax, "_OfficialProfile", FakeOfficial)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_chain_to_menu_never_invokes_and_closes_everything(self):
        result = ax.preflight(self.db, {"op": "official_star"})
        self.assertShape(result)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["target"], OFFICIAL)
        self.assertEqual(FakeOfficial.instances[-1].calls, ["search", "account", "profile", "menu", "close"])
        self.assertEqual((self.world.tops, self.world.appex), ([5], []))

    def test_shallow_depths_are_partial_and_name_what_was_skipped(self):
        result = ax.preflight(self.db, {"op": "official_star", "target": OFFICIAL, "depth": "account"})
        self.assertShape(result)
        self.assertEqual((result["ok"], result["stage"], result["scope"]), (False, "partial", "depth:account"))
        self.assertEqual(result["notVerified"], ["profilePage", "profileMenu", "menuItem"])
        self.assertEqual(FakeOfficial.instances[-1].calls, ["search", "account", "close"])
        result = ax.preflight(self.db, {"op": "official_star", "depth": "profile"})
        self.assertEqual((result["stage"], result["notVerified"]), ("partial", ["profileMenu", "menuItem"]))
        self.assertEqual((self.world.tops, self.world.appex), ([5], []))

    def test_full_depth_has_no_scope_marker(self):
        result = ax.preflight(self.db, {"op": "official_star", "depth": "menu"})
        self.assertTrue(result["ok"], result)
        self.assertNotIn("notVerified", result)

    def test_menu_disagreeing_with_db_fails(self):
        FakeOfficial.menu = ["私信", "取消星标", "不再关注"]  # DB: not starred
        result = ax.preflight(self.db, {"op": "official_star"})
        self.assertEqual(result["stage"], "menu_state")
        self.assertEqual(FakeOfficial.instances[-1].calls[-1], "close")

    def test_left_open_is_unsafe_state(self):
        FakeOfficial.left_open = ["profilePage"]
        result = ax.preflight(self.db, {"op": "official_star"})
        self.assertEqual(result["stage"], "unsafe_state")
        self.assertFalse(self.check(result, "closedEverything")["ok"])

    def test_bad_depth_and_ambiguous_name_refuse_before_ui(self):
        with mock.patch.object(ax, "_attach", side_effect=AssertionError("UI touched")):
            bad = ax.preflight(self.db, {"op": "official_star", "depth": "invoke"})
            self.db.add("gh_dup", nick="示例用户的号", verify=8, session=False)
            dup = ax.preflight(self.db, {"op": "official_star"})
        self.assertEqual(bad["stage"], "validation")
        self.assertEqual(dup["stage"], "resolve")
        self.assertEqual(FakeOfficial.instances, [])


if __name__ == "__main__":
    unittest.main()
