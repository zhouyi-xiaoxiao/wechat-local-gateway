"""P3 (2026-11-09) bridge_worker fixes: group draft guard, normalised target
verify, multi-shard media/attachment/file reads, contract preflight ops.

Runs on macOS: every Windows-only module (win32gui, win32con, uiautomation,
wechatauto.uia_driver, MediaDownloader) is stubbed.  Never touches a live home.
"""
import hashlib
import importlib.util
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from contextlib import ExitStack
from unittest import mock

_LIVE_HOME = pathlib.Path(__file__).resolve().parents[2]
if not os.environ.get("WECHAT_GATEWAY_HOME"):
    os.environ["WECHAT_GATEWAY_HOME"] = tempfile.mkdtemp(prefix="p3-test-home-")
if pathlib.Path(os.environ["WECHAT_GATEWAY_HOME"]).resolve() == _LIVE_HOME:
    raise RuntimeError("refusing to run tests with WECHAT_GATEWAY_HOME set to the live gateway home")

ROOT = pathlib.Path(__file__).resolve().parent
for _candidate in (ROOT.parent / "bridge_worker.py", ROOT.parent / "app" / "bridge_worker.py"):
    if _candidate.exists():
        BRIDGE_TARGET = _candidate
        break
else:
    raise RuntimeError("bridge_worker.py not found next to the tests")
_SPEC = importlib.util.spec_from_file_location("bridge_worker_p3", BRIDGE_TARGET)
bridge = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bridge)

CHAT = "wxid_p3fixture"


def _win32_stubs():
    win32gui = types.ModuleType("win32gui")
    win32gui.GetForegroundWindow = lambda: 77
    win32gui.posted = []
    win32gui.PostMessage = lambda hwnd, msg, w, l: win32gui.posted.append((hwnd, msg))
    win32con = types.ModuleType("win32con")
    win32con.WM_CLOSE = 0x10
    return win32gui, win32con


# ---------------------------------------------------------------------------
# UI fixture for background_send_text (input starts with ``draft``)
# ---------------------------------------------------------------------------
def _send_fixture(target, *, draft="", input_name="Fixture Name", probe_only=False,
                  personal_binding=None):
    events = []

    class ValueReader:
        Value = draft

    reader = ValueReader()

    class Writer:
        def SetValue(self, value):
            events.append(("set", value))
            reader.Value = value

    class Input:
        Name = input_name

        def GetLegacyIAccessiblePattern(self):
            return Writer()

        def GetValuePattern(self):
            return reader

    input_control = Input()

    class Window:
        NativeWindowHandle = 123

    class Driver:
        _win = None

        def _find_main(self):
            return Window()

        def _chat_input(self, window):
            return input_control

    win32gui, _ = _win32_stubs()
    uia_driver = types.ModuleType("wechatauto.uia_driver")
    uia_driver.WeChatUIA = lambda timeout=5: Driver()

    def post_enter(hwnd):
        events.append(("enter", hwnd))
        reader.Value = ""

    patches = [
        mock.patch.dict(sys.modules, {"win32gui": win32gui, "wechatauto.uia_driver": uia_driver}),
        mock.patch.object(bridge, "detect_native_session", return_value={"state": "chat_ui"}),
        mock.patch.object(bridge, "_open_chat_window_message", return_value=False),
        mock.patch.object(bridge, "_post_enter", side_effect=post_enter),
        mock.patch.object(bridge, "_post_window_click",
                          side_effect=lambda hwnd, control: events.append(("click", hwnd))),
        mock.patch.object(bridge, "_restore_foreground", return_value=True),
        mock.patch.object(bridge.time, "sleep", return_value=None),
    ]
    if personal_binding is not None:
        patches.append(mock.patch.object(bridge, "_personal_send_control",
                                         return_value=personal_binding))
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        result = bridge.background_send_text(target, "" if probe_only else "fixture",
                                             probe_only=probe_only)
    return result, events, reader


GROUP = {"query": "123@chatroom", "expectedName": "Fixture、Name", "isGroup": True,
         "memberNames": ["Fixture", "Name"], "alwaysSearch": True}


def _binding():
    class Button:
        Name = "发送"
        ClassName = "mmui::XOutlineButton"
        IsEnabled = False

    return {"inputId": (1,), "containerId": (2,), "buttonId": (3,), "button": Button(),
            "invoke": object(), "windowHwnd": 123}


class GroupDraftGuardTests(unittest.TestCase):
    def test_group_send_refuses_existing_draft_and_touches_nothing(self):
        with self.assertRaises(bridge.SendOperationError) as raised:
            _send_fixture(GROUP, draft="user's own draft", input_name="Fixture、Name")
        self.assertEqual(raised.exception.stage, "existing_draft_guard")
        self.assertFalse(raised.exception.dispatch_attempted)

    def test_group_draft_is_never_overwritten_or_cleared(self):
        events = []
        try:
            _, events, _ = _send_fixture(GROUP, draft=" ", input_name="Fixture、Name")
        except bridge.SendOperationError:
            pass
        self.assertEqual(events, [])

    def test_group_send_with_empty_input_still_focuses_types_and_sends(self):
        result, events, _ = _send_fixture(GROUP, input_name="Fixture、Name")
        self.assertTrue(result["dispatched"])
        self.assertEqual(events, [("click", 123), ("set", "fixture"), ("enter", 123)])

    def test_personal_draft_guard_unchanged(self):
        with self.assertRaises(bridge.SendOperationError) as raised:
            _send_fixture({"query": "Fixture Name", "expectedName": "Fixture Name"},
                          draft="x", personal_binding=_binding())
        self.assertEqual(raised.exception.stage, "existing_draft_guard")


class TitleNormalisationTests(unittest.TestCase):
    def test_helper_normalises_both_sides_but_stays_exact(self):
        match = bridge._chat_title_matches
        self.assertTrue(match("测试员 abc", "测试员 abc "))
        self.assertTrue(match(" 测试员 abc", "测试员 abc"))
        self.assertTrue(match("星星️", "星星"))
        self.assertTrue(match("星星", "星星️"))
        self.assertTrue(match("测试员 abc" + bridge.CHAT_INPUT_NAME_HINTS[0], "测试员 abc "))
        self.assertTrue(match("é", "é"))                  # NFC
        self.assertFalse(match("测试员", "测试员 abc"))                    # prefix
        self.assertFalse(match("测试员 abc 2", "测试员 abc"))              # superset
        self.assertFalse(match("测试员abc", "测试员 abc"))                 # inner space kept
        self.assertFalse(match("", ""))
        self.assertFalse(match("  ", " "))

    def test_target_verify_accepts_remark_with_outer_whitespace(self):
        target = {"query": "测试员 abc ", "expectedName": "测试员 abc "}
        result, events, _ = _send_fixture(target, input_name="测试员 abc", probe_only=True,
                                          personal_binding=_binding())
        self.assertTrue(result["probeOnly"])
        self.assertEqual(events, [])

    def test_target_verify_still_refuses_other_chat(self):
        target = {"query": "测试员 abc", "expectedName": "测试员 abc"}
        with self.assertRaises(bridge.SendOperationError) as raised:
            _send_fixture(target, input_name="测试员 abc 2", personal_binding=_binding())
        self.assertEqual(raised.exception.stage, "target_verify")

    def test_navigation_fast_path_uses_same_comparison(self):
        class Input:
            Name = "测试员 abc"

        class Driver:
            def _chat_input(self, window):
                return Input()

        target = {"query": "测试员 abc ", "expectedName": "测试员 abc "}
        self.assertFalse(bridge._open_chat_window_message(Driver(), object(), target))

    def test_personal_session_cell_scan_normalises(self):
        class Rect:
            def __init__(self, top, bottom):
                self.left, self.right, self.top, self.bottom = 0, 100, top, bottom

        class Cell:
            ClassName = "mmui::ChatSessionCell"
            Name = "测试员 abc\n12:00"
            BoundingRectangle = Rect(10, 30)

        class Other(Cell):
            Name = "测试员 abc 2\n12:00"

        class SessionList:
            BoundingRectangle = Rect(0, 100)
            NativeWindowHandle = 5

            def GetChildren(self):
                return [Other(), Cell()]

        found = bridge._find_personal_session_cell(SessionList(), "测试员 abc ", max_steps=0)
        self.assertIsInstance(found, Cell)
        self.assertNotIsInstance(found, Other)


# ---------------------------------------------------------------------------
# Multi-shard reads
# ---------------------------------------------------------------------------
class _ShardDB:
    def __init__(self, base, shard_rows, account_dir=None):
        self.paths = {}
        self.order = []
        table = bridge._message_table_name(CHAT)
        for number, rows in shard_rows:
            rel = f"message/message_{number}.db"
            path = pathlib.Path(base) / f"message_{number}.db"
            conn = sqlite3.connect(path)
            if rows is not None:
                conn.execute(
                    f'CREATE TABLE "{table}" (local_id INTEGER PRIMARY KEY, local_type INTEGER, '
                    "server_id INTEGER, real_sender_id INTEGER, create_time INTEGER, "
                    "message_content BLOB, source BLOB, packed_info_data BLOB, "
                    "compress_content BLOB, sort_seq INTEGER)")
                for row in rows:
                    conn.execute(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?,?,?)', row)
            conn.commit()
            conn.close()
            self.paths[rel] = path
            self.order.append(rel)
        if account_dir:
            self.account_dir = str(account_dir)

    def _message_dbs(self):
        return list(self.order)

    def _open(self, rel):
        conn = sqlite3.connect(self.paths[rel])
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _msg_type_name(value):
        value = int(value)
        return {1: "文本", 3: "图片", 34: "语音"}.get(
            value, "文件/链接/卡片" if (value & 0xFF) == 49 else f"type:{value}")

    def _msg_row_to_dict(self, row):
        return {"local_id": row["local_id"], "type": self._msg_type_name(row["local_type"]),
                "sort_seq": row["sort_seq"], "create_time": row["create_time"]}

    def get_message_row(self, user, local_id):
        """Library behaviour: first shard (in _message_dbs order) holding the table."""
        table = bridge._message_table_name(user)
        for rel in self._message_dbs():
            conn = self._open(rel)
            try:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                    continue
                row = conn.execute(f'SELECT * FROM "{table}" WHERE local_id=?', (local_id,)).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()
        return None


def _img(local_id, seq, ctime=1000):
    return (local_id, 3, local_id * 100 + seq, 2, ctime, b'<img md5="' + b"a" * 32 + b'"/>',
            None, None, None, seq)


def _text(local_id, seq):
    return (local_id, 1, 0, 2, 1000, b"hello", None, None, None, seq)


def _appmsg(title, md5, total):
    return (f'<?xml version="1.0"?><msg><appmsg><title>{title}</title><type>6</type>'
            f"<appattach><totallen>{total}</totallen></appattach><md5>{md5}</md5>"
            "</appmsg></msg>").encode()


class MultiShardReadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_attachments_merge_shards_and_watermark_is_global(self):
        # message_0 holds the chat first (old single-shard reader's choice), but
        # the newest rows sit in message_1.
        db = _ShardDB(self.base, [
            (0, [_img(1, 10), _text(2, 11), _img(3, 12)]),
            (1, [_img(1, 20), _img(2, 21)]),
        ])
        result = bridge.attachments(db, {"chatId": CHAT, "limit": 10})
        self.assertEqual(result["watermark"], "s:21")
        self.assertEqual(result["messageShard"], "message/message_1.db")
        self.assertEqual(result["shardCoverage"], "all-message-shards")
        self.assertEqual([(i["sortSeq"], i["shard"], i["localId"]) for i in result["data"]],
                         [(21, 1, 2), (20, 1, 1), (12, 0, 3), (10, 0, 1)])
        # Forward paging with the plain s:<sort_seq> cursor crosses shards.
        # (s:11: LIMIT is applied before text rows are dropped, an existing quirk.)
        page = bridge.attachments(db, {"chatId": CHAT, "afterSeq": "s:11", "limit": 2})
        self.assertEqual([i["sortSeq"] for i in page["data"]], [12, 20])
        self.assertTrue(page["hasMore"])
        self.assertEqual(page["nextCursor"], "s:20")
        page = bridge.attachments(db, {"chatId": CHAT, "afterSeq": page["nextCursor"], "limit": 2})
        self.assertEqual([i["sortSeq"] for i in page["data"]], [21])
        self.assertFalse(page["hasMore"])

    def test_attachments_single_shard_shape_unchanged(self):
        db = _ShardDB(self.base, [(0, [_img(1, 10)])])
        result = bridge.attachments(db, {"chatId": CHAT, "limit": 10})
        self.assertEqual(result["messageShard"], "message/message_0.db")
        self.assertEqual(result["watermark"], "s:10")
        self.assertEqual(result["count"], 1)

    def test_attachments_shard_without_chat_is_skipped_and_missing_chat_is_empty(self):
        db = _ShardDB(self.base, [(0, None), (1, [_img(4, 40)])])
        result = bridge.attachments(db, {"chatId": CHAT, "limit": 10})
        self.assertEqual([i["localId"] for i in result["data"]], [4])
        empty = bridge.attachments(db, {"chatId": "wxid_other", "limit": 10})
        self.assertEqual(empty["data"], [])
        self.assertIsNone(empty["messageShard"])

    def test_media_merges_shards_with_stable_sort_seq_cursor(self):
        db = _ShardDB(self.base, [
            (0, [_img(1, 10), _text(2, 15), _img(3, 30)]),
            (1, [_img(1, 20), _img(2, 40)]),
        ])
        page = bridge.media(db, {"chatId": CHAT, "limit": 2})
        self.assertEqual([(i["sort_seq"], i["shard"]) for i in page["data"]], [(10, 0), (20, 1)])
        self.assertTrue(page["hasMore"])
        self.assertEqual(page["nextCursor"], "20")
        page = bridge.media(db, {"chatId": CHAT, "limit": 2, "cursor": page["nextCursor"]})
        self.assertEqual([(i["sort_seq"], i["shard"]) for i in page["data"]], [(30, 0), (40, 1)])
        self.assertFalse(page["hasMore"])
        self.assertEqual(page["shardCoverage"], "all-message-shards")

    def _file_db(self, shard_rows):
        account = self.base / "account"
        month = time.strftime("%Y-%m", time.localtime(1_700_000_000))
        (account / "msg" / "file" / month).mkdir(parents=True)
        return _ShardDB(self.base, shard_rows, account_dir=account), account / "msg" / "file" / month

    def _file_row(self, local_id, title, payload, seq):
        return (local_id, 49 | (6 << 32), 9, 2, 1_700_000_000,
                _appmsg(title, hashlib.md5(payload).hexdigest(), len(payload)), None, None, None, seq)

    def test_file_lookup_finds_message_only_in_secondary_shard(self):
        payload = b"secondary shard bytes"
        db, month_dir = self._file_db([(0, [_text(1, 10)]), (1, [self._file_row(7, "a.txt", payload, 20)])])
        (month_dir / "a.txt").write_bytes(payload)
        result = bridge.file_lookup(db, {"chatId": CHAT, "localId": 7})
        self.assertTrue(result["found"], result)
        self.assertEqual(result["shard"], 1)
        self.assertNotIn("shardAmbiguous", result)

    def test_file_lookup_prefers_file_kind_refuses_collision_then_explicit_shard(self):
        one, two = b"one", b"two two"
        db, month_dir = self._file_db([
            (0, [_text(5, 10), self._file_row(6, "one.txt", one, 11)]),
            (1, [self._file_row(5, "two.txt", two, 20), self._file_row(6, "two.txt", two, 21)]),
        ])
        (month_dir / "one.txt").write_bytes(one)
        (month_dir / "two.txt").write_bytes(two)
        # localId 5: text in shard 0, file in shard 1 -> the file row.
        by_kind = bridge.file_lookup(db, {"chatId": CHAT, "localId": 5})
        self.assertTrue(by_kind["found"])
        self.assertEqual((by_kind["shard"], by_kind["fileName"]), (1, "two.txt"))
        self.assertEqual(by_kind["candidateShards"], [0, 1])
        # localId 6: files in both shards (incl. primary) -> refused, never
        # the primary-shard row (review fix: no silent wrong bytes).
        ambiguous = bridge.file_lookup(db, {"chatId": CHAT, "localId": 6})
        self.assertFalse(ambiguous["found"])
        self.assertEqual((ambiguous["status"], ambiguous["reason"]), (409, "ambiguous_local_id"))
        self.assertEqual(ambiguous["candidateShards"], [0, 1])
        self.assertNotIn("fileName", ambiguous)
        primary = bridge.file_lookup(db, {"chatId": CHAT, "localId": 6, "shard": 0})
        self.assertEqual((primary["shard"], primary["fileName"]), (0, "one.txt"))
        # Explicit shard is exact.
        exact = bridge.file_lookup(db, {"chatId": CHAT, "localId": 6, "shard": 1})
        self.assertEqual((exact["shard"], exact["fileName"]), (1, "two.txt"))
        self.assertNotIn("shardAmbiguous", exact)
        with self.assertRaises(ValueError):
            bridge.file_lookup(db, {"chatId": CHAT, "localId": 6, "shard": "x"})

    def test_file_lookup_refuses_ambiguity_outside_primary_and_keeps_refusals(self):
        f = self._file_row
        db, _ = self._file_db([
            (0, [_text(8, 10)]),
            (1, [f(8, "b.txt", b"b", 20)]),
            (2, [f(8, "c.txt", b"c", 30)]),
        ])
        refused = bridge.file_lookup(db, {"chatId": CHAT, "localId": 8})
        self.assertEqual((refused["status"], refused["reason"]), (409, "ambiguous_local_id"))
        self.assertEqual(refused["candidateShards"], [0, 1, 2])
        self.assertEqual(bridge.file_lookup(db, {"chatId": CHAT, "localId": 99})["reason"],
                         "message_not_found")
        (self.base / "x").mkdir()
        db2 = _ShardDB(self.base / "x", [(0, [_text(1, 1)])])
        self.assertEqual(bridge.file_lookup(db2, {"chatId": CHAT, "localId": 1})["reason"],
                         "not_file_message")
        self.assertEqual(bridge.file_lookup(db2, {"chatId": "wxid_none", "localId": 1})["reason"],
                         "chat_not_found")

    def test_attachment_fetch_link_names_shard_only_for_multi_shard_chats(self):
        payload = b"bytes"
        db, month_dir = self._file_db([(0, [_text(1, 10)]), (1, [self._file_row(7, "a.txt", payload, 20)])])
        (month_dir / "a.txt").write_bytes(payload)
        item = bridge.attachments(db, {"chatId": CHAT, "limit": 10})["data"][0]
        self.assertTrue(item["downloadable"])
        self.assertEqual(item["file"]["fetch"], f"/v1/files?chatId={CHAT}&localId=7&shard=1")

    def _media_fetch(self, db, payload):
        seen = {}

        class MediaDownloader:
            def __init__(self, db, save_dir):
                self.db = db

            def download_voice(self, chat_id, local_id, out_dir):
                row = self.db.get_message_row(chat_id, local_id)
                seen["server_id"] = row["server_id"]
                path = os.path.join(out_dir, f"{local_id}.silk")
                with open(path, "wb") as handle:
                    handle.write(b"voice-%d" % row["server_id"])
                return path

        wechatauto = types.ModuleType("wechatauto")
        wechatauto.MediaDownloader = MediaDownloader
        with mock.patch.dict(sys.modules, {"wechatauto": wechatauto}):
            return bridge.media_fetch(db, payload), seen

    def test_media_fetch_serves_secondary_shard_row_and_restores_order(self):
        voice = lambda lid, sid, seq: (lid, 34, sid, 2, 1000 + seq, b"", None, None, None, seq)
        db = _ShardDB(self.base, [(0, [_text(3, 10)]), (1, [voice(3, 777, 20)])])
        result, seen = self._media_fetch(db, {"chatId": CHAT, "localId": 3})
        self.assertTrue(result["found"], result)
        self.assertEqual(result["shard"], 1)
        self.assertEqual(seen["server_id"], 777)
        self.assertNotIn("_message_dbs", vars(db))
        self.assertEqual(db._message_dbs(), ["message/message_0.db", "message/message_1.db"])

    def test_media_fetch_ambiguous_and_not_media(self):
        voice = lambda lid, sid, seq: (lid, 34, sid, 2, 1000 + seq, b"", None, None, None, seq)
        db = _ShardDB(self.base, [(0, [voice(4, 1, 10), _text(5, 11)]), (1, [voice(4, 2, 20)])])
        result, seen = self._media_fetch(db, {"chatId": CHAT, "localId": 4})
        self.assertEqual((result["status"], result["reason"]), (409, "ambiguous_local_id"))
        self.assertEqual(result["candidateShards"], [0, 1])
        self.assertEqual(seen, {})  # nothing downloaded
        result, seen = self._media_fetch(db, {"chatId": CHAT, "localId": 4, "shard": 0})
        self.assertEqual((result["shard"], seen["server_id"]), (0, 1))
        result, seen = self._media_fetch(db, {"chatId": CHAT, "localId": 4, "shard": 1})
        self.assertEqual((result["shard"], seen["server_id"]), (1, 2))
        result, _ = self._media_fetch(db, {"chatId": CHAT, "localId": 5})
        self.assertEqual((result["status"], result["reason"]), (404, "not_media_message"))
        result, _ = self._media_fetch(db, {"chatId": CHAT, "localId": 50})
        self.assertEqual((result["status"], result["reason"]), (404, "message_not_found"))

    def test_media_fetch_refuses_when_library_resolves_another_row(self):
        voice = lambda lid, sid, seq: (lid, 34, sid, 2, 1000 + seq, b"", None, None, None, seq)
        db = _ShardDB(self.base, [(0, [_text(3, 10)]), (1, [voice(3, 777, 20)])])
        db.get_message_row = lambda user, local_id: {"local_type": 1, "create_time": 1, "server_id": 0}
        result, seen = self._media_fetch(db, {"chatId": CHAT, "localId": 3})
        self.assertEqual((result["status"], result["reason"]), (409, "shard_mismatch"))
        self.assertEqual(seen, {})


# ---------------------------------------------------------------------------
# Contract ops
# ---------------------------------------------------------------------------
class _ContactDB:
    def __init__(self, base, contacts=(), sessions=()):
        self.paths = {}
        self._db_files = []
        self.unkeyed = []
        contact = pathlib.Path(base) / "contact.db"
        conn = sqlite3.connect(contact)
        conn.execute("CREATE TABLE contact(username TEXT, alias TEXT, nick_name TEXT, remark TEXT)")
        conn.executemany("INSERT INTO contact VALUES(?,?,?,?)", contacts)
        conn.commit()
        conn.close()
        session = pathlib.Path(base) / "session.db"
        conn = sqlite3.connect(session)
        conn.execute("CREATE TABLE SessionTable(username TEXT, unread_count INTEGER)")
        conn.executemany("INSERT INTO SessionTable VALUES(?,?)", sessions)
        conn.commit()
        conn.close()
        for rel, path in (("contact/contact.db", contact), ("session/session.db", session)):
            self.paths[rel] = path
            self._db_files.append((rel, str(path), None))

    def _open(self, rel):
        conn = sqlite3.connect(self.paths[rel])
        conn.row_factory = sqlite3.Row
        return conn


class ContractOpsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_contract_ops_run_under_the_bridge_lock(self):
        for op in ("agentx_preflight", "send_text_preflight", "create_group_preflight", "key_selfcheck"):
            self.assertNotIn(op, bridge.LOCK_FREE_OPERATIONS)
        self.assertEqual(bridge.LOCK_FREE_OPERATIONS, frozenset({"probe"}))

    def test_execute_routes_contract_ops(self):
        db = object()
        with mock.patch.object(bridge, "database", return_value=db), \
                mock.patch.object(bridge, "agentx_preflight", return_value="a") as a, \
                mock.patch.object(bridge, "send_text_preflight", return_value="s") as s, \
                mock.patch.object(bridge, "create_group_preflight", return_value="c") as c, \
                mock.patch.object(bridge, "key_selfcheck", return_value="k") as k:
            self.assertEqual(bridge.execute("agentx_preflight", {"op": "pin"}), "a")
            self.assertEqual(bridge.execute("send_text_preflight", {"receiver": "filehelper"}), "s")
            self.assertEqual(bridge.execute("create_group_preflight", {"memberWxid": "x"}), "c")
            self.assertEqual(bridge.execute("key_selfcheck", {}), "k")
        a.assert_called_once_with(db, {"op": "pin"})
        s.assert_called_once_with(db, {"receiver": "filehelper"})
        c.assert_called_once_with(db, {"memberWxid": "x"})
        k.assert_called_once_with(db)

    # agentx_preflight ------------------------------------------------------
    def test_agentx_preflight_not_available(self):
        with mock.patch.object(bridge, "_agentx_module", side_effect=ImportError("absent")):
            result = bridge.agentx_preflight(object(), {"op": "pin", "target": None})
        self.assertEqual((result["ok"], result["stage"], result["changed"], result["op"]),
                         (False, "not_available", False, "pin"))
        with mock.patch.object(bridge, "_agentx_module", return_value=types.SimpleNamespace()):
            result = bridge.agentx_preflight(object(), {"op": "mute"})
        self.assertEqual((result["ok"], result["stage"]), (False, "not_available"))

    def test_agentx_preflight_delegates_and_never_reports_changed(self):
        calls = []

        def preflight(db, payload):
            calls.append(payload)
            return {"ok": True, "op": payload["op"], "stage": "done",
                    "checks": [{"name": "menu", "ok": True, "detail": ""}], "changed": False}

        ui = types.SimpleNamespace(preflight=preflight)
        with mock.patch.object(bridge, "_agentx_module", return_value=ui):
            result = bridge.agentx_preflight(object(), {"op": "remark", "target": "wxid_a"})
        self.assertEqual(calls, [{"op": "remark", "target": "wxid_a"}])
        self.assertEqual((result["ok"], result["stage"], result["changed"]), (True, "done", False))

        ui = types.SimpleNamespace(preflight=lambda db, p: {"ok": True, "stage": "done", "changed": True})
        with mock.patch.object(bridge, "_agentx_module", return_value=ui):
            result = bridge.agentx_preflight(object(), {"op": "pin"})
        self.assertEqual((result["ok"], result["stage"], result["changed"]), (False, "unsafe_state", False))

        def boom(db, payload):
            raise RuntimeError("menu stuck")

        with mock.patch.object(bridge, "_agentx_module", return_value=types.SimpleNamespace(preflight=boom)):
            result = bridge.agentx_preflight(object(), {"op": "pin"})
        self.assertEqual((result["ok"], result["stage"]), (False, "unsafe_state"))

    def test_agentx_preflight_ok_requires_every_check(self):
        ui = types.SimpleNamespace(preflight=lambda db, p: {
            "ok": True, "stage": "done", "changed": False,
            "checks": [{"name": "menu", "ok": True, "detail": ""},
                       {"name": "close", "ok": False, "detail": "menu still open"}]})
        with mock.patch.object(bridge, "_agentx_module", return_value=ui):
            result = bridge.agentx_preflight(object(), {"op": "mute"})
        self.assertEqual((result["ok"], result["stage"]), (False, "failed"))

    def test_agentx_preflight_validates_input(self):
        with self.assertRaises(ValueError):
            bridge.agentx_preflight(object(), {"op": "delete_everything"})
        with self.assertRaises(ValueError):
            bridge.agentx_preflight(object(), {"op": "pin", "target": "a b"})

    # send_text_preflight ---------------------------------------------------
    def test_send_text_preflight_types_nothing(self):
        db = _ContactDB(self.base, sessions=[("filehelper", 3)])
        calls = []

        def fake_send(target, text, *, probe_only=False):
            calls.append((target["query"], text, probe_only))
            return {"probeOnly": True, "chatNavigationRequired": True, "draftEmpty": True,
                    "sendControl": {"hasInvoke": True, "className": "mmui::XOutlineButton"}}

        with mock.patch.object(bridge, "resolve_send_target",
                               return_value={"query": "文件传输助手", "expectedName": "文件传输助手",
                                             "functionItem": True}), \
                mock.patch.object(bridge, "background_send_text", side_effect=fake_send):
            result = bridge.send_text_preflight(db, {"receiver": "filehelper"})
        self.assertEqual(calls, [("文件传输助手", "", True)])
        self.assertEqual((result["ok"], result["stage"], result["changed"], result["op"]),
                         (True, "done", False, "send_text"))

    def test_send_text_preflight_unread_guard_and_failures(self):
        db = _ContactDB(self.base, sessions=[("wxid_friend", 2)])
        target = {"query": "Friend", "expectedName": "Friend"}
        with mock.patch.object(bridge, "resolve_send_target", return_value=target), \
                mock.patch.object(bridge, "background_send_text",
                                  side_effect=AssertionError("UI touched")):
            result = bridge.send_text_preflight(db, {"receiver": "wxid_friend"})
        self.assertEqual((result["ok"], result["stage"]), (False, "unread_guard"))

        def refuse(target, text, *, probe_only=False):
            raise bridge.SendOperationError("draft", stage="existing_draft_guard")

        with mock.patch.object(bridge, "resolve_send_target", return_value=target), \
                mock.patch.object(bridge, "_session_unread", return_value=0), \
                mock.patch.object(bridge, "background_send_text", side_effect=refuse):
            result = bridge.send_text_preflight(db, {"receiver": "wxid_friend"})
        self.assertEqual((result["ok"], result["stage"], result["changed"]),
                         (False, "existing_draft_guard", False))
        with mock.patch.object(bridge, "resolve_send_target", side_effect=ValueError("unknown")):
            result = bridge.send_text_preflight(db, {"receiver": "wxid_nobody"})
        self.assertEqual((result["ok"], result["stage"]), (False, "validation"))

    def test_probe_only_group_never_clicks_or_types(self):
        result, events, reader = _send_fixture(GROUP, input_name="Fixture、Name", probe_only=True)
        self.assertTrue(result["probeOnly"])
        self.assertFalse(result["dispatched"])
        self.assertEqual(events, [])
        self.assertEqual(reader.Value, "")

    def test_probe_only_personal_reports_send_control_and_types_nothing(self):
        result, events, _ = _send_fixture({"query": "Fixture Name", "expectedName": "Fixture Name"},
                                          probe_only=True, personal_binding=_binding())
        self.assertEqual(result["sendControl"]["className"], "mmui::XOutlineButton")
        self.assertTrue(result["sendControl"]["hasInvoke"])
        self.assertEqual(events, [])

    def test_session_unread(self):
        db = _ContactDB(self.base, sessions=[("a", 0), ("b", 4)])
        self.assertEqual(bridge._session_unread(db, "a"), 0)
        self.assertEqual(bridge._session_unread(db, "b"), 4)
        self.assertEqual(bridge._session_unread(db, "missing"), bridge.SESSION_NO_ROW)
        db.unkeyed = ["session/session.db"]
        self.assertIsNone(bridge._session_unread(db, "b"))

    def test_session_unread_sql_error_is_unknown(self):
        db = _ContactDB(self.base, sessions=[("b", 0)])
        conn = sqlite3.connect(db.paths["session/session.db"])
        conn.execute("ALTER TABLE SessionTable RENAME TO Other")
        conn.commit()
        conn.close()
        self.assertIsNone(bridge._session_unread(db, "b"))
        with mock.patch.object(bridge, "resolve_send_target", return_value={"query": "B", "expectedName": "B"}), \
                mock.patch.object(bridge, "background_send_text", side_effect=AssertionError("UI touched")):
            result = bridge.send_text_preflight(db, {"receiver": "b"})
        self.assertEqual((result["ok"], result["stage"]), (False, "unread_guard"))

    def test_send_text_preflight_refuses_receiver_without_session_row(self):
        db = _ContactDB(self.base, sessions=[("wxid_other", 0)])
        with mock.patch.object(bridge, "resolve_send_target",
                               return_value={"query": "Friend", "expectedName": "Friend"}), \
                mock.patch.object(bridge, "background_send_text",
                                  side_effect=AssertionError("UI touched")):
            result = bridge.send_text_preflight(db, {"receiver": "wxid_friend"})
        self.assertEqual((result["ok"], result["stage"], result["changed"]), (False, "no_session", False))
        self.assertEqual(result["checks"][-1]["name"], "session_row")

    def test_send_text_preflight_fails_when_writes_paused(self):
        db = _ContactDB(self.base, sessions=[("filehelper", 0)])
        probe = {"probeOnly": True, "chatNavigationRequired": False, "draftEmpty": True}
        with mock.patch.object(bridge, "resolve_send_target",
                               return_value={"query": "文件传输助手", "expectedName": "文件传输助手"}), \
                mock.patch.object(bridge, "_writes_block_reason", return_value="writes paused"), \
                mock.patch.object(bridge, "background_send_text", return_value=probe):
            result = bridge.send_text_preflight(db, {"receiver": "filehelper"})
        self.assertEqual((result["ok"], result["stage"]), (False, "writes_paused"))
        self.assertEqual(result["writesBlockReason"], "writes paused")
        self.assertEqual({c["name"]: c["ok"] for c in result["checks"]}["writes_allowed"], False)

    # create_group_preflight -----------------------------------------------
    def _group_preflight(self, *, candidates=None, cancel_ok=True, open_error=None, toggle=0,
                         late_picker=False, remark="Remark"):
        db = _ContactDB(tempfile.mkdtemp(dir=self.base), contacts=[("wxid_m", "", "Nick", remark)])
        clicks, cancelled, searched = [], [], []

        class Toggle:
            ToggleState = toggle

        class Row:
            def GetTogglePattern(self):
                return Toggle()

        class Window:
            NativeWindowHandle = 900

        class Driver:
            def _find_main(self):
                return Window()

        picker = object()
        win32gui, win32con = _win32_stubs()
        uia_driver = types.ModuleType("wechatauto.uia_driver")
        uia_driver.WeChatUIA = lambda timeout=5: Driver()

        def open_picker(window):
            if open_error:
                raise RuntimeError(open_error)
            return picker

        def cancel(p, main_hwnd):
            cancelled.append((p, main_hwnd))
            return cancel_ok

        patches = [
            mock.patch.dict(sys.modules, {"win32gui": win32gui, "win32con": win32con,
                                          "wechatauto.uia_driver": uia_driver}),
            mock.patch.object(bridge, "detect_native_session", return_value={"state": "chat_ui"}),
            mock.patch.object(bridge, "_group_picker_window",
                              side_effect=lambda timeout=5.0: picker if late_picker and timeout > 1 else None),
            mock.patch.object(bridge, "_open_group_picker", side_effect=open_picker),
            mock.patch.object(bridge, "_group_selected_count", return_value=0),
            mock.patch.object(bridge, "_group_picker_search",
                              side_effect=lambda p, q: searched.append(q)),
            mock.patch.object(bridge, "_group_picker_candidates",
                              side_effect=candidates or (lambda p, name: [Row()])),
            mock.patch.object(bridge, "_group_picker_cancel", side_effect=cancel),
            mock.patch.object(bridge, "_group_picker_confirm", side_effect=AssertionError("confirm")),
            mock.patch.object(bridge, "_post_control_click", side_effect=lambda c: clicks.append(c)),
            mock.patch.object(bridge, "_restore_foreground", return_value=True),
        ]
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            result = bridge.create_group_preflight(db, {"memberWxid": "wxid_m"})
        return result, clicks, cancelled, searched

    def test_create_group_preflight_finds_member_and_cancels(self):
        result, clicks, cancelled, searched = self._group_preflight()
        self.assertEqual((result["ok"], result["stage"], result["changed"], result["op"]),
                         (True, "done", False, "create_group"))
        self.assertEqual(searched, ["Remark"])
        self.assertEqual(clicks, [])                 # never toggles a candidate
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0][1], 900)

    def test_create_group_preflight_failures_still_cancel(self):
        def missing(p, name):
            raise ValueError("Group member target was not found")

        result, clicks, cancelled, _ = self._group_preflight(candidates=missing)
        self.assertEqual((result["ok"], result["stage"]), (False, "candidate"))
        self.assertEqual(len(cancelled), 1)
        result, _, _, _ = self._group_preflight(cancel_ok=False)
        self.assertEqual((result["ok"], result["stage"]), (False, "unsafe_state"))
        result, _, _, _ = self._group_preflight(toggle=1)
        self.assertFalse(result["ok"])
        result, _, cancelled, _ = self._group_preflight(open_error="Weixin group action is unavailable")
        self.assertEqual((result["ok"], result["stage"]), (False, "unsafe_state"))
        self.assertEqual(cancelled, [])
        result, _, _, _ = self._group_preflight(open_error="Weixin quick actions control is unavailable")
        self.assertEqual((result["ok"], result["stage"]), (False, "open_picker"))
        # Picker did not open in time: the UI is not proven unchanged.
        result, _, cancelled, _ = self._group_preflight(open_error="Weixin group picker did not open")
        self.assertEqual((result["ok"], result["stage"]), (False, "unsafe_state"))
        self.assertEqual(cancelled, [])
        # ...and a late picker found by the longer recheck is still cancelled.
        result, _, cancelled, _ = self._group_preflight(open_error="Weixin group picker did not open",
                                                        late_picker=True)
        self.assertEqual((result["ok"], result["stage"]), (False, "unsafe_state"))
        self.assertEqual(len(cancelled), 1)

    def test_create_group_preflight_name_matches_create_group_binding(self):
        result, clicks, cancelled, searched = self._group_preflight(remark="测试员 abc ")
        self.assertEqual((result["ok"], result["stage"]), (False, "validation"))
        self.assertEqual((searched, cancelled), ([], []))   # nothing opened
        result, _, _, searched = self._group_preflight(remark="测试员 abc")
        self.assertEqual((result["ok"], searched), (True, ["测试员 abc"]))

    def test_create_group_preflight_validation(self):
        db = _ContactDB(self.base)
        with self.assertRaises(ValueError):
            bridge.create_group_preflight(db, {"memberWxid": "123@chatroom"})
        result = bridge.create_group_preflight(db, {"memberWxid": "wxid_absent"})
        self.assertEqual((result["ok"], result["stage"]), (False, "validation"))

    def test_group_picker_cancel_uses_cancel_button_then_wm_close_never_main(self):
        win32gui, win32con = _win32_stubs()

        class Picker:
            NativeWindowHandle = 0

            def __init__(self, closes_on_click):
                self.open = True
                self.closes_on_click = closes_on_click

            def Exists(self, *args):
                return self.open

        picker = Picker(True)

        def click(control):
            picker.open = not picker.closes_on_click

        with mock.patch.dict(sys.modules, {"win32gui": win32gui, "win32con": win32con}), \
                mock.patch.object(bridge, "_find_control", return_value=object()), \
                mock.patch.object(bridge, "_post_control_click", side_effect=click), \
                mock.patch.object(bridge.time, "sleep", return_value=None):
            self.assertTrue(bridge._group_picker_cancel(picker, 900))
            stuck = Picker(False)
            stuck.NativeWindowHandle = 900          # same as main: never WM_CLOSE
            picker = stuck
            with mock.patch.object(bridge.time, "time", side_effect=[0, 0, 10] * 4):
                self.assertFalse(bridge._group_picker_cancel(stuck, 900))
            self.assertEqual(win32gui.posted, [])

    # key_selfcheck -----------------------------------------------------------
    def test_key_selfcheck_not_available(self):
        dbmod = types.ModuleType("wechatauto.db")
        pkg = types.ModuleType("wechatauto")
        pkg.db = dbmod
        with mock.patch.dict(sys.modules, {"wechatauto": pkg, "wechatauto.db": dbmod}):
            result = bridge.key_selfcheck(object())
        self.assertEqual((result["ok"], result["stage"], result["checked"]), (False, "not_available", 0))

    def test_key_selfcheck_method_and_module_function(self):
        class DB:
            def key_selfcheck(self):
                return {"ok": True, "checked": 9, "mismatched": [], "unverifiable": ["a.db"], "detail": "ok"}

        result = bridge.key_selfcheck(DB())
        self.assertEqual((result["ok"], result["checked"], result["unverifiable"]), (True, 9, ["a.db"]))
        dbmod = types.ModuleType("wechatauto.db")
        dbmod.key_selfcheck = lambda db: {"ok": False, "checked": 2, "mismatched": ["x.db"]}
        pkg = types.ModuleType("wechatauto")
        pkg.db = dbmod
        with mock.patch.dict(sys.modules, {"wechatauto": pkg, "wechatauto.db": dbmod}):
            result = bridge.key_selfcheck(object())
        self.assertEqual((result["ok"], result["mismatched"], result["detail"]), (False, ["x.db"], ""))

    def test_key_selfcheck_exception_keeps_contract_shape(self):
        class DB:
            def key_selfcheck(self):
                raise OSError("locked")

        result = bridge.key_selfcheck(DB())
        self.assertEqual((result["ok"], result["stage"], result["checked"], result["mismatched"],
                          result["unverifiable"]), (False, "error", 0, [], []))
        self.assertIn("OSError: locked", result["detail"])

        class Bad:
            def key_selfcheck(self):
                return {"ok": True, "checked": "many"}

        result = bridge.key_selfcheck(Bad())
        self.assertEqual((result["ok"], result["stage"]), (False, "error"))

    def test_key_selfcheck_flags_a_rewritten_keys_file(self):
        keys = bridge.DB_WORKDIR / "keys.json"
        keys.parent.mkdir(parents=True, exist_ok=True)
        keys.write_text("{}", encoding="utf-8")

        class DB:
            def key_selfcheck(self):
                keys.write_text('{"x": 1}', encoding="utf-8")
                return {"ok": True, "checked": 1, "mismatched": [], "unverifiable": [], "detail": "ok"}

        try:
            result = bridge.key_selfcheck(DB())
        finally:
            keys.unlink()
        self.assertFalse(result["ok"])
        self.assertTrue(result["keysFileChanged"])


if __name__ == "__main__":
    unittest.main()
