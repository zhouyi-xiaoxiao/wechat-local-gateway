"""A send must reach the requested chat and nobody else's.

Right before a send the only proof of who is open is the title of the chat.  These tests
run the real resolve + navigate + send path of bridge_worker against a fake contact.db and
a fake Weixin window, then look at whose chat the text went to.  Windows modules are
stubbed; no real Weixin, profile or network is used, and every name is made up.
"""
import importlib.util
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from contextlib import ExitStack, contextmanager
from unittest import mock

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="identity-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

_SPEC = importlib.util.spec_from_file_location(
    "bridge_worker_identity", pathlib.Path(__file__).resolve().parent.parent / "bridge_worker.py")
bridge = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bridge)

FRIEND, GROUP, STRANGER = 1, 2, 3  # contact.local_type; 3 = group member who is not a friend
FILE_TRANSFER = "文件传输助手"


class FakeClock:
    """Stands in for bridge_worker's ``time``: waiting takes no real time."""

    def __init__(self):
        self.now = 1000.0

    def __getattr__(self, name):
        return getattr(time, name)

    def time(self):
        return self.now

    monotonic = perf_counter = time

    def sleep(self, seconds):
        self.now += seconds


class Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class Control:
    """The UIA members bridge_worker reads."""
    NativeWindowHandle = 0
    ControlTypeName = "CustomControl"
    ClassName = AutomationId = Name = ""
    BoundingRectangle = Rect(0, 60, 300, 900)

    def __init__(self, parent=None, **attributes):
        self.parent = parent
        self.children = []
        self.__dict__.update(attributes)
        if parent is not None:
            parent.children.append(self)

    def GetParentControl(self):
        return self.parent

    def GetChildren(self):
        return list(self.children)

    def GetRuntimeId(self):
        return [id(self)]


class ChatInput(Control):
    """The edit box of one chat; its Name is the chat title."""
    ClassName = "mmui::ChatInputField"
    ControlTypeName = "EditControl"
    Value = ""

    def GetValuePattern(self):
        return self

    GetLegacyIAccessiblePattern = GetValuePattern

    def SetValue(self, value):
        self.Value = value


class SendButton(Control):
    ControlTypeName = "ButtonControl"
    Name = "发送"
    IsEnabled = True

    def GetInvokePattern(self):
        return self

    def Invoke(self):
        self.on_send()


class SearchBox(Control):
    BoundingRectangle = Rect(0, 10, 200, 50)

    def __init__(self, *args, **attributes):
        super().__init__(*args, **attributes)
        self.typed = []

    def GetValuePattern(self):
        return self

    def SetValue(self, value):
        self.typed.append(value)


class FakeWeixin:
    """One main window with a session list, a search box and one open chat.

    ``chats``: {username: (session cell name, chat title)}; ``search``: {query: [(row name,
    username)]}; File Transfer can always be searched.  A click on a chat in ``ignored``
    changes nothing; other clicks take ``delay`` seconds to show.  ``sent`` records (username whose chat was open, text).
    """

    def __init__(self, chats, opened, *, in_session_list=None, search=None, ignored=(), delay=0):
        self.window = Control(NativeWindowHandle=100, ClassName="mmui::MainWindow")
        self.session_list = Control(self.window, AutomationId="session_list")
        self.search_box = SearchBox(self.window)
        self.search = {FILE_TRANSFER: [(FILE_TRANSFER, "filehelper")], **(search or {})}
        self.opened, self.sent, self.clicked, self.ignored = opened, [], [], ignored
        self.delay, self.switch = delay, None  # switch: (time it shows, username)
        self.inputs = {}
        in_session_list = chats if in_session_list is None else in_session_list
        everyone = {**chats, "filehelper": (FILE_TRANSFER, FILE_TRANSFER)}
        for index, (username, (cell, title)) in enumerate(everyone.items()):
            if username in in_session_list:
                Control(self.session_list, ClassName="mmui::ChatSessionCell", Name=cell + "\n12:00",
                        BoundingRectangle=Rect(0, 100 + 70 * index, 300, 160 + 70 * index), opens=username)
            box = Control(self.window, ClassName="mmui::ChatInputView")
            self.inputs[username] = ChatInput(box, Name=title)
            SendButton(box, on_send=self.press_send)

    # -- what the user would see happen
    def settle(self):
        if self.switch and bridge.time.time() >= self.switch[0]:
            self.opened, self.switch = self.switch[1], None

    def press_send(self):
        self.settle()
        edit = self.inputs[self.opened]
        self.sent.append((self.opened, edit.Value))
        edit.Value = ""

    def click(self, control):
        self.clicked.append(control.opens)
        if control.opens not in self.ignored:
            self.switch = (bridge.time.time() + self.delay, control.opens)
            self.settle()

    # -- wechatauto's WeChatUIA surface
    def _find_main(self):
        return self.window

    def _chat_input(self, window):
        self.settle()
        return self.inputs[self.opened]

    def _search_box(self, window):
        return self.search_box

    def _find_search_list(self, timeout):
        results = Control()
        for name, username in self.search.get(self.search_box.typed[-1], ()):
            section, prefix = (("功能", "search_item_function_") if username == "filehelper"
                               else ("联系人", "search_item_"))
            Control(results, ClassName="mmui::XTableCell", Name=section)
            Control(results, ClassName="mmui::SearchContentCellView", Name=name,
                    AutomationId=prefix + name, opens=username)
        return results

    @contextmanager
    def patched(self):
        win32gui = types.ModuleType("win32gui")
        win32gui.GetForegroundWindow = lambda: 0
        uia_driver = types.ModuleType("wechatauto.uia_driver")
        uia_driver.WeChatUIA = lambda timeout=5: self
        with ExitStack() as stack:
            for patcher in (
                mock.patch.dict(sys.modules, {"win32gui": win32gui, "wechatauto.uia_driver": uia_driver}),
                mock.patch.object(bridge, "time", FakeClock()),
                mock.patch.object(bridge, "detect_native_session", return_value={"state": "chat_ui"}),
                mock.patch.object(bridge, "_session_list", return_value=self.session_list),
                mock.patch.object(bridge, "_post_wheel"),
                mock.patch.object(bridge, "_post_control_click", side_effect=self.click),
                mock.patch.object(bridge, "_restore_foreground"),
            ):
                stack.enter_context(patcher)
            yield

    def send(self, db, receiver, text="hello"):
        target = bridge.resolve_send_target(db, receiver)
        with self.patched():
            return bridge.background_send_text(target, text)


class SendIdentityCase(unittest.TestCase):
    def profile(self, contacts, sessions=(), *, session_db=True, members=None):
        """A fake decrypted profile; contacts: (username, 微信号, nickname, remark, local_type);
        members: {group: [usernames]}."""
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        paths = {"contact/contact.db": os.path.join(tmp.name, "contact.db"),
                 "session/session.db": os.path.join(tmp.name, "session.db")}
        conn = sqlite3.connect(paths["contact/contact.db"])
        conn.execute("CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, alias TEXT, nick_name TEXT, "
                     "remark TEXT, local_type INTEGER)")
        conn.execute("CREATE TABLE chat_room(id INTEGER, username TEXT)")
        conn.execute("CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER)")
        conn.executemany(
            "INSERT INTO contact(username, alias, nick_name, remark, local_type) VALUES(?,?,?,?,?)", contacts)
        rooms = [row[0] for row in contacts if row[0].endswith("@chatroom")]
        conn.executemany("INSERT INTO chat_room VALUES(?,?)", list(enumerate(rooms, 1)))
        ids = {row[0]: index for index, row in enumerate(contacts, 1)}
        conn.executemany("INSERT INTO chatroom_member VALUES(?,?)", [
            (rooms.index(room) + 1, ids[user]) for room, users in (members or {}).items() for user in users])
        conn.commit()
        conn.close()
        conn = sqlite3.connect(paths["session/session.db"])
        conn.execute("CREATE TABLE SessionTable(username TEXT, unread_count INTEGER DEFAULT 0)")
        conn.executemany("INSERT INTO SessionTable(username) VALUES(?)", [(user,) for user in sessions])
        conn.commit()
        conn.close()

        class FakeDB:
            unkeyed = [] if session_db else ["session/session.db"]
            _db_files = [(rel, path, None) for rel, path in paths.items()]

            def _open(self, rel):
                result = sqlite3.connect(paths[rel])
                result.row_factory = sqlite3.Row
                return result

            def get_self_info(self):
                return {"username": "wxid_me"}
        return FakeDB()


class PersonalSendTests(SendIdentityCase):
    def test_open_chat_titled_with_a_shared_nickname_is_not_taken_for_the_target(self):
        """The target's nickname is the name somebody else is shown under, and that chat is open."""
        db = self.profile([("wxid_a", "", "小张", "张三（同事）", FRIEND), ("wxid_b", "", "小张", "", FRIEND)])
        ui = FakeWeixin({"wxid_a": ("张三（同事）", "张三（同事）"), "wxid_b": ("小张", "小张")}, opened="wxid_b")
        result = ui.send(db, "wxid_a")
        self.assertEqual(ui.sent, [("wxid_a", "hello")])
        self.assertTrue(result["chatNavigationRequired"])

    def test_open_chat_that_differs_by_a_final_period_is_not_taken_for_the_target(self):
        """Titles are compared without a final period, so 「Tom.」 and 「Tom」 look the same."""
        chats = {"wxid_a": ("Tom.", "Tom."), "wxid_b": ("Tom", "Tom")}
        db = self.profile([("wxid_a", "", "Tomas", "Tom.", FRIEND), ("wxid_b", "", "T", "Tom", FRIEND)])
        ui = FakeWeixin(chats, opened="wxid_b")
        with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
            ui.send(db, "wxid_a")
        self.assertEqual((ui.sent, ui.clicked), ([], []))
        # With a 微信号 the chat is found by that instead, like any duplicate display name.
        db = self.profile([("wxid_a", "tomas_fixture", "Tomas", "Tom.", FRIEND),
                           ("wxid_b", "", "T", "Tom", FRIEND)])
        ui = FakeWeixin(chats, opened="wxid_b", search={"tomas_fixture": [("Tom.", "wxid_a")]})
        ui.send(db, "wxid_a")
        self.assertEqual(ui.sent, [("wxid_a", "hello")])

    def test_open_chat_is_not_reused_when_a_hidden_nickname_equals_the_target_name(self):
        """Weixin may title a chat with the nickname although its session cell shows the remark."""
        db = self.profile([("wxid_a", "", "小张", "", FRIEND), ("wxid_b", "", "小张", "李四（客户）", FRIEND)])
        for opened in ("wxid_b", "wxid_a"):  # nothing tells the two apart
            ui = FakeWeixin({"wxid_a": ("小张", "小张"), "wxid_b": ("李四（客户）", "小张")}, opened=opened)
            ui.send(db, "wxid_a")
            self.assertEqual(ui.sent, [("wxid_a", "hello")])
            self.assertEqual(ui.clicked, ["filehelper", "wxid_a"])

    def test_a_click_that_weixin_ignores_does_not_count_as_opening_the_chat(self):
        """A chat with the target's title is open already, so the title alone would prove nothing."""
        hidden = [("wxid_a", "", "小张", "", FRIEND), ("wxid_b", "", "小张", "李四（客户）", FRIEND)]
        same = [("wxid_a", "zhang_fixture", "小张", "", FRIEND), ("wxid_b", "", "小张", "", FRIEND)]
        for contacts, cell in ((hidden, "李四（客户）"), (same, "小张")):
            for ignored in ("wxid_a", "filehelper"):
                with self.subTest(contacts=contacts, ignored=ignored):
                    ui = FakeWeixin({"wxid_a": ("小张", "小张"), "wxid_b": (cell, "小张")}, opened="wxid_b",
                                    search={"zhang_fixture": [("小张", "wxid_a")]}, ignored=[ignored])
                    with self.assertRaisesRegex(bridge.SendOperationError, "did not open the exact requested"):
                        ui.send(self.profile(contacts), "wxid_a")
                    self.assertEqual(ui.sent, [])

    def test_own_nickname_as_title_is_accepted_while_nobody_else_has_it(self):
        """2026-12-01: the cell shows the remark, the chat input shows the nickname."""
        db = self.profile([("wxid_a", "", "Fixture Moon", "钱八（邻居）", FRIEND),
                           ("wxid_b", "", "Other", "", FRIEND)])
        for opened, clicked in (("wxid_a", []), ("wxid_b", ["wxid_a"])):
            ui = FakeWeixin({"wxid_a": ("钱八（邻居）", "Fixture Moon"), "wxid_b": ("Other", "Other")},
                            opened=opened)
            ui.send(db, "wxid_a")
            self.assertEqual((ui.sent, ui.clicked), ([("wxid_a", "hello")], clicked))

    def test_only_people_who_can_have_a_chat_window_make_a_nickname_ambiguous(self):
        contacts = [("wxid_a", "", "Lily", "王五（装修）", FRIEND), ("wxid_s", "", "Lily", "", STRANGER)]
        chats = {"wxid_a": ("王五（装修）", "Lily")}
        # A stranger from some group, never chatted with: the nickname still names one chat.
        ui = FakeWeixin(chats, opened="wxid_a")
        ui.send(self.profile(contacts), "wxid_a")
        self.assertEqual(ui.sent, [("wxid_a", "hello")])
        # Once the stranger has a session, or when sessions cannot be read, it proves nothing.
        for db in (self.profile(contacts, sessions=["wxid_s"]), self.profile(contacts, session_db=False)):
            ui = FakeWeixin(chats, opened="wxid_a")
            with self.assertRaisesRegex(bridge.SendOperationError, "did not open the exact requested"):
                ui.send(db, "wxid_a")
            self.assertEqual(ui.sent, [])

    def test_names_of_groups_count_too(self):
        db = self.profile([("wxid_a", "", "羽毛球", "赵六", FRIEND), ("900001@chatroom", "", "羽毛球", "", GROUP)])
        ui = FakeWeixin({"wxid_a": ("赵六", "赵六"), "900001@chatroom": ("羽毛球", "羽毛球")},
                        opened="900001@chatroom")
        ui.send(db, "wxid_a")
        self.assertEqual(ui.sent, [("wxid_a", "hello")])

    def test_name_that_reads_like_an_unnamed_group_is_refused(self):
        """A group nobody named is titled with its members' names: 「张三、李四」."""
        people = [("wxid_a", "", "张三、李四", "", FRIEND), ("wxid_z", "", "张三", "", FRIEND),
                  ("wxid_l", "", "L", "李四", FRIEND), ("wxid_me", "", "Me", "", FRIEND)]
        room, members = "900003@chatroom", ["wxid_me", "wxid_l", "wxid_z"]
        chats = {"wxid_a": ("张三、李四", "张三、李四"), room: ("张三、李四", "张三、李四")}
        ui = FakeWeixin(chats, opened=room)
        with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
            ui.send(self.profile(people + [(room, "", "", "", GROUP)], members={room: members}), "wxid_a")
        self.assertEqual((ui.sent, ui.clicked), ([], []))
        # A member whose own name has the separator in it reads the same.
        joined = [("wxid_a", "", "甲、乙、丙", "", FRIEND), ("wxid_z", "", "甲、乙", "", FRIEND),
                  ("wxid_l", "", "丙", "", FRIEND), ("wxid_me", "", "Me", "", FRIEND), (room, "", "", "", GROUP)]
        with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
            bridge.resolve_send_target(self.profile(joined, members={room: members}), "wxid_a")
        # Members that cannot be read count as a double.
        unreadable = self.profile(people)
        opener = unreadable._open

        def without_members(rel):
            conn = opener(rel)
            if rel.startswith("contact"):
                conn.execute("DROP TABLE IF EXISTS chatroom_member")
            return conn
        unreadable._open = without_members
        with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
            bridge.resolve_send_target(unreadable, "wxid_a")
        # So does not knowing which member is you.
        unknown_self = self.profile(people)
        unknown_self.get_self_info = mock.Mock(side_effect=RuntimeError("no account"))
        with self.assertRaisesRegex(ValueError, "no unique searchable alias"):
            bridge.resolve_send_target(unknown_self, "wxid_a")
        # The group has a name of its own, or other members: the title is free again.
        named = self.profile(people + [(room, "", "周末爬山", "", GROUP)], members={room: members})
        other = self.profile(people + [(room, "", "", "", GROUP)], members={room: ["wxid_me", "wxid_l", "wxid_a"]})
        for db in (named, other):
            ui = FakeWeixin({"wxid_a": chats["wxid_a"], room: ("周末爬山", "周末爬山")}, opened=room)
            ui.send(db, "wxid_a")
            self.assertEqual(ui.sent, [("wxid_a", "hello")])

    def test_receiver_known_only_from_the_session_list_must_not_share_its_name(self):
        """No contact row.  wechatauto-replica 1.1.9 then has no name for the receiver and answers
        with the id, so the send is refused; the name check is for a version that does know one."""
        db = self.profile([("wxid_b", "", "小张", "", FRIEND)], sessions=["wxid_a"])
        db.get_nickname = lambda username: username
        with self.assertRaisesRegex(ValueError, "no exact searchable display name"):
            bridge.resolve_send_target(db, "wxid_a")
        for nickname, remark, refused in (("小张", "", True), ("小张", "李四（客户）", True), ("小王", "", False)):
            with self.subTest(nickname=nickname, remark=remark):
                db = self.profile([("wxid_b", "", nickname, remark, FRIEND)], sessions=["wxid_a"])
                db.get_nickname = lambda username: "小张"
                ui = FakeWeixin({"wxid_a": ("小张", "小张"), "wxid_b": (remark or nickname, nickname)},
                                opened="wxid_b", search={"小张": [("小张", "wxid_b" if refused else "wxid_a")]})
                if refused:
                    with self.assertRaisesRegex(ValueError, "Another chat may have the receiver's name"):
                        ui.send(db, "wxid_a")
                    self.assertEqual((ui.sent, ui.clicked), ([], []))
                else:
                    ui.send(db, "wxid_a")
                    self.assertEqual(ui.sent, [("wxid_a", "hello")])

    def test_files_leave_a_same_named_chat_first_too(self):
        db = self.profile([("wxid_a", "", "小张", "", FRIEND), ("wxid_b", "", "小张", "李四（客户）", FRIEND)])
        target = bridge.resolve_send_target(db, "wxid_a")
        ui = FakeWeixin({"wxid_a": ("小张", "小张"), "wxid_b": ("李四（客户）", "小张")}, opened="wxid_b",
                        ignored=["wxid_a"])
        with ui.patched(), mock.patch.dict(sys.modules, {"win32con": types.ModuleType("win32con")}), \
                mock.patch.object(bridge, "_window_pid", return_value=1), \
                mock.patch.object(bridge, "_clear_own_stale_dialogs", return_value=[]), \
                mock.patch.object(bridge, "_weixin_dialogs", return_value=[]):
            with self.assertRaisesRegex(bridge.SendOperationError, "did not open the exact requested") as caught:
                bridge.background_send_file(target, "report.txt")
        self.assertEqual((caught.exception.stage, caught.exception.dispatch_attempted), ("navigate", False))
        self.assertEqual(ui.clicked, ["filehelper", "wxid_a"])

    def test_search_fallbacks_only_ever_open_a_row_that_shows_the_display_name(self):
        """2026-12-01: sends may also search by nickname; that must not widen who is clicked."""
        contacts = [("wxid_a", "", "Oops", "abc", FRIEND), ("wxid_b", "", "Oops", "", FRIEND)]
        chats = {"wxid_a": ("abc", "abc"), "wxid_b": ("Oops", "Oops"), "wxid_c": ("Else", "Else")}
        ui = FakeWeixin(chats, opened="wxid_c", in_session_list=["wxid_c"], search={"Oops": [("abc", "wxid_a")]})
        ui.send(self.profile(contacts), "wxid_a")
        self.assertEqual(ui.sent, [("wxid_a", "hello")])
        self.assertEqual(ui.search_box.typed, ["abc", "Oops", ""])
        ui = FakeWeixin(chats, opened="wxid_c", in_session_list=["wxid_c"], search={"Oops": [("Oops", "wxid_b")]})
        with self.assertRaisesRegex(bridge.SendOperationError, "not found in Weixin search results"):
            ui.send(self.profile(contacts), "wxid_a")
        self.assertEqual((ui.sent, ui.clicked), ([], []))
        self.assertEqual(ui.search_box.typed, ["abc", "Oops", ""])  # no name is left in the search box

    def test_somebody_with_that_nickname_is_not_taken_for_the_file_transfer_assistant(self):
        """Anybody can take 「文件传输助手」 as a nickname; notes to yourself must not reach them."""
        for nickname, remark in ((FILE_TRANSFER, "李四（客户）"), (FILE_TRANSFER + " ", "")):
            with self.subTest(nickname=nickname, remark=remark):
                db = self.profile([("filehelper", "", FILE_TRANSFER, "", FRIEND),
                                   ("wxid_b", "", nickname, remark, FRIEND)])
                ui = FakeWeixin({"wxid_b": (remark or FILE_TRANSFER, FILE_TRANSFER)}, opened="wxid_b")
                ui.send(db, "filehelper")
                self.assertEqual((ui.sent, ui.clicked), ([("filehelper", "hello")], ["filehelper"]))
        # A slow switch: the title was right all along, so it cannot show when the chat changed.
        ui = FakeWeixin({"wxid_b": (FILE_TRANSFER, FILE_TRANSFER)}, opened="wxid_b", delay=1.5)
        ui.send(db, "filehelper")
        self.assertEqual(ui.sent, [("filehelper", "hello")])
        # A message for somebody who is shown under that name: no title tells them from File Transfer.
        db = self.profile([("filehelper", "", FILE_TRANSFER, "", FRIEND),
                           ("wxid_b", "transfer_fixture", FILE_TRANSFER, "", FRIEND)])
        ui = FakeWeixin({"wxid_b": (FILE_TRANSFER, FILE_TRANSFER)}, opened="filehelper",
                        search={"transfer_fixture": [(FILE_TRANSFER, "wxid_b")]})
        with self.assertRaisesRegex(bridge.SendOperationError, "may be somebody else's"):
            ui.send(db, "wxid_b")
        self.assertEqual(ui.sent, [])


class GroupSendTests(SendIdentityCase):
    def test_group_named_like_somebody_else_is_refused(self):
        """Their open chat would look like the group.  Titles show names without outer spaces."""
        for nickname, remark in (("周末爬山", "孙七（驴友）"), ("周末爬山 ", ""), ("孙七", "周末爬山 ")):
            with self.subTest(nickname=nickname, remark=remark):
                db = self.profile([("900002@chatroom", "", "周末爬山", "", GROUP),
                                   ("wxid_b", "", nickname, remark, FRIEND)])
                ui = FakeWeixin({"wxid_b": (remark or nickname, "周末爬山")}, opened="wxid_b")
                with self.assertRaisesRegex(bridge.SendOperationError, "group identity ambiguous"):
                    ui.send(db, "900002@chatroom")
                self.assertEqual((ui.sent, ui.clicked), ([], []))


    def test_group_named_like_the_title_of_an_unnamed_group_is_refused(self):
        people = [("wxid_z", "", "张三", "", FRIEND), ("wxid_l", "", "李四", "", FRIEND),
                  ("wxid_me", "", "Me", "", FRIEND)]
        named, unnamed = "900002@chatroom", "900003@chatroom"
        groups = [(named, "", "张三、李四", "", GROUP), (unnamed, "", "", "", GROUP)]
        chats = {named: ("张三、李四", "张三、李四"), unnamed: ("张三、李四", "张三、李四")}
        ui = FakeWeixin(chats, opened=unnamed)
        db = self.profile(people + groups, members={named: ["wxid_me", "wxid_z"],
                                                    unnamed: ["wxid_me", "wxid_z", "wxid_l"]})
        with self.assertRaisesRegex(bridge.SendOperationError, "group identity ambiguous"):
            ui.send(db, named)
        self.assertEqual((ui.sent, ui.clicked), ([], []))
        # Without that unnamed group the name is fine.
        db = self.profile(people + groups[:1], members={named: ["wxid_me", "wxid_z"]})
        self.assertIsNone(bridge.resolve_send_target(db, named)["identityConflict"])


class NavigationDiagnosticTests(SendIdentityCase):
    def test_diagnostic_file_has_a_neutral_name_and_stays_small(self):
        db = self.profile([("wxid_a", "", "Fixture A", "", FRIEND), ("wxid_b", "", "Fixture B", "", FRIEND)])
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"WECHAT_GATEWAY_HOME": home}):
            state = pathlib.Path(home) / "state"
            for _ in range(3):
                ui = FakeWeixin({"wxid_a": ("Fixture A", "Fixture A"), "wxid_b": ("Fixture B", "Fixture B")},
                                opened="wxid_b")
                ui.send(db, "wxid_a", text="private words")
            self.assertEqual([path.name for path in state.iterdir()], ["nav-debug.jsonl"])
            log = state / "nav-debug.jsonl"
            text = log.read_text(encoding="utf-8")
            self.assertEqual(len([json.loads(line) for line in text.splitlines()]), 3)
            self.assertNotIn("private words", text)
            log.write_text("x" * bridge.NAV_DEBUG_MAX_BYTES, encoding="utf-8")
            ui = FakeWeixin({"wxid_a": ("Fixture A", "Fixture A"), "wxid_b": ("Fixture B", "Fixture B")},
                            opened="wxid_b")
            ui.send(db, "wxid_a")
            self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
